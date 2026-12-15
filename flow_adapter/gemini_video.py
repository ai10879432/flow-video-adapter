from __future__ import annotations

import base64
import binascii
import io
import logging
import math
import mimetypes
import re
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import requests


MAX_IMAGE_BYTES = 20 * 1024 * 1024
MAX_REFERENCE_IMAGES = 7
OMNI_1_2_END_FRAME_MAX_SECONDS = 10
COMPACT_INLINE_IMAGE_THRESHOLD_BYTES = 350 * 1024
COMPACT_INLINE_IMAGE_MAX_EDGE = 1920
COMPACT_INLINE_IMAGE_JPEG_QUALITY = 90

SUPPORTED_VIDEO_MODELS = ("omni-flash", "omni-1.2-flash")
OFFICIAL_VEO_MODEL_ALIASES = (
    "gemini-omni-1.2-flash",
    "gemini-omni-1.1-flash",
    "veo-3.1-fast-generate-preview",
    "veo-3.1-generate-preview",
    "veo-3.0-fast-generate-001",
    "veo-3.0-generate-001",
    "veo-2.0-generate-001",
)
DEFAULT_VIDEO_MODEL = "omni-1.2-flash"
_VIDEO_MODEL_ALIASES = {
    "omni-flash": "omni-flash",
    "flow-omni": "omni-flash",
    "flow-omni-flash": "omni-flash",
    "omni": "omni-flash",
    "flash": "omni-flash",
    "omni-1.1-flash": "omni-flash",
    "veo-2.0-generate-001": "omni-flash",
    "veo-2": "omni-flash",
    "omni-1.2-flash": "omni-1.2-flash",
    "omni-1-2-flash": "omni-1.2-flash",
    "gemini-omni-1.2-flash": "omni-1.2-flash",
    "gemini-omni-1-2-flash": "omni-1.2-flash",
    "gemini-omni-1.1-flash": "omni-1.2-flash",
    "gemini-omni-1-1-flash": "omni-1.2-flash",
    "omni-1.2": "omni-1.2-flash",
    "omni-1-2": "omni-1.2-flash",
    "flow-omni-1.2": "omni-1.2-flash",
    "flow-omni-1.2-flash": "omni-1.2-flash",
    "veo-3.1-fast-generate-preview": "omni-1.2-flash",
    "veo-3.1-generate-preview": "omni-1.2-flash",
    "veo-3.1-fast": "omni-1.2-flash",
    "veo-3.1-lite": "omni-1.2-flash",
    "veo-3.1-quality": "omni-1.2-flash",
    "veo-3.1": "omni-1.2-flash",
    "veo-3.0-fast-generate-001": "omni-1.2-flash",
    "veo-3.0-generate-001": "omni-1.2-flash",
    "veo-3": "omni-1.2-flash",
    "veo-fast": "omni-1.2-flash",
    "veo-lite": "omni-1.2-flash",
}


class EndpointModelMismatchError(ValueError):
    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code

_MODE_ALIASES = {
    "t2v": "t2v",
    "text-to-video": "t2v",
    "text_to_video": "t2v",
    "i2v": "i2v",
    "frames": "i2v",
    "frame": "i2v",
    "image-to-video": "i2v",
    "image_to_video": "i2v",
    "first-last": "i2v",
    "first_last": "i2v",
    "r2v": "r2v",
    "ingredients": "r2v",
    "ingredient": "r2v",
    "reference-to-video": "r2v",
    "reference_to_video": "r2v",
}

_ALLOWED_REFERENCE_TYPES = {
    "asset",
    "style",
    "subject",
    "reference_type_asset",
    "reference_type_style",
    "reference_type_subject",
}

_MIME_EXTENSIONS = {
    "image/jpeg": ".jpg",
    "image/jpg": ".jpg",
    "image/png": ".png",
    "image/webp": ".webp",
    "image/gif": ".gif",
}

_REDACT_IMAGE_KEYS = frozenset(
    {
        "image",
        "input_image",
        "input_reference",
        "firstFrame",
        "first_frame",
        "first_frame_image",
        "startImage",
        "start_image",
        "lastFrame",
        "last_frame",
        "last_frame_image",
        "image_tail",
        "endImage",
        "end_image",
        "images",
        "reference_images",
        "referenceImages",
    }
)


def is_video_model(raw: Any) -> bool:
    if raw is None:
        return False
    text = str(raw).strip()
    if text.lower().startswith("models/"):
        text = text[7:].strip()
    key = text.lower().replace("_", "-").replace(" ", "-")
    return key in _VIDEO_MODEL_ALIASES


