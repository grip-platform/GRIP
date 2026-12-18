"""Read-only loopback HTTP server for the work board."""

import hashlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import os
import socket
import threading
import time

ALLOWED_HOSTS = ("127.0.0.1", "::1", "localhost")
PING_S = 15.0
SECURITY_HEADERS = (
    ("Cache-Control", "no-store"),
    ("X-Content-Type-Options", "nosniff"),
    ("Referrer-Policy", "no-referrer"),
)


def read_board_file(directory, name) -> bytes | None:
    try:
        root = os.path.realpath(directory)
        real = os.path.realpath(os.path.join(root, name))
        if os.path.commonpath([root, real]) != root or not os.path.isfile(real):
            return None
        with open(real, "rb") as source:
            return source.read()
    except (OSError, ValueError):
        return None


def board_digest(directory) -> str | None:
    data = read_board_file(directory, "board.json")
    return None if data is None else hashlib.sha256(data).hexdigest()


def events_loop(write, digest, stop, poll_s=1.0, ping_s=PING_S, clock=time.monotonic, sleep=None):
    """Stream changes after the initial snapshot, with periodic SSE comments."""
    try:
        if sleep is None:
            sleep = stop.wait
        last = digest()
        last_ping = clock()
        while not stop.is_set():
            sleep(poll_s)
            if stop.is_set():
                break
            current = digest()
            if current != last:
                last = current
                if current is not None:
                    write(b"event: board\ndata: " + current.encode() + b"\n\n")
            now = clock()
            if now - last_ping >= ping_s:
                write(b": ping\n\n")
                last_ping = now
    except (OSError, ValueError):
        return


def make_handler(directory, port, poll_s=1.0, stop=None, clock=time.monotonic, sleep=None):
    class BoardHandler(BaseHTTPRequestHandler):
        board_directory = directory
        board_port = port
        stop_event = threading.Event() if stop is None else stop

        def log_message(self, format, *args):
            pass

        def end_headers(self):
            for name, value in SECURITY_HEADERS:
                self.send_header(name, value)
            super().end_headers()

        def parse_request(self):
            if not super().parse_request():
                return False
            hosts = self.headers.get_all("Host", [])
            allowed = (f"127.0.0.1:{self.board_port}", f"localhost:{self.board_port}",
                       f"[::1]:{self.board_port}")
            if len(hosts) != 1 or hosts[0].strip().lower() not in allowed:
                self.send_error(403)
                return False
            if self.command not in ("GET", "HEAD"):
                self.send_error(405)
                return False
            return True

        def do_GET(self):
            self._dispatch()

        def do_HEAD(self):
            self._dispatch()

        def _dispatch(self):
            path = self.path.partition("?")[0].partition("#")[0]
            if ".." in path:
                self.send_error(404)
                return
            if path == "/events":
                self._events()
                return
            if path == "/":
                data = read_board_file(self.board_directory, "board.html")
                mime = "text/html; charset=utf-8"
            elif path == "/board.json":
                data = read_board_file(self.board_directory, "board.json")
                mime = "application/json"
            else:
                self.send_error(404)
                return
            if data is None:
                self.send_error(404)
                return
            self.send_response(200)
            self.send_header("Content-Type", mime)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            if self.command == "GET":
                self.wfile.write(data)

        def _events(self):
            def write(data):
                self.wfile.write(data)
                self.wfile.flush()

            self.close_connection = True
            try:
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.send_header("Connection", "close")
                self.end_headers()
                self.wfile.flush()
                if self.command == "HEAD":
                    return
                events_loop(
                    write, lambda: board_digest(self.board_directory), self.stop_event,
                    poll_s=self.poll_s, clock=self.clock, sleep=self.sleep,
                )
            except (OSError, ValueError):
                return

    BoardHandler.poll_s = poll_s
    BoardHandler.clock = staticmethod(clock)
    BoardHandler.sleep = None if sleep is None else staticmethod(sleep)
    return BoardHandler


def make_server(directory, host="127.0.0.1", port=9111, poll_s=1.0):
    if host not in ALLOWED_HOSTS:
        raise ValueError("Board server requires a loopback host")
    stop = threading.Event()
    handler = make_handler(directory, port, poll_s, stop)

    class BoardServer(ThreadingHTTPServer):
        daemon_threads = True
        address_family = socket.AF_INET6 if host == "::1" else socket.AF_INET

        def shutdown(self):
            stop.set()
            super().shutdown()

        def server_close(self):
            stop.set()
            super().server_close()

    server = BoardServer((host, port), handler)
    handler.board_port = server.server_address[1]
    return server
