"""Comprehensive unit & integration tests for gflow-cli A1-A4 & B1-B2 optimizations."""
from __future__ import annotations

import asyncio
import base64
import io
import json
from pathlib import Path

from PIL import Image
import pytest

from flow_adapter.app import create_app
from flow_adapter.config import Account, Config
from flow_adapter.download_recovery import probe_or_recover_submitted_clip
from flow_adapter.gemini_image import (
    normalize_chat_image_request,
    normalize_gemini_image_request,
    normalize_openai_image_request,
)
from flow_adapter.jobs import JobStore
from flow_adapter.page_guard import type_and_verify_composer_prompt
from flow_adapter.policy_errors import (
    FlowContentPolicyError,
    FlowModelQuotaReachedError,
    image_quota_pool,
)
from flow_adapter.test_console import ConsoleSettings, create_console_app
from flow_adapter.worker import FlowWorker, classify_error
from flow_cli.migrated_image import (
    ImageRequest,
    MigratedImageComposer,
    _ImageWireObserver,
    _image_dedup_key,
)
from flow_hub.app import HubImageProfileQuotaError, create_hub_app
from flow_hub.config import HubConfig, NodeTarget, RegisteredAccount


def _make_png(w: int = 32, h: int = 32) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (w, h), (40, 140, 220)).save(buf, format="PNG")
    data = buf.getvalue()
    if len(data) < 1200:
        # Pad trailing comment chunk bytes not needed for PIL check, or make a slightly bigger gradient
        img = Image.new("RGB", (96, 96))
        for x in range(96):
            for y in range(96):
                img.putpixel((x, y), ((x * 37 + y * 13) % 256, (y * 29) % 256, (x ^ y) % 256))
        buf = io.BytesIO()
        img.save(buf, format="PNG")
        data = buf.getvalue()
    return data


PNG_BYTES = _make_png()
PNG_B64 = base64.b64encode(PNG_BYTES).decode("ascii")
DATA_URL = f"data:image/png;base64,{PNG_B64}"


def test_b1_image_size_and_thinking_level_across_all_protocols():
    # 1. Gemini native
    gem = normalize_gemini_image_request(
        {
            "contents": [{"parts": [{"text": "Architectural sketch"}]}],
            "generationConfig": {
                "imageConfig": {"aspectRatio": "16:9", "imageSize": "1k"},
                "thinkingConfig": {"thinkingLevel": "HIGH"},
            },
        },
        model_override="models/gemini-nano-banana-3",
    )
    assert gem["model"] == "gemini-nano-banana-3"
    assert gem["image_size"] == "1K"
    assert gem["thinking_level"] == "high"

    # 2. OpenAI Images
    oai = normalize_openai_image_request(
        {
            "model": "nano-banana-3",
            "prompt": "Poster typography",
            "image_size": "2K",
            "thinking_level": "minimal",
        }
    )
    assert oai["model"] == "gemini-nano-banana-3"
    assert oai["image_size"] == "2K"
    assert oai["thinking_level"] == "low"

    # Standard OpenAI `quality="standard"` on 2.1 must NOT fail
    oai_std = normalize_openai_image_request(
        {
            "model": "gemini-nano-banana-2.1",
            "prompt": "Cat",
            "quality": "standard",
        }
    )
    assert oai_std["image_size"] is None

    # 3. OpenAI Chat Completions
    chat = normalize_chat_image_request(
        {
            "model": "gemini-nano-banana-3",
            "messages": [{"role": "user", "content": "Logo concept"}],
            "google": {
                "image_config": {"aspect_ratio": "1:1", "image_size": "1K"},
                "thinking_config": {"thinking_level": "medium"},
            },
        }
    )
    assert chat["image_size"] == "1K"
    assert chat["thinking_level"] == "medium"

    # Reject image_size / thinking_level on non-Nano Banana 3 models
    with pytest.raises(ValueError, match="image_size.*only supported by gemini-nano-banana-3"):
        normalize_openai_image_request(
            {"model": "gemini-nano-banana-2.1", "prompt": "x", "image_size": "2K"}
        )
    with pytest.raises(ValueError, match="thinking_level.*only supported by gemini-nano-banana-3"):
        normalize_openai_image_request(
            {"model": "gemini-3.1-flash-lite-image", "prompt": "x", "thinking_level": "high"}
        )


