"""主程序：按 config 的 models 列表串行测试每个目标，逐个产出独立结果文件夹。

用法：
    python -m seedance_tester.run --config configs/caih.yaml --suite full
    python -m seedance_tester.run --config configs/demo.yaml --demo     # 本地合成，不花额度
    python -m seedance_tester.run --config configs/caih.yaml --save-baseline

流程（每个目标）：
    加载指纹用例 → 串行提交任务并等待出片 → 下载 → ffprobe+抽帧分析 → 五维评分
    → result.json + HTML/PDF 报告（固化轮不生成报告）→ 追加 output/index.json
"""
from __future__ import annotations

import argparse
import datetime as _dt
import json
import os
import random
import re
import sys
import time
from pathlib import Path
from typing import Any, Dict, List, Optional

import yaml

from . import __version__, ensure_utf8_stdio
from . import billing
from .analyzer import analyze_video, ProbeError, require_ffprobe
from .client import BaseClient, make_client, ApiError
from .config import Config, Target, load_config, RESOLUTIONS
from .report import render_report, html_to_pdf, collect_resolutions
from . import scorer
from .capabilities import (plan_capabilities, prepare_capabilities, run_capabilities,
                           summarize_capabilities, OUTCOMES)
try:
    from .upscale import summarize_upscale
except ImportError:
    summarize_upscale = None


def log(msg: str) -> None:
    print(f"[{_dt.datetime.now().strftime('%H:%M:%S')}] {msg}", flush=True)


def load_prompts(path: str) -> List[Dict[str, Any]]:
    p = Path(path)
    if not p.exists():
        raise FileNotFoundError(f"指纹用例库不存在: {p}（工作目录下应有 prompts.json）")
    cases = json.loads(p.read_text(encoding="utf-8"))
    if isinstance(cases, dict):
        cases = cases.get("cases", [])
    if not cases:
        raise ValueError("指纹用例库为空")
    return cases


