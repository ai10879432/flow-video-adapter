"""Gemini official, OpenAI Images, Chat Completions, and a6api image normalization & formatting.

Maps Google Flow's web image models to their canonical official Gemini API model IDs:
  - Flow `🍌 Nano Banana 3`      <-> `gemini-nano-banana-3`
  - Flow `🍌 Nano Banana 2.1`    <-> `gemini-nano-banana-2.1`
  - Flow `🍌 Nano Banana 2 Lite` <-> `gemini-3.1-flash-lite-image`
  - Flow `🍌 Nano Banana Pro`    <-> `gemini-3-pro-image`
"""
from __future__ import annotations

import base64
import io
import struct
import time
from typing import Any

from .gemini_video import validate_image_input

SUPPORTED_IMAGE_MODELS = (
    "gemini-nano-banana-3",
    "gemini-nano-banana-2.1",
    "gemini-3.1-flash-lite-image",
    "gemini-3-pro-image",
)
DEFAULT_IMAGE_MODEL = "gemini-nano-banana-2.1"

FLOW_IMAGE_MODEL_KEYS = {
    "gemini-nano-banana-3": "nano3",
    "gemini-3-pro-image": "nano-pro",
    "gemini-3.1-flash-lite-image": "nano2-lite",
    "gemini-nano-banana-2.1": "nano2",
}

FLOW_IMAGE_MODEL_LABELS = {
    "gemini-nano-banana-3": "Nano Banana 3",
    "gemini-3-pro-image": "Nano Banana Pro",
    "gemini-3.1-flash-lite-image": "Nano Banana 2 Lite",
    "gemini-nano-banana-2.1": "Nano Banana 2.1",
}

_IMAGE_MODEL_ALIASES = {
    # Nano Banana 3 -> gemini-nano-banana-3
    "gemini-nano-banana-3": "gemini-nano-banana-3",
    "gemini-nano-banana-3-preview": "gemini-nano-banana-3",
    "gemini-nano-banana-3.0": "gemini-nano-banana-3",
    "nano-banana-3": "gemini-nano-banana-3",
    "nano-banana-3.0": "gemini-nano-banana-3",
    "nanobanana-3": "gemini-nano-banana-3",
    "nanobanana3": "gemini-nano-banana-3",
    "nano-3": "gemini-nano-banana-3",
    "nano3": "gemini-nano-banana-3",
    # Nano Banana Pro -> gemini-3-pro-image
    "gemini-3-pro-image": "gemini-3-pro-image",
    "gemini-3-pro-image-preview": "gemini-3-pro-image",
    "nano-banana-pro": "gemini-3-pro-image",
    "nanobanana-pro": "gemini-3-pro-image",
    "nano-pro": "gemini-3-pro-image",
    # Nano Banana 2 Lite -> gemini-3.1-flash-lite-image
    "gemini-3.1-flash-lite-image": "gemini-3.1-flash-lite-image",
    "gemini-3-1-flash-lite-image": "gemini-3.1-flash-lite-image",
    "gemini-3.1-flash-lite-image-preview": "gemini-3.1-flash-lite-image",
    "gemini-3-1-flash-lite-image-preview": "gemini-3.1-flash-lite-image",
    "nano-banana-2-lite": "gemini-3.1-flash-lite-image",
    "nanobanana-2-lite": "gemini-3.1-flash-lite-image",
    "nano2-lite": "gemini-3.1-flash-lite-image",
    # Nano Banana 2.1 -> gemini-nano-banana-2.1
    "gemini-nano-banana-2.1": "gemini-nano-banana-2.1",
    "gemini-nano-banana-2-1": "gemini-nano-banana-2.1",
    "nano-banana-2.1": "gemini-nano-banana-2.1",
    "nano-banana-2-1": "gemini-nano-banana-2.1",
    "nanobanana-2.1": "gemini-nano-banana-2.1",
    "nano-banana-2": "gemini-nano-banana-2.1",
    "nanobanana-2": "gemini-nano-banana-2.1",
    "nano-banana": "gemini-nano-banana-2.1",
    "nanobanana": "gemini-nano-banana-2.1",
    "nano2": "gemini-nano-banana-2.1",
    "gemini-3.1-flash-image": "gemini-nano-banana-2.1",
    "gemini-3-1-flash-image": "gemini-nano-banana-2.1",
    "gemini-3.1-flash-image-preview": "gemini-nano-banana-2.1",
    "gemini-3-1-flash-image-preview": "gemini-nano-banana-2.1",
    "gemini-2.5-flash-image": "gemini-nano-banana-2.1",
    "gemini-2-5-flash-image": "gemini-nano-banana-2.1",
    "gemini-2.5-flash-image-preview": "gemini-nano-banana-2.1",
    "gemini-2-5-flash-image-preview": "gemini-nano-banana-2.1",
}

