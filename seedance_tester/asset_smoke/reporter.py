"""步骤记录与报告：英文键的完整 JSON 证据链 + Markdown 摘要。

``retained_assets.json`` 的字段命名对齐本工具链其他专项报告的 JSON 结构
（``details`` / ``effective_params`` / ``job_meta`` / ``metrics`` / ``verdict``），
每条明细保留该步骤**全部** HTTP 往返：请求 URL、请求体、响应体、HTTP 状态、
网关 RequestId 与上游透传 RequestId、耗时。上游 RequestId 是排障对账的唯一凭证，
不论成功失败都原样落盘。

每个步骤同时写出独立证据文件 ``steps/step-NN-<case_id>.json``，``artifact`` 字段
指向它，便于按用例单独归档或转发。
"""
from __future__ import annotations

import hashlib
import json
import time
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional

from .base_client import ExchangeRecorder

RESPONSE_SNIPPET_LIMIT = 500


class StepResult:
    def __init__(self, step_no: int, name: str, action: str = "",
                 case_id: str = "", group: str = "", note: str = "",
                 expect: str = "success"):
        self.step_no = step_no
        self.name = name
        self.action = action
        self.case_id = case_id or action or f"step-{step_no:02d}"
        self.group = group
        self.note = note
        self.expect = expect
        self.status = "PENDING"
        self.duration = 0.0
        self.request_id = ""
        self.upstream_request_id = ""
        self.details = ""
        self.error_message = ""
        self.exchanges: List[Dict[str, Any]] = []
        self.resources: Dict[str, Any] = {}
        self.videos: List[Dict[str, Any]] = []
        self.saved_files: List[str] = []
        self.speed: Dict[str, Any] = {}
        self.skipped = False
        self._start_time = time.time()

    def finish(self, success: bool, details: str = "", request_id: str = "",
               error_message: str = "") -> None:
        self.duration = round(time.time() - self._start_time, 2)
        self.status = "PASS" if success else "FAIL"
        self.details = details
        if request_id:
            self.request_id = request_id
        self.error_message = error_message

    def skip(self, reason: str) -> None:
        self.status = "SKIP"
        self.skipped = True
        self.details = reason
        self.duration = round(time.time() - self._start_time, 2)

    def attach_exchanges(self, exchanges: List[Dict[str, Any]]) -> None:
        self.exchanges = exchanges
        if not exchanges:
            return
        # 优先取最后一个非空的网关 RequestId（下载等步骤的最后一次往返可能没有 ID）
        for ex in reversed(exchanges):
            if ex.get("request_id"):
                self.request_id = ex["request_id"]
                break
        # 上游透传 ID 同理
        for ex in reversed(exchanges):
            if ex.get("upstream_request_id"):
                self.upstream_request_id = ex["upstream_request_id"]
                break
        if not self.request_id:
            self.request_id = self.upstream_request_id
        if not self.upstream_request_id:
            self.upstream_request_id = self.request_id

    @property
    def artifact_name(self) -> str:
        return f"steps/step-{self.step_no:02d}-{self.case_id}.json"

    def to_dict(self) -> Dict[str, Any]:
        last = self.exchanges[-1] if self.exchanges else {}
        statuses = [ex.get("http_status") for ex in self.exchanges if ex.get("http_status") is not None]
        item: Dict[str, Any] = {
            "step": self.step_no,
            "artifact": self.artifact_name,
            "request_id": self.request_id,
            "upstream_request_id": self.upstream_request_id,
            "case_id": self.case_id,
            "group": self.group,
            "note": self.note,
            "expect": self.expect,
            "verdict": self.status,
            "detail": self.error_message and f"{self.details} {self.error_message}".strip()
                      or self.details,
            "http_status": statuses[-1] if statuses else None,
            "latency_ms": round(self.duration * 1000),
            "request_url": last.get("url", ""),
            # 调用方显式附加的头（如 Idempotency-Key）；session 级 Authorization
            # 不在 exchange 里，不会进证据。
            "request_headers": last.get("request_headers", {}),
            "request_body": last.get("request_body", ""),
            "response_body": last.get("response_body", ""),
        }
        if last.get("response_body"):
            item["response_snippet"] = last["response_body"][:RESPONSE_SNIPPET_LIMIT]
        if len(self.exchanges) > 1:
            item["exchange_count"] = len(self.exchanges)
            item["exchanges"] = self.exchanges
        if self.resources:
            item["resources"] = self.resources
        if self.videos:
            item["videos"] = self.videos
        if self.saved_files:
            item["saved_files"] = self.saved_files
        if self.speed:
            item["speed"] = self.speed
        if self.error_message:
            item["error"] = self.error_message
        return item


