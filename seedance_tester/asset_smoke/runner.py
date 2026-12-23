"""素材库冒烟编排：argparse → 12 步执行 → 报告归档 → 退出码。

失败语义（2026-10-20 起为「失败不中止」）：某步失败只记录该步 FAIL，依赖它的
后续步骤记 SKIP（注明前置原因），自包含步骤（如隔离删除两步）照常执行——
一次运行暴露所有独立问题，而不是第一处失败就把整条链拉倒。SKIP 不计入失败。

退出码约定（与 ``newapi_smoke.py`` 保持同一风格）：
  0  全部通过（SKIP 不计失败）
  1  有步骤失败（异常已打印，报告仍会写出）
  2  配置或用法错误（缺 key、配置文件读不了等）
"""
from __future__ import annotations

import argparse
import datetime as _dt
import os
import random
import string
import sys
import time
from pathlib import Path
from typing import Any, Dict

from .. import ensure_utf8_stdio
from .asset_client import AssetClient
from .base_client import AssetApiError, ExchangeRecorder
from .handle_client import HandleClient
from .multipart_client import MultipartAssetClient
from .logger import SmokeLogger
from .reporter import SmokeReporter, file_sha256
from .protocols import (DEFAULT_REFERENCE_IMAGE, PROFILE_FIELDS, PROTOCOL_NAMES,
                        effective_protocol, get_protocol, protocol_catalog,
                        valid_base_url, validate_profile)
from .video_client import upstream_task_id
from .settings import Settings
from ..protocol_assets import AssetCapabilities, ResourceLedger
from ..protocol_urls import profile_base, validate_sora_compat_base
from ..protocol_plugins import HeaderValueError
from .video_client import VideoClient, make_video_client

EXIT_OK = 0
EXIT_FAILED = 1
EXIT_CONFIG = 2

METHODOLOGY_VERSION = "asset-library-action-v1"
# 句柄族（handle_rest）lite 模板的方法版本：素材面只有上传+查询、无删除端点
METHODOLOGY_HANDLE = "handle-rest-asset-v1"
# 直出族（direct）lite 模板的方法版本：无素材面，纯文本提交直出（火山官方直连）
METHODOLOGY_DIRECT = "direct-video-v1"
# multipart 文件直传族（multipart_file，Sand AI）lite 模板：传文件拿 id → 引用出片
METHODOLOGY_MULTIPART = "multipart-asset-v1"

# 步骤元数据：case_id / group / note 与 ``retained_assets.json`` 的 details 对应
STEPS = {
    1: ("create-asset-group", "group", "CreateAssetGroup：创建持久保留素材组"),
    2: ("list-asset-groups", "group", "ListAssetGroups：按 GroupId 过滤能查到该组"),
    3: ("get-asset-group", "group", "GetAssetGroup：详情 Id 一致"),
    4: ("update-asset-group", "group", "UpdateAssetGroup：描述回显"),
    5: ("create-asset", "asset", "CreateAsset：创建素材并返回 asset- 前缀 ID"),
    6: ("get-asset", "asset", "GetAsset：轮询至 Active 后核验属性"),
    7: ("list-assets", "asset", "ListAssets：素材组内可见"),
    8: ("update-asset", "asset", "UpdateAsset：名称回显"),
    9: ("submit-video", "video", "以 asset://<asset_id> 提交视频生成"),
    10: ("download-video", "video", "轮询出片并下载到本地"),
    11: ("delete-asset-isolated", "delete", "DeleteAsset：仅在临时素材上验证"),
    12: ("delete-asset-group-isolated", "delete", "DeleteAssetGroup：仅在临时素材组上验证"),
    13: ("create-face-asset", "asset", "CreateAsset：上传虚拟人脸测试图（可选段，需配置 face_image_url）"),
    14: ("face-render-download", "video", "虚拟人脸参考出片：轮询 Active → asset:// 提交 → 出片下载（可选段）"),
}

# 句柄族 lite 模板（asset_family=handle_rest，如 seedance-max）：素材面只有
# 上传 + 查询两个动作，出片走统一格式 /v2 接口；无隔离删除步骤——句柄 7 天
# 自过期、素材接口不计费，"跑完不留痕"由自过期兜底。
STEPS_LITE = {
    1: ("upload-asset", "asset", "UploadAsset：上传素材并返回 mva- 前缀句柄"),
    2: ("get-asset-active", "asset", "GetAsset：轮询句柄至 Active 后核验属性"),
    3: ("submit-video", "video", "以 asset://<handle_id> 提交视频生成"),
    4: ("download-video", "video", "轮询出片并下载到本地"),
    5: ("upload-face-asset", "asset", "UploadAsset：上传虚拟人脸测试图（可选段，需配置 face_image_url）"),
    6: ("face-render-download", "video", "虚拟人脸参考出片：Active → asset:// 提交 → 出片下载（可选段）"),
}

# 直出族 lite 模板（asset_family=direct，火山官方直连）：无素材面——官方素材库
# API（ark.cn-beijing.volcengineapi.com 的 Action 系）仅支持 Access Key 签名
# 鉴权，与视频生成的 API Key（Bearer）是两套，直出冒烟不触素材面，纯文本
# content 提交；出片链路与句柄族同一套轮询/下载。
#
# 步骤 3 是**参考图可选段**（需配置 reference_image_url）：不依赖素材库，走
# content[].image_url + role=reference_image 的公网直链形态。存在的理由：
# 部分渠道（如 magi-doubao）文档只承诺外链与 asset:// 引用、不公开上传端点，
# 素材库整条链路测不了，但"参考图是否被正确解析"这个报文层能力仍可验证——
# 假 URL 应报错、合法 URL 应出片，能区分"报文里 role/字段摆错了"与"渠道不支
# 持参考图"。未配置时该步 SKIP（与其他族的人脸段同款语义）。
STEPS_DIRECT = {
    1: ("submit-video", "video", "纯文本 content 提交视频生成（直出，无素材引用）"),
    2: ("download-video", "video", "轮询出片并下载到本地"),
    3: ("reference-image-render", "video",
        "参考图出片：content[].image_url + role=reference_image 提交（可选段，默认使用内置测试图，置 off 关闭）"),
}

# multipart 文件直传族 lite 模板（asset_family=multipart_file，Sand AI 一类）：
# 素材面只有 multipart 上传（拿数字 id），没有组/列表/更新/删除端点，也没有
# Processing→Active 状态机（上传即可引用）。故模板 3 步：上传 → asset:// 出片
# → 下载；可选人脸段 +2 步。
STEPS_MULTIPART = {
    1: ("upload-asset", "asset", "UploadAsset：multipart 上传本地测试图并返回素材 id"),
    # 引用形态按报文族走：sandai（方舟兼容）用 content[].image_url.url=asset://id，
    # sandai-native 用 parts[].image.assetId=<十进制 id>——故此处不写死 asset://。
    2: ("submit-video", "video", "引用已上传素材提交视频生成"),
    3: ("download-video", "video", "轮询出片并下载到本地"),
    4: ("upload-face-asset", "asset", "UploadAsset：multipart 上传虚拟人脸测试图（可选段，需配置 face_image_url）"),
    5: ("face-render-download", "video", "虚拟人脸参考出片：上传 → 引用提交 → 出片下载（可选段）"),
}


def _parse_args(argv=None) -> argparse.Namespace:
    ap = argparse.ArgumentParser(description="素材库/句柄族与视频生成冒烟测试（Ark Action 族 12 步、句柄族 4 步，按协议自动选模板）")
    ap.add_argument("--config", help="YAML 配置路径，默认 configs/asset-smoke/asset-smoke.yaml")
    ap.add_argument("--no-config", action="store_true", help="不加载本地 YAML；平台调用时使用，避免混入独立 CLI 配置")
    ap.add_argument("--list-protocols", action="store_true", help="输出协议目录 JSON，不读取配置、不请求渠道")
    ap.add_argument("--dry-run", action="store_true", help="校验配置并输出脱敏执行计划，不请求渠道、不创建产物")
    ap.add_argument("--api-key", help="覆盖配置中的 API Key（也可用环境变量 SEEDANCE_API_KEY）")
    ap.add_argument("--base-url", help="覆盖配置中的服务根地址")
    ap.add_argument("--task-tag", help="覆盖任务标识（支持中文，用于产物目录名）")
    ap.add_argument("--model", help="覆盖视频生成模型")
    ap.add_argument("--protocol", choices=list(PROTOCOL_NAMES),
                    help="接口协议：gateway=Token 网关门面（默认），ztuo=正拓智能原生 /api/v3，xinlingxi=新灵犀 LXRouter /api/v3/assets，"
                         "seedance-max / doubao-seedance-max=全能参考（句柄族 lite 模板，句柄路径 /v2/sd-max 或 /v2/db-sd-max），"
                         "ark=火山方舟官方直连（直出 lite 模板，无素材面，API Key 鉴权），"
                         "sandai=Sand AI 方舟兼容版（multipart 素材族 + /compatible/ark 视频），"
                         "sandai-native=Sand AI 原生版（同一素材族，/v2/generations 报文不同）；"
                         "未显式给 base_url/model 时跟随协议取默认值")
    ap.add_argument("--skip-video", action="store_true", help="跳过视频生成，仅验证素材面（Action 族 10 步 / 句柄族 2 步）")
    ap.add_argument("--ark-access-key", help="火山 IAM Access Key（ark-assets 素材面签名鉴权用；也可用环境变量 ARK_ACCESS_KEY）")
    ap.add_argument("--ark-secret-key", help="火山 IAM Secret Access Key（也可用环境变量 ARK_SECRET_KEY）")
    ap.add_argument("--face-image-url", help="虚拟人脸测试图 URL（可选段：配置后各模板追加虚拟人脸参考出片验证；未配置时人脸段 SKIP）")
    ap.add_argument("--reference-image-url", help="参考图公网 HTTPS 直链（可选段，仅直出族）：以 content[].image_url + role=reference_image 提交验证参考图链路，不经素材库；未显式配置时默认使用仓库内置测试图，置 off/none/false/0/- 可关闭该段")
    ap.add_argument("--project-name", help="火山项目名（可选：注入素材库 Action 的 ProjectName；子账号项目级授权时须与授权项目一致，默认走官方 default）")
    ap.add_argument("--protocol-profile", help="自定义协议档案（内联 JSON；字段白名单与校验见 protocols.validate_profile。custom 协议必填 base_url/素材路径，命名协议可微调路径与风格）")
    ap.add_argument("--asset-base-url", help="覆盖素材面独立域名（ark-assets 的素材库在 volcengineapi.com，与视频域名不同）")
    return ap.parse_args(argv)


def _job_id() -> str:
    stamp = _dt.datetime.now().strftime("%Y%m%d_%H%M%S")
    suffix = "".join(random.choices(string.ascii_lowercase + string.digits, k=6))
    return f"j_{stamp}_{suffix}"


def _new_step(reporter: SmokeReporter, no: int):
    case_id, group, note = STEPS[no]
    return reporter.new_step(no, note.split("：")[0], case_id=case_id, group=group, note=note)


def _close_step(reporter: SmokeReporter, step) -> None:
    step.attach_exchanges(reporter.recorder.take())
    reporter.write_step_artifact(step)