SUPPORTED_IMAGE_ASPECTS = (
    "1:1",
    "16:9",
    "9:16",
    "4:3",
    "3:4",
    "3:2",
    "2:3",
    "5:4",
    "4:5",
    "21:9",
    "4:1",
    "1:4",
    "8:1",
    "1:8",
)

_EXTENDED_ASPECTS = frozenset({"4:1", "1:4", "8:1", "1:8"})
EXTENDED_ASPECT_IMAGE_MODELS = frozenset({"gemini-nano-banana-3", "gemini-nano-banana-2.1"})

SUPPORTED_IMAGE_SIZES = ("1K", "2K")
IMAGE_SIZE_SUPPORTED_MODELS = frozenset({"gemini-nano-banana-3"})

SUPPORTED_THINKING_LEVELS = ("low", "medium", "high")
THINKING_LEVEL_SUPPORTED_MODELS = frozenset({"gemini-nano-banana-3"})
_THINKING_LEVEL_ALIASES = {
    "low": "low",
    "minimal": "low",
    "medium": "medium",
    "med": "medium",
    "balanced": "medium",
    "high": "high",
}

# Live-measured Flow per-model reference-image caps (upstream #1922):
# Flow silently truncates extra reference attachments beyond each model's cap,
# so we reject excess references upfront with HTTP 400.
IMAGE_MODEL_MAX_REFERENCES: dict[str, int] = {
    "gemini-nano-banana-3": 14,
    "gemini-nano-banana-2.1": 10,
    "gemini-3-pro-image": 10,
    "gemini-3.1-flash-lite-image": 3,
}
DEFAULT_MAX_IMAGE_REFERENCES = 10

_SIZE_TO_ASPECT = {
    "1024x1024": "1:1",
    "512x512": "1:1",
    "2048x2048": "1:1",
    "4096x4096": "1:1",
    "1792x1024": "16:9",
    "1280x720": "16:9",
    "1920x1080": "16:9",
    "1024x1792": "9:16",
    "720x1280": "9:16",
    "1080x1920": "9:16",
    "1536x1024": "3:2",
    "1024x1536": "2:3",
    "1024x768": "4:3",
    "768x1024": "3:4",
}


IMAGE_MAINTENANCE_MESSAGE = (
    "图片生成接口维护中，暂不可用 (Image generation service is currently under maintenance)"
)
IMAGE_MAINTENANCE_CODE = "image_generation_maintenance"

_EXTRA_IMAGE_MODEL_PREFIXES = (
    "imagen",
    "dall-e",
    "dalle",
    "gpt-image",
    "grok-imagine",
    "grok-2-image",
    "flux-",
    "midjourney",
    "stable-diffusion",
    "sdxl",
)


def is_image_model(raw: Any) -> bool:
    if raw is None:
        return False
    text = str(raw).strip()
    if text.lower().startswith("models/"):
        text = text[7:].strip()
    key = text.lower().replace("_", "-").replace(" ", "-")
    return key in _IMAGE_MODEL_ALIASES


def is_image_like_model(raw: Any) -> bool:
    if is_image_model(raw):
        return True
    if raw is None:
        return False
    text = str(raw).strip()
    if not text:
        return False
    if text.lower().startswith("models/"):
        text = text[7:].strip()
    key = text.lower().replace("_", "-").replace(" ", "-")
    from .gemini_video import is_video_model

    if is_video_model(key):
        return False
    if "banana" in key or key.endswith(("-image", "-image-preview")):
        return True
    return any(key == p.rstrip("-") or key.startswith(p) for p in _EXTRA_IMAGE_MODEL_PREFIXES)


