"""协议档案的唯一字段定义，目录、平台校验和表单共用此 Schema。"""
from __future__ import annotations

import re


def obj(properties, required=()):
    return {"type": "object", "properties": properties, "required": list(required), "additionalProperties": False}


def text(title="", **extra):
    return {"type": "string", "maxLength": 2048, **({"title": title} if title else {}), **extra}


POINTER = text(pattern=r"^(?:/(?:[^~]|~[01])*)*$")
RESPONSE = obj({
    **{key: POINTER for key in ("task_id", "status", "video_url", "usage", "error", "asset_id", "name", "done")},
    "http_success": {"type": "array", "items": {"type": "integer", "minimum": 200, "maximum": 299}, "minItems": 1},
    "state_map": {"type": "object", "additionalProperties": {"enum": ["WAITING", "SUCCESS", "FAILED"]}, "minProperties": 1},
    "business_code": obj({"path": POINTER, "accepted": {"type": "array", "minItems": 1}}, ("path", "accepted")),
})
OPERATION = obj({
    "method": {"enum": ["GET", "POST", "PUT", "PATCH", "DELETE"]},
    "path": text(pattern=r"^/(?!/)[A-Za-z0-9/_.{}:-]*$", maxLength=256),
    "path_mode": {"enum": ["append", "root"]},
    "encoding": {"enum": ["json", "multipart"]},
    "body": {"type": "object"}, "query": {"type": "object"}, "headers": {"type": "object"},
    "file_field": text(pattern=r"^[A-Za-z0-9_-]{1,64}$"), "response": RESPONSE,
    # video_url_template：成功响应不携带视频地址的协议（如 Sora 2 的 content
    # 端点）用模板生成，{task_id} 取任务号；相对路径由客户端按 Base URL 补全。
    "video_url_template": text(pattern=r"^/(?!/)[A-Za-z0-9/_.{}:-]*$", maxLength=256),
    # path_quote：路径变量默认百分号编码；资源名含路径分隔符的协议（如 Gemini
    # operations）选 literal 原样拼接。
    "path_quote": {"enum": ["encode", "literal"]},
}, ("method", "path", "response"))
DEFINITION_SCHEMA = obj({
    "version": {"enum": [1]},
    "auth": {"type": "object", "required": ["plugin"], "properties": {"plugin": text()}, "additionalProperties": text()},
    "video": obj({
        "submit": OPERATION, "poll": OPERATION,
        "supports_image": {"type": "boolean"},
        "requires_reference": {"type": "boolean"},
        "reference_template": text(pattern=r"^[^\r\n]*$"),
    }, ("submit", "poll")),
    "assets": obj({
        "upload": OPERATION, "query": OPERATION,
        "workflow": {"type": "array", "items": {"enum": ["upload", "wait_ready", "render", "download"]}, "minItems": 3, "uniqueItems": True},
    }, ("upload", "workflow")),
}, ("version", "auth", "video"))

FAMILIES = ["ark_action", "handle_rest", "direct", "multipart_file", "mapped"]
VIDEO_STYLES = ["ark_native", "gateway_shell", "sandai_native", "mapped"]
ACTION_NAMES = ["CreateAssetGroup", "ListAssetGroups", "GetAssetGroup", "UpdateAssetGroup", "DeleteAssetGroup",
                "CreateAsset", "GetAsset", "ListAssets", "UpdateAsset", "DeleteAsset"]
PROFILE_SCHEMA = obj({
    "asset_family": {"title": "素材族", "enum": FAMILIES},
    "asset_list_style": {"title": "列表过滤风格", "enum": ["filter_wrapped", "top_level"]},
    "video_style": {"title": "视频报文", "enum": VIDEO_STYLES},
    "video_client_style": {"enum": ["lumi"]},
    "base_path_policy": {"title": "地址前缀", "enum": ["exact", "strip_known_version"]},
    # 端点路径允许冒号：Gemini/Veo 一类把方法挂在路径上
    # （{model}:predictLongRunning），与 OPERATION.path 同口径。
    **{key: text(title, pattern=r"^/[A-Za-z0-9/_.{}:-]*$", maxLength=256) for key, title in (
        ("asset_action_endpoint", "素材 Action 路径"), ("handle_endpoint", "句柄路径"),
        ("asset_upload_endpoint", "文件上传路径"), ("asset_query_endpoint", "素材查询路径"),
        ("video_submit_endpoint", "视频提交路径"), ("video_status_endpoint", "视频查单路径"))},
    "asset_base_url": text("素材服务地址"), "lumi_base_url": text("Lumi 地址"),
    "video_model": text("默认模型", minLength=1, maxLength=128),
    "video_resolution": {"title": "默认分辨率", "enum": ["480p", "720p", "1080p", "1440p", "2160p"]},
    "requires_idempotency_key": {"type": "boolean", "title": "需要幂等键"},
    "asset_review_relaxed": {"type": "boolean", "title": "宽松审核"},
    "asset_operations": {"type": "array", "items": {"enum": ACTION_NAMES}, "uniqueItems": True},
    "definition": {**DEFINITION_SCHEMA, "title": "声明式协议定义"},
})


