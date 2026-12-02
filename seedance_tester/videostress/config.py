"""配置解析与数据结构 (Configuration Parser and Models)

支持解析 AIPerf 标准 YAML 配置文件（涵盖文生视频 T2V 与视频理解 VLM），
并提供简洁灵活的参数覆盖与导出能力。
"""

from __future__ import annotations

import copy
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
import yaml


@dataclass
class ModelConfig:
    """被测模型配置"""
    name: str = "Wan-AI/Wan2.1-T2V-1.3B-Diffusers"


@dataclass
class EndpointConfig:
    """目标服务端接口配置"""
    url: str = "http://localhost:30010"
    type: str = "video_generation"  # "video_generation" | "chat"
    protocol: str = "standard_t2v"  # "standard_t2v" | "ark" | "ark-lytokens" | "openai_video" | "minimax" | "qianfan" | "wan" | "wan-dashscope" | "seedance-max" | "doubao-seedance-max"
    streaming: bool = True          # 对 chat/completions 启用 SSE 流式
    timeout: float = 600.0          # 请求总超时时间（秒）
    poll_interval: float = 0.8      # 轮询探测间隔时间（秒）
    submit_path: str | None = None  # 自定义任务提交子路径 (覆盖协议默认值)
    query_path: str | None = None   # 自定义任务查询子路径 (覆盖协议默认值)
    extra: dict[str, Any] = field(default_factory=dict)  # size, seconds, fps 等附加参数
    download_video_content: bool = False  # 是否在文生视频完成之后主动下载视频文件
    verify_billing: bool = False    # 是否开启 Seedance Token 计费合规审计
    expected_fps: float = 24.0      # 计费核对参考帧率 (默认 24fps)
    api_key: str | None = None      # 鉴权 Token (Bearer)
    headers: dict[str, str] = field(default_factory=dict)  # 自定义 HTTP Headers
    channel_profile: str = ""
    protocol_profile: dict[str, Any] = field(default_factory=dict)
    ark_access_key: str = field(default="", repr=False)
    ark_secret_key: str = field(default="", repr=False)


@dataclass
class VideoConfig:
    """多模态合成视频参数"""
    batch_size: int = 1
    width: int = 640
    height: int = 480
    fps: int = 4
    duration: float = 5.0
    format: str = "webm"            # webm | mp4
    synth_type: str = "moving_shapes"  # moving_shapes | grid_clock | noise


@dataclass
class DatasetConfig:
    """测试数据集配置"""
    type: str = "file"              # "file" | "synthetic"
    path: str | None = None         # 提示词文件路径 (.jsonl / .txt / .json)
    format: str = "single_turn"
    sampling: str = "sequential"    # "sequential" | "random"
    entries: int = 20               # 合成样本数量
    isl: int = 50                   # 提示词输入 Token 均值 (Input Sequence Length)
    osl: int = 128                  # 输出 Token 均值 (Output Sequence Length)
    video: VideoConfig | None = None
    custom_video_path: str | None = None  # 本地真实视频文件路径（可选）


@dataclass
class ConcurrencyRampConfig:
    """平滑爬坡配置"""
    duration: float = 0.0           # 爬坡时长（秒）
    strategy: str = "linear"        # "linear" 匀速线性爬坡


@dataclass
class PhaseConfig:
    """压测执行阶段配置"""
    name: str = "profiling"
    kind: str = "profiling"         # "warmup" (预热) | "profiling" (正式压测)
    concurrency: int = 2            # 压测并发总数
    prefill_concurrency: int | None = None  # 【多模态专有】限制处于 Prefill 视觉编码的并发数
    requests: int | None = 10       # 停止条件一：按完成请求数
    duration: float | None = None   # 停止条件二：按运行总时长（秒）
    grace_period: float = 30.0      # 配合 duration 使用的在途缓冲收尾时间（秒）
    concurrency_ramp: ConcurrencyRampConfig | None = None
    sla: dict[str, Any] | None = None  # SLA 红线规则字典


@dataclass
class SweepConfig:
    """并发梯度扫描配置 (Grid Sweep)"""
    type: str = "grid"
    enabled: bool = False
    parameters: dict[str, list[Any]] = field(default_factory=dict)


