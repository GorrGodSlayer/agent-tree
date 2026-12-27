"""Sends this machine's activity to the host."""
import gzip
import http.client
import json
import time
import urllib.parse

from agenttree.host import sign
from agenttree.system import say

RETRY_AFTER_REFUSAL = 30
MAX_RETRY_DELAY = 30


class Refused(Exception):
    """The host answered but did not accept the report."""


class Reporter:
    def __init__(self, machine, url, key):
        self.machine = machine
        self.url = url
        self.key = key

    def send(self, wanted=()):
        """Send one report, including the activity logs the host asked for."""
        events = {node_id: self.machine.events(node_id) or [] for node_id in wanted}
        report = {**self.machine.snapshot(), "events": events}
        body = gzip.compress(json.dumps(report).encode(), compresslevel=5)
        status, data = self._post(body)
        try:
            reply = json.loads(data)
        except ValueError:
            reply = None
        if isinstance(reply, dict) and status != 200 and "error" in reply:
            raise Refused(reply["error"])
        if not isinstance(reply, dict) or not {"want", "every"} <= reply.keys():
            raise Refused(f"{self.url} answered, but it is not an Agent Tree host.")
        return reply

    def _post(self, body):
        parts = urllib.parse.urlsplit(self.url)
        if parts.scheme == "https":
            connection_class = http.client.HTTPSConnection
        else:
            connection_class = http.client.HTTPConnection
        sent_at = repr(time.time())
        headers = {
            "Content-Type": "application/gzip",
            "X-Report-Time": sent_at,
            "X-Report-Signature": sign(self.key, sent_at, body),
        }
        connection = connection_class(parts.hostname, parts.port, timeout=10)
        try:
            connection.request("POST", parts.path.rstrip("/") + "/api/report", body, headers)
            response = connection.getresponse()
            return response.status, response.read()
        finally:
            connection.close()

    def run(self):
        wanted = []
        delay = 0
        previous_state = None
        while True:
            try:
                reply = self.send(wanted)
                new_requests = set(reply["want"]) - set(wanted)
                wanted = reply["want"]
                delay = 0.1 if new_requests else reply["every"]
                state = "connected"
                message = f"Reporting to {self.url}"
            except Refused as error:
                delay = RETRY_AFTER_REFUSAL
                state = str(error)
                message = f"The host refused this machine: {error} Retrying every {delay} seconds."
            except (OSError, http.client.HTTPException) as error:
                delay = min(MAX_RETRY_DELAY, max(2, delay * 2))
                state = "unreachable"
                reason = error or type(error).__name__
                message = f"Can't reach {self.url} ({reason}). Still trying."
            if state != previous_state:
                say(message)
                previous_state = state
            time.sleep(delay)
