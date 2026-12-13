import asyncio
from pathlib import Path

import pytest

from flow_adapter.config import Account, Config
from flow_adapter.download_recovery import CompletedVideoDownloadError, recover_clip
from flow_adapter.jobs import JobStore
from flow_adapter.worker import FlowWorker
from gflow_cli.api.transports.batchexecute import GenerationRecord
from gflow_cli.api.transports.migrated_composer import MigratedComposer


def make_worker(tmp_path):
    account = Account(1, "token", "test", project_id="project")
    store = JobStore(tmp_path)
    worker = FlowWorker(Config("localhost", 1, "unused", (account,), 60, 60), store)
    job = store.create(1, {})
    job.status = "download_pending"
    job.generation_completed = True
    job.flow_media_id = "media"
    job.flow_project_id = "project"
    store.save(job)
    return worker, account, job


def test_restart_preserves_download_only_state_and_hides_internal_status(tmp_path):
    worker, account, job = make_worker(tmp_path)
    job.status = "download_recovering"
    job.download_attempts = 1
    worker.store.save(job)
    restored = JobStore(tmp_path).get(job.id)
    assert restored.status == "download_pending"
    assert restored.download_attempts == 1
    assert restored.public("localhost")["status"] == "pending"
    assert restored in JobStore(tmp_path).recoverable_downloads()


def test_download_recovery_finishes_original_job_without_generation(tmp_path, monkeypatch):
    worker, account, job = make_worker(tmp_path)
    source = tmp_path / "original.mp4"
    source.write_bytes(b"\0\0\0\x20ftypisom" + b"x" * 20)
    async def download(current, target):
        assert current.id == job.id and current.flow_media_id == "media"
        return source
    monkeypatch.setattr(worker, "_recover_download", download)
    monkeypatch.setattr(worker, "start", lambda *_: pytest.fail("generation started"))
    monkeypatch.setattr(worker, "_run", lambda *_: pytest.fail("generation started"))
    worker._recover_download_thread(job, account)
    assert job.status == "done"
    assert Path(job.video_path).read_bytes() == source.read_bytes()
    assert job.download_attempts == 1 and job.generation_completed


def test_download_retries_are_bounded_and_never_resubmit(tmp_path, monkeypatch):
    worker, account, job = make_worker(tmp_path)
    async def fail(*_):
        raise TimeoutError("result not yet available")
    monkeypatch.setattr(worker, "_recover_download", fail)
    monkeypatch.setattr(worker, "start", lambda *_: pytest.fail("resubmitted"))
    for count in (1, 2, 3):
        worker._recover_download_thread(job, account)
        assert job.download_attempts == count
    assert job.status == "download_failed" and job.generation_completed
    assert job.public("localhost")["status"] == "failed"
    assert worker.store.recoverable_downloads() == []


def test_completed_download_failure_carries_ids_not_signed_urls(monkeypatch):
    record = GenerationRecord("workflow", "project", "media", 3, video_url="https://flow-content.google/signed")
    async def fail(*_):
        raise RuntimeError("download failed")
    monkeypatch.setattr(MigratedComposer, "fetch_mp4", fail)
    with pytest.raises(CompletedVideoDownloadError) as caught:
        asyncio.run(MigratedComposer().download(None, record, None))
    assert caught.value.record["media_id"] == "media"
    assert "video_url" not in caught.value.record


