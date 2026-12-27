"""The setup questions."""
import argparse

from agenttree.settings import (
    DEFAULT_PROXY_PORT,
    MIN_KEY_LENGTH,
    OLLAMA_URL,
    host_key,
    host_url,
    port_number,
    server_url,
)
from agenttree.system import say


def ask(question, default=None, check=str):
    suggestion = f" [{default}]" if default else ""
    while True:
        answer = input(f"{question}{suggestion}: ").strip() or default
        if not answer:
            say("  This needs an answer.")
            continue
        try:
            return check(answer)
        except argparse.ArgumentTypeError as error:
            say(f"  {error}.")


def ask_yes(question, default):
    answer = input(f"{question}? [{'Y/n' if default else 'y/N'}]: ").strip().lower()
    return answer.startswith("y") if answer else default


def ask_settings(settings):
    """Fill in the settings. Returns whether to start in the background from now on."""
    say("\nAgent Tree setup. Press Enter to accept the answer in [brackets].\n")
    shows_tree = ask_yes(
        "Will this machine show the tree (answer no if another one already does)",
        settings["role"] != "report",
    )
    if shows_tree:
        ask_host_settings(settings)
    else:
        ask_report_settings(settings)
    settings["name"] = ask("Name for this machine in the tree", settings["name"])
    ask_proxy_settings(settings)
    return ask_yes("Start by itself after every restart", False)


def ask_host_settings(settings):
    settings["role"] = "host"
    settings["port"] = ask("Port for the page", settings["port"], port_number)
    allow_others = ask_yes("Let your other machines and phone connect", not settings["local_only"])
    settings["local_only"] = not allow_others
    if not settings["key"] and not ask_yes("Create a random key to protect it (recommended)", True):
        question = f"Your own key, at least {MIN_KEY_LENGTH} characters"
        settings["key"] = ask(question, check=host_key)


def ask_report_settings(settings):
    settings["role"] = "report"
    say("\nRun 'python agent_tree.py link' on the host to see its address and key.")
    settings["report_to"] = ask("The host's address", settings["report_to"], host_url)
    settings["report_key"] = ask("The host's key", settings["report_key"])


def ask_proxy_settings(settings):
    rules = settings["proxy"]
    question = "Record conversations with local models, such as Ollama, on this machine"
    if not ask_yes(question, bool(rules)):
        settings["proxy"] = {}
        return
    if len(rules) > 1:
        say(f"  Keeping the {len(rules)} servers you already record.")
        return
    port, url = next(iter(rules.items()), (DEFAULT_PROXY_PORT, OLLAMA_URL))
    url = ask("The model server's address", url, server_url)
    port = ask("Port your agents will use instead", port, port_number)
    settings["proxy"] = {str(port): url}
