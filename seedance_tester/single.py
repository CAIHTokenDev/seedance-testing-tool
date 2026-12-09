"""单用例执行入口：平台（Go 侧）逐用例起一个进程，而不是一次跑完整套件。

为什么不是一次跑完（`run.py --suite full`）：
  · 平台靠断点快照实现暂停/恢复。黑盒进程只能杀，恢复得从头重跑，白烧生成额度。
  · 逐用例起进程时，暂停在用例边界生效、恢复跳过已完成的用例。
  · 进度天然准确，不必解析 stdout 日志。
代价是每个进程多付一次解释器 + OpenCV 导入（约 0.5s）。full 套件 14 次生成要
20-40 分钟，这点开销占比 <2%，可以忽略。

用法：
    python -m seedance_tester.single --target-json '{...}' --case-json '{...}' \\
        --out-dir /tmp/xxx [--ffprobe /path] [--ffmpeg /path] [--cv2-threads 1]

    python -m seedance_tester.single --list-cases          # 枚举用例库（供平台冻结指纹）
    python -m seedance_tester.single --probe               # 自检：依赖是否齐备

约定（Go 侧按此对接）：
  · 结果写入 <out-dir>/result.json，成功失败都写；Go 读文件而不解析 stdout。
  · stdout 只打一行 `RESULT <path>`，其余进度信息走 stderr。
  · 退出码：0 成功 | 1 生成/分析失败 | 2 参数或配置错误 | 3 依赖缺失
"""
from __future__ import annotations

import argparse
import datetime as _dt
import json
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional

from . import analyzer, authenticity, billing, ensure_utf8_stdio, scorer
from .analyzer import ProbeError
from .client import ApiError, BaseClient, _is_hailuo, _map_hailuo_resolution, _map_minimax_resolution, make_client, upstream_task_id_from_raw
from .config import ApiConf, BaselineConf, RESOLUTIONS, VALID_API_TYPES, Target, VlmConf, _parse_aspect_ratio, ratio_dims

# 与 run.py 的 resolution_wh 同口径：分辨率只按目标配置，没有全局设置
_EXIT_OK, _EXIT_RUN, _EXIT_CONF, _EXIT_DEP = 0, 1, 2, 3


def log(msg: str) -> None:
    """进度一律走 stderr：stdout 留给机器读的那一行结果路径。"""
    print(f"[{_dt.datetime.now().strftime('%H:%M:%S')}] {msg}", file=sys.stderr, flush=True)


# ======================== 目标构造 ========================

