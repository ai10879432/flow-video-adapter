from __future__ import annotations

import asyncio
import time
from pathlib import Path

import pytest

from flow_adapter import asset_cache as asset_cache_mod
from flow_adapter.asset_cache import AssetCache, sha256_file
from flow_adapter import gflow_compat
from flow_adapter.gflow_compat import (
    JobRunScope,
    _attach_frame_with_cache,
    _attach_references_with_cache,
    _close_picker_or_confirm,
    install as install_gflow_compat,
    job_run_scope,
)
from flow_adapter.jobs import JobStore
from flow_adapter.worker import FlowWorker


def test_asset_cache_roundtrip_isolation_eviction_and_toggle(tmp_path: Path, monkeypatch):
    cache_file = tmp_path / "asset-cache.json"
    img_a = tmp_path / "a.png"
    img_b = tmp_path / "b.png"
    img_a.write_bytes(b"\x89PNG\r\n\x1a\n" + b"A" * 64)
    img_b.write_bytes(b"\x89PNG\r\n\x1a\n" + b"B" * 64)
    da = sha256_file(img_a)
    db = sha256_file(img_b)

    cache = AssetCache(cache_file, max_per_project=16)
    mid_a = "11111111-2222-3333-4444-555555555555"
    mid_b = "66666666-7777-8888-9999-aaaaaaaaaaaa"
    proj_1 = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"
    proj_2 = "ffffffff-0000-1111-2222-333333333333"

    # Rejects storing project_id as media_id
    assert cache.put(13, proj_1, da, media_id=proj_1, display_name="bad.png") is None

    entry = cache.put(13, proj_1, da, media_id=mid_a, display_name="char-a-12345678.png")
    assert entry is not None and entry.media_id == mid_a
    # Isolated across profiles and projects
    assert cache.get(14, proj_1, da) is None
    assert cache.get(13, proj_2, da) is None

    # Reload from disk
    reloaded = AssetCache(cache_file, max_per_project=16)
    hit = reloaded.get(13, proj_1, da)
    assert hit is not None
    assert hit.media_id == mid_a
    assert hit.display_name == "char-a-12345678.png"

    # Env toggle disables reads without deleting file
    monkeypatch.setenv("FLOW_ASSET_CACHE", "0")
    assert reloaded.get(13, proj_1, da) is None
    monkeypatch.setenv("FLOW_ASSET_CACHE", "1")
    assert reloaded.get(13, proj_1, da) is not None

    # Evict removes entry and persists
    reloaded.put(13, proj_1, db, media_id=mid_b, display_name="char-b-87654321.png")
    assert reloaded.evict(13, proj_1, da) is True
    assert AssetCache(cache_file).get(13, proj_1, da) is None
    assert AssetCache(cache_file).get(13, proj_1, db) is not None


def test_attach_references_reuses_cached_sha256_and_skips_upload(tmp_path: Path, monkeypatch):
    cache = AssetCache(tmp_path / "asset-cache.json")
    proj = "11111111-2222-4333-8444-555555555555"
    shared_1 = tmp_path / "ref1.jpg"
    shared_2 = tmp_path / "ref2.jpg"
    fresh_3 = tmp_path / "ref3.jpg"
    shared_1.write_bytes(b"\xff\xd8\xff" + b"shared-one")
    shared_2.write_bytes(b"\xff\xd8\xff" + b"shared-two")
    fresh_3.write_bytes(b"\xff\xd8\xff" + b"fresh-three")

    mid_1 = "11111111-1111-4111-8111-111111111111"
    mid_2 = "22222222-2222-4222-8222-222222222222"
    mid_3 = "33333333-3333-4333-8333-333333333333"
    cache.put(17, proj, sha256_file(shared_1), media_id=mid_1, display_name="ref1-aaaa1111.jpg")
    cache.put(17, proj, sha256_file(shared_2), media_id=mid_2, display_name="ref2-bbbb2222.jpg")

    uploads = []
    mentions = []

    class FakeComposer:
        async def _upload_via_toolbar(self, page, project_id, path: Path):
            uploads.append(path.name)
            return mid_3, "ref3-cccc3333.jpg"

        async def clear_composer(self, page):
            pass

    async def fake_mention(_orig, _self, _page, name, *, expect_chips, max_attempts=None):
        mentions.append((name, expect_chips, max_attempts))

    monkeypatch.setattr(gflow_compat, "_mention_by_name_resilient", fake_mention)
    scope = JobRunScope(job_id="flow-test1", profile_id=17, project_id=proj, asset_cache=cache)

    with job_run_scope(scope):
        ids = asyncio.run(
            _attach_references_with_cache(
                None,
                None,
                FakeComposer(),
                object(),
                proj,
                (shared_1, shared_2, fresh_3),
            )
        )

    assert ids == (mid_1, mid_2, mid_3)
    assert uploads == ["ref3.jpg"]
    assert scope.images_cached == 2
    assert scope.images_uploaded == 1
    assert scope.fresh_upload_ids == [mid_3]
    assert mentions == [
        ("ref1-aaaa1111.jpg", 1, 2),
        ("ref2-bbbb2222.jpg", 2, 2),
        ("ref3-cccc3333.jpg", 3, None),
    ]
    # Freshly uploaded ref3 is now cached too
    assert cache.get(17, proj, sha256_file(fresh_3)).media_id == mid_3


