"""质检的渠道档案入口：复用冒烟/压测的报文族，不更改用例的参数或兑现阈值。"""
from __future__ import annotations

import requests
import json

from .client import ApiError, BaseClient, SubmitResult
from .protocol_generation import ChannelProfile, error_message, task_node


class ProfileClient(BaseClient):
    def __init__(self, target):
        super().__init__(target)
        self.profile = ChannelProfile.resolve(target.api.channel_profile, target.api.protocol_profile)
        self.submit_path = self.profile.spec["video_submit_endpoint"]
        self.last_request = None

    def _build_body(self, prompt, params):
        return self.profile.payload(self.t.model, prompt, params)

    def _build_image_body(self, prompt, params, image_url):
        return self.profile.payload(self.t.model, prompt, params, image_url=image_url)

    def image_input_support(self, transport):
        return transport in ("url", "base64") and self.profile.spec.get("video_client_style") != "lumi"

    def submit_url(self):
        return self.profile.endpoint(self.t.base_url, "video_submit_endpoint")

    def _submit(self, body):
        wire = self.profile.request(self.t.base_url, api_key=self.t.api_key, payload=body,
            access_key=self.t.api.ark_access_key, secret_key=self.t.api.ark_secret_key)
        actual_body = json.loads(wire["data"]) if "data" in wire else body
        self.last_request = {"url": wire["url"], "body": actual_body}
        try:
            response = self.session.post(timeout=self.t.api.timeout_s, **wire)
        except requests.RequestException as exc:
            raise ApiError("提交结果未知，未自动重发；请核查渠道任务记录", stage="submit", category="submit_unknown") from exc
        try:
            raw = response.json()
        except ValueError as exc:
            raise ApiError("提交返回非 JSON，结果未知，未自动重发", response.status_code,
                           stage="submit", category="submit_unknown") from exc
        result = self.profile.parse(raw, response.status_code)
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
        response = self.session.get(timeout=self.t.api.timeout_s, **wire)
        if response.status_code != 200:
            raise ApiError(f"查询 HTTP {response.status_code}", response.status_code, stage="poll")
        raw = response.json()
        result = self.profile.parse(raw, response.status_code)
        return {**task_node(raw), "status": {"SUCCESS": "succeeded", "FAILED": "failed"}.get(result.state, "running"),
                "video_url": result.video_url, "usage": result.usage,
                "error": result.error, "raw": raw, "id": task_id}
