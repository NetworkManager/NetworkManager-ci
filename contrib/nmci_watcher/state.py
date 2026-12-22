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
        self.notified: Dict[str, dict] = {}
        self.suppressed: Dict[str, dict] = {}
        self.reserved: Dict[str, dict] = {}
        self.analyses: Dict[str, dict] = {}
        self.repros: Dict[str, dict] = {}
        self.offers: Dict[str, dict] = {}
        if os.path.exists(path):
            with open(path, encoding="utf-8") as f:
                data = json.load(f)
            self.seen = data.get("seen", {})
            self.triage = data.get("triage", {})
            self.excerpts = data.get("excerpts", {})
            self.notified = data.get("notified", {})
            self.suppressed = data.get("suppressed", {})
            self.reserved = data.get("reserved", {})
            self.analyses = data.get("analyses", {})
            self.repros = data.get("repros", {})
            self.offers = data.get("offers", {})

    def mark_seen(self, keys: Iterable[str], now: Optional[float] = None) -> None:
        now = time.time() if now is None else now
        for key in keys:
            entry = self.seen.setdefault(key, {"first_seen": now})
            entry["last_seen"] = now

    def get_notified(self, test: str) -> Optional[dict]:
        return self.notified.get(test)

    def mark_notified(
        self, test: str, result: Optional[dict], now: Optional[float] = None
    ) -> None:
        """Remember the last verdict that was reported (may be unclassified)."""
        self.notified[test] = {
            "category": result["category"] if result else None,
            "confidence": result["confidence"] if result else None,
            "ts": time.time() if now is None else now,
        }

    def forget_notified(self, tests: Iterable[str]) -> None:
        for test in tests:
            self.notified.pop(test, None)

    def prune_notified(self, keep: Iterable[str], now: Optional[float] = None) -> None:
        """Drop remembered notifications of tests that are no longer findings."""
        keep = set(keep)
        self.forget_notified(t for t in self.notified if t not in keep)

    def suppress(
        self, test: str, reason: str = "", now: Optional[float] = None
    ) -> None:
        """Hide a finding until it fails SUPPRESS_BREAK_STREAK builds in a row."""
        self.suppressed[test] = {
            "reason": reason,
            "ts": time.time() if now is None else now,
            "by": "manual",
        }

    def unsuppress(self, test: str) -> None:
        self.suppressed.pop(test, None)

    def keep_offer(self, test: str, kind: str, now: Optional[float] = None) -> None:
        """A pending yes/no offer in a test's thread (e.g. 'reproduce it?')."""
        if not hasattr(self, "offers"):
            self.offers = {}
        self.offers[test] = {"kind": kind, "ts": time.time() if now is None else now}

    def get_offer(self, test: str, max_age_hours: float = 24.0) -> Optional[dict]:
        if not hasattr(self, "offers"):
            self.offers = {}
        offer = self.offers.get(test)
        if not offer:
            return None
        if time.time() - offer.get("ts", 0) > max_age_hours * 3600:
            return None
        return offer

    def clear_offer(self, test: str) -> None:
        if not hasattr(self, "offers"):
            self.offers = {}
        self.offers.pop(test, None)

    def keep_reserved(self, test: str, info: dict, now: Optional[float] = None) -> None:
        """Remember a Testing Farm machine reserved for a test."""
        self.reserved[test] = dict(info, ts=time.time() if now is None else now)

    def get_reserved(self, test: str) -> Optional[dict]:
        return self.reserved.get(test)

    def clear_reserved(self, test: str) -> None:
        self.reserved.pop(test, None)

    def keep_analysis(self, test: str, result: dict) -> None:
        """Remember the last analysis that proposed a fix (for a later MR)."""
        self.analyses[test] = dict(result, ts=time.time())

    def get_analysis(self, test: str) -> Optional[dict]:
        return self.analyses.get(test)

    def keep_repro(self, test: str, info: dict) -> None:
        """Remember the last repro result (to avoid repeating it the same day)."""
        self.repros[test] = dict(info, ts=time.time())

    def get_repro(self, test: str) -> Optional[dict]:
        return self.repros.get(test)

    def clear_analysis(self, test: str) -> None:
        self.analyses.pop(test, None)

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
                {
                    "seen": self.seen,
                    "triage": self.triage,
                    "excerpts": self.excerpts,
                    "notified": self.notified,
                    "suppressed": self.suppressed,
                    "reserved": self.reserved,
                    "analyses": self.analyses,
                    "repros": self.repros,
                    "offers": self.offers,
                },
                f,
                indent=1,
            )
        os.replace(tmp, self.path)
