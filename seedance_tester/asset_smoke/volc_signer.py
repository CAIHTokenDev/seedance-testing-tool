"""火山引擎 API 签名 v4（HMAC-SHA256）：素材库 Action 系（ARK asset API）专用。

火山官方素材库 API（CreateAssetGroup/CreateAsset 等，域名为
``ark.cn-beijing.volcengineapi.com``、根路径挂 ``?Action=...&Version=...``）
**仅支持 Access Key 鉴权**（IAM AK/SK 的 HMAC-SHA256 签名），与视频生成端点
（``ark.cn-beijing.volces.com/api/v3``，API Key Bearer）是两套鉴权。本模块按
官方"签名方法 V4"文档实现签名流程：

  规范化请求（method/URI/排序查询串/规范化头/SignedHeaders/body 哈希）
  → 待签字符串（算法 + X-Date + CredentialScope + 规范化请求哈希）
  → 派生密钥链（SK → date → region → service → "request"）
  → Authorization: HMAC-SHA256 Credential=..., SignedHeaders=..., Signature=...

SignedHeaders 固定 ``content-type;host;x-content-sha256;x-date``（与官方
Python 示例一致）。region/service 由调用方给（ARK 素材库为 cn-beijing/ark）。
"""
from __future__ import annotations

import datetime
import hashlib
import hmac
from typing import Any, Dict, Optional
from urllib.parse import quote


def _hmac(key: bytes, content: str) -> bytes:
    return hmac.new(key, content.encode("utf-8"), hashlib.sha256).digest()


def _sha256_hex(content: str) -> str:
    return hashlib.sha256(content.encode("utf-8")).hexdigest()


def norm_query(params: Dict[str, Any]) -> str:
    """规范化查询串：键 ASCII 升序、RFC3986 编码（空格用 %20）、key=value 用 & 连接。"""
    items = sorted((str(k), str(v)) for k, v in params.items())
    query = "".join(
        quote(k, safe="-_.~") + "=" + quote(v, safe="-_.~") + "&"
        for k, v in items)
    return query[:-1].replace("+", "%20")


def sign_request(
    method: str,
    host: str,
    path: str,
    query_params: Dict[str, Any],
    body: str,
    access_key: str,
    secret_key: str,
    region: str = "cn-beijing",
    service: str = "ark",
    content_type: str = "application/json",
    now: Optional[datetime.datetime] = None,
) -> Dict[str, str]:
    """按火山 V4 签名生成请求头；返回可直接并入请求的头字典。

    body 传**实际发送的序列化字符串**（签名覆盖的就是发出的字节，序列化口径
    必须与发送一致——由调用方保证）。now 仅测试注入用。
    """
    x_date = (now or datetime.datetime.now(datetime.timezone.utc)).strftime("%Y%m%dT%H%M%SZ")
    short_date = x_date[:8]
    body_str = body or ""
    x_content_sha256 = _sha256_hex(body_str)

    signed_headers = "content-type;host;x-content-sha256;x-date"
    canonical_query = norm_query(query_params)
    canonical_headers = "\n".join([
        "content-type:" + content_type,
        "host:" + host,
        "x-content-sha256:" + x_content_sha256,
        "x-date:" + x_date,
    ])
    # 空串元素不可省：官方规范 CanonicalHeaders 每行以 \n 结尾（含末行），拼进
    # CanonicalRequest 后头块与 SignedHeaders 之间自然形成空行（AWS SigV4 同款）。
    # 少了这个空行规范化请求就差一个字节，签名必不匹配（SignatureDoesNotMatch）。
    canonical_request = "\n".join([
        method.upper(),
        path or "/",
        canonical_query,
        canonical_headers,
        "",
        signed_headers,
        x_content_sha256,
    ])

    credential_scope = "/".join([short_date, region, service, "request"])
    string_to_sign = "\n".join([
        "HMAC-SHA256",
        x_date,
        credential_scope,
        _sha256_hex(canonical_request),
    ])

    k_date = _hmac(secret_key.encode("utf-8"), short_date)
    k_region = _hmac(k_date, region)
    k_service = _hmac(k_region, service)
    k_signing = _hmac(k_service, "request")
    signature = _hmac(k_signing, string_to_sign).hex()

    return {
        "Host": host,
        "Content-Type": content_type,
        "X-Date": x_date,
        "X-Content-Sha256": x_content_sha256,
        "Authorization": (
            f"HMAC-SHA256 Credential={access_key}/{credential_scope}, "
            f"SignedHeaders={signed_headers}, Signature={signature}"
        ),
    }
