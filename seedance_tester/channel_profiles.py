"""共享渠道目录的兼容入口。

渠道声明位于 protocols/channels，复用模板位于 protocols/templates；
协议映射 Schema 由 protocol_schema 导出。既有素材族/报文族继续可用，
新渠道优先通过 definition 表达请求与响应差异。详见 protocols/README.md。
"""
from __future__ import annotations

from typing import Any, Dict, List, Optional
from urllib.parse import urlsplit

# 参考图测试图的默认值（仅直出族的 reference-image-render 段使用）：
# 与素材库测试图同源——仓库自持文件经 gitee raw 引用，第三方图床会被悄悄删。
# 直出族默认用它开跑，无需任何配置即可验证 role=reference_image 链路；
# 要关闭该段，把 reference_image_url 显式置为 off/none/false/0/- 之一。
DEFAULT_REFERENCE_IMAGE = (
    "https://gitee.com/he-bin-gitee/seedance-testing-tool/raw/master/assets/test_image.png"
)

# 渠道文件和 Schema 是唯一权威；旧导入路径保留兼容。
from .protocol_packages import load_profiles, validate_profile, normalize_spec
from .protocol_schema import PROFILE_SCHEMA

PROTOCOL_REGISTRY: Dict[str, Dict[str, Any]] = load_profiles()
PROFILE_FIELDS = tuple(PROFILE_SCHEMA["properties"])


def protocol_catalog() -> Dict[str, Any]:
    """平台与 CLI 共用的协议目录；默认参数、能力与档案均从注册表派生。

    defaults 是任务级可选段的默认值：平台建任务时按它补齐空值，让"页面上
    看到的"与"实际执行的"一致（否则直出族会静默用默认参考图多跑一次出片）。
    """
    from .protocol_assets import AssetCapabilities
    from .protocol_plugins import auth_catalog
    return {"version": 1, "default_protocol": DEFAULT_PROTOCOL,
            "defaults": {"reference_image_url": DEFAULT_REFERENCE_IMAGE},
            "profile_schema": PROFILE_SCHEMA, "auth_plugins": auth_catalog(),
            "items": [
                {
                    "id": name,
                    "label": spec.get("label", name),
                    "base_url": spec.get("base_url", ""),
                    "video_model": spec.get("video_model", ""),
                    "video_resolution": spec.get("video_resolution", "720p"),
                    "auth_mode": (spec.get("definition", {}).get("auth", {}).get("plugin") or
                                  ("aksk" if spec.get("video_client_style") == "lumi" else "bearer")),
                    "requires_base_url": bool(spec.get("requires_base_url")),
                    "capabilities": AssetCapabilities.from_spec(spec).public(),
                    "required_credentials": auth_catalog().get(spec.get("definition", {}).get("auth", {}).get("plugin"), {}).get("required_credentials",
                        ["access_key", "secret_key"] if spec.get("video_client_style") == "lumi" else ["api_key"]),
                    "profile": {**{k: v for k, v in spec.items() if k in PROFILE_FIELDS and not (k == "video_model" and v == "")},
                                "base_path_policy": spec.get("base_path_policy", "exact"),
                                "video_resolution": spec.get("video_resolution", "720p"),
                                "requires_idempotency_key": bool(spec.get("requires_idempotency_key")),
                                "asset_review_relaxed": bool(spec.get("asset_review_relaxed")),
                                **({"asset_operations": sorted(AssetCapabilities.from_spec(spec).operations)}
                                   if spec.get("asset_family") == "ark_action" else {})},
                }
                for name, spec in PROTOCOL_REGISTRY.items()
            ]}


def valid_base_url(value: Any, *, allow_query: bool = False) -> bool:
    if not isinstance(value, str) or not value or len(value) > 2048:
        return False
    try:
        u = urlsplit(value)
        _ = u.port  # 同时校验端口格式。
        return (u.scheme in ("http", "https") and bool(u.hostname)
                and u.username is None and u.password is None
                and (allow_query or not u.query) and not u.fragment)
    except ValueError:
        return False


def effective_protocol(name: str, profile: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """注册表 spec 与 protocol_profile 合并（档案字段优先）。custom 协议的全部
    维度来自档案；命名协议也可用档案微调路径/风格而不改注册表。调用方先经
    validate_profile 校验。"""
    base = dict(get_protocol(name) or {})
    if profile:
        base.update({k: v for k, v in profile.items() if k in PROFILE_FIELDS})
    return normalize_spec(base)

DEFAULT_PROTOCOL = "gateway"
PROTOCOL_NAMES = tuple(PROTOCOL_REGISTRY)


def normalize_protocol(value: str | None) -> str:
    """协议名规整：大小写/空白容错，空值回落默认协议。非法值原样返回，由调用方报错。"""
    v = (value or "").strip().lower()
    return v or DEFAULT_PROTOCOL


def get_protocol(name: str) -> Optional[Dict[str, Any]]:
    """按名取协议维度声明；未注册的协议返回 None（调用方决定报错口径）。"""
    if not name:
        return PROTOCOL_REGISTRY[DEFAULT_PROTOCOL]
    return PROTOCOL_REGISTRY.get(name)


def is_handle_family(name: str) -> bool:
    """协议的素材面是否句柄族（决定冒烟步骤模板与平台冻结清单）。"""
    spec = get_protocol(name) or {}
    return spec.get("asset_family") == "handle_rest"


def is_direct_family(name: str) -> bool:
    """协议是否无素材面直出族（决定冒烟步骤模板与平台冻结清单）。"""
    spec = get_protocol(name) or {}
    return spec.get("asset_family") == "direct"
