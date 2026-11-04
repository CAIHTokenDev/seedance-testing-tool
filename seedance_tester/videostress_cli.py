"""视频大模型性能与容量压测工具 - 命令行主入口 (Main CLI)

用法示例：
1. 使用 YAML 配置文件执行（推荐，兼容 AIPerf 原生配置）：
   python main.py --config configs/quality-check/wan2.1_t2v_benchmark.yaml
   python main.py --config configs/quality-check/qwen2_vl_video_understanding.yaml

2. 命令行快捷传参执行：
   # 文生视频压测
   python main.py --type video_generation --url http://localhost:30010 --model Wan2.1 -c 2 -n 10

   # 视频理解压测 (带 Prefill 并发限流)
   python main.py --type chat --url http://localhost:8000 --model Qwen2-VL -c 4 --prefill-concurrency 1 -n 10

3. 一键开启多并发梯度自动扫描 (Sweep)：
   python main.py --config configs/quality-check/wan2.1_t2v_benchmark.yaml --sweep

4. 启动本地内置 Mock 服务：
   python main.py mock-server --port 8000
"""

from __future__ import annotations

import argparse
import asyncio
from pathlib import Path
import sys
from rich.console import Console
from rich.panel import Panel

from seedance_tester.videostress.config import load_config, BenchmarkConfig, ModelConfig, EndpointConfig, DatasetConfig, PhaseConfig, SweepConfig
from seedance_tester.videostress.engine import BenchmarkEngine
from seedance_tester.videostress.reporter import BenchmarkReporter
from seedance_tester.videostress.sweep import SweepOrchestrator


console = Console()


def print_banner():
    banner = """[bold cyan]
██╗   ██╗██╗██████╗ ███████╗ ██████╗     ██████╗ ███████╗███╗   ██╗ ██████╗██╗  ██╗
██║   ██║██║██╔══██╗██╔════╝██╔═══██╗    ██╔══██╗██╔════╝████╗  ██║██╔════╝██║  ██║
██║   ██║██║██║  ██║█████╗  ██║   ██║    ██████╔╝█████╗  ██╔██╗ ██║██║     ███████║
╚██╗ ██╔╝██║██║  ██║██╔══╝  ██║   ██║    ██╔══██╗██╔══╝  ██║╚██╗██║██║     ██╔══██║
 ╚████╔╝ ██║██████╔╝███████╗╚██████╔╝    ██████╔╝███████╗██║ ╚████║╚██████╗██║  ██║
  ╚═══╝  ╚═╝╚═════╝ ╚══════╝ ╚═════╝     ╚═════╝ ╚══════╝╚═╝  ╚═══╝ ╚═════╝╚═╝  ╚═╝
[/bold cyan]
[dim]视频大模型性能与容量极限独立压测工具 (Video Benchmark Tool) · 中国东信[/dim]
"""
    console.print(banner)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="视频大模型性能与容量极限独立压测工具 (Video Benchmark Tool)",
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )

    # 核心模式选项
    parser.add_argument("--config", "-f", type=str, help="YAML 配置文件路径")
    parser.add_argument("--sweep", action="store_true", help="强制启用并发梯度扫描 (Grid Sweep)")
    parser.add_argument("--sweep-concurrencies", type=str, help="扫描并发梯度列表，逗号分隔 (例: 1,2,4,8,16)")

    # 快捷覆盖参数
    parser.add_argument(
        "--type",
        choices=["video_generation", "chat", "t2v", "vlm", "ark", "ark-lytokens", "openai_video", "minimax", "qianfan", "wan", "wan-dashscope", "seedance-max", "doubao-seedance-max"],
        help="接口类型或协议别名"
    )
    parser.add_argument(
        "--protocol",
        choices=["standard_t2v", "ark", "ark-lytokens", "openai_video", "minimax", "qianfan", "wan", "wan-dashscope", "seedance-max", "doubao-seedance-max"],
        help="指定文生视频协议适配器 (如 ark, ark-lytokens, openai_video, minimax, qianfan, wan, wan-dashscope, seedance-max)"
    )
    parser.add_argument("--verify-billing", action="store_true", help="开启基于 Seedance 官方标准帧算力模型的 Token 计费审计")
    parser.add_argument("--download-video", action="store_true", help="任务完成后主动下载视频二进制流 (带跨域安全剥离)")
    parser.add_argument("--expected-fps", type=float, help="计费审计理论帧率 (默认 24.0)")
    parser.add_argument("--poll-interval", type=float, help="文生视频异步任务轮询探测间隔 (秒)")
    parser.add_argument("--url", type=str, help="目标服务地址 (如 http://localhost:8000)")
    parser.add_argument("--model", type=str, help="被测模型名称")
    parser.add_argument("--api-key", type=str, help="接口鉴权 Token")
    parser.add_argument("-c", "--concurrency", type=int, help="正式压测并发度")
    parser.add_argument("--prefill-concurrency", type=int, help="多模态 Prefill 视觉编码限流并发数")
    parser.add_argument("-n", "--requests", type=int, help="完成请求数停止条件")
    parser.add_argument("-d", "--duration", type=float, help="运行时长停止条件 (秒)")
    parser.add_argument("--output-dir", "-o", type=str, help="指定报告导出目录")

    # 子命令：启动内置 Mock 服务
    subparsers = parser.add_subparsers(dest="subcommand", help="子命令")
    mock_parser = subparsers.add_parser("mock-server", help="启动本地内置 Mock 服务")
    mock_parser.add_argument("--host", type=str, default="127.0.0.1", help="绑定地址")
    mock_parser.add_argument("--port", type=int, default=8000, help="监听端口 (默认 8000)")
    mock_parser.add_argument("--t2v-duration", type=float, default=1.5, help="文生视频模拟耗时 (秒)")
    mock_parser.add_argument("--vlm-ttft", type=float, default=0.15, help="多模态首字延迟模拟 (秒)")
    mock_parser.add_argument("--vlm-itl", type=float, default=0.02, help="多模态字间延迟模拟 (秒)")

    return parser


