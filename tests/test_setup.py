import argparse
import contextlib
import io
import os
import plistlib
import unittest
from unittest import mock

from agenttree import autostart, cli
from agenttree.settings import Store, host_url, proxy_rule
from support import TestCase


class SetupTest(TestCase):
    def setUp(self):
        self.home = self.temporary_folder()

    def start(self, *arguments, answers=()):
        """Run the command line without starting a server. Returns the settings and the mode."""
        remaining = iter(answers)
        with contextlib.redirect_stdout(io.StringIO()), mock.patch(
            "builtins.input", lambda _: next(remaining)
        ), mock.patch.object(cli, "run") as run, mock.patch.object(
            cli, "run_in_background"
        ) as run_in_background:
            cli.main(["--home", self.home, *arguments])
        self.assertEqual(list(remaining), [], "unused answers")
        self.assertEqual(run.call_count + run_in_background.call_count, 1)
        mode = "foreground" if run.called else "background"
        return Store(self.home).load("settings.json"), mode

    def assert_settings(self, settings, **expected):
        self.assertEqual({name: settings[name] for name in expected}, expected)

    def test_first_start_asks_and_remembers(self):
        settings, mode = self.start(answers=["", "9000", "", "", "Studio", "", ""])
        self.assert_settings(
            settings, role="host", port=9000, name="Studio", local_only=False, proxy={}
        )
        self.assertGreaterEqual(len(settings["key"]), 24)
        self.assertEqual(mode, "foreground")
        self.assertEqual(self.start(), (settings, "foreground"))

    def test_reporter_with_recording_and_autostart(self):
        answers = ["n", "192.168.1.20", "the-key", "Laptop", "y", "http://box:11434", "", "y"]
        settings, mode = self.start(answers=answers)
        self.assert_settings(
            settings,
            role="report",
            report_to="http://192.168.1.20:8377",
            report_key="the-key",
            name="Laptop",
            proxy={"11435": "http://box:11434"},
        )
        self.assertEqual(mode, "background")

    def test_question_is_repeated_after_a_bad_answer(self):
        ports = ["port", "99999", "8400"]
        keys = ["short", "has spaces in the key", "my-own-long-enough-key"]
        settings, _ = self.start(answers=["y", *ports, "n", "n", *keys, "", "", ""])
        self.assert_settings(settings, port=8400, local_only=True, key="my-own-long-enough-key")

    def test_setup_suggests_the_current_answers(self):
        options = ["--port", "9000", "--name", "Studio", "--local-only", "--proxy"]
        before, _ = self.start("host", *options)
        after, _ = self.start("setup", answers=[""] * 8)
        self.assertEqual(before, after)

    def test_options_are_remembered_and_can_be_undone(self):
        proxies = ["--proxy", "--proxy", "1235=http://127.0.0.1:1234"]
        self.start("host", "--port", "9000", "--local-only", "--hours", "3", "--no-gpu", *proxies)
        settings, mode = self.start("host", "--no-local-only", "--proxy", "off", "--autostart")
        self.assert_settings(settings, port=9000, hours=3, local_only=False, proxy={}, gpu=False)
        self.assertEqual(mode, "background")

    def test_each_folder_is_its_own_instance(self):
        first, _ = self.start("host")
        self.home = os.path.join(self.home, "second")
        second, _ = self.start("host")
        self.assertNotEqual(first["id"], second["id"])
        self.assertNotEqual(first["key"], second["key"])

    def test_commands_that_cannot_work_explain_why(self):
        cases = {
            ("report",): "address and key",
            ("report", "box"): "address and key",
            ("link",): "not set up as the host",
        }
        for arguments, message in cases.items():
            with self.assertRaisesRegex(SystemExit, message):
                self.start(*arguments)

    def test_setup_without_a_keyboard(self):
        with contextlib.redirect_stdout(io.StringIO()), mock.patch(
            "builtins.input", side_effect=EOFError
        ), self.assertRaisesRegex(SystemExit, "--help"):
            cli.main(["--home", self.home])

    def test_link_shows_the_command_for_other_machines(self):
        settings, _ = self.start("host", "--port", "9000")
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            cli.main(["--home", self.home, "link"])
        self.assertIn(f"http://localhost:9000/#{settings['key']}", output.getvalue())
        self.assertRegex(output.getvalue(), r"report http://\S+:9000 --key " + settings["key"])

    def test_host_addresses(self):
        cases = {
            "192.168.1.5": "http://192.168.1.5:8377",
            "http://box:9000/": "http://box:9000",
            "https://tree.example.com": "https://tree.example.com",
            "https://example.com/agents/": "https://example.com/agents",
        }
        for value, expected in cases.items():
            self.assertEqual(host_url(value), expected)

    def test_proxy_rules(self):
        rule = proxy_rule("1235=http://127.0.0.1:1234")
        self.assertEqual(rule, ("1235", "http://127.0.0.1:1234"))
        self.assertIsNone(proxy_rule("off"))
        for value in ("1235", "http://127.0.0.1:1234", "0=http://a:1", "1235=127.0.0.1:1234"):
            with self.assertRaises(argparse.ArgumentTypeError):
                proxy_rule(value)


class AutostartTest(TestCase):
    def install(self, platform, arguments):
        folder = self.temporary_folder()
        with mock.patch.object(autostart, "WINDOWS", platform == "win32"), mock.patch.object(
            autostart.sys, "platform", platform
        ):
            return autostart.install(arguments, folder, start=False)

    def test_launcher_exists(self):
        self.assertTrue(os.path.isfile(autostart.LAUNCHER))

    @unittest.skipUnless(os.name == "nt", "needs Windows")
    def test_windows_shortcut(self):
        path = self.install("win32", ["--home", "C:\\My tree"])
        self.assertGreater(os.path.getsize(path), 0)

    def test_linux_unit(self):
        path = self.install("linux", ["--home", "/x/50% $tree"])
        with open(path) as file:
            [command] = [line for line in file if line.startswith("ExecStart=")]
        self.assertTrue(command.endswith('"--home" "/x/50%% $$tree"\n'), command)

    def test_macos_job(self):
        path = self.install("darwin", ["--home", "/x/my tree"])
        with open(path, "rb") as file:
            job = plistlib.load(file)
        self.assertEqual(job["ProgramArguments"][-2:], ["--home", "/x/my tree"])
        self.assertTrue(job["RunAtLoad"])


if __name__ == "__main__":
    unittest.main()
