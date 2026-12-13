from __future__ import annotations

import asyncio
from pathlib import Path
from types import SimpleNamespace

import pytest

import gflow_cli.api.transports.batchexecute as batchexecute
import gflow_cli.api.transports.migrated_composer as migrated_composer
from gflow_cli.api.transports.migrated_composer import MigratedComposer
from gflow_cli.api.video import Aspect, GenerateVideoRequest, Mode, VideoModel, VideoResult, VideoStatus
from gflow_cli.errors import ConfigurationError, TransportTimeoutError, UiSelectorDriftError, WireFormatError

from flow_adapter import gflow_compat, page_guard
from flow_adapter.app import create_app
from flow_adapter.config import Account, Config
from flow_adapter.gemini_video import DEFAULT_VIDEO_MODEL, normalize_video_model, normalize_video_request
from flow_adapter.jobs import Job, JobStore
from flow_adapter.worker import FlowWorker, classify_error


@pytest.fixture(autouse=True)
def isolate_app_jobs(tmp_path, monkeypatch):
    gflow_compat.install()
    monkeypatch.setattr(
        "flow_adapter.app.JobStore", lambda _root: JobStore(tmp_path / "app-data")
    )


def test_default_model_switches_to_omni_1_2_while_preserving_explicit_omni_flash():
    assert DEFAULT_VIDEO_MODEL == "omni-1.2-flash"
    assert normalize_video_model(None) == "omni-1.2-flash"
    assert normalize_video_model("") == "omni-1.2-flash"
    assert normalize_video_request({"prompt": "sunrise over sea"})["model"] == "omni-1.2-flash"

    for alias in ("omni-flash", "flow-omni", "omni", "flash", "omni-1.1-flash"):
        assert normalize_video_model(alias) == "omni-flash"

    cfg = Config(
        host="127.0.0.1",
        port=18110,
        ixbrowser_api="http://127.0.0.1:53200",
        accounts=(Account(13, "tok-13", "p13", project_id="proj-13"),),
        poll_timeout_seconds=10,
        submission_timeout_seconds=1,
        profile_cooldown_seconds=0.0,
        profile_cooldown_max_seconds=0.0,
    )
    resp = create_app(cfg).test_client().get("/health")
    assert resp.status_code == 200
    body = resp.get_json()
    assert body["model"] == "omni-1.2-flash"
    assert set(body["models"]) == {"omni-flash", "omni-1.2-flash"}


def test_apply_video_settings_falls_back_when_omni_flash_is_retired(monkeypatch):
    seen_models: list[VideoModel] = []

    async def fake_select_model(self, page, pane, model):
        seen_models.append(model)
        if model is VideoModel.OMNI_FLASH:
            raise ConfigurationError(
                detail=(
                    "model 'omni_flash' is not offered on this account's migrated Flow "
                    "host; offered: Veo 3.1 - Lite, Veo 3.1 - Fast"
                )
            )

    # Rebind original_apply_video_settings inside a fresh install check via closure monkeypatch:
    composer = MigratedComposer()
    req = GenerateVideoRequest(
        prompt="a quiet forest stream",
        mode=Mode.T2V,
        aspect=Aspect.LANDSCAPE,
        model=VideoModel.OMNI_FLASH,
        duration=8,
        count=1,
    )
    scope = gflow_compat.JobRunScope(
        job_id="flow-retire-1",
        profile_id=13,
        project_id="proj-13",
        request=req,
    )

    # Patch _select_model / _open_pane / _close_pane / _select / _select_omni12_duration so the
    # real MigratedComposer.apply_video_settings executes end-to-end under gflow_compat wrapper!
    pane = SimpleNamespace()
    monkeypatch.setattr(MigratedComposer, "_open_pane", lambda self, page: asyncio.sleep(0, result=pane))
    monkeypatch.setattr(MigratedComposer, "_close_pane", lambda self, page, strict=True: asyncio.sleep(0))
    monkeypatch.setattr(MigratedComposer, "_select", lambda self, page, pane, **kw: asyncio.sleep(0))
    slider_durations: list[int] = []

    async def fake_omni12_duration(self, page, pane, seconds):
        slider_durations.append(seconds)

    monkeypatch.setattr(MigratedComposer, "_select_omni12_duration", fake_omni12_duration)
    monkeypatch.setattr(MigratedComposer, "_select_model", fake_select_model)

    with gflow_compat.job_run_scope(scope):
        asyncio.run(composer.apply_video_settings(SimpleNamespace(), req))

    assert seen_models == [VideoModel.OMNI_FLASH, VideoModel.OMNI_1_2_FLASH]
    assert slider_durations == [8]
    assert scope.request.model is VideoModel.OMNI_1_2_FLASH


