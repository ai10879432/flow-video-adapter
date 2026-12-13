import asyncio
import io
import tempfile
import unittest
from pathlib import Path

from PIL import Image

from flow_cli.migrated_image import (
    MODEL_LABELS,
    MigratedImageComposer,
    _image_format,
    _model_menu_matches,
    _save_image,
    parse_t2i_request,
)

PROJECT_ID = "123e4567-e89b-42d3-a456-426614174000"


class MigratedImageTests(unittest.TestCase):
    def test_current_models_include_lite_and_exclude_retired_imagen(self):
        self.assertEqual(
            MODEL_LABELS,
            {
                "nano3": "Nano Banana 3",
                "nano-pro": "Nano Banana Pro",
                "nano2": "Nano Banana 2.1",
                "nano2-lite": "Nano Banana 2 Lite",
            },
        )

    def test_parse_core_t2i_options(self):
        request = parse_t2i_request(
            [
                "一只白猫",
                "--model",
                "nano2-lite",
                "--aspect",
                "16:9",
                "-n",
                "1",
                "-o",
                "output/cat.png",
                "--project",
                PROJECT_ID,
            ]
        )

        self.assertEqual(request.prompt, "一只白猫")
        self.assertEqual(request.model, "nano2-lite")
        self.assertEqual(request.aspect, "16:9")
        self.assertEqual(request.output, Path("output/cat.png"))

    def test_nano2_label_matches_2_1_and_not_lite(self):
        label = MODEL_LABELS["nano2"]
        self.assertTrue(_model_menu_matches(label, "Nano Banana 2.1"))
        self.assertFalse(_model_menu_matches(label, "Nano Banana 2 Lite"))
        self.assertFalse(_model_menu_matches(label, "Nano Banana 2.1 Lite"))
        self.assertTrue(
            _model_menu_matches(MODEL_LABELS["nano2-lite"], "Nano Banana 2 Lite")
        )
        self.assertFalse(
            _model_menu_matches(MODEL_LABELS["nano2-lite"], "Nano Banana 2.1")
        )
        self.assertTrue(
            _model_menu_matches(MODEL_LABELS["nano3"], "🍌 Nano Banana 3")
        )
        self.assertTrue(
            _model_menu_matches(MODEL_LABELS["nano3"], "🍌 Nano Banana 3 arrow_drop_down")
        )
        self.assertFalse(
            _model_menu_matches(MODEL_LABELS["nano3"], "🍌 Nano Banana 2.1")
        )
        self.assertFalse(
            _model_menu_matches(MODEL_LABELS["nano3"], "🍌 Nano Banana 3.1")
        )
        self.assertFalse(
            _model_menu_matches(MODEL_LABELS["nano3"], "🍌 Nano Banana 3 Lite")
        )

    def test_nano_pro_falls_back_to_nano3_when_account_replaced_pro(self):
        clicked: list[int] = []

        class _FakeItem:
            def __init__(self, idx: int) -> None:
                self._idx = idx

            async def wait_for(self, **_kw):
                return None

            async def click(self, **_kw):
                clicked.append(self._idx)

        class _FakeMenuItems:
            first = _FakeItem(0)

            async def all_text_contents(self):
                return ["🍌 Nano Banana 2 Lite", "🍌 Nano Banana 2.1", "🍌 Nano Banana 3"]

            def nth(self, idx: int):
                return _FakeItem(idx)

        class _FakeButton:
            @property
            def first(self):
                return self

            async def count(self):
                return 1

            async def inner_text(self):
                return "🍌 Nano Banana 2.1 arrow_drop_down"

            async def click(self, **_kw):
                return None

        class _FakePane:
            def locator(self, _sel: str):
                return _FakeButton()

        class _FakePage:
            def locator(self, _sel: str):
                return _FakeMenuItems()

        composer = MigratedImageComposer()
        asyncio.run(composer._select_model(_FakePage(), _FakePane(), "Nano Banana Pro"))
        self.assertEqual(clicked, [2])

    def test_rejects_multiple_images_with_one_output_path(self):
        with self.assertRaisesRegex(ValueError, "只能生成 1 张"):
            parse_t2i_request(
                ["竹林", "-n", "2", "-o", "one.png", "--project", PROJECT_ID]
            )

    def test_jpeg_response_is_converted_when_png_requested(self):
        source = io.BytesIO()
        Image.new("RGB", (8, 6), (10, 20, 30)).save(source, format="JPEG")
        data = source.getvalue()
        self.assertEqual(_image_format(data), "JPEG")

        with tempfile.TemporaryDirectory() as temp_dir:
            output = Path(temp_dir) / "result.png"
            saved = _save_image(data, output)
            with Image.open(saved) as image:
                self.assertEqual(image.format, "PNG")
                self.assertEqual(image.size, (8, 6))

    def test_error_tile_fast_fails_without_waiting_full_timeout(self):
        class _FakePage:
            async def wait_for_timeout(self, _ms: int) -> None:
                return None

        composer = MigratedImageComposer()
        composer._grid_image_tiles = lambda _p: asyncio.sleep(0, result={})  # type: ignore[method-assign]
        composer._image_sources = lambda _p: asyncio.sleep(0, result=set())  # type: ignore[method-assign]
        composer._error_tile_count = lambda _p: asyncio.sleep(0, result=2)  # type: ignore[method-assign]
        composer._latest_error_tile_message = lambda _p: asyncio.sleep(  # type: ignore[method-assign]
            0, result="Failed: This generation might violate our policies."
        )

        with self.assertRaisesRegex(RuntimeError, "violate our policies"):
            asyncio.run(
                composer._wait_and_download_new_images(
                    _FakePage(), {}, set(), 1, before_errors=1
                )
            )

    def test_virtual_scroll_bottom_historical_tile_is_ignored_until_head_tile_renders(self):
        buf_new = io.BytesIO()
        Image.new("RGB", (64, 36), (250, 220, 40)).save(buf_new, format="PNG")
        new_png = buf_new.getvalue()
        while len(new_png) < 1200:
            new_png += b"\x00"

        buf_old = io.BytesIO()
        Image.new("RGB", (36, 64), (80, 80, 80)).save(buf_old, format="PNG")
        old_png = buf_old.getvalue()
        while len(old_png) < 1200:
            old_png += b"\x00"

        anchor_url = "https://flow.google.com/asb/ANCHOR_EXISTING=s0"
        old_bottom_url = "https://flow.google.com/asb/OLD_VIRTUAL_SCROLLED_CAT=s0"
        new_head_url = "https://flow.google.com/asb/BRAND_NEW_BANANA_3=s0"

        polls = [
            # Poll 1: new tile at idx=0 is still generating (empty src), while virtual scroll mounted old_bottom_url below anchor!
            [
                {"src": "", "hasError": False, "errorText": ""},
                {"src": anchor_url, "hasError": False, "errorText": ""},
                {"src": old_bottom_url, "hasError": False, "errorText": ""},
            ],
            # Poll 2: new tile at idx=0 finishes rendering!
            [
                {"src": new_head_url, "hasError": False, "errorText": ""},
                {"src": anchor_url, "hasError": False, "errorText": ""},
                {"src": old_bottom_url, "hasError": False, "errorText": ""},
            ],
        ]

        class _FakeResp:
            def __init__(self, payload: bytes) -> None:
                self.status = 200
                self._payload = payload

            async def body(self) -> bytes:
                return self._payload

        class _FakeReq:
            async def get(self, url: str, **_kw):
                if url == new_head_url:
                    return _FakeResp(new_png)
                if url == old_bottom_url:
                    return _FakeResp(old_png)
                raise AssertionError(f"Unexpected download URL: {url}")

        class _FakeEvalPage:
            request = _FakeReq()

            def __init__(self) -> None:
                self._idx = 0

            async def wait_for_timeout(self, _ms: int) -> None:
                return None

            async def evaluate(self, script: str):
                if "scrollTop" in script:
                    return False
                res = polls[min(self._idx, len(polls) - 1)]
                self._idx += 1
                return res

        composer = MigratedImageComposer()
        got = asyncio.run(
            composer._wait_and_download_new_images(
                _FakeEvalPage(),
                {anchor_url: anchor_url},
                {anchor_url},
                1,
            )
        )
        self.assertEqual(got, [new_png])


if __name__ == "__main__":
    unittest.main()