class SmokeReporter:
    def __init__(self, task_tag: str, output_dir: Path):
        self.task_tag = task_tag
        self.output_dir = output_dir
        self.steps: List[StepResult] = []
        self.recorder = ExchangeRecorder()
        self.retained: Dict[str, Any] = {}
        self.effective_params: Dict[str, Any] = {}
        self.notes: List[str] = []
        # 报告文案随步骤模板切换（ark_action 12 步 / handle_rest 4 步语义不同）
        self.retained_note = "上述线上素材组与素材均在平台素材库中永久保留，未执行删除，可随时在控制台复查。"
        self.steps_section_title = "10 个 Action + 视频生成 + 2 个隔离删除"
        self.start_time = datetime.now()
        self.finished_time: Optional[datetime] = None
        self.error: Optional[str] = None

    def new_step(self, step_no: int, name: str, action: str = "", *,
                 case_id: str = "", group: str = "", note: str = "",
                 expect: str = "success") -> StepResult:
        step = StepResult(step_no, name, action, case_id=case_id, group=group,
                          note=note, expect=expect)
        self.steps.append(step)
        return step

    # ---- 结果汇总 ----

    @property
    def passed(self) -> int:
        return sum(1 for s in self.steps if s.status == "PASS")

    @property
    def failed(self) -> int:
        return sum(1 for s in self.steps if s.status == "FAIL")

    @property
    def skipped(self) -> int:
        return sum(1 for s in self.steps if s.status == "SKIP")

    @property
    def verdict(self) -> str:
        if self.failed or self.error:
            return "fail"
        if self.passed == 0:
            # 无一实测（全部 SKIP，如直出模板勾 --skip-video 两步全跳）：
            # fail 语义是"有步骤失败"，这里两者都不是，判 inconclusive——
            # 零实测给 pass 会把"什么都没跑"伪装成"全部正常"（2026-11-26 j_3c406b）。
            return "inconclusive"
        return "pass"

    def finish(self) -> None:
        self.finished_time = datetime.now()

    def _verdict_counts(self) -> Dict[str, int]:
        counts = {"PASS": 0, "FAIL": 0, "SKIP": 0}
        for s in self.steps:
            counts[s.status] = counts.get(s.status, 0) + 1
        return counts

    # ---- 落盘 ----

    def _write_step_artifacts(self) -> None:
        steps_dir = self.output_dir / "steps"
        steps_dir.mkdir(parents=True, exist_ok=True)
        for step in self.steps:
            self.write_step_artifact(step)

    def write_step_artifact(self, step: "StepResult") -> None:
        """单步证据实时落盘：步骤一结束就写文件，供平台在子进程运行期间
        轮询采集（完成一项即可见），结束时 _write_step_artifacts 全量重写兜底。"""
        steps_dir = self.output_dir / "steps"
        steps_dir.mkdir(parents=True, exist_ok=True)
        path = self.output_dir / step.artifact_name
        with open(path, "w", encoding="utf-8") as f:
            json.dump(step.to_dict(), f, ensure_ascii=False, indent=2)

    def save_retained_assets_json(self, path: Path, *, job_id: str,
                                  target: Dict[str, Any],
                                  video: Optional[Dict[str, Any]] = None,
                                  methodology: str = "asset-library-action-v1") -> None:
        """写出完整证据链 JSON（英文键）。"""
        self._write_step_artifacts()
        finished = self.finished_time or datetime.now()
        duration_ms = round((finished - self.start_time).total_seconds() * 1000)

        failures = [
            {"case_id": s.case_id, "detail": s.error_message or s.details}
            for s in self.steps if s.status == "FAIL"
        ]
        metrics: Dict[str, Any] = {
            "total_steps": len(self.steps),
            "finished_steps": self.passed + self.failed,
            "skipped_steps": self.skipped,
            "verdict_counts": self._verdict_counts(),
            "retained": self.retained,
        }
        if video:
            metrics["video"] = video

        data: Dict[str, Any] = {
            "details": [s.to_dict() for s in self.steps],
            "effective_params": self.effective_params,
            "error": self.error,
            "failures": failures,
            "job_meta": {
                "job_id": job_id,
                "category": "asset-smoke",
                "methodology_version": methodology,
                "task_tag": self.task_tag,
                "created_at": self.start_time.isoformat(),
                "started_at": self.start_time.isoformat(),
                "finished_at": finished.isoformat(),
                "duration_ms": duration_ms,
                "target": target,
            },
            "metrics": metrics,
            "notes": self.notes,
            "status": "failed" if self.verdict == "fail" else "succeeded",
            "verdict": self.verdict,
        }
        with open(path, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)

    def generate_markdown_report(self, path: Path) -> None:
        total = len(self.steps)
        total_duration = round(sum(s.duration for s in self.steps), 2)

        md: List[str] = []
        md.append(f"# 素材库与视频生成冒烟测试报告 - {self.task_tag}\n")
        md.append(f"- **执行时间**：{self.start_time.strftime('%Y-%m-%d %H:%M:%S')}")
        md.append(f"- **测试任务标识**：`{self.task_tag}`")
        md.append(f"- **总步骤数**：{total} | **通过**：{self.passed} | **失败**：{self.failed}"
                  f" | **跳过**：{self.skipped} | **总耗时**：{total_duration}s\n")

        md.append("## 1. 保留资产核验清单 (Retained Resources)\n")
        md.append("| 资源类型 | 标识/路径 | 说明 |")
        md.append("|---|---|---|")
        for k, v in self.retained.items():
            md.append(f"| `{k}` | `{v}` | 线上保留或本地已落盘 |")
        md.append(f"\n> **注意**：{self.retained_note}\n")

        md.append(f"## 2. 步骤执行明细（{self.steps_section_title}）\n")
        md.append("| 步骤 | 测试项目 | Action 名称 | 结果 | 耗时(s) | RequestId / 详情 |")
        md.append("|---|---|---|---|---|---|")
        for s in self.steps:
            badge = {"PASS": "✅ PASS", "FAIL": "❌ FAIL", "SKIP": "⏭️ SKIP"}.get(s.status, s.status)
            info = s.details
            if s.error_message:
                info += f" <br>⚠️ 错误: {s.error_message}"
            if s.request_id:
                info += f" <br>🔑 ReqId: {s.request_id}"
            md.append(f"| {s.step_no} | {s.name} | `{s.action or '-'}` | {badge} | {s.duration} | {info} |")

        # 回溯建议按实际保留的资源生成：直出模板没有素材库资源，全跳时也没有
        # 视频产物——模板文案不该渲染不存在的指引（2026-11-26 j_3c406b）。
        md.append("\n## 3. 操作与回溯建议\n")
        tips: List[str] = []
        if "video_url" in self.retained or "local_video_path" in self.retained:
            tips.append("**本地视频文件**：可直接用播放器打开产物目录下的视频文件，查看画质与动态效果")
        if any(k in self.retained for k in ("group_id", "asset_id")):
            tips.append("**线上素材库**：在 Token 平台「素材管理」中按上述 `group_id` / `asset_id` 复查")
        if any(k in self.retained for k in ("handle_id",)):
            tips.append("**线上素材句柄**：按上述 `handle_id` 在对方平台「素材管理」复查（7 天自过期）")
        tips.append("**完整证据链**：`retained_assets.json` 含每步请求/响应原文与 RequestId，"
                    "单步明细在 `steps/` 目录，可逐条与网关对账")
        if any(s.case_id in ("delete-asset-isolated", "delete-asset-group-isolated")
               and s.status == "PASS" for s in self.steps):
            tips.append("**临时测试资源**：用于 `DeleteAsset` / `DeleteAssetGroup` 的临时素材与素材组已在测试结束时清除")
        for i, tip in enumerate(tips, 1):
            md.append(f"{i}. {tip}")

        with open(path, "w", encoding="utf-8") as f:
            f.write("\n".join(md))


def file_sha256(path: Path, chunk: int = 1024 * 1024) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as f:
        for block in iter(lambda: f.read(chunk), b""):
            digest.update(block)
    return digest.hexdigest()