def test_b1_ui_thinking_level_and_size_selectors():
    clicked_radios: list[str] = []

    class _FakeRadio:
        def __init__(self, label: str, checked: bool = False) -> None:
            self.label = label
            self.checked = checked

        @property
        def first(self):
            return self

        async def count(self) -> int:
            return 1

        async def get_attribute(self, name: str):
            if name == "aria-checked":
                return "true" if self.checked else "false"
            return None

        async def click(self, **_kw) -> None:
            self.checked = True
            clicked_radios.append(self.label)

    class _FakeRadioList:
        def __init__(self, items: list[_FakeRadio]) -> None:
            self._items = items

        async def count(self) -> int:
            return len(self._items)

        def nth(self, idx: int) -> _FakeRadio:
            return self._items[idx]

        async def all_text_contents(self) -> list[str]:
            return [r.label for r in self._items]

        def filter(self, *, has_text=None, **_kw):
            hits = [r for r in self._items if has_text is None or has_text.search(r.label)]
            return _FakeRadioList(hits)

        @property
        def first(self):
            return self._items[0]

    class _FakeIconList:
        def __init__(self, n: int) -> None:
            self._n = n

        async def count(self) -> int:
            return self._n

    class _FakeGroup:
        def __init__(self, radios: list[_FakeRadio], icons: int = 0) -> None:
            self._radios = _FakeRadioList(radios)
            self._icons = icons

        def locator(self, sel: str):
            if "mat-icon" in sel:
                return _FakeIconList(self._icons)
            return self._radios

    groups = [
        _FakeGroup([_FakeRadio("image Image", True), _FakeRadio("videocam Video", False)], icons=2),
        _FakeGroup([_FakeRadio("1k", False), _FakeRadio("2k", True)], icons=0),
        # Locale-invariant test: simulate localized Chinese labels ("低", "中", "高")!
        _FakeGroup([_FakeRadio("低", False), _FakeRadio("中", True), _FakeRadio("高", False)], icons=0),
        _FakeGroup([_FakeRadio("x1", True), _FakeRadio("x2", False), _FakeRadio("x3", False), _FakeRadio("x4", False)], icons=0),
    ]
    all_radios = [r for g in groups for r in g._radios._items]

    class _FakeGroupsLoc:
        async def count(self) -> int:
            return len(groups)

        def nth(self, idx: int) -> _FakeGroup:
            return groups[idx]

    class _FakePane:
        def locator(self, sel: str):
            if sel == "[role='radiogroup']":
                return _FakeGroupsLoc()
            return _FakeRadioList(all_radios)

    class _FakePage:
        async def wait_for_timeout(self, _ms: int) -> None:
            return None

    composer = MigratedImageComposer()
    pane = _FakePane()
    page = _FakePage()
    asyncio.run(composer._select_image_size(page, pane, "1K"))
    asyncio.run(composer._select_thinking_level(page, pane, "high"))
    assert clicked_radios == ["1k", "高"]


