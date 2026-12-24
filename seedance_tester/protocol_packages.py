"""从独立 JSON 包加载渠道，支持模板继承与严格校验；不导入配置指定的代码。"""
from __future__ import annotations

import copy
import json
import os
from pathlib import Path
import re
import sys

from .protocol_schema import PROFILE_SCHEMA, definition_errors, schema_errors

PACKAGE_ROOT = Path(__file__).parent / "protocols"
NAME = re.compile(r"^[a-z0-9_-]{1,32}$")


def merge(base, override):
    result = copy.deepcopy(base)
    for key, value in override.items():
        if isinstance(value, dict) and set(value) == {"$replace"}:
            result[key] = copy.deepcopy(value["$replace"])
        elif isinstance(value, dict) and value == {"$delete": True}:
            result.pop(key, None)
        else:
            result[key] = merge(result[key], value) if isinstance(value, dict) and isinstance(result.get(key), dict) else copy.deepcopy(value)
    return result


def validate_profile(profile):
    from .protocol_urls import http_url
    errors = schema_errors(profile, PROFILE_SCHEMA)
    if errors:
        return errors
    if (profile.get("video_style") == "mapped" or profile.get("asset_family") == "mapped") and "definition" not in profile:
        errors.append("definition：声明式协议须提供定义")
    for key in ("asset_base_url", "lumi_base_url"):
        if key in profile:
            try:
                parsed = http_url(profile[key])
                if parsed.query:
                    raise ValueError("不能含查询参数")
            except (ValueError, TypeError):
                errors.append(f"{key}：须为无凭据/查询/片段的 http(s) 地址")
    for key, value in profile.items():
        if key.endswith("endpoint") and ("{" in value or "}" in value):
            # 提交路径允许 {model}：Gemini/Veo 把模型名嵌在路径里
            # （/v1beta/models/{model}:predictLongRunning）。
            allowed = {"video_submit_endpoint": ("{model}",),
                       "video_status_endpoint": ("{task_id}",),
                       "asset_query_endpoint": ("{asset_id}",)}.get(key, ())
            remainder = value
            for token in allowed:
                remainder = remainder.replace(token, "")
            if "{" in remainder or "}" in remainder:
                errors.append(f"{key}：不支持的占位符")
    if "definition" in profile:
        errors += definition_errors(profile["definition"])
    return errors


def normalize_spec(spec):
    spec = copy.deepcopy(spec)
    definition = spec.get("definition")
    if not definition and (spec.get("asset_family") == "mapped" or spec.get("video_style") == "mapped"):
        raise ValueError("声明式协议须提供 definition")
    if definition:
        spec.pop("video_client_style", None)
        spec["video_style"] = "mapped"
        spec["video_submit_endpoint"] = definition["video"]["submit"]["path"]
        spec["video_status_endpoint"] = definition["video"]["poll"]["path"]
        spec["base_path_policy"] = spec.get("base_path_policy", "exact")
        family = spec.get("asset_family", "direct")
        spec["asset_family"] = "mapped" if "assets" in definition else ("direct" if family == "mapped" else family)
    return spec


def load_profiles(roots=None):
    roots = [Path(root) for root in roots] if roots is not None else [PACKAGE_ROOT]
    if roots == [PACKAGE_ROOT] and os.getenv("SEEDANCE_PROTOCOL_DIR"):
        roots.append(Path(os.environ["SEEDANCE_PROTOCOL_DIR"]).resolve())
    channels, templates = {}, {}
    for root in roots:
        if not root.is_dir():
            raise ValueError(f"协议包目录不存在：{root}")
        for folder, entries in (("templates", templates), ("channels", channels)):
            for path in sorted((root / folder).glob("*.json")):
                if path.stat().st_size > 1024 * 1024:
                    raise ValueError(f"协议包超过 1MiB：{path.name}")
                raw = json.loads(path.read_text(encoding="utf-8"))
                if not isinstance(raw, dict) or type(raw.get("schema_version")) is not int or raw.get("schema_version") != 1:
                    raise ValueError(f"协议包版本须为 1：{path.name}")
                name = raw.get("id", path.stem)
                if not isinstance(name, str) or not NAME.fullmatch(name) or name in entries:
                    raise ValueError(f"协议包名称非法或重复：{path.name}")
                if raw.get("extends") is not None and (not isinstance(raw["extends"], str) or not NAME.fullmatch(raw["extends"])):
                    raise ValueError(f"协议包 extends 须为模板名：{path.name}")
                allowed = set(PROFILE_SCHEMA["properties"]) | {"schema_version", "id", "extends", "label", "base_url", "requires_base_url", "description"}
                if set(raw) - allowed:
                    raise ValueError(f"协议包含未知字段：{path.name}")
                entries[name] = raw

    def resolve(raw, trail=()):
        parent = raw.get("extends")
        if parent:
            if parent in trail or parent not in templates:
                raise ValueError(f"协议模板继承循环或不存在：{parent}")
            raw = merge(resolve(templates[parent], (*trail, parent)), raw)
        return {k: v for k, v in raw.items() if k not in ("schema_version", "id", "extends", "description")}

    result = {}
    for name, raw in channels.items():
        spec = resolve(raw)
        errors = validate_profile({k: v for k, v in spec.items() if k in PROFILE_SCHEMA["properties"] and not (k == "video_model" and v == "")})
        if errors:
            raise ValueError(f"协议包 {name}：" + "；".join(errors))
        spec = normalize_spec(spec)
        if not spec.get("video_style") or not spec.get("asset_family"):
            raise ValueError(f"协议包 {name} 缺少视频/素材族")
        spec.setdefault("base_url", "")
        spec.setdefault("video_model", "")
        if not isinstance(spec.get("label", name), str) or not isinstance(spec.get("requires_base_url", False), bool):
            raise ValueError(f"协议包 {name} 的 label/requires_base_url 类型错误")
        if not isinstance(spec["base_url"], str) or len(spec["base_url"]) > 2048:
            raise ValueError(f"协议包 {name} 的 base_url 须为字符串（≤2048 字符）")
        if spec["base_url"]:
            from .protocol_urls import normalize_base
            normalize_base(spec["base_url"])
        result[name] = spec
    return result


