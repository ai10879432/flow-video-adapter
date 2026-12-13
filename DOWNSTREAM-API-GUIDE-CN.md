# Flow 视频生成 API 接入文档

本网关提供统一的 **Google Flow 高清无水印视频生成 API**，原生兼容以下三种主流调用协议，方便各类下游业务系统或第三方聚合平台（如 OneAPI / NewAPI / `a6api`）零改造接入：

1. **OpenAI 标准视频协议**（`/v1/videos`、`/v1/videos/{id}`、`/v1/videos/{id}/content`、`/v1/videos/{id}/remix`、`/v1/models`）
2. **Google Gemini 官方原生视频协议**（`/v1beta/models/{model}:predictLongRunning`、`/v1beta/operations/*`、`/v1beta/files/*`）
3. **`a6api` 第三方中转扩展协议**（单复数视频兼容路由 `/v1/video/generations`、`/v1/videos/generations` 等）

---

## 1. 网关地址与鉴权方式

### 1.1 接口基础地址（Base URL）

- **HTTPS（官方受信 Let's Encrypt TLS 证书，推荐生产环境使用）**：
  `https://567531.xyz`
  *(使用 OpenAI SDK 时，`base_url` 请填 `https://567531.xyz/v1`)*
- **HTTP（同时保留支持，不强制重定向）**：
  `http://567531.xyz`
- **在线文档地址**：
  `https://567531.xyz/docs?lang=zh`

### 1.2 鉴权方式（API Key）

所有请求均需携带由管理员分配的 `sk-...` API Key，支持以下任意一种传参方式：

- **OpenAI / `a6api` 标准请求头**：`Authorization: Bearer sk-xxxxxxxxxxxxxxxx`
- **Google Gemini 官方请求头**：`x-goog-api-key: sk-xxxxxxxxxxxxxxxx`
- **Google Gemini URL 查询参数**：`?key=sk-xxxxxxxxxxxxxxxx`

### 1.3 模型列表自动发现

- **OpenAI 格式**：`GET https://567531.xyz/v1/models` 或 `GET https://567531.xyz/v1/models/{model_id}`
- **Gemini 格式**：`GET https://567531.xyz/v1beta/models`

---

## 2. 支持的视频生成模型与规格总览

所有成片在交付前均自动完成无损去水印，并在云端 SSD 高速缓存 **24 小时**。

| 主模型 ID | 常用兼容别名（自动映射） | 支持时长（秒） | 支持画幅 | 支持生成模式 |
| :--- | :--- | :--- | :--- | :--- |
| **`omni-1.2-flash`** *(默认推荐)* | `gemini-omni-1.2-flash`, `gemini-omni-1.1-flash`, `veo-3.1-fast-generate-preview`, `veo-3.1-generate-preview`, `veo-3.0-fast-generate-001`, `veo-3.0-generate-001` | **`3 ~ 15` 秒任意整数**（默认 `8` 秒；带尾帧插值上限 `10` 秒） | `16:9`、`9:16` | ① 文生视频（T2V）；② 首帧图生视频 / 首尾帧插值（I2V）；③ `1 ~ 7` 张多参考图主体一致性视频（R2V） |
| **`omni-flash`** | `flow-omni-flash`, `veo-2.0-generate-001` | 仅 `4`、`6`、`8`、`10` 秒 | `16:9`、`9:16` | 文生视频 / 图生视频 / 多参考图（R2V 支持 `8` 秒或 `10` 秒） |

---

## 3. 视频生成 API（异步任务制：提交 -> 轮询 -> 下载）

视频渲染通常耗时 `40 ~ 110` 秒，所有协议均采用**异步任务制**。

### 3.1 方式一：OpenAI / `a6api` 标准视频接口（推荐）

