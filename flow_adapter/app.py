from __future__ import annotations

import json
import logging
import mimetypes
from pathlib import Path
import secrets

from flask import Flask, Response, jsonify, request, send_file
import requests

from .api_docs import register_docs_routes
from .config import Config, load_config
from .gemini_image import (
    DEFAULT_IMAGE_MODEL,
    IMAGE_MAINTENANCE_CODE,
    IMAGE_MAINTENANCE_MESSAGE,
    SUPPORTED_IMAGE_MODELS,
    format_chat_image_response,
    format_gemini_generate_content_response,
    format_openai_images_response,
    is_image_like_model,
    is_image_model,
    normalize_chat_image_request,
    normalize_gemini_image_request,
    normalize_openai_image_request,
)
from .gemini_video import (
    DEFAULT_VIDEO_MODEL,
    SUPPORTED_VIDEO_MODELS,
    EndpointModelMismatchError,
    format_video_task_payload,
    gemini_operation_name,
    gemini_operation_payload,
    is_video_model,
    normalize_video_request,
    parse_flask_request_payload,
)
from .jobs import JobStore
from .model_catalog import (
    AsyncImageTaskStore,
    build_gemini_models_list,
    build_openai_models_list,
    lookup_single_model,
)
from .worker import FlowWorker, is_unusual_activity_error
from .policy_errors import (
    FlowContentPolicyError,
    FlowModelQuotaReachedError,
    content_policy_message,
    image_quota_pool,
)
from . import watermark_remover