def normalize_image_model(raw: Any) -> str:
    if raw is None or str(raw).strip() == "":
        return DEFAULT_IMAGE_MODEL
    text = str(raw).strip()
    if text.lower().startswith("models/"):
        text = text[7:].strip()
    key = text.lower().replace("_", "-").replace(" ", "-")
    if key not in _IMAGE_MODEL_ALIASES:
        raise ValueError(
            f"unsupported image model {raw!r}; supported official Gemini image models: "
            f"{', '.join(SUPPORTED_IMAGE_MODELS)}"
        )
    return _IMAGE_MODEL_ALIASES[key]


def _closest_aspect_from_wh(width: int, height: int) -> str:
    if width <= 0 or height <= 0:
        return "1:1"
    target = width / height
    best = "1:1"
    best_diff = float("inf")
    for candidate in ("1:1", "16:9", "9:16", "4:3", "3:4", "3:2", "2:3", "5:4", "4:5", "21:9"):
        w_str, h_str = candidate.split(":")
        ratio = int(w_str) / int(h_str)
        diff = abs(target - ratio)
        if diff < best_diff:
            best_diff = diff
            best = candidate
    return best


def normalize_image_aspect(
    raw_aspect: Any,
    raw_size: Any = None,
    *,
    model: str = DEFAULT_IMAGE_MODEL,
) -> str:
    if raw_aspect is not None and str(raw_aspect).strip() != "":
        aspect = str(raw_aspect).strip()
        lower = aspect.lower()
        if lower in {"square"}:
            aspect = "1:1"
        elif lower in {"landscape", "widescreen"}:
            aspect = "16:9"
        elif lower in {"portrait", "vertical"}:
            aspect = "9:16"
        if aspect not in SUPPORTED_IMAGE_ASPECTS:
            raise ValueError(
                f"unsupported aspect_ratio {raw_aspect!r}; choose from {', '.join(SUPPORTED_IMAGE_ASPECTS)}"
            )
        if aspect in _EXTENDED_ASPECTS and model not in EXTENDED_ASPECT_IMAGE_MODELS:
            raise ValueError(
                f"aspect_ratio {aspect!r} is only supported by gemini-nano-banana-3 and gemini-nano-banana-2.1"
            )
        return aspect

    if raw_size is not None and str(raw_size).strip() != "":
        size_clean = str(raw_size).strip().lower().replace("×", "x")
        if size_clean in _SIZE_TO_ASPECT:
            return _SIZE_TO_ASPECT[size_clean]
        if ":" in size_clean and size_clean in SUPPORTED_IMAGE_ASPECTS:
            return size_clean
        if "x" in size_clean:
            parts = size_clean.split("x", 1)
            if parts[0].isdigit() and parts[1].isdigit():
                return _closest_aspect_from_wh(int(parts[0]), int(parts[1]))
    return "1:1"


def normalize_image_count(raw_n: Any) -> int:
    if raw_n is None or raw_n == "":
        return 1
    if isinstance(raw_n, bool):
        raise ValueError("n must be an integer between 1 and 4")
    try:
        n = int(raw_n)
    except (TypeError, ValueError) as exc:
        raise ValueError("n must be an integer between 1 and 4") from exc
    if not (1 <= n <= 4):
        raise ValueError("n must be between 1 and 4")
    return n


def normalize_image_size(raw_size: Any, *, model: str = DEFAULT_IMAGE_MODEL) -> str | None:
    """Normalize optional Flow image resolution tier (`1K` or `2K`, Nano Banana 3 only)."""
    if raw_size is None or str(raw_size).strip() == "":
        return None
    val = str(raw_size).strip().upper()
    if val not in SUPPORTED_IMAGE_SIZES:
        raise ValueError(
            f"unsupported image_size {raw_size!r}; choose from {', '.join(SUPPORTED_IMAGE_SIZES)}"
        )
    if model not in IMAGE_SIZE_SUPPORTED_MODELS:
        raise ValueError(
            f"image_size {val!r} is only supported by {', '.join(sorted(IMAGE_SIZE_SUPPORTED_MODELS))}"
        )
    return val


