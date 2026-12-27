"""Reads Claude Code transcripts: one .jsonl file per session or subagent."""
import datetime
import json
import os
import re
from collections import deque
from dataclasses import dataclass
from typing import Optional

from agenttree.system import open_shared
from agenttree.text import clean

# Frequent, bulky rows without anything to show. Skipping them avoids parsing the JSON.
SKIPPED_ROWS = (
    b'"type":"api-request',
    b'"type":"data-flow',
    b'"type":"file-history',
    b'"type":"tools-used',
    b'"type":"last-prompt',
)
QUESTION_TOOLS = {"AskUserQuestion", "ExitPlanMode"}
PLAN_TOOLS = {"TodoWrite", "mcp__ccd_turn__update_plan"}
FINAL_STOP_REASONS = {"end_turn", "stop_sequence", "refusal"}
INPUT_TOKEN_FIELDS = ("input_tokens", "cache_read_input_tokens", "cache_creation_input_tokens")
MCP_TEXT_FIELDS = (
    "description",
    "action_summary",
    "query",
    "title",
    "name",
    "summary",
    "url",
    "action",
    "prompt",
    "text",
)
UUID = re.compile(r"[0-9a-f-]{36}")
MARKDOWN = re.compile(r"\*\*|`|^#+ ")


@dataclass
class PendingCall:
    """A tool call that has not returned yet."""

    event: dict
    tool: str
    message_id: Optional[str]


def parse_time(value):
    try:
        return datetime.datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp()
    except (AttributeError, ValueError):
        return None


def describe_tool(name, arguments):
    """Return a label, a short description and the full input of a tool call."""
    if not isinstance(arguments, dict):
        arguments = {}

    def first(*keys):
        for key in keys:
            value = arguments.get(key)
            if isinstance(value, (str, int)) and value != "":
                return str(value)
        return ""

    label, full = name, ""
    if name in ("Bash", "PowerShell"):
        summary = first("description", "command")
        full = first("command")
    elif name in ("Read", "Edit", "Write", "NotebookEdit"):
        full = first("file_path", "notebook_path")
        summary = re.split(r"[\\/]", full)[-1]
    elif name in ("Agent", "Task"):
        label = "Agent"
        summary = first("description")
        full = first("prompt")
    elif name == "AskUserQuestion":
        label = "Question"
        questions = [
            question.get("question") or ""
            for question in arguments.get("questions") or []
            if isinstance(question, dict)
        ]
        summary = questions[0] if questions else ""
        full = "\n".join(questions[1:])
    elif name in PLAN_TOOLS:
        label = "Plan"
        summary = "Updated the steps"
    elif name.startswith("mcp__"):
        server, _, tool = name[len("mcp__") :].partition("__")
        label = tool.replace("_", " ")
        if not UUID.fullmatch(server):
            label = f"{server.replace('_', ' ')}: {label}"
        summary = first(*MCP_TEXT_FIELDS)
        full = first("code", "command", "text")
    else:
        summary = first(
            "description", "query", "pattern", "url", "skill", "summary", "subject", "prompt"
        )
    return label, clean(summary, 200), clean(full, 1200)


