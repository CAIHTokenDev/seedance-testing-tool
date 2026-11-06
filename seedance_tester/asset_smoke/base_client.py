"""素材库冒烟的统一 HTTP 基类：Bearer 会话、错误类型、RequestId 提取、请求留痕。

与质检侧的 ``seedance_tester.client`` 不复用：那边按 ``Target`` + 协议类型构造，
这里只需要一个固定网关地址，且素材接口的响应信封（``ResponseMetadata`` /
``Result``）与视频接口（裸 JSON）不同，强行合并反而要到处加分支。

``ExchangeRecorder`` 记录每一次 HTTP 往返（URL、请求体、响应体、状态码、RequestId、
耗时），供 ``retained_assets.json`` 原样留存——上游 RequestId 是排障与对账的唯一
凭证，不能只留在日志里。
"""
from __future__ import annotations

import json
import time
from typing import Any, Dict, List, Optional

import requests

_HDR_DROP = {"set-cookie"}
_HDR_VALUE_LIMIT = 256
_HDR_MAX_COUNT = 50


def sanitize_headers(headers) -> Dict[str, str]:
    """响应头压成可入 JSON 的紧凑形态（键小写、剥 Set-Cookie、值截断、限量）。"""
    out: Dict[str, str] = {}
    try:
        for k, v in headers.items():
            lk = str(k).lower()
            if lk in _HDR_DROP or not str(v):
                continue
            out[lk] = str(v)[:_HDR_VALUE_LIMIT]
            if len(out) >= _HDR_MAX_COUNT:
                break
    except Exception:
        return {}
    return out


class AssetApiError(Exception):
    """素材库 / 视频接口的失败。

    带上 Action、HTTP 状态、业务错误码与 RequestId —— 冒烟报告里要能直接拿去
    跟网关对账，缺任何一项都得回头翻日志。
    """

    def __init__(
        self,
        message: str,
        status_code: Optional[int] = None,
        request_id: Optional[str] = None,
        action: Optional[str] = None,
        error_code: Optional[str] = None,
        response_body: Optional[Any] = None,
    ):
        super().__init__(message)
        self.message = message
        self.status_code = status_code
        self.request_id = request_id
        self.action = action
        self.error_code = error_code
        self.response_body = response_body

    def __str__(self) -> str:
        parts = [f"AssetApiError: {self.message}"]
        if self.action:
            parts.append(f"Action={self.action}")
        if self.status_code:
            parts.append(f"Status={self.status_code}")
        if self.error_code:
            parts.append(f"Code={self.error_code}")
        if self.request_id:
            parts.append(f"RequestId={self.request_id}")
        return " | ".join(parts)


class ExchangeRecorder:
    """按步骤收集 HTTP 往返；``take()`` 取走当前步骤的全部记录。"""

    def __init__(self) -> None:
        self._items: List[Dict[str, Any]] = []

    def record(self, item: Dict[str, Any]) -> None:
        self._items.append(item)

    def take(self) -> List[Dict[str, Any]]:
        items, self._items = self._items, []
        return items


def extract_request_id(resp: requests.Response,
                       resp_json: Optional[Dict[str, Any]] = None) -> str:
    if isinstance(resp_json, dict):
        metadata = resp_json.get("ResponseMetadata")
        if isinstance(metadata, dict) and metadata.get("RequestId"):
            return str(metadata["RequestId"])
        if resp_json.get("request_id"):
            return str(resp_json["request_id"])
    return (
        resp.headers.get("X-Oneapi-Request-Id")
        or resp.headers.get("X-Request-Id")
        or ""
    )


class BaseClient:
    def __init__(self, base_url: str, api_key: str, timeout: int = 30,
                 recorder: Optional[ExchangeRecorder] = None):
        self.base_url = base_url.rstrip("/")
        self.api_key = api_key.strip()
        self.timeout = timeout
        self.recorder = recorder or ExchangeRecorder()
        self.session = requests.Session()
        self.session.headers.update({
            "Authorization": f"Bearer {self.api_key}",
            "Content-Type": "application/json",
            "User-Agent": "TokenMall-AssetSmoke/1.0",
        })

    def request(
        self,
        method: str,
        path: str,
        params: Optional[Dict[str, Any]] = None,
        data: Optional[Dict[str, Any]] = None,
        stream: bool = False,
        timeout: Optional[int] = None,
    ) -> requests.Response:
        url = f"{self.base_url}{path}" if path.startswith("/") else f"{self.base_url}/{path}"
        body = data if (data is not None and method.upper() in ("POST", "PUT", "PATCH", "DELETE")) else None
        started = time.time()
        try:
            resp = self.session.request(
                method=method,
                url=url,
                params=params,
                json=body,
                stream=stream,
                timeout=timeout or self.timeout,
            )
        except requests.exceptions.RequestException as e:
            self.recorder.record({
                "method": method.upper(),
                "url": requests.Request(method, url, params=params).prepare().url,
                "request_body": _dump(body),
                "http_status": None,
                "response_body": "",
                "request_id": "",
                "upstream_request_id": "",
                "latency_ms": round((time.time() - started) * 1000, 1),
                "error": str(e),
            })
            raise AssetApiError(f"HTTP 请求失败: {e}") from e

        try:
            resp_json = resp.json()
        except Exception:
            resp_json = None

        req_id = extract_request_id(resp, resp_json)
        # 网关 RequestId（响应体/下划线头）与上游透传 RequestId（X-Upstream-Request-Id）
        # 都保留：不同网关二选一返回，缺哪边都可能对不上账。
        header_upstream = (
            resp.headers.get("X-Upstream-Request-Id")
            or resp.headers.get("X-Oneapi-Request-Id")
            or resp.headers.get("X-Request-Id")
            or ""
        )
        self.recorder.record({
            "method": method.upper(),
            "url": resp.request.url if resp.request is not None else url,
            "request_body": _dump(body),
            "http_status": resp.status_code,
            "response_body": resp.text,
            "response_headers": sanitize_headers(resp.headers),
            "request_id": req_id,
            "upstream_request_id": header_upstream or req_id,
            "latency_ms": round((time.time() - started) * 1000, 1),
            "error": "",
        })
        return resp

    @staticmethod
    def extract_request_id(resp: requests.Response,
                           resp_json: Optional[Dict[str, Any]] = None) -> str:
        return extract_request_id(resp, resp_json)


def _dump(value: Any) -> str:
    if value is None:
        return ""
    return json.dumps(value, ensure_ascii=False, indent=2)
