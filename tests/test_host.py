import gzip
import http.client
import json
import os
import time
import unittest
from http.server import BaseHTTPRequestHandler

from agenttree.claude import ClaudeSource
from agenttree.host import Host, ReportError, sign
from agenttree.machine import Machine
from agenttree.models import Probe, probe_ollama
from agenttree.recorder import Recorder
from agenttree.reporter import Refused, Reporter
from agenttree.resources import ResourceMonitor
from agenttree.settings import Store
from agenttree.web import (
    FILES,
    WEB_FOLDER,
    network_address,
    port_in_use,
    serve,
    web_handler,
)
from support import TestCase, request, user_row

KEY = "right-key"


class JsonServer(BaseHTTPRequestHandler):
    """Some other program that answers with JSON."""

    def log_message(self, *args):
        pass

    def do_POST(self):
        self.send_response(200)
        self.end_headers()
        self.wfile.write(b'{"ok": true}')


class HostTest(TestCase):
    """Runs a real host and real reporters over HTTP."""

    def setUp(self):
        self.machine = self.make_machine("desk")
        self.store = Store(self.temporary_folder())
        self.start_host()

    def start_host(self):
        self.host = Host(self.machine, KEY, self.store)
        self.port = self.start_server(web_handler(self.host)).server_port
        self.url = f"http://127.0.0.1:{self.port}"

    def make_machine(self, name):
        folder = self.temporary_folder()
        project = os.path.join(folder, "projects", "demo")
        os.makedirs(project)
        with open(os.path.join(project, f"{name}-task.jsonl"), "w") as file:
            file.write(json.dumps(user_row(f"Work on {name}", 5)) + "\n")
        probe = Probe({"http://127.0.0.1:9": probe_ollama})
        claude = ClaudeSource([folder])
        return Machine(f"id-{name}", name, claude, probe, Recorder(), ResourceMonitor())

    def reporter(self, name, key=KEY):
        return Reporter(self.make_machine(name), self.url, key)

    def sign_in(self):
        connection = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        connection.request("POST", "/api/login", json.dumps({"key": KEY}))
        response = connection.getresponse()
        response.read()
        connection.close()
        return {"Cookie": response.getheader("Set-Cookie").split(";")[0]}

    def get(self, path):
        status, data = request(self.port, "GET", path, headers=self.sign_in())
        return status, json.loads(data)

    def machines(self):
        _, tree = self.get("/api/tree")
        return {machine["name"]: machine for machine in tree["machines"]}

    def test_machines_report_to_the_host(self):
        for name in ("lab", "attic"):
            self.assertEqual(self.reporter(name).send()["want"], [])
        machines = self.machines()
        self.assertEqual(list(machines), ["desk", "attic", "lab"])
        for name, machine in machines.items():
            self.assertTrue(machine["online"])
            self.assertEqual(machine["claude"][0]["prompt"], f"Work on {name}")

    def test_activity_log_comes_with_the_next_report(self):
        reporter = self.reporter("lab")
        reporter.send()
        path = "/api/events?machine=id-lab&id=lab-task"
        self.assertEqual(self.get(path), (200, {"events": None}))
        wanted = reporter.send()["want"]
        self.assertEqual(wanted, ["lab-task"])
        reporter.send(wanted)
        _, log = self.get(path)
        self.assertEqual(log["events"][0]["text"], "Work on lab")

    def test_resources_of_every_machine(self):
        lab = self.make_machine("lab")
        for machine in (self.machine, lab):
            machine.resources.sample()
        reporter = Reporter(lab, self.url, KEY)
        reporter.send()
        machines = self.machines()
        self.assertEqual(machines["desk"]["resources"], self.machine.resources.latest())
        self.assertEqual(machines["lab"]["resources"], lab.resources.latest())

        path = "/api/events?machine=id-lab&id=machine"
        self.assertEqual(self.get(path), (200, {"events": None}))
        reporter.send(reporter.send()["want"])
        self.assertEqual(self.get(path), (200, {"events": lab.resources.recent()}))

    def test_activity_log_of_the_host(self):
        _, log = self.get("/api/events?machine=id-desk&id=desk-task")
        self.assertEqual(log["events"][0]["text"], "Work on desk")

    def test_activity_log_of_an_unknown_agent(self):
        for path in ("/api/events?machine=none&id=x", "/api/events?machine=id-desk&id=x"):
            self.assertEqual(self.get(path)[0], 404)

    def test_wrong_key_is_refused(self):
        with self.assertRaisesRegex(Refused, "key does not match"):
            self.reporter("lab", key="wrong-key").send()
        self.assertEqual(list(self.machines()), ["desk"])

    def test_forged_and_broken_reports_are_refused(self):
        report = {**self.make_machine("lab").snapshot(), "events": {}}
        body = gzip.compress(json.dumps(report).encode())
        sent_at = repr(time.time())
        signature = sign(KEY, sent_at, body)

        def status(sent_at, body, signature=None):
            try:
                self.host.receive(sent_at, signature or sign(KEY, sent_at, body), body)
            except ReportError as error:
                return error.status
            return 200

        self.assertEqual(status(sent_at, body + b"x", signature), 401)
        self.assertEqual(status(repr(time.time() + 9), body, signature), 401)
        self.assertEqual(status(sent_at, body), 200)
        self.assertEqual(status(sent_at, body), 409)
        self.assertEqual(status(repr(time.time() - 3600), body), 409)
        self.assertEqual(status("yesterday", body), 400)
        for broken in (b"junk", gzip.compress(b"[]"), gzip.compress(b'{"id": 1}')):
            self.assertEqual(status(repr(time.time()), broken), 400)

        # Reports without resources come from older versions and are accepted.
        samples = ((None, 200), ({"gpus": []}, 200), ({}, 400), ([], 400))
        for seconds, (resources, expected) in enumerate(samples, 1):
            body = gzip.compress(json.dumps({**report, "resources": resources}).encode())
            self.assertEqual(status(repr(time.time() + seconds), body), expected)

    def test_host_cannot_report_to_itself(self):
        with self.assertRaisesRegex(Refused, "host itself"):
            Reporter(self.machine, self.url, KEY).send()

    def test_reporting_to_another_program(self):
        port = self.start_server(JsonServer).server_port
        with self.assertRaisesRegex(Refused, "not an Agent Tree host"):
            Reporter(self.machine, f"http://127.0.0.1:{port}", KEY).send()

    def test_page_loads_without_signing_in(self):
        for path, (name, _) in FILES.items():
            status, data = request(self.port, "GET", path)
            self.assertEqual(status, 200)
            with open(os.path.join(WEB_FOLDER, name), "rb") as file:
                self.assertEqual(data, file.read())
        self.assertEqual(sorted(os.listdir(WEB_FOLDER)), sorted(name for name, _ in FILES.values()))

    def test_data_needs_signing_in(self):
        for cookie in ("", "agent_tree=guess", f"agent_tree={KEY}"):
            for path in ("/api/tree", "/api/events?machine=id-desk&id=desk-task"):
                status, _ = request(self.port, "GET", path, headers={"Cookie": cookie})
                self.assertEqual(status, 401)
        for body in ({"key": "wrong"}, ["odd"]):
            self.assertEqual(request(self.port, "POST", "/api/login", body)[0], 401)
        self.assertEqual(self.get("/api/tree")[0], 200)

    def test_silent_machine_is_remembered_after_a_restart(self):
        self.reporter("lab").send()
        self.host.reports["id-lab"]["received"] -= 60
        lab = self.machines()["lab"]
        self.assertFalse(lab["online"])
        self.assertEqual(lab["claude"], [])

        self.start_host()
        self.assertFalse(self.machines()["lab"]["online"])
        self.reporter("lab").send()
        self.assertTrue(self.machines()["lab"]["online"])

    def test_oversized_and_unknown_requests(self):
        too_large = {"Content-Length": "99999999"}
        self.assertEqual(request(self.port, "POST", "/api/report", headers=too_large)[0], 413)
        self.assertEqual(request(self.port, "GET", "/../settings.json")[0], 404)
        self.assertEqual(request(self.port, "POST", "/api/other", {})[0], 404)

    def test_port_cannot_be_shared(self):
        everywhere = self.start_server(BaseHTTPRequestHandler, address="").server_port
        for port in (self.port, everywhere):
            for address in ("127.0.0.1", ""):
                with self.subTest(port=port, address=address), self.assertRaises(OSError):
                    serve(address, port, BaseHTTPRequestHandler)
            self.assertTrue(port_in_use(port))
        self.assertFalse(port_in_use(0))

    def test_host_answers_on_every_address(self):
        port = self.start_server(web_handler(self.host), address="").server_port
        for address in ("127.0.0.1", "localhost", network_address()):
            connection = http.client.HTTPConnection(address, port, timeout=10)
            connection.request("GET", "/")
            self.assertEqual(connection.getresponse().status, 200, address)
            connection.close()


if __name__ == "__main__":
    unittest.main()
