"""一键快速自动化端到端验证脚本 (End-to-End Self-Test Script)

涵盖全部新老协议与核心功能：
1. 原生 Standard T2V 异步任务压测 (向前兼容基线)
2. 火山方舟 (Ark) 官方协议与双形式传参压测 (含 Seedance 官方标准帧算力计费审计)
3. Lytokens 苛刻网关 (Ark-Lytokens) 严格白名单防御压测 (确保剔除 fps 避免 400)
4. OpenAI Video 视频规范变体压测 (/video/generations 抽取)
5. MiniMax V2 官方视频规范压测 (/v2/video_generation 与 base_resp 状态校验)
6. CDN 跨域媒体安全下载请求头剥离审计
7. Seedance 帧算力模型计算单元核验
8. 多模态视频理解 (VLM) 流式 SSE 问答与 Prefill 限流验证
9. CSV / TXT / JSON / HTML 全格式中文报表导出与内容校验

全链路 10 秒内自动化执行完毕，无需连接外部 GPU 云！
"""

from __future__ import annotations

import asyncio
import os
import shutil
import sys
import threading
import time
from pathlib import Path

# 添加当前目录至模块搜索路径
CURRENT_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(CURRENT_DIR))

from seedance_tester.videostress.billing import calculate_expected_tokens, audit_billing, parse_resolution
from seedance_tester.videostress.config import BenchmarkConfig, ModelConfig, EndpointConfig, DatasetConfig, PhaseConfig, VideoConfig
from seedance_tester.videostress.engine import BenchmarkEngine
from seedance_tester.videostress.protocols import get_t2v_protocol, is_cross_origin
from seedance_tester.videostress.reporter import BenchmarkReporter
from seedance_tester.videostress.mock_server import create_mock_app
from aiohttp import web


def start_background_mock_server(port: int = 8999):
    """在后台线程中启动 aiohttp mock 服务"""
    app = create_mock_app(t2v_duration=0.4, vlm_ttft=0.08, vlm_itl=0.01)

    def run_loop():
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
        runner = web.AppRunner(app)
        loop.run_until_complete(runner.setup())
        site = web.TCPSite(runner, "127.0.0.1", port)
        loop.run_until_complete(site.start())
        loop.run_forever()

    thread = threading.Thread(target=run_loop, daemon=True)
    thread.start()
    time.sleep(0.8)  # 等待服务就绪


