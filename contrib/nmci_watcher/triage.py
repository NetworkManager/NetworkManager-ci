"""Ask a free EnMaaS model to classify a failure, and check what it says."""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import time
from typing import Callable, List, Optional

import requests

from collect import KIND_CENTOS, KIND_DOWNSTREAM
from detect import Finding
from report_fetch import Excerpt

BASE_URL = "https://api.enmaas.devshift.net/v1"
MODELS = [
    "rits/zai-org/glm-5-3",
]
# None means the model decides (adaptive reasoning); "high" caps it lower
# than the adaptive default in probes, so both are worth measuring.
REASONING_EFFORT = "high"
CATEGORIES = (
    "nm_regression",
    "backport_or_gate",
    "test_bug",
    "environment",
    "infra",
    "flaky",
    "unknown",
)
CONFIDENCE = ("low", "medium", "high")
RETRY_STATUS = (429, 500, 502, 503, 504)
RETRY_DELAYS = (5, 20, 60)
RISKY = re.compile(
    r"\b(xfail|(increase|raise|extend)\s+(the\s+)?timeouts?|relax|weaken|"
    r"skip\s+the\s+test|disable\s+the\s+test)\b",
    re.I,
)
PROMPT_FILE = os.path.join(os.path.dirname(__file__), "prompts", "triage.md")
KIND_TEXT = {
    KIND_DOWNSTREAM: "DOWNSTREAM nightly (RHEL distro package, what customers get)",
    KIND_CENTOS: "CentOS Stream CI (small public CI, no nested virtualization)",
    "upstream": "UPSTREAM nightly (copr build of an upstream NetworkManager branch)",
}


class ModelError(Exception):
    pass


class Client:
    def __init__(
        self,
        key: str,
        base_url: str = BASE_URL,
        session: Optional[requests.Session] = None,
        sleep: Callable[[float], None] = time.sleep,
    ):
        self.key = key
        self.base_url = base_url
        self.session = session or requests.Session()
        self.sleep = sleep
        self.calls = 0
        self.last_finish = None
        self.last_tokens = None
        self.last_prompt_tokens = None

    def chat(self, model: str, system: str, user: str) -> str:
        # no max_tokens limit: GLM 5.3 spends a lot of tokens on reasoning
        # before the answer and EnMaaS runs it in-house, so the limit was the
        # only reason answers came back empty (finish_reason=length).
        payload = {
            "model": model,
            "temperature": 0,
            "messages": [
                {"role": "system", "content": system},
                {"role": "user", "content": user},
            ],
        }
        if REASONING_EFFORT:
            payload["reasoning_effort"] = REASONING_EFFORT
        headers = {"Authorization": f"Bearer {self.key}"}
        last = "no attempt"
        for delay in (0,) + RETRY_DELAYS:
            if delay:
                self.sleep(delay)
            self.calls += 1
            try:
                resp = self.session.post(
                    f"{self.base_url}/chat/completions",
                    headers=headers,
                    json=payload,
                    timeout=180,
                )
            except requests.RequestException as exc:
                last = f"request failed: {type(exc).__name__}"
                logging.warning("model call retrying: %s", last)
                continue
            if resp.status_code in RETRY_STATUS:
                last = f"HTTP {resp.status_code}"
                logging.warning("model call retrying: %s", last)
                continue
            if resp.status_code != 200:
                raise ModelError(f"HTTP {resp.status_code}")
            try:
                body = resp.json()
                choice = body["choices"][0]
                self.last_finish = choice.get("finish_reason")
                self.last_tokens = (body.get("usage") or {}).get("completion_tokens")
                self.last_prompt_tokens = (body.get("usage") or {}).get("prompt_tokens")
                return choice["message"].get("content") or ""
            except (ValueError, KeyError, IndexError) as exc:
                raise ModelError("unexpected response format") from exc
        raise ModelError(f"gave up after retries ({last})")


def load_system_prompt() -> str:
    with open(PROMPT_FILE, encoding="utf-8") as f:
        return f.read()


def normalize_error(text: str) -> str:
    text = re.sub(
        r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}", "UUID", text
    )
    text = re.sub(r"\d+(\.\d+)*", "N", text)
    return re.sub(r"\s+", " ", text).strip()


def cache_key(finding: Finding, excerpt: Excerpt, extra: str = "") -> str:
    base = "|".join(
        [
            finding.test,
            finding.primary.kind,
            normalize_error(excerpt.error_text),
            normalize_error(extra),
        ]
    )
    return hashlib.sha256(base.encode()).hexdigest()[:16]


