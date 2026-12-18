"""Markdown report."""

from __future__ import annotations

import datetime
from typing import Dict, List, Optional

from collect import KIND_CENTOS, KIND_DOWNSTREAM, KIND_UPSTREAM
from detect import SUPPRESS_BREAK_STREAK, Detection, Finding

SECTIONS = (
    (KIND_DOWNSTREAM, "Downstream nightly (RHEL packages)"),
    (KIND_UPSTREAM, "Upstream nightly on RHEL"),
    (KIND_CENTOS, "CentOS Stream"),
)
FLAG_TEXT = {
    "new": "new",
    "persistent": "persistent",
    "never_passed": "never passed (only just started to run)",
    "intermittent": "intermittent",
    "recurring": "recurring in the cached history",
    "multi_project": "several projects",
}


def _flags(finding: Finding) -> str:
    return ", ".join(FLAG_TEXT[f] for f in FLAG_TEXT if f in finding.flags)


def _projects(finding: Finding) -> str:
    parts = []
    for r in finding.records:
        text = f"{r.project_name} (streak {r.streak}"
        if r.fails_in_window >= 2:
            text += f", failed {r.fails_in_window} of last {r.window_builds}"
        parts.append(text + ")")
    return ", ".join(parts)


def _entry(
    finding: Finding,
    result: Optional[dict],
    error: Optional[str],
    context: Optional[List[str]] = None,
) -> List[str]:
    p = finding.primary
    lines = [f"#### `{finding.test}`", "", f"- projects: {_projects(finding)}"]
    flags = _flags(finding)
    if flags:
        lines.append(f"- flags: {flags}")
    build = f"[build #{p.last_build_id}]({p.last_build_url})"
    report = f", [report]({p.report_url})" if p.report_url else ""
    lines.append(f"- latest: {build}{report}")
    if p.fails_in_window >= 2:
        ids = ", ".join(f"#{i}" for i in p.occurrences[:10])
        more = len(p.occurrences) - 10
        lines.append(
            f"- failed in {p.fails_in_window} of the last {p.window_builds} builds"
            f" (newest first): {ids}" + (f", {more} more" if more > 0 else "")
        )
    if p.streak and p.first_failed_at:
        lines.append(
            f"- first failed: build #{p.first_failed_build} on {p.first_failed_at:%Y-%m-%d}"
        )
    if context:
        lines.append("- context:")
        lines += ["  - " + c[2:] if c.startswith("- ") else "  - " + c for c in context]
    if result:
        lines.append(
            f"- **{result['category']}**, confidence {result['confidence']}"
            + (f" (model `{result['model']}`)" if result.get("model") else "")
        )
        lines.append(f"- {result['summary']}")
        if result.get("unverified_evidence"):
            lines.append("- warning: some quoted evidence was not found in the log")
        if result.get("risky_suggestion"):
            lines.append("- warning: the advice mentions weakening the test, check it")
        for item in result["evidence"]:
            mark = "" if item["source"] else " (not found)"
            lines.append(f"  - `{item['quote']}`{mark}")
        lines.append(f"- next step: {result['next_step']}")
    elif error:
        lines.append(f"- not analysed: {error}")
    lines.append("")
    return lines


def render(
    detection: Detection,
    results: Dict[str, dict],
    errors: Dict[str, str],
    warnings: List[str],
    now: Optional[datetime.datetime] = None,
    contexts: Optional[Dict[str, List[str]]] = None,
) -> str:
    contexts = contexts or {}
    now = now or datetime.datetime.now()
    out = [f"# NMCI watcher report {now:%Y-%m-%d %H:%M}", ""]
    findings = detection.findings
    current = [f for f in findings if f.currently_failing]
    recurring = [f for f in findings if not f.currently_failing]
    note = (
        "Machine generated, a model classified the failures: check the evidence "
        "before acting."
        if results
        else "Machine generated, the failures were not classified by a model."
    )
    if recurring:
        out.append(
            f"{len(current)} failing test(s) and {len(recurring)} recurring "
            f"(passing now, failing repeatedly in the cached history) test(s) "
            "in RHEL and CentOS Stream projects. " + note
        )
    else:
        out.append(
            f"{len(findings)} failing test(s) in RHEL and CentOS Stream projects. {note}"
        )
    out.append("")
    if findings:
        out += ["| test | projects | streak | category |", "|---|---|---|---|"]
        for f in findings:
            res = results.get(f.test)
            cat = f"{res['category']} ({res['confidence']})" if res else "-"
            names = ", ".join(r.project_name for r in f.records)
            if f.currently_failing:
                streak = str(f.max_streak)
            else:
                r = f.primary
                streak = f"0 ({r.fails_in_window}/{r.window_builds})"
            out.append(f"| `{f.test}` | {names} | {streak} | {cat} |")
        out.append("")
    for kind, title in SECTIONS:
        group = [f for f in current if f.primary.kind == kind]
        if not group:
            continue
        out += [f"## {title}", ""]
        for f in group:
            out += _entry(
                f, results.get(f.test), errors.get(f.test), contexts.get(f.test)
            )
    if recurring:
        out += ["## Recurring (passing in the latest build)", ""]
        for f in recurring:
            out += _entry(
                f, results.get(f.test), errors.get(f.test), contexts.get(f.test)
            )
    if detection.suppressed_hidden:
        out += ["## Suppressed (hidden until they fail again)", ""]
        out += [
            f"- `{t}` (hidden since the owner marked it solved; "
            "it returns to the report when it fails "
            f"{SUPPRESS_BREAK_STREAK} builds in a row)"
            for t in detection.suppressed_hidden
        ]
        out.append("")
    if detection.suspects:
        out += ["## Build or infrastructure suspects", ""]
        for s in detection.suspects:
            url = s.last.url if s.last else ""
            out.append(f"- {s.project.name}: {s.suspect} ([build]({url}))")
        out.append("")
    if detection.resolved:
        out += ["## No longer failing", ""]
        out += [
            f"- `{k.split('|', 1)[1]}` in {k.split('|', 1)[0]}"
            for k in detection.resolved
        ]
        out.append("")
    if warnings:
        out += ["## Warnings", ""] + [f"- {w}" for w in warnings] + [""]
    return "\n".join(out)
