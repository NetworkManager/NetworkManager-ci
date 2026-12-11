"""Context for a failing test from Jira and GitLab (read only, optional).

The ticket keys come from the tags of the scenario (``@RHEL-210893``). Jira on
redhat.atlassian.net needs an e-mail and an API token (env ``JIRA_EMAIL`` and
``JIRA_API_TOKEN``, or the file ``~/.config/nmci-watcher/jira`` with the e-mail
on the first and the token on the second line). Without them this is skipped.
The custom field ids were found empirically, see jira_backport_lookup.py in
the nmci-testing skill.
"""

from __future__ import annotations

import os
import re
from typing import Dict, List, Optional, Tuple

import requests

JIRA_BASE = "https://redhat.atlassian.net"
GITLAB_API = "https://gitlab.freedesktop.org/api/v4"
FIELD_NVR = "customfield_10578"
FIELD_LINKS = "customfield_10875"
FIELD_ERRATA = "customfield_10626"
FIELDS = (
    "summary,status,fixVersions,versions,issuelinks,"
    f"{FIELD_NVR},{FIELD_LINKS},{FIELD_ERRATA}"
)
KEY_TAG = re.compile(r"^@((?:RHEL|NMT)-\d+)$")
MR_URL = re.compile(
    r"https://gitlab\.freedesktop\.org/([^\s|\]]+?)/(?:-/)?merge_requests/(\d+)"
)
DIST = re.compile(r"\.(el\d+(?:_\d+)?)(?:\.|$)")
MAX_TICKETS = 2
MAX_MRS = 4


def ticket_keys(scenarios: List[dict]) -> List[str]:
    keys: List[str] = []
    for sc in scenarios:
        for tag in sc["tags"]:
            match = KEY_TAG.match(tag)
            if match and match.group(1) not in keys:
                keys.append(match.group(1))
    return keys[:MAX_TICKETS]


def parse_nvr(nvr: str) -> Optional[dict]:
    """Split ``[name-]version-release`` into version, release number and dist tag."""
    if nvr.count("-") < 1:
        return None
    head, _, release = nvr.rpartition("-")
    version = head.rpartition("-")[2] if re.search(r"-\d", head) else head
    if not re.match(r"^\d+(\.\d+)*$", version):
        return None
    number = re.match(r"\d+", release)
    dist = DIST.search(release)
    return {
        "version": tuple(int(x) for x in version.split(".")),
        "release": int(number.group(0)) if number else 0,
        "dist": dist.group(1) if dist else None,
        "text": version + "-" + release,
    }


def compare_nvr(tested: str, fixed: str) -> Optional[str]:
    """Say in words how the tested package relates to the one with the fix."""
    t, f = parse_nvr(tested), parse_nvr(fixed)
    if not t or not f:
        return None
    if (t["version"], t["release"]) < (f["version"], f["release"]):
        return f"tested {t['text']} is older than the build with the fix {f['text']}"
    same = (t["version"], t["release"]) == (f["version"], f["release"])
    if t["dist"] and f["dist"] and t["dist"] != f["dist"]:
        base = "has the same version and release number as" if same else "is newer than"
        return (
            f"tested {t['text']} {base} the build with the fix {f['text']}, but "
            f"the dist tag differs ({t['dist']} vs {f['dist']}), so it is a "
            "different stream: the fix is not guaranteed to be in the tested package"
        )
    return f"tested {t['text']} is not older than the build with the fix {f['text']}"


def read_credentials(path: Optional[str] = None) -> Optional[Tuple[str, str]]:
    email, token = os.environ.get("JIRA_EMAIL"), os.environ.get("JIRA_API_TOKEN")
    if email and token:
        return email, token
    path = path or os.path.expanduser("~/.config/nmci-watcher/jira")
    try:
        with open(path, encoding="utf-8") as f:
            lines = [x.strip() for x in f.read().splitlines() if x.strip()]
        if len(lines) >= 2:
            return lines[0], lines[1]
    except OSError:
        pass
    return None


def fetch_ticket(key: str, auth, session=None) -> Optional[dict]:
    session = session or requests
    try:
        resp = session.get(
            f"{JIRA_BASE}/rest/api/2/issue/{key}",
            params={"fields": FIELDS},
            auth=auth,
            timeout=30,
        )
    except requests.RequestException:
        return None
    if resp.status_code != 200:
        return None
    f = resp.json().get("fields", {})
    links = []
    for link in f.get("issuelinks", []):
        other = link.get("outwardIssue") or link.get("inwardIssue")
        if other:
            links.append(
                {
                    "key": other["key"],
                    "type": link["type"]["name"],
                    "status": other["fields"]["status"]["name"],
                }
            )
    return {
        "key": key,
        "summary": f.get("summary", ""),
        "status": (f.get("status") or {}).get("name", ""),
        "fix_versions": [v["name"] for v in f.get("fixVersions", [])],
        "affects": [v["name"] for v in f.get("versions", [])],
        "fixed_in": f.get(FIELD_NVR),
        "errata": f.get(FIELD_ERRATA),
        "mrs": list(dict.fromkeys(MR_URL.findall(f.get(FIELD_LINKS) or ""))),
        "links": links,
    }


def fetch_mr(project: str, iid: str, session=None) -> Optional[dict]:
    session = session or requests
    try:
        resp = session.get(
            f"{GITLAB_API}/projects/{project.replace('/', '%2F')}/merge_requests/{iid}",
            timeout=30,
        )
    except requests.RequestException:
        return None
    if resp.status_code != 200:
        return None
    d = resp.json()
    return {
        "ref": f"{project.rsplit('/', 1)[-1]}!{iid}",
        "state": d.get("state"),
        "target": d.get("target_branch"),
        "merged": (d.get("merged_at") or "")[:10],
        "title": d.get("title", ""),
    }


def context_facts(
    keys: List[str],
    auth,
    tested_nvr: Optional[str],
    session=None,
) -> List[str]:
    """Lines of facts about the tickets and merge requests of a test."""
    lines: List[str] = []
    for key in keys:
        ticket = fetch_ticket(key, auth, session)
        if not ticket:
            continue
        line = f"- Jira {key}: {ticket['summary']} [status {ticket['status']}]"
        if ticket["fix_versions"]:
            line += ", fix version " + ", ".join(ticket["fix_versions"])
        if ticket["affects"]:
            line += ", affects " + ", ".join(ticket["affects"])
        lines.append(line)
        if ticket["fixed_in"]:
            lines.append(f"- Jira {key} fixed in build: {ticket['fixed_in']}")
            if tested_nvr:
                cmp_text = compare_nvr(tested_nvr, ticket["fixed_in"])
                if cmp_text:
                    lines.append(f"- comparison: {cmp_text}")
        if ticket["errata"]:
            lines.append(f"- Jira {key} errata: {ticket['errata']}")
        for link in ticket["links"]:
            lines.append(
                f"- Jira {key} linked {link['type']}: {link['key']} [{link['status']}]"
            )
        for project, iid in ticket["mrs"][:MAX_MRS]:
            mr = fetch_mr(project, iid, session)
            if mr:
                when = f" on {mr['merged']}" if mr["merged"] else ""
                lines.append(
                    f"- merge request {mr['ref']} {mr['state']}{when} into {mr['target']}: {mr['title']}"
                )
    return lines
