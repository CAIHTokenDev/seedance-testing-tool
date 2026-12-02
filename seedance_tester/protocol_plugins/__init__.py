"""部署侧可信鉴权插件；JSON 只能选注册名，不能指定模块或执行任意脚本。"""
from __future__ import annotations

import importlib
import pkgutil
import re

_PLUGINS = {}


def register_auth(name, handler, *, options=(), required=()):
    """handler(config, credentials, method, url, body_bytes) -> 鉴权头。"""
    if name in _PLUGINS:
        raise ValueError(f"鉴权插件重复注册：{name}")
    _PLUGINS[name] = (handler, frozenset(options), frozenset(required))


def auth_errors(config):
    if not isinstance(config, dict) or config.get("plugin") not in _PLUGINS:
        return ["auth.plugin：未注册的鉴权插件"]
    _, options, _ = _PLUGINS[config["plugin"]]
    unknown = set(config) - options - {"plugin"}
    errors = [f"auth：未知插件选项 {', '.join(sorted(unknown))}"] if unknown else []
    for key, value in config.items():
        if not isinstance(value, str) or "\r" in value or "\n" in value:
            errors.append(f"auth.{key}：须为不含换行的字符串")
    if config.get("plugin") == "header" and not re.fullmatch(r"[!#$%&'*+.^_`|~0-9A-Za-z-]+", config.get("header", "X-Api-Key")):
        errors.append("auth.header：须为有效 HTTP 头名称")
    return errors


def apply_auth(config, credentials, method, url, body, headers):
    errors = auth_errors(config)
    if errors:
        raise ValueError("；".join(errors))
    handler, _, required = _PLUGINS[config["plugin"]]
    missing = [key for key in required if not credentials.get(key)]
    if missing:
        raise ValueError("鉴权缺少凭据：" + ", ".join(missing))
    # 配置和调用方头不能覆盖插件生成的鉴权头。
    supplied = handler(config, credentials, method, url, body)
    lowered = {key.lower() for key in supplied}
    return {**{k: v for k, v in headers.items() if k.lower() not in lowered}, **supplied}


def auth_catalog():
    return {name: {"options": sorted(options), "required_credentials": sorted(required)}
            for name, (_, options, required) in _PLUGINS.items()}


for _module in sorted(pkgutil.iter_modules(__path__), key=lambda m: m.name):
    if not _module.name.startswith("_"):
        importlib.import_module(f"{__name__}.{_module.name}")