def quick_subset(cases: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """quick 套件：只保留标记 quick 的极限参数用例。"""
    sel = [c for c in cases if c.get("quick")]
    return sel or cases[:2]


def resolution_wh(res: str):
    return RESOLUTIONS.get(str(res).lower(), (1920, 1080))


def quality_plan(cases, suite, repeats, save_baseline=False, demo=False):
    """预算与执行共用实际任务清单；保留真实 quick 的既有用例选择语义。"""
    selected = quick_subset(cases) if demo and suite == "quick" else cases
    count = repeats if suite == "full" else 1
    if demo:
        count = min(2, repeats)
    if save_baseline:
        count = 1
    tasks = [(ci, rnd) for ci in range(len(selected)) for rnd in range(1, count + 1)
             if rnd == 1 or ci < 2]
    return selected, tasks


def run_target(cfg: Config, target: Target, cases: List[Dict[str, Any]],
               suite: str, save_baseline: bool, demo: bool,
               with_capabilities: bool = True, *,
               baseline_requested: bool = False) -> Dict[str, Any]:
    """full 自动包含超分分析与 Base64 参数校验；quick/固化请求跳过。"""
    baseline_run = save_baseline or baseline_requested
    with_capabilities = with_capabilities and suite == "full" and not baseline_run
    capability_skip_reason = "baseline_run" if baseline_run else (
        "not_full" if suite != "full" else "not_enabled")
    stamp = _dt.datetime.now().strftime("%Y%m%d_%H%M%S")
    out_root = Path(cfg.run.output_root)
    # 目录名带分辨率标识：同一渠道模型不同分辨率的运行一眼可辨（如 token-caih__model__720p__…）。
    # 未设置覆盖时用用例默认 1080p；段名需路径安全，套 clean 逻辑由 slug 保证不了，这里单独清洗。
    res_label = target.resolution or "1080p"
    res_safe = re.sub(r"[^A-Za-z0-9._-]+", "-", res_label).strip("-") or "x"
    run_dir = out_root / f"{target.slug}__{res_safe}__{stamp}"
    videos_dir = run_dir / "videos"
    frames_dir = run_dir / "frames"
    videos_dir.mkdir(parents=True, exist_ok=True)
    if cfg.run.save_frames:
        frames_dir.mkdir(parents=True, exist_ok=True)

    log(f"=== 目标: {target.channel} / {target.model} (分组: {target.group or '-'}) ===")
    detect_upscale = suite == "full" and not baseline_run
    if baseline_run:
        upscale_skip_reason = "固化基线不执行超分检测。"
    elif suite != "full":
        upscale_skip_reason = "超分检测仅在 full 全量评估时执行。"
    else:
        upscale_skip_reason = ""
    log("超分指标：full 自动执行（自动定性仍受校准门槛限制）" if detect_upscale
        else f"超分指标：跳过（{upscale_skip_reason}）")

    # 1) 构造客户端（协议类型由 config 显式指定）
    client: BaseClient
    proto_label = target.api.type
    if demo:
        target.api.type = "mock"  # --demo 强制本地合成，不花额度
    if target.api.type == "mock":
        client = make_client(target)
        proto_label = "mock"
    else:
        try:
            client = make_client(target)
        except ValueError as e:
            log(f"❌ 配置错误: {e}")
            return _write_failed(target, stamp, run_dir, str(e))
        log(f"协议类型: {proto_label}（submit: {client.submit_path}）")
    image_demo = demo or target.api.type == "mock"
    image_cases = plan_capabilities(cfg, target, image_demo) if with_capabilities else []
    if with_capabilities:
        prepare_capabilities(cfg, image_cases, image_demo)
    cases, tasks = quality_plan(cases, suite, cfg.run.repeats, save_baseline, demo)

    # 分辨率覆盖：目标级 resolution > 用例各自默认（1080p）。
    # 适配有上限的渠道（如锁 720p 的网关）；覆盖时请求与兑现下限（min_width/height）同步改写，
    # 时长/帧率下限不变。
    res_override = target.resolution
    if res_override:
        ow, oh = resolution_wh(res_override)
        cases = [dict(c, resolution=res_override, min_width=ow, min_height=oh)
                 for c in cases]
        log(f"分辨率覆盖: {res_override}（config 设定，请求与兑现下限同步改为 {ow}×{oh}）")

    if save_baseline:
        log(f"固化轮：每用例只跑 1 次（跳过混池重复），共 {len(tasks)} 次生成")

    # 2) 执行用例（串行）
    case_results: List[Dict[str, Any]] = []
    run_records: List[Dict[str, Any]] = []   # 稳定性统计
    scores_by_case: Dict[int, List[float]] = {}  # 一致性统计（按用例分组，同用例跨轮算混池）
    anomalies: List[Dict[str, Any]] = []

    total_runs = len(tasks)
    done = 0
    for ci, case in enumerate(cases):
        for rnd in (r for idx, r in tasks if idx == ci):
            done += 1
            name = case.get("name", f"case{ci}")
            log(f"({done}/{total_runs}) {name} 第{rnd}轮 提交…")
            req_w, req_h = resolution_wh(case.get("resolution", "1080p"))
            req = {
                "resolution": case.get("resolution", "1080p"),
                "width": req_w, "height": req_h,
                "duration_s": case.get("duration_s", 10),
                "fps": case.get("fps", 24),
            }
            params = {"resolution": req["resolution"], "duration_s": req["duration_s"],
                      "fps": req["fps"]}
            rec: Dict[str, Any] = {
                "case": name, "round": rnd, "request": req, "ok": False,
            }
            try:
                sub = client.submit(case.get("prompt", ""), params)
                url, elapsed, raw = client.wait_for_video(sub.task_id)
                data = client.download(url)
                vpath = videos_dir / f"{ci:02d}_{name}_r{rnd}.mp4"
                vpath.write_bytes(data)
                # 分析
                fdir = str(frames_dir / f"{ci:02d}_{name}_r{rnd}") if cfg.run.save_frames else None
                try:
                    meta = analyze_video(str(vpath), frames_dir=fdir,
                                         frame_prefix=f"{ci:02d}_{name}_r{rnd}",
                                         detect_upscale=detect_upscale)
                except TypeError:
                    meta = analyze_video(str(vpath), frames_dir=fdir,
                                         frame_prefix=f"{ci:02d}_{name}_r{rnd}")
                # 评分
                p = scorer.score_params(meta, req)
                cap = scorer.score_capability(meta, case)
                q = scorer.score_quality(meta, meta.get("quality", {}),
                                         target.baseline.bitrate_kbps_ref,
                                         target.baseline.sharpness_ref)
                per_score = round(0.5 * cap["score"] + 0.3 * p["score"] + 0.2 * q["score"], 1)
                # token 计费核对（必测项，不计入五维分数）
                ta = billing.audit((raw or {}).get("usage"), meta.get("width"),
                                   meta.get("height"), meta.get("fps"),
                                   meta.get("duration_s"))
                rec.update(ok=True, latency_s=round(elapsed, 1), video=str(vpath.name),
                           meta=meta, score=per_score,
                           usage_tokens=ta["reported_tokens"],
                           expected_tokens=ta["expected_tokens"],
                           token_ratio=ta["ratio"])
                if ta["verdict"] == "inflated":
                    anomalies.append({
                        "case": name, "round": rnd,
                        "request": (f"{req['resolution']}/{req['duration_s']}s/{req['fps']}fps"),
                        "actual": (f"上报 {ta['reported_tokens']:,} tokens"
                                   f"（推算 {ta['expected_tokens']:,}）"),
                        "issue": f"token 明显虚增 +{(ta['ratio'] - 1) * 100:.0f}%"
                                 f"（比值 {ta['ratio']:.2f}）",
                    })
                    log(f"    ⛔ token 虚增: 上报 {ta['reported_tokens']:,} vs 推算 "
                        f"{ta['expected_tokens']:,}（比值 {ta['ratio']:.2f}）")
                scores_by_case.setdefault(ci, []).append(per_score)
                # 异常检测
                issues = []
                if meta.get("width") and meta["width"] < req["width"] * 0.97:
                    issues.append(f"宽度 {meta['width']} < 请求 {req['width']}")
                if meta.get("height") and meta["height"] < req["height"] * 0.97:
                    issues.append(f"高度 {meta['height']} < 请求 {req['height']}")
                if meta.get("duration_s") and meta["duration_s"] < req["duration_s"] * 0.9:
                    issues.append(f"时长 {meta['duration_s']}s < 请求 {req['duration_s']}s")
                if meta.get("fps") and meta["fps"] < req["fps"] * 0.9:
                    issues.append(f"帧率 {meta['fps']} < 请求 {req['fps']}")
                if issues:
                    anomalies.append({
                        "case": name, "round": rnd,
                        "request": (f"{req['resolution']}/{req['duration_s']}s/{req['fps']}fps"),
                        "actual": (f"{meta.get('width')}×{meta.get('height')}/"
                                   f"{meta.get('duration_s')}s/{meta.get('fps')}fps/"
                                   f"{meta.get('bitrate_kbps')}kbps"),
                        "issue": "；".join(issues),
                    })
                # 抽帧相对路径（相对 run_dir/frames，供报告嵌入）
                fdir_path = Path(fdir) if fdir else None
                if fdir_path and fdir_path.exists():
                    frames_rel = sorted(f"{fdir_path.name}/{f.name}"
                                        for f in fdir_path.glob("*.jpg"))
                else:
                    frames_rel = []
                case_results.append({
                    "name": name, "round": rnd,
                    "prompt": case.get("prompt", ""),
                    "request": dict(req),
                    "score": per_score,
                    "meta": meta,
                    "params_score": p, "capability_score": cap, "quality_score": q,
                    "frames": frames_rel,
                    "video": vpath.name,
                })
                log(f"    ✅ {elapsed:.0f}s 出片, {meta.get('width')}×{meta.get('height')} "
                    f"{meta.get('duration_s')}s {meta.get('fps')}fps {meta.get('bitrate_kbps')}kbps "
                    f"得分 {per_score}")
            except (ApiError, ProbeError) as e:
                rec["error"] = str(e)
                log(f"    ❌ 失败: {e}")
            except Exception as e:
                rec["error"] = f"{type(e).__name__}: {e}"
                log(f"    ❌ 异常: {e}")
            run_records.append(rec)
            if not cfg.run.save_videos and rec.get("ok") and not any(
                    a["case"] == name and a["round"] == rnd for a in anomalies):
                try:
                    (videos_dir / rec["video"]).unlink(missing_ok=True)
                except Exception:
                    pass

    # 3) 汇总评分
    ok_metas = [r for r in case_results]
    dim = scorer.DimensionScores()
    if ok_metas:
        dim.capability = _avg([c["capability_score"]["score"] for c in ok_metas])
        dim.params = _avg([c["params_score"]["score"] for c in ok_metas])
        dim.quality = _avg([c["quality_score"]["score"] for c in ok_metas])
    stab = scorer.score_stability(run_records,
                                  latency_ref_s=target.baseline.latency_p50_ref
                                  or cfg.run.latency_ref_s)
    dim.stability = stab["score"]
    cons = scorer.score_consistency(list(scores_by_case.values()))
    dim.consistency = cons["score"]
    agg = scorer.aggregate(dim)

    # token 计费核对汇总（必测项，不计入五维分数：计费作弊与画质参水分开呈现）
    ratios = [r["token_ratio"] for r in run_records if r.get("token_ratio") is not None]
    token_audit = {
        "n_reported": len(ratios), "n_runs": len(run_records),
        "avg_ratio": round(sum(ratios) / len(ratios), 3) if ratios else None,
        "max_ratio": round(max(ratios), 3) if ratios else None,
        "verdict": (("inflated" if max(ratios) >= billing.RATIO_FLAG else
                     "suspect" if max(ratios) >= billing.RATIO_WARN else "ok")
                    if ratios else "unknown"),
    }

    # Base64 参数校验不进入上述评分、稳定性、计费或基线统计。
    image_result = (run_capabilities(client, image_cases, simulated=image_demo, log=log)
                    if with_capabilities else summarize_capabilities(reason_code=capability_skip_reason))
    if detect_upscale and summarize_upscale is not None:
        upscale_result = summarize_upscale([
            {"case": c["name"], "round": c["round"], "analysis": c["meta"].get("upscale_risk")}
            for c in case_results
        ])
        upscale_result["enabled"] = True
    else:
        upscale_result = {"enabled": False, "status": "not_tested",
                          "reason": upscale_skip_reason or ("超分模块未安装。" if detect_upscale else ""),
                          "items": []}

    # 4) 落盘
    result = {
        "channel": target.channel,
        "model": target.model,
        "group": target.group,
        "base_url": target.base_url,
        "protocol": proto_label,
        "timestamp": stamp,
        "suite": suite,
        "requested_resolutions": collect_resolutions(r["request"] for r in run_records),
        "total": agg["total"],
        "verdict": agg["verdict"],
        "dimensions": agg["dimensions"],
        "weights": agg["weights"],
        "stability": stab,
        "consistency": cons,
        "token_audit": token_audit,
        "capabilities": image_result,
        "upscale_risk": upscale_result,
        "anomalies": anomalies,
        "cases": case_results,
        "runs": run_records,
        "tool_version": __version__,
    }

    (run_dir / "result.json").write_text(
        json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")

    # 固化轮只保留测试结果和基线数据，不生成 HTML/PDF 报告。
    rp = None
    if not save_baseline:
        report_html = render_report(result, frames_base=str(run_dir / "frames"))
        rp = run_dir / f"seedance_quality_report_{target.channel}_{stamp}.html"
        rp.write_text(report_html, encoding="utf-8")
        pp = run_dir / f"seedance_quality_report_{target.channel}_{res_safe}_{stamp}.pdf"
        if html_to_pdf(rp, pp):
            log(f"    PDF: {pp}")
        else:
            log("    ⚠️  PDF 未生成（转换失败或缺少 playwright / Chromium），已回退只留 HTML。"
                "安装: python -m pip install playwright；python -m playwright install chromium")

    # 基线固化（full 套件、每用例 1 次即固化；无分数门槛。固化值写统一文件，人工抄进 config 生效）
    if save_baseline:
        if suite != "full":
            log(f"⛔ 基线未固化: 基线必须基于 full 套件（10 用例平均，样本充足）；"
                f"当前为 {suite}（用例过少，样本不足）。"
                "改用 --suite full --save-baseline。")
        else:
            baseline = {
                "bitrate_kbps_ref": _avg([c["meta"].get("bitrate_kbps") or 0 for c in ok_metas]) if ok_metas else None,
                "sharpness_ref": _avg([c["meta"].get("quality", {}).get("sharpness") or 0 for c in ok_metas]) if ok_metas else None,
                "latency_p50_ref": stab.get("p50"),
                "saved_at": stamp,
            }
            (run_dir / "baseline.json").write_text(
                json.dumps({**baseline, "resolution": res_override or "default"},
                           ensure_ascii=False, indent=2), encoding="utf-8")
            log(f"💾 基线实测值已存档: {run_dir / 'baseline.json'}")
            try:
                bp = _write_central_baseline(cfg, target, baseline, run_dir,
                                             res_override=res_override)
                log(f"💾 固化值已写入统一文件: {bp}（键 "
                    f"{_baseline_key(target, res_override)}）")
                log(f"📋 满血参考值实测结果 → 码率 {baseline['bitrate_kbps_ref']} kbps / "
                    f"清晰度 {baseline['sharpness_ref']} / 时延 P50 "
                    f"{baseline['latency_p50_ref']}s。"
                    "请把数值抄进 config 里该目标的 baseline: 字段后生效"
                    "（工具不自动回填 config）。")
            except Exception as e:
                log(f"⚠️  统一基线文件写入失败（{e}），"
                    "请按 baseline.json 的值手动填进 config 的 baseline: 字段。")

    _append_index(cfg, target, stamp, agg, rp)

    log(f"🏁 {target.channel}/{target.model}: 总分 {agg['total']} → {agg['verdict']}")
    if token_audit["verdict"] == "unknown":
        log(f"   计费核对: {token_audit['n_reported']}/{token_audit['n_runs']} 次上报用量，"
            "网关未上报 token，无法核对")
    else:
        mark = {"ok": "✅", "suspect": "⚠️ 疑似虚增", "inflated": "⛔ 明显虚增"}[
            token_audit["verdict"]]
        log(f"   计费核对: token 比值 平均 {token_audit['avg_ratio']} / "
            f"最大 {token_audit['max_ratio']} {mark}")
    if rp is not None:
        log(f"   报告: {rp}")
    return result


def _avg(xs) -> float:
    xs = [x for x in xs if x is not None]
    return round(sum(xs) / len(xs), 1) if xs else 0.0


# --- 满血基线固化：一次 full 套件即固化（每用例 1 次）；固化值写统一文件，人工抄进 config 生效 ---

def _baseline_key(target: Target, res_override: Optional[str]) -> str:
    """固化键：渠道/模型/分辨率。基线值（码率/清晰度）强依赖分辨率口径，
    同一渠道模型换分辨率测出的基线不可混用，必须分开存。"""
    res = res_override or "default"
    return f"{target.channel}/{target.model}/{res}"


def _write_central_baseline(cfg: Config, target: Target, baseline: Dict[str, Any],
                            run_dir: Path, res_override: Optional[str] = None) -> Optional[Path]:
    """把固化值写入统一文件 baselines/baselines.yaml（按 渠道/模型/分辨率 为键合并，其他条目保留）。

    该文件是固化轮的输出记录：所有 config 的所有目标共用一份（不同 config 测不同模型互不干扰）。
    工具运行时不读它——生效需把数值人工抄进 config 的 baseline: 字段。

    并发安全：多个终端同时固化不同模型时，读-改-写整段加文件锁串行化，
    避免互相覆盖丢条目（同键并发写则后写者胜，无危害）。
    """
    import filelock  # 延迟导入：不用 --save-baseline 的运行零依赖
    p = Path(cfg.run.baselines_dir) / "baselines.yaml"
    lock_p = p.with_suffix(".lock")
    # 建目录必须在加锁之前：filelock 打开锁文件时父目录必须已存在，
    # 否则首次固化（目录尚未创建）直接 FileNotFoundError，固化值全丢。
    p.parent.mkdir(parents=True, exist_ok=True)
    with filelock.FileLock(str(lock_p), timeout=120):
        data: Dict[str, Any] = {}
        try:
            if p.exists():
                data = yaml.safe_load(p.read_text(encoding="utf-8")) or {}
        except Exception:
            data = {}
        entry = dict(baseline)
        entry["source_run"] = str(run_dir)
        key = _baseline_key(target, res_override)
        data.setdefault("baselines", {})[key] = entry
        header = (
            "# 满血基线固化记录（seedance_tester --save-baseline 自动生成）\n"
            "# 键为 渠道/模型/分辨率（基线值强依赖分辨率口径，同模型不同分辨率分开存）\n"
            "# 把数值抄进对应 config 的 baseline: 字段后生效（工具运行时不读本文件）\n"
        )
        p.write_text(header + yaml.safe_dump(data, allow_unicode=True, sort_keys=False),
                     encoding="utf-8")
    return p


def _write_failed(target: Target, stamp: str, run_dir: Path,
                  err: str) -> Dict[str, Any]:
    result = {
        "channel": target.channel, "model": target.model, "timestamp": stamp,
        "total": 0.0, "verdict": "明显参水", "error": err,
        "requested_resolutions": collect_resolutions([{"resolution": target.resolution}]),
        "dimensions": {}, "weights": scorer.WEIGHTS, "anomalies": [],
        "cases": [], "runs": [], "stability": {}, "consistency": {},
    }
    (run_dir / "result.json").write_text(
        json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
    log(f"🏁 {target.channel}/{target.model}: 无法测试（{err[:80]}）")
    return result


def _append_index(cfg: Config, target: Target, stamp: str, agg: Dict[str, Any],
                  report_path: Optional[Path]) -> None:
    """追加本轮汇总到 index.json（固化轮 report 为 null）。多终端并发时加文件锁串行写。"""
    import filelock
    idx_path = Path(cfg.run.output_root) / "index.json"
    # 同 _write_central_baseline：锁文件要求父目录先存在（首次运行 output/ 还没建）
    idx_path.parent.mkdir(parents=True, exist_ok=True)
    with filelock.FileLock(str(idx_path) + ".lock", timeout=120):
        rows = []
        if idx_path.exists():
            try:
                rows = json.loads(idx_path.read_text(encoding="utf-8"))
            except Exception:
                rows = []
        rows.append({
            "channel": target.channel, "model": target.model, "timestamp": stamp,
            "total": agg["total"], "verdict": agg["verdict"],
            "report": str(report_path) if report_path is not None else None,
        })
        idx_path.write_text(json.dumps(rows, ensure_ascii=False, indent=2),
                            encoding="utf-8")


def main(argv=None) -> int:
    ensure_utf8_stdio()
    ap = argparse.ArgumentParser(description="Seedance 渠道满血质检（通用）")
    ap.add_argument("--config", required=True, help="config 路径（yaml，models 列表可含多个目标）")
    ap.add_argument("--suite", choices=["quick", "full"],
                    help="覆盖套件；full 自动包含超分分析与 Base64 参数校验，固化轮跳过（默认取 config）")
    ap.add_argument("--save-baseline", action="store_true",
                    help="固化满血基线（full 套件每用例跑 1 次即固化，无分数门槛；"
                         "固化值写入 baselines/baselines.yaml，不生成 HTML/PDF 报告；"
                         "人工抄进 config 的 baseline: 字段后生效，工具不自动回填 config）")
    ap.add_argument("--demo", action="store_true", help="本地合成演练（不花额度）")
    # 兼容旧命令；是否执行仅由 full / 固化状态决定。
    ap.add_argument("--with-capabilities", action="store_true", help=argparse.SUPPRESS)
    ap.add_argument("--only", help="只测 model 名匹配此值的目标；无匹配则退出")
    args = ap.parse_args(argv)

    try:
        cfg = load_config(args.config)
    except Exception as e:
        print(f"❌ 配置加载失败: {e}", file=sys.stderr)
        return 2

    demo = args.demo or all(t.api.type == "mock" for t in cfg.targets)
    suite = args.suite or cfg.run.suite
    with_capabilities = suite == "full" and not args.save_baseline
    save_baseline = args.save_baseline and not demo

    # 依赖检查（真实渠道质检必须 ffprobe；demo 走 OpenCV 兜底）
    if not demo:
        try:
            require_ffprobe()
        except ProbeError as e:
            print(f"❌ {e}", file=sys.stderr)
            return 3

    try:
        cases = load_prompts(cfg.run.prompts_path)
    except Exception as e:
        print(f"❌ 指纹用例库加载失败: {e}", file=sys.stderr)
        return 2

    targets = cfg.targets
    if args.only:
        targets = [t for t in cfg.targets if args.only in t.model]
        if not targets:
            print("❌ --only 未匹配任何目标，未提交任务。", file=sys.stderr)
            return 2

    if not demo:
        _, quality_tasks = quality_plan(cases, suite, cfg.run.repeats, save_baseline, demo)
        total_gen = 0
        image_max = 0
        for t in targets:
            local = t.api.type == "mock"
            plan = plan_capabilities(cfg, t, demo=local) if with_capabilities else []
            extra = sum(c.record["outcome"] == "planned" for c in plan)
            if not local:
                image_max += extra
                total_gen += len(quality_tasks)
            mode = "（本地模拟，不耗额度）" if local else ""
            print(f"  {t.channel}/{t.model}: 文生 {len(quality_tasks)} 次，Base64 参数校验至多 {extra} 次{mode}")
            for c in plan:
                r = c.record
                print(f"    {r['name']} / 素材 {r['asset_id']} / {r['transport']}: "
                      f"{OUTCOMES[r['outcome']]}")
        total_gen += image_max
        print(f"⚠️  即将对 {len(targets)} 个目标执行 {suite} 套件，"
              f"生成提交上限 {total_gen} 次（含 Base64 参数校验至多 {image_max} 次）。", flush=True)
        if with_capabilities:
            print("确认后才读取图片素材，并以 Base64 参数发送给上列待执行目标。"
                  "只验证提交响应，不轮询、不下载或分析专项视频；"
                  "提交仍可能创建生成任务并计费，超时也可能计费，不自动重提。")
        try:
            input("按回车确认上述调用与素材发送（Ctrl+C 取消）…")
        except (KeyboardInterrupt, EOFError):
            print("已取消。")
            return 0

    overall = []
    for t in targets:
        try:
            r = run_target(cfg, t, cases, suite, save_baseline, demo,
                           with_capabilities=with_capabilities,
                           baseline_requested=args.save_baseline)
            overall.append(r)
        except KeyboardInterrupt:
            print("\n中断。")
            break
        except Exception as e:
            print(f"❌ 目标 {t.channel}/{t.model} 执行失败: {e}", file=sys.stderr)
    print("\n完成。汇总：")
    for r in overall:
        print(f"  {r.get('channel')}/{r.get('model')}: {r.get('total')} → {r.get('verdict')}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
