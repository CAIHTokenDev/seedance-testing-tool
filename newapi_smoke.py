"""New API 网关冒烟脚本：验 key → 列模型 → 自动适配协议 → 单发 → ffprobe 实测。

拿到渠道 key 后第一步，约 5-10 分钟：
    python newapi_smoke.py --config configs/quality-check/caih.yaml
    python newapi_smoke.py --config configs/quality-check/caih.yaml --model doubao-seedance-2-5-260628
    python newapi_smoke.py --base-url https://token.caih.com/v1 --key sk-xxx --model xxx

协议自动适配：
  - --base-url 直连且未指定 --api-type 时默认 auto，按候选顺序提交真实任务探测
    （404 换下一个、不耗额度，命中那条才生成，全程至多 1 次生成）
  - 用 --config 时按 config 的 api.type 提交；若 404 自动回退尝试其余候选
    （ark-lytokens 除外：专用协议不自动回退，也不参与自动探测）
  - --api-type auto 强制探测；--api-type ark|openai_video|mock 指定首选协议
  - --api-type ark-lytokens 使用 lytokens 专用 Ark 协议（仅 JSON 携参，不发 fps）
  - 命中后打印应回填 config 的 api.type / submit_path（全量质检要求显式固化）

冒烟产出：
  1. key 是否有效、模型是否在列
  2. 实际可用的协议类型与提交路径（+ config 固化建议）
  3. 单发 1080p/5s 的实测参数是否足额（不足额直接固定证据，无需全量）
  4. token 计费核对（必测项）：网关上报用量 vs 按实测视频推算值，虚增直接固定证据
  5. 渠道自报参数上限（如 400 "resolution must be 720p"）→ 打印上限 + 摸底命令
     （--resolution 720p 可继续摸底该上限下的时长/帧率/码率）
"""
from __future__ import annotations

import argparse
import datetime as _dt
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))

from seedance_tester import billing, ensure_utf8_stdio  # noqa: E402
from seedance_tester.analyzer import probe_metadata, ProbeError  # noqa: E402
from seedance_tester.client import (ApiError, detect_client,  # noqa: E402
                                    make_client)
from seedance_tester.config import (RESOLUTIONS, Target, ApiConf,  # noqa: E402
                                    load_config)

SMOKE_PROMPT = (
    "一颗红苹果放在木桌上，摄影棚灯光，镜头缓慢环绕，果皮纹理与高光细节清晰"
)

RES_DIMS = RESOLUTIONS  # 分辨率可选值与宽高（与全量质检共用一张表）


def _resolution_cap(e: ApiError, requested: str) -> str:
    """400 且报文提及 resolution → 渠道自报的分辨率上限（如 '720p'），否则 ''。"""
    if e.status != 400 or "resolution" not in str(e).lower():
        return ""
    found = sorted((r for r in RES_DIMS if r in str(e).lower() and r != requested),
                   key=lambda r: RES_DIMS[r][1])
    return found[-1] if found else ""


def _retry_cmd(args) -> str:
    """按本轮参数重建冒烟命令（key 不回显，走环境变量/config）。"""
    parts = ["python", "newapi_smoke.py"]
    if args.config:
        parts += ["--config", args.config]
    if args.base_url:
        parts += ["--base-url", args.base_url]
    if args.model:
        parts += ["--model", args.model]
    if args.api_type:
        parts += ["--api-type", args.api_type]
    return " ".join(parts)


def log(msg: str) -> None:
    print(f"[{_dt.datetime.now().strftime('%H:%M:%S')}] {msg}", flush=True)


def _print_fix_advice(ctype: str, cpath: str) -> None:
    """打印应回填 config 的 api 段写法（全量质检要求显式固化）。"""
    print("💡 请把命中的协议固化进 config（对应渠道条目的 api: 段）：")
    if ctype in ("ark", "ark-lytokens"):
        print(f"      type: {ctype}           # submit_path 留空用默认")
    elif ctype == "minimax":
        print("      type: minimax           # submit_path 留空用默认 (/v2/video_generation)")
    elif cpath == "/videos":
        print("      type: openai_video")
        print("      submit_path: /videos")
    else:
        print("      type: openai_video        # submit_path 留空用默认")