def test_attach_references_self_heals_when_cached_asset_missing_in_picker(tmp_path: Path, monkeypatch):
    cache = AssetCache(tmp_path / "asset-cache.json")
    proj = "11111111-2222-4333-8444-555555555555"
    stale_img = tmp_path / "stale.jpg"
    stale_img.write_bytes(b"\xff\xd8\xff" + b"deleted-in-ui")
    old_mid = "11111111-1111-4111-8111-111111111111"
    new_mid = "99999999-9999-4999-8999-999999999999"
    cache.put(17, proj, sha256_file(stale_img), media_id=old_mid, display_name="stale-deadbeef.jpg")

    clears = []
    uploads = []
    mention_calls = []

    class FakeComposer:
        async def _upload_via_toolbar(self, page, project_id, path: Path):
            uploads.append(path.name)
            return new_mid, "stale-cafebabe.jpg"

        async def clear_composer(self, page):
            clears.append(1)

    async def fake_mention(_orig, _self, _page, name, *, expect_chips, max_attempts=None):
        mention_calls.append((name, max_attempts))
        if name == "stale-deadbeef.jpg":
            raise RuntimeError("not found in picker")

    monkeypatch.setattr(gflow_compat, "_mention_by_name_resilient", fake_mention)
    scope = JobRunScope(job_id="flow-heal", profile_id=17, project_id=proj, asset_cache=cache)

    with job_run_scope(scope):
        ids = asyncio.run(
            _attach_references_with_cache(
                None, None, FakeComposer(), object(), proj, (stale_img,)
            )
        )

    assert ids == (new_mid,)
    assert uploads == ["stale.jpg"]
    assert len(clears) == 2
    assert scope.images_cached == 0
    assert scope.images_uploaded == 1
    assert scope.fresh_upload_ids == [new_mid]
    assert cache.get(17, proj, sha256_file(stale_img)).media_id == new_mid


def test_attach_frame_with_cache_hit_and_stale_eviction(tmp_path: Path, monkeypatch):
    cache = AssetCache(tmp_path / "asset-cache.json")
    proj = "11111111-2222-4333-8444-555555555555"
    # Minimal valid PNG header (16x16) so validate_image_file passes
    import struct, zlib

    def make_png(w=16, h=16, fill=120):
        raw = b"".join(b"\x00" + bytes([fill] * (w * 3)) for _ in range(h))
        ihdr = struct.pack(">IIBBBBB", w, h, 8, 2, 0, 0, 0)
        def chunk(tag, data):
            return struct.pack(">I", len(data)) + tag + data + struct.pack(">I", zlib.crc32(tag + data) & 0xFFFFFFFF)
        return b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", ihdr) + chunk(b"IDAT", zlib.compress(raw)) + chunk(b"IEND", b"")

    frame = tmp_path / "start.png"
    frame.write_bytes(make_png())
    cached_mid = "44444444-4444-4444-8444-444444444444"
    cache.put(18, proj, sha256_file(frame), media_id=cached_mid, display_name="start-1234abcd.png")

    uploads = []
    picked = []

    async def no_clear(_page):
        pass

    async def fake_pick(_orig, _self, _page, name, media_id, *, chip_label="Start", expect_bound_chips=1, max_attempts=None):
        picked.append((name, media_id, chip_label, expect_bound_chips, max_attempts))

    class FakeComposer:
        async def _upload_via_toolbar(self, page, project_id, path):
            uploads.append(path.name)
            return "55555555-5555-4555-8555-555555555555", "start-fresh999.png"

        async def _pick_frame_by_name(self, page, name, media_id, *, chip_label="Start", expect_bound_chips=1):
            picked.append((name, media_id, chip_label, expect_bound_chips, None))

    monkeypatch.setattr(gflow_compat, "_clear_stale_frame_chips", no_clear)
    monkeypatch.setattr(gflow_compat, "_pick_frame_by_name_resilient", fake_pick)

    scope = JobRunScope(job_id="flow-frame", profile_id=18, project_id=proj, asset_cache=cache)
    with job_run_scope(scope):
        got = asyncio.run(
            _attach_frame_with_cache(
                None,
                None,
                FakeComposer(),
                object(),
                proj,
                frame,
                chip_label="Start",
                expect_bound_chips=1,
                clear_first=True,
            )
        )
    assert got == cached_mid
    assert uploads == []
    assert scope.images_cached == 1
    assert picked == [("start-1234abcd.png", cached_mid, "Start", 1, 2)]


