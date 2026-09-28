"""多维度性能报表与可视化生成器 (Performance Reporter & Exporters)

提供全中文本地化支持（对齐 AIPerf 规范）：
1. 终端美化大表格：全中文彩色指标大报表 (Rich Table)
2. SLA 红线检测报表：高亮提示 PASS (达标) / FAIL (未达标)
3. 控制台纯文本报告：summary.txt 与 profile_export_console.txt (无 ANSI 乱码，方便记事本打开与粘贴汇报)
4. CSV 数据导出：summary.csv（中文指标汇总表）与 requests.csv（中文请求明细表），采用 utf-8-sig 编码，Excel 直接打开不乱码
5. JSON 全量导出：benchmark_report.json（支持自动化流水线）
6. 自包含 HTML 交互式性能报告：report.html（双击直接在浏览器查看，包含 KPI、详细指标矩阵与 SLA 判定）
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
from rich.text import Text

from .chinese_translation import (
    translate_metric_name,
    translate_unit,
    translate_stat_key,
    translate_request_header,
)
from .metrics import BenchmarkSummary, DistributionStats, SingleRequestRecord


ROOT_DIR = Path(__file__).resolve().parent.parent


class BenchmarkReporter:
    """压测结果综合展示与导出器（全中文本地化）"""

    def __init__(self, summary: BenchmarkSummary, records: list[SingleRequestRecord] | None = None, output_dir: str | Path | None = None):
        self.summary = summary
        self.records = records or []
        self.console = Console()
        self.output_dir = Path(output_dir) if output_dir else self._create_default_output_dir()
        self.output_dir.mkdir(parents=True, exist_ok=True)

    def _create_default_output_dir(self) -> Path:
        timestamp = time.strftime("%Y%m%d_%H%M%S")
        safe_model = self.summary.model_name.replace("/", "_").replace("\\", "_")
        dir_name = f"{safe_model}-{self.summary.endpoint_type}-c{self.summary.concurrency}-{timestamp}"
        return ROOT_DIR / "results" / dir_name

    def print_console_report(self) -> None:
        """在控制台打印排版精致的中文性能分析报表"""
        self.console.print()
        if self.summary.endpoint_type in ("video_generation", "videos", "t2v"):
            self._render_t2v_table(self.console)
        else:
            self._render_vlm_table(self.console)

        if self.summary.sla_results:
            self._render_sla_table(self.console)

        self.console.print(f"[dim]📁 压测数据与可视化报告已保存至: [bold cyan]{self.output_dir.resolve()}[/bold cyan][/dim]")
        self.console.print()

    def _build_t2v_table(self) -> Table:
        """构建文生视频专用性能表格对象"""
        title = f"[bold green]视频生成性能指标 (Video Generation Metrics)[/bold green] - 模型: [cyan]{self.summary.model_name}[/cyan] (并发={self.summary.concurrency})"
        table = Table(title=title, show_header=True, header_style="bold magenta", border_style="bright_blue")

        table.add_column("指标项 (Metric)", style="bold white", width=38)
        table.add_column("均值 (avg)", justify="right", width=12)
        table.add_column("最小 (min)", justify="right", width=12)
        table.add_column("最大 (max)", justify="right", width=12)
        table.add_column("99分位 (p99)", justify="right", width=13)
        table.add_column("90分位 (p90)", justify="right", width=13)
        table.add_column("50分位 (p50)", justify="right", width=13)
        table.add_column("标准差 (std)", justify="right", width=12)

        def add_dist_row(label: str, stat: DistributionStats | None, unit: str = ""):
            unit_display = f"({unit})" if unit else ""
            full_label = f"{translate_metric_name(label)} {unit_display}".strip()
            if stat:
                table.add_row(
                    full_label,
                    f"{stat.avg:,.2f}",
                    f"{stat.min:,.2f}",
                    f"{stat.max:,.2f}",
                    f"{stat.p99:,.2f}",
                    f"{stat.p90:,.2f}",
                    f"{stat.p50:,.2f}",
                    f"{stat.std:,.2f}",
                )
            else:
                table.add_row(full_label, "-", "-", "-", "-", "-", "-", "-")

        def add_scalar_row(label: str, val: str):
            table.add_row(translate_metric_name(label), val, "-", "-", "-", "-", "-", "-")

        add_dist_row("Request Latency", self.summary.request_latency, "ms")
        add_dist_row("Video Inference Time", self.summary.video_inference_time, "ms")
        add_dist_row("Video Peak Memory", self.summary.video_peak_memory, "MB")
        add_dist_row("Input Sequence Length", self.summary.input_sequence_length, "tokens")
        add_scalar_row("Input Token Throughput", f"{self.summary.input_token_throughput_tps:,.2f} tok/s")
        add_scalar_row("Request Throughput", f"{self.summary.request_throughput_rps:,.2f} req/s")
        add_scalar_row("Completed Request Count", f"{self.summary.total_requests} (成功: {self.summary.success_requests})")
        add_scalar_row("Request Error Rate", f"{self.summary.error_rate_pct:.2f}%")

        # Token 计费审计核算行
        if self.summary.total_reported_tokens is not None:
            add_scalar_row("Reported Video Tokens", f"{self.summary.total_reported_tokens:,} tokens")
        if self.summary.total_expected_tokens is not None:
            add_scalar_row("Expected Video Tokens", f"{self.summary.total_expected_tokens:,} tokens")
        if self.summary.avg_billing_ratio is not None:
            add_scalar_row("Billing Inflation Ratio", f"{self.summary.avg_billing_ratio:.2f}x")
        if self.summary.billing_verdict != "unknown":
            verdict_style_map = {
                "ok": "[bold green]PASS (计费合规)[/bold green]",
                "suspect": "[bold yellow]WARN (疑似虚增)[/bold yellow]",
                "inflated": "[bold red]FAIL (明显虚增)[/bold red]",
            }
            add_scalar_row("Billing Audit Verdict", verdict_style_map.get(self.summary.billing_verdict, self.summary.billing_verdict))

        return table

    def _render_t2v_table(self, console: Console) -> None:
        console.print(self._build_t2v_table())

    def _build_vlm_table(self) -> Table:
        """构建多模态大模型专用性能表格对象"""
        prefill_text = f", Prefill限流={self.summary.prefill_concurrency}" if self.summary.prefill_concurrency else ""
        title = f"[bold green]多模态大模型性能指标 (LLM Metrics)[/bold green] - 模型: [cyan]{self.summary.model_name}[/cyan] (并发={self.summary.concurrency}{prefill_text})"
        table = Table(title=title, show_header=True, header_style="bold magenta", border_style="bright_blue")

        table.add_column("指标项 (Metric)", style="bold white", width=42)
        table.add_column("均值 (avg)", justify="right", width=12)
        table.add_column("最小 (min)", justify="right", width=12)
        table.add_column("最大 (max)", justify="right", width=12)
        table.add_column("99分位 (p99)", justify="right", width=13)
        table.add_column("90分位 (p90)", justify="right", width=13)
        table.add_column("50分位 (p50)", justify="right", width=13)
        table.add_column("标准差 (std)", justify="right", width=12)

        def add_dist_row(label: str, stat: DistributionStats | None, unit: str = ""):
            unit_display = f"({unit})" if unit else ""
            full_label = f"{translate_metric_name(label)} {unit_display}".strip()
            if stat:
                table.add_row(
                    full_label,
                    f"{stat.avg:,.2f}",
                    f"{stat.min:,.2f}",
                    f"{stat.max:,.2f}",
                    f"{stat.p99:,.2f}",
                    f"{stat.p90:,.2f}",
                    f"{stat.p50:,.2f}",
                    f"{stat.std:,.2f}",
                )
            else:
                table.add_row(full_label, "-", "-", "-", "-", "-", "-", "-")

        def add_scalar_row(label: str, val: str):
            table.add_row(translate_metric_name(label), val, "-", "-", "-", "-", "-", "-")

        add_dist_row("Time to First Token (TTFT)", self.summary.ttft, "ms")
        add_dist_row("Inter Token Latency (ITL)", self.summary.itl, "ms")
        add_dist_row("Request Latency", self.summary.request_latency, "ms")
        add_dist_row("Output Token Throughput Per User", self.summary.output_tokens_per_user, "tok/s")
        add_dist_row("Input Sequence Length", self.summary.input_sequence_length, "tokens")
        add_dist_row("Output Sequence Length", self.summary.output_sequence_length, "tokens")
        add_scalar_row("Output Token Throughput", f"{self.summary.output_token_throughput_tps:,.2f} tok/s")
        add_scalar_row("Total Token Throughput", f"{self.summary.total_token_throughput_tps:,.2f} tok/s")
        add_scalar_row("Request Throughput", f"{self.summary.request_throughput_rps:,.2f} req/s")
        add_scalar_row("Completed Request Count", f"{self.summary.total_requests} (成功: {self.summary.success_requests})")
        add_scalar_row("Request Error Rate", f"{self.summary.error_rate_pct:.2f}%")

        return table

    def _render_vlm_table(self, console: Console) -> None:
        console.print(self._build_vlm_table())

    def _build_sla_table(self) -> Table:
        """构建 SLA 质量红线判定表格对象"""
        title = "[bold yellow]业务质量底线守卫校验 (SLA Verification)[/bold yellow]"
        table = Table(title=title, show_header=True, header_style="bold cyan", border_style="yellow")

        table.add_column("指标项 (Metric)", style="bold white", width=36)
        table.add_column("统计维度", width=14)
        table.add_column("判定条件", width=16)
        table.add_column("目标阈值", justify="right", width=14)
        table.add_column("实测数值", justify="right", width=14)
        table.add_column("判定结果 (Status)", justify="center", width=18)

        for r in self.summary.sla_results:
            status_text = "[bold green]PASS (达标)[/bold green]" if r.passed else "[bold red]FAIL (未达标)[/bold red]"
            table.add_row(
                translate_metric_name(r.metric_name),
                translate_stat_key(r.stat_dim),
                f"{r.operator} {r.threshold:,.2f}",
                f"{r.threshold:,.2f}",
                f"{r.actual_value:,.2f}",
                status_text,
            )

        return table

    def _render_sla_table(self, console: Console) -> None:
        console.print()
        console.print(self._build_sla_table())

    def export_all(self) -> dict[str, Path]:
        """导出所有数据与报表文件（TXT, CSV, JSON, HTML）"""
        txt_sum_path, txt_console_path = self.export_console_txt()
        csv_sum_path = self.export_summary_csv()
        csv_req_path = self.export_requests_csv()
        json_path = self.export_json()
        html_path = self.export_html()
        return {
            "summary_txt": txt_sum_path,
            "profile_export_console_txt": txt_console_path,
            "summary_csv": csv_sum_path,
            "requests_csv": csv_req_path,
            "json": json_path,
            "html": html_path,
        }

    def export_console_txt(self) -> tuple[Path, Path]:
        """导出纯文本控制台报告 (summary.txt 和 profile_export_console.txt)

        基于 Rich Console record 机制，剔除 ANSI 控制符，输出纯正、美观的纯文本大表格，
        无论是用 Windows 记事本打开，还是直接复制到飞书、钉钉、微信、邮件均整齐对齐。
        """
        recording_console = Console(record=True, width=120, force_terminal=False, color_system=None)

        # 1. 标题与元数据
        is_t2v = self.summary.endpoint_type in ("video_generation", "videos", "t2v")
        scene_str = "文生视频 (Text-to-Video)" if is_t2v else "多模态视频理解 (Video-to-Text)"
        sla_str = "SLA 全部达标 (PASS)" if self.summary.all_sla_passed else "SLA 存在超标 (FAIL)"

        recording_console.print("=" * 100)
        recording_console.print(f"       视频大模型性能压测控制台报告 (Video Benchmark Console Report)")
        recording_console.print("=" * 100)
        recording_console.print(f"被测模型: {self.summary.model_name}")
        recording_console.print(f"测试场景: {scene_str}")
        recording_console.print(f"测试并发: {self.summary.concurrency} 并发" + (f" (Prefill限流: {self.summary.prefill_concurrency})" if self.summary.prefill_concurrency else ""))
        recording_console.print(f"压测耗时: {self.summary.total_duration_sec:.2f} 秒")
        recording_console.print(f"SLA 状态: {sla_str}")
        recording_console.print(f"生成时间: {time.strftime('%Y-%m-%d %H:%M:%S')}")
        recording_console.print("-" * 100)
        recording_console.print()

        # 2. 打印核心指标大表
        if is_t2v:
            self._render_t2v_table(recording_console)
        else:
            self._render_vlm_table(recording_console)

        # 3. 打印 SLA 表
        if self.summary.sla_results:
            self._render_sla_table(recording_console)

        recording_console.print()
        recording_console.print("=" * 100)
        recording_console.print("报告结束 (End of Report) · 视频大模型压测独立工具")
        recording_console.print("=" * 100)

        # 导出纯文本
        plain_text = recording_console.export_text(styles=False, clear=False)

        # 保存到两个路径以兼容不同的使用习惯：
        # summary.txt 是通用名字，profile_export_console.txt 对应 AIPerf 原生标准名字
        summary_txt_path = self.output_dir / "summary.txt"
        console_txt_path = self.output_dir / "profile_export_console.txt"

        summary_txt_path.write_text(plain_text, encoding="utf-8")
        console_txt_path.write_text(plain_text, encoding="utf-8")

        return summary_txt_path, console_txt_path

    def export_summary_csv(self) -> Path:
        """导出全中文指标汇总 CSV (summary.csv)

        采用 utf-8-sig 编码（带 BOM），在 Windows Excel 中双击打开绝不乱码，
        包含全部指标的中英双显名称、本地化单位及详细分位数分布。
        """
        path = self.output_dir / "summary.csv"
        rows: list[list[Any]] = []
        rows.append([
            "指标项 (Metric)",
            "单位 (Unit)",
            "均值 (avg)",
            "最小 (min)",
            "最大 (max)",
            "50分位 (p50)",
            "90分位 (p90)",
            "95分位 (p95)",
            "99分位 (p99)",
            "标准差 (std)",
        ])

        def append_dist(name: str, unit: str, stat: DistributionStats | None):
            zh_name = translate_metric_name(name)
            zh_unit = translate_unit(unit)
            if stat:
                rows.append([
                    zh_name,
                    zh_unit,
                    f"{stat.avg:.2f}",
                    f"{stat.min:.2f}",
                    f"{stat.max:.2f}",
                    f"{stat.p50:.2f}",
                    f"{stat.p90:.2f}",
                    f"{stat.p95:.2f}",
                    f"{stat.p99:.2f}",
                    f"{stat.std:.2f}",
                ])
            else:
                rows.append([zh_name, zh_unit, "", "", "", "", "", "", "", ""])

        def append_scalar(name: str, unit: str, val: Any):
            zh_name = translate_metric_name(name)
            zh_unit = translate_unit(unit)
            val_str = f"{val:.2f}" if isinstance(val, float) else str(val)
            rows.append([zh_name, zh_unit, val_str, "", "", "", "", "", "", ""])

        if self.summary.endpoint_type in ("video_generation", "videos", "t2v"):
            append_dist("Request Latency", "ms", self.summary.request_latency)
            append_dist("Video Inference Time", "ms", self.summary.video_inference_time)
            append_dist("Video Peak Memory", "MB", self.summary.video_peak_memory)
            append_dist("Input Sequence Length", "tokens", self.summary.input_sequence_length)
            append_scalar("Input Token Throughput", "tok/s", self.summary.input_token_throughput_tps)
            if self.summary.total_reported_tokens is not None:
                append_scalar("Reported Video Tokens", "tokens", self.summary.total_reported_tokens)
            if self.summary.total_expected_tokens is not None:
                append_scalar("Expected Video Tokens", "tokens", self.summary.total_expected_tokens)
            if self.summary.avg_billing_ratio is not None:
                append_scalar("Billing Inflation Ratio", "x", f"{self.summary.avg_billing_ratio:.2f}")
            if self.summary.billing_verdict != "unknown":
                append_scalar("Billing Audit Verdict", "verdict", self.summary.billing_verdict.upper())
        else:
            append_dist("Time to First Token (TTFT)", "ms", self.summary.ttft)
            append_dist("Inter Token Latency (ITL)", "ms", self.summary.itl)
            append_dist("Request Latency", "ms", self.summary.request_latency)
            append_dist("Output Token Throughput Per User", "tok/s", self.summary.output_tokens_per_user)
            append_dist("Input Sequence Length", "tokens", self.summary.input_sequence_length)
            append_dist("Output Sequence Length", "tokens", self.summary.output_sequence_length)
            append_scalar("Output Token Throughput", "tok/s", self.summary.output_token_throughput_tps)
            append_scalar("Total Token Throughput", "tok/s", self.summary.total_token_throughput_tps)

        append_scalar("Request Throughput", "req/s", self.summary.request_throughput_rps)
        append_scalar("Request Error Rate", "%", self.summary.error_rate_pct)
        append_scalar("Completed Request Count", "requests", self.summary.total_requests)
        append_scalar("Good Request Count", "requests", self.summary.success_requests)
        append_scalar("Error Request Count", "requests", self.summary.failed_requests)

        with open(path, "w", newline="", encoding="utf-8-sig") as f:
            writer = csv.writer(f)
            writer.writerows(rows)
        return path

    def export_requests_csv(self) -> Path:
        """导出单笔请求明细 CSV (requests.csv)

        表头中英双重标注，编码采用 utf-8-sig，方便通过 Excel 筛选、透视和生成图表。
        """
        path = self.output_dir / "requests.csv"
        headers = [
            "请求标识 (request_id)",
            "压测阶段 (phase)",
            "状态 (status)",
            "起始时间戳 (start_time)",
            "结束时间戳 (end_time)",
            "端到端耗时_ms (latency_ms)",
            "HTTP状态码 (status_code)",
            "输入Token数 (input_tokens)",
            "输出Token数 (output_tokens)",
            "异步任务ID (job_id)",
            "服务端推理耗时_ms (inference_time_ms)",
            "服务端显存峰值_MB (peak_memory_mb)",
            "首字延迟_ms (ttft_ms)",
            "字间延迟均值_ms (itl_avg_ms)",
            "上报Token数 (reported_tokens)",
            "理论期望Token数 (expected_tokens)",
            "Token虚增比率 (billing_ratio)",
            "计费核验结论 (billing_verdict)",
            "视频下载链接 (video_url)",
            "异常信息 (error_message)",
        ]
        rows = [headers]
        for r in self.records:
            itl_avg = (sum(r.itl_list_ms) / len(r.itl_list_ms)) if r.itl_list_ms else ""
            rows.append([
                r.request_id,
                r.phase,
                r.status,
                f"{r.start_time:.3f}",
                f"{r.end_time:.3f}",
                f"{r.latency_ms:.2f}",
                r.status_code,
                r.input_tokens,
                r.output_tokens,
                r.job_id or "",
                f"{r.inference_time_ms:.2f}" if r.inference_time_ms is not None else "",
                f"{r.peak_memory_mb:.2f}" if r.peak_memory_mb is not None else "",
                f"{r.ttft_ms:.2f}" if r.ttft_ms is not None else "",
                f"{itl_avg:.2f}" if itl_avg != "" else "",
                r.reported_tokens if r.reported_tokens is not None else "",
                r.expected_tokens if r.expected_tokens is not None else "",
                f"{r.billing_ratio:.2f}" if r.billing_ratio is not None else "",
                r.billing_verdict if r.billing_verdict != "unknown" else "",
                r.video_url or "",
                r.error_message or "",
            ])

        with open(path, "w", newline="", encoding="utf-8-sig") as f:
            writer = csv.writer(f)
            writer.writerows(rows)
        return path

    def export_json(self) -> Path:
        """导出全量 JSON 格式 (benchmark_report.json)"""
        path = self.output_dir / "benchmark_report.json"

        def dist_to_dict(d: DistributionStats | None) -> dict[str, Any] | None:
            if not d:
                return None
            return {
                "avg": d.avg, "min": d.min, "max": d.max,
                "p50": d.p50, "p90": d.p90, "p95": d.p95, "p99": d.p99, "std": d.std, "count": d.count
            }

        payload: dict[str, Any] = {
            "meta": {
                "model_name": self.summary.model_name,
                "endpoint_type": self.summary.endpoint_type,
                "concurrency": self.summary.concurrency,
                "prefill_concurrency": self.summary.prefill_concurrency,
                "total_duration_sec": self.summary.total_duration_sec,
                "timestamp": time.strftime("%Y-%m-%d %H:%M:%S"),
            },
            "metrics": {
                "total_requests": self.summary.total_requests,
                "success_requests": self.summary.success_requests,
                "failed_requests": self.summary.failed_requests,
                "error_rate_pct": self.summary.error_rate_pct,
                "request_throughput_rps": self.summary.request_throughput_rps,
                "request_latency_ms": dist_to_dict(self.summary.request_latency),
                "input_sequence_length": dist_to_dict(self.summary.input_sequence_length),
                "input_token_throughput_tps": self.summary.input_token_throughput_tps,
                "video_inference_time_ms": dist_to_dict(self.summary.video_inference_time),
                "video_peak_memory_mb": dist_to_dict(self.summary.video_peak_memory),
                "total_reported_tokens": self.summary.total_reported_tokens,
                "total_expected_tokens": self.summary.total_expected_tokens,
                "avg_billing_ratio": self.summary.avg_billing_ratio,
                "billing_verdict": self.summary.billing_verdict,
                "ttft_ms": dist_to_dict(self.summary.ttft),
                "itl_ms": dist_to_dict(self.summary.itl),
                "output_tokens_per_user": dist_to_dict(self.summary.output_tokens_per_user),
                "output_sequence_length": dist_to_dict(self.summary.output_sequence_length),
                "output_token_throughput_tps": self.summary.output_token_throughput_tps,
                "total_token_throughput_tps": self.summary.total_token_throughput_tps,
            },
            "sla": [
                {
                    "metric": s.metric_name,
                    "metric_name_zh": translate_metric_name(s.metric_name),
                    "stat": s.stat_dim,
                    "stat_zh": translate_stat_key(s.stat_dim),
                    "operator": s.operator,
                    "threshold": s.threshold,
                    "actual": s.actual_value,
                    "passed": s.passed,
                    "desc": s.description
                } for s in self.summary.sla_results
            ]
        }

        with open(path, "w", encoding="utf-8") as f:
            json.dump(payload, f, indent=2, ensure_ascii=False)
        return path

    def export_html(self) -> Path:
        """导出全中文交互式 HTML 报告 (report.html)"""
        path = self.output_dir / "report.html"
        is_t2v = self.summary.endpoint_type in ("video_generation", "videos", "t2v")
        type_badge = "文生视频 (Text-to-Video)" if is_t2v else "视频理解 (Video-to-Text)"
        sla_badge = '<span class="badge pass">SLA 全部达标</span>' if self.summary.all_sla_passed else '<span class="badge fail">SLA 存在超标项</span>'

        # 核心指标卡片数据
        lat_avg = self.summary.request_latency.avg if self.summary.request_latency else 0.0
        lat_p90 = self.summary.request_latency.p90 if self.summary.request_latency else 0.0
        lat_p99 = self.summary.request_latency.p99 if self.summary.request_latency else 0.0
        inf_avg = self.summary.video_inference_time.avg if self.summary.video_inference_time else 0.0
        mem_avg = self.summary.video_peak_memory.avg if self.summary.video_peak_memory else 0.0
        ttft_avg = self.summary.ttft.avg if self.summary.ttft else 0.0
        ttft_p90 = self.summary.ttft.p90 if self.summary.ttft else 0.0
        itl_avg = self.summary.itl.avg if self.summary.itl else 0.0

        kpi_html = f"""
        <div class="kpi-grid">
            <div class="kpi-card">
                <div class="kpi-title">请求吞吐量 (Throughput)</div>
                <div class="kpi-value">{self.summary.request_throughput_rps:.2f} <span class="kpi-unit">req/s</span></div>
                <div class="kpi-sub">成功 {self.summary.success_requests} / 总计 {self.summary.total_requests} 笔</div>
            </div>
            <div class="kpi-card">
                <div class="kpi-title">端到端平均延迟 (Latency avg)</div>
                <div class="kpi-value">{lat_avg:.1f} <span class="kpi-unit">ms</span></div>
                <div class="kpi-sub">P90: {lat_p90:.1f} ms | P99: {lat_p99:.1f} ms</div>
            </div>
        """

        if is_t2v:
            billing_card = ""
            if self.summary.total_reported_tokens is not None or self.summary.billing_verdict != "unknown":
                verdict_color = {"ok": "#10b981", "suspect": "#f59e0b", "inflated": "#ef4444"}.get(self.summary.billing_verdict, "#9ca3af")
                verdict_text = {"ok": "合规 (PASS)", "suspect": "疑似虚增 (WARN)", "inflated": "明显虚增 (FAIL)"}.get(self.summary.billing_verdict, "未核验")
                rep_str = f"{self.summary.total_reported_tokens:,}" if self.summary.total_reported_tokens else "-"
                exp_str = f"{self.summary.total_expected_tokens:,}" if self.summary.total_expected_tokens else "-"
                ratio_str = f"{self.summary.avg_billing_ratio:.2f}x" if self.summary.avg_billing_ratio else "-"
                billing_card = f"""
            <div class="kpi-card">
                <div class="kpi-title">Token计费审计 (Billing Audit)</div>
                <div class="kpi-value" style="color: {verdict_color}; font-size:20px;">{verdict_text}</div>
                <div class="kpi-sub">上报: {rep_str} | 理论: {exp_str} ({ratio_str})</div>
            </div>
                """
            kpi_html += f"""
            <div class="kpi-card">
                <div class="kpi-title">服务端纯推理耗时 (Inference Time)</div>
                <div class="kpi-value">{inf_avg:.1f} <span class="kpi-unit">ms</span></div>
                <div class="kpi-sub">显存峰值: {mem_avg:.0f} MB</div>
            </div>
            <div class="kpi-card">
                <div class="kpi-title">请求错误率 (Error Rate)</div>
                <div class="kpi-value" style="color: {'#10b981' if self.summary.error_rate_pct == 0 else '#ef4444'}">{self.summary.error_rate_pct:.2f} <span class="kpi-unit">%</span></div>
                <div class="kpi-sub">失败请求: {self.summary.failed_requests} 笔</div>
            </div>
            {billing_card}
            </div>
            """
        else:
            kpi_html += f"""
            <div class="kpi-card">
                <div class="kpi-title">首字延迟 TTFT (Prefill耗时)</div>
                <div class="kpi-value">{ttft_avg:.1f} <span class="kpi-unit">ms</span></div>
                <div class="kpi-sub">P90: {ttft_p90:.1f} ms | ITL: {itl_avg:.1f} ms</div>
            </div>
            <div class="kpi-card">
                <div class="kpi-title">全 Token 吞吐量 (Total Tokens)</div>
                <div class="kpi-value">{self.summary.total_token_throughput_tps:.1f} <span class="kpi-unit">tok/s</span></div>
                <div class="kpi-sub">输出吞吐: {self.summary.output_token_throughput_tps:.1f} tok/s</div>
            </div>
            </div>
            """

        # 详细指标分布大表格
        table_rows_html = []
        def make_html_row(name: str, unit: str, stat: DistributionStats | None):
            zh_name = translate_metric_name(name)
            zh_unit = translate_unit(unit)
            if stat:
                return f"""<tr>
                    <td><b>{zh_name}</b> <span style="color:#9ca3af; font-size:12px;">({zh_unit})</span></td>
                    <td style="text-align:right;">{stat.avg:,.2f}</td>
                    <td style="text-align:right;">{stat.min:,.2f}</td>
                    <td style="text-align:right;">{stat.max:,.2f}</td>
                    <td style="text-align:right;">{stat.p50:,.2f}</td>
                    <td style="text-align:right;">{stat.p90:,.2f}</td>
                    <td style="text-align:right;">{stat.p99:,.2f}</td>
                    <td style="text-align:right;">{stat.std:,.2f}</td>
                </tr>"""
            else:
                return f"""<tr>
                    <td><b>{zh_name}</b> <span style="color:#9ca3af; font-size:12px;">({zh_unit})</span></td>
                    <td style="text-align:right;">-</td><td style="text-align:right;">-</td><td style="text-align:right;">-</td>
                    <td style="text-align:right;">-</td><td style="text-align:right;">-</td><td style="text-align:right;">-</td><td style="text-align:right;">-</td>
                </tr>"""

        if is_t2v:
            table_rows_html.append(make_html_row("Request Latency", "ms", self.summary.request_latency))
            table_rows_html.append(make_html_row("Video Inference Time", "ms", self.summary.video_inference_time))
            table_rows_html.append(make_html_row("Video Peak Memory", "MB", self.summary.video_peak_memory))
            table_rows_html.append(make_html_row("Input Sequence Length", "tokens", self.summary.input_sequence_length))
        else:
            table_rows_html.append(make_html_row("Time to First Token (TTFT)", "ms", self.summary.ttft))
            table_rows_html.append(make_html_row("Inter Token Latency (ITL)", "ms", self.summary.itl))
            table_rows_html.append(make_html_row("Request Latency", "ms", self.summary.request_latency))
            table_rows_html.append(make_html_row("Output Token Throughput Per User", "tok/s", self.summary.output_tokens_per_user))
            table_rows_html.append(make_html_row("Input Sequence Length", "tokens", self.summary.input_sequence_length))
            table_rows_html.append(make_html_row("Output Sequence Length", "tokens", self.summary.output_sequence_length))

        detailed_table_html = f"""
        <div class="section-title">详细指标统计分布表 (Detailed Metrics Distribution)</div>
        <div class="table-container">
            <table>
                <thead>
                    <tr>
                        <th>指标项 (Metric)</th>
                        <th style="text-align:right;">均值 (avg)</th>
                        <th style="text-align:right;">最小 (min)</th>
                        <th style="text-align:right;">最大 (max)</th>
                        <th style="text-align:right;">50分位 (p50)</th>
                        <th style="text-align:right;">90分位 (p90)</th>
                        <th style="text-align:right;">99分位 (p99)</th>
                        <th style="text-align:right;">标准差 (std)</th>
                    </tr>
                </thead>
                <tbody>
                    {"".join(table_rows_html)}
                </tbody>
            </table>
        </div>
        """

        # SLA 表格 HTML
        sla_html = ""
        if self.summary.sla_results:
            sla_rows = "".join([
                f"""<tr>
                    <td><b>{translate_metric_name(r.metric_name)}</b></td>
                    <td>{translate_stat_key(r.stat_dim)}</td>
                    <td>{r.operator} {r.threshold:,.2f}</td>
                    <td>{r.actual_value:,.2f}</td>
                    <td><span class="badge {'pass' if r.passed else 'fail'}">{'PASS (达标)' if r.passed else 'FAIL (未达标)'}</span></td>
                </tr>"""
                for r in self.summary.sla_results
            ])
            sla_html = f"""
            <div class="section-title">业务质量底线守卫校验 (SLA Verification)</div>
            <div class="table-container">
                <table>
                    <thead>
                        <tr><th>指标名 (Metric)</th><th>统计维度</th><th>判定阈值</th><th>实际测得数值</th><th>结果 (Status)</th></tr>
                    </thead>
                    <tbody>
                        {sla_rows}
                    </tbody>
                </table>
            </div>
            """

        html_content = f"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
    <meta charset="UTF-8">
    <meta name="viewport" content="width=device-width, initial-scale=1.0">
    <title>视频大模型压测性能报告 - {self.summary.model_name}</title>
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
        * {{ box-sizing: border-box; margin: 0; padding: 0; font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, "PingFang SC", "Hiragino Sans GB", "Microsoft YaHei", sans-serif; }}
        body {{ background-color: var(--bg-color); color: var(--text-main); padding: 40px 24px; }}
        .container {{ max-width: 1200px; margin: 0 auto; }}
        .header {{ margin-bottom: 32px; border-bottom: 1px solid var(--card-border); padding-bottom: 24px; display: flex; justify-content: space-between; align-items: flex-end; }}
        .header h1 {{ font-size: 28px; background: var(--accent-gradient); -webkit-background-clip: text; -webkit-text-fill-color: transparent; }}
        .header-meta {{ color: var(--text-sub); font-size: 14px; margin-top: 8px; }}
        .badge {{ padding: 4px 12px; border-radius: 9999px; font-size: 12px; font-weight: 600; display: inline-block; }}
        .badge.pass {{ background-color: rgba(16, 185, 129, 0.2); color: var(--pass-color); border: 1px solid var(--pass-color); }}
        .badge.fail {{ background-color: rgba(239, 68, 68, 0.2); color: var(--fail-color); border: 1px solid var(--fail-color); }}
        .kpi-grid {{ display: grid; grid-template-columns: repeat(auto-fit, minmax(240px, 1fr)); gap: 18px; margin-bottom: 36px; }}
        .kpi-card {{ background: var(--card-bg); border: 1px solid var(--card-border); border-radius: 12px; padding: 20px; }}
        .kpi-title {{ font-size: 13px; color: var(--text-sub); text-transform: uppercase; letter-spacing: 0.5px; }}
        .kpi-value {{ font-size: 32px; font-weight: 700; margin: 10px 0; color: #fff; }}
        .kpi-unit {{ font-size: 16px; font-weight: normal; color: var(--text-sub); }}
        .kpi-sub {{ font-size: 12px; color: var(--text-sub); }}
        .section-title {{ font-size: 18px; font-weight: 600; margin: 32px 0 16px 0; color: var(--text-main); }}
        .table-container {{ background: var(--card-bg); border: 1px solid var(--card-border); border-radius: 12px; overflow-x: auto; margin-bottom: 24px; }}
        table {{ width: 100%; border-collapse: collapse; text-align: left; font-size: 14px; }}
        th {{ background-color: rgba(255, 255, 255, 0.04); color: var(--text-sub); font-weight: 600; padding: 14px 18px; border-bottom: 1px solid var(--card-border); }}
        td {{ padding: 14px 18px; border-bottom: 1px solid rgba(255, 255, 255, 0.03); color: var(--text-main); }}
        tr:last-child td {{ border-bottom: none; }}
        tr:hover td {{ background-color: rgba(255, 255, 255, 0.02); }}
        .footer {{ text-align: center; color: var(--text-sub); font-size: 13px; margin-top: 48px; border-top: 1px solid var(--card-border); padding-top: 24px; }}
    </style>
</head>
<body>
    <div class="container">
        <div class="header">
            <div>
                <h1>视频大模型性能压测报告</h1>
                <div class="header-meta">
                    <b>被测模型:</b> {self.summary.model_name} &nbsp;|&nbsp;
                    <b>测试场景:</b> {type_badge} &nbsp;|&nbsp;
                    <b>压测并发:</b> {self.summary.concurrency} &nbsp;|&nbsp;
                    <b>测试时间:</b> {time.strftime("%Y-%m-%d %H:%M:%S")}
                </div>
            </div>
            <div>
                {sla_badge}
            </div>
        </div>

        {kpi_html}
        {detailed_table_html}
        {sla_html}

        <div class="footer">
            视频大模型压测独立工具 (Video Benchmark Tool) · 中国东信
        </div>
    </div>
</body>
</html>
        """
        with open(path, "w", encoding="utf-8") as f:
            f.write(html_content)
        return path
