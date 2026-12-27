"""A proxy that passes requests to a model server unchanged and shows them to the recorder."""
import http.client
import json
import select
import socket
import threading
import urllib.parse
from http.server import BaseHTTPRequestHandler

# Headers that belong to one connection, plus those the proxy sets itself.
CONNECTION_HEADERS = {
    "accept-encoding",
    "connection",
    "content-length",
    "host",
    "keep-alive",
    "proxy-connection",
    "te",
    "trailer",
    "transfer-encoding",
    "upgrade",
}


def from_this_machine(handler):
    """Allow local programs only.

    Checking the Host header stops web pages that point their own domain at 127.0.0.1.
    """
    host = urllib.parse.urlsplit("//" + (handler.headers.get("Host") or "")).hostname
    return handler.client_address[0] == "127.0.0.1" and host in ("localhost", "127.0.0.1")


def proxy_handler(upstream, recorder):
    parts = urllib.parse.urlsplit(upstream)
    if parts.scheme == "https":
        connection_class = http.client.HTTPSConnection
    else:
        connection_class = http.client.HTTPConnection

    class ProxyHandler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *args):
            pass

        def handle_request(self):
            self.close_connection = True
            if not from_this_machine(self):
                self.send_problem(403, "Only programs on this machine can use this proxy.")
                return
            body = self.read_body()
            exchange = recorder.begin(upstream, self.headers, self.path, body)
            problem = ""
            try:
                problem = self.forward(body, exchange)
            except OSError:
                problem = "The agent disconnected."
            finally:
                if exchange:
                    exchange.finish(problem)

        do_GET = handle_request
        do_POST = handle_request
        do_PUT = handle_request
        do_PATCH = handle_request
        do_DELETE = handle_request
        do_HEAD = handle_request
        do_OPTIONS = handle_request

        def forward(self, body, exchange):
            """Send the request on and relay the reply. Returns a description of any problem."""
            headers = {
                name: value
                for name, value in self.headers.items()
                if name.lower() not in CONNECTION_HEADERS
            }
            headers["Host"] = parts.netloc
            headers["Accept-Encoding"] = "identity"
            connection = connection_class(parts.hostname, parts.port)
            finished = threading.Event()
            try:
                try:
                    connection.connect()
                    threading.Thread(
                        target=self.watch_agent, args=(connection.sock, finished), daemon=True
                    ).start()
                    connection.request(self.command, self.path, body or None, headers)
                    response = connection.getresponse()
                except (OSError, http.client.HTTPException) as error:
                    problem = f"{upstream} did not answer ({type(error).__name__})."
                    self.send_problem(502, problem)
                    return problem
                problem = ""
                if response.status >= 400:
                    problem = f"The model server answered with error {response.status}."
                try:
                    self.relay(response, exchange)
                except (OSError, http.client.HTTPException):
                    return problem or "The connection closed before the reply was complete."
                return problem
            finally:
                finished.set()
                connection.close()

        def watch_agent(self, upstream_socket, finished):
            """Close the upstream connection if the agent leaves, so the model stops generating."""
            while not finished.is_set():
                try:
                    readable, _, _ = select.select([self.connection], [], [], 0.5)
                    if not readable:
                        continue
                    agent_left = self.connection.recv(1, socket.MSG_PEEK) == b""
                    if agent_left and not finished.is_set():
                        upstream_socket.shutdown(socket.SHUT_RDWR)
                    return
                except (OSError, ValueError):
                    return

        def read_body(self):
            if "chunked" not in (self.headers.get("Transfer-Encoding") or "").lower():
                return self.rfile.read(int(self.headers.get("Content-Length") or 0))
            body = b""
            while True:
                size = int(self.rfile.readline().split(b";")[0], 16)
                body += self.rfile.read(size)
                self.rfile.readline()
                if size == 0:
                    return body

        def relay(self, response, exchange):
            length = response.getheader("Content-Length")
            has_body = self.command != "HEAD" and response.status not in (204, 304)
            chunked = length is None and has_body

            self.send_response(response.status)
            for name, value in response.getheaders():
                if name.lower() not in CONNECTION_HEADERS | {"date", "server"}:
                    self.send_header(name, value)
            if length is not None:
                self.send_header("Content-Length", length)
            if chunked:
                self.send_header("Transfer-Encoding", "chunked")
            self.send_header("Connection", "close")
            self.end_headers()

            while has_body:
                chunk = response.read1(65536)
                if not chunk:
                    break
                if chunked:
                    self.wfile.write(b"%x\r\n%s\r\n" % (len(chunk), chunk))
                else:
                    self.wfile.write(chunk)
                if exchange:
                    exchange.feed(chunk)
            if chunked:
                self.wfile.write(b"0\r\n\r\n")

        def send_problem(self, status, message):
            body = json.dumps({"error": message}).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Connection", "close")
            self.end_headers()
            self.wfile.write(body)

    return ProxyHandler