def test_b2_per_model_reference_image_caps_and_console_meta():
    # Lite caps at 3
    ok_lite = normalize_openai_image_request(
        {"model": "gemini-3.1-flash-lite-image", "prompt": "edit", "images": [DATA_URL] * 3}
    )
    assert len(ok_lite["reference_images"]) == 3
    with pytest.raises(ValueError, match="supports at most 3 reference image"):
        normalize_openai_image_request(
            {"model": "gemini-3.1-flash-lite-image", "prompt": "edit", "images": [DATA_URL] * 4}
        )

    # 2.1 caps at 10
    with pytest.raises(ValueError, match="supports at most 10 reference image"):
        normalize_openai_image_request(
            {"model": "gemini-nano-banana-2.1", "prompt": "edit", "images": [DATA_URL] * 11}
        )

    # Nano Banana 3 allows 14 and rejects 15
    ok_nb3 = normalize_openai_image_request(
        {"model": "gemini-nano-banana-3", "prompt": "edit", "images": [DATA_URL] * 14}
    )
    assert len(ok_nb3["reference_images"]) == 14
    with pytest.raises(ValueError, match="supports at most 14 reference image"):
        normalize_openai_image_request(
            {"model": "gemini-nano-banana-3", "prompt": "edit", "images": [DATA_URL] * 15}
        )

    console = create_console_app(ConsoleSettings()).test_client()
    meta = console.get("/api/console/meta").get_json()
    by_id = {m["id"]: m for m in meta["image_models"]}
    assert by_id["gemini-nano-banana-3"]["max_references"] == 14
    assert by_id["gemini-nano-banana-3"]["image_sizes"] == ["1K", "2K"]
    assert by_id["gemini-nano-banana-3"]["thinking_levels"] == ["low", "medium", "high"]
    assert by_id["gemini-3.1-flash-lite-image"]["max_references"] == 3
    assert by_id["gemini-3.1-flash-lite-image"]["image_sizes"] == []


def test_a2_late_popup_focus_steal_prompt_recovery_preserves_reference_chips():
    state = {
        "text": " ",
        "chips": 2,
        "popup_open": True,
        "dismiss_calls": 0,
    }

    class _FakeChips:
        async def count(self) -> int:
            return state["chips"]

    class _FakeKeyboard:
        async def press(self, key: str) -> None:
            if key == "Backspace":
                # Clears selected trailing non-chip text while keeping chips intact
                state["text"] = ""

        async def insert_text(self, txt: str) -> None:
            if state["popup_open"]:
                # Simulate late popup stealing focus after first 4 chars!
                state["text"] += txt[:4]
            else:
                state["text"] += txt

    class _FakeComposer:
        async def click(self, **_kw) -> None:
            return None

        async def evaluate(self, script: str):
            if "setStartAfter" in script:
                return {"ok": True, "hasChips": True, "collapsed": False}
            return None

    class _FakePage:
        keyboard = _FakeKeyboard()

        def locator(self, _sel: str):
            return _FakeChips()

    async def _fake_humanize(page, txt: str) -> None:
        await page.keyboard.insert_text(txt)

    async def _fake_read(_comp) -> str:
        return state["text"]

    # Patch dismiss_popups during test to close the simulated late popup
    import flow_adapter.page_guard as pg

    orig_dismiss = pg.dismiss_popups

    async def _mock_dismiss(_page, *, at: str, max_rounds: int = 4) -> int:
        state["popup_open"] = False
        state["dismiss_calls"] += 1
        return 1

    pg.dismiss_popups = _mock_dismiss
    try:
        target_prompt = "A cinematic portrait of the character holding a lantern in snow"
        asyncio.run(
            type_and_verify_composer_prompt(
                _FakePage(),
                _FakeComposer(),
                target_prompt,
                preserve_chips=True,
                humanize_insert=_fake_humanize,
                read_plain_fn=_fake_read,
            )
        )
        assert state["dismiss_calls"] == 1
        assert state["chips"] == 2
        assert state["text"].strip() == target_prompt
    finally:
        pg.dismiss_popups = orig_dismiss


