from __future__ import annotations

import json
import logging
import math
import random
import threading
import time
from pathlib import Path


class ProfileCooldown:
    """Persist the last browser operation so restarts preserve request spacing."""

    def __init__(self, path: Path, seconds: float, max_seconds: float | None = None) -> None:
        if not math.isfinite(seconds) or seconds < 0:
            raise ValueError("profile_cooldown_seconds must be finite and non-negative")
        self.path = path
        self.seconds = seconds
        self.max_seconds = seconds if max_seconds is None else max_seconds
        if not math.isfinite(self.max_seconds) or self.max_seconds < seconds:
            raise ValueError("max cooldown must be finite and >= min cooldown")
        self._lock = threading.Lock()
        self._finished: dict[str, float] = {}
        self._deadlines: dict[str, float] = {}
        self._startup_delay_until = 0.0
        try:
            raw = json.loads(path.read_text(encoding="utf-8-sig"))
            self._finished = {
                str(key): (float(value["until"]) - seconds if isinstance(value, dict) else float(value))
                for key, value in raw.items()
            }
            if any(not math.isfinite(v) for v in self._finished.values()):
                raise ValueError("invalid cooldown deadline")
        except FileNotFoundError:
            pass
        except (ValueError, TypeError, AttributeError, OSError, KeyError):
            # An unreadable record must not bypass the first cooldown.
            logging.warning("flow.cooldown.state_unreadable path=%s", path)
            self._finished = {}
            self._startup_delay_until = time.monotonic() + self.max_seconds

    def remaining(self, profile_id: int) -> float:
        with self._lock:
            key = str(profile_id)
            now = time.monotonic()
            if key not in self._deadlines:
                finished = self._finished.get(key)
                # Convert persisted wall time once; clock changes while running
                # must not extend or bypass the cooldown.
                remaining = (
                    max(0.0, finished + self.seconds - time.time())
                    if finished is not None else 0.0
                )
                self._deadlines[key] = now + remaining
            return max(self._deadlines[key] - now, self._startup_delay_until - now, 0.0)

    def record(self, profile_id: int) -> float:
        with self._lock:
            now_mono = time.monotonic()
            existing = max(0.0, self._deadlines.get(str(profile_id), 0.0) - now_mono)
            duration = max(random.uniform(self.seconds, self.max_seconds), existing)
            self._finished[str(profile_id)] = time.time() + duration - self.seconds
            self._deadlines[str(profile_id)] = now_mono + duration
            self._persist()
            return duration

    def record_for(self, profile_id: int, duration_seconds: float) -> float:
        """Apply an explicit minimum cooldown (e.g., transient proxy/network failure)."""
        if not math.isfinite(duration_seconds) or duration_seconds < 0:
            raise ValueError("duration_seconds must be finite and non-negative")
        with self._lock:
            now_mono = time.monotonic()
            existing = max(0.0, self._deadlines.get(str(profile_id), 0.0) - now_mono)
            duration = max(float(duration_seconds), existing)
            self._finished[str(profile_id)] = time.time() + duration - self.seconds
            self._deadlines[str(profile_id)] = now_mono + duration
            self._persist()
            return duration

    def _persist(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        temporary = self.path.with_suffix(".tmp")
        temporary.write_text(
            json.dumps({key: {"until": value + self.seconds} for key, value in self._finished.items()}),
            encoding="utf-8",
        )
        temporary.replace(self.path)
