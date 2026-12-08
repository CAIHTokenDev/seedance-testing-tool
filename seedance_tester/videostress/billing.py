"""视频生成 Token 计费审计与防虚增核验引擎 (Video Token Billing Audit Engine)

依据 Seedance 2.0 / 2.5 官方标准帧算力模型与中转网关实测核验规范：
1. 单帧 Token 数量：per_frame_tokens = ceil(width * height / 1024)
2. 视频总帧数：total_frames = round(fps * duration_s)
3. 理论期望 Token：expected_tokens = per_frame_tokens * total_frames
4. 虚增比率判定 (ratio = reported_tokens / expected_tokens)：
   - ratio >= 1.30 -> "inflated" (明显虚增，进入异常报警)
   - ratio >= 1.10 -> "suspect" (疑似虚增，可能存在计费溢价)
   - 0.85 <= ratio < 1.10 -> "ok" (计费合规达标)
   - 无上报用量 -> "unknown" (留档备查)
"""

from __future__ import annotations

from dataclasses import dataclass
import math
import re
from typing import Any


# 常见预设分辨率基准尺寸表 (宽 x 高，基于 16:9 比例)
RESOLUTION_PRESETS_16_9: dict[str, tuple[int, int]] = {
    "360p": (640, 360),
    "480p": (854, 480),
    "720p": (1280, 720),
    "768p": (1366, 768),
    "1080p": (1920, 1080),
    "2k": (2560, 1440),
    "4k": (3840, 2160),
}


def parse_resolution(res_str: str | None, ratio: str = "16:9") -> tuple[int, int]:
    """解析分辨率参数字符串为 (width, height)
    支持格式（预设键全小写，输入统一 lower 后匹配）：
    - "1280x720", "1920*1080"
    - "720p", "1080p", "480p", "2k", "768p"
    - 结合 ratio 适配横竖屏 (如 9:16)
    """
    if not res_str:
        return (1280, 720)

    clean = res_str.lower().strip()

    # 1. 尝试匹配明确的数字乘法 (e.g. 1280x720, 1920*1080)
    match = re.match(r"^(\d{3,5})\s*[\*xX_]\s*(\d{3,5})$", clean)
    if match:
        w, h = int(match.group(1)), int(match.group(2))
        return (w, h)

    # 2. 预设名称匹配
    base_size = None
    for name, size in RESOLUTION_PRESETS_16_9.items():
        if name in clean:
            base_size = size
            break

    if not base_size:
        # 默认回退 720p
        base_size = (1280, 720)

    w, h = base_size
    # 3. 画面比例转换 (例如 9:16 竖屏反转)
    if ratio in ("9:16", "3:4"):
        if w > h:
            w, h = h, w
    elif ratio == "1:1":
        min_dim = min(w, h)
        w, h = min_dim, min_dim

    return (w, h)


def calculate_expected_tokens(width: int, height: int, fps: float, duration_s: float) -> int:
    """按官方 Seedance 计费口径推算视频生成的理论 Token 总量"""
    per_frame_tokens = math.ceil((width * height) / 1024.0)
    total_frames = round(fps * duration_s)
    expected_tokens = int(per_frame_tokens * total_frames)
    return max(1, expected_tokens)


@dataclass
class BillingAuditResult:
    """单笔请求 Token 计费审计结果"""
    reported_tokens: int | None = None
    expected_tokens: int | None = None
    billing_ratio: float | None = None
    verdict: str = "unknown"             # "ok" | "suspect" | "inflated" | "unknown"
    detail: str = ""


def audit_billing(
    reported_usage: dict[str, Any] | None,
    resolution_str: str | None,
    fps: float = 24.0,
    duration_s: float = 5.0,
    ratio: str = "16:9",
) -> BillingAuditResult:
    """执行 Token 计费审计核算
    - reported_usage: 后端返回的 usage 数据字典
    - resolution_str: extra 中配置的分辨率（如 "1080p"、"1280x720"）
    - fps: 视频帧率 (默认 24fps)
    - duration_s: 视频时长 (秒)
    - ratio: 画幅宽高比
    """
    width, height = parse_resolution(resolution_str, ratio)
    expected = calculate_expected_tokens(width, height, fps, duration_s)

    reported: int | None = None
    if reported_usage and isinstance(reported_usage, dict):
        for k in ("completion_tokens", "total_tokens"):
            val = reported_usage.get(k)
            if val is not None and isinstance(val, (int, float)) and val > 0:
                reported = int(val)
                break

    if reported is None or reported <= 0:
        return BillingAuditResult(
            reported_tokens=None,
            expected_tokens=expected,
            billing_ratio=None,
            verdict="unknown",
            detail="网关未返回有效 Token 用量",
        )

    ratio_val = round(reported / float(expected), 3)

    if ratio_val >= 1.30:
        verdict = "inflated"
        detail = f"明显虚增：上报 {reported:,} > 理论 {expected:,} (虚增率 {(ratio_val - 1.0) * 100:.1f}%)"
    elif ratio_val >= 1.10:
        verdict = "suspect"
        detail = f"疑似虚增：上报 {reported:,} > 理论 {expected:,} (溢价 {(ratio_val - 1.0) * 100:.1f}%)"
    elif ratio_val < 0.70:
        verdict = "ok"
        detail = f"计费低于理论值：上报 {reported:,} < 理论 {expected:,} (比率 {ratio_val:.2f})"
    else:
        verdict = "ok"
        detail = f"计费合规：上报 {reported:,} ≈ 理论 {expected:,} (比率 {ratio_val:.2f})"

    return BillingAuditResult(
        reported_tokens=reported,
        expected_tokens=expected,
        billing_ratio=ratio_val,
        verdict=verdict,
        detail=detail,
    )
