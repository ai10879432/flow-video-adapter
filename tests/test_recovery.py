import asyncio
import json

import pytest

from flow_adapter.config import Account, Config
from flow_adapter.cooldown import ProfileCooldown
from flow_adapter.extension_backend import ExtensionTaskError
from flow_adapter.jobs import JobStore
from flow_adapter.recovery import RecoveryState
from flow_adapter.worker import FlowWorker, classify_error


def test_rejection_survives_restart_and_cooldowns_escalate(tmp_path, monkeypatch):
    clock = [10000.0]
    monkeypatch.setattr("flow_adapter.recovery.time.time", lambda: clock[0])
    recovery = RecoveryState(tmp_path)
    assert recovery.reject(1) == 1
    clock[0] += 7199
    assert RecoveryState(tmp_path).blocked(1)
    clock[0] += 1
    recovery = RecoveryState(tmp_path)
    assert not recovery.blocked(1)
    assert not recovery.blocked(1)
    assert recovery.in_probation(1)
    assert recovery.reject(1) == 2
    assert recovery.items["1"]["blocked_until"] == clock[0] + 21600
    clock[0] += 21600
    assert recovery.reject(1) == 3
    assert recovery.items["1"]["blocked_until"] == clock[0] + 86400
    events = [json.loads(line) for line in recovery.events.read_text().splitlines()]
    assert sum(e["event"] == "rejection_cooldown_elapsed" for e in events) == 1


def test_quota_attempts_are_throttled_even_after_failure_and_restart(tmp_path, monkeypatch):
    clock = [10000.0]
    monkeypatch.setattr("flow_adapter.recovery.time.time", lambda: clock[0])
    assert RecoveryState(tmp_path).claim_quota_probe(1)
    clock[0] += 3599
    assert not RecoveryState(tmp_path).claim_quota_probe(1)
    assert RecoveryState(tmp_path).claim_quota_probe(2)
    clock[0] += 1
    assert RecoveryState(tmp_path).claim_quota_probe(1)


@pytest.mark.parametrize("state", ["pending", "running", "configuring", "submitting", "generating", "downloading"])
def test_restart_finishes_all_orphan_states(tmp_path, state):
    store = JobStore(tmp_path)
    job = store.create(1, {})
    job.status = state
    store.save(job)
    restored = JobStore(tmp_path).get(job.id)
    assert restored.status == "failed"
    assert restored.error_category == "interrupted"
    assert restored.progress == 100


def test_cancelled_queue_never_runs_after_cooldown(tmp_path, monkeypatch):
    store = JobStore(tmp_path)
    account = Account(1, "token", "one", project_id="project")
    worker = FlowWorker(Config("localhost", 1, "unused", (account,), 60, 60), store)
    first = store.create(1, {})
    second = store.create(1, {})
    other = store.create(2, {})
    assert set(store.cancel_queued(1)) == {first.id, second.id}
    assert other.status == "pending"
    monkeypatch.setattr(worker.ix, "open", lambda _: pytest.fail("cancelled job opened browser"))
    worker._cooldown.record(1)
    asyncio.run(worker._run(second, account))
    assert second.status == "failed"


def test_random_deadline_is_not_rerolled_on_restart(tmp_path, monkeypatch):
    clock = [10000.0]
    monkeypatch.setattr("flow_adapter.cooldown.time.time", lambda: clock[0])
    monkeypatch.setattr("flow_adapter.cooldown.time.monotonic", lambda: clock[0])
    monkeypatch.setattr("flow_adapter.cooldown.random.uniform", lambda a, b: 245)
    path = tmp_path / "cooldown.json"
    cooldown = ProfileCooldown(path, 180, 300)
    assert cooldown.record(1) == 245
    clock[0] += 25
    assert ProfileCooldown(path, 180, 300).remaining(1) == 220


def test_generic_extension_errors_are_not_reported_as_403():
    assert classify_error(ExtensionTaskError("Error exceeded maxretries (0)")) == "generation_error"
    assert classify_error(RuntimeError("HTTP 403 Forbidden")) == "http_403"
    assert classify_error(RuntimeError("PUBLIC_ERROR_UNUSUAL_ACTIVITY")) == "unusual_activity"
    assert classify_error(RuntimeError("task 403 failed")) == "generation_error"