def normalize_image_thinking_level(raw_level: Any, *, model: str = DEFAULT_IMAGE_MODEL) -> str | None:
    """Normalize optional Flow image thinking level (`low` / `medium` / `high`, Nano Banana 3 only)."""
    if raw_level is None or str(raw_level).strip() == "":
        return None
    key = str(raw_level).strip().lower()
    if key not in _THINKING_LEVEL_ALIASES:
        raise ValueError(
            f"unsupported thinking_level {raw_level!r}; choose from {', '.join(SUPPORTED_THINKING_LEVELS)}"
        )
    if model not in THINKING_LEVEL_SUPPORTED_MODELS:
        raise ValueError(
            f"thinking_level {raw_level!r} is only supported by {', '.join(sorted(THINKING_LEVEL_SUPPORTED_MODELS))}"
        )
    return _THINKING_LEVEL_ALIASES[key]


def max_references_for_image_model(model: str) -> int:
    return IMAGE_MODEL_MAX_REFERENCES.get(model, DEFAULT_MAX_IMAGE_REFERENCES)


def validate_image_reference_count(refs: list[Any], *, model: str) -> None:
    cap = max_references_for_image_model(model)
    if len(refs) > cap:
        raise ValueError(
            f"model {model!r} supports at most {cap} reference image(s), got {len(refs)}"
        )


def detect_image_mime_and_dims(data: bytes) -> tuple[str, int, int]:
    mime = "image/png"
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        mime = "image/png"
    elif data.startswith(b"\xff\xd8\xff"):
        mime = "image/jpeg"
    elif len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        mime = "image/webp"
    try:
        from PIL import Image

        with Image.open(io.BytesIO(data)) as im:
            width, height = im.size
        return mime, width, height
    except Exception:
        if mime == "image/png" and len(data) >= 24:
            w, h = struct.unpack(">II", data[16:24])
            return mime, int(w), int(h)
        return mime, 0, 0


def convert_image_bytes(data: bytes, output_format: str | None) -> tuple[bytes, str]:
    mime, _, _ = detect_image_mime_and_dims(data)
    if not output_format:
        return data, mime
    fmt = output_format.strip().lower().lstrip(".")
    target_map = {
        "png": ("PNG", "image/png"),
        "jpg": ("JPEG", "image/jpeg"),
        "jpeg": ("JPEG", "image/jpeg"),
        "webp": ("WEBP", "image/webp"),
    }
    if fmt not in target_map:
        raise ValueError(f"unsupported output_format {output_format!r}; choose png, jpeg, or webp")
    pil_fmt, target_mime = target_map[fmt]
    if target_mime == mime:
        return data, mime
    from PIL import Image

    buf = io.BytesIO()
    with Image.open(io.BytesIO(data)) as im:
        if pil_fmt == "JPEG" and im.mode not in {"RGB", "L"}:
            im = im.convert("RGB")
        im.save(buf, format=pil_fmt)
    return buf.getvalue(), target_mime


