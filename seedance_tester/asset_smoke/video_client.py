"""素材引用视频生成：提交 asset:// 任务、轮询状态、流式下载。

为什么不用 ``seedance_tester.client`` 的协议客户端：那些客户端按 ``api.type``
（ark/openai_video/minimax/qianfan）拼报文，而素材库这条链路的报文形状按接入
这里单独一个精简客户端，只做这一件事（报文族按 protocols.py 注册表的 video_style 维度分发）：
这里单独一个精简客户端，只做这一件事：

  gateway — POST/GET ``/v1/video/generations``，参数包在 ``metadata`` 里，响应壳
            ``{code, data:{status(大写), result_url}}``；
  ztuo    — 正拓智能原生：POST/GET ``/api/v3/contents/generations/tasks``，参数在顶层
            ``content[{type, text|image_url, role}]``，响应是裸任务对象
            ``{id, status(小写), content:{video_url}}``，终态含 cancelled/expired。
  xinlingxi — 新灵犀 LXRouter：视频部分与 ztuo 完全同路径同报文（Ark 兼容），
            仅素材 Action 路径不同（见 asset_client）；
  sandai-native — Sand AI 原生 /v2：提交 ``parts[]`` + ``aspectRatio``（无 content[]、
            无 role），创建回 **202**，轮询 ``{status, output.videoUrl}``，
            取消态拼写为单 L 的 ``canceled``。

端点路径与报文族按 ``protocols.py`` 注册表的 ``video_style`` 等维度分发，
新增同族协议不改本文件。
"""
from __future__ import annotations

import dataclasses

import random
import time
import uuid
from pathlib import Path
from typing import Any, Dict, Optional, Tuple

from ..protocol_urls import origin
from ..protocol_transport import fetch_media, RETRYABLE_POLL_STATUSES
from ..protocol_generation import build_payload, parse_task

from .base_client import AssetApiError, BaseClient, describe_non_json_body
from .protocols import PROTOCOL_NAMES, get_protocol

SUCCESS_STATUSES = ("SUCCESS", "COMPLETED", "SUCCEEDED")
FAILED_STATUSES = ("FAILURE", "FAILED")
# Ark 原生族（video_style=ark_native，正拓/新灵犀等）：顶层 content[] 提交、
# 裸任务对象轮询。终态（小写）：succeeded 出片（service-inference /v2 用
# completed，同义）；failed/cancelled/expired 都应立即判失败，否则会被当成
# 进行中空转到轮询超时。
ARK_SUCCESS = ("succeeded", "completed")
# 终态失败：timeout 是供应商侧超时（SP AI/sky-video 文档明列为终态），不识别会
# 空转到本地轮询超时，把明确失败拖成 600 秒。
ARK_FAILED = ("failed", "cancelled", "expired", "timeout")
# Sand AI 原生族（video_style=sandai_native，/v2/generations）：状态
# queued/processing/succeeded/failed/**canceled**。取消态是单 L 的 canceled，
# 与 ark 族双 L 的 cancelled 不是同一拼写——照抄 ark 分支会把这个终态当"仍在
# 生成"一路空转到轮询超时（2026-11-30 接入时按官方文档逐字核对）。原生接口
# 没有 progress 字段，也没有 cancelled/expired 之外的终态。
SANDAI_SUCCESS = ("succeeded",)
SANDAI_FAILED = ("failed", "canceled")

# 轮询可退避的状态码：429 限流与 5xx 网关/上游抖动都是**暂时性**的，不该一次
# 就把整跑判死。2026-11-30 实测 magi-doubao 网关在上游读不到响应体时回
# HTTP 429 + {"code":"read_response_body_failed"}，按硬失败处理会让一个刚入队
# 的合法任务直接 FAIL。
#
# 只作用于**查询**：创建任务非幂等，重试会产生重复任务并重复计费，供应商文档
# 也明确写了"超时/5xx 后不要自动重发"——提交侧一律不重试。
RETRYABLE_STATUS = RETRYABLE_POLL_STATUSES
# 退避上限：文档建议 10/20/40s 递增、上限 60s 并加抖动。
RETRY_BACKOFF_CAP = 60