def target_from_json(raw: str) -> Target:
    """把平台传来的目标 JSON 还原成 Target。

    字段与 config.yaml 的 models[] 一致，但 api_key 由平台在调用时刻注入明文
    （平台侧密钥是 AES-GCM 加密存储的，子进程只能收明文；临时目录由平台负责
    0600 权限与退出清理）。
    """
    try:
        d = json.loads(raw)
    except json.JSONDecodeError as e:
        raise ValueError(f"--target-json 不是合法 JSON: {e}") from e
    if not isinstance(d, dict):
        raise ValueError("--target-json 须为 JSON 对象")

    api_d = d.get("api") or {}
    api_type = str(api_d.get("type", "") or "").strip().lower()
    # 与 config.py 的 _parse_api 同口径归一化：别名都折回规范值
    if api_type in ("openai", "openai-video"):
        api_type = "openai_video"
    if api_type in ("minimax_video", "minimax-video", "minimax-h3"):
        api_type = "minimax"
    # 与 config._parse_api 同一份权威清单（VALID_API_TYPES）：硬编码副本曾在新协议
    # 上线时漏同步，导致平台传 qianfan 被这里拒收（2026-10-13）。
    valid = VALID_API_TYPES
    if api_type not in valid:
        raise ValueError(f"api.type 必填且须为 {' | '.join(valid)}（当前 {api_d.get('type')!r}）")

    api = ApiConf(
        type=api_type,
        channel_profile=str(api_d.get("channel_profile", "") or ""),
        protocol_profile=api_d.get("protocol_profile", {}),
        ark_access_key=api_d.get("ark_access_key", ""),
        ark_secret_key=api_d.get("ark_secret_key", ""),
        submit_path=str(api_d.get("submit_path", "") or ""),
        query_path=str(api_d.get("query_path", "") or ""),
        timeout_s=int(api_d.get("timeout_s", 60)),
        poll_interval_s=int(api_d.get("poll_interval_s", 5)),
        max_wait_s=int(api_d.get("max_wait_s", 900)),
    )

    base_url = str(d.get("base_url", "") or "").rstrip("/")
    model = str(d.get("model", "") or "")
    if api_type != "mock":
        if not base_url:
            raise ValueError("非 mock 目标缺少 base_url")
        if not model:
            raise ValueError("非 mock 目标缺少 model")
    else:
        base_url = base_url or "mock://local"
        model = model or "mock-seedance"

    res = d.get("resolution") or None
    if res not in (None, ""):
        res = str(res).strip().lower()
        if res not in RESOLUTIONS:
            raise ValueError(f"resolution 无效: {res!r}，可选 {' | '.join(RESOLUTIONS)}")
    else:
        res = None

    # 基线参照值：平台以「资源维度」持有（同一渠道固化一次供所有任务复用），
    # 传 '{}' 即未固化 → 用以下内置默认值（与 scorer.py 内置参考值等价）。
    # 不要传 null——下游 scorer._ratio 会把 None 当"有值"做除数。
    b = d.get("baseline") or {}
    bitrate_ref = b.get("bitrate_kbps_ref") if b.get("bitrate_kbps_ref") not in (None, "") else 8000.0
    sharpness_ref = b.get("sharpness_ref") if b.get("sharpness_ref") not in (None, "") else 500.0
    latency_ref = b.get("latency_p50_ref") if b.get("latency_p50_ref") not in (None, "") else None
    v = d.get("vlm") or {}
    return Target(
        channel=str(d.get("channel", "") or "ch"),
        base_url=base_url,
        model=model,
        api_key=str(d.get("api_key", "") or ""),
        group=str(d.get("group", "") or ""),
        api=api,
        baseline=BaselineConf(
            bitrate_kbps_ref=bitrate_ref,
            sharpness_ref=sharpness_ref,
            latency_p50_ref=(float(latency_ref) if latency_ref is not None else None),
        ),
        vlm=VlmConf(
            enabled=bool(v.get("enabled", False)),
            base_url=str(v.get("base_url", "") or ""),
            model=str(v.get("model", "") or ""),
            api_key=str(v.get("api_key", "") or ""),
        ),
        mock=d.get("mock") or {},
        resolution=res,
        aspect_ratio=_parse_aspect_ratio(d.get("aspect_ratio"), "target aspect_ratio"),
    )


def load_prompts(path: str) -> List[Dict[str, Any]]:
    p = Path(path)
    if not p.exists():
        raise FileNotFoundError(f"指纹用例库不存在: {p}")
    data = json.loads(p.read_text(encoding="utf-8"))
    if isinstance(data, dict):
        data = data.get("cases", [])
    if not data:
        raise ValueError("指纹用例库为空")
    return data


# ======================== 单用例执行 ========================