def test_a1_a3_wire_observer_parses_z9catf_ifxmud_and_daily_model_quota():
    wf_id = "11111111-2222-4333-8444-555555555555"
    proj_id = "aaaaaaaa-bbbb-4ccc-8ddd-eeeeeeeeeeee"
    old_media_id = "99999999-8888-4777-8666-555555555555"
    new_media_id = "22222222-3333-4444-8555-666666666666"

    req = ImageRequest(
        prompt="Snowy mountains",
        model="nano3",
        aspect="16:9",
        count=1,
        project_id=proj_id,
        image_size="2K",
    )
    obs = _ImageWireObserver(
        request=req,
        before_uuids={old_media_id},
        before_tokens={"OLD_TOKEN_XYZ"},
    )

    # 1. Z9cAtf async submit frame announces workflow & media IDs
    z9_inner = json.dumps([wf_id, proj_id, new_media_id])
    z9_body = ")]}'\n\n" + json.dumps([["wrb.fr", "Z9cAtf", z9_inner, None, None, None, "generic"]])
    obs.process_rpc_body(["Z9cAtf"], z9_body)
    assert obs.submit_reply_read is True
    assert new_media_id in obs.submit_ids

    # 2. iFxMud status poll carries both an old tile and the new finished tile
    ifx_inner = json.dumps(
        [
            [wf_id, proj_id, old_media_id, "https://lh3.googleusercontent.com/asb/OLD_TOKEN_XYZ", [1024, 1024]],
            [wf_id, proj_id, new_media_id, "https://lh3.googleusercontent.com/asb/NEW_TOKEN_ABC123", [2720, 1530]],
        ]
    )
    ifx_body = ")]}'\n\n" + json.dumps([["wrb.fr", "iFxMud", ifx_inner, None, None, None, "generic"]])
    obs.process_rpc_body(["iFxMud"], ifx_body)
    assert obs.wire_urls == ["https://lh3.googleusercontent.com/asb/NEW_TOKEN_ABC123=s0"]

    # Verify cross-host `/asb/` token deduplication (`lh3` vs `flow.google.com`)
    assert _image_dedup_key("https://lh3.googleusercontent.com/asb/NEW_TOKEN_ABC123=s0") == _image_dedup_key(
        "https://flow.google.com/asb/NEW_TOKEN_ABC123=s1600-rw"
    )

    # 3. Per-model daily quota refusal frame (`PUBLIC_ERROR_PER_MODEL_DAILY_QUOTA_REACHED_UPGRADEABLE`)
    quota_err_frame = [
        "wrb.fr",
        "Z9cAtf",
        None,
        None,
        None,
        [
            8,
            None,
            [
                [
                    "type.googleapis.com/google.rpc.ErrorInfo",
                    ["PUBLIC_ERROR_PER_MODEL_DAILY_QUOTA_REACHED_UPGRADEABLE"],
                ]
            ],
        ],
        "generic",
    ]
    quota_body = ")]}'\n\n" + json.dumps([quota_err_frame])
    obs2 = _ImageWireObserver(request=req, before_uuids=set(), before_tokens=set())
    obs2.process_rpc_body(["Z9cAtf"], quota_body)
    assert isinstance(obs2.fatal_error, FlowModelQuotaReachedError)
    assert obs2.fatal_error.pool == "nano3_2k"
    assert classify_error(obs2.fatal_error) == "model_quota_reached"

    # Separate 1K vs 2K pools for Nano Banana 3, shared pool for 2.1 & Lite
    assert image_quota_pool("gemini-nano-banana-3", "1K") == "nano3_1k"
    assert image_quota_pool("gemini-nano-banana-3", "2K") == "nano3_2k"
    assert image_quota_pool("gemini-nano-banana-2.1") == image_quota_pool("gemini-3.1-flash-lite-image")


