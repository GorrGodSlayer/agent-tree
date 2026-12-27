"""The host: collects the reports of other machines and merges them into one tree."""
import gzip
import hashlib
import hmac
import json
import threading
import time

SILENT_AFTER = 30
FORGET_AFTER = 30 * 86400
MAX_CLOCK_DIFFERENCE = 300
SAVE_INTERVAL = 60
REPORT_INTERVAL = 5
REPORT_INTERVAL_WHILE_VIEWED = 2


class ReportError(Exception):
    def __init__(self, status, message):
        super().__init__(message)
        self.status = status


def sign(key, sent_at, body):
    return hmac.new(key.encode(), sent_at.encode() + b"\n" + body, hashlib.sha256).hexdigest()


def equal(a, b):
    return hmac.compare_digest(str(a).encode(), str(b).encode())


def is_sample(value):
    """Check a resource sample. It is missing in reports from machines that have none yet."""
    return value is None or (isinstance(value, dict) and isinstance(value.get("gpus"), list))


def read_report(body):
    try:
        report = json.loads(gzip.decompress(body))
        valid = (
            isinstance(report["id"], str)
            and isinstance(report["name"], str)
            and isinstance(report["now"], (int, float))
            and isinstance(report["claude"], list)
            and isinstance(report["models"], list)
            and isinstance(report["events"], dict)
            and is_sample(report.get("resources"))
        )
    except (ValueError, KeyError, TypeError, OSError, EOFError):
        valid = False
    if not valid:
        raise ReportError(
            400,
            "The report could not be read. Use the same version of Agent Tree on both machines.",
        )
    return report


class Host:
    def __init__(self, machine, key, store):
        self.machine = machine
        self.key = key
        self.store = store
        self.session_token = hmac.new(key.encode(), b"view", hashlib.sha256).hexdigest()
        self.lock = threading.Lock()
        self.reports = {}
        self.known = store.load("machines.json")
        self.saved_at = time.monotonic()
        self.wanted = {}
        self.viewed_at = None

    def receive(self, sent_at, signature, body):
        """Accept a signed report and return the reply. Raises ReportError if it is refused."""
        if not equal(signature, sign(self.key, sent_at, body)):
            raise ReportError(401, "The key does not match the host's key.")
        report = read_report(body)
        try:
            sent = float(sent_at)
        except ValueError:
            raise ReportError(400, "The report has no valid time.") from None
        if abs(time.time() - sent) > MAX_CLOCK_DIFFERENCE:
            raise ReportError(
                409,
                "This machine's clock and the host's differ by more than 5 minutes. "
                "Correct the time.",
            )
        machine_id = report["id"]
        if machine_id == self.machine.id:
            raise ReportError(409, "This is the host itself. It does not need to report.")

        now = time.monotonic()
        with self.lock:
            previous = self.reports.get(machine_id)
            if previous and sent <= previous["sent"]:
                raise ReportError(409, "This report was already received.")
            self.reports[machine_id] = {"sent": sent, "received": now, "report": report}
            self._remember(report, now)
            return self._reply(machine_id, now)

    def _remember(self, report, now):
        is_new = report["id"] not in self.known
        self.known[report["id"]] = {
            "name": report["name"][:80],
            "os": str(report.get("os"))[:20],
            "seen": time.time(),
        }
        if is_new or now - self.saved_at > SAVE_INTERVAL:
            self.saved_at = now
            self.store.save("machines.json", self.known)

    def _reply(self, machine_id, now):
        self.wanted = {key: asked for key, asked in self.wanted.items() if now - asked < 10}
        is_viewed = self.viewed_at is not None and now - self.viewed_at < 20
        return {
            "want": [node_id for owner, node_id in self.wanted if owner == machine_id],
            "every": REPORT_INTERVAL_WHILE_VIEWED if is_viewed else REPORT_INTERVAL,
        }

    def tree(self):
        own = {**self.machine.snapshot(), "online": True}
        now = time.monotonic()
        with self.lock:
            self.viewed_at = now
            self._forget_old_machines()
            others = [self._machine_entry(machine_id, now) for machine_id in self.known]
        others.sort(key=lambda machine: (not machine["online"], machine["name"].lower()))
        return {"machines": [own, *others]}

    def _forget_old_machines(self):
        oldest = time.time() - FORGET_AFTER
        self.known = {key: info for key, info in self.known.items() if info["seen"] > oldest}

    def _machine_entry(self, machine_id, now):
        info = self.known[machine_id]
        entry = {
            "id": machine_id,
            "name": info["name"],
            "os": info["os"],
            "online": False,
            "silent": time.time() - info["seen"],
            "now": time.time(),
            "resources": None,
            "claude": [],
            "models": [],
        }
        latest = self.reports.get(machine_id)
        if latest and now - latest["received"] < SILENT_AFTER:
            report = latest["report"]
            entry["online"] = True
            # Advance the machine's own clock by the age of its report.
            entry["now"] = report["now"] + now - latest["received"]
            entry["resources"] = report.get("resources")
            entry["claude"] = report["claude"]
            entry["models"] = report["models"]
        return entry

    def events(self, machine_id, node_id):
        """Return an agent's activity log, or None if the agent is unknown.

        The log of an agent on another machine is requested in the reply to that machine's next
        report. Until it arrives, "events" is None.
        """
        if machine_id == self.machine.id:
            events = self.machine.events(node_id)
            return None if events is None else {"events": events}
        now = time.monotonic()
        with self.lock:
            latest = self.reports.get(machine_id)
            if not latest or now - latest["received"] > SILENT_AFTER:
                return None
            self.wanted[(machine_id, node_id)] = now
            return {"events": latest["report"]["events"].get(node_id)}
