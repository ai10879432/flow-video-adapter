from __future__ import annotations

import threading
import json
import asyncio

import pytest

from flow_adapter.config import Account, Config
from flow_adapter.app import create_app
from flow_adapter.jobs import JobStore
from flow_adapter.worker import (
    PersistentFlowTransport,
    FlowWorker,
    _is_authentication_url,
    _unusual_activity_count,
    _attach_flow_rpc_diagnostics,
    is_ambiguous_submit_timeout,
    is_quota_error,
    is_unusual_activity_error,
)
from flow_adapter.gflow_compat import _jitter_ms
from flow_adapter.gflow_compat import _duration_number


@pytest.fixture(autouse=True)
def isolate_app_jobs(tmp_path, monkeypatch):
    monkeypatch.setattr("flow_adapter.app.JobStore", lambda _root: JobStore(tmp_path / "app-data"))


def test_health_and_auth(tmp_path, monkeypatch):
    cfg = Config(
        host="127.0.0.1",
        port=18110,
        ixbrowser_api="http://127.0.0.1:53200",
        accounts=(Account(368075, "test-token", "test"),),
        poll_timeout_seconds=10,
        submission_timeout_seconds=1,
    )
    app = create_app(cfg)
    client = app.test_client()
    assert client.get("/health").status_code == 200
    assert client.get("/v1/videos/nope").status_code == 401
    response = client.get("/v1/videos/nope", headers={"Authorization": "Bearer test-token"})
    assert response.status_code == 404


def test_generation_requires_prompt(monkeypatch):
    cfg = Config(
        host="127.0.0.1",
        port=18110,
        ixbrowser_api="http://127.0.0.1:53200",
        accounts=(Account(368075, "test-token", "test"),),
        poll_timeout_seconds=10,
        submission_timeout_seconds=1,
    )
    client = create_app(cfg).test_client()
    response = client.post(
        "/v1/videos/generations",
        json={"model": "omni"},
        headers={"Authorization": "Bearer test-token"},
    )
    assert response.status_code == 400


def test_generation_returns_polling_id_without_waiting_for_browser(monkeypatch):
    cfg = Config(
        host="127.0.0.1",
        port=18110,
        ixbrowser_api="http://127.0.0.1:53200",
        accounts=(Account(368075, "test-token", "test"),),
        poll_timeout_seconds=10,
        submission_timeout_seconds=60,
    )
    monkeypatch.setattr("flow_adapter.app.FlowWorker.start", lambda self, job, account: None)
    client = create_app(cfg).test_client()
    response = client.post(
        "/v1/videos/generations",
        json={"model": "flow-omni", "prompt": "hello"},
        headers={"Authorization": "Bearer test-token"},
    )
    payload = response.get_json()
    assert response.status_code == 202
    assert payload["request_id"].startswith("flow-")
    assert payload["status"] == "pending"


def test_bound_sub2api_account_keys_round_robin_new_video_jobs(monkeypatch):
    accounts = (
        Account(368075, "token-one", "one", project_id="project-one"),
        Account(368084, "token-two", "two", project_id="project-two"),
    )
    cfg = Config(
        host="127.0.0.1",
        port=18110,
        ixbrowser_api="http://127.0.0.1:53200",
        accounts=accounts,
        poll_timeout_seconds=10,
        submission_timeout_seconds=1,
        round_robin_bound_accounts=True,
    )
    assigned = []
    monkeypatch.setattr(FlowWorker, "is_universal_key", lambda self, token: False)
    monkeypatch.setattr(
        FlowWorker,
        "start",
        lambda self, job, account: assigned.append((job.profile_id, account.profile_id)),
    )
    client = create_app(cfg).test_client()

    for token in ("token-one", "token-two", "token-one"):
        response = client.post(
            "/v1/videos/generations",
            json={"model": "flow-omni", "prompt": "hello"},
            headers={"Authorization": f"Bearer {token}"},
        )
        assert response.status_code == 202

    assert assigned == [
        (368075, 368075),
        (368084, 368084),
        (368075, 368075),
    ]


