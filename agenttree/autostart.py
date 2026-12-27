"""Runs Agent Tree in the background and starts it again after a restart."""
import os
import plistlib
import subprocess
import sys

from agenttree.system import WINDOWS, say

PROJECT_FOLDER = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
LAUNCHER = os.path.join(PROJECT_FOLDER, "agent_tree.py")
WINDOWS_STARTUP = r"Microsoft\Windows\Start Menu\Programs\Startup"
CREATE_SHORTCUT = """
$shortcut = (New-Object -ComObject WScript.Shell).CreateShortcut($env:SHORTCUT_PATH)
$shortcut.TargetPath = $env:SHORTCUT_TARGET
$shortcut.Arguments = $env:SHORTCUT_ARGUMENTS
$shortcut.Save()
"""
SYSTEMD_UNIT = """\
[Unit]
Description=Agent Tree
After=network-online.target

[Service]
ExecStart={command}
Restart=always
RestartSec=10

[Install]
WantedBy=default.target
"""


def install(arguments=(), folder=None, start=True):
    """Set up starting at sign-in and return the path of the file that does it."""
    if WINDOWS:
        return _install_windows(arguments, folder, start)
    if sys.platform == "darwin":
        return _install_macos(arguments, folder, start)
    if sys.platform.startswith("linux"):
        return _install_linux(arguments, folder, start)
    sys.exit(
        "Starting by itself works on Windows, macOS and Linux. "
        "Here, add Agent Tree to your system's own startup programs."
    )


def _install_windows(arguments, folder, start):
    folder = folder or os.path.join(os.environ["APPDATA"], WINDOWS_STARTUP)
    path = os.path.join(folder, "Agent Tree.lnk")
    program = os.path.join(os.path.dirname(sys.executable), "pythonw.exe")
    command = [program, LAUNCHER, *arguments]
    environment = {
        **os.environ,
        "SHORTCUT_PATH": path,
        "SHORTCUT_TARGET": program,
        "SHORTCUT_ARGUMENTS": subprocess.list2cmdline(command[1:]),
    }
    subprocess.run(
        ["powershell", "-NoProfile", "-Command", CREATE_SHORTCUT], check=True, env=environment
    )
    if start:
        subprocess.Popen(
            command,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            creationflags=subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP,
        )
    return path


def _install_macos(arguments, folder, start):
    folder = folder or os.path.expanduser("~/Library/LaunchAgents")
    os.makedirs(folder, exist_ok=True)
    path = os.path.join(folder, "agent-tree.plist")
    job = {
        "Label": "agent-tree",
        "ProgramArguments": [sys.executable, LAUNCHER, *arguments],
        "RunAtLoad": True,
        "KeepAlive": True,
    }
    with open(path, "wb") as file:
        plistlib.dump(job, file)
    if start:
        subprocess.run(["launchctl", "unload", path], capture_output=True)
        subprocess.run(["launchctl", "load", "-w", path], check=True)
    return path


def _install_linux(arguments, folder, start):
    folder = folder or os.path.expanduser("~/.config/systemd/user")
    os.makedirs(folder, exist_ok=True)
    path = os.path.join(folder, "agent-tree.service")
    command = " ".join(_quote_systemd(part) for part in [sys.executable, LAUNCHER, *arguments])
    with open(path, "w", encoding="utf-8") as file:
        file.write(SYSTEMD_UNIT.format(command=command))
    if start:
        for action in (["daemon-reload"], ["enable", "agent-tree"], ["restart", "agent-tree"]):
            subprocess.run(["systemctl", "--user", *action], check=True)
        # Without lingering, user services stop when the user signs out.
        linger = ["loginctl", "--no-ask-password", "enable-linger"]
        if subprocess.run(linger, capture_output=True).returncode != 0:
            say("To keep it running while you are signed out, also run:")
            say("  sudo loginctl enable-linger $USER")
    return path


def _quote_systemd(value):
    for character, escaped in (("\\", "\\\\"), ('"', '\\"'), ("%", "%%"), ("$", "$$")):
        value = value.replace(character, escaped)
    return f'"{value}"'
