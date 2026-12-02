"""共享传输规则：提交不重发，查询可退避；媒体跨源后不再恢复渠道凭据。"""
from __future__ import annotations

from pathlib import Path
from urllib.parse import urljoin

import requests

from .protocol_urls import http_url, same_origin

RETRYABLE_POLL_STATUSES = frozenset((429, 500, 502, 503, 504))
REDIRECT_STATUSES = frozenset((301, 302, 303, 307, 308))
_MEDIA_HEADERS = frozenset(("accept", "accept-encoding", "user-agent", "range", "if-range"))


class ChannelSession(requests.Session):
    """禁止 API 请求自动跟随重定向，避免提交体被重发或签名失效。"""
    def request(self, method, url, **kwargs):
        kwargs["allow_redirects"] = False
        return super().request(method, url, **kwargs)


def media_headers(api_base: str, url: str, headers: dict) -> dict:
    if same_origin(api_base, url):
        return dict(headers)
    return {k: v for k, v in headers.items() if k.lower() in _MEDIA_HEADERS}


def fetch_media(session, api_base: str, url: str, timeout: float,
                *, dest: Path | None = None, on_download=None):
    """同源可认证；跨源/重定向跨源后固定匿名。dest 为空返回 bytes，否则返回字节数。"""
    http_url(api_base)
    anonymous = requests.Session()
    anonymous.trust_env = False
    anonymous_only = False
    try:
        for _ in range(6):
            http_url(url)
            anonymous_only = anonymous_only or not same_origin(api_base, url)
            selected = anonymous if anonymous_only else session
            response = selected.get(url, timeout=timeout, stream=True, allow_redirects=False)
            if selected is session and response.status_code in (401, 403):
                response.close()
                anonymous_only = True
                response = anonymous.get(url, timeout=timeout, stream=True, allow_redirects=False)
            if response.status_code in REDIRECT_STATUSES:
                location = response.headers.get("Location", "")
                response.close()
                if not location:
                    break
                url = urljoin(url, location)
                continue
            try:
                response.raise_for_status()
                if dest is None:
                    value = response.content
                    count = len(value)
                else:
                    dest.parent.mkdir(parents=True, exist_ok=True)
                    count = 0
                    with dest.open("wb") as output:
                        for chunk in response.iter_content(chunk_size=128 * 1024):
                            if chunk:
                                output.write(chunk)
                                count += len(chunk)
                    value = count
                if on_download:
                    on_download(url, response, count)
                return value
            finally:
                response.close()
        raise ValueError("媒体下载重定向无效或次数超限")
    finally:
        anonymous.close()


async def fetch_media_async(client, api_base: str, url: str, headers: dict, timeout: float = 60):
    """直接构造 HTTPX 请求，避免调用方客户端默认鉴权/Cookie 被合并到 CDN 请求。"""
    import httpx
    anonymous_only = False
    for _ in range(6):
        http_url(url)
        anonymous_only = anonymous_only or not same_origin(api_base, url)
        allowed = media_headers(api_base, url, headers)
        if anonymous_only:
            allowed = {k: v for k, v in allowed.items() if k.lower() in _MEDIA_HEADERS}
        request = httpx.Request("GET", url, headers=allowed,
                                extensions={"timeout": {k: timeout for k in ("connect", "read", "write", "pool")}})
        response = await client.send(request, auth=None, follow_redirects=False)
        if not anonymous_only and response.status_code in (401, 403):
            await response.aclose()
            anonymous_only = True
            continue
        if response.status_code in REDIRECT_STATUSES:
            location = response.headers.get("Location", "")
            await response.aclose()
            if not location:
                break
            url = urljoin(url, location)
            continue
        try:
            response.raise_for_status()
            return response.content
        finally:
            await response.aclose()
    raise ValueError("媒体下载重定向无效或次数超限")