def test_flow_rpc_diagnostics_never_reads_response_body(monkeypatch):
    class FakePage:
        def __init__(self):
            self.listeners = {}

        def on(self, event, callback):
            self.listeners[event] = callback

        def remove_listener(self, event, callback):
            assert self.listeners[event] is callback
            del self.listeners[event]

    class FakeRequest:
        url = "https://flow.google.com/data/batchexecute?rpcids=jwpduf"

    class FakeResponse:
        request = FakeRequest()
        url = request.url
        status = 200

        def text(self):
            raise AssertionError("diagnostics must not consume the response body")

    page = FakePage()
    diagnostics = _attach_flow_rpc_diagnostics(page, job_id="flow-test", profile_id=368084)
    page.listeners["request"](FakeResponse.request)
    page.listeners["response"](FakeResponse())
    diagnostics()
    assert page.listeners == {}


def test_status_can_be_polled_with_another_authenticated_adapter_account(monkeypatch):
    cfg = Config(
        host="127.0.0.1",
        port=18110,
        ixbrowser_api="http://127.0.0.1:53200",
        accounts=(
            Account(368075, "token-one", "one"),
            Account(368084, "token-two", "two"),
        ),
        poll_timeout_seconds=10,
        submission_timeout_seconds=60,
    )
    monkeypatch.setattr("flow_adapter.app.FlowWorker.start", lambda self, job, account: None)
    client = create_app(cfg).test_client()
    created = client.post(
        "/v1/videos/generations",
        json={"model": "flow-omni", "prompt": "hello"},
        headers={"Authorization": "Bearer token-one"},
    )
    job_id = created.get_json()["request_id"]

    polled = client.get(
        f"/v1/videos/{job_id}",
        headers={"Authorization": "Bearer token-two"},
    )
    assert polled.status_code == 200
    assert polled.get_json()["id"] == job_id


def test_unusual_activity_status_poll_returns_generic_terminal_failure(monkeypatch, tmp_path):
    cfg = Config(
        host="127.0.0.1",
        port=18110,
        ixbrowser_api="http://127.0.0.1:53200",
        accounts=(Account(368108, "test-token", "test"),),
        poll_timeout_seconds=10,
        submission_timeout_seconds=1,
    )
    store = JobStore(tmp_path / "app-data")
    job = store.create(368108, {"prompt": "hello"})
    job.status = "failed"
    job.progress = 100
    job.error = "WAF rejection (HTTP 403): Flow refused the submit: PUBLIC_ERROR_UNUSUAL_ACTIVITY (gRPC 7)"
    store.save(job)
    monkeypatch.setattr("flow_adapter.app.JobStore", lambda _root: store)

    response = create_app(cfg).test_client().get(
        f"/v1/videos/{job.id}",
        headers={"Authorization": "Bearer test-token"},
    )

    assert response.status_code == 200
    assert response.get_json()["status"] == "failed"
    assert response.get_json()["error"] == {"type": "server_error", "message": "Video generation failed"}
    assert "UNUSUAL_ACTIVITY" not in response.get_data(as_text=True)
    assert "PUBLIC_ERROR_UNUSUAL_ACTIVITY" in store.get(job.id).error


def test_job_store_persists_without_threading_state(tmp_path):
    store = JobStore(tmp_path)
    job = store.create(368075, {"prompt": "hello"})
    assert (tmp_path / "jobs" / f"{job.id}.json").is_file()
    assert JobStore(tmp_path).get(job.id) is not None


def test_worker_creates_and_persists_a_project_for_each_request(tmp_path, monkeypatch):
    from types import SimpleNamespace

    from gflow_cli.api.transports import migrated_composer

    class FakePage:
        url = "https://flow.google.com/project/aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa"

        async def add_init_script(self, script):
            self.init_script = script

        async def evaluate(self, script):
            self.capture_script = script

    async def create_project(page, title):
        assert isinstance(page, FakePage)
        assert title == ""
        return SimpleNamespace(project_id="123e4567-e89b-42d3-a456-426614174000")

    monkeypatch.setattr(migrated_composer, "create_project", create_project)
    store = JobStore(tmp_path)
    account = Account(368075, "token", "test", project_id="aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa")
    config = Config("127.0.0.1", 18110, "http://127.0.0.1:53200", (account,), 60, 60)
    worker = FlowWorker(config, store)
    job = store.create(account.profile_id, {"prompt": "test"})

    page = FakePage()
    project_id = asyncio.run(worker._create_request_project(page, job))

    assert project_id == "123e4567-e89b-42d3-a456-426614174000"
    assert store.get(job.id).flow_project_id == project_id
    assert page.init_script and page.capture_script


