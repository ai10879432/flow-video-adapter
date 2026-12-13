from __future__ import annotations

import asyncio
from pathlib import Path

from flow_adapter.extension_backend import ExtensionBackend, ExtensionRateLimitError


class _FolderInput:
    def __init__(self) -> None:
        self.first = self
        self.value = ""

    async def count(self) -> int:
        return 1

    async def fill(self, value: str) -> None:
        self.value = value

    async def press(self, key: str) -> None:
        return None

    async def input_value(self) -> str:
        return self.value


class _Locator:
    def __init__(self, folder: _FolderInput) -> None:
        self.first = self
        self.folder = folder

    def locator(self, selector: str) -> _Locator:
        return self

    async def count(self) -> int:
        return 0

    async def evaluate_all(self, script):
        return []

    async def inner_text(self) -> str:
        return ""

    async def input_value(self) -> str:
        return await self.folder.input_value()

    async def fill(self, value: str) -> None:
        await self.folder.fill(value)

    async def press(self, key: str) -> None:
        await self.folder.press(key)


class _Page:
    def __init__(self) -> None:
        self.folder = _FolderInput()

    def locator(self, selector: str) -> _Locator:
        if selector == 'input[placeholder="e.g. my-project"]':
            return self.folder
        return _Locator(self.folder)

    async def wait_for_timeout(self, timeout: int) -> None:
        return None


class _RunButton:
    def __init__(self, page: _SubmitPage) -> None:
        self.page = page

    async def count(self) -> int:
        return 1

    async def is_visible(self) -> bool:
        return True

    async def is_enabled(self) -> bool:
        return True

    async def click(self, timeout: int) -> None:
        self.page.clicked = True
        self.page.body = self.page.after_click


class _Body:
    def __init__(self, page: _SubmitPage) -> None:
        self.page = page

    async def evaluate_all(self, script):
        return []

    async def inner_text(self) -> str:
        return self.page.body


class _SubmitPage:
    def __init__(self, after_click: str) -> None:
        self.after_click = after_click
        self.body = "Ready"
        self.clicked = False

    def get_by_role(self, role: str, *, name: str, exact: bool = False):
        assert role == "button" and name == "Run" and exact
        return _RunButton(self)

    def locator(self, selector: str):
        assert selector in {"body", "span"}
        return _Body(self)


class _UnavailableLabels:
    async def count(self) -> int:
        return 0


class _FilenameConfigPage:
    def locator(self, selector: str):
        assert selector in ("label", 'input[type="checkbox"]')
        return _UnavailableLabels()


def test_task_id_is_written_to_extension_folder_and_unique_directory_created(
    tmp_path: Path,
) -> None:
    root = tmp_path / "Downloads"
    backend = ExtensionBackend(extension_id="extension", downloads_root=root)
    page = _Page()
    job_id = "flow-task_123"

    task_dir = asyncio.run(backend._configure_task_folder(page, job_id))

    assert page.folder.value == job_id
    assert task_dir == root / job_id
    assert task_dir.is_dir()
    assert backend._task_dirs[job_id] == task_dir


def test_task_folder_rejects_whitespace_and_unsafe_characters(tmp_path: Path) -> None:
    backend = ExtensionBackend(extension_id="extension", downloads_root=tmp_path)
    page = _Page()
    for job_id in ("task id", "../task", "task\\name"):
        try:
            asyncio.run(backend._configure_task_folder(page, job_id))
        except ValueError:
            pass
        else:
            raise AssertionError(f"unsafe task id was accepted: {job_id}")


def test_wait_matches_only_mp4_in_task_folder_and_download_copies_by_task_id(
    tmp_path: Path, monkeypatch
) -> None:
    root = tmp_path / "Downloads"
    job_id = "flow-task-456"
    task_dir = root / job_id
    task_dir.mkdir(parents=True)
    video = task_dir / "video-without-extension"
    video.write_bytes(b"\x00\x00\x00\x20ftypisom" + b"\x00" * 32)
    other_video = root / "other-task" / "other.mp4"
    other_video.parent.mkdir()
    other_video.write_bytes(video.read_bytes())
    backend = ExtensionBackend(extension_id="extension", downloads_root=root, timeout_s=3)
    backend._task_dirs[job_id] = task_dir
    backend._before[job_id] = set()
    monkeypatch.setattr("flow_adapter.extension_backend.asyncio.sleep", lambda _: _done())

    source = asyncio.run(backend.wait(_Page(), task_dir, job_id=job_id))
    destination = tmp_path / "data" / "videos" / f"{job_id}.mp4"
    result = asyncio.run(backend.download(source, destination, job_id=job_id))

    assert result == destination
    assert source == video
    assert destination.read_bytes() == video.read_bytes()


