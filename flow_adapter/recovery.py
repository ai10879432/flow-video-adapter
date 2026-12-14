"""Durable rejection cooldowns, quota probe pacing and diagnostic events."""
from __future__ import annotations

import json
import threading
import time
from datetime import datetime, timezone
from pathlib import Path


#: Escalating unusual-activity cooldowns: 2 h, 6 h, then 24 h. Field data from
#: gflow-cli/flowkit shows the score decays over hours to a day and that short
#: holds followed by fresh submits push profiles towards account-level blocks.
DEFAULT_REJECTION_TIERS = (7200, 21600, 86400)
#: From this rejection count on, the account is held for manual review instead of
#: being re-enabled automatically after its cooldown.
MANUAL_REVIEW_AFTER = 3
#: A rejection this long after the previous one, with successes in between,
#: starts the escalation ladder again.
REJECTION_DECAY_SECONDS = 48 * 3600


class RecoveryState:
    def __init__(self, root: Path, tiers: tuple[int, ...] = DEFAULT_REJECTION_TIERS):
        self.tiers = tuple(int(t) for t in tiers) or DEFAULT_REJECTION_TIERS
        self.path = root / "recovery-state.json"
        self.events = root / "recovery-events.jsonl"
        self.lock = threading.RLock()
        self.items = json.loads(self.path.read_text(encoding="utf-8")) if self.path.exists() else {}

    def _save(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        temporary = self.path.with_suffix(".tmp")
        temporary.write_text(json.dumps(self.items, indent=2), encoding="utf-8")
        temporary.replace(self.path)

    def event(self, event: str, profile_id: int, **details):
        with self.lock:
            self.events.parent.mkdir(parents=True, exist_ok=True)
            with self.events.open("a", encoding="utf-8") as stream:
                stream.write(json.dumps(dict(timestamp=datetime.now(timezone.utc).isoformat(),
                                             event=event, profile_id=profile_id, **details), ensure_ascii=False) + "\n")

    def reject(self, profile_id: int, **details) -> int:
        """Start the next cooldown tier; returns the rejection count."""
        with self.lock:
            item = self.items.setdefault(str(profile_id), {})
            now = time.time()
            previous = item.get("last_rejection")
            count = item.get("rejections", 0)
            if (count and previous and now - previous >= REJECTION_DECAY_SECONDS
                    and item.get("successes_since_rejection", 0) > 0):
                count = 0  # the profile recovered and worked again; start over
            count += 1
            seconds = self.tiers[min(count, len(self.tiers)) - 1]
            item.update(rejections=count, last_rejection=now, blocked_until=now + seconds,
                        recovery_logged=False, probation=True, successes_since_rejection=0)
            self._save()
            self.event("rejection_cooldown_started", profile_id, cooldown_seconds=seconds,
                       rejection_count=count, since_previous_rejection_s=now-previous if previous else None,
                       manual_review=count >= MANUAL_REVIEW_AFTER, **details)
            return count

    def in_probation(self, profile_id: int) -> bool:
        """After a cooldown the profile gets one paced trial before normal cadence."""
        with self.lock:
            return bool(self.items.get(str(profile_id), {}).get("probation"))

    def rejection_count(self, profile_id: int) -> int:
        with self.lock:
            return int(self.items.get(str(profile_id), {}).get("rejections", 0))

    def success(self, profile_id: int) -> None:
        with self.lock:
            item = self.items.get(str(profile_id))
            if not item or not (item.get("probation") or item.get("rejections")):
                return
            was_probation = bool(item.get("probation"))
            item["probation"] = False
            item["successes_since_rejection"] = int(item.get("successes_since_rejection", 0)) + 1
            self._save()
            if was_probation:
                self.event("probation_passed", profile_id, rejection_count=item.get("rejections", 0))

    def set_review(self, profile_id: int, revision) -> None:
        """Hold the profile until an administrator re-enables it explicitly."""
        with self.lock:
            item = self.items.setdefault(str(profile_id), {})
            item["review"] = {"required": True, "revision": revision, "since": time.time()}
            self._save()
            self.event("manual_review_required", profile_id, rejection_count=item.get("rejections", 0))

    def review_state(self, profile_id: int) -> dict:
        with self.lock:
            return dict(self.items.get(str(profile_id), {}).get("review") or {})

    def acknowledge_review_disabled(self, profile_id: int) -> None:
        """Record that Cloud Hub observed `review_required` and pushed `schedulable=False`."""
        with self.lock:
            item = self.items.get(str(profile_id))
            if not item:
                return
            review = item.get("review")
            if isinstance(review, dict) and review.get("required") and not review.get("acknowledged_disabled"):
                review["acknowledged_disabled"] = True
                self._save()

    def clear_review(self, profile_id: int, **details) -> None:
        with self.lock:
            item = self.items.setdefault(str(profile_id), {})
            item.pop("review", None)
            # The administrator vouched for the profile: give it a fresh ladder,
            # but keep the one-trial probation before normal cadence.
            item["rejections"] = 0
            item["blocked_until"] = 0
            item["probation"] = True
            self._save()
            self.event("manual_review_cleared", profile_id, **details)

    def blocked(self, profile_id: int) -> bool:
        with self.lock:
            item = self.items.get(str(profile_id), {})
            if (item.get("review") or {}).get("required"):
                return True
            deadline = item.get("blocked_until", 0)
            if deadline > time.time():
                return True
            if deadline and not item.get("recovery_logged"):
                item["recovery_logged"] = True
                self._save()
                self.event("rejection_cooldown_elapsed", profile_id, blocked_until=deadline,
                           rejection_count=item["rejections"])
            return False

    def claim_quota_probe(self, profile_id: int) -> bool:
        with self.lock:
            item = self.items.setdefault(str(profile_id), {})
            now = time.time()
            if now - item.get("quota_probe_at", 0) < 3600:
                return False
            # Record attempts too: a failing probe must not cause a request loop.
            item["quota_probe_at"] = now
            self._save()
            return True

    def remote_control(self, profile_id: int) -> dict:
        with self.lock:
            return dict(self.items.get(str(profile_id), {}).get("remote_control", {}))

    def set_remote_control(self, profile_id: int, state: dict) -> None:
        with self.lock:
            self.items.setdefault(str(profile_id), {})["remote_control"] = state
            self._save()

    def quota_control(self, profile_id: int) -> dict:
        with self.lock:
            return dict(self.items.get(str(profile_id), {}).get("quota_control", {}))

    def set_quota_control(self, profile_id: int, state: dict) -> None:
        with self.lock:
            self.items.setdefault(str(profile_id), {})["quota_control"] = state
            self._save()