def test_worker_rejects_project_creation_without_an_id(tmp_path, monkeypatch):
    from types import SimpleNamespace

    from gflow_cli.api.transports import migrated_composer

    async def create_project(_page, _title):
        return SimpleNamespace(project_id="")

    monkeypatch.setattr(migrated_composer, "create_project", create_project)
    store = JobStore(tmp_path)
    account = Account(368075, "token", "test", project_id="aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa")
    config = Config("127.0.0.1", 18110, "http://127.0.0.1:53200", (account,), 60, 60)
    worker = FlowWorker(config, store)
    job = store.create(account.profile_id, {"prompt": "test"})

    class FakePage:
        url = "https://flow.google.com/"

        async def add_init_script(self, _script):
            pass

        async def evaluate(self, _script):
            pass

    with pytest.raises(RuntimeError, match="without returning its ID"):
        asyncio.run(worker._create_request_project(FakePage(), job))

    assert store.get(job.id).flow_project_id is None


def test_worker_recovers_project_id_from_url_if_create_reply_is_lost(tmp_path, monkeypatch):
    from gflow_cli.api.transports import migrated_composer

    project_id = "123e4567-e89b-42d3-a456-426614174000"

    class FakePage:
        url = f"https://flow.google.com/project/{project_id}"

        async def add_init_script(self, _script):
            pass

        async def evaluate(self, _script):
            pass

    async def create_project(_page, _title):
        raise RuntimeError("RPC response body unavailable")

    monkeypatch.setattr(migrated_composer, "create_project", create_project)
    store = JobStore(tmp_path)
    account = Account(368075, "token", "test", project_id="aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa")
    config = Config("127.0.0.1", 18110, "http://127.0.0.1:53200", (account,), 60, 60)
    worker = FlowWorker(config, store)
    job = store.create(account.profile_id, {"prompt": "test"})

    assert asyncio.run(worker._create_request_project(FakePage(), job)) == project_id
    assert store.get(job.id).flow_project_id == project_id


def test_job_store_does_not_persist_large_request_payload(tmp_path):
    store = JobStore(tmp_path)
    job = store.create(368075, {"prompt": "hello", "image": "x" * 500_000})

    path = tmp_path / "jobs" / f"{job.id}.json"
    raw = json.loads(path.read_text(encoding="utf-8"))
    assert raw["request"]["prompt"] == "hello"
    assert raw["request"]["image"] == {"omitted": True}
    assert path.stat().st_size < 10_000


def test_job_store_lazy_loads_legacy_large_record(tmp_path):
    jobs = tmp_path / "jobs"
    jobs.mkdir(parents=True)
    job_id = "flow-legacy"
    (jobs / f"{job_id}.json").write_text(
        json.dumps(
            {
                "id": job_id,
                "profile_id": 368107,
                "request": {"image": "x" * 300_000},
                "status": "running",
            }
        ),
        encoding="utf-8",
    )

    store = JobStore(tmp_path)
    assert job_id not in store._jobs
    loaded = store.get(job_id)
    assert loaded is not None
    assert loaded.status == "failed"
    assert (jobs / f"{job_id}.json").stat().st_size < 10_000


