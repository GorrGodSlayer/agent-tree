"""Turns the traffic between local agents and a model server into conversations."""
import hashlib
import json
import threading
import time
from collections import deque

from agenttree.text import clean

CHAT_PATHS = (
    "/api/chat",
    "/api/generate",
    "/chat/completions",
    "/v1/completions",
    "/v1/responses",
    "/v1/messages",
)


def text_of(content):
    """Return the text in a message's content, which can be a string or a list of parts."""
    if isinstance(content, str):
        return content
    if not isinstance(content, list):
        return ""
    texts = []
    for part in content:
        if isinstance(part, dict):
            texts.append(text_of(part.get("text") or part.get("content") or ""))
        else:
            texts.append(str(part))
    return "\n".join(text for text in texts if text)


class Conversation:
    def __init__(self, node_id, name, model, upstream):
        self.id = node_id
        self.name = name
        self.model = model
        self.upstream = upstream
        self.started = time.time()
        self.last = self.started
        self.active = 0
        self.requests = 0
        self.output_tokens = 0
        self.context_tokens = 0
        self.prompt = ""
        self.phase = ""
        self.latest_text = ""
        self.latest_tool = ""
        self.events = deque(maxlen=120)

    def add_event(self, kind, text, **extra):
        self.last = time.time()
        self.events.append({"t": self.last, "kind": kind, "text": text, **extra})

    def activity(self):
        if self.active:
            if not self.latest_text:
                return self.phase
            return f"{self.phase}: {self.latest_text[-160:]}".replace("\n", " ")
        if self.latest_tool:
            return f"Asked for {self.latest_tool}"
        return self.latest_text[:240]

    def node(self):
        return {
            "id": self.id,
            "kind": "conversation",
            "status": "working" if self.active else "idle",
            "name": self.name,
            "doing": {"tool": "", "text": clean(self.activity(), 240), "t": self.last, "also": 0},
            "prompt": self.prompt,
            "step": None,
            "model": self.model,
            "cwd": "",
            "via": "",
            "started": self.started,
            "last": self.last,
            "out": self.output_tokens,
            "context": self.context_tokens,
            "requests": self.requests,
            "children": [],
        }


class Exchange:
    """One request and its reply.

    Understands newline-separated JSON (Ollama), server-sent events (OpenAI and Anthropic
    formats) and plain JSON replies.
    """

    def __init__(self, conversation):
        self.conversation = conversation
        self.started = time.monotonic()
        self.buffer = b""
        self.text = ""
        self.tools = []
        self.output_tokens = 0
        self.context_tokens = 0

    def feed(self, chunk):
        self.buffer += chunk
        *lines, self.buffer = self.buffer.split(b"\n")
        for index, line in enumerate(lines):
            if not self._read_line(line) and line.strip() in (b"{", b"["):
                # Indented JSON: keep everything until the reply is complete.
                self.buffer = b"\n".join(lines[index:] + [self.buffer])
                return

    def finish(self, problem=""):
        if self.buffer.strip():
            self._read_line(self.buffer.replace(b"\n", b" "))
        conversation = self.conversation
        if self.text.strip():
            elapsed = round((time.monotonic() - self.started) * 1000)
            conversation.add_event("say", clean(self.text, 1500), ms=elapsed)
        for tool in self.tools:
            arguments = clean(tool["arguments"], 1200)
            conversation.add_event("tool", "", tool=tool["name"], more=arguments)
        if problem:
            conversation.add_event("error", problem)
        conversation.latest_text = self.text or problem
        conversation.latest_tool = self.tools[-1]["name"] if self.tools else ""
        conversation.output_tokens += self.output_tokens
        conversation.context_tokens = self.context_tokens or conversation.context_tokens
        conversation.last = time.time()
        conversation.active -= 1

    def _read_line(self, line):
        line = line.strip()
        if line.startswith(b"data:"):
            line = line[len(b"data:") :].strip()
        if not line.startswith(b"{"):
            return False
        try:
            self._read_part(json.loads(line))
        except (ValueError, TypeError, AttributeError, KeyError):
            return False
        return True

    def _read_part(self, part):
        messages = [part.get("message")]
        for choice in part.get("choices") or []:
            messages.append(choice.get("delta") or choice.get("message") or choice)
        for message in messages:
            if isinstance(message, dict):
                self._read_message(message)
        self._add_text(part.get("response"))
        self._read_typed_part(part)
        self._read_usage(part)

    def _read_message(self, message):
        self._add_thinking(
            message.get("thinking") or message.get("reasoning_content") or message.get("reasoning")
        )
        self._add_text(text_of(message.get("content")) or message.get("text"))
        for call in message.get("tool_calls") or []:
            function = call.get("function") or {}
            self._add_tool(function.get("name"), function.get("arguments"))

    def _read_typed_part(self, part):
        kind = part.get("type")
        delta = part.get("delta")
        if kind == "content_block_start":
            block = part.get("content_block") or {}
            if block.get("type") == "tool_use":
                self._add_tool(block.get("name"), "")
        elif kind == "content_block_delta" and isinstance(delta, dict):
            self._add_thinking(delta.get("thinking"))
            self._add_text(delta.get("text"))
            self._add_tool(None, delta.get("partial_json"))
        elif kind == "response.output_text.delta":
            self._add_text(delta)
        elif kind == "message":
            for block in part.get("content") or []:
                self._add_text(block.get("text"))
                if block.get("type") == "tool_use":
                    self._add_tool(block.get("name"), block.get("input"))

    def _read_usage(self, part):
        usage = part.get("usage") or (part.get("message") or {}).get("usage") or {}
        self.output_tokens = (
            part.get("eval_count")
            or usage.get("completion_tokens")
            or usage.get("output_tokens")
            or self.output_tokens
        )
        self.context_tokens = (
            part.get("prompt_eval_count")
            or usage.get("prompt_tokens")
            or usage.get("input_tokens")
            or self.context_tokens
        )

    def _add_thinking(self, text):
        if isinstance(text, str) and text:
            self.conversation.phase = "Thinking"
            self.conversation.last = time.time()

    def _add_text(self, text):
        if isinstance(text, str) and text:
            self.text += text
            self.conversation.phase = "Writing"
            self.conversation.latest_text = self.text[-400:]
            self.conversation.last = time.time()

    def _add_tool(self, name, arguments):
        if name:
            if not isinstance(arguments, str):
                arguments = json.dumps(arguments or {})
            self.tools.append({"name": name, "arguments": arguments})
            self.conversation.phase = f"Calling {name}"
        elif self.tools and isinstance(arguments, str):
            self.tools[-1]["arguments"] += arguments