def test_close_picker_or_confirm_clicks_confirm_immediately_without_waiting_full_grace(monkeypatch):
    async def no_wait(*_args, **_kwargs):
        pass

    monkeypatch.setattr(gflow_compat, "_wait_jitter", no_wait)
    state = {"picker_open": True, "confirm_clicked": False}

    class FakePicker:
        async def wait_for(self, *, state: str, timeout: int):
            assert state == "hidden"
            deadline = time.monotonic() + timeout / 1000.0
            while state_dict["picker_open"]:
                if time.monotonic() >= deadline:
                    raise TimeoutError("picker still open")
                await asyncio.sleep(0.01)

    state_dict = state

    class FakeConfirm:
        async def wait_for(self, *, state: str, timeout: int):
            assert state == "visible"
            await asyncio.sleep(0.03)

        async def is_visible(self):
            return True

        async def click(self, **kwargs):
            state_dict["confirm_clicked"] = True
            state_dict["picker_open"] = False

    t0 = time.monotonic()
    clicked = asyncio.run(
        _close_picker_or_confirm(
            object(), FakePicker(), FakeConfirm(), grace_ms=3000, hide_timeout_ms=5000
        )
    )
    elapsed = time.monotonic() - t0
    assert clicked is True
    assert state["confirm_clicked"] is True
    assert elapsed < 0.5  # Far below the 3.0s grace timeout


def test_result_url_grace_and_await_terminal_timing():
    install_gflow_compat()
    import gflow_cli.api.transports.migrated_composer as migrated_composer
    from gflow_cli.api.transports.batchexecute import GenerationRecord

    assert migrated_composer.RESULT_URL_GRACE_S <= 3.0

    async def run_probe():
        loop = asyncio.get_running_loop()
        terminal = loop.create_future()
        done_no_url = loop.create_future()
        scope = JobRunScope(job_id="flow-grace", profile_id=20, project_id="proj")
        orig_grace = migrated_composer.RESULT_URL_GRACE_S
        migrated_composer.RESULT_URL_GRACE_S = 0.08
        try:
            with job_run_scope(scope):
                asyncio.get_running_loop().call_later(
                    0.02,
                    lambda: done_no_url.set_result(GenerationRecord("wf1", "proj", "m1", 3)),
                )
                rec = await migrated_composer.MigratedComposer._await_terminal(
                    terminal,
                    done_no_url,
                    deadline=time.monotonic() + 5.0,
                    workflow_id="wf1",
                )
                assert rec.media_id == "m1"
                assert scope.cloud_done_mono is not None
                assert 0.04 <= scope.url_grace_s <= 0.5
        finally:
            migrated_composer.RESULT_URL_GRACE_S = orig_grace

    asyncio.run(run_probe())