def run_case(client: BaseClient, target: Target, case: Dict[str, Any],
             out_dir: Path, save_video: bool, save_frames: bool,
             case_index: int, round_no: int) -> Dict[str, Any]:
    """提交一个用例、等出片、下载、实测、评分。返回结果 dict（不抛异常，失败也返回）。"""
    videos_dir = out_dir / "videos"
    frames_dir = out_dir / "frames"
    videos_dir.mkdir(parents=True, exist_ok=True)
    if save_frames:
        frames_dir.mkdir(parents=True, exist_ok=True)

    name = case.get("name", f"case{case_index}")
    # 分辨率覆盖口径与 run.py 一致：目标级 > 用例默认。覆盖时请求与兑现下限
    # （min_width/min_height）同步改写，时长/帧率下限不变。
    # 画幅比：目标级显式下发（平台默认 16:9）；非 16:9 时请求宽高与兑现下限
    # 同步换算（9:16 互换/1:1 取短边/4:3、21:9 保高度档缩放），审核口径才成立。
    ar = target.aspect_ratio or "16:9"
    if target.resolution:
        ow, oh = RESOLUTIONS[target.resolution]
        ow, oh = ratio_dims(ow, oh, ar)
        case = dict(case, resolution=target.resolution, min_width=ow, min_height=oh)
    elif ar != "16:9":
        case = dict(case, ratio=ar,
                    min_width=ratio_dims(case.get("min_width", 1920),
                                         case.get("min_height", 1080), ar)[0],
                    min_height=ratio_dims(case.get("min_width", 1920),
                                          case.get("min_height", 1080), ar)[1])

    req_w, req_h = ratio_dims(
        RESOLUTIONS.get(str(case.get("resolution", "1080p")).lower(), (1920, 1080))[0],
        RESOLUTIONS.get(str(case.get("resolution", "1080p")).lower(), (1920, 1080))[1], ar)
    req = {
        "resolution": case.get("resolution", "1080p"),
        "aspect_ratio": ar,
        "width": req_w, "height": req_h,
        "duration_s": case.get("duration_s", 10),
        "fps": case.get("fps", 24),
    }
    params = {"resolution": req["resolution"], "duration_s": req["duration_s"],
              "fps": req["fps"], "aspect_ratio": ar}

    out: Dict[str, Any] = {
        "ok": False, "case": name, "index": case_index, "round": round_no,
        "prompt": case.get("prompt", ""), "request": req, "error": None,
        "task_id": None, "upstream_task_id": None, "video": None, "frames": [], "meta": None,
        "params_score": None, "capability_score": None, "quality_score": None,
        "score": None, "latency_s": None,
        "usage_tokens": None, "expected_tokens": None, "token_ratio": None,
        "token_verdict": "unknown", "anomalies": [],
        "authenticity": None,
        # 渠道响应头快照（剥 Set-Cookie、值截断）：提交与完成两个节点各留一份，
        # 供网关/渠道对账（trace、请求 ID、限流头）。download 不经过钩子不覆盖。
        "resp_headers_submit": None, "resp_headers_completion": None,
    }

    try:
        log(f"提交用例「{name}」（{req['resolution']}/{req['duration_s']}s/{req['fps']}fps）…")
        sub = client.submit(case.get("prompt", ""), params)
        out["resp_headers_submit"] = client.last_resp_headers
        out["task_id"] = sub.task_id
        url, elapsed, raw = client.wait_for_video(sub.task_id, log=log)
        out["resp_headers_completion"] = client.last_resp_headers
        # 上游厂商官方任务号（service-inference 系在轮询响应 metadata.id 透传火山
        # cgt- 号），用于与渠道/上游对账；直连协议无 metadata 时为空。
        out["upstream_task_id"] = upstream_task_id_from_raw(raw)
        if out["upstream_task_id"]:
            log(f"上游任务号: {out['upstream_task_id']}")
        log(f"出片 {elapsed:.0f}s，下载中…")
        data = client.download(url)

        vname = f"{case_index:02d}_{name}_r{round_no}.mp4"
        if save_video:
            (videos_dir / vname).write_bytes(data)
            vpath = videos_dir / vname
        else:
            # 不留物证时也要能分析：落临时文件，分析完即删
            vpath = videos_dir / f".{vname}.tmp"
            vpath.write_bytes(data)

        fdir = str(frames_dir / f"{case_index:02d}_{name}_r{round_no}") if save_frames else None
        try:
            meta = analyzer.analyze_video(str(vpath), frames_dir=fdir,
                                          frame_prefix=f"{case_index:02d}_{name}_r{round_no}")
            # 掺水检测（单用例侧信号）：任务 ID 格式 / 期望音轨 / 黑屏冻结比 /
            # C2PA 溯源对账 / 帧率真实性 / 官方尺寸表。跨用例聚合（同渠道任务 ID
            # 去重、视频复读两两比对）在平台侧做——single.py 是逐用例调用的，
            # 没有全跑视角。指纹/C2PA 失败不影响质检主流程。
            fp: Dict[str, Any] = {}
            try:
                fp = analyzer.video_fingerprint(str(vpath))
            except Exception as fp_err:  # noqa: BLE001
                log(f"视频指纹计算失败（不影响评分）: {fp_err}")
            c2pa = authenticity.c2pa_scan(data)
            c2pa_mis = authenticity.c2pa_mismatch(target.model, c2pa.get("model_name"))
            # 尺寸断言用映射后的官方档位：适配器把请求档位换算成模型官方枚举时
            # （minimax H3 系 720p/1080p→768p/2k、openai_video 的 Hailuo 系
            # 720p→768p），照请求档位断言会把官方出片误报成"后处理放大/裁切"
            size_tier = req.get("resolution")
            if target.api.type == "minimax":
                size_tier = _map_minimax_resolution(target.model, size_tier)
            elif target.api.type == "openai_video" and _is_hailuo(target.model):
                size_tier = _map_hailuo_resolution(size_tier)
            auth = {
                "task_id_format": authenticity.task_id_issue(target.api.type, sub.task_id),
                "missing_audio": authenticity.audio_issue(target.api.type, meta.get("audio_streams")),
                "stale_frames": authenticity.stale_frames_issue(fp) if fp else None,
                "fps_overdrive": authenticity.fps_issue(target.api.type, req.get("fps"), meta.get("fps")),
                "nonstandard_size": authenticity.size_issue(
                    target.api.type, size_tier, meta.get("width"), meta.get("height")),
                "c2pa": {"present": bool(c2pa.get("present")),
                         "model_name": c2pa.get("model_name"),
                         "mismatch": c2pa_mis},
                "video_fingerprint": fp or None,
            }
            out["authenticity"] = auth
            for kind, issue in (("task_id_format", auth["task_id_format"]),
                                ("missing_audio_track", auth["missing_audio"]),
                                ("stale_frames", auth["stale_frames"]),
                                ("fps_overdrive", auth["fps_overdrive"]),
                                ("nonstandard_size", auth["nonstandard_size"])):
                if issue:
                    out["anomalies"].append({
                        "kind": kind,
                        "request": f"{req['resolution']}/{req['duration_s']}s/{req['fps']}fps",
                        "actual": issue,
                        "issue": issue,
                    })
            if c2pa_mis:
                out["anomalies"].append({
                    "kind": "c2pa_model_mismatch",
                    "request": target.model,
                    "actual": f"C2PA model_name={c2pa.get('model_name')}",
                    "issue": c2pa_mis,
                })
        finally:
            if not save_video:
                vpath.unlink(missing_ok=True)

        p = scorer.score_params(meta, req)
        cap = scorer.score_capability(meta, case)
        q = scorer.score_quality(meta, meta.get("quality", {}),
                                 target.baseline.bitrate_kbps_ref,
                                 target.baseline.sharpness_ref)
        per_score = round(0.5 * cap["score"] + 0.3 * p["score"] + 0.2 * q["score"], 1)

        # token 计费核对：必测项，但不计入五维分数——计费作弊与画质参水分开呈现
        ta = billing.audit((raw or {}).get("usage"), meta.get("width"),
                           meta.get("height"), meta.get("fps"), meta.get("duration_s"))

        frames_rel: List[str] = []
        if fdir:
            fp = Path(fdir)
            if fp.exists():
                frames_rel = sorted(f"{fp.name}/{f.name}" for f in fp.glob("*.jpg"))

        out.update(
            ok=True, latency_s=round(elapsed, 1), meta=meta,
            params_score=p, capability_score=cap, quality_score=q, score=per_score,
            video=vname if save_video else None, frames=frames_rel,
            usage_tokens=ta["reported_tokens"], expected_tokens=ta["expected_tokens"],
            token_ratio=ta["ratio"], token_verdict=ta["verdict"],
        )
        if ta["verdict"] == "inflated":
            out["anomalies"].append({
                "kind": "token_inflated",
                "request": f"{req['resolution']}/{req['duration_s']}s/{req['fps']}fps",
                "actual": f"上报 {ta['reported_tokens']:,} tokens（推算 {ta['expected_tokens']:,}）",
                "issue": f"token 明显虚增 +{(ta['ratio'] - 1) * 100:.0f}%（比值 {ta['ratio']:.2f}）",
            })

        # 参数兑现异常：逐项对照请求值与实测值，固定证据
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
            out["anomalies"].append({
                "kind": "param_shortfall",
                "request": f"{req['resolution']}/{req['duration_s']}s/{req['fps']}fps",
                "actual": (f"{meta.get('width')}×{meta.get('height')}/"
                           f"{meta.get('duration_s')}s/{meta.get('fps')}fps/"
                           f"{meta.get('bitrate_kbps')}kbps"),
                "issue": "；".join(issues),
            })
        log(f"完成：{meta.get('width')}×{meta.get('height')} {meta.get('duration_s')}s "
            f"{meta.get('fps')}fps {meta.get('bitrate_kbps')}kbps 得分 {per_score}")

    except (ApiError, ProbeError) as e:
        out["error"] = str(e)
        log(f"失败: {e}")
    except Exception as e:  # noqa: BLE001 — 子进程要把任何异常转成结构化结果，不能裸崩
        out["error"] = f"{type(e).__name__}: {e}"
        log(f"异常: {e}")
    if getattr(client, "last_request", None) is not None:
        out["wire_request"] = client.last_request  # 实际 URL/请求体；不含鉴权头或密钥。
    return out


