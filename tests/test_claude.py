import json
import os
import subprocess
import sys
import unittest

from agenttree.claude import ClaudeSource
from agenttree.text import clean
from agenttree.transcript import describe_tool
from support import (
    NOW,
    TestCase,
    assistant_row,
    result_row,
    text_block,
    tool_block,
    user_row,
)

UNUSED_PID = 2**22 + 12345


def own_start_time():
    """The start time that Claude Code would write for this process on Linux."""
    if not os.path.exists("/proc/self/stat"):
        return None
    with open("/proc/self/stat") as file:
        return file.read().rsplit(")", 1)[1].split()[19]


class ClaudeTest(TestCase):
    def setUp(self):
        self.folder = self.temporary_folder()
        os.makedirs(os.path.join(self.folder, "sessions"))
        self.source = ClaudeSource([self.folder])

    def write(self, name, rows, mode="w"):
        path = os.path.join(self.folder, "projects", "demo", *name.split("/"))
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, mode, encoding="utf-8", newline="\n") as file:
            for row in rows:
                file.write(json.dumps(row, separators=(",", ":")) + "\n")
        return path

    def write_subagent(self, name, parent=None, finished=False):
        path = self.write(f"s1/subagents/agent-{name}.jsonl", [user_row(f"Brief {name}", 50)])
        details = {"description": f"Job {name}", "parentAgentId": parent, "finished": finished}
        with open(path.replace(".jsonl", ".meta.json"), "w") as file:
            json.dump(details, file)

    def open_session(self, status="busy", pid=None, **extra):
        session = {
            "pid": pid or os.getpid(),
            "sessionId": "s1",
            "status": status,
            "name": "My task",
            "startedAt": NOW * 1000,
            "cwd": "/work",
            "procStart": own_start_time(),
            **extra,
        }
        with open(os.path.join(self.folder, "sessions", f"{session['pid']}.json"), "w") as file:
            json.dump(session, file)

    def session(self):
        nodes = self.source.snapshot(NOW)
        self.assertEqual(len(nodes), 1)
        return nodes[0]

    def test_tool_call_then_result_then_reply(self):
        self.open_session()
        call = tool_block("t1", "Bash", description="Run tests", command="pytest")
        self.write("s1.jsonl", [user_row("Fix the bug", 60), assistant_row("m1", [call], 50)])
        node = self.session()
        self.assertEqual(node["status"], "working")
        self.assertEqual(node["name"], "My task")
        self.assertEqual(node["prompt"], "Fix the bug")
        self.assertEqual(node["doing"]["tool"], "Bash")
        self.assertEqual(node["doing"]["text"], "Run tests")
        running = [event["running"] for event in self.source.events("s1")]
        self.assertEqual(running, [True, False])

        self.write("s1.jsonl", [result_row("t1", 40, failed=True)], "a")
        self.assertEqual(self.session()["doing"]["text"], "Thinking")

        self.open_session("idle")
        reply = assistant_row("m2", [text_block("All fixed.")], 30, "end_turn", tokens=50)
        self.write("s1.jsonl", [reply], "a")
        node = self.session()
        self.assertEqual(node["status"], "idle")
        self.assertEqual(node["doing"]["text"], "All fixed.")
        self.assertEqual(node["out"], 150)
        self.assertEqual(node["context"], 1002)

        tool = next(event for event in self.source.events("s1") if event["kind"] == "tool")
        self.assertEqual(tool["ms"], 10000)
        self.assertEqual(tool["more"], "pytest")
        self.assertTrue(tool["failed"])
        self.assertFalse(tool["running"])

    def test_several_running_tools_show_the_latest(self):
        self.open_session()
        rows = [
            assistant_row("m1", [tool_block("t1", "Read", file_path="/src/a.py")], 50),
            assistant_row("m1", [tool_block("t2", "Read", file_path="/src/b.py")], 40),
        ]
        self.write("s1.jsonl", rows)
        doing = self.session()["doing"]
        self.assertEqual((doing["text"], doing["also"]), ("b.py", 1))

    def test_tokens_are_counted_once_per_message(self):
        self.open_session()
        rows = [
            assistant_row("m1", [text_block("a")], 9, tokens=70),
            assistant_row("m1", [tool_block("t1", "Read", file_path="/a/b.py")], 8, tokens=70),
        ]
        self.write("s1.jsonl", rows)
        self.assertEqual(self.session()["out"], 70)

    def test_half_written_row_is_read_later(self):
        self.open_session()
        path = self.write("s1.jsonl", [user_row("First", 60)])
        row = (json.dumps(user_row("Second è", 50)) + "\n").encode()
        with open(path, "ab") as file:
            file.write(row[:40])
        self.assertEqual(self.session()["prompt"], "First")
        with open(path, "ab") as file:
            file.write(row[40:])
        self.assertEqual(self.session()["prompt"], "Second è")

    def test_subagents_are_nested(self):
        self.open_session()
        self.write("s1.jsonl", [user_row("Go", 60)])
        self.write_subagent("a")
        self.write_subagent("b", parent="a")
        self.write_subagent("c", finished=True)
        children = self.session()["children"]
        top_level = [(node["name"], node["status"]) for node in children]
        self.assertEqual(top_level, [("Job a", "working"), ("Job c", "done")])
        nested = [(node["name"], node["status"]) for node in children[0]["children"]]
        self.assertEqual(nested, [("Job b", "working")])
        self.assertTrue(self.source.events("s1/b"))

    def test_finished_reply_with_work_still_running(self):
        self.open_session()
        reply = assistant_row("m1", [text_block("Started both.")], 9, "end_turn")
        self.write("s1.jsonl", [reply])
        self.assertEqual(self.session()["doing"]["text"], "Waiting for background work")
        self.write_subagent("a")
        self.assertEqual(self.session()["doing"]["text"], "Waiting for 1 agent")
        self.write_subagent("b")
        self.assertEqual(self.session()["doing"]["text"], "Waiting for 2 agents")

    def test_open_question_needs_you(self):
        self.open_session()
        question = tool_block("t1", "AskUserQuestion", questions=[{"question": "Red or blue?"}])
        self.write("s1.jsonl", [assistant_row("m1", [question], 5)])
        node = self.session()
        self.assertEqual(node["status"], "needs_you")
        self.assertEqual(node["doing"]["text"], "Red or blue?")

    def test_waiting_session_needs_you(self):
        self.open_session("waiting")
        self.write("s1.jsonl", [user_row("Go", 5)])
        self.assertEqual(self.session()["status"], "needs_you")

    def test_session_of_a_stopped_process_is_closed(self):
        self.write("s1.jsonl", [user_row("Go", 60)])
        self.open_session(pid=UNUSED_PID)
        self.assertEqual(self.session()["status"], "ended")

    @unittest.skipIf(sys.platform == "darwin", "macOS does not reveal process start times")
    def test_session_with_a_reused_pid_is_closed(self):
        wait = "import sys; sys.stdin.read()"
        other = subprocess.Popen([sys.executable, "-c", wait], stdin=subprocess.PIPE)
        self.addCleanup(other.communicate)
        self.write("s1.jsonl", [user_row("Go", 60)])
        self.open_session(pid=other.pid, procStart="1")
        self.assertEqual(self.session()["status"], "ended")

    def test_old_session_in_a_new_file_is_not_listed(self):
        self.write("s1.jsonl", [user_row("Old", 90 * 3600)])
        self.assertEqual(self.source.snapshot(NOW), [])

    def test_large_transcript_shows_its_end_first(self):
        self.source.tail = 2000
        self.open_session()
        rows = [
            assistant_row(f"m{i}", [text_block(f"Part {i}")], 100 - i, tokens=10) for i in range(50)
        ]
        self.write("s1.jsonl", rows)
        node = self.session()
        self.assertEqual(node["doing"]["text"], "Thinking")
        self.assertIsNone(node["out"])
        self.assertEqual(self.source.events("s1")[0]["text"], "Part 49")

        self.wait_until(lambda: self.session()["out"] is not None)
        self.assertEqual(self.session()["out"], 500)
        self.assertEqual(self.source.events("s1")[-1]["text"], "Part 0")

    def test_plan_progress(self):
        self.open_session()
        plan = "mcp__ccd_turn__update_plan"
        items = [
            {"content": "One", "status": "in_progress"},
            {"content": "Two"},
            {"content": "Three", "status": "pending"},
        ]
        self.write("s1.jsonl", [assistant_row("m1", [tool_block("p1", plan, items=items)], 9)])
        self.assertEqual(self.session()["step"], {"n": 1, "of": 3, "text": "One"})
        advance = assistant_row("m2", [tool_block("p2", plan, advance=True)], 8)
        self.write("s1.jsonl", [advance], "a")
        self.assertEqual(self.session()["step"], {"n": 2, "of": 3, "text": "Two"})
        jump = assistant_row("m3", [tool_block("p3", plan, done=[2], start=3)], 7)
        self.write("s1.jsonl", [jump], "a")
        self.assertEqual(self.session()["step"], {"n": 3, "of": 3, "text": "Three"})

    def test_large_tool_result(self):
        self.open_session()
        image = {"type": "image", "source": {"type": "base64", "data": "A" * 400_000}}
        rows = [
            assistant_row("m1", [tool_block("t1", "Bash", command="x")], 50),
            result_row("t1", 40, failed=True, content=[image]),
        ]
        self.write("s1.jsonl", rows)
        self.assertEqual(self.session()["doing"]["text"], "Thinking")
        event = self.source.events("s1")[0]
        self.assertEqual((event["ms"], event["failed"]), (10000, True))

    def test_prompt_with_an_image(self):
        self.open_session()
        image = {"type": "image", "source": {"data": "A" * 400_000}}
        self.write("s1.jsonl", [user_row([image, text_block("Look at this")], 5)])
        self.assertEqual(self.session()["prompt"], "Look at this")

    def test_unknown_and_broken_rows_are_skipped(self):
        self.open_session()
        rows = [{"type": "something-new", "x": 1}, {"type": "assistant"}, user_row("Still here", 5)]
        path = self.write("s1.jsonl", rows)
        with open(path, "ab") as file:
            file.write(b"not json\n")
        self.assertEqual(self.session()["prompt"], "Still here")


class TextTest(unittest.TestCase):
    def test_secrets_are_hidden(self):
        for secret in ("Bearer abcdefghijklmnopqrstu", "password=hunter2", "ghp_" + "a" * 36):
            self.assertIn("[hidden]", clean(f"curl -H '{secret}'"))

    def test_tool_descriptions(self):
        label, summary, full = describe_tool("Edit", {"file_path": "C:\\a\\b.py"})
        self.assertEqual((label, summary, full), ("Edit", "b.py", "C:\\a\\b.py"))
        label, _, _ = describe_tool("mcp__Photo_Editor__save_file", {})
        self.assertEqual(label, "Photo Editor: save file")


if __name__ == "__main__":
    unittest.main()