- **提交任务**：`POST /v1/videos`（同时兼容 `/v1/video/generations` 与 `/v1/videos/generations`，支持 `application/json` 或 `multipart/form-data`）
- **查询状态**：`GET /v1/videos/{video_id}`（建议每 `5` 秒轮询一次，状态流转：`queued` -> `in_progress` -> `completed` | `failed`）
- **下载成片**：`GET /v1/videos/{video_id}/content`（支持 `HTTP 206 Range` 分片与浏览器直接播放）
- **视频二创**：`POST /v1/videos/{video_id}/remix`（传入新 `prompt` 沿用原视频规格重新生成）

#### 请求参数说明

| 字段名 | 类型 | 必填 | 说明 |
| :--- | :--- | :--- | :--- |
| `model` | string | 否 | 视频模型 ID，默认 `"omni-1.2-flash"`（支持第 2 节全部兼容别名） |
| `prompt` | string | **是** | 视频画面与运镜描述提示词（中英文均可） |
| `aspect_ratio` / `size` | string | 否 | 画幅比例 `"16:9"`（默认，兼容 `"1280x720"`）或 `"9:16"`（兼容 `"720x1280"`） |
| `duration` / `seconds` | int / string | 否 | 视频秒数，如 `8`、`"8"` 或 `"8s"`（默认 `8` 秒） |
| `first_frame_image` / `image` / `input_reference` | string / file | 否 | 首帧输入图片（支持 `data:image/...;base64,...`、纯 Base64、`https://` 图片直链或表单上传） |
| `last_frame_image` / `last_frame` | string / file | 否 | 尾帧输入图片（须配合首帧一同传入，自动进入首尾帧平滑插值模式） |
| `reference_images` | array | 否 | `1 ~ 7` 张主体/场景参考图数组（进入 R2V 主体一致性模式，与首尾帧参数互斥） |

#### (1) 文生视频（T2V）

```bash
curl -X POST "https://567531.xyz/v1/videos" \
  -H "Authorization: Bearer YOUR_API_KEY" \
  -H "Idempotency-Key: req-20261213-001" \
  -H "Content-Type: application/json" \
  -d '{
    "model": "omni-1.2-flash",
    "prompt": "雨夜东京霓虹街头，一只橘猫撑着透明小伞慢慢走过积水路面，电影感浅景深",
    "aspect_ratio": "16:9",
    "duration": 8
  }'
```

#### (2) 首帧图生视频 / 首尾帧插值（I2V）

```json
{
  "model": "omni-1.2-flash",
  "prompt": "镜头缓缓推进，花朵从含苞待放到完全盛开，晨露滑落",
  "aspect_ratio": "16:9",
  "duration": 6,
  "first_frame_image": "data:image/jpeg;base64,<START_FRAME_BASE64>",
  "last_frame_image": "data:image/jpeg;base64,<END_FRAME_BASE64>"
}
```

*(注：仅传 `image` / `input_reference` / `first_frame_image` 即为单首帧图生视频；同时传 `last_frame_image` 或 `last_frame` 自动进入首尾帧插值模式。)*

#### (3) 多参考图角色/物品一致性视频（R2V，支持 `1 ~ 7` 张参考图）

```json
{
  "model": "omni-1.2-flash",
  "prompt": "图1中的角色穿着图2的外套，在海边木栈道上迎风奔跑",
  "aspect_ratio": "16:9",
  "duration": 8,
  "reference_images": [
    "data:image/png;base64,<REF_1_BASE64>",
    "data:image/png;base64,<REF_2_BASE64>"
  ]
}
```

*(注意：**首尾帧参数**与**多参考图 `reference_images` 参数**属于两种互斥视频模式，请勿在同一请求中混传。)*

#### 状态查询响应示例（`GET /v1/videos/{id}`）

- **生成中**：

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

- **已完成（`status == "completed"`）**：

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

### 3.2 方式二：Google Gemini 官方原生视频接口 (`:predictLongRunning`)

