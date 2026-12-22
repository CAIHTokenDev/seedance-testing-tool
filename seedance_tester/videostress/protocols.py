"""多厂商视频生成协议适配层 (Video Generation Protocol Adapters)

将不同云服务商及中转网关（火山方舟 Ark、Lytokens 网关规范、OpenAI 视频规范、MiniMax V2 等）
统一抽象为一致的异步生命周期交互协议：
1. 提交任务 Payload 打包与路径规范化 (build_submit_request)
2. 提交响应解析与任务 ID 提取 (parse_submit_response)
3. 状态查询 Payload 打包 (build_poll_request)
4. 轮询结果归一化解析 (parse_poll_response)
5. 媒体跨域下载安全策略 (build_download_headers)
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass, field
import dataclasses
import json
from typing import Any
from urllib.parse import urlparse
from ..protocol_urls import legacy_base, same_origin
from ..protocol_transport import media_headers


@dataclass
class SubmitRequestSpec:
    """提交任务请求规范"""
    url: str
    headers: dict[str, str]
    json_data: dict[str, Any] | None
    content: bytes | None = None  # 签名通道必须发送签名覆盖的同一份字节
    method: str = "POST"


@dataclass
class PollRequestSpec:
    """轮询任务状态请求规范"""
    url: str
    headers: dict[str, str]
    method: str = "GET"
    content: bytes | None = None


@dataclass
class PollResult:
    """统一轮询结果对象"""
    state: str                          # "WAITING" | "SUCCESS" | "FAILED"
    job_id: str
    video_url: str | None = None
    usage: dict[str, Any] = field(default_factory=dict)
    inference_time_s: float | None = None
    peak_memory_mb: float | None = None
    error_message: str | None = None
    raw_data: dict[str, Any] = field(default_factory=dict)


def _normalize_ark_base(base_url: str) -> str:
    return legacy_base(base_url, 'ark')



def _normalize_minimax_base(base_url: str) -> str:
    return legacy_base(base_url, 'minimax')



def _normalize_qianfan_base(base_url: str) -> str:
    return legacy_base(base_url, 'qianfan')



def _normalize_wan_base(base_url: str) -> str:
    return legacy_base(base_url or "https://model.service-inference.ai", 'wan')



def _build_ark_param_suffix(params: dict[str, Any]) -> str:
    """构造火山方舟 prompt 文本后缀 (--resolution 1080p --duration 10 --fps 24 --ratio 16:9)
    用于在丢弃 JSON 字段的中转网关中保障参数透传
    """
    parts = []
    res = params.get("resolution") or params.get("size")
    if res:
        parts.append(f"--resolution {res}")
    dur = params.get("duration") or params.get("duration_s") or params.get("seconds")
    if dur:
        parts.append(f"--duration {dur}")
    fps = params.get("fps")
    if fps:
        parts.append(f"--fps {fps}")
    ratio = params.get("ratio") or params.get("aspect_ratio")
    if ratio:
        parts.append(f"--ratio {ratio}")
    return (" " + " ".join(parts)) if parts else ""


def _extract_usage(data: Any, depth: int = 0) -> dict[str, Any]:
    """递归深度扫描响应提取 usage 信息 (completion_tokens, total_tokens, prompt_tokens)"""
    if depth > 4 or not isinstance(data, dict):
        return {}
    res = {}
    if "usage" in data and isinstance(data["usage"], dict):
        u = data["usage"]
        for k in ("completion_tokens", "total_tokens", "prompt_tokens"):
            if k in u and u[k] is not None:
                res[k] = u[k]
        if res:
            return res

    for k in ("completion_tokens", "total_tokens", "prompt_tokens"):
        if k in data and data[k] is not None:
            res[k] = data[k]
    if res:
        return res

    for key, val in data.items():
        if isinstance(val, dict):
            sub = _extract_usage(val, depth + 1)
            if sub:
                return sub
    return {}


def _extract_video_url(data: Any, depth: int = 0) -> str | None:
    """递归多层扫描响应报文提取视频下载 URL"""
    if depth > 5 or not data:
        return None
    if isinstance(data, dict):
        for key in ("video_url", "download_url", "result_url"):
            val = data.get(key)
            if isinstance(val, str) and (val.startswith("http://") or val.startswith("https://")):
                return val
        if "url" in data and isinstance(data["url"], str):
            val = data["url"]
            if val.startswith("http://") or val.startswith("https://"):
                return val

        for sub_key in ("content", "task", "data", "result"):
            sub_val = data.get(sub_key)
            if sub_val is not None:
                found = _extract_video_url(sub_val, depth + 1)
                if found:
                    return found
    elif isinstance(data, list):
        for item in data:
            found = _extract_video_url(item, depth + 1)
            if found:
                return found
    return None


def is_cross_origin(url_a: str, url_b: str) -> bool:
    return not same_origin(url_a, url_b)



def clean_download_headers(base_url: str, download_url: str, base_headers: dict[str, str]) -> dict[str, str]:
    return media_headers(base_url, download_url, base_headers)



class BaseT2VProtocol(ABC):
    """文生视频协议抽象适配器基类"""

    name: str = "base"

    @abstractmethod
    def build_submit_request(
        self,
        base_url: str,
        model: str,
        prompt: str,
        extra: dict[str, Any],
        api_key: str | None,
        headers: dict[str, str],
        submit_path: str | None = None,
    ) -> SubmitRequestSpec:
        """构建提交任务请求规范"""
        pass

    @abstractmethod
    def parse_submit_response(
        self,
        response_json: dict[str, Any],
        status_code: int,
    ) -> tuple[str | None, str | None]:
        """解析提交任务响应，返回 (job_id, error_message)"""
        pass

    @abstractmethod
    def build_poll_request(
        self,
        base_url: str,
        job_id: str,
        api_key: str | None,
        headers: dict[str, str],
        query_path: str | None = None,
    ) -> PollRequestSpec:
        """构建状态轮询请求规范"""
        pass

    @abstractmethod
    def parse_poll_response(
        self,
        response_json: dict[str, Any],
        status_code: int,
    ) -> PollResult:
        """归一化解析轮询状态响应"""
        pass

    def build_download_headers(
        self,
        base_url: str,
        video_url: str,
        api_key: str | None,
        headers: dict[str, str],
    ) -> dict[str, str]:
        """构造用于下载视频媒体的请求头（默认具备跨域剔除鉴权安全机制）"""
        req_headers = {"Accept": "*/*"}
        if api_key:
            req_headers["Authorization"] = f"Bearer {api_key}"
        req_headers.update(headers)
        return clean_download_headers(base_url, video_url, req_headers)


class StandardT2VProtocol(BaseT2VProtocol):
    """原生 OpenAI / SGLang /v1/videos 异步视频生成规范"""

    name = "standard_t2v"

    def _resolve_submit_url(self, base_url: str, submit_path: str | None) -> str:
        if submit_path:
            return f"{base_url.rstrip('/')}/{submit_path.lstrip('/')}"
        base = base_url.rstrip("/")
        if not base.endswith("/v1/videos") and not base.endswith("/videos"):
            if "/v1" in base:
                return f"{base}/videos"
            return f"{base}/v1/videos"
        return base

    def build_submit_request(
        self,
        base_url: str,
        model: str,
        prompt: str,
        extra: dict[str, Any],
        api_key: str | None,
        headers: dict[str, str],
        submit_path: str | None = None,
    ) -> SubmitRequestSpec:
        url = self._resolve_submit_url(base_url, submit_path)
        req_headers = {
            "Content-Type": "application/json",
            "Accept": "application/json",
        }
        if api_key:
            req_headers["Authorization"] = f"Bearer {api_key}"
        req_headers.update(headers)

        payload: dict[str, Any] = {
            "model": model,
            "prompt": prompt,
        }
        if extra:
            payload.update(extra)

        return SubmitRequestSpec(url=url, headers=req_headers, json_data=payload)

    def parse_submit_response(
        self,
        response_json: dict[str, Any],
        status_code: int,
    ) -> tuple[str | None, str | None]:
        if status_code not in (200, 201, 202):
            return None, f"HTTP {status_code}: {response_json}"
        job_id = response_json.get("id") or response_json.get("job_id") or response_json.get("task_id")
        if not job_id:
            data = response_json.get("data")
            if isinstance(data, dict):
                job_id = data.get("id") or data.get("task_id")
        if not job_id:
            return None, f"No job id in submit response: {response_json}"
        return str(job_id), None

    def build_poll_request(
        self,
        base_url: str,
        job_id: str,
        api_key: str | None,
        headers: dict[str, str],
        query_path: str | None = None,
    ) -> PollRequestSpec:
        if query_path:
            url = f"{base_url.rstrip('/')}/{query_path.lstrip('/')}".replace("{id}", job_id).replace("{job_id}", job_id)
        else:
            submit_url = self._resolve_submit_url(base_url, None)
            url = f"{submit_url.rstrip('/')}/{job_id}"

        req_headers = {"Accept": "application/json"}
        if api_key:
            req_headers["Authorization"] = f"Bearer {api_key}"
        req_headers.update(headers)
        return PollRequestSpec(url=url, headers=req_headers)

    def parse_poll_response(
        self,
        response_json: dict[str, Any],
        status_code: int,
    ) -> PollResult:
        job_id = str(response_json.get("id") or response_json.get("job_id") or "")
        status = str(response_json.get("status", "")).lower()

        if status in ("completed", "complete", "succeeded", "success"):
            inf_s = response_json.get("inference_time_s") or response_json.get("inference_time")
            peak_mem = response_json.get("peak_memory_mb") or response_json.get("peak_memory")
            video_url = _extract_video_url(response_json)
            usage = _extract_usage(response_json)
            return PollResult(
                state="SUCCESS",
                job_id=job_id,
                video_url=video_url,
                usage=usage,
                inference_time_s=float(inf_s) if inf_s is not None else None,
                peak_memory_mb=float(peak_mem) if peak_mem is not None else None,
                raw_data=response_json,
            )
        elif status in ("failed", "error", "cancelled", "canceled"):
            err = response_json.get("error") or response_json.get("message") or "Unknown generation failure"
            return PollResult(
                state="FAILED",
                job_id=job_id,
                error_message=str(err),
                raw_data=response_json,
            )
        else:
            return PollResult(
                state="WAITING",
                job_id=job_id,
                raw_data=response_json,
            )


class ArkProtocol(BaseT2VProtocol):
    """火山引擎方舟官方规范 (Ark)
    - 基础路径规整为 /api/v3
    - 任务提交端点: POST /api/v3/contents/generations/tasks
    - 任务轮询端点: GET /api/v3/contents/generations/tasks/{id}
    - 双形式携参: 显式 JSON 字段 + prompt 文本后缀
    """

    name = "ark"

    def _resolve_ark_base(self, base_url: str) -> str:
        return _normalize_ark_base(base_url)

    def build_submit_request(
        self,
        base_url: str,
        model: str,
        prompt: str,
        extra: dict[str, Any],
        api_key: str | None,
        headers: dict[str, str],
        submit_path: str | None = None,
    ) -> SubmitRequestSpec:
        ark_base = self._resolve_ark_base(base_url)
        path = submit_path or "/contents/generations/tasks"
        url = f"{ark_base}/{path.lstrip('/')}"

        req_headers = {
            "Content-Type": "application/json",
            "Accept": "application/json",
        }
        if api_key:
            req_headers["Authorization"] = f"Bearer {api_key}"
        req_headers.update(headers)

        # 提取参数
        resolution = str(extra.get("resolution") or extra.get("size") or "720p").lower()
        duration = int(extra.get("duration") or extra.get("duration_s") or extra.get("seconds") or 5)
        fps = int(extra.get("fps") or 24)
        ratio = str(extra.get("ratio") or extra.get("aspect_ratio") or "16:9")

        # 构造携带参数后缀的 Prompt，兼容透传上游
        suffix = _build_ark_param_suffix({
            "resolution": resolution,
            "duration": duration,
            "fps": fps,
            "ratio": ratio,
        })
        full_prompt = f"{prompt}{suffix}"

        payload: dict[str, Any] = {
            "model": model,
            "content": [
                {
                    "type": "text",
                    "text": full_prompt,
                }
            ],
            "resolution": resolution,
            "duration": duration,
            "fps": fps,
        }
        if "ratio" in extra or "aspect_ratio" in extra:
            payload["ratio"] = ratio

        # 允许外部额外字段补充
        for k, v in extra.items():
            if k not in payload and k not in ("size", "duration_s", "seconds", "aspect_ratio"):
                payload[k] = v

        return SubmitRequestSpec(url=url, headers=req_headers, json_data=payload)

    def parse_submit_response(
        self,
        response_json: dict[str, Any],
        status_code: int,
    ) -> tuple[str | None, str | None]:
        if status_code not in (200, 201, 202):
            return None, f"Ark submit HTTP {status_code}: {response_json}"
        job_id = response_json.get("id") or response_json.get("task_id")
        if not job_id and "data" in response_json:
            data = response_json["data"]
            if isinstance(data, dict):
                job_id = data.get("id") or data.get("task_id")
        if not job_id:
            return None, f"No job id in Ark submit response: {response_json}"
        return str(job_id), None

    def build_poll_request(
        self,
        base_url: str,
        job_id: str,
        api_key: str | None,
        headers: dict[str, str],
        query_path: str | None = None,
    ) -> PollRequestSpec:
        ark_base = self._resolve_ark_base(base_url)
        path = query_path or f"/contents/generations/tasks/{job_id}"
        url = f"{ark_base}/{path.lstrip('/')}".replace("{id}", job_id)

        req_headers = {"Accept": "application/json"}
        if api_key:
            req_headers["Authorization"] = f"Bearer {api_key}"
        req_headers.update(headers)
        return PollRequestSpec(url=url, headers=req_headers)

    def parse_poll_response(
        self,
        response_json: dict[str, Any],
        status_code: int,
    ) -> PollResult:
        job_id = str(response_json.get("id") or response_json.get("task_id") or "")
        status = str(response_json.get("status", "")).lower()

        if status in ("succeeded", "success", "completed", "done", "finished"):
            video_url = _extract_video_url(response_json)
            usage = _extract_usage(response_json)
            inf_s = response_json.get("inference_time_s")
            peak_mem = response_json.get("peak_memory_mb")
            return PollResult(
                state="SUCCESS",
                job_id=job_id,
                video_url=video_url,
                usage=usage,
                inference_time_s=float(inf_s) if inf_s is not None else None,
                peak_memory_mb=float(peak_mem) if peak_mem is not None else None,
                raw_data=response_json,
            )
        elif status in ("failed", "error", "cancelled", "canceled", "expired"):
            # expired（任务超时）是方舟系终态：不判失败会一直轮到上层超时，丢掉真实原因
            err = response_json.get("error") or response_json.get("message") or "Ark task failed"
            return PollResult(
                state="FAILED",
                job_id=job_id,
                error_message=str(err),
                raw_data=response_json,
            )
        else:
            # queued, processing, running
            return PollResult(
                state="WAITING",
                job_id=job_id,
                raw_data=response_json,
            )


class ArkLytokensProtocol(ArkProtocol):
    """Lytokens 网关专用规范 (基于 Ark，但有严格字段白名单校验)
    - 仅允许字段: model, content, resolution, duration, ratio
    - 严禁携带 fps 字段或在 prompt 中出现 --fps，否则网关报 HTTP 400
    """

    name = "ark-lytokens"

    def build_submit_request(
        self,
        base_url: str,
        model: str,
        prompt: str,
        extra: dict[str, Any],
        api_key: str | None,
        headers: dict[str, str],
        submit_path: str | None = None,
    ) -> SubmitRequestSpec:
        ark_base = self._resolve_ark_base(base_url)
        path = submit_path or "/contents/generations/tasks"
        url = f"{ark_base}/{path.lstrip('/')}"

        req_headers = {
            "Content-Type": "application/json",
            "Accept": "application/json",
        }
        if api_key:
            req_headers["Authorization"] = f"Bearer {api_key}"
        req_headers.update(headers)

        resolution = str(extra.get("resolution") or extra.get("size") or "480p").lower()
        duration = int(extra.get("duration") or extra.get("duration_s") or extra.get("seconds") or 5)
        ratio = str(extra.get("ratio") or extra.get("aspect_ratio") or "16:9")

        # 严格纯净 Prompt，绝不追加 --fps
        payload: dict[str, Any] = {
            "model": model,
            "content": [
                {
                    "type": "text",
                    "text": prompt,
                }
            ],
            "resolution": resolution,
            "duration": duration,
            "ratio": ratio,
        }
        return SubmitRequestSpec(url=url, headers=req_headers, json_data=payload)


class OpenAIVideoProtocol(BaseT2VProtocol):
    """OpenAI 视频规范及其转接网关变体
    - 端点通常为 /video/generations 或 /videos
    - 支持多层容错字段 (size/resolution, duration/duration_s, aspect_ratio/ratio)
    """

    name = "openai_video"

    def _resolve_paths(self, base_url: str, submit_path: str | None) -> tuple[str, str]:
        base = base_url.rstrip("/")
        if submit_path:
            clean_sub = submit_path.lstrip("/")
            return f"{base}/{clean_sub}", f"{base}/{clean_sub}"
        # 默认优先使用 /video/generations，若 base 已含 videos 则使用 /videos
        if "/videos" in base:
            return f"{base}", f"{base}"
        return f"{base}/video/generations", f"{base}/video/generations"

    def build_submit_request(
        self,
        base_url: str,
        model: str,
        prompt: str,
        extra: dict[str, Any],
        api_key: str | None,
        headers: dict[str, str],
        submit_path: str | None = None,
    ) -> SubmitRequestSpec:
        sub_url, _ = self._resolve_paths(base_url, submit_path)
        req_headers = {
            "Content-Type": "application/json",
            "Accept": "application/json",
        }
        if api_key:
            req_headers["Authorization"] = f"Bearer {api_key}"
        req_headers.update(headers)

        resolution = str(extra.get("resolution") or extra.get("size") or "720p")
        duration = int(extra.get("duration") or extra.get("duration_s") or extra.get("seconds") or 5)
        fps = int(extra.get("fps") or 24)
        ratio = str(extra.get("ratio") or extra.get("aspect_ratio") or "16:9")

        suffix = _build_ark_param_suffix({
            "resolution": resolution,
            "duration": duration,
            "fps": fps,
            "ratio": ratio,
        })

        payload: dict[str, Any] = {
            "model": model,
            "prompt": f"{prompt}{suffix}",
            "resolution": resolution,
            "size": resolution,
            "duration": duration,
            "duration_s": duration,
            "fps": fps,
            "aspect_ratio": ratio,
        }
        for k, v in extra.items():
            if k not in payload:
                payload[k] = v

        return SubmitRequestSpec(url=sub_url, headers=req_headers, json_data=payload)

    def parse_submit_response(
        self,
        response_json: dict[str, Any],
        status_code: int,
    ) -> tuple[str | None, str | None]:
        if status_code not in (200, 201, 202):
            return None, f"OpenAI Video submit HTTP {status_code}: {response_json}"
        job_id = response_json.get("id") or response_json.get("task_id")
        if not job_id and "data" in response_json:
            data = response_json["data"]
            if isinstance(data, dict):
                job_id = data.get("id") or data.get("task_id")
            elif isinstance(data, list) and data and isinstance(data[0], dict):
                job_id = data[0].get("id")
        if not job_id:
            return None, f"No job id in OpenAI Video submit response: {response_json}"
        return str(job_id), None

    def build_poll_request(
        self,
        base_url: str,
        job_id: str,
        api_key: str | None,
        headers: dict[str, str],
        query_path: str | None = None,
    ) -> PollRequestSpec:
        if query_path:
            url = f"{base_url.rstrip('/')}/{query_path.lstrip('/')}".replace("{id}", job_id)
        else:
            _, poll_base = self._resolve_paths(base_url, None)
            url = f"{poll_base}/{job_id}"

        req_headers = {"Accept": "application/json"}
        if api_key:
            req_headers["Authorization"] = f"Bearer {api_key}"
        req_headers.update(headers)
        return PollRequestSpec(url=url, headers=req_headers)

    def parse_poll_response(
        self,
        response_json: dict[str, Any],
        status_code: int,
    ) -> PollResult:
        job_id = str(response_json.get("id") or response_json.get("task_id") or "")
        status = str(response_json.get("status", "")).lower()

        if status in ("succeeded", "success", "completed", "done"):
            video_url = _extract_video_url(response_json)
            usage = _extract_usage(response_json)
            inf_s = response_json.get("inference_time_s")
            peak_mem = response_json.get("peak_memory_mb")
            return PollResult(
                state="SUCCESS",
                job_id=job_id,
                video_url=video_url,
                usage=usage,
                inference_time_s=float(inf_s) if inf_s is not None else None,
                peak_memory_mb=float(peak_mem) if peak_mem is not None else None,
                raw_data=response_json,
            )
        elif status in ("failed", "error", "cancelled", "canceled"):
            err = response_json.get("error") or response_json.get("message") or "OpenAI Video task failed"
            return PollResult(
                state="FAILED",
                job_id=job_id,
                error_message=str(err),
                raw_data=response_json,
            )
        else:
            return PollResult(
                state="WAITING",
                job_id=job_id,
                raw_data=response_json,
            )


class MiniMaxProtocol(BaseT2VProtocol):
    """MiniMax V2 视频生成规范
    - 基础路径剔除 /v1 或 /v2
    - 提交端点: POST /v2/video_generation
    - 轮询端点: GET /v2/query/video_generation/{id}
    - 业务状态码校验: base_resp.status_code == 0
    - 模型参数自动适配:
      - MiniMax-H3: 768p / 2k, duration [4, 15]s
      - MiniMax-H3-Max: 480p / 768p (不支持 2k), duration [5, 15]s
    """

    name = "minimax"

    def _resolve_minimax_base(self, base_url: str) -> str:
        return _normalize_minimax_base(base_url)

    def _adapt_minimax_params(self, model: str, extra: dict[str, Any]) -> tuple[str, int, str]:
        raw_res = str(extra.get("resolution") or extra.get("size") or "720p").lower()
        raw_dur = int(extra.get("duration") or extra.get("duration_s") or extra.get("seconds") or 5)
        ratio = str(extra.get("ratio") or extra.get("aspect_ratio") or "16:9")

        # 排除 MiniMax 品牌前缀自带的 "max"（与质检侧 _is_minimax_max 同口径），
        # 否则 "MiniMax-H3" 会被误判成 H3-Max（分辨率/时长档位全错）
        is_max = "max" in model.lower().replace("minimax", "").replace("mini-max", "")
        if is_max:
            # MiniMax-H3-Max 支持 480p 与 768p (不支持 2k，若输入 1080p/2k 降为 768p)
            if "480" in raw_res:
                final_res = "480p"
            else:
                final_res = "768p"
            final_dur = max(5, min(15, raw_dur))
        else:
            # MiniMax-H3 支持 768p 与 2k (默认 2k)
            if "720" in raw_res or "768" in raw_res:
                final_res = "768p"
            else:
                final_res = "2k"
            final_dur = max(4, min(15, raw_dur))

        return final_res, final_dur, ratio

    def build_submit_request(
        self,
        base_url: str,
        model: str,
        prompt: str,
        extra: dict[str, Any],
        api_key: str | None,
        headers: dict[str, str],
        submit_path: str | None = None,
    ) -> SubmitRequestSpec:
        minimax_base = self._resolve_minimax_base(base_url)
        path = submit_path or "/v2/video_generation"
        url = f"{minimax_base}/{path.lstrip('/')}"

        req_headers = {
            "Content-Type": "application/json",
            "Accept": "application/json",
        }
        if api_key:
            req_headers["Authorization"] = f"Bearer {api_key}"
        req_headers.update(headers)

        resolution, duration, ratio = self._adapt_minimax_params(model, extra)

        payload: dict[str, Any] = {
            "model": model,
            "content": [
                {
                    "type": "text",
                    "text": prompt,
                }
            ],
            "resolution": resolution,
            "duration": duration,
            "ratio": ratio,
        }
        return SubmitRequestSpec(url=url, headers=req_headers, json_data=payload)

    def parse_submit_response(
        self,
        response_json: dict[str, Any],
        status_code: int,
    ) -> tuple[str | None, str | None]:
        if status_code not in (200, 201, 202):
            return None, f"MiniMax submit HTTP {status_code}: {response_json}"

        # 检查 base_resp 业务状态
        base_resp = response_json.get("base_resp", {})
        if isinstance(base_resp, dict) and base_resp.get("status_code", 0) != 0:
            msg = base_resp.get("status_msg") or f"MiniMax business error: {base_resp.get('status_code')}"
            return None, str(msg)

        job_id = response_json.get("task_id") or response_json.get("id")
        if not job_id and "data" in response_json:
            data = response_json["data"]
            if isinstance(data, dict):
                job_id = data.get("task_id") or data.get("id")
        if not job_id:
            return None, f"No task_id in MiniMax submit response: {response_json}"
        return str(job_id), None

    def build_poll_request(
        self,
        base_url: str,
        job_id: str,
        api_key: str | None,
        headers: dict[str, str],
        query_path: str | None = None,
    ) -> PollRequestSpec:
        minimax_base = self._resolve_minimax_base(base_url)
        path = query_path or f"/v2/query/video_generation/{job_id}"
        url = f"{minimax_base}/{path.lstrip('/')}".replace("{id}", job_id)

        req_headers = {"Accept": "application/json"}
        if api_key:
            req_headers["Authorization"] = f"Bearer {api_key}"
        req_headers.update(headers)
        return PollRequestSpec(url=url, headers=req_headers)

    def parse_poll_response(
        self,
        response_json: dict[str, Any],
        status_code: int,
    ) -> PollResult:
        base_resp = response_json.get("base_resp", {})
        if isinstance(base_resp, dict) and base_resp.get("status_code", 0) != 0:
            err = base_resp.get("status_msg") or f"MiniMax poll error: {base_resp.get('status_code')}"
            return PollResult(state="FAILED", job_id="", error_message=str(err), raw_data=response_json)

        # 状态可能在顶层 status 或 task.status
        task_obj = response_json.get("task", {})
        status = ""
        if isinstance(task_obj, dict):
            status = str(task_obj.get("status", "")).lower()
        if not status:
            status = str(response_json.get("status", "")).lower()

        job_id = str(response_json.get("task_id") or response_json.get("id") or "")

        if status in ("success", "succeeded", "completed"):
            video_url = _extract_video_url(response_json)
            usage = _extract_usage(response_json)
            return PollResult(
                state="SUCCESS",
                job_id=job_id,
                video_url=video_url,
                usage=usage,
                raw_data=response_json,
            )
        elif status in ("fail", "failed", "error", "cancelled"):
            err = (isinstance(task_obj, dict) and task_obj.get("error_msg")) or response_json.get("error") or "MiniMax generation failed"
            return PollResult(
                state="FAILED",
                job_id=job_id,
                error_message=str(err),
                raw_data=response_json,
            )
        else:
            # Processing, Queueing
            return PollResult(
                state="WAITING",
                job_id=job_id,
                raw_data=response_json,
            )


class QianfanProtocol(BaseT2VProtocol):
    """百度千帆 Fire 系列 (Seedance S2.0/S2.0-Fast/S2.0-Mini)
    - 提交端点: POST /beta/video/generations/qianfan-video/fireseries
      响应 {code, message, data:{task_id, task_status}}，code != 0 为业务失败
    - 轮询端点: GET 同路径?task_id={id}（query 参数携带任务 ID，非路径段）
      响应扁平：status ∈ created|processing|success|failed（顶层），
      视频位于 result.content.video_url，usage.total_tokens 为 token 用量
    - 纯 JSON 携参：千帆是第一方网关不会丢 JSON 字段，**禁止** Ark 文本后缀
      （--resolution 会被当 prompt 正文生成进视频）
    """

    name = "qianfan"
    DEFAULT_PATH = "/beta/video/generations/qianfan-video/fireseries"

    def build_submit_request(
        self,
        base_url: str,
        model: str,
        prompt: str,
        extra: dict[str, Any],
        api_key: str | None,
        headers: dict[str, str],
        submit_path: str | None = None,
    ) -> SubmitRequestSpec:
        url = f"{_normalize_qianfan_base(base_url)}/{(submit_path or self.DEFAULT_PATH).lstrip('/')}"

        req_headers = {
            "Content-Type": "application/json",
            "Accept": "application/json",
        }
        if api_key:
            req_headers["Authorization"] = f"Bearer {api_key}"
        req_headers.update(headers)

        resolution = str(extra.get("resolution") or extra.get("size") or "720p").lower()
        duration = int(extra.get("duration") or extra.get("duration_s") or extra.get("seconds") or 5)
        ratio = str(extra.get("ratio") or extra.get("aspect_ratio") or "16:9")
        if ratio == "adaptive":
            ratio = "16:9"  # 千帆 ratio 枚举无 adaptive，纯文本生成须显式指定

        payload: dict[str, Any] = {
            "model": model,
            # text 项不带 role：接口报 "role is not supported in text content"（2026-10-13）
            "content": [{"type": "text", "text": prompt}],
            "resolution": resolution,
            "duration": duration,
            "ratio": ratio,
        }
        # 允许外部额外字段补充（fps 非千帆字段，不透传）
        for k, v in extra.items():
            if k not in payload and k not in ("size", "duration_s", "seconds", "aspect_ratio", "fps"):
                payload[k] = v

        return SubmitRequestSpec(url=url, headers=req_headers, json_data=payload)

    def parse_submit_response(
        self,
        response_json: dict[str, Any],
        status_code: int,
    ) -> tuple[str | None, str | None]:
        if status_code not in (200, 201, 202):
            return None, f"千帆 submit HTTP {status_code}: {response_json}"
        code = response_json.get("code")
        if isinstance(code, int) and code != 0:
            return None, f"千帆业务错误 code={code}: {response_json.get('message') or response_json}"
        data = response_json.get("data")
        job_id = response_json.get("id") or response_json.get("task_id")
        if isinstance(data, dict):
            job_id = job_id or data.get("task_id") or data.get("id")
        if not job_id:
            return None, f"No task_id in 千帆 submit response: {response_json}"
        return str(job_id), None

    def build_poll_request(
        self,
        base_url: str,
        job_id: str,
        api_key: str | None,
        headers: dict[str, str],
        query_path: str | None = None,
    ) -> PollRequestSpec:
        # 查询端点用 query 参数携带任务 ID（文档约定），不做路径段替换
        url = f"{_normalize_qianfan_base(base_url)}/{(query_path or self.DEFAULT_PATH).lstrip('/')}"
        sep = "&" if "?" in url else "?"
        url = f"{url}{sep}task_id={job_id}"

        req_headers = {"Accept": "application/json"}
        if api_key:
            req_headers["Authorization"] = f"Bearer {api_key}"
        req_headers.update(headers)
        return PollRequestSpec(url=url, headers=req_headers)

    def parse_poll_response(
        self,
        response_json: dict[str, Any],
        status_code: int,
    ) -> PollResult:
        job_id = str(response_json.get("id") or response_json.get("task_id") or "")
        status = str(response_json.get("status", "")).strip().lower()

        if status in ("succeeded", "success", "completed", "done", "finished"):
            result = response_json.get("result") if isinstance(response_json.get("result"), dict) else {}
            content = result.get("content") if isinstance(result.get("content"), dict) else {}
            video_url = content.get("video_url") or _extract_video_url(response_json)
            return PollResult(
                state="SUCCESS",
                job_id=job_id,
                video_url=video_url,
                usage=_extract_usage(response_json),
                raw_data=response_json,
            )
        elif status in ("failed", "error", "cancelled", "canceled"):
            err = response_json.get("err_code") or response_json.get("message") or "千帆 task failed"
            return PollResult(
                state="FAILED",
                job_id=job_id,
                error_message=str(err),
                raw_data=response_json,
            )
        else:
            # created / processing
            return PollResult(
                state="WAITING",
                job_id=job_id,
                raw_data=response_json,
            )


class WanProtocol(BaseT2VProtocol):
    """万相 wan3.0 统一格式 (model.service-inference.ai /v1/video/generate)
    - 提交端点: POST {base}/v1/video/generate，响应 {task:{id, status}}；resolution 必填
    - 轮询端点: GET {base}/v1/video/tasks/{id}
      status ∈ pending|processing|completed|failed（小写），完成后 outputs[] 为视频地址数组
    - 纯净 content 文本：无 Ark 文本后缀（--xx 会被当提示词生成进画面）；
      无 fps 字段（固定 30fps），不透传
    /v2 变体仅路径不同，用 submit_path/query_path 覆盖。
    """

    name = "wan"
    DEFAULT_SUBMIT_PATH = "/v1/video/generate"
    DEFAULT_POLL_PATH = "/v1/video/tasks/{id}"

    def build_submit_request(
        self,
        base_url: str,
        model: str,
        prompt: str,
        extra: dict[str, Any],
        api_key: str | None,
        headers: dict[str, str],
        submit_path: str | None = None,
    ) -> SubmitRequestSpec:
        url = f"{_normalize_wan_base(base_url)}/{(submit_path or self.DEFAULT_SUBMIT_PATH).lstrip('/')}"

        req_headers = {
            "Content-Type": "application/json",
            "Accept": "application/json",
        }
        if api_key:
            req_headers["Authorization"] = f"Bearer {api_key}"
        req_headers.update(headers)

        resolution = str(extra.get("resolution") or extra.get("size") or "720p").lower()
        duration = int(extra.get("duration") or extra.get("duration_s") or extra.get("seconds") or 5)
        ratio = str(extra.get("ratio") or extra.get("aspect_ratio") or "16:9")
        if ratio == "adaptive":
            ratio = "16:9"  # 压测须确定画幅（出片分析按分辨率宽高表），不用自适应

        payload: dict[str, Any] = {
            "model": model,
            "content": [{"type": "text", "text": prompt}],
            "resolution": resolution,
            "duration": duration,
            "ratio": ratio,
        }
        # 允许外部额外字段补充（fps 非万相字段——固定 30fps，不透传）
        for k, v in extra.items():
            if k not in payload and k not in ("size", "duration_s", "seconds", "aspect_ratio", "fps"):
                payload[k] = v

        return SubmitRequestSpec(url=url, headers=req_headers, json_data=payload)

    def parse_submit_response(
        self,
        response_json: dict[str, Any],
        status_code: int,
    ) -> tuple[str | None, str | None]:
        if status_code not in (200, 201, 202):
            return None, f"万相 submit HTTP {status_code}: {response_json}"
        task = response_json.get("task")
        job_id = None
        if isinstance(task, dict):
            job_id = task.get("id") or task.get("task_id")
        job_id = job_id or response_json.get("id") or response_json.get("task_id")
        if not job_id:
            return None, f"No task.id in 万相 submit response: {response_json}"
        return str(job_id), None

    def build_poll_request(
        self,
        base_url: str,
        job_id: str,
        api_key: str | None,
        headers: dict[str, str],
        query_path: str | None = None,
    ) -> PollRequestSpec:
        path = (query_path or self.DEFAULT_POLL_PATH).lstrip("/")
        url = f"{_normalize_wan_base(base_url)}/{path}".replace("{id}", job_id).replace("{task_id}", job_id)

        req_headers = {"Accept": "application/json"}
        if api_key:
            req_headers["Authorization"] = f"Bearer {api_key}"
        req_headers.update(headers)
        return PollRequestSpec(url=url, headers=req_headers)

    def parse_poll_response(
        self,
        response_json: dict[str, Any],
        status_code: int,
    ) -> PollResult:
        task = response_json.get("task") if isinstance(response_json.get("task"), dict) else {}
        job_id = str(task.get("id") or response_json.get("id") or "")
        state = str(task.get("status") or "").strip().lower()

        if state in ("completed", "succeeded", "success"):
            outputs = task.get("outputs")
            video_url = None
            if isinstance(outputs, list):
                video_url = next((u for u in outputs
                                  if isinstance(u, str) and u.startswith("http")), None)
            return PollResult(
                state="SUCCESS",
                job_id=job_id,
                video_url=video_url or _extract_video_url(response_json),
                usage=_extract_usage(response_json),
                raw_data=response_json,
            )
        elif state in ("failed", "error", "cancelled", "canceled", "expired"):
            err = task.get("error") or "万相 task failed"
            if isinstance(err, dict):
                err = err.get("message") or err.get("code") or str(err)
            return PollResult(
                state="FAILED",
                job_id=job_id,
                error_message=str(err),
                raw_data=response_json,
            )
        else:
            # pending / processing
            return PollResult(
                state="WAITING",
                job_id=job_id,
                raw_data=response_json,
            )


class WanDashscopeProtocol(BaseT2VProtocol):
    """万相 wan3.0 百炼官方格式 (/api/v1/services/aigc/video-generation/video-synthesis)
    - 提交端点: POST，请求体 input.prompt + parameters.{resolution, ratio, duration}；
      X-DashScope-Async: enable（官方要求必带，本平台可带可不带，照官方带上）；
      resolution 为大写 P 枚举且不传按 1080P 计费，故始终显式发送
    - 轮询端点: GET /api/v1/tasks/{id}
      output.task_status ∈ PENDING|RUNNING|SUCCEEDED|FAILED|CANCELED|UNKNOWN（大写）；
      UNKNOWN = 任务不存在/已过期（该接口以 200+UNKNOWN 代替 404），按失败终态处理
    """

    name = "wan-dashscope"
    DEFAULT_SUBMIT_PATH = "/api/v1/services/aigc/video-generation/video-synthesis"
    DEFAULT_POLL_PATH = "/api/v1/tasks/{id}"

    def build_submit_request(
        self,
        base_url: str,
        model: str,
        prompt: str,
        extra: dict[str, Any],
        api_key: str | None,
        headers: dict[str, str],
        submit_path: str | None = None,
    ) -> SubmitRequestSpec:
        url = f"{_normalize_wan_base(base_url)}/{(submit_path or self.DEFAULT_SUBMIT_PATH).lstrip('/')}"

        req_headers = {
            "Content-Type": "application/json",
            "Accept": "application/json",
            "X-DashScope-Async": "enable",
        }
        if api_key:
            req_headers["Authorization"] = f"Bearer {api_key}"
        req_headers.update(headers)

        resolution = str(extra.get("resolution") or extra.get("size") or "720p").upper()
        duration = int(extra.get("duration") or extra.get("duration_s") or extra.get("seconds") or 5)
        ratio = str(extra.get("ratio") or extra.get("aspect_ratio") or "16:9")
        if ratio == "adaptive":
            ratio = "16:9"  # 压测须确定画幅，不用自适应

        payload: dict[str, Any] = {
            "model": model,
            "input": {"prompt": prompt},
            "parameters": {
                "resolution": resolution,
                "duration": duration,
                "ratio": ratio,
            },
        }
        for k, v in extra.items():
            if k not in payload and k not in ("size", "duration_s", "seconds", "aspect_ratio", "fps"):
                payload[k] = v

        return SubmitRequestSpec(url=url, headers=req_headers, json_data=payload)

    def parse_submit_response(
        self,
        response_json: dict[str, Any],
        status_code: int,
    ) -> tuple[str | None, str | None]:
        if status_code not in (200, 201, 202):
            return None, f"万相百炼 submit HTTP {status_code}: {response_json}"
        output = response_json.get("output")
        job_id = None
        if isinstance(output, dict):
            job_id = output.get("task_id") or output.get("id")
        job_id = job_id or response_json.get("task_id") or response_json.get("id")
        if not job_id:
            return None, f"No output.task_id in 万相百炼 submit response: {response_json}"
        return str(job_id), None

    def build_poll_request(
        self,
        base_url: str,
        job_id: str,
        api_key: str | None,
        headers: dict[str, str],
        query_path: str | None = None,
    ) -> PollRequestSpec:
        path = (query_path or self.DEFAULT_POLL_PATH).lstrip("/")
        url = f"{_normalize_wan_base(base_url)}/{path}".replace("{id}", job_id).replace("{task_id}", job_id)

        req_headers = {"Accept": "application/json"}
        if api_key:
            req_headers["Authorization"] = f"Bearer {api_key}"
        req_headers.update(headers)
        return PollRequestSpec(url=url, headers=req_headers)

    def parse_poll_response(
        self,
        response_json: dict[str, Any],
        status_code: int,
    ) -> PollResult:
        output = response_json.get("output") if isinstance(response_json.get("output"), dict) else {}
        job_id = str(output.get("task_id") or response_json.get("task_id") or "")
        state = str(output.get("task_status") or "").strip().lower()

        if state in ("succeeded", "success", "completed"):
            return PollResult(
                state="SUCCESS",
                job_id=job_id,
                video_url=output.get("video_url") or _extract_video_url(response_json),
                usage=_extract_usage(response_json),
                raw_data=response_json,
            )
        elif state in ("failed", "error", "canceled", "cancelled", "unknown"):
            parts = [p for p in (str(output.get("code") or ""), str(output.get("message") or "")) if p]
            err = ": ".join(parts) if parts \
                else f"万相百炼 task failed ({output.get('task_status') or 'UNKNOWN'})"
            return PollResult(
                state="FAILED",
                job_id=job_id,
                error_message=str(err),
                raw_data=response_json,
            )
        else:
            # PENDING / RUNNING
            return PollResult(
                state="WAITING",
                job_id=job_id,
                raw_data=response_json,
            )


class SdMaxProtocol(WanProtocol):
    """Seedance 全能参考 /v2 (seedance-max=dreamina 系 / doubao-seedance-max=doubao 系)
    与万相统一格式完全同族（同 /v2 路径族、{"task":{...}} 壳、preparing/completed/
    outputs[]、task.error——全部复用 WanProtocol），仅默认路径落 /v2；
    preparing 态不在成功/失败集合里，自然归入 WAITING 继续轮询。
    """

    name = "seedance-max"
    DEFAULT_SUBMIT_PATH = "/v2/video/generate"
    DEFAULT_POLL_PATH = "/v2/video/tasks/{id}"


# 协议注册表映射
PROTOCOL_REGISTRY: dict[str, type[BaseT2VProtocol]] = {
    "standard_t2v": StandardT2VProtocol,
    "video_generation": StandardT2VProtocol,
    "videos": StandardT2VProtocol,
    "ark": ArkProtocol,
    "volcengine": ArkProtocol,
    "ark-lytokens": ArkLytokensProtocol,
    "lytokens": ArkLytokensProtocol,
    "openai_video": OpenAIVideoProtocol,
    "openai": OpenAIVideoProtocol,
    "minimax": MiniMaxProtocol,
    "qianfan": QianfanProtocol,
    "wan": WanProtocol,
    "wan-dashscope": WanDashscopeProtocol,
    "seedance-max": SdMaxProtocol,
    "doubao-seedance-max": SdMaxProtocol,
}


class ChannelT2VProtocol(BaseT2VProtocol):
    """复用渠道档案；只适配报文，不降低压测参数。"""
    name = "channel"

    def __init__(self, name, profile=None, access_key="", secret_key=""):
        from ..protocol_generation import ChannelProfile
        self.profile = ChannelProfile.resolve(name, profile)
        self.access_key, self.secret_key = access_key, secret_key
        self._last_base = ""

    def build_submit_request(self, base_url, model, prompt, extra, api_key, headers, submit_path=None):
        if submit_path:
            raise ValueError("渠道档案端点请在 protocol_profile 中配置")
        payload = self.profile.payload(model, prompt, extra)
        wire = self.profile.request(base_url, api_key=api_key, headers=headers, payload=payload,
                                    access_key=self.access_key, secret_key=self.secret_key)
        actual_body = json.loads(wire["data"]) if "data" in wire else wire.get("json")
        return SubmitRequestSpec(wire["url"], wire["headers"], actual_body, wire.get("data"), wire.get("method", "POST"))

    def parse_submit_response(self, response_json, status_code):
        result = self.profile.parse(response_json, status_code, submit=True)
        if result.state == "FAILED" or not result.task_id:
            return None, result.error or "提交未返回任务号"
        return result.task_id, None

    def build_poll_request(self, base_url, job_id, api_key, headers, query_path=None):
        if query_path:
            raise ValueError("渠道档案端点请在 protocol_profile 中配置")
        self._last_base = base_url
        wire = self.profile.request(base_url, api_key=api_key, headers=headers, task_id=job_id,
                                    access_key=self.access_key, secret_key=self.secret_key)
        return PollRequestSpec(wire["url"], wire["headers"], wire.get("method", "GET"), wire.get("data"))

    def parse_poll_response(self, response_json, status_code):
        result = self.profile.parse(response_json, status_code)
        if result.video_url and result.video_url.startswith("/") and self._last_base:
            from urllib.parse import urljoin
            result = dataclasses.replace(result, video_url=urljoin(self._last_base.rstrip("/") + "/", result.video_url.lstrip("/")))
        node = response_json.get("task") or response_json.get("data") or response_json
        if not isinstance(node, dict):
            node = response_json
        return PollResult(state=result.state, job_id=result.task_id, video_url=result.video_url,
                          usage=result.usage, error_message=result.error or None, raw_data=response_json,
                          inference_time_s=node.get("inference_time_s"), peak_memory_mb=node.get("peak_memory_mb"))

    def build_download_headers(self, base_url, video_url, api_key, headers):
        if "definition" not in self.profile.spec:
            return super().build_download_headers(base_url, video_url, api_key, headers)
        from ..protocol_plugins import apply_auth
        allowed = clean_download_headers(base_url, video_url, {"Accept": "*/*", **headers})
        if same_origin(base_url, video_url):
            return apply_auth(self.profile.spec["definition"]["auth"],
                {"api_key": api_key, "access_key": self.access_key, "secret_key": self.secret_key},
                "GET", video_url, b"", allowed)
        return allowed


def get_t2v_protocol(name: str, channel_profile: str = "", protocol_profile=None,
                     access_key="", secret_key="") -> BaseT2VProtocol:
    """按名称获取协议适配器实例"""
    clean_name = (name or "standard_t2v").lower().strip()
    if clean_name == "channel":
        return ChannelT2VProtocol(channel_profile, protocol_profile, access_key, secret_key)
    cls = PROTOCOL_REGISTRY.get(clean_name)
    if cls is None:
        raise ValueError(f"未注册的压测协议：{clean_name}")
    return cls()