def test_recovery_observes_only_exact_media_and_project(tmp_path, monkeypatch):
    from flow_adapter import download_recovery as module
    records = [GenerationRecord("w", "project", "other", 3, video_url="https://example.com/other"),
               GenerationRecord("w", "other-project", "media", 3, video_url="https://example.com/wrong"),
               GenerationRecord("w", "project", "media", 3, video_url="https://example.com/right")]
    downloaded = []
    class Response:
        url = "https://flow.google.com/batchexecute"
        async def text(self):
            return "frames"
    class Page:
        closed = False
        def on(self, name, callback):
            self.callback = callback
        def remove_listener(self, *args):
            pass
        async def goto(self, url, **kwargs):
            assert url == "https://flow.google.com/project/project"
            await self.callback(Response())
        async def close(self):
            self.closed = True
    class Context:
        async def new_page(self):
            return page
    page = Page()
    monkeypatch.setattr(module, "parse_frames", lambda _: [("as29s", r) for r in records])
    monkeypatch.setattr(module, "generation_record", lambda rpc, record, **kwargs: record)
    async def download(self, target, record, out_dir):
        downloaded.append(record)
        return tmp_path / "media.mp4"
    monkeypatch.setattr(MigratedComposer, "download", download)
    result = asyncio.run(recover_clip(Context(), "project", "media", tmp_path))
    assert downloaded == [records[-1]]
    assert result.name == "media.mp4" and page.closed


@pytest.mark.parametrize("redirect", [False, True])
def test_viewer_fallback_verifies_original_media_identity(tmp_path, monkeypatch, redirect):
    from flow_adapter import download_recovery as module
    target = "https://flow.google.com/project/project/edit/media"
    class Video:
        first = None
        def __init__(self):
            self.first = self
        async def wait_for(self, **kwargs):
            pass
        async def evaluate(self, script):
            return "https://flow-content.google/video/fresh"
    class Page:
        url = ""
        closed = False
        def on(self, *args):
            pass
        def remove_listener(self, *args):
            pass
        async def goto(self, url, **kwargs):
            self.url = "https://flow.google.com/about" if redirect and "/edit/" in url else url
        async def wait_for_function(self, *args, **kwargs):
            pass
        def locator(self, selector):
            assert self.url == target
            return Video()
        async def close(self):
            self.closed = True
    class Context:
        async def new_page(self):
            return page
    async def timeout(*args, **kwargs):
        raise TimeoutError()
    downloaded = []
    async def download(self, p, record, out_dir):
        downloaded.append(record)
        return tmp_path / "media.mp4"
    page = Page()
    monkeypatch.setattr(module.asyncio, "wait_for", timeout)
    monkeypatch.setattr(MigratedComposer, "download", download)
    if redirect:
        with pytest.raises(RuntimeError, match="identity not verified"):
            asyncio.run(recover_clip(Context(), "project", "media", tmp_path))
        assert downloaded == []
    else:
        asyncio.run(recover_clip(Context(), "project", "media", tmp_path))
        assert downloaded[0].media_id == "media"
        assert downloaded[0].project_id == "project"
    assert page.closed


@pytest.mark.parametrize("reload_redirect", [False, True])
def test_missing_video_reloads_once_then_uses_original_canvas_viewer(tmp_path, monkeypatch, reload_redirect):
    from flow_adapter import download_recovery as module
    from playwright.async_api import TimeoutError as PlaywrightTimeoutError
    target = "https://flow.google.com/project/project/edit/media"
    calls = []
    class Video:
        @property
        def first(self): return self
        async def wait_for(self, **kwargs): raise PlaywrightTimeoutError("no video element")
    class Page:
        url = ""
        closed = False
        def on(self, *args): pass
        def remove_listener(self, *args): pass
        async def goto(self, url, **kwargs): self.url = url
        def locator(self, selector): return Video()
        async def reload(self, **kwargs):
            calls.append("reload")
            self.url = "https://flow.google.com/about" if reload_redirect else target
        async def wait_for_function(self, script, **kwargs):
            assert kwargs['timeout'] == 45000
            calls.append("wait-viewer")
        async def evaluate(self, script): return ""
        async def close(self): self.closed = True
    page = Page()
    class Context:
        async def new_page(self): return page
    async def timeout(*args, **kwargs): raise TimeoutError()
    async def original(p, verified_target, media, out):
        assert p.url == verified_target == target and media == "media"
        calls.append("original-download")
        return tmp_path / "media.mp4"
    monkeypatch.setattr(module.asyncio, "wait_for", timeout)
    monkeypatch.setattr(module, "_download_original_viewer", original)
    if reload_redirect:
        with pytest.raises(RuntimeError, match="identity not verified"):
            asyncio.run(recover_clip(Context(), "project", "media", tmp_path))
        assert calls == ["reload"]
    else:
        assert asyncio.run(recover_clip(Context(), "project", "media", tmp_path)).name == "media.mp4"
        assert calls == ["reload", "wait-viewer", "original-download"]
    assert page.closed


