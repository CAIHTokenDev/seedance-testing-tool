"""质检的渠道档案入口：复用冒烟/压测的报文族，不更改用例的参数或兑现阈值。"""
from __future__ import annotations

import requests
import json

from urllib.parse import urljoin

from .client import ApiError, BaseClient, SubmitResult
from .protocol_generation import ChannelProfile, error_message, task_node


def _join_relative(base: str, url: str | None) -> str | None:
    """模板生成的相对视频地址（/开头）按 Base URL 补全；绝对地址原样返回。"""
    if url and url.startswith("/") and base:
        return urljoin(base.rstrip("/") + "/", url.lstrip("/"))
    return url


class ProfileClient(BaseClient):
    def __init__(self, target):
        super().__init__(target)
        self.profile = ChannelProfile.resolve(target.api.channel_profile, target.api.protocol_profile)
        self.submit_path = self.profile.spec["video_submit_endpoint"]
        self.last_request = None
        auth = self.profile.spec.get("definition", {}).get("auth", {})
        if auth and auth.get("plugin") != "bearer":
            self.session.headers.pop("Authorization", None)
            if auth["plugin"] == "header":
                from .protocol_plugins import apply_auth
                self.session.headers.update(apply_auth(auth, {"api_key": target.api_key}, "GET", target.base_url, b"", {}))

    def _build_body(self, prompt, params):
        return self.profile.payload(self.t.model, prompt, params)

    def _build_image_body(self, prompt, params, image_url):
        return self.profile.payload(self.t.model, prompt, params, image_url=image_url)

    def image_input_support(self, transport):
        if "definition" in self.profile.spec:
            return transport in ("url", "base64") and self.profile.spec["definition"]["video"].get("supports_image", False)
        return transport in ("url", "base64") and self.profile.spec.get("video_client_style") != "lumi"

    def submit_url(self):
        return self.profile.endpoint(self.t.base_url, "video_submit_endpoint")

    def _submit(self, body):
        wire = self.profile.request(self.t.base_url, api_key=self.t.api_key, payload=body,
            access_key=self.t.api.ark_access_key, secret_key=self.t.api.ark_secret_key)
        actual_body = json.loads(wire["data"]) if "data" in wire else wire.get("json")
        self.last_request = {"method": wire.get("method", "POST"), "url": wire["url"], "body": actual_body}
        try:
            method = wire.pop("method", "POST")
            response = getattr(self.session, method.lower())(timeout=self.t.api.timeout_s, **wire)
        except requests.RequestException as exc:
            raise ApiError("提交结果未知，未自动重发；请核查渠道任务记录", stage="submit", category="submit_unknown") from exc
        try:
            raw = response.json()
        except ValueError as exc:
            raise ApiError("提交返回非 JSON，结果未知，未自动重发", response.status_code,
                           stage="submit", category="submit_unknown") from exc
        result = self.profile.parse(raw, response.status_code, submit=True)
        if result.state == "FAILED" or not result.task_id:
            raise ApiError(result.error or error_message(raw) or "提交未返回任务号", response.status_code,
                           stage="submit", category="api_error")
        return SubmitResult(result.task_id, raw)

    def submit(self, prompt, params):
        return self._submit(self._build_body(prompt, params))

    def submit_image(self, prompt, params, image_url):
        if not self.image_input_support("url"):
            raise ApiError("本档案未适配图片输入", category="tool_unsupported", stage="prepare")
        return self._submit(self._build_image_body(prompt, params, image_url))

    def poll(self, task_id):
        wire = self.profile.request(self.t.base_url, api_key=self.t.api_key, task_id=task_id,
            access_key=self.t.api.ark_access_key, secret_key=self.t.api.ark_secret_key)
        method = wire.pop("method", "GET")
        response = getattr(self.session, method.lower())(timeout=self.t.api.timeout_s, **wire)
        if response.status_code != 200 and "definition" not in self.profile.spec:
            raise ApiError(f"查询 HTTP {response.status_code}", response.status_code, stage="poll")
        try:
            raw = response.json()
        except ValueError as exc:
            raise ApiError("查询返回非 JSON", response.status_code, stage="poll") from exc
        result = self.profile.parse(raw, response.status_code)
        video_url = _join_relative(self.t.base_url, result.video_url)
        return {**task_node(raw), "status": {"SUCCESS": "succeeded", "FAILED": "failed"}.get(result.state, "running"),
                "video_url": video_url, "usage": result.usage,
                "error": result.error, "raw": raw, "id": task_id}
