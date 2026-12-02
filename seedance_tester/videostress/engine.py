"""并发调度与生命周期编排执行引擎 (Concurrency & Pipeline Benchmark Engine)

核心能力：
1. 阶段流水线编排：自动调度 warmup (预热) 与 profiling (正式压测)
2. 并发在途维持：精准维持在途请求数 (保持恒定并发度)
3. 平滑爬坡 (Concurrency Ramp)：在指定时间内平滑线性提升并发数
4. 双停止条件：支持按完成请求数 (requests) 或运行时长 (duration + grace_period)
5. 优雅收尾：支持 Ctrl+C 中断捕获与在途请求平稳收敛
"""

from __future__ import annotations

import asyncio
import time
from typing import Callable
import httpx

from .config import BenchmarkConfig, PhaseConfig
from .dataset import VideoBenchmarkDataset
from .metrics import MetricsCollector, SingleRequestRecord, BenchmarkSummary
from .t2v_runner import T2VRunner
from .vlm_runner import VLMRunner


class BenchmarkEngine:
    """压测统一执行引擎"""

    def __init__(self, config: BenchmarkConfig, progress_callback: Callable[[str], None] | None = None):
        self.config = config
        self.dataset = VideoBenchmarkDataset(config.dataset)
        self.progress_callback = progress_callback
        self.collector = MetricsCollector(
            model_name=config.model.name,
            endpoint_type=config.endpoint.type,
            concurrency=config.get_profiling_phase().concurrency,
            prefill_concurrency=config.get_profiling_phase().prefill_concurrency,
        )

    def _log(self, msg: str) -> None:
        if self.progress_callback:
            self.progress_callback(msg)
        else:
            print(f"[{time.strftime('%H:%M:%S')}] {msg}")

    async def run(self) -> BenchmarkSummary:
        """执行完整压测流程（预热阶段 -> 正式压测阶段）"""
        limits = httpx.Limits(max_keepalive_connections=50, max_connections=200)
        transport = httpx.AsyncHTTPTransport(retries=0)

        async with httpx.AsyncClient(limits=limits, transport=transport, timeout=self.config.endpoint.timeout) as client:
            # 1. 预热阶段 (Warmup)
            warmup_phase = self.config.get_warmup_phase()
            if warmup_phase:
                self._log(f"🔥 启动预热阶段 [Warmup]: 并发数={warmup_phase.concurrency}, 请求数={warmup_phase.requests or 2}")
                await self._execute_phase(warmup_phase, client, is_warmup=True)
                self._log("✅ 预热完成，消除 GPU 首次加载与编译毛刺（预热数据已从最终报表中隔离）")

            # 2. 正式压测阶段 (Profiling)
            prof_phase = self.config.get_profiling_phase()
            mode_desc = f"目标请求数={prof_phase.requests}" if prof_phase.requests else f"目标压测时长={prof_phase.duration}s"
            prefill_desc = f", Prefill限流={prof_phase.prefill_concurrency}" if prof_phase.prefill_concurrency else ""
            self._log(f"🚀 启动正式压测 [Profiling]: 并发数={prof_phase.concurrency}{prefill_desc}, {mode_desc}")

            self.collector.start()
            await self._execute_phase(prof_phase, client, is_warmup=False)
            self.collector.stop()
            self._log("🏁 正式压测阶段执行完毕，正在聚合计算性能统计数据...")

        # 3. 统计汇总与 SLA 判定
        summary = self.collector.compute_summary(
            sla_rules=prof_phase.sla,
            include_warmup=False
        )
        return summary

    async def _execute_phase(self, phase: PhaseConfig, client: httpx.AsyncClient, is_warmup: bool) -> None:
        """执行单个压测阶段"""
        phase_name = "warmup" if is_warmup else "profiling"
        target_concurrency = max(1, phase.concurrency)
        total_requests_limit = phase.requests
        duration_limit = phase.duration
        grace_period = phase.grace_period

        # Prefill 信号量
        prefill_sem = None
        if phase.prefill_concurrency and phase.prefill_concurrency > 0:
            prefill_sem = asyncio.Semaphore(phase.prefill_concurrency)

        # 实例化对应协议的 Runner
        t2v_runner = T2VRunner(self.config, client) if self.config.is_video_generation else None
        vlm_runner = VLMRunner(self.config, client, prefill_semaphore=prefill_sem) if self.config.is_video_understanding else None

        # 预热或合成首份测试载荷
        video_uri = ""
        if self.config.is_video_understanding:
            video_uri = self.dataset.get_video_uri()

        # 状态控制变量
        completed_count = 0
        started_count = 0
        stop_event = asyncio.Event()
        start_time = time.perf_counter()

        # 并发控制信号量
        concurrency_sem = asyncio.Semaphore(target_concurrency)

        # 平滑爬坡控制 (Concurrency Ramp)
        ramp_task = None
        if phase.concurrency_ramp and phase.concurrency_ramp.duration > 0 and target_concurrency > 1:
            ramp_duration = phase.concurrency_ramp.duration
            # 初始为 1 并发
            concurrency_sem = asyncio.Semaphore(1)

            async def ramp_worker():
                t0 = time.perf_counter()
                current_c = 1
                while not stop_event.is_set():
                    elapsed = time.perf_counter() - t0
                    if elapsed >= ramp_duration:
                        # 达到目标并发
                        add_needed = target_concurrency - current_c
                        for _ in range(add_needed):
                            concurrency_sem.release()
                        break
                    desired = 1 + int((target_concurrency - 1) * (elapsed / ramp_duration))
                    if desired > current_c:
                        diff = desired - current_c
                        for _ in range(diff):
                            concurrency_sem.release()
                        current_c = desired
                    await asyncio.sleep(0.5)

            ramp_task = asyncio.create_task(ramp_worker())

        # 时间限制监控协程
        timer_task = None
        if duration_limit and duration_limit > 0:
            async def timer_worker():
                await asyncio.sleep(duration_limit)
                self._log(f"⏰ 达到阶段设定时长 ({duration_limit}s)，触发平稳收工...")
                stop_event.set()

            timer_task = asyncio.create_task(timer_worker())

        # 任务执行器内部协程
        active_tasks: set[asyncio.Task] = set()

        async def worker_step(req_id: str, prompt_idx: int):
            nonlocal completed_count
            prompt = self.dataset.get_prompt(prompt_idx)

            record: SingleRequestRecord
            if self.config.is_video_understanding and vlm_runner:
                record = await vlm_runner.execute_request(req_id, prompt, video_uri, phase=phase_name)
            elif t2v_runner:
                record = await t2v_runner.execute_request(req_id, prompt, phase=phase_name)
            else:
                raise RuntimeError("未找到匹配的任务执行器 (Runner)")

            self.collector.add_record(record)
            completed_count += 1

            # 打印简短进展
            status_symbol = "✓" if record.is_success else "✗"
            if not is_warmup and completed_count % max(1, target_concurrency) == 0:
                elapsed = time.perf_counter() - start_time
                self._log(f"  [{completed_count:3d}/{total_requests_limit or '∞'}] 耗时={elapsed:.1f}s, 最近延迟={record.latency_ms:.0f}ms {status_symbol}")

        # 主调度循环
        while not stop_event.is_set():
            if total_requests_limit is not None and started_count >= total_requests_limit:
                break

            await concurrency_sem.acquire()

            # 再次检查停止条件
            if stop_event.is_set() or (total_requests_limit is not None and started_count >= total_requests_limit):
                concurrency_sem.release()
                break

            started_count += 1
            cur_req_id = f"{phase_name}-{started_count:04d}"

            async def wrapped_task(rid=cur_req_id, pidx=started_count - 1):
                try:
                    await worker_step(rid, pidx)
                finally:
                    concurrency_sem.release()

            task = asyncio.create_task(wrapped_task())
            active_tasks.add(task)
            task.add_done_callback(active_tasks.discard)

        # 等待所有在途任务收尾
        if active_tasks:
            wait_timeout = grace_period if (duration_limit and stop_event.is_set()) else 1200.0
            done, pending = await asyncio.wait(active_tasks, timeout=wait_timeout)
            if pending:
                self._log(f"⚠️ 超过缓冲等待时间 ({wait_timeout}s)，取消余下 {len(pending)} 个未完成在途请求")
                for p in pending:
                    p.cancel()

        # 清理定时器和爬坡协程
        if ramp_task and not ramp_task.done():
            ramp_task.cancel()
        if timer_task and not timer_task.done():
            timer_task.cancel()