def test_remote_enabled_cannot_clear_rejection_cooldown(tmp_path, monkeypatch):
    account = Account(1, "token", "one", project_id="project")
    worker = FlowWorker(Config("localhost", 1, "unused", (account,), 60, 60), JobStore(tmp_path))
    worker.recovery.reject(1)
    worker.sync_schedulable_states(force=True)
    assert not worker.is_schedulable(account)


def test_refresh_quota_gate_prevents_browser_access(tmp_path, monkeypatch):
    account = Account(1, "token", "one", project_id="project")
    worker = FlowWorker(Config("localhost", 1, "unused", (account,), 60, 60), JobStore(tmp_path))
    worker.quota.update(1, 1050, 500, "flow_rpc")
    assert worker.recovery.claim_quota_probe(1)
    monkeypatch.setattr(worker.ix, "open", lambda _: pytest.fail("repeated quota probe"))
    assert asyncio.run(worker._refresh_quota(account)).remaining == 500


def test_worker_rejection_cancels_queue_and_retains_actual_error(tmp_path, monkeypatch):
    account = Account(1, "token", "one", project_id="project")
    store = JobStore(tmp_path)
    worker = FlowWorker(Config("localhost", 1, "unused", (account,), 60, 60), store)
    current, queued = store.create(1, {}), store.create(1, {})

    def reject(_):
        raise RuntimeError("HTTP 403: PUBLIC_ERROR_UNUSUAL_ACTIVITY")

    monkeypatch.setattr(worker.ix, "open", reject)
    asyncio.run(worker._run(current, account))
    assert current.error_category == "unusual_activity"
    assert current.error_stage == "running"
    assert current.error == "HTTP 403: PUBLIC_ERROR_UNUSUAL_ACTIVITY"
    assert queued.status == "failed"
    assert queued.error_category == "profile_cooldown"
    assert not worker.is_schedulable(account)



@pytest.mark.parametrize("message", ["We noticed some unusual activity", "我们发现了一些异常活动。", "我們發現了一些異常活動。"])
def test_localized_unusual_activity_is_quarantined(message):
    from flow_adapter.worker import _unusual_activity_count
    assert classify_error(RuntimeError(message)) == "unusual_activity"
    assert _unusual_activity_count(message) == 1
    assert _unusual_activity_count(message + message) == 2



def test_rejection_moves_only_queued_jobs_and_keeps_inputs(tmp_path, monkeypatch):
    accounts = tuple(Account(i, str(i), str(i), project_id="project", schedulable=i != 4) for i in range(1, 6))
    store = JobStore(tmp_path)
    worker = FlowWorker(Config("localhost", 1, "unused", accounts, 60, 60), store)
    worker.quota.update(5, 1050, 0, "flow_rpc")
    worker.recovery.reject(1)
    first = store.create(1, {"reference_images": ["data:image/png;base64,original-input"]})
    second = store.create(1, {})
    running = store.create(1, {})
    running.status = "generating"
    running.flow_media_id = "already-submitted"
    submitted = store.create(1, {})
    submitted.submitted.set()
    failed = store.create(1, {})
    failed.status = "failed"
    started = []
    monkeypatch.setattr(worker, "start", lambda job, account: started.append((job.id, account.profile_id)))
    worker._redistribute_queued(accounts[0])
    assert {first.profile_id, second.profile_id} == {2, 3}
    assert first.request["reference_images"] == ["data:image/png;base64,original-input"]
    assert first.status == second.status == "pending"
    assert {job_id for job_id, _ in started} == {first.id, second.id}
    assert running.profile_id == submitted.profile_id == failed.profile_id == 1
    assert not worker.is_schedulable(accounts[0])
    raw = json.loads((store.jobs_dir / (first.id + ".json")).read_text())
    assert raw["id"] == first.id and raw["profile_id"] == first.profile_id
    # A second dispatch must not create duplicate target threads.
    worker._redistribute_queued(accounts[0])
    assert len(started) == 2


