from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace

import pytest

from flow_adapter.gflow_compat import (
    _rpcid,
    _upload_reply_diagnostic,
    _upload_text_with_browser_fallback,
)


def _envelope(payload: object) -> str:
    return ")]}'\n" + json.dumps([["wrb.fr", "maseQ", payload, None, None, None, "generic"]])


def test_rpcid_supports_gflow_086_url_rpcid_name():
    assert _rpcid("https://flow.google.com/data/batchexecute?rpcids=maseQ") == "maseQ"


def test_upload_reply_diagnostic_summarizes_rpc_error_without_retaining_response():
    error = [
        7,
        None,
        [["type.googleapis.com/google.rpc.ErrorInfo", ["PUBLIC_ERROR_QUOTA"]]],
    ]
    body = ")]}'\n" + json.dumps(
        [["wrb.fr", "maseQ", None, None, None, error, "generic"]]
    )

    summary = _upload_reply_diagnostic(200, body)

    assert summary["status"] == 200
    assert summary["xssi"] is True
    assert summary["rpc_ids"] == ["maseQ"]
    assert summary["frame_count"] == 0
    assert summary["rpc_error_codes"] == [7]
    assert summary["rpc_error_reasons"] == ["PUBLIC_ERROR_QUOTA"]
    assert "type.googleapis.com" not in repr(summary)
    assert body not in repr(summary)


def test_upload_reply_diagnostic_reports_uuid_count_not_uuid_values():
    media_id = "123e4567-e89b-42d3-a456-426614174000"
    body = _envelope(json.dumps([media_id]))

    summary = _upload_reply_diagnostic(200, body)

    assert summary["rpc_ids"] == ["maseQ"]
    assert summary["frame_count"] == 1
    assert summary["uuid_count"] == 1
    assert media_id not in repr(summary)


def test_maseq_body_uses_browser_fetch_when_cdp_body_is_unavailable():
    body = _envelope(json.dumps(["123e4567-e89b-42d3-a456-426614174000"]))

    class Handle:
        async def json_value(self):
            return body

    class Page:
        async def wait_for_function(self, script, *, arg, timeout):
            assert "window[bucket]" in script
            assert "rpcids=maseQ" in arg["url"]
            assert arg["bucket"] == "__flowAdapterMaseqReplies"
            assert timeout == 20_000
            return Handle()

    response = SimpleNamespace(
        url="https://flow.google.com/_/AiSandboxAngularFrontend/data/batchexecute?rpcids=maseQ",
        request=SimpleNamespace(frame=SimpleNamespace(page=Page())),
    )

    async def cdp_read(_response):
        raise RuntimeError("CDP body unavailable")

    assert asyncio.run(_upload_text_with_browser_fallback(cdp_read, response)) == body


def test_maseq_body_fallback_accepts_normalized_response_url():
    body = _envelope(json.dumps(["123e4567-e89b-42d3-a456-426614174000"]))

    class Handle:
        async def json_value(self):
            return body

    class Page:
        async def wait_for_function(self, script, *, arg, timeout):
            assert arg["rpc"] == "maseQ"
            return Handle()

    response = SimpleNamespace(
        url="https://flow.google.com/data/batchexecute?rpcids=maseQ&rt=c",
        request=SimpleNamespace(frame=SimpleNamespace(page=Page())),
    )

    async def cdp_read(_response):
        raise RuntimeError("CDP body unavailable")

    assert asyncio.run(_upload_text_with_browser_fallback(cdp_read, response)) == body


@pytest.mark.parametrize("rpcid", ["MZZa6b", "YhhmEf", "eb1hJf", "nprQif"])
@pytest.mark.parametrize("cdp_body", [None, "unparseable partial body"])
def test_submit_reply_uses_browser_fetch_when_cdp_body_is_unavailable(rpcid, cdp_body):
    body = ")]}'\n" + json.dumps([["wrb.fr", rpcid, "[]", None, None, None, "generic"]])

    class Handle:
        async def json_value(self):
            return body

    class Page:
        async def wait_for_function(self, script, *, arg, timeout):
            assert arg["url"].endswith(f"rpcids={rpcid}")
            assert arg["bucket"] == "__flowAdapterSubmitReplies"
            assert timeout == 10_000
            return Handle()

    response = SimpleNamespace(
        url=f"https://flow.google.com/_/AiSandboxAngularFrontend/data/batchexecute?rpcids={rpcid}",
        request=SimpleNamespace(frame=SimpleNamespace(page=Page())),
    )

    async def cdp_read(_response):
        if cdp_body is None:
            raise RuntimeError("CDP body unavailable")
        return cdp_body

    assert asyncio.run(_upload_text_with_browser_fallback(cdp_read, response)) == body


@pytest.mark.parametrize("rpcid", ["jwpduf", "as29s"])
@pytest.mark.parametrize("cdp_body", [None, "unparseable partial body"])
def test_status_reply_uses_browser_fetch_when_cdp_body_is_unavailable(rpcid, cdp_body):
    body = ")]}'\n" + json.dumps([["wrb.fr", rpcid, "[]", None, None, None, "generic"]])

    class Handle:
        async def json_value(self):
            return body

    class Page:
        async def wait_for_function(self, script, *, arg, timeout):
            assert arg["url"].endswith(f"rpcids={rpcid}")
            assert arg["bucket"] == "__flowAdapterStatusReplies"
            assert timeout == 10_000
            return Handle()

    response = SimpleNamespace(
        url=f"https://flow.google.com/_/AiSandboxAngularFrontend/data/batchexecute?rpcids={rpcid}",
        request=SimpleNamespace(frame=SimpleNamespace(page=Page())),
    )

    async def cdp_read(_response):
        if cdp_body is None:
            raise RuntimeError("CDP body unavailable")
        return cdp_body

    assert asyncio.run(_upload_text_with_browser_fallback(cdp_read, response)) == body


def test_non_upload_response_keeps_original_cdp_error():
    response = SimpleNamespace(url="https://flow.google.com/x?rpcids=unknownRpc")

    async def cdp_read(_response):
        raise RuntimeError("original read failure")

    with pytest.raises(RuntimeError, match="original read failure"):
        asyncio.run(_upload_text_with_browser_fallback(cdp_read, response))