def normalize_video_model(raw: Any) -> str:
    if raw is None or str(raw).strip() == "":
        return DEFAULT_VIDEO_MODEL
    text = str(raw).strip()
    if text.lower().startswith("models/"):
        text = text[7:].strip()
    key = text.lower().replace("_", "-").replace(" ", "-")
    if key not in _VIDEO_MODEL_ALIASES:
        from .gemini_image import is_image_model

        if is_image_model(raw):
            raise EndpointModelMismatchError(
                "video_submit_model_not_video",
                f"model {raw!r} is an image generation model; use /v1/images/generations or :generateContent",
            )
        raise EndpointModelMismatchError(
            "video_submit_model_not_video",
            f"unsupported model {raw!r}; choose omni-flash, omni-1.2-flash, or official Veo aliases",
        )
    return _VIDEO_MODEL_ALIASES[key]


def _parse_flexible_seconds(raw_duration: Any) -> int | None:
    if raw_duration is None or raw_duration == "":
        return None
    if isinstance(raw_duration, bool):
        raise EndpointModelMismatchError("video_duration_invalid", "duration must be a valid number of seconds")
    if isinstance(raw_duration, (int, float)):
        if raw_duration == -1:
            raise EndpointModelMismatchError(
                "video_duration_auto_unsupported",
                "auto duration (-1) is not supported; omit duration/seconds or specify positive seconds",
            )
        if raw_duration <= 0:
            raise EndpointModelMismatchError("video_duration_invalid", "duration must be positive")
        return int(math.ceil(raw_duration))
    if isinstance(raw_duration, str):
        clean = raw_duration.strip().lower()
        if not clean:
            return None
        if clean in {"auto", "-1"}:
            raise EndpointModelMismatchError(
                "video_duration_auto_unsupported",
                f"auto duration ({raw_duration!r}) is not supported; omit duration/seconds or specify positive seconds",
            )
        m = re.fullmatch(r"([+-]?\d+(?:\.\d+)?)\s*(?:s|sec|secs|second|seconds|秒)?", clean)
        if not m:
            raise EndpointModelMismatchError("video_duration_invalid", "duration must be an integer number of seconds")
        val = float(m.group(1))
        if val <= 0:
            raise EndpointModelMismatchError("video_duration_invalid", "duration must be positive")
        return int(math.ceil(val))
    raise EndpointModelMismatchError("video_duration_invalid", "duration must be an integer number of seconds")


def validate_video_duration(
    model: str, raw_duration: Any, *, end_frame: bool = False
) -> int | None:
    seconds = _parse_flexible_seconds(raw_duration)
    if seconds is None:
        return None
    if model == "omni-1.2-flash":
        if not (3 <= seconds <= 15):
            raise EndpointModelMismatchError(
                "video_duration_no_supplier",
                "duration for omni-1.2-flash must be an integer from 3 to 15 seconds",
            )
        if end_frame and seconds > OMNI_1_2_END_FRAME_MAX_SECONDS:
            raise EndpointModelMismatchError(
                "video_duration_no_supplier",
                f"duration for omni-1.2-flash with lastFrame must be an integer from 3 to "
                f"{OMNI_1_2_END_FRAME_MAX_SECONDS} seconds",
            )
    else:
        if seconds not in (4, 6, 8, 10):
            raise EndpointModelMismatchError(
                "video_duration_no_supplier",
                "duration for omni-flash must be 4, 6, 8, or 10 seconds",
            )
    return seconds


def _extension_from_magic(data: bytes) -> str | None:
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return ".png"
    if data[:3] == b"\xff\xd8\xff":
        return ".jpg"
    if len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return ".webp"
    if data[:6] in (b"GIF87a", b"GIF89a"):
        return ".gif"
    return None


def _extension_from_mime(mime_type: str | None) -> str | None:
    if not mime_type:
        return None
    clean = mime_type.split(";", 1)[0].strip().lower()
    if clean in _MIME_EXTENSIONS:
        return _MIME_EXTENSIONS[clean]
    guessed = mimetypes.guess_extension(clean)
    if guessed in {".jpe", ".jfif"}:
        return ".jpg"
    return guessed


