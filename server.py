import json
import os
import shutil
import socket
import sqlite3
import subprocess
import time
from http.server import BaseHTTPRequestHandler, HTTPServer
from urllib.parse import urlparse

PORT = 8766
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
STATIC_DIR = os.path.join(BASE_DIR, "static")

DATA_DIR = os.path.join(os.environ.get("APPDATA", BASE_DIR), "GymBBPC")
os.makedirs(DATA_DIR, exist_ok=True)
LOCAL_DB_PATH = os.path.join(DATA_DIR, "gymbb_backup.db")
META_PATH = os.path.join(DATA_DIR, "meta.json")


def load_meta():
    if os.path.exists(META_PATH):
        try:
            with open(META_PATH, "r", encoding="utf-8") as f:
                return json.load(f)
        except Exception:
            pass
    return {"source_path": "", "last_loaded": 0}


def save_meta(meta):
    try:
        with open(META_PATH, "w", encoding="utf-8") as f:
            json.dump(meta, f)
    except Exception:
        pass


def get_active_db_path():
    meta = load_meta()
    src = meta.get("source_path", "")
    if src and os.path.exists(src) and os.path.getsize(src) > 0:
        try:
            if not os.path.exists(LOCAL_DB_PATH) or os.path.getmtime(src) > os.path.getmtime(LOCAL_DB_PATH):
                shutil.copy2(src, LOCAL_DB_PATH)
        except Exception:
            pass
        return src if os.path.exists(src) else LOCAL_DB_PATH
    if os.path.exists(LOCAL_DB_PATH) and os.path.getsize(LOCAL_DB_PATH) > 0:
        return LOCAL_DB_PATH
    return None


def compute_analytics(db_path):
    if not db_path or not os.path.exists(db_path):
        return {"has_db": False, "exercises": [], "groups": [], "summary": {}}

    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    cur = conn.cursor()

    # Load exercises metadata
    ex_meta = {}
    try:
        for row in cur.execute("SELECT id, name, muscle_group, notes, is_stretch FROM exercises"):
            ex_meta[row["name"].strip().lower()] = {
                "id": row["id"],
                "name": row["name"],
                "muscle": (row["muscle_group"] or "general").title(),
                "is_stretch": bool(row["is_stretch"]),
            }
    except Exception:
        pass

    # Map exercise -> plan/group names
    ex_groups = {}
    all_groups = []
    try:
        for row in cur.execute("SELECT id, name, is_group FROM plans ORDER BY name ASC"):
            all_groups.append({"id": row["id"], "name": row["name"], "is_group": bool(row["is_group"])})
        sql = """
            SELECT p.name AS plan_name, e.name AS ex_name
            FROM plan_exercises pe
            JOIN plans p ON pe.plan_id = p.id
            JOIN exercises e ON pe.exercise_id = e.id
        """
        for row in cur.execute(sql):
            key = row["ex_name"].strip().lower()
            ex_groups.setdefault(key, set()).add(row["plan_name"])
    except Exception:
        pass

    # Load sessions + sets
    sessions_map = {}
    try:
        for row in cur.execute("SELECT id, plan_id, plan_name, date_ms, duration_seconds, completed FROM sessions ORDER BY date_ms ASC"):
            sessions_map[row["id"]] = {
                "id": row["id"],
                "plan_name": row["plan_name"] or "Workout",
                "date_ms": row["date_ms"] or 0,
                "duration_seconds": row["duration_seconds"] or 0,
                "completed": bool(row["completed"]),
            }
    except Exception:
        conn.close()
        return {"has_db": True, "exercises": [], "groups": all_groups, "summary": {"total_sessions": 0}}

    # Group sets by (exercise_key, session_id)
    ex_sessions = {}
    try:
        sql_sets = """
            SELECT ss.session_id, ss.exercise_id, ss.exercise_name, ss.set_number,
                   ss.reps, ss.weight, ss.completed, ss.is_stretch,
                   s.date_ms, s.plan_name
            FROM session_sets ss
            JOIN sessions s ON ss.session_id = s.id
            WHERE COALESCE(ss.is_stretch, 0) = 0
            ORDER BY s.date_ms ASC, ss.set_number ASC
        """
        for row in cur.execute(sql_sets):
            ex_name = (row["exercise_name"] or "").strip()
            if not ex_name:
                continue
            key = ex_name.lower()
            sid = row["session_id"]
            if key not in ex_sessions:
                ex_sessions[key] = {"name": ex_name, "by_session": {}}
            if sid not in ex_sessions[key]["by_session"]:
                ex_sessions[key]["by_session"][sid] = {
                    "session_id": sid,
                    "date_ms": row["date_ms"] or 0,
                    "plan_name": row["plan_name"] or "Workout",
                    "sets": [],
                }
            ex_sessions[key]["by_session"][sid]["sets"].append({
                "set_number": row["set_number"] or 1,
                "reps": row["reps"] or 0,
                "weight": float(row["weight"] or 0.0),
                "completed": bool(row["completed"]),
            })
    except Exception:
        pass

    conn.close()

    exercises_out = []
    for key, data in ex_sessions.items():
        meta = ex_meta.get(key, {})
        if meta.get("is_stretch"):
            continue
        sess_list = sorted(data["by_session"].values(), key=lambda x: x["date_ms"])
        if not sess_list:
            continue

        points = []
        for s in sess_list:
            completed_sets = [st for st in s["sets"] if st["completed"]]
            active_sets = completed_sets if completed_sets else s["sets"]
            top_weight = max((st["weight"] for st in active_sets), default=0.0)
            total_reps = sum(st["reps"] for st in active_sets)
            volume = sum(st["reps"] * st["weight"] for st in active_sets)
            e1rm = max((st["weight"] * (1.0 + st["reps"] / 30.0) for st in active_sets), default=0.0)

            def fmt_w(w):
                return str(int(w)) if w == int(w) else f"{w:.1f}"

            sets_str = ", ".join(
                f"{st['reps']}×{fmt_w(st['weight'])}" if st["weight"] > 0 else f"{st['reps']} reps"
                for st in active_sets
            )
            points.append({
                "session_id": s["session_id"],
                "date_ms": s["date_ms"],
                "plan_name": s["plan_name"],
                "top_weight": round(top_weight, 2),
                "est_1rm": round(e1rm, 1),
                "volume": round(volume, 1),
                "total_reps": total_reps,
                "sets_str": sets_str,
            })

        groups_for_ex = sorted(ex_groups.get(key, set()))
        if not groups_for_ex:
            groups_for_ex = sorted({p["plan_name"] for p in points if p["plan_name"]})

        exercises_out.append({
            "id": key,
            "name": meta.get("name", data["name"]),
            "muscle": meta.get("muscle", "General"),
            "groups": groups_for_ex,
            "sessions": points,
        })

    exercises_out.sort(key=lambda e: (-len(e["sessions"]), e["name"]))

    return {
        "has_db": True,
        "db_path": db_path,
        "total_sessions": len(sessions_map),
        "groups": [g["name"] for g in all_groups],
        "exercises": exercises_out,
    }