def test_flow_2026_11_20_agent_selectors_and_delayed_switch_normalization(monkeypatch):
    assert ":not(flow-creative-agent-prompt-box button)" in page_guard.AGENT_PANEL_CLOSE
    assert "right_panel_close" in page_guard.AGENT_PANEL_CLOSE
    assert "flow-agent-mode-switch button.switch[aria-pressed='true']" in page_guard.AGENT_CHIP_PRESSED
    assert migrated_composer.AGENT_MODE_CHIP == page_guard.AGENT_CHIP_PRESSED
    assert migrated_composer.AGENT_MODE_CHIP_ANY == page_guard.AGENT_CHIP_ANY

    monkeypatch.setattr(page_guard, "_pause", lambda _lo, _hi: asyncio.sleep(0))

    state = {"panel_open": True, "chip_ready": False, "classic_visible": False}

    class FakeLocator:
        def __init__(self, kind: str):
            self.kind = kind

        @property
        def first(self):
            return self

        async def count(self):
            return 1

        async def is_visible(self):
            if self.kind == "trigger":
                return state["classic_visible"]
            if self.kind == "panel":
                return state["panel_open"]
            if self.kind == "panel_close":
                return state["panel_open"]
            if self.kind == "chip":
                return state["chip_ready"] and not state["classic_visible"]
            return False

        async def click(self, timeout=4000):
            if self.kind == "panel_close":
                state["panel_open"] = False
            elif self.kind == "chip":
                state["classic_visible"] = True

        async def wait_for(self, state_name="visible", **kwargs):
            target_state = kwargs.get("state", state_name)
            if self.kind == "panel" and target_state == "hidden":
                assert not state["panel_open"]
                return
            if self.kind == "chip" and target_state == "visible":
                # Simulate Angular mounting flow-agent-mode-switch right after panel hide
                state["chip_ready"] = True
                return
            if self.kind == "trigger" and target_state == "visible":
                assert state["classic_visible"]
                return

    class FakePage:
        def locator(self, selector: str):
            if selector == page_guard.CLASSIC_TRIGGER:
                return FakeLocator("trigger")
            if selector == page_guard.AGENT_PANEL:
                return FakeLocator("panel")
            if selector == page_guard.AGENT_PANEL_CLOSE:
                return FakeLocator("panel_close")
            if selector == page_guard.AGENT_CHIP_PRESSED:
                return FakeLocator("chip")
            raise AssertionError(f"unexpected selector {selector}")

    action = asyncio.run(page_guard.prefer_classic_composer(FakePage()))
    assert action == "agent_panel_closed+agent_mode_off"
    assert state["classic_visible"] is True


def test_localized_count_radio_matches_across_locales_without_false_positives():
    for label, expected in (
        ("x1", 1),
        ("1", 1),
        ("1x", 1),
        ("1-mal", 1),
        ("1 vez", 1),
        ("1 fois", 1),
        ("1 lần", 1),
        ("1 次", 1),
        ("1回", 1),
        ("1개", 1),
        ("x2", 2),
        ("2 veces", 2),
        ("4x", 4),
    ):
        assert gflow_compat._count_number(label) == expected, f"failed on {label!r}"

    for non_count in (
        "4s",
        "6s",
        "8s",
        "10s",
        "4 Sek.",
        "4 Sek",
        "4 giây",
        "4 seg",
        "4 秒",
        "4K",
        "2K",
        "360p",
        "720p",
        "1080p",
        "16:9",
        "9:16",
        "4:3",
        "Omni 1.2",
        "Veo 3.1",
    ):
        assert gflow_compat._count_number(non_count) is None, f"false positive on {non_count!r}"

    clicked_indices: list[int] = []
    labels = ["16:9", "9:16", "4s", "8s", "720p", "1-mal", "2-mal"]
    checked = {i: ("true" if i == 0 else "false") for i in range(len(labels))}

    class RadioItem:
        def __init__(self, idx: int):
            self.idx = idx

        async def get_attribute(self, attr: str):
            assert attr == "aria-checked"
            return checked[self.idx]

        async def click(self, timeout=4000):
            clicked_indices.append(self.idx)
            checked[self.idx] = "true"

    class RadioCollection:
        async def all_text_contents(self):
            return list(labels)

        def nth(self, idx: int):
            return RadioItem(idx)

    class FakePane:
        def locator(self, sel: str):
            assert sel == "[role='radio']"
            return RadioCollection()

    async def fail_if_called(*args, **kwargs):
        raise AssertionError("original _select should not be reached when localized count matched")

    asyncio.run(
        gflow_compat._select_with_localized_duration(
            fail_if_called,
            SimpleNamespace(),
            SimpleNamespace(),
            FakePane(),
            axis="count",
            text="x1",
        )
    )
    assert clicked_indices == [5]


