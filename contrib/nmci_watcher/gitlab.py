"""Open merge requests of NetworkManager-ci that touch a given test (read only).

The GitLab API cannot search diffs, so the diffs of all open MRs are read once
per run and searched locally. Public project, no token needed.
"""

from __future__ import annotations

import os
import re
from typing import Dict, List, Optional, Tuple

import requests

API = "https://gitlab.freedesktop.org/api/v4"
PROJECT = "NetworkManager%2FNetworkManager-ci"
MAX_MRS = 60
DESCRIPTION_CAP = 350


def _hunks(diff: str) -> List[List[Tuple[str, str]]]:
    hunks: List[List[Tuple[str, str]]] = []
    for line in diff.splitlines():
        if line.startswith("@@"):
            hunks.append([])
        elif hunks and line[:1] in (" ", "+", "-"):
            hunks[-1].append((line[0], line[1:]))
    return hunks


def touches_test(path: str, diff: str, test: str) -> bool:
    """True if the change edits the definition of the test.

    That is a changed line with the test name, or a changed line inside the
    scenario block of the test (its tags and steps). A test name that only
    appears in context lines or in other files does not count.
    """
    if not (path.endswith(".feature") or "mapper" in os.path.basename(path)):
        return False
    name = re.compile(r"(?<![\w])" + re.escape(test) + r"(?![\w])")
    for hunk in _hunks(diff):
        if any(m in "+-" and name.search(t) for m, t in hunk):
            return True
        if not path.endswith(".feature"):
            continue
        for idx, (_, text) in enumerate(hunk):
            if text.strip() != "@" + test:
                continue
            start = idx
            while start > 0 and hunk[start - 1][1].strip().startswith(("@", "#")):
                start -= 1
            end = len(hunk) - 1
            for j in range(idx + 1, len(hunk)):
                if (
                    hunk[j][1].strip() == ""
                    and any(t.strip() for _, t in hunk[j + 1 : j + 2])
                    and hunk[j + 1][1].strip().startswith("@")
                ):
                    end = j
                    break
            if any(m in "+-" for m, _ in hunk[start : end + 1]):
                return True
    return False


class OpenMrs:
    def __init__(self, session=None):
        self.session = session or requests
        self._mrs: Optional[List[dict]] = None
        self._files: Dict[int, List[Tuple[str, str]]] = {}

    def _get(self, path: str, params: Optional[dict] = None):
        try:
            resp = self.session.get(
                f"{API}/projects/{PROJECT}/{path}", params=params, timeout=30
            )
        except requests.RequestException:
            return None
        return resp.json() if resp.status_code == 200 else None

    def _load(self) -> List[dict]:
        if self._mrs is None:
            data = self._get("merge_requests", {"state": "opened", "per_page": MAX_MRS})
            self._mrs = data if isinstance(data, list) else []
        return self._mrs

    def _changes(self, iid: int) -> List[Tuple[str, str]]:
        if iid not in self._files:
            data = self._get(f"merge_requests/{iid}/changes") or {}
            self._files[iid] = [
                (c.get("new_path", ""), c.get("diff", ""))
                for c in data.get("changes", [])
            ]
        return self._files[iid]

    def touching(self, test: str) -> List[dict]:
        return [
            mr
            for mr in self._load()
            if any(touches_test(p, d, test) for p, d in self._changes(mr["iid"]))
        ]


def describe(mr: dict) -> str:
    author = (mr.get("author") or {}).get("username", "?")
    draft = " (draft)" if mr.get("draft") else ""
    text = f"open merge request NetworkManager-ci!{mr['iid']}{draft} by {author}, opened {mr.get('created_at', '')[:10]}, last update {mr.get('updated_at', '')[:10]} touches this test: {mr.get('title', '')}"
    desc = re.sub(r"\s+", " ", mr.get("description") or "").strip()
    if desc:
        text += f" | description: {desc[:DESCRIPTION_CAP]}"
    return "- " + text


def context_lines(test: str, index: OpenMrs) -> List[str]:
    return [describe(mr) for mr in index.touching(test)]
