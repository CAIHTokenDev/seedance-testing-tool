"""渠道档案的纯报文适配：三种引擎共用构造与解析，不包含重试或评分。"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any
from urllib.parse import quote
import uuid

from .channel_profiles import effective_protocol, validate_profile
from .protocol_urls import join_endpoint, profile_base, validate_sora_compat_base


@dataclass(frozen=True)
class VideoTask:
    task_id: str = ""
    state: str = "WAITING"
    video_url: str | None = None
    usage: dict = field(default_factory=dict)
    error: str = ""
    raw: dict = field(default_factory=dict)


def task_node(raw: dict) -> dict:
    for key in ("task", "data"):
        if isinstance(raw.get(key), dict):
            return raw[key]
    return raw


def error_message(raw: Any) -> str:
    if not isinstance(raw, dict):
        return "响应须为 JSON 对象"
    node = task_node(raw)
    error = node.get("error") or raw.get("error")
    if isinstance(error, dict):
        return str(error.get("message") or error.get("code") or "未知错误")
    return str(error or node.get("fail_reason") or node.get("message") or raw.get("message") or "")


def parse_task(style: str, raw: dict, *, status_code: int = 200) -> VideoTask:
    if not isinstance(raw, dict):
        return VideoTask(state="FAILED", error="响应须为 JSON 对象")
    node = task_node(raw)
    task_id = str(node.get("id") or node.get("task_id") or raw.get("task_id") or "")
    usage = node.get("usage") or raw.get("usage") or {}
    usage = usage if isinstance(usage, dict) else {}
    if status_code not in (200, 201, 202) or raw.get("code") not in (None, 0, 200, "success"):
        return VideoTask(task_id, "FAILED", usage=usage, error=error_message(raw) or f"HTTP {status_code}", raw=raw)
    status = str(node.get("status") or "").lower()
    if not status and (node.get("error") or raw.get("error")):
        return VideoTask(task_id, "FAILED", usage=usage, error=error_message(raw), raw=raw)
    successes = {"sandai_native": ("succeeded",), "ark_native": ("succeeded", "completed"),
                 "gateway_shell": ("success", "completed", "succeeded")}
    failures = {"sandai_native": ("failed", "canceled"),
                "ark_native": ("failed", "cancelled", "expired", "timeout"),
                "gateway_shell": ("failure", "failed")}
    if style not in successes:
        raise ValueError(f"未适配的视频报文族：{style}")
    if status in failures[style]:
        return VideoTask(task_id, "FAILED", usage=usage,
                         error=f"视频任务生成失败 (status={status}): {error_message(raw) or status}", raw=raw)
    if status not in successes[style]:
        return VideoTask(task_id, "WAITING", usage=usage, raw=raw)
    url = None
    if style == "sandai_native":
        output = node.get("output") or {}
        url = output.get("videoUrl") if isinstance(output, dict) else None
    elif style == "gateway_shell":
        content = node.get("content") or {}
        url = node.get("result_url") or (content.get("video_url") if isinstance(content, dict) else None)
    else:
        outputs = node.get("outputs") or []
        url = next((u for u in outputs if isinstance(u, str) and u.startswith(("http://", "https://"))), None)
        content = node.get("content") or {}
        if isinstance(content, dict):
            url = url or content.get("video_url") or content.get("original_video_url")
        url = url or node.get("video_url")
        for item in node.get("data") or []:
            if not url and isinstance(item, dict):
                url = item.get("url") or item.get("video_url")
    if not isinstance(url, str) or not url:
        field_name = "output.videoUrl" if style == "sandai_native" else "video_url"
        return VideoTask(task_id, "FAILED", usage=usage,
                         error=f"任务成功但 {field_name} 为空（产物不可用）", raw=raw)
    return VideoTask(task_id, "SUCCESS", url, usage, raw=raw)


def build_payload(style: str, model: str, prompt: str, params: dict,
                  *, asset_id: str = "", image_url: str = "", image_role: str = "reference_image") -> dict:
    duration = params.get("duration_s", params.get("duration", params.get("seconds", 5)))
    resolution = params.get("resolution", params.get("size"))
    ratio = params.get("aspect_ratio", params.get("ratio", "16:9"))
    common = {k: v for k, v in {"duration": duration, "resolution": resolution}.items() if v not in (None, "")}
    reference = f"asset://{asset_id}" if asset_id else image_url
    if style == "sandai_native":
        parts = [{"type": "text", "text": prompt}]
        if reference:
            image = {"assetId": str(asset_id)} if asset_id else {"url": image_url}
            parts.append({"type": "reference_image", "image": image})
        return {"model": model, "parts": parts, **common, "aspectRatio": ratio}
    image_item = {"role": image_role, "type": "image_url", "image_url": {"url": reference}}
    if style == "ark_native":
        content = [{"type": "text", "text": prompt}]
        if reference:
            content.append(image_item)
        return {"model": model, "content": content, **common, "ratio": ratio}
    if style == "gateway_shell":
        if not reference:
            raise ValueError("gateway_shell 协议不支持无素材引用的直出提交")
        return {"model": model, "prompt": prompt,
                "metadata": {"content": [image_item], **common, "ratio": ratio}}
    raise ValueError(f"未适配的视频报文族：{style}")


@dataclass(frozen=True)
class ChannelProfile:
    """有效渠道档案：覆盖值经过白名单校验，地址策略与报文族相互独立。"""
    name: str
    spec: dict

    @classmethod
    def resolve(cls, name: str, overrides: dict | None = None):
        from .channel_profiles import get_protocol
        if not name:
            raise ValueError("channel 模式必须选择渠道档案")
        if get_protocol(name) is None:
            raise ValueError(f"未注册的渠道档案：{name}")
        errors = validate_profile(overrides if overrides is not None else {})
        if errors:
            raise ValueError("；".join(errors))
        return cls(name, effective_protocol(name, overrides))

    def _base(self, base: str) -> str:
        if self.name == "openai-sora2":
            validate_sora_compat_base(base)
        return profile_base(base or self.spec.get("base_url", ""), self.spec)

    def endpoint(self, base: str, key: str, task_id: str = "") -> str:
        root = self._base(base)
        path = self.spec[key].format(task_id=quote(task_id, safe=""))
        operation = self.spec.get("definition", {}).get("video", {}).get("submit" if key == "video_submit_endpoint" else "poll", {})
        return join_endpoint(root, path, mode=operation.get("path_mode", "append"))

    def payload(self, model: str, prompt: str, params: dict, **image) -> dict:
        # 模型默认值只补空值；绝不按档案默认分辨率覆盖测试用例。
        if "definition" in self.spec:
            from .protocol_mapping import RenderedBody, context_for, render
            video = self.spec["definition"]["video"]
            asset_id = image.get("asset_id", "")
            image_url = image.get("image_url", "")
            reference = video.get("reference_template", "asset://{asset_id}").replace("{asset_id}", str(asset_id)) if asset_id else image_url
            if reference and not video.get("supports_image", False):
                raise ValueError("协议定义未声明图片/素材引用能力")
            if not reference and video.get("requires_reference"):
                raise ValueError("协议定义要求素材引用")
            context = context_for(model or self.spec.get("video_model", ""), prompt, params,
                                  **image, reference=reference)
            return RenderedBody(render(video["submit"].get("body", {}), context), context)
        return build_payload(self.spec["video_style"], model or self.spec.get("video_model", ""), prompt, params, **image)

    def headers(self, api_key: str | None, extra: dict | None = None, *, submit=False) -> dict:
        headers = {"Content-Type": "application/json"}
        if api_key:
            headers["Authorization"] = f"Bearer {api_key}"
        headers.update(extra or {})
        if submit and self.spec.get("requires_idempotency_key"):
            headers.setdefault("Idempotency-Key", uuid.uuid4().hex)
        return headers

    def parse(self, raw: dict, status_code: int = 200, *, submit=False) -> VideoTask:
        if "definition" in self.spec:
            from .protocol_mapping import mapped_task
            return VideoTask(**mapped_task(self.spec["definition"], raw, status_code, submit=submit))
        return parse_task(self.spec["video_style"], raw, status_code=status_code)

    def request(self, base: str, *, api_key: str = "", headers: dict | None = None,
                payload: dict | None = None, task_id: str | None = None,
                access_key: str = "", secret_key: str = "") -> dict:
        """返回实际发出的 URL/headers/json 或 data；签名覆盖发送的同一份字节。"""
        submit = task_id is None
        if "definition" in self.spec:
            from .protocol_mapping import build_request, MISSING
            definition = self.spec["definition"]
            context = getattr(payload, "context", {}) if submit else {"task_id": task_id}
            wire = build_request(definition["video"]["submit" if submit else "poll"],
                self._base(base), context,
                definition["auth"], {"api_key": api_key, "access_key": access_key, "secret_key": secret_key}, headers,
                body_override=payload if submit and "body" in definition["video"]["submit"] else MISSING)
            if submit and self.spec.get("requires_idempotency_key"):
                wire["headers"].setdefault("Idempotency-Key", uuid.uuid4().hex)
            return wire
        if self.spec.get("video_client_style") != "lumi":
            key = "video_submit_endpoint" if submit else "video_status_endpoint"
            result = {"url": self.endpoint(base, key, task_id or ""),
                      "headers": self.headers(api_key, headers, submit=submit)}
            if submit:
                result["json"] = payload
            return result
        import json
        import os
        from urllib.parse import urlencode, urlsplit
        from .asset_smoke.volc_signer import sign_request
        access_key = access_key or os.getenv("ARK_ACCESS_KEY", "")
        secret_key = secret_key or os.getenv("ARK_SECRET_KEY", "")
        if not access_key or not secret_key:
            raise ValueError("Lumi 通道需要火山 Access Key / Secret Key")
        base = self.spec.get("lumi_base_url") or base
        url = join_endpoint(profile_base(base, self.spec), "/")
        query = {"Action": "CreateLumiVideoTask" if submit else "QueryLumiVideoTask", "Version": "2025-06-01"}
        if not submit:
            query["id"] = task_id
        body = json.dumps({**(payload or {}), "generate_audio": False}, ensure_ascii=False) if submit else ""
        parsed = urlsplit(url)
        signed = sign_request(method="POST" if submit else "GET", host=parsed.netloc,
            path=parsed.path or "/", query_params=query, body=body, access_key=access_key,
            secret_key=secret_key, region="cn-north-1", service="cv")
        return {"url": url + "?" + urlencode(query), "headers": signed,
                **({"data": body.encode("utf-8")} if submit else {})}