def run_smoke(args: argparse.Namespace) -> int:
    settings = Settings(config_path=args.config, load_config=not getattr(args, "no_config", False),
                        base_url_override=args.base_url, protocol_override=getattr(args, "protocol", None))
    settings.apply_overrides(api_key=args.api_key, base_url=args.base_url,
                             task_tag=args.task_tag, model=args.model,
                             protocol=getattr(args, "protocol", None),
                             ark_access_key=getattr(args, "ark_access_key", None),
                             ark_secret_key=getattr(args, "ark_secret_key", None),
                             face_image_url=getattr(args, "face_image_url", None),
                             reference_image_url=getattr(args, "reference_image_url", None),
                             project_name=getattr(args, "project_name", None))
    # 自定义协议档案：CLI 内联 JSON 优先于 yaml protocol_profile 段；校验失败
    # 即配置错误退出（与未知协议同级）。
    profile = settings.protocol_profile
    _pp_raw = (getattr(args, "protocol_profile", None) or "").strip()
    if _pp_raw:
        import json as _json
        try:
            parsed = _json.loads(_pp_raw)
        except ValueError as e:
            print(f"❌ --protocol-profile 不是合法 JSON: {e}", file=sys.stderr)
            return EXIT_CONFIG
        if not isinstance(parsed, dict):
            print("❌ --protocol-profile 须为 JSON 对象", file=sys.stderr)
            return EXIT_CONFIG
        profile = parsed
    if profile or not isinstance(profile, dict):
        perrs = validate_profile(profile)
        if perrs:
            print("❌ protocol_profile 校验失败：", file=sys.stderr)
            for e in perrs:
                print(f"   - {e}", file=sys.stderr)
            return EXIT_CONFIG
    settings.protocol_profile = profile
    settings.effective_spec = effective_protocol(settings.protocol, profile)
    settings.base_url = profile_base(settings._configured_base_url or settings.effective_spec.get("base_url", ""),
                                     settings.effective_spec) if settings.base_url else ""
    if not settings._explicit_resolution and settings.effective_spec.get("video_resolution"):
        settings.video_resolution = settings.effective_spec["video_resolution"]
    # 档案提供默认模型；CLI、环境变量与 YAML 中的显式模型优先。
    if profile.get("video_model") and not settings._explicit_model:
        settings.video_model = profile["video_model"]
    # 素材面独立域名（ark-assets：素材库在 volcengineapi.com，与视频域名不同；
    # mock 双端口测试显式传 --asset-base-url）。优先级：显式 CLI > 协议注册表
    # asset_base_url > 回落 base_url（旧协议素材与视频同域）。
    settings.asset_base_url = (getattr(args, "asset_base_url", None) or "").strip().rstrip("/") \
        or settings.effective_spec.get("asset_base_url") \
        or None

    if settings.protocol not in PROTOCOL_NAMES:
        print(f"❌ 未知接口协议: {settings.protocol}", file=sys.stderr)
        print(f"   注册表可选值：{' / '.join(PROTOCOL_NAMES)}（见 seedance_tester/asset_smoke/protocols.py；配置 protocol 或 --protocol）", file=sys.stderr)
        return EXIT_CONFIG

    # 参考图段默认值：只有直出族用得上（素材库族带它会被下面的预检拒收）。
    # 补在 effective_spec 之后——family 可能来自 protocol_profile 覆盖，注册表
    # 名字本身不足以判定。显式给过（含 off）就不补。
    if (settings.effective_spec.get("asset_family") == "direct"
            and settings.effective_spec.get("definition", {}).get("video", {}).get("supports_image", "definition" not in settings.effective_spec)
            and not settings.reference_image_url
            and not getattr(settings, "_reference_image_explicit", False)):
        settings.reference_image_url = DEFAULT_REFERENCE_IMAGE

    errors = []
    spec = settings.effective_spec
    family = spec.get("asset_family")
    if settings.protocol == "openai-sora2":
        try:
            # 与其他要求地址的渠道一致，必须由本次调用提供，不能沿用模板占位。
            explicit = (getattr(args, "base_url", None) or "").strip() or (os.getenv("BASE_URL") or "").strip()
            validate_sora_compat_base(explicit)
        except ValueError as exc:
            print(f"❌ 配置检查失败：{exc}", file=sys.stderr)
            return EXIT_CONFIG
    if not valid_base_url(settings.base_url):
        errors.append("Base URL 须为无凭据/查询/片段的 http(s) 地址")
    if family == "direct" and getattr(args, "skip_video", False):
        errors.append("直出协议无素材面，不能跳过视频生成")
    if family != "direct" and settings.reference_image_url:
        errors.append("reference_image_url 仅直出族支持")
    if family == "direct" and settings.face_image_url:
        errors.append("直出族请使用 reference_image_url，face_image_url 不适用")
    if family == "direct" and spec.get("definition", {}).get("video", {}).get("requires_reference") and not settings.reference_image_url:
        errors.append("该协议要求参考素材，不能关闭 reference_image_url")
    if family == "mapped" and settings.face_image_url:
        errors.append("声明式素材链路请使用主测试素材，暂不支持额外人脸段")
    if spec.get("video_client_style") == "lumi" and not (settings.ark_access_key and settings.ark_secret_key):
        errors.append("该协议需要成对填写火山 Access Key / Secret Key（或设置 ARK_ACCESS_KEY / ARK_SECRET_KEY）")
    for field, value in (("face_image_url", settings.face_image_url),
                         ("reference_image_url", settings.reference_image_url)):
        if value and not valid_base_url(value, allow_query=True):
            errors.append(f"{field} 须为 http(s) 图片地址")
    if errors:
        print("❌ 配置检查失败：\n   - " + "\n   - ".join(errors), file=sys.stderr)
        return EXIT_CONFIG

    # requires_base_url 协议（如 magi-doubao：域名与路径前缀按租户/网关 ID 而定，
    # 注册表给不出有意义的默认）必须**本次调用**显式给地址。
    #
    # 只认 --base-url 与环境变量 BASE_URL，不认 yaml 的 base_url：后者是工具仓库
    # 里的部署配置，而租户网关地址不可能写进检出代码的 yaml；套件/模板 cfg 里
    # 常见的占位值（如 http://127.0.0.1:0）若被当"已提供"，检查就形同虚设，
    # 请求会打到占位地址上报出一个 404，而不是"缺 Base URL"。
    if settings.effective_spec.get("requires_base_url") and settings.protocol != "openai-sora2":
        explicit = (getattr(args, "base_url", None) or "").strip() \
            or (os.getenv("BASE_URL") or "").strip()
        if not explicit:
            print(f"❌ 协议 {settings.protocol} 必须显式提供 Base URL", file=sys.stderr)
            print("   该协议的地址按租户/网关而异（如 https://<host>/v2/llm、"
                  "/v2/gws/<GATEWAY_ID>、/v1/<tenant_id>），注册表无法给默认值。", file=sys.stderr)
            print("   请填 --base-url（平台：目标 Base URL 栏 / 环境变量 BASE_URL），"
                  "填到端点路径之前那一段；yaml 的 base_url 对该协议不作数。", file=sys.stderr)
            return EXIT_CONFIG
        # 端点路径被一并填进 Base URL 是最常见的错（拼出来会双份 doubao）。
        # 用 in 而不是 endswith：整段粘进来时末尾是 /tasks，endswith 抓不到。
        for dup in ("/contents/generations", "/doubao/"):
            if dup in (settings.base_url + "/"):
                print(f"❌ Base URL 疑似包含了端点路径（含 {dup}）：{settings.base_url}",
                      file=sys.stderr)
                print("   端点路径 /doubao/contents/generations/tasks 由协议注册表自动拼接，"
                      "Base URL 只需填到它之前，如 https://<host>/v2/llm", file=sys.stderr)
                return EXIT_CONFIG

    # 全 AK/SK 通道（视频面 lumi + 素材面签名，如 ark-assets/lumi）不使用
    # API Key：AK/SK 齐备时跳过密钥门控（平台侧任务仍会带渠道 Key，不受影响）。
    _aksk_only = (settings.effective_spec.get("video_client_style") == "lumi"
                  and settings.ark_access_key and settings.ark_secret_key)
    from ..protocol_plugins import auth_catalog
    auth = spec.get("definition", {}).get("auth")
    required = auth_catalog()[auth["plugin"]]["required_credentials"] if auth else []
    missing = [key for key, value in (("api_key", settings.api_key), ("access_key", settings.ark_access_key),
               ("secret_key", settings.ark_secret_key)) if key in required and not value]
    if missing:
        print("❌ 缺少协议鉴权凭据：" + ", ".join(missing), file=sys.stderr)
        return EXIT_CONFIG
    if not auth and not _aksk_only and not settings.has_valid_key():
        print("❌ 未检测到有效的 API Key", file=sys.stderr)
        print("   请在 configs/asset-smoke/asset-smoke.yaml 配置 api_key，"
              "或设置环境变量 SEEDANCE_API_KEY，或传 --api-key。", file=sys.stderr)
        print(f"   当前读取的配置: {settings.config_path}", file=sys.stderr)
        return EXIT_CONFIG

    # custom 协议的必需档案字段：base_url 与（按素材族）素材路径缺失即退出——
    # 注册表 custom 兜底只有视频直出路径，素材面维度必须显式给。
    if settings.protocol_profile or settings.protocol == "custom":
        missing = []
        if not settings.base_url:
            missing.append("Base URL（--base-url 或 yaml base_url）")
        fam = settings.effective_spec.get("asset_family")
        if fam == "ark_action" and not settings.effective_spec.get("asset_action_endpoint"):
            missing.append("protocol_profile.asset_action_endpoint（素材 Action 路径）")
        if fam == "handle_rest" and not settings.effective_spec.get("handle_endpoint"):
            missing.append("protocol_profile.handle_endpoint（句柄路径）")
        if fam == "multipart_file" and not settings.effective_spec.get("asset_upload_endpoint"):
            missing.append("protocol_profile.asset_upload_endpoint（multipart 上传路径）")
        if missing:
            print("❌ 协议档案缺少必需字段：" + "；".join(missing), file=sys.stderr)
            return EXIT_CONFIG

    if getattr(args, "dry_run", False):
        import json
        templates = {"direct": STEPS_DIRECT, "handle_rest": STEPS_LITE,
                     "multipart_file": STEPS_MULTIPART, "ark_action": STEPS}
        if family == "mapped":
            from .mapped import step_plan
            templates["mapped"] = step_plan(spec)
        print(json.dumps({
            "protocol": settings.protocol, "base_url": settings.base_url,
            "model": settings.video_model, "resolution": settings.video_resolution,
            "duration": settings.video_duration, "ratio": settings.video_ratio,
            "auth_mode": "aksk" if spec.get("video_client_style") == "lumi" else "bearer",
            # 可选段的实际取值也进计划：默认参考图会多跑一次出片，用户应在
            # 预检阶段就看到它，而不是跑完才发现额度多花了一份。
            "reference_image_url": settings.reference_image_url or "(未启用)",
            "face_image_url": settings.face_image_url or "(未启用)",
            "profile": {k: v for k, v in spec.items() if k in PROFILE_FIELDS},
            "steps": [{"step": n, "case_id": meta[0], "note": meta[2],
                       "planned": not AssetCapabilities.from_spec(spec).skip_reason(meta[0]) and not (getattr(args, "skip_video", False) and meta[1] == "video")
                       and not (family == "direct" and meta[0] in ("submit-video", "download-video") and spec.get("definition", {}).get("video", {}).get("requires_reference"))
                       and not ("face" in meta[0] and not settings.face_image_url)
                       and not ("face" in meta[0] and getattr(args, "skip_video", False))
                       and not (meta[0] == "reference-image-render" and not settings.reference_image_url)}
                      for n, meta in templates[family].items()],
        }, ensure_ascii=False, indent=2))
        return EXIT_OK

    # 步骤模板按素材协议族分流（effective_spec 的 asset_family 维度：注册表 ∪
    # 档案覆盖）：Ark Action 族走完整 12 步，句柄族（仅上传+查询、无删除端点）
    # 走 lite 4 步，直出族（无素材面）走直出 lite 2 步。
    if family == "mapped":
        from .mapped import run_mapped
        return run_mapped(args, settings)
    if settings.effective_spec.get("asset_family") == "direct":
        return _run_smoke_direct(args, settings)

    if settings.effective_spec.get("asset_family") == "handle_rest":
        return _run_smoke_handle(args, settings)

    if settings.effective_spec.get("asset_family") == "multipart_file":
        return _run_smoke_multipart(args, settings)

    settings.prepare_output_dir()
    logger = SmokeLogger(log_file=settings.log_path)
    reporter = SmokeReporter(task_tag=settings.task_tag, output_dir=settings.output_dir)
    recorder = ExchangeRecorder()
    reporter.recorder = recorder
    job_id = _job_id()
    reporter.effective_params = {
        "job_id": job_id,
        "base_url": settings.base_url,
        "protocol": settings.protocol,
        "task_tag": settings.task_tag,
        "model": settings.video_model,
        "duration_s": settings.video_duration,
        "resolution": settings.video_resolution,
        "ratio": settings.video_ratio,
        "test_image_url": settings.test_image_url,
        "skip_video": bool(args.skip_video),
        "request_timeout_s": settings.request_timeout,
        "asset_poll_timeout_s": settings.asset_poll_timeout,
        "asset_poll_interval_s": settings.asset_poll_interval,
        "video_poll_timeout_s": settings.video_poll_timeout,
        "video_poll_interval_s": settings.video_poll_interval,
    }
    reporter.notes = [
        "细节按 10 个素材库 Action + 视频生成 + 2 个隔离删除步骤记录。",
        "失败不中止：依赖失败步骤的后续步骤记 SKIP（注明前置原因），自包含步骤照常执行。",
        "details[].request_id 为网关返回 ID；upstream_request_id 为上游透传 ID（无则为同一值）。",
        "轮询类步骤的每次 HTTP 往返完整保留在 details[].exchanges。",
    ]

    print("\n" + "=" * 85)
    print("🚀 Token 平台素材库（完整 10 个 Action）与视频生成冒烟测试")
    print(f"📁 专属输出目录: {settings.output_dir}")
    print(f"🏷️  任务标识: {settings.task_tag}")
    print(f"🔌 接口协议: {settings.protocol}")
    print(f"🌐 服务端点: {settings.base_url}")
    print("=" * 85 + "\n")

    spec = settings.effective_spec
    relaxed = bool(spec.get("asset_review_relaxed"))
    asset_base = settings.asset_base_url or settings.base_url
    asset_client = AssetClient(base_url=asset_base, api_key=settings.api_key,
                               timeout=settings.request_timeout, recorder=recorder,
                               protocol=settings.protocol, spec=spec,
                               ark_access_key=settings.ark_access_key,
                               ark_secret_key=settings.ark_secret_key,
                               project_name=settings.project_name)
    video_client = make_video_client(settings, recorder)

    retained_group_id = None
    retained_asset_id = None
    video_task_id = None
    video_metrics: Dict[str, Any] = {}
    ledger = ResourceLedger()
    reporter.asset_capabilities = AssetCapabilities.from_spec(spec)

    def _gate(step, ok: bool, reason: str) -> bool:
        """前置失败时把当前步骤记 SKIP（不计失败）。返回是否可以执行本步。"""
        reason_unsupported = reporter.asset_capabilities.skip_reason(step.case_id)
        if reason_unsupported:
            ok, reason = False, reason_unsupported
        if ok:
            return True
        step.skip(reason)
        _close_step(reporter, step)
        logger.warn(f"⏭️ 步骤 {step.step_no} 跳过：{reason}")
        return False

    try:
        # ========== 素材组 4 个 Action（持久保留） ==========

        s1 = _new_step(reporter, 1)
        if _gate(s1, True, ""):
            group_name = f"smoke_group_{settings.task_tag}_{int(time.time())}"[:60]
            desc = f"冒烟测试持久保留组 - 标识: {settings.task_tag}"
            logger.step(f"[Action 1/10] CreateAssetGroup | 组名: {group_name}")
            try:
                res1, req1 = asset_client.create_asset_group(name=group_name, description=desc, group_type="AIGC")
                retained_group_id = res1.get("Id")
                if not retained_group_id or not retained_group_id.startswith("group-"):
                    raise AssertionError(f"返回 GroupId 格式异常: {retained_group_id}")
                s1.finish(True, details=f"GroupId: {retained_group_id}", request_id=req1)
                s1.resources = {"group_id": retained_group_id, "group_name": group_name,
                                "description": desc, "group_type": "AIGC"}
                _close_step(reporter, s1)
                ledger.protect("group", retained_group_id)
                reporter.retained["group_id"] = retained_group_id
                reporter.retained["group_name"] = group_name
                logger.success(f"CreateAssetGroup 成功 | Id: {retained_group_id} ({s1.duration}s)")
            except Exception as e:
                s1.finish(False, error_message=str(e))
                _close_step(reporter, s1)
                logger.error(f"CreateAssetGroup 失败: {e}")

        # ---- 2~4：依赖素材组存在 ----

        s2 = _new_step(reporter, 2)
        if _gate(s2, retained_group_id, "前置 CreateAssetGroup 失败，无法执行"):
            logger.step(f"[Action 2/10] ListAssetGroups | 过滤 GroupId: {retained_group_id}")
            try:
                res2, req2 = asset_client.list_asset_groups(
                    filter_dict={"GroupType": "AIGC", "GroupIds": [retained_group_id]},
                    page_number=1, page_size=10)
                if not any(item.get("Id") == retained_group_id for item in res2.get("Items", [])):
                    raise AssertionError(f"素材组列表中未找到创建的组 {retained_group_id}")
                s2.finish(True, details=f"包含该素材组 | TotalCount={res2.get('TotalCount')}", request_id=req2)
                s2.resources = {"group_id": retained_group_id, "total_count": res2.get("TotalCount")}
                _close_step(reporter, s2)
                logger.success(f"ListAssetGroups 成功 ({s2.duration}s)")
            except Exception as e:
                s2.finish(False, error_message=str(e))
                _close_step(reporter, s2)
                logger.error(f"ListAssetGroups 失败: {e}")

        s3 = _new_step(reporter, 3)
        if _gate(s3, retained_group_id, "前置 CreateAssetGroup 失败，无法执行"):
            logger.step(f"[Action 3/10] GetAssetGroup | Id: {retained_group_id}")
            try:
                res3, req3 = asset_client.get_asset_group(retained_group_id)
                if res3.get("Id") != retained_group_id:
                    raise AssertionError(f"素材组 ID 不匹配: {res3.get('Id')}")
                s3.finish(True, details=f"详情一致 | Name: {res3.get('Name')}, GroupType: {res3.get('GroupType')}",
                          request_id=req3)
                s3.resources = {k: res3.get(k) for k in ("Id", "Name", "Description", "GroupType")}
                _close_step(reporter, s3)
                logger.success(f"GetAssetGroup 成功 ({s3.duration}s)")
            except Exception as e:
                s3.finish(False, error_message=str(e))
                _close_step(reporter, s3)
                logger.error(f"GetAssetGroup 失败: {e}")

        s4 = _new_step(reporter, 4)
        if _gate(s4, retained_group_id, "前置 CreateAssetGroup 失败，无法执行"):
            new_desc = f"更新描述_{settings.task_tag}_{int(time.time())}"
            logger.step(f"[Action 4/10] UpdateAssetGroup | 新描述: {new_desc}")
            try:
                res4, req4 = asset_client.update_asset_group(group_id=retained_group_id, description=new_desc)
                if res4.get("Description") == new_desc:
                    s4.finish(True, details="描述更新成功", request_id=req4)
                    logger.success(f"UpdateAssetGroup 成功 ({s4.duration}s)")
                else:
                    # 响应未回显（或回显不一致）≠ 未生效：有的渠道写操作响应精简
                    # （LXRouter 的 UpdateAsset 只回 Id）。以 GetAssetGroup 复核为准，
                    # 真没落库（如 ztuo 回显旧值）才会到 FAIL。
                    chk, chk_req = asset_client.get_asset_group(retained_group_id)
                    req4 = chk_req or req4
                    if chk.get("Description") != new_desc:
                        raise AssertionError(
                            f"修改后描述未生效: 响应回显={res4.get('Description')!r} "
                            f"GetAssetGroup复核={chk.get('Description')!r}")
                    s4.finish(True, details="描述更新成功（响应未回显，经 GetAssetGroup 复核生效）", request_id=req4)
                    logger.success(f"UpdateAssetGroup 成功（响应未回显，复核生效）({s4.duration}s)")
                s4.resources = {"group_id": retained_group_id, "description": new_desc}
                _close_step(reporter, s4)
                reporter.retained["group_description"] = new_desc
            except Exception as e:
                s4.finish(False, error_message=str(e))
                _close_step(reporter, s4)
                logger.error(f"UpdateAssetGroup 失败: {e}")

        # ========== 素材 4 个 Action（持久保留） ==========

        s5 = _new_step(reporter, 5)
        if _gate(s5, retained_group_id, "前置 CreateAssetGroup 失败，无法执行"):
            asset_name = f"smoke_asset_{int(time.time())}"
            logger.step(f"[Action 5/10] CreateAsset | URL: {settings.test_image_url} | 名称: {asset_name}")
            try:
                res5, req5 = asset_client.create_asset(group_id=retained_group_id,
                                                       url=settings.test_image_url,
                                                       asset_type="Image", name=asset_name)
                retained_asset_id = res5.get("Id")
                if not retained_asset_id or not retained_asset_id.startswith("asset-"):
                    raise AssertionError(f"返回 AssetId 格式异常: {retained_asset_id}")
                s5.finish(True, details=f"AssetId: {retained_asset_id}", request_id=req5)
                s5.resources = {"asset_id": retained_asset_id, "group_id": retained_group_id,
                                "asset_type": "Image", "name": asset_name,
                                "source_url": settings.test_image_url,
                                "asset_uri": f"asset://{retained_asset_id}"}
                _close_step(reporter, s5)
                ledger.protect("asset", retained_asset_id)
                reporter.retained["asset_id"] = retained_asset_id
                reporter.retained["asset_name"] = asset_name
                reporter.retained["asset_uri"] = f"asset://{retained_asset_id}"
                logger.success(f"CreateAsset 任务已下发 | Id: {retained_asset_id} ({s5.duration}s)")
            except Exception as e:
                s5.finish(False, error_message=str(e))
                _close_step(reporter, s5)
                logger.error(f"CreateAsset 失败: {e}")

        # ---- 6~8：依赖素材存在（6 额外要求轮询至 Active；6 失败不影响 7/8）----

        s6 = _new_step(reporter, 6)
        if _gate(s6, retained_asset_id, "前置 CreateAsset 失败，无法执行"):
            logger.step(f"[Action 6/10] GetAsset | Id: {retained_asset_id}")
            try:
                logger.step("等待素材异步处理就绪（轮询至 Status=Active）...")
                asset_client.wait_for_asset_active(
                    asset_id=retained_asset_id,
                    timeout=settings.asset_poll_timeout,
                    interval=settings.asset_poll_interval,
                    callback=lambda st, el: logger.wait(f"  --> 素材状态: {st} (已耗时 {el}s)"))
                res6, req6 = asset_client.get_asset(retained_asset_id)
                if res6.get("Id") != retained_asset_id:
                    raise AssertionError(f"素材详情 Id 不匹配: {res6.get('Id')}")
                if res6.get("Status") != "Active":
                    raise AssertionError(f"素材状态异常: {res6.get('Status')}")
                if res6.get("AssetType") != "Image":
                    raise AssertionError(f"素材类型不匹配: {res6.get('AssetType')}")
                if res6.get("GroupId") != retained_group_id:
                    raise AssertionError(f"素材归属不匹配: {res6.get('GroupId')}")
                if not res6.get("URL"):
                    raise AssertionError("素材源 URL 为空")
                s6.finish(True, details=f"Status=Active, Type=Image, GroupId={retained_group_id}", request_id=req6)
                s6.resources = {k: res6.get(k) for k in
                                ("Id", "Name", "GroupId", "AssetType", "Status", "URL")}
                _close_step(reporter, s6)
                reporter.retained["asset_status"] = res6.get("Status")
                reporter.retained["asset_source_url"] = res6.get("URL")
                logger.success(f"GetAsset 成功 | 详情核验通过 ({s6.duration}s)")
            except Exception as e:
                if relaxed:
                    # 官方素材库为虚拟人像 preview 库（A1b 宽松口径）：合规审核
                    # 排队不可控，未 Active 按观察记录（SKIP），出片步连带 SKIP。
                    s6.skip(f"素材未 Active，按观察记录（宽松口径）：{e}")
                    _close_step(reporter, s6)
                    logger.warn(f"⏭️ 步骤 6 记录不判定（宽松口径）：{e}")
                else:
                    s6.finish(False, error_message=str(e))
                    _close_step(reporter, s6)
                    logger.error(f"GetAsset 失败（含轮询至 Active）: {e}")

        s7 = _new_step(reporter, 7)
        if _gate(s7, retained_asset_id, "前置 CreateAsset 失败，无法执行"):
            logger.step(f"[Action 7/10] ListAssets | GroupId: {retained_group_id}")
            try:
                res7, req7 = asset_client.list_assets(group_ids=[retained_group_id], page_number=1, page_size=10)
                if not any(item.get("Id") == retained_asset_id for item in res7.get("Items", [])):
                    raise AssertionError(f"素材列表中未包含刚创建的素材 {retained_asset_id}")
                s7.finish(True, details=f"包含该素材 | TotalCount={res7.get('TotalCount')}", request_id=req7)
                s7.resources = {"group_id": retained_group_id, "asset_id": retained_asset_id,
                                "total_count": res7.get("TotalCount")}
                _close_step(reporter, s7)
                logger.success(f"ListAssets 成功 ({s7.duration}s)")
            except Exception as e:
                s7.finish(False, error_message=str(e))
                _close_step(reporter, s7)
                logger.error(f"ListAssets 失败: {e}")

        s8 = _new_step(reporter, 8)
        if _gate(s8, retained_asset_id, "前置 CreateAsset 失败，无法执行"):
            new_asset_name = f"smoke_renamed_{int(time.time())}"[:60]
            logger.step(f"[Action 8/10] UpdateAsset | 新名称: {new_asset_name}")
            try:
                res8, req8 = asset_client.update_asset(asset_id=retained_asset_id, name=new_asset_name)
                if res8.get("Name") == new_asset_name:
                    s8.finish(True, details=f"名称已更新为: {new_asset_name}", request_id=req8)
                    logger.success(f"UpdateAsset 成功 ({s8.duration}s)")
                else:
                    # 响应未回显 ≠ 未生效：LXRouter 的 UpdateAsset 只回 Id 不回 Name
                    # （与它自家文档示例不符）。以 GetAsset 复核为准——真没落库
                    # （如 ztuo 的更新空操作）才会到 FAIL。
                    chk, chk_req = asset_client.get_asset(retained_asset_id)
                    req8 = chk_req or req8
                    if chk.get("Name") != new_asset_name:
                        raise AssertionError(
                            f"素材名称未生效: 响应回显={res8.get('Name')!r} "
                            f"GetAsset复核={chk.get('Name')!r}")
                    s8.finish(True, details=f"名称已更新为: {new_asset_name}（响应未回显，经 GetAsset 复核生效）",
                              request_id=req8)
                    logger.success(f"UpdateAsset 成功（响应未回显，复核生效）({s8.duration}s)")
                s8.resources = {"asset_id": retained_asset_id, "name": new_asset_name}
                _close_step(reporter, s8)
                reporter.retained["asset_renamed_to"] = new_asset_name
            except Exception as e:
                s8.finish(False, error_message=str(e))
                _close_step(reporter, s8)
                logger.error(f"UpdateAsset 失败: {e}")

        # ========== 素材在视频生成中的可用性 ==========

        if args.skip_video:
            for no in (9, 10):
                step = _new_step(reporter, no)
                step.skip("按 --skip-video 跳过")
            logger.warn("⏩ 指定 --skip-video，跳过视频生成与下载")
        else:
            sv = _new_step(reporter, 9)
            if _gate(sv, retained_asset_id, "前置 CreateAsset 失败，无法执行"):
                submit_body = video_client.build_payload(
                    model=settings.video_model, prompt=settings.video_prompt,
                    asset_id=retained_asset_id, duration=settings.video_duration,
                    resolution=settings.video_resolution, ratio=settings.video_ratio)
                logger.step(f"[视频 1/2] 提交任务 | Model={settings.video_model} | 引用 asset://{retained_asset_id}")
                try:
                    sub_res, req_v = video_client.submit_video_generation(
                        model=settings.video_model,
                        prompt=settings.video_prompt,
                        asset_id=retained_asset_id,
                        duration=settings.video_duration,
                        resolution=settings.video_resolution,
                        ratio=settings.video_ratio)
                    video_task_id = sub_res.get("task_id") or sub_res.get("id")
                    if not video_task_id:
                        raise AssertionError(f"提交视频未返回 task_id: {sub_res}")
                    sv.finish(True, details=f"TaskId: {video_task_id} (已进入队列)", request_id=req_v)
                    sv.resources = {"task_id": video_task_id, "asset_id": retained_asset_id,
                                    "asset_uri": f"asset://{retained_asset_id}",
                                    "request_payload": submit_body}
                    _close_step(reporter, sv)
                    reporter.retained["video_task_id"] = video_task_id
                    logger.success(f"视频任务已提交入队 | TaskId: {video_task_id} ({sv.duration}s)")
                except Exception as e:
                    sv.finish(False, error_message=str(e))
                    _close_step(reporter, sv)
                    logger.error(f"视频任务提交失败: {e}")

            dv = _new_step(reporter, 10)
            if _gate(dv, video_task_id, "前置视频提交失败，无法轮询"):
                logger.step(f"[视频 2/2] 轮询渲染状态（最长等待 {settings.video_poll_timeout}s）...")
                try:
                    task_data, video_url, req_dv = video_client.wait_for_video_completed(
                        task_id=video_task_id,
                        timeout=settings.video_poll_timeout,
                        interval=settings.video_poll_interval,
                        callback=lambda st, prog, el: logger.wait(
                            f"  --> 视频生成中: Status={st}, 进度={prog or '-'} (已等待 {el}s)"))
                    logger.success(f"视频渲染完成 | URL: {video_url}")
                    reporter.retained["video_url"] = video_url
                    up_id = upstream_task_id(task_data)
                    if up_id:
                        reporter.retained["upstream_task_id"] = up_id

                    logger.step(f"下载视频到: {settings.video_output_path}")
                    download_started = time.time()
                    size = video_client.download_video(video_url, settings.video_output_path)
                    download_s = round(time.time() - download_started, 2)
                    if size <= 0:
                        raise AssertionError("下载的视频文件大小为 0 字节")
                    size_mb = round(size / 1024 / 1024, 2)
                    sha256 = file_sha256(settings.video_output_path)
                    ark_up_id = upstream_task_id(task_data)
                    dv_detail = f"视频下载成功: {size_mb} MB | TaskId: {video_task_id}"
                    if ark_up_id:
                        dv_detail += f" | 上游任务号: {ark_up_id}"
                    dv.finish(True, details=dv_detail, request_id=req_dv)
                    dv.resources = {"task_id": video_task_id, "asset_id": retained_asset_id,
                                    "upstream_task_id": ark_up_id,
                                    "task_status": str(task_data.get("status", ""))}
                    dv.videos = [{
                        "sha256": sha256,
                        "file": settings.video_output_path.name,
                        "previewable": True,
                        "format": settings.video_output_path.suffix.lstrip(".") or "mp4",
                        "bytes": size,
                    }]
                    dv.saved_files = [settings.video_output_path.name]
                    dv.speed = {"download_ms": round(download_s * 1000)}
                    _close_step(reporter, dv)
                    reporter.retained["local_video_path"] = str(settings.video_output_path)
                    reporter.retained["video_size_mb"] = size_mb
                    video_metrics = {
                        "task_id": video_task_id,
                        "status": str(task_data.get("status", "")),
                        "url": video_url,
                        "file": settings.video_output_path.name,
                        "sha256": sha256,
                        "bytes": size,
                        "download_ms": round(download_s * 1000),
                        "render_s": round(dv.duration - download_s, 2),
                    }
                    logger.success(f"视频下载成功 | {size_mb} MB ({dv.duration}s)")
                except Exception as e:
                    dv.finish(False, error_message=str(e))
                    _close_step(reporter, dv)
                    logger.error(f"视频轮询或下载失败: {e}")

        # ========== 删除类 Action 隔离验证（主资源不动，仅 11 依赖素材组存在） ==========

        s11 = _new_step(reporter, 11)
        if _gate(s11, retained_group_id, "前置 CreateAssetGroup 失败，无法挂载临时素材"):
            logger.step("[Action 9/10] DeleteAsset | 在独立临时素材上验证")
            temp_asset_id = ""
            try:
                # URL 带时间戳参数：LXRouter 的 CreateAsset 对同组同 URL 幂等去重
                # （实测直接返回已存在的主素材 Id），同图再建会撞主素材。
                temp_url = f"{settings.test_image_url}?smoke_temp={int(time.time())}"
                import uuid
                temp_name = f"temp_del_asset_{uuid.uuid4().hex}"
                temp_asset_res, _ = asset_client.create_asset(
                    group_id=retained_group_id, url=temp_url, asset_type="Image",
                    name=temp_name)
                temp_asset_id = temp_asset_res.get("Id")
                if not temp_asset_id:
                    raise AssertionError("临时素材创建失败")
                if temp_asset_id == retained_asset_id:
                    # 兜底保护：渠道仍可能按内容/其他维度去重。宁可放弃本步验证，
                    # 也绝不能把应永久保留的主素材删掉。
                    raise AssertionError(
                        f"渠道 CreateAsset 幂等去重：临时素材创建返回了主素材 Id {retained_asset_id}，"
                        "已跳过删除以保护主素材")
                if not reporter.asset_capabilities.operations.issuperset({"CreateAsset", "GetAsset"}):
                    raise AssertionError("缺少创建/查询能力，无法核验临时素材归属，已跳过删除")
                observed, _ = asset_client.get_asset(temp_asset_id)
                ledger.claim("asset", temp_asset_id, observed, temp_name, retained_group_id)
                ledger.authorize_delete("asset", temp_asset_id)
                del_res, req9 = asset_client.delete_asset(temp_asset_id)
                # 官方口径 Result 为空对象或仅回显 Id（网关/官方实现或有差异，
                # 两者皆视为删除成功；出现其他字段才是异常）。
                if del_res and set(del_res) != {"Id"}:
                    raise AssertionError(f"DeleteAsset 返回异常（应为空对象或仅回显 Id）: {del_res}")
                s11.finish(True, details=f"成功删除临时素材 {temp_asset_id}", request_id=req9)
                s11.resources = {"temp_asset_id": temp_asset_id, "retained_asset_id": retained_asset_id}
                _close_step(reporter, s11)
                logger.success(f"DeleteAsset 成功 | 临时素材已删除 ({s11.duration}s)")
            except Exception as e:
                s11.finish(False, error_message=str(e))
                s11.resources = {"temp_asset_id": temp_asset_id, "retained_asset_id": retained_asset_id}
                _close_step(reporter, s11)
                logger.error(f"DeleteAsset 失败: {e}")

        s12 = _new_step(reporter, 12)
        if _gate(s12, True, ""):
            logger.step("[Action 10/10] DeleteAssetGroup | 在独立临时素材组上验证")
            temp_group_id = ""
            try:
                import uuid
                temp_group_name = f"temp_del_group_{uuid.uuid4().hex}"
                temp_group_res, _ = asset_client.create_asset_group(
                    name=temp_group_name,
                    description="专门测试删除的临时素材组", group_type="AIGC")
                temp_group_id = temp_group_res.get("Id")
                if not temp_group_id:
                    raise AssertionError("临时素材组创建失败")
                if not reporter.asset_capabilities.operations.issuperset({"CreateAssetGroup", "GetAssetGroup"}):
                    raise AssertionError("缺少创建/查询能力，无法核验临时组归属，已跳过删除")
                observed, _ = asset_client.get_asset_group(temp_group_id)
                ledger.claim("group", temp_group_id, observed, temp_group_name)
                ledger.authorize_delete("group", temp_group_id)
                del_group_res, req10 = asset_client.delete_asset_group(temp_group_id)
                # 官方 DeleteAssetGroup 的 Result 会回显被删组 Id（非空对象）；
                # 网关实现返回空对象——空对象或仅回显 Id 皆视为删除成功。
                if del_group_res and set(del_group_res) != {"Id"}:
                    raise AssertionError(f"DeleteAssetGroup 返回异常（应为空对象或仅回显 Id）: {del_group_res}")
                s12.finish(True, details=f"成功删除临时素材组 {temp_group_id}", request_id=req10)
                s12.resources = {"temp_group_id": temp_group_id, "retained_group_id": retained_group_id}
                _close_step(reporter, s12)
                logger.success(f"DeleteAssetGroup 成功 | 临时素材组已删除 ({s12.duration}s)")
            except Exception as e:
                s12.finish(False, error_message=str(e))
                s12.resources = {"temp_group_id": temp_group_id, "retained_group_id": retained_group_id}
                _close_step(reporter, s12)
                logger.error(f"DeleteAssetGroup 失败: {e}")

        # ========== 虚拟人脸段（可选段 13/14：需配置 face_image_url） ==========
        # 官方口径：参考图含真人人脸会被 2.5/2.0 拒绝，人脸路径需虚拟人像/已授权
        # 素材——主模板默认用通用测试图，本段提供虚拟人脸路径的专项验证。宽松
        # 口径（ark-assets）下素材未 Active 也按观察记录，不把审核排队当失败。
        face_skip_reason = "" if settings.face_image_url else "未配置 face_image_url（虚拟人脸测试图），人脸段跳过"
        face_asset_id = None

        s13 = _new_step(reporter, 13)
        if face_skip_reason:
            s13.skip(face_skip_reason)
            _close_step(reporter, s13)
            logger.warn(f"⏭️ 步骤 13 跳过：{face_skip_reason}")
        elif _gate(s13, retained_group_id, "前置 CreateAssetGroup 失败，无法执行"):
            face_name = f"smoke_face_asset_{int(time.time())}"
            logger.step(f"[人脸段 1/2] CreateAsset | URL: {settings.face_image_url} | 名称: {face_name}")
            try:
                resf, reqf = asset_client.create_asset(group_id=retained_group_id,
                                                       url=settings.face_image_url,
                                                       asset_type="Image", name=face_name)
                face_asset_id = resf.get("Id")
                if not face_asset_id or not face_asset_id.startswith("asset-"):
                    raise AssertionError(f"返回 AssetId 格式异常: {face_asset_id}")
                face_note = ""
                try:
                    asset_client.wait_for_asset_active(
                        asset_id=face_asset_id, timeout=settings.asset_poll_timeout,
                        interval=settings.asset_poll_interval,
                        callback=lambda st, el: logger.wait(f"  --> 素材状态: {st} (已耗时 {el}s)"))
                except Exception as wait_err:
                    if relaxed:
                        face_note = f"未确认 Active（宽松口径记录：{wait_err}）"
                        logger.warn(f"⏭️ 人脸素材未确认 Active（宽松口径记录）: {wait_err}")
                    else:
                        raise
                s13.finish(True, details=f"AssetId: {face_asset_id}" + (f" | {face_note}" if face_note else " | Status=Active"),
                           request_id=reqf)
                s13.resources = {"face_asset_id": face_asset_id, "group_id": retained_group_id,
                                 "source_url": settings.face_image_url,
                                 "asset_uri": f"asset://{face_asset_id}"}
                _close_step(reporter, s13)
                reporter.retained["face_asset_id"] = face_asset_id
                logger.success(f"人脸素材已创建 ({s13.duration}s)")
            except Exception as e:
                s13.finish(False, error_message=str(e))
                _close_step(reporter, s13)
                logger.error(f"人脸素材上传失败: {e}")
                face_skip_reason = "前置人脸素材上传失败，无法执行"

        s14 = _new_step(reporter, 14)
        if face_skip_reason:
            s14.skip(face_skip_reason)
            _close_step(reporter, s14)
            logger.warn(f"⏭️ 步骤 14 跳过：{face_skip_reason}")
        elif args.skip_video:
            s14.skip("按 --skip-video 跳过")
            _close_step(reporter, s14)
            logger.warn("⏭️ 指定 --skip-video，虚拟人脸出片步跳过")
        elif _gate(s14, face_asset_id, "前置人脸素材上传失败，无法执行"):
            face_video_path = settings.video_output_path.parent / "generated_video_face.mp4"
            logger.step(f"[人脸段 2/2] asset://{face_asset_id} 提交并轮询出片...")
            try:
                sub_res, req_fv = video_client.submit_video_generation(
                    model=settings.video_model, prompt=settings.video_prompt,
                    asset_id=face_asset_id, duration=settings.video_duration,
                    resolution=settings.video_resolution, ratio=settings.video_ratio)
                face_task_id = sub_res.get("task_id") or sub_res.get("id")
                if not face_task_id:
                    raise AssertionError(f"提交视频未返回 task_id: {sub_res}")
                task_data, video_url, req_fd = video_client.wait_for_video_completed(
                    task_id=face_task_id,
                    timeout=settings.video_poll_timeout,
                    interval=settings.video_poll_interval,
                    callback=lambda st, prog, el: logger.wait(
                        f"  --> 人脸参考视频生成中: Status={st} (已等待 {el}s)"))
                size = video_client.download_video(video_url, face_video_path)
                if size <= 0:
                    raise AssertionError("下载的人脸参考视频大小为 0 字节")
                s14.finish(True, details=f"人脸参考出片成功: {face_task_id} | "
                           f"{round(size / 1024 / 1024, 2)} MB", request_id=req_fd)
                s14.resources = {"face_asset_id": face_asset_id, "task_id": face_task_id,
                                 "face_video": face_video_path.name}
                s14.videos = [{"file": face_video_path.name, "bytes": size, "previewable": True,
                               "format": face_video_path.suffix.lstrip(".") or "mp4",
                               "sha256": file_sha256(face_video_path)}]
                s14.saved_files = [face_video_path.name]
                _close_step(reporter, s14)
                reporter.retained["face_video_task_id"] = face_task_id
                logger.success(f"虚拟人脸参考出片成功 ({s14.duration}s)")
            except Exception as e:
                s14.finish(False, error_message=str(e))
                _close_step(reporter, s14)
                logger.error(f"虚拟人脸参考出片失败: {e}")

    except AssetApiError as e:
        reporter.error = str(e)
        logger.error(str(e))
        return EXIT_FAILED
    except Exception as e:
        reporter.error = f"冒烟测试中断: {e}"
        logger.error(reporter.error)
        return EXIT_FAILED
    finally:
        reporter.finish()
        reporter.save_retained_assets_json(
            settings.retained_assets_path,
            job_id=job_id,
            target={
                "base_url": settings.base_url,
                "api_key_masked": _mask_key(settings.api_key),
                "model": settings.video_model,
                "protocol": "asset-library-action",
                "api_protocol": settings.protocol,
                "task_tag": settings.task_tag,
            },
            video=video_metrics or None,
        )
        reporter.generate_markdown_report(settings.report_path)

        total = len(reporter.steps)
        print("\n" + "=" * 85)
        print(f"📊 冒烟测试执行完毕！ 步骤总数: {total} | 通过: {reporter.passed} | 失败: {reporter.failed}"
              f" | 跳过: {reporter.skipped}")
        print("=" * 85)
        print(f"📁 产物归档目录:\n   {settings.output_dir.resolve()}")
        print(f"📄 测试报告: {settings.report_path.name}")
        print(f"📦 证据链: {settings.retained_assets_path.name}")
        if settings.video_output_path.exists():
            print(f"🎬 视频产物: {settings.video_output_path.name} "
                  f"({round(settings.video_output_path.stat().st_size / 1024 / 1024, 2)} MB)")
        print("=" * 85 + "\n")

    return EXIT_FAILED if (reporter.failed or reporter.error) else EXIT_OK