async def async_main(args: argparse.Namespace):
    print_banner()

    # 1. 组装配置
    config: BenchmarkConfig
    if args.config:
        cfg_path = Path(args.config)
        if not cfg_path.exists():
            console.print(f"[bold red]错误: 配置文件不存在: {cfg_path}[/bold red]")
            sys.exit(1)
        config = load_config(cfg_path)
        console.print(f"📄 已成功载入配置文件: [bold cyan]{cfg_path.resolve()}[/bold cyan]")
    else:
        # 命令行组装默认配置
        raw_type = args.type or "video_generation"
        protocol = args.protocol or "standard_t2v"

        if raw_type in ("ark", "ark-lytokens", "volcengine", "lytokens", "openai_video", "minimax", "qianfan"):
            protocol = raw_type
            ep_type = "video_generation"
        elif raw_type == "t2v":
            ep_type = "video_generation"
        elif raw_type == "vlm":
            ep_type = "chat"
        else:
            ep_type = raw_type

        default_model = "Wan-AI/Wan2.1-T2V-1.3B-Diffusers" if ep_type == "video_generation" else "Qwen/Qwen2-VL-2B-Instruct"
        default_url = "http://localhost:30010" if ep_type == "video_generation" else "http://localhost:8000"

        config = BenchmarkConfig(
            model=ModelConfig(name=args.model or default_model),
            endpoint=EndpointConfig(
                url=args.url or default_url,
                type=ep_type,
                protocol=protocol,
                verify_billing=args.verify_billing,
                download_video_content=args.download_video,
                expected_fps=args.expected_fps or 24.0,
                poll_interval=args.poll_interval or 0.8,
            ),
            dataset=DatasetConfig(),
            phases=[
                PhaseConfig(name="warmup", kind="warmup", concurrency=1, requests=2),
                PhaseConfig(
                    name="profiling",
                    kind="profiling",
                    concurrency=args.concurrency or 2,
                    prefill_concurrency=args.prefill_concurrency,
                    requests=args.requests or 10,
                    duration=args.duration,
                ),
            ],
            sweep=SweepConfig(enabled=False),
        )

    # 2. 应用命令行覆盖
    prof_phase = config.get_profiling_phase()
    if args.concurrency is not None:
        prof_phase.concurrency = args.concurrency
    if args.prefill_concurrency is not None:
        prof_phase.prefill_concurrency = args.prefill_concurrency
    if args.requests is not None:
        prof_phase.requests = args.requests
        prof_phase.duration = None
    if args.duration is not None:
        prof_phase.duration = args.duration
        prof_phase.requests = None
    if args.url:
        config.endpoint.url = args.url
    if args.model:
        config.model.name = args.model
    if args.api_key:
        config.endpoint.api_key = args.api_key
    if args.protocol:
        config.endpoint.protocol = args.protocol
    if args.verify_billing:
        config.endpoint.verify_billing = True
    if args.download_video:
        config.endpoint.download_video_content = True
    if args.expected_fps is not None:
        config.endpoint.expected_fps = args.expected_fps
    if args.poll_interval is not None:
        config.endpoint.poll_interval = args.poll_interval
    if args.sweep_concurrencies:
        parsed_c = [int(x.strip()) for x in args.sweep_concurrencies.split(",") if x.strip()]
        config.sweep.parameters["phases.profiling.concurrency"] = parsed_c
        config.sweep.enabled = True
    elif args.sweep:
        config.sweep.enabled = True

    # 3. 执行压测：多并发扫描模式 vs 单次压测模式
    if config.sweep.enabled:
        orchestrator = SweepOrchestrator(config, output_dir=args.output_dir)
        await orchestrator.execute_sweep()
    else:
        engine = BenchmarkEngine(config, progress_callback=lambda msg: console.print(f"[dim]{msg}[/dim]"))
        summary = await engine.run()

        # 生成报表
        reporter = BenchmarkReporter(summary, records=engine.collector.records, output_dir=args.output_dir)
        reporter.print_console_report()
        exported = reporter.export_all()

        console.print("[bold green]✨ 压测全部完成！[/bold green]")
        console.print(f"  • 纯文本报告:   [green]{exported['summary_txt'].resolve()}[/green]")
        console.print(f"  • 控制台文本:   [green]{exported['profile_export_console_txt'].resolve()}[/green]")
        console.print(f"  • 指标汇总表:   [cyan]{exported['summary_csv'].resolve()}[/cyan] (Excel 双击打开不乱码)")
        console.print(f"  • 请求明细表:   [cyan]{exported['requests_csv'].resolve()}[/cyan]")
        console.print(f"  • JSON 格式:    [cyan]{exported['json'].resolve()}[/cyan]")
        console.print(f"  • HTML 报告:    [bold yellow]{exported['html'].resolve()}[/bold yellow] (可双击在浏览器中查看)")


def main():
    parser = build_parser()
    args = parser.parse_args()

    # 处理 mock-server 子命令 (直接同步运行，避免外层 asyncio.run 导致 loop 冲突)
    if args.subcommand == "mock-server":
        from seedance_tester.videostress.mock_server import run_mock_server
        run_mock_server(
            host=args.host,
            port=args.port,
            t2v_duration=args.t2v_duration,
            vlm_ttft=args.vlm_ttft,
            vlm_itl=args.vlm_itl
        )
        return

    asyncio.run(async_main(args))


if __name__ == "__main__":
    main()
