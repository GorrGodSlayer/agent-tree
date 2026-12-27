import http.client
import json
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler

from agenttree.models import Probe, model_tree, probe_ollama, probe_openai
from agenttree.proxy import proxy_handler
from agenttree.recorder import Recorder
from support import TestCase, request

UNREACHABLE = "http://127.0.0.1:9"


class FakeModelServer(BaseHTTPRequestHandler):
    """Answers like Ollama and like an OpenAI-style server."""

    protocol_version = "HTTP/1.1"
    slow = threading.Event()
    hung_up = threading.Event()

    def log_message(self, *args):
        pass

    def do_GET(self):
        gpu_model = {"name": "qwen3:8b", "size": 6_000_000_000, "size_vram": 6_000_000_000}
        replies = {
            "/api/ps": {"models": [gpu_model]},
            "/v1/models": {"data": [{"id": "/models/gemma.gguf", "owned_by": "llamacpp"}]},
            "/slots": [{"is_processing": True}, {"is_processing": False}],
        }
        if self.path in replies:
            self.send_json(replies[self.path])
        else:
            self.send_error(404)

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        if self.path == "/api/chat":
            self.stream(
                [
                    json.dumps({"message": {"content": "Hello"}}) + "\n",
                    json.dumps({"message": {"content": " there"}}) + "\n",
                    json.dumps({"done": True, "eval_count": 7, "prompt_eval_count": 20}) + "\n",
                ]
            )
        elif body.get("stream"):
            words = [{"choices": [{"delta": {"content": word}}]} for word in ("Ciao", " è")]
            events = [f"data: {json.dumps(word)}\n\n" for word in words]
            self.stream([*events, "data: [DONE]\n\n"])
        else:
            call = {"function": {"name": "search", "arguments": '{"q":1}'}}
            message = {"content": "Hi", "tool_calls": [call]}
            usage = {"prompt_tokens": 9, "completion_tokens": 4}
            self.send_json({"choices": [{"message": message}], "usage": usage})

    def send_json(self, value):
        data = json.dumps(value).encode()
        self.send_response(200)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def stream(self, parts):
        self.send_response(200)
        self.send_header("Transfer-Encoding", "chunked")
        self.end_headers()
        try:
            for part in parts:
                data = part.encode()
                self.wfile.write(b"%x\r\n%s\r\n" % (len(data), data))
                if self.slow.is_set():
                    self.send_blank_lines()
                time.sleep(0.05)
            self.wfile.write(b"0\r\n\r\n")
        except OSError:
            self.hung_up.set()
            self.close_connection = True

    def send_blank_lines(self):
        for _ in range(100):
            time.sleep(0.05)
            self.wfile.write(b"1\r\n\n\r\n")


def chat(*messages, **extra):
    return {"model": "m", "messages": list(messages), **extra}


def message(role, content):
    return {"role": role, "content": content}


class ModelTest(TestCase):
    def setUp(self):
        FakeModelServer.slow.clear()
        FakeModelServer.hung_up.clear()
        self.model_server = self.start_server(FakeModelServer)
        self.url = f"http://127.0.0.1:{self.model_server.server_port}"
        self.recorder = Recorder()
        self.port = self.start_server(proxy_handler(self.url, self.recorder)).server_port

    def nodes(self):
        return [conversation.node() for conversation in self.recorder.recent(time.time(), 1)]

    def finished_node(self):
        self.wait_until(lambda: self.nodes() and self.nodes()[0]["status"] == "idle")
        self.assertEqual(len(self.nodes()), 1)
        return self.nodes()[0]

    def test_reply_is_unchanged_and_recorded(self):
        body = chat(message("user", "Say hello"))
        direct = request(self.model_server.server_port, "POST", "/api/chat", body)
        self.assertEqual(request(self.port, "POST", "/api/chat", body), direct)
        node = self.finished_node()
        self.assertEqual(node["name"], "Say hello")
        self.assertEqual(node["doing"]["text"], "Hello there")
        self.assertEqual((node["out"], node["context"]), (7, 20))

    def test_turns_of_one_agent_are_one_conversation(self):
        headers = {"X-Agent-Name": "Scout"}
        history = [message("system", "S"), message("user", "Task")]
        request(self.port, "POST", "/v1/chat/completions", chat(*history), headers)
        history += [message("assistant", ""), message("tool", "42")]
        request(self.port, "POST", "/v1/chat/completions", chat(*history), headers)

        node = self.finished_node()
        self.assertEqual(node["name"], "Scout")
        self.assertEqual((node["requests"], node["out"]), (2, 8))
        self.assertEqual(node["doing"]["text"], "Asked for search")
        kinds = [event["kind"] for event in self.recorder.events(node["id"])]
        self.assertEqual(kinds, ["tool", "say", "note", "tool", "say", "prompt"])

    def test_openai_stream(self):
        body = chat(message("user", "x"), stream=True)
        _, data = request(self.port, "POST", "/v1/chat/completions", body)
        self.assertIn(b"[DONE]", data)
        self.assertEqual(self.finished_node()["doing"]["text"], "Ciao è")

    def test_model_stops_when_the_agent_leaves(self):
        FakeModelServer.slow.set()
        connection = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        connection.request("POST", "/api/chat", json.dumps(chat(message("user", "long"))))
        response = connection.getresponse()
        response.read(10)
        self.assertEqual(self.nodes()[0]["status"], "working")
        response.close()
        connection.close()
        self.wait_until(FakeModelServer.hung_up.is_set)
        self.finished_node()

    def test_model_server_that_is_off(self):
        self.model_server.shutdown()
        self.model_server.server_close()
        status, _ = request(self.port, "POST", "/api/chat", chat())
        self.assertEqual(status, 502)
        self.assertIn("did not answer", self.finished_node()["doing"]["text"])

    def test_other_websites_cannot_use_the_proxy(self):
        status, _ = request(self.port, "GET", "/api/ps", headers={"Host": "evil.example"})
        self.assertEqual(status, 403)

    def test_oldest_conversations_are_forgotten(self):
        recorder = Recorder(keep=2)
        for name in ("one", "two", "three"):
            body = json.dumps(chat(message("user", name)))
            recorder.begin(self.url, {}, "/api/chat", body).finish()
        names = [conversation.name for conversation in recorder.recent(time.time(), 1)]
        self.assertEqual(names, ["two", "three"])

    def test_probes(self):
        ollama = probe_ollama(self.url)
        self.assertEqual(ollama["models"], [{"name": "qwen3:8b", "detail": "6.0 GB on the GPU"}])
        llama_cpp = probe_openai(self.url)
        self.assertEqual((llama_cpp["name"], llama_cpp["busy"]), ("llama.cpp", 1))
        expected = [{"name": "gemma.gguf", "detail": "1 of 2 slots in use"}]
        self.assertEqual(llama_cpp["models"], expected)
        self.assertIsNone(probe_ollama(UNREACHABLE))

    def test_conversations_appear_under_their_model(self):
        probe = Probe({self.url: probe_ollama})
        probe.refresh()
        body = {"model": "qwen3:8b", "messages": [message("user", "Hi")]}
        request(self.port, "POST", "/api/chat", body)
        [server] = model_tree(probe.found, self.recorder.recent(time.time(), 1), {self.url})
        [model] = server["children"]
        self.assertEqual((server["name"], model["name"]), ("Ollama", "qwen3:8b"))
        self.assertEqual([node["name"] for node in model["children"]], ["Hi"])


if __name__ == "__main__":
    unittest.main()
