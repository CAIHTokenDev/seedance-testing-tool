"""高精度性能指标采集与统计计算引擎 (Performance Metrics Engine)

全面覆盖：
- 文生视频 (T2V) 专用指标：Request Latency, Video Inference Time, Video Peak Memory, Throughput
- 视频理解 (VLM) 专用指标：TTFT, ITL, Output Token Throughput Per User, ISL, OSL, Total Throughput
- 完整统计分布：avg, min, max, p50, p90, p95, p99, std
- SLA 业务红线校验：支持自动化判定各项性能指标是否达标
"""

from __future__ import annotations

from dataclasses import dataclass, field
import math
from typing import Any
import numpy as np


@dataclass
class SingleRequestRecord:
    """单个请求的完整生命周期度量记录"""
    request_id: str
    phase: str                      # "warmup" | "profiling"
    status: str                     # "SUCCESS" | "FAILED" | "TIMEOUT" | "CANCELLED"
    start_time: float               # 起始绝对时间戳 (秒)
    end_time: float                 # 结束绝对时间戳 (秒)
    latency_ms: float               # 端到端总耗时 (毫秒)
    error_message: str | None = None
    status_code: int = 200

    # 文生视频 (T2V) 扩展字段
    job_id: str | None = None
    submit_latency_ms: float = 0.0
    poll_count: int = 0
    inference_time_ms: float | None = None  # 服务端纯推理耗时 (ms)
    peak_memory_mb: float | None = None     # 服务端显存峰值 (MB)
    video_size_bytes: int = 0
    reported_tokens: int | None = None      # 服务端上报的 Token 用量
    expected_tokens: int | None = None      # 依据分辨率/时长/帧率推算的理论期望 Token
    billing_ratio: float | None = None      # reported / expected 虚增比率
    billing_verdict: str = "unknown"        # "ok" | "suspect" | "inflated" | "unknown"
    video_url: str | None = None            # 生成的视频下载链接

    # 多模态视频理解 (VLM) 扩展字段
    ttft_ms: float | None = None            # 首字延迟 Time to First Token (ms)
    chunk_timestamps_ms: list[float] = field(default_factory=list)  # 每个 SSE Chunk 的接收相对耗时
    itl_list_ms: list[float] = field(default_factory=list)          # 字间延迟 Inter-Token Latencies (ms)
    input_tokens: int = 0                   # 输入 Token 总数
    output_tokens: int = 0                  # 输出 Token 总数

    @property
    def is_success(self) -> bool:
        return self.status == "SUCCESS"


@dataclass
class DistributionStats:
    """统计分布指标（平均值、极值、各分位点、标准差）"""
    avg: float = 0.0
    min: float = 0.0
    max: float = 0.0
    p50: float = 0.0
    p90: float = 0.0
    p95: float = 0.0
    p99: float = 0.0
    std: float = 0.0
    count: int = 0

    @classmethod
    def from_values(cls, values: list[float]) -> DistributionStats | None:
        if not values:
            return None
        arr = np.array(values, dtype=np.float64)
        return cls(
            avg=float(np.mean(arr)),
            min=float(np.min(arr)),
            max=float(np.max(arr)),
            p50=float(np.percentile(arr, 50)),
            p90=float(np.percentile(arr, 90)),
            p95=float(np.percentile(arr, 95)),
            p99=float(np.percentile(arr, 99)),
            std=float(np.std(arr)),
            count=len(values),
        )


@dataclass
class SLACheckResult:
    """单个 SLA 规则的判定结果"""
    metric_name: str
    stat_dim: str       # "avg", "p90", "p95", "p99", "max"
    operator: str       # "le", "lt", "ge", "gt", "eq"
    threshold: float
    actual_value: float
    passed: bool
    description: str


