"""自包含深色 HTML 报告：总分+判定、五维雷达图、异常降级清单、token 计费核对、逐项明细+抽帧、处置建议。

全部内联（CSS/JS/SVG），无外部依赖，可直接转发。报告不含 API key。
"""
from __future__ import annotations

import base64
import html
import logging
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional

from .config import RESOLUTIONS


def collect_resolutions(requests: Iterable[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """汇总请求分辨率；旧结果仅有请求宽高时按已知档位匹配，不使用实测尺寸。"""
    resolutions = []
    for req in requests:
        res = str(req.get("resolution") or "").lower()
        rw, rh = RESOLUTIONS.get(res, (None, None))
        width, height = req.get("width") or rw, req.get("height") or rh
        if not res:
            res = next((name for name, size in RESOLUTIONS.items()
                        if size == (width, height)), "")
        if not res and not (width and height):
            continue
        item = {"resolution": res, "width": width, "height": height}
        if item not in resolutions:
            resolutions.append(item)
    return resolutions


def _resolution_text(resolutions: List[Dict[str, Any]]) -> str:
    labels = []
    for res in resolutions:
        label = res["resolution"] or "未知档位"
        if res["width"] and res["height"]:
            label += f"（{res['width']}×{res['height']}）"
        labels.append(label)
    if not labels:
        return "未知（未记录请求分辨率）"
    return ("混合：" if len(labels) > 1 else "") + " / ".join(labels)


def _esc(s: Any) -> str:
    return html.escape("" if s is None else str(s))


def _img_b64(path: str, max_w: int = 360, quality: int = 78) -> Optional[str]:
    """读取抽帧图，缩放为缩略图后内联（原图留在磁盘作物证，报告只嵌缩略图控制体积）。"""
    try:
        import io
        from PIL import Image
        with Image.open(path) as source:
            img = source.convert("RGB") if source.mode not in ("RGB", "L") else source
            if img.width > max_w:
                h = round(img.height * max_w / img.width)
                img = img.resize((max_w, h), Image.LANCZOS)
            buf = io.BytesIO()
            img.save(buf, format="JPEG", quality=quality)
        return "data:image/jpeg;base64," + base64.b64encode(buf.getvalue()).decode("ascii")
    except Exception as e:
        logging.getLogger(__name__).warning("抽帧无法读取: %s (%s)", path, type(e).__name__)
        return None


def _radar_svg(dims: Dict[str, float], weights: Dict[str, float], size: int = 320) -> str:
    """纯 SVG 五维雷达图。"""
    import math
    labels = [
        ("capability", "能力指纹"),
        ("params", "参数兑现"),
        ("quality", "质量基线"),
        ("stability", "稳定性"),
        ("consistency", "一致性"),
    ]
    cx = cy = size / 2
    R = size * 0.36
    n = len(labels)

    def pt(i: int, val: float):
        ang = -math.pi / 2 + 2 * math.pi * i / n
        r = R * max(0.0, min(1.0, val / 100.0))
        return cx + r * math.cos(ang), cy + r * math.sin(ang)

    def axis(i: int):
        ang = -math.pi / 2 + 2 * math.pi * i / n
        return cx + R * math.cos(ang), cy + R * math.sin(ang)

    parts = [f'<svg viewBox="0 0 {size} {size}" width="{size}" height="{size}" '
             f'xmlns="http://www.w3.org/2000/svg" role="img" aria-label="五维雷达图">']
    # 网格环
    for frac in (0.25, 0.5, 0.75, 1.0):
        pts = " ".join(f"{axis(i)[0]*frac + cx*(1-frac):.1f},{axis(i)[1]*frac + cy*(1-frac):.1f}" for i in range(n))
        parts.append(f'<polygon points="{pts}" fill="none" stroke="#2a3550" stroke-width="1"/>')
    # 轴线 + 标签
    for i, (key, label) in enumerate(labels):
        x, y = axis(i)
        parts.append(f'<line x1="{cx}" y1="{cy}" x2="{x:.1f}" y2="{y:.1f}" stroke="#2a3550" stroke-width="1"/>')
        lx, ly = cx + (R + 22) * math.cos(-math.pi / 2 + 2 * math.pi * i / n), \
                 cy + (R + 22) * math.sin(-math.pi / 2 + 2 * math.pi * i / n)
        val = dims.get(key, 0)
        w = weights.get(key, 0)
        parts.append(f'<text x="{lx:.1f}" y="{ly:.1f}" fill="#c7d2fe" font-size="12" '
                     f'text-anchor="middle" dominant-baseline="middle">{_esc(label)}'
                     f'<tspan x="{lx:.1f}" dy="13" fill="#8ea0c9" font-size="11">{val:.0f}分·{w:.0f}%</tspan></text>')
    # 数据多边形
    pts = " ".join(f"{pt(i, dims.get(key,0))[0]:.1f},{pt(i, dims.get(key,0))[1]:.1f}" for i, (key, _) in enumerate(labels))
    parts.append(f'<polygon points="{pts}" fill="rgba(99,140,255,0.25)" stroke="#6ea8fe" stroke-width="2"/>')
    for i, (key, _) in enumerate(labels):
        x, y = pt(i, dims.get(key, 0))
        parts.append(f'<circle cx="{x:.1f}" cy="{y:.1f}" r="3" fill="#6ea8fe"/>')
    parts.append("</svg>")
    return "".join(parts)


def _verdict_color(verdict: str) -> str:
    if "满血" in verdict and "疑似" not in verdict and "明显" not in verdict:
        return "#2fbf71"
    if "疑似" in verdict:
        return "#f5a623"
    return "#e5534b"


def _bar(score: float) -> str:
    color = "#2fbf71" if score >= 90 else ("#f5a623" if score >= 70 else "#e5534b")
    return (f'<div class="bar"><div class="bar-fill" style="width:{max(0,min(100,score)):.0f}%;'
            f'background:{color}"></div><span class="bar-num">{score:.1f}</span></div>')


def _capability_sections(result: Dict[str, Any]) -> str:
    from .capabilities import OUTCOMES, REASONS, EVIDENCE_SCOPE, IMAGE_TESTS, VERIFICATION_MODE

    def verdict(rec):
        if rec and rec.get("verification_mode") != VERIFICATION_MODE:
            old_label = {"success": "已接收并有效出片", "artifact_error": "视频下载或解码失败"}.get(
                rec.get("outcome"), OUTCOMES.get(rec.get("outcome"), "未知"))
            return "历史记录（非本次参数验证）", f"旧流程状态：{old_label}；不能据此判断本次参数是否被接收。"
        reason = rec.get("reason_code", cap.get("reason_code") or (
            "not_enabled" if not cap.get("enabled") else "missing_asset"))
        return (OUTCOMES.get(rec.get("outcome", "not_tested"), "未知"),
                REASONS.get(reason, "失败阶段和安全错误码见下方；不能据失败笼统判断不支持。"))

    cap = result.get("capabilities") or {}
    upscale = result.get("upscale_risk") or {}
    upscale_enabled = bool(upscale.get("enabled")) or (upscale.get("enabled") is not False and bool(upscale.get("items")))
    tests = [r for r in cap.get("tests") or []
             if isinstance(r, dict) and isinstance(r.get("test_id"), str)
             and r["test_id"] in IMAGE_TESTS]
    by_id = {r["test_id"]: r for r in tests}
    upscale_labels = {"suspected": "疑似低分放大", "no_obvious_signs": "未见明显放大迹象（不证明原生）",
                      "insufficient_evidence": "证据不足", "not_tested": "未执行"}
    rows = ""
    if upscale_enabled:
        up_label = upscale_labels.get(upscale.get("status"), "未测试")
        up_note = ("full 自动执行；输出尺寸足额不证明原生；统计指标不作为生成来源鉴定。")
        rows += (f"<tr><td>是否低分放大（超分风险）</td><td>{_esc(up_label)}</td>"
                f"<td>{_esc(up_note)}</td></tr>")
    rec = by_id.get("image_base64") or {}
    label, note = verdict(rec)
    rows += f"<tr><td>Base64 请求参数校验</td><td>{_esc(label)}</td><td>{_esc(note)}</td></tr>"
    simulation = "<p><b>本地模拟：使用合成图片，不代表真实渠道支持。</b></p>" if cap.get("simulated") else ""
    title = "专项结论：超分 / Base64" if upscale_enabled else "专项结论：Base64 请求参数校验"
    html = f"""
  <h2>{_esc(title)}</h2>
  <div class="panel">{simulation}<table>
    <thead><tr><th>项目</th><th>结论</th><th>证据边界</th></tr></thead><tbody>{rows}</tbody>
  </table><p>{_esc(EVIDENCE_SCOPE)}真实提交仍可能创建生成任务并计费；不自动重提。参数校验不计入原有五维分数及 token 虚增判定。</p></div>"""
    if tests:
        details = ""
        for rec in tests:
            asset = rec.get("asset") or {}
            digest = str(asset.get("sha256") or "")[:12] or "未读取"
            label, reason = verdict(rec)
            if rec.get("submission_uncertain"):
                reason += " 提交结果不确定，可能已创建任务/计费；未自动重提。"
            error_code = rec.get("error_code") or "-"
            name, transport = IMAGE_TESTS[rec["test_id"]]
            details += (f"<tr><td>{_esc(name)}<br/>{_esc(transport)}</td>"
                        f"<td>{_esc(label)}<br/>"
                        f"{_esc(rec.get('stage'))} / {_esc(error_code)}</td>"
                        f"<td>素材 SHA256: {_esc(digest)}<br/>{_esc(reason)}</td></tr>")
        html += f"""
  <h2>Base64 参数校验记录（含跳过与失败）</h2><div class="panel"><table>
    <thead><tr><th>测试项 / 传输</th><th>状态 / 阶段 / 错误码</th><th>安全证据</th></tr></thead>
    <tbody>{details}</tbody></table></div>"""
    if upscale_enabled and upscale.get("items"):
        evidence = ""
        for item in upscale.get("items", []):
            analysis = item.get("analysis") or {}
            scales = analysis.get("scales") or []
            shown = [s for s in scales if s.get("consistent_evidence")] or scales
            metrics = "；".join(
                f"比例候选 {s.get('scale')}：误差 {s.get('reconstruction_error')}，"
                f"高频 {s.get('high_frequency_ratio')}，谱衰减 {s.get('cutoff_drop')}"
                + (f"，差分周期 {s.get('difference_periodicity')}，"
                   f"梯度周期 {s.get('gradient_periodicity')}，频率 {s.get('period_frequency')}"
                   if "difference_periodicity" in s else "")
                for s in shown[:2])
            reasons = "；".join(analysis.get("reasons") or [])
            calibration = analysis.get("calibration") or {}
            calibration_labels = {"uncalibrated": "未校准", "synthetic_validated": "仅经合成验证"}
            cal_status = calibration.get("status", "未记录（旧结果或诊断异常）")
            cal_label = calibration_labels.get(cal_status, cal_status)
            enabled = calibration.get("automatic_decision_enabled")
            decision = "已启用" if enabled is True else ("未启用" if enabled is False else "未记录")
            scale_status = (analysis.get("scale_estimation") or {}).get("status")
            scale_note = {"ambiguous": "比例不唯一：多个比例解释同一插值周期，不反推原生尺寸。",
                          "unique": "单一分析比例候选，不是已鉴定的原生尺寸。",
                          "unavailable": "没有可用的比例估计。"}.get(scale_status, "")
            counts = (f"{_esc(analysis.get('valid_frames', 0))} 帧 / "
                      f"{_esc(analysis.get('valid_patches', 0))} 图块")
            if "nonduplicate_frames" in analysis:
                counts += (f"<br/>非重复证据：{_esc(analysis.get('nonduplicate_frames'))} 帧 / "
                           f"{_esc(analysis.get('nonduplicate_patches', 0))} 图块"
                           f"<br/>重复帧：{_esc(analysis.get('duplicate_frames', 0))}")
            evidence += (
                f"<tr><td>{_esc(item.get('case'))} 第{_esc(item.get('round'))}轮<br/>"
                f"{_esc(analysis.get('algorithm_version'))}<br/>"
                f"视频结论：{_esc(upscale_labels.get(analysis.get('status'), '未记录'))}<br/>"
                f"校准：{_esc(cal_label)}；自动判定：{decision}</td>"
                f"<td>{counts}</td>"
                f"<td>{_esc(reasons)}<br/>{_esc(metrics)}<br/>{_esc(scale_note)}<br/>"
                f"{_esc(calibration.get('scope') or '')}</td></tr>")
        html += f"""
  <h2>超分风险证据与验证状态</h2><div class="panel">
    <p>{_esc(upscale.get('limitations'))}</p>
    <table><thead><tr><th>视频 / 算法版本</th><th>有效采样</th><th>理由 / 尺度指标</th></tr></thead>
    <tbody>{evidence or '<tr><td colspan="3">无可分析的视频</td></tr>'}</tbody></table>
    <p>每个视频最多展示两条尺度指标，全部指标保存在 result.json。比例为分析尺度，不是已鉴定的原生分辨率。非重复帧不等于统计独立样本；未检出插值痕迹不证明原生，也不排除神经网络超分。</p>
  </div>"""
    return html


def render_report(result: Dict[str, Any], frames_base: str = "") -> str:
    ch = _esc(result.get("channel"))
    model = _esc(result.get("model"))
    ts = _esc(result.get("timestamp"))
    total = result.get("total", 0)
    verdict = result.get("verdict", "")
    dims = result.get("dimensions", {})
    weights = result.get("weights", {})
    anomalies: List[Dict[str, Any]] = result.get("anomalies", [])
    cases: List[Dict[str, Any]] = result.get("cases", [])
    stability = result.get("stability", {})
    consistency = result.get("consistency", {})
    token_audit = result.get("token_audit") or {}
    runs = result.get("runs", [])
    resolutions = (collect_resolutions(result.get("requested_resolutions") or [])
                   or collect_resolutions(r.get("request") or {} for r in runs)
                   or collect_resolutions(c.get("request") or {} for c in cases))
    resolution = _esc(_resolution_text(resolutions))
    if result.get("error") and not runs:
        resolution += "（未执行）"

    vc = _verdict_color(verdict)
    radar = _radar_svg(dims, weights)

    # token 计费核对（必测项）：得分面板一行 + 有数据时的明细表
    tverd = token_audit.get("verdict")
    if tverd == "ok":
        token_kv = f"平均 {token_audit.get('avg_ratio')} ✅"
    elif tverd == "suspect":
        token_kv = (f"最大 {token_audit.get('max_ratio')} ⚠️ 疑似虚增")
    elif tverd == "inflated":
        token_kv = (f"最大 {token_audit.get('max_ratio')} ⛔ 明显虚增")
    else:
        token_kv = "网关未上报，无法核对"

    token_rows = ""
    for r in result.get("runs", []):
        ratio = r.get("token_ratio")
        if ratio is None:
            continue
        bad = ratio >= 1.10
        token_rows += (
            "<tr" + (" class='bad'" if bad else "") + ">"
            f"<td>{_esc(r.get('case'))}</td>"
            f"<td>第{_esc(r.get('round'))}轮</td>"
            f"<td class='mono'>{(r.get('usage_tokens') or 0):,}</td>"
            f"<td class='mono'>{(r.get('expected_tokens') or 0):,}</td>"
            f"<td class='mono'>{ratio:.2f}</td>"
            "</tr>"
        )
    token_section = ""
    if token_rows:
        vnote = {"ok": "正常（比值 1.00 附近）", "suspect": "⚠️ 疑似虚增（≥1.10）",
                 "inflated": "⛔ 明显虚增（≥1.30）", "unknown": ""}.get(tverd, "")
        token_section = f"""
  <h2>token 计费核对（必测）</h2>
  <div class="panel"><table>
    <thead><tr><th>用例</th><th>轮次</th><th>上报 tokens</th><th>推算 tokens</th><th>比值</th></tr></thead>
    <tbody>{token_rows}</tbody>
  </table>
  <div class="kv" style="margin-top:10px"><span>判定</span><b>{vnote}</b></div>
  <div class="kv"><span>口径</span><b>推算 = ⌈宽×高/1024⌉ × 帧率 × 时长（Seedance 计费口径；比值 &gt;1.10 疑似虚增、&gt;1.30 明显虚增，物证见 videos/ 原件）</b></div>
  </div>"""

    # 质量基线配置说明：码率/清晰度参考值从哪来、改到哪去。
    # cases 里每条 quality_score 已带 bitrate_ref/sharpness_ref（本轮实际生效值）
    qrefs = [c.get("quality_score") or {} for c in cases]
    br_ref = next((q.get("bitrate_ref") for q in qrefs if q.get("bitrate_ref")), None)
    sh_ref = next((q.get("sharpness_ref") for q in qrefs if q.get("sharpness_ref")), None)
    qconf_section = ""
    if br_ref or sh_ref:
        qconf_section = f"""
  <h2>质量基线配置（可调）</h2>
  <div class="panel">
    <div class="kv"><span>码率参考值 bitrate_kbps_ref</span><b class="mono">{br_ref if br_ref is not None else '-'} kbps</b></div>
    <div class="kv"><span>清晰度参考值 sharpness_ref</span><b class="mono">{sh_ref if sh_ref is not None else '-'}（Laplacian 方差，无单位）</b></div>
    <div class="kv"><span>清晰度指标</span><b>抽 8 帧灰度图做拉普拉斯边缘检测的响应方差；边缘越锐值越高，强依赖分辨率与场景类型</b></div>
    <div class="kv"><span>打分方式</span><b>质量分 = 0.5×(实测码率÷参考码率) + 0.5×(实测清晰度÷参考清晰度)，比值封顶 1.0</b></div>
    <div class="kv"><span>⚠️ 不是固定值</span><b>参考值不是工具固定常数，按渠道分辨率口径在 config 该目标 <span class="mono">baseline:</span> 里配置（留空用内置默认 8000/500，按 1080p 定的，720p 渠道需自校）；正规做法是用已知满血源跑 <span class="mono">--save-baseline</span> 固化后抄入</b></div>
  </div>"""

    # 异常清单
    anomaly_rows = ""
    for a in anomalies:
        anomaly_rows += (
            "<tr>"
            f"<td>{_esc(a.get('case'))}</td>"
            f"<td>{_esc(a.get('round'))}</td>"
            f"<td class='mono'>{_esc(a.get('request'))}</td>"
            f"<td class='mono bad'>{_esc(a.get('actual'))}</td>"
            f"<td>{_esc(a.get('issue'))}</td>"
            "</tr>"
        )
    if not anomaly_rows:
        anomaly_rows = "<tr><td colspan='5' class='ok'>未发现参数降级异常 ✅</td></tr>"

    # 失败任务清单：提交失败/轮询超时等未出片的运行。异常降级清单只收参数不达标
    # （有视频可实测），纯失败在这单列——否则报告对失败不可见，只藏在 result.json 里
    fail_rows = ""
    for r in result.get("runs", []):
        if r.get("ok"):
            continue
        fail_rows += (
            "<tr>"
            f"<td>{_esc(r.get('case'))}</td>"
            f"<td>第{_esc(r.get('round'))}轮</td>"
            f"<td class='bad'>{_esc(r.get('error') or '未知原因')}</td>"
            "</tr>"
        )
    fail_section = ""
    if fail_rows:
        fail_section = f"""
  <h2>失败任务（未出片）</h2>
  <div class="panel"><table>
    <thead><tr><th>用例</th><th>轮次</th><th>失败原因</th></tr></thead>
    <tbody>{fail_rows}</tbody>
  </table></div>"""

    # 五维评分口径说明：每维怎么打分、数据从哪来
    dim_explain = """
  <h2>五维得分怎么算</h2>
  <div class="panel">
    <div class="kv"><span>总分</span><b>各维分 × 权重求和（能力 40% + 参数 25% + 质量 20% + 稳定性 10% + 一致性 5%）；≥90 满血、70-89 疑似参水、&lt;70 明显参水</b></div>
    <div class="kv"><span>能力指纹 40%</span><b>各用例实测参数（分辨率/时长/帧率）对指纹下限（prompts.json 的 min_*，按分辨率覆盖口径改写）的达成率，取均值</b></div>
    <div class="kv"><span>参数兑现 25%</span><b>各用例实测值对本次实际请求参数的达成率（分辨率占 50%、时长 30%、帧率 20%），取均值</b></div>
    <div class="kv"><span>质量基线 20%</span><b>各用例的 0.5×码率比值 + 0.5×清晰度比值（实测÷参考值，封顶 1.0，参考值见上方质量基线配置板块），取均值</b></div>
    <div class="kv"><span>稳定性 10%</span><b>成功率占 70% + 出片时延占 30%（时延分 = 1 − P50/时延参考，低于 0 记 0；参考值默认 300s，可用官方固化值 latency_ref_s 配置）；时延只统计成功轮</b></div>
    <div class="kv"><span>一致性 5%</span><b>同一用例重复多轮的分数标准差（混池检测）：最差用例 std×4 扣分，std≥15 判疑似混池</b></div>
  </div>"""

    # 逐项明细
    case_cards = ""
    for c in cases:
        frames_html = ""
        for fi, f in enumerate(c.get("frames", [])[:4], 1):
            src = _img_b64(str(Path(frames_base) / f)) if frames_base else None
            label = _esc(f"{c.get('name')} 第{c.get('round')}轮 第{fi}帧")
            if src:
                frames_html += f'<img src="{src}" alt="{label}" loading="eager"/>'
            else:
                frames_html += f'<span class="frame-missing">{label}：图片缺失或无法读取</span>'
        if not frames_html:
            frames_html = '<span class="frame-missing">未保存抽帧</span>'
        case_requests = ([c["request"]] if c.get("request") else
                         [r.get("request") or {} for r in runs
                          if r.get("case") == c.get("name") and r.get("round") == c.get("round")])
        case_resolution = _esc(_resolution_text(collect_resolutions(case_requests)))
        meta = c.get("meta", {})
        meta_str = (f"{meta.get('width')}×{meta.get('height')} / "
                    f"{meta.get('duration_s')}s / {meta.get('fps')}fps / "
                    f"{meta.get('bitrate_kbps')}kbps / {meta.get('codec')}")
        # 分数分解：总分 = 0.5×能力 + 0.3×参数 + 0.2×质量（run.py 的合成公式）
        p = c.get("params_score") or {}
        cap = c.get("capability_score") or {}
        q = c.get("quality_score") or {}
        score_note = ""
        if p and cap and q:
            score_note = (f"总分 {_esc(c.get('score'))} = 0.5×能力 {cap.get('score')} + "
                          f"0.3×参数 {p.get('score')} + 0.2×质量 {q.get('score')}。"
                          "能力/参数=分辨率·时长·帧率兑现下限的达成率；"
                          "质量=码率与清晰度对满血参考值的比值")
        case_cards += f"""
        <div class="card">
          <div class="card-head">
            <div>
              <div class="case-title">{_esc(c.get('name'))} <span class="round">第{_esc(c.get('round'))}轮</span></div>
              <div class="case-prompt">{_esc(c.get('prompt'))}</div>
            </div>
            <div class="case-score">{_esc(c.get('score'))}</div>
          </div>
          <div class="meta mono">请求分辨率：{case_resolution}<br/>实测：{_esc(meta_str)}</div>
          <div class="case-note">{score_note}</div>
          <div class="frames">{frames_html}</div>
        </div>"""

    advice = _advice(verdict, total)
    capability_sections = _capability_sections(result)

    return f"""<!doctype html>
<html lang="zh-CN"><head><meta charset="utf-8"/>
<meta name="viewport" content="width=device-width,initial-scale=1"/>
<title>质检报告 · {ch} · {resolution}</title>
<style>
:root{{--bg:#0b1020;--panel:#131a2e;--panel2:#0f1526;--line:#22304f;--txt:#e6ecf7;--mut:#8ea0c9;--acc:#6ea8fe;}}
*{{box-sizing:border-box}}
body{{margin:0;background:var(--bg);color:var(--txt);font:14px/1.6 -apple-system,"Segoe UI",Roboto,"Microsoft YaHei",sans-serif}}
.wrap{{max-width:1080px;margin:0 auto;padding:28px 20px 60px}}
h1{{font-size:22px;margin:0 0 4px}}
.sub{{color:var(--mut);margin-bottom:20px}}
.grid{{display:grid;grid-template-columns:340px 1fr;gap:20px;align-items:start}}
@media screen and (max-width:820px){{.grid{{grid-template-columns:1fr}}}}
.panel{{background:var(--panel);border:1px solid var(--line);border-radius:14px;padding:18px}}
.score-big{{font-size:56px;font-weight:800;line-height:1;color:{vc}}}
.verdict{{display:inline-block;margin-top:8px;padding:4px 12px;border-radius:999px;background:{vc}22;color:{vc};border:1px solid {vc}55;font-weight:600}}
.kv{{display:flex;justify-content:space-between;color:var(--mut);margin-top:8px;font-size:13px}}
.kv b{{color:var(--txt)}}
h2{{font-size:16px;margin:26px 0 12px;color:#cdd8f3}}
table{{width:100%;border-collapse:collapse;font-size:13px}}
th,td{{text-align:left;padding:8px 10px;border-bottom:1px solid var(--line);vertical-align:top}}
th{{color:var(--mut);font-weight:600}}
.mono{{font-family:ui-monospace,SFMono-Regular,Menlo,Consolas,monospace;font-size:12px}}
.bad{{color:#ff8a80}}
.ok{{color:#2fbf71}}
.bar{{position:relative;background:var(--panel2);border:1px solid var(--line);border-radius:8px;height:22px;overflow:hidden;margin:6px 0}}
.bar-fill{{height:100%;}}
.bar-num{{position:absolute;right:8px;top:0;line-height:22px;font-size:12px;color:var(--txt)}}
.dim{{margin-bottom:6px}}
.dim .lbl{{display:flex;justify-content:space-between;color:var(--mut);font-size:13px}}
.card{{background:var(--panel);border:1px solid var(--line);border-radius:12px;padding:14px;margin-bottom:14px}}
.card-head{{display:flex;justify-content:space-between;gap:12px;align-items:flex-start}}
.case-title{{font-weight:600}}
.round{{color:var(--mut);font-weight:400;font-size:12px;margin-left:6px}}
.case-prompt{{color:var(--mut);font-size:12px;margin-top:2px}}
.case-score{{font-size:24px;font-weight:700;color:var(--acc)}}
.meta{{color:var(--mut);margin:8px 0}}
.case-note{{color:var(--mut);font-size:12px;margin:-4px 0 8px}}
.frames{{display:flex;gap:8px;flex-wrap:wrap}}
.frames img{{width:150px;border-radius:8px;border:1px solid var(--line)}}
.advice{{background:var(--panel2);border-left:3px solid {vc};padding:12px 14px;border-radius:8px;color:#dbe4f7}}
footer{{color:var(--mut);font-size:12px;margin-top:30px;text-align:center}}
.frame-missing{{color:var(--mut);font-size:12px}}
@page{{size:A4;margin:0}}
@media print{{
  html,body{{background:var(--bg);print-color-adjust:exact;-webkit-print-color-adjust:exact}}
  body{{font-size:13px}}
  .wrap{{width:100%;max-width:none;margin:0;padding:8mm 6mm;box-decoration-break:clone;-webkit-box-decoration-break:clone}}
  .grid{{grid-template-columns:repeat(2,minmax(0,1fr));gap:12px;break-inside:avoid}}
  .grid>.panel{{min-width:0;padding:12px}}
  .grid svg{{display:block;width:100%;max-width:320px;height:auto}}
  .panel,.card{{box-decoration-break:clone;-webkit-box-decoration-break:clone}}
  .card,.frames,.dim,tr,img{{break-inside:avoid}}
  h1,h2,.case-title{{break-after:avoid}}
  .kv{{gap:12px}}
  .kv>span{{flex:0 0 30%}}
  .kv>b{{min-width:0;overflow-wrap:anywhere}}
  .card-head>div:first-child{{min-width:0}}
  .case-prompt,.meta,.sub{{overflow-wrap:anywhere}}
  .case-score{{flex-shrink:0}}
  table{{table-layout:fixed}}
  thead{{display:table-header-group}}
  th,td{{overflow-wrap:anywhere}}
  .frames{{flex-wrap:nowrap;align-items:flex-start}}
  .frames img{{width:calc((100% - 24px)/4);height:auto}}
}}
</style></head>
<body><div class="wrap">
  <h1>质检报告</h1>
  <div class="sub">渠道 <b>{ch}</b> · 模型 <span class="mono">{model}</span> · {ts}<br/>
    测试请求分辨率：<b>{resolution}</b></div>

  <div class="grid">
    <div class="panel" style="text-align:center">
      <div class="score-big">{total:.1f}</div>
      <div class="verdict">{_esc(verdict)}</div>
      <div class="kv"><span>成功率</span><b>{100 * (stability.get('success_rate') or 0):.1f}%（{stability.get('ok', 0)}/{stability.get('n', 0)}）</b></div>
      <div class="kv"><span>时延 P50 / P90</span><b>{_esc(stability.get('p50'))}s / {_esc(stability.get('p90'))}s（参考 {_esc(stability.get('latency_ref'))}s）</b></div>
      <div class="kv"><span>混池检测</span><b>{'疑似混池' if consistency.get('mixed_pool') else '一致'}</b></div>
      <div class="kv"><span>token 计费</span><b>{token_kv}</b></div>
    </div>
    <div class="panel" style="display:flex;justify-content:center">{radar}</div>
  </div>

{capability_sections}
  <h2>五维得分</h2>
  <div class="panel">
    {''.join(f'<div class="dim"><div class="lbl"><span>{_esc(lbl)}（{weights.get(k,0):.0f}%）</span></div>{_bar(dims.get(k,0))}</div>' for k,lbl in [("capability","能力指纹"),("params","参数兑现"),("quality","质量基线"),("stability","稳定性"),("consistency","一致性")])}
  </div>
{dim_explain}

  <h2>异常降级清单（可对质）</h2>
  <div class="panel"><table>
    <thead><tr><th>用例</th><th>轮次</th><th>请求参数</th><th>实测返回</th><th>问题</th></tr></thead>
    <tbody>{anomaly_rows}</tbody>
  </table></div>
{qconf_section}
{fail_section}
{token_section}
  <h2>逐项明细</h2>
  {case_cards}

  <h2>处置建议</h2>
  <div class="advice">{advice}</div>

  <footer>本报告由 Seedance 满血质检工具自动生成 · 数据以 ffprobe 实测为准 · 不含 API 密钥</footer>
</div></body></html>"""


def html_to_pdf(html_path, pdf_path) -> bool:
    """图片/字体就绪后打印深色 A4 PDF；转换失败返回 False，调用方保留 HTML。"""
    try:
        from playwright.sync_api import sync_playwright
    except ImportError:
        return False
    try:
        with sync_playwright() as p:
            browser = p.chromium.launch(timeout=30000)
            try:
                page = browser.new_page()
                page.emulate_media(media="print")
                page.goto(Path(html_path).resolve().as_uri(),
                          wait_until="domcontentloaded", timeout=30000)
                # 兼容旧报告中的 lazy 图：打印不会滚动页面，必须主动加载并等待解码。
                page.evaluate("""async (timeoutMs) => {
                    let timer;
                    const ready = async () => {
                        const images = Array.from(document.images);
                        for (const img of images) img.loading = 'eager';
                        await Promise.all([
                            document.fonts.ready,
                            ...images.map(async (img, i) => {
                                try { await img.decode(); }
                                catch { throw new Error(`第 ${i + 1} 张报告图片解码失败`); }
                                if (!img.complete || !img.naturalWidth || !img.naturalHeight)
                                    throw new Error(`第 ${i + 1} 张报告图片未就绪`);
                            })
                        ]);
                        await new Promise(resolve => requestAnimationFrame(() =>
                            requestAnimationFrame(resolve)));
                    };
                    try {
                        await Promise.race([
                            ready(),
                            new Promise((_, reject) => {
                                timer = setTimeout(() => reject(new Error('报告图片/字体加载超时')), timeoutMs);
                            })
                        ]);
                    } finally { clearTimeout(timer); }
                }""", 15000)
                data = page.pdf(format="A4", print_background=True,
                                prefer_css_page_size=True, display_header_footer=False,
                                margin={"top": "0", "bottom": "0", "left": "0", "right": "0"})
            finally:
                browser.close()
        Path(pdf_path).write_bytes(data)
        return True
    except Exception as e:
        logging.getLogger(__name__).warning("PDF 转换失败: %s",
                                            str(e).split("\n", 1)[0][:200] or type(e).__name__)
        return False


def _advice(verdict: str, total: float) -> str:
    if "满血" in verdict and "疑似" not in verdict and "明显" not in verdict:
        return ("判定为<b>满血</b>。建议：固化满血基线（--save-baseline），纳入日常巡检"
                "（每日 quick、每周 full），每次调价/换池后必测 full。")
    if "疑似" in verdict:
        return ("判定为<b>疑似参水</b>。建议：立即复跑一轮；若连续两轮疑似，触发商务条款复核，"
                "并附本报告异常清单要求渠道书面说明。")
    return ("判定为<b>明显参水</b>。建议：暂停该渠道结算，附本报告（含异常清单与回传视频原件）"
            "要求书面说明，同时启用备用渠道。")