def test_a1_local_and_cloud_hub_multi_profile_failover_on_daily_model_quota(tmp_path, monkeypatch):
    # 1. Local multi-account failover without touching Veo credits
    cfg = Config(
        host="127.0.0.1",
        port=18110,
        ixbrowser_api="http://127.0.0.1:53200",
        accounts=(
            Account(14, "tok-14", "[WIN] Flow 14", project_id="123e4567-e89b-42d3-a456-426614174014"),
            Account(15, "tok-15", "[WIN] Flow 15", project_id="123e4567-e89b-42d3-a456-426614174015"),
        ),
        universal_keys=("sk-univ",),
        poll_timeout_seconds=10,
        submission_timeout_seconds=2,
        node_id="win",
        cluster_secret="sec-cluster",
        image_generation_enabled=True,
    )
    store = JobStore(tmp_path / "local_data")
    monkeypatch.setattr("flow_adapter.app.JobStore", lambda _r: store)

    tried_local_profiles: list[int] = []

    def _fake_gen(self: FlowWorker, account: Account, norm_req: dict, **_kw):
        tried_local_profiles.append(account.profile_id)
        if account.profile_id == 14:
            self.record_model_pool_exhausted(14, image_quota_pool(norm_req["model"], norm_req.get("image_size")))
            raise FlowModelQuotaReachedError(
                "Daily limit reached on profile 14",
                model=norm_req["model"],
                image_size=norm_req.get("image_size"),
            )
        out = store.root / "images"
        out.mkdir(parents=True, exist_ok=True)
        img_id = f"win-img-ok-1.png"
        (out / img_id).write_bytes(PNG_BYTES)
        return [
            {
                "image_id": img_id,
                "path": str(out / img_id),
                "mime_type": "image/png",
                "width": 96,
                "height": 96,
                "b64_json": PNG_B64,
            }
        ]

    monkeypatch.setattr(FlowWorker, "generate_images_sync", _fake_gen)
    local_client = create_app(cfg).test_client()

    r = local_client.post(
        "/v1/images/generations",
        json={"model": "gemini-nano-banana-3", "prompt": "Mountain", "image_size": "2K"},
        headers={"Authorization": "Bearer sk-univ"},
    )
    assert r.status_code == 200
    assert tried_local_profiles == [14, 15]

    # Internal endpoint for profile 14 on `nano3_2k` immediately returns 429 cooldown, while `nano3_1k` is still open!
    r_cooled = local_client.post(
        "/internal/images/generate",
        json={"profile_id": 14, "request": {"model": "gemini-nano-banana-3", "prompt": "x", "image_size": "2K"}},
        headers={"X-Cluster-Secret": "sec-cluster"},
    )
    assert r_cooled.status_code == 429
    assert r_cooled.get_json()["error"]["code"] == "model_daily_quota_reached"

    # 2. Cloud Hub fails over across SIBLING profiles on the SAME node (`win` #14 -> `win` #15)!
    hub_cfg = HubConfig(
        host="127.0.0.1",
        port=18100,
        public_base_url="https://154.64.246.202",
        cluster_secret="sec-cluster",
        db_path=tmp_path / "hub.sqlite3",
        cache_dir=tmp_path / "cache",
        nodes=(NodeTarget("win", "http://127.0.0.1:28112"),),
        accounts=(
            RegisteredAccount("win", 14, "tok-14", "[WIN] 14"),
            RegisteredAccount("win", 15, "tok-15", "[WIN] 15"),
        ),
        universal_keys=("sk-cloud",),
        image_generation_enabled=True,
    )

    class _FakeHubTransport:
        def __init__(self) -> None:
            self.image_calls: list[tuple[str, int | None]] = []

        def sync_node(self, node, switches):
            return {
                "node_id": node.node_id,
                "profiles": [
                    {
                        "profile_id": 14,
                        "project_id": "123e4567-e89b-42d3-a456-426614174014",
                        "schedulable": True,
                        "busy": False,
                        "dispatch_score_s": 0.0,
                        "quota": {"remaining": 1000, "total": 1050, "available": True},
                    },
                    {
                        "profile_id": 15,
                        "project_id": "123e4567-e89b-42d3-a456-426614174015",
                        "schedulable": True,
                        "busy": False,
                        "dispatch_score_s": 0.0,
                        "quota": {"remaining": 1000, "total": 1050, "available": True},
                    },
                ],
            }

        def generate_images(self, node, *, profile_id, normalized_request):
            self.image_calls.append((node.node_id, profile_id))
            if profile_id == 14:
                raise HubImageProfileQuotaError("Profile 14 daily quota reached for Nano Banana 3")
            return {
                "node_id": node.node_id,
                "profile_id": profile_id,
                "images": [
                    {
                        "image_id": "win-img-15-1.png",
                        "mime_type": "image/png",
                        "width": 96,
                        "height": 96,
                        "b64_json": PNG_B64,
                    }
                ],
            }

    tr = _FakeHubTransport()
    hub_app = create_hub_app(hub_cfg, transport=tr)
    hub_app.extensions["flow_hub_coordinator"].refresh_all_nodes()
    hub_client = hub_app.test_client()

    hr = hub_client.post(
        "/v1/images/generations",
        json={"model": "gemini-nano-banana-3", "prompt": "Test sibling failover"},
        headers={"Authorization": "Bearer tok-14"},
    )
    assert hr.status_code == 200
    assert tr.image_calls == [("win", 14), ("win", 15)]


