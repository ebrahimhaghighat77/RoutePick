import json
import os
import sys
import threading
import time
import urllib.request
import winreg
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import webview

import engine
import updater

VERSION = "0.2.0"
HERE = Path(getattr(sys, "_MEIPASS", Path(__file__).resolve().parent))
ASSETS = HERE / "assets" if hasattr(sys, "_MEIPASS") else HERE.parent / "assets"
ASSET_TYPES = {"logo.svg": "image/svg+xml", "scidev.png": "image/png"}
STATE = Path(os.environ.get("LOCALAPPDATA", ""), "RoutePick")
LOCK_FILE = STATE / "running.json"
RUN_LOCK = threading.Lock()
window = {"w": None}


def obs_info():
    obs = engine.obs_settings()
    if obs:
        obs = {**obs, "need": (obs["video"] + obs["audio"]) / 1000, "ingest": obs["ingest"][0] if obs["ingest"] else None}
    return obs


def info():
    cfg = engine.load_config()
    return {"version": VERSION, "obs": obs_info(), "names": cfg["names"], "config": str(engine.CONFIG_PATH), "log": str(engine.LOG_PATH)}


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def send_body(self, body, ctype, code=200):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def send_json(self, obj, code=200):
        self.send_body(json.dumps(obj, ensure_ascii=False).encode(), "application/json; charset=utf-8", code)

    def do_GET(self):
        url = urlparse(self.path)
        if url.path == "/":
            self.send_body((HERE / "ui.html").read_bytes(), "text/html; charset=utf-8")
        elif url.path == "/alive":
            self.send_body(b"", "text/plain", 204)
        elif url.path == "/focus":
            if window["w"]:
                window["w"].restore()
                window["w"].show()
            self.send_body(b"", "text/plain", 204)
        elif url.path == "/info":
            self.send_json(info())
        elif url.path == "/obs":
            self.send_json(obs_info())
        elif url.path == "/run":
            self.run_checks(parse_qs(url.query).get("current") == ["1"])
        elif url.path.removeprefix("/assets/") in ASSET_TYPES:
            name = url.path.removeprefix("/assets/")
            self.send_body((ASSETS / name).read_bytes(), ASSET_TYPES[name])
        elif url.path == "/update/check":
            r = updater.latest(VERSION)
            if r["ok"]:
                asset = r.pop("asset")
                r["size"] = asset and asset["size"]
            self.send_json(r)
        else:
            self.send_body(b"not found", "text/plain", 404)

    def do_POST(self):
        path = urlparse(self.path).path
        if path not in ("/obs/bind", "/route/apply", "/route/reset", "/update/install"):
            self.send_body(b"not found", "text/plain", 404)
            return
        if self.headers.get("Origin") not in (None, f"http://127.0.0.1:{self.server.server_address[1]}"):
            self.send_body(b"forbidden", "text/plain", 403)
            return
        body = json.loads(self.rfile.read(int(self.headers.get("Content-Length", 0))) or b"{}")
        if path == "/obs/bind":
            self.send_json(engine.apply_bind_ip(body.get("ip", ""), body.get("password") or None, bool(body.get("remember"))))
        elif path == "/route/apply":
            self.send_json(engine.apply_game_route(body.get("alias", ""), body.get("ssid") or None, body.get("gw") or None))
        elif path == "/update/install":
            r = {"ok": False, "reason": "busy"} if RUN_LOCK.locked() else updater.install(VERSION)
            self.send_json(r)
            if r["ok"] and window["w"]:
                engine.log.info("Installing update %s", r["version"])
                threading.Timer(1.5, window["w"].destroy).start()
        else:
            self.send_json(engine.reset_game_route(body.get("alias", "")))

    def run_checks(self, current_only):
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        gone = {"v": False}

        # Keeps going if the window closes mid-run, so Wi-Fi still gets switched back.
        def emit(kind, data):
            if gone["v"]:
                return
            try:
                self.wfile.write(f"event: {kind}\ndata: {json.dumps(data, ensure_ascii=False)}\n\n".encode())
                self.wfile.flush()
            except OSError:
                gone["v"] = True

        if not RUN_LOCK.acquire(blocking=False):
            emit("busy", {})
            return
        try:
            cfg, obs, results, current, notes = engine.collect(current_only, emit)
            if results:
                emit("verdict", engine.verdict_payload(cfg, obs, results, current, notes))
            else:
                emit("empty", {"notes": notes})
            emit("done", {})
        except Exception as e:
            engine.log.exception("Check failed")
            emit("failed", {"error": str(e), "log": str(engine.LOG_PATH)})
        finally:
            RUN_LOCK.release()


def local_get(port, path):
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    opener.open(f"http://127.0.0.1:{port}{path}", timeout=2)


def existing_instance():
    try:
        port = json.loads(LOCK_FILE.read_text())["port"]
        local_get(port, "/alive")
        return port
    except (OSError, ValueError, KeyError):
        return None


def dark_mode():
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, r"Software\Microsoft\Windows\CurrentVersion\Themes\Personalize") as key:
            return winreg.QueryValueEx(key, "AppsUseLightTheme")[0] == 0
    except OSError:
        return False


def main():
    engine.setup_log()
    engine.log.info("RoutePick %s starting, config %s exists=%s", VERSION, engine.CONFIG_PATH, engine.CONFIG_PATH.exists())
    port = existing_instance()
    if port:
        try:
            local_get(port, "/focus")
        except OSError:
            pass
        return
    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    server.daemon_threads = True
    threading.Thread(target=server.serve_forever, daemon=True).start()
    port = server.server_address[1]
    STATE.mkdir(parents=True, exist_ok=True)
    LOCK_FILE.write_text(json.dumps({"port": port, "pid": os.getpid()}))
    try:
        window["w"] = webview.create_window(
            "RoutePick", f"http://127.0.0.1:{port}/", width=1280, height=920, min_size=(900, 640),
            background_color="#1B1D23" if dark_mode() else "#F2F3F6", text_select=True,
        )
        webview.start(gui="edgechromium", private_mode=True)
        window["w"] = None
        # A check still running keeps the app alive in the background until Wi-Fi is switched back.
        deadline = time.time() + 300
        while RUN_LOCK.locked() and time.time() < deadline:
            time.sleep(1)
    finally:
        server.shutdown()
        LOCK_FILE.unlink(missing_ok=True)


if __name__ == "__main__":
    main()
