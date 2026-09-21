"""Base64 请求参数验证：随 full 全量评估执行，最多一次提交，不检查生成结果。"""
from __future__ import annotations

import copy
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional

import requests

from .client import ApiError, BaseClient, make_client, _IMAGE_ERROR_CODES
from .config import Config, Target
from .image_inputs import (PreparedImage, ImageInputError, demo_image,
                           load_local_image, load_url_image)


OUTCOMES = {
    "planned": "待执行", "not_tested": "未测试", "input_invalid": "素材无效或无法读取",
    "tool_unsupported": "工具未适配", "api_unsupported": "接口明确拒绝图片或 Base64 参数",
    "moderation_rejected": "本次素材审核拒绝", "auth_error": "鉴权失败",
    "rate_limited": "请求被限流", "network_error": "网络故障", "timeout": "超时",
    "api_error": "接口响应无法确认参数接收", "tool_error": "工具处理失败",
    "request_accepted": "请求参数已接收",
}
REASONS = {
    "not_enabled": "本轮未执行 Base64 请求参数校验", "missing_asset": "未配置所需素材",
    "not_full": "Base64 请求参数校验仅在 full 全量评估时执行",
    "baseline_run": "固化基线不执行 Base64 请求参数校验",
    "tool_unsupported": "本工具尚未适配该协议的图片输入，不代表渠道不支持",
    "asset_unavailable": "素材校验或读取失败（来源详情不落盘）",
    "request_accepted": "提交响应返回有效任务 ID；不证明图片被使用或生成成功",
}
VERIFICATION_MODE = "request_acceptance"
EVIDENCE_SCOPE = "仅验证 Base64 请求参数是否被接口接收；不轮询、不下载或分析视频，不证明图片被使用或生成成功。"
IMAGE_TESTS = {"image_base64": ("Base64 请求参数校验", "base64")}


@dataclass
class ImageCase:
    record: Dict[str, Any]
    image: Optional[PreparedImage] = field(default=None, repr=False)
    image_url: str = field(default="", repr=False)


def plan_capabilities(cfg: Config, target: Target, demo: bool = False) -> List[ImageCase]:
    """纯本地规划：不读图片、不访问网络；预算来自此清单。"""
    control = cfg.capabilities.control_image
    client = make_client(target) if not demo else None
    cases = []
    try:
        for test_id, (name, transport) in IMAGE_TESTS.items():
            outcome, reason = "planned", ""
            if not demo and not client.image_input_support(transport):
                outcome, reason = "tool_unsupported", "tool_unsupported"
            elif not demo and not (control.path or control.url):
                outcome, reason = "not_tested", "missing_asset"
            rec = dict(test_id=test_id, name=name, asset_id="control", transport=transport,
                       verification_mode=VERIFICATION_MODE,
                       outcome=outcome, reason_code=reason, stage="prepare", attempted=False,
                       submitted=False, submission_uncertain=False, evidence_scope=EVIDENCE_SCOPE,
                       request={"resolution": target.resolution or "1080p",
                                "duration_s": cfg.capabilities.duration_s, "fps": 24})
            cases.append(ImageCase(rec))
    finally:
        if client is not None:
            client.session.close()
    return cases


def _validate_cases(cases: List[ImageCase]) -> None:
    seen = set()
    for case in cases:
        rec = case.record
        test_id = rec.get("test_id")
        if (not isinstance(test_id, str) or test_id not in IMAGE_TESTS or test_id in seen
                or rec.get("asset_id") != "control"
                or rec.get("transport") != "base64"
                or rec.get("verification_mode") != VERIFICATION_MODE):
            raise ValueError("参数校验仅接受一项 Base64 请求，请重新生成任务清单")
        seen.add(test_id)


def prepare_capabilities(cfg: Config, cases: List[ImageCase], demo: bool = False):
    """确认后读取单一素材：本地优先，否则下载 URL 并编码，不发送 URL 对照。"""
    _validate_cases(cases)
    for case in cases:
        if case.record["outcome"] != "planned":
            continue
        try:
            if demo:
                image = demo_image()
            else:
                source = cfg.capabilities.control_image
                base = Path(cfg.config_path).resolve().parent
                image = (load_local_image(source.path, base) if source.path
                         else load_url_image(source.url))
            case.image = image
            case.image_url = image.data_url()
            case.record["asset"] = image.safe_metadata()
        except ImageInputError:
            case.record.update(outcome="input_invalid", reason_code="asset_unavailable")


def summarize_capabilities(records=None, *, enabled=False, simulated=False, reason_code="not_enabled"):
    records = [r for r in records or [] if isinstance(r, dict)
               and isinstance(r.get("test_id"), str) and r["test_id"] in IMAGE_TESTS]
    rec = next((r for r in records if r["test_id"] == "image_base64"), {})
    summary = {"image_base64": {
        "outcome": rec.get("outcome", "not_tested"),
        "reason_code": rec.get("reason_code", reason_code),
    }}
    return {"enabled": enabled, "simulated": simulated, "tests": records, "summary": summary,
            "reason_code": rec.get("reason_code", reason_code),
            "evidence_scope": EVIDENCE_SCOPE,
            "submission_attempts": sum(bool(r.get("attempted")) for r in records)}


def run_capabilities(client: BaseClient, cases: List[ImageCase], *, simulated=False, log=None):
    _validate_cases(cases)
    records = []
    for case in cases:
        rec = copy.deepcopy(case.record)
        if rec["outcome"] != "planned":
            records.append(rec)
            if log:
                log(f"参数校验 {rec['name']}: {OUTCOMES[rec['outcome']]}")
            continue
        stage = "prepare"
        try:
            if case.image is None or case.image_url != case.image.data_url():
                raise ApiError("未准备有效 Base64 参数", category="input_invalid", stage="prepare")
            if not client.image_input_support("base64"):
                raise ApiError("工具未适配", category="tool_unsupported", stage="prepare")
            prompt = "以输入图片为首帧，保持主体和构图。"
            stage = "submit"
            rec.update(attempted=True, stage=stage)
            client.submit_image(prompt, rec["request"], case.image_url)
            rec.update(submitted=True, outcome="request_accepted", reason_code="request_accepted")
        except ApiError as exc:
            outcome = exc.category if exc.category in OUTCOMES else "api_error"
            rec.update(outcome=outcome, stage=exc.stage or stage,
                       error_code=exc.code if exc.code in _IMAGE_ERROR_CODES else "unrecognized")
            if (stage == "submit" and outcome == "api_error"
                    and exc.status is not None and 200 <= exc.status < 300):
                rec["submission_uncertain"] = True  # 成功响应含义不明，不能安全重提。
        except requests.Timeout:
            rec.update(outcome="timeout", stage=stage,
                       submission_uncertain=stage == "submit")
        except requests.RequestException:
            rec.update(outcome="network_error", stage=stage,
                       submission_uncertain=stage == "submit")
        except Exception:
            # 未知异常可能包含图片载荷、签名 URL 或路径，不能记录 str(exc)。
            rec.update(outcome="tool_error", stage=stage,
                       submission_uncertain=stage == "submit")
        records.append(rec)
        if log:
            log(f"参数校验 {rec['name']}: {OUTCOMES.get(rec['outcome'], '未知')}（{rec['stage']}）")
    return summarize_capabilities(records, enabled=True, simulated=simulated)
