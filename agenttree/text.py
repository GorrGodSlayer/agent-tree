"""Cleaning up text before it is shown."""
import re

SECRETS = re.compile(
    r"sk-[A-Za-z0-9_-]{16,}"
    r"|gh[pousr]_[A-Za-z0-9]{20,}"
    r"|github_pat_\w{20,}"
    r"|xox[abp]-[\w-]{10,}"
    r"|AKIA[A-Z0-9]{16}"
    r"|(?<=[Bb]earer )[\w.~+/=-]{12,}"
    r"|(?<=password=)\S+"
    r"|(?<=token=)\S+"
)
INJECTED_TAGS = re.compile(
    r"<(system-reminder|local-command-\w+|command-\w+)>.*?</\1>", re.DOTALL
)


def clean(text, limit=400):
    """Hide common secrets, drop text that Claude Code injected, and shorten the rest."""
    text = SECRETS.sub("[hidden]", INJECTED_TAGS.sub("", str(text))).strip()
    if len(text) <= limit:
        return text
    return text[:limit].rstrip() + "…"