def _extract_image_spec(value: Any, *, field_name: str, allow_ref_wrapper: bool = False) -> tuple[str, str | None, bool]:
    """Return ``(payload_or_url, mime_type, is_remote_url)`` or raise ``ValueError``."""
    current = value
    if allow_ref_wrapper and isinstance(current, dict) and "image" in current:
        ref_type = current.get("referenceType")
        if ref_type is None:
            ref_type = current.get("reference_type")
        if ref_type is not None and str(ref_type).strip() != "":
            normalized_rt = str(ref_type).strip().lower().replace("-", "_")
            if normalized_rt not in _ALLOWED_REFERENCE_TYPES:
                raise ValueError(
                    f"{field_name}.referenceType must be 'asset' or 'style', got {ref_type!r}"
                )
        current = current.get("image")

    mime_type: str | None = None
    raw_str: Any = None

    if isinstance(current, dict):
        inline = current.get("inlineData")
        if inline is None:
            inline = current.get("inline_data")
        if isinstance(inline, dict):
            current = inline

        mime_raw = current.get("mimeType") or current.get("mime_type")
        if isinstance(mime_raw, str) and mime_raw.strip():
            mime_type = mime_raw.strip()

        for b64_key in (
            "bytesBase64Encoded",
            "bytes_base64_encoded",
            "imageBytes",
            "image_bytes",
            "b64_json",
            "data",
        ):
            candidate = current.get(b64_key)
            if isinstance(candidate, str) and candidate.strip():
                raw_str = candidate.strip()
                break

        if raw_str is None:
            for url_key in ("url", "uri", "fileUri", "file_uri", "gcsUri", "gcs_uri", "image_url"):
                candidate = current.get(url_key)
                if isinstance(candidate, dict):
                    candidate = candidate.get("url") or candidate.get("uri")
                if isinstance(candidate, str) and candidate.strip():
                    raw_str = candidate.strip()
                    break
    elif isinstance(current, str) and current.strip():
        raw_str = current.strip()

    if not isinstance(raw_str, str) or not raw_str:
        raise ValueError(
            f"{field_name} must provide a valid image (bytesBase64Encoded, inlineData, data URL, or http(s) URL)"
        )

    parsed = urlparse(raw_str)
    scheme = parsed.scheme.lower()
    if scheme in {"http", "https"}:
        return raw_str, mime_type, True
    if scheme == "gs":
        raise ValueError(
            f"{field_name} uses unsupported gs:// URI; provide bytesBase64Encoded, data URL, or http(s) URL"
        )
    if raw_str.lower().startswith("data:"):
        if "," not in raw_str:
            raise ValueError(f"{field_name} has invalid data URL format")
        header, encoded = raw_str.split(",", 1)
        header_mime = header[5:].split(";", 1)[0].strip()
        if header_mime:
            mime_type = header_mime
        raw_str = encoded

    compact = re.sub(r"\s+", "", raw_str)
    if not compact:
        raise ValueError(f"{field_name} base64 image data is empty")
    try:
        decoded = base64.b64decode(compact, validate=True)
    except (binascii.Error, ValueError) as exc:
        raise ValueError(f"{field_name} has invalid base64 image encoding") from exc
    if not decoded:
        raise ValueError(f"{field_name} decoded image is empty")
    if len(decoded) > MAX_IMAGE_BYTES:
        raise ValueError(f"{field_name} exceeds 20 MB")
    return compact, mime_type, False


def validate_image_input(value: Any, *, field_name: str, allow_ref_wrapper: bool = False) -> None:
    _extract_image_spec(value, field_name=field_name, allow_ref_wrapper=allow_ref_wrapper)


