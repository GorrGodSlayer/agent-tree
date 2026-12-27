"""Finds the Claude Code sessions and subagents of this machine.

Nothing here writes to the Claude folder. It holds:

    sessions/<pid>.json                              open sessions with their name and status
    projects/<project>/<session>.jsonl               transcripts
    projects/<project>/<session>/subagents/*.jsonl   subagent transcripts, each with a .meta.json
"""
import os
import queue
import threading
import time

from agenttree.system import process_alive, read_json
from agenttree.text import clean
from agenttree.transcript import Transcript

# Transcripts can reach hundreds of megabytes. The end is read first and the rest in a thread.
TAIL_BYTES = 4_000_000


def list_folder(path):
    try:
        return os.listdir(path)
    except OSError:
        return []


def first_line(text):
    return text.split("\n")[0]


class ClaudeSource:
    def __init__(self, folders, hours=12, tail=TAIL_BYTES):
        self.folders = folders
        self.max_age = hours * 3600
        self.tail = tail
        self.transcripts = {}
        self.used = set()
        self.by_node = {}
        self.history_queue = queue.Queue()
        self.queued = set()
        self.complete = {}
        threading.Thread(target=self._load_history, daemon=True).start()

    def snapshot(self, now=None):
        """Return one node per session, newest first, with subagents as children."""
        now = now or time.time()
        self.used = set()
        nodes = []
        by_node = {}
        for folder in self.folders:
            sessions = self._open_sessions(folder)
            paths = self._transcript_paths(folder)
            for session_id in set(sessions) | set(paths):
                session = sessions.get(session_id)
                path = paths.get(session_id)
                if session or self._is_recent_session(path, now):
                    nodes.append(self._session_node(session_id, session, path, now, by_node))
        self.by_node = by_node
        self.transcripts = {
            path: transcript for path, transcript in self.transcripts.items() if path in self.used
        }
        nodes.sort(
            key=lambda node: (node["started"] or node["last"] or 0, node["id"]), reverse=True
        )
        return nodes

    def events(self, node_id):
        transcript = self.by_node.get(node_id)
        return transcript.recent_events() if transcript else None

    def _load_history(self):
        while True:
            path = self.history_queue.get()
            transcript = Transcript(path)
            transcript.refresh()
            self.complete[path] = transcript

    def _follow(self, path, with_history=True):
        self.used.add(path)
        if path in self.complete:
            self.transcripts[path] = self.complete.pop(path)
            self.queued.discard(path)
        if path not in self.transcripts:
            try:
                self.transcripts[path] = Transcript(path, self.tail)
            except OSError:
                return Transcript("")
        transcript = self.transcripts[path]
        transcript.refresh()
        if transcript.partial and with_history and path not in self.queued:
            self.queued.add(path)
            self.history_queue.put(path)
        return transcript

    def _open_sessions(self, folder):
        sessions = {}
        folder = os.path.join(folder, "sessions")
        for name in list_folder(folder):
            if not name.endswith(".json"):
                continue
            session = read_json(os.path.join(folder, name))
            if not isinstance(session, dict) or not isinstance(session.get("pid"), int):
                continue
            session_id = session.get("sessionId")
            if not session_id or not process_alive(session["pid"], session.get("procStart")):
                continue
            other = sessions.get(session_id)
            if not other or (session.get("startedAt") or 0) > (other.get("startedAt") or 0):
                sessions[session_id] = session
        return sessions

    def _transcript_paths(self, folder):
        paths = {}
        projects = os.path.join(folder, "projects")
        for project in list_folder(projects):
            for name in list_folder(os.path.join(projects, project)):
                session_id, extension = os.path.splitext(name)
                if extension == ".jsonl":
                    paths[session_id] = os.path.join(projects, project, name)
        return paths

    def _is_recent_file(self, path, now):
        try:
            return now - os.stat(path).st_mtime < self.max_age
        except OSError:
            return False

    def _is_recent_session(self, path, now):
        # The file can be newer than its last message, so check both.
        if not self._is_recent_file(path, now):
            return False
        last = self._follow(path, with_history=False).last or 0
        return now - last <= self.max_age

    def _session_node(self, session_id, session, path, now, by_node):
        transcript = self._follow(path) if path else Transcript("")
        by_node[session_id] = transcript
        children = []
        if path:
            children = self._subagent_nodes(session_id, path, bool(session), now, by_node)

        status = self._session_status(session, transcript)
        session = session or {}
        activity = transcript.activity(status in ("working", "needs_you"))
        if status == "working" and transcript.turn_over:
            # The reply is finished, but work it started is still running.
            running = sum(child["status"] == "working" for child in children)
            agents = "1 agent" if running == 1 else f"{running} agents"
            activity["text"] = f"Waiting for {agents if running else 'background work'}"

        opened = session["startedAt"] / 1000 if session.get("startedAt") else None
        name = session.get("name") or transcript.title or first_line(transcript.prompt)
        return {
            "id": session_id,
            "kind": "session",
            "status": status,
            "name": clean(name or "Untitled session", 120),
            "doing": activity,
            "prompt": transcript.prompt,
            "step": transcript.current_step(),
            "model": transcript.model,
            "cwd": session.get("cwd") or transcript.cwd,
            "via": session.get("entrypoint") or "",
            "started": opened if transcript.partial else transcript.first or opened,
            "last": transcript.last or opened,
            "out": None if transcript.partial else transcript.output_tokens,
            "context": transcript.context_tokens,
            "children": children,
        }

    @staticmethod
    def _session_status(session, transcript):
        if not session:
            return "ended"
        status = session.get("status")
        if status == "waiting" or (transcript.is_asking() and status != "idle"):
            return "needs_you"
        return "working" if status == "busy" else "idle"

    def _subagent_nodes(self, session_id, path, session_open, now, by_node):
        nodes = {}
        parents = {}
        folder = os.path.join(os.path.splitext(path)[0], "subagents")
        for base, _, names in os.walk(folder):
            for name in names:
                stem, extension = os.path.splitext(name)
                file = os.path.join(base, name)
                if not stem.startswith("agent-") or extension != ".jsonl":
                    continue
                if not self._is_recent_file(file, now):
                    continue
                agent_id = stem[len("agent-") :]
                details = read_json(os.path.join(base, f"{stem}.meta.json")) or {}
                transcript = self._follow(file)
                node = self._subagent_node(session_id, agent_id, details, transcript, session_open)
                by_node[node["id"]] = transcript
                nodes[agent_id] = node
                parents[agent_id] = details.get("parentAgentId")

        top_level = []
        # The id keeps the order fixed for agents that started together.
        for agent_id in sorted(nodes, key=lambda key: (nodes[key]["started"] or 0, key)):
            node = nodes[agent_id]
            parent = nodes.get(parents[agent_id])
            siblings = parent["children"] if parent else top_level
            siblings.append(node)
        return top_level

    @staticmethod
    def _subagent_node(session_id, agent_id, details, transcript, session_open):
        if details.get("finished") or transcript.turn_over:
            status = "done"
        else:
            status = "working" if session_open else "ended"
        name = details.get("description") or first_line(transcript.prompt) or "Subagent"
        return {
            "id": f"{session_id}/{agent_id}",
            "kind": "subagent",
            "status": status,
            "name": clean(name, 120),
            "doing": transcript.activity(status == "working"),
            "prompt": transcript.prompt,
            "step": transcript.current_step(),
            "model": transcript.model or details.get("model") or "",
            "cwd": transcript.cwd,
            "via": details.get("agentType") or "",
            "started": None if transcript.partial else transcript.first,
            "last": transcript.last,
            "out": None if transcript.partial else transcript.output_tokens,
            "context": transcript.context_tokens,
            "children": [],
        }
