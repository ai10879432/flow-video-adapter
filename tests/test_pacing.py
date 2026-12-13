import json

from flow_adapter.config import Account, Config
from flow_adapter.jobs import JobStore
from flow_adapter.pacing import PacingPolicy, ProfilePacing
from flow_adapter.worker import FlowWorker


def _clock(monkeypatch, start=1_000_000.0):
    clock = [start]
    monkeypatch.setattr("flow_adapter.pacing.time.time", lambda: clock[0])
    return clock


def test_new_profile_is_held_to_warmup_rate(tmp_path, monkeypatch):
    clock = _clock(monkeypatch)
    pacing = ProfilePacing(tmp_path / "p.json", PacingPolicy(hourly_limit=6, warmup_hourly_limit=2))
    assert pacing.in_warmup(1)
    pacing.record_attempt(1)
    clock[0] += 10
    assert pacing.wait_seconds(1) == 0
    pacing.record_attempt(1)
    clock[0] += 10
    # Third submission inside one hour must wait until the first leaves the window.
    assert 3570 <= pacing.wait_seconds(1) <= 3590


def test_seasoned_profile_uses_hourly_and_daily_caps(tmp_path, monkeypatch):
    clock = _clock(monkeypatch)
    pacing = ProfilePacing(tmp_path / "p.json", PacingPolicy(hourly_limit=3, daily_limit=4,
                                                             warmup_successes=1, warmup_min_days=0))
    pacing.record_success(1)
    assert not pacing.in_warmup(1)
    for _ in range(3):
        pacing.record_attempt(1)
        clock[0] += 60
    assert pacing.wait_seconds(1) > 3000
    clock[0] += 3600
    pacing.record_attempt(1)
    clock[0] += 60
    # Daily cap of 4 reached: wait until the oldest is 24 h old.
    assert pacing.wait_seconds(1) > 3600 * 20
    assert pacing.wait_seconds(1, probation=True) >= pacing.wait_seconds(1)


def test_probation_allows_one_submission_per_hour(tmp_path, monkeypatch):
    clock = _clock(monkeypatch)
    pacing = ProfilePacing(tmp_path / "p.json", PacingPolicy(warmup_successes=0, warmup_min_days=0))
    pacing.record_attempt(1)
    clock[0] += 5
    assert pacing.wait_seconds(1) == 0
    assert pacing.wait_seconds(1, probation=True) > 3500


def test_history_is_seeded_from_finished_jobs(tmp_path):
    jobs = tmp_path / "jobs"
    jobs.mkdir()
    for i in range(6):
        (jobs / f"j{i}.json").write_text(json.dumps({"profile_id": 13, "status": "done", "created_at": 1}))
    pacing = ProfilePacing(tmp_path / "p.json", PacingPolicy(warmup_successes=5, warmup_min_days=1), jobs_dir=jobs)
    assert not pacing.in_warmup(13)
    assert pacing.in_warmup(14)


def test_dispatch_prefers_less_loaded_profile(tmp_path):
    accounts = (Account(1, "a", "a", project_id="p"), Account(2, "b", "b", project_id="p"))
    store = JobStore(tmp_path)
    worker = FlowWorker(Config("localhost", 1, "unused", accounts, 60, 60), store)
    assert worker.resolve_account(accounts[0]).profile_id == 1
    worker.pacing.record_attempt(1)
    worker.pacing.record_attempt(1)  # warm-up cap (2/h) reached on profile 1
    assert worker.resolve_account(accounts[0]).profile_id == 2