def _normalize_flow_upload_image_bytes(
    data: bytes,
    orig_suffix: str,
    *,
    field_name: str,
) -> tuple[bytes, str]:
    """Ensure every image uploaded to Google Flow is a compact, valid PNG or JPEG.

    - Flow's web `<input type="file">` silently ignores `.webp`, `.gif`, `.bmp`, and `.tiff`
      without firing the `maseQ` upload RPC.
    - Small (`<= 350 KB`, `<= 1920px`) native PNG and JPEG buffers pass through untouched,
      preserving exact bytes and `AssetCache` SHA-256 hashes.
    - Oversized (`> 350 KB` or `> 1920px`) opaque PNG/JPEG/WebP buffers are downscaled to at
      most `1920px` on the longest edge and encoded to deterministic high-quality JPEG
      (`quality=90`), cutting 1.2MB+ PNG payloads by ~80-88% so gateway/tunnel dispatch and
      browser `maseQ` uploads complete in sub-second / few-second time. Genuine transparent
      images remain PNG.
    """
    from PIL import Image, ImageOps, UnidentifiedImageError

    magic = _extension_from_magic(data)
    if magic in {".png", ".jpg"} and len(data) <= COMPACT_INLINE_IMAGE_THRESHOLD_BYTES:
        try:
            with Image.open(io.BytesIO(data)) as header_img:
                if max(header_img.size) <= COMPACT_INLINE_IMAGE_MAX_EDGE:
                    return data, magic
        except Exception:
            return data, magic

    try:
        with Image.open(io.BytesIO(data)) as img:
            if getattr(img, "is_animated", False):
                img.seek(0)
            frame = ImageOps.exif_transpose(img)
            orig_size = frame.size
            max_edge = max(orig_size)
            resized = False
            if max_edge > COMPACT_INLINE_IMAGE_MAX_EDGE:
                scale = COMPACT_INLINE_IMAGE_MAX_EDGE / float(max_edge)
                new_w = max(1, int(round(orig_size[0] * scale)))
                new_h = max(1, int(round(orig_size[1] * scale)))
                frame = frame.resize((new_w, new_h), Image.Resampling.LANCZOS)
                resized = True

            has_transparency = False
            rgba_frame = None
            if frame.mode in {"RGBA", "LA"} or (
                frame.mode == "P" and "transparency" in frame.info
            ):
                rgba_frame = frame.convert("RGBA")
                alpha_min, _ = rgba_frame.getchannel("A").getextrema()
                has_transparency = alpha_min < 255

            oversized = len(data) > COMPACT_INLINE_IMAGE_THRESHOLD_BYTES or resized
            out = io.BytesIO()
            if has_transparency and rgba_frame is not None:
                rgba_frame.save(out, format="PNG", compress_level=6, optimize=True)
                out_bytes = out.getvalue()
                out_ext = ".png"
            elif not oversized:
                lossless = frame if frame.mode in {"RGB", "L"} else frame.convert("RGB")
                lossless.save(out, format="PNG", compress_level=6)
                out_bytes = out.getvalue()
                out_ext = ".png"
            else:
                rgb_frame = frame if frame.mode == "RGB" else frame.convert("RGB")
                rgb_frame.save(
                    out,
                    format="JPEG",
                    quality=COMPACT_INLINE_IMAGE_JPEG_QUALITY,
                    optimize=True,
                )
                out_bytes = out.getvalue()
                out_ext = ".jpg"
    except (UnidentifiedImageError, OSError, ValueError) as exc:
        raise ValueError(
            f"{field_name} could not be decoded as a supported image ({orig_suffix}): {exc}"
        ) from exc

    if magic in {".png", ".jpg"} and not resized and len(out_bytes) >= len(data):
        return data, magic

    logging.info(
        "flow.image_input.compacted field=%s orig_ext=%s out_ext=%s orig_bytes=%s out_bytes=%s",
        field_name,
        magic or orig_suffix,
        out_ext,
        len(data),
        len(out_bytes),
    )
    return out_bytes, out_ext


def _transcode_non_png_jpeg_to_png(
    data: bytes,
    orig_suffix: str,
    *,
    field_name: str,
) -> tuple[bytes, str]:
    return _normalize_flow_upload_image_bytes(data, orig_suffix, field_name=field_name)


def _compact_inline_image_spec(
    value: Any,
    *,
    field_name: str,
    allow_ref_wrapper: bool = False,
) -> Any:
    """Validate and deterministically compact oversized inline Base64 images before Hub dispatch."""
    payload, mime_type, is_remote = _extract_image_spec(
        value, field_name=field_name, allow_ref_wrapper=allow_ref_wrapper
    )
    if is_remote:
        return value
    raw_bytes = base64.b64decode(payload, validate=True)
    orig_ext = _extension_from_magic(raw_bytes) or _extension_from_mime(mime_type) or ".png"
    out_bytes, out_ext = _normalize_flow_upload_image_bytes(
        raw_bytes, orig_ext, field_name=field_name
    )
    if out_bytes is raw_bytes:
        return value

    out_mime = "image/png" if out_ext == ".png" else "image/jpeg"
    out_b64 = base64.b64encode(out_bytes).decode("ascii")
    if allow_ref_wrapper and isinstance(value, dict) and "image" in value:
        wrapped = dict(value)
        wrapped["image"] = {"bytesBase64Encoded": out_b64, "mimeType": out_mime}
        return wrapped
    if isinstance(value, dict):
        if "inlineData" in value or "inline_data" in value:
            key = "inlineData" if "inlineData" in value else "inline_data"
            return {key: {"data": out_b64, "mimeType": out_mime}}
        return {"bytesBase64Encoded": out_b64, "mimeType": out_mime}
    return f"data:{out_mime};base64,{out_b64}"


def decode_image_input(
    value: Any,
    target: Path,
    *,
    field_name: str = "image",
    allow_ref_wrapper: bool = True,
) -> Path:
    payload, mime_type, is_remote = _extract_image_spec(
        value, field_name=field_name, allow_ref_wrapper=allow_ref_wrapper
    )
    if is_remote:
        parsed = urlparse(payload)
        with requests.get(payload, stream=True, timeout=60) as response:
            response.raise_for_status()
            content_type = response.headers.get("content-type", "").split(";", 1)[0].strip()
            chunks: list[bytes] = []
            total = 0
            for chunk in response.iter_content(64 * 1024):
                total += len(chunk)
                if total > MAX_IMAGE_BYTES:
                    raise ValueError(f"{field_name} exceeds 20 MB")
                chunks.append(chunk)
            data = b"".join(chunks)
        if not data:
            raise ValueError(f"{field_name} downloaded 0 bytes")
        suffix = (
            _extension_from_magic(data)
            or _extension_from_mime(content_type or mime_type)
            or Path(parsed.path).suffix
            or ".png"
        )
    else:
        data = base64.b64decode(payload, validate=True)
        suffix = _extension_from_magic(data) or _extension_from_mime(mime_type) or ".png"

    data, suffix = _transcode_non_png_jpeg_to_png(data, suffix, field_name=field_name)
    final = target.with_suffix(suffix[:8])
    final.write_bytes(data)
    return final


