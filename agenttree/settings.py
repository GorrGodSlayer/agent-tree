"""Saved settings, and the checks for values that people type."""
import argparse
import json
import os
import secrets
import socket
import urllib.parse

DEFAULT_PORT = 8377
DEFAULT_PROXY_PORT = "11435"
OLLAMA_URL = "http://127.0.0.1:11434"
MIN_KEY_LENGTH = 16


class Store:
    """JSON files in one folder, ~/.agent-tree by default, readable only by the current user."""

    def __init__(self, folder=None):
        folder = folder or os.environ.get("AGENT_TREE_HOME")
        self.is_default = not folder
        self.folder = os.path.abspath(folder or os.path.expanduser("~/.agent-tree"))

    def load(self, name):
        try:
            with open(os.path.join(self.folder, name), encoding="utf-8") as file:
                value = json.load(file)
        except (OSError, ValueError):
            return {}
        return value if isinstance(value, dict) else {}

    def save(self, name, value):
        os.makedirs(self.folder, mode=0o700, exist_ok=True)
        path = os.path.join(self.folder, name)
        temporary = path + ".new"
        descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(descriptor, "w", encoding="utf-8") as file:
            json.dump(value, file, indent=2)
        os.replace(temporary, path)


def load_settings(store):
    defaults = {
        "role": None,
        "name": socket.gethostname(),
        "port": DEFAULT_PORT,
        "local_only": False,
        "key": None,
        "report_to": None,
        "report_key": None,
        "hours": 12,
        "proxy": {},
        "model_servers": [],
        "claude_dirs": [],
        "gpu": True,
    }
    return {**defaults, **store.load("settings.json")}


def save_settings(store, settings):
    settings["id"] = settings.get("id") or secrets.token_hex(8)
    if settings["role"] == "host" and not settings["key"]:
        settings["key"] = secrets.token_urlsafe(24)
    store.save("settings.json", settings)


def host_url(value):
    parts = urllib.parse.urlsplit(value if "://" in value else f"http://{value}")
    if parts.scheme not in ("http", "https") or not parts.hostname:
        raise argparse.ArgumentTypeError(
            f"Use the host's address, for example http://192.168.1.20:{DEFAULT_PORT}"
        )
    address = parts.netloc
    if parts.scheme == "http" and not parts.port:
        address = f"{address}:{DEFAULT_PORT}"
    return f"{parts.scheme}://{address}{parts.path.rstrip('/')}"


def server_url(value):
    parts = urllib.parse.urlsplit(value)
    if parts.scheme not in ("http", "https") or not parts.hostname or not parts.port:
        raise argparse.ArgumentTypeError(
            f"Use the model server's address with its port, for example {OLLAMA_URL}"
        )
    return f"{parts.scheme}://{parts.netloc}"


def port_number(value):
    text = str(value)
    if not text.isdigit() or not 0 < int(text) < 65536:
        raise argparse.ArgumentTypeError("Use a port number between 1 and 65535")
    return int(text)


def host_key(value):
    if len(value) < MIN_KEY_LENGTH or any(character.isspace() for character in value):
        raise argparse.ArgumentTypeError(
            f"A key needs at least {MIN_KEY_LENGTH} characters and no spaces"
        )
    return value


def proxy_rule(value):
    """Parse PORT=URL. Returns None for "off"."""
    if value == "off":
        return None
    port, _, url = value.partition("=")
    return str(port_number(port)), server_url(url)