def schema_errors(value, rule, path="protocol_profile", depth=0):
    """校验本模块导出的 Schema 子集；业务约束另作语义校验。"""
    if depth > 32:
        return [f"{path}：嵌套超过 32 层"]
    kind = rule.get("type")
    types = {"object": lambda v: isinstance(v, dict), "array": lambda v: isinstance(v, list),
             "string": lambda v: isinstance(v, str), "boolean": lambda v: isinstance(v, bool),
             "integer": lambda v: isinstance(v, int) and not isinstance(v, bool)}
    if kind and not types[kind](value):
        return [f"{path}：须为 {kind}"]
    if "enum" in rule and not any(type(value) is type(option) and value == option for option in rule["enum"]):
        return [f"{path}：仅限 {rule['enum']}"]
    errors = []
    if isinstance(value, dict):
        props = rule.get("properties", {})
        errors += [f"{path}.{key}：必填" for key in rule.get("required", []) if key not in value]
        if len(value) < rule.get("minProperties", 0):
            errors.append(f"{path}：不能是空对象")
        for key, child in value.items():
            child_rule = props.get(key, rule.get("additionalProperties", {}))
            if child_rule is False:
                errors.append(f"{path}.{key}：未知字段")
            elif isinstance(child_rule, dict):
                errors += schema_errors(child, child_rule, f"{path}.{key}", depth + 1)
    elif isinstance(value, list):
        if len(value) < rule.get("minItems", 0):
            errors.append(f"{path}：数组项不足")
        if rule.get("uniqueItems") and any(child in value[:i] for i, child in enumerate(value)):
            errors.append(f"{path}：不能重复")
        errors += [e for i, child in enumerate(value) for e in schema_errors(child, rule.get("items", {}), f"{path}[{i}]", depth + 1)]
    elif isinstance(value, str):
        if not rule.get("minLength", 0) <= len(value) <= rule.get("maxLength", 65536):
            errors.append(f"{path}：字符串长度超限")
        if "pattern" in rule and not re.fullmatch(rule["pattern"], value):
            errors.append(f"{path}：格式不合法")
    elif isinstance(value, int) and not isinstance(value, bool):
        if not rule.get("minimum", value) <= value <= rule.get("maximum", value):
            errors.append(f"{path}：数值越界")
    return errors


def definition_errors(definition):
    from .protocol_mapping import template_errors, SOURCE_NAMES
    from .protocol_plugins import auth_errors
    errors = schema_errors(definition, DEFINITION_SCHEMA, "definition")
    if errors:
        return errors
    errors += auth_errors(definition["auth"])
    operations = [(f"video.{name}", op) for name, op in definition["video"].items() if name in ("submit", "poll")]
    operations += [(f"assets.{name}", op) for name, op in definition.get("assets", {}).items() if name in ("upload", "query")]
    for name, operation in operations:
        for key in ("body", "query", "headers"):
            errors += template_errors(operation.get(key, {}), f"{name}.{key}")
            if any(str(k).startswith("$") for k in operation.get(key, {})):
                errors.append(f"{name}.{key}：根节点须为报文对象，表达式放在字段中")
        placeholders = re.findall(r"\{([^{}]+)\}", operation["path"])
        if set(placeholders) - SOURCE_NAMES or re.sub(r"\{[a-z_]+\}", "", operation["path"]).count("{") or "}" in re.sub(r"\{[a-z_]+\}", "", operation["path"]):
            errors.append(f"{name}.path：含未知占位符")
        if operation.get("encoding") == "multipart" and name != "assets.upload":
            errors.append(f"{name}.encoding：multipart 仅用于素材上传")
        if operation["method"] == "GET" and "body" in operation:
            errors.append(f"{name}：GET 不允许请求体，请配置 query")
        mapping = operation["response"]
        if "state_map" in mapping and "status" not in mapping:
            errors.append(f"{name}.response：状态映射必须配置 status 路径")
    if "task_id" not in definition["video"]["submit"]["response"]:
        errors.append("video.submit.response.task_id：必填")
    poll = definition["video"]["poll"]["response"]
    if definition["video"].get("requires_reference") and not definition["video"].get("supports_image"):
        errors.append("video.requires_reference：须同时声明 supports_image")
    has_url = ("video_url" in poll or "video_url_template" in definition["video"]["poll"])
    if not (({"status", "state_map"} <= set(poll) and has_url) or ("done" in poll and has_url)):
        errors.append("video.poll.response：须配置 status、state_map、video_url（或 LRO done + video_url / 模板）")
    assets = definition.get("assets")
    if assets:
        if not definition["video"].get("supports_image"):
            errors.append("video.supports_image：素材链路须声明引用能力")
        expected = ["upload", "wait_ready", "render", "download"] if "query" in assets else ["upload", "render", "download"]
        if assets["workflow"] != expected:
            errors.append("assets.workflow：须按 upload → 可选 wait_ready → render → download 顺序执行")
        if "asset_id" not in assets["upload"]["response"]:
            errors.append("assets.upload.response.asset_id：必填")
        if "query" in assets and not {"status", "state_map"} <= set(assets["query"]["response"]):
            errors.append("assets.query.response：须配置 status、state_map")
        if assets["upload"].get("encoding") == "multipart" and definition["auth"]["plugin"] == "volc_v4":
            errors.append("assets.upload：multipart 签名需专用插件，不能使用 JSON 字节签名器")
    reference = definition["video"].get("reference_template", "asset://{asset_id}")
    if reference.count("{asset_id}") != 1 or "{" in reference.replace("{asset_id}", "") or "}" in reference.replace("{asset_id}", ""):
        errors.append("video.reference_template：只允许一个 {asset_id} 占位符")
    return errors