def _pick_single_slot(
    sources: list[tuple[str, dict[str, Any], tuple[str, ...]]],
    *,
    slot_label: str,
) -> Any:
    found: list[tuple[str, Any]] = []
    for scope_name, mapping, keys in sources:
        for key in keys:
            if key in mapping and mapping[key] is not None:
                found.append((f"{scope_name}.{key}" if scope_name else key, mapping[key]))
    if len(found) > 1:
        names = ", ".join(name for name, _ in found)
        raise ValueError(f"conflicting {slot_label} fields provided ({names}); specify only one")
    return found[0][1] if found else None


def _first_param(mappings: list[dict[str, Any]], keys: tuple[str, ...]) -> Any:
    for mapping in mappings:
        for key in keys:
            if key in mapping and mapping[key] is not None and mapping[key] != "":
                return mapping[key]
    return None


def normalize_video_request(
    body: dict[str, Any], *, model_override: str | None = None
) -> dict[str, Any]:
    """Validate and normalize Gemini official, OpenAI Video, a6api, or Grok video payloads."""
    if not isinstance(body, dict):
        raise ValueError("request body must be JSON or multipart/form-data")

    instance: dict[str, Any] = {}
    if "instances" in body and body["instances"] is not None:
        instances = body["instances"]
        if not isinstance(instances, list) or len(instances) != 1 or not isinstance(instances[0], dict):
            raise ValueError("instances must be a list containing exactly one object")
        instance = instances[0]

    parameters: dict[str, Any] = {}
    if "parameters" in body and body["parameters"] is not None:
        if not isinstance(body["parameters"], dict):
            raise ValueError("parameters must be an object")
        parameters = body["parameters"]

    config: dict[str, Any] = {}
    if "config" in body and body["config"] is not None:
        if not isinstance(body["config"], dict):
            raise ValueError("config must be an object")
        config = body["config"]

    metadata: dict[str, Any] = {}
    if "metadata" in body and body["metadata"] is not None:
        if not isinstance(body["metadata"], dict):
            raise ValueError("metadata must be an object")
        metadata = body["metadata"]

    param_scopes = [instance, parameters, config, metadata, body]

    prompt_raw = instance.get("prompt") if "prompt" in instance else body.get("prompt")
    prompt = str(prompt_raw).strip() if isinstance(prompt_raw, str) else ""
    if not prompt:
        raise ValueError("prompt is required")

    neg_prompt = _first_param(param_scopes, ("negativePrompt", "negative_prompt"))
    if isinstance(neg_prompt, str) and neg_prompt.strip():
        prompt = f"{prompt}\nAvoid: {neg_prompt.strip()}"

    raw_model = (
        model_override
        if model_override is not None and str(model_override).strip() != ""
        else _first_param([body, parameters, config], ("model",))
    )
    normalized_model = normalize_video_model(raw_model)
    requested_model = str(raw_model).strip() if raw_model is not None and str(raw_model).strip() else normalized_model

    first_keys = (
        "image",
        "input_image",
        "input_reference",
        "firstFrame",
        "first_frame",
        "first_frame_image",
        "startImage",
        "start_image",
    )
    last_keys = (
        "lastFrame",
        "last_frame",
        "last_frame_image",
        "image_tail",
        "endImage",
        "end_image",
    )
    first_frame = _pick_single_slot(
        [
            ("instances[0]", instance, first_keys),
            ("parameters", parameters, first_keys[1:]),
            ("config", config, first_keys[1:]),
            ("", body, first_keys),
        ],
        slot_label="first frame (image)",
    )
    last_frame = _pick_single_slot(
        [
            ("instances[0]", instance, last_keys),
            ("parameters", parameters, last_keys),
            ("config", config, last_keys),
            ("", body, last_keys),
        ],
        slot_label="lastFrame",
    )

    ref_images: list[Any] = []
    for scope_name, mapping, keys in (
        ("instances[0]", instance, ("referenceImages", "reference_images")),
        ("parameters", parameters, ("referenceImages", "reference_images")),
        ("config", config, ("referenceImages", "reference_images")),
        ("", body, ("referenceImages", "reference_images", "images")),
    ):
        for key in keys:
            if key not in mapping or mapping[key] is None:
                continue
            val = mapping[key]
            label = f"{scope_name}.{key}" if scope_name else key
            if not isinstance(val, list):
                raise ValueError(f"{label} must be a list")
            ref_images.extend(val)

    # Reject unsupported input_video explicitly per a6api contract
    for vid_key in ("video", "video_url", "input_video", "reference_video", "reference_videos"):
        if body.get(vid_key):
            raise EndpointModelMismatchError(
                "video_spec_unrecognized",
                f"{vid_key} input is not supported by Flow video models",
            )

    explicit_mode_raw = _first_param(
        [parameters, config, body], ("mode", "generationMode", "generation_mode")
    )
    explicit_mode: str | None = None
    if explicit_mode_raw is not None:
        mode_key = str(explicit_mode_raw).strip().lower()
        if mode_key in {"720p", "360p"} and _first_param([parameters, config, metadata, body], ("resolution",)) is None:
            # In a6api, `mode` may carry resolution tier when not using t2v/i2v/r2v
            body = dict(body, resolution=mode_key)
        elif mode_key not in _MODE_ALIASES:
            raise EndpointModelMismatchError(
                "video_spec_unrecognized",
                f"unsupported mode {explicit_mode_raw!r}; choose 'frames' ('i2v'), 'ingredients' ('r2v'), or 't2v'",
            )
        else:
            explicit_mode = _MODE_ALIASES[mode_key]

    if (first_frame is not None or last_frame is not None) and ref_images:
        raise ValueError("frames mode (image/lastFrame) cannot be combined with referenceImages")
    if last_frame is not None and first_frame is None:
        raise ValueError("image (first frame) is required when lastFrame is provided")

    if explicit_mode == "i2v" and first_frame is None:
        raise ValueError("image (first frame) is required for frames mode")
    if explicit_mode == "r2v" and not ref_images:
        raise ValueError("referenceImages is required for ingredients mode")
    if explicit_mode == "t2v" and (first_frame is not None or last_frame is not None or ref_images):
        raise ValueError("t2v mode must not include image, lastFrame, or referenceImages")

    already_compacted = bool(body.get("_cluster_dispatched"))
    if first_frame is not None:
        resolved_mode = "i2v"
        if already_compacted:
            validate_image_input(first_frame, field_name="image", allow_ref_wrapper=False)
        else:
            first_frame = _compact_inline_image_spec(
                first_frame, field_name="image", allow_ref_wrapper=False
            )
        if last_frame is not None:
            if already_compacted:
                validate_image_input(last_frame, field_name="lastFrame", allow_ref_wrapper=False)
            else:
                last_frame = _compact_inline_image_spec(
                    last_frame, field_name="lastFrame", allow_ref_wrapper=False
                )
    elif ref_images:
        resolved_mode = "r2v"
        if len(ref_images) > MAX_REFERENCE_IMAGES:
            raise ValueError(f"at most {MAX_REFERENCE_IMAGES} referenceImages are supported")
        compacted_refs: list[Any] = []
        for idx, item in enumerate(ref_images):
            if already_compacted:
                validate_image_input(
                    item, field_name=f"referenceImages[{idx}]", allow_ref_wrapper=True
                )
                compacted_refs.append(item)
            else:
                compacted_refs.append(
                    _compact_inline_image_spec(
                        item, field_name=f"referenceImages[{idx}]", allow_ref_wrapper=True
                    )
                )
        ref_images = compacted_refs
    else:
        resolved_mode = explicit_mode or "t2v"

    # Parse `size` (OpenAI / a6api e.g. "1280x720", "720x1280", "640x360", "360x640")
    raw_size = _first_param(param_scopes, ("size",))
    size_aspect: str | None = None
    size_resolution: str | None = None
    if raw_size is not None and str(raw_size).strip() != "":
        size_clean = str(raw_size).strip().lower().replace("×", "x")
        size_table = {
            "1280x720": ("16:9", "720p"),
            "720x1280": ("9:16", "720p"),
            "640x360": ("16:9", "360p"),
            "360x640": ("9:16", "360p"),
            "16:9": ("16:9", None),
            "9:16": ("9:16", None),
        }
        if size_clean not in size_table:
            raise EndpointModelMismatchError(
                "video_spec_not_offered",
                f"unsupported video size {raw_size!r}; supported sizes: 1280x720, 720x1280, 640x360, 360x640",
            )
        size_aspect, size_resolution = size_table[size_clean]

    raw_resolution = _first_param([parameters, config, metadata, body], ("resolution",))
    resolution: str | None = size_resolution
    if raw_resolution is not None:
        res_clean = str(raw_resolution).strip().lower()
        if res_clean not in ("360p", "720p"):
            raise EndpointModelMismatchError("video_spec_not_offered", "resolution must be 360p or 720p")
        resolution = res_clean

    raw_aspect = _first_param(
        param_scopes, ("aspectRatio", "aspect_ratio", "aspect", "orientation")
    )
    aspect_ratio = size_aspect or "16:9"
    if raw_aspect is not None:
        aspect_clean = str(raw_aspect).strip().lower()
        if aspect_clean == "landscape":
            aspect_ratio = "16:9"
        elif aspect_clean == "portrait":
            aspect_ratio = "9:16"
        elif aspect_clean in ("16:9", "9:16"):
            aspect_ratio = aspect_clean
        else:
            raise EndpointModelMismatchError("video_spec_unrecognized", "aspectRatio must be '16:9' or '9:16'")

    raw_sample_count = _first_param(
        [parameters, config, body],
        ("sampleCount", "sample_count", "numberOfVideos", "number_of_videos", "n"),
    )
    if raw_sample_count is not None:
        if isinstance(raw_sample_count, bool):
            raise ValueError("sampleCount must be 1")
        try:
            sample_count = int(raw_sample_count)
        except (TypeError, ValueError) as exc:
            raise ValueError("sampleCount must be 1") from exc
        if sample_count != 1:
            raise ValueError("sampleCount must be 1")

    raw_duration = _first_param(
        param_scopes, ("durationSeconds", "duration_seconds", "duration", "seconds")
    )
    normalized_duration = validate_video_duration(
        normalized_model, raw_duration, end_frame=(last_frame is not None)
    )

    normalized: dict[str, Any] = {
        "model": normalized_model,
        "requested_model": requested_model,
        "prompt": prompt,
        "mode": resolved_mode,
        "aspect_ratio": aspect_ratio,
    }
    if normalized_duration is not None:
        normalized["duration"] = normalized_duration
    if resolution is not None:
        normalized["resolution"] = resolution
    if first_frame is not None:
        normalized["image"] = first_frame
    if last_frame is not None:
        normalized["lastFrame"] = last_frame
    if ref_images:
        normalized["reference_images"] = ref_images
    for internal_key in ("_reassignments", "_reassigned_from"):
        if internal_key in body:
            normalized[internal_key] = body[internal_key]
    return normalized