def create_sample_db(target_path):
    if os.path.exists(target_path):
        os.remove(target_path)
    conn = sqlite3.connect(target_path)
    cur = conn.cursor()
    cur.executescript("""
        CREATE TABLE exercises (id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT NOT NULL, muscle_group TEXT, notes TEXT, is_stretch INTEGER DEFAULT 0);
        CREATE TABLE plans (id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT NOT NULL, days TEXT, is_group INTEGER DEFAULT 0);
        CREATE TABLE plan_exercises (id INTEGER PRIMARY KEY AUTOINCREMENT, plan_id INTEGER, exercise_id INTEGER, sets INTEGER DEFAULT 3, reps INTEGER DEFAULT 10, weight REAL DEFAULT 0, rest_seconds INTEGER DEFAULT 60, sort_order INTEGER DEFAULT 0, is_stretch INTEGER DEFAULT 0);
        CREATE TABLE sessions (id INTEGER PRIMARY KEY AUTOINCREMENT, plan_id INTEGER, plan_name TEXT, date_ms INTEGER, duration_seconds INTEGER DEFAULT 0, completed INTEGER DEFAULT 0);
        CREATE TABLE session_sets (id INTEGER PRIMARY KEY AUTOINCREMENT, session_id INTEGER, exercise_id INTEGER, exercise_name TEXT, set_number INTEGER, reps INTEGER, weight REAL, completed INTEGER DEFAULT 0, is_stretch INTEGER DEFAULT 0);
    """)

    now_ms = int(time.time() * 1000)
    day_ms = 86400 * 1000

    plans = [("Day A", 1), ("Day B", 1), ("Day C", 1)]
    plan_ids = {}
    for pname, is_g in plans:
        cur.execute("INSERT INTO plans (name, days, is_group) VALUES (?, '', ?)", (pname, is_g))
        plan_ids[pname] = cur.lastrowid

    sample_defs = [
        ("Smith Machine Hip Thrust", "legs", "Day B", [45, 50, 55, 60, 65, 70], 12),
        ("Lat Pulldown", "back", "Day A", [35, 40, 40, 45, 45, 50], 12),
        ("Leg Press", "legs", "Day A", [80, 90, 95, 100, 110, 115], 12),
        ("Incline Machine Press", "chest", "Day A", [25, 27.5, 30, 32.5, 35, 35], 10),
        ("Cable Face Pull", "shoulders", "Day B", [12.5, 15, 15, 17.5, 20, 20], 15),
        ("Hammer Curl", "biceps", "Day C", [8, 10, 10, 12, 12, 14], 12),
    ]

    for ex_name, muscle, grp, weights, reps in sample_defs:
        cur.execute("INSERT INTO exercises (name, muscle_group, notes, is_stretch) VALUES (?, ?, '', 0)", (ex_name, muscle))
        ex_id = cur.lastrowid
        cur.execute("INSERT INTO plan_exercises (plan_id, exercise_id, sets, reps, weight) VALUES (?, ?, 3, ?, 0)", (plan_ids[grp], ex_id, reps))
        offsets = [42, 35, 28, 14, 7, 0]
        for idx, (off, w) in enumerate(zip(offsets, weights)):
            dt = now_ms - off * day_ms
            cur.execute("INSERT INTO sessions (plan_id, plan_name, date_ms, duration_seconds, completed) VALUES (?, ?, ?, 2400, 1)", (plan_ids[grp], grp, dt))
            sid = cur.lastrowid
            for s_num in range(1, 4):
                cur.execute(
                    "INSERT INTO session_sets (session_id, exercise_id, exercise_name, set_number, reps, weight, completed, is_stretch) VALUES (?, ?, ?, ?, ?, ?, 1, 0)",
                    (sid, ex_id, ex_name, s_num, reps, w),
                )

    conn.commit()
    conn.close()


