"""素材引用视频生成：提交 asset:// 任务、轮询状态、流式下载。

为什么不用 ``seedance_tester.client`` 的协议客户端：那些客户端按 ``api.type``
（ark/openai_video/minimax/qianfan）拼报文，而素材库这条链路的报文形状按接入
协议分两族（见 settings.PROTOCOLS 注释），塞进任何现有协议类都会变成一堆 if。
这里单独一个精简客户端，只做这一件事：

  gateway — POST/GET ``/v1/video/generations``，参数包在 ``metadata`` 里，响应壳
            ``{code, data:{status(大写), result_url}}``；
  ztuo    — 正拓智能原生：POST/GET ``/api/v3/contents/generations/tasks``，参数在顶层
            ``content[{type, text|image_url, role}]``，响应是裸任务对象
            ``{id, status(小写), content:{video_url}}``，终态含 cancelled/expired。
  xinlingxi — 新灵犀 LXRouter：视频部分与 ztuo 完全同路径同报文（Ark 兼容），
            仅素材 Action 路径不同（见 asset_client）。
"""
from __future__ import annotations

import time
from pathlib import Path
from typing import Any, Dict, Tuple
from urllib.parse import urljoin, urlsplit

import requests

from .base_client import AssetApiError, BaseClient

SUCCESS_STATUSES = ("SUCCESS", "COMPLETED", "SUCCEEDED")
FAILED_STATUSES = ("FAILURE", "FAILED")
# Ark 原生族协议（正拓 / 新灵犀）：顶层 content[] 提交、裸任务对象轮询。
# 终态（小写）：succeeded 出片；failed/cancelled/expired 都应立即判失败，
# 否则会被当成进行中空转到轮询超时。
ARK_NATIVE_PROTOCOLS = ("ztuo", "xinlingxi")
ZTUO_SUCCESS = "succeeded"
ZTUO_FAILED = ("failed", "cancelled", "expired")


def _origin(url: str) -> Tuple[str, str, int]:
    p = urlsplit(url)
    return p.scheme, (p.hostname or "").lower(), p.port or (443 if p.scheme == "https" else 80)