@dataclass
class BenchmarkConfig:
    """全量压测任务配置"""
    model: ModelConfig = field(default_factory=ModelConfig)
    endpoint: EndpointConfig = field(default_factory=EndpointConfig)
    dataset: DatasetConfig = field(default_factory=DatasetConfig)
    phases: list[PhaseConfig] = field(default_factory=list)
    sweep: SweepConfig = field(default_factory=SweepConfig)
    config_path: Path | None = None

    @property
    def is_video_understanding(self) -> bool:
        """是否为多模态视频理解 (VLM) 任务"""
        return self.endpoint.type in ("chat", "vlm", "video_understanding", "chat_completions")

    @property
    def is_video_generation(self) -> bool:
        """是否为文生视频 (T2V) 任务"""
        if self.is_video_understanding:
            return False
        known_protocols = ("standard_t2v", "ark", "ark-lytokens", "volcengine", "lytokens", "openai_video", "openai", "minimax", "qianfan", "wan", "wan-dashscope", "seedance-max", "doubao-seedance-max")
        return (
            self.endpoint.type in ("video_generation", "videos", "t2v")
            or self.endpoint.type in known_protocols
            or (self.endpoint.protocol in known_protocols)
        )

    def get_warmup_phase(self) -> PhaseConfig | None:
        """获取预热阶段配置"""
        for p in self.phases:
            if p.kind == "warmup" or p.name == "warmup":
                return p
        return None

    def get_profiling_phase(self) -> PhaseConfig:
        """获取正式压测阶段配置"""
        for p in self.phases:
            if p.kind == "profiling" or p.name == "profiling":
                return p
        # 如果未明确指定 profiling，则默认取最后一个 phase 或新建一个
        if self.phases:
            return self.phases[-1]
        default_phase = PhaseConfig(name="profiling", kind="profiling", concurrency=2, requests=10)
        self.phases.append(default_phase)
        return default_phase

    def clone_with_concurrency(self, concurrency: int, prefill_concurrency: int | None = None) -> BenchmarkConfig:
        """克隆配置并覆盖正式压测阶段的并发设置（用于 Sweep）"""
        new_config = copy.deepcopy(self)
        prof_phase = new_config.get_profiling_phase()
        prof_phase.concurrency = concurrency
        if prefill_concurrency is not None:
            prof_phase.prefill_concurrency = prefill_concurrency
        return new_config


