"""声明式协议的受限解释器：只做取值、模板、类型转换，不执行配置中的代码。"""
from __future__ import annotations

import copy
import json
import math
import re
import uuid
from urllib.parse import quote, urlencode

from .protocol_urls import join_endpoint, http_url

MISSING = object()
SOURCE_NAMES = {"model", "prompt", "duration_s", "resolution", "aspect_ratio", "fps",
                "task_id", "asset_id", "image_url", "image_role", "reference", "name", "operation_id"}


class RenderedBody(dict):
    """报文仍是普通 JSON 对象，构造上下文仅供同次请求的 query/headers 使用。"""
    def __init__(self, body, context):
        super().__init__(body)
        self.context = context


def pointer(value, path, default=MISSING):
    """JSON Pointer；数组下标只允许非负十进制，不猜测响应信封。"""
    if path == "":
        return value
    if not isinstance(path, str) or not path.startswith("/"):
        raise ValueError(f"响应路径须为 JSON Pointer：{path!r}")
    for token in path[1:].split("/"):
        token = token.replace("~1", "/").replace("~0", "~")
        if isinstance(value, dict) and token in value:
            value = value[token]
        elif isinstance(value, list) and token.isdecimal() and int(token) < len(value):
            value = value[int(token)]
        else:
            return default
    return value


def render(template, context):
    if isinstance(template, dict):
        if "$when" in template:
            return render(template["value"], context) if context.get(template["$when"]) else MISSING
        if "$from" in template:
            key = template["$from"]
            value = context.get(key, MISSING)
            if value is MISSING or value is None or value == "":
                if "default" in template:
                    value = copy.deepcopy(template["default"])
                elif template.get("omit_if_empty"):
                    return MISSING
                else:
                    raise ValueError(f"请求模板缺少必需输入：{key}")
            if "map" in template:
                lookup = str(value)
                if lookup not in template["map"]:
                    raise ValueError(f"输入 {key} 未声明映射值：{lookup}")
                value = copy.deepcopy(template["map"][lookup])
            kind = template.get("type")
            if kind:
                try:
                    if kind == "string":
                        if isinstance(value, (dict, list)):
                            raise ValueError("对象不能转字符串")
                        value = str(value)
                    elif kind in ("integer", "number"):
                        if isinstance(value, bool):
                            raise ValueError("布尔值不能转数字")
                        numeric = float(value)
                        if not math.isfinite(numeric) or (kind == "integer" and numeric != int(numeric)):
                            raise ValueError("不是有限整数/数字")
                        value = int(numeric) if kind == "integer" else numeric
                    elif kind == "boolean":
                        if not isinstance(value, bool) and value not in ("true", "false"):
                            raise ValueError("须为布尔值或 true/false")
                        value = value is True or value == "true"
                except (TypeError, ValueError, OverflowError) as exc:
                    raise ValueError(f"输入 {key} 无法转换为 {kind}") from exc
            return copy.deepcopy(value)
        result = {}
        for key, child in template.items():
            value = render(child, context)
            if value is not MISSING:
                result[key] = value
        return result
    if isinstance(template, list):
        values = [render(child, context) for child in template]
        return [v for v in values if v is not MISSING]
    return copy.deepcopy(template)


def template_errors(value, path="body", depth=0):
    if depth > 24:
        return [f"{path}：模板嵌套最多 24 层"]
    if isinstance(value, dict):
        if "$when" in value:
            if set(value) != {"$when", "value"} or not isinstance(value["$when"], str) or value["$when"] not in SOURCE_NAMES:
                return [f"{path}：条件表达式须包含已知 $when 输入与 value"]
            return template_errors(value["value"], path + ".value", depth + 1)
        if "$from" in value:
            errors = []
            if set(value) - {"$from", "default", "type", "omit_if_empty", "map"}:
                errors.append(f"{path}：取值表达式含未知字段")
            if not isinstance(value["$from"], str) or value["$from"] not in SOURCE_NAMES:
                errors.append(f"{path}：未知输入 {value['$from']!r}")
            if value.get("type") not in (None, "integer", "number", "string", "boolean"):
                errors.append(f"{path}：不支持的类型转换")
            if "omit_if_empty" in value and not isinstance(value["omit_if_empty"], bool):
                errors.append(f"{path}.omit_if_empty：须为布尔")
            if "map" in value and not isinstance(value["map"], dict):
                errors.append(f"{path}.map：须为取值映射对象")
            return errors
        if any(str(key).startswith("$") for key in value):
            return [f"{path}：不支持的表达式，仅允许 $from"]
        return [e for key, child in value.items() for e in template_errors(child, f"{path}.{key}", depth + 1)]
    if isinstance(value, list):
        return [e for i, child in enumerate(value) for e in template_errors(child, f"{path}[{i}]", depth + 1)]
    return []


def context_for(model="", prompt="", params=None, **extra):
    params = params or {}
    return {"model": model, "prompt": prompt,
            "duration_s": params.get("duration_s", params.get("duration", params.get("seconds", 5))),
            "resolution": params.get("resolution", params.get("size")),
            "aspect_ratio": params.get("aspect_ratio", params.get("ratio", "16:9")),
            "fps": params.get("fps"), "asset_id": "", "image_url": "", "image_role": "reference_image",
            "operation_id": uuid.uuid4().hex, **extra}