def check_fixtures(path):
    """只构造报文与解析样本，不创建 HTTP 客户端，不访问渠道。"""
    from .protocol_generation import ChannelProfile
    files = sorted(path.glob("*.json")) if path.is_dir() else [path]
    if not files:
        raise ValueError("未找到报文样本")
    errors = []
    for file in files:
        try:
            fixture = json.loads(file.read_text(encoding="utf-8"))
            inputs = fixture["inputs"]
            profile = ChannelProfile.resolve(fixture["profile"])
            params = {k: v for k, v in inputs.items() if k not in ("model", "prompt", "asset_id", "image_url")}
            image = {k: inputs[k] for k in ("asset_id", "image_url") if k in inputs}
            payload = profile.payload(inputs["model"], inputs["prompt"], params, **image)
            wire = profile.request(fixture.get("base_url", "https://offline.test:8443/tenant/v1"),
                api_key="offline-key", access_key="offline-ak", secret_key="offline-sk", payload=payload)
            actual = json.loads(wire["data"]) if "data" in wire else wire.get("json")
            if json.dumps(actual, sort_keys=True) != json.dumps(fixture["submit_body"], sort_keys=True) or wire.get("method", "POST") != fixture["submit_method"]:
                raise ValueError("提交方法/请求体与样本不一致")
            if not wire["url"].endswith(fixture["submit_path"]):
                raise ValueError("提交 URL 与样本不一致")
            submitted = profile.parse(fixture["submit_response"], fixture.get("submit_status", 200), submit=True)
            if submitted.state == "FAILED" or submitted.task_id != fixture["expected"]["task_id"]:
                raise ValueError("提交响应的任务号与样本不一致")
            poll_wire = profile.request(fixture.get("base_url", "https://offline.test:8443/tenant/v1"),
                api_key="offline-key", access_key="offline-ak", secret_key="offline-sk", task_id=submitted.task_id)
            poll_body = json.loads(poll_wire["data"]) if poll_wire.get("data") else poll_wire.get("json")
            if json.dumps(poll_body, sort_keys=True) != json.dumps(fixture.get("poll_body"), sort_keys=True) or poll_wire.get("method", "GET") != fixture.get("poll_method", "GET"):
                raise ValueError("查询方法/请求体与样本不一致")
            if "poll_path" in fixture and not poll_wire["url"].endswith(fixture["poll_path"]):
                raise ValueError("查询 URL 与样本不一致")
            parsed = profile.parse(fixture["poll_response"], fixture.get("poll_status", 200))
            for key, expected in fixture["expected"].items():
                if json.dumps(getattr(parsed, key), sort_keys=True) != json.dumps(expected, sort_keys=True):
                    raise ValueError(f"响应映射 {key} 与样本不一致")
        except (ValueError, TypeError, KeyError, AttributeError, OSError) as exc:
            errors.append(f"{file.name}：{exc}")
    return {"ok": not errors, "checked": len(files), "errors": errors}


def main():
    """平台使用 stdin 校验档案，避免把大配置或凭据写进命令行。"""
    if len(sys.argv) == 3 and sys.argv[1] == "check":
        try:
            result = check_fixtures(Path(sys.argv[2]))
        except (ValueError, OSError) as exc:
            result = {"ok": False, "errors": [str(exc)]}
        print(json.dumps(result, ensure_ascii=False))
        return 0 if result["ok"] else 1
    if len(sys.argv) != 2 or sys.argv[1] not in ("validate", "schema"):
        print("用法：python -m seedance_tester.protocol_packages validate|schema|check <样本文件或目录>", file=sys.stderr)
        return 2
    if sys.argv[1] == "schema":
        result = PROFILE_SCHEMA
    else:
        try:
            raw = sys.stdin.read(1024 * 1024 + 1)
            errors = ["档案超过 1MiB"] if len(raw) > 1024 * 1024 else validate_profile(json.loads(raw))
        except (ValueError, TypeError, RecursionError):
            errors = ["档案须为有效 JSON 对象"]
        result = {"ok": not errors, "errors": errors}
        if not errors:
            result["profile"] = normalize_spec(json.loads(raw))
    print(json.dumps(result, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