def normalize_openai_image_request(
    body: dict[str, Any],
    *,
    uploaded_images: list[str] | None = None,
    require_image: bool = False,
    default_response_format: str = "url",
) -> dict[str, Any]:
    """Normalize OpenAI / a6api `/v1/images/generations` and `/v1/images/edits` requests."""
    if not isinstance(body, dict):
        raise ValueError("request body must be JSON or multipart/form-data")

    prompt = str(body.get("prompt") or "").strip()
    if not prompt:
        raise ValueError("prompt is required")

    requested_model = str(body.get("model") or DEFAULT_IMAGE_MODEL).strip()
    model = normalize_image_model(requested_model)

    google_cfg = body.get("google") if isinstance(body.get("google"), dict) else {}
    img_cfg = (
        body.get("image_config")
        if isinstance(body.get("image_config"), dict)
        else (
            google_cfg.get("image_config")
            if isinstance(google_cfg.get("image_config"), dict)
            else (body.get("imageConfig") if isinstance(body.get("imageConfig"), dict) else {})
        )
    )
    raw_aspect = (
        body.get("aspect_ratio")
        or body.get("aspectRatio")
        or img_cfg.get("aspect_ratio")
        or img_cfg.get("aspectRatio")
    )
    aspect_ratio = normalize_image_aspect(raw_aspect, body.get("size"), model=model)
    count = normalize_image_count(body.get("n") or body.get("count"))

    think_cfg = (
        body.get("thinking_config")
        if isinstance(body.get("thinking_config"), dict)
        else (
            body.get("thinkingConfig")
            if isinstance(body.get("thinkingConfig"), dict)
            else (
                google_cfg.get("thinking_config")
                if isinstance(google_cfg.get("thinking_config"), dict)
                else (
                    google_cfg.get("thinkingConfig")
                    if isinstance(google_cfg.get("thinkingConfig"), dict)
                    else {}
                )
            )
        )
    )
    raw_quality = str(body.get("quality") or "").strip()
    quality_as_size = raw_quality if raw_quality.upper() in SUPPORTED_IMAGE_SIZES else None
    raw_image_size = (
        body.get("image_size")
        or body.get("imageSize")
        or img_cfg.get("image_size")
        or img_cfg.get("imageSize")
        or quality_as_size
    )
    image_size = normalize_image_size(raw_image_size, model=model)

    raw_thinking_level = (
        body.get("thinking_level")
        or body.get("thinkingLevel")
        or img_cfg.get("thinking_level")
        or img_cfg.get("thinkingLevel")
        or think_cfg.get("thinking_level")
        or think_cfg.get("thinkingLevel")
    )
    thinking_level = normalize_image_thinking_level(raw_thinking_level, model=model)

    response_format = str(body.get("response_format") or default_response_format).strip().lower()
    if response_format not in {"url", "b64_json"}:
        raise ValueError("response_format must be 'url' or 'b64_json'")

    output_format = body.get("output_format")
    if output_format is not None and str(output_format).strip() != "":
        output_format = str(output_format).strip().lower()
        if output_format not in {"png", "jpg", "jpeg", "webp"}:
            raise ValueError("output_format must be png, jpeg, or webp")
    else:
        output_format = None

    refs: list[Any] = list(uploaded_images or [])
    for key in ("image", "images", "reference_images", "referenceImages"):
        val = body.get(key)
        if val is None or val == "":
            continue
        if isinstance(val, list):
            refs.extend(val)
        else:
            refs.append(val)

    for idx, item in enumerate(refs):
        validate_image_input(item, field_name=f"images[{idx}]", allow_ref_wrapper=True)
    validate_image_reference_count(refs, model=model)

    if require_image and not refs:
        raise ValueError("image is required for /v1/images/edits")

    return {
        "kind": "image",
        "model": model,
        "requested_model": requested_model,
        "prompt": prompt,
        "aspect_ratio": aspect_ratio,
        "count": count,
        "image_size": image_size,
        "thinking_level": thinking_level,
        "response_format": response_format,
        "output_format": output_format,
        "reference_images": refs,
    }


