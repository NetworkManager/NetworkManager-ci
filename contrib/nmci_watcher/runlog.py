"""Append-only JSONL log of what the watcher did, one line per run.

The file (``<state dir>/runs.jsonl``) is the memory of the system: what was
detected, what the model said, what was reported where and what was
notified, so later runs and humans can look up the history.
"""

from __future__ import annotations

import datetime
import json
import os
from typing import Dict, List, Optional


def build_entry(
    started: float,
    detection,
    results: Dict[str, dict],
    errors: Dict[str, str],
    contexts: Dict[str, List[str]],
    warnings: List[str],
    model_calls: int,
    report_path: Optional[str],
    notified: Optional[bool],
    notification_error: Optional[str] = None,
    new: Optional[List[str]] = None,
    changed: Optional[List[str]] = None,
    resolved: Optional[List[str]] = None,
    now: Optional[float] = None,
) -> dict:
    import time

    now = time.time() if now is None else now
    findings = []
    for f in detection.findings:
        result = results.get(f.test)
        entry = {
            "test": f.test,
            "projects": sorted(r.project_name for r in f.records),
            "flags": sorted(f.flags),
            "max_streak": f.max_streak,
            "failing_now": f.currently_failing,
        }
        if result:
            entry.update(
                {
                    "category": result["category"],
                    "confidence": result["confidence"],
                    "summary": result["summary"],
                    "model": result.get("model"),
                    "evidence_verified": not result.get("unverified_evidence"),
                    "risky_suggestion": bool(result.get("risky_suggestion")),
                }
            )
        if f.test in errors:
            entry["error"] = errors[f.test]
        if f.test in contexts:
            entry["context"] = contexts[f.test]
        findings.append(entry)
    return {
        "ts": datetime.datetime.fromtimestamp(now).isoformat(timespec="seconds"),
        "duration_s": round(now - started, 1),
        "failing": sum(1 for f in detection.findings if f.currently_failing),
        "recurring": sum(1 for f in detection.findings if not f.currently_failing),
        "model_calls": model_calls,
        "report": report_path,
        "new": new or [],
        "changed": changed or [],
        "resolved": resolved or [],
        "notified": notified,
        "notification_error": notification_error,
        "warnings": warnings,
        "findings": findings,
    }


def append(path: str, entry: dict) -> None:
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    with open(path, "a", encoding="utf-8") as f:
        f.write(json.dumps(entry, indent=None, default=str) + "\n")