def test_open_project_editor_skips_reload_when_already_on_project(monkeypatch):
    project_url = "https://flow.google.com/project/standing-123"
    ensure_calls = []

    async def fake_ensure(page, url, *, timeout_s):
        ensure_calls.append((url, timeout_s, page.navigations))
        if page.fail_first and len(ensure_calls) == 1:
            raise RuntimeError("stale dom")

    monkeypatch.setattr(FlowWorker, "_ensure_flow_editor", staticmethod(fake_ensure))

    class Page:
        def __init__(self, url: str, *, fail_first: bool = False):
            self.url = url
            self.navigations = 0
            self.fail_first = fail_first

        async def goto(self, url, **kwargs):
            self.url = url
            self.navigations += 1

        async def wait_for_timeout(self, ms):
            pass

        def locator(self, _sel):
            class _L:
                async def count(self):
                    return 1
            return _L()

    # Healthy standing tab: 0 navigations!
    healthy_page = Page(project_url)
    asyncio.run(FlowWorker._open_project_editor(None, None, healthy_page, project_url))
    assert healthy_page.navigations == 0
    assert len(ensure_calls) == 1

    # Stale standing tab on attempt 0 falls back to page.goto on attempt 1
    ensure_calls.clear()
    stale_page = Page(project_url, fail_first=True)
    asyncio.run(FlowWorker._open_project_editor(None, None, stale_page, project_url))
    assert stale_page.navigations == 1
    assert len(ensure_calls) == 2


def test_job_timings_persisted_in_jobstore_without_affecting_public_schema(tmp_path: Path):
    store = JobStore(tmp_path / "data")
    job = store.create(17, {"model": "omni-1.2-flash", "prompt": "hi", "duration": 10})
    scope = JobRunScope(
        job_id=job.id,
        profile_id=17,
        project_id="proj-1",
        images_uploaded=2,
        images_cached=5,
        settings_s=1.8,
        upload_s=28.4,
        attach_s=21.2,
        prompt_s=2.9,
        submitted_mono=job._created_mono + 62.0,
        cloud_done_mono=job._created_mono + 120.0,
        url_grace_s=2.0,
        download_s=16.5,
    )
    job.timings = FlowWorker._build_timings(
        created_mono=job._created_mono,
        browser_start_mono=job._created_mono + 0.4,
        decode_done_mono=job._created_mono + 0.9,
        editor_ready_mono=job._created_mono + 5.1,
        submitted_mono=scope.submitted_mono,
        run_scope=scope,
        watermark_s=0.92,
        watermark_removed=True,
        images_total=7,
    )
    job.status = "done"
    job.progress = 100
    store.save(job)

    reloaded = store._read(store.jobs_dir / f"{job.id}.json")
    assert reloaded.timings["queue_wait_s"] == 0.4
    assert reloaded.timings["browser_ready_s"] == 4.2
    assert reloaded.timings["upload_s"] == 28.4
    assert reloaded.timings["images_total"] == 7
    assert reloaded.timings["images_uploaded"] == 2
    assert reloaded.timings["images_cached"] == 5
    assert reloaded.timings["cloud_generate_s"] == 58.0
    assert reloaded.timings["url_grace_s"] == 2.0
    assert reloaded.timings["download_s"] == 16.5
    assert reloaded.timings["watermark_s"] == 0.92
    assert reloaded.timings["watermark_removed"] is True
    # Public status payload remains compatible with Sub2API
    pub = reloaded.public("http://127.0.0.1:18110")
    assert "timings" not in pub
    assert pub["video"]["duration"] == 10


def test_composer_retains_unsent_prompt_distinguishes_unsent_draft_from_cleared_submit(monkeypatch):
    from flow_adapter.worker import _composer_retains_unsent_prompt, is_ambiguous_submit_timeout

    assert is_ambiguous_submit_timeout(
        RuntimeError("migrated host: the MZZa6b submit reply arrived but its body was unreadable")
    )

    pressed = []

    class FakeComposer:
        def __init__(self, text: str):
            self.text = text

        @property
        def first(self):
            return self

        async def count(self):
            return 1

        async def click(self, **kwargs):
            pass

    class FakeKeyboard:
        async def press(self, key: str):
            pressed.append(key)

    class FakePage:
        def __init__(self, text: str):
            self.comp = FakeComposer(text)
            self.keyboard = FakeKeyboard()

        def locator(self, _sel: str):
            return self.comp

    async def fake_plain(comp):
        return comp.text

    monkeypatch.setattr(gflow_compat, "_plain_composer_text", fake_plain)

    from flow_adapter.platform_keys import select_all_shortcut

    prompt = "Live-action urban cinema, two realistic cats in Shanghai apartment"
    # Case 1: Prompt still in composer -> confirmed unsent, clears draft
    unsent_page = FakePage("  Live-action   urban cinema, two realistic cats in Shanghai apartment ")
    assert asyncio.run(_composer_retains_unsent_prompt(unsent_page, prompt)) is True
    assert pressed == [select_all_shortcut(), "Backspace"]

    # Case 2: Composer cleared by Flow -> NOT confirmed unsent (ambiguous, never resubmit)
    pressed.clear()
    cleared_page = FakePage("")
    assert asyncio.run(_composer_retains_unsent_prompt(cleared_page, prompt)) is False
    assert pressed == []


