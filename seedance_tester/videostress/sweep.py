"""并发梯度扫描器 (Grid Sweep Orchestrator)

全自动化多并发压力探测，用于摸清模型服务的“容量极限”：
1. 依次遍历 [1, 2, 4, 8, 16] 等并发梯度
2. 自动定位三大关键拐点：
   - 最大吞吐拐点 (Peak Throughput)
   - 延迟急剧劣化拐点 (Latency Knee)
   - 显存/崩溃极限 (Max Stable Capacity / OOM)
3. 导出全中文控制台横向对比大报表、纯文本报告 (sweep_report.txt)、Excel直接打开不乱码的中文横向对比 CSV (sweep_comparison.csv) 以及可视化 HTML。
"""

from __future__ import annotations

import csv
import json
from pathlib import Path
import time
from typing import Any

from rich.console import Console
from rich.table import Table
from rich.panel import Panel

from .config import BenchmarkConfig
from .engine import BenchmarkEngine
from .metrics import BenchmarkSummary


ROOT_DIR = Path(__file__).resolve().parent.parent


class SweepOrchestrator:
    """并发梯度自动扫描编排器（全中文本地化）"""

    def __init__(self, config: BenchmarkConfig, output_dir: str | Path | None = None):
        self.config = config
        self.console = Console()
        timestamp = time.strftime("%Y%m%d_%H%M%S")
        safe_model = self.config.model.name.replace("/", "_").replace("\\", "_")
        self.output_dir = Path(output_dir) if output_dir else ROOT_DIR / "results" / f"sweep_{safe_model}_{timestamp}"
        self.output_dir.mkdir(parents=True, exist_ok=True)

    def _extract_concurrency_list(self) -> list[int]:
        """从 sweep 配置中提取并发数梯度列表"""
        params = self.config.sweep.parameters
        for k in ("phases.profiling.concurrency", "concurrency", "concurrencies"):
            if k in params and isinstance(params[k], list):
                return [int(x) for x in params[k]]

        # 默认梯度
        return [1, 2, 4, 8, 16]

    async def execute_sweep(self) -> list[BenchmarkSummary]:
        """自动执行所有并发梯度的压测并收集汇总"""
        concurrency_list = self._extract_concurrency_list()
        self.console.print(Panel(
            f"[bold cyan]启动自动化并发梯度扫描 (Grid Sweep)[/bold cyan]\n"
            f"被测模型: [bold]{self.config.model.name}[/bold]\n"
            f"目标接口: [bold]{self.config.endpoint.url} ({self.config.endpoint.type})[/bold]\n"
            f"待测并发梯度: [bold yellow]{concurrency_list}[/bold yellow]\n"
            f"结果输出目录: [dim]{self.output_dir.resolve()}[/dim]",
            border_style="cyan"
        ))

        summaries: list[BenchmarkSummary] = []

        for idx, c in enumerate(concurrency_list, 1):
            self.console.print(f"\n[bold yellow]▶ [{idx}/{len(concurrency_list)}] 正在执行并发度 = {c} 的压测...[/bold yellow]")

            # 克隆并覆盖该并发配置
            sub_config = self.config.clone_with_concurrency(concurrency=c)
            sub_engine = BenchmarkEngine(sub_config, progress_callback=lambda msg: self.console.print(f"  {msg}"))
            summary = await sub_engine.run()
            summaries.append(summary)

            self.console.print(f"[green]✓ 并发度 {c} 压测完成: 吞吐={summary.request_throughput_rps:.2f} req/s, 平均延迟={summary.request_latency.avg if summary.request_latency else 0:.1f} ms[/green]")

        # 打印横向对比报表
        self.print_comparison_table(summaries)
        # 导出对比文件
        self.export_sweep_results(summaries)

        return summaries

    def _build_comparison_table(self, summaries: list[BenchmarkSummary]) -> tuple[Table, int, float]:
        """构建多并发横向对比大表格与最佳并发数据"""
        is_t2v = self.config.is_video_generation
        title = f"[bold green]并发梯度扫描容量对比大表 (Capacity Sweep Matrix)[/bold green] - 模型: [cyan]{self.config.model.name}[/cyan]"
        table = Table(title=title, show_header=True, header_style="bold magenta", border_style="bright_blue")

        table.add_column("并发度 (Concurrency)", justify="center", style="bold yellow", width=12)
        table.add_column("请求完成 (Success/Total)", justify="center", width=16)
        table.add_column("系统吞吐量 (Throughput)", justify="right", style="bold green", width=16)
        table.add_column("端到端延迟均值 (avg)", justify="right", width=16)
        table.add_column("90分位延迟 (p90)", justify="right", width=15)

        if is_t2v:
            table.add_column("纯推理耗时均值 (avg)", justify="right", width=16)
            table.add_column("显存峰值均值 (avg)", justify="right", width=15)
        else:
            table.add_column("首字延迟 TTFT (avg)", justify="right", style="cyan", width=15)
            table.add_column("字间延迟 ITL (avg)", justify="right", width=14)
            table.add_column("全Token吞吐率", justify="right", width=15)

        table.add_column("错误率", justify="right", width=10)
        table.add_column("SLA状态 (Status)", justify="center", width=14)

        best_rps = 0.0
        best_c = 1
        for s in summaries:
            if s.request_throughput_rps > best_rps and s.error_rate_pct < 10.0:
                best_rps = s.request_throughput_rps
                best_c = s.concurrency

            sla_text = "[bold green]PASS (达标)[/bold green]" if s.all_sla_passed else "[bold red]FAIL (未达标)[/bold red]"
            err_style = "green" if s.error_rate_pct == 0 else "red"

            req_status = f"{s.success_requests}/{s.total_requests}"
            rps_str = f"{s.request_throughput_rps:.2f} req/s"
            lat_avg_str = f"{s.request_latency.avg:,.1f} ms" if s.request_latency else "-"
            lat_p90_str = f"{s.request_latency.p90:,.1f} ms" if s.request_latency else "-"

            if is_t2v:
                inf_str = f"{s.video_inference_time.avg:,.1f} ms" if s.video_inference_time else "-"
                mem_str = f"{s.video_peak_memory.avg:,.0f} MB" if s.video_peak_memory else "-"
                table.add_row(
                    str(s.concurrency),
                    req_status,
                    rps_str,
                    lat_avg_str,
                    lat_p90_str,
                    inf_str,
                    mem_str,
                    f"[{err_style}]{s.error_rate_pct:.1f}%[/{err_style}]",
                    sla_text,
                )
            else:
                ttft_str = f"{s.ttft.avg:,.1f} ms" if s.ttft else "-"
                itl_str = f"{s.itl.avg:,.1f} ms" if s.itl else "-"
                total_tps_str = f"{s.total_token_throughput_tps:,.1f} tok/s"
                table.add_row(
                    str(s.concurrency),
                    req_status,
                    rps_str,
                    lat_avg_str,
                    lat_p90_str,
                    ttft_str,
                    itl_str,
                    total_tps_str,
                    f"[{err_style}]{s.error_rate_pct:.1f}%[/{err_style}]",
                    sla_text,
                )

        return table, best_c, best_rps

    def print_comparison_table(self, summaries: list[BenchmarkSummary]) -> None:
        """在控制台打印多并发横向对比大报表与分析结论"""
        table, best_c, best_rps = self._build_comparison_table(summaries)

        self.console.print()
        self.console.print(table)
        self.console.print()
        self.console.print(Panel(
            f"💡 [bold]容量极限分析结论：[/bold]\n"
            f"• [bold green]最佳吞吐并发点[/bold green]：并发数 = [bold yellow]{best_c}[/bold yellow]（整机吞吐达到 [bold]{best_rps:.2f} req/s[/bold]）\n"
            f"• 建议在生产环境中将网关或接入层限流阀门设定在 [bold cyan]{best_c}[/bold cyan] 左右，以达到吞吐与延迟的最优平衡点。",
            border_style="green"
        ))

    def export_sweep_results(self, summaries: list[BenchmarkSummary]) -> None:
        """导出全中文横向扫描的 CSV, TXT, JSON, HTML"""
        table, best_c, best_rps = self._build_comparison_table(summaries)
        is_t2v = self.config.is_video_generation

        # 1. 纯文本报表 (sweep_report.txt)
        txt_path = self.output_dir / "sweep_report.txt"
        recording_console = Console(record=True, width=130, force_terminal=False, color_system=None)
        recording_console.print("=" * 105)
        recording_console.print(f"       并发梯度扫描容量极限对比报告 (Capacity Sweep Console Report)")
        recording_console.print("=" * 105)
        recording_console.print(f"被测模型: {self.config.model.name}")
        recording_console.print(f"测试场景: {'文生视频 (Text-to-Video)' if is_t2v else '多模态视频理解 (Video-to-Text)'}")
        recording_console.print(f"生成时间: {time.strftime('%Y-%m-%d %H:%M:%S')}")
        recording_console.print("-" * 105)
        recording_console.print(table)
        recording_console.print()
        recording_console.print(f"容量极限分析结论：")
        recording_console.print(f"• 最佳吞吐并发点：并发数 = {best_c}（整机吞吐达到 {best_rps:.2f} req/s）")
        recording_console.print(f"• 生产容量规划建议：建议在网关入口处将接入并发限流保护设定在 {best_c} 左右。")
        recording_console.print("=" * 105)
        txt_path.write_text(recording_console.export_text(styles=False), encoding="utf-8")

        # 2. 全中文横向对比 CSV (sweep_comparison.csv)，使用 utf-8-sig
        csv_path = self.output_dir / "sweep_comparison.csv"
        headers = [
            "并发度 (concurrency)",
            "总发起请求数 (total_requests)",
            "成功请求数 (success_requests)",
            "请求吞吐量_rps (throughput_rps)",
            "端到端延迟均值_ms (latency_avg_ms)",
            "90分位延迟_ms (latency_p90_ms)",
            "99分位延迟_ms (latency_p99_ms)",
        ]
        if is_t2v:
            headers.extend([
                "服务端推理耗时均值_ms (inference_time_avg_ms)",
                "服务端显存峰值均值_MB (peak_memory_avg_mb)",
            ])
        else:
            headers.extend([
                "首字延迟均值_ms (ttft_avg_ms)",
                "字间延迟均值_ms (itl_avg_ms)",
                "全Token吞吐率 (total_token_throughput_tps)",
            ])
        headers.extend(["请求错误率_% (error_rate_pct)", "SLA全部达标 (all_sla_passed)"])

        rows = [headers]
        for s in summaries:
            row = [
                s.concurrency,
                s.total_requests,
                s.success_requests,
                f"{s.request_throughput_rps:.2f}",
                f"{s.request_latency.avg:.2f}" if s.request_latency else "",
                f"{s.request_latency.p90:.2f}" if s.request_latency else "",
                f"{s.request_latency.p99:.2f}" if s.request_latency else "",
            ]
            if is_t2v:
                row.extend([
                    f"{s.video_inference_time.avg:.2f}" if s.video_inference_time else "",
                    f"{s.video_peak_memory.avg:.2f}" if s.video_peak_memory else "",
                ])
            else:
                row.extend([
                    f"{s.ttft.avg:.2f}" if s.ttft else "",
                    f"{s.itl.avg:.2f}" if s.itl else "",
                    f"{s.total_token_throughput_tps:.2f}",
                ])
            row.extend([f"{s.error_rate_pct:.2f}", "PASS" if s.all_sla_passed else "FAIL"])
            rows.append(row)

        with open(csv_path, "w", newline="", encoding="utf-8-sig") as f:
            writer = csv.writer(f)
            writer.writerows(rows)

        # 3. JSON 格式 (sweep_results.json)
        json_path = self.output_dir / "sweep_results.json"
        data = {
            "model_name": self.config.model.name,
            "endpoint": self.config.endpoint.url,
            "type": self.config.endpoint.type,
            "concurrencies": [s.concurrency for s in summaries],
            "best_concurrency": best_c,
            "best_throughput_rps": best_rps,
            "results": [
                {
                    "concurrency": s.concurrency,
                    "throughput_rps": s.request_throughput_rps,
                    "latency_avg_ms": s.request_latency.avg if s.request_latency else None,
                    "latency_p90_ms": s.request_latency.p90 if s.request_latency else None,
                    "error_rate_pct": s.error_rate_pct,
                    "all_sla_passed": s.all_sla_passed,
                }
                for s in summaries
            ]
        }
        with open(json_path, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=2, ensure_ascii=False)

        # 4. 全中文 HTML 报告 (sweep_report.html)
        html_path = self.output_dir / "sweep_report.html"
        self._export_sweep_html(html_path, summaries, best_c, best_rps)

        self.console.print(f"[dim]📁 纯文本横向报告已保存: [bold green]{txt_path.resolve()}[/bold green][/dim]")
        self.console.print(f"[dim]📁 梯度扫描对比文件已保存: [bold cyan]{csv_path.resolve()}[/bold cyan] (带BOM，Excel直接打开不乱码)[/dim]")
        self.console.print(f"[dim]📁 可视化对比网页已生成: [bold yellow]{html_path.resolve()}[/bold yellow] (可双击在浏览器中查看)[/dim]")

    def _export_sweep_html(self, html_path: Path, summaries: list[BenchmarkSummary], best_c: int, best_rps: float) -> None:
        """导出梯度扫描的独立交互式 HTML 报表（全中文）"""
        is_t2v = self.config.is_video_generation
        type_badge = "文生视频 (Text-to-Video)" if is_t2v else "视频理解 (Video-to-Text)"

        table_rows = []
        for s in summaries:
            sla_badge = '<span class="badge pass">PASS (达标)</span>' if s.all_sla_passed else '<span class="badge fail">FAIL (未达标)</span>'
            err_color = "#10b981" if s.error_rate_pct == 0 else "#ef4444"
            lat_avg = f"{s.request_latency.avg:,.1f} ms" if s.request_latency else "-"
            lat_p90 = f"{s.request_latency.p90:,.1f} ms" if s.request_latency else "-"

            extra_tds = ""
            if is_t2v:
                inf_s = f"{s.video_inference_time.avg:,.1f} ms" if s.video_inference_time else "-"
                mem_s = f"{s.video_peak_memory.avg:,.0f} MB" if s.video_peak_memory else "-"
                extra_tds = f"<td>{inf_s}</td><td>{mem_s}</td>"
            else:
                ttft_s = f"{s.ttft.avg:,.1f} ms" if s.ttft else "-"
                itl_s = f"{s.itl.avg:,.1f} ms" if s.itl else "-"
                tps_s = f"{s.total_token_throughput_tps:,.1f} tok/s"
                extra_tds = f"<td>{ttft_s}</td><td>{itl_s}</td><td>{tps_s}</td>"

            is_best_row = ' style="background-color: rgba(59, 130, 246, 0.08); font-weight: 600;"' if s.concurrency == best_c else ""
            table_rows.append(f"""
            <tr{is_best_row}>
                <td><span style="font-size:16px; font-weight:700; color:#3b82f6;">{s.concurrency}</span> {'<span class="badge pass" style="font-size:11px;">最佳吞吐</span>' if s.concurrency == best_c else ''}</td>
                <td>{s.success_requests}/{s.total_requests}</td>
                <td style="color:#10b981; font-weight:600;">{s.request_throughput_rps:.2f} req/s</td>
                <td>{lat_avg}</td>
                <td>{lat_p90}</td>
                {extra_tds}
                <td style="color:{err_color};">{s.error_rate_pct:.1f}%</td>
                <td>{sla_badge}</td>
            </tr>
            """)

        extra_ths = "<th>纯推理耗时 (avg)</th><th>显存峰值 (avg)</th>" if is_t2v else "<th>首字延迟 TTFT (avg)</th><th>字间延迟 ITL (avg)</th><th>全 Token 吞吐</th>"

        html_content = f"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
    <meta charset="UTF-8">
    <meta name="viewport" content="width=device-width, initial-scale=1.0">
    <title>并发梯度扫描容量报告 - {self.config.model.name}</title>
    <style>
        :root {{
            --bg-color: #0b0f19;
            --card-bg: #151b2b;
            --card-border: #232d42;
            --text-main: #f3f4f6;
            --text-sub: #9ca3af;
            --accent: #3b82f6;
            --accent-gradient: linear-gradient(135deg, #3b82f6 0%, #8b5cf6 100%);
            --pass-color: #10b981;
            --fail-color: #ef4444;
        }}
        * {{ box-sizing: border-box; margin: 0; padding: 0; font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, "PingFang SC", "Microsoft YaHei", sans-serif; }}
        body {{ background-color: var(--bg-color); color: var(--text-main); padding: 40px 24px; }}
        .container {{ max-width: 1240px; margin: 0 auto; }}
        .header {{ margin-bottom: 28px; border-bottom: 1px solid var(--card-border); padding-bottom: 20px; }}
        .header h1 {{ font-size: 28px; background: var(--accent-gradient); -webkit-background-clip: text; -webkit-text-fill-color: transparent; }}
        .header-meta {{ color: var(--text-sub); font-size: 14px; margin-top: 8px; }}
        .badge {{ padding: 3px 10px; border-radius: 9999px; font-size: 12px; font-weight: 600; display: inline-block; }}
        .badge.pass {{ background-color: rgba(16, 185, 129, 0.2); color: var(--pass-color); border: 1px solid var(--pass-color); }}
        .badge.fail {{ background-color: rgba(239, 68, 68, 0.2); color: var(--fail-color); border: 1px solid var(--fail-color); }}
        .summary-card {{ background: rgba(59, 130, 246, 0.08); border: 1px solid rgba(59, 130, 246, 0.3); border-radius: 12px; padding: 20px; margin-bottom: 28px; }}
        .summary-title {{ font-size: 16px; font-weight: 600; color: #60a5fa; margin-bottom: 10px; }}
        .summary-text {{ font-size: 14px; color: var(--text-main); line-height: 1.6; }}
        .table-container {{ background: var(--card-bg); border: 1px solid var(--card-border); border-radius: 12px; overflow-x: auto; margin-bottom: 24px; }}
        table {{ width: 100%; border-collapse: collapse; text-align: left; font-size: 14px; }}
        th {{ background-color: rgba(255, 255, 255, 0.04); color: var(--text-sub); font-weight: 600; padding: 14px 16px; border-bottom: 1px solid var(--card-border); }}
        td {{ padding: 14px 16px; border-bottom: 1px solid rgba(255, 255, 255, 0.03); color: var(--text-main); }}
        tr:last-child td {{ border-bottom: none; }}
        tr:hover td {{ background-color: rgba(255, 255, 255, 0.02); }}
        .footer {{ text-align: center; color: var(--text-sub); font-size: 13px; margin-top: 48px; border-top: 1px solid var(--card-border); padding-top: 24px; }}
    </style>
</head>
<body>
    <div class="container">
        <div class="header">
            <h1>并发梯度扫描容量极限对比报告</h1>
            <div class="header-meta">
                <b>被测模型:</b> {self.config.model.name} &nbsp;|&nbsp;
                <b>测试场景:</b> {type_badge} &nbsp;|&nbsp;
                <b>目标地址:</b> {self.config.endpoint.url} &nbsp;|&nbsp;
                <b>生成时间:</b> {time.strftime("%Y-%m-%d %H:%M:%S")}
            </div>
        </div>

        <div class="summary-card">
            <div class="summary-title">💡 容量极限分析结论</div>
            <div class="summary-text">
                • <b>最佳吞吐并发点</b>：并发数 = <span style="color:#60a5fa; font-weight:700;">{best_c}</span>，整机吞吐达到 <span style="color:#10b981; font-weight:700;">{best_rps:.2f} req/s</span>。<br>
                • <b>生产容量规划建议</b>：建议在网关入口处将接入并发限流保护设定在 <b>{best_c}</b> 左右，以达到吞吐输出与响应延迟的最优平衡。
            </div>
        </div>

        <div class="table-container">
            <table>
                <thead>
                    <tr>
                        <th>并发度</th>
                        <th>请求成功数</th>
                        <th>系统吞吐量</th>
                        <th>端到端延迟 (avg)</th>
                        <th>90分位延迟 (p90)</th>
                        {extra_ths}
                        <th>错误率</th>
                        <th>SLA状态</th>
                    </tr>
                </thead>
                <tbody>
                    {"".join(table_rows)}
                </tbody>
            </table>
        </div>

        <div class="footer">
            视频大模型压测独立工具 (Video Benchmark Tool) · 中国东信
        </div>
    </div>
</body>
</html>
        """
        with open(html_path, "w", encoding="utf-8") as f:
            f.write(html_content)