def upstream_task_id(task_data: Any) -> Optional[str]:
    """提取上游厂商官方任务号（如火山 ``cgt-`` 号）。

    service-inference /v2 在 ``task.metadata.id`` 里透传上游任务号（实测
    2026-11-04：mvt-4936bc452b56424e ↔ cgt-20261104142334-ie59a 配对留档于
    轮询响应原文）；直连原生协议（ztuo/xinlingxi）的 task_data.id 本身就是
    上游号，此时返回 None——调用方已有的 task_id 即官方号。无 metadata 返回 None。
    """
    if not isinstance(task_data, dict):
        return None
    meta = task_data.get("metadata")
    if isinstance(meta, dict) and meta.get("id"):
        return str(meta["id"])
    return None


def _origin(url: str) -> Tuple[str, str, int]:
    return origin(url)



def _describe_error_body(data: Any, status_code: int) -> str:
    """从错误响应体里提炼可用信息。

    不同族的错误形状不一样，逐个试——只取 message/message 等价物，别把整个
    响应体砸进 message（证据包里本来就有原文）。

    实测 2026-11-30（magi-doubao 429）：
      {"error":{"message":"status code error","type":"aigateway_error",
                "requestid":"...","code":"read_response_body_failed"}}
    只报 "HTTP 429" 会把"网关读不到上游响应体"这个关键线索丢掉，排查方向
    会被误导向"渠道限流/地址填错"。
    """
    if not isinstance(data, dict):
        return f"HTTP {status_code}"
    err = data.get("error")
    if isinstance(err, dict):
        msg = err.get("message") or err.get("code")
        code = err.get("code")
        etype = err.get("type")
        if msg:
            extra = " / ".join(x for x in (etype, code) if x and x != msg)
            return f"{msg}（HTTP {status_code}{'，' + extra if extra else ''}）"
    for key in ("message", "msg", "detail", "error_description"):
        if isinstance(data.get(key), str) and data[key]:
            return f"{data[key]}（HTTP {status_code}）"
    if isinstance(err, str) and err:
        return f"{err}（HTTP {status_code}）"
    return f"HTTP {status_code}"