@pytest.mark.parametrize("payload", [b"<html>error</html>", b"GIF89a" + b"x" * 80, b"\x00\x00\x00\x30ftypisom"])
def test_original_download_rejects_non_mp4_and_truncated_files(tmp_path, payload):
    from flow_adapter.download_recovery import _validate_mp4
    path = tmp_path / "bad.mp4"
    path.write_bytes(payload)
    with pytest.raises(RuntimeError):
        _validate_mp4(path)


@pytest.mark.parametrize('native_button', [False, True, 'named'])
def test_both_viewer_menus_download_only_original_and_publish_valid_mp4(tmp_path, native_button):
    from flow_adapter.download_recovery import _download_original_viewer
    calls = []
    target = 'https://flow.google.com/project/project/edit/media'
    payload = b'\0\0\0\x10ftypisom0000' + b'\0\0\0\x08moov' + b'\0\0\0\x0cmdatdata'
    class Download:
        async def save_as(self, path): path.write_bytes(payload)
    class Pending:
        async def __aenter__(self): return self
        async def __aexit__(self, *args): pass
        @property
        def value(self):
            async def result(): return Download()
            return result()
    class Locator:
        def __init__(self, name): self.name = name
        @property
        def first(self): return self
        def filter(self, **kwargs):
            if self.name == 'direct' and 'more_vert' in getattr(kwargs.get('has_text'), 'pattern', ''):
                return Locator('more')
            if self.name == 'menu':
                return Locator('download-media' if 'has' in kwargs else 'original-size')
            return self
        async def count(self):
            if self.name == 'named': return int(native_button == 'named')
            return int(native_button is True) if self.name == 'direct' else 1
        async def is_visible(self): return True
        async def wait_for(self, **kwargs): pass
        async def click(self, **kwargs): calls.append(self.name)
    class Page:
        url = target
        def locator(self, selector):
            return Locator('direct' if selector == 'button:visible' else 'more' if ':visible' in selector else 'direct' if selector == 'button' else 'icon')
        def get_by_role(self, role, **kwargs): return Locator('named' if role == 'button' else 'menu')
        def expect_download(self, **kwargs): return Pending()
    path = asyncio.run(_download_original_viewer(Page(), target, 'media', tmp_path))
    assert calls == (['named', 'original-size'] if native_button == 'named' else ['direct', 'original-size'] if native_button else ['more', 'download-media', 'original-size'])
    assert path.read_bytes() == payload
    assert not list(tmp_path.glob('*.part'))


@pytest.mark.parametrize('failure', ['none', 'network', 'invalid_mp4', 'timeout'])
def test_signed_url_auto_falls_back_to_original_ui(tmp_path, monkeypatch, failure):
    from flow_adapter import download_recovery as module
    from flow_adapter.gflow_compat import install
    install()
    calls = []
    payload = b'\0\0\0\x10ftypisom0000' + b'\0\0\0\x08moov' + b'\0\0\0\x0cmdatdata'
    async def original_ui(context, project, media, output):
        calls.append(('ui', media))
        path = output / (media + '.mp4')
        path.write_bytes(payload)
        return path
    async def direct(page, record):
        calls.append(('direct', record.media_id))
        if failure == 'network': raise ConnectionError('unreachable CDN')
        if failure == 'timeout': await asyncio.sleep(1)
        return b'<html>not a video</html>' if failure == 'invalid_mp4' else payload
    monkeypatch.setattr(module, 'download_browser_original', original_ui)
    monkeypatch.setattr(MigratedComposer, 'fetch_mp4', staticmethod(direct))
    class Page: context = object()
    if failure == 'timeout':
        original_timeout = asyncio.timeout
        monkeypatch.setattr(module.asyncio, 'timeout', lambda _: original_timeout(0.01))
    record = GenerationRecord('w', 'project', 'media', 3, video_url='https://flow-content.google/video')
    path = asyncio.run(MigratedComposer().download(Page(), record, tmp_path))
    assert calls == [('direct', 'media')] + ([] if failure == 'none' else [('ui', 'media')])
    assert path.read_bytes() == payload
    assert not list(tmp_path.glob('.flow-download-*'))