def _new_lite_step(reporter: SmokeReporter, no: int):
    case_id, group, note = STEPS_LITE[no]
    return reporter.new_step(no, note.split("：")[0], case_id=case_id, group=group, note=note)


def _new_multipart_step(reporter: SmokeReporter, no: int):
    case_id, group, note = STEPS_MULTIPART[no]
    return reporter.new_step(no, note.split("：")[0], case_id=case_id, group=group, note=note)


def _new_direct_step(reporter: SmokeReporter, no: int):
    case_id, group, note = STEPS_DIRECT[no]
    return reporter.new_step(no, note.split("：")[0], case_id=case_id, group=group, note=note)


def _run_smoke_direct(args: argparse.Namespace, settings: Settings) -> int:
    """直出族（direct）lite 冒烟：纯文本提交 → 轮询 → 出片下载。

    与句柄族 lite 的差异：无素材面——火山官方素材库 API 仅支持 AK/SK 签名鉴权
    （与视频生成的 API Key Bearer 是两套），直出冒烟不触素材面。证据链格式、
    失败不中止、skip_video 语义与句柄族同一套；skip_video 时两步全跳（直出模板
    没有素材面可单独验证）。
    """
    settings.prepare_output_dir()
    logger = SmokeLogger(log_file=settings.log_path)
    reporter = SmokeReporter(task_tag=settings.task_tag, output_dir=settings.output_dir)
    recorder = ExchangeRecorder()
    reporter.recorder = recorder
    reporter.steps_section_title = "纯文本提交 + 轮询 + 出片下载"
    reporter.retained_note = ("直出模板不触素材面：无线上保留资源；出片成功时视频已下载到本地产物目录。")
    job_id = _job_id()
    reporter.effective_params = {
        "job_id": job_id,
        "base_url": settings.base_url,
        "protocol": settings.protocol,
        "task_tag": settings.task_tag,
        "model": settings.video_model,
        "duration_s": settings.video_duration,
        "resolution": settings.video_resolution,
        "ratio": settings.video_ratio,
        "skip_video": bool(args.skip_video),
        # 参考图段实际用的地址（默认值或显式配置）——证据里必须能看到，
        # 否则报告只写"参考图出片成功"而不知道用的是哪张图。
        "reference_image_url": settings.reference_image_url or "(未启用)",
        "video_poll_timeout_s": settings.video_poll_timeout,
        "video_poll_interval_s": settings.video_poll_interval,
    }
    reporter.notes = [
        "直出 lite 模板共 3 步：纯文本 content 提交 → 轮询下载 → 参考图出片（可选段）。",
        "该协议无素材面：渠道未公开素材上传端点（或素材库仅支持另一套签名鉴权），"
        "素材全流程冒烟暂不可测。",
        "参考图段（步骤 3）用公网 HTTPS 直链 + role=reference_image 提交，"
        "验证参考图是否被解析；不依赖素材库。未显式配置时默认使用仓库内置测试图"
        "（assets/test_image.png）；置为 off 可关闭该段。",
        "失败不中止：依赖失败步骤的后续步骤记 SKIP（注明前置原因）。",
        "details[].request_id 为网关返回 ID；upstream_request_id 为上游透传 ID（无则为同一值）。",
        "轮询类步骤的每次 HTTP 往返完整保留在 details[].exchanges。",
    ]

    print("\n" + "=" * 85)
    print("🚀 直出视频生成冒烟测试（lite 2 步）")
    print(f"📁 专属输出目录: {settings.output_dir}")
    print(f"🏷️  任务标识: {settings.task_tag}")
    print(f"🔌 接口协议: {settings.protocol}（asset_family=direct）")
    print(f"🌐 服务端点: {settings.base_url}")
    print("=" * 85 + "\n")

    video_client = make_video_client(settings, recorder)

    video_task_id = None

    def _gate(step, ok: bool, reason: str) -> bool:
        if ok:
            return True
        step.skip(reason)
        _close_step(reporter, step)
        logger.warn(f"⏭️ 步骤 {step.step_no} 跳过：{reason}")
        return False

    try:
        # ========== 步骤 1：纯文本提交 ==========
        # （--skip-video 时经下方 _gate 记 SKIP。直出模板没有素材面可单独验证，
        # 两步全跳=零实测，报告按 inconclusive 呈现；此前这里另有一段预标 SKIP
        # 的特判块，与 _gate 重复导致同一两步各记两条，已删——2026-11-26 j_3c406b。）
        sv = _new_direct_step(reporter, 1)
        requires_reference = settings.effective_spec.get("definition", {}).get("video", {}).get("requires_reference", False)
        if _gate(sv, not args.skip_video and not requires_reference,
                 '协议声明仅支持参考素材，纯文本步骤不适用' if requires_reference else '按 --skip-video 跳过（直出模板无素材面，跳过即整跑无步骤）'):
            submit_body = video_client.build_payload(
                model=settings.video_model, prompt=settings.video_prompt,
                duration=settings.video_duration,
                resolution=settings.video_resolution, ratio=settings.video_ratio)
            logger.step(f"[直出] 提交任务 | Model={settings.video_model} | 纯文本 content（无素材引用）")
            try:
                sub_res, req_v = video_client.submit_video_generation(
                    model=settings.video_model,
                    prompt=settings.video_prompt,
                    duration=settings.video_duration,
                    resolution=settings.video_resolution,
                    ratio=settings.video_ratio)
                video_task_id = sub_res.get("task_id") or sub_res.get("id")
                if not video_task_id:
                    raise AssertionError(f"提交视频未返回 task_id: {sub_res}")
                sv.finish(True, details=f"TaskId: {video_task_id} (已进入队列)", request_id=req_v)
                sv.resources = {"task_id": video_task_id, "request_payload": submit_body}
                _close_step(reporter, sv)
                reporter.retained["video_task_id"] = video_task_id
                logger.success(f"视频任务已提交入队 | TaskId: {video_task_id} ({sv.duration}s)")
            except Exception as e:
                sv.finish(False, error_message=str(e))
                _close_step(reporter, sv)
                logger.error(f"视频任务提交失败: {e}")

        # ========== 步骤 2：轮询出片并下载 ==========
        dv = _new_direct_step(reporter, 2)
        if _gate(dv, video_task_id, '前置视频提交失败（或 --skip-video），无法轮询'):
            logger.step(f"[直出] 轮询渲染状态（最长等待 {settings.video_poll_timeout}s）...")
            try:
                task_data, video_url, req_dv = video_client.wait_for_video_completed(
                    task_id=video_task_id,
                    timeout=settings.video_poll_timeout,
                    interval=settings.video_poll_interval,
                    callback=lambda st, prog, el: logger.wait(
                        f"  --> 视频生成中: Status={st}, 进度={prog or '-'} (已等待 {el}s)"))
                logger.success(f"视频渲染完成 | URL: {video_url}")
                reporter.retained["video_url"] = video_url
                up_id = upstream_task_id(task_data)
                if up_id:
                    reporter.retained["upstream_task_id"] = up_id

                logger.step(f"下载视频到: {settings.video_output_path}")
                download_started = time.time()
                size = video_client.download_video(video_url, settings.video_output_path)
                download_s = round(time.time() - download_started, 2)
                if size <= 0:
                    raise AssertionError("下载的视频文件大小为 0 字节")
                size_mb = round(size / 1024 / 1024, 2)
                sha256 = file_sha256(settings.video_output_path)
                detail_tail = f"视频下载成功: {size_mb} MB | TaskId: {video_task_id}"
                if up_id:
                    detail_tail += f" | 上游任务号: {up_id}"
                dv.finish(True, details=detail_tail, request_id=req_dv)
                dv.resources = {"task_id": video_task_id,
                                "upstream_task_id": up_id,
                                "task_status": str(task_data.get("status", ""))}
                dv.videos = [{
                    "sha256": sha256,
                    "file": settings.video_output_path.name,
                    "previewable": True,
                    "format": settings.video_output_path.suffix.lstrip(".") or "mp4",
                    "bytes": size,
                }]
                dv.saved_files = [settings.video_output_path.name]
                dv.speed = {"download_ms": round(download_s * 1000)}
                _close_step(reporter, dv)
                reporter.retained["local_video_path"] = str(settings.video_output_path)
                reporter.retained["video_size_mb"] = size_mb
                logger.success(f"视频下载成功 | {size_mb} MB ({dv.duration}s)")
            except Exception as e:
                dv.finish(False, error_message=str(e))
                _close_step(reporter, dv)
                logger.error(f"视频轮询或下载失败: {e}")

        # ========== 步骤 3：参考图出片（可选段，需配置 reference_image_url） ==========
        # 不依赖素材库：直接用公网 HTTPS 直链 + role=reference_image 提交，验证
        # 渠道是否真的解析参考图。给"只承诺外链引用、未公开上传端点"的渠道
        # （如 magi-doubao）留一条可测的报文层路径。
        ri = _new_direct_step(reporter, 3)
        ri_skip = "" if settings.reference_image_url else \
            "未配置 reference_image_url（参考图公网直链），参考图段跳过"
        if args.skip_video and not ri_skip:
            ri_skip = "按 --skip-video 跳过"
        if _gate(ri, not ri_skip, ri_skip):
            ref_body = video_client.build_payload(
                model=settings.video_model, prompt=settings.video_prompt,
                duration=settings.video_duration, resolution=settings.video_resolution,
                ratio=settings.video_ratio, image_url=settings.reference_image_url)
            logger.step(f"[参考图] 提交任务 | URL: {settings.reference_image_url}")
            try:
                sub_ri, req_ri = video_client.submit_video_generation(
                    model=settings.video_model, prompt=settings.video_prompt,
                    duration=settings.video_duration, resolution=settings.video_resolution,
                    ratio=settings.video_ratio, image_url=settings.reference_image_url)
                ri_task_id = sub_ri.get("task_id") or sub_ri.get("id")
                if not ri_task_id:
                    raise AssertionError(f"参考图提交未返回 task_id: {sub_ri}")
                reporter.retained["reference_task_id"] = ri_task_id
                reporter.retained["reference_image_url"] = settings.reference_image_url

                task_data_ri, url_ri, req_ri_wait = video_client.wait_for_video_completed(
                    task_id=ri_task_id, timeout=settings.video_poll_timeout,
                    interval=settings.video_poll_interval,
                    callback=lambda st, prog, el: logger.wait(
                        f"  --> 参考图出片中: Status={st}, 进度={prog or '-'} (已等待 {el}s)"))
                ref_out = settings.output_dir / "generated_video_reference.mp4"
                size_ri = video_client.download_video(url_ri, ref_out)
                if size_ri <= 0:
                    raise AssertionError("参考图出片下载为 0 字节")
                size_ri_mb = round(size_ri / 1024 / 1024, 2)
                # 只证明"参考图被接受并出片"，不做画质/相似度判定——那属满血质检。
                ri.finish(True, details=f"参考图出片成功: {size_ri_mb} MB | TaskId: {ri_task_id}",
                          request_id=req_ri_wait)
                ri.resources = {"task_id": ri_task_id,
                                "image_url": settings.reference_image_url,
                                "image_role": "reference_image",
                                "request_payload": ref_body,
                                "task_status": str(task_data_ri.get("status", ""))}
                ri.videos = [{
                    "sha256": file_sha256(ref_out), "file": ref_out.name,
                    "previewable": True, "format": "mp4", "bytes": size_ri,
                }]
                ri.saved_files = [ref_out.name]
                _close_step(reporter, ri)
                reporter.retained["reference_local_video_path"] = str(ref_out)
                logger.success(f"参考图出片成功 | {size_ri_mb} MB")
            except Exception as e:
                ri.finish(False, error_message=str(e))
                _close_step(reporter, ri)
                logger.error(f"参考图出片失败: {e}")

    except AssetApiError as e:
        reporter.error = str(e)
        logger.error(str(e))
        return EXIT_FAILED
    except Exception as e:
        reporter.error = f"冒烟测试中断: {e}"
        logger.error(reporter.error)
        return EXIT_FAILED
    finally:
        reporter.finish()
        reporter.save_retained_assets_json(
            settings.retained_assets_path,
            job_id=job_id,
            target={
                "base_url": settings.base_url,
                "api_key_masked": _mask_key(settings.api_key),
                "model": settings.video_model,
                "protocol": "direct-video",
                "api_protocol": settings.protocol,
                "task_tag": settings.task_tag,
            },
            video=({
                "task_id": video_task_id,
                "url": reporter.retained.get("video_url"),
                "status": "succeeded",
                "local_file": settings.video_output_path.name,
            } if reporter.retained.get("video_url") else None),
            methodology=METHODOLOGY_DIRECT,
        )
        reporter.generate_markdown_report(settings.report_path)

        total = len(reporter.steps)
        print("\n" + "=" * 85)
        print(f"📊 冒烟测试执行完毕！ 步骤总数: {total} | 通过: {reporter.passed} | 失败: {reporter.failed}"
              f" | 跳过: {reporter.skipped}")
        print("=" * 85)
        print(f"📁 产物归档目录:\n   {settings.output_dir.resolve()}")
        print(f"📄 测试报告: {settings.report_path.name}")
        print(f"📦 证据链: {settings.retained_assets_path.name}")
        if settings.video_output_path.exists():
            print(f"🎬 视频产物: {settings.video_output_path.name} "
                  f"({round(settings.video_output_path.stat().st_size / 1024 / 1024, 2)} MB)")
        print("=" * 85 + "\n")

    return EXIT_FAILED if (reporter.failed or reporter.error) else EXIT_OK


