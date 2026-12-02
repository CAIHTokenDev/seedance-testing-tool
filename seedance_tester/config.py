"""加载与校验 config.yaml，解析 ${ENV_VAR} 占位，规整 models 列表为待测目标队列。

设计要点：
- 一份 config 可含多个模型/渠道（`models:` 列表），工具串行逐个测试。
- 渠道敏感信息（api_key）支持 `${ENV_VAR}` 占位，运行时从环境变量读取，避免明文落盘。
- 所有目标共享顶层 `run:` 段（suite/repeats/output_root 等）。
"""
from __future__ import annotations

import os
import re
import warnings
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional

import yaml

_ENV_RE = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)\}")

# 支持的测试分辨率（宽×高）。config 的 run.resolution / 目标级 resolution 用它校验。
RESOLUTIONS = {
    "480p": (854, 480), "720p": (1280, 720), "768p": (1366, 768),
    "1080p": (1920, 1080), "2k": (2048, 1152),
    "1440p": (2560, 1440), "2160p": (3840, 2160),
}


_ASPECT_RE = re.compile(r"^\d{1,2}:\d{1,2}$")


def _parse_aspect_ratio(v: Any, where: str) -> str:
    if v in (None, ""):
        return "16:9"
    s = str(v).strip()
    if s == "adaptive" or _ASPECT_RE.match(s):
        return s
    raise ValueError(f"{where} 的 aspect_ratio 无效: {v!r}（须为 N:M 或 adaptive）")


def ratio_dims(w: int, h: int, ar: str):
    """按画幅比调整 16:9 基准宽高：9:16 互换、1:1 取短边、4:3/21:9 保高度档缩放。
    供请求宽高与用例兑现下限（min_width/min_height）共用。"""
    if ar == "9:16":
        return h, w
    if ar == "1:1":
        return h, h
    if ar == "4:3":
        return int(h * 4 / 3), h
    if ar == "21:9":
        return int(h * 21 / 9), h
    return w, h


def _parse_resolution(v: Any, where: str) -> Optional[str]:
    """校验分辨率写法（不填返回 None=用 prompts.json 用例各自的分辨率）。"""
    if v in (None, ""):
        return None
    r = str(v).strip().lower()
    if r not in RESOLUTIONS:
        raise ValueError(f"{where} 的 resolution 无效: {v!r}，可选 {' | '.join(RESOLUTIONS)}")
    return r


def expand_env(value: Any) -> Any:
    """递归地把字符串里的 ${VAR} 替换为环境变量值（缺失则替换为空串）。

    公开给 ``asset_smoke.settings`` 复用，避免两处各写一份正则后行为分叉。
    """
    if isinstance(value, str):
        return _ENV_RE.sub(lambda m: os.environ.get(m.group(1), ""), value)
    if isinstance(value, dict):
        return {k: expand_env(v) for k, v in value.items()}
    if isinstance(value, list):
        return [expand_env(v) for v in value]
    return value


def _expand_env(value: Any) -> Any:
    """兼容旧调用点。"""
    return expand_env(value)


# api.type 的全部合法值。这是唯一权威清单：config._parse_api 与 single --target-json
# 的入口校验都必须引用本常量——曾经两处各自硬编码，新增 qianfan 时漏改 single.py
# 导致平台传 qianfan 被入口拒收（2026-10-13）。
VALID_API_TYPES = ("ark", "ark-lytokens", "openai_video", "minimax", "qianfan",
                   "wan", "wan-dashscope", "seedance-max", "doubao-seedance-max", "channel", "mock")


@dataclass
class ApiConf:
    type: str = "ark"           # 取值见 VALID_API_TYPES（必填，不自动探测）
    submit_path: str = ""
    query_path: str = ""
    timeout_s: int = 60
    poll_interval_s: int = 5
    max_wait_s: int = 900
    channel_profile: str = ""
    protocol_profile: Dict[str, Any] = field(default_factory=dict)
    ark_access_key: str = field(default="", repr=False)
    ark_secret_key: str = field(default="", repr=False)


@dataclass
class BaselineConf:
    bitrate_kbps_ref: Optional[float] = None
    sharpness_ref: Optional[float] = None
    latency_p50_ref: Optional[float] = None  # 时延打分满格参考（P50 秒）；留空用内置 300s


@dataclass
class VlmConf:
    enabled: bool = False
    base_url: str = ""
    model: str = ""
    api_key: str = ""


