"""Slack notification of new findings, sent through an incoming webhook.

Only runs with news send a message: a new finding, a category change or a
test that stopped failing. The webhook URL comes from the environment
(``SLACK_WEBHOOK_URL``), a file (default ``~/.config/nmci-watcher/slack-webhook``)
or the ``--slack-webhook`` option, so the URL is never in the repository.
"""

from __future__ import annotations

import os
import re
from typing import Dict, List, Optional

import requests

MAX_LINES = 12
TIMEOUT = 30


class NotifyError(Exception):
    pass


def read_webhook(path: Optional[str] = None) -> Optional[str]:
    """Return the webhook URL from a parameter, env or a file, or None.

    The parameter may be the URL itself or a path to a file containing it.
    """
    if path:
        if path.startswith(("http://", "https://")):
            return path
        with open(path, encoding="utf-8") as f:
            return f.read().strip() or None
    url = os.environ.get("SLACK_WEBHOOK_URL")
    if url:
        return url.strip()
    path = os.path.expanduser("~/.config/nmci-watcher/slack-webhook")
    try:
        with open(path, encoding="utf-8") as f:
            return f.read().strip() or None
    except OSError:
        return None


def _first_sentence(text: str) -> str:
    text = re.sub(r"\s+", " ", text).strip()
    match = re.match(r".+?[.!?](\s|$)", text)
    return (match.group(0) if match else text)[:200].strip()


def _finding_line(test: str, projects: List[str], result: Optional[dict]) -> str:
    if result:
        head = (
            f"`{test}` ({', '.join(projects)}) — *{result['category']} "
            f"({result['confidence']})*"
        )
        return head + ": " + _first_sentence(result.get("summary", ""))
    return f"`{test}` ({', '.join(projects)}) — not classified"


def build_message(
    date: str,
    counts: Dict[str, int],
    new: List[dict],
    changed: List[dict],
    resolved: List[str],
    report_url: Optional[str] = None,
) -> Optional[str]:
    """Return the Slack text, or None when there is nothing new."""
    if not (new or changed or resolved):
        return None
    total = counts.get("failing", 0) + counts.get("recurring", 0)
    head = (
        f"*NMCI watcher {date}* — {counts.get('failing', 0)} failing, "
        f"{counts.get('recurring', 0)} recurring; "
        f"{len(new)} new, {len(changed)} changed, {len(resolved)} resolved."
    )
    lines = [head]
    if new:
        lines.append("*New*")
        items = new[:MAX_LINES]
        lines += [
            "• " + _finding_line(f["test"], f["projects"], f.get("result"))
            for f in items
        ]
        if len(new) > MAX_LINES:
            lines.append(f"• and {len(new) - MAX_LINES} more, see the full report")
    if changed:
        lines.append("*Changed*")
        items = changed[:MAX_LINES]
        changed_lines = []
        for c in items:
            if c["old_category"] is None:
                old = "not classified"
            else:
                old = f"{c['old_category']} ({c['old_confidence']})"
            changed_lines.append(
                f"• `{c['test']}` — {old} → "
                f"*{c['result']['category']} ({c['result']['confidence']})*"
            )
        lines += changed_lines
        if len(changed) > MAX_LINES:
            lines.append(f"• and {len(changed) - MAX_LINES} more, see the full report")
    if resolved:
        lines.append("*No longer failing*")
        lines += [f"• `{t}`" for t in resolved[:MAX_LINES]]
        if len(resolved) > MAX_LINES:
            lines.append(f"• and {len(resolved) - MAX_LINES} more, see the full report")
    if report_url:
        lines.append(f"Full report: {report_url}")
    return "\n".join(lines)


def send(
    webhook: str,
    text: str,
    thread_ts: Optional[str] = None,
    session: Optional[requests.Session] = None,
) -> None:
    session = session or requests.Session()
    payload = {"text": text}
    if thread_ts:
        payload["thread_ts"] = thread_ts
    try:
        resp = session.post(webhook, json=payload, timeout=TIMEOUT)
    except requests.RequestException as exc:
        raise NotifyError(f"request failed: {type(exc).__name__}") from exc
    if resp.status_code != 200:
        raise NotifyError(f"HTTP {resp.status_code}: {resp.text[:200]}")