def test_job_store_serializes_concurrent_saves(tmp_path):
    store = JobStore(tmp_path)
    job = store.create(368075, {"prompt": "hello"})
    errors = []

    def save_repeatedly():
        try:
            for _ in range(20):
                store.save(job)
        except Exception as exc:
            errors.append(exc)

    threads = [threading.Thread(target=save_repeatedly) for _ in range(4)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    assert errors == []
    assert JobStore(tmp_path).get(job.id) is not None


def test_only_explicit_credit_errors_exhaust_quota():
    assert is_quota_error(RuntimeError("Not enough credits to generate"))
    assert is_quota_error(RuntimeError("quota exhausted"))
    assert not is_quota_error(RuntimeError("HTTP 429 rate limit hit"))


def test_unusual_activity_is_profile_level_only():
    assert is_unusual_activity_error(RuntimeError("Flow refused the submit: PUBLIC_ERROR_UNUSUAL_ACTIVITY (gRPC 7)"))
    assert is_unusual_activity_error(RuntimeError("We noticed some unusual activity"))
    assert not is_unusual_activity_error(RuntimeError("Flow generation timed out"))


def test_unusual_activity_count_detects_new_rejection_without_reusing_old_one():
    previous = "Older card: We noticed some unusual activity"
    current = previous + " New card: We noticed some unusual activity"

    assert _unusual_activity_count(previous) == 1
    assert _unusual_activity_count(current) > _unusual_activity_count(previous)


def test_ambiguous_submit_timeout_is_distinguished_from_other_timeouts():
    assert is_ambiguous_submit_timeout(
        RuntimeError("migrated host: no YhhmEf/eb1hJf/MZZa6b/nprQif reply within 120s")
    )
    assert not is_ambiguous_submit_timeout(RuntimeError("Flow generation timed out"))


def test_duration_number_accepts_localized_units():
    assert _duration_number("10s") == 10
    assert _duration_number("10 秒") == 10
    assert _duration_number("10 giây") == 10
    assert _duration_number("10 วินาที") == 10
    assert _duration_number("crop_16_916:9") is None
    assert _duration_number("x4") is None


def test_adapter_jitter_delegates_to_gflow_cli(monkeypatch):
    monkeypatch.setattr(
        "gflow_cli.api.transports.ui_automation._jitter_ms",
        lambda base_ms, variance=0.25: base_ms + round(base_ms * variance),
    )

    assert _jitter_ms(120) == 150


def test_flow_authentication_urls_are_detected():
    assert _is_authentication_url("https://accounts.google.com/v3/signin/confirmidentifier")
    assert not _is_authentication_url("https://flow.google.com/project/example")


def test_project_editor_allows_slow_hydration(monkeypatch):
    async def ensure_editor(page, project_url, *, timeout_s):
        await page.locator(".settings-trigger-button").first.wait_for(state="visible", timeout=int(timeout_s * 1000))
    monkeypatch.setattr(FlowWorker, "_ensure_flow_editor", staticmethod(ensure_editor))
    class Locator:
        @property
        def first(self):
            return self

        async def wait_for(self, *, state, timeout):
            assert state == "visible"
            assert timeout == 60_000

    class Page:
        url = "about:blank"
        navigations = 0

        async def goto(self, url, *, wait_until, timeout):
            self.url = url
            self.navigations += 1

        def locator(self, selector):
            assert selector == ".settings-trigger-button"
            return Locator()

    page = Page()
    assert asyncio.run(FlowWorker._open_project_editor(None, None, page, "https://flow.google.com/project/test")) is page
    assert page.navigations == 1


def test_project_editor_failure_reports_page_state():
    class Locator:
        def __init__(self, selector):
            self.selector = selector

        @property
        def first(self):
            return self

        async def wait_for(self, *, state, timeout):
            raise TimeoutError("editor not ready")

        async def count(self):
            return 1 if self.selector == "[contenteditable=true]" else 0

    class Page:
        url = "about:blank"
        navigations = 0

        async def goto(self, url, *, wait_until, timeout):
            self.url = url
            self.navigations += 1

        async def wait_for_timeout(self, timeout):
            pass

        def locator(self, selector):
            return Locator(selector)

    page = Page()
    with pytest.raises(RuntimeError, match="settings=0, composer=1, attempt=3"):
        asyncio.run(FlowWorker._open_project_editor(None, None, page, "https://flow.google.com/project/test"))
    assert page.navigations == 3


def test_persistent_flow_transport_does_not_park_shared_page():
    class Page:
        url = "https://flow.google.com/project/test"

        async def goto(self, url, **kwargs):
            self.url = url

    page = Page()
    asyncio.run(PersistentFlowTransport()._park_composer_page(page, event="test"))
    assert page.url == "https://flow.google.com/project/test"


def test_single_flow_page_cleanup_keeps_project_and_unrelated_tabs(monkeypatch):
    async def ensure_editor(page, project_url, *, timeout_s):
        await page.locator(".settings-trigger-button").first.wait_for(state="visible", timeout=int(timeout_s * 1000))
    monkeypatch.setattr(FlowWorker, "_ensure_flow_editor", staticmethod(ensure_editor))
    project_url = "https://flow.google.com/project/test"

    class Locator:
        @property
        def first(self):
            return self

        async def wait_for(self, *, state, timeout):
            assert state == "visible"
            assert timeout == 30_000

    class Page:
        def __init__(self, url):
            self.url = url
            self.closed = False

        def is_closed(self):
            return self.closed

        async def goto(self, url, **kwargs):
            self.url = url

        def locator(self, selector):
            assert selector == ".settings-trigger-button"
            return Locator()

        async def close(self):
            self.closed = True
            context.pages.remove(self)

    page = Page("about:blank")
    duplicate = Page("https://flow.google.com/project/old")
    blank = Page("about:blank")
    unrelated = Page("https://example.com")

    class Context:
        pages = [page, duplicate, blank, unrelated]

    context = Context()
    restored = asyncio.run(FlowWorker._keep_single_flow_page(None, context, page, project_url))
    assert restored is page
    assert [item.url for item in context.pages] == [project_url, "https://example.com"]


@pytest.mark.parametrize("endpoint", ["", "/content"])
def test_minors_policy_returns_403_with_exact_message(tmp_path, monkeypatch, endpoint):
    from flow_adapter.policy_errors import MINORS_POLICY_MESSAGE
    cfg = Config("localhost", 18110, "unused", (Account(1, "test-token", "test"),), 10, 1)
    store = JobStore(tmp_path / "app-data")
    job = store.create(1, {})
    job.status = "failed"
    job.error = "migrated host reported status 4; " + MINORS_POLICY_MESSAGE
    job.error_category = "minors_policy"
    store.save(job)
    monkeypatch.setattr("flow_adapter.app.JobStore", lambda _: store)
    response = create_app(cfg).test_client().get(
        f"/v1/videos/{job.id}{endpoint}", headers={"Authorization": "Bearer test-token"})
    assert response.status_code == 403
    assert response.get_json() == {"error": {"message": MINORS_POLICY_MESSAGE, "type": "content_policy_violation"}}


def test_status_four_alone_is_not_minors_policy():
    from flow_adapter.worker import classify_error
    from flow_adapter.policy_errors import MINORS_POLICY_MESSAGE
    assert classify_error(RuntimeError("migrated host reported status 4")) == "generation_error"
    assert classify_error(RuntimeError("HTTP 403: " + MINORS_POLICY_MESSAGE)) == "minors_policy"


@pytest.mark.parametrize("endpoint", ["", "/content"])
@pytest.mark.parametrize("reason,category", [
    ("This prompt might violate our policies about generating prominent people.", "prominent_people_policy"),
    ("此提示可能违反了我们关于生成知名人士相关内容的政策。", "prominent_people_policy"),
    ("此提示可能違反了我們關於生成知名人士相關內容的政策。", "prominent_people_policy"),
    ("This prompt might violate our policies about generating harmful content related to minors.", "minors_policy"),
    ("此提示可能违反了我们关于生成未成年人相关有害内容的政策。", "minors_policy"),
    ("此提示可能違反了我們關於生成未成年人相關有害內容的政策。", "minors_policy"),
])
def test_localized_and_historical_policy_errors_are_actionable(tmp_path, monkeypatch, endpoint, reason, category):
    from flow_adapter.policy_errors import content_policy_message
    from flow_adapter.worker import classify_error
    cfg = Config("localhost", 18110, "unused", (Account(1, "test-token", "test"),), 10, 1)
    store = JobStore(tmp_path / "app-data")
    job = store.create(1, {})
    job.status = "failed"
    job.error = "migrated host reported status 4"
    job.error_category = "generation_error"  # existing jobs were misclassified
    job.error_details = {"page_text": "Failed\n" + reason}
    store.save(job)
    monkeypatch.setattr("flow_adapter.app.JobStore", lambda _: store)
    response = create_app(cfg).test_client().get(
        f"/v1/videos/{job.id}{endpoint}", headers={"Authorization": "Bearer test-token"})
    assert response.status_code == 403
    assert response.get_json() == {"error": {"type": "content_policy_violation", "message": content_policy_message(category)}}
    assert classify_error(RuntimeError(reason)) == category


@pytest.mark.parametrize("reason", ["migrated host reported status 4", "No minors or prominent people appear.", "Generation timed out."])
def test_unrelated_errors_are_not_promoted_to_policy(reason):
    from flow_adapter.policy_errors import content_policy_message
    assert content_policy_message("generation_error", reason) is None


@pytest.mark.parametrize("kind", ["classic", "agent_only"])
def test_editor_readiness_delegates_to_gflow_for_both_layouts(monkeypatch, kind):
    from gflow_cli.api.transports.migrated_composer import MigratedComposer
    project_id = "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa"
    page = object()
    calls = []
    async def ensure(self, target, pid, *, timeout_s):
        calls.append((target, pid, timeout_s))
        return kind
    monkeypatch.setattr(MigratedComposer, "ensure_editor", ensure)
    asyncio.run(FlowWorker._ensure_flow_editor(page, "https://flow.google.com/project/" + project_id, timeout_s=60))
    assert calls == [(page, project_id, 60)]



def test_worker_passes_resolution_to_gflow(tmp_path, monkeypatch):
    captured = {}
    account = Account(1, "token", "test", project_id="project")
    store = JobStore(tmp_path)
    worker = FlowWorker(Config("localhost", 1, "unused", (account,), 60, 60), store)
    job = store.create(1, {"prompt": "test", "resolution": "720p"})
    monkeypatch.setattr(worker.ix, "open", lambda _: object())
    def capture(**kwargs):
        captured.update(kwargs)
        raise ValueError("stop after request construction")
    monkeypatch.setattr("flow_adapter.worker.GenerateVideoRequest", capture)
    asyncio.run(worker._run(job, account))
    assert captured["resolution"] == "720p"


def test_generation_rejects_unsupported_resolution():
    cfg = Config("localhost", 18110, "unused", (Account(1, "test-token", "test"),), 10, 1)
    response = create_app(cfg).test_client().post("/v1/videos/generations",
        json={"prompt": "test", "resolution": "1080p"},
        headers={"Authorization": "Bearer test-token"})
    assert response.status_code == 400



def test_content_serves_legacy_relative_video_path(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    video = tmp_path / "legacy.mp4"
    video.write_bytes(b"\0\0\0\x20ftypisom" + b"x" * 50)
    cfg = Config("localhost", 18110, "unused", (Account(1, "token", "test"),), 10, 1)
    store = JobStore(tmp_path / "jobs-data")
    job = store.create(1, {})
    job.status = "done"
    job.video_path = "legacy.mp4"
    store.save(job)
    monkeypatch.setattr("flow_adapter.app.JobStore", lambda _: store)
    response = create_app(cfg).test_client().get(f"/v1/videos/{job.id}/content",
        headers={"Authorization": "Bearer token", "Range": "bytes=0-15"})
    assert response.status_code == 206
    assert response.data[4:8] == b"ftyp"


@pytest.mark.parametrize("alias", ["omni-1.2-flash", "omni-1.2", "flow-omni-1.2", "omni_1_2_flash"])
def test_omni_1_2_flash_accepts_3_to_15s_and_routes_model_enum(tmp_path, monkeypatch, alias):
    from gflow_cli.api.video import VideoModel

    cfg = Config("localhost", 18110, "unused", (Account(1, "test-token", "test", project_id="project"),), 10, 1)
    created_jobs = []
    monkeypatch.setattr(FlowWorker, "start", lambda self, job, account: created_jobs.append(job))
    client = create_app(cfg).test_client()
    health = client.get("/health").get_json()
    assert "omni-1.2-flash" in health["models"]

    resp = client.post(
        "/v1/videos/generations",
        json={"model": alias, "prompt": "cat", "duration": 5},
        headers={"Authorization": "Bearer test-token"},
    )
    assert resp.status_code == 202
    assert created_jobs[-1].request["model"] == "omni-1.2-flash"
    assert created_jobs[-1].request["duration"] == 5

    captured = {}
    store = JobStore(tmp_path)
    worker = FlowWorker(cfg, store)
    job = store.create(1, {"prompt": "cat", "model": "omni-1.2-flash", "duration": 15})
    monkeypatch.setattr(worker.ix, "open", lambda _: object())

    def capture(**kwargs):
        captured.update(kwargs)
        raise ValueError("stop after request construction")

    monkeypatch.setattr("flow_adapter.worker.GenerateVideoRequest", capture)
    asyncio.run(worker._run(job, cfg.accounts[0]))
    assert captured["model"] is VideoModel.OMNI_1_2_FLASH
    assert captured["duration"] == 15


@pytest.mark.parametrize(
    "payload",
    [
        {"model": "unknown-model", "prompt": "cat"},
        {"model": "omni-flash", "prompt": "cat", "duration": 5},
        {"model": "omni-1.2-flash", "prompt": "cat", "duration": 2},
        {"model": "omni-1.2-flash", "prompt": "cat", "duration": 16},
    ],
)
def test_generation_validates_model_and_duration(monkeypatch, payload):
    cfg = Config("localhost", 18110, "unused", (Account(1, "test-token", "test"),), 10, 1)
    monkeypatch.setattr(FlowWorker, "start", lambda *_: pytest.fail("should reject before starting worker"))
    resp = create_app(cfg).test_client().post(
        "/v1/videos/generations",
        json=payload,
        headers={"Authorization": "Bearer test-token"},
    )
    assert resp.status_code == 400


@pytest.mark.parametrize(
    "url,eval_ok,expected",
    [
        ("https://flow.google.com/project/abc", True, True),
        ("https://flow.google.com/about", True, False),
        ("https://accounts.google.com/v3/signin", True, False),
    ],
)
def test_check_session_uses_flow_host_without_closing_existing_tab(tmp_path, monkeypatch, url, eval_ok, expected):
    from types import SimpleNamespace

    account = Account(1, "token", "test", project_id="abc")
    worker = FlowWorker(Config("localhost", 1, "unused", (account,), 10, 1), JobStore(tmp_path))
    monkeypatch.setattr(worker.ix, "open", lambda _: SimpleNamespace(debugging_address="127.0.0.1:9222"))

    class FakePage:
        closed = False

        def __init__(self, initial_url):
            self.url = initial_url

        def is_closed(self):
            return self.closed

        async def evaluate(self, _script):
            return eval_ok

        async def close(self):
            self.closed = True

    existing = FakePage(url)
    fake_browser = SimpleNamespace(contexts=[SimpleNamespace(pages=[existing])])

    class FakePW:
        chromium = SimpleNamespace(connect_over_cdp=lambda _addr: asyncio.sleep(0, result=fake_browser))

        async def start(self):
            return self

        async def stop(self):
            pass

    monkeypatch.setattr(worker, "_playwright", lambda _acc: FakePW())
    assert asyncio.run(worker._check_session(account)) is expected
    assert not existing.closed


def test_check_session_opens_and_closes_temp_tab_when_no_flow_tab_open(tmp_path, monkeypatch):
    from types import SimpleNamespace

    account = Account(1, "token", "test", project_id="abc")
    worker = FlowWorker(Config("localhost", 1, "unused", (account,), 10, 1), JobStore(tmp_path))
    monkeypatch.setattr(worker.ix, "open", lambda _: SimpleNamespace(debugging_address="127.0.0.1:9222"))

    class TempPage:
        url = "about:blank"
        closed = False

        async def goto(self, target_url, **kwargs):
            self.url = target_url

        async def evaluate(self, _script):
            return True

        async def close(self):
            self.closed = True

    temp = TempPage()
    fake_ctx = SimpleNamespace(pages=[], new_page=lambda: asyncio.sleep(0, result=temp))
    fake_browser = SimpleNamespace(contexts=[fake_ctx])

    class FakePW:
        chromium = SimpleNamespace(connect_over_cdp=lambda _addr: asyncio.sleep(0, result=fake_browser))

        async def start(self):
            return self

        async def stop(self):
            pass

    monkeypatch.setattr(worker, "_playwright", lambda _acc: FakePW())
    assert asyncio.run(worker._check_session(account)) is True
    assert temp.url == "https://flow.google.com/project/abc"
    assert temp.closed