class VideoClient(BaseClient):
    def __init__(self, base_url: str, api_key: str, timeout: int = 30,
                 recorder=None, protocol: str = "gateway", request_signer=None,
                 spec: Optional[Dict[str, Any]] = None):
        super().__init__(base_url, api_key, timeout=timeout, recorder=recorder,
                         request_signer=request_signer)
        spec = spec if spec is not None else get_protocol(protocol)
        if spec is None:
            raise ValueError(f"未知接口协议: {protocol!r}（注册表支持：{', '.join(PROTOCOL_NAMES)}）")
        self.protocol = protocol
        self.video_style = spec["video_style"]
        self.submit_endpoint = spec["video_submit_endpoint"]
        self.status_template = spec["video_status_endpoint"]
        # 部分网关要求提交带 Idempotency-Key（如 SP AI/sky-video：缺了直接 400）。
        # 我们从不自动重发提交，所以每次新生成一个即可；只对声明了该维度的协议发。
        self.requires_idempotency_key = bool(spec.get("requires_idempotency_key"))

    def build_payload(self, model: str, prompt: str, asset_id: str = "",
                      duration: int = 5, resolution: str = "720p",
                      ratio: str = "16:9", image_url: str = "",
                      image_role: str = "reference_image") -> Dict[str, Any]:
        return build_payload(self.video_style, model, prompt,
                             {"duration": duration, "resolution": resolution, "ratio": ratio},
                             asset_id=asset_id, image_url=image_url, image_role=image_role)


    def submit_video_generation(
        self,
        model: str,
        prompt: str,
        asset_id: str = "",
        duration: int = 5,
        resolution: str = "720p",
        ratio: str = "16:9",
        image_url: str = "",
        image_role: str = "reference_image",
    ) -> Tuple[Dict[str, Any], str]:
        """提交视频任务；asset_id 写 ``asset://``、image_url 写公网直链，空 = 直出。"""
        payload = self.build_payload(model, prompt, asset_id, duration, resolution,
                                     ratio, image_url=image_url, image_role=image_role)

        extra_headers = None
        if self.requires_idempotency_key:
            # uuid4 hex 满足 1–128 位 [A-Za-z0-9._:-] 的约束。
            extra_headers = {"Idempotency-Key": uuid.uuid4().hex}
        resp = self.request("POST", self.submit_endpoint, data=payload,
                            headers=extra_headers)
        header_req_id = resp.headers.get("X-Oneapi-Request-Id") or ""
        try:
            data = resp.json()
        except Exception:
            raise AssetApiError(
                message=f"提交视频生成返回非合法 JSON (HTTP {resp.status_code}): {describe_non_json_body(resp)}",
                status_code=resp.status_code,
                request_id=header_req_id,
                action="SubmitVideoGeneration",
            )

        req_id = self.extract_request_id(resp, data) or header_req_id
        # 202 Accepted 也是成功：Sand 原生 /v2 创建任务回 202 + Location 头
        # （方舟兼容族回 200）。只认 200 会把刚刚入队的正常提交判成失败。
        if resp.status_code not in (200, 202):
            err = data.get("error") if isinstance(data, dict) else None
            err_msg = err.get("message") if isinstance(err, dict) else (
                data.get("message", resp.text) if isinstance(data, dict) else resp.text
            )
            raise AssetApiError(
                message=f"视频生成任务提交失败: {err_msg}",
                status_code=resp.status_code,
                request_id=req_id,
                action="SubmitVideoGeneration",
                response_body=data,
            )
        # service-inference /v2 把任务对象包在 {"task": {...}} 壳里（ztuo/xinlingxi
        # 为裸对象、gateway 壳无 task 键，均不受影响）；统一剥壳后 runner 按
        # task_id / id 提取的既有逻辑不变。
        task = data.get("task") if isinstance(data.get("task"), dict) else None
        return task or data, req_id

    def get_video_generation_status(self, task_id: str) -> Tuple[Dict[str, Any], str]:
        resp = self.request("GET", self.status_template.format(task_id=task_id))
        header_req_id = resp.headers.get("X-Oneapi-Request-Id") or ""
        try:
            data = resp.json()
        except Exception:
            raise AssetApiError(
                message=f"查询视频状态返回非合法 JSON (HTTP {resp.status_code}): {describe_non_json_body(resp)}",
                status_code=resp.status_code,
                request_id=header_req_id,
                action="GetVideoGenerationStatus",
            )

        req_id = self.extract_request_id(resp, data) or header_req_id
        # Ark 原生族（ztuo/xinlingxi）：裸任务对象没有 code 键（None 视为成功），
        # gateway 壳带 code=success/0/200；错误时 code 为业务错误码 + message。
        # service-inference /v2 的任务对象包在 {"task": {...}} 壳里且无 code 键，
        # 剥壳后再取状态（与提交侧同款，对既有三族无影响）。
        code = data.get("code") if isinstance(data, dict) else None
        if resp.status_code != 200 or code not in ("success", 0, 200, None):
            raise AssetApiError(
                message=f"查询视频生成状态失败: {_describe_error_body(data, resp.status_code)}",
                status_code=resp.status_code,
                request_id=req_id,
                action="GetVideoGenerationStatus",
                response_body=data,
            )
        node = data.get("data")
        if not isinstance(node, dict):
            node = data.get("task")
        return node if isinstance(node, dict) else data, req_id

    def wait_for_video_completed(self, task_id: str, timeout: int = 600, interval: int = 10,
                                 callback=None) -> Tuple[Dict[str, Any], str, str]:
        """轮询到出片，返回 (任务数据, 视频 URL, RequestId)。

        查询遇 429/5xx 时**退避重试**而不是判死：文档要求 10/20/40s 递增、上限
        60s 并加抖动，且查询是只读幂等的，重试无副作用。实测 2026-11-30：网关
        在上游读不到响应体时回 429 + read_response_body_failed，任务其实仍在正常
        渲染，重试就能拿到结果——按硬失败处理等于把限流误报成"渠道不可用"。
        退避期间计入 timeout 总时长，不会因为重试而无限拉长等待。
        """
        start = time.time()
        last_req_id = ""
        streak = 0  # 连续暂时性失败次数（成功一次即清零）
        while time.time() - start < timeout:
            try:
                data, req_id = self.get_video_generation_status(task_id)
            except AssetApiError as exc:
                streak += 1
                retryable = exc.status_code in RETRYABLE_STATUS
                remaining = timeout - (time.time() - start)
                # 退避：interval 起、按 2 的幂次递增、封顶 RETRY_BACKOFF_CAP，
                # 加 ±25% 抖动避免多任务同步撞限流窗口。
                wait = min(interval * (2 ** (streak - 1)), RETRY_BACKOFF_CAP)
                wait = wait * random.uniform(0.75, 1.25)
                if not retryable or wait >= remaining:
                    # 非暂时性错误，或剩余时间不够再等一轮：如实报失败。消息里
                    # 点明"已重试 N 次"，避免看起来像第一次就挂了。
                    if retryable and streak > 1:
                        exc.message = f"{exc.message}（查询连续 {streak} 次暂时性失败，" \
                                      f"其中 429/5xx 属限流或网关抖动，退避后仍未能恢复）"
                    raise
                if callback:
                    callback(f"RETRY-{exc.status_code}", "", round(time.time() - start, 1))
                time.sleep(wait)
                continue
            streak = 0
            last_req_id = req_id
            status = str(data.get("status", "")).upper()
            progress = data.get("progress", "")
            if callback:
                callback(status, progress, round(time.time() - start, 1))

            result = self.parse_task(data)
            if result.state == "SUCCESS":
                return data, result.video_url, req_id
            if result.state == "FAILED":
                raise AssetApiError(message=result.error, request_id=req_id,
                                    action="GetVideoGenerationStatus", response_body=data)
            time.sleep(interval)

        raise AssetApiError(
            message=f"等待视频生成超时 ({timeout}s)，任务仍在排队或生成中",
            request_id=last_req_id,
            action="GetVideoGenerationStatus",
        )

    def parse_task(self, data):
        return parse_task(self.video_style, data)

    def download_video(self, video_url: str, dest_path: Path) -> int:
        started = time.time()
        def record(url, response, count):
            self.recorder.record({
                "method": "GET", "url": url, "request_body": "",
                "http_status": response.status_code, "response_body": f"<binary media {count} bytes>",
                "request_id": response.headers.get("X-Oneapi-Request-Id", ""),
                "upstream_request_id": response.headers.get("X-Upstream-Request-Id", ""),
                "latency_ms": round((time.time() - started) * 1000, 1), "error": "",
            })
        try:
            return fetch_media(self.session, self.base_url, video_url, 120,
                               dest=dest_path, on_download=record)
        except ValueError as exc:
            raise AssetApiError(message=str(exc), action="DownloadVideo") from exc



