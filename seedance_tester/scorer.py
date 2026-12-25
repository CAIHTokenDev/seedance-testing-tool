"""五维加权评分、混池方差检测、判定。

维度与权重：
  能力指纹 capability   40%   满血专属 prompt 是否足额产出（分辨率/时长/帧率达到指纹下限）
  参数兑现 params       25%   请求 1080p/10s/24fps，ffprobe 实测是否兑现
  质量基线 quality      20%   清晰度(Laplacian)+码率 vs 满血基线
  稳定性 stability      10%   成功率、生成时延 P50/P90
  一致性 consistency     5%   同一请求重复多轮的分数方差（混池检测）

判定：>=90 满血 | 70-89 疑似参水 | <70 明显参水
"""
from __future__ import annotations

import statistics
from dataclasses import dataclass, asdict
from typing import Any, Dict, List, Optional

WEIGHTS = {
    "capability": 40.0,
    "params": 25.0,
    "quality": 20.0,
    "stability": 10.0,
    "consistency": 5.0,
}

VERDICT_FULL = "满血"
VERDICT_SUSPECT = "疑似参水"
VERDICT_WATERED = "明显参水"


# ---------- 参数兑现 ----------

def _ratio(actual: Optional[float], target: float) -> float:
    """actual/target 的兑现比例，封顶 1.0。任一缺失返回 0。"""
    if actual is None or target <= 0:
        return 0.0
    return min(1.0, float(actual) / float(target))


def score_params(meta: Dict[str, Any], req: Dict[str, Any]) -> Dict[str, Any]:
    """对照请求参数与实测元数据。req 含 width/height/duration_s/fps。"""
    checks = {}
    w = _ratio(meta.get("width"), req.get("width", 0))
    h = _ratio(meta.get("height"), req.get("height", 0))
    d = _ratio(meta.get("duration_s"), req.get("duration_s", 0))
    f = _ratio(meta.get("fps"), req.get("fps", 0))
    checks["width"] = {"req": req.get("width"), "actual": meta.get("width"), "ratio": round(w, 3)}
    checks["height"] = {"req": req.get("height"), "actual": meta.get("height"), "ratio": round(h, 3)}
    checks["duration_s"] = {"req": req.get("duration_s"), "actual": meta.get("duration_s"), "ratio": round(d, 3)}
    checks["fps"] = {"req": req.get("fps"), "actual": meta.get("fps"), "ratio": round(f, 3)}
    # 分辨率取宽高的几何平均，时长/帧率单列
    res_score = (w * h) ** 0.5
    total = 0.5 * res_score + 0.3 * d + 0.2 * f
    return {"score": round(100 * total, 1), "checks": checks}


# ---------- 能力指纹 ----------

def score_capability(meta: Dict[str, Any], case: Dict[str, Any]) -> Dict[str, Any]:
    """对照指纹用例的参数下限。case 含 min_width/min_height/min_duration_s/min_fps。"""
    parts = []
    detail = {}
    mapping = [
        ("min_width", meta.get("width")),
        ("min_height", meta.get("height")),
        ("min_duration_s", meta.get("duration_s")),
        ("min_fps", meta.get("fps")),
    ]
    for key, actual in mapping:
        need = case.get(key)
        if need:
            r = _ratio(actual, need)
            parts.append(r)
            detail[key] = {"min": need, "actual": actual, "ratio": round(r, 3)}
    score = 100 * (sum(parts) / len(parts)) if parts else 0.0
    return {"score": round(score, 1), "detail": detail}


# ---------- 质量基线 ----------

def score_quality(meta: Dict[str, Any], quality: Dict[str, Any],
                  bitrate_ref: Optional[float], sharp_ref: Optional[float]) -> Dict[str, Any]:
    """清晰度 + 码率 vs 满血基线。无基线时用内置满血参考值。"""
    # 内置满血参考，可被 config/baseline 覆盖。码率 8000 kbps 是 1080p 高质量源
    # 经验值；清晰度 120 是 2026-12-25 按实测重校准——旧值 500 对 AI 生成视频
    # 不可达（官方直连满血锚点实测 Laplacian 方差仅 28~141，8 帧采样 + 生成
    # 内容天然低高频），导致清晰度半区近乎全零、官方渠道质量分也只拿 50~60
    # （两单官方锚点 50.1/59.5，数据宝 49.4，完全失去区分度）。
    BITRATE_REF = bitrate_ref or 8000.0     # kbps
    SHARP_REF = sharp_ref or 120.0          # Laplacian 方差
    br = meta.get("bitrate_kbps")
    sh = quality.get("sharpness")
    br_ratio = _ratio(br, BITRATE_REF)
    sh_ratio = _ratio(sh, SHARP_REF)
    score = 100 * (0.5 * br_ratio + 0.5 * sh_ratio)
    return {
        "score": round(score, 1),
        "bitrate_kbps": br, "bitrate_ref": BITRATE_REF, "bitrate_ratio": round(br_ratio, 3),
        "sharpness": sh, "sharpness_ref": SHARP_REF, "sharpness_ratio": round(sh_ratio, 3),
    }


