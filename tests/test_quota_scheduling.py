import asyncio
import json
from types import SimpleNamespace

import pytest

from flow_adapter.config import Account, Config
from flow_adapter.jobs import JobStore
from flow_adapter.quota import QuotaStore
from flow_adapter.recovery import RecoveryState
from flow_adapter.worker import FlowWorker


def setup_worker(tmp_path, monkeypatch):
    accounts = tuple(Account(i, str(i), str(i), project_id='project', sub2api_account_id=100+i)
                     for i in range(1, 5))
    worker = FlowWorker(Config('localhost', 1, 'unused', accounts, 60, 60), JobStore(tmp_path))
    remote = {101: True, 102: True, 103: True, 104: False}
    calls, started = [], []
    def set_state(account_id, enabled):
        calls.append((account_id, enabled))
        remote[account_id] = enabled
    worker.sub2api = SimpleNamespace(
        get_schedulable=lambda aid: remote[aid], set_schedulable=set_state,
        get_schedule_state=lambda aid: {'schedulable': remote[aid], 'revision': len(calls)},
        set_exhausted=lambda *_: None, set_quota=lambda *_: None,
    )
    monkeypatch.setattr(worker, 'start', lambda job, account: started.append((job.id, account.profile_id)))
    worker.quota.update(3, 1050, 14, 'flow_rpc')
    return worker, accounts, remote, calls, started


@pytest.mark.parametrize('remaining,eligible', [(0, False), (1, False), (14, False), (15, True), (16, True)])
def test_exact_credit_boundary_blocks_all_submission_routes(tmp_path, monkeypatch, remaining, eligible):
    worker, accounts, remote, calls, started = setup_worker(tmp_path, monkeypatch)
    snapshot = worker.quota.update(1, 1050, remaining, 'flow_rpc')
    assert snapshot.available == eligible
    assert worker.is_schedulable(accounts[0]) == eligible
    resolved = worker.resolve_account(accounts[0])
    assert resolved.profile_id == (1 if eligible else 2)
    assert QuotaStore(tmp_path/'quota.json').get(1).available == eligible


@pytest.mark.parametrize('error', ['Not enough credits to generate', '积分不足，无法生成视频'])
def test_insufficient_credit_failure_closes_remote_and_moves_only_unsubmitted_work(tmp_path, monkeypatch, error):
    worker, accounts, remote, calls, started = setup_worker(tmp_path, monkeypatch)
    current = worker.store.create(1, {})
    queued = worker.store.create(1, {'reference_images': ['data:image/png;base64,original']})
    generating = worker.store.create(1, {})
    generating.status = 'generating'
    generating.flow_media_id = 'submitted-media'
    submitted = worker.store.create(1, {})
    submitted.submitted.set()
    def fail(_): raise RuntimeError(error)
    monkeypatch.setattr(worker.ix, 'open', fail)
    asyncio.run(worker._run(current, accounts[0]))
    assert current.profile_id == 2 and current.status == 'pending'
    assert current.error_details['reassignments'][0]['reason'] == 'quota_exhausted'
    assert not remote[101] and calls == [(101, False)]
    assert not worker.is_schedulable(accounts[0])
    assert queued.profile_id == 2 and queued.status == 'pending'
    assert queued.request['reference_images'] == ['data:image/png;base64,original']
    assert started == [(queued.id, 2), (current.id, 2)]
    assert generating.profile_id == submitted.profile_id == 1
    assert generating.status == 'generating' and not queued.submitted.is_set()

    # If the reassigned job hits insufficient credits again, it terminates as failed.
    asyncio.run(worker._run(current, accounts[1]))
    assert current.status == 'failed' and current.error_category == 'quota_exhausted'


def test_admin_api_failure_still_moves_queue_and_disable_retries_after_reload(tmp_path, monkeypatch):
    worker, accounts, remote, calls, started = setup_worker(tmp_path, monkeypatch)
    queued = worker.store.create(1, {})
    snapshot = worker.quota.update(1, 1050, 14, 'flow_rpc')
    original = worker.sub2api.set_schedulable
    def unavailable(*_): raise RuntimeError('admin API unavailable')
    worker.sub2api.set_schedulable = unavailable
    worker._halt_for_quota(accounts[0], snapshot, 'balance_below_minimum')
    assert not worker.is_schedulable(accounts[0]) and remote[101]
    assert started == [(queued.id, 2)]
    worker.recovery = RecoveryState(tmp_path)
    assert worker.recovery.quota_control(1)['phase'] == 'pending_disable'
    worker.sub2api.set_schedulable = original
    worker._sync_quota_state(accounts[0])
    assert not remote[101] and worker.recovery.quota_control(1)['phase'] == 'disabled'


def test_known_low_credit_cache_is_enforced_without_opening_browser(tmp_path, monkeypatch):
    worker, accounts, remote, calls, started = setup_worker(tmp_path, monkeypatch)
    worker.quota.update(1, 1050, 14, 'flow_rpc')
    monkeypatch.setattr(worker.ix, 'open', lambda _: pytest.fail('browser opened'))
    worker._sync_quota_state(accounts[0])
    worker._sync_quota_state(accounts[0])
    assert calls == [(101, False)] and not remote[101]