def list_models(base_url: str, api_key: str) -> list:
    import requests
    r = requests.get(base_url.rstrip("/") + "/models",
                     headers={"Authorization": f"Bearer {api_key}"}, timeout=30)
    if r.status_code != 200:
        raise ApiError(f"GET /models 失败 HTTP {r.status_code}: {r.text[:200]}", r.status_code, r.text[:300])
    data = r.json()
    items = data.get("data") or data.get("models") or []
    return [m.get("id") if isinstance(m, dict) else str(m) for m in items]


def main(argv=None) -> int:
    ensure_utf8_stdio()
    ap = argparse.ArgumentParser(description="New API 网关视频协议冒烟")
    ap.add_argument("--config", help="config 路径（取 models[0] 或 --model 匹配项）")
    ap.add_argument("--base-url", help="覆盖：网关地址（如 https://token.caih.com/v1）")
    ap.add_argument("--key", help="覆盖：API key（也可用环境变量 SEEDANCE_API_KEY）")
    ap.add_argument("--model", help="覆盖/筛选：模型名")
    ap.add_argument("--api-type", choices=["auto", "ark", "ark-lytokens", "openai_video", "minimax", "mock"],
                    help="协议类型：默认取 config 的 api.type；--base-url 直连默认 auto（自动适配）")
    ap.add_argument("--resolution", choices=list(RES_DIMS),
                    help="单发请求分辨率；默认取 config 的 resolution（目标级 > run 段），"
                         "都没配置为 1080p。渠道拒绝时按其自报上限填 720p/480p 摸底")
    ap.add_argument("--skip-submit", action="store_true", help="只验 key+列模型，不实际生成")
    args = ap.parse_args(argv)

    # ---- 组装目标 ----
    target = None
    cfg = None
    if args.config:
        try:
            cfg = load_config(args.config)
        except Exception as e:
            print(f"❌ 配置加载失败: {e}", file=sys.stderr)
            return 2
        cand = cfg.targets
        if args.model:
            cand = [t for t in cfg.targets if args.model in t.model or args.model == t.channel]
        target = cand[0] if cand else None
    if target is None and not (args.base_url and (args.key or args.model)):
        print("用法：--config <yaml> 或 --base-url ... --key ... [--model ...] "
              "[--api-type auto|ark|ark-lytokens|openai_video|mock]", file=sys.stderr)
        return 2

    api_key = args.key or os.environ.get("SEEDANCE_API_KEY", "") or (target.api_key if target else "")
    model = args.model or (target.model if target else "")
    api_type = args.api_type or (target.api.type if target else "auto")
    base_url = args.base_url or (target.base_url if target else "")

    if target is not None:
        if base_url:
            target.base_url = base_url.rstrip("/")
        if api_key:
            target.api_key = api_key
        if model:
            target.model = model
        target.api.type = api_type
    else:
        target = Target(channel="smoke", base_url=base_url.rstrip("/"),
                        model=model, api_key=api_key, api=ApiConf(type=api_type))
    auto = target.api.type == "auto"

    # 分辨率优先级：--resolution CLI > config 目标级 > 默认 1080p
    res = (args.resolution
           or (target.resolution if target else None)
           or "1080p")

    if target.api.type != "mock":
        if not target.base_url:
            print("❌ 缺少 base_url", file=sys.stderr)
            return 2
        if not api_key:
            print("❌ 缺少 api_key（--key 或环境变量 SEEDANCE_API_KEY 或 config）", file=sys.stderr)
            return 2

    print(f"目标网关: {target.base_url}")
    print(f"模型: {target.model or '(待从 /models 中确认)'}")
    print(f"协议类型: {target.api.type}{'（自动适配）' if auto else ''}")
    print(f"测试分辨率: {res}")
    print()

    if args.skip_submit:
        print("（--skip-submit：跳过生成，未验证协议可用性）")
        return 0

    # ---- 1) 验 key + 列模型（先于任何提交，坏 key 不浪费探测）----
    if target.api.type != "mock":
        log("步骤 1/3: 验证 key 并列出可用模型…")
        try:
            models = list_models(target.base_url, target.api_key)
        except ApiError as e:
            print(f"❌ key 无效或 /models 不可用: {e}", file=sys.stderr)
            print("   请检查 key 是否正确、是否开通该模型分组权限。", file=sys.stderr)
            return 3
        except Exception as e:
            print(f"❌ 无法连接网关 {target.base_url}: {e}", file=sys.stderr)
            return 3
        print(f"✅ key 有效，共 {len(models)} 个模型。与目标相关的模型：")
        for m in models:
            mark = "  <== 目标" if target.model and target.model == m else ""
            seed = "  <== 含 seedance" if "seedance" in m.lower() else ""
            print(f"   - {m}{mark}{seed}")
        if target.model and target.model not in models:
            print(f"⚠️  配置的模型 {target.model} 不在 /models 列表中！")
            print("   请从上面列表选择确切名称回填 config。")
            if not models:
                return 3
            sugg = [m for m in models if "seedance" in m.lower()]
            if sugg:
                print(f"   建议: {sugg[0]}")
                target.model = sugg[0]
            else:
                print("   未发现 seedance 模型，请人工确认渠道是否提供。")
                return 3
        print()
    else:
        print("（mock 模式：跳过 key 验证与列模型）")

    # ---- 2) 单发生成（协议自动适配在此发生）----
    log(f"步骤 2/3: 单发任务（{res} / 5s / 24fps）并等待出片…")
    params = {"resolution": res, "duration_s": 5, "fps": 24}
    if target.api.type == "ark-lytokens":
        log("ark-lytokens：仅发送 JSON 参数，不发送 fps 或追加参数后缀；24fps 为评估期望值，仍以实测核验。")
    client = None
    sub = None
    try:
        if auto:
            print("（协议未指定，自动适配：以真实提交探测候选路径，404 不耗额度，至多 1 次生成）")
            ctype, cpath, client, sub = detect_client(target, SMOKE_PROMPT, params, log=log)
            target.api.type = ctype
            print(f"✅ 协议自动适配命中: {ctype} → POST {cpath}")
            _print_fix_advice(ctype, cpath)
        else:
            client = make_client(target)
            if target.api.type != "mock":
                log(f"提交路径: {client.submit_path}")
            sub = client.submit(SMOKE_PROMPT, params)
    except ValueError as e:
        print(f"❌ {e}", file=sys.stderr)
        return 2
    except ApiError as e:
        # 渠道自报分辨率上限（如 400 "resolution must be 720p"）→ 打印上限与摸底命令
        cap = _resolution_cap(e, res)
        if cap:
            print(f"⛔ 渠道拒绝 {res} 请求（分辨率上限 {cap}）: {e}")
            print(f"   摸底其余参数可用: {_retry_cmd(args)} --resolution {cap}")
            return 1
        # 普通协议 404 → 自动回退；lytokens 专用报文不自动换回通用协议
        if (not auto and e.status == 404 and target.api.type not in ("mock", "ark-lytokens", "channel")
                and client is not None and hasattr(client, "submit_url")):
            log(f"⚠️  配置的 {target.api.type} 提交路径 404，自动尝试其余候选协议…")
            try:
                ctype, cpath, client, sub = detect_client(
                    target, SMOKE_PROMPT, params, log=log,
                    skip_urls={client.submit_url()})
            except ApiError as e2:
                print(f"❌ 生成失败: {e}", file=sys.stderr)
                print(f"   其余候选也未能命中: {e2}", file=sys.stderr)
                return 4
            target.api.type = ctype
            print(f"✅ 回退命中: {ctype} → POST {cpath}（config 原填法有误，请按下面固化）")
            _print_fix_advice(ctype, cpath)
        else:
            print(f"❌ 生成失败: {e}", file=sys.stderr)
            return 4
    except Exception as e:
        print(f"❌ 无法连接网关或生成失败: {e}", file=sys.stderr)
        return 4
    log(f"任务已提交: {sub.task_id}")
    url, elapsed, _raw = client.wait_for_video(sub.task_id, log=log)
    log(f"出片完成，耗时 {elapsed:.0f}s，下载中…")
    data = client.download(url)
    out = Path("output") / "smoke"
    out.mkdir(parents=True, exist_ok=True)
    vpath = out / f"smoke_{_dt.datetime.now().strftime('%Y%m%d_%H%M%S')}.mp4"
    vpath.write_bytes(data)
    log(f"已保存: {vpath} ({len(data)/1024/1024:.1f} MB)")
    print()

    # ---- 4) ffprobe 实测 ----
    log("步骤 3/3: ffprobe 实测回传视频…")
    try:
        meta = probe_metadata(str(vpath))
    except ProbeError as e:
        print(f"⚠️  无法分析（{e}）")
        return 5
    if meta.get("probe_source") == "opencv-fallback":
        print("    ⚠️  未找到 ffprobe，当前为 OpenCV 兜底（码率为估算、无编码信息）。")
        print("        已装过 ffmpeg 的话，重开终端/VSCode 后重测（老终端 PATH 不含新装的 ffmpeg）；")
        print("        没装则：winget install ffmpeg")
    req_w, req_h = RES_DIMS[res]
    print(f"    分辨率: {meta['width']}×{meta['height']}   （请求 {req_w}×{req_h}）")
    print(f"    时长:   {meta['duration_s']}s        （请求 5s）")
    fps_ref = "评估期望 24fps，未发送 fps 参数" if target.api.type == "ark-lytokens" else "请求 24fps"
    print(f"    帧率:   {meta['fps']}fps        （{fps_ref}）")
    print(f"    码率:   {meta['bitrate_kbps']} kbps")
    print(f"    编码:   {meta['codec']} / {meta['pix_fmt']}")

    # token 计费核对（必测项）：上报用量 vs 实测推算
    ta = billing.audit((_raw or {}).get("usage"), meta.get("width"),
                       meta.get("height"), meta.get("fps"), meta.get("duration_s"))
    token_bad = ta["verdict"] == "inflated"
    if ta["verdict"] == "unknown":
        print(f"    token计费: {ta['note']}")
    else:
        mark = {"ok": "✅", "suspect": "⚠️", "inflated": "⛔"}.get(ta["verdict"], "")
        extra = "（疑似虚增，建议复跑取均值）" if ta["verdict"] == "suspect" else ""
        print(f"    token计费: 上报 {ta['reported_tokens']:,} / 推算 {ta['expected_tokens']:,}"
              f"（比值 {ta['ratio']:.2f}）{mark}{extra}")
    print()

    issues = []
    if meta["width"] and meta["width"] < req_w * 0.97:
        issues.append(f"宽度 {meta['width']} < {req_w}（降分辨率）")
    if meta["height"] and meta["height"] < req_h * 0.97:
        issues.append(f"高度 {meta['height']} < {req_h}（降分辨率）")
    if meta["duration_s"] and meta["duration_s"] < 5 * 0.9:
        issues.append(f"时长 {meta['duration_s']}s < 5s（砍时长）")
    if meta["fps"] and meta["fps"] < 24 * 0.9:
        issues.append(f"帧率 {meta['fps']} < 24（降帧率）")

    if issues:
        print("❌ 单发即不足额，固定证据（无需继续全量）：")
        for i in issues:
            print(f"   - {i}")
        print(f"   物证: {vpath}")
        return 1
    if token_bad:
        print("⛔ token 明显虚增，固定证据（用于商务对质）：")
        print(f"   上报 {ta['reported_tokens']:,} tokens vs 实测推算 {ta['expected_tokens']:,}"
              f"（+{(ta['ratio'] - 1) * 100:.0f}%，比值 {ta['ratio']:.2f}）")
        print(f"   推算口径: ⌈宽×高/1024⌉ × 帧率 × 时长（Seedance 计费口径）")
        print(f"   物证: {vpath} + 任务状态报文")
        return 1
    if res != "1080p":
        print(f"✅ 相对 {res} 请求参数足额（时长/帧率/码率兑现正常）。")
        print(f"   注: 当前测试分辨率 {res}；全量质检默认按 1080p 用例跑，"
              f"要按 {res} 跑全量请在 config 对应目标设 resolution: {res}"
              "，否则 1080p 用例会在提交阶段被拒（不耗额度）。")
    else:
        print("✅ 单发参数足额，协议配置正确。可继续全量质检：")
        print(f"   python -m seedance_tester.run --config <你的config> --suite full")
    return 0


if __name__ == "__main__":
    sys.exit(main())
