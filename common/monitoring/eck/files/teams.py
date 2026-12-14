"""Teams messages of the lifecycle and platform health jobs. Standard library only.

The webhook is the key teams-webhook of the Secret of the alert notifier, mounted as a file.
A job keeps the keys of the problems it sent last, and when. decide() then sends when the set of
problems changes, once a day while it lasts, and once when it is resolved. plan() adds the
message saved before sending: when sending or saving fails, it is sent again at the next runs
until it is confirmed, so it can come more than once. A problem that clears before its message
gets through shows up only in the resolved message.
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


def plan(state: dict, keys: list[str], now: float) -> str | None:
    """What to send now, from the state of a job:
      sent, sentAt        the problems of the last message delivered, and when
      pending, pendingAt  the problems of a message saved before sending and not yet confirmed
    A pending message for the same problems is sent again: delivered at least once. When the
    problems changed, the pending message counts as delivered, so that a resolved message
    follows it."""
    pending = state.get("pending")
    if pending is None or keys == pending:
        return decide(state.get("sent", []), state.get("sentAt", 0), keys, now)
    return decide(pending, state.get("pendingAt", now), keys, now)


def with_pending(state: dict, keys: list[str], now: float) -> dict:
    """The state to save before sending."""
    return {**state, "pending": keys, "pendingAt": now}


def with_sent(state: dict, keys: list[str], now: float) -> dict:
    """The state to save after the message was delivered."""
    settled_state = settled(state)
    return {**settled_state, "sent": keys, "sentAt": now}


def settled(state: dict) -> dict:
    """The state without a pending message."""
    return {
        key: value
        for key, value in state.items()
        if key not in ("pending", "pendingAt")
    }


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