@dataclass
class BenchmarkSummary:
    """压测结果综合汇总对象"""
    model_name: str
    endpoint_type: str              # "video_generation" | "chat"
    concurrency: int
    prefill_concurrency: int | None
    total_duration_sec: float
    total_requests: int
    success_requests: int
    failed_requests: int
    error_rate_pct: float
    request_throughput_rps: float

    # 分布统计
    request_latency: DistributionStats | None = None
    input_sequence_length: DistributionStats | None = None
    input_token_throughput_tps: float = 0.0

    # T2V 专有指标
    video_inference_time: DistributionStats | None = None
    video_peak_memory: DistributionStats | None = None

    # Token 计费审计汇总指标
    total_reported_tokens: int | None = None
    total_expected_tokens: int | None = None
    avg_billing_ratio: float | None = None
    billing_verdict: str = "unknown"        # "ok" | "suspect" | "inflated" | "unknown"

    # VLM 专有指标
    ttft: DistributionStats | None = None
    itl: DistributionStats | None = None
    output_tokens_per_user: DistributionStats | None = None
    output_sequence_length: DistributionStats | None = None
    output_token_throughput_tps: float = 0.0
    total_token_throughput_tps: float = 0.0

    # SLA 判定结果
    sla_results: list[SLACheckResult] = field(default_factory=list)

    @property
    def all_sla_passed(self) -> bool:
        return all(r.passed for r in self.sla_results) if self.sla_results else True