def create_app(
    config: Config | None = None,
    *,
    start_background: bool = False,
    data_dir: Path | None = None,
) -> Flask:
    cfg = config or load_config()
    app = Flask(__name__)
    register_docs_routes(app)
    data_root = data_dir or (Path(__file__).resolve().parents[1] / "data")
    if cfg.cluster_database_url:
        from .cluster_store import ClusterDB, ClusterJobStore

        cdb = ClusterDB(cfg.cluster_database_url)
        cdb.ensure_schema()
        store: JobStore = ClusterJobStore(data_root, db=cdb, node_id=cfg.node_id)
    else:
        store = JobStore(data_root)
    worker = FlowWorker(cfg, store)
    app.extensions["flow_worker"] = worker
    async_images = AsyncImageTaskStore()
    if start_background:
        worker.start_quota_refresher()

    @app.after_request
    def add_tracking_header(resp: Response) -> Response:
        if "X-Oneapi-Request-Id" not in resp.headers:
            resp.headers["X-Oneapi-Request-Id"] = secrets.token_hex(12)
        return resp

    def public_base_url() -> str:
        proto = (request.headers.get("X-Forwarded-Proto") or request.scheme or "http").split(",", 1)[0].strip()
        host = (request.headers.get("X-Forwarded-Host") or request.host or "").split(",", 1)[0].strip()
        if host:
            return f"{proto}://{host}".rstrip("/")
        return request.host_url.rstrip("/")

    def wants_openai_video_style() -> bool:
        fmt = (request.args.get("format") or request.args.get("style") or "").strip().lower()
        if fmt in {"openai", "a6api"}:
            return True
        if fmt in {"legacy", "grok"}:
            return False
        inbound = (request.headers.get("X-Inbound-Path") or request.path or "").rstrip("/")
        if "/videos/generations" in inbound:
            return False
        return True

    def extract_token() -> str:
        header = request.headers.get("Authorization", "")
        if header.lower().startswith("bearer "):
            return header[7:].strip()
        goog_key = request.headers.get("x-goog-api-key", "").strip()
        if goog_key:
            return goog_key
        x_api = request.headers.get("x-api-key", "").strip()
        if x_api:
            return x_api
        return (request.args.get("key") or "").strip()

    def authenticate():
        token = extract_token()
        if worker.is_universal_key(token):
            return worker.resolve_universal_account()
        bound = cfg.account_for_token(token)
        return worker.resolve_submission_account(bound) if bound is not None else None

    def bound_account():
        return cfg.account_for_token(extract_token())

    def is_universal_request() -> bool:
        return worker.is_universal_key(extract_token())

    def job_request_account():
        """Authenticate status/content without scheduler failover."""
        token = extract_token()
        if worker.is_universal_key(token):
            return True
        return cfg.account_for_token(token)

    def error(message: str, status: int, kind: str = "invalid_request_error", code: str | None = None):
        err_obj: dict[str, object] = {"message": message, "type": kind}
        if code:
            err_obj["code"] = code
        return jsonify({"error": err_obj}), status

    def google_error(message: str, status: int):
        grpc_status = {
            400: "INVALID_ARGUMENT",
            401: "UNAUTHENTICATED",
            403: "PERMISSION_DENIED",
            404: "NOT_FOUND",
            409: "FAILED_PRECONDITION",
            410: "NOT_FOUND",
            429: "RESOURCE_EXHAUSTED",
            503: "UNAVAILABLE",
        }.get(status, "INTERNAL")
        return jsonify({"error": {"code": status, "message": message, "status": grpc_status}}), status

    @app.get("/health")
    def health():
        return jsonify(
            {
                "status": "ok",
                "node_id": cfg.node_id,
                "accounts": len(cfg.accounts),
                "model": DEFAULT_VIDEO_MODEL,
                "models": list(SUPPORTED_VIDEO_MODELS),
                "image_generation_enabled": cfg.image_generation_enabled,
                "image_model": DEFAULT_IMAGE_MODEL if cfg.image_generation_enabled else None,
                "image_models": list(SUPPORTED_IMAGE_MODELS) if cfg.image_generation_enabled else [],
                "browser_provider": cfg.browser_provider,
                "browser_engine": cfg.browser_engine,
                "remove_watermark": watermark_remover.enabled(cfg.remove_watermark),
                "cluster_db": bool(cfg.cluster_database_url),
            }
        )

    @app.get("/v1/models")
    @app.get("/models")
    def list_models():
        if job_request_account() is None:
            return error("invalid API key", 401, "authentication_error")
        if request.headers.get("x-goog-api-key") or request.args.get("key"):
            return jsonify(build_gemini_models_list(include_image_models=cfg.image_generation_enabled))
        return jsonify(build_openai_models_list(include_image_models=cfg.image_generation_enabled))

    @app.get("/v1/models/<path:model_id>")
    @app.get("/models/<path:model_id>")
    def get_model(model_id: str):
        if job_request_account() is None:
            return error("invalid API key", 401, "authentication_error")
        if not cfg.image_generation_enabled and is_image_like_model(model_id):
            return error(IMAGE_MAINTENANCE_MESSAGE, 400, code=IMAGE_MAINTENANCE_CODE)
        found = lookup_single_model(
            model_id,
            gemini_format=False,
            include_image_models=cfg.image_generation_enabled,
        )
        if found is None:
            # Matches a6api single-model lookup behavior
            return jsonify({"error": {"code": "model_not_found", "message": f"Model {model_id!r} not found"}}), 200
        return jsonify(found)

    @app.get("/v1beta/models")
    def list_gemini_models():
        if job_request_account() is None:
            return google_error("Invalid API key", 401)
        return jsonify(build_gemini_models_list(include_image_models=cfg.image_generation_enabled))

    @app.get("/v1beta/models/<model_id>")
    def get_gemini_model(model_id: str):
        if job_request_account() is None:
            return google_error("Invalid API key", 401)
        if not cfg.image_generation_enabled and is_image_like_model(model_id):
            return google_error(IMAGE_MAINTENANCE_MESSAGE, 400)
        found = lookup_single_model(
            model_id,
            gemini_format=True,
            include_image_models=cfg.image_generation_enabled,
        )
        if found is None:
            return google_error(f"Model {model_id!r} not found", 404)
        return jsonify(found)

    @app.get("/ready")
    def ready():
        worker.sync_schedulable_states(force=True)
        states = []
        for account in cfg.accounts:
            if not worker.is_schedulable(account):
                states.append({"profile_id": account.profile_id, "managed": False, "schedulable": False})
                continue
            try:
                endpoint = worker.ix.open(account.profile_id)
                states.append({"profile_id": account.profile_id, "managed": True, "schedulable": True, "cdp": bool(endpoint.debugging_address)})
            except Exception as exc:
                states.append({"profile_id": account.profile_id, "managed": False, "schedulable": True, "error": str(exc)[:200]})
        active = [item for item in states if item.get("schedulable")]
        ok = bool(active) and all(item.get("managed") and item.get("cdp") for item in active)
        return jsonify({"status": "ready" if ok else "not_ready", "profiles": states}), 200 if ok else 503

    @app.get("/ready/session")
    def session_ready():
        worker.sync_schedulable_states(force=True)
        states = []
        for account in cfg.accounts:
            if not worker.is_schedulable(account):
                states.append({"profile_id": account.profile_id, "flow_authenticated": False, "schedulable": False})
                continue
            try:
                authenticated = worker.check_session(account)
                states.append({"profile_id": account.profile_id, "flow_authenticated": authenticated, "schedulable": True})
            except Exception as exc:
                states.append({"profile_id": account.profile_id, "flow_authenticated": False, "schedulable": True, "error": str(exc)[:200]})
        active = [item for item in states if item.get("schedulable")]
        ok = bool(active) and all(item.get("flow_authenticated") for item in active)
        return jsonify({"status": "ready" if ok else "not_ready", "profiles": states}), 200 if ok else 503

    @app.post("/v1/videos")
    @app.post("/videos")
    @app.post("/v1/video/generations")
    @app.post("/video/generations")
    @app.post("/v1/videos/generations")
    @app.post("/videos/generations")
    def generate():
        if job_request_account() is None:
            return error("invalid API key", 401, "authentication_error")
        body, extra_imgs = parse_flask_request_payload(request)
        if not isinstance(body, dict):
            return error("request body must be JSON or multipart/form-data", 400)
        if not cfg.image_generation_enabled and is_image_like_model(body.get("model")):
            return error(IMAGE_MAINTENANCE_MESSAGE, 400, code=IMAGE_MAINTENANCE_CODE)
        account = authenticate()
        if account is None:
            if bound_account() is not None or is_universal_request():
                return error("Service temporarily unavailable", 503, "server_error")
            return error("invalid API key", 401, "authentication_error")
        if not worker.is_schedulable(account):
            return error("account is not schedulable", 503, "account_unavailable")
        if extra_imgs and "images" not in body and "reference_images" not in body:
            body = dict(body, images=extra_imgs)
        try:
            normalized_body = normalize_video_request(body)
        except EndpointModelMismatchError as exc:
            return error(str(exc), 400, code=exc.code)
        except ValueError as exc:
            return error(str(exc), 400)
        job = store.create(account.profile_id, normalized_body)
        worker.start(job, account)
        base = public_base_url()
        return (
            jsonify(
                format_video_task_payload(
                    job_id=job.id,
                    raw_status="pending",
                    progress=0,
                    created_at=job.created_at,
                    updated_at=job.updated_at,
                    req_meta=normalized_body,
                    base_url=base,
                    openai_style=wants_openai_video_style(),
                )
            ),
            202,
        )

    @app.post("/v1/videos/<job_id>/remix")
    @app.post("/videos/<job_id>/remix")
    def remix_video(job_id: str):
        if job_request_account() is None:
            return error("invalid API key", 401, "authentication_error")
        body, _ = parse_flask_request_payload(request)
        if not isinstance(body, dict):
            return error("request body must be JSON", 400)
        if not cfg.image_generation_enabled and is_image_like_model(body.get("model")):
            return error(IMAGE_MAINTENANCE_MESSAGE, 400, code=IMAGE_MAINTENANCE_CODE)
        account = authenticate()
        if account is None:
            if bound_account() is not None or is_universal_request():
                return error("Service temporarily unavailable", 503, "server_error")
            return error("invalid API key", 401, "authentication_error")
        if not worker.is_schedulable(account):
            return error("account is not schedulable", 503, "account_unavailable")
        source_job = store.get(job_id)
        if source_job is None:
            return error("source video not found", 404, "not_found_error")
        prompt = str(body.get("prompt") or "").strip()
        if not prompt:
            return error("prompt is required for remix", 400)
        src_req = dict(source_job.request or {})
        merged = {
            "model": body.get("model") or src_req.get("requested_model") or src_req.get("model") or DEFAULT_VIDEO_MODEL,
            "prompt": prompt,
            "aspect_ratio": body.get("aspect_ratio") or src_req.get("aspect_ratio") or "16:9",
        }
        if body.get("seconds") or body.get("duration") or src_req.get("duration"):
            merged["duration"] = body.get("seconds") or body.get("duration") or src_req.get("duration")
        if body.get("resolution") or src_req.get("resolution"):
            merged["resolution"] = body.get("resolution") or src_req.get("resolution")
        try:
            normalized_body = normalize_video_request(merged)
        except EndpointModelMismatchError as exc:
            return error(str(exc), 400, code=exc.code)
        except ValueError as exc:
            return error(str(exc), 400)
        new_job = store.create(account.profile_id, normalized_body)
        worker.start(new_job, account)
        base = public_base_url()
        return (
            jsonify(
                format_video_task_payload(
                    job_id=new_job.id,
                    raw_status="pending",
                    progress=0,
                    created_at=new_job.created_at,
                    updated_at=new_job.updated_at,
                    req_meta=normalized_body,
                    base_url=base,
                    openai_style=True,
                )
            ),
            202,
        )

    @app.get("/v1/videos/<job_id>")
    @app.get("/videos/<job_id>")
    @app.get("/v1/video/generations/<job_id>")
    @app.get("/video/generations/<job_id>")
    @app.get("/v1/videos/generations/<job_id>")
    @app.get("/videos/generations/<job_id>")
    def status(job_id: str):
        account = job_request_account()
        if account is None:
            return error("invalid API key", 401, "authentication_error")
        job = store.get(job_id)
        if job is None:
            return error("video request not found", 404, "not_found_error")
        policy = content_policy_message(job.error_category, job.error or "", job.error_details.get("page_text", ""))
        if job.status == "failed" and policy:
            return error(policy, 403, "content_policy_violation")
        base = public_base_url()
        return jsonify(
            format_video_task_payload(
                job_id=job.id,
                raw_status=job.status,
                progress=job.progress,
                created_at=job.created_at,
                updated_at=job.updated_at,
                req_meta=job.request,
                base_url=base,
                openai_style=wants_openai_video_style(),
            )
        )

    @app.get("/v1/videos/<job_id>/content")
    @app.get("/videos/<job_id>/content")
    @app.get("/v1/video/generations/<job_id>/content")
    @app.get("/video/generations/<job_id>/content")
    @app.get("/v1/videos/generations/<job_id>/content")
    @app.get("/videos/generations/<job_id>/content")
    def content(job_id: str):
        account = job_request_account()
        if account is None:
            return error("invalid API key", 401, "authentication_error")
        job = store.get(job_id)
        if job is None:
            return error("video request not found", 404, "not_found_error")
        policy = content_policy_message(job.error_category, job.error or "", job.error_details.get("page_text", ""))
        if job.status == "failed" and policy:
            return error(policy, 403, "content_policy_violation")
        if job.status != "done":
            return error("video is not ready", 409)
        if not job.video_path:
            if (
                job.cloud_cached
                and request.headers.get("X-Flow-Local-Only") != "1"
                and cfg.cloud_hub_url
                and cfg.cluster_secret
            ):
                sess = requests.Session()
                sess.trust_env = False
                hdrs = {"X-Cluster-Secret": cfg.cluster_secret}
                rng = request.headers.get("Range")
                if rng:
                    hdrs["Range"] = rng
                upstream = sess.get(
                    f"{cfg.cloud_hub_url.rstrip('/')}/v1/cluster/cache/content/{job.id}",
                    headers=hdrs,
                    stream=True,
                    timeout=(6.0, 180.0),
                )
                if upstream.status_code >= 400:
                    code_up = upstream.status_code
                    upstream.close()
                    sess.close()
                    return error("cloud cached video unavailable", code_up)

                def _stream_cloud():
                    try:
                        for chunk in upstream.iter_content(chunk_size=256 * 1024):
                            if chunk:
                                yield chunk
                    finally:
                        upstream.close()
                        sess.close()

                out_hdrs = {}
                for h_name in ("Content-Type", "Content-Length", "Content-Range", "Accept-Ranges", "X-Flow-Cache"):
                    val = upstream.headers.get(h_name)
                    if val:
                        out_hdrs[h_name] = val
                return Response(
                    _stream_cloud(),
                    status=upstream.status_code,
                    headers=out_hdrs,
                    direct_passthrough=True,
                )
            return error("video is not ready", 409)
        path = Path(job.video_path).resolve()
        if not path.is_file():
            return error("video file is missing", 410, code="video_content_gone")
        return send_file(path, mimetype=mimetypes.guess_type(path.name)[0] or "video/mp4", conditional=True)

    def _attach_image_urls(items: list[dict], base: str) -> list[dict]:
        enriched = []
        for it in items:
            copied = dict(it)
            copied["url"] = f"{base}/v1/images/files/{it['image_id']}"
            enriched.append(copied)
        return enriched

    def _run_local_images_with_failover(primary_account, norm_req: dict) -> list[dict]:
        pool = image_quota_pool(str(norm_req.get("model") or ""), norm_req.get("image_size"))
        candidates = []
        if worker.is_schedulable(primary_account) and worker.is_model_pool_available(primary_account.profile_id, pool):
            candidates.append(primary_account)
        if is_universal_request() or len(cfg.accounts) > 1:
            for acc in cfg.accounts:
                if (
                    acc.profile_id != primary_account.profile_id
                    and acc.project_id
                    and worker.is_schedulable(acc)
                    and worker.is_model_pool_available(acc.profile_id, pool)
                ):
                    candidates.append(acc)
        if not candidates:
            # All local profiles are cooling down on this model's daily limit pool; try primary if schedulable or raise 429
            if not worker.is_model_pool_available(primary_account.profile_id, pool):
                raise FlowModelQuotaReachedError(
                    f"Flow daily quota reached for model {norm_req.get('model')} across available local profiles",
                    model=str(norm_req.get("model") or ""),
                    image_size=norm_req.get("image_size"),
                )
            candidates.append(primary_account)

        last_exc: Exception | None = None
        for idx, cand in enumerate(candidates):
            try:
                return worker.generate_images_sync(cand, norm_req)
            except FlowContentPolicyError:
                raise
            except FlowModelQuotaReachedError as q_exc:
                last_exc = q_exc
                if idx + 1 < len(candidates):
                    logging.warning(
                        "flow.image.local_failover from_profile=%s to_profile=%s reason=model_daily_quota pool=%s",
                        cand.profile_id,
                        candidates[idx + 1].profile_id,
                        pool,
                    )
                    continue
                raise
            except Exception as exc:
                last_exc = exc
                if is_unusual_activity_error(exc) and idx + 1 < len(candidates):
                    logging.warning(
                        "flow.image.local_failover from_profile=%s to_profile=%s reason=unusual_activity",
                        cand.profile_id,
                        candidates[idx + 1].profile_id,
                    )
                    continue
                raise
        assert last_exc is not None
        raise last_exc

    def _handle_sync_images(*, require_image: bool):
        if job_request_account() is None:
            return error("invalid API key", 401, "authentication_error")
        if not cfg.image_generation_enabled:
            return error(IMAGE_MAINTENANCE_MESSAGE, 400, code=IMAGE_MAINTENANCE_CODE)
        account = authenticate()
        if account is None:
            if bound_account() is not None or is_universal_request():
                return error("Service temporarily unavailable", 503, "server_error")
            return error("invalid API key", 401, "authentication_error")
        if not worker.is_schedulable(account):
            return error("account is not schedulable", 503, "account_unavailable")
        body, extra_imgs = parse_flask_request_payload(request)
        if not isinstance(body, dict):
            return error("request body must be JSON or multipart/form-data", 400)
        raw_model = body.get("model")
        if raw_model and is_video_model(raw_model):
            return error(
                f"model {raw_model!r} is a video model; use /v1/videos",
                400,
                code="video_model_requires_video_endpoint",
            )
        try:
            norm = normalize_openai_image_request(
                body,
                uploaded_images=extra_imgs,
                require_image=require_image,
                default_response_format="url",
            )
        except ValueError as exc:
            return error(str(exc), 400)
        try:
            imgs = _run_local_images_with_failover(account, norm)
        except FlowModelQuotaReachedError as exc:
            return error(str(exc), 429, "rate_limit_error", code="insufficient_quota")
        except FlowContentPolicyError as exc:
            return error(str(exc), 400, "invalid_request_error", code="content_policy_violation")
        except Exception as exc:
            return error(str(exc), 502, "upstream_error")
        base = public_base_url()
        enriched = _attach_image_urls(imgs, base)
        return jsonify(
            format_openai_images_response(
                enriched,
                response_format=norm["response_format"],
                prompt=norm["prompt"],
            )
        )

    @app.post("/v1/images/generations")
    @app.post("/images/generations")
    def images_generations():
        return _handle_sync_images(require_image=False)

    @app.post("/v1/images/edits")
    @app.post("/images/edits")
    def images_edits():
        return _handle_sync_images(require_image=True)

    def _handle_async_images(*, require_image: bool):
        if job_request_account() is None:
            return error("invalid API key", 401, "authentication_error")
        if not cfg.image_generation_enabled:
            return error(IMAGE_MAINTENANCE_MESSAGE, 400, code=IMAGE_MAINTENANCE_CODE)
        account = authenticate()
        if account is None:
            if bound_account() is not None or is_universal_request():
                return error("Service temporarily unavailable", 503, "server_error")
            return error("invalid API key", 401, "authentication_error")
        if not worker.is_schedulable(account):
            return error("account is not schedulable", 503, "account_unavailable")
        body, extra_imgs = parse_flask_request_payload(request)
        if not isinstance(body, dict):
            return error("request body must be JSON or multipart/form-data", 400)
        if str(body.get("stream") or "").lower() in {"true", "1"}:
            return error("streaming image requests cannot be submitted as async tasks", 400, code="image_task_stream")
        raw_model = body.get("model")
        if raw_model and is_video_model(raw_model):
            return error(
                f"model {raw_model!r} is a video model; use /v1/videos",
                400,
                code="video_model_requires_video_endpoint",
            )
        try:
            norm = normalize_openai_image_request(
                body,
                uploaded_images=extra_imgs,
                require_image=require_image,
                default_response_format="url",
            )
        except ValueError as exc:
            return error(str(exc), 400)
        task = async_images.submit(
            prompt=norm["prompt"],
            model=norm["model"],
            runner=lambda: _run_local_images_with_failover(account, norm),
        )
        resp = jsonify(AsyncImageTaskStore.submit_payload(task))
        resp.status_code = 202
        resp.headers["Location"] = f"/v1/images/tasks/{task.id}"
        resp.headers["Retry-After"] = "3"
        resp.headers["Cache-Control"] = "no-store"
        return resp

    @app.post("/v1/images/generations/async")
    @app.post("/images/generations/async")
    def images_generations_async():
        return _handle_async_images(require_image=False)

    @app.post("/v1/images/edits/async")
    @app.post("/images/edits/async")
    def images_edits_async():
        return _handle_async_images(require_image=True)

    @app.get("/v1/images/tasks/<task_id>")
    @app.get("/images/tasks/<task_id>")
    def images_task_poll(task_id: str):
        if job_request_account() is None:
            return error("invalid API key", 401, "authentication_error")
        if not cfg.image_generation_enabled:
            return error(IMAGE_MAINTENANCE_MESSAGE, 400, code=IMAGE_MAINTENANCE_CODE)
        task = async_images.get(task_id)
        if task is None:
            return error("image task not found", 404, "not_found_error")
        return jsonify(AsyncImageTaskStore.poll_payload(task, public_base_url()))

    @app.get("/v1/images/files/<path:image_id>")
    @app.get("/images/files/<path:image_id>")
    def serve_generated_image(image_id: str):
        safe_name = Path(image_id).name
        img_path = (store.root / "images" / safe_name).resolve()
        if not img_path.is_file():
            return error("image file not found", 404, "not_found_error")
        return send_file(
            img_path,
            mimetype=mimetypes.guess_type(img_path.name)[0] or "image/png",
            conditional=True,
        )

    @app.post("/v1/chat/completions")
    @app.post("/chat/completions")
    def chat_completions_image():
        if job_request_account() is None:
            return error("invalid API key", 401, "authentication_error")
        body = request.get_json(silent=True)
        if not isinstance(body, dict):
            return error("request body must be JSON", 400)
        raw_model = body.get("model")
        if raw_model and is_video_model(raw_model):
            return error(
                f"model {raw_model!r} is a video model; use /v1/videos",
                400,
                code="video_model_requires_video_endpoint",
            )
        if not cfg.image_generation_enabled:
            return error(IMAGE_MAINTENANCE_MESSAGE, 400, code=IMAGE_MAINTENANCE_CODE)
        account = authenticate()
        if account is None:
            if bound_account() is not None or is_universal_request():
                return error("Service temporarily unavailable", 503, "server_error")
            return error("invalid API key", 401, "authentication_error")
        if not worker.is_schedulable(account):
            return error("account is not schedulable", 503, "account_unavailable")
        try:
            norm = normalize_chat_image_request(body)
        except ValueError as exc:
            return error(str(exc), 400)
        try:
            imgs = _run_local_images_with_failover(account, norm)
        except FlowModelQuotaReachedError as exc:
            return error(str(exc), 429, "rate_limit_error", code="insufficient_quota")
        except FlowContentPolicyError as exc:
            return error(str(exc), 400, "invalid_request_error", code="content_policy_violation")
        except Exception as exc:
            return error(str(exc), 502, "upstream_error")
        enriched = _attach_image_urls(imgs, public_base_url())
        return jsonify(format_chat_image_response(enriched, model=norm["model"]))

    @app.post("/v1beta/models/<path:model_action>")
    @app.post("/v1/models/<path:model_action>")
    def gemini_predict_long_running(model_action: str):
        if job_request_account() is None:
            return google_error("Invalid API key", 401)
        if ":" not in model_action:
            return google_error("Unsupported Gemini model action", 404)
        model_segment, action = model_action.rsplit(":", 1)
        if not cfg.image_generation_enabled and is_image_like_model(model_segment):
            return google_error(IMAGE_MAINTENANCE_MESSAGE, 400)
        if action == "countTokens":
            return jsonify({"totalTokens": 32}), 200
        body = request.get_json(silent=True)
        if not isinstance(body, dict):
            return google_error("Request body must be JSON", 400)
        if action in {"generateContent", "streamGenerateContent"}:
            if is_video_model(model_segment):
                return google_error(
                    f"Model {model_segment!r} is a video model; use :predictLongRunning", 400
                )
            if not cfg.image_generation_enabled:
                return google_error(IMAGE_MAINTENANCE_MESSAGE, 400)
        account = authenticate()
        if account is None:
            if bound_account() is not None or is_universal_request():
                return google_error("Service temporarily unavailable", 503)
            return google_error("Invalid API key", 401)
        if not worker.is_schedulable(account):
            return google_error("Account is not schedulable", 503)
        if action in {"generateContent", "streamGenerateContent"}:
            try:
                norm_img = normalize_gemini_image_request(body, model_override=model_segment)
            except ValueError as exc:
                return google_error(str(exc), 400)
            try:
                imgs = _run_local_images_with_failover(account, norm_img)
            except FlowModelQuotaReachedError as exc:
                return google_error(str(exc), 429)
            except FlowContentPolicyError as exc:
                return google_error(str(exc), 400)
            except Exception as exc:
                return google_error(str(exc), 502)
            return jsonify(
                format_gemini_generate_content_response(imgs, model=norm_img["model"])
            ), 200

        if action not in {"predictLongRunning", "generateVideos"}:
            return google_error(
                f"Unsupported Gemini action {action!r}; use predictLongRunning or generateContent",
                404,
            )
        try:
            normalized_body = normalize_video_request(body, model_override=model_segment)
        except ValueError as exc:
            return google_error(str(exc), 400)
        job = store.create(account.profile_id, normalized_body)
        worker.start(job, account)
        return jsonify(
            {
                "name": gemini_operation_name(normalized_body["requested_model"], job.id),
                "done": False,
            }
        ), 200

    @app.get("/v1beta/operations/<job_id>")
    @app.get("/v1beta/models/<model_name>/operations/<job_id>")
    def gemini_operation_status(job_id: str, model_name: str | None = None):
        account = job_request_account()
        if account is None:
            return google_error("Invalid API key", 401)
        job = store.get(job_id)
        if job is None:
            return google_error("Operation not found", 404)
        policy = content_policy_message(
            job.error_category, job.error or "", job.error_details.get("page_text", "")
        )
        base = public_base_url()
        return jsonify(
            gemini_operation_payload(job, base, model_hint=model_name, policy_error=policy)
        )

    @app.get("/v1beta/files/<path:file_action>")
    def gemini_file_download(file_action: str):
        account = job_request_account()
        if account is None:
            return google_error("Invalid API key", 401)
        job_id = file_action.split(":", 1)[0].split("/", 1)[0].strip()
        job = store.get(job_id)
        if job is None:
            return google_error("File not found", 404)
        policy = content_policy_message(
            job.error_category, job.error or "", job.error_details.get("page_text", "")
        )
        if job.status == "failed" and policy:
            return google_error(policy, 403)
        if job.status != "done" or not job.video_path:
            return google_error("Video is not ready", 409)
        path = Path(job.video_path).resolve()
        if not path.is_file():
            return google_error("Video file is missing", 410)
        return send_file(
            path,
            mimetype=mimetypes.guess_type(path.name)[0] or "video/mp4",
            conditional=True,
        )

    @app.get("/v1/flow/quota")
    def quota():
        bound = bound_account()
        if bound is None:
            return error("invalid API key", 401, "authentication_error")
        # A disabled account never causes browser traffic. A human may turn
        # its switch on after replenishing credits and request a balance check;
        # generation stays blocked until that check verifies at least 15.
        refresh = request.args.get("refresh", "0").lower() not in {"0", "false", "no"}
        snapshot = (worker.refresh_quota(bound) if refresh and worker.can_probe_quota(bound)
                    else worker.quota.get(bound.profile_id))
        if snapshot is None:
            snapshot = worker.quota.update(bound.profile_id, bound.quota_total, bound.quota_total, "initial")
        return jsonify(
            {
                "profile_id": snapshot.profile_id,
                "available": snapshot.available,
                "quota_limit": snapshot.total,
                "quota_used": snapshot.used,
                "quota_remaining": snapshot.remaining,
                "usage_percent": snapshot.usage_percent,
                "source": snapshot.source,
                "updated_at": snapshot.updated_at,
            }
        )

    def authenticate_cluster() -> bool:
        expected = cfg.cluster_secret
        if not expected:
            return False
        provided = (request.headers.get("X-Cluster-Secret") or "").strip()
        if not provided:
            provided = extract_token()
        return bool(provided and secrets.compare_digest(expected, provided))

    @app.get("/internal/node/snapshot")
    def internal_node_snapshot():
        if not authenticate_cluster():
            return error("invalid cluster secret", 401, "authentication_error")
        return jsonify(worker.node_snapshot())

    @app.post("/internal/node/sync")
    def internal_node_sync():
        if not authenticate_cluster():
            return error("invalid cluster secret", 401, "authentication_error")
        body = request.get_json(silent=True) or {}
        switches = body.get("switches")
        if isinstance(switches, dict):
            parsed: dict[int, bool] = {}
            for k, v in switches.items():
                try:
                    parsed[int(k)] = bool(v)
                except (TypeError, ValueError):
                    continue
            worker.apply_hub_switches(parsed)
        return jsonify(worker.node_snapshot())

    @app.post("/internal/jobs/submit")
    def internal_jobs_submit():
        if not authenticate_cluster():
            return error("invalid cluster secret", 401, "authentication_error")
        envelope = request.get_json(silent=True)
        if not isinstance(envelope, dict):
            return error("request body must be JSON", 400)
        raw_req = envelope.get("request") if isinstance(envelope.get("request"), dict) else envelope
        custom_job_id = str(envelope.get("job_id") or "").strip() or None
        preferred_profile_id = envelope.get("profile_id")
        disable_local_reassign = bool(envelope.get("disable_local_reassign", False))
        try:
            normalized_body = normalize_video_request(raw_req)
        except ValueError as exc:
            return error(str(exc), 400)
        normalized_body["_cluster_dispatched"] = True
        if disable_local_reassign:
            normalized_body["_disable_local_reassign"] = True

        target_account = None
        if preferred_profile_id is not None:
            cand = next((a for a in cfg.accounts if a.profile_id == int(preferred_profile_id)), None)
            if cand is not None and worker.is_schedulable(cand):
                target_account = cand
        if target_account is None:
            target_account = worker.resolve_universal_account()
        if target_account is None:
            return error("no schedulable profile on node", 503, "account_unavailable")

        job = store.create(target_account.profile_id, normalized_body, job_id=custom_job_id)
        worker.start(job, target_account)
        return (
            jsonify(
                {
                    "id": job.id,
                    "request_id": job.id,
                    "node_id": cfg.node_id,
                    "profile_id": target_account.profile_id,
                    "status": "pending",
                }
            ),
            202,
        )

    @app.get("/internal/jobs/<job_id>")
    def internal_job_status(job_id: str):
        if not authenticate_cluster():
            return error("invalid cluster secret", 401, "authentication_error")
        job = store.get(job_id)
        if job is None:
            return error("video request not found", 404, "not_found_error")
        policy = content_policy_message(
            job.error_category, job.error or "", job.error_details.get("page_text", "")
        )
        base = request.host_url.rstrip("/")
        video_ready = bool(
            job.status == "done"
            and (job.cloud_cached or (job.video_path and Path(job.video_path).is_file()))
        )
        return jsonify(
            {
                "id": job.id,
                "node_id": cfg.node_id,
                "profile_id": job.profile_id,
                "status": job.status,
                "progress": job.progress,
                "created_at": job.created_at,
                "updated_at": job.updated_at,
                "submitted": bool(
                    (not job.pre_submit_unbilled and job.submitted.is_set())
                    or job.flow_media_id
                    or job.generation_completed
                ),
                "pre_submit_unbilled": bool(job.pre_submit_unbilled),
                "generation_completed": bool(job.generation_completed),
                "cloud_cached": bool(job.cloud_cached),
                "flow_media_id": job.flow_media_id,
                "flow_project_id": job.flow_project_id,
                "error_category": job.error_category,
                "error": job.error,
                "policy_error": policy,
                "video_ready": video_ready,
                "duration": (job.request or {}).get("duration"),
                "timings": job.timings,
                "public": job.public(base),
            }
        )

    @app.get("/internal/jobs/<job_id>/content")
    def internal_job_content(job_id: str):
        if not authenticate_cluster():
            return error("invalid cluster secret", 401, "authentication_error")
        job = store.get(job_id)
        if job is None:
            return error("video request not found", 404, "not_found_error")
        if job.status != "done" or not job.video_path:
            return error("video is not ready", 409)
        path = Path(job.video_path).resolve()
        if not path.is_file():
            return error("video file is missing", 410)
        return send_file(
            path,
            mimetype=mimetypes.guess_type(path.name)[0] or "video/mp4",
            conditional=True,
        )

    @app.post("/internal/images/generate")
    def internal_images_generate():
        if not authenticate_cluster():
            return error("invalid cluster secret", 401, "authentication_error")
        envelope = request.get_json(silent=True)
        if not isinstance(envelope, dict):
            return error("request body must be JSON", 400)
        raw_req = envelope.get("request") if isinstance(envelope.get("request"), dict) else envelope
        preferred_profile_id = envelope.get("profile_id")

        pool = image_quota_pool(str(raw_req.get("model") or ""), raw_req.get("image_size"))
        target_account = None
        if preferred_profile_id is not None:
            cand = next((a for a in cfg.accounts if a.profile_id == int(preferred_profile_id)), None)
            if cand is not None and worker.is_schedulable(cand):
                if not worker.is_model_pool_available(cand.profile_id, pool):
                    return error(
                        f"Profile {cand.profile_id} daily limit for pool {pool} is cooling down",
                        429,
                        "rate_limit_error",
                        code="model_daily_quota_reached",
                    )
                target_account = cand
        if target_account is None:
            for acc in cfg.accounts:
                if acc.project_id and worker.is_schedulable(acc) and worker.is_model_pool_available(acc.profile_id, pool):
                    target_account = acc
                    break
        if target_account is None:
            target_account = worker.resolve_universal_account()
        if target_account is None:
            return error("no schedulable profile on node", 503, "account_unavailable")
        if not worker.is_model_pool_available(target_account.profile_id, pool):
            return error(
                f"Profile {target_account.profile_id} daily limit for pool {pool} is cooling down",
                429,
                "rate_limit_error",
                code="model_daily_quota_reached",
            )

        try:
            images = worker.generate_images_sync(target_account, raw_req)
        except FlowModelQuotaReachedError as exc:
            return error(str(exc), 429, "rate_limit_error", code="model_daily_quota_reached")
        except FlowContentPolicyError as exc:
            return error(str(exc), 400, "invalid_request_error", code="content_policy_violation")
        except Exception as exc:
            if is_unusual_activity_error(exc):
                return error(str(exc), 429, "rate_limit_error", code="profile_unusual_activity")
            return error(str(exc), 502, "upstream_error")
        return jsonify(
            {
                "node_id": cfg.node_id,
                "profile_id": target_account.profile_id,
                "images": images,
            }
        )

    @app.get("/internal/logs/recent")
    def internal_logs_recent():
        if not authenticate_cluster():
            return error("invalid cluster secret", 401, "authentication_error")
        max_lines = max(20, min(500, int(request.args.get("lines") or 120)))
        logs_root = Path(__file__).resolve().parents[1] / "logs"

        def _tail_file(p: Path, limit: int) -> list[str]:
            if not p.is_file():
                return []
            try:
                with p.open("rb") as fh:
                    fh.seek(0, 2)
                    size = fh.tell()
                    fh.seek(max(0, size - 98304), 0)
                    chunk = fh.read().decode("utf-8", errors="replace")
                return chunk.splitlines()[-limit:]
            except Exception as exc:
                return [f"[read error: {exc}]"]

        # Read-only scan of 15 most recently modified local job JSONs (<256 KiB) without touching JobStore
        recent_local_jobs: list[dict[str, object]] = []
        jobs_dir = data_root / "jobs"
        if jobs_dir.is_dir():
            candidates = sorted(
                (p for p in jobs_dir.glob("*.json") if p.is_file()),
                key=lambda x: x.stat().st_mtime,
                reverse=True,
            )[:15]
            for jp in candidates:
                try:
                    if jp.stat().st_size > 262144:
                        continue
                    raw_j = json.loads(jp.read_text(encoding="utf-8"))
                    req_obj = raw_j.get("request") or {}
                    recent_local_jobs.append(
                        {
                            "job_id": raw_j.get("id") or jp.stem,
                            "node_id": raw_j.get("node_id") or cfg.node_id,
                            "profile_id": raw_j.get("profile_id"),
                            "status": raw_j.get("status"),
                            "progress": raw_j.get("progress", 0),
                            "created_at": raw_j.get("created_at"),
                            "updated_at": raw_j.get("updated_at"),
                            "model": req_obj.get("requested_model") or req_obj.get("model"),
                            "duration": req_obj.get("duration"),
                            "aspect_ratio": req_obj.get("aspect_ratio"),
                            "prompt": str(req_obj.get("prompt") or "")[:160],
                            "error_category": raw_j.get("error_category"),
                            "error": raw_j.get("error"),
                            "timings": raw_j.get("timings") or {},
                        }
                    )
                except Exception:
                    continue

        return jsonify(
            {
                "node_id": cfg.node_id,
                "browser_provider": cfg.browser_provider,
                "browser_engine": cfg.browser_engine,
                "out_log": _tail_file(logs_root / "adapter.out.log", max_lines),
                "err_log": _tail_file(logs_root / "adapter.err.log", min(max_lines, 80)),
                "recent_jobs": recent_local_jobs,
            }
        )

    return app