async def _done() -> None:
    return None


def test_mp4_check_validates_container_header(tmp_path: Path) -> None:
    mp4 = tmp_path / "extensionless"
    mp4.write_bytes(b"\x00\x00\x00\x20ftypisom" + b"\x00" * 8)
    not_mp4 = tmp_path / "not-mp4"
    not_mp4.write_bytes(b"not an mp4 file")

    assert ExtensionBackend._is_mp4_file(mp4)
    assert not ExtensionBackend._is_mp4_file(not_mp4)


def test_submit_waits_for_extension_acknowledgement(tmp_path: Path) -> None:
    backend = ExtensionBackend(extension_id="extension", downloads_root=tmp_path)
    page = _SubmitPage("Task status: Running")

    asyncio.run(backend.submit(page, job_id="flow-task-ack"))

    assert page.clicked


def test_submit_fails_if_run_click_is_not_acknowledged(tmp_path: Path, monkeypatch) -> None:
    backend = ExtensionBackend(extension_id="extension", downloads_root=tmp_path)
    page = _SubmitPage("Ready")
    clock = iter(range(0, 100))
    monkeypatch.setattr("flow_adapter.extension_backend.time.monotonic", lambda: next(clock))
    monkeypatch.setattr("flow_adapter.extension_backend.asyncio.sleep", lambda _: _done())

    try:
        asyncio.run(backend.submit(page, job_id="flow-task-no-ack"))
    except RuntimeError as exc:
        assert "not acknowledged" in str(exc)
    else:
        raise AssertionError("unacknowledged Run click was accepted")
    assert page.clicked


def test_submit_surfaces_extension_error_immediately(tmp_path: Path) -> None:
    backend = ExtensionBackend(extension_id="extension", downloads_root=tmp_path)
    page = _SubmitPage("Error: PUBLIC_ERROR_UNUSUAL_ACTIVITY")

    try:
        asyncio.run(backend.submit(page, job_id="flow-task-error"))
    except ExtensionRateLimitError as exc:
        assert "public_error_unusual_activity" in str(exc)
    else:
        raise AssertionError("extension error was not surfaced")


def test_auto_filename_markup_drift_is_non_blocking(tmp_path: Path) -> None:
    backend = ExtensionBackend(extension_id="extension", downloads_root=tmp_path)

    enabled = asyncio.run(backend._enable_auto_change_filename(_FilenameConfigPage()))

    assert enabled is False



def test_submit_surfaces_minors_policy_with_exact_message(tmp_path):
    from flow_adapter.policy_errors import MINORS_POLICY_MESSAGE, MinorsPolicyError
    backend = ExtensionBackend(extension_id="extension", downloads_root=tmp_path)
    page = _SubmitPage(MINORS_POLICY_MESSAGE)
    try:
        asyncio.run(backend.submit(page, job_id="flow-policy"))
    except MinorsPolicyError as exc:
        assert str(exc) == MINORS_POLICY_MESSAGE
    else:
        raise AssertionError("policy failure was not detected")



def test_historical_queue_error_cannot_fail_new_job(tmp_path, monkeypatch):
    backend = ExtensionBackend(extension_id="test", downloads_root=tmp_path)
    groups = [{"id": "group-old", "text": "Error exceeded maxretries"}]
    async def read_groups(page):
        return groups
    monkeypatch.setattr(backend, "_queue_groups", read_groups)
    backend._group_ids_before["job"] = {"group-old"}
    assert asyncio.run(backend._task_body(None, "job")) == ""
    groups.append({"id": "group-new", "text": "Running 0/1 prompts"})
    assert asyncio.run(backend._task_body(None, "job")) == "Running 0/1 prompts"
    groups.append({"id": "group-unrelated", "text": "Error"})
    assert asyncio.run(backend._task_body(None, "job")) == "Running 0/1 prompts"
    groups[1]["text"] = "Error current task failed"
    assert asyncio.run(backend._task_body(None, "job")) == "Error current task failed"
