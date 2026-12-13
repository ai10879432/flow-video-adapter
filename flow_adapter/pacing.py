"""Per-profile submission pacing: hourly/daily caps, new-account warm-up, probation.

Flow's reCAPTCHA/WAF scoring reacts to *cumulative* submission cadence per
browser profile (gflow-cli #241/#906 field data).  The fixed 3-5 minute gap
between jobs does not bound how many submissions a profile makes per hour, and a
fresh account was driven at full speed on its very first generation.  This
module keeps a small persistent history of browser submissions per profile and
answers "how long must this profile wait before its next submission?".
"""
from __future__ import annotations

import json
import logging
import threading
import time
from dataclasses import dataclass
from pathlib import Path

HOUR = 3600.0
DAY = 86400.0


@dataclass(frozen=True)
class PacingPolicy:
    hourly_limit: int = 6
    daily_limit: int = 60
    warmup_hourly_limit: int = 2
    warmup_successes: int = 5
    warmup_min_days: float = 2.0
    probation_hourly_limit: int = 1


class ProfilePacing:
    def __init__(self, path: Path, policy: PacingPolicy | None = None, jobs_dir: Path | None = None) -> None:
        self.path = path
        self.policy = policy or PacingPolicy()
        self._lock = threading.RLock()
        self._items: dict[str, dict] = {}
        try:
            self._items = json.loads(path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            if jobs_dir is not None:
                self._seed_from_jobs(jobs_dir)
        except (OSError, ValueError):
            logging.warning("flow.pacing.state_unreadable path=%s", path)
            self._items = {}

    # -- persistence ---------------------------------------------------------
    def _save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        temporary = self.path.with_suffix(".tmp")
        temporary.write_text(json.dumps(self._items, indent=2), encoding="utf-8")
        temporary.replace(self.path)

    def _seed_from_jobs(self, jobs_dir: Path) -> None:
        """Count historical successes so existing accounts are not treated as new."""
        for path in jobs_dir.glob("*.json"):
            if path.stat().st_size > 256 * 1024:
                continue
            try:
                raw = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            if raw.get("status") != "done":
                continue
            item = self._items.setdefault(str(raw.get("profile_id")), {})
            item["successes"] = int(item.get("successes", 0)) + 1
            created = float(raw.get("created_at") or time.time())
            item["first_success_at"] = min(float(item.get("first_success_at", created)), created)
        if self._items:
            self._save()

    def _item(self, profile_id: int) -> dict:
        return self._items.setdefault(str(profile_id), {})

    @staticmethod
    def _prune(attempts: list[float], now: float) -> list[float]:
        return [t for t in attempts if now - t < DAY]

    # -- recording -----------------------------------------------------------
    def record_dispatch(self, profile_id: int) -> float:
        with self._lock:
            now = time.time()
            item = self._item(profile_id)
            previous = float(item.get("last_dispatched_at") or 0.0)
            dispatched_at = now if now > previous else previous + 1e-6
            item["last_dispatched_at"] = dispatched_at
            self._save()
            return dispatched_at

    def last_activity_at(self, profile_id: int) -> float:
        with self._lock:
            item = self._items.get(str(profile_id), {})
            timestamps = [float(t) for t in item.get("attempts", [])]
            dispatched = float(item.get("last_dispatched_at") or 0.0)
            if dispatched > 0:
                timestamps.append(dispatched)
            return max(timestamps, default=0.0)

    def record_attempt(self, profile_id: int) -> None:
        with self._lock:
            now = time.time()
            item = self._item(profile_id)
            item["attempts"] = self._prune([float(t) for t in item.get("attempts", [])], now) + [now]
            item["last_dispatched_at"] = max(now, float(item.get("last_dispatched_at") or 0.0))
            self._save()

    def record_success(self, profile_id: int) -> None:
        with self._lock:
            item = self._item(profile_id)
            item["successes"] = int(item.get("successes", 0)) + 1
            item.setdefault("first_success_at", time.time())
            self._save()

    # -- policy --------------------------------------------------------------
    def in_warmup(self, profile_id: int) -> bool:
        with self._lock:
            item = self._items.get(str(profile_id), {})
            successes = int(item.get("successes", 0))
            first = item.get("first_success_at")
            age_days = (time.time() - float(first)) / DAY if first else 0.0
            return successes < self.policy.warmup_successes or age_days < self.policy.warmup_min_days

    def hourly_limit(self, profile_id: int, *, probation: bool = False) -> int:
        limit = self.policy.hourly_limit
        if self.in_warmup(profile_id):
            limit = min(limit, self.policy.warmup_hourly_limit)
        if probation:
            limit = min(limit, self.policy.probation_hourly_limit)
        return max(1, limit)

    def wait_seconds(self, profile_id: int, *, probation: bool = False, extra_queued: int = 0) -> float:
        """Seconds until this profile may make another submission (0 = now).

        ``extra_queued`` counts jobs already waiting for this profile so the
        estimate used for load balancing includes their future submissions.
        """
        with self._lock:
            now = time.time()
            attempts = sorted(self._prune([float(t) for t in self._items.get(str(profile_id), {}).get("attempts", [])], now))
            # Treat queued jobs as submissions that will happen as soon as allowed.
            hourly = self.hourly_limit(profile_id, probation=probation)
            daily = max(1, self.policy.daily_limit)
            planned = list(attempts)
            wait = 0.0
            for _ in range(extra_queued + 1):
                start = now + wait
                recent_hour = [t for t in planned if start - t < HOUR]
                recent_day = [t for t in planned if start - t < DAY]
                gate = 0.0
                if len(recent_hour) >= hourly:
                    gate = max(gate, recent_hour[-hourly] + HOUR - now)
                if len(recent_day) >= daily:
                    gate = max(gate, recent_day[-daily] + DAY - now)
                wait = max(wait, gate)
                planned.append(now + wait)
                planned.sort()
            return max(0.0, wait)

    def snapshot(self, profile_id: int) -> dict:
        with self._lock:
            now = time.time()
            item = self._items.get(str(profile_id), {})
            attempts = self._prune([float(t) for t in item.get("attempts", [])], now)
            return {
                "last_hour": sum(1 for t in attempts if now - t < HOUR),
                "last_day": len(attempts),
                "successes": int(item.get("successes", 0)),
                "warmup": self.in_warmup(profile_id),
            }