class Recorder:
    def __init__(self, keep=200):
        self.keep = keep
        self.conversations = {}
        self.lock = threading.Lock()

    def begin(self, upstream, headers, path, body):
        """Record a request. Returns its Exchange, or None if it is not a chat request."""
        if not path.split("?")[0].endswith(CHAT_PATHS):
            return None
        try:
            request = json.loads(body)
            messages = request.get("messages") or request.get("input") or request.get("prompt")
        except (ValueError, AttributeError):
            return None
        if not isinstance(messages, list):
            messages = [{"role": "user", "content": messages or ""}]
        messages = [message for message in messages if isinstance(message, dict)]

        conversation = self._find_conversation(upstream, headers, request, messages)
        latest = messages[-1] if messages else {}
        text = clean(text_of(latest.get("content")), 1500)
        if latest.get("role") in ("tool", "function"):
            conversation.add_event("note", "Tool result received", more=text)
        else:
            conversation.prompt = text
            conversation.add_event("prompt", text)
        return Exchange(conversation)

    def _find_conversation(self, upstream, headers, request, messages):
        def first_text(role):
            for message in messages:
                if message.get("role") == role:
                    return text_of(message.get("content"))
            return ""

        opening = first_text("user")
        system = text_of(request.get("system")) or first_text("system")
        model = str(request.get("model") or "model")
        label = clean(headers.get("X-Agent-Name") or "", 80)

        # Agents resend the whole history every turn, so the opening identifies the conversation.
        identity = "\0".join([label, model, system, opening])
        key = hashlib.sha256(identity.encode("utf-8", "replace")).hexdigest()[:16]
        with self.lock:
            conversation = self.conversations.get(key)
            if not conversation:
                first_line = opening.strip().split("\n")[0]
                name = label or clean(first_line, 100) or "Untitled request"
                conversation = Conversation(f"chat:{key}", name, model, upstream)
                self._forget_oldest()
                self.conversations[key] = conversation
            conversation.active += 1
            conversation.requests += 1
            conversation.phase = "Reading the prompt"
            conversation.latest_text = ""
            conversation.latest_tool = ""
        return conversation

    def _forget_oldest(self):
        excess = len(self.conversations) + 1 - self.keep
        if excess <= 0:
            return
        idle = [key for key, conversation in self.conversations.items() if not conversation.active]
        idle.sort(key=lambda key: self.conversations[key].last)
        for key in idle[:excess]:
            del self.conversations[key]

    def recent(self, now, hours):
        with self.lock:
            return [
                conversation
                for conversation in self.conversations.values()
                if conversation.active or now - conversation.last < hours * 3600
            ]

    def events(self, node_id):
        """The activity log of a conversation, newest first."""
        with self.lock:
            for conversation in self.conversations.values():
                if conversation.id == node_id:
                    return [dict(event) for event in reversed(list(conversation.events))]
        return None
