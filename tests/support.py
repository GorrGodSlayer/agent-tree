"""Builders and helpers shared by the tests."""
import http.client
import json
import tempfile
import time
import unittest
from datetime import datetime, timezone

from agenttree.web import serve

NOW = time.time()


def timestamp(seconds_ago):
    moment = datetime.fromtimestamp(NOW - seconds_ago, timezone.utc)
    return moment.isoformat().replace("+00:00", "Z")


def user_row(content, seconds_ago, **extra):
    return {
        "type": "user",
        "timestamp": timestamp(seconds_ago),
        "message": {"role": "user", "content": content},
        **extra,
    }


def assistant_row(message_id, blocks, seconds_ago, stop="tool_use", tokens=100):
    return {
        "type": "assistant",
        "timestamp": timestamp(seconds_ago),
        "message": {
            "id": message_id,
            "model": "claude-opus-5-6",
            "role": "assistant",
            "content": blocks,
            "stop_reason": stop,
            "usage": {
                "input_tokens": 2,
                "cache_read_input_tokens": 1000,
                "output_tokens": tokens,
            },
        },
    }


def text_block(text):
    return {"type": "text", "text": text}


def tool_block(call_id, name, **arguments):
    return {"type": "tool_use", "id": call_id, "name": name, "input": arguments}


def result_row(call_id, seconds_ago, failed=False, content="output"):
    block = {
        "type": "tool_result",
        "tool_use_id": call_id,
        "content": content,
        "is_error": failed,
    }
    return user_row([block], seconds_ago)


def request(port, method, path, body=None, headers=None):
    connection = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
    try:
        data = None if body is None else json.dumps(body)
        connection.request(method, path, data, headers or {})
        response = connection.getresponse()
        return response.status, response.read()
    finally:
        connection.close()


class TestCase(unittest.TestCase):
    def temporary_folder(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        return folder.name

    def start_server(self, handler, address="127.0.0.1"):
        server = serve(address, 0, handler)
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        return server

    def wait_until(self, condition, seconds=5):
        deadline = time.time() + seconds
        while not condition() and time.time() < deadline:
            time.sleep(0.02)
        self.assertTrue(condition())
