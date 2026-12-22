"""Create a draft merge request with a proposed fix through the GitLab API.

Everything happens through the API of the upstream NetworkManager-ci project,
so the robot does not need any git credentials: it reads the file from main,
applies the edit proposed by the analysis, creates a branch, commits it and
opens a DRAFT merge request. It never merges anything.

The token comes from env ``GITLAB_TOKEN`` or
``~/.config/nmci-watcher/gitlab-token`` and needs the ``api`` scope.
"""

from __future__ import annotations

import base64
import datetime
import os
import re
import urllib.parse
from typing import Optional

import requests

API_URL = "https://gitlab.freedesktop.org/api/v4"
PROJECT = "NetworkManager/NetworkManager-ci"
TIMEOUT = 60


class GitlabError(Exception):
    pass


def read_token(path: Optional[str] = None) -> Optional[str]:
    token = os.environ.get("GITLAB_TOKEN")
    if token:
        return token.strip()
    path = path or os.path.expanduser("~/.config/nmci-watcher/gitlab-token")
    try:
        with open(path, encoding="utf-8") as f:
            return f.read().strip() or None
    except OSError:
        return None


def _project_path() -> str:
    return urllib.parse.quote(PROJECT, safe="")


def _request(
    method: str,
    path: str,
    token: str,
    session: Optional[requests.Session] = None,
    **kwargs,
) -> dict:
    session = session or requests.Session()
    resp = session.request(
        method,
        f"{API_URL}{path}",
        headers={"PRIVATE-TOKEN": token},
        timeout=TIMEOUT,
        **kwargs,
    )
    try:
        body = resp.json()
    except ValueError:
        raise GitlabError(f"non-JSON reply to {path}: HTTP {resp.status_code}")
    if resp.status_code >= 400:
        message = body.get("message") if isinstance(body, dict) else body
        raise GitlabError(f"HTTP {resp.status_code} for {path}: {message}")
    return body


def read_file_from_main(file_path: str, token: str, ref: str = "main") -> str:
    quoted = urllib.parse.quote(file_path, safe="")
    body = _request(
        "GET",
        f"/projects/{_project_path()}/repository/files/{quoted}",
        token,
        params={"ref": ref},
    )
    try:
        return base64.b64decode(body["content"]).decode("utf-8")
    except (KeyError, ValueError) as exc:
        raise GitlabError(f"cannot decode {file_path} from {ref}") from exc


def apply_edit(content: str, old_text: str, new_text: str) -> str:
    """Replace old_text with new_text; it must appear exactly once."""
    count = content.count(old_text)
    if count == 0:
        raise GitlabError(
            "old_text was not found in the file (it must match the file exactly)"
        )
    if count > 1:
        raise GitlabError(
            f"old_text appears {count} times in the file (it must be unique)"
        )
    return content.replace(old_text, new_text)


def sanitize_branch_name(test: str) -> str:
    name = re.sub(r"[^\w.-]+", "-", test).strip("-")[:60]
    return f"vb/watcher/{name}-{datetime.date.today():%Y%m%d}"


def create_mr(
    test: str,
    file_path: str,
    old_text: str,
    new_text: str,
    title: str,
    description: str,
    repo: str = None,
    token: Optional[str] = None,
    session: Optional[requests.Session] = None,
) -> str:
    """Branch, commit and open a draft MR. Returns the MR web URL."""
    token = token or read_token()
    if not token:
        raise GitlabError(
            "no GitLab token (env GITLAB_TOKEN or ~/.config/nmci-watcher/gitlab-token)"
        )
    content = read_file_from_main(file_path, token)
    new_content = apply_edit(content, old_text, new_text)
    action = "create" if content == "" else "update"
    branch = sanitize_branch_name(test)
    _request(
        "POST",
        f"/projects/{_project_path()}/repository/branches",
        token,
        session,
        data={"branch": branch, "ref": "main"},
    )
    _request(
        "POST",
        f"/projects/{_project_path()}/repository/commits",
        token,
        session,
        json={
            "branch": branch,
            "commit_message": f"watcher: fix for {test}\n\nProposed by the nmci_watcher analysis robot.\n\n{description[:2000]}",
            "actions": [
                {"action": action, "file_path": file_path, "content": new_content}
            ],
        },
    )
    mr = _request(
        "POST",
        f"/projects/{_project_path()}/merge_requests",
        token,
        session,
        json={
            "source_branch": branch,
            "target_branch": "main",
            "title": f"Draft: {test}: {title}"[:250],
            "description": description[:10000],
            "remove_source_branch": True,
        },
    )
    return mr["web_url"]


def verify_branch_name(test: str) -> str:
    name = re.sub(r"[^\w.-]+", "-", test).strip("-")[:60]
    return f"vb/verify/{name}-{datetime.date.today():%Y%m%d}"


def create_verify_branch(
    test: str,
    file_path: str,
    old_text: str,
    new_text: str,
    token: Optional[str] = None,
    session: Optional[requests.Session] = None,
) -> str:
    """A throwaway branch for the fix-verification loop: based on
    vb/nmci-watcher (it must carry the watcher-repro plan) with the
    proposed test fix applied, so a Testing Farm request against it runs
    the loop with BOTH the plan and the fix. No merge request."""
    token = token or read_token()
    if not token:
        raise GitlabError(
            "no GitLab token (env GITLAB_TOKEN or ~/.config/nmci-watcher/gitlab-token)"
        )
    content = read_file_from_main(file_path, token, ref="vb/nmci-watcher")
    new_content = apply_edit(content, old_text, new_text)
    branch = verify_branch_name(test)
    _request(
        "POST",
        f"/projects/{_project_path()}/repository/branches",
        token,
        session,
        data={"branch": branch, "ref": "vb/nmci-watcher"},
    )
    _request(
        "POST",
        f"/projects/{_project_path()}/repository/commits",
        token,
        session,
        json={
            "branch": branch,
            "commit_message": f"watcher: verify fix for {test}",
            "actions": [
                {
                    "action": "create" if content == "" else "update",
                    "file_path": file_path,
                    "content": new_content,
                }
            ],
        },
    )
    return branch