def test_quota_hold_is_not_reenabled_by_rejection_expiry_or_balance_change(tmp_path, monkeypatch):
    worker, accounts, remote, calls, started = setup_worker(tmp_path, monkeypatch)
    clock = [10000.0]
    monkeypatch.setattr('flow_adapter.recovery.time.time', lambda: clock[0])
    worker.recovery.reject(1)
    worker._sync_remote_cooldown(accounts[0])
    snapshot = worker.quota.update(1, 1050, 0, 'generation_error')
    worker._halt_for_quota(accounts[0], snapshot, 'insufficient_credits_error')
    clock[0] += 7201
    worker._sync_remote_cooldown(accounts[0])
    assert not remote[101] and not any(enabled for _, enabled in calls)
    worker.quota.update(1, 1050, 100, 'flow_rpc')
    worker._sync_quota_state(accounts[0])
    assert not remote[101] and worker.recovery.quota_control(1) == {}


def test_cooldown_source_cannot_fail_or_signal_job_already_reassigned(tmp_path, monkeypatch):
    worker, accounts, remote, calls, started = setup_worker(tmp_path, monkeypatch)
    job = worker.store.create(1, {})
    worker._cooldown.record(1)
    async def handoff(_):
        snapshot = worker.quota.update(1, 1050, 14, 'flow_rpc')
        worker._halt_for_quota(accounts[0], snapshot, 'balance_below_minimum')
    monkeypatch.setattr('flow_adapter.worker.asyncio.sleep', handoff)
    asyncio.run(worker._run(job, accounts[0]))
    assert job.profile_id == 2 and job.status == 'pending'
    assert not job.submitted.is_set() and started == [(job.id, 2)]
    assert job.error is None


def test_no_destination_only_finishes_unsubmitted_jobs(tmp_path, monkeypatch):
    worker, accounts, remote, calls, started = setup_worker(tmp_path, monkeypatch)
    remote[102] = False
    queued = worker.store.create(1, {})
    submitted = worker.store.create(1, {})
    submitted.submitted.set()
    snapshot = worker.quota.update(1, 1050, 0, 'generation_error')
    worker._halt_for_quota(accounts[0], snapshot, 'insufficient_credits_error')
    assert queued.status == 'failed' and queued.error_category == 'quota_exhausted'
    assert submitted.status == 'pending' and submitted.profile_id == 1
    assert started == []


@pytest.mark.parametrize('remaining', [14, 15])
def test_probe_enforces_threshold_before_quota_mirror_can_fail(tmp_path, monkeypatch, remaining):
    from flow_adapter import worker as module
    worker, accounts, remote, calls, started = setup_worker(tmp_path, monkeypatch)
    queued = worker.store.create(1, {})
    async def connect(_): return SimpleNamespace(contexts=[object()])
    async def stop(): pass
    pw = SimpleNamespace(chromium=SimpleNamespace(connect_over_cdp=connect), stop=stop)
    async def start(): return pw
    async def balance(*_): return remaining
    monkeypatch.setattr(module, 'async_playwright', lambda: SimpleNamespace(start=start))
    monkeypatch.setattr(module, 'fetch_migrated_credits', balance)
    monkeypatch.setattr(worker.ix, 'open', lambda _: SimpleNamespace(debugging_address='unused'))
    def mirror_error(*_): raise RuntimeError('quota mirror unavailable')
    worker.sub2api.set_quota = mirror_error
    snapshot = worker.refresh_quota(accounts[0])
    assert snapshot.remaining == remaining
    assert remote[101] == (remaining >= 15)
    assert queued.profile_id == (1 if remaining >= 15 else 2)


@pytest.mark.parametrize('remote_enabled', [False, True])
def test_refresh_api_can_verify_manually_enabled_account_but_never_opens_disabled_one(tmp_path, monkeypatch, remote_enabled):
    from flow_adapter.app import create_app
    worker, accounts, remote, calls, started = setup_worker(tmp_path, monkeypatch)
    remote[101] = remote_enabled
    worker.quota.update(1, 1050, 0, 'generation_error')
    refreshed = []
    def refresh(account):
        refreshed.append(account.profile_id)
        return worker.quota.update(account.profile_id, 1050, 15, 'flow_rpc')
    monkeypatch.setattr(worker, 'refresh_quota', refresh)
    monkeypatch.setattr('flow_adapter.app.JobStore', lambda _: worker.store)
    monkeypatch.setattr('flow_adapter.app.FlowWorker', lambda *_: worker)
    response = create_app(worker.config).test_client().get('/v1/flow/quota?refresh=1', headers={'Authorization': 'Bearer 1'})
    assert response.status_code == 200
    assert refreshed == ([1] if remote_enabled else [])
    assert response.json['available'] == remote_enabled
