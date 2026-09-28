"""多模态视频理解 (Video-to-Text / VLM) 流式执行器 (VLM Runner)

适配标准：
OpenAI / vLLM / SGLang 多模态对话流式接口规范 (/v1/chat/completions)

核心技术创新：
1. 双层信号量 Prefill 限流控制 (prefill_concurrency)：
   - 外层：总并发控制 (concurrency)
   - 内层：视觉编码与预填充阶段限流 (prefill_concurrency)
   - 首字返回 (TTFT 产生) 瞬间立即释放 prefill_semaphore，最大化避免显存爆满 OOM 并提升吞吐。
2. 纳秒级 SSE 流式逐字解析：
   - 精确捕获 Time to First Token (TTFT)
   - 精确计算每个后续 Chunk 的 Inter-Token Latency (ITL / TPOT)
"""

from __future__ import annotations

import asyncio
import json
import time
from typing import Any
import httpx

from .config import BenchmarkConfig
from .dataset import estimate_tokens
from .metrics import SingleRequestRecord


class VLMRunner:
    """多模态视频理解异步执行器"""

    def __init__(
        self,
        config: BenchmarkConfig,
        client: httpx.AsyncClient,
        prefill_semaphore: asyncio.Semaphore | None = None
    ):
        self.config = config
        self.client = client
        self.prefill_semaphore = prefill_semaphore
        self.chat_url = self._resolve_chat_url()

    def _resolve_chat_url(self) -> str:
        base = self.config.endpoint.url.rstrip("/")
        if not base.endswith("/v1/chat/completions") and not base.endswith("/chat/completions"):
            if "/v1" in base:
                return f"{base}/chat/completions"
            return f"{base}/v1/chat/completions"
        return base

    def _build_headers(self) -> dict[str, str]:
        headers = {
            "Content-Type": "application/json",
            "Accept": "text/event-stream" if self.config.endpoint.streaming else "application/json",
        }
        if self.config.endpoint.api_key:
            headers["Authorization"] = f"Bearer {self.config.endpoint.api_key}"
        headers.update(self.config.endpoint.headers)
        return headers

    async def execute_request(
        self,
        request_id: str,
        prompt: str,
        video_data_uri: str,
        phase: str = "profiling"
    ) -> SingleRequestRecord:
        """执行单笔多模态视频提问请求，严格度量 TTFT 与 ITL"""
        start_time = time.perf_counter()
        headers = self._build_headers()
        timeout = self.config.endpoint.timeout

        # 估算输入 Token (文本 + 视频 Token)
        # 视频 Token 经验估算：1 秒 4 帧，每帧约 150~200 个视觉 Token
        video_tokens = 0
        if self.config.dataset.video:
            total_frames = int(self.config.dataset.video.duration * self.config.dataset.video.fps)
            video_tokens = total_frames * 180
        elif video_data_uri:
            video_tokens = 1500  # 默认估值
        text_tokens = estimate_tokens(prompt)
        input_tokens = text_tokens + video_tokens

        # 构建 OpenAI 兼容的多模态 content 格式
        content_parts: list[dict[str, Any]] = []
        if video_data_uri:
            content_parts.append({
                "type": "video_url",
                "video_url": {
                    "url": video_data_uri
                }
            })
        content_parts.append({
            "type": "text",
            "text": prompt
        })

        payload = {
            "model": self.config.model.name,
            "messages": [
                {
                    "role": "user",
                    "content": content_parts
                }
            ],
            "stream": self.config.endpoint.streaming,
            "max_tokens": self.config.dataset.osl or 128,
        }
        if self.config.endpoint.extra:
            payload.update(self.config.endpoint.extra)

        # -------------------------------------------------------------
        # Prefill 阶段调度：若配置了 prefill_concurrency，先获取 prefill 信号量
        # -------------------------------------------------------------
        prefill_acquired = False
        if self.prefill_semaphore is not None:
            await self.prefill_semaphore.acquire()
            prefill_acquired = True

        ttft_ms: float | None = None
        chunk_timestamps_ms: list[float] = []
        itl_list_ms: list[float] = []
        generated_chunks: list[str] = []
        last_chunk_time: float | None = None

        try:
            # 发起流式 SSE 请求
            async with self.client.stream(
                "POST",
                self.chat_url,
                json=payload,
                headers=headers,
                timeout=timeout
            ) as response:
                if response.status_code != 200:
                    err_body = await response.aread()
                    # 发生错误时释放 prefill 信号量
                    if prefill_acquired and self.prefill_semaphore is not None:
                        self.prefill_semaphore.release()
                        prefill_acquired = False

                    end_time = time.perf_counter()
                    return SingleRequestRecord(
                        request_id=request_id,
                        phase=phase,
                        status="FAILED",
                        start_time=start_time,
                        end_time=end_time,
                        latency_ms=(end_time - start_time) * 1000.0,
                        status_code=response.status_code,
                        error_message=f"HTTP {response.status_code}: {err_body.decode('utf-8', errors='ignore')[:200]}",
                        input_tokens=input_tokens,
                    )

                # 逐行读取 SSE 数据流
                async for line in response.aiter_lines():
                    now = time.perf_counter()
                    line = line.strip()
                    if not line or not line.startswith("data:"):
                        continue

                    data_str = line[5:].strip()
                    if data_str == "[DONE]":
                        break

                    # 尝试解析 JSON 数据块
                    try:
                        chunk_obj = json.loads(data_str)
                    except Exception:
                        continue

                    # 提取生成的 token 文本
                    choices = chunk_obj.get("choices", [])
                    delta_text = ""
                    if choices:
                        delta = choices[0].get("delta", {})
                        delta_text = delta.get("content") or ""

                    # 仅当真正产出文本内容或首个有效 chunk 时记录
                    if delta_text or (ttft_ms is None):
                        rel_ms = (now - start_time) * 1000.0
                        chunk_timestamps_ms.append(rel_ms)

                        # ★ 首 Token 到达 (TTFT)
                        if ttft_ms is None:
                            ttft_ms = rel_ms
                            # ★ 杀手级特性：首 Token 到达表明 Prefill 视觉编码已完成，立即释放 prefill 信号量！
                            if prefill_acquired and self.prefill_semaphore is not None:
                                self.prefill_semaphore.release()
                                prefill_acquired = False
                        else:
                            # 后续 Token 计算 ITL (Inter-Token Latency)
                            if last_chunk_time is not None:
                                itl_ms = (now - last_chunk_time) * 1000.0
                                itl_list_ms.append(itl_ms)

                        last_chunk_time = now
                        if delta_text:
                            generated_chunks.append(delta_text)

            end_time = time.perf_counter()
            total_latency_ms = (end_time - start_time) * 1000.0

            # 统计输出 Token 数量
            full_text = "".join(generated_chunks)
            output_tokens = len(generated_chunks) if generated_chunks else estimate_tokens(full_text)
            output_tokens = max(output_tokens, len(chunk_timestamps_ms))

            return SingleRequestRecord(
                request_id=request_id,
                phase=phase,
                status="SUCCESS",
                start_time=start_time,
                end_time=end_time,
                latency_ms=total_latency_ms,
                status_code=200,
                ttft_ms=ttft_ms,
                chunk_timestamps_ms=chunk_timestamps_ms,
                itl_list_ms=itl_list_ms,
                input_tokens=input_tokens,
                output_tokens=output_tokens,
            )

        except asyncio.TimeoutError:
            end_time = time.perf_counter()
            return SingleRequestRecord(
                request_id=request_id,
                phase=phase,
                status="TIMEOUT",
                start_time=start_time,
                end_time=end_time,
                latency_ms=(end_time - start_time) * 1000.0,
                status_code=504,
                error_message=f"Request stream timed out after {timeout}s",
                input_tokens=input_tokens,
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
                error_message=f"Stream exception: {str(e)}",
                input_tokens=input_tokens,
            )
        finally:
            # 确保即使异常退出也不会发生信号量泄漏
            if prefill_acquired and self.prefill_semaphore is not None:
                self.prefill_semaphore.release()