def test_stale_source_thread_cannot_execute_reassigned_job(tmp_path, monkeypatch):
    accounts = (Account(1, "a", "a", project_id="project"), Account(2, "b", "b", project_id="project"))
    store = JobStore(tmp_path)
    worker = FlowWorker(Config("localhost", 1, "unused", accounts, 60, 60), store)
    job = store.create(1, {})
    store.redistribute_pending(1, [2])
    calls = []
    async def run(job, account):
        calls.append(account.profile_id)
        job.status = "done"
    monkeypatch.setattr(worker, "_run", run)
    worker._run_thread(job, accounts[0])
    assert calls == [] and not job.submitted.is_set()
    worker._run_thread(job, accounts[1])
    worker._run_thread(job, accounts[0])
    worker._run_thread(job, accounts[1])
    assert calls == [2]


def test_full_rejection_path_reassigns_queue_without_retrying_failed_job(tmp_path, monkeypatch):
    accounts = (Account(1, "a", "a", project_id="project"), Account(2, "b", "b", project_id="project"))
    store = JobStore(tmp_path)
    worker = FlowWorker(Config("localhost", 1, "unused", accounts, 60, 60), store)
    current, queued = store.create(1, {}), store.create(1, {})
    def reject(_):
        raise RuntimeError("PUBLIC_ERROR_UNUSUAL_ACTIVITY")
    started = []
    monkeypatch.setattr(worker.ix, "open", reject)
    monkeypatch.setattr(worker, "start", lambda job, account: started.append((job.id, account.profile_id)))
    asyncio.run(worker._run(current, accounts[0]))
    # Refused before anything was generated: handed to one other profile once.
    assert current.status == "pending" and current.profile_id == 2
    assert current.request["_reassigned_from"] == 1
    assert queued.status == "pending" and queued.profile_id == 2
    assert started == [(queued.id, 2), (current.id, 2)]
    assert not worker.is_schedulable(accounts[0])


def test_rejected_job_is_not_reassigned_twice_or_when_disabled(tmp_path, monkeypatch):
    accounts = (Account(1, "a", "a", project_id="project"), Account(2, "b", "b", project_id="project"))
    store = JobStore(tmp_path)
    worker = FlowWorker(Config("localhost", 1, "unused", accounts, 60, 60), store)
    job = store.create(1, {})
    job.request["_reassigned_from"] = 2
    def reject(_):
        raise RuntimeError("PUBLIC_ERROR_UNUSUAL_ACTIVITY")
    monkeypatch.setattr(worker.ix, "open", reject)
    monkeypatch.setattr(worker, "start", lambda *_: None)
    asyncio.run(worker._run(job, accounts[0]))
    assert job.status == "failed" and job.profile_id == 1

    store2 = JobStore(tmp_path / "other")
    worker2 = FlowWorker(Config("localhost", 1, "unused", accounts, 60, 60, reassign_rejected_once=False), store2)
    other = store2.create(1, {})
    monkeypatch.setattr(worker2.ix, "open", reject)
    monkeypatch.setattr(worker2, "start", lambda *_: None)
    asyncio.run(worker2._run(other, accounts[0]))
    assert other.status == "failed" and other.error_category == "unusual_activity"


def test_third_rejection_requires_manual_review(tmp_path, monkeypatch):
    clock = [10000.0]
    monkeypatch.setattr("flow_adapter.recovery.time.time", lambda: clock[0])
    worker, account, remote, calls = remote_worker(tmp_path, monkeypatch)
    for _ in range(3):
        count = worker.recovery.reject(1)
        clock[0] += 86400
    assert count == 3
    worker.recovery.set_review(1, remote["revision"])
    worker._sync_remote_cooldown(account)
    assert worker.recovery.blocked(1)
    # An administrator turns the account back on: the review is cleared.
    remote.update(schedulable=True, revision="admin-enabled")
    worker._sync_remote_cooldown(account)
    assert not worker.recovery.blocked(1)
    assert worker.recovery.in_probation(1)



def remote_worker(tmp_path, monkeypatch, *, enabled=True):
    account = Account(1, "token", "test", project_id="project", sub2api_account_id=100)
    worker = FlowWorker(Config("localhost", 1, "unused", (account,), 60, 60), JobStore(tmp_path))
    remote = {"schedulable": enabled, "revision": "original"}
    calls = []
    monkeypatch.setattr(worker.sub2api, "get_schedule_state", lambda _: dict(remote))
    def set_state(_, enabled):
        calls.append(enabled)
        remote.update(schedulable=enabled, revision="adapter-" + str(len(calls)))
    monkeypatch.setattr(worker.sub2api, "set_schedulable", set_state)
    return worker, account, remote, calls