def test_a4_post_submit_video_recovery_after_lost_status_stream(tmp_path, monkeypatch):
    # Minimal valid MP4 bytes containing ftyp + moov + mdat atoms
    def _atom(tag: bytes, payload: bytes) -> bytes:
        return (8 + len(payload)).to_bytes(4, "big") + tag + payload

    valid_mp4 = _atom(b"ftyp", b"mp42\x00\x00\x00\x00") + _atom(b"moov", b"\x00" * 16) + _atom(b"mdat", b"\x11" * 64)

    wf_id = "12345678-1234-4234-8234-1234567890ab"
    proj_id = "aaaaaaaa-bbbb-4ccc-8ddd-eeeeeeeeeeee"
    media_id = "bbbbbbbb-cccc-4ddd-8eee-ffffffffffff"

    # Build a valid `as29s` done record (`status = 3`) matching `batchexecute.generation_record`
    details = [None] * 14
    details[8] = [3]
    details[13] = len(valid_mp4)
    media_info = [[None] * 9]
    media_info[0][8] = "https://flow-content.google/video/signed-test.mp4"
    raw_rec = [wf_id, proj_id, media_id, None, None, details, None, media_info]
    as29s_body = ")]}'\n\n" + json.dumps([["wrb.fr", "as29s", json.dumps([raw_rec]), None, None, None, "generic"]])

    class _FakeResponse:
        url = "https://flow.google.com/_/LabsTailwindUi/data/batchexecute?rpcids=as29s"

        async def text(self) -> str:
            return as29s_body

    class _FakeTab:
        def __init__(self) -> None:
            self._handlers = []

        def on(self, event: str, fn) -> None:
            if event == "response":
                self._handlers.append(fn)

        def remove_listener(self, _ev: str, _fn) -> None:
            return None

        async def goto(self, _url: str, **_kw) -> None:
            for h in list(self._handlers):
                await h(_FakeResponse())

        async def wait_for_timeout(self, _ms: int) -> None:
            return None

        async def evaluate(self, _js: str):
            return ""

        async def close(self) -> None:
            return None

    class _FakeCtx:
        async def new_page(self):
            return _FakeTab()

    async def _fake_download(self, _page, record, out_dir):
        dst = Path(out_dir) / f"{record.media_id}.mp4"
        dst.write_bytes(valid_mp4)
        return dst

    from gflow_cli.api.transports.migrated_composer import MigratedComposer

    monkeypatch.setattr(MigratedComposer, "download", _fake_download)

    recovered = asyncio.run(
        probe_or_recover_submitted_clip(
            _FakeCtx(),
            proj_id,
            media_id,
            tmp_path,
            wait_s=10.0,
        )
    )
    assert recovered is not None
    assert recovered.is_file()
    assert recovered.read_bytes() == valid_mp4