# ======================== CLI ========================

def _write_result(out_dir: Path, result: Dict[str, Any]) -> Path:
    p = out_dir / "result.json"
    p.write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
    return p


def main(argv: Optional[List[str]] = None) -> int:
    ensure_utf8_stdio()
    ap = argparse.ArgumentParser(description="Seedance 单用例执行（平台逐用例调用）")
    ap.add_argument("--target-json", help="目标配置 JSON（见 target_from_json）")
    ap.add_argument("--case-json", help="单个用例 JSON（取自 prompts.json 的一条）")
    ap.add_argument("--case-index", type=int, help="用例序号（写入产物文件名，用于回溯）")
    ap.add_argument("--round", type=int, default=1, help="第几轮（基线固化重跑时递增）")
    ap.add_argument("--out-dir", help="产物与 result.json 的输出目录")
    ap.add_argument("--prompts", default="prompts.json", help="指纹用例库路径（--list-cases 用）")
    ap.add_argument("--no-save-video", action="store_true", help="不保留视频原件（只做分析）")
    ap.add_argument("--no-save-frames", action="store_true", help="不保留抽帧图")
    # 外部二进制与线程数：平台侧做成配置项下发（弱服务器必须限制 OpenCV 线程数）
    ap.add_argument("--ffprobe", default=None, help="ffprobe 绝对路径；留空自动探测")
    ap.add_argument("--ffmpeg", default=None, help="ffmpeg 绝对路径；留空自动探测")
    ap.add_argument("--cv2-threads", type=int, default=0, help="OpenCV 线程数，0=不限制")
    ap.add_argument("--list-cases", action="store_true", help="枚举用例库并退出（供平台冻结指纹）")
    ap.add_argument("--probe", action="store_true", help="自检依赖并退出")
    args = ap.parse_args(argv)

    # 先应用运行时配置，再走任何需要 cv2/ffprobe 的分支
    analyzer.configure(ffprobe=args.ffprobe, ffmpeg=args.ffmpeg,
                       cv2_threads=args.cv2_threads)

    if args.probe:
        exe = analyzer._find_ffprobe()
        import cv2
        print(json.dumps({
            "ok": bool(exe),
            "ffprobe": exe or None,
            "ffmpeg": analyzer.FFMPEG_PATH or None,
            "cv2_threads": cv2.getNumThreads(),
            "cv2_version": cv2.__version__,
        }, ensure_ascii=False))
        return _EXIT_OK if exe else _EXIT_DEP

    if args.list_cases:
        try:
            cases = load_prompts(args.prompts)
        except Exception as e:  # noqa: BLE001
            print(f"用例库加载失败: {e}", file=sys.stderr)
            return _EXIT_CONF
        print(json.dumps({"cases": cases}, ensure_ascii=False))
        return _EXIT_OK

    if not args.target_json or not args.case_json or not args.out_dir:
        print("缺少 --target-json / --case-json / --out-dir", file=sys.stderr)
        return _EXIT_CONF

    out_dir = Path(args.out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)

    try:
        target = target_from_json(args.target_json)
        case = json.loads(args.case_json)
        if not isinstance(case, dict):
            raise ValueError("--case-json 须为 JSON 对象")
    except (ValueError, json.JSONDecodeError) as e:
        _write_result(out_dir, {"ok": False, "error": f"参数错误: {e}"})
        print(f"参数错误: {e}", file=sys.stderr)
        return _EXIT_CONF

    # 真实渠道必须有 ffprobe：OpenCV 兜底拿不到码率，质量维度会失真
    if target.api.type != "mock" and not analyzer._find_ffprobe():
        _write_result(out_dir, {"ok": False, "error": analyzer.FFPROBE_HINT})
        print(analyzer.FFPROBE_HINT, file=sys.stderr)
        return _EXIT_DEP

    try:
        client = make_client(target)
    except ValueError as e:
        _write_result(out_dir, {"ok": False, "error": f"配置错误: {e}"})
        print(f"配置错误: {e}", file=sys.stderr)
        return _EXIT_CONF

    log(f"目标 {target.channel}/{target.model}（协议 {target.api.type}）")
    result = run_case(client, target, case,
                      out_dir=out_dir,
                      save_video=not args.no_save_video,
                      save_frames=not args.no_save_frames,
                      case_index=args.case_index if args.case_index is not None else 0,
                      round_no=args.round)
    p = _write_result(out_dir, result)
    print(f"RESULT {p}")
    return _EXIT_OK if result.get("ok") else _EXIT_RUN


if __name__ == "__main__":
    sys.exit(main())