def build_request(operation, base, context, auth, credentials, extra_headers=None, *, body_override=MISSING):
    """方法、路径、查询和请求体同源生成；签名覆盖实际发送的 UTF-8 字节。"""
    from .protocol_plugins import apply_auth, require_latin1
    context = {"operation_id": uuid.uuid4().hex, **context}
    path = operation["path"]
    literal = operation.get("path_quote") == "literal"
    for key in re.findall(r"\{([a-z_]+)\}", path):
        value = context.get(key, MISSING)
        if value is MISSING or value in (None, ""):
            raise ValueError(f"端点缺少必需输入：{key}")
        path = path.replace("{" + key + "}", str(value) if literal else quote(str(value), safe=""))
    url = join_endpoint(base, path, mode=operation.get("path_mode", "append"))
    query = render(operation.get("query", {}), context)
    if query:
        if any(isinstance(v, dict) or isinstance(v, list) and any(isinstance(c, (dict, list)) for c in v) for v in query.values()):
            raise ValueError("查询参数仅支持标量或标量数组")
        url += "?" + urlencode(query, doseq=True)
    body = (render(operation["body"], context) if "body" in operation else None) if body_override is MISSING else body_override
    headers = {**(extra_headers or {}), **render(operation.get("headers", {}), context)}
    method = operation.get("method", "POST")
    if body is not None and operation.get("encoding", "json") == "json":
        data = json.dumps(body, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        headers.setdefault("Content-Type", "application/json")
    else:
        data = b""
    headers = apply_auth(auth, credentials, method, url, data, headers)
    # 声明的自定义头可能把 prompt 等输入放进头里；HTTP 头只能 latin-1，
    # 提前报可读错误，避免 requests 抛裸 UnicodeEncodeError。
    for name, value in headers.items():
        require_latin1(f"请求头 {name}", value)
    wire = {"method": method, "url": url, "headers": headers}
    if body is not None:
        wire["data"] = data if operation.get("encoding", "json") == "json" else body
    return wire


def extract_response(operation, raw, status_code):
    mapping = operation["response"]
    if status_code not in mapping.get("http_success", [200, 201, 202]):
        return {"error": f"HTTP {status_code}"}
    if not isinstance(raw, dict):
        return {"error": "响应须为 JSON 对象"}
    code = mapping.get("business_code")
    business_ok = False
    if code:
        actual = pointer(raw, code["path"])
        if actual is MISSING or not any(type(actual) is type(accepted) and actual == accepted for accepted in code["accepted"]):
            error = pointer(raw, mapping.get("error", "/error/message"), "业务错误")
            return {"error": str(error)}
        business_ok = True  # 业务码是权威成功信号：body 自带的 message 字段不算错误
    fields = ("task_id", "status", "video_url", "usage", "error", "asset_id", "name", "done")
    result = {key: pointer(raw, mapping[key], None) for key in fields if key in mapping}
    if business_ok:
        # 业务码已确认成功时，body 自带的 message 字段不算错误。必须在校验状态
        # 之前清掉——放到函数末尾会把后面「未声明的任务状态」等真实错误一并吞掉，
        # 未知状态静默变 WAITING（2026-12-23 回归）。
        result.pop("error", None)
    # done 布尔态（Gemini/Veo 一类 LRO 协议没有 status 字符串，只有 done+error）：
    # done=true 视为成功（错误信封由 mapped_task 按 error 降级），否则仍在运行。
    if "done" in mapping:
        if pointer(raw, mapping["done"], None) is True:
            result["state"] = "SUCCESS"
        else:
            result["state"] = "WAITING"
    if "state_map" in mapping:
        status = result.get("status")
        if status is None:
            result["error"] = result.get("error") or "响应缺少已声明的状态字段"
        elif isinstance(status, (str, int)):
            state = mapping["state_map"].get(str(status))
            if state is None:
                result["error"] = f"未声明的任务状态：{status}"
            else:
                result["state"] = state
        else:
            result["error"] = "响应状态须为字符串或整数"
    return result


def mapped_task(definition, raw, status_code=200, *, submit=False):
    operation = definition["video"]["submit" if submit else "poll"]
    fields = extract_response(operation, raw, status_code)
    state = fields.get("state", "WAITING")
    error = fields.get("error")
    if error or state == "FAILED":
        state, error = "FAILED", str(error or fields.get("status") or "视频生成失败")
    task_id = fields.get("task_id")
    if task_id is not None and (isinstance(task_id, bool) or not isinstance(task_id, (str, int))):
        state, error = "FAILED", "任务号须为字符串或整数"
    if submit and task_id in (None, ""):
        state, error = "FAILED", error or "提交未返回配置路径对应的任务号"
    video_url = fields.get("video_url")
    if not video_url and state == "SUCCESS" and not submit:
        # 成功响应不带视频地址的协议（Sora 2 content 端点一类）：按模板生成，
        # {task_id} 取任务号；相对路径由客户端按 Base URL 补全。
        template = definition["video"]["poll"].get("video_url_template")
        if template and task_id:
            video_url = template.replace("{task_id}", str(task_id))
    if state == "SUCCESS" and not submit:
        if video_url and str(video_url).startswith("/"):
            pass  # 相对路径：合法，交由下载方拼接 Base URL
        else:
            try:
                http_url(video_url)
            except (TypeError, ValueError, AttributeError):
                state, error = "FAILED", "任务成功但视频地址缺失或无效"
    usage = fields.get("usage") or {}
    if not isinstance(usage, dict):
        state, error = "FAILED", "usage 须为对象"
        usage = {}
    return {"task_id": str(task_id) if task_id is not None else "", "state": state, "video_url": video_url,
            "usage": usage, "error": error or "", "raw": raw}