class VideoClient(BaseClient):
    SUBMIT_ENDPOINTS = {
        "gateway": "/v1/video/generations",
        "ztuo": "/api/v3/contents/generations/tasks",
        "xinlingxi": "/api/v3/contents/generations/tasks",
    }
    STATUS_ENDPOINTS = {
        "gateway": "/v1/video/generations/{task_id}",
        "ztuo": "/api/v3/contents/generations/tasks/{task_id}",
        "xinlingxi": "/api/v3/contents/generations/tasks/{task_id}",
    }

    def __init__(self, base_url: str, api_key: str, timeout: int = 30,
                 recorder=None, protocol: str = "gateway"):
        super().__init__(base_url, api_key, timeout=timeout, recorder=recorder)
        self.protocol = protocol if protocol in self.SUBMIT_ENDPOINTS else "gateway"
        self.submit_endpoint = self.SUBMIT_ENDPOINTS[self.protocol]
        self.status_template = self.STATUS_ENDPOINTS[self.protocol]

    def build_payload(self, model: str, prompt: str, asset_id: str, duration: int = 5,
                      resolution: str = "720p", ratio: str = "16:9") -> Dict[str, Any]:
        """构造提交体；runner 用它把请求报文原样写进证据链。"""
        image_item = {
            "role": "reference_image",
            "type": "image_url",
            "image_url": {"url": f"asset://{asset_id}"},
        }
        if self.protocol in ARK_NATIVE_PROTOCOLS:
            return {
                "model": model,
                "content": [{"type": "text", "text": prompt}, image_item],
                "duration": duration,
                "resolution": resolution,
                "ratio": ratio,
            }
        return {
            "model": model,
            "prompt": prompt,
            "metadata": {
                "content": [image_item],
                "duration": duration,
                "resolution": resolution,
                "ratio": ratio,
            },
        }

    def submit_video_generation(
        self,
        model: str,
        prompt: str,
        asset_id: str,
        duration: int = 5,
        resolution: str = "720p",
        ratio: str = "16:9",
    ) -> Tuple[Dict[str, Any], str]:
        """提交引用素材的视频任务；素材统一写成 ``asset://<asset_id>``。"""
        payload = self.build_payload(model, prompt, asset_id, duration, resolution, ratio)

        resp = self.request("POST", self.submit_endpoint, data=payload)
        header_req_id = resp.headers.get("X-Oneapi-Request-Id") or ""
        try:
            data = resp.json()
        except Exception:
            raise AssetApiError(
                message=f"提交视频生成返回非合法 JSON (HTTP {resp.status_code}): {resp.text[:300]}",
                status_code=resp.status_code,
                request_id=header_req_id,
                action="SubmitVideoGeneration",
            )

        req_id = self.extract_request_id(resp, data) or header_req_id
        if resp.status_code != 200:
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
        return data, req_id

    def get_video_generation_status(self, task_id: str) -> Tuple[Dict[str, Any], str]:
        resp = self.request("GET", self.status_template.format(task_id=task_id))
        header_req_id = resp.headers.get("X-Oneapi-Request-Id") or ""
        try:
            data = resp.json()
        except Exception:
            raise AssetApiError(
                message=f"查询视频状态返回非合法 JSON (HTTP {resp.status_code}): {resp.text[:300]}",
                status_code=resp.status_code,
                request_id=header_req_id,
                action="GetVideoGenerationStatus",
            )

        req_id = self.extract_request_id(resp, data) or header_req_id
        # Ark 原生族（ztuo/xinlingxi）：裸任务对象没有 code 键（None 视为成功），
        # gateway 壳带 code=success/0/200；错误时 code 为业务错误码 + message。
        code = data.get("code") if isinstance(data, dict) else None
        if resp.status_code != 200 or code not in ("success", 0, 200, None):
            err_msg = (data.get("message") if isinstance(data, dict) else None) or f"HTTP {resp.status_code}"
            raise AssetApiError(
                message=f"查询视频生成状态失败: {err_msg}",
                status_code=resp.status_code,
                request_id=req_id,
                action="GetVideoGenerationStatus",
                response_body=data,
            )
        return data.get("data", data), req_id

    def wait_for_video_completed(self, task_id: str, timeout: int = 600, interval: int = 10,
                                 callback=None) -> Tuple[Dict[str, Any], str, str]:
        """轮询到出片，返回 (任务数据, 视频 URL, RequestId)。"""
        start = time.time()
        last_req_id = ""
        while time.time() - start < timeout:
            data, req_id = self.get_video_generation_status(task_id)
            last_req_id = req_id
            status = str(data.get("status", "")).upper()
            progress = data.get("progress", "")
            if callback:
                callback(status, progress, round(time.time() - start, 1))

            if self.protocol in ARK_NATIVE_PROTOCOLS:
                verdict = status.lower()
                if verdict == ZTUO_SUCCESS:
                    content = data.get("content") if isinstance(data, dict) else None
                    video_url = (content or {}).get("video_url") or (content or {}).get("original_video_url")
                    if not video_url:
                        raise AssetApiError(
                            message=f"视频任务状态为 {status}，但未找到 content.video_url: {data}",
                            request_id=req_id,
                            action="GetVideoGenerationStatus",
                        )
                    return data, video_url, req_id
                if verdict in ZTUO_FAILED:
                    err = data.get("error") if isinstance(data, dict) else None
                    if isinstance(err, dict):
                        fail_reason = err.get("message") or err.get("code") or "未知错误"
                    else:
                        fail_reason = str(err or data.get("fail_reason") or "未知错误")
                    raise AssetApiError(
                        message=f"视频任务生成失败 (status={verdict}): {fail_reason}",
                        request_id=req_id,
                        action="GetVideoGenerationStatus",
                        response_body=data,
                    )
                time.sleep(interval)
                continue

            if status in SUCCESS_STATUSES:
                video_url = data.get("result_url")
                if not video_url and isinstance(data.get("data"), dict):
                    video_url = (data["data"].get("content") or {}).get("video_url")
                if not video_url:
                    raise AssetApiError(
                        message=f"视频任务状态为 {status}，但未找到 video_url: {data}",
                        request_id=req_id,
                        action="GetVideoGenerationStatus",
                    )
                return data, video_url, req_id

            if status in FAILED_STATUSES:
                fail_reason = data.get("fail_reason") or "未知错误"
                raise AssetApiError(
                    message=f"视频任务生成失败 (status={status}): {fail_reason}",
                    request_id=req_id,
                    action="GetVideoGenerationStatus",
                    response_body=data,
                )

            time.sleep(interval)

        raise AssetApiError(
            message=f"等待视频生成超时 ({timeout}s)，任务仍在排队或生成中",
            request_id=last_req_id,
            action="GetVideoGenerationStatus",
        )

    def download_video(self, video_url: str, dest_path: Path) -> int:
        """流式下载到本地，返回字节数。

        媒体通常落在跨域签名 CDN（火山 TOS）。**绝不能把渠道 Bearer 发给 CDN**：
        源项目直接用带认证的 session 下载，等于把 key 泄露给第三方域名。这里照
        ``seedance_tester.client.BaseClient.download`` 的策略处理——同源才带认证，
        跨域一律用 ``trust_env=False`` 的匿名会话；同源签名媒体若因多余认证头被拒
        （401/403），再匿名重试一次。
        """
        dest_path.parent.mkdir(parents=True, exist_ok=True)
        api_origin = _origin(self.base_url)
        started = time.time()

        anonymous = requests.Session()
        anonymous.trust_env = False
        anonymous_only = False
        try:
            current = video_url
            for _ in range(6):
                same_origin = _origin(current) == api_origin
                anonymous_only = anonymous_only or not same_origin
                session = anonymous if anonymous_only else self.session
                r = session.get(current, timeout=120, stream=True, allow_redirects=False)
                if session is self.session and r.status_code in (401, 403):
                    r.close()
                    anonymous_only = True
                    r = anonymous.get(current, timeout=120, stream=True, allow_redirects=False)
                if r.status_code in (301, 302, 303, 307, 308):
                    location = r.headers.get("Location", "")
                    r.close()
                    if not location:
                        break
                    current = urljoin(current, location)
                    continue
                try:
                    r.raise_for_status()
                    total = 0
                    with open(dest_path, "wb") as f:
                        for chunk in r.iter_content(chunk_size=1024 * 128):
                            if chunk:
                                f.write(chunk)
                                total += len(chunk)
                    self.recorder.record({
                        "method": "GET",
                        "url": current,
                        "request_body": "",
                        "http_status": r.status_code,
                        "response_body": f"<binary media {total} bytes>",
                        "request_id": r.headers.get("X-Oneapi-Request-Id", ""),
                        "upstream_request_id": r.headers.get("X-Upstream-Request-Id", ""),
                        "latency_ms": round((time.time() - started) * 1000, 1),
                        "error": "",
                    })
                    return total
                finally:
                    r.close()
            self.recorder.record({
                "method": "GET",
                "url": current,
                "request_body": "",
                "http_status": None,
                "response_body": "",
                "request_id": "",
                "upstream_request_id": "",
                "latency_ms": round((time.time() - started) * 1000, 1),
                "error": "重定向无效或次数超限",
            })
            raise AssetApiError(
                message="视频下载重定向无效或次数超限",
                action="DownloadVideo",
            )
        finally:
            anonymous.close()
