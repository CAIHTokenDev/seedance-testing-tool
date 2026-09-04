"""自包含深色 HTML 报告：总分+判定、五维雷达图、异常降级清单、token 计费核对、逐项明细+抽帧、处置建议。

全部内联（CSS/JS/SVG），无外部依赖，可直接转发。报告不含 API key。
"""
from __future__ import annotations

import base64
import html
from pathlib import Path
from typing import Any, Dict, List, Optional


def _esc(s: Any) -> str:
    return html.escape("" if s is None else str(s))


def _img_b64(path: str, max_w: int = 360, quality: int = 78) -> Optional[str]:
    """读取抽帧图，缩放为缩略图后内联（原图留在磁盘作物证，报告只嵌缩略图控制体积）。"""
    try:
        import io
        from PIL import Image
        img = Image.open(path)
        if img.mode not in ("RGB", "L"):
            img = img.convert("RGB")
        if img.width > max_w:
            h = round(img.height * max_w / img.width)
            img = img.resize((max_w, h), Image.LANCZOS)
        buf = io.BytesIO()
        img.save(buf, format="JPEG", quality=quality)
        return "data:image/jpeg;base64," + base64.b64encode(buf.getvalue()).decode("ascii")
    except Exception:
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

    # 逐项明细
    case_cards = ""
    for c in cases:
        frames_html = ""
        for f in c.get("frames", [])[:4]:
            src = _img_b64(str(Path(frames_base) / f)) if frames_base else None
            if src:
                frames_html += f'<img src="{src}" alt="frame" loading="lazy"/>'
        meta = c.get("meta", {})
        meta_str = (f"{meta.get('width')}×{meta.get('height')} / "
                    f"{meta.get('duration_s')}s / {meta.get('fps')}fps / "
                    f"{meta.get('bitrate_kbps')}kbps / {meta.get('codec')}")
        case_cards += f"""
        <div class="card">
          <div class="card-head">
            <div>
              <div class="case-title">{_esc(c.get('name'))} <span class="round">第{_esc(c.get('round'))}轮</span></div>
              <div class="case-prompt">{_esc(c.get('prompt'))}</div>
            </div>
            <div class="case-score">{_esc(c.get('score'))}</div>
          </div>
          <div class="meta mono">{_esc(meta_str)}</div>
          <div class="frames">{frames_html}</div>
        </div>"""

    advice = _advice(verdict, total)

    return f"""<!doctype html>
<html lang="zh-CN"><head><meta charset="utf-8"/>
<meta name="viewport" content="width=device-width,initial-scale=1"/>
<title>Seedance 满血质检报告 · {ch}</title>
<style>
:root{{--bg:#0b1020;--panel:#131a2e;--panel2:#0f1526;--line:#22304f;--txt:#e6ecf7;--mut:#8ea0c9;--acc:#6ea8fe;}}
*{{box-sizing:border-box}}
body{{margin:0;background:var(--bg);color:var(--txt);font:14px/1.6 -apple-system,"Segoe UI",Roboto,"Microsoft YaHei",sans-serif}}
.wrap{{max-width:1080px;margin:0 auto;padding:28px 20px 60px}}
h1{{font-size:22px;margin:0 0 4px}}
.sub{{color:var(--mut);margin-bottom:20px}}
.grid{{display:grid;grid-template-columns:340px 1fr;gap:20px;align-items:start}}
@media(max-width:820px){{.grid{{grid-template-columns:1fr}}}}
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
.frames{{display:flex;gap:8px;flex-wrap:wrap}}
.frames img{{width:150px;border-radius:8px;border:1px solid var(--line)}}
.advice{{background:var(--panel2);border-left:3px solid {vc};padding:12px 14px;border-radius:8px;color:#dbe4f7}}
footer{{color:var(--mut);font-size:12px;margin-top:30px;text-align:center}}
</style></head>
<body><div class="wrap">
  <h1>Seedance 2.0 渠道满血质检报告</h1>
  <div class="sub">渠道 <b>{ch}</b> · 模型 <span class="mono">{model}</span> · {ts}</div>

  <div class="grid">
    <div class="panel" style="text-align:center">
      <div class="score-big">{total:.1f}</div>
      <div class="verdict">{_esc(verdict)}</div>
      <div class="kv"><span>成功率</span><b>{_esc(stability.get('success_rate'))}</b></div>
      <div class="kv"><span>时延 P50 / P90</span><b>{_esc(stability.get('p50'))}s / {_esc(stability.get('p90'))}s</b></div>
      <div class="kv"><span>混池检测</span><b>{'疑似混池' if consistency.get('mixed_pool') else '一致'}</b></div>
      <div class="kv"><span>token 计费</span><b>{token_kv}</b></div>
    </div>
    <div class="panel" style="display:flex;justify-content:center">{radar}</div>
  </div>

  <h2>五维得分</h2>
  <div class="panel">
    {''.join(f'<div class="dim"><div class="lbl"><span>{_esc(lbl)}（{weights.get(k,0):.0f}%）</span></div>{_bar(dims.get(k,0))}</div>' for k,lbl in [("capability","能力指纹"),("params","参数兑现"),("quality","质量基线"),("stability","稳定性"),("consistency","一致性")])}
  </div>

  <h2>异常降级清单（可对质）</h2>
  <div class="panel"><table>
    <thead><tr><th>用例</th><th>轮次</th><th>请求参数</th><th>实测返回</th><th>问题</th></tr></thead>
    <tbody>{anomaly_rows}</tbody>
  </table></div>
{token_section}
  <h2>逐项明细</h2>
  {case_cards}

  <h2>处置建议</h2>
  <div class="advice">{advice}</div>

  <footer>本报告由 Seedance 满血质检工具自动生成 · 数据以 ffprobe 实测为准 · 不含 API 密钥</footer>
</div></body></html>"""


def _advice(verdict: str, total: float) -> str:
    if "满血" in verdict and "疑似" not in verdict and "明显" not in verdict:
        return ("判定为<b>满血</b>。建议：固化满血基线（--save-baseline），纳入日常巡检"
                "（每日 quick、每周 full），每次调价/换池后必测 full。")
    if "疑似" in verdict:
        return ("判定为<b>疑似参水</b>。建议：立即复跑一轮；若连续两轮疑似，触发商务条款复核，"
                "并附本报告异常清单要求渠道书面说明。")
    return ("判定为<b>明显参水</b>。建议：暂停该渠道结算，附本报告（含异常清单与回传视频原件）"
            "要求书面说明，同时启用备用渠道。")
