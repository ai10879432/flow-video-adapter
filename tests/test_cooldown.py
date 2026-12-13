from __future__ import annotations

import asyncio

import pytest

from flow_adapter.cooldown import ProfileCooldown
from flow_adapter.config import Account, Config
from flow_adapter.jobs import JobStore
from flow_adapter.worker import FlowWorker


def test_profile_cooldown_is_independent_and_survives_restart(tmp_path, monkeypatch):
    clock = [1000.0]
    monkeypatch.setattr("flow_adapter.cooldown.time.time", lambda: clock[0])
    monkeypatch.setattr("flow_adapter.cooldown.time.monotonic", lambda: clock[0])
    path = tmp_path / "cooldown.json"
    cooldown = ProfileCooldown(path, 60)
    assert cooldown.remaining(1) == 0
    cooldown.record(1)
    clock[0] += 20
    assert cooldown.remaining(1) == 40
    assert cooldown.remaining(2) == 0
    restored = ProfileCooldown(path, 60)
    assert restored.remaining(1) == 40
    clock[0] += 41
    assert restored.remaining(1) == 0


def test_cooldown_uses_monotonic_clock_after_loading(tmp_path, monkeypatch):
    wall = [1000.0]
    steady = [50.0]
    monkeypatch.setattr("flow_adapter.cooldown.time.time", lambda: wall[0])
    monkeypatch.setattr("flow_adapter.cooldown.time.monotonic", lambda: steady[0])
    cooldown = ProfileCooldown(tmp_path / "cooldown.json", 60)
    cooldown.record(1)
    wall[0] += 10000
    steady[0] += 10
    assert cooldown.remaining(1) == 50


@pytest.mark.parametrize("seconds", [-1, float("inf"), float("nan")])
def test_invalid_cooldown_rejected(tmp_path, seconds):
    with pytest.raises(ValueError):
        ProfileCooldown(tmp_path / "cooldown.json", seconds)


@pytest.mark.parametrize("disable", [True, False])
def test_disabled_or_cancelled_job_does_not_open_browser_during_cooldown(
    tmp_path, monkeypatch, disable
):
    account = Account(1, "test", "test", project_id="project")
    worker = FlowWorker(Config("127.0.0.1", 1, "http://unused", (account,), 60, 60), JobStore(tmp_path))
    worker._cooldown.record(1)
    job = worker.store.create(1, {"prompt": "test"})
    enabled = [True]
    monkeypatch.setattr(worker, "is_schedulable", lambda _: enabled[0])
    monkeypatch.setattr(worker.ix, "open", lambda _: pytest.fail("browser opened during cooldown"))

    async def sleep(_):
        if disable:
            enabled[0] = False
        else:
            job.status = "failed"
            job.error = "cancelled by administrator"

    monkeypatch.setattr("flow_adapter.worker.asyncio.sleep", sleep)
    asyncio.run(worker._run(job, account))
    assert job.status == "failed"
    assert job.submitted.is_set()
    assert "no submission attempted" in job.error if disable else job.error == "cancelled by administrator"
