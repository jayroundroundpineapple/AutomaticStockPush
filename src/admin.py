"""Run the personal watchlist editor with python3 -m src.admin."""
from __future__ import annotations

import argparse
import fcntl
import gzip
import hmac
import json
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
import secrets
import threading
from urllib.parse import urlsplit
import webbrowser

from src.admin_store import Store
from src.delivery import exclusive
from src.watchlist_config import MARKETS, digest
from src.workbench import Workbench


def serve(store, port, open_browser=True, research_dir=None):
    research_dir = research_dir or Path.home() / ".autopush" / "research" / digest(str(store.root))[:16]
    workbench = Workbench(store.root, research_dir)
    token = secrets.token_urlsafe(32)
    lock = threading.RLock()
    assets = Path(__file__).with_name("admin_assets")
    files = {"/": ("workbench.html", "text/html"), "/watchlist": ("index.html", "text/html"),
             "/workbench.css": ("workbench.css", "text/css"), "/workbench.js": ("workbench.js", "text/javascript"), "/ui.js": ("ui.js", "text/javascript"),
             "/ui.css": ("ui.css", "text/css")}

    class Handler(BaseHTTPRequestHandler):
        def reply(self, code, payload, content="application/json"):
            body = payload if isinstance(payload, bytes) else json.dumps(payload, ensure_ascii=False).encode()
            self.send_response(code)
            self.send_header("Content-Type", content + "; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            if len(body) > 8192 and "gzip" in self.headers.get("Accept-Encoding", ""):
                body = gzip.compress(body, compresslevel=1)
                self.send_header("Content-Encoding", "gzip")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Referrer-Policy", "no-referrer")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Content-Security-Policy", "default-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'none'")
            self.end_headers()
            self.wfile.write(body)

        def handle_host(self):
            if self.headers.get("Host") != host:
                self.reply(403, {"error": "仅支持本机访问"})
                return False
            return True

        def do_GET(self):
            if not self.handle_host():
                return
            route = urlsplit(self.path).path
            if route not in files:
                return self.reply(404, {"error": "未找到页面"})
            name, content = files[route]
            self.reply(200, (assets / name).read_bytes(), content)

        def do_POST(self):
            if not self.handle_host():
                return
            auth = self.headers.get("Authorization", "").encode()
            origin = self.headers.get("Origin")
            if not hmac.compare_digest(auth, f"Bearer {token}".encode()) or origin not in (None, f"http://{host}"):
                return self.reply(403, {"error": "请用启动终端给出的本次管理链接打开页面"})
            if self.headers.get_content_type() != "application/json":
                return self.reply(415, {"error": "请求格式错误"})
            try:
                length = int(self.headers.get("Content-Length", "0"))
                if not 0 < length <= (2**21 if self.path == "/api/research" else 65536):
                    return self.reply(413, {"error": "请求过大或为空"})
                req = json.loads(self.rfile.read(length))
                if not isinstance(req, dict) or req.get("market") not in MARKETS:
                    raise ValueError("无效市场")
                market = req["market"]
                with lock:
                    if self.path == "/api/research":
                        with exclusive(workbench.journal.path):
                            data = workbench.handle(req)
                    elif self.path == "/api/preview":
                        data = store.preview(market, req.get("terms"), force=req.get("force") is True)
                    elif self.path in ("/api/state", "/api/refresh", "/api/edit"):
                        if self.path == "/api/edit":
                            store.edit(market, req)
                        elif self.path == "/api/refresh":
                            store.refresh()
                        data = store.state(market)
                    else:
                        return self.reply(404, {"error": "未知操作"})
                self.reply(200, data)
            except (ValueError, TypeError, KeyError) as exc:
                self.reply(400, {"error": str(exc)})
            except Exception:
                self.reply(503, {"error": "读取或保存失败，请检查本机 Git、目录和文件权限后重试"})

        def log_message(self, format, *args):
            pass

    with (store.cache / "server.lock").open("w") as lease:
        try:
            fcntl.flock(lease, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise SystemExit("该分支的自选池后台已经启动")
        with ThreadingHTTPServer(("127.0.0.1", port), Handler) as server:
            host = f"127.0.0.1:{server.server_address[1]}"
            url = f"http://{host}/#{token}"
            print(f"投资研究与自选股工作台（本机）\n{url}", flush=True)
            if open_browser:
                webbrowser.open(url)
            try:
                server.serve_forever()
            except KeyboardInterrupt:
                pass


def main():
    parser = argparse.ArgumentParser(description="AutoPush 本机自选池管理")
    parser.add_argument("--branch", default="main", help="GitHub Actions 所在分支")
    parser.add_argument("--port", type=int, default=0, help="本机端口，默认自动分配")
    parser.add_argument("--no-browser", action="store_true")
    parser.add_argument("--offline", action="store_true", help="只读本机配置，草稿单独存放，禁用目录联网、远端刷新与发布")
    parser.add_argument("--research-dir", type=Path, help="个人研究档案目录，默认按本机工作目录隔离")
    args = parser.parse_args()
    serve(Store(Path(__file__).resolve().parents[1], args.branch, offline=args.offline), args.port, not args.no_browser, args.research_dir)


if __name__ == "__main__":
    main()
