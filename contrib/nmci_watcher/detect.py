"""Turn the collected failures into prioritised findings (no model involved)."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Dict, List, Set

from collect import KIND_RANK, FailureRecord, ProjectStatus

# a recurring failure is only reported while its most recent failure is
# fresher than this many builds, otherwise it is old news
RECENT_BUILDS = 10

# a suppressed test stays hidden until it fails this many builds in a row
SUPPRESS_BREAK_STREAK = 3


@dataclass
class Finding:
    test: str
    records: List[FailureRecord]
    flags: Set[str] = field(default_factory=set)

    @property
    def max_streak(self) -> int:
        return max(r.streak for r in self.records)

    @property
    def kind_rank(self) -> int:
        return min(KIND_RANK[r.kind] for r in self.records)

    @property
    def primary(self) -> FailureRecord:
        """The record that is analysed: downstream first, then longest streak."""
        return sorted(
            self.records, key=lambda r: (KIND_RANK[r.kind], -r.streak, r.project)
        )[0]

    @property
    def currently_failing(self) -> bool:
        return any(r.currently_failing for r in self.records)


@dataclass
class Detection:
    findings: List[Finding]
    suspects: List[ProjectStatus]
    resolved: List[str]
    suppressed_hidden: List[str] = None

    def __post_init__(self):
        if self.suppressed_hidden is None:
            self.suppressed_hidden = []


def record_key(record: FailureRecord) -> str:
    return f"{record.project}|{record.test}"


def detect(
    statuses: List[ProjectStatus],
    seen: Dict[str, dict],
    suppressed: Dict[str, dict] = None,
) -> Detection:
    suppressed = suppressed or {}
    by_test: Dict[str, List[FailureRecord]] = {}
    current = set()
    for status in statuses:
        for record in status.failures:
            by_test.setdefault(record.test, []).append(record)
            current.add(record_key(record))
    findings = []
    hidden = []
    for test, records in by_test.items():
        finding = Finding(test, records)
        if any(r.fails_in_window >= 2 for r in records):
            finding.flags.add("recurring")
        if not finding.currently_failing and not any(
            r.fails_in_window >= 2 and r.builds_since_last_fail <= RECENT_BUILDS
            for r in records
        ):
            # passing now, and either a single failure or only old ones:
            # not worth a report
            continue
        if test in suppressed:
            if finding.max_streak < SUPPRESS_BREAK_STREAK:
                # hidden by an owner: show nothing until it breaks the streak
                hidden.append(test)
                continue
        if any(record_key(r) not in seen for r in records):
            finding.flags.add("new")
        if any(r.streak >= 2 or r.permanent for r in records):
            finding.flags.add("persistent")
        if any(r.never_passed for r in records):
            finding.flags.add("never_passed")
        if all(r.intermittent for r in records):
            finding.flags.add("intermittent")
        if len({r.project for r in records}) > 1:
            finding.flags.add("multi_project")
        if any(r.kind == "downstream" for r in records):
            finding.flags.add("downstream")
        findings.append(finding)
    findings.sort(key=lambda f: (f.kind_rank, -f.max_streak, f.test))
    suspects = [s for s in statuses if s.suspect]
    resolved = sorted(k for k in seen if k not in current)
    return Detection(findings, suspects, resolved, hidden)
