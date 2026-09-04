"""token 计费核对（必测项）：网关上报用量 vs 按实测视频推算的参考值。

Seedance 按像素×帧数计费，参考公式（经真实渠道校准：
vshiai/doubao-seedance-2-0 的 720p/24fps/5.04s/121帧 → 网关上报 108,899，
公式 ⌈1280×720/1024⌉×121 = 900×121 = 108,900，偏差 <0.01%）：
    每帧 token = ⌈宽 × 高 / 1024⌉
    总 token  ≈ 每帧 token × 帧率 × 时长（秒）

虚增判定（比值 = 上报 / 推算）：
    ≥ RATIO_WARN(1.10)  疑似虚增
    ≥ RATIO_FLAG(1.30)  明显虚增（进异常清单，冒烟直接固定证据）
网关未上报用量 → unknown（留档说明，不判失败）。
"""
from __future__ import annotations

import math
from typing import Any, Dict, Optional

RATIO_WARN = 1.10   # 上报超出推算 10% → 疑似虚增
RATIO_FLAG = 1.30   # 上报超出推算 30% → 明显虚增


def expected_tokens(width, height, fps, duration_s) -> Optional[int]:
    """按 Seedance 计费口径推算 token 数；参数不全返回 None。"""
    if not width or not height or not fps or not duration_s:
        return None
    per_frame = math.ceil(float(width) * float(height) / 1024)
    frames = round(float(fps) * float(duration_s))
    return per_frame * frames


def audit(reported: Optional[Dict[str, Any]], width, height, fps,
          duration_s) -> Dict[str, Any]:
    """核对网关上报的 token 用量。reported 为客户端 _extract_usage 的结果。"""
    rep = None
    if isinstance(reported, dict):
        rep = reported.get("completion_tokens") or reported.get("total_tokens")
    exp = expected_tokens(width, height, fps, duration_s)
    if rep is None:
        return {"reported_tokens": None, "expected_tokens": exp, "ratio": None,
                "verdict": "unknown",
                "note": "网关未上报 token 用量，无法核对（留档，不判失败）"}
    if exp is None:
        return {"reported_tokens": int(rep), "expected_tokens": None, "ratio": None,
                "verdict": "unknown", "note": "实测参数不全，无法推算"}
    ratio = float(rep) / float(exp)
    verdict = ("inflated" if ratio >= RATIO_FLAG
               else "suspect" if ratio >= RATIO_WARN else "ok")
    return {"reported_tokens": int(rep), "expected_tokens": int(exp),
            "ratio": round(ratio, 3), "verdict": verdict}
