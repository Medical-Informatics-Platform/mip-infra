"""Teams messages of the lifecycle and platform health jobs. Standard library only.

The webhook is the key teams-webhook of the Secret of the alert notifier, mounted as a file.
A job keeps the keys of the problems it sent last, and when. decide() then sends when the set of
problems changes, once a day while it lasts, and once when it is resolved.
"""

import json
import urllib.request
from pathlib import Path

WEBHOOK_FILE = Path("/etc/notify/teams-webhook")
REMINDER_HOURS = 24


def webhook() -> str:
    return WEBHOOK_FILE.read_text().strip() if WEBHOOK_FILE.is_file() else ""


def decide(
    sent: list[str] | None, sent_at: float, keys: list[str], now: float
) -> str | None:
    """What to send: new, still, resolved, or None. sent is None when the last message is
    unknown: then any problem counts as new."""
    if sent is not None and keys == sent:
        if not keys or now - sent_at < REMINDER_HOURS * 3600:
            return None
        return "still"
    if sent is not None and not keys:
        return "resolved"
    if not keys:
        return None
    return "new"


def text(title: str, header: str, problems: dict[str, str]) -> str:
    if header == "resolved":
        return f"{title}: all problems are resolved."
    lines = "\n".join(f"- {problems[key]}" for key in sorted(problems))
    prefix = "still " if header == "still" else ""
    return f"{title}, {prefix}{len(problems)} problem(s):\n{lines}"


def post(url: str, message: str) -> None:
    card = {
        "$schema": "http://adaptivecards.io/schemas/adaptive-card.json",
        "type": "AdaptiveCard",
        "version": "1.4",
        "body": [{"type": "TextBlock", "text": message, "wrap": True}],
    }
    attachment = {
        "contentType": "application/vnd.microsoft.card.adaptive",
        "content": card,
    }
    request = urllib.request.Request(
        url,
        data=json.dumps({"type": "message", "attachments": [attachment]}).encode(),
        method="POST",
        headers={"Content-Type": "application/json"},
    )
    with urllib.request.urlopen(request, timeout=30):
        pass