# ---------------- 火山智能视觉对外通道（Lumi，cv/cn-north-1） ----------------
# 2026-11-10 真机逐项验证：单域名 visual.volcengineapi.com 承载视频生成与素材库，
# 纯 AK/SK HMAC 签名（无 API Key 概念），Version 2025-06-01。任务语义与 ark
# 原生族同构（status queued/running/succeeded/failed、content.video_url 出片、
# asset:// 素材引用——假 ID 同步报 asset not found 证明引用被解析），差别只在
# 传输层：Action 系 query 参数 + 签名头。等待出片/下载逻辑直接继承 VideoClient
# （video_style 仍按 ark_native 走 payload/轮询分支）。
LUMI_VERSION = "2025-06-01"
LUMI_REGION = "cn-north-1"
LUMI_SERVICE = "cv"


class LumiVideoClient(VideoClient):
    def __init__(self, base_url: str, api_key: str = "", timeout: int = 30,
                 recorder=None, ark_access_key: str = "", ark_secret_key: str = ""):
        signer = None
        if ark_access_key and ark_secret_key:
            from .volc_signer import sign_request

            def _signer(method, url, params, body_str,
                        _ak=ark_access_key, _sk=ark_secret_key):
                from urllib.parse import urlsplit as _urlsplit
                parts = _urlsplit(url)
                return sign_request(
                    method=method, host=parts.netloc,
                    path=parts.path or "/", query_params=params, body=body_str,
                    access_key=_ak, secret_key=_sk,
                    region=LUMI_REGION, service=LUMI_SERVICE)

            signer = _signer
        # protocol="ark" → video_style=ark_native：报文形状（content[] 顶层、
        # asset:// 引用）与轮询终态判定全部复用。
        super().__init__(base_url, api_key, timeout=timeout, recorder=recorder,
                         protocol="ark", request_signer=signer)

    def build_payload(self, model: str, prompt: str, asset_id: str = "",
                      duration: int = 5, resolution: str = "720p",
                      ratio: str = "16:9") -> Dict[str, Any]:
        payload = super().build_payload(model, prompt, asset_id, duration,
                                        resolution, ratio)
        payload["generate_audio"] = False
        return payload

    def submit_video_generation(
        self,
        model: str,
        prompt: str,
        asset_id: str = "",
        duration: int = 5,
        resolution: str = "720p",
        ratio: str = "16:9",
    ) -> Tuple[Dict[str, Any], str]:
        payload = self.build_payload(model, prompt, asset_id, duration, resolution, ratio)
        # Lumi 端点恒为根路径 + Action query（cv 按 query 里的 Action 路由、对
        # 路径不敏感）；继承自 ark spec 的 submit_endpoint 是 REST 路径模板，
        # 不可用——必须用字面 "/"。
        resp = self.request("POST", "/",
                            params={"Action": "CreateLumiVideoTask",
                                    "Version": LUMI_VERSION},
                            data=payload)
        header_req_id = resp.headers.get("X-Oneapi-Request-Id") or ""
        try:
            data = resp.json()
        except Exception:
            raise AssetApiError(
                message=f"提交视频生成返回非合法 JSON (HTTP {resp.status_code}): {describe_non_json_body(resp)}",
                status_code=resp.status_code,
                request_id=header_req_id,
                action="SubmitVideoGeneration",
            )
        req_id = self.extract_request_id(resp, data) or header_req_id
        # 双错误形态（真机实测）：HTTP 非 200 走 openai 风格 {"error":{...}}；
        # HTTP 200 业务错走 cv 风格 {"code":2004xx,"message":...}（asset not
        # found=200441、任务态不可删=200464）。
        code = data.get("code") if isinstance(data, dict) else None
        if resp.status_code != 200 or (code is not None and code not in (0, 200, "success")):
            err = data.get("error") if isinstance(data, dict) else None
            err_msg = err.get("message") if isinstance(err, dict) else (
                data.get("message") if isinstance(data, dict) else resp.text)
            raise AssetApiError(
                message=f"视频生成任务提交失败: {err_msg}",
                status_code=resp.status_code,
                request_id=req_id,
                action="SubmitVideoGeneration",
                response_body=data,
            )
        return data, req_id

    def get_video_generation_status(self, task_id: str) -> Tuple[Dict[str, Any], str]:
        # 同提交侧：字面 "/"（status_template 继承自 ark spec 是带 {task_id} 的
        # REST 模板，未替换的花括号会被转义进 URL 导致签名/路由混乱）。
        resp = self.request("GET", "/",
                            params={"Action": "QueryLumiVideoTask",
                                    "Version": LUMI_VERSION,
                                    "id": task_id})
        header_req_id = resp.headers.get("X-Oneapi-Request-Id") or ""
        try:
            data = resp.json()
        except Exception:
            raise AssetApiError(
                message=f"查询视频状态返回非合法 JSON (HTTP {resp.status_code}): {describe_non_json_body(resp)}",
                status_code=resp.status_code,
                request_id=header_req_id,
                action="GetVideoGenerationStatus",
            )
        req_id = self.extract_request_id(resp, data) or header_req_id
        code = data.get("code") if isinstance(data, dict) else None
        # 任务不存在等业务错以 HTTP 200 + {"code":2004xx,"message"} 返回
        if resp.status_code != 200 or (code is not None and code not in (0, 200, "success")):
            err_msg = (data.get("message") if isinstance(data, dict) else None) or f"HTTP {resp.status_code}"
            raise AssetApiError(
                message=f"查询视频生成状态失败: {err_msg}",
                status_code=resp.status_code,
                request_id=req_id,
                action="GetVideoGenerationStatus",
                response_body=data,
            )
        return data, req_id