def test_status_4_failure_code_and_text_extracted_into_video_result(monkeypatch):
    wf_id = "11111111-1111-4111-8111-111111111111"
    proj_id = "22222222-2222-4222-8222-222222222222"
    med_id = "33333333-3333-4333-8333-333333333333"

    details = [None] * 14
    details[8] = [4, [13, "Generation job finished with state: FAILED"]]
    payload = [[wf_id, proj_id, med_id, None, None, details]]

    rec = migrated_composer.generation_record("jwpduf", payload, workflow_id=wf_id)
    assert rec.status == 4
    assert not rec.is_done

    async def fake_submit_and_observe(self, page, **kwargs):
        return rec

    monkeypatch.setattr(MigratedComposer, "ensure_editor", lambda self, page, pid, **kw: asyncio.sleep(0, result="classic"))
    monkeypatch.setattr(MigratedComposer, "apply_video_settings", lambda self, page, req: asyncio.sleep(0))
    monkeypatch.setattr(MigratedComposer, "clear_composer", lambda self, page: asyncio.sleep(0))
    monkeypatch.setattr(MigratedComposer, "send_prompt", lambda self, page, prompt, **kw: asyncio.sleep(0))
    monkeypatch.setattr(MigratedComposer, "submit_and_observe", fake_submit_and_observe)

    req = GenerateVideoRequest(
        prompt="stormy ocean cliff",
        mode=Mode.T2V,
        aspect=Aspect.LANDSCAPE,
        model=VideoModel.OMNI_1_2_FLASH,
        duration=8,
        count=1,
    )
    result = asyncio.run(
        migrated_composer.run_video(
            SimpleNamespace(),
            req,
            project_id=proj_id,
            save=lambda _mid, _b: asyncio.sleep(0, result=Path("unused.mp4")),
            poll_timeout_s=10.0,
            download=False,
            on_started=None,
        )
    )
    assert not result.status.succeeded
    assert (
        result.status.error_message
        == "Flow failed the generation (code 13): Generation job finished with state: FAILED"
    )


def test_ui_selector_drift_classified_and_reassigned_only_when_pre_submit(tmp_path, monkeypatch):
    drift_exc = UiSelectorDriftError(detail="migrated host: settings pane rendered 0 option groups")
    abort_exc = WireFormatError(
        detail="migrated host: missing reference id in MZZa6b",
        route="batchexecute:MZZa6b",
        remediation_hint=migrated_composer.ABORTED_BEFORE_SEND,
    )
    ambiguous_exc = TransportTimeoutError(
        detail="no YhhmEf/eb1hJf/MZZa6b/nprQif reply within 120s"
    )
    assert classify_error(drift_exc) == "ui_drift"
    assert classify_error(abort_exc) == "ui_drift"
    assert classify_error(ambiguous_exc) != "ui_drift"

    accounts = (
        Account(13, "tok-13", "p13", project_id="proj-13"),
        Account(14, "tok-14", "p14", project_id="proj-14"),
    )
    cfg = Config(
        host="127.0.0.1",
        port=18110,
        ixbrowser_api="http://127.0.0.1:53200",
        accounts=accounts,
        poll_timeout_seconds=10,
        submission_timeout_seconds=1,
        profile_cooldown_seconds=0.0,
        profile_cooldown_max_seconds=0.0,
    )
    store = JobStore(tmp_path / "worker-data")
    worker = FlowWorker(cfg, store)

    monkeypatch.setattr(
        worker.ix,
        "open",
        lambda pid: SimpleNamespace(profile_id=pid, debugging_address=f"127.0.0.1:{54000 + pid}"),
    )

    class FailingPlaywright:
        async def start(self):
            raise UiSelectorDriftError(detail="migrated host: settings trigger not visible")

    monkeypatch.setattr(worker, "_playwright", lambda _acc: FailingPlaywright())
    reassigned: list[tuple[str, int]] = []
    monkeypatch.setattr(
        worker, "start", lambda job_obj, target_acc: reassigned.append((job_obj.id, target_acc.profile_id))
    )

    job = Job(
        id="flow-drift-pre-submit",
        profile_id=13,
        request={"prompt": "mountains at dusk", "model": "omni-1.2-flash"},
    )
    store.save(job)
    asyncio.run(worker._run(job, accounts[0]))

    assert reassigned == [("flow-drift-pre-submit", 14)]
    assert worker._cooldown.remaining(13) > 0

    # Post-submit guard: if flow_media_id is already set, NEVER reassign!
    worker._cooldown._deadlines.clear()
    worker._cooldown._finished.clear()
    reassigned.clear()
    billed_job = Job(
        id="flow-drift-post-submit",
        profile_id=13,
        request={"prompt": "mountains at dusk", "model": "omni-1.2-flash"},
        flow_media_id="already-submitted-media-id",
    )
    store.save(billed_job)
    asyncio.run(worker._run(billed_job, accounts[0]))
    assert reassigned == []
    assert billed_job.status == "failed"
