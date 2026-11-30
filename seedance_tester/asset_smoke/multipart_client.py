"""multipart 文件直传族素材客户端（Sand AI 一类）。

与另外两族素材客户端的差异（决定了它必须独立成文件）：

  ark_action      — Action 信封 + **按 URL 异步拉取**，有组/列表/更新/删除全套
  handle_rest     — {success, data} 信封 + 按 URL 拉取，有 Processing→Active 状态机
  multipart_file  — **multipart/form-data 直传本地文件**，返回 {"id": <int64>}，
                    没有状态机（上传即可用）、没有组/列表/更新/删除；
                    GET {path}/{id} 只回签名 URL，不用于就绪轮询

因此本客户端的接口面只有两个动作：
  upload_file(path)  — 传本地文件拿 id
  get_asset(id)      — 取签名 URL（可选，仅用于证据链留痕）

「跑完不留痕」由调用方的隔离删除或供应商侧自过期兜底；Sand AI 的删除端点
文档存在但未公开契约，冒烟不触。
"""
from __future__ import annotations

import mimetypes
import time
from pathlib import Path
from typing import Any, Dict, Optional, Tuple

from .base_client import AssetApiError, BaseClient, describe_non_json_body


class MultipartAssetClient(BaseClient):
    def __init__(self, base_url: str, api_key: str, timeout: int = 60,
                 recorder=None, upload_endpoint: str = "/v1/assets",
                 query_endpoint: str = "/v1/assets/{asset_id}"):
        super().__init__(base_url, api_key, timeout=timeout, recorder=recorder)
        self.upload_endpoint = upload_endpoint
        self.query_endpoint = query_endpoint

    # ---- 内部 ----

    def _parse_json(self, resp, action: str) -> Tuple[Dict[str, Any], str]:
        header_req_id = resp.headers.get("X-Request-Id") or resp.headers.get("X-Oneapi-Request-Id") or ""
        try:
            data = resp.json()
        except Exception:
            raise AssetApiError(
                message=f"{action} 返回非合法 JSON (HTTP {resp.status_code}): {describe_non_json_body(resp)}",
                status_code=resp.status_code,
                request_id=header_req_id,
                action=action,
            )
        req_id = self.extract_request_id(resp, data) or header_req_id
        if resp.status_code >= 400:
            err = data.get("error") if isinstance(data, dict) else None
            if isinstance(err, dict):
                msg = err.get("message") or err.get("code") or f"HTTP {resp.status_code}"
            elif isinstance(data, dict):
                msg = data.get("message") or data.get("code") or f"HTTP {resp.status_code}"
            else:
                msg = f"HTTP {resp.status_code}"
            raise AssetApiError(
                message=f"{action} 失败: {msg}",
                status_code=resp.status_code,
                request_id=req_id,
                action=action,
                response_body=data,
            )
        if not isinstance(data, dict):
            raise AssetApiError(
                message=f"{action} 响应不是 JSON 对象: {data!r}",
                status_code=resp.status_code,
                request_id=req_id,
                action=action,
                response_body=data,
            )
        return data, req_id

    # ---- 接口 ----

    def upload_file(self, file_path: str, name: str = "") -> Tuple[Dict[str, Any], str]:
        """multipart 上传本地文件，返回 (含 id 与元信息的字典, request_id)。

        BaseClient.request 只发 JSON，multipart 需要走 session 直发：这里不经过
        request()，但仍按同一份 ExchangeRecorder 留痕（证据链要求请求/响应原文
        可查），因此手工记录一次往返。
        """
        path = Path(file_path)
        if not path.is_file():
            raise AssetApiError(
                message=f"上传素材失败：文件不存在或不是普通文件 {file_path}",
                action="UploadAsset",
            )
        mime = mimetypes.guess_type(path.name)[0] or "application/octet-stream"
        url = f"{self.base_url}{self.upload_endpoint}"
        started = time.time()
        # 关键：BaseClient 的 session.headers 预设了 Content-Type: application/json。
        # requests 只有在 session 没有该头时才为 multipart 自动生成带 boundary 的
        # Content-Type；一旦预设就沿用旧的，服务端解析不出 file 字段（实测 400
        # 「file is required」）。因此上传期间临时移除该头，结束后恢复。
        saved_ct = self.session.headers.pop("Content-Type", None)
        try:
            with path.open("rb") as fh:
                resp = self.session.post(
                    url,
                    files={"file": (path.name, fh, mime)},
                    timeout=self.timeout,
                )
        except Exception as exc:
            raise AssetApiError(
                message=f"上传素材请求失败: {exc}",
                action="UploadAsset",
            )
        finally:
            if saved_ct is not None:
                self.session.headers["Content-Type"] = saved_ct
        elapsed_ms = int((time.time() - started) * 1000)
        data, req_id = self._parse_json(resp, "UploadAsset")
        asset_id = data.get("id")
        if asset_id in (None, ""):
            raise AssetApiError(
                message=f"上传素材未返回 id: {data}",
                status_code=resp.status_code,
                request_id=req_id,
                action="UploadAsset",
                response_body=data,
            )
        self.recorder.record({
            "method": "POST",
            "url": url,
            "request_body": f"<multipart file={path.name} size={path.stat().st_size} mime={mime}>",
            "status_code": resp.status_code,
            "response_body": resp.text[:8192],
            "request_id": req_id,
            "latency_ms": elapsed_ms,
        })
        return {
            "id": str(asset_id),
            "name": name or path.name,
            "mime": mime,
            "bytes": path.stat().st_size,
        }, req_id

    def get_asset(self, asset_id: str) -> Tuple[Dict[str, Any], str]:
        """查询素材签名 URL（仅留痕用；该族没有就绪状态）。"""
        resp = self.request("GET", self.query_endpoint.format(asset_id=asset_id))
        return self._parse_json(resp, "GetAsset")
