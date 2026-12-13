# Flow Video Generation API — Developer Integration Guide

This unified cloud gateway provides **Google Flow high-definition, watermark-free Video Generation** over three industry-standard API protocols out of the box:

1. **OpenAI-Compatible Video REST API** (`/v1/videos`, `/v1/videos/{id}`, `/v1/videos/{id}/content`, `/v1/videos/{id}/remix`, `/v1/models`)
2. **Google Gemini Official Native Video API** (`/v1beta/models/{model}:predictLongRunning`, `/v1beta/operations/*`, `/v1beta/files/*`)
3. **`a6api` Relay Video Extensions** (singular/plural video aliases `/v1/video/generations` and `/v1/videos/generations`)

---

## 1. Gateway Endpoints & Authentication

### 1.1 Base URLs

- **HTTPS (Trusted Let's Encrypt TLS Certificate — Recommended for Production)**:
  `https://567531.xyz`
  *(For OpenAI SDKs, set `base_url` to `https://567531.xyz/v1`.)*
- **HTTP (Dual-stack supported without forced redirect)**:
  `http://567531.xyz`
- **Online Developer Docs**:
  `https://567531.xyz/docs?lang=en`

### 1.2 Authentication

Every request must supply your issued `sk-...` API Key via any of the following methods:

- **OpenAI / Bearer Header**: `Authorization: Bearer sk-xxxxxxxxxxxxxxxx`
- **Google Gemini Header**: `x-goog-api-key: sk-xxxxxxxxxxxxxxxx`
- **Google Gemini Query Parameter**: `?key=sk-xxxxxxxxxxxxxxxx`

### 1.3 Model Discovery

- **OpenAI format**: `GET https://567531.xyz/v1/models` or `GET https://567531.xyz/v1/models/{model_id}`
- **Gemini native format**: `GET https://567531.xyz/v1beta/models`

---

## 2. Supported Video Generation Models & Capabilities

Every generated video is automatically de-watermarked and cached on the cloud SSD for **24 hours**.

| Canonical Model ID | Accepted Aliases | Duration (Seconds) | Aspect Ratios | Supported Modes |
| :--- | :--- | :--- | :--- | :--- |
| **`omni-1.2-flash`** *(Recommended Default)* | `gemini-omni-1.2-flash`, `gemini-omni-1.1-flash`, `veo-3.1-fast-generate-preview`, `veo-3.1-generate-preview`, `veo-3.0-fast-generate-001`, `veo-3.0-generate-001` | **Any integer `3 .. 15`s** (default `8`s; max `10`s when `last_frame` is supplied) | `16:9`, `9:16` | 1. Text-to-Video (T2V); 2. Start-Frame / First+Last-Frame Interpolation (I2V); 3. Multi-Reference Subject Consistency `1 .. 7` images (R2V) |
| **`omni-flash`** | `flow-omni-flash`, `veo-2.0-generate-001` | `4`, `6`, `8`, `10`s only | `16:9`, `9:16` | T2V / I2V / R2V (R2V supports `8`s or `10`s) |

---

## 3. Video Generation APIs (Async Lifecycle: Submit -> Poll -> Download)

Video rendering typically completes in `40 – 110` seconds. All protocols follow an asynchronous task lifecycle.

### 3.1 Option A: OpenAI / `a6api` Unified Video Endpoints (Recommended)

- **Submit**: `POST /v1/videos` (aliases `/v1/video/generations` & `/v1/videos/generations` also supported; accepts `application/json` or `multipart/form-data`)
- **Poll Status**: `GET /v1/videos/{video_id}` (poll every `5` seconds; statuses: `queued` -> `in_progress` -> `completed` | `failed`)
- **Download MP4**: `GET /v1/videos/{video_id}/content` (supports `HTTP 206 Range` streaming)
- **Remix**: `POST /v1/videos/{video_id}/remix` (submit a new `prompt` inheriting the original task's model, aspect ratio, and duration)

#### Request Parameters

| Field | Type | Required | Description |
| :--- | :--- | :--- | :--- |
| `model` | string | No | Video model ID, defaults to `"omni-1.2-flash"` (accepts all Section 2 aliases) |
| `prompt` | string | **Yes** | Scene and camera motion description |
| `aspect_ratio` / `size` | string | No | `"16:9"` (default, alias `"1280x720"`) or `"9:16"` (alias `"720x1280"`) |
| `duration` / `seconds` | int / string | No | Duration in seconds, e.g. `8`, `"8"`, or `"8s"` (default `8`) |
| `first_frame_image` / `image` / `input_reference` | string / file | No | Start-frame image (`data:image/...;base64,...`, raw Base64, `https://` URL, or multipart upload) |
| `last_frame_image` / `last_frame` | string / file | No | Optional end-frame image (requires start-frame; activates first-to-last frame interpolation) |
| `reference_images` | array | No | `1 .. 7` subject/ingredient reference images for R2V consistency (mutually exclusive with start/end frame fields) |

#### (1) Text-to-Video (T2V)

```bash
curl -X POST "https://567531.xyz/v1/videos" \
  -H "Authorization: Bearer YOUR_API_KEY" \
  -H "Idempotency-Key: req-20261213-001" \
  -H "Content-Type: application/json" \
  -d '{
    "model": "omni-1.2-flash",
    "prompt": "Neon-lit Tokyo alley in gentle rain, cinematic reflections on wet pavement",
    "aspect_ratio": "16:9",
    "duration": 8
  }'
```

#### (2) Image-to-Video / First+Last-Frame Interpolation (I2V)

```json
{
  "model": "omni-1.2-flash",
  "prompt": "Smooth camera push-in as the flower blooms in morning sunlight",
  "aspect_ratio": "16:9",
  "duration": 6,
  "first_frame_image": "data:image/jpeg;base64,<START_FRAME_BASE64>",
  "last_frame_image": "data:image/jpeg;base64,<OPTIONAL_END_FRAME_BASE64>"
}
```

*(Pass `image` / `input_reference` / `first_frame_image` alone for start-frame I2V, or include `last_frame_image` / `last_frame` for first-to-last frame interpolation.)*

#### (3) Multi-Reference Subject Consistency (R2V, `1 .. 7` Reference Images)

```json
{
  "model": "omni-1.2-flash",
  "prompt": "The character from image 1 wearing the jacket from image 2 running along a coastal boardwalk",
  "aspect_ratio": "16:9",
  "duration": 8,
  "reference_images": [
    "data:image/png;base64,<REF_1_BASE64>",
    "data:image/png;base64,<REF_2_BASE64>"
  ]
}
```

*(Note: Frame parameters and `reference_images` are mutually exclusive video modes; do not combine both in the same request.)*

#### Status Polling Response (`GET /v1/videos/{id}`)

- **In Progress**:

```json
{
  "id": "flow-mac-7a64169bf865419a97e8068bd31232a8",
  "task_id": "flow-mac-7a64169bf865419a97e8068bd31232a8",
  "object": "video",
  "model": "omni-1.2-flash",
  "status": "in_progress",
  "progress": 40,
  "seconds": "8",
  "size": "1280x720",
  "created_at": 1765620100
}
```

- **Completed (`status == "completed"`)**:

```json
{
  "id": "flow-mac-7a64169bf865419a97e8068bd31232a8",
  "task_id": "flow-mac-7a64169bf865419a97e8068bd31232a8",
  "object": "video",
  "model": "omni-1.2-flash",
  "status": "completed",
  "progress": 100,
  "seconds": "8",
  "size": "1280x720",
  "url": "https://567531.xyz/v1/videos/flow-mac-7a64169bf865419a97e8068bd31232a8/content",
  "video_url": "https://567531.xyz/v1/videos/flow-mac-7a64169bf865419a97e8068bd31232a8/content",
  "created_at": 1765620100,
  "completed_at": 1765620168,
  "expires_at": 1765706568
}
```

### 3.2 Option B: Google Gemini Official `:predictLongRunning`

1. **Submit**: `POST https://567531.xyz/v1beta/models/veo-3.1-fast-generate-preview:predictLongRunning`

```bash
curl -X POST "https://567531.xyz/v1beta/models/veo-3.1-fast-generate-preview:predictLongRunning" \
  -H "x-goog-api-key: YOUR_API_KEY" \
  -H "Content-Type: application/json" \
  -d '{
    "instances": [
      {
        "prompt": "Aerial drone shot over Iceland black sand beach meeting white ocean surf",
        "image": {"bytesBase64Encoded": "<OPTIONAL_START_FRAME>", "mimeType": "image/png"}
      }
    ],
    "parameters": {
      "aspectRatio": "16:9",
      "durationSeconds": 8
    }
  }'
```

2. **Poll Operation**: `GET https://567531.xyz/v1beta/operations/{job_id}` until `done: true` (returns `response.generateVideoResponse.generatedSamples[0].video.uri`).
3. **Download MP4**: `GET https://567531.xyz/v1beta/files/{job_id}:download?alt=media` (with `x-goog-api-key` header).

---

## 4. Idempotency, 24h Video Cache & Error Codes

1. **Idempotency Header (Recommended for Production)**:
   Pass a unique `Idempotency-Key: <UUID>` (or `X-Client-Request-ID`) header on video submission requests. Retrying a timed-out request with the same key within 15 minutes safely returns the existing `job_id` without duplicate generation or double billing.
2. **Sticky Routing & 24-Hour Cloud SSD Cache**:
   Every `job_id` (e.g. `flow-mac-...`, `flow-win-...`) encodes its origin execution node for 100% sticky status polling, and finished MP4 videos are cached on the cloud gateway SSD for **24 hours (`86,400` seconds)** (`X-Flow-Cache: HIT | MISS`). Please download and persist finished videos to your own object storage within 24 hours.
3. **HTTP Status & Error Code Reference**:

| HTTP Status | Error Type / `error.code` | Meaning & Recommended Client Action |
| :--- | :--- | :--- |
| `400` | `invalid_request_error` / `content_policy_violation` | Invalid parameter (e.g. unsupported aspect ratio/duration, exceeding reference-image cap, or requesting a disabled/under-maintenance non-video model) or prompt safety refusal. **Do not retry unchanged.** |
| `401` | `authentication_error` | Missing, invalid, or disabled API Key. |
| `403` | `content_policy_violation` | Explicit content policy block (e.g. minors or prominent people likeness). **Do not retry.** |
| `404` | `not_found_error` | Unknown video task ID or cached video expired past 24 hours. |
| `409` | `invalid_request_error` | Video task is still rendering; continue polling until `status == "completed"`. |
| `429` | `rate_limit_error` / `insufficient_quota` | Cluster credits or concurrency limit reached across active slots (0 credits charged); retry after backoff. |
| `502 / 503` | `upstream_error` / `account_unavailable` | Transient upstream hiccup or all rendering slots temporarily busy; retry with 5–10s exponential backoff. |
| `504` | `gateway_timeout` | Ambiguous submit timeout; retry **with the exact same `Idempotency-Key`** rather than minting a new request key. |

---

## 5. Python Quickstart Examples

### 5.1 OpenAI-Compatible REST Video Lifecycle (Submit -> Poll -> Download)

```python
import time
import uuid
import requests

API_KEY = "YOUR_API_KEY"
BASE_URL = "https://567531.xyz/v1"

headers = {
    "Authorization": f"Bearer {API_KEY}",
    "Idempotency-Key": str(uuid.uuid4()),
}

# 1. Submit async video task
sub = requests.post(
    f"{BASE_URL}/videos",
    headers=headers,
    json={
        "model": "omni-1.2-flash",
        "prompt": "A golden retriever puppy running across a sunlit meadow, slow motion",
        "aspect_ratio": "16:9",
        "duration": 6,
    },
    timeout=60,
)
sub.raise_for_status()
task_id = sub.json()["id"]
print("Submitted video task:", task_id)

# 2. Poll until completed and save watermark-free MP4
poll_headers = {"Authorization": f"Bearer {API_KEY}"}
while True:
    time.sleep(5)
    st = requests.get(f"{BASE_URL}/videos/{task_id}", headers=poll_headers, timeout=20).json()
    print(f"Status: {st['status']} ({st.get('progress', 0)}%)")
    if st["status"] == "completed":
        mp4 = requests.get(st["url"], headers=poll_headers, timeout=120).content
        with open(f"{task_id}.mp4", "wb") as f:
            f.write(mp4)
        print(f"Saved {task_id}.mp4 ({len(mp4)} bytes)")
        break
    if st["status"] == "failed":
        raise RuntimeError(f"Video generation failed: {st}")
```

### 5.2 Google Gemini Native `:predictLongRunning` Example

```python
import time
import requests

API_KEY = "YOUR_API_KEY"
GATEWAY = "https://567531.xyz"
headers = {"x-goog-api-key": API_KEY}

op = requests.post(
    f"{GATEWAY}/v1beta/models/veo-3.1-fast-generate-preview:predictLongRunning",
    headers=headers,
    json={
        "instances": [{"prompt": "Morning mist drifting through alpine pine forest, cinematic drone shot"}],
        "parameters": {"aspectRatio": "16:9", "durationSeconds": 8},
    },
    timeout=60,
)
op.raise_for_status()
op_name = op.json()["name"]  # e.g. models/veo-3.1-fast-generate-preview/operations/flow-mac-...
print("Operation:", op_name)

while True:
    time.sleep(5)
    state = requests.get(f"{GATEWAY}/v1beta/{op_name}", headers=headers, timeout=20).json()
    if state.get("done"):
        if "error" in state:
            raise RuntimeError(state["error"])
        uri = state["response"]["generateVideoResponse"]["generatedSamples"][0]["video"]["uri"]
        mp4 = requests.get(uri, headers=headers, timeout=120).content
        with open("output_veo.mp4", "wb") as f:
            f.write(mp4)
        print(f"Saved output_veo.mp4 ({len(mp4)} bytes)")
        break
```
