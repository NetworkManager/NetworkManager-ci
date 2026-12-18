"""Read the nm_ci_stats cache and list the currently failing tests.

The stats generator writes jsonpickle files (``cache/<project>.json``). Objects
that appear more than once are stored as ``{"py/id": N}`` references, so the
file is not parsed with jsonpickle. Instead every full ``Build`` and ``Failure``
object is collected by walking the whole document, and the references are
ignored (a full copy of each object is always present somewhere).
"""

from __future__ import annotations

import base64
import json
import os
import re
import ssl
import time
import urllib.request
from dataclasses import dataclass, field
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from typing import Dict, Iterator, List, Optional, Tuple

CONF_RE = re.compile(
    r'project:\s*"([^"]+)"\s*,\s*name:\s*"([^"]+)"\s*,\s*os:\s*"([^"]+)"'
)
EXCLUDED_OS = ("Fedora CI",)
KIND_DOWNSTREAM = "downstream"
KIND_UPSTREAM = "upstream"
KIND_CENTOS = "centos"
KIND_RANK = {KIND_DOWNSTREAM: 0, KIND_UPSTREAM: 1, KIND_CENTOS: 2}
MAX_CACHE_AGE = 2 * 24 * 3600


@dataclass
class Project:
    project: str
    name: str
    os: str
    kind: str


@dataclass
class Build:
    id: int
    url: str
    status: str
    passed: int
    failed: int
    skipped: int
    failures: List[str]
    timestamp: Optional[datetime] = None


@dataclass
class FailureInfo:
    name: str
    permanent: bool = False
    bugzilla: Optional[str] = None
    artifact_urls: Dict[int, str] = field(default_factory=dict)


@dataclass
class TestStats:
    runs: int
    passes: int
    fails: int
    skips: int


@dataclass
class CacheData:
    builds: List[Build]
    failures: Dict[str, FailureInfo]


@dataclass
class FailureRecord:
    project: str
    project_name: str
    kind: str
    test: str
    streak: int
    permanent: bool
    bugzilla: Optional[str]
    last_build_id: int
    last_build_url: str
    first_failed_build: int
    report_url: Optional[str]
    stats: Optional[TestStats] = None
    first_failed_at: Optional[datetime] = None
    last_build_at: Optional[datetime] = None
    fails_in_window: int = 0
    window_builds: int = 0
    occurrences: List[int] = field(default_factory=list)
    builds_since_last_fail: int = 0

    @property
    def never_passed(self) -> bool:
        """Skipped before and never passed: the test has only just started to run."""
        return bool(self.stats and self.stats.passes == 0 and self.stats.skips > 0)

    @property
    def intermittent(self) -> bool:
        return bool(self.stats and self.stats.passes > 0 and self.streak <= 1)

    @property
    def currently_failing(self) -> bool:
        return self.streak >= 1


@dataclass
class ProjectStatus:
    project: Project
    last: Optional[Build]
    failures: List[FailureRecord]
    running: int = 0
    suspect: Optional[str] = None
    warning: Optional[str] = None


class Source:
    """Local directory or HTTP base URL with ``conf.js`` and ``cache/``."""

    def __init__(self, location: str, verify_tls: bool = False):
        self.location = location.rstrip("/")
        self.is_http = location.startswith(("http://", "https://"))
        self.ctx = None
        if self.is_http and not verify_tls:
            self.ctx = ssl.create_default_context()
            self.ctx.check_hostname = False
            self.ctx.verify_mode = ssl.CERT_NONE

    def read(self, rel: str) -> Tuple[str, Optional[float]]:
        """Return (text, modification time as epoch or None)."""
        if self.is_http:
            req = urllib.request.Request(f"{self.location}/{rel}")
            with urllib.request.urlopen(req, timeout=120, context=self.ctx) as resp:
                text = resp.read().decode("utf-8", errors="replace")
                lm = resp.headers.get("Last-Modified")
            mtime = parsedate_to_datetime(lm).timestamp() if lm else None
            return text, mtime
        path = os.path.join(self.location, rel)
        with open(path, encoding="utf-8", errors="replace") as f:
            text = f.read()
        return text, os.path.getmtime(path)


def project_kind(name: str, os_name: str) -> str:
    if os_name == "CentOS CI":
        return KIND_CENTOS
    if ".el" in name:
        return KIND_DOWNSTREAM
    return KIND_UPSTREAM


def parse_projects(conf_js: str) -> List[Project]:
    result = []
    for project, name, os_name in CONF_RE.findall(conf_js):
        if os_name in EXCLUDED_OS:
            continue
        result.append(Project(project, name, os_name, project_kind(name, os_name)))
    return result


def _walk(root) -> Iterator[dict]:
    stack = [root]
    while stack:
        obj = stack.pop()
        if isinstance(obj, dict):
            yield obj
            stack.extend(obj.values())
        elif isinstance(obj, list):
            stack.extend(obj)


def _decode_datetime(obj) -> Optional[datetime]:
    """Decode a pickled ``datetime`` stored by jsonpickle (first 7 bytes)."""
    try:
        data = base64.b64decode(obj["__reduce__"][1][0])
        return datetime(
            data[0] * 256 + data[1],
            data[2],
            data[3],
            data[4],
            data[5],
            data[6],
            tzinfo=timezone.utc,
        )
    except (KeyError, IndexError, TypeError, ValueError):
        return None