def test_remote_disable_and_restore_survives_restart(tmp_path, monkeypatch):
    clock = [10000.0]
    monkeypatch.setattr("flow_adapter.recovery.time.time", lambda: clock[0])
    worker, account, remote, calls = remote_worker(tmp_path, monkeypatch)
    worker.recovery.reject(1)
    worker._sync_remote_cooldown(account)
    assert calls == [False] and not remote["schedulable"]
    worker.recovery = RecoveryState(tmp_path)
    worker._sync_remote_cooldown(account)
    assert calls == [False]
    clock[0] += 7200
    worker._sync_remote_cooldown(account)
    assert calls == [False, True] and remote["schedulable"]
    worker._sync_remote_cooldown(account)
    assert calls == [False, True]
    assert worker.recovery.remote_control(1) == {}


def test_remote_manually_disabled_account_is_never_claimed_or_restored(tmp_path, monkeypatch):
    clock = [10000.0]
    monkeypatch.setattr("flow_adapter.recovery.time.time", lambda: clock[0])
    worker, account, remote, calls = remote_worker(tmp_path, monkeypatch, enabled=False)
    worker.recovery.reject(1)
    worker._sync_remote_cooldown(account)
    clock[0] += 7200
    worker._sync_remote_cooldown(account)
    assert calls == [] and not remote["schedulable"]


def test_manual_change_during_cooldown_prevents_auto_restore(tmp_path, monkeypatch):
    clock = [10000.0]
    monkeypatch.setattr("flow_adapter.recovery.time.time", lambda: clock[0])
    worker, account, remote, calls = remote_worker(tmp_path, monkeypatch)
    worker.recovery.reject(1)
    worker._sync_remote_cooldown(account)
    remote["revision"] = "manually-updated"
    worker._sync_remote_cooldown(account)
    clock[0] += 7200
    worker._sync_remote_cooldown(account)
    assert calls == [False] and not remote["schedulable"]


def test_remote_disable_failure_keeps_local_block_and_retries(tmp_path, monkeypatch):
    worker, account, remote, calls = remote_worker(tmp_path, monkeypatch)
    worker.recovery.reject(1)
    original = worker.sub2api.set_schedulable
    def fail(*_):
        raise RuntimeError("network unavailable")
    monkeypatch.setattr(worker.sub2api, "set_schedulable", fail)
    with pytest.raises(RuntimeError):
        worker._sync_remote_cooldown(account)
    assert worker.recovery.blocked(1)
    monkeypatch.setattr(worker.sub2api, "set_schedulable", original)
    worker._sync_remote_cooldown(account)
    assert calls == [False] and not remote["schedulable"]


def test_uncertain_disable_is_not_automatically_restored(tmp_path, monkeypatch):
    clock = [10000.0]
    monkeypatch.setattr("flow_adapter.recovery.time.time", lambda: clock[0])
    worker, account, remote, calls = remote_worker(tmp_path, monkeypatch, enabled=False)
    worker.recovery.reject(1)
    worker.recovery.set_remote_control(1, {"phase": "disabling"})
    worker._sync_remote_cooldown(account)
    clock[0] += 7200
    worker._sync_remote_cooldown(account)
    assert calls == [] and not remote["schedulable"]


def test_skip_reason_survives_restarts_and_repeated_checks(tmp_path, monkeypatch):
    clock = [10000.0]
    monkeypatch.setattr("flow_adapter.recovery.time.time", lambda: clock[0])
    worker, account, remote, calls = remote_worker(tmp_path, monkeypatch)
    worker.recovery.reject(1)
    worker._sync_remote_cooldown(account)
    remote["revision"] = "explicit-switch-edit"
    clock[0] += 7200
    worker._sync_remote_cooldown(account)
    worker.recovery = RecoveryState(tmp_path)
    control = worker.recovery.remote_control(1)
    assert control["phase"] == "review_required" and control["reason"]
    worker._sync_remote_cooldown(account)
    assert worker.recovery.remote_control(1) == control
    assert calls == [False]


