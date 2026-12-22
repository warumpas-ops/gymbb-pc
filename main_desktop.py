import os
import sys
import threading
import time
import webview

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
if BASE_DIR not in sys.path:
    sys.path.insert(0, BASE_DIR)

import server


class DesktopApi:
    def pick_db_file(self):
        try:
            win = webview.windows[0]
            paths = win.create_file_dialog(
                webview.OPEN_DIALOG,
                allow_multiple=False,
                file_types=("SQLite DB (*.db)", "All files (*.*)")
            )
            if paths and len(paths) > 0:
                return paths[0]
        except Exception:
            pass
        return ""


def start_server():
    httpd = server.HTTPServer(("127.0.0.1", server.PORT), server.GymBBHandler)
    httpd.serve_forever()


if __name__ == "__main__":
    t = threading.Thread(target=start_server, daemon=True)
    t.start()
    time.sleep(0.35)

    api = DesktopApi()
    webview.create_window(
        title="GymBB PC — Progress & Trends",
        url=f"http://127.0.0.1:{server.PORT}/app",
        width=1160,
        height=760,
        min_size=(900, 620),
        resizable=True,
        background_color="#0D0F11",
        js_api=api,
    )
    webview.start()