def parse_flask_request_payload(req: Any) -> tuple[dict[str, Any] | None, list[str]]:
    """Extract a unified dict + uploaded data-URL images from JSON or multipart/form-data."""
    import json as _json

    ctype = (req.headers.get("Content-Type") or "").lower()
    if "multipart/form-data" in ctype:
        body: dict[str, Any] = {}
        for key in req.form.keys():
            vals = req.form.getlist(key)
            val = vals[0] if len(vals) == 1 else vals
            if isinstance(val, str) and val.strip().startswith(("{", "[")):
                try:
                    body[key] = _json.loads(val)
                    continue
                except Exception:
                    pass
            body[key] = val

        extra_images: list[str] = []
        for field_key in req.files.keys():
            for storage in req.files.getlist(field_key):
                raw = storage.read()
                if not raw:
                    continue
                mime = storage.mimetype or _MIME_EXTENSIONS.get(Path(storage.filename or "").suffix.lower(), "image/png")
                if not mime.startswith("image/"):
                    mime = "image/png"
                data_url = f"data:{mime};base64,{base64.b64encode(raw).decode('ascii')}"
                clean_key = field_key.rstrip("[]")
                if clean_key in {"last_frame_image", "lastFrame", "last_frame", "end_image", "image_tail"}:
                    body["lastFrame"] = data_url
                elif clean_key in {"first_frame_image", "firstFrame", "first_frame", "start_image", "input_reference", "input_image"}:
                    body["image"] = data_url
                elif clean_key == "image" and "image" not in body and not extra_images:
                    body["image"] = data_url
                else:
                    extra_images.append(data_url)
        return body, extra_images

    parsed = req.get_json(silent=True)
    return (parsed if isinstance(parsed, dict) else None), []


