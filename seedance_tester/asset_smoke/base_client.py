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
from ..protocol_urls import join_endpoint
from ..protocol_transport import ChannelSession
from ..protocol_plugins import require_latin1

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


def describe_non_json_body(resp: requests.Response, limit: int = 300) -> str:
    """非 JSON 响应的报错正文：HTML 兜底页附诊断提示。

    第三方网关对不存在的 API 路径普遍回「HTTP 200 + 网页前端兜底页」（SPA
    catch-all），裸贴 HTML 前缀让人摸不着头脑——2026-11-26 supertoken（base_url
    带了 /ark 子路径，素材路径落到网页）即此坑。识别到 HTML 时直接告诉用户
    最可能的两个原因与排查手法。
    """
    body = (resp.text or "")[:limit]
    content_type = str(resp.headers.get("Content-Type") or "").lower()
    lowered = body.lstrip().lower()
    if content_type.startswith("text/html") or lowered.startswith(("<!doctype", "<html")):
        title = ""
        title_start = lowered.find("<title")
        if title_start >= 0:
            title_end = lowered.find("</title", title_start)
            open_end = lowered.find(">", title_start)
            if title_end > title_start and title_end > open_end >= 0:
                title = body[open_end + 1:title_end].strip()[:120]
        return (f"{body}\n提示：该路径返回的是网页（HTML{('，标题「' + title + '」') if title else ''}）"
                "而非 API 响应——通常是 base_url 带了多余子路径导致拼出的端点不存在"
                "（落到网关的网页兜底页），或该网关根本没有这个接口。"
                "可剥掉子路径重试、用平台「自动探测」确认素材族，或对疑似路径先发假密钥 POST"
                "（404/401 JSON=路由存在，200 HTML=不存在）。")
    return body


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
                 recorder: Optional[ExchangeRecorder] = None,
                 request_signer=None):
        self.base_url = base_url.rstrip("/")
        self.api_key = api_key.strip()
        require_latin1("API Key", self.api_key)
        self.timeout = timeout
        self.recorder = recorder or ExchangeRecorder()
        # 请求签名钩子（火山官方素材库 AK/SK 签名等）：callable(method, url,
        # params, body_str) -> 头字典。签名请求把 params 就地编进 URL、body 用
        # 签名同一份序列化串发送（签名覆盖的就是发出的字节），签名头覆盖
        # session 里的 Bearer。
        self.request_signer = request_signer
        self.session = ChannelSession()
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
        headers: Optional[Dict[str, str]] = None,
        wire: Optional[Dict[str, Any]] = None,
    ) -> requests.Response:
        url = wire["url"] if wire else join_endpoint(self.base_url, path)
        body = data if (data is not None and method.upper() in ("POST", "PUT", "PATCH", "DELETE")) else None
        if wire and isinstance(wire.get("data"), bytes):
            body = json.loads(wire["data"]) if wire["data"] else None
        elif wire:
            body = wire.get("data")
        started = time.time()
        try:
            if wire is not None:
                resp = self.session.request(timeout=timeout or self.timeout, **wire)
            elif self.request_signer is not None:
                # 签名路径：params 就地编码进 URL、body 用签名同一份串以 data 发送
                #（json= 的序列化口径与签名串不一致会导致验签必败）。签名头覆盖
                # session 的 Bearer。
                from urllib.parse import urlencode
                body_str = json.dumps(body, ensure_ascii=False) if body is not None else ""
                query = urlencode(params or {}, doseq=False)
                signed_url = url + ("?" + query if query else "")
                signed_headers = self.request_signer(method.upper(), signed_url, params or {}, body_str)
                resp = self.session.request(
                    method=method,
                    url=signed_url,
                    data=body_str.encode("utf-8") if body_str else None,
                    headers={**signed_headers, **(headers or {})},
                    stream=stream,
                    timeout=timeout or self.timeout,
                )
            else:
                resp = self.session.request(
                    method=method,
                    url=url,
                    params=params,
                    json=body,
                    headers=headers or None,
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
        record = {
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
        }
        if headers:
            # 只记调用方显式附加的头（如 Idempotency-Key）——session 级
            # Authorization 不在这里，避免把渠道密钥写进证据包。
            record["request_headers"] = {str(k).lower(): str(v) for k, v in headers.items()}
        self.recorder.record(record)
        return resp

    @staticmethod
    def extract_request_id(resp: requests.Response,
                           resp_json: Optional[Dict[str, Any]] = None) -> str:
        return extract_request_id(resp, resp_json)


def _dump(value: Any) -> str:
    if value is None:
        return ""
    return json.dumps(value, ensure_ascii=False, indent=2)
