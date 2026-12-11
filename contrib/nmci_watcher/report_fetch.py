"""Download a FAIL report and cut it down to what a model should see.

The section handling follows analyze_fail_report.py from the
nmci-testing skill: reports are HTML with embedded sections, big logs are
gzip+base64 inside ``<span compressed="true" data="...">``.
"""

from __future__ import annotations

import base64
import gzip
import re
import ssl
import urllib.request
from dataclasses import asdict, dataclass
from typing import List, Optional

from bs4 import BeautifulSoup

COMMAND_RE = re.compile(
    r"^-{10,}\n"
    r"\((?P<index>[\d.,]+)\) Command `(?P<cmd>.*?)`\n"
    r"[^\n]*returned (?P<rc>-?\d+) in (?P<duration>[\d.]+)s[^\n]*\n"
    r"(?P<output>.*?)"
    r"(?=^-{10,}\n(?:\([\d.,]+\) Command |\s*\Z)|\Z)",
    re.DOTALL | re.MULTILINE,
)
TRACE_END = re.compile(r"\n\s*\n(?:SKIP|PASS|FAIL|PASSED|FAILED)\b")
MAX_FAILED_COMMANDS = 3
COMMAND_OUTPUT_LINES = 6
MAX_MESSAGE_LINES = 25
TRACEBACK_TAIL = 12
JOURNAL_CAP = 80
JOURNAL_HEAD = 20
LINE_CAP = 240

INFRA_PATTERNS = [
    (r"No space left on device", "infra: disk full on test host"),
    (
        r"Could not resolve host|Temporary failure in name resolution",
        "infra: DNS or mirror unreachable",
    ),
    (r"duffy|provisioning", "infra: provisioning issue"),
    (
        r"Connection (reset|refused).*(mirror|repo|dnf|yum)",
        "infra: package repo unreachable",
    ),
]
CODE_PATTERNS = [
    (r"Segmentation fault|core dumped|coredump|SIGSEGV|SIGABRT", "code: process crash"),
    (
        r"TimeoutExpired|timed out after|StepTimeoutError",
        "timeout of a command or step",
    ),
    (r"AssertionError", "assertion failure"),
]


class FetchError(Exception):
    pass


@dataclass
class Excerpt:
    error_text: str
    traceback_tail: str
    journal: str
    nm_version: Optional[str]
    device: Optional[str]
    hint: str
    commands: str = ""

    def to_dict(self) -> dict:
        return asdict(self)


def fetch_html(url: str, verify_tls: bool = False, timeout: int = 120) -> str:
    ctx = None
    if not verify_tls:
        ctx = ssl.create_default_context()
        ctx.check_hostname = False
        ctx.verify_mode = ssl.CERT_NONE
    try:
        with urllib.request.urlopen(url, timeout=timeout, context=ctx) as resp:
            return resp.read().decode("utf-8", errors="replace")
    except OSError as exc:
        raise FetchError(f"cannot download {url}: {exc}") from exc


def _section_text(pre) -> str:
    span = pre.find("span", attrs={"compressed": "true"})
    if span is not None and span.get("data"):
        raw = gzip.decompress(base64.b64decode(span["data"])).decode(
            "utf-8", errors="replace"
        )
        if span.get("mime") == "text/html":
            return BeautifulSoup(raw, "html.parser").get_text()
        return raw
    span = pre.find("span", attrs={"mime": "text/plain"})
    return span.get_text() if span is not None else ""


def _find_section(soup, label_regex: str) -> Optional[str]:
    pattern = re.compile(label_regex)
    for button in soup.find_all("div", class_="embed-button"):
        if pattern.match(button.get_text(strip=True)):
            hash_part = button.get("id", "").replace("embed_button_", "")
            pre = soup.find("pre", id=f"embed_{hash_part}")
            if pre is not None:
                return _section_text(pre)
    return None