@pytest.mark.parametrize('url,poster', [(None, None), (None, 'https://flow-content.google/poster'), ('https://flow.google.com/asb/preview', None)])
def test_preview_or_missing_url_strips_preview_and_uses_isolated_clip_route_first(tmp_path, monkeypatch, url, poster):
    from flow_adapter import download_recovery as module
    payload = b'\0\0\0\x10ftypisom0000' + b'\0\0\0\x08moov' + b'\0\0\0\x0cmdatdata'
    opened_tabs = []

    class TempTab:
        closed = False
        async def close(self):
            self.closed = True

    class Context:
        async def new_page(self):
            tab = TempTab()
            opened_tabs.append(tab)
            return tab

    context = Context()
    async def no_ui(*args):
        pytest.fail('original_ui should not run when isolated signed_url route succeeds')
    monkeypatch.setattr(module, 'download_browser_original', no_ui)

    class Page:
        pass

    page = Page()
    page.context = context
    seen_records = []

    async def direct(target_page, rec, staging):
        assert target_page is opened_tabs[0]
        assert target_page is not page
        # Preview / poster URLs must be stripped so read_clip fetches fresh as29s URL
        assert rec.video_url is None and rec.poster_url is None
        seen_records.append(rec)
        out = staging / 'media.mp4'
        out.write_bytes(payload)
        return out

    record = GenerationRecord('w', 'project', 'media', 3, video_url=url, poster_url=poster)
    result = asyncio.run(module.download_adaptive(page, record, tmp_path, direct))
    assert result == tmp_path / 'media.mp4'
    assert result.read_bytes() == payload
    assert len(opened_tabs) == 1 and opened_tabs[0].closed
    assert len(seen_records) == 1


def test_signed_url_route_failure_falls_back_to_original_ui_and_preserves_old_file_on_double_failure(tmp_path, monkeypatch):
    from flow_adapter import download_recovery as module
    payload = b'\0\0\0\x10ftypisom0000' + b'\0\0\0\x08moov' + b'\0\0\0\x0cmdatdata'
    calls = []
    class Page: context = object()
    async def direct_fail(page, record, output):
        calls.append('direct')
        raise TimeoutError('as29s timed out')
    async def ui_ok(ctx, project, media, output):
        calls.append('ui')
        path = output / 'media.mp4'
        path.write_bytes(payload)
        return path
    monkeypatch.setattr(module, 'download_browser_original', ui_ok)
    record = GenerationRecord('w', 'project', 'media', 3, video_url='https://flow.google.com/asb/video')
    path = asyncio.run(module.download_adaptive(Page(), record, tmp_path, direct_fail))
    assert calls == ['direct', 'ui'] and path.read_bytes() == payload

    async def ui_fail(*args):
        raise RuntimeError('UI changed')
    async def invalid(page, record, output):
        p = output / 'media.mp4'
        p.write_bytes(b'<html>error</html>')
        return p
    monkeypatch.setattr(module, 'download_browser_original', ui_fail)
    with pytest.raises(RuntimeError, match='methods failed'):
        asyncio.run(module.download_adaptive(Page(), record, tmp_path, invalid))
    assert path.read_bytes() == payload
    assert not list(tmp_path.glob('.flow-download-*'))