1. **提交任务**：`POST https://567531.xyz/v1beta/models/veo-3.1-fast-generate-preview:predictLongRunning`

```bash
curl -X POST "https://567531.xyz/v1beta/models/veo-3.1-fast-generate-preview:predictLongRunning" \
  -H "x-goog-api-key: YOUR_API_KEY" \
  -H "Content-Type: application/json" \
  -d '{
    "instances": [
      {
        "prompt": "航拍冰岛黑沙滩与白色海浪交汇，电影级航拍镜头",
        "image": {"bytesBase64Encoded": "<OPTIONAL_START_FRAME>", "mimeType": "image/png"}
      }
    ],
    "parameters": {
      "aspectRatio": "16:9",
      "durationSeconds": 8
    }
  }'
```

2. **轮询状态**：`GET https://567531.xyz/v1beta/operations/{job_id}`（完成时 `done: true`，在 `response.generateVideoResponse.generatedSamples[0].video.uri` 中返回下载链接）。
3. **下载视频**：`GET https://567531.xyz/v1beta/files/{job_id}:download?alt=media`（携带 `x-goog-api-key` 请求头）。

---

## 4. 幂等防重、24h 视频缓存与错误码说明

1. **请求幂等保护（强烈建议生产开启）**：
   提交视频请求（尤其携带多张参考大图时），建议在 HTTP Header 中传入唯一幂等键 `Idempotency-Key: <UUID>`（或 `X-Client-Request-ID`）。若客户端因网络抖动重发，云端在 15 分钟窗口内会直接返回已创建的原 `job_id`，防止重复扣费与重复生成。
2. **跨节点粘性路由与云端 24 小时高速缓存**：
   每个任务 ID（如 `flow-mac-...`、`flow-win-...`）自动绑定原生成节点，确保轮询零错乱；生成完毕的 MP4 视频在云端 SSD 缓存 **24 小时（86,400 秒）**，响应头包含 `X-Flow-Cache: HIT | MISS`。请在任务完成后 24 小时内拉取并转存至贵方业务存储（如 OSS / S3）。
3. **标准 HTTP 状态码与处理规范**：

| HTTP 状态码 | 错误类型 / `error.code` | 含义与下游推荐处理策略 |
| :--- | :--- | :--- |
| `400` | `invalid_request_error` / `content_policy_violation` | 参数不合法（如不支持的画幅/时长、超过参考图张数上限、调用已停用/维护中的非视频模型）或提示词触发安全策略；**请勿原样自动重试**。 |
| `401` | `authentication_error` | API Key 缺失、无效或已停用。 |
| `403` | `content_policy_violation` | 涉及未成年人或知名人物肖像等明确内容合规拦截；**请勿重试**。 |
| `404` | `not_found_error` | 视频任务 ID 不存在，或生成的临时视频已超过 24 小时过期。 |
| `409` | `invalid_request_error` | 视频仍在渲染中尚未就绪，请继续轮询状态直到 `completed` 后再拉取 `/content`。 |
| `429` | `rate_limit_error` / `insufficient_quota` | 当前集群可用积分或并发已达上限（0 扣费），请退避后重试。 |
| `502 / 503` | `upstream_error` / `account_unavailable` | 上游瞬时网络抖动或暂无空闲渲染槽位；可退避 5~10 秒后重试。 |
| `504` | `gateway_timeout` | 提交超时且结果状态未决；请携带相同 `Idempotency-Key` 重试或检查任务，切勿换新幂等键并发重发。 |

---

## 5. Python 快速接入示例

### 5.1 OpenAI / 标准 REST 协议异步生成并下载视频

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

# 1. 提交异步视频生成任务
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

# 2. 轮询状态并下载无水印 MP4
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

### 5.2 Google Gemini 原生 `:predictLongRunning` 协议调用示例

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
        "instances": [{"prompt": "清晨薄雾穿过高山松林，阳光洒在林间溪流上，电影级航拍"}],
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