def normalize_gemini_image_request(
    body: dict[str, Any], *, model_override: str | None = None
) -> dict[str, Any]:
    """Normalize Gemini native `POST /v1beta/models/{model}:generateContent` image requests."""
    if not isinstance(body, dict):
        raise ValueError("Request body must be JSON")

    requested_model = str(model_override or body.get("model") or DEFAULT_IMAGE_MODEL).strip()
    model = normalize_image_model(requested_model)

    contents = body.get("contents")
    if not isinstance(contents, list) or not contents:
        raise ValueError("contents must be a non-empty list")

    texts: list[str] = []
    refs: list[Any] = []
    for content in contents:
        if not isinstance(content, dict):
            continue
        parts = content.get("parts")
        if isinstance(parts, dict):
            parts = [parts]
        if not isinstance(parts, list):
            continue
        for part in parts:
            if not isinstance(part, dict):
                continue
            if isinstance(part.get("text"), str) and part["text"].strip():
                texts.append(part["text"].strip())
            elif "inlineData" in part or "inline_data" in part:
                refs.append(part)
            elif "fileData" in part or "file_data" in part:
                fd = part.get("fileData") or part.get("file_data") or {}
                uri = fd.get("fileUri") or fd.get("file_uri")
                if uri:
                    refs.append(uri)

    prompt = "\n".join(texts).strip()
    if not prompt:
        raise ValueError("contents must include a non-empty text prompt")

    for idx, item in enumerate(refs):
        validate_image_input(item, field_name=f"contents.parts[{idx}]", allow_ref_wrapper=False)
    validate_image_reference_count(refs, model=model)

    gen_cfg = body.get("generationConfig") or body.get("generation_config") or {}
    if not isinstance(gen_cfg, dict):
        gen_cfg = {}
    img_cfg = gen_cfg.get("imageConfig") or gen_cfg.get("image_config") or {}
    if not isinstance(img_cfg, dict):
        img_cfg = {}
    think_cfg = gen_cfg.get("thinkingConfig") or gen_cfg.get("thinking_config") or {}
    if not isinstance(think_cfg, dict):
        think_cfg = {}

    raw_aspect = img_cfg.get("aspectRatio") or img_cfg.get("aspect_ratio") or body.get("aspectRatio")
    aspect_ratio = normalize_image_aspect(raw_aspect, model=model)
    raw_image_size = (
        img_cfg.get("imageSize")
        or img_cfg.get("image_size")
        or body.get("imageSize")
        or body.get("image_size")
    )
    image_size = normalize_image_size(raw_image_size, model=model)
    raw_thinking_level = (
        think_cfg.get("thinkingLevel")
        or think_cfg.get("thinking_level")
        or img_cfg.get("thinkingLevel")
        or img_cfg.get("thinking_level")
        or body.get("thinkingLevel")
        or body.get("thinking_level")
    )
    thinking_level = normalize_image_thinking_level(raw_thinking_level, model=model)
    raw_count = (
        gen_cfg.get("candidateCount")
        or gen_cfg.get("candidate_count")
        or img_cfg.get("numberOfImages")
        or 1
    )
    count = normalize_image_count(raw_count)

    return {
        "kind": "image",
        "model": model,
        "requested_model": requested_model,
        "prompt": prompt,
        "aspect_ratio": aspect_ratio,
        "count": count,
        "image_size": image_size,
        "thinking_level": thinking_level,
        "response_format": "b64_json",
        "output_format": None,
        "reference_images": refs,
    }


def normalize_chat_image_request(body: dict[str, Any]) -> dict[str, Any]:
    """Normalize OpenAI `/v1/chat/completions` image requests (including `google.image_config`)."""
    if not isinstance(body, dict):
        raise ValueError("request body must be JSON")
    requested_model = str(body.get("model") or DEFAULT_IMAGE_MODEL).strip()
    model = normalize_image_model(requested_model)

    messages = body.get("messages")
    if not isinstance(messages, list) or not messages:
        raise ValueError("messages must be a non-empty list")

    texts: list[str] = []
    refs: list[Any] = []
    for msg in messages:
        if not isinstance(msg, dict):
            continue
        if msg.get("role") not in {"user", "system", "developer", None}:
            continue
        content = msg.get("content")
        if isinstance(content, str) and content.strip():
            texts.append(content.strip())
        elif isinstance(content, list):
            for part in content:
                if not isinstance(part, dict):
                    continue
                ptype = part.get("type")
                if ptype == "text" and isinstance(part.get("text"), str) and part["text"].strip():
                    texts.append(part["text"].strip())
                elif ptype == "image_url":
                    img_u = part.get("image_url")
                    url_val = img_u.get("url") if isinstance(img_u, dict) else img_u
                    if isinstance(url_val, str) and url_val.strip():
                        refs.append(url_val.strip())

    prompt = "\n".join(texts).strip()
    if not prompt:
        raise ValueError("messages must contain a text prompt")

    for idx, item in enumerate(refs):
        validate_image_input(item, field_name=f"messages.image_url[{idx}]", allow_ref_wrapper=False)
    validate_image_reference_count(refs, model=model)

    extra_body = body.get("extra_body") if isinstance(body.get("extra_body"), dict) else {}
    google_cfg = (
        body.get("google")
        if isinstance(body.get("google"), dict)
        else (extra_body.get("google") if isinstance(extra_body.get("google"), dict) else {})
    )
    img_cfg = (
        google_cfg.get("image_config")
        or google_cfg.get("imageConfig")
        or body.get("image_config")
        or body.get("imageConfig")
        or extra_body.get("image_config")
        or extra_body.get("imageConfig")
        or {}
    )
    if not isinstance(img_cfg, dict):
        img_cfg = {}
    think_cfg = (
        google_cfg.get("thinking_config")
        or google_cfg.get("thinkingConfig")
        or body.get("thinking_config")
        or body.get("thinkingConfig")
        or extra_body.get("thinking_config")
        or extra_body.get("thinkingConfig")
        or {}
    )
    if not isinstance(think_cfg, dict):
        think_cfg = {}

    raw_aspect = img_cfg.get("aspect_ratio") or img_cfg.get("aspectRatio") or body.get("aspect_ratio")
    aspect_ratio = normalize_image_aspect(raw_aspect, body.get("size"), model=model)
    raw_image_size = (
        img_cfg.get("image_size")
        or img_cfg.get("imageSize")
        or body.get("image_size")
        or body.get("imageSize")
        or extra_body.get("image_size")
        or extra_body.get("imageSize")
    )
    image_size = normalize_image_size(raw_image_size, model=model)
    raw_reasoning = str(body.get("reasoning_effort") or "").strip()
    reasoning_as_level = raw_reasoning if raw_reasoning.lower() in _THINKING_LEVEL_ALIASES else None
    raw_thinking_level = (
        think_cfg.get("thinking_level")
        or think_cfg.get("thinkingLevel")
        or img_cfg.get("thinking_level")
        or img_cfg.get("thinkingLevel")
        or body.get("thinking_level")
        or body.get("thinkingLevel")
        or extra_body.get("thinking_level")
        or extra_body.get("thinkingLevel")
        or reasoning_as_level
    )
    thinking_level = normalize_image_thinking_level(raw_thinking_level, model=model)
    count = normalize_image_count(body.get("n") or 1)

    return {
        "kind": "image",
        "model": model,
        "requested_model": requested_model,
        "prompt": prompt,
        "aspect_ratio": aspect_ratio,
        "count": count,
        "image_size": image_size,
        "thinking_level": thinking_level,
        "response_format": "url",
        "output_format": None,
        "reference_images": refs,
    }