def test_recover_clip_captures_as29s_on_edit_route_without_dom_hydration(tmp_path, monkeypatch):
    from flow_adapter import download_recovery as module
    expected_record = GenerationRecord('w', 'project', 'media', 3, video_url='https://flow-content.google/video/w')
    downloaded = []

    class Response:
        url = 'https://flow.google.com/_/LabsTailwindUi/data/batchexecute?rpcids=as29s'
        async def text(self):
            return 'as29s-body'

    class Page:
        url = ''
        closed = False
        callback = None
        def on(self, _name, cb):
            self.callback = cb
        def remove_listener(self, *args):
            pass
        async def goto(self, url, **kwargs):
            self.url = url
            if '/edit/media' in url and self.callback:
                await self.callback(Response())
        def locator(self, *args):
            pytest.fail('should not wait on dead video.main-video when as29s already supplied signed URL')
        async def close(self):
            self.closed = True

    page = Page()
    class Context:
        async def new_page(self):
            return page

    monkeypatch.setattr(module, 'parse_frames', lambda _: [('as29s', expected_record)])
    monkeypatch.setattr(module, 'generation_record', lambda rpc, rec, **kw: rec)
    async def fake_download(self, p, rec, out):
        downloaded.append(rec)
        dest = Path(out) / 'media.mp4'
        dest.write_bytes(b'\0\0\0\x10ftypisom0000\0\0\0\x08moov\0\0\0\x0cmdatdata')
        return dest
    monkeypatch.setattr(MigratedComposer, 'download', fake_download)

    out = asyncio.run(recover_clip(Context(), 'project', 'media', tmp_path))
    assert out == tmp_path / 'media.mp4'
    assert downloaded == [expected_record]
    assert page.closed


def test_browser_original_rejects_redirect_and_closes_its_page(tmp_path, monkeypatch):
    from flow_adapter import download_recovery as module
    class Page:
        closed = False
        async def goto(self, url, **kwargs): self.url = 'https://flow.google.com/about'
        async def close(self): self.closed = True
    page = Page()
    class Context:
        async def new_page(self): return page
    async def no_download(*args): pytest.fail('downloaded the wrong media')
    monkeypatch.setattr(module, '_download_original_viewer', no_download)
    with pytest.raises(RuntimeError, match='identity not verified'):
        asyncio.run(module.download_browser_original(Context(), 'project', 'media', tmp_path))
    assert page.closed


def test_download_supports_gflow_097_clipsaver_callable(tmp_path, monkeypatch):
    from functools import partial
    from flow_adapter.gflow_compat import install

    install()
    payload = b"\0\0\0\x10ftypisom0000" + b"\0\0\0\x08moov" + b"\0\0\0\x0cmdatdata"
    monkeypatch.setattr(MigratedComposer, "fetch_mp4", staticmethod(lambda _p, _r: asyncio.sleep(0, result=payload)))

    class Page:
        context = object()

    record = GenerationRecord("w", "project", "media", 3, video_url="https://flow-content.google/video")

    async def save_clip(media_id: str, body: bytes, *, out_dir: Path) -> Path:
        dest = out_dir / f"{media_id}.mp4"
        dest.write_bytes(body)
        return dest

    path_partial = asyncio.run(MigratedComposer().download(Page(), record, partial(save_clip, out_dir=tmp_path)))
    assert path_partial == tmp_path / "media.mp4"
    assert path_partial.read_bytes() == payload

    custom_dir = tmp_path / "custom"
    custom_dir.mkdir()

    async def custom_saver(media_id: str, body: bytes) -> Path:
        dest = custom_dir / f"{media_id}.mp4"
        dest.write_bytes(body)
        return dest

    path_custom = asyncio.run(MigratedComposer().download(Page(), record, custom_saver))
    assert path_custom == custom_dir / "media.mp4"
    assert path_custom.read_bytes() == payload