def video_size_string(aspect_ratio: str | None, resolution: str | None) -> str:
    ar = aspect_ratio or "16:9"
    res = (resolution or "720p").lower()
    if res == "360p":
        return "360x640" if ar == "9:16" else "640x360"
    return "720x1280" if ar == "9:16" else "1280x720"


def format_video_task_payload(
    *,
    job_id: str,
    raw_status: str,
    progress: int,
    created_at: int,
    updated_at: int | None,
    req_meta: dict[str, Any] | None,
    base_url: str,
    openai_style: bool = True,
    error_obj: dict[str, Any] | None = None,
    cache_ttl_seconds: int = 86400,
) -> dict[str, Any]:
    """Build a unified response compatible with OpenAI `/v1/videos`, `a6api`, and Grok/Sub2API."""
    req = req_meta or {}
    model = str(req.get("requested_model") or req.get("model") or DEFAULT_VIDEO_MODEL)
    duration_int = int(req.get("duration") or 8)
    ar = str(req.get("aspect_ratio") or "16:9")
    res = str(req.get("resolution") or "720p")
    size_str = video_size_string(ar, res)

    if openai_style:
        if raw_status in {"done", "completed", "succeeded"}:
            status_out = "completed"
        elif raw_status in {"failed", "download_failed"}:
            status_out = "failed"
        elif raw_status in {"pending", "queued"} and progress <= 0:
            status_out = "queued"
        else:
            status_out = "in_progress"
    else:
        if raw_status in {"download_pending", "download_recovering"}:
            status_out = "pending"
        elif raw_status == "download_failed":
            status_out = "failed"
        elif raw_status == "completed":
            status_out = "done"
        else:
            status_out = raw_status

    payload: dict[str, Any] = {
        "id": job_id,
        "task_id": job_id,
        "request_id": job_id,
        "object": "video",
        "model": model,
        "status": status_out,
        "progress": int(progress),
        "seconds": str(duration_int),
        "duration": duration_int,
        "resolution": str((req_meta or {}).get("resolution") or "720p"),
        "size": size_str,
        "aspect_ratio": ar,
        "created_at": int(created_at),
    }
    if raw_status in {"done", "completed", "succeeded"}:
        done_ts = int(updated_at or created_at)
        dl_url = f"{base_url}/v1/videos/{job_id}/content"
        payload["completed_at"] = done_ts
        payload["expires_at"] = done_ts + int(cache_ttl_seconds)
        payload["url"] = dl_url
        payload["video_url"] = dl_url
        payload["video"] = {
            "url": dl_url,
            "duration": duration_int,
        }
    elif raw_status in {"failed", "download_failed"}:
        payload["error"] = error_obj or {
            "message": "Video generation failed",
            "type": "server_error",
        }
    return payload


