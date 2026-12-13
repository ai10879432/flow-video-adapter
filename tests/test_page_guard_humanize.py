import asyncio
import random

from flow_adapter import humanize, page_guard


def test_chunk_text_preserves_text_exactly():
    random.seed(7)
    samples = [
        "A paper boat drifting slowly on a calm pond, gentle ripples.",
        "一只橘猫在窗台上晒太阳，镜头缓慢推进，柔和的午后光线。",
        "Mixed 中文 and English\nwith a newline   and  spaces.",
        "x" * 3000,
    ]
    for text in samples:
        chunks = humanize.chunk_text(text)
        assert "".join(chunks) == text
        assert len(chunks) <= 90


class _Keyboard:
    def __init__(self):
        self.inserted = []

    async def insert_text(self, text):
        self.inserted.append(text)


class _Page:
    def __init__(self):
        self.keyboard = _Keyboard()


def test_insert_text_keeps_trigger_characters_in_one_insert(monkeypatch):
    page = _Page()
    asyncio.run(humanize.insert_text(page, "Make a video of @hero walking through rain"))
    assert page.keyboard.inserted == ["Make a video of @hero walking through rain"]


def test_insert_text_chunks_plain_prompt(monkeypatch):
    async def no_sleep(_):
        return None

    monkeypatch.setattr(humanize.asyncio, "sleep", no_sleep)
    page = _Page()
    prompt = "A paper boat drifting slowly on a calm pond, gentle ripples, soft light"
    asyncio.run(humanize.insert_text(page, prompt))
    assert "".join(page.keyboard.inserted) == prompt
    assert len(page.keyboard.inserted) > 1


def test_insert_text_can_be_disabled(monkeypatch):
    monkeypatch.setenv("FLOW_HUMANIZE", "0")
    page = _Page()
    prompt = "A paper boat drifting slowly on a calm pond, gentle ripples, soft light"
    asyncio.run(humanize.insert_text(page, prompt))
    assert page.keyboard.inserted == [prompt]


def test_popup_button_policy():
    assert page_guard._ACK_LABEL.match("Get started")
    assert page_guard._ACK_LABEL.match("知道了")
    assert page_guard._CLOSE_LABEL.match("Cancel")
    assert page_guard._CLOSE_LABEL.match("关闭")
    # Consent / rights affirmations are never pressed on the account owner's behalf.
    for label in ("I agree", "Accept all", "同意", "Upgrade", "Delete"):
        assert page_guard._DENY_LABEL.search(label)
    assert page_guard._SENSITIVE_TEXT.search("Rights to use this image Make sure you have the necessary rights")
    assert not page_guard._SENSITIVE_TEXT.search("View all changelogs Get started")


def test_target_point_stays_inside_box():
    random.seed(3)
    box = {"x": 100.0, "y": 50.0, "width": 32.0, "height": 32.0}
    for _ in range(500):
        x, y = humanize._target_point(box)
        assert 100 + 32 * 0.2 <= x <= 100 + 32 * 0.8
        assert 50 + 32 * 0.2 <= y <= 50 + 32 * 0.8