def failed_commands(soup) -> str:
    """The last commands that exited with a non-zero code, with a bit of output.

    Many failures have an empty assertion message and the real cause is only
    visible in the Commands sections (a ping that lost all packets, ...).
    """
    found = []
    for button in soup.find_all("div", class_="embed-button"):
        if "Command" not in button.get_text(strip=True):
            continue
        hash_part = button.get("id", "").replace("embed_button_", "")
        pre = soup.find("pre", id=f"embed_{hash_part}")
        if pre is None:
            continue
        for m in COMMAND_RE.finditer(_section_text(pre) + "\n\n"):
            if int(m.group("rc")) != 0:
                found.append(m)
    lines = []
    for m in found[-MAX_FAILED_COMMANDS:]:
        out = [
            x.rstrip()[:LINE_CAP] for x in m.group("output").splitlines() if x.strip()
        ]
        lines.append(
            f"({m.group('index')}) exit {m.group('rc')} in {m.group('duration')}s: "
            f"{m.group('cmd')[:LINE_CAP]}"
        )
        lines += ["    " + x for x in out[:COMMAND_OUTPUT_LINES]]
    return "\n".join(lines)


def _clean_lines(text: str) -> List[str]:
    lines = []
    for line in text.splitlines():
        line = line.rstrip()
        if not line.strip() or line.strip() == "Download":
            continue
        lines.append(line[:LINE_CAP])
    return lines


def _error_chunk(soup) -> str:
    body = soup.get_text("\n")
    start = body.find("Error Message")
    if start == -1:
        return ""
    end = re.search(r"\(\d+\)\s*Status After Scenario", body[start:])
    return body[start : start + end.start()] if end else body[start:]


def hint_for(text: str) -> str:
    for pattern, label in INFRA_PATTERNS + CODE_PATTERNS:
        if re.search(pattern, text, re.I):
            return label
    return "unknown"


def journal_excerpt(nm_log: str, device: Optional[str], cap: int = JOURNAL_CAP) -> str:
    """Warnings, errors and info lines about the failing device, no trace/debug."""
    dev = re.compile(r"\(" + re.escape(device) + r"\)") if device else None
    kept: List[str] = []
    previous = None
    for line in nm_log.splitlines():
        if line.startswith(("<warn>", "<error>")):
            pass
        elif line.startswith("<info>") and dev and dev.search(line):
            pass
        else:
            continue
        normalized = re.sub(r"\[\d+\.\d+\]", "", line)
        if normalized == previous:
            continue
        previous = normalized
        kept.append(line[:LINE_CAP])
    if len(kept) > cap:
        kept = kept[:JOURNAL_HEAD] + ["... (cut) ..."] + kept[-(cap - JOURNAL_HEAD) :]
    return "\n".join(kept)


def make_excerpt(html: str) -> Excerpt:
    soup = BeautifulSoup(html, "lxml")
    chunk = _error_chunk(soup)
    message, _, trace = chunk.partition("Error Traceback")
    trace = TRACE_END.split(trace, maxsplit=1)[0]
    message = message.replace("Error Message", "", 1)
    lines = _clean_lines(message)
    if len(lines) > MAX_MESSAGE_LINES:
        lines = lines[:5] + ["... (cut) ..."] + lines[-(MAX_MESSAGE_LINES - 5) :]
    error_text = "\n".join(lines)
    trace_lines = _clean_lines(trace)
    traceback_tail = "\n".join(trace_lines[-TRACEBACK_TAIL:]) if message else ""
    if not message.strip() and trace_lines:
        error_text = "\n".join(trace_lines[-MAX_MESSAGE_LINES:])
        traceback_tail = ""
    device = None
    match = re.search(r"NM_DEVICE=([\w.:-]+)", chunk)
    if match:
        device = match.group(1)
    nm_log = _find_section(soup, r"\(\d+\)\s*NM$") or ""
    version = re.search(r"NetworkManager \(version ([^)]+)\)", nm_log)
    return Excerpt(
        error_text=error_text,
        traceback_tail=traceback_tail,
        journal=journal_excerpt(nm_log, device),
        commands=failed_commands(soup),
        nm_version=version.group(1) if version else None,
        device=device,
        hint=hint_for(chunk),
    )
