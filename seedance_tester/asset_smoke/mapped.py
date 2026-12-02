"""可组合的素材链路：上传 → 可选就绪轮询 → 引用生成 → 下载。"""
from __future__ import annotations

from contextlib import nullcontext
import time
import uuid

from .base_client import AssetApiError, BaseClient, ExchangeRecorder
from .logger import SmokeLogger
from .reporter import SmokeReporter, file_sha256
from .video_client import make_video_client
from ..protocol_mapping import build_request, extract_response
from ..protocol_transport import RETRYABLE_POLL_STATUSES

STEP_META = {
    "upload": ("mapped-upload", "asset", "按渠道定义上传素材"),
    "wait_ready": ("mapped-wait-ready", "asset", "按渠道状态映射等待素材就绪"),
    "render": ("submit-video", "video", "引用素材提交视频生成"),
    "download": ("download-video", "video", "轮询视频任务并下载产物"),
}


def step_plan(spec):
    return {i: STEP_META[action] for i, action in enumerate(spec["definition"]["assets"]["workflow"], 1)}


class MappedAssetClient(BaseClient):
    def __init__(self, settings, recorder=None):
        super().__init__(settings.asset_base_url or settings.base_url, settings.api_key,
                         timeout=settings.request_timeout, recorder=recorder)
        self.definition = settings.effective_spec["definition"]
        self.credentials = {"api_key": settings.api_key, "access_key": settings.ark_access_key,
                            "secret_key": settings.ark_secret_key}
        if self.definition["auth"]["plugin"] != "bearer":
            self.session.headers.pop("Authorization", None)

    def execute(self, name, context, file_path=None):
        operation = self.definition["assets"][name]
        wire = build_request(operation, self.base_url, context, self.definition["auth"], self.credentials)
        multipart = operation.get("encoding") == "multipart"
        with file_path.open("rb") if multipart and file_path else nullcontext() as source:
            if multipart:
                if source is None:
                    raise ValueError("multipart 上传需要本地文件")
                wire["files"] = {operation.get("file_field", "file"): (file_path.name, source)}
                wire["headers"]["Content-Type"] = None  # requests 按实际 boundary 生成。
            response = self.request(wire["method"], "", wire=wire)
        try:
            raw = response.json()
        except ValueError as exc:
            raise AssetApiError("素材接口返回非 JSON", status_code=response.status_code) from exc
        result = extract_response(operation, raw, response.status_code)
        if result.get("error") or result.get("state") == "FAILED":
            raise AssetApiError(str(result.get("error") or result.get("status")),
                                status_code=response.status_code, response_body=raw)
        return result, self.extract_request_id(response, raw)


def run_mapped(args, settings):
    from .runner import _close_step, _fetch_test_image
    settings.prepare_output_dir()
    logger = SmokeLogger(log_file=settings.log_path)
    reporter = SmokeReporter(settings.task_tag, settings.output_dir)
    recorder = ExchangeRecorder()
    reporter.recorder = recorder
    spec = settings.effective_spec
    definition = spec["definition"]
    client = MappedAssetClient(settings, recorder)
    video = make_video_client(settings, recorder)
    context = {"image_url": settings.test_image_url, "name": "smoke-" + uuid.uuid4().hex}
    ready, task_id = False, ""
    job_id = "mapped-" + uuid.uuid4().hex
    reporter.effective_params = {"protocol": settings.protocol, "base_url": settings.base_url,
                                 "model": settings.video_model, "definition": definition,
                                 "resolution": settings.video_resolution, "duration_s": settings.video_duration}
    reporter.notes = ["执行档案声明的素材操作与视频映射；素材资源保留供复查。"]
    try:
        for no, action in enumerate(definition["assets"]["workflow"], 1):
            case_id, group, note = STEP_META[action]
            step = reporter.new_step(no, note, case_id=case_id, group=group, note=note)
            try:
                if action in ("render", "download") and args.skip_video:
                    step.skip("按 --skip-video 跳过")
                elif action == "upload":
                    operation = definition["assets"]["upload"]
                    local = _fetch_test_image(settings, logger, url=settings.test_image_url, dest_name="mapped_input.png") if operation.get("encoding") == "multipart" else None
                    result, request_id = client.execute("upload", context, local)
                    asset_id = result.get("asset_id")
                    if isinstance(asset_id, bool) or not isinstance(asset_id, (str, int)) or str(asset_id) == "":
                        raise ValueError("上传未返回有效素材 ID")
                    context["asset_id"] = str(asset_id)
                    ready = "query" not in definition["assets"]
                    reporter.retained["asset_id"] = context["asset_id"]
                    step.resources = {"asset_id": context["asset_id"]}
                    step.finish(True, request_id=request_id)
                elif action == "wait_ready" and context.get("asset_id"):
                    deadline = time.monotonic() + settings.asset_poll_timeout
                    while time.monotonic() < deadline:
                        try:
                            result, request_id = client.execute("query", context)
                        except AssetApiError as exc:
                            if exc.status_code not in RETRYABLE_POLL_STATUSES:
                                raise
                            result = {"state": "WAITING"}
                        if result.get("asset_id") is not None and str(result["asset_id"]) != context["asset_id"]:
                            raise ValueError("素材查询返回的 ID 与上传 ID 不一致")
                        if result.get("state") == "SUCCESS":
                            ready = True
                            step.finish(True, request_id=request_id)
                            break
                        time.sleep(min(settings.asset_poll_interval, max(0, deadline - time.monotonic())))
                    if not ready:
                        raise ValueError("等待素材就绪超时")
                elif action == "render" and ready:
                    result, request_id = video.submit_video_generation(settings.video_model, settings.video_prompt,
                        asset_id=context["asset_id"], duration=settings.video_duration,
                        resolution=settings.video_resolution, ratio=settings.video_ratio)
                    task_id = result["id"]
                    reporter.retained["video_task_id"] = task_id
                    step.resources = {"task_id": task_id}
                    step.finish(True, request_id=request_id)
                elif action == "download" and task_id:
                    _, url, request_id = video.wait_for_video_completed(task_id, settings.video_poll_timeout, settings.video_poll_interval)
                    size = video.download_video(url, settings.video_output_path)
                    if size <= 0:
                        raise ValueError("视频文件为空")
                    step.videos = [{"file": settings.video_output_path.name, "sha256": file_sha256(settings.video_output_path),
                                    "previewable": True, "format": "mp4", "bytes": size}]
                    step.saved_files = [settings.video_output_path.name]
                    reporter.retained["local_video_path"] = str(settings.video_output_path)
                    step.finish(True, request_id=request_id)
                else:
                    step.skip("前置步骤未成功，本步骤无法执行")
            except Exception as exc:
                step.finish(False, error_message=str(exc))
            _close_step(reporter, step)
    finally:
        client.session.close()
        video.session.close()
        reporter.finish()
        reporter.save_retained_assets_json(settings.retained_assets_path, job_id=job_id,
            target={"base_url": settings.base_url, "model": settings.video_model}, methodology="mapped-asset-v1")
        reporter.generate_markdown_report(settings.report_path)
    return 1 if reporter.failed or reporter.error else 0
