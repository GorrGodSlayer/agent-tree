"""The host's web server: the page, its data and the endpoint for reports."""
import errno
import http.cookies
import json
import os
import socket
import socketserver
import sys
import threading
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from agenttree.host import ReportError, equal
from agenttree.system import WINDOWS

WEB_FOLDER = os.path.join(os.path.dirname(os.path.abspath(__file__)), "web")
FILES = {
    "/": ("index.html", "text/html"),
    "/app.js": ("app.js", "text/javascript"),
    "/common.js": ("common.js", "text/javascript"),
    "/usage.js": ("usage.js", "text/javascript"),
    "/style.css": ("style.css", "text/css"),
}
MAX_BODY = 8_000_000
COOKIE = "agent_tree"
COOKIE_ATTRIBUTES = "Path=/; Max-Age=31536000; HttpOnly; SameSite=Strict"
CONTENT_SECURITY_POLICY = "; ".join(
    [
        "default-src 'none'",
        "script-src 'self'",
        "style-src 'self'",
        "connect-src 'self'",
        "img-src data:",
        "form-action 'self'",
        "base-uri 'none'",
        "frame-ancestors 'none'",
    ]
)
SECURITY_HEADERS = {
    "Cache-Control": "no-store",
    "Content-Security-Policy": CONTENT_SECURITY_POLICY,
    "Referrer-Policy": "no-referrer",
    "X-Content-Type-Options": "nosniff",
}


def web_handler(host):
    class WebHandler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"
        timeout = 30

        def log_message(self, *args):
            pass

        def do_GET(self):
            url = urllib.parse.urlsplit(self.path)
            if url.path in FILES:
                self.send_file(*FILES[url.path])
            elif url.path not in ("/api/tree", "/api/events"):
                self.send_json(404, {"error": "Not found"})
            elif not self.is_signed_in():
                # Also required on this machine: behind a reverse proxy, every visitor looks local.
                self.send_json(401, {"error": "Sign in first."})
            elif url.path == "/api/tree":
                self.send_json(200, host.tree())
            else:
                query = dict(urllib.parse.parse_qsl(url.query))
                events = host.events(query.get("machine", ""), query.get("id", ""))
                if events:
                    self.send_json(200, events)
                else:
                    self.send_json(404, {"error": "That agent is no longer listed."})

        def do_POST(self):
            try:
                length = int(self.headers.get("Content-Length") or 0)
            except ValueError:
                length = -1
            if not 0 <= length <= MAX_BODY:
                self.close_connection = True
                self.send_json(413, {"error": "Too large"})
                return
            body = self.rfile.read(length)
            if self.path == "/api/report":
                self.receive_report(body)
            elif self.path == "/api/login":
                self.sign_in(body)
            else:
                self.send_json(404, {"error": "Not found"})

        def receive_report(self, body):
            sent_at = self.headers.get("X-Report-Time") or ""
            signature = self.headers.get("X-Report-Signature") or ""
            try:
                self.send_json(200, host.receive(sent_at, signature, body))
            except ReportError as error:
                self.send_json(error.status, {"error": str(error)})

        def sign_in(self, body):
            try:
                key = json.loads(body)["key"]
            except (ValueError, KeyError, TypeError):
                key = ""
            if equal(key, host.key):
                cookie = f"{COOKIE}={host.session_token}; {COOKIE_ATTRIBUTES}"
                self.send_json(200, {}, {"Set-Cookie": cookie})
            else:
                self.send_json(401, {"error": "That key is not right."})

        def is_signed_in(self):
            try:
                cookies = http.cookies.SimpleCookie(self.headers.get("Cookie") or "")
            except http.cookies.CookieError:
                return False
            return COOKIE in cookies and equal(cookies[COOKIE].value, host.session_token)

        def send_file(self, name, content_type):
            with open(os.path.join(WEB_FOLDER, name), "rb") as file:
                self.send_body(200, file.read(), content_type)

        def send_json(self, status, value, headers=None):
            self.send_body(status, json.dumps(value).encode(), "application/json", headers)

        def send_body(self, status, body, content_type, headers=None):
            self.send_response(status)
            self.send_header("Content-Type", f"{content_type}; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            for name, value in {**SECURITY_HEADERS, **(headers or {})}.items():
                self.send_header(name, value)
            self.end_headers()
            self.wfile.write(body)

    return WebHandler


class Server(ThreadingHTTPServer):
    daemon_threads = True
    # On Windows, address reuse would let two copies share one port.
    allow_reuse_address = not WINDOWS

    def __init__(self, address, port, handler):
        """An empty address listens on every IPv4 and IPv6 address of this machine."""
        if not address and socket.has_dualstack_ipv6():
            self.address_family = socket.AF_INET6
            address = "::"
        super().__init__((address, port), handler)

    def server_bind(self):
        # With address reuse, macOS lets one copy listen on 127.0.0.1 and another on all addresses.
        if sys.platform == "darwin" and accepts_connections(self.server_address[1]):
            raise OSError(errno.EADDRINUSE, os.strerror(errno.EADDRINUSE))
        if WINDOWS:
            self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        if self.address_family == socket.AF_INET6:
            self.socket.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 0)
        # HTTPServer.server_bind also does a reverse DNS lookup, which can take seconds.
        socketserver.TCPServer.server_bind(self)
        self.server_name, self.server_port = self.server_address[:2]

    def handle_error(self, request, client_address):
        pass  # Browsers often close connections early.


def serve(address, port, handler):
    server = Server(address, port, handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server


def accepts_connections(port):
    """Check for a server on this port of this machine. Port 0 stands for any free port."""
    if not port:
        return False
    try:
        socket.create_connection(("127.0.0.1", port), timeout=1).close()
    except OSError:
        return False
    return True


def port_in_use(port):
    try:
        Server("", port, BaseHTTPRequestHandler).server_close()
    except OSError:
        return True
    return False


def network_address():
    """This machine's address on its main network."""
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as probe:
        try:
            # Connecting a UDP socket picks a network interface without sending anything.
            probe.connect(("192.0.2.1", 9))
            return probe.getsockname()[0]
        except OSError:
            return "127.0.0.1"