def format_gemini_generate_content_response(
    images: list[dict[str, Any]],
    *,
    model: str,
) -> dict[str, Any]:
    parts = [
        {
            "inlineData": {
                "mimeType": item["mime_type"],
                "data": item["b64_json"],
            }
        }
        for item in images
    ]
    out_tokens = 1290 * max(1, len(images))
    return {
        "candidates": [
            {
                "content": {
                    "role": "model",
                    "parts": parts,
                },
                "finishReason": "STOP",
                "index": 0,
            }
        ],
        "modelVersion": model,
        "usageMetadata": {
            "promptTokenCount": 32,
            "candidatesTokenCount": out_tokens,
            "totalTokenCount": 32 + out_tokens,
        },
    }


def format_openai_images_response(
    images: list[dict[str, Any]],
    *,
    response_format: str,
    prompt: str,
) -> dict[str, Any]:
    data_items: list[dict[str, Any]] = []
    for item in images:
        entry: dict[str, Any] = {
            "revised_prompt": prompt,
            "mime_type": item["mime_type"],
        }
        if item.get("width") and item.get("height"):
            entry["width"] = item["width"]
            entry["height"] = item["height"]
        if response_format == "url" and item.get("url"):
            entry["url"] = item["url"]
        else:
            entry["b64_json"] = item["b64_json"]
        data_items.append(entry)

    out_tokens = 1290 * max(1, len(images))
    return {
        "created": int(time.time()),
        "data": data_items,
        "usage": {
            "input_tokens": 32,
            "output_tokens": out_tokens,
            "total_tokens": 32 + out_tokens,
        },
    }


def format_chat_image_response(
    images: list[dict[str, Any]],
    *,
    model: str,
) -> dict[str, Any]:
    md_lines: list[str] = []
    for idx, item in enumerate(images, 1):
        url = item.get("url") or f"data:{item['mime_type']};base64,{item['b64_json']}"
        md_lines.append(f"![Generated Image {idx}]({url})")
    out_tokens = 1290 * max(1, len(images))
    now = int(time.time())
    return {
        "id": f"chatcmpl-img-{now}",
        "object": "chat.completion",
        "created": now,
        "model": model,
        "choices": [
            {
                "index": 0,
                "message": {
                    "role": "assistant",
                    "content": "\n\n".join(md_lines),
                },
                "finish_reason": "stop",
            }
        ],
        "usage": {
            "prompt_tokens": 32,
            "completion_tokens": out_tokens,
            "total_tokens": 32 + out_tokens,
        },
    }
