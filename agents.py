#!/usr/bin/env python3
"""The Agents page: serves index.html and the live feed to a browser on this PC.

    python agents.py                  start it and open the page
    python agents.py --port 9000      on another port
    python agents.py --no-browser     start it only

🔴 For this PC only. The page shows what your agents say and do, so the server
listens on 127.0.0.1 and refuses a request that names any other host or comes
from another site (a web page you visit can send requests to 127.0.0.1). A link
to the page still works from anywhere: following one shows that site nothing.

The feed runs only while a page is open and showing.
"""
from __future__ import annotations

import argparse
import json
import os
import socketserver
import sys
import threading
import time
import traceback
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import agents_feed

PAGE = Path(__file__).resolve().parent / "index.html"
PORT = 8765
KEEPALIVE_S = 15      # a write this often is how a closed page is noticed
CSP = ("default-src 'none'; style-src 'unsafe-inline'; script-src 'unsafe-inline'; "
       "connect-src 'self'; img-src data:; base-uri 'none'; form-action 'none'; frame-ancestors 'none'")


class Hub:
    """One feed for every open page; it ticks only while there is one."""

    def __init__(self, snapshot=None, tick: float = agents_feed.TICK_S):
        self.snapshot = snapshot or agents_feed.Feed().snapshot
        self.tick = tick
        self.cond = threading.Condition()
        self.clients = 0
        self.seq = 0
        self.body = ""

    def run(self):
        last = None
        while True:
            with self.cond:
                self.cond.wait_for(lambda: self.clients > 0)
            try:
                snap = self.snapshot()
                key = json.dumps(snap, sort_keys=True)
                if key != last:
                    last = key
                    self.publish(json.dumps(dict(snap, at=int(time.time())), separators=(",", ":")))
            except Exception as e:      # one bad record must not end the page
                traceback.print_exc()
                last = None
                self.publish(json.dumps({"error": f"{type(e).__name__}: {e}"}))
            time.sleep(self.tick)

    def publish(self, body: str):
        with self.cond:
            self.body = body
            self.seq += 1
            self.cond.notify_all()

    def join(self):
        with self.cond:
            self.clients += 1
            self.cond.notify_all()

    def leave(self):
        with self.cond:
            self.clients -= 1

    def after(self, seq: int, timeout: float) -> tuple[int, str]:
        """The newest body once it is newer than `seq`, or the same `seq`."""
        with self.cond:
            self.cond.wait_for(lambda: self.seq > seq, timeout)
            return self.seq, self.body


class Handler(BaseHTTPRequestHandler):
    server_version = "agents"
    sys_version = ""

    def log_message(self, *a):
        pass

    def allowed(self) -> bool:
        port, h = self.server.server_port, self.headers
        if h.get("Host", "").lower() not in (f"127.0.0.1:{port}", f"localhost:{port}"):
            return False
        followed_link = self.path == "/" and h.get("Sec-Fetch-Mode") == "navigate" and h.get("Sec-Fetch-Dest") == "document"
        return followed_link or h.get("Sec-Fetch-Site", "none") in ("none", "same-origin")

    def do_GET(self):
        path = self.path.split("?")[0]
        if not self.allowed():
            self.reply(403, b"This page is for this PC only. Open it by its own address.\n")
        elif path == "/":
            self.reply(200, PAGE.read_bytes(), "text/html; charset=utf-8")
        elif path == "/feed":
            self.feed()
        else:
            self.reply(404, b"Not found\n")

    def head(self, code: int, kind: str):
        self.send_response(code)
        self.send_header("Content-Type", kind)
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Content-Security-Policy", CSP)

    def reply(self, code: int, body: bytes, kind: str = "text/plain; charset=utf-8"):
        self.head(code, kind)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def feed(self):
        self.head(200, "text/event-stream")
        self.end_headers()
        hub = self.server.hub
        hub.join()
        try:
            # What the last page saw, at once, then the present.
            seq = max(0, hub.seq - 1)
            while True:
                new, body = hub.after(seq, KEEPALIVE_S)
                self.wfile.write(f"data: {body}\n\n".encode() if new > seq else b": still here\n\n")
                self.wfile.flush()
                seq = new
        except OSError:
            pass                # the page closed
        finally:
            hub.leave()


class Server(ThreadingHTTPServer):
    daemon_threads = True
    # On Windows this would let two copies share the port.
    allow_reuse_address = os.name != "nt"

    def __init__(self, port: int, hub: Hub):
        self.hub = hub
        super().__init__(("127.0.0.1", port), Handler)

    def server_bind(self):
        # HTTPServer's own looks the host name up, which can take seconds.
        socketserver.TCPServer.server_bind(self)
        self.server_name, self.server_port = "127.0.0.1", self.server_address[1]


def main() -> int:
    ap = argparse.ArgumentParser(description="A live page of the coding agents on this PC.")
    ap.add_argument("--port", type=int, default=PORT)
    ap.add_argument("--no-browser", action="store_true", help="do not open the page")
    args = ap.parse_args()
    hub = Hub()
    try:
        server = Server(args.port, hub)
    except OSError as e:
        print(f"Port {args.port} is not free ({e.strerror}). Is the page already running?\n"
              f"Open http://127.0.0.1:{args.port}/ or pick another with --port.", file=sys.stderr)
        return 1
    threading.Thread(target=hub.run, daemon=True).start()
    url = f"http://127.0.0.1:{server.server_port}/"
    print(f"Agents page: {url}\nCtrl+C stops it.", flush=True)
    if not args.no_browser:
        webbrowser.open(url)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    return 0


if __name__ == "__main__":
    sys.exit(main())
