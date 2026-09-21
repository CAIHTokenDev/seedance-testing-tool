"""按需准备图片；不记录输入、不保存原图。

匿名下载禁用 trust_env（不继承 .netrc、代理和 CA bundle 环境变量）。
逐跳校验 DNS，但 requests 建连会再次解析，并非抗 DNS 重绑定的完整 SSRF 沙箱。
只处理用户明确同意的素材 URL；超时约束套接字和分块边界，不硬中断系统 DNS。
"""
from __future__ import annotations

import base64
import hashlib
import io
import ipaddress
import math
import socket
import time
import warnings
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urljoin, urlsplit, urlunsplit

import requests
from PIL import Image, ImageDraw

MAX_IMAGE_BYTES = 10 * 1024 * 1024
MAX_IMAGE_PIXELS = 25_000_000
MAX_REDIRECTS = 3


class ImageInputError(Exception):
    def __init__(self, reason_code: str, message: str):
        self.reason_code = reason_code
        self.message = message
        super().__init__(message)


class _DataURL(str):
    def __repr__(self) -> str:
        return "'<image data URL redacted>'"


@dataclass(frozen=True)
class PreparedImage:
    data: bytes = field(repr=False)
    mime: str
    width: int
    height: int
    sha256: str
    source_url: str = field(default="", repr=False)

    def data_url(self) -> str:
        return _DataURL(f"data:{self.mime};base64,{base64.b64encode(self.data).decode('ascii')}")

    def safe_metadata(self) -> dict:
        return {"sha256": self.sha256, "mime": self.mime, "width": self.width,
                "height": self.height, "size_bytes": len(self.data)}


def image_from_bytes(data: bytes, source_url: str = "") -> PreparedImage:
    if not isinstance(data, bytes) or not data:
        raise ImageInputError("image_invalid", "图片为空或无效")
    if len(data) > MAX_IMAGE_BYTES:
        raise ImageInputError("image_too_large", "图片超过 10 MiB 上限")
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("error", Image.DecompressionBombWarning)
            with Image.open(io.BytesIO(data)) as image:
                if image.format not in ("JPEG", "PNG"):
                    raise ImageInputError("image_unsupported_format", "仅支持 JPEG/PNG 图片")
                mime = {"JPEG": "image/jpeg", "PNG": "image/png"}[image.format]
                width, height = image.size
                if width * height > MAX_IMAGE_PIXELS:
                    raise ImageInputError("image_too_many_pixels", "图片超过 2500 万像素上限")
                image.verify()
            with Image.open(io.BytesIO(data)) as image:
                image.load()
    except ImageInputError:
        raise
    except (Image.DecompressionBombError, Image.DecompressionBombWarning):
        raise ImageInputError("image_too_many_pixels", "图片超过像素上限") from None
    except Exception:
        raise ImageInputError("image_invalid", "图片无法验证或解码") from None
    return PreparedImage(data, mime, width, height, hashlib.sha256(data).hexdigest(), source_url)


def load_local_image(path: str, config_dir: Path) -> PreparedImage:
    try:
        resolved = Path(path)
        if not resolved.is_absolute():
            resolved = Path(config_dir) / resolved
        with resolved.open("rb") as stream:
            data = stream.read(MAX_IMAGE_BYTES + 1)
    except FileNotFoundError:
        raise ImageInputError("image_not_found", "图片文件不存在") from None
    except Exception:
        raise ImageInputError("image_read_failed", "图片文件无法读取") from None
    return image_from_bytes(data)


def _unsafe_url_text(value: str) -> bool:
    return not isinstance(value, str) or any(
        c.isspace() or ord(c) < 32 or ord(c) == 127 or c == "\\" for c in value)