def redact_request_for_storage(request: dict[str, Any] | None) -> dict[str, Any]:
    """Return a disk-safe copy of ``request`` with image payloads omitted."""
    if not isinstance(request, dict):
        return {}
    copied: dict[str, Any] = {}
    for key, value in request.items():
        if key in _REDACT_IMAGE_KEYS:
            if isinstance(value, list):
                copied[key] = [{"omitted": True} for _ in value]
            elif value is not None:
                copied[key] = {"omitted": True}
            else:
                copied[key] = None
        elif key == "instances" and isinstance(value, list):
            copied[key] = [
                redact_request_for_storage(item) if isinstance(item, dict) else item
                for item in value
            ]
        elif key in {"parameters", "config"} and isinstance(value, dict):
            copied[key] = redact_request_for_storage(value)
        else:
            copied[key] = value
    return copied


def gemini_operation_name(model: str, job_id: str) -> str:
    clean_model = (model or "omni-flash").strip()
    if clean_model.startswith("models/"):
        clean_model = clean_model[7:]
    return f"models/{clean_model}/operations/{job_id}"


def gemini_operation_payload(
    job: Any,
    base_url: str,
    *,
    model_hint: str | None = None,
    policy_error: str | None = None,
) -> dict[str, Any]:
    model_name = (
        model_hint
        or str((job.request or {}).get("model") or "").strip()
        or "omni-flash"
    )
    op_name = gemini_operation_name(model_name, job.id)
    if job.status == "done":
        return {
            "name": op_name,
            "done": True,
            "response": {
                "@type": "type.googleapis.com/google.ai.generativelanguage.v1beta.PredictLongRunningResponse",
                "generateVideoResponse": {
                    "generatedSamples": [
                        {
                            "video": {
                                "uri": f"{base_url}/v1beta/files/{job.id}:download?alt=media",
                                "mimeType": "video/mp4",
                            }
                        }
                    ]
                },
            },
        }
    if job.status in {"failed", "download_failed"}:
        if policy_error:
            return {
                "name": op_name,
                "done": True,
                "error": {
                    "code": 7,
                    "status": "PERMISSION_DENIED",
                    "message": policy_error,
                },
            }
        return {
            "name": op_name,
            "done": True,
            "error": {
                "code": 13,
                "status": "INTERNAL",
                "message": "Video generation failed",
            },
        }
    public_status = (
        "pending"
        if job.status in {"download_pending", "download_recovering"}
        else job.status
    )
    return {
        "name": op_name,
        "done": False,
        "metadata": {
            "progress": job.progress,
            "status": public_status,
        },
    }
