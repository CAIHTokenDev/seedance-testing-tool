"""视频引擎共用的 URL 规则：保留端口、IPv6 与租户前缀，版本兼容须显式选择。"""
from __future__ import annotations

from urllib.parse import urlsplit, urlunsplit


def http_url(value: str):
    p = urlsplit(value)
    if p.scheme not in ("http", "https") or not p.hostname or p.username is not None or p.password is not None:
        raise ValueError("需要不含用户凭据的 http(s) 地址")
    if p.fragment:
        raise ValueError("地址不能含片段")
    if p.port is not None and not 1 <= p.port <= 65535:
        raise ValueError("端口须为 1~65535")
    return p


def origin(value: str) -> tuple[str, str, int]:
    p = http_url(value)
    return p.scheme, p.hostname.lower(), p.port if p.port is not None else (443 if p.scheme == "https" else 80)


def same_origin(left: str, right: str) -> bool:
    try:
        return origin(left) == origin(right)
    except (TypeError, ValueError):
        return False


def join_endpoint(base: str, endpoint: str, *, mode: str = "append") -> str:
    """append 保留 Base URL 的路径；root 显式从域名根拼；完整 URL 原样校验。"""
    p = http_url(base)
    if p.query:
        raise ValueError("Base URL 不能含查询参数")
    if endpoint.startswith(("http://", "https://")):
        http_url(endpoint)
        return endpoint
    if endpoint.startswith("//") or "#" in endpoint or "\\" in endpoint:
        raise ValueError("端点须为路径，不能隐式替换主机")
    if mode not in ("append", "root"):
        raise ValueError("未知端点拼接方式")
    path = (p.path.rstrip("/") if mode == "append" else "") + "/" + endpoint.lstrip("/")
    return urlunsplit((p.scheme, p.netloc, path, "", ""))


def normalize_base(base: str, *, strip_suffixes: tuple[str, ...] = (),
                   append_version: str = "", replace_versions: tuple[str, ...] = ()) -> str:
    """仅处理调用方声明的版本兼容，不猜测任意租户路径的含义。"""
    p = http_url(base.strip())
    if p.query:
        raise ValueError("Base URL 不能含查询参数")
    path = p.path.rstrip("/")
    if append_version and path.endswith(append_version):
        return urlunsplit((p.scheme, p.netloc, path, "", ""))
    for suffix in sorted(strip_suffixes + replace_versions, key=len, reverse=True):
        if path.endswith(suffix):
            path = path[:-len(suffix)]
            break
    return urlunsplit((p.scheme, p.netloc, path + append_version, "", ""))


def legacy_base(base: str, family: str) -> str:
    """兼容旧入口的已声明规则，三个引擎不再各维护一份。"""
    if family == "ark":
        return normalize_base(base, append_version="/api/v3", replace_versions=("/v1",))
    suffixes = {"minimax": ("/v1", "/v2"), "qianfan": ("/v1",),
                "wan": ("/api/v1", "/v1", "/v2")}
    return normalize_base(base, strip_suffixes=suffixes.get(family, ()))


def validate_sora_compat_base(base: str) -> None:
    """旧版 Sora 2 只接受显式兼容网关，不请求已退役的官方服务。"""
    if not base or not base.strip():
        raise ValueError("Sora 2 旧版兼容协议必须显式提供兼容网关 Base URL")
    if http_url(base.strip()).hostname.lower().rstrip(".") == "api.openai.com":
        raise ValueError("OpenAI 官方 Sora API 已于 2026-09-24 停止服务，请填写兼容网关 Base URL")


def profile_base(base: str, spec: dict) -> str:
    policy = spec.get("base_path_policy", "exact")
    if policy == "exact":
        return normalize_base(base)
    if policy == "strip_known_version":
        return normalize_base(base, strip_suffixes=("/api/v3/assets", "/api/v3", "/v1", "/v2"))
    raise ValueError("未知 base_path_policy")