def _fetch_test_image(settings: Settings, logger, *, url: str, dest_name: str):
    """multipart 族需要本地文件：把图片拿到产物目录。

    支持三种来源：http(s) URL 下载、``file://`` 与裸本地路径直接复制。后两种是
    为离线/内网准备的——multipart 族上传的文件本来就在本机，公网图床不可达时
    没必要绕一圈网络（gitee 图床偶发 TLS 失败会直接卡住整跑）。
    """
    import shutil
    from urllib.parse import unquote, urlparse

    dest = settings.output_dir / dest_name
    raw = (url or "").strip()
    if raw.startswith("file://"):
        parsed = urlparse(raw)
        # Windows 的 file:///C:/x 解析出 /C:/x，去掉前导斜杠；POSIX 保留。
        p_ = unquote(parsed.path)
        src = Path(p_[1:] if len(p_) > 2 and p_[0] == "/" and p_[2] == ":" else p_)
        logger.step(f"[取图] 本地文件: {src}")
        if not src.is_file():
            raise AssetApiError(message=f"本地测试图不存在: {src}", action="FetchTestImage")
        shutil.copyfile(src, dest)
    elif raw and "://" not in raw:
        src = Path(raw)
        logger.step(f"[取图] 本地路径: {src}")
        if not src.is_file():
            raise AssetApiError(message=f"本地测试图不存在: {src}", action="FetchTestImage")
        shutil.copyfile(src, dest)
    else:
        import requests as _rq
        logger.step(f"[下载] 取图到本地: {raw}")
        resp = _rq.get(raw, timeout=settings.request_timeout)
        if resp.status_code != 200 or not resp.content:
            raise AssetApiError(
                message=f"下载测试图失败 HTTP {resp.status_code}: {raw}（multipart 族需本地文件）",
                status_code=resp.status_code,
                action="DownloadTestImage",
            )
        dest.write_bytes(resp.content)
    logger.success(f"已就绪 {dest.name}（{dest.stat().st_size} 字节）")
    return dest