def make_video_client(settings, recorder=None) -> VideoClient:
    """按注册表 video_client_style 构造视频客户端：lumi = 火山智能视觉对外通道
    （AK/SK 签名、无需 API Key，域名取注册表 lumi_base_url），其余 = 传统
    VideoClient（渠道 API Key Bearer，域名跟随 settings.base_url）。"""
    spec = getattr(settings, "effective_spec", None) or get_protocol(settings.protocol) or {}
    if "definition" in spec:
        return MappedVideoClient(settings.base_url, settings.api_key, timeout=settings.request_timeout,
            recorder=recorder, protocol=settings.protocol, spec=spec,
            access_key=settings.ark_access_key, secret_key=settings.ark_secret_key)
    if spec.get("video_client_style") == "lumi":
        return LumiVideoClient(
            base_url=spec.get("lumi_base_url") or settings.base_url,
            api_key=settings.api_key,
            timeout=settings.request_timeout,
            recorder=recorder,
            ark_access_key=settings.ark_access_key,
            ark_secret_key=settings.ark_secret_key)
    return VideoClient(base_url=settings.base_url, api_key=settings.api_key,
                       timeout=settings.request_timeout, recorder=recorder,
                       protocol=settings.protocol, spec=spec)


class MappedVideoClient(VideoClient):
    """冒烟复用同一声明式引擎，保持现有报告与等待接口。"""
    def __init__(self, *args, access_key="", secret_key="", **kwargs):
        from ..protocol_generation import ChannelProfile
        super().__init__(*args, **kwargs)
        self.profile = ChannelProfile(self.protocol, kwargs["spec"])
        self.access_key, self.secret_key = access_key, secret_key
        if self.profile.spec["definition"]["auth"]["plugin"] != "bearer":
            self.session.headers.pop("Authorization", None)
            if self.profile.spec["definition"]["auth"]["plugin"] == "header":
                from ..protocol_plugins import apply_auth
                self.session.headers.update(apply_auth(self.profile.spec["definition"]["auth"], {"api_key": self.api_key}, "GET", self.base_url, b"", {}))

    def build_payload(self, model, prompt, asset_id="", duration=5, resolution="720p", ratio="16:9", image_url="", image_role="reference_image"):
        return self.profile.payload(model, prompt, {"duration": duration, "resolution": resolution, "ratio": ratio},
                                    asset_id=asset_id, image_url=image_url, image_role=image_role)

    def _exchange(self, *, payload=None, task_id=None):
        wire = self.profile.request(self.base_url, api_key=self.api_key, payload=payload, task_id=task_id,
                                    access_key=self.access_key, secret_key=self.secret_key)
        try:
            response = self.request(wire["method"], "", wire=wire)
        except AssetApiError as exc:
            if task_id is None:
                raise AssetApiError("提交结果未知，未自动重发；请核查渠道任务记录") from exc
            raise
        try:
            raw = response.json()
        except ValueError as exc:
            message = "提交返回非 JSON，结果未知，未自动重发" if task_id is None else "查询返回非 JSON"
            raise AssetApiError(message, status_code=response.status_code) from exc
        result = self.profile.parse(raw, response.status_code, submit=task_id is None)
        if result.video_url and result.video_url.startswith("/") and self.base_url:
            from urllib.parse import urljoin
            result = dataclasses.replace(result, video_url=urljoin(self.base_url.rstrip("/") + "/", result.video_url.lstrip("/")))
        if result.state == "FAILED":
            raise AssetApiError(result.error, status_code=response.status_code, response_body=raw)
        return raw, result, self.extract_request_id(response, raw)

    def submit_video_generation(self, model, prompt, asset_id="", duration=5, resolution="720p", ratio="16:9", image_url="", image_role="reference_image"):
        body = self.build_payload(model, prompt, asset_id, duration, resolution, ratio, image_url, image_role)
        raw, result, request_id = self._exchange(payload=body)
        return {"id": result.task_id, "status": result.state, "raw": raw}, request_id

    def get_video_generation_status(self, task_id):
        raw, _, request_id = self._exchange(task_id=task_id)
        return raw, request_id

    def parse_task(self, data):
        return self.profile.parse(data)