def _checked_url(url: str, allow_private: bool) -> str:
    try:
        if _unsafe_url_text(url):
            raise ValueError
        parsed = urlsplit(url)
        if (parsed.scheme not in ("http", "https") or not parsed.hostname
                or parsed.username is not None or parsed.password is not None):
            raise ValueError
        host = parsed.hostname.encode("idna").decode("ascii")
        if "%" in host:
            raise ValueError
        port = parsed.port or (443 if parsed.scheme == "https" else 80)
        if parsed.port == 0:
            raise ValueError
        netloc = f"[{host}]" if ":" in host else host
        if parsed.port is not None:
            netloc += f":{parsed.port}"
        normalized = urlunsplit((parsed.scheme, netloc, parsed.path or "/", parsed.query, ""))
    except Exception:
        raise ImageInputError("image_url_invalid", "图片 URL 必须为不含凭据的 HTTP(S) 地址") from None
    try:
        addresses = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
        if not addresses:
            raise OSError
        for address in addresses:
            ip = ipaddress.ip_address(address[4][0])
            if not allow_private and (not ip.is_global or ip.is_multicast or ip.is_reserved
                                      or getattr(ip, "is_site_local", False)):
                raise ImageInputError("image_url_blocked", "图片地址解析到禁止访问的网络")
    except ImageInputError:
        raise
    except Exception:
        raise ImageInputError("image_url_dns_failed", "图片地址无法安全解析") from None
    return normalized


def load_url_image(url: str, timeout_s: float = 30, allow_private: bool = False) -> PreparedImage:
    try:
        timeout_s = float(timeout_s)
        if not math.isfinite(timeout_s) or timeout_s <= 0:
            raise ValueError
    except (TypeError, ValueError, OverflowError):
        raise ImageInputError("image_timeout_invalid", "图片下载超时值必须为有限正数") from None
    deadline = time.monotonic() + timeout_s
    current = url
    try:
        with requests.Session() as session:
            session.trust_env = False
            session.auth = None
            session.headers.clear()
            for hop in range(MAX_REDIRECTS + 1):
                current = _checked_url(current, allow_private)
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise requests.Timeout
                session.cookies.clear()
                with session.get(current, stream=True, allow_redirects=False, timeout=remaining) as response:
                    if response.status_code in (301, 302, 303, 307, 308):
                        if hop == MAX_REDIRECTS:
                            raise ImageInputError("image_redirect_limit", "图片下载重定向次数超限")
                        location = response.headers.get("Location", "")
                        if not location or _unsafe_url_text(location):
                            raise ImageInputError("image_url_invalid", "图片重定向地址无效")
                        current = urljoin(current, location)
                        continue
                    if response.status_code != 200:
                        raise ImageInputError("image_http_error", "图片服务器未返回 HTTP 200")
                    length = response.headers.get("Content-Length", "")
                    if length.isdigit() and int(length) > MAX_IMAGE_BYTES:
                        raise ImageInputError("image_too_large", "图片超过 10 MiB 上限")
                    data = bytearray()
                    for chunk in response.iter_content(chunk_size=64 * 1024):
                        if time.monotonic() >= deadline:
                            raise requests.Timeout
                        if len(data) + len(chunk) > MAX_IMAGE_BYTES:
                            raise ImageInputError("image_too_large", "图片超过 10 MiB 上限")
                        data.extend(chunk)
                    if time.monotonic() >= deadline:
                        raise requests.Timeout
                    return image_from_bytes(bytes(data), source_url=url)
    except ImageInputError:
        raise
    except requests.Timeout:
        raise ImageInputError("image_download_timeout", "图片下载超时") from None
    except Exception:
        raise ImageInputError("image_download_failed", "图片下载失败") from None


def demo_image() -> PreparedImage:
    """只生成无人物的本地示意图，不接触任何真实素材。"""
    with Image.new("RGB", (640, 360), "#dceafa") as image:
        draw = ImageDraw.Draw(image)
        draw.ellipse((460, 35, 540, 115), fill="#ffd166")
        draw.polygon([(0, 310), (200, 120), (400, 310)], fill="#709a89")
        draw.polygon([(200, 360), (460, 150), (640, 360)], fill="#456f68")
        output = io.BytesIO()
        image.save(output, format="PNG")
    return image_from_bytes(output.getvalue())
