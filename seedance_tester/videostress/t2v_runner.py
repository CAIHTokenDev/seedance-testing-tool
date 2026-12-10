"""文生视频 (Text-to-Video / T2V) 异步任务执行器 (T2V Runner)

核心能力：
1. 多协议动态适配：依托 Protocol Adapter，无缝对接 OpenAI /v1/videos、火山方舟 (Ark)、Lytokens 网关、OpenAI 视频规范、MiniMax V2 等；
2. 异步生命周期管理：任务提交 (Submit) -> 轮询探测 (Poll) -> 结果汇总 (Aggregate)；
3. 指标精确采集：端到端延迟、任务提交延迟、轮询探测次数、服务端推理耗时、服务端显存峰值；
4. Token 计费审计：可选依据 Seedance 官方标准帧算力模型，自动核验实际 Token 与理论期望，探测网关计费虚增；
5. 媒体跨域下载：支持完成后拉取视频流，并基于安全策略在跨域（OSS/TOS/S3 CDN）时剥离鉴权头。
"""

from __future__ import annotations

import asyncio
import time
from typing import Any
import httpx
from ..protocol_transport import RETRYABLE_POLL_STATUSES, fetch_media_async
from ..protocol_plugins import require_latin1

from .billing import audit_billing
from .config import BenchmarkConfig
from .dataset import estimate_tokens
from .metrics import SingleRequestRecord
from .protocols import get_t2v_protocol, BaseT2VProtocol