@dataclass
class Target:
    """一个待测目标（一个渠道的一个模型）。"""
    channel: str
    base_url: str
    model: str
    api_key: str = ""
    group: str = ""
    api: ApiConf = field(default_factory=ApiConf)
    baseline: BaselineConf = field(default_factory=BaselineConf)
    vlm: VlmConf = field(default_factory=VlmConf)
    mock: Dict[str, Any] = field(default_factory=dict)  # demo 用：本地合成参数
    resolution: Optional[str] = None  # 该目标的测试分辨率覆盖（> run.resolution > 用例默认）
    # 画幅比（16:9 默认；9:16/1:1/4:3/21:9/adaptive）：显式发送以稳定尺寸核对与
    # 计费审计基线——不发时渠道用自家默认画幅，同档位出片宽高不可比。
    aspect_ratio: str = "16:9"

    @property
    def slug(self) -> str:
        """用于目录/文件命名的安全标识。"""
        def clean(s: str) -> str:
            return re.sub(r"[^A-Za-z0-9._-]+", "-", s).strip("-") or "x"
        return f"{clean(self.channel)}__{clean(self.model)}"


@dataclass
class RunConf:
    suite: str = "full"           # quick | full
    repeats: int = 3              # 混池重复检测次数
    output_root: str = "output"
    prompts_path: str = "prompts.json"
    save_videos: bool = True
    save_frames: bool = True
    baselines_dir: str = "baselines"  # 固化值统一输出文件夹（--save-baseline 写入其下 baselines.yaml，人工抄进 config 生效）
    latency_ref_s: Optional[float] = None  # 稳定性时延参考（P50 满格秒数）：留空用内置 300s；
    # 固化轮会记录 latency_p50_ref（官方口径实测），抄到这里按官方直连的时延打分


@dataclass
class ImageAssetConf:
    url: str = field(default="", repr=False)
    path: str = field(default="", repr=False)


@dataclass
class CapabilitiesConf:
    duration_s: int = 5
    control_image: ImageAssetConf = field(default_factory=ImageAssetConf)


def _parse_capabilities(d: Any) -> CapabilitiesConf:
    if d is None:
        return CapabilitiesConf()
    if not isinstance(d, dict):
        raise ValueError("capabilities 必须为对象")
    if "face_image" in d:
        raise ValueError("capabilities.face_image 已移除，请删除该配置块；不会读取或发送其素材")
    duration = d.get("duration_s", 5)
    if isinstance(duration, bool) or not isinstance(duration, int) or not 1 <= duration <= 30:
        raise ValueError("capabilities.duration_s 必须为 1-30 的整数")

    def asset(key: str) -> ImageAssetConf:
        value = d.get(key) or {}
        if not isinstance(value, dict):
            raise ValueError(f"capabilities.{key} 必须为对象")
        for name in ("url", "path"):
            if not isinstance(value.get(name, ""), str):
                raise ValueError(f"capabilities.{key}.{name} 必须为字符串")
        if "authorized" in value:
            raise ValueError(f"capabilities.{key}.authorized 已移除，请删除该字段")
        return ImageAssetConf(url=value.get("url", "").strip(),
                              path=value.get("path", "").strip())

    return CapabilitiesConf(duration_s=duration, control_image=asset("control_image"))


@dataclass
class Config:
    run: RunConf
    targets: List[Target]
    raw: Dict[str, Any] = field(default_factory=dict)
    config_path: str = ""
    capabilities: CapabilitiesConf = field(default_factory=CapabilitiesConf)


def _parse_api(d: Dict[str, Any]) -> ApiConf:
    d = d or {}
    t = str(d.get("type", "") or "").strip().lower()
    if t in ("openai", "openai-video"):
        t = "openai_video"
    if t in ("minimax_video", "minimax-video", "minimax-h3"):
        t = "minimax"
    valid = VALID_API_TYPES
    if t not in valid:
        raise ValueError(
            f"api.type 必填且必须为 {' | '.join(valid)}（当前: {d.get('type')!r}）。"
            "\n  ark          → 火山方舟风格 /api/v3/contents/generations/tasks"
            "\n  ark-lytokens → lytokens Ark 兼容（同 Ark 路径，仅 JSON 携参，不发 fps）"
            "\n  openai_video → OpenAI 风格 /v1/video/generations（或 submit_path 用 /videos）"
            "\n  minimax      → MiniMax V2 风格 /v2/video_generation"
            "\n  qianfan      → 百度千帆 Fire 系列（Seedance）/beta/video/generations/qianfan-video/fireseries"
            "\n  mock         → 本地合成演练"
            "\n不确定填什么：先跑 python newapi_smoke.py --api-type auto 自动适配，"
            "按打印结果回填。"
        )
    return ApiConf(
        type=t,
        channel_profile=str(d.get("channel_profile", "") or ""),
        protocol_profile=d.get("protocol_profile", {}),
        ark_access_key=d.get("ark_access_key", ""),
        ark_secret_key=d.get("ark_secret_key", ""),
        submit_path=str(d.get("submit_path", "") or ""),
        query_path=str(d.get("query_path", "") or ""),
        timeout_s=int(d.get("timeout_s", 60)),
        poll_interval_s=int(d.get("poll_interval_s", 5)),
        max_wait_s=int(d.get("max_wait_s", 900)),
    )


