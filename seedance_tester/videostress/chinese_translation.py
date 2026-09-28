"""中文本地化字典与翻译工具 (Chinese Localization Mappings & Helpers)

支持控制台终端表格、CSV、TXT 文本报告与 HTML 可视化报告的全量中文展示。
"""

from __future__ import annotations

import os
import sys

METRIC_NAME_TRANSLATIONS: dict[str, str] = {
    # 视频生成指标 (Video Generation)
    "Video Inference Time": "视频生成推理耗时 (Video Inference Time)",
    "Video Peak Memory": "视频生成显存峰值 (Video Peak Memory)",
    "Video Inference Overhead Time": "视频推理调度开销 (Video Inference Overhead)",
    "Video Poll Latency": "视频轮询等待延迟 (Video Poll Latency)",
    "Video Download Time": "视频下载耗时 (Video Download Time)",
    "Video File Size": "视频文件大小 (Video File Size)",
    "Video Processing Time": "视频处理总耗时 (Video Processing Time)",
    "Video Inference Rate": "视频生成速率 (Video Inference Rate)",
    "Video Content Rate": "视频内容速率 (Video Content Rate)",
    "Generated Video Frames": "生成视频帧数 (Generated Video Frames)",
    "Video FPS": "生成视频帧率 (Video FPS)",
    "Generated Video Seconds": "生成视频时长 (Generated Video Seconds)",
    "Reported Video Tokens": "上报Token用量 (Reported Tokens)",
    "Expected Video Tokens": "理论期望Token (Expected Tokens)",
    "Billing Inflation Ratio": "Token虚增比率 (Inflation Ratio)",
    "Billing Audit Verdict": "计费核验结论 (Billing Audit)",
    # 延迟相关指标 (Latencies)
    "Request Latency": "端到端请求延迟 (Request Latency)",
    "Effective Latency": "有效请求延迟 (Effective Latency)",
    "Effective Latency (CO-aware)": "有效请求延迟 (Effective Latency)",
    "Time to First Token": "首字延迟 (Time to First Token / TTFT)",
    "Time to First Token (TTFT)": "首字延迟 (Time to First Token / TTFT)",
    "Inter Token Latency": "字间延迟 (Inter-Token Latency / ITL)",
    "Inter Token Latency (ITL)": "字间延迟 (Inter-Token Latency / ITL)",
    "Time to First Output Token": "首个输出Token延迟 (TTFOT)",
    "Time to Second Token": "次字延迟 (Time to Second Token / TTST)",
    "Credit to Start Latency": "调度排队延迟 (Credit to Start Latency)",
    "Stream Latency": "流式传输延迟 (Stream Latency)",
    "Inter Chunk Latency": "块间传输延迟 (Inter-Chunk Latency)",
    "Decode Duration": "解码阶段耗时 (Decode Duration)",
    # 吞吐量与速率 (Throughputs)
    "Request Throughput": "请求吞吐量 (Request Throughput)",
    "Output Token Throughput": "输出Token吞吐率 (Output Token Throughput)",
    "Input Token Throughput": "输入Token吞吐率 (Input Token Throughput)",
    "Total Token Throughput": "全量Token吞吐率 (Total Token Throughput)",
    "Output Token Throughput Per User": "单用户感知吐字速度 (Output Token/User)",
    "Active Total Throughput": "活跃期总吞吐量 (Active Total Throughput)",
    "Effective Total Throughput": "有效总吞吐量 (Effective Total Throughput)",
    "Goodput": "达标有效吞吐量 (Goodput)",
    # 请求计数与比率 (Counts & Rates)
    "Completed Request Count": "已完成请求数 (Completed Requests)",
    "Completed Requests (Success + Error)": "已完成请求数 (Completed Requests)",
    "Request Count": "总发起请求数 (Request Count)",
    "Good Request Count": "达标业务请求数 (Good Requests)",
    "Error Request Count": "异常错误请求数 (Error Requests)",
    "Request Error Rate": "请求错误率 (Request Error Rate)",
    "Good Request Fraction": "达标请求占比 (Good Request Fraction)",
    # 序列长度与数据量 (Sequence Lengths)
    "Input Sequence Length": "输入Token长度 (Input Sequence Length / ISL)",
    "Output Sequence Length": "输出Token长度 (Output Sequence Length / OSL)",
    "Total ISL": "总输入Token量 (Total ISL)",
    "Total Input Sequence Length": "总输入Token量 (Total ISL)",
    "Output Token Count": "输出Token总数 (Output Token Count)",
    "Reasoning Token Count": "思考推理Token数 (Reasoning Token Count)",
    # 基准时长 (Durations)
    "Benchmark Duration": "基准测试总耗时 (Benchmark Duration)",
}