# ---------- 稳定性 ----------

def score_stability(results: List[Dict[str, Any]],
                    latency_ref_s: Optional[float] = None) -> Dict[str, Any]:
    """成功率 + 时延。results 每项含 ok:bool, latency_s:float|None。

    latency_ref_s：时延打分的满格参考（P50 秒数）。不传用内置 300s；
    传官方固化值（如 182.9）则按官方直连口径打分——P50 与官方持平得满分，
    是官方 2 倍则 0 分。留档在返回值 latency_ref 里。
    """
    n = len(results)
    ref = float(latency_ref_s) if latency_ref_s else 300.0
    if n == 0:
        return {"score": 0.0, "success_rate": 0.0, "p50": None, "p90": None,
                "latency_ref": ref}
    oks = [r for r in results if r.get("ok")]
    succ = len(oks) / n
    lats = sorted(r["latency_s"] for r in oks if r.get("latency_s") is not None)
    p50 = statistics.median(lats) if lats else None
    p90 = None
    if lats:
        idx = min(len(lats) - 1, int(round(0.9 * (len(lats) - 1))))
        p90 = lats[idx]
    # 成功率占 70%，时延占 30%（时延越短越高；P50 = 参考值 → 0 分起步，0 秒 → 满分）
    lat_score = 1.0
    if p50 is not None:
        lat_score = max(0.0, 1.0 - (p50 / ref))
    score = 100 * (0.7 * succ + 0.3 * lat_score)
    return {"score": round(score, 1), "success_rate": round(succ, 3),
            "p50": round(p50, 1) if p50 is not None else None,
            "p90": round(p90, 1) if p90 is not None else None,
            "latency_ref": ref, "n": n, "ok": len(oks)}


# ---------- 一致性（混池） ----------

def score_consistency(groups: List[List[float]]) -> Dict[str, Any]:
    """同一用例重复多轮的分数方差（混池检测）。

    groups: 每个用例各轮的分数列表。混池 = 某个用例的多轮分数忽高忽低，
    取各用例 std 的最大值判定（任何一个用例方差大即疑似混池）。
    单轮用例（无重复样本，如固化轮）不参与方差。
    """
    stds = [statistics.pstdev(g) for g in groups if len(g) >= 2]
    if not stds:
        return {"score": 100.0, "variance": 0.0, "std": 0.0, "mixed_pool": False,
                "note": "无重复样本（单轮），一致性不参与判定"}
    worst = max(stds)
    mixed = worst >= 15.0  # 某用例多轮 std≥15 认为明显混池
    score = max(0.0, 100.0 - worst * 4.0)
    return {"score": round(score, 1), "variance": round(worst * worst, 2),
            "std": round(worst, 2), "mixed_pool": mixed}


# ---------- 汇总 ----------

@dataclass
class DimensionScores:
    capability: float = 0.0
    params: float = 0.0
    quality: float = 0.0
    stability: float = 0.0
    consistency: float = 0.0


def verdict_for(total: float) -> str:
    if total >= 90:
        return VERDICT_FULL
    if total >= 70:
        return VERDICT_SUSPECT
    return VERDICT_WATERED


def aggregate(dim: DimensionScores) -> Dict[str, Any]:
    total = (
        WEIGHTS["capability"] * dim.capability
        + WEIGHTS["params"] * dim.params
        + WEIGHTS["quality"] * dim.quality
        + WEIGHTS["stability"] * dim.stability
        + WEIGHTS["consistency"] * dim.consistency
    ) / 100.0
    total = round(total, 1)
    return {
        "total": total,
        "verdict": verdict_for(total),
        "dimensions": asdict(dim),
        "weights": WEIGHTS,
    }
