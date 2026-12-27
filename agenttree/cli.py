"""The command line."""
import argparse
import http.client
import os
import sys
import threading
import time

from agenttree import autostart
from agenttree.claude import ClaudeSource
from agenttree.host import Host
from agenttree.machine import Machine
from agenttree.models import Probe
from agenttree.proxy import proxy_handler
from agenttree.questions import ask_settings
from agenttree.recorder import Recorder
from agenttree.reporter import Refused, Reporter
from agenttree.resources import ResourceMonitor
from agenttree.settings import (
    DEFAULT_PORT,
    DEFAULT_PROXY_PORT,
    OLLAMA_URL,
    Store,
    host_key,
    host_url,
    load_settings,
    port_number,
    proxy_rule,
    save_settings,
    server_url,
)
from agenttree.system import WINDOWS, say
from agenttree.web import network_address, port_in_use, serve, web_handler


def build_parser():
    parser = argparse.ArgumentParser(
        prog="agent_tree.py",
        description="Shows what the coding agents on your machines are doing, in one live tree. "
        "Without a command, it sets up this machine or starts it with the saved settings.",
    )
    parser.add_argument("--home", help="folder for the settings (default: ~/.agent-tree)")
    commands = parser.add_subparsers(dest="command", metavar="command")
    commands.add_parser("setup", help="answer the setup questions again")

    shared = argparse.ArgumentParser(add_help=False)
    shared.add_argument("--name", help="name in the tree (default: this computer's name)")
    shared.add_argument(
        "--hours", type=float, help="how long finished sessions stay listed (default: 12)"
    )
    shared.add_argument(
        "--proxy",
        type=proxy_rule,
        action="append",
        nargs="?",
        const=(DEFAULT_PROXY_PORT, OLLAMA_URL),
        metavar="PORT=URL",
        help="record conversations sent to PORT and pass them on to the model server at URL "
        f"(default: {DEFAULT_PROXY_PORT}={OLLAMA_URL}); 'off' stops recording",
    )
    shared.add_argument(
        "--model-server",
        type=server_url,
        action="append",
        metavar="URL",
        help="also look for loaded models at this address",
    )
    shared.add_argument(
        "--claude-dir",
        action="append",
        metavar="FOLDER",
        help="also read this Claude folder, besides ~/.claude",
    )
    shared.add_argument(
        "--gpu",
        action=argparse.BooleanOptionalAction,
        help="read how busy the GPU is (default: on); reading it can keep a laptop's GPU awake",
    )
    shared.add_argument(
        "--autostart",
        action="store_true",
        help="run in the background, now and after every restart",
    )

    epilog = "Options are remembered for the next start."
    host = commands.add_parser(
        "host", parents=[shared], epilog=epilog, help="show the tree on this machine"
    )
    host.add_argument(
        "--port", type=port_number, help=f"port for the page (default: {DEFAULT_PORT})"
    )
    host.add_argument("--key", type=host_key, help="your own key instead of a generated one")
    host.add_argument(
        "--local-only",
        action=argparse.BooleanOptionalAction,
        help="accept no other machines or devices",
    )

    report = commands.add_parser(
        "report", parents=[shared], epilog=epilog, help="send this machine's activity to a host"
    )
    report.add_argument("url", type=host_url, nargs="?", help="the host's address")
    report.add_argument("--key", help="the host's key")

    commands.add_parser("link", help="show the sign-in link and the command for other machines")
    return parser


def apply_options(settings, args):
    """Copy the options that were given into the settings."""
    options = {
        "role": args.command,
        "name": args.name,
        "hours": args.hours,
        "model_servers": args.model_server,
        "gpu": args.gpu,
    }
    if args.claude_dir:
        options["claude_dirs"] = [os.path.abspath(folder) for folder in args.claude_dir]
    if args.proxy:
        options["proxy"] = dict(rule for rule in args.proxy if rule)
    if args.command == "host":
        options["port"] = args.port
        options["key"] = args.key
        options["local_only"] = args.local_only
    else:
        options["report_to"] = args.url
        options["report_key"] = args.key
    settings.update({name: value for name, value in options.items() if value is not None})


def firewall_command(port):
    rule = (
        "New-NetFirewallRule -DisplayName AgentTree -Direction Inbound -Protocol TCP "
        f"-LocalPort {port} -RemoteAddress LocalSubnet -Action Allow"
    )
    return f"Start-Process powershell -Verb RunAs -ArgumentList '-NoProfile -Command {rule}'"