def _is(obj: dict, cls: str) -> bool:
    return str(obj.get("py/object", "")).endswith("." + cls)


def parse_cache(text: str) -> CacheData:
    doc = json.loads(text)
    builds: Dict[int, Build] = {}
    failures: Dict[str, FailureInfo] = {}
    for obj in _walk(doc):
        if _is(obj, "Build") and "id" in obj and obj["id"] not in builds:
            fails = obj.get("failures") or {}
            names = [k for k in fails if k != "py/id"]
            builds[obj["id"]] = Build(
                id=obj["id"],
                url=obj.get("url", ""),
                status=obj.get("status", ""),
                passed=obj.get("tests_passed", 0),
                failed=obj.get("tests_failed", 0),
                skipped=obj.get("tests_skipped", 0),
                failures=names,
                timestamp=_decode_datetime(obj.get("timestamp") or {}),
            )
        elif _is(obj, "Failure") and "name" in obj:
            info = failures.setdefault(obj["name"], FailureInfo(obj["name"]))
            info.permanent = info.permanent or bool(obj.get("permanent"))
            info.bugzilla = info.bugzilla or obj.get("bugzilla")
            for key, url in (obj.get("artifact_urls") or {}).items():
                match = re.search(r"(\d+)$", key)
                if match:
                    info.artifact_urls[int(match.group(1))] = url
    return CacheData(
        sorted(builds.values(), key=lambda b: b.id, reverse=True), failures
    )


def parse_tests(text: str) -> Dict[str, TestStats]:
    """Parse ``<project>-tests.json`` (per test counters over the history)."""
    doc = json.loads(text)
    result = {}
    for obj in doc.get("py/tuple", [{}])[:1]:
        for name, stat in obj.items():
            if isinstance(stat, dict) and "num" in stat:
                result[name] = TestStats(
                    stat.get("num", 0),
                    stat.get("num_pass", 0),
                    stat.get("num_fail", 0),
                    stat.get("num_skip", 0),
                )
    return result


def summarize(
    project: Project,
    cache: CacheData,
    tests: Optional[Dict[str, TestStats]] = None,
) -> ProjectStatus:
    finished = [b for b in cache.builds if b.status != "RUNNING"]
    running = len(cache.builds) - len(finished)
    if not finished:
        return ProjectStatus(project, None, [], running)
    last = finished[0]
    status = ProjectStatus(project, last, [], running)
    reasons = []
    if last.passed == 0:
        reasons.append("no test passed (pass=0)")
    if "UNDEFINED" in last.failures:
        reasons.append("failure named UNDEFINED")
    if reasons:
        status.suspect = ", ".join(reasons)
    # every test that failed anywhere in the cached history, newest build first
    window_fails: Dict[str, List[Build]] = {}
    index_by_id = {b.id: i for i, b in enumerate(finished)}
    for build in finished:
        for test in build.failures:
            if test != "UNDEFINED":
                window_fails.setdefault(test, []).append(build)
    for test, failing in window_fails.items():
        if test in last.failures:
            streak = 0
            for build in finished:
                if test in build.failures:
                    streak += 1
                else:
                    break
            first = finished[streak - 1]
        else:
            # not failing in the latest build: a recurring intermittent failure
            streak = 0
            first = failing[-1]
        latest_fail = failing[0]
        info = cache.failures.get(test, FailureInfo(test))
        urls = info.artifact_urls
        status.failures.append(
            FailureRecord(
                project=project.project,
                project_name=project.name,
                kind=project.kind,
                test=test,
                streak=streak,
                permanent=info.permanent,
                bugzilla=info.bugzilla,
                last_build_id=latest_fail.id,
                last_build_url=latest_fail.url,
                first_failed_build=first.id,
                report_url=urls.get(latest_fail.id)
                or (urls[max(urls)] if urls else None),
                stats=(tests or {}).get(test),
                first_failed_at=first.timestamp,
                last_build_at=latest_fail.timestamp,
                fails_in_window=len(failing),
                window_builds=len(finished),
                occurrences=[b.id for b in failing],
                builds_since_last_fail=index_by_id[latest_fail.id],
            )
        )
    return status


def collect(
    source: Source, now: Optional[float] = None, max_age: int = MAX_CACHE_AGE
) -> List[ProjectStatus]:
    now = time.time() if now is None else now
    conf, _ = source.read("conf.js")
    result = []
    for project in parse_projects(conf):
        try:
            text, mtime = source.read(f"cache/{project.project}.json")
            cache = parse_cache(text)
        except (OSError, ValueError) as exc:
            result.append(
                ProjectStatus(project, None, [], warning=f"cannot read cache: {exc}")
            )
            continue
        try:
            tests_text, _ = source.read(f"cache/{project.project}-tests.json")
            tests = parse_tests(tests_text)
        except (OSError, ValueError):
            tests = None
        status = summarize(project, cache, tests)
        if mtime is not None and now - mtime > max_age:
            status.warning = "cache is older than %d hours" % (max_age // 3600)
            status.failures = []
        result.append(status)
    return result