UNIT_TRANSLATIONS: dict[str, str] = {
    "ms": "毫秒 (ms)",
    "ns": "纳秒 (ns)",
    "seconds": "秒 (s)",
    "sec": "秒 (s)",
    "requests/sec": "请求/秒 (req/s)",
    "req/s": "请求/秒 (req/s)",
    "tokens/sec": "Token/秒 (tok/s)",
    "tok/s": "Token/秒 (tok/s)",
    "tokens/sec/user": "Token/秒/用户",
    "tok/s/user": "Token/秒/用户",
    "tokens": "Token",
    "requests": "请求数",
    "count": "次",
    "percent": "%",
    "%": "%",
    "MB": "MB",
    "GB": "GB",
}

STAT_KEY_TRANSLATIONS: dict[str, str] = {
    "avg": "均值 (avg)",
    "min": "最小 (min)",
    "max": "最大 (max)",
    "p1": "1分位 (p1)",
    "p5": "5分位 (p5)",
    "p10": "10分位 (p10)",
    "p25": "25分位 (p25)",
    "p50": "50分位 (p50)",
    "p75": "75分位 (p75)",
    "p90": "90分位 (p90)",
    "p95": "95分位 (p95)",
    "p99": "99分位 (p99)",
    "std": "标准差 (std)",
    "sum": "总和 (sum)",
    "count": "样本数 (count)",
}

TAG_TRANSLATIONS: dict[str, str] = {
    "output_token_throughput": "输出Token吞吐率 (Output Token Throughput)",
    "time_to_first_token": "首字延迟 (Time to First Token / TTFT)",
    "inter_token_latency": "字间延迟 (Inter-Token Latency / ITL)",
    "request_latency": "端到端请求延迟 (Request Latency)",
    "video_inference_time": "视频生成推理耗时 (Video Inference Time)",
    "video_peak_memory": "视频生成显存峰值 (Video Peak Memory)",
    "request_throughput": "请求吞吐量 (Request Throughput)",
    "completed_request_count": "已完成请求数 (Completed Requests)",
}

REQUEST_CSV_HEADER_TRANSLATIONS: dict[str, str] = {
    "request_id": "请求标识 (request_id)",
    "phase": "压测阶段 (phase)",
    "status": "状态 (status)",
    "start_time": "起始时间戳 (start_time)",
    "end_time": "结束时间戳 (end_time)",
    "latency_ms": "端到端耗时_ms (latency_ms)",
    "status_code": "HTTP状态码 (status_code)",
    "input_tokens": "输入Token数 (input_tokens)",
    "output_tokens": "输出Token数 (output_tokens)",
    "job_id": "异步任务ID (job_id)",
    "inference_time_ms": "服务端推理耗时_ms (inference_time_ms)",
    "peak_memory_mb": "服务端显存峰值_MB (peak_memory_mb)",
    "ttft_ms": "首字延迟_ms (ttft_ms)",
    "itl_avg_ms": "字间延迟均值_ms (itl_avg_ms)",
    "reported_tokens": "上报Token数 (reported_tokens)",
    "expected_tokens": "理论期望Token数 (expected_tokens)",
    "billing_ratio": "Token虚增比率 (billing_ratio)",
    "billing_verdict": "计费核验结论 (billing_verdict)",
    "video_url": "视频下载链接 (video_url)",
    "error_message": "异常信息 (error_message)",
}


def translate_metric_name(header: str) -> str:
    """翻译指标名称为中文"""
    if not header:
        return header
    if header in METRIC_NAME_TRANSLATIONS:
        return METRIC_NAME_TRANSLATIONS[header]
    if header in TAG_TRANSLATIONS:
        return TAG_TRANSLATIONS[header]
    for eng, zh in METRIC_NAME_TRANSLATIONS.items():
        if eng.lower() == header.lower():
            return zh
    for tag, zh in TAG_TRANSLATIONS.items():
        if tag.lower() == header.lower():
            return zh
    return header


def translate_unit(unit: str | None) -> str:
    """翻译单位"""
    if not unit:
        return ""
    clean_unit = unit.strip("() ")
    return UNIT_TRANSLATIONS.get(clean_unit, clean_unit)


def translate_stat_key(key: str) -> str:
    """翻译统计维度（avg -> 均值 (avg) 等）"""
    clean_key = key.lower().strip()
    return STAT_KEY_TRANSLATIONS.get(clean_key, key)


def translate_request_header(col_name: str) -> str:
    """翻译明细 CSV 表头"""
    return REQUEST_CSV_HEADER_TRANSLATIONS.get(col_name, col_name)
