import asyncio

import pytest

from flow_adapter import gflow_compat as module


@pytest.mark.parametrize("matches,expected", [
    (["aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa"], "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa"),
    ([], None), (["not-a-uuid"], None),
    (["aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa", "bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb"], None),
])
def test_reconcile_requires_exact_unique_committed_media(matches, expected):
    class Locator:
        async def evaluate_all(self, script, name):
            assert name == "run-unique-image.jpg"
            assert "line.trim() === name" in script
            return matches
    class Page:
        def locator(self, selector):
            assert selector == "flow-image-tile"
            return Locator()
    assert asyncio.run(module._committed_upload_from_grid(Page(), "run-unique-image.jpg")) == expected


def test_failed_mention_cleanup_does_not_backspace_filename_length(monkeypatch):
    class Composer:
        text = "previous text @"
        async def evaluate(self, script):
            return self.text
        async def click(self, **kwargs):
            pass
    composer = Composer()
    presses = []
    class Keyboard:
        async def press(self, key):
            presses.append(key)
            if key == "Backspace":
                composer.text = composer.text[:-1]
    class Page:
        keyboard = Keyboard()
    async def no_wait(*args, **kwargs):
        pass
    monkeypatch.setattr(module, "_wait_jitter", no_wait)
    asyncio.run(module._remove_failed_mention_query(Page(), composer, "previous text ", "a-very-long-filename.jpg"))
    assert composer.text == "previous text "
    assert presses.count("Backspace") == 1


def test_upload_diagnostic_keeps_no_reupload_error_contract():
    from gflow_cli.errors import MediaUploadRejectedError
    error = module.UploadDiagnosticError(RuntimeError("upload stalled"), {"dialogs": ["actual cause"]})
    assert isinstance(error, MediaUploadRejectedError)
    assert error.diagnostics["dialogs"] == ["actual cause"]


@pytest.mark.parametrize("committed", [True, False])
def test_upload_reply_loss_reconciles_without_reupload(monkeypatch, committed):
    from pathlib import Path
    from gflow_cli.errors import MediaUploadRejectedError
    calls = []
    class Page:
        async def evaluate(self, *args):
            return []
        def locator(self, selector):
            return self
        async def all_text_contents(self):
            return ["actual blocking dialog"]
    async def no_wait(*args, **kwargs):
        pass
    async def original(self, page, pid, path):
        calls.append(path)
        module._UPLOAD_ATTEMPT.get()["display_name"] = "unique-name.jpg"
        raise MediaUploadRejectedError(detail="upload reply lost")
    async def find(page, name):
        assert name == "unique-name.jpg"
        return "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa" if committed else None
    monkeypatch.setattr(module, "_wait_jitter", no_wait)
    monkeypatch.setattr(module, "_committed_upload_from_grid", find)
    call = module._upload_with_reconciliation(original, None, Page(), "project", Path("ref.jpg"))
    if committed:
        result = asyncio.run(call)
        assert result == ("aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa", "unique-name.jpg")
    else:
        with pytest.raises(module.UploadDiagnosticError) as caught:
            asyncio.run(call)
        assert caught.value.diagnostics["dialogs"] == ["actual blocking dialog"]
    assert calls == [Path("ref.jpg")]
    assert module._UPLOAD_ATTEMPT.get() is None


@pytest.mark.parametrize(
    "full_name,expected_query",
    [
        ("flow-9382cfb3a06d4666ae9d2086044bf736-ref-2-abafa192.jpg", "abafa192"),
        ("flow-9382cfb3a06d4666ae9d2086044bf736-ref-2-abafa192.jpeg", "abafa192"),
        ("flow-9382cfb3a06d4666ae9d2086044bf736-ref-2-abafa192.webp", "abafa192"),
        ("hero-1234abcd.png", "1234abcd"),
        ("cat.png", "cat.png"),
        ("ab12cd34", "ab12cd34"),
    ],
)
def test_picker_search_query_uses_compact_8_char_stem_suffix(full_name, expected_query):
    query = module._picker_search_query(full_name)
    assert query == expected_query
    assert len(query) <= 8


def test_failed_mention_cleanup_accepts_short_suffix_query(monkeypatch):
    full_name = "flow-9382cfb3a06d4666ae9d2086044bf736-ref-2-abafa192.jpg"
    short_query = module._picker_search_query(full_name)

    class Composer:
        text = f"prompt @{short_query}"

        async def evaluate(self, script):
            return self.text

        async def click(self, **kwargs):
            pass

    composer = Composer()

    class Keyboard:
        async def press(self, key):
            if key == "Backspace":
                composer.text = composer.text[:-1]

    class Page:
        keyboard = Keyboard()

    async def no_wait(*args, **kwargs):
        pass

    monkeypatch.setattr(module, "_wait_jitter", no_wait)
    asyncio.run(module._remove_failed_mention_query(Page(), composer, "prompt ", full_name, short_query))
    assert composer.text == "prompt "