def _parse_baseline(d: Dict[str, Any]) -> BaselineConf:
    d = d or {}
    return BaselineConf(
        bitrate_kbps_ref=d.get("bitrate_kbps_ref"),
        sharpness_ref=d.get("sharpness_ref"),
        latency_p50_ref=(float(d["latency_p50_ref"])
                         if d.get("latency_p50_ref") not in (None, "") else None),
    )


def _parse_vlm(d: Dict[str, Any]) -> VlmConf:
    d = d or {}
    return VlmConf(
        enabled=bool(d.get("enabled", False)),
        base_url=str(d.get("base_url", "") or ""),
        model=str(d.get("model", "") or ""),
        api_key=str(d.get("api_key", "") or ""),
    )


def load_config(path: str) -> Config:
    p = Path(path)
    if not p.exists():
        raise FileNotFoundError(f"配置文件不存在: {path}")
    raw = yaml.safe_load(p.read_text(encoding="utf-8")) or {}
    raw = _expand_env(raw)

    run_d = raw.get("run", {}) or {}
    if "detect_upscale" in run_d:
        warnings.warn("run.detect_upscale 已移除并忽略（未启用超分检测）。",
                      UserWarning, stacklevel=2)
    run = RunConf(
        suite=str(run_d.get("suite", "full")).lower(),
        repeats=int(run_d.get("repeats", 3)),
        output_root=str(run_d.get("output_root", "output")),
        prompts_path=str(run_d.get("prompts_path", "prompts.json")),
        save_videos=bool(run_d.get("save_videos", True)),
        save_frames=bool(run_d.get("save_frames", True)),
        baselines_dir=str(run_d.get("baselines_dir", "baselines")),
    )
    if run_d.get("resolution") not in (None, ""):
        raise ValueError(
            f"run.resolution 已移除——分辨率只按目标配置（models[].resolution）。"
            f"检测到 run.resolution: {run_d.get('resolution')!r}，"
            "把它挪到对应目标的 resolution: 字段。")

    models = raw.get("models") or []
    if not isinstance(models, list) or not models:
        raise ValueError("config 缺少非空的 `models:` 列表")

    targets: List[Target] = []
    for i, m in enumerate(models):
        if not isinstance(m, dict):
            raise ValueError(f"models[{i}] 必须是对象")
        channel = str(m.get("channel", f"ch{i}"))
        base_url = str(m.get("base_url", "") or "").rstrip("/")
        model = str(m.get("model", "") or "")
        api = _parse_api(m.get("api"))
        if api.type != "mock":
            if not base_url:
                raise ValueError(f"models[{i}] ({channel}) 缺少 base_url")
            if not model:
                raise ValueError(f"models[{i}] ({channel}) 缺少 model")
        else:
            # mock 目标允许无 base_url/model，给个默认便于命名
            base_url = base_url or "mock://local"
            model = model or "mock-seedance"
        targets.append(Target(
            channel=channel,
            base_url=base_url,
            model=model,
            api_key=str(m.get("api_key", "") or ""),
            group=str(m.get("group", "") or ""),
            api=api,
            baseline=_parse_baseline(m.get("baseline")),
            vlm=_parse_vlm(m.get("vlm")),
            mock=m.get("mock", {}) or {},
            resolution=_parse_resolution(m.get("resolution"),
                                         f"models[{i}] ({channel}) resolution"),
            aspect_ratio=_parse_aspect_ratio(m.get("aspect_ratio"),
                                             f"models[{i}] ({channel}) aspect_ratio"),
        ))

    # 注意：baselines/baselines.yaml 是固化轮的输出记录，运行时不读——
    # 生效的基线只来自 config 内显式填写的 baseline:（留空用内置默认值）
    return Config(run=run, targets=targets, raw=raw, config_path=str(p),
                  capabilities=_parse_capabilities(raw.get("capabilities")))