def should_init_local_sub2api_db(config: Config, env_path: Path | None = None) -> bool:
    """Only touch a co-located Sub2API Postgres DB when local Sub2API mode is actually configured."""
    if config.cluster_secret:
        return False
    if not any(a.sub2api_account_id is not None for a in config.accounts):
        return False
    from .sub2api import Sub2APIClient

    resolved_env = env_path if env_path is not None else Sub2APIClient().env_path
    return resolved_env.is_file()


def main() -> None:
    import sys
    from waitress import serve

    logs_dir = Path(__file__).resolve().parents[1] / "logs"
    logs_dir.mkdir(parents=True, exist_ok=True)
    sys.stdout = open(logs_dir / "adapter.out.log", "a", encoding="utf-8", buffering=1, errors="replace")
    sys.stderr = open(logs_dir / "adapter.err.log", "a", encoding="utf-8", buffering=1, errors="replace")
    logging.basicConfig(
        stream=sys.stdout,
        level=logging.INFO,
        format="%(asctime)s [%(levelname)-8s] %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
        force=True,
    )

    config = load_config()
    if should_init_local_sub2api_db(config):
        from .sub2api import Sub2APIClient

        try:
            Sub2APIClient().ensure_schedule_versions()
        except Exception:
            logging.exception("flow.sub2api.schedule_versions_init_failed")
    else:
        logging.info(
            "flow.startup mode=%s node_id=%s accounts=%s",
            "cluster" if config.cluster_secret or config.cluster_database_url else "standalone",
            config.node_id,
            len(config.accounts),
        )
    serve(create_app(config, start_background=True), host=config.host, port=config.port, threads=8)


if __name__ == "__main__":
    main()