def build_facts(
    finding: Finding,
    excerpt: Excerpt,
    scenarios: List[dict],
    extra: Optional[List[str]] = None,
) -> str:
    p = finding.primary
    lines = [
        f"- test: {finding.test}",
        f"- project: {p.project_name} - {KIND_TEXT[p.kind]}",
    ]
    if p.streak:
        lines.append(
            f"- failing in the last {p.streak} build(s) in a row, first failed build #{p.first_failed_build}, last #{p.last_build_id}, permanent flag = {p.permanent}"
        )
        if p.fails_in_window > p.streak:
            ids = ", ".join(f"#{i}" for i in p.occurrences[p.streak :][:10])
            lines.append(
                f"- it also failed in {p.fails_in_window - p.streak} earlier build(s), not in a row: {ids}"
            )
    else:
        ids = ", ".join(f"#{i}" for i in p.occurrences[:10])
        when = (
            f", the last one {p.builds_since_last_fail} build(s) ago"
            if p.builds_since_last_fail > 1
            else ""
        )
        lines.append(
            f"- the test PASSES in the latest build, but failed in {p.fails_in_window} of the last {p.window_builds} builds (with passes in between{when}): {ids}"
        )
    if p.first_failed_at:
        lines.append(f"- first failed on {p.first_failed_at:%Y-%m-%d}")
    if p.stats:
        s = p.stats
        lines.append(
            f"- history of this test in this project: {s.runs} builds, {s.passes} passed, {s.fails} failed, {s.skips} skipped"
        )
        if p.never_passed:
            lines.append(
                "- the test never passed and was skipped before, so it has only just started to run"
            )
        elif p.intermittent:
            lines.append(
                "- the test passes most of the time, this failure is not a streak"
            )
    others = sorted(
        (r for r in finding.records if r is not p), key=lambda r: r.project_name
    )
    if others:
        parts = []
        for r in others:
            if r.streak:
                text = f"{r.project_name} (streak {r.streak}"
                if r.fails_in_window > r.streak:
                    text += f", {r.fails_in_window} of last {r.window_builds} builds"
                text += ")"
            elif r.fails_in_window:
                text = (
                    f"{r.project_name} (passing now, failed "
                    f"{r.fails_in_window} of last {r.window_builds} builds)"
                )
            else:
                text = r.project_name
            parts.append(text)
        lines.append("- the same test in other projects: " + ", ".join(parts))
    if excerpt.nm_version:
        lines.append(f"- NetworkManager version in the run: {excerpt.nm_version}")
    if excerpt.hint != "unknown":
        lines.append(f"- cheap pre-classification of the error text: {excerpt.hint}")
    lines.extend(extra or [])
    for sc in scenarios[:3]:
        lines.append(f"- scenario ({sc['file']}): {sc['title']}")
        lines.append("  tags: " + " ".join(sc["tags"]))
        if sc["commentary"]:
            lines.append("  purpose: " + sc["commentary"])
    return "\n".join(lines)


def build_user_prompt(facts: str, excerpt: Excerpt) -> str:
    parts = ["FACTS:", facts, "", "LOG:", "error message:", excerpt.error_text]
    if excerpt.traceback_tail:
        parts += ["traceback (tail):", excerpt.traceback_tail]
    if excerpt.commands:
        parts += ["", "last commands with a non-zero exit code:", excerpt.commands]
    if excerpt.journal:
        parts += ["", "NetworkManager journal (filtered):", excerpt.journal]
    return "\n".join(parts)


def _norm(text: str) -> str:
    return re.sub(r"\s+", " ", text).strip()


def parse_result(text: str) -> Optional[dict]:
    """Return a validated result dict, or None if no usable JSON was given."""
    start = text.find("{")
    if start == -1:
        return None
    try:
        obj, _ = json.JSONDecoder().raw_decode(text[start:])
    except ValueError:
        return None
    if not isinstance(obj, dict):
        return None
    category = obj.get("category")
    confidence = obj.get("confidence")
    evidence = obj.get("evidence")
    return {
        "category": category if category in CATEGORIES else "unknown",
        "confidence": confidence if confidence in CONFIDENCE else "low",
        "summary": str(obj.get("summary", "")),
        "evidence": [str(e) for e in evidence] if isinstance(evidence, list) else [],
        "next_step": str(obj.get("next_step", "")),
        "category_valid": category in CATEGORIES,
    }


def check_result(result: dict, facts: str, log: str) -> dict:
    """Verify quotes, and flag risky advice. Unverified quotes lower the confidence."""
    sources = {"facts": _norm(facts), "log": _norm(log)}
    checked = []
    for quote in result["evidence"]:
        where = next((n for n, t in sources.items() if _norm(quote) in t), None)
        checked.append({"quote": quote, "source": where})
    result["evidence"] = checked
    if not result.pop("category_valid"):
        result["confidence"] = "low"
    if any(c["source"] is None for c in checked):
        result["confidence"] = "low"
        result["unverified_evidence"] = True
    if RISKY.search(result["next_step"]) or RISKY.search(result["summary"]):
        result["risky_suggestion"] = True
    return result


def unknown_result(reason: str) -> dict:
    return {
        "category": "unknown",
        "confidence": "low",
        "summary": reason,
        "evidence": [],
        "next_step": "Analyse manually.",
    }


def triage(
    client: Client,
    finding: Finding,
    excerpt: Excerpt,
    scenarios: List[dict],
    models: List[str],
    system: Optional[str] = None,
    extra: Optional[List[str]] = None,
) -> dict:
    system = system or load_system_prompt()
    facts = build_facts(finding, excerpt, scenarios, extra)
    user = build_user_prompt(facts, excerpt)
    log = "\n".join(
        [excerpt.error_text, excerpt.traceback_tail, excerpt.commands, excerpt.journal]
    )
    errors = []
    for model in models:
        for _ in range(2):
            try:
                text = client.chat(model, system, user)
            except ModelError as exc:
                errors.append(f"{model}: {exc}")
                break
            result = parse_result(text)
            if result:
                out = check_result(result, facts, log)
                out["model"] = model
                return out
            errors.append(
                f"{model}: no valid JSON, got {text[:100]!r} "
                f"(finish={client.last_finish}, tokens={client.last_tokens})"
            )
    out = unknown_result("The model gave no usable answer: " + "; ".join(errors))
    out["model"] = None
    return out


def read_key(path: Optional[str]) -> Optional[str]:
    key = os.environ.get("ENMAAS_API_KEY")
    if key:
        return key.strip()
    path = path or os.path.expanduser("~/.config/nmci-watcher/enmaas.key")
    try:
        with open(path, encoding="utf-8") as f:
            return f.read().strip()
    except OSError:
        return None