def _run_smoke_multipart(args: argparse.Namespace, settings: Settings) -> int:
    """multipart 文件直传族 lite 冒烟：上传本地测试图 → asset:// 引用出片 → 下载。

    与另外两族的差异：上传是 multipart/form-data 直传文件（不是按 URL 拉取），
    返回 {"id": <int64>} 且**没有就绪状态机**（上传即可引用）；也没有组/列表/
    更新/删除端点。证据链格式、失败不中止、skip_video 语义与其他模板同一套。
    """
    settings.prepare_output_dir()
    logger = SmokeLogger(log_file=settings.log_path)
    reporter = SmokeReporter(task_tag=settings.task_tag, output_dir=settings.output_dir)
    recorder = ExchangeRecorder()
    reporter.recorder = recorder
    reporter.retained_note = ("multipart 族素材接口不提供公开的删除契约：上述素材由"
                              "供应商侧自过期回收，未执行删除。")
    reporter.steps_section_title = "上传素材 + 引用出片 + 下载"
    job_id = _job_id()
    spec = settings.effective_spec
    asset_base = settings.asset_base_url or settings.base_url
    reporter.effective_params = {
        "job_id": job_id,
        "base_url": settings.base_url,
        "asset_base_url": asset_base,
        "protocol": settings.protocol,
        "task_tag": settings.task_tag,
        "model": settings.video_model,
        "duration_s": settings.video_duration,
        "resolution": settings.video_resolution,
        "ratio": settings.video_ratio,
        "test_image_url": settings.test_image_url,
        "skip_video": bool(args.skip_video),
        "video_poll_timeout_s": settings.video_poll_timeout,
        "video_poll_interval_s": settings.video_poll_interval,
    }
    reporter.notes = [
        "multipart 族 lite 模板共 3 步：上传本地测试图 → 引用出片 → 下载。",
        "该族素材面无状态机：上传成功即可引用，没有 Processing/Active 轮询；"
        "也无组/列表/更新/删除端点。",
        "素材引用形态随视频报文族：方舟兼容版写 content[].image_url.url=asset://<id>，"
        "原生版写 parts[].image.assetId=<id>（十进制字符串）。",
        "失败不中止：依赖失败步骤的后续步骤记 SKIP（注明前置原因）。",
        "details[].request_id 为网关返回 ID；upstream_request_id 为上游透传 ID（无则为同一值）。",
        "轮询类步骤的每次 HTTP 往返完整保留在 details[].exchanges。",
    ]

    asset_client = MultipartAssetClient(
        asset_base, settings.api_key, timeout=settings.request_timeout,
        recorder=recorder,
        upload_endpoint=spec.get("asset_upload_endpoint") or "/v1/assets",
        query_endpoint=spec.get("asset_query_endpoint") or "/v1/assets/{asset_id}",
    )
    video_client = make_video_client(settings, recorder)

    print("\n" + "=" * 85)
    print("🚀 素材 multipart 直传冒烟测试（lite 3 步）")
    print(f"📁 专属输出目录: {settings.output_dir}")
    print(f"🏷️  任务标识: {settings.task_tag}")
    print(f"🔌 接口协议: {settings.protocol}（asset_family=multipart_file）")
    print(f"🌐 视频端点: {settings.base_url}")
    print(f"🌐 素材端点: {asset_base}")
    print("=" * 85 + "\n")

    asset_id = ""
    video_task_id = None

    def _gate(step, ok: bool, reason: str) -> bool:
        if ok:
            return True
        step.skip(reason)
        _close_step(reporter, step)
        logger.warn(f"⏭️ 步骤 {step.step_no} 跳过：{reason}")
        return False

    try:
        # ========== 步骤 1：multipart 上传本地测试图 ==========
        up = _new_multipart_step(reporter, 1)
        if _gate(up, True, ""):
            try:
                local = _fetch_test_image(settings, logger, url=settings.test_image_url,
                                          dest_name="test_image_source.png")
                logger.step(f"[上传] multipart 上传 {local.name}")
                res, req_up = asset_client.upload_file(str(local), name="smoke_test_image")
                asset_id = str(res.get("id") or "")
                if not asset_id:
                    raise AssertionError(f"上传素材未返回 id: {res}")
                up.finish(True, details=f"AssetId: {asset_id}（已就绪，可直接引用）",
                          request_id=req_up)
                up.resources = {"asset_id": asset_id,
                                "source_url": settings.test_image_url,
                                "uploaded_file": local.name,
                                "bytes": res.get("bytes")}
                _close_step(reporter, up)
                reporter.retained["asset_id"] = asset_id
                reporter.retained["asset_uri"] = f"asset://{asset_id}"
                reporter.retained["asset_source_url"] = settings.test_image_url
                logger.success(f"素材上传成功 | AssetId: {asset_id}")
            except Exception as e:
                up.finish(False, error_message=str(e))
                _close_step(reporter, up)
                logger.error(f"素材上传失败: {e}")

        # ========== 步骤 2：asset:// 引用出片 ==========
        sv = _new_multipart_step(reporter, 2)
        if _gate(sv, not args.skip_video and bool(asset_id),
                 "按 --skip-video 跳过" if args.skip_video else "前置素材上传失败，无法引用出片"):
            submit_body = video_client.build_payload(
                model=settings.video_model, prompt=settings.video_prompt,
                asset_id=asset_id, duration=settings.video_duration,
                resolution=settings.video_resolution, ratio=settings.video_ratio)
            logger.step(f"[出片] 提交任务 | Model={settings.video_model} | asset://{asset_id}")
            try:
                sub_res, req_v = video_client.submit_video_generation(
                    model=settings.video_model, prompt=settings.video_prompt,
                    asset_id=asset_id, duration=settings.video_duration,
                    resolution=settings.video_resolution, ratio=settings.video_ratio)
                video_task_id = sub_res.get("task_id") or sub_res.get("id")
                if not video_task_id:
                    raise AssertionError(f"提交视频未返回 task_id: {sub_res}")
                sv.finish(True, details=f"TaskId: {video_task_id} (已进入队列)", request_id=req_v)
                sv.resources = {"task_id": video_task_id, "asset_id": asset_id,
                                "request_payload": submit_body}
                _close_step(reporter, sv)
                reporter.retained["video_task_id"] = video_task_id
                logger.success(f"视频任务已提交入队 | TaskId: {video_task_id} ({sv.duration}s)")
            except Exception as e:
                sv.finish(False, error_message=str(e))
                _close_step(reporter, sv)
                logger.error(f"视频任务提交失败: {e}")

        # ========== 步骤 3：轮询出片并下载 ==========
        dv = _new_multipart_step(reporter, 3)
        if _gate(dv, bool(video_task_id),
                 "按 --skip-video 跳过" if args.skip_video else "前置视频提交失败，无法轮询"):
            logger.step(f"[出片] 轮询渲染状态（最长等待 {settings.video_poll_timeout}s）...")
            try:
                task_data, video_url, req_dv = video_client.wait_for_video_completed(
                    task_id=video_task_id,
                    timeout=settings.video_poll_timeout,
                    interval=settings.video_poll_interval,
                    callback=lambda st, prog, el: logger.wait(
                        f"  --> 视频生成中: Status={st}, 进度={prog or '-'} (已等待 {el}s)"))
                logger.success(f"视频渲染完成 | URL: {video_url}")
                reporter.retained["video_url"] = video_url
                up_id = upstream_task_id(task_data)
                if up_id:
                    reporter.retained["upstream_task_id"] = up_id

                logger.step(f"下载视频到: {settings.video_output_path}")
                started = time.time()
                size = video_client.download_video(video_url, settings.video_output_path)
                download_s = round(time.time() - started, 2)
                if size <= 0:
                    raise AssertionError("下载的视频文件大小为 0 字节")
                size_mb = round(size / 1024 / 1024, 2)
                sha256 = file_sha256(settings.video_output_path)
                tail = f"视频下载成功: {size_mb} MB | TaskId: {video_task_id}"
                if up_id:
                    tail += f" | 上游任务号: {up_id}"
                dv.finish(True, details=tail, request_id=req_dv)
                dv.resources = {"task_id": video_task_id, "upstream_task_id": up_id,
                                "task_status": str(task_data.get("status", "")),
                                "asset_id": asset_id}
                dv.videos = [{
                    "sha256": sha256,
                    "file": settings.video_output_path.name,
                    "previewable": True,
                    "format": settings.video_output_path.suffix.lstrip(".") or "mp4",
                    "bytes": size,
                }]
                dv.saved_files = [settings.video_output_path.name]
                dv.speed = {"download_ms": round(download_s * 1000)}
                _close_step(reporter, dv)
                reporter.retained["local_video_path"] = str(settings.video_output_path)
                reporter.retained["video_size_mb"] = size_mb
                logger.success(f"视频下载成功 | {size_mb} MB ({dv.duration}s)")
            except Exception as e:
                dv.finish(False, error_message=str(e))
                _close_step(reporter, dv)
                logger.error(f"视频轮询或下载失败: {e}")

        # ========== 虚拟人脸可选段（需配置 face_image_url） ==========
        face_skip = "" if settings.face_image_url else "未配置 face_image_url（虚拟人脸测试图），人脸段跳过"
        fup = _new_multipart_step(reporter, 4)
        face_asset_id = ""
        if _gate(fup, bool(settings.face_image_url), face_skip):
            try:
                dest = _fetch_test_image(settings, logger, url=settings.face_image_url,
                                         dest_name="face_image_source.png")
                resf, reqf = asset_client.upload_file(str(dest), name="smoke_face_image")
                face_asset_id = str(resf.get("id") or "")
                if not face_asset_id:
                    raise AssertionError(f"人脸素材上传未返回 id: {resf}")
                fup.finish(True, details=f"FaceAssetId: {face_asset_id}", request_id=reqf)
                fup.resources = {"face_asset_id": face_asset_id,
                                 "source_url": settings.face_image_url}
                _close_step(reporter, fup)
                reporter.retained["face_asset_id"] = face_asset_id
                logger.success(f"人脸素材上传成功 | AssetId: {face_asset_id}")
            except Exception as e:
                fup.finish(False, error_message=str(e))
                _close_step(reporter, fup)
                logger.error(f"人脸素材上传失败: {e}")

        fdv = _new_multipart_step(reporter, 5)
        if _gate(fdv, bool(face_asset_id) and not args.skip_video,
                 "按 --skip-video 跳过" if args.skip_video else "前置人脸素材上传失败，无法出片"):
            logger.step("[人脸段] 提交人脸参考出片")
            try:
                sub, _ = video_client.submit_video_generation(
                    model=settings.video_model, prompt=settings.video_prompt,
                    asset_id=face_asset_id, duration=settings.video_duration,
                    resolution=settings.video_resolution, ratio=settings.video_ratio)
                fid = sub.get("task_id") or sub.get("id")
                if not fid:
                    raise AssertionError(f"提交未返回 task_id: {sub}")
                reporter.retained["face_video_task_id"] = fid
                task_data, video_url, req_dv = video_client.wait_for_video_completed(
                    task_id=fid, timeout=settings.video_poll_timeout,
                    interval=settings.video_poll_interval)
                face_out = settings.output_dir / "generated_video_face.mp4"
                size = video_client.download_video(video_url, face_out)
                if size <= 0:
                    raise AssertionError("人脸出片下载为 0 字节")
                size_mb = round(size / 1024 / 1024, 2)
                fdv.finish(True, details=f"人脸参考出片成功: {size_mb} MB | TaskId: {fid}",
                           request_id=req_dv)
                fdv.resources = {"task_id": fid, "face_asset_id": face_asset_id}
                fdv.videos = [{
                    "sha256": file_sha256(face_out), "file": face_out.name,
                    "previewable": True, "format": "mp4", "bytes": size,
                }]
                fdv.saved_files = [face_out.name]
                _close_step(reporter, fdv)
                reporter.retained["face_local_video_path"] = str(face_out)
                logger.success(f"人脸参考出片成功 | {size_mb} MB")
            except Exception as e:
                fdv.finish(False, error_message=str(e))
                _close_step(reporter, fdv)
                logger.error(f"人脸参考出片失败: {e}")

    except AssetApiError as e:
        reporter.error = str(e)
        logger.error(str(e))
        return EXIT_FAILED
    except Exception as e:
        reporter.error = f"冒烟测试中断: {e}"
        logger.error(reporter.error)
        return EXIT_FAILED
    finally:
        reporter.finish()
        reporter.save_retained_assets_json(
            settings.retained_assets_path,
            job_id=job_id,
            target={
                "base_url": settings.base_url,
                "api_key_masked": _mask_key(settings.api_key),
                "model": settings.video_model,
                "protocol": settings.protocol,
                "task_tag": settings.task_tag,
            },
            video=({
                "task_id": video_task_id,
                "url": reporter.retained.get("video_url"),
                "status": "succeeded",
                "local_file": settings.video_output_path.name,
            } if reporter.retained.get("video_url") else None),
            methodology=METHODOLOGY_MULTIPART,
        )
        reporter.generate_markdown_report(settings.report_path)

        total = len(reporter.steps)
        print("\n" + "=" * 85)
        print(f"📊 冒烟测试执行完毕！ 步骤总数: {total} | 通过: {reporter.passed} | 失败: {reporter.failed}"
              f" | 跳过: {reporter.skipped}")
        print("=" * 85)
        print(f"📁 产物归档目录:\n   {settings.output_dir.resolve()}")
        print(f"📄 测试报告: {settings.report_path.name}")
        print(f"📦 证据链: {settings.retained_assets_path.name}")
        if settings.video_output_path.exists():
            print(f"🎬 视频产物: {settings.video_output_path.name} "
                  f"({round(settings.video_output_path.stat().st_size / 1024 / 1024, 2)} MB)")
        print("=" * 85 + "\n")

    return EXIT_FAILED if (reporter.failed or reporter.error) else EXIT_OK


