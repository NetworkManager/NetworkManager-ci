"""Persistent state: failures seen before and the triage cache."""

from __future__ import annotations

import json
import os
import time
from typing import Dict, Iterable, Optional

KEEP_SEEN_DAYS = 14
TRIAGE_TTL_DAYS = 7


class State:
    def __init__(self, path: str):
        self.path = path
        self.seen: Dict[str, dict] = {}
        self.triage: Dict[str, dict] = {}
        self.excerpts: Dict[str, dict] = {}
        if os.path.exists(path):
            with open(path, encoding="utf-8") as f:
                data = json.load(f)
            self.seen = data.get("seen", {})
            self.triage = data.get("triage", {})
            self.excerpts = data.get("excerpts", {})

    def mark_seen(self, keys: Iterable[str], now: Optional[float] = None) -> None:
        now = time.time() if now is None else now
        for key in keys:
            entry = self.seen.setdefault(key, {"first_seen": now})
            entry["last_seen"] = now

    def purge(self, now: Optional[float] = None) -> None:
        now = time.time() if now is None else now
        self.seen = {
            k: v
            for k, v in self.seen.items()
            if now - v.get("last_seen", now) < KEEP_SEEN_DAYS * 86400
        }
        self.triage = {
            k: v
            for k, v in self.triage.items()
            if now - v.get("ts", now) < TRIAGE_TTL_DAYS * 86400
        }
        self.excerpts = {
            k: v for k, v in self.excerpts.items() if now - v.get("ts", now) < 86400
        }

    def get_triage(self, key: str) -> Optional[dict]:
        return self.triage.get(key)

    def put_triage(self, key: str, result: dict, now: Optional[float] = None) -> None:
        self.triage[key] = dict(result, ts=time.time() if now is None else now)

    def save(self) -> None:
        os.makedirs(os.path.dirname(self.path) or ".", exist_ok=True)
        tmp = self.path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(
                {"seen": self.seen, "triage": self.triage, "excerpts": self.excerpts},
                f,
                indent=1,
            )
        os.replace(tmp, self.path)
