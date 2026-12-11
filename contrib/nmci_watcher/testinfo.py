"""Find a test in features/scenarios/*.feature: its tags, title and Commentary."""

from __future__ import annotations

import glob
import os
import re
from typing import List

MAX_COMMENTARY = 700


def find_scenarios(repo_root: str, test: str) -> List[dict]:
    result = []
    pattern = os.path.join(repo_root, "features", "scenarios", "*.feature")
    for path in sorted(glob.glob(pattern)):
        with open(path, encoding="utf-8", errors="replace") as f:
            lines = f.read().splitlines()
        for i, line in enumerate(lines):
            if line.strip() != f"@{test}":
                continue
            tags: List[str] = []
            j = i
            while j >= 0:
                text = lines[j].strip()
                if text.startswith("@"):
                    tags = text.split() + tags
                elif not text.startswith("#"):
                    break
                j -= 1
            title = ""
            commentary = ""
            for k in range(i + 1, min(i + 400, len(lines))):
                text = lines[k].strip()
                if text.startswith("Scenario") and not title:
                    title = text
                elif title and text.startswith("* Commentary") and not commentary:
                    commentary = _docstring(lines, k + 1)
                elif title and text.startswith("@"):
                    break
                if title and commentary:
                    break
            result.append(
                {
                    "file": os.path.basename(path),
                    "tags": tags,
                    "title": title,
                    "commentary": commentary,
                }
            )
    return result


def _docstring(lines: List[str], start: int) -> str:
    text = []
    inside = False
    for line in lines[start : start + 40]:
        if line.strip() == '"""':
            if inside:
                break
            inside = True
            continue
        if inside:
            text.append(line.strip())
    return re.sub(r"\s+", " ", " ".join(text))[:MAX_COMMENTARY]