def _run_smoke_handle(args: argparse.Namespace, settings: Settings) -> int:
    """句柄族（handle_rest）lite 冒烟：上传素材 → 轮询 Active → 句柄渲染 → 出片下载。

    与 Ark Action 族 12 步的差异：素材面只有上传 + 查询两个动作（无组/列表/更新/
    删除端点），故无隔离删除步骤——"跑完不留痕"由句柄 7 天自过期 + 素材接口不计费
    兜底；失败不中止、skip_video、证据链格式与完整模板同一套。
    """
    settings.prepare_output_dir()
    logger = SmokeLogger(log_file=settings.log_path)
    reporter = SmokeReporter(task_tag=settings.task_tag, output_dir=settings.output_dir)
    recorder = ExchangeRecorder()
    reporter.recorder = recorder
    reporter.retained_note = ("句柄族素材接口无删除端点：上述句柄 7 天自过期、素材接口不计费，"
                              "未执行（也无法执行）删除。")
    reporter.steps_section_title = "上传句柄 + Active 轮询 + 句柄渲染 + 出片下载"
    job_id = _job_id()
    reporter.effective_params = {
        "job_id": job_id,
        "base_url": settings.base_url,
        "protocol": settings.protocol,
        "task_tag": settings.task_tag,
        "model": settings.video_model,
        "duration_s": settings.video_duration,
        "resolution": settings.video_resolution,
        "ratio": settings.video_ratio,
        "test_image_url": settings.test_image_url,
        "skip_video": bool(args.skip_video),
        "request_timeout_s": settings.request_timeout,
        "asset_poll_timeout_s": settings.asset_poll_timeout,
        "asset_poll_interval_s": settings.asset_poll_interval,
        "video_poll_timeout_s": settings.video_poll_timeout,
        "video_poll_interval_s": settings.video_poll_interval,
    }
    reporter.notes = [
        "句柄族 lite 模板共 4 步：上传素材 → 轮询 Active → asset:// 句柄渲染 → 出片下载。",
        "该协议素材接口无删除端点：句柄 7 天自过期、素材接口不计费，不执行隔离删除。",
        "失败不中止：依赖失败步骤的后续步骤记 SKIP（注明前置原因）。",
        "details[].request_id 为网关返回 ID；upstream_request_id 为上游透传 ID（无则为同一值）。",
        "轮询类步骤的每次 HTTP 往返完整保留在 details[].exchanges。",
    ]

    spec = settings.effective_spec
    print("\n" + "=" * 85)
    print("🚀 句柄族素材与视频生成冒烟测试（lite 4 步）")
    print(f"📁 专属输出目录: {settings.output_dir}")
    print(f"🏷️  任务标识: {settings.task_tag}")
    print(f"🔌 接口协议: {settings.protocol}（asset_family=handle_rest）")
    print(f"🌐 服务端点: {settings.base_url}")
    print("=" * 85 + "\n")

    handle_client = HandleClient(base_url=settings.base_url, api_key=settings.api_key,
                                 timeout=settings.request_timeout, recorder=recorder,
                                 endpoint=spec.get("handle_endpoint", "/v2/sd-max/assets"))
    video_client = make_video_client(settings, recorder)

    retained_handle_id = None
    video_task_id = None
    video_metrics: Dict[str, Any] = {}

    def _gate(step, ok: bool, reason: str) -> bool:
        if ok:
            return True
        step.skip(reason)
        _close_step(reporter, step)
        logger.warn(f"⏭️ 步骤 {step.step_no} 跳过：{reason}")
        return False

    try:
        # ========== 步骤 1：上传素材句柄 ==========

        s1 = _new_lite_step(reporter, 1)
        handle_name = f"smoke_handle_{settings.task_tag}_{int(time.time())}"[:60]
        logger.step(f"[句柄 1/2] UploadAsset | URL: {settings.test_image_url} | 名称: {handle_name}")
        try:
            res1, req1 = handle_client.upload_asset(url=settings.test_image_url,
                                                    asset_type="Image", name=handle_name)
            retained_handle_id = res1.get("Id")
            if not retained_handle_id or not retained_handle_id.startswith("mva-"):
                raise AssertionError(f"返回句柄 Id 格式异常（应为 mva- 前缀）: {retained_handle_id}")
            s1.finish(True, details=f"HandleId: {retained_handle_id} | Ref: {res1.get('Ref')}",
                      request_id=req1)
            s1.resources = {"handle_id": retained_handle_id, "ref": res1.get("Ref"),
                            "name": handle_name, "asset_type": "Image",
                            "source_url": settings.test_image_url,
                            "initial_status": res1.get("Status")}
            _close_step(reporter, s1)
            reporter.retained["handle_id"] = retained_handle_id
            reporter.retained["handle_ref"] = res1.get("Ref")
            reporter.retained["handle_name"] = handle_name
            reporter.retained["handle_source_url"] = settings.test_image_url
            logger.success(f"UploadAsset 成功 | HandleId: {retained_handle_id} ({s1.duration}s)")
        except Exception as e:
            s1.finish(False, error_message=str(e))
            _close_step(reporter, s1)
            logger.error(f"UploadAsset 失败: {e}")

        # ========== 步骤 2：轮询句柄至 Active 并核验属性 ==========

        s2 = _new_lite_step(reporter, 2)
        if _gate(s2, retained_handle_id, "前置 UploadAsset 失败，无法执行"):
            logger.step(f"[句柄 2/2] GetAsset | Id: {retained_handle_id}")
            try:
                logger.step("等待素材异步处理就绪（轮询至 Status=Active）...")
                handle_client.wait_for_active(
                    handle_id=retained_handle_id,
                    timeout=settings.asset_poll_timeout,
                    interval=settings.asset_poll_interval,
                    callback=lambda st, el: logger.wait(f"  --> 句柄状态: {st} (已耗时 {el}s)"))
                res2, req2 = handle_client.get_asset(retained_handle_id)
                if res2.get("Id") != retained_handle_id:
                    raise AssertionError(f"句柄详情 Id 不匹配: {res2.get('Id')}")
                if res2.get("Status") != "Active":
                    raise AssertionError(f"句柄状态异常: {res2.get('Status')}")
                if res2.get("AssetType") != "Image":
                    raise AssertionError(f"素材类型不匹配: {res2.get('AssetType')}")
                if not res2.get("URL"):
                    raise AssertionError("素材源 URL 为空")
                s2.finish(True, details=f"Status=Active, Type=Image, Ref={res2.get('Ref')}",
                          request_id=req2)
                s2.resources = {k: res2.get(k) for k in
                                ("Id", "Ref", "Name", "AssetType", "Status", "URL")}
                _close_step(reporter, s2)
                reporter.retained["handle_status"] = res2.get("Status")
                logger.success(f"GetAsset 成功 | 句柄已就绪 ({s2.duration}s)")
            except Exception as e:
                s2.finish(False, error_message=str(e))
                _close_step(reporter, s2)
                logger.error(f"GetAsset 失败（含轮询至 Active）: {e}")

        # ========== 步骤 3/4：句柄渲染与出片下载 ==========

        if args.skip_video:
            for no in (3, 4):
                step = _new_lite_step(reporter, no)
                step.skip("按 --skip-video 跳过")
                _close_step(reporter, step)
            logger.warn("⏩ 指定 --skip-video，跳过视频生成与下载")
        else:
            sv = _new_lite_step(reporter, 3)
            if _gate(sv, retained_handle_id, "前置 UploadAsset 失败，无法执行"):
                submit_body = video_client.build_payload(
                    model=settings.video_model, prompt=settings.video_prompt,
                    asset_id=retained_handle_id, duration=settings.video_duration,
                    resolution=settings.video_resolution, ratio=settings.video_ratio)
                logger.step(f"[视频 1/2] 提交任务 | Model={settings.video_model} | 引用 asset://{retained_handle_id}")
                try:
                    sub_res, req_v = video_client.submit_video_generation(
                        model=settings.video_model,
                        prompt=settings.video_prompt,
                        asset_id=retained_handle_id,
                        duration=settings.video_duration,
                        resolution=settings.video_resolution,
                        ratio=settings.video_ratio)
                    video_task_id = sub_res.get("task_id") or sub_res.get("id")
                    if not video_task_id:
                        raise AssertionError(f"提交视频未返回 task_id: {sub_res}")
                    sv.finish(True, details=f"TaskId: {video_task_id} (已进入队列)", request_id=req_v)
                    sv.resources = {"task_id": video_task_id, "handle_id": retained_handle_id,
                                    "asset_uri": f"asset://{retained_handle_id}",
                                    "request_payload": submit_body}
                    _close_step(reporter, sv)
                    reporter.retained["video_task_id"] = video_task_id
                    logger.success(f"视频任务已提交入队 | TaskId: {video_task_id} ({sv.duration}s)")
                except Exception as e:
                    sv.finish(False, error_message=str(e))
                    _close_step(reporter, sv)
                    logger.error(f"视频任务提交失败: {e}")

            dv = _new_lite_step(reporter, 4)
            if _gate(dv, video_task_id, "前置视频提交失败，无法轮询"):
                logger.step(f"[视频 2/2] 轮询渲染状态（最长等待 {settings.video_poll_timeout}s）...")
                try:
                    task_data, video_url, req_dv = video_client.wait_for_video_completed(
                        task_id=video_task_id,
                        timeout=settings.video_poll_timeout,
                        interval=settings.video_poll_interval,
                        callback=lambda st, prog, el: logger.wait(
                            f"  --> 视频生成中: Status={st}, 进度={prog or '-'} (已等待 {el}s)"))
                    logger.success(f"视频渲染完成 | URL: {video_url}")
                    reporter.retained["video_url"] = video_url
                    up_id = upstream_task_id(task_data)
                    if up_id:
                        reporter.retained["upstream_task_id"] = up_id

                    logger.step(f"下载视频到: {settings.video_output_path}")
                    download_started = time.time()
                    size = video_client.download_video(video_url, settings.video_output_path)
                    download_s = round(time.time() - download_started, 2)
                    if size <= 0:
                        raise AssertionError("下载的视频文件大小为 0 字节")
                    size_mb = round(size / 1024 / 1024, 2)
                    sha256 = file_sha256(settings.video_output_path)
                    up_id = upstream_task_id(task_data)
                    detail_tail = f"视频下载成功: {size_mb} MB | TaskId: {video_task_id}"
                    if up_id:
                        detail_tail += f" | 上游任务号: {up_id}"
                    dv.finish(True, details=detail_tail, request_id=req_dv)
                    dv.resources = {"task_id": video_task_id, "handle_id": retained_handle_id,
                                    "upstream_task_id": up_id,
                                    "task_status": str(task_data.get("status", ""))}
                    dv.videos = [{
                        "sha256": sha256,
                        "file": settings.video_output_path.name,
                        "previewable": True,
                        "format": settings.video_output_path.suffix.lstrip(".") or "mp4",
                        "bytes": size,
                    }]
                    dv.saved_files = [settings.video_output_path.name]
                    dv.speed = {"download_ms": round(download_s * 1000)}
                    _close_step(reporter, dv)
                    reporter.retained["local_video_path"] = str(settings.video_output_path)
                    reporter.retained["video_size_mb"] = size_mb
                    video_metrics = {
                        "task_id": video_task_id,
                        "status": str(task_data.get("status", "")),
                        "url": video_url,
                        "file": settings.video_output_path.name,
                        "sha256": sha256,
                        "bytes": size,
                        "download_ms": round(download_s * 1000),
                        "render_s": round(dv.duration - download_s, 2),
                    }
                    logger.success(f"视频下载成功 | {size_mb} MB ({dv.duration}s)")
                except Exception as e:
                    dv.finish(False, error_message=str(e))
                    _close_step(reporter, dv)
                    logger.error(f"视频轮询或下载失败: {e}")

        # ========== 虚拟人脸段（可选段 5/6：需配置 face_image_url） ==========
        face_skip_reason = "" if settings.face_image_url else "未配置 face_image_url（虚拟人脸测试图），人脸段跳过"
        face_handle_id = None

        s5f = _new_lite_step(reporter, 5)
        if face_skip_reason:
            s5f.skip(face_skip_reason)
            _close_step(reporter, s5f)
            logger.warn(f"⏭️ 步骤 5 跳过：{face_skip_reason}")
        else:
            face_name = f"smoke_face_handle_{int(time.time())}"[:60]
            logger.step(f"[人脸段 1/2] UploadAsset | URL: {settings.face_image_url} | 名称: {face_name}")
            try:
                resf, reqf = handle_client.upload_asset(url=settings.face_image_url,
                                                        asset_type="Image", name=face_name)
                face_handle_id = resf.get("Id")
                if not face_handle_id or not face_handle_id.startswith("mva-"):
                    raise AssertionError(f"返回句柄 Id 格式异常（应为 mva- 前缀）: {face_handle_id}")
                handle_client.wait_for_active(
                    handle_id=face_handle_id, timeout=settings.asset_poll_timeout,
                    interval=settings.asset_poll_interval,
                    callback=lambda st, el: logger.wait(f"  --> 句柄状态: {st} (已耗时 {el}s)"))
                s5f.finish(True, details=f"HandleId: {face_handle_id} | Status=Active", request_id=reqf)
                s5f.resources = {"face_handle_id": face_handle_id, "source_url": settings.face_image_url}
                _close_step(reporter, s5f)
                reporter.retained["face_handle_id"] = face_handle_id
                logger.success(f"人脸素材句柄已就绪 ({s5f.duration}s)")
            except Exception as e:
                s5f.finish(False, error_message=str(e))
                _close_step(reporter, s5f)
                logger.error(f"人脸素材上传失败: {e}")
                face_skip_reason = "前置人脸素材上传失败，无法执行"

        s6f = _new_lite_step(reporter, 6)
        if face_skip_reason:
            s6f.skip(face_skip_reason)
            _close_step(reporter, s6f)
            logger.warn(f"⏭️ 步骤 6 跳过：{face_skip_reason}")
        elif args.skip_video:
            s6f.skip("按 --skip-video 跳过")
            _close_step(reporter, s6f)
            logger.warn("⏭️ 指定 --skip-video，虚拟人脸出片步跳过")
        elif _gate(s6f, face_handle_id, "前置人脸素材上传失败，无法执行"):
            face_video_path = settings.video_output_path.parent / "generated_video_face.mp4"
            logger.step(f"[人脸段 2/2] asset://{face_handle_id} 提交并轮询出片...")
            try:
                sub_res, req_fv = video_client.submit_video_generation(
                    model=settings.video_model, prompt=settings.video_prompt,
                    asset_id=face_handle_id, duration=settings.video_duration,
                    resolution=settings.video_resolution, ratio=settings.video_ratio)
                face_task_id = sub_res.get("task_id") or sub_res.get("id")
                if not face_task_id:
                    raise AssertionError(f"提交视频未返回 task_id: {sub_res}")
                task_data, video_url, req_fd = video_client.wait_for_video_completed(
                    task_id=face_task_id,
                    timeout=settings.video_poll_timeout,
                    interval=settings.video_poll_interval,
                    callback=lambda st, prog, el: logger.wait(
                        f"  --> 人脸参考视频生成中: Status={st} (已等待 {el}s)"))
                size = video_client.download_video(video_url, face_video_path)
                if size <= 0:
                    raise AssertionError("下载的人脸参考视频大小为 0 字节")
                s6f.finish(True, details=f"人脸参考出片成功: {face_task_id} | "
                           f"{round(size / 1024 / 1024, 2)} MB", request_id=req_fd)
                s6f.resources = {"face_handle_id": face_handle_id, "task_id": face_task_id,
                                 "face_video": face_video_path.name}
                s6f.videos = [{"file": face_video_path.name, "bytes": size, "previewable": True,
                               "format": face_video_path.suffix.lstrip(".") or "mp4",
                               "sha256": file_sha256(face_video_path)}]
                s6f.saved_files = [face_video_path.name]
                _close_step(reporter, s6f)
                reporter.retained["face_video_task_id"] = face_task_id
                logger.success(f"虚拟人脸参考出片成功 ({s6f.duration}s)")
            except Exception as e:
                s6f.finish(False, error_message=str(e))
                _close_step(reporter, s6f)
                logger.error(f"虚拟人脸参考出片失败: {e}")

    except AssetApiError as e:
        reporter.error = str(e)
        logger.error(str(e))
        return EXIT_FAILED
    except Exception as e:
        reporter.error = f"冒烟测试中断: {e}"
        logger.error(reporter.error)
        return EXIT_FAILED
    finally:
        reporter.finish()
        reporter.save_retained_assets_json(
            settings.retained_assets_path,
            job_id=job_id,
            target={
                "base_url": settings.base_url,
                "api_key_masked": _mask_key(settings.api_key),
                "model": settings.video_model,
                "protocol": "handle-rest-asset",
                "api_protocol": settings.protocol,
                "task_tag": settings.task_tag,
            },
            methodology=METHODOLOGY_HANDLE,
        )
        reporter.generate_markdown_report(settings.report_path)

        total = len(reporter.steps)
        print("\n" + "=" * 85)
        print(f"📊 冒烟测试执行完毕！ 步骤总数: {total} | 通过: {reporter.passed} | 失败: {reporter.failed}"
              f" | 跳过: {reporter.skipped}")
        print("=" * 85)
        print(f"📁 产物归档目录:\n   {settings.output_dir.resolve()}")
        print(f"📄 测试报告: {settings.report_path.name}")
        print(f"📦 证据链: {settings.retained_assets_path.name}")
        if settings.video_output_path.exists():
            print(f"🎬 视频产物: {settings.video_output_path.name} "
                  f"({round(settings.video_output_path.stat().st_size / 1024 / 1024, 2)} MB)")
        print("=" * 85 + "\n")

    return EXIT_FAILED if (reporter.failed or reporter.error) else EXIT_OK


def _mask_key(key: str) -> str:
    if not key:
        return ""
    if len(key) <= 8:
        return "***"
    return f"{key[:5]}***{key[-4:]}"


def main(argv=None) -> int:
    ensure_utf8_stdio()
    args = _parse_args(argv)
    if args.list_protocols:
        import json
        print(json.dumps(protocol_catalog(), ensure_ascii=False))
        return EXIT_OK
    try:
        return run_smoke(args)
    except HeaderValueError as exc:
        # 凭据/请求头编码错误：消息只含字段名与位置，不含密钥原文，可直接展示
        print(f"❌ {exc}", file=sys.stderr)
        return EXIT_CONFIG
    except (ValueError, TypeError, OSError) as exc:
        # 配置错误保持 CLI 的退出码约定；不打印配置原文或可能包含密钥的异常值。
        print(f"❌ 配置加载失败（{type(exc).__name__}），请检查 YAML 字段类型与文件权限", file=sys.stderr)
        return EXIT_CONFIG
