"""Summarise unusual-activity outcomes per browser engine and per profile (A/B comparison).

Reads data/recovery-events.jsonl only; never touches running jobs.
Usage: runtime\\python.exe scripts\\engine_ab_report.py [--since 2026-11-04]
"""
from __future__ import annotations

import argparse
import json
from collections import defaultdict
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--since", help="ISO date (UTC) to start counting from")
    args = parser.parse_args()
    since = datetime.fromisoformat(args.since).replace(tzinfo=timezone.utc) if args.since else None
    started: dict[str, dict] = {}
    finished: dict[str, dict] = {}
    path = ROOT / "data" / "recovery-events.jsonl"
    for line in path.read_text(encoding="utf-8").splitlines():
        try:
            event = json.loads(line)
        except ValueError:
            continue
        when = datetime.fromisoformat(event["timestamp"])
        if since and when < since:
            continue
        job = event.get("job_id")
        if event["event"] == "generation_started" and job:
            started[job + ":" + str(event["profile_id"])] = event
        elif event["event"] == "generation_finished" and job:
            finished[job + ":" + str(event["profile_id"])] = event
    stats = defaultdict(lambda: defaultdict(int))
    for key, start in started.items():
        engine = start.get("engine", "playwright(legacy)")
        end = finished.get(key, {})
        for bucket in (("engine", engine), ("profile", f"{start['profile_id']}:{engine}")):
            row = stats[bucket]
            row["attempts"] += 1
            if end.get("status") == "done":
                row["done"] += 1
            elif end.get("category") == "unusual_activity":
                row["unusual_activity"] += 1
            elif end:
                row["other_failure"] += 1
            else:
                row["unfinished"] += 1
    for kind in ("engine", "profile"):
        print(f"\n== by {kind}")
        print(f"{'key':<28}{'attempts':>9}{'done':>7}{'unusual':>9}{'other':>7}{'rate':>8}")
        for (k, name), row in sorted(stats.items()):
            if k != kind:
                continue
            rate = row["unusual_activity"] / row["attempts"] if row["attempts"] else 0
            print(f"{name:<28}{row['attempts']:>9}{row['done']:>7}{row['unusual_activity']:>9}"
                  f"{row['other_failure']:>7}{rate:>8.1%}")


if __name__ == "__main__":
    main()
