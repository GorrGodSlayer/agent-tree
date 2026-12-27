"""The activity of the machine this runs on."""
import sys
import threading
import time

from agenttree.models import model_tree

RESOURCE_HISTORY = "machine"


class Machine:
    def __init__(
        self, machine_id, name, claude, probe, recorder, resources, recorded_urls=(), hours=12
    ):
        self.id = machine_id
        self.name = name
        self.claude = claude
        self.probe = probe
        self.recorder = recorder
        self.resources = resources
        self.recorded_urls = set(recorded_urls)
        self.hours = hours
        self.lock = threading.Lock()
        self.latest = None
        self.latest_at = 0

    def snapshot(self):
        """Everything running here. Reused for a second when several callers ask at once."""
        with self.lock:
            if not self.latest or time.monotonic() - self.latest_at > 1:
                self.latest = self._take_snapshot()
                self.latest_at = time.monotonic()
            return self.latest

    def _take_snapshot(self):
        now = time.time()
        conversations = self.recorder.recent(now, self.hours)
        return {
            "id": self.id,
            "name": self.name,
            "os": sys.platform,
            "now": now,
            "resources": self.resources.latest(),
            "claude": self.claude.snapshot(now),
            "models": model_tree(self.probe.found, conversations, self.recorded_urls),
        }

    def events(self, node_id):
        """An agent's activity log, or this machine's resource history for the id "machine"."""
        if node_id == RESOURCE_HISTORY:
            return self.resources.recent()
        self.snapshot()
        with self.lock:
            events = self.recorder.events(node_id)
            return self.claude.events(node_id) if events is None else events