async def run_all_tests():
    port = 8999
    print(f"==================================================")
    print(f"🚀 开始执行视频大模型压测独立工具全协议端到端自检...")
    print(f"==================================================")

    start_background_mock_server(port)
    print(f"✓ 本地多协议 Mock 服务已就绪 (端口 {port})")

    # -------------------------------------------------------------------------
    # 0. 单元核验：Seedance 计费模型与跨域安全判定
    # -------------------------------------------------------------------------
    print("\n[核验 1/8] 校验 Seedance 帧算力 Token 模型与跨域请求头剥离...")
    # 720p 16:9 -> 1280x720. per_frame = ceil(1280*720/1024) = 900. 24fps * 5s = 120 frames. 900 * 120 = 108,000.
    exp_tok = calculate_expected_tokens(1280, 720, fps=24.0, duration_s=5.0)
    assert exp_tok == 108000, f"720p 期望 Token 计算错误: {exp_tok} != 108000"

    # 审计判定逻辑测试
    audit_ok = audit_billing({"total_tokens": 108900}, "720p", fps=24.0, duration_s=5.0)
    assert audit_ok.verdict == "ok", f"正常计费误报: {audit_ok.verdict}"

    audit_inf = audit_billing({"total_tokens": 200000}, "720p", fps=24.0, duration_s=5.0)
    assert audit_inf.verdict == "inflated", f"虚增计费未识别: {audit_inf.verdict}"

    # 跨域安全剔除测试
    ark_proto = get_t2v_protocol("ark")
    same_headers = ark_proto.build_download_headers(
        base_url=f"http://127.0.0.1:{port}",
        video_url=f"http://127.0.0.1:{port}/media/test.mp4",
        api_key="secret-key",
        headers={"Authorization": "Bearer secret-key", "User-Agent": "Test"}
    )
    assert "Authorization" in same_headers, "同源下载错误剔除了 Authorization"

    cross_headers = ark_proto.build_download_headers(
        base_url=f"http://127.0.0.1:{port}",
        video_url="https://tos-cn-beijing.volces.com/bucket/test.mp4?sign=123",
        api_key="secret-key",
        headers={"Authorization": "Bearer secret-key", "User-Agent": "Test"}
    )
    assert "Authorization" not in cross_headers, "跨域下载未能安全剥离 Authorization"
    print("  ✓ Seedance 计费模型与 CDN 跨域安全剥离测试通过！")

    # -------------------------------------------------------------------------
    # 1. 测试原生 Standard T2V (/v1/videos)
    # -------------------------------------------------------------------------
    print("\n[测试 2/8] 正在测试原生 Standard T2V (/v1/videos) 压测流程...")
    t2v_config = BenchmarkConfig(
        model=ModelConfig(name="Wan-AI/Wan2.1-T2V-1.3B-Diffusers"),
        endpoint=EndpointConfig(
            url=f"http://127.0.0.1:{port}",
            type="video_generation",
            protocol="standard_t2v",
            timeout=30.0,
            download_video_content=True,
            extra={"size": "1280x720", "seconds": 4},
        ),
        dataset=DatasetConfig(type="file", path=str(CURRENT_DIR / "configs" / "video_prompts.jsonl")),
        phases=[
            PhaseConfig(name="warmup", kind="warmup", concurrency=1, requests=1),
            PhaseConfig(name="profiling", kind="profiling", concurrency=2, requests=2),
        ]
    )

    t2v_engine = BenchmarkEngine(t2v_config, progress_callback=lambda msg: print(f"  [Standard T2V] {msg}"))
    t2v_summary = await t2v_engine.run()

    assert t2v_summary.success_requests == 2, f"Standard T2V 预期成功 2 笔，实际成功 {t2v_summary.success_requests}"
    assert t2v_summary.video_inference_time is not None, "未采集到服务端推理耗时指标"
    print(f"✓ Standard T2V 压测成功！端到端延迟={t2v_summary.request_latency.avg:.1f}ms, 推理耗时={t2v_summary.video_inference_time.avg:.1f}ms")

    # -------------------------------------------------------------------------
    # 2. 测试火山引擎方舟 Ark 官方协议与计费审计
    # -------------------------------------------------------------------------
    print("\n[测试 3/8] 正在测试火山方舟 (Ark) 官方协议与 Seedance 计费审计...")
    ark_config = BenchmarkConfig(
        model=ModelConfig(name="doubao-seedance-2-0"),
        endpoint=EndpointConfig(
            url=f"http://127.0.0.1:{port}",
            type="video_generation",
            protocol="ark",
            timeout=30.0,
            verify_billing=True,
            download_video_content=True,
            extra={"resolution": "720p", "duration": 5, "fps": 24, "ratio": "16:9"},
        ),
        dataset=DatasetConfig(type="file", path=str(CURRENT_DIR / "configs" / "video_prompts.jsonl")),
        phases=[
            PhaseConfig(name="warmup", kind="warmup", concurrency=1, requests=1),
            PhaseConfig(name="profiling", kind="profiling", concurrency=2, requests=2),
        ]
    )

    ark_engine = BenchmarkEngine(ark_config, progress_callback=lambda msg: print(f"  [Ark] {msg}"))
    ark_summary = await ark_engine.run()

    assert ark_summary.success_requests == 2, f"Ark 预期成功 2 笔，实际成功 {ark_summary.success_requests}"
    assert ark_summary.total_reported_tokens is not None and ark_summary.total_reported_tokens > 0, "未捕获上报 Token"
    assert ark_summary.total_expected_tokens is not None and ark_summary.total_expected_tokens > 0, "未推算理论期望 Token"
    assert ark_summary.billing_verdict == "ok", f"Ark 计费审计判定异常: {ark_summary.billing_verdict}"
    print(f"✓ Ark 官方协议压测成功！上报Token={ark_summary.total_reported_tokens}, 理论Token={ark_summary.total_expected_tokens}, 虚增比率={ark_summary.avg_billing_ratio:.2f}, 结论={ark_summary.billing_verdict}")

    # -------------------------------------------------------------------------
    # 3. 测试 Lytokens 严格白名单网关 (防 400 校验)
    # -------------------------------------------------------------------------
    print("\n[测试 4/8] 正在测试 Lytokens 苛刻网关 (Ark-Lytokens) 严格白名单过滤...")
    lytokens_config = BenchmarkConfig(
        model=ModelConfig(name="doubao-seedance-2-0-lytokens"),
        endpoint=EndpointConfig(
            url=f"http://127.0.0.1:{port}",
            type="video_generation",
            protocol="ark-lytokens",
            timeout=30.0,
            verify_billing=True,
            download_video_content=False,
            # 故意在 extra 中配置 fps 参数，测试适配器能否物理将其剔除，避免被 Mock 触发 400
            extra={"resolution": "720p", "duration": 5, "fps": 24, "ratio": "16:9"},
        ),
        dataset=DatasetConfig(type="file", path=str(CURRENT_DIR / "configs" / "video_prompts.jsonl")),
        phases=[
            PhaseConfig(name="warmup", kind="warmup", concurrency=1, requests=1),
            PhaseConfig(name="profiling", kind="profiling", concurrency=2, requests=2),
        ]
    )

    lytokens_engine = BenchmarkEngine(lytokens_config, progress_callback=lambda msg: print(f"  [Lytokens] {msg}"))
    lytokens_summary = await lytokens_engine.run()

    assert lytokens_summary.success_requests == 2, f"Lytokens 网关触发了 400 阻断或失败，实际成功: {lytokens_summary.success_requests}"
    print(f"✓ Lytokens 严格白名单过滤防御生效，成功规避网关 400 阻断！")

    # -------------------------------------------------------------------------
    # 4. 测试 OpenAI Video 规范变体
    # -------------------------------------------------------------------------
    print("\n[测试 5/8] 正在测试 OpenAI 视频规范变体 (/video/generations)...")
    oai_config = BenchmarkConfig(
        model=ModelConfig(name="seedance-oai"),
        endpoint=EndpointConfig(
            url=f"http://127.0.0.1:{port}",
            type="video_generation",
            protocol="openai_video",
            timeout=30.0,
            verify_billing=True,
            extra={"size": "1280x720", "seconds": 5, "fps": 24},
        ),
        dataset=DatasetConfig(type="file", path=str(CURRENT_DIR / "configs" / "video_prompts.jsonl")),
        phases=[
            PhaseConfig(name="warmup", kind="warmup", concurrency=1, requests=1),
            PhaseConfig(name="profiling", kind="profiling", concurrency=2, requests=2),
        ]
    )

    oai_engine = BenchmarkEngine(oai_config, progress_callback=lambda msg: print(f"  [OpenAI Video] {msg}"))
    oai_summary = await oai_engine.run()

    assert oai_summary.success_requests == 2, f"OpenAI Video 预期成功 2 笔，实际成功 {oai_summary.success_requests}"
    print(f"✓ OpenAI Video 规范解析成功！端到端延迟={oai_summary.request_latency.avg:.1f}ms")

    # -------------------------------------------------------------------------
    # 5. 测试 MiniMax V2 官方视频规范
    # -------------------------------------------------------------------------
    print("\n[测试 6/8] 正在测试 MiniMax V2 规范 (/v2/video_generation)...")
    minimax_config = BenchmarkConfig(
        model=ModelConfig(name="MiniMax-H3"),
        endpoint=EndpointConfig(
            url=f"http://127.0.0.1:{port}",
            type="video_generation",
            protocol="minimax",
            timeout=30.0,
            extra={"resolution": "720P", "duration": 6},
        ),
        dataset=DatasetConfig(type="file", path=str(CURRENT_DIR / "configs" / "video_prompts.jsonl")),
        phases=[
            PhaseConfig(name="warmup", kind="warmup", concurrency=1, requests=1),
            PhaseConfig(name="profiling", kind="profiling", concurrency=2, requests=2),
        ]
    )

    minimax_engine = BenchmarkEngine(minimax_config, progress_callback=lambda msg: print(f"  [MiniMax] {msg}"))
    minimax_summary = await minimax_engine.run()

    assert minimax_summary.success_requests == 2, f"MiniMax 预期成功 2 笔，实际成功 {minimax_summary.success_requests}"
    print(f"✓ MiniMax V2 规范压测成功！端到端延迟={minimax_summary.request_latency.avg:.1f}ms")

    # -------------------------------------------------------------------------
    # 6. 测试多模态视频理解 (VLM)
    # -------------------------------------------------------------------------
    print("\n[测试 7/8] 正在测试多模态视频理解 (VLM) 压测流程（含 Prefill 并发限流）...")
    vlm_config = BenchmarkConfig(
        model=ModelConfig(name="Qwen/Qwen2-VL-2B-Instruct"),
        endpoint=EndpointConfig(
            url=f"http://127.0.0.1:{port}",
            type="chat",
            streaming=True,
            timeout=30.0,
        ),
        dataset=DatasetConfig(
            type="synthetic",
            entries=2,
            isl=20,
            osl=15,
            video=VideoConfig(width=320, height=240, fps=2, duration=1.0, synth_type="moving_shapes")
        ),
        phases=[
            PhaseConfig(name="warmup", kind="warmup", concurrency=1, requests=1),
            PhaseConfig(name="profiling", kind="profiling", concurrency=2, prefill_concurrency=1, requests=2),
        ]
    )

    vlm_engine = BenchmarkEngine(vlm_config, progress_callback=lambda msg: print(f"  [VLM] {msg}"))
    vlm_summary = await vlm_engine.run()

    assert vlm_summary.success_requests == 2, f"VLM 预期成功 2 笔，实际成功 {vlm_summary.success_requests}"
    assert vlm_summary.ttft is not None, "未度量到首字延迟 TTFT"
    assert vlm_summary.itl is not None, "未度量到字间延迟 ITL"
    print(f"✓ VLM 压测成功！首字延迟(TTFT)={vlm_summary.ttft.avg:.1f}ms, 字间延迟(ITL)={vlm_summary.itl.avg:.1f}ms")

    # -------------------------------------------------------------------------
    # 7. 报告导出与中文格式详细校验 (含计费审计卡片)
    # -------------------------------------------------------------------------
    print("\n[测试 8/8] 验证全中文多格式报表 (CSV, TXT, JSON, HTML) 导出与计费审计展示...")
    reporter = BenchmarkReporter(ark_summary, records=ark_engine.collector.records)
    print("  [控制台输出效果预览]:")
    reporter.print_console_report()
    exported = reporter.export_all()

    # 校验所有导出文件存在且非空
    for name, path in exported.items():
        assert path.exists(), f"导出文件不存在: {path}"
        assert path.stat().st_size > 0, f"导出文件为空: {path}"
        print(f"  ✓ {name}: {path.name} ({path.stat().st_size} bytes)")

    # 校验 summary.csv 内容包含计费审计指标
    csv_text = exported["summary_csv"].read_text(encoding="utf-8-sig")
    assert "上报Token用量 (Reported Tokens)" in csv_text, "summary.csv 缺少上报Token用量"
    assert "Token虚增比率 (Inflation Ratio)" in csv_text, "summary.csv 缺少Token虚增比率"
    print("  ✓ summary.csv 计费审计中英双语表头校验通过！")

    # 校验 requests.csv 包含计费核验明细列
    req_csv_text = exported["requests_csv"].read_text(encoding="utf-8-sig")
    assert "上报Token数 (reported_tokens)" in req_csv_text, "requests.csv 缺少上报Token列"
    assert "Token虚增比率 (billing_ratio)" in req_csv_text, "requests.csv 缺少虚增比率列"
    assert "计费核验结论 (billing_verdict)" in req_csv_text, "requests.csv 缺少计费结论列"
    print("  ✓ requests.csv 计费审计明细校验通过！")

    # 校验 HTML 报告包含计费核算卡片
    html_content = exported["html"].read_text(encoding="utf-8")
    assert "Token计费审计 (Billing Audit)" in html_content, "HTML 缺少计费审计标题卡片"
    assert "合规 (PASS)" in html_content, "HTML 缺少计费审计合规标识"
    print("  ✓ report.html 计费审计可视化面板校验通过！")

    print(f"\n==================================================")
    print(f"🎉 视频大模型压测独立工具全部 8 项核心自检 100% 全部通过 (ALL PASS)！")
    print(f"==================================================")


if __name__ == "__main__":
    asyncio.run(run_all_tests())
