"""可灵（快手 Kling）开放 API 的 JWT 鉴权：Access Key / Secret Key 走 HS256 签名，
Authorization: Bearer <jwt>，有效期 30 分钟（官方鉴权口径，见 klingai.com document-api
「接入指南/鉴权」）。凭据沿用平台的 access_key / secret_key 两元。"""
import base64
import hashlib
import hmac
import json
import time

from . import register_auth


def _b64url(data: dict) -> bytes:
    raw = json.dumps(data, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    return base64.urlsafe_b64encode(raw).rstrip(b"=")


def kling_jwt(config, credentials, method, url, body):
    access_key = credentials["access_key"]
    secret_key = credentials["secret_key"]
    now = int(time.time())
    header = {"alg": "HS256", "typ": "JWT"}
    payload = {"access_key": access_key, "exp": now + 1800, "nbf": now - 5}
    signing_input = _b64url(header) + b"." + _b64url(payload)
    signature = base64.urlsafe_b64encode(
        hmac.new(secret_key.encode("utf-8"), signing_input, hashlib.sha256).digest()
    ).rstrip(b"=")
    token = (signing_input + b"." + signature).decode("ascii")
    return {"Authorization": "Bearer " + token}


register_auth("kling_jwt", kling_jwt, required=("access_key", "secret_key"))
