"""内置鉴权：API Key 和火山 V4；新增算法可另放一个插件文件。"""
from urllib.parse import parse_qsl, urlsplit

from . import register_auth


def bearer(config, credentials, method, url, body):
    return {"Authorization": "Bearer " + credentials["api_key"]}


def header(config, credentials, method, url, body):
    return {config.get("header", "X-Api-Key"): config.get("prefix", "") + credentials["api_key"]}


def volc(config, credentials, method, url, body):
    from ..asset_smoke.volc_signer import sign_request
    parsed = urlsplit(url)
    pairs = parse_qsl(parsed.query, keep_blank_values=True)
    if len(dict(pairs)) != len(pairs):
        raise ValueError("火山 JSON 签名器不支持重复查询键")
    return sign_request(method=method, host=parsed.netloc, path=parsed.path or "/",
                        query_params=dict(pairs),
                        body=body.decode("utf-8"), access_key=credentials["access_key"],
                        secret_key=credentials["secret_key"], region=config.get("region", "cn-north-1"),
                        service=config.get("service", "cv"))


register_auth("bearer", bearer, required=("api_key",))
register_auth("header", header, options=("header", "prefix"), required=("api_key",))
register_auth("none", lambda *args: {})
register_auth("volc_v4", volc, options=("region", "service"), required=("access_key", "secret_key"))
