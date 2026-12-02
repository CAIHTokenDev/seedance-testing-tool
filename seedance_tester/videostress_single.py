# -*- coding: utf-8 -*-
"""视频压测单档执行（平台逐档调用入口）。

与 single.py（质检用例入口）同款约定：
- 平台经 argv 传 JSON 配置，产物与 result.json 写到 --out-dir；
- 无论成败先落 result.json（平台无论退出码都先读它）；
- 退出码：0=成功 1=运行失败 2=配置错误 3=依赖缺失。

平台逐档调用：config JSON 的 phases 只含本档（+可选 warmup 档），
一次子进程跑完该档全部请求。VLM（chat/completions）为二期能力，
本入口收到 chat 类 endpoint 直接按配置错误拒绝。
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from dataclasses import asdict, is_dataclass
from pathlib import Path
from typing import Any

from seedance_tester.videostress.config import (
    BenchmarkConfig,
    ConcurrencyRampConfig,
    DatasetConfig,
    EndpointConfig,
    ModelConfig,
    PhaseConfig,
    SweepConfig,
    VideoConfig,
)
from seedance_tester.videostress.engine import BenchmarkEngine
from seedance_tester.videostress.reporter import BenchmarkReporter

_EXIT_OK, _EXIT_RUN, _EXIT_CONF, _EXIT_DEP = 0, 1, 2, 3

# 工具仓库根目录（seedance_tester/ 的上一级）：相对路径的 prompts 等资源以此为基准
ROOT_DIR = Path(__file__).resolve().parent.parent.parent

_VLM_TYPES = ("chat", "vlm", "video_understanding", "chat_completions")


def ensure_utf8_stdio() -> None:
    """Windows 子进程默认 GBK：强制 UTF-8，避免中文日志/JSON 乱码（对齐 single.py）。"""
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8")
        except Exception:  # noqa: BLE001 — 不可重配时保底不炸
            pass


def _build_dataclass(cls, data: dict[str, Any], allowed: set[str]):
    """按白名单把 dict 构造成 dataclass：未知键报错（与平台 DisallowUnknownFields 同口径），
    让两边契约失配在提交/首档就暴露，而不是静默吞掉。"""
    unknown = set(data) - allowed
    if unknown:
        raise ValueError(f"{cls.__name__} 含未知字段: {sorted(unknown)}")
    return cls(**data)


def config_from_json(raw: str | dict[str, Any]) -> BenchmarkConfig:
    """平台侧完整 BenchmarkConfig JSON -> dataclass（平台压测引擎的唯一配置契约）。"""
    d = json.loads(raw) if isinstance(raw, str) else raw
    if not isinstance(d, dict):
        raise ValueError("config 须为 JSON 对象")
    cfg = _build_dataclass(BenchmarkConfig, d, {"model", "endpoint", "dataset", "phases"})
    if "model" in d:
        cfg.model = _build_dataclass(ModelConfig, d["model"], {"name"})
    if "endpoint" in d:
        cfg.endpoint = _build_dataclass(EndpointConfig, d["endpoint"], {
            "url", "type", "protocol", "streaming", "timeout", "poll_interval",
            "submit_path", "query_path", "extra", "download_video_content",
            "verify_billing", "expected_fps", "api_key", "headers", "channel_profile",
            "protocol_profile", "ark_access_key", "ark_secret_key"})
    if "dataset" in d:
        dd = d["dataset"]
        cfg.dataset = _build_dataclass(DatasetConfig, dd, {
            "type", "path", "format", "sampling", "entries", "isl", "osl",
            "video", "custom_video_path"})
        if dd.get("video") is not None:
            cfg.dataset.video = _build_dataclass(VideoConfig, dd["video"], {
                "batch_size", "width", "height", "fps", "duration", "format", "synth_type"})
        # 相对路径（如 configs/quality-check/video_prompts.jsonl）以工具仓库根为基准，
        # 平台不需要知道工具装在哪也能下发配置
        if cfg.dataset.path and not Path(cfg.dataset.path).is_absolute():
            cfg.dataset.path = str((ROOT_DIR / cfg.dataset.path).resolve())
    phases = []
    for ph in d.get("phases", []):
        pd = dict(ph)
        ramp = pd.pop("concurrency_ramp", None)
        phase = _build_dataclass(PhaseConfig, pd, {
            "name", "kind", "concurrency", "prefill_concurrency", "requests",
            "duration", "grace_period", "sla"})
        if ramp is not None:
            phase.concurrency_ramp = _build_dataclass(ConcurrencyRampConfig, ramp, {"duration", "strategy"})
        phases.append(phase)
    cfg.phases = phases
    cfg.sweep = SweepConfig()  # 平台逐档调度，sweep 编排不进子进程
    return cfg


def _summary_to_dict(summary) -> dict[str, Any]:
    """BenchmarkSummary -> 纯 JSON dict（嵌套 dataclass 全部 asdict）。"""
    return asdict(summary)


async def _run(config: BenchmarkConfig, out_dir: Path, phase_index: int) -> dict[str, Any]:
    engine = BenchmarkEngine(config)
    summary = await engine.run()
    BenchmarkReporter(summary, records=engine.collector.records,
                      output_dir=out_dir).export_all()
    out = {
        "ok": summary.total_requests > 0 and summary.success_requests > 0,
        "phase_index": phase_index,
        "summary": _summary_to_dict(summary),
    }
    return out


def main(argv: list[str] | None = None) -> int:
    ensure_utf8_stdio()
    ap = argparse.ArgumentParser(description="视频压测单档执行（平台逐档调用）")
    ap.add_argument("--config-json", help="完整压测配置 JSON（见 config_from_json）")
    ap.add_argument("--phase-index", type=int, default=0, help="档位序号（写入 result.json，用于回溯）")
    ap.add_argument("--out-dir", help="产物与 result.json 的输出目录")
    ap.add_argument("--probe", action="store_true", help="自检依赖并退出（平台 selfcheck 用）")
    args = ap.parse_args(argv)

    if args.probe:
        import httpx
        from seedance_tester.videostress.protocols import PROTOCOL_REGISTRY
        print(json.dumps({
            "ok": True,
            "httpx": httpx.__version__,
            "protocols": sorted(PROTOCOL_REGISTRY.keys()),
        }, ensure_ascii=False))
        return _EXIT_OK

    if not args.config_json or not args.out_dir:
        print("缺少 --config-json / --out-dir", file=sys.stderr)
        return _EXIT_CONF

    out_dir = Path(args.out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    result_path = out_dir / "result.json"

    def write_result(payload: dict[str, Any]) -> None:
        result_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2),
                               encoding="utf-8")

    try:
        config = config_from_json(args.config_json)
    except (ValueError, json.JSONDecodeError) as e:
        write_result({"ok": False, "error": f"配置错误: {e}"})
        print(f"配置错误: {e}", file=sys.stderr)
        return _EXIT_CONF

    if config.is_video_understanding or config.endpoint.type in _VLM_TYPES:
        msg = "VLM（chat/completions）压测为二期能力，本入口暂只支持文生视频（T2V）"
        write_result({"ok": False, "error": msg})
        print(msg, file=sys.stderr)
        return _EXIT_CONF

    try:
        result = asyncio.run(_run(config, out_dir, args.phase_index))
    except Exception as e:  # noqa: BLE001 — 子进程要把任何异常转成结构化结果，不能裸崩
        write_result({"ok": False, "phase_index": args.phase_index,
                      "error": f"{type(e).__name__}: {e}"})
        print(f"运行失败: {e}", file=sys.stderr)
        return _EXIT_RUN

    write_result(result)
    print(f"RESULT {result_path}")
    return _EXIT_OK if result.get("ok") else _EXIT_RUN


if __name__ == "__main__":
    sys.exit(main())