def show_links(settings):
    port = settings["port"]
    key = settings["key"]
    say(f"\nOpen the tree on this machine:\n  http://localhost:{port}/#{key}")
    if not settings["local_only"]:
        url = f"http://{network_address()}:{port}"
        say(f"\nOpen it from another device, such as your phone:\n  {url}/#{key}")
        say("\nAdd another machine by running this on it:")
        say(f"  python agent_tree.py report {url} --key {key}")
        if WINDOWS:
            say("\nIf other devices can't connect, allow them through Windows Firewall.")
            say(f"Run this in PowerShell:\n  {firewall_command(port)}")
    say("\nKeep the key private. Whoever has it can read what your agents are doing.\n")


def build_machine(settings):
    main_folder = os.environ.get("CLAUDE_CONFIG_DIR") or os.path.expanduser("~/.claude")
    folders = [os.path.abspath(folder) for folder in [main_folder, *settings["claude_dirs"]]]
    recorded_urls = list(settings["proxy"].values())
    return Machine(
        settings["id"],
        settings["name"],
        ClaudeSource(list(dict.fromkeys(folders)), settings["hours"]),
        Probe(extra=[*recorded_urls, *settings["model_servers"]]),
        Recorder(),
        ResourceMonitor(gpu=settings["gpu"]),
        recorded_urls,
        settings["hours"],
    )


def start_server(address, port, handler):
    try:
        serve(address, port, handler)
    except OSError as error:
        sys.exit(f"Port {port} is in use, perhaps by another copy of Agent Tree ({error}).")


def run(settings, store):
    machine = build_machine(settings)
    for port, url in settings["proxy"].items():
        start_server("127.0.0.1", int(port), proxy_handler(url, machine.recorder))
        say(f"Recording: point your agents at http://127.0.0.1:{port} instead of {url}")
    if settings["role"] == "host":
        address = "127.0.0.1" if settings["local_only"] else ""
        host = Host(machine, settings["key"], store)
        start_server(address, settings["port"], web_handler(host))
    threading.Thread(target=machine.probe.run, daemon=True).start()
    machine.resources.start()

    if settings["role"] == "report":
        Reporter(machine, settings["report_to"], settings["report_key"]).run()
    show_links(settings)
    say("Agent Tree is running. Press Ctrl+C to stop it.")
    while True:
        time.sleep(3600)


def run_in_background(settings, store):
    is_host = settings["role"] == "host"
    # systemd and launchd replace a running copy. Windows has no equivalent.
    already_running = WINDOWS and is_host and port_in_use(settings["port"])
    arguments = [] if store.is_default else ["--home", store.folder]
    path = autostart.install(arguments, start=not already_running)
    if already_running:
        say("A copy is already running here. The new settings apply after the next sign-in.")
    else:
        say("Agent Tree is running in the background and will start again by itself.")
    say(f"To stop it from starting by itself, delete {path}")
    if is_host:
        show_links(settings)
    else:
        check_connection(settings)


def check_connection(settings):
    url = settings["report_to"]
    try:
        Reporter(build_machine(settings), url, settings["report_key"]).send()
        say(f"Connected. This machine now reports to {url}")
    except Refused as error:
        say(f"The host refused this machine: {error}")
    except (OSError, http.client.HTTPException) as error:
        say(f"{url} can't be reached yet ({error}). It will keep trying.")


def execute(args):
    store = Store(args.home)
    settings = load_settings(store)
    in_background = getattr(args, "autostart", False)

    if args.command in ("host", "report"):
        apply_options(settings, args)
        if args.command == "report" and not (settings["report_to"] and settings["report_key"]):
            sys.exit(
                "The host's address and key are needed. "
                "Run 'python agent_tree.py link' on the host to get the full command."
            )
    elif args.command == "link":
        if settings["role"] != "host":
            sys.exit(
                "This machine is not set up as the host. "
                "Run this on the machine that shows the tree."
            )
    elif args.command == "setup" or not settings["role"]:
        try:
            in_background = ask_settings(settings)
        except EOFError:
            sys.exit(
                "\nSetup needs someone to answer. "
                "Without a keyboard, use the 'host' or 'report' command. See --help."
            )

    save_settings(store, settings)
    if args.command == "link":
        show_links(settings)
    elif in_background:
        run_in_background(settings, store)
    else:
        run(settings, store)


def main(argv=None):
    try:
        execute(build_parser().parse_args(argv))
    except KeyboardInterrupt:
        say("")