class MetricsCollector:
    """性能指标采集器与聚合计算器"""

    def __init__(self, model_name: str, endpoint_type: str, concurrency: int, prefill_concurrency: int | None = None):
        self.model_name = model_name
        self.endpoint_type = endpoint_type
        self.concurrency = concurrency
        self.prefill_concurrency = prefill_concurrency
        self.records: list[SingleRequestRecord] = []
        self.start_wall_time: float = 0.0
        self.end_wall_time: float = 0.0

    def start(self) -> None:
        import time
        self.start_wall_time = time.perf_counter()

    def stop(self) -> None:
        import time
        self.end_wall_time = time.perf_counter()

    def add_record(self, record: SingleRequestRecord) -> None:
        self.records.append(record)

    def compute_summary(self, sla_rules: dict[str, Any] | None = None, include_warmup: bool = False) -> BenchmarkSummary:
        """汇总计算全量统计指标"""
        # 默认只统计正式 profiling 阶段的请求
        filtered = [r for r in self.records if include_warmup or r.phase == "profiling"]
        success_records = [r for r in filtered if r.is_success]

        total_req = len(filtered)
        succ_req = len(success_records)
        fail_req = total_req - succ_req
        err_rate = (fail_req / total_req * 100.0) if total_req > 0 else 0.0

        duration = max(0.001, self.end_wall_time - self.start_wall_time)
        rps = succ_req / duration if duration > 0 else 0.0

        # 1. 基础端到端延迟统计
        latencies = [r.latency_ms for r in success_records]
        req_latency_stats = DistributionStats.from_values(latencies)

        # 2. 输入 Token 统计
        input_tokens_list = [float(r.input_tokens) for r in success_records if r.input_tokens > 0]
        isl_stats = DistributionStats.from_values(input_tokens_list)
        total_input_tokens = sum(input_tokens_list)
        input_tps = total_input_tokens / duration if duration > 0 else 0.0

        # 3. T2V 专有指标统计
        inference_times = [r.inference_time_ms for r in success_records if r.inference_time_ms is not None]
        inference_stats = DistributionStats.from_values(inference_times)

        peak_memories = [r.peak_memory_mb for r in success_records if r.peak_memory_mb is not None]
        peak_memory_stats = DistributionStats.from_values(peak_memories)

        # 4. VLM 专有指标统计
        ttfts = [r.ttft_ms for r in success_records if r.ttft_ms is not None]
        ttft_stats = DistributionStats.from_values(ttfts)

        all_itls = []
        for r in success_records:
            all_itls.extend(r.itl_list_ms)
        itl_stats = DistributionStats.from_values(all_itls)

        output_tokens_list = [float(r.output_tokens) for r in success_records if r.output_tokens > 0]
        osl_stats = DistributionStats.from_values(output_tokens_list)
        total_output_tokens = sum(output_tokens_list)
        output_tps = total_output_tokens / duration if duration > 0 else 0.0
        total_tps = (total_input_tokens + total_output_tokens) / duration if duration > 0 else 0.0

        # 单用户感知打字速度 (tok/s/user)
        user_speeds = []
        for r in success_records:
            if r.itl_list_ms:
                avg_itl = sum(r.itl_list_ms) / len(r.itl_list_ms)
                if avg_itl > 0:
                    user_speeds.append(1000.0 / avg_itl)
        user_speed_stats = DistributionStats.from_values(user_speeds)

        # 5. Token 计费审计汇总统计 (T2V)
        rep_tokens = [r.reported_tokens for r in success_records if r.reported_tokens is not None]
        exp_tokens = [r.expected_tokens for r in success_records if r.expected_tokens is not None]
        ratios = [r.billing_ratio for r in success_records if r.billing_ratio is not None]

        tot_rep = sum(rep_tokens) if rep_tokens else None
        tot_exp = sum(exp_tokens) if exp_tokens else None
        avg_ratio = float(np.mean(ratios)) if ratios else None

        verdicts = [r.billing_verdict for r in success_records if r.billing_verdict != "unknown"]
        if "inflated" in verdicts:
            overall_billing_verdict = "inflated"
        elif "suspect" in verdicts:
            overall_billing_verdict = "suspect"
        elif "ok" in verdicts:
            overall_billing_verdict = "ok"
        else:
            overall_billing_verdict = "unknown"

        summary = BenchmarkSummary(
            model_name=self.model_name,
            endpoint_type=self.endpoint_type,
            concurrency=self.concurrency,
            prefill_concurrency=self.prefill_concurrency,
            total_duration_sec=duration,
            total_requests=total_req,
            success_requests=succ_req,
            failed_requests=fail_req,
            error_rate_pct=err_rate,
            request_throughput_rps=rps,
            request_latency=req_latency_stats,
            input_sequence_length=isl_stats,
            input_token_throughput_tps=input_tps,
            video_inference_time=inference_stats,
            video_peak_memory=peak_memory_stats,
            total_reported_tokens=tot_rep,
            total_expected_tokens=tot_exp,
            avg_billing_ratio=avg_ratio,
            billing_verdict=overall_billing_verdict,
            ttft=ttft_stats,
            itl=itl_stats,
            output_tokens_per_user=user_speed_stats,
            output_sequence_length=osl_stats,
            output_token_throughput_tps=output_tps,
            total_token_throughput_tps=total_tps,
        )

        # 5. SLA 评估
        if sla_rules:
            summary.sla_results = self._evaluate_sla(summary, sla_rules)

        return summary

    def _evaluate_sla(self, summary: BenchmarkSummary, sla_rules: dict[str, Any]) -> list[SLACheckResult]:
        """按配置逐项判定 SLA"""
        results: list[SLACheckResult] = []

        # 映射字段名
        metric_map = {
            "request_latency": summary.request_latency,
            "latency": summary.request_latency,
            "time_to_first_token": summary.ttft,
            "ttft": summary.ttft,
            "inter_token_latency": summary.itl,
            "itl": summary.itl,
            "video_inference_time": summary.video_inference_time,
            "inference_time": summary.video_inference_time,
            "video_peak_memory": summary.video_peak_memory,
            "peak_memory": summary.video_peak_memory,
        }

        for metric_key, rules in sla_rules.items():
            if not isinstance(rules, dict):
                continue
            dist_stat = metric_map.get(metric_key.lower())
            if not dist_stat:
                continue

            for stat_dim, conditions in rules.items():
                if not hasattr(dist_stat, stat_dim):
                    continue
                actual_val = getattr(dist_stat, stat_dim)

                if isinstance(conditions, dict):
                    for op, threshold in conditions.items():
                        thresh_val = float(threshold)
                        passed = True
                        if op == "le":
                            passed = actual_val <= thresh_val
                        elif op == "lt":
                            passed = actual_val < thresh_val
                        elif op == "ge":
                            passed = actual_val >= thresh_val
                        elif op == "gt":
                            passed = actual_val > thresh_val
                        elif op == "eq":
                            passed = math.isclose(actual_val, thresh_val, rel_tol=1e-3)

                        desc = f"{metric_key}.{stat_dim} ({actual_val:.2f}) {op} {thresh_val:.2f}"
                        results.append(SLACheckResult(
                            metric_name=metric_key,
                            stat_dim=stat_dim,
                            operator=op,
                            threshold=thresh_val,
                            actual_value=actual_val,
                            passed=passed,
                            description=desc
                        ))
        return results