def test_rebalance_waiting_job_and_lock_wait_jump_to_idle_profile(tmp_path: Path, monkeypatch):
    from flow_adapter.config import Account, Config

    accounts = (
        Account(1, "tok1", "P1", project_id="proj-1"),
        Account(2, "tok2", "P2", project_id="proj-2"),
    )
    store = JobStore(tmp_path / "data")
    worker = FlowWorker(Config("localhost", 18110, "unused", accounts, 60, 60), store)
    monkeypatch.setattr(worker, "is_schedulable", lambda _a: True)

    started_on = []
    monkeypatch.setattr(worker, "start", lambda job, acc: started_on.append((job.id, acc.profile_id)))

    # 1) Direct cooldown rebalance triggers at >=45s when target saves >=25s
    queued = store.create(1, {"prompt": "hello"})
    assert worker._rebalance_waiting_job(queued, accounts[0], 52.0) is True
    assert queued.profile_id == 2
    assert started_on == [(queued.id, 2)]

    # 2) Below 45s threshold does not churn profiles
    queued_short = store.create(1, {"prompt": "short"})
    started_on.clear()
    assert worker._rebalance_waiting_job(queued_short, accounts[0], 30.0) is False
    assert queued_short.profile_id == 1
    assert started_on == []


def test_is_unsent_submit_timeout_distinguishes_zero_rpc_from_dispatched_or_unknown():
    from flow_adapter.gflow_compat import SubmitRequestNeverDispatchedError
    from flow_adapter.worker import (
        classify_error,
        is_ambiguous_submit_timeout,
        is_unsent_submit_timeout,
    )

    # 1. Exact win2 2026-12-14 stale-tab failure: composer cleared & WuwhI sent,
    #    but YhhmEf never left Chromium (0 credits spent -> safe to reload/retry)
    unsent_live = RuntimeError(
        "Transport strategy timed out: migrated host: no YhhmEf/eb1hJf/MZZa6b/nprQif "
        "reply within 120s of clicking submit (rpcs seen: HTrJv, WuwhI, nzlxg)"
    )
    assert is_ambiguous_submit_timeout(unsent_live) is True
    assert is_unsent_submit_timeout(unsent_live) is True
    assert classify_error(unsent_live) == "network_error"

    # 2. Fast watchdog exception and "rpcs seen: none" -> confirmed unsent
    fast_exc = SubmitRequestNeverDispatchedError(
        "migrated host: no YhhmEf/eb1hJf/MZZa6b/nprQif request left the page within 32s "
        "of clicking submit — no submit request ever left the page (rpcs seen: WuwhI)"
    )
    assert is_ambiguous_submit_timeout(fast_exc) is True
    assert is_unsent_submit_timeout(fast_exc) is True
    assert classify_error(fast_exc) == "network_error"

    none_seen = RuntimeError(
        "migrated host: no YhhmEf/eb1hJf/MZZa6b/nprQif reply within 120s of clicking submit (rpcs seen: none)"
    )
    assert is_unsent_submit_timeout(none_seen) is True

    # 3. 2026-12-10 timeout where YhhmEf DID leave the browser -> genuinely ambiguous (NEVER resubmit)
    billed_ambiguous = RuntimeError(
        "Transport strategy timed out: migrated host: no YhhmEf/eb1hJf/MZZa6b/nprQif "
        "reply within 120s of clicking submit (rpcs seen: HTrJv, WuwhI, YhhmEf, nzlxg)"
    )
    assert is_ambiguous_submit_timeout(billed_ambiguous) is True
    assert is_unsent_submit_timeout(billed_ambiguous) is False
    assert classify_error(billed_ambiguous) == "generation_error"

    # 4. Lost reply body -> genuinely ambiguous
    lost_body = RuntimeError("migrated host: the MZZa6b submit reply arrived but its body was unreadable")
    assert is_unsent_submit_timeout(lost_body) is False

    # 5. Unrecognized future RPC ID -> fail-closed against Flow renaming submit RPCs
    unknown_rpc = RuntimeError(
        "migrated host: no YhhmEf/eb1hJf/MZZa6b/nprQif reply within 120s of clicking submit "
        "(rpcs seen: WuwhI, FutureSubmit99)"
    )
    assert is_unsent_submit_timeout(unknown_rpc) is False

    # 6. Bare message without rpcs seen telemetry -> fail-closed
    bare_timeout = RuntimeError("migrated host: no YhhmEf/eb1hJf/MZZa6b/nprQif reply within 120s")
    assert is_unsent_submit_timeout(bare_timeout) is False


