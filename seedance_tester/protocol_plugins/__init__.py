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


class HeaderValueError(ValueError):
    """HTTP 头/凭据含非法字符。消息只含字段名与位置，不含凭据原文，可直接展示。"""


def require_latin1(field, value):
    """HTTP 头值只能承载 latin-1：中文/全角字符会在 requests 发包时抛
    UnicodeEncodeError（平台通常只看到一句 latin-1 编码错误，难以定位到凭据）。
    这里提前转成可读的配置错误；控制字符同样会让 http.client 拒绝发送。"""
    if value is None or value == "":
        return
    text = str(value)
    try:
        text.encode("latin-1")
    except UnicodeEncodeError as exc:
        raise HeaderValueError(
            f"{field} 含非 ASCII 字符（第 {exc.start + 1} 个字符起）——HTTP 请求头只支持 "
            "latin-1，请检查是否误填了中文说明、占位符或全角字符") from None
    for index, char in enumerate(text):
        if ord(char) < 0x20 or ord(char) == 0x7F:
            raise HeaderValueError(
                f"{field} 含控制字符（第 {index + 1} 个字符），不能作为 HTTP 请求头；"
                "请检查是否复制了换行或不可见字符")


def apply_auth(config, credentials, method, url, body, headers):
    errors = auth_errors(config)
    if errors:
        raise ValueError("；".join(errors))
    handler, _, required = _PLUGINS[config["plugin"]]
    missing = [key for key in required if not credentials.get(key)]
    if missing:
        raise ValueError("鉴权缺少凭据：" + ", ".join(missing))
    for key in required:
        require_latin1(f"鉴权凭据 {key}", credentials.get(key))
    # 配置和调用方头不能覆盖插件生成的鉴权头。
    supplied = handler(config, credentials, method, url, body)
    for name, value in supplied.items():
        require_latin1(f"鉴权头 {name}", value)
    lowered = {key.lower() for key in supplied}
    return {**{k: v for k, v in headers.items() if k.lower() not in lowered}, **supplied}


def auth_catalog():
    return {name: {"options": sorted(options), "required_credentials": sorted(required)}
            for name, (_, options, required) in _PLUGINS.items()}


for _module in sorted(pkgutil.iter_modules(__path__), key=lambda m: m.name):
    if not _module.name.startswith("_"):
        importlib.import_module(f"{__name__}.{_module.name}")
