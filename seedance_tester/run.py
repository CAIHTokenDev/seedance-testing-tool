"""主程序：按 config 的 models 列表串行测试每个目标，逐个产出独立结果文件夹。

用法：
    python -m seedance_tester.run --config configs/caih.yaml --suite full
    python -m seedance_tester.run --config configs/demo.yaml --demo     # 本地合成，不花额度
    python -m seedance_tester.run --config configs/caih.yaml --save-baseline

流程（每个目标）：
    加载指纹用例 → 串行提交任务并等待出片 → 下载 → ffprobe+抽帧分析 → 五维评分
    → HTML 报告 + result.json → 追加 output/index.json
"""
from __future__ import annotations

import argparse
import datetime as _dt
import json
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional

import yaml

from . import __version__
from . import billing
from .analyzer import analyze_video, ProbeError, require_ffprobe
from .client import BaseClient, make_client, ApiError
from .config import Config, Target, load_config, RESOLUTIONS
from .report import render_report
from . import scorer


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


def run_target(cfg: Config, target: Target, cases: List[Dict[str, Any]],
               suite: str, save_baseline: bool, demo: bool,
               force_baseline: bool = False) -> Dict[str, Any]:
    """测试单个目标，返回该目标的汇总 result dict（同时已写盘）。"""
    stamp = _dt.datetime.now().strftime("%Y%m%d_%H%M%S")
    out_root = Path(cfg.run.output_root)
    run_dir = out_root / f"{target.slug}__{stamp}"
    videos_dir = run_dir / "videos"
    frames_dir = run_dir / "frames"
    videos_dir.mkdir(parents=True, exist_ok=True)
    if cfg.run.save_frames:
        frames_dir.mkdir(parents=True, exist_ok=True)

    log(f"=== 目标: {target.channel} / {target.model} (分组: {target.group or '-'}) ===")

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
    if demo:
        cases = quick_subset(cases) if suite == "quick" else cases

    # 分辨率覆盖：目标级 resolution > run.resolution > 用例各自默认（1080p）。
    # 适配有上限的渠道（如锁 720p 的网关）；覆盖时请求与兑现下限（min_width/height）同步改写，
    # 时长/帧率下限不变。
    res_override = target.resolution or cfg.run.resolution
    if res_override:
        ow, oh = resolution_wh(res_override)
        cases = [dict(c, resolution=res_override, min_width=ow, min_height=oh)
                 for c in cases]
        log(f"分辨率覆盖: {res_override}（config 设定，请求与兑现下限同步改为 {ow}×{oh}）")

    repeats = cfg.run.repeats if suite == "full" else 1
    if demo:
        repeats = min(2, cfg.run.repeats)
    if save_baseline:
        # 固化轮不做混池重复：基线值取各用例码率/清晰度平均即可，
        # 重复样本反而让前 2 用例权重×3、偏置均值；混池稳定性由两轮 ≥90 门槛保证
        repeats = 1
        log(f"固化轮：每用例只跑 1 次（跳过混池重复），共 {len(cases)} 次生成")

    # 2) 执行用例（串行）
    case_results: List[Dict[str, Any]] = []
    run_records: List[Dict[str, Any]] = []   # 稳定性统计
    scores_by_case: Dict[int, List[float]] = {}  # 一致性统计（按用例分组，同用例跨轮算混池）
    anomalies: List[Dict[str, Any]] = []

    total_runs = len(cases) + (repeats - 1) * min(2, len(cases))
    done = 0
    for ci, case in enumerate(cases):
        for rnd in range(1, repeats + 1):
            if rnd > 1 and ci >= 2:
                break  # 重复只用前 2 个用例做混池检测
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
    stab = scorer.score_stability(run_records)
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

    # 4) 落盘
    result = {
        "channel": target.channel,
        "model": target.model,
        "group": target.group,
        "base_url": target.base_url,
        "protocol": proto_label,
        "timestamp": stamp,
        "suite": suite,
        "total": agg["total"],
        "verdict": agg["verdict"],
        "dimensions": agg["dimensions"],
        "weights": agg["weights"],
        "stability": stab,
        "consistency": cons,
        "token_audit": token_audit,
        "anomalies": anomalies,
        "cases": case_results,
        "runs": run_records,
        "tool_version": __version__,
    }

    (run_dir / "result.json").write_text(
        json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")

    report_html = render_report(result, frames_base=str(run_dir / "frames"))
    rp = run_dir / f"seedance_quality_report_{target.channel}_{stamp}.html"
    rp.write_text(report_html, encoding="utf-8")

    # 基线固化（须 full 套件 + 连续两轮 ≥90 自动校验；固化值写统一文件，人工抄进 config 生效）
    if save_baseline:
        if suite != "full" and not force_baseline:
            log(f"⛔ 基线未固化: 基线必须基于 full 套件（10 用例平均，样本充足）；"
                f"当前为 {suite}（用例过少，样本不足）。"
                "改用 --suite full --save-baseline，或 --force-baseline 强制。")
        else:
            reason = baseline_gate(_prior_totals(cfg, target), agg["total"])
            if reason and not force_baseline:
                log(f"⛔ 基线未固化: {reason}")
            else:
                if reason:
                    log(f"⚠️  跳过基线校验（--force-baseline）: {reason}")
                if suite != "full":
                    log(f"⚠️  跳过套件校验（--force-baseline）: 当前为 {suite}，基线样本偏少。")
                baseline = {
                    "bitrate_kbps_ref": _avg([c["meta"].get("bitrate_kbps") or 0 for c in ok_metas]) if ok_metas else None,
                    "sharpness_ref": _avg([c["meta"].get("quality", {}).get("sharpness") or 0 for c in ok_metas]) if ok_metas else None,
                    "saved_at": stamp, "total": agg["total"],
                }
                (run_dir / "baseline.json").write_text(
                    json.dumps(baseline, ensure_ascii=False, indent=2), encoding="utf-8")
                log(f"💾 基线实测值已存档: {run_dir / 'baseline.json'}")
                try:
                    bp = _write_central_baseline(cfg, target, baseline, run_dir)
                    log(f"💾 固化值已写入统一文件: {bp}（键 {target.channel}/{target.model}）")
                    log(f"📋 满血参考值实测结果 → 码率 {baseline['bitrate_kbps_ref']} kbps / "
                        f"清晰度 {baseline['sharpness_ref']}。"
                        "请把数值抄进 config 里该目标的 baseline: 字段后生效"
                        "（工具不自动回填 config）。")
                except Exception as e:
                    log(f"⚠️  统一基线文件写入失败（{e}），"
                        "请按 baseline.json 的值手动填进 config 的 baseline: 字段。")

    _append_index(cfg, target, stamp, agg, run_dir)

    log(f"🏁 {target.channel}/{target.model}: 总分 {agg['total']} → {agg['verdict']}")
    if token_audit["verdict"] == "unknown":
        log(f"   计费核对: {token_audit['n_reported']}/{token_audit['n_runs']} 次上报用量，"
            "网关未上报 token，无法核对")
    else:
        mark = {"ok": "✅", "suspect": "⚠️ 疑似虚增", "inflated": "⛔ 明显虚增"}[
            token_audit["verdict"]]
        log(f"   计费核对: token 比值 平均 {token_audit['avg_ratio']} / "
            f"最大 {token_audit['max_ratio']} {mark}")
    log(f"   报告: {rp}")
    return result


def _avg(xs) -> float:
    xs = [x for x in xs if x is not None]
    return round(sum(xs) / len(xs), 1) if xs else 0.0


# --- 满血基线固化：连续两轮 ≥90 自动校验；固化值写统一文件，人工抄进 config 生效 ---

def baseline_gate(prior_totals: List[float], current_total: float) -> str:
    """校验『连续两轮 ≥90』才允许固化基线。返回空串=通过，否则为拒绝原因。"""
    if current_total < 90:
        return (f"本轮总分 {current_total} < 90，不能固化基线（基线必须来自满血轮）。"
                "请先解决质量问题或换渠道。")
    if not prior_totals:
        return ("这是该目标的第一轮结果，需连续两轮 ≥90 才能固化"
                "（防单轮偶发高分污染基线）。再跑一轮后重试。")
    last = prior_totals[-1]
    if last < 90:
        return (f"上一轮总分 {last} < 90，连续两轮 ≥90 才能固化"
                "（上轮异常说明渠道不稳定，不宜作基线）。")
    return ""


def _prior_totals(cfg: Config, target: Target) -> List[float]:
    """读 output/index.json 里该目标历史各轮总分（按时间升序，不含本轮）。"""
    idx_path = Path(cfg.run.output_root) / "index.json"
    if not idx_path.exists():
        return []
    try:
        rows = json.loads(idx_path.read_text(encoding="utf-8"))
    except Exception:
        return []
    rows = [r for r in rows
            if r.get("channel") == target.channel and r.get("model") == target.model]
    rows.sort(key=lambda r: str(r.get("timestamp", "")))
    return [float(r.get("total") or 0) for r in rows]


def _write_central_baseline(cfg: Config, target: Target, baseline: Dict[str, Any],
                            run_dir: Path) -> Optional[Path]:
    """把固化值写入统一文件 baselines/baselines.yaml（按 渠道/模型 为键合并，其他条目保留）。

    该文件是固化轮的输出记录：所有 config 的所有目标共用一份（不同 config 测不同模型互不干扰）。
    工具运行时不读它——生效需把数值人工抄进 config 的 baseline: 字段。
    """
    p = Path(cfg.run.baselines_dir) / "baselines.yaml"
    data: Dict[str, Any] = {}
    try:
        p.parent.mkdir(parents=True, exist_ok=True)
        if p.exists():
            data = yaml.safe_load(p.read_text(encoding="utf-8")) or {}
    except Exception:
        data = {}
    entry = dict(baseline)
    entry["source_run"] = str(run_dir)
    data.setdefault("baselines", {})[f"{target.channel}/{target.model}"] = entry
    header = (
        "# 满血基线固化记录（seedance_tester --save-baseline 自动生成）\n"
        "# 键为 渠道/模型，所有 config 共用本文件；把数值抄进对应 config 的 baseline: 字段后生效（工具运行时不读本文件）\n"
    )
    p.write_text(header + yaml.safe_dump(data, allow_unicode=True, sort_keys=False),
                 encoding="utf-8")
    return p


def _write_failed(target: Target, stamp: str, run_dir: Path,
                  err: str) -> Dict[str, Any]:
    result = {
        "channel": target.channel, "model": target.model, "timestamp": stamp,
        "total": 0.0, "verdict": "明显参水", "error": err,
        "dimensions": {}, "weights": scorer.WEIGHTS, "anomalies": [],
        "cases": [], "runs": [], "stability": {}, "consistency": {},
    }
    (run_dir / "result.json").write_text(
        json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
    log(f"🏁 {target.channel}/{target.model}: 无法测试（{err[:80]}）")
    return result


def _append_index(cfg: Config, target: Target, stamp: str, agg: Dict[str, Any],
                  run_dir: Path) -> None:
    idx_path = Path(cfg.run.output_root) / "index.json"
    rows = []
    if idx_path.exists():
        try:
            rows = json.loads(idx_path.read_text(encoding="utf-8"))
        except Exception:
            rows = []
    rows.append({
        "channel": target.channel, "model": target.model, "timestamp": stamp,
        "total": agg["total"], "verdict": agg["verdict"],
        "report": str(run_dir / f"seedance_quality_report_{target.channel}_{stamp}.html"),
    })
    idx_path.write_text(json.dumps(rows, ensure_ascii=False, indent=2), encoding="utf-8")


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="Seedance 渠道满血质检（通用）")
    ap.add_argument("--config", required=True, help="config 路径（yaml，models 列表可含多个目标）")
    ap.add_argument("--suite", choices=["quick", "full"], help="覆盖套件（默认取 config）")
    ap.add_argument("--save-baseline", action="store_true",
                    help="固化满血基线（自动校验连续两轮 ≥90；固化值写入 baselines/baselines.yaml，"
                         "人工抄进 config 的 baseline: 字段后生效，工具不自动回填 config）")
    ap.add_argument("--force-baseline", action="store_true",
                    help="--save-baseline 跳过『连续两轮 ≥90』校验（确认知情使用）")
    ap.add_argument("--demo", action="store_true", help="本地合成演练（不花额度）")
    ap.add_argument("--only", help="只测 models 列表中 model 名匹配此值的第一个目标")
    args = ap.parse_args(argv)

    try:
        cfg = load_config(args.config)
    except Exception as e:
        print(f"❌ 配置加载失败: {e}", file=sys.stderr)
        return 2

    demo = args.demo or all(t.api.type == "mock" for t in cfg.targets)
    suite = args.suite or cfg.run.suite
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
        targets = [t for t in cfg.targets if args.only in t.model] or cfg.targets[:1]

    if not demo:
        # 固化轮跳过混池重复（每目标仅 len(cases) 次）
        extra = 0 if save_baseline else 2 * (cfg.run.repeats - 1)
        total_gen = sum(len(cases) + extra for _ in targets)
        print(f"⚠️  即将对 {len(targets)} 个目标执行 {suite} 套件，"
              f"预计消耗约 {total_gen} 次生成额度。", flush=True)
        try:
            input("按回车继续（Ctrl+C 取消）…")
        except (KeyboardInterrupt, EOFError):
            print("已取消。")
            return 0

    overall = []
    for t in targets:
        try:
            r = run_target(cfg, t, cases, suite, save_baseline, demo,
                           force_baseline=args.force_baseline)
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