def test_ensure_editor_reloads_long_idle_project_tab(monkeypatch):
    import flow_adapter.gflow_compat as gc
    from gflow_cli.api.transports.migrated_composer import MigratedComposer

    gc.install()
    navigations = []
    fake_age = {"idleMs": 10_000, "ageMs": 20_000}

    async def fake_eval(_page, expr, arg=None):
        if "idleMs" in expr:
            return dict(fake_age)
        return None

    monkeypatch.setattr(gc, "main_world_evaluate", fake_eval)
    monkeypatch.setattr(gc.page_guard, "prepare_editor", lambda *a, **k: asyncio.sleep(0))
    monkeypatch.setattr(gc.page_guard, "dismiss_popups", lambda *a, **k: asyncio.sleep(0))
    monkeypatch.setattr(gc.page_guard, "prefer_classic_composer", lambda *a, **k: asyncio.sleep(0))

    class FakeTrigger:
        @property
        def first(self):
            return self

        async def wait_for(self, **kw):
            return None

        async def count(self):
            return 0

    class FakePage:
        url = "https://flow.google.com/project/proj-123"

        async def goto(self, target, **kw):
            navigations.append(target)

        def locator(self, _sel):
            return FakeTrigger()

    comp = MigratedComposer()
    page = FakePage()

    # Fresh warm tab (10s idle): no reload
    asyncio.run(comp.ensure_editor(page, "proj-123", timeout_s=5.0))
    assert navigations == []

    # Stale 24-hour-idle tab: proactively reloaded before typing prompt
    fake_age["idleMs"] = 24 * 3600 * 1000
    asyncio.run(comp.ensure_editor(page, "proj-123", timeout_s=5.0))
    assert navigations == ["https://flow.google.com/project/proj-123"]


def test_multi_account_authuser_url_routing_isolates_u1_from_default():
    import flow_adapter.gflow_compat as gc
    from flow_adapter.config import Account, flow_clip_url, flow_project_url
    from gflow_cli.api.transports import migrated_composer, migrated_recover

    gc.install()
    acc_default = Account(1, "tok1", "Default", project_id="proj-a", authuser=None)
    acc_u1 = Account(23, "tok23", "[WIN2] Flow #23", project_id="441651b5-ea7b-41a2-81dc-c114efbd936d", authuser=1)

    assert acc_default.project_url() == "https://flow.google.com/project/proj-a"
    assert acc_u1.project_url() == "https://flow.google.com/u/1/project/441651b5-ea7b-41a2-81dc-c114efbd936d"
    assert acc_u1.home_url() == "https://flow.google.com/u/1/"
    assert flow_project_url("p1", 1) == "https://flow.google.com/u/1/project/p1"
    assert flow_clip_url("p1", "m1", 1) == "https://flow.google.com/u/1/project/p1/edit/m1"

    # Outside scope: standard default /project/... URL
    assert migrated_composer.MIGRATED_PROJECT_URL.format(project_id="p1") == "https://flow.google.com/project/p1"
    assert migrated_recover.MIGRATED_CLIP_URL.format(project_id="p1", media_id="m1") == (
        "https://flow.google.com/project/p1/edit/m1"
    )

    # Inside JobRunScope(authuser=1): task-scoped /u/1/project/... injection
    scope = gc.JobRunScope(job_id="j1", profile_id=23, project_id="p1", authuser=1)
    with gc.job_run_scope(scope):
        assert migrated_composer.MIGRATED_PROJECT_URL.format(project_id="p1") == (
            "https://flow.google.com/u/1/project/p1"
        )
        assert migrated_recover.MIGRATED_CLIP_URL.format(project_id="p1", media_id="m1") == (
            "https://flow.google.com/u/1/project/p1/edit/m1"
        )

    # Restored cleanly after exiting scope
    assert migrated_composer.MIGRATED_PROJECT_URL.format(project_id="p1") == "https://flow.google.com/project/p1"
