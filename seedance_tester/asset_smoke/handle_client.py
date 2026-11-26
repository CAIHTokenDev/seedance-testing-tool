"""句柄族素材客户端：POST 上传拿 ``mva-`` 句柄、GET 轮询 Active。

与 ``asset_client``（Ark Action 信封族）分开的原因同 base_client：信封形状
不同族（``{success, data}`` vs ``Result/ResponseMetadata``），硬塞进同一个
客户端只会到处加分支。接口面只有两个动作——上传（按 URL 拉取，异步处理）
与查询（Processing → Active / Failed）——**没有删除端点**：句柄 7 天自过期、
素材接口不计费，冒烟的"跑完不留痕"由自过期兜底。

信封与错误（service-inference /v2/sd-max 文档口径）：

  成功  {"success": true,  "data": {Id, Ref, Status, AssetType, Name, URL, Error, ...}}
  失败  {"success": false, "message": "...", "request_id": "..."}
        上传内容不合规时 data.Error = {Code, Message}（Code 可程序化分支）
"""
from __future__ import annotations

import time
from typing import Any, Dict, Optional, Tuple

from .base_client import AssetApiError, BaseClient, describe_non_json_body

# 聚合状态：Processing 上传中 / Active 已就绪可渲染 / Failed 上传失败
HANDLE_WAITING = ("Processing",)
HANDLE_ACTIVE = "Active"
HANDLE_FAILED = "Failed"


class HandleClient(BaseClient):
    def __init__(self, base_url: str, api_key: str, timeout: int = 30,
                 recorder=None, endpoint: str = "/v2/sd-max/assets"):
        super().__init__(base_url, api_key, timeout=timeout, recorder=recorder)
        self.endpoint = endpoint

    # ---- 信封解析 ----

    def _parse_envelope(self, resp, action: str) -> Tuple[Dict[str, Any], str]:
        """统一解析 {success, data} 信封；失败抛 AssetApiError（带 RequestId/状态码）。"""
        header_req_id = resp.headers.get("X-Oneapi-Request-Id") or ""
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
        if not isinstance(data, dict) or data.get("success") is not True:
            message = data.get("message") if isinstance(data, dict) else None
            raise AssetApiError(
                message=f"{action} 失败: {message or f'HTTP {resp.status_code}: {resp.text[:200]}'}",
                status_code=resp.status_code,
                request_id=req_id,
                action=action,
                response_body=data,
            )
        node = data.get("data")
        if not isinstance(node, dict):
            raise AssetApiError(
                message=f"{action} 响应缺少 data 对象: {data}",
                status_code=resp.status_code,
                request_id=req_id,
                action=action,
                response_body=data,
            )
        return node, req_id

    # ---- 接口 ----

    def upload_asset(self, url: str, asset_type: str = "Image",
                     name: str = "") -> Tuple[Dict[str, Any], str]:
        """上传素材（异步处理，立即返回句柄）。URL 须公网可直接下载。"""
        body: Dict[str, Any] = {"URL": url, "AssetType": asset_type}
        if name:
            body["Name"] = name
        resp = self.request("POST", self.endpoint, data=body)
        return self._parse_envelope(resp, "UploadAsset")

    def get_asset(self, handle_id: str) -> Tuple[Dict[str, Any], str]:
        """查询句柄状态与属性。"""
        resp = self.request("GET", f"{self.endpoint}/{handle_id}")
        return self._parse_envelope(resp, "GetAsset")

    def wait_for_active(self, handle_id: str, timeout: int = 60, interval: float = 2,
                        callback=None) -> Dict[str, Any]:
        """轮询到 Active；Failed 立即失败（Error.Code/Message 透出），超时抛错。"""
        start = time.time()
        last_req_id = ""
        while time.time() - start < timeout:
            node, req_id = self.get_asset(handle_id)
            last_req_id = req_id
            status = str(node.get("Status") or "")
            if callback:
                callback(status, round(time.time() - start, 1))
            if status == HANDLE_ACTIVE:
                return node
            if status == HANDLE_FAILED:
                err = node.get("Error") if isinstance(node.get("Error"), dict) else {}
                code = err.get("Code") or ""
                msg = err.get("Message") or ""
                detail = ": ".join(p for p in (code, msg) if p) or "未知原因"
                raise AssetApiError(
                    message=f"素材上传失败 (Status=Failed): {detail}",
                    request_id=req_id,
                    action="GetAsset",
                    response_body=node,
                )
            if status not in HANDLE_WAITING:
                raise AssetApiError(
                    message=f"素材状态异常: {status!r}（期望 Processing/Active/Failed）",
                    request_id=req_id,
                    action="GetAsset",
                    response_body=node,
                )
            time.sleep(interval)
        raise AssetApiError(
            message=f"等待素材就绪超时 ({timeout}s)，句柄仍在 {HANDLE_WAITING[0]}",
            request_id=last_req_id,
            action="GetAsset",
        )