class T2VRunner:
    """文生视频单个请求异步执行器"""

    def __init__(self, config: BenchmarkConfig, client: httpx.AsyncClient):
        self.config = config
        self.client = client
        # 压测协议在各自适配器里手工拼 Authorization；这里统一先校验编码，
        # 中文/全角 Key 直接给可读错误，而不是 httpx/requests 的 latin-1 异常。
        require_latin1("API Key", config.endpoint.api_key)
        for name, value in (config.endpoint.headers or {}).items():
            require_latin1(f"请求头 {name}", value)
        # 根据配置获取协议适配器实例
        self.protocol_name = config.endpoint.protocol or "standard_t2v"
        self.protocol: BaseT2VProtocol = get_t2v_protocol(self.protocol_name,
            config.endpoint.channel_profile, config.endpoint.protocol_profile,
            config.endpoint.ark_access_key, config.endpoint.ark_secret_key)
        self.poll_interval = getattr(config.endpoint, "poll_interval", 0.8) or 0.8

    async def execute_request(self, request_id: str, prompt: str, phase: str = "profiling") -> SingleRequestRecord:
        """执行单次完整的文生视频任务流程（提交 -> 轮询 -> 结果汇总）"""
        start_time = time.perf_counter()
        timeout = self.config.endpoint.timeout
        input_tokens = estimate_tokens(prompt)

        # 1. 构建协议提交规范并发送请求
        submit_spec = self.protocol.build_submit_request(
            base_url=self.config.endpoint.url,
            model=self.config.model.name,
            prompt=prompt,
            extra=self.config.endpoint.extra,
            api_key=self.config.endpoint.api_key,
            headers=self.config.endpoint.headers,
            submit_path=self.config.endpoint.submit_path,
        )

        submit_start = time.perf_counter()
        try:
            resp = await self.client.request(
                submit_spec.method,
                submit_spec.url,
                **({"content": submit_spec.content} if submit_spec.content is not None else {"json": submit_spec.json_data}),
                headers=submit_spec.headers,
                timeout=min(60.0, timeout),
                follow_redirects=False,
            )
            submit_latency_ms = (time.perf_counter() - submit_start) * 1000.0

            resp_json = resp.json() if resp.content else {}
            job_id, err_msg = self.protocol.parse_submit_response(resp_json, resp.status_code)

            if not job_id:
                end_time = time.perf_counter()
                error_detail = err_msg or f"Submit failed HTTP {resp.status_code}: {resp.text[:200]}"
                return SingleRequestRecord(
                    request_id=request_id,
                    phase=phase,
                    status="FAILED",
                    start_time=start_time,
                    end_time=end_time,
                    latency_ms=(end_time - start_time) * 1000.0,
                    status_code=resp.status_code if resp.status_code >= 400 else 500,
                    error_message=error_detail,
                    input_tokens=input_tokens,
                    submit_latency_ms=submit_latency_ms,
                )

        except Exception as e:
            end_time = time.perf_counter()
            return SingleRequestRecord(
                request_id=request_id,
                phase=phase,
                status="FAILED",
                start_time=start_time,
                end_time=end_time,
                latency_ms=(end_time - start_time) * 1000.0,
                status_code=500,
                error_message=f"Submit outcome unknown (not retried): {type(e).__name__}",
                input_tokens=input_tokens,
            )

        # 2. 构建轮询请求规范并持续轮询任务状态
        def poll_request():
            return self.protocol.build_poll_request(
                base_url=self.config.endpoint.url,
                job_id=job_id,
                api_key=self.config.endpoint.api_key,
                headers=self.config.endpoint.headers,
                query_path=self.config.endpoint.query_path,
            )
        poll_count = 0

        while (time.perf_counter() - start_time) < timeout:
            await asyncio.sleep(self.poll_interval)
            poll_count += 1

            try:
                # 签名凭据有时效，每次查询重新签名；任务本身不会重新提交。
                poll_spec = poll_request()
                poll_resp = await self.client.request(poll_spec.method, poll_spec.url, headers=poll_spec.headers,
                    **({"content": poll_spec.content} if poll_spec.content is not None else {}),
                    timeout=30.0, follow_redirects=False)
                if poll_resp.status_code in RETRYABLE_POLL_STATUSES:
                    # 服务端瞬态异常，继续等待下一次重试
                    continue

                poll_json = poll_resp.json() if poll_resp.content else {}
                poll_result = self.protocol.parse_poll_response(poll_json, poll_resp.status_code)

                if poll_result.state == "SUCCESS":
                    end_time = time.perf_counter()
                    total_latency_ms = (end_time - start_time) * 1000.0

                    # 提取服务端指标
                    inf_ms = float(poll_result.inference_time_s) * 1000.0 if poll_result.inference_time_s is not None else None
                    peak_mem_val = float(poll_result.peak_memory_mb) if poll_result.peak_memory_mb is not None else None

                    # 可选：下载视频流（带跨域安全请求头剔除机制）
                    downloaded_bytes = 0
                    if self.config.endpoint.download_video_content and poll_result.video_url:
                        try:
                            dl_headers = self.protocol.build_download_headers(
                                base_url=self.config.endpoint.url,
                                video_url=poll_result.video_url,
                                api_key=self.config.endpoint.api_key,
                                headers=self.config.endpoint.headers,
                            )
                            media = await fetch_media_async(self.client, self.config.endpoint.url,
                                                            poll_result.video_url, dl_headers)
                            downloaded_bytes = len(media)
                        except Exception:
                            pass

                    # 可选：执行 Seedance Token 计费审计核算
                    rep_tok = None
                    exp_tok = None
                    b_ratio = None
                    b_verdict = "unknown"
                    if self.config.endpoint.verify_billing:
                        res_p = self.config.endpoint.extra.get("resolution") or self.config.endpoint.extra.get("size")
                        dur_p = float(self.config.endpoint.extra.get("duration") or self.config.endpoint.extra.get("duration_s") or self.config.endpoint.extra.get("seconds") or 5.0)
                        fps_p = float(self.config.endpoint.extra.get("fps") or getattr(self.config.endpoint, "expected_fps", 24.0) or 24.0)
                        ratio_p = str(self.config.endpoint.extra.get("ratio") or self.config.endpoint.extra.get("aspect_ratio") or "16:9")

                        audit_res = audit_billing(
                            reported_usage=poll_result.usage,
                            resolution_str=res_p,
                            fps=fps_p,
                            duration_s=dur_p,
                            ratio=ratio_p,
                        )
                        rep_tok = audit_res.reported_tokens
                        exp_tok = audit_res.expected_tokens
                        b_ratio = audit_res.billing_ratio
                        b_verdict = audit_res.verdict

                    return SingleRequestRecord(
                        request_id=request_id,
                        phase=phase,
                        status="SUCCESS",
                        start_time=start_time,
                        end_time=end_time,
                        latency_ms=total_latency_ms,
                        status_code=200,
                        job_id=str(job_id),
                        submit_latency_ms=submit_latency_ms,
                        poll_count=poll_count,
                        inference_time_ms=inf_ms,
                        peak_memory_mb=peak_mem_val,
                        video_size_bytes=downloaded_bytes,
                        input_tokens=input_tokens,
                        reported_tokens=rep_tok,
                        expected_tokens=exp_tok,
                        billing_ratio=b_ratio,
                        billing_verdict=b_verdict,
                        video_url=poll_result.video_url,
                    )

                elif poll_result.state == "FAILED":
                    end_time = time.perf_counter()
                    err = poll_result.error_message or "Unknown generation failure"
                    return SingleRequestRecord(
                        request_id=request_id,
                        phase=phase,
                        status="FAILED",
                        start_time=start_time,
                        end_time=end_time,
                        latency_ms=(end_time - start_time) * 1000.0,
                        status_code=500,
                        job_id=str(job_id),
                        submit_latency_ms=submit_latency_ms,
                        poll_count=poll_count,
                        error_message=f"Job failed status: {err}",
                        input_tokens=input_tokens,
                    )

            except Exception:
                # 轮询探测单次异常忽略，继续等待下一次循环
                pass

        # 3. 超时退出
        end_time = time.perf_counter()
        return SingleRequestRecord(
            request_id=request_id,
            phase=phase,
            status="TIMEOUT",
            start_time=start_time,
            end_time=end_time,
            latency_ms=(end_time - start_time) * 1000.0,
            status_code=504,
            job_id=str(job_id),
            submit_latency_ms=submit_latency_ms,
            poll_count=poll_count,
            error_message=f"Video generation timed out after {timeout}s",
            input_tokens=input_tokens,
        )