def test_generic_account_timestamp_is_ignored_for_restore(tmp_path, monkeypatch):
    clock = [10000.0]
    monkeypatch.setattr("flow_adapter.recovery.time.time", lambda: clock[0])
    worker, account, remote, calls = remote_worker(tmp_path, monkeypatch)
    worker.recovery.reject(1)
    worker._sync_remote_cooldown(account)
    # Only a scheduling version is authoritative now. Unrelated fields may change.
    remote["updated_at"] = "changed-by-quota-or-usage"
    clock[0] += 7200
    worker._sync_remote_cooldown(account)
    assert calls == [False, True]


def test_integer_switch_version_detects_concurrent_writes(tmp_path, monkeypatch):
    worker, account, remote, calls = remote_worker(tmp_path, monkeypatch)
    remote["revision"] = 0
    def concurrent_write(_, enabled):
        remote.update(schedulable=False, revision=2)
    monkeypatch.setattr(worker.sub2api, "set_schedulable", concurrent_write)
    worker.recovery.reject(1)
    worker._sync_remote_cooldown(account)
    control = worker.recovery.remote_control(1)
    assert control["phase"] == "review_required"
    assert control["reason"] == "concurrent_schedule_write"


def test_pre_submit_network_error_cools_down_profile_and_reassigns_once(tmp_path, monkeypatch):
    accounts = (Account(1, "a", "a", project_id="project"), Account(2, "b", "b", project_id="project"))
    store = JobStore(tmp_path)
    worker = FlowWorker(Config("localhost", 1, "unused", accounts, 60, 60), store)
    job = store.create(1, {"prompt": "test"})
    started = []
    monkeypatch.setattr(
        worker.ix,
        "open",
        lambda _: (_ for _ in ()).throw(RuntimeError("Page.goto: net::ERR_SOCKS_CONNECTION_FAILED")),
    )
    monkeypatch.setattr(worker, "start", lambda j, acc: started.append((j.id, acc.profile_id)))
    asyncio.run(worker._run(job, accounts[0]))

    assert job.status == "pending" and job.profile_id == 2
    assert job.error_details["reassignments"][0]["reason"] == "network_error"
    assert started == [(job.id, 2)]
    assert worker._cooldown.remaining(1) >= 290

    # A second network failure on the reassigned job must fail rather than loop.
    asyncio.run(worker._run(job, accounts[1]))
    assert job.status == "failed" and job.error_category == "network_error"


def test_pre_submit_quota_exhausted_halts_profile_and_reassigns_once(tmp_path, monkeypatch):
    accounts = (Account(1, "a", "a", project_id="project"), Account(2, "b", "b", project_id="project"))
    store = JobStore(tmp_path)
    worker = FlowWorker(Config("localhost", 1, "unused", accounts, 60, 60), store)
    job = store.create(1, {"prompt": "test"})
    started = []
    monkeypatch.setattr(
        worker.ix,
        "open",
        lambda _: (_ for _ in ()).throw(RuntimeError("Not enough credits to generate")),
    )
    monkeypatch.setattr(worker, "start", lambda j, acc: started.append((j.id, acc.profile_id)))
    asyncio.run(worker._run(job, accounts[0]))

    assert not worker.is_schedulable(accounts[0])
    assert job.status == "pending" and job.profile_id == 2
    assert job.error_details["reassignments"][0]["reason"] == "quota_exhausted"
    assert started == [(job.id, 2)]


def test_submitted_job_never_reassigns_on_network_or_quota_error(tmp_path, monkeypatch):
    accounts = (Account(1, "a", "a", project_id="project"), Account(2, "b", "b", project_id="project"))
    store = JobStore(tmp_path)
    worker = FlowWorker(Config("localhost", 1, "unused", accounts, 60, 60), store)
    job = store.create(1, {"prompt": "test"})
    job.flow_media_id = "already-billed-media"
    monkeypatch.setattr(
        worker.ix,
        "open",
        lambda _: (_ for _ in ()).throw(RuntimeError("Page.goto: net::ERR_SOCKS_CONNECTION_FAILED")),
    )
    monkeypatch.setattr(worker, "start", lambda *_: pytest.fail("billed job must never reassign"))
    asyncio.run(worker._run(job, accounts[0]))
    assert job.status == "failed" and job.profile_id == 1