def parse_config(data: dict[str, Any], config_file_path: Path | None = None) -> BenchmarkConfig:
    """将字典对象解析为 BenchmarkConfig"""
    # 兼容 AIPerf 外层结构: benchmark, sweep
    bm_data = data.get("benchmark", data)

    # 1. 解析 Model
    model_val = bm_data.get("model", "Wan-AI/Wan2.1-T2V-1.3B-Diffusers")
    if isinstance(model_val, dict):
        model_name = model_val.get("name", "unknown_model")
    else:
        model_name = str(model_val)
    model_cfg = ModelConfig(name=model_name)

    # 2. 解析 Endpoint
    ep_data = bm_data.get("endpoint", {})
    raw_type = str(ep_data.get("type", "video_generation")).lower()
    raw_protocol = ep_data.get("protocol")

    # 智能协议推导：若 type 传入了具体协议名称 (如 ark, minimax)，自动映射为文生视频大类并设置 protocol
    protocol_aliases = ("ark", "ark-lytokens", "volcengine", "lytokens", "openai_video", "openai", "minimax", "qianfan", "wan", "wan-dashscope", "seedance-max", "doubao-seedance-max", "standard_t2v")
    if not raw_protocol and raw_type in protocol_aliases:
        raw_protocol = raw_type
        raw_type = "video_generation"
    elif not raw_protocol:
        raw_protocol = "standard_t2v"

    endpoint_cfg = EndpointConfig(
        url=ep_data.get("url", "http://localhost:8000"),
        type=raw_type,
        protocol=str(raw_protocol).lower(),
        streaming=bool(ep_data.get("streaming", True)),
        timeout=float(ep_data.get("timeout", 600.0)),
        poll_interval=float(ep_data.get("poll_interval", 0.8)),
        submit_path=ep_data.get("submit_path"),
        query_path=ep_data.get("query_path"),
        extra=ep_data.get("extra", {}) or {},
        download_video_content=bool(ep_data.get("download_video_content", False)),
        verify_billing=bool(ep_data.get("verify_billing", False)),
        expected_fps=float(ep_data.get("expected_fps", 24.0)),
        api_key=ep_data.get("api_key"),
        headers=ep_data.get("headers", {}) or {},
        channel_profile=ep_data.get("channel_profile", ""),
        protocol_profile=ep_data.get("protocol_profile", {}),
        ark_access_key=ep_data.get("ark_access_key", ""),
        ark_secret_key=ep_data.get("ark_secret_key", ""),
    )

    # 3. 解析 Dataset
    ds_data = bm_data.get("dataset", {})
    video_cfg = None
    if "video" in ds_data and isinstance(ds_data["video"], dict):
        v = ds_data["video"]
        video_cfg = VideoConfig(
            batch_size=int(v.get("batch_size", 1)),
            width=int(v.get("width", 640)),
            height=int(v.get("height", 480)),
            fps=int(v.get("fps", 4)),
            duration=float(v.get("duration", 5.0)),
            format=str(v.get("format", "webm")),
            synth_type=str(v.get("synth_type", "moving_shapes")),
        )

    # 处理相对路径问题：如果指定了数据集路径且为相对路径，基于配置文件目录或当前工作目录做解析
    raw_path = ds_data.get("path")
    resolved_path = None
    if raw_path:
        p = Path(raw_path)
        if p.is_absolute() and p.exists():
            resolved_path = str(p)
        elif config_file_path and (config_file_path.parent / p).exists():
            resolved_path = str((config_file_path.parent / p).resolve())
        elif p.exists():
            resolved_path = str(p.resolve())
        else:
            # 尝试在 configs 目录下查找同名文件
            candidate_names = [p.name, f"video_prompts.jsonl"]
            found = False
            if config_file_path:
                for cand in candidate_names:
                    cand_p = config_file_path.parent / cand
                    if cand_p.exists():
                        resolved_path = str(cand_p.resolve())
                        found = True
                        break
            if not found:
                resolved_path = raw_path

    prompts_meta = ds_data.get("prompts", {}) or {}
    dataset_cfg = DatasetConfig(
        type=ds_data.get("type", "file"),
        path=resolved_path,
        format=ds_data.get("format", "single_turn"),
        sampling=ds_data.get("sampling", "sequential"),
        entries=int(ds_data.get("entries", 20)),
        isl=int(prompts_meta.get("isl", 50)),
        osl=int(prompts_meta.get("osl", 128)),
        video=video_cfg,
        custom_video_path=ds_data.get("custom_video_path"),
    )

    # 4. 解析 Phases
    phases_raw = bm_data.get("phases", [])
    phases_list: list[PhaseConfig] = []
    for p in phases_raw:
        ramp_raw = p.get("concurrency_ramp")
        ramp_cfg = None
        if ramp_raw and isinstance(ramp_raw, dict):
            ramp_cfg = ConcurrencyRampConfig(
                duration=float(ramp_raw.get("duration", 0.0)),
                strategy=str(ramp_raw.get("strategy", "linear")),
            )

        phase_cfg = PhaseConfig(
            name=p.get("name", "profiling"),
            kind=p.get("kind", "profiling"),
            concurrency=int(p.get("concurrency", 2)),
            prefill_concurrency=int(p["prefill_concurrency"]) if "prefill_concurrency" in p and p["prefill_concurrency"] is not None else None,
            requests=int(p["requests"]) if "requests" in p and p["requests"] is not None else None,
            duration=float(p["duration"]) if "duration" in p and p["duration"] is not None else None,
            grace_period=float(p.get("grace_period", 30.0)),
            concurrency_ramp=ramp_cfg,
            sla=p.get("sla"),
        )
        phases_list.append(phase_cfg)

    if not phases_list:
        phases_list.append(PhaseConfig(name="profiling", kind="profiling", concurrency=2, requests=10))

    # 5. 解析 Sweep (如果存在)
    sweep_raw = data.get("sweep")
    sweep_cfg = SweepConfig()
    if sweep_raw and isinstance(sweep_raw, dict):
        sweep_cfg = SweepConfig(
            type=str(sweep_raw.get("type", "grid")),
            enabled=True,
            parameters=sweep_raw.get("parameters", {}) or {},
        )

    return BenchmarkConfig(
        model=model_cfg,
        endpoint=endpoint_cfg,
        dataset=dataset_cfg,
        phases=phases_list,
        sweep=sweep_cfg,
        config_path=config_file_path,
    )


def load_config(file_path: str | Path) -> BenchmarkConfig:
    """从 YAML 文件路径加载配置"""
    path = Path(file_path)
    if not path.exists():
        raise FileNotFoundError(f"配置文件不存在: {path}")

    with open(path, "r", encoding="utf-8") as f:
        data = yaml.safe_load(f)

    if not isinstance(data, dict):
        raise ValueError(f"YAML 配置文件根内容必须是字典对象，当前为: {type(data)}")

    return parse_config(data, config_file_path=path)