def test_mention_by_name_types_8_char_suffix_and_filters_full_name(monkeypatch):
    full_name = "flow-9382cfb3a06d4666ae9d2086044bf736-ref-2-abafa192.jpg"
    typed_strings = []
    filtered_texts = []

    class DummyLocator:
        def __init__(self, *, count_val=1, texts=None):
            self._count = count_val
            self._texts = texts or []

        @property
        def first(self):
            return self

        @property
        def last(self):
            return self

        async def count(self):
            return self._count

        async def click(self, **kwargs):
            pass

        async def wait_for(self, **kwargs):
            pass

        async def evaluate(self, script):
            return ""

        async def all_text_contents(self):
            return list(self._texts)

        def filter(self, *, has_text=None, **kwargs):
            filtered_texts.append(has_text)
            matched = [t for t in self._texts if has_text in t]
            return DummyLocator(count_val=len(matched), texts=matched)

        def locator(self, selector):
            if "input" in selector:
                return DummyLocator(count_val=1)
            return DummyLocator(count_val=1, texts=[f"image {full_name}"])

    class Keyboard:
        async def press(self, key):
            pass

        async def type(self, text, delay=0):
            typed_strings.append(text)

    class Page:
        keyboard = Keyboard()

        def locator(self, selector):
            return DummyLocator(count_val=1)

        async def wait_for_function(self, *args, **kwargs):
            return True

    class ComposerSelf:
        async def read_chips(self, page):
            return []

    async def no_wait(*args, **kwargs):
        pass

    monkeypatch.setattr(module, "_wait_jitter", no_wait)
    monkeypatch.setattr(module, "_jitter_ms", lambda base, variance=0.25: 0)
    asyncio.run(module._mention_by_name_resilient(None, ComposerSelf(), Page(), full_name, expect_chips=1))

    assert typed_strings == ["@", "abafa192", " "]
    assert filtered_texts == [full_name]


def test_mention_by_name_falls_back_to_full_name_on_suffix_collision(monkeypatch):
    full_name = "flow-9382cfb3a06d4666ae9d2086044bf736-ref-2-abafa192.jpg"
    colliding_name = "older-asset-abafa192.jpg"
    search_queries = []

    class PickerLocator:
        def locator(self, selector):
            if "input" in selector:
                return SimpleNode(count_val=1)
            last_q = search_queries[-1] if search_queries else ""
            # Simulate suffix returning only colliding top page until full_name is typed
            offered = [full_name] if last_q == full_name else [colliding_name]
            return OptionList(offered)

        async def wait_for(self, **kwargs):
            pass

    class OptionList:
        def __init__(self, texts):
            self._texts = texts

        @property
        def first(self):
            return self

        async def count(self):
            return len(self._texts)

        async def all_text_contents(self):
            return list(self._texts)

        async def wait_for(self, **kwargs):
            if not self._texts:
                raise TimeoutError("no matching option")

        async def click(self, **kwargs):
            pass

        def filter(self, *, has_text=None, **kwargs):
            return OptionList([t for t in self._texts if has_text in t])

    class SimpleNode:
        def __init__(self, count_val=1):
            self._count = count_val

        @property
        def first(self):
            return self

        @property
        def last(self):
            return self

        async def count(self):
            return self._count

        async def click(self, **kwargs):
            pass

        async def wait_for(self, **kwargs):
            pass

        async def evaluate(self, script):
            return ""

    class Keyboard:
        async def press(self, key):
            pass

        async def type(self, text, delay=0):
            if text not in {"@", " "}:
                search_queries.append(text)

    class Page:
        keyboard = Keyboard()

        def locator(self, selector):
            return SimpleNode(count_val=1)

        async def wait_for_function(self, *args, **kwargs):
            return True

    class ComposerSelf:
        async def read_chips(self, page):
            return []

    async def no_wait(*args, **kwargs):
        pass

    monkeypatch.setattr(module, "_wait_jitter", no_wait)
    monkeypatch.setattr(module, "_jitter_ms", lambda base, variance=0.25: 0)
    monkeypatch.setattr(module, "_reference_picker", lambda page: PickerLocator())

    asyncio.run(module._mention_by_name_resilient(None, ComposerSelf(), Page(), full_name, expect_chips=1))
    assert search_queries == ["abafa192", full_name]


def test_upload_no_maseq_reply_retries_at_most_once(monkeypatch):
    from pathlib import Path
    from gflow_cli.errors import MediaUploadRejectedError

    calls = []

    class Page:
        async def evaluate(self, *args):
            return []

        def locator(self, selector):
            return self

        async def all_text_contents(self):
            return []

    async def no_wait(*args, **kwargs):
        pass

    async def no_eval(*args, **kwargs):
        return []

    async def original(self, page, pid, path):
        calls.append(path)
        module._UPLOAD_ATTEMPT.get()["display_name"] = f"attempt-{len(calls)}.jpg"
        raise MediaUploadRejectedError(detail="migrated host: no maseQ reply within 120s")

    monkeypatch.setattr(module, "_wait_jitter", no_wait)
    monkeypatch.setattr(module, "main_world_evaluate", no_eval)
    monkeypatch.setattr(module, "_committed_upload_from_grid", lambda page, name: asyncio.sleep(0, result=None))
    monkeypatch.setattr(module.page_guard, "dismiss_popups", no_wait)

    with pytest.raises(module.UploadDiagnosticError):
        asyncio.run(module._upload_with_reconciliation(original, None, Page(), "proj-1", Path("big.jpg")))

    # Strictly 1 initial attempt + 1 retry = 2 calls max (down from 4 calls / 8 minutes)
    assert len(calls) == 2