def get_lan_ip():
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("8.8.8.8", 80))
        ip = s.getsockname()[0]
        s.close()
        return ip
    except Exception:
        return "127.0.0.1"


def merge_sqlite_into_local(incoming_bytes):
    tmp_path = LOCAL_DB_PATH + ".incoming"
    with open(tmp_path, "wb") as f:
        f.write(incoming_bytes)

    if not os.path.exists(LOCAL_DB_PATH) or os.path.getsize(LOCAL_DB_PATH) == 0:
        shutil.move(tmp_path, LOCAL_DB_PATH)
        return

    # Replace local copy with latest phone DB (phone is source of truth for workouts)
    shutil.move(tmp_path, LOCAL_DB_PATH)


class GymBBHandler(BaseHTTPRequestHandler):
    def log_message(self, format, *args):
        pass

    def _send_json(self, obj, code=200):
        body = json.dumps(obj).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _send_file(self, path, content_type):
        with open(path, "rb") as f:
            data = f.read()
        self.send_response(200)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        parsed = urlparse(self.path)
        p = parsed.path

        if p in ("/", "/app"):
            self._send_file(os.path.join(STATIC_DIR, "index.html"), "text/html; charset=utf-8")
            return

        if p == "/api/analytics":
            db_path = get_active_db_path()
            out = compute_analytics(db_path)
            out["sync_url"] = f"{get_lan_ip()}:{PORT}"
            self._send_json(out)
            return

        self.send_response(404)
        self.end_headers()

    def do_POST(self):
        parsed = urlparse(self.path)
        p = parsed.path
        length = int(self.headers.get("Content-Length", "0") or "0")
        raw = self.rfile.read(length) if length > 0 else b""

        if p == "/api/upload-db" or p == "/api/sync":
            if len(raw) < 16 or not raw.startswith(b"SQLite format 3"):
                self._send_json({"ok": False, "error": "Invalid SQLite database file."}, 400)
                return
            merge_sqlite_into_local(raw)
            save_meta({"source_path": "", "last_loaded": int(time.time())})
            analytics = compute_analytics(LOCAL_DB_PATH)
            self._send_json({
                "ok": True,
                "sessions": analytics.get("total_sessions", 0),
                "exercises": len(analytics.get("exercises", [])),
                "analytics": analytics,
            })
            return

        if p == "/api/set-db-path":
            try:
                body = json.loads(raw.decode("utf-8"))
                src = body.get("path", "").strip().strip('"')
                if not src or not os.path.exists(src):
                    self._send_json({"ok": False, "error": "File not found."}, 400)
                    return
                shutil.copy2(src, LOCAL_DB_PATH)
                save_meta({"source_path": src, "last_loaded": int(time.time())})
                self._send_json({"ok": True, "analytics": compute_analytics(LOCAL_DB_PATH)})
            except Exception as e:
                self._send_json({"ok": False, "error": str(e)}, 500)
            return

        if p == "/api/pull-adb":
            try:
                res = subprocess.run(
                    ["adb", "pull", "/mnt/sdcard/GymBB/gymbb_backup.db", LOCAL_DB_PATH],
                    capture_output=True, text=True, timeout=10
                )
                if res.returncode == 0 and os.path.exists(LOCAL_DB_PATH):
                    save_meta({"source_path": "", "last_loaded": int(time.time())})
                    self._send_json({"ok": True, "analytics": compute_analytics(LOCAL_DB_PATH)})
                else:
                    msg = (res.stderr or res.stdout or "No ADB device found").strip()
                    self._send_json({"ok": False, "error": msg}, 400)
            except Exception as e:
                self._send_json({"ok": False, "error": str(e)}, 400)
            return

        if p == "/api/load-sample":
            create_sample_db(LOCAL_DB_PATH)
            save_meta({"source_path": "", "last_loaded": int(time.time())})
            self._send_json({"ok": True, "analytics": compute_analytics(LOCAL_DB_PATH)})
            return

        self.send_response(404)
        self.end_headers()


if __name__ == "__main__":
    print(f"GymBB PC server running at http://0.0.0.0:{PORT}/app (LAN: {get_lan_ip()}:{PORT})")
    HTTPServer(("0.0.0.0", PORT), GymBBHandler).serve_forever()