class Transcript:
    """Follows one transcript, reading only what was added since the last refresh."""

    def __init__(self, path, tail=None):
        self.path = path
        self._reset()
        # True when reading started near the end, so the totals are still unknown.
        self.partial = False
        if path and tail:
            self._skip_to_tail(tail)

    def _reset(self):
        self.offset = 0
        self.first = None
        self.last = None
        self.model = ""
        self.title = ""
        self.prompt = ""
        self.reply = ""
        self.cwd = ""
        self.message_id = None
        self.message_tokens = 0
        self.output_tokens = 0
        self.context_tokens = 0
        self.turn_over = False
        self.pending = {}
        self.plan = []
        self.events = deque(maxlen=120)

    def _skip_to_tail(self, tail):
        size = os.path.getsize(self.path)
        if size <= tail:
            return
        with open_shared(self.path) as file:
            file.seek(size - tail)
            file.readline()
            self.offset = file.tell()
        self.partial = True

    def refresh(self):
        try:
            size = os.stat(self.path).st_size
            if size == self.offset:
                return
            if size < self.offset:
                self._reset()
                self.partial = False
            with open_shared(self.path) as file:
                file.seek(self.offset)
                for line in file:
                    if not line.endswith(b"\n"):
                        break  # still being written
                    self.offset += len(line)
                    self._read_line(line)
        except OSError:
            pass

    def _read_line(self, line):
        start = line[:300]
        if any(kind in start for kind in SKIPPED_ROWS):
            return
        try:
            self._read_row(json.loads(line))
        except (ValueError, TypeError, AttributeError, KeyError):
            pass  # The format is undocumented, so unknown rows are expected.

    def _read_row(self, row):
        kind = row.get("type")
        time = parse_time(row.get("timestamp"))
        if kind in ("assistant", "user") and time:
            self.first = self.first or time
            self.last = time
            self.cwd = row.get("cwd") or self.cwd

        if kind == "assistant":
            self._read_assistant(row, time)
        elif kind == "user":
            self._read_user(row, time)
        elif kind == "call-started" and row.get("toolUseId"):
            self._start_tool(row["toolUseId"], row.get("name", ""), row.get("input"), time)
        elif kind == "custom-title":
            self.title = row.get("customTitle") or self.title
        elif kind == "ai-title":
            self.title = self.title or row.get("aiTitle") or ""
        elif kind == "system" and row.get("subtype") == "compact_boundary":
            self._add_event(time, "note", "Older context was summarized to free space")

    def _add_event(self, time, kind, text, **extra):
        event = {"t": time, "kind": kind, "text": text, **extra}
        self.events.append(event)
        return event

    def _read_assistant(self, row, time):
        message = row["message"]
        message_id = message.get("id")
        if message_id != self.message_id:
            # A new message means that the calls of earlier messages have returned.
            self.pending = {
                call_id: call for call_id, call in self.pending.items() if call.message_id is None
            }
            self.message_id = message_id
            self.message_tokens = 0
        model = message.get("model") or ""
        if model and not model.startswith("<"):
            self.model = model
        self._count_tokens(message.get("usage") or {})

        self.turn_over = message.get("stop_reason") in FINAL_STOP_REASONS
        for block in message.get("content") or []:
            if block.get("type") == "text" and block.get("text", "").strip():
                self.reply = clean(block["text"], 1500)
                kind = "error" if row.get("isApiErrorMessage") else "say"
                self._add_event(time, kind, self.reply)
            elif block.get("type") == "tool_use":
                self._start_tool(block["id"], block["name"], block.get("input"), time, message_id)
        if self.turn_over:
            self.pending.clear()

    def _count_tokens(self, usage):
        # A message can span several rows, each repeating the usage so far.
        tokens = usage.get("output_tokens")
        if not tokens:
            return
        self.output_tokens += tokens - self.message_tokens
        self.message_tokens = tokens
        self.context_tokens = sum(usage.get(field) or 0 for field in INPUT_TOKEN_FIELDS)

    def _start_tool(self, call_id, name, arguments, time, message_id=None):
        if call_id in self.pending:
            call = self.pending[call_id]
            call.message_id = message_id or call.message_id
            return
        if any(event.get("id") == call_id for event in self.events):
            return
        if name in PLAN_TOOLS:
            self._update_plan(arguments or {})
        label, summary, full = describe_tool(name, arguments)
        event = self._add_event(time, "tool", summary, tool=label, more=full, id=call_id)
        self.pending[call_id] = PendingCall(event, name, message_id)

    def _finish_tool(self, block, time):
        call = self.pending.pop(block.get("tool_use_id"), None)
        if not call:
            return
        started = call.event["t"]
        elapsed = max(0, round((time - started) * 1000)) if time and started else None
        call.event["ms"] = elapsed
        call.event["failed"] = bool(block.get("is_error"))

    def _read_user(self, row, time):
        content = row["message"].get("content")
        if not isinstance(content, list):
            content = [{"type": "text", "text": content or ""}]
        for block in content:
            if block.get("type") == "tool_result":
                self._finish_tool(block, time)

        text = "\n".join(block.get("text", "") for block in content if block.get("type") == "text")
        if text.startswith("[Request interrupted"):
            self.pending.clear()
            self.turn_over = True
            self._add_event(time, "note", "Interrupted by you")
            return
        if row.get("isCompactSummary") or not clean(text):
            return

        self.turn_over = False
        origin = row.get("origin") or {}
        if origin.get("kind") == "peer":
            body = clean(origin.get("body") or text, 1200)
            self._add_event(time, "note", "Message from another agent", more=body)
        elif not row.get("isMeta") and not text.lstrip().startswith("<task-notification"):
            self.prompt = clean(text, 1500)
            self._add_event(time, "prompt", self.prompt)

    def _update_plan(self, arguments):
        items = arguments.get("items") or arguments.get("todos")
        if items:
            self.plan = [
                {
                    "text": clean(item.get("content", ""), 160),
                    "status": item.get("status", "pending"),
                }
                for item in items
            ]
            return

        done = {int(number) - 1 for number in arguments.get("done") or []}
        start = int(arguments["start"]) - 1 if arguments.get("start") else None
        if arguments.get("advance"):
            statuses = [item["status"] for item in self.plan]
            done.update(i for i, status in enumerate(statuses) if status == "in_progress")
            start = statuses.index("pending") if "pending" in statuses else None
        for index, item in enumerate(self.plan):
            if index in done:
                item["status"] = "completed"
            if index == start:
                item["status"] = "in_progress"

    def is_asking(self):
        """True while a question to the user is open."""
        return any(call.tool in QUESTION_TOOLS for call in self.pending.values())

    def current_step(self):
        for number, item in enumerate(self.plan, start=1):
            if item["status"] == "in_progress":
                return {"n": number, "of": len(self.plan), "text": item["text"]}
        return None

    def activity(self, working):
        """What the agent is doing now or, if it is not working, the start of its last reply."""
        if working and self.pending:
            event = max((call.event for call in self.pending.values()), key=lambda e: e["t"] or 0)
            return {
                "tool": event["tool"],
                "text": event["text"],
                "t": event["t"],
                "also": len(self.pending) - 1,
            }
        if working:
            text = "Thinking"
        else:
            text = MARKDOWN.sub("", self.reply.split("\n")[0])[:240]
        return {"tool": "", "text": text, "t": self.last, "also": 0}

    def recent_events(self):
        """The activity log, newest first."""
        events = []
        for event in reversed(list(self.events)):
            public = {key: value for key, value in event.items() if key != "id"}
            public["running"] = event.get("id") in self.pending
            events.append(public)
        return events
