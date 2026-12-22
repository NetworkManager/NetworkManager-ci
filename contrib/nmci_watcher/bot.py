#!/usr/bin/env python3
"""Slack bot: control the NMCI watcher from the nmci-watcher channel.

Polls the channel history with the bot token (the app only has the
``groups:history`` scope) and executes commands written by the owner.
Replies go through the incoming webhook, so no ``chat:write`` scope is needed.
The bot talks to the same state as the daily watcher run, but is single
threaded: one command runs at a time, ``analyze`` can take minutes.

Commands (any message in the channel, case insensitive):

- ``analyze <test>`` / ``analyze and do MR for <test>``: deep analysis of one
  test, with a draft merge request when a fix is found
- ``<test> is solved`` or ``suppress <test>``: hide the finding until the test
  fails three builds in a row again
- ``unsuppress <test>``: show it again
- ``list`` / ``status``: what is currently failing or recurring
- ``help``
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import re
import sys
import threading
import time
from typing import List, Optional

import requests

import collect
import detect
import notify
import state as state_mod

log = logging.getLogger("nmci_watcher.bot")
API = "https://slack.com/api"
POLL_SECONDS = 60

RE_SUPPRESS = re.compile(r"^(?:suppress\s+)?[`]?([\w.-]+)[`]?\s+is\s+solved", re.I)
RE_UNSUPPRESS = re.compile(r"^unsuppress\s+[`]?([\w.-]+)[`]?", re.I)
RE_SUPPRESS_CMD = re.compile(r"^suppress\s+[`]?([\w.-]+)[`]?", re.I)
RE_ANALYZE = re.compile(
    r"^(?:analyze|analyse|analyzuj|analyzujte)\s+(?:and\s+(?:do|make|create|open)\s+(?:an?\s+)?(?:MR|merge\s+request)\s+(?:for\s+)?)?[`]?([\w.-]+)[`]?\s*(.*)",
    re.I,
)
RE_AGAIN = re.compile(r"\b(again|re-?run|fresh|znovu|je[sš]t[ěe] jednou)\b", re.I)
RE_MR = re.compile(
    r"^(?:make|open|create|do)\s+(?:an?\s+)?(?:draft\s+)?(?:MR|merge\s+request)"
    r"(?:\s+for)?\s+[`]?([\w.-]+)[`]?",
    re.I,
)
RE_YES = re.compile(
    r"^(?:yes|y|yeah|sure|ok|okay|go|go ahead|please|do it|debug it|dig in|"
    r"analyze|jo|jasn[ěe]|ano|pros[íi]m|poj[ďd]me|analyzuj)[\s.!]*$",
    re.I,
)
RE_NO = re.compile(
    r"^(?:no|n|nope|nah|release|free it|done|not now|ne|nech|uvol[ňn]|hotovo)[\s.!]*$",
    re.I,
)
RE_PROGRESS = re.compile(
    r"^(?:any|jak[ýy]|some|what(?:'s| is) the)?\s*(?:progress|status|stav|jak to jde|what.?s it doing)[\s?!.]*$",
    re.I,
)
RE_STOP = re.compile(r"^stop[\s.!]*$", re.I)
RE_RELEASE = re.compile(r"^release\s+[`]?([\w.-]+)[`]?", re.I)
RE_NOTES = re.compile(r"^notes?\s+[`]?([\w.-]+)[`]?", re.I)
RE_VERIFY = re.compile(r"^verify\s+[`]?([\w.-]+)[`?]?(?:\s+(\d+)x?)?", re.I)
RE_REPRO = re.compile(
    r"^repro(?:duce)?\s+(?:and\s+(?:do|make|create|open)\s+(?:an?\s+)?(?:MR|merge\s+request)\s+(?:for\s+)?)?[`]?([\w.-]+)[`]?",
    re.I,
)


def read_secret(env: str, path: str) -> Optional[str]:
    if env:
        value = os.environ.get(env)
        if value:
            return value.strip()
    try:
        with open(os.path.expanduser(path), encoding="utf-8") as f:
            return f.read().strip() or None
    except OSError:
        return None


class Slack:
    def __init__(self, token: str, session: Optional[requests.Session] = None):
        self.token = token
        self.session = session or requests.Session()

    def _get(self, method: str, **params) -> dict:
        resp = self.session.get(
            f"{API}/{method}",
            headers={"Authorization": f"Bearer {self.token}"},
            params=params,
            timeout=30,
        )
        try:
            body = resp.json()
        except ValueError:
            raise notify.NotifyError(f"bad JSON from slack api {method}")
        if not body.get("ok"):
            raise notify.NotifyError(f"slack api {method}: {body.get('error')}")
        return body

    def bot_user_id(self) -> str:
        return self._get("auth.test")["user_id"]

    def history(self, channel: str, oldest: Optional[str] = None) -> List[dict]:
        body = self._get(
            "conversations.history", channel=channel, oldest=oldest or "0", limit=50
        )
        return body.get("messages", [])

    def replies(
        self, channel: str, ts: str, oldest: Optional[str] = None
    ) -> List[dict]:
        body = self._get(
            "conversations.replies",
            channel=channel,
            ts=ts,
            oldest=oldest or "0",
            limit=50,
        )
        return body.get("messages", [])


RE_MENTION = re.compile(r"^(?:<@[A-Z0-9]+>\s*)+")


def parse_command(text: str) -> Optional[dict]:
    """Return the command in a message, or None when it is not a command."""
    text = RE_MENTION.sub("", text.strip())
    low = text.lower()
    bare = low.rstrip("?!.,: ")
    if bare in ("help", "list", "status", "progress"):
        return {"cmd": "help"} if bare == "help" else {"cmd": "list"}
    if low == "?":
        return {"cmd": "help"}
    if RE_STOP.match(text.strip()):
        return {"cmd": "stop"}
    if RE_PROGRESS.match(text.strip()):
        return {"cmd": "list"}
    m = RE_ANALYZE.match(text)
    if m:
        trailing = m.group(2) or ""
        test = None if m.group(1).lower() == "this" else m.group(1)
        return {
            "cmd": "analyze",
            "test": test,
            "mr": bool(
                re.search(r"\b(do|make|create|open)\b.*\b(MR|merge)", text, re.I)
            ),
            "instruction": trailing.strip() or None,
            "again": bool(RE_AGAIN.search(trailing)),
        }
    m = RE_SUPPRESS.match(text)
    if m:
        return {"cmd": "suppress", "test": m.group(1)}
    m = RE_REPRO.match(text)
    if m:
        test = None if m.group(1).lower() == "this" else m.group(1)
        return {
            "cmd": "repro",
            "test": test,
            "mr": bool(
                re.search(r"\b(do|make|create|open)\b.*\b(MR|merge)", text, re.I)
            ),
            "again": bool(RE_AGAIN.search(text)),
        }
    m = RE_MR.match(text)
    if m:
        test = None if m.group(1).lower() == "this" else m.group(1)
        return {"cmd": "mr", "test": test}
    m = RE_RELEASE.match(text)
    if m:
        test = None if m.group(1).lower() == "this" else m.group(1)
        return {"cmd": "release", "test": test}
    m = RE_NOTES.match(text)
    if m:
        return {"cmd": "notes", "test": m.group(1)}
    m = RE_VERIFY.match(text)
    if m:
        test = None if m.group(1).lower() == "this" else m.group(1)
        attempts = int(m.group(2)) if m.group(2) else None
        if attempts is not None and not 1 <= attempts <= 500:
            return None
        return {"cmd": "verify", "test": test, "attempts": attempts}
    m = RE_UNSUPPRESS.match(text)
    if m:
        return {"cmd": "unsuppress", "test": m.group(1)}
    m = RE_SUPPRESS_CMD.match(text)
    if m:
        return {"cmd": "suppress", "test": m.group(1)}
    return None


def find_test(name: str, findings: List[detect.Finding]) -> Optional[detect.Finding]:
    for f in findings:
        if f.test == name:
            return f
    matches = [f for f in findings if name in f.test]
    if len(matches) == 1:
        return matches[0]
    return None


def test_status_text(
    test: str, source_url: str, state_dir: str, verify_tls: bool = False
) -> str:
    """Everything the bot knows about ONE test - the reply to `status?`
    inside that test's thread (a bare `status` outside a thread lists
    all findings)."""
    state_path = os.path.join(state_dir, "state.json")
    st = state_mod.State(state_path)
    parts = []
    try:
        statuses = collect.collect(collect.Source(source_url, verify_tls))
        detection = detect.detect(statuses, st.seen, st.suppressed)
        finding = next((f for f in detection.findings if f.test == test), None)
        if finding:
            verdict = st.get_notified(test) or {}
            now = "failing" if finding.currently_failing else "recurring"
            projects = ", ".join(sorted({r.project_name for r in finding.records}))
            streak = (
                f"streak {finding.max_streak}"
                if finding.currently_failing
                else (
                    f"failed {finding.primary.fails_in_window} of last "
                    f"{finding.primary.window_builds} builds"
                )
            )
            cat = verdict.get("category")
            verdict_text = (
                f"{cat} ({verdict.get('confidence')})" if cat else "not classified"
            )
            parts.append(f"• {now} ({projects}): {streak}, verdict {verdict_text}")
        else:
            parts.append("• not in the current findings (nothing failing or recurring)")
    except Exception as exc:  # noqa: BLE001
        parts.append(f"• cannot read the findings: {exc}")
    if _busy() and test in (CURRENT["desc"] or ""):
        parts.append(f"• running: {CURRENT['desc']} ({_busy_line()})")
    reserved = st.get_reserved(test)
    if reserved:
        age = _age_hours(reserved.get("ts", 0))
        round_note = reserved.get("round") or "clean"
        # is the machine STILL reserved? ask Testing Farm - the request
        # stays "running" for as long as the reservation holds
        still = None
        import repro

        token = repro.read_token()
        if token and reserved.get("request_id"):
            try:
                still = repro.tf_status(token, reserved["request_id"])["state"]
            except Exception:  # noqa: BLE001 - a status reply must not fail
                still = None
        if still == "running":
            parts.append(
                f"• machine STILL reserved: `root@{reserved['host']}` "
                f"({round_note} round, request "
                f"{reserved.get('request_id')}) - say `analyze this` or "
                "`release this`"
            )
        elif still:
            parts.append(
                f"• machine NO LONGER reserved (request {still}, reserved "
                f"{age:.0f} h ago) - say `repro {test} again` for a fresh one"
            )
            # self-heal the stale entry so `analyze`/`release` don't trip on it
            st.clear_reserved(test)
            st.save()
        else:
            parts.append(
                f"• machine reserved {age:.0f} h ago: `root@{reserved['host']}` "
                f"({round_note} round, request {reserved.get('request_id')}) - "
                "reservation state unknown (no token or Testing Farm "
                "unreachable)"
            )
    previous = st.get_repro(test)
    if previous:
        age = _age_hours(previous.get("ts", 0))
        verdict = (
            f"REPRODUCED after {previous.get('attempts')} passing attempt(s)"
            if previous.get("reproduced")
            else f"did NOT reproduce in {previous.get('attempts')} attempts"
        )
        load = " under load" if previous.get("round") == "stress" else ""
        parts.append(
            f"• repro {age:.0f} h ago: {verdict}{load} on `{previous.get('host')}`"
        )
    analysis = st.get_analysis(test)
    if analysis:
        age = _age_hours(analysis.get("ts", 0))
        mr = f", draft MR {analysis['mr_url']}" if analysis.get("mr_url") else ""
        if analysis.get("proposed_fix"):
            parts.append(
                f"• analysis {age:.0f} h ago: {analysis.get('category', 'unknown')} "
                f"({analysis.get('confidence')}), a fix proposed{mr} - say "
                f"`verify {test}` to run the loop with the fix"
            )
        else:
            parts.append(
                f"• analysis {age:.0f} h ago: {analysis.get('category', 'unknown')} "
                f"({analysis.get('confidence')}), no fix proposed - the fix "
                "does not belong in the test; see the analysis `notes "
                f"{test}` for the upstream direction"
            )
    return "\n".join(parts)


def status_text(source: str, state_dir: str, verify_tls: bool = False) -> str:
    """One compact line per finding, from the cache without any model call."""
    prefix = _busy_line()
    if prefix:
        prefix += "\n\n"
    statuses = collect.collect(collect.Source(source, verify_tls))
    st = state_mod.State(os.path.join(state_dir, "state.json"))
    detection = detect.detect(statuses, st.seen, st.suppressed)
    if not detection.findings:
        return "Nothing failing and nothing recurring right now."
    lines = []
    for f in detection.findings:
        verdict = st.get_notified(f.test) or {}
        cat = verdict.get("category")
        verdict_text = (
            f"{cat} ({verdict.get('confidence')})" if cat else "not classified"
        )
        now = "failing" if f.currently_failing else "recurring"
        projects = ", ".join(sorted({r.project_name for r in f.records}))
        lines.append(f"• `{f.test}` ({projects}) — *{now}*, {verdict_text}")
    if detection.suppressed_hidden:
        lines.append("")
        lines.append(
            "Suppressed (hidden): "
            + ", ".join(f"`{t}`" for t in detection.suppressed_hidden)
        )
    return "\n".join(lines)


HELP_TEXT = """Commands (or just ask in plain words, a router figures it out):
• `analyze <test>` — deep analysis of a failing test (static: reports + git; when a repro left a reserved machine, it analyzes ON that machine)
• `analyze and do MR for <test>` — analysis + draft merge request when a fix is found
• `repro <test>` — reproduce on a disposable Testing Farm machine (same compose + NM build as the failing nightly; the machine stays reserved when it reproduces)
• `release <test>` — free the machine a repro left reserved
• `make MR <test>` — draft merge request from the fix the last analysis proposed
• `<test> is solved` / `suppress <test>` — hide the finding (returns after 3 failing builds in a row)
• `unsuppress <test>` — show a suppressed test again
• `list` / `status` / `progress` — what is running and the current findings (punctuation optional)
• `help`
The daily run at 07:30 posts news automatically."""

ROUTER_PROMPT_FILE = os.path.join(os.path.dirname(__file__), "prompts", "bot.md")


def findings_summary_for_router(args) -> Optional[str]:
    """Compact findings + suppressed list as context for the router."""
    try:
        statuses = collect.collect(collect.Source(args.source, args.verify_tls))
    except Exception as exc:  # noqa: BLE001
        log.warning("cannot collect for the router: %s", exc)
        return None
    st = state_mod.State(os.path.join(args.state_dir, "state.json"))
    detection = detect.detect(statuses, st.seen, st.suppressed)
    lines = []
    for f in detection.findings:
        verdict = st.get_notified(f.test) or {}
        cat = verdict.get("category")
        verdict_text = (
            f"{cat} ({verdict.get('confidence')})" if cat else "not classified"
        )
        now = "failing" if f.currently_failing else "recurring"
        projects = ", ".join(sorted({r.project_name for r in f.records}))
        streak = (
            f"streak {f.max_streak}"
            if f.currently_failing
            else (
                f"failed {f.primary.fails_in_window} of last {f.primary.window_builds} builds"
            )
        )
        lines.append(
            f"- {f.test} ({projects}): {now}, {streak}, verdict {verdict_text}"
        )
    if detection.suppressed_hidden:
        lines.append(
            "Suppressed (hidden by the owner): "
            + ", ".join(detection.suppressed_hidden)
        )
    return "\n".join(lines) or "(nothing failing and nothing recurring right now)"


def route_message(text: str, args) -> Optional[dict]:
    """Let the model turn a free-form message into one action."""
    import triage

    key = triage.read_key(args.key_file)
    if not key:
        return None
    context = findings_summary_for_router(args)
    if context is None:
        return None
    with open(ROUTER_PROMPT_FILE, encoding="utf-8") as f:
        system = f.read()
    user = f"CURRENT FINDINGS:\n{context}\n\nUSER MESSAGE:\n{text}"
    client = triage.Client(key)
    try:
        answer = client.chat(triage.MODELS[0], system, user)
    except triage.ModelError as exc:
        log.warning("router call failed: %s", exc)
        return None
    start = answer.find("{")
    if start == -1:
        return None
    try:
        obj, _ = json.JSONDecoder().raw_decode(answer[start:])
    except ValueError:
        return None
    return obj if isinstance(obj, dict) else None


def _age_hours(ts: float) -> float:
    import time

    return (time.time() - ts) / 3600


def _st(args):
    import state as state_mod

    return state_mod.State(os.path.join(args.state_dir, "state.json"))


def _offer_mr(test: str, result: dict, args, reply) -> None:
    """Store the analysis (ALWAYS - the notes and the last verdict are
    retrievable even without a fix) and offer a merge request."""
    if not test:
        return
    import state as state_mod

    st = state_mod.State(os.path.join(args.state_dir, "state.json"))
    st.keep_analysis(test, result)
    st.save()
    if not result.get("proposed_fix"):
        return
    reply(
        "A fix was proposed. Say `make MR this` to open a draft merge "
        "request with it."
    )


def _repro_summary(result: dict) -> str:
    import repro

    if result["reproduced"]:
        count = (
            f"{result['attempts']} passing attempt(s)"
            if result["attempts"] is not None
            else "an unknown number of attempts"
        )
        head = (
            f":rotating_light: *`{result['test']}` reproduced* on {result['host']} "
            f"({result['compose']}, {result['project']} build #{result['build']}): "
            f"failed after {count}."
        )
    else:
        head = (
            f":tada: *`{result['test']}` did not reproduce* in "
            f"{result['attempts'] if result['attempts'] is not None else repro.MAX_ATTEMPTS} "
            f"attempts on {result['host']} ({result['compose']})."
        )
    parts = [head]
    if result.get("conn_note"):
        parts.append(f":warning: {result['conn_note']}")
    investigation = result.get("investigation")
    if investigation:
        import analysis

        parts.append(analysis.format_result(investigation))
        if investigation.get("mr_url"):
            parts.append(f"Draft merge request: {investigation['mr_url']}")
    else:
        tail = "\n".join(result["output_tail"].splitlines()[-8:])
        parts.append("Last output:\n```" + tail + "```")
    return "\n".join(parts)


def action_to_command(action: dict) -> Optional[dict]:
    """Translate the router action into the same shape parse_command returns."""
    kind = action.get("action")
    # the router sometimes echoes the pronoun - normalize to None so the
    # thread context resolves it (a live 'reproduce it' became test="it")
    if action.get("test") in ("it", "this"):
        action = dict(action, test="")
    if kind == "stop":
        return {"cmd": "stop"}
    if kind in ("progress", "list"):
        return {"cmd": "list"}
    if kind == "mr":
        return {"cmd": "mr", "test": action.get("test", "")}
    if kind == "release":
        return {"cmd": "release", "test": action.get("test", "")}
    if kind == "repro":
        return {
            "cmd": "repro",
            "test": action.get("test", ""),
            "mr": bool(action.get("want_mr")),
        }
    if kind == "verify":
        return {
            "cmd": "verify",
            "test": action.get("test", ""),
            "attempts": None,
        }
    if kind == "notes":
        return {"cmd": "notes", "test": action.get("test", "")}
    if kind == "analyze":
        return {
            "cmd": "analyze",
            "test": action.get("test", ""),
            "mr": bool(action.get("want_mr")),
            "instruction": action.get("instruction") or None,
        }
    if kind == "suppress":
        return {"cmd": "suppress", "test": action.get("test", "")}
    if kind == "unsuppress":
        return {"cmd": "unsuppress", "test": action.get("test", "")}
    if kind == "list":
        return {"cmd": "list"}
    if kind == "answer":
        return {"cmd": "answer", "reply": action.get("reply", "")}
    return None


def execute(cmd: dict, args, webhook: str, reply) -> None:
    state_path = os.path.join(args.state_dir, "state.json")
    if cmd["cmd"] == "help":
        reply(HELP_TEXT)
    elif cmd["cmd"] == "stop":
        _stop_everything(args, reply)
    elif cmd["cmd"] == "list":
        if cmd.get("test"):
            reply(
                test_status_text(
                    cmd["test"], args.source, args.state_dir, args.verify_tls
                )
            )
        else:
            reply("Fetching the current state…")
            reply(status_text(args.source, args.state_dir, args.verify_tls))
    elif cmd["cmd"] == "suppress":
        st = state_mod.State(state_path)
        st.suppress(cmd["test"], reason="marked solved in Slack")
        st.save()
        reply(
            f"`{cmd['test']}` is suppressed. It disappears from the report and "
            f"notifications, and returns when it fails "
            f"{detect.SUPPRESS_BREAK_STREAK} builds in a row."
        )
    elif cmd["cmd"] == "unsuppress":
        st = state_mod.State(state_path)
        if cmd["test"] in st.suppressed:
            st.unsuppress(cmd["test"])
            st.save()
            reply(f"`{cmd['test']}` is visible again.")
        else:
            reply(f"`{cmd['test']}` was not suppressed.")
    elif cmd["cmd"] == "analyze":
        import analysis
        import repro

        def _silent_progress(text: str) -> None:
            # the model's investigation steps land in the log and in
            # `status` (the last step), not in the thread - the thread
            # gets the final answer only
            if text.startswith("_context: "):
                tokens = text[len("_context: ") :].rstrip("_")
                CURRENT["last_context"] = int(tokens)
                log.info("analyze: context %s tokens", tokens)
                return
            if text.startswith("_note: "):
                CURRENT["last_note"] = {
                    "text": text[len("_note: ") :].rstrip("_").strip(),
                    "ts": time.time(),
                }
                log.info("analyze: %s", text)
                return
            CURRENT["last_progress"] = {"text": text, "ts": time.time()}
            log.info("analyze: %s", text)

        _ask_fn = make_ask_fn(reply, _stop_flag())

        reserved = None
        if cmd["test"]:
            import state as state_mod

            st = state_mod.State(os.path.join(args.state_dir, "state.json"))
            reserved = st.get_reserved(cmd["test"])
        if reserved:
            # a repro left a machine with the live failure on it
            reply(
                f"A reserved machine from a previous repro exists "
                f"(`{reserved['host']}`). Analyzing on it…"
            )
            try:
                result = repro.analyze_on_reserved(
                    cmd["test"],
                    args,
                    want_mr=cmd["mr"],
                    progress=_silent_progress,
                    stop=_stop_flag(),
                    ask_fn=_ask_fn,
                )
            except analysis.Stopped as exc:
                reply(f":octagonal_sign: Analysis on the machine {exc}.")
                return
            except Exception as exc:  # noqa: BLE001
                log.exception("on-machine analysis failed")
                reply(
                    f"Analysis on the machine failed: `{type(exc).__name__}: {exc}` "
                    "— falling back to the static analysis…"
                )
            else:
                reply(analysis.format_result(result))
                analysis.save_notes(cmd["test"], result, args.state_dir)
                _offer_repro_after_analysis(cmd["test"], args, reply)
                _offer_mr(cmd["test"], result, args, reply)
                return
        st = _st(args)
        previous = st.get_analysis(cmd["test"])
        if (
            previous
            and not cmd.get("again")
            and _age_hours(previous.get("ts", 0)) < 24
            and previous.get("proposed_fix") is not None
        ):
            age = _age_hours(previous["ts"])
            reply(
                f"Analyzed {age:.0f} h ago — "
                + analysis.format_result(previous)
                + "\nSay `analyze this again` to re-run the analysis."
            )
            _offer_mr(cmd["test"], previous, args, reply)
            return
        reply(f"Analyzing `{cmd['test']}`, this takes a few minutes…")

        try:
            result = analysis.analyze_test(
                cmd["test"],
                args,
                want_mr=cmd["mr"],
                instruction=cmd.get("instruction"),
                progress=_silent_progress,
                stop=_stop_flag(),
                ask_fn=_ask_fn,
            )
        except analysis.Stopped as exc:
            reply(f":octagonal_sign: Analysis of `{cmd['test']}` {exc}.")
            return
        except Exception as exc:  # noqa: BLE001 - report everything to the channel
            log.exception("analysis failed")
            reply(f"Analysis of `{cmd['test']}` failed: `{type(exc).__name__}: {exc}`")
            return
        reply(analysis.format_result(result))
        analysis.save_notes(cmd["test"], result, args.state_dir)
        _offer_repro_after_analysis(cmd["test"], args, reply)
        if result.get("mr_url"):
            reply(f"Draft merge request: {result['mr_url']}")
        else:
            _offer_mr(cmd["test"], result, args, reply)
    elif cmd["cmd"] == "mr":
        import analysis

        if not cmd.get("test"):
            reply("An MR for what? Write e.g. `make MR <test>`.")
            return
        reply(f"Creating a draft merge request for `{cmd['test']}`…")
        try:
            url = analysis.make_mr_from_last_analysis(cmd["test"], args)
        except Exception as exc:  # noqa: BLE001
            log.exception("mr creation failed")
            reply(f"Merge request failed: `{type(exc).__name__}: {exc}`")
            return
        reply(f"Draft merge request: {url}")
    elif cmd["cmd"] == "release":
        import repro

        if not cmd.get("test"):
            reply("Release what? Write e.g. `release <test>`.")
            return
        reply(repro.release_machine(cmd["test"], args, progress=lambda t: reply(t)))
    elif cmd["cmd"] == "notes":
        import analysis

        notes = analysis.previous_notes(args.state_dir, cmd["test"])
        if notes:
            reply(
                f"Notes for `{cmd['test']}` ({analysis.notes_path(args.state_dir, cmd['test'])}):\n{notes}"
            )
        else:
            reply(
                f"No notes for `{cmd['test']}` yet - they are written by every analysis."
            )
    elif cmd["cmd"] == "verify":
        import repro

        if not cmd.get("test"):
            reply("Verify what? Write e.g. `verify <test>` (or `verify <test> 20x`).")
            return
        st = _st(args)
        stored = st.get_analysis(cmd["test"])
        if not stored or not stored.get("proposed_fix"):
            reply(
                f"No fix to verify for `{cmd['test']}` — run "
                f"`analyze and do MR for {cmd['test']}` first."
            )
            return
        previous = st.get_repro(cmd["test"]) or {}
        stress = previous.get("round") == "stress"
        attempts = cmd.get("attempts") or repro.VERIFY_ATTEMPTS
        load_note = " under load" if stress else ""
        reply(
            f"Verifying the proposed fix for `{cmd['test']}`: {attempts} runs "
            f"with the fix{load_note}. This can take hours - say `stop` to cancel."
        )
        try:
            result = repro.verify_test(
                cmd["test"],
                args,
                stored["proposed_fix"],
                stress=stress,
                attempts=attempts,
                compose_hint=previous.get("compose"),
                progress=lambda text: reply(text),
                stop=_stop_flag(),
            )
        except repro.analysis.Stopped as exc:
            reply(f":octagonal_sign: Verification of `{cmd['test']}` {exc}.")
            return
        except Exception as exc:  # noqa: BLE001
            log.exception("verify failed")
            reply(f"Verification failed: `{type(exc).__name__}: {exc}`")
            return
        if result["fix_holds"]:
            reply(
                f":white_check_mark: *fix holds*: `{cmd['test']}` passed "
                f"{attempts} runs with the fix{load_note} — the draft MR "
                "is ready for review."
            )
        else:
            passed = (
                f"after {result['attempts']} passing run(s)"
                if result["attempts"] is not None
                else "(first run)"
            )
            reply(
                f":rotating_light: *fix does NOT hold*: `{cmd['test']}` failed "
                f"{passed}{load_note}. Details in the artifacts "
                f"{repro.ARTIFACTS_URL}/{result['request_id']}/ - say "
                f"`analyze {cmd['test']}` to dig deeper."
            )
    elif cmd["cmd"] == "repro":
        import repro

        if not cmd.get("test"):
            reply("Which test should I reproduce? Write e.g. `repro <test>`.")
            return
        st = _st(args)
        previous = st.get_repro(cmd["test"])
        if (
            previous
            and not cmd.get("again")
            and not st.get_reserved(cmd["test"])
            and _age_hours(previous.get("ts", 0)) < 24
        ):
            verdict = (
                f"REPRODUCED after {previous.get('attempts')} passing attempt(s)"
                if previous.get("reproduced")
                else f"did NOT reproduce in {previous.get('attempts')} attempts"
            )
            reply(
                f"Repro'd { _age_hours(previous['ts']):.0f} h ago: {verdict} on "
                f"`{previous.get('host')}` ({previous.get('compose', '')}), the "
                "machine is gone. Say `repro this again` for a fresh one."
            )
            return
        reply(
            f"Reproducing `{cmd['test']}` on a disposable Testing Farm machine "
            "(no Kerberos). The whole test loop runs in the pipeline - this "
            "takes 30-90 minutes…"
        )
        try:
            result = repro.repro_test(
                cmd["test"],
                args,
                progress=lambda text: reply(text),
                stop=_stop_flag(),
            )
        except repro.analysis.Stopped as exc:
            reply(f":octagonal_sign: Repro of `{cmd['test']}` {exc}.")
            return
        except Exception as exc:  # noqa: BLE001
            log.exception("repro failed")
            reply(f"Repro of `{cmd['test']}` failed: `{type(exc).__name__}: {exc}`")
            return
        st = _st(args)
        st.keep_repro(
            cmd["test"],
            {
                "attempts": result["attempts"],
                "reproduced": result["reproduced"],
                "host": result["host"],
                "compose": result["compose"],
                "round": result.get("round"),
            },
        )
        st.save()
        reply(_repro_summary(result))
    elif cmd["cmd"] == "answer":
        reply(cmd.get("reply") or "I did not understand that.")


def load_bot_state(path: str) -> dict:
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return {"last_ts": "0", "threads": {}}


def save_bot_state(path: str, state: dict) -> None:
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        json.dump(state, f)


def run_bot(args) -> None:
    token = read_secret("SLACK_BOT_TOKEN", "~/.config/nmci-watcher/slack-bot-token")
    webhook = read_secret("SLACK_WEBHOOK_URL", "~/.config/nmci-watcher/slack-webhook")
    if not args.channel:
        args.channel = read_secret(None, "~/.config/nmci-watcher/slack-channel")
    if not token or not webhook or not args.channel:
        sys.exit("need a bot token, a webhook and a channel id")
    # a restart that killed a running job must announce it
    _running_on_start(args, webhook)
    slack = Slack(token)
    bot_id = slack.bot_user_id()
    log.info("bot user id %s, channel %s", bot_id, args.channel)
    ts_path = os.path.join(args.state_dir, "bot.json")
    state = load_bot_state(ts_path)
    threads = state.setdefault("threads", {})
    if state.get("last_ts", "0") == "0":
        # never reply to anything written before the bot started
        messages = slack.history(args.channel)
        state["last_ts"] = max((m["ts"] for m in messages), default="0")
        save_bot_state(ts_path, state)
        log.info("starting after ts %s", state["last_ts"])
    while True:
        try:
            messages = slack.history(args.channel, oldest=state["last_ts"])
        except notify.NotifyError as exc:
            log.warning("history failed: %s", exc)
            time.sleep(POLL_SECONDS)
            continue
        try:
            for msg in sorted(messages, key=lambda m: m["ts"]):
                state["last_ts"] = msg["ts"]
                if msg.get("user") == bot_id or msg.get("bot_id"):
                    continue
                if consume_ask_reply(msg):
                    log.info("ask reply: %s", msg.get("text", "")[:120])
                    continue
                cmd = parse_command(msg.get("text", ""))
                if not cmd:
                    # not a known command: let the model route the free-form message
                    action = route_message(msg.get("text", ""), args)
                    cmd = action_to_command(action) if action else None
                    if cmd is None:
                        log.info("no action for message: %s", msg.get("text"))
                        continue
                    log.info("router action: %s", cmd)
                log.info("command from %s: %s", msg.get("user"), msg.get("text"))

                def reply(text: str, ts=msg["ts"]) -> None:
                    notify.send(webhook, text, thread_ts=ts)

                if cmd.get("test"):
                    threads[msg["ts"]] = {"test": cmd["test"], "last": msg["ts"]}
                if cmd["cmd"] == "list" and not cmd.get("test"):
                    # `status` inside a thread reports THAT test only -
                    # the thread context lives for the whole day
                    context = threads.get(msg.get("thread_ts") or "")
                    if context and context.get("test"):
                        cmd = dict(cmd, test=context["test"])
                dispatch(cmd, args, webhook, reply)
        except Exception:  # noqa: BLE001 - a bad command must never kill the bot
            log.exception("command handling failed")
            # silence is the worst failure mode - tell the developer
            try:
                notify.send(
                    webhook,
                    ":rotating_light: sorry, that message failed to process "
                    "- see ~/nmci-watch/bot.log on tools",
                    thread_ts=msg["ts"],
                )
            except Exception:  # noqa: BLE001
                pass
        try:
            poll_threads(slack, threads, bot_id, args, webhook)
        except Exception:  # noqa: BLE001 - a bad thread reply must never kill the bot
            log.exception("thread polling failed")
        save_bot_state(ts_path, state)
        time.sleep(POLL_SECONDS)


CURRENT = {
    "thread": None,
    "desc": "",
    "started": None,
    "stop": threading.Event(),
    "last_progress": None,
}
LONG_COMMANDS = {"analyze", "repro", "mr", "verify"}
# how long the analysis waits for the developer's answer to an "ask"
ASK_TIMEOUT = 20 * 60


def make_ask_fn(reply, stop=None) -> callable:
    """Give the analysis agent a way to ask the developer mid-run.

    The question is posted into the Slack thread; the developer's next
    thread reply is consumed as the answer (run_bot calls
    consume_ask_reply). No answer within ASK_TIMEOUT - the analysis
    continues autonomously, a stop unblocks the wait immediately.
    """

    def ask(question: str) -> str:
        CURRENT["ask"] = {"event": threading.Event(), "answer": None}
        try:
            reply(f":thinking_face: {question}")
            pending = CURRENT["ask"]
            deadline = time.time() + ASK_TIMEOUT
            while not pending["event"].wait(10):
                if stop and stop():
                    return "(stopped)"
                if time.time() >= deadline:
                    return (
                        f"(no reply within {ASK_TIMEOUT // 60} min - "
                        "the default is YES, continuing)"
                    )
            return pending["answer"] or "(empty reply)"
        finally:
            CURRENT["ask"] = None

    return ask


def consume_ask_reply(msg: dict) -> bool:
    """A thread reply while an ask is pending answers it.

    Returns True when the message was consumed as the answer - it must
    not then be parsed as a command or routed to the model.
    """
    pending = CURRENT.get("ask")
    if not pending or not msg.get("thread_ts") or pending["event"].is_set():
        return False
    pending["answer"] = (msg.get("text") or "").strip()[:2000]
    pending["event"].set()
    return True


RUNNING_FILE = os.path.expanduser("~/nmci-watch/running.json")


def _write_running(desc: str, test: str = "") -> None:
    """The running-job state on disk - restarts must check it first."""
    try:
        with open(RUNNING_FILE, "w", encoding="utf-8") as f:
            json.dump({"desc": desc, "test": test, "ts": time.time()}, f)
    except OSError:
        pass


def _running_on_start(args, webhook) -> None:
    """A restart that killed a running job must say so - loudly."""
    try:
        with open(RUNNING_FILE, encoding="utf-8") as f:
            info = json.load(f)
    except (OSError, ValueError):
        return
    if info.get("desc"):
        log.warning("restarted while %s was running", info["desc"])
        test = info.get("test") or ""
        cmd = info["desc"].split("`")[-2] if "`" in info["desc"] else "repro"
        suggestion = f"{cmd} {test}".strip()
        try:
            notify.send(
                webhook,
                f":warning: I was restarted while `{info['desc']}` was "
                f"running - that job was lost. Say `{suggestion}` to "
                "re-run it.",
            )
        except notify.NotifyError:
            pass
    _write_running("", "")


def _busy() -> bool:
    return bool(CURRENT["thread"] and CURRENT["thread"].is_alive())


def _stop_flag():
    return CURRENT["stop"].is_set


def dispatch(cmd, args, webhook, reply) -> None:
    """Run short commands inline, long ones in a background thread."""
    if cmd["cmd"] in LONG_COMMANDS:
        if _busy():
            age = int(time.time() - (CURRENT["started"] or time.time())) // 60
            reply(
                f":hourglass: Busy — {CURRENT['desc']} is running "
                f"(started {age} min ago). Say `stop` to cancel it."
            )
            return
        CURRENT["stop"].clear()
        CURRENT["desc"] = f"`{cmd['cmd']}` {cmd.get('test') or ''}".strip()
        CURRENT["started"] = time.time()

        def run():
            def job_reply(text: str) -> None:
                CURRENT["last_progress"] = {"text": text, "ts": time.time()}
                reply(text)

            pulse_stop = _start_pulse(reply)
            _write_running(CURRENT["desc"], cmd.get("test") or "")
            try:
                execute(cmd, args, webhook, job_reply)
            except Exception:  # noqa: BLE001 - the thread must never die silently
                log.exception("job failed")
                reply(":boom: the job failed, see the bot journal")
            finally:
                pulse_stop.set()
                CURRENT["desc"] = ""
                CURRENT["ask"] = None
                CURRENT["last_note"] = None
                _write_running("")

        CURRENT["thread"] = threading.Thread(target=run, daemon=True)
        CURRENT["thread"].start()
        return
    execute(cmd, args, webhook, reply)


def _humanize_step(text: str) -> str:
    """A readable summary of what the model is doing, for `status`.

    The raw tool calls (with desktop-ci urls and git argv) say nothing
    to a human at a glance - map them to plain actions.
    """
    # drop any code block / snippet, keep the call line
    text = re.sub(r"```.*", "", text, flags=re.S).strip()
    m = re.match(r":mag: `?(git|read|report|ssh)\b`?\s*(.*)", text, re.S)
    if m:
        tool, rest = m.group(1), m.group(2).strip()
        if tool == "git":
            args = rest.split()
            sub = args[0] if args else ""
            what = {
                "log": "checking the git history of the test files",
                "show": "reading a git commit",
                "blame": "checking who last touched a line",
                "diff": "reading a diff",
                "grep": "searching the repository",
                "ls-files": "listing repository files",
            }.get(sub, f"running git {sub}" if sub else "running git")
            return what
        if tool == "read":
            path = rest.split(" lines ")[0]
            return f"reading {path}"
        if tool == "report":
            opts = re.findall(r"--[\w-]+", rest)
            if "--nm" in opts or "--nm-filter" in opts or "--nm-section-regex" in opts:
                return "extracting NM journal sections from the nightly report"
            if "--commands" in opts or "--poll" in opts:
                return "extracting the command/poll history from the nightly report"
            if "--list-sections" in opts:
                return "listing the nightly report sections"
            return "reading the nightly report"
        if tool == "ssh":
            cmd = rest.lstrip(":").strip().split("\n")[0][:80]
            return f"on the machine: {cmd}"
    # the plain phase messages (gathering evidence, repro stages, ...) are
    # already readable
    first = text.splitlines()[0][:160] if text else ""
    return first


PULSE_SECONDS = 5 * 60


def pulse_text() -> str:
    """A micro summary of the running job for the periodic thread pulse."""
    parts = []
    last = CURRENT.get("last_progress") or {}
    if last.get("text"):
        age_l = max(0, int(time.time() - last.get("ts", time.time())) // 60)
        parts.append(f"step: {_humanize_step(last['text'])} ({age_l} min ago)")
    ctx = CURRENT.get("last_context")
    if ctx:
        parts.append(f"context ~{ctx // 1000}k tokens")
    note = CURRENT.get("last_note") or {}
    if note.get("text"):
        age_n = max(0, int(time.time() - note.get("ts", time.time())) // 60)
        note_line = f"\n:memo: {note['text']} ({age_n} min ago)"
    else:
        note_line = ""
    if not parts:
        return ""
    age = int(time.time() - (CURRENT["started"] or time.time())) // 60
    head = f":hourglass: {CURRENT['desc']} — {age} min: " + ", ".join(parts)
    return head.rstrip(", ") + note_line


def _start_pulse(reply) -> threading.Event:
    """Post a micro summary into the job thread every 5 minutes."""
    stop_event = threading.Event()

    def run():
        while not stop_event.wait(PULSE_SECONDS):
            if not _busy():
                return
            try:
                text = pulse_text()
                if text:
                    reply(text)
            except Exception:  # noqa: BLE001 - a pulse must never kill the job
                log.exception("pulse failed")

    threading.Thread(target=run, daemon=True).start()
    return stop_event


def _busy_line() -> str:
    """One line about the running job, including its last known step."""
    if not _busy():
        return ""
    age = int(time.time() - (CURRENT["started"] or time.time())) // 60
    line = f":hourglass: {CURRENT['desc']} is running (started {age} min ago)."
    last = CURRENT.get("last_progress") or {}
    if last.get("text"):
        age_l = max(0, int(time.time() - last.get("ts", time.time())) // 60)
        step = _humanize_step(last["text"])
        if step:
            line += f"\nLast step ({age_l} min ago): {step}"
    ctx = CURRENT.get("last_context")
    if ctx:
        line += f"\nModel context: ~{ctx // 1000}k tokens"
    return line


def _stop_everything(args, reply) -> None:
    if _busy():
        CURRENT["stop"].set()
        reply(f":octagonal_sign: Stopping: {CURRENT['desc']}…")
        return
    # the daily watcher run is a separate service
    import subprocess

    rc = subprocess.run(
        ["systemctl", "--user", "is-active", "nmci-watcher.service"],
        capture_output=True,
        text=True,
    ).returncode
    if rc == 0:
        subprocess.run(
            ["systemctl", "--user", "stop", "nmci-watcher.service"],
            capture_output=True,
            text=True,
        )
        reply(":octagonal_sign: Stopped the daily watcher run.")
        return
    reply("Nothing is running right now.")


def _offer_repro_after_analysis(test: str, args, reply) -> None:
    """After an analysis: ask whether to reproduce it on a machine.

    yes (in the thread) starts the repro instantly, no dismisses the
    offer - the test stays in the findings, an explicit `repro <test>`
    works anytime.
    """
    st = _st(args)
    if st.get_reserved(test):
        # a machine already exists - the standard analyze/release offer
        return
    st.keep_offer(test, "repro")
    st.save()
    reply(
        f"Want to see it live? Say `yes` and I will reproduce "
        f"`{test}` on a disposable Testing Farm machine (30-90 min), "
        "`no` to dismiss. (The offer expires in 2 hours.)"
    )


def thread_decision(text: str, test: Optional[str], args) -> Optional[dict]:
    """Short yes/no answers in a thread with a pending offer."""
    if not test:
        return None
    st = _st(args)
    analysis = st.get_analysis(test)
    if analysis and analysis.get("proposed_fix"):
        if RE_YES.match(text.strip()):
            return {"cmd": "mr", "test": test}
        if RE_NO.match(text.strip()):
            return None
    if st.get_reserved(test):
        if RE_YES.match(text.strip()):
            return {"cmd": "analyze", "test": test, "mr": False, "instruction": None}
        if RE_NO.match(text.strip()):
            return {"cmd": "release", "test": test}
    # a pending 'reproduce it?' offer after an analysis: yes starts the
    # repro instantly, no dismisses it (the test stays in the findings,
    # re-offer or explicit `repro <test>` anytime)
    if st.get_offer(test):
        if RE_YES.match(text.strip()):
            return {"cmd": "repro", "test": test, "mr": False, "again": False}
        if RE_NO.match(text.strip()):
            st.clear_offer(test)
            st.save()
            return {
                "cmd": "answer",
                "reply": "Offer dismissed - say `repro " + test + "` anytime.",
            }
    return None


def poll_threads(slack, threads, bot_id, args, webhook) -> None:
    """Read new replies in known threads and run them as commands.

    A reply like "can you reproduce this?" inherits the test of the
    thread it was written in, so "this" resolves without repeating the name.
    """
    for parent_ts, info in list(threads.items()):
        try:
            replies = slack.replies(args.channel, parent_ts, oldest=info.get("last"))
        except notify.NotifyError as exc:
            log.warning("replies of %s failed: %s", parent_ts, exc)
            continue
        for msg in sorted(replies, key=lambda m: m["ts"]):
            # conversations.replies returns the 'oldest' message itself too
            if msg["ts"] <= info.get("last"):
                continue
            info["last"] = msg["ts"]
            if msg.get("user") == bot_id or msg.get("bot_id"):
                continue
            if msg["ts"] == parent_ts:
                continue
            text = msg.get("text", "")
            text = RE_MENTION.sub("", text.strip())
            test = info.get("test")
            decision = thread_decision(text, test, args)
            if decision:
                cmd = decision
            else:
                st = state_mod.State(os.path.join(args.state_dir, "state.json"))
                reserved = bool(test and st.get_reserved(test))
                context = f"(a reply in the thread about test `{test}`" if test else "("
                if reserved:
                    context += (
                        "; a Testing Farm machine from a repro is reserved for "
                        "this test and waits for the decision to analyze on it "
                        "or release it"
                    )
                context += ") "
                cmd = parse_command(text)
                if not cmd:
                    action = route_message(
                        f"{context}The developer writes: {text}", args
                    )
                    log.info("router action in %s: %s", parent_ts, action)
                    cmd = action_to_command(action) if action else None
                    if cmd is None:
                        log.info("no action for thread reply: %s", text)
                        continue
                    if cmd["cmd"] == "analyze" and not cmd.get("instruction"):
                        # a free-form thread reply routed to analyze IS the
                        # developer's focus - always pass it to the agent
                        cmd["instruction"] = text
            if (not cmd.get("test") or cmd.get("test") in ("it", "this")) and test:
                # "this"/"it" = the test of the thread
                cmd["test"] = test
            log.info("thread command in %s: %s", parent_ts, text)

            def reply(text: str, ts=parent_ts) -> None:
                notify.send(webhook, text, thread_ts=ts)

            dispatch(cmd, args, webhook, reply)


def main(argv=None) -> int:
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--source", default=os.path.expanduser("~/public_html/nm_ci_stats"))
    p.add_argument("--state-dir", default=os.path.expanduser("~/nmci-watch"))
    p.add_argument("--channel", help="Slack channel id (C...) to poll")
    p.add_argument(
        "--repo",
        default=os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..")),
    )
    p.add_argument("--key-file", help="EnMaaS key file (or env ENMAAS_API_KEY)")
    p.add_argument("--verify-tls", action="store_true")
    p.add_argument("-v", "--verbose", action="store_true")
    args = p.parse_args(argv)
    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(asctime)s %(levelname)s %(message)s",
    )
    run_bot(args)
    return 0


if __name__ == "__main__":
    sys.exit(main())
