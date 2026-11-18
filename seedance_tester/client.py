"""API 适配层：Ark / Ark-lytokens / OpenAI 视频 / Mock 四种客户端 + 冒烟自动适配。

协议类型由 config 的 api.type 显式指定（不自动探测，填错直接报错）：
  ark          → POST {base 去掉 /v1 换 /api/v3}/contents/generations/tasks
  ark-lytokens → 同 ark 路径，但严格字段白名单：不发 fps、不带文本后缀
  openai_video → POST {base}/video/generations（submit_path 含 videos 则用 /videos）
  mock         → 本地合成（demo）

参数双形式携带（ark 与 openai_video 一致）：显式 JSON 字段 + prompt 文本后缀
（--resolution 720p --duration 10 --fps 24，Ark 官方约定）。前者服务读 JSON 的
网关（vshiai），后者兜底"OpenAI 皮、Ark 里子"的中转（token.caih 实测：JSON 参数
字段被丢弃、上游只认文本后缀，JSON-only 请求全按上游默认 5s 出片）；两路值相同不冲突。

冒烟脚本（newapi_smoke.py）可用 detect_client() 自动适配：按候选顺序提交
真实任务探测路径（404 换下一个、不耗额度，命中那条才生成），并提示回填 config。

统一接口：
    client.submit(prompt, params) -> task_id
    client.poll(task_id)          -> {"status": ..., "video_url": ...|None,
                                      "usage": {...}|{}, "raw": ...}
    client.download(url)          -> bytes
usage 为从任务状态回应提取的 token 用量（billing.audit 的输入），网关不报则为空 dict。
"""
from __future__ import annotations

import time
from urllib.parse import urljoin, urlsplit
from dataclasses import dataclass
from typing import Any, Callable, Dict, Optional, Tuple

import requests

from .config import VALID_API_TYPES, Target


class ApiError(RuntimeError):
    def __init__(self, message: str, status: Optional[int] = None, body: str = "",
                 *, code: str = "", category: str = "api_error", stage: str = "",
                 unsupported_scope: str = "", task_status: str = ""):
        super().__init__(message)
        self.status = status
        self.body = body
        self.code = code
        self.category = category
        self.stage = stage
        self.unsupported_scope = unsupported_scope
        self.task_status = task_status


# 只按明确的错误码识别；HTTP 400/403 或任意平台文案都不能证明能力不支持。
_IMAGE_ERROR_CODES = {
    "unsupported_base64": ("api_unsupported", "base64"),
    "base64_not_supported": ("api_unsupported", "base64"),
    "unsupported_data_url": ("api_unsupported", "base64"),
    "unsupported_image_url": ("api_unsupported", "url"),
    "image_input_not_supported": ("api_unsupported", "image"),
    "unsupported_image_input": ("api_unsupported", "image"),
    "invalid_image": ("input_invalid", ""),
    "invalid_image_format": ("input_invalid", ""),
    "inputimagesensitivecontentdetected": ("moderation_rejected", ""),
    "inputtextsensitivecontentdetected": ("moderation_rejected", ""),
    "outputsensitivecontentdetected": ("moderation_rejected", ""),
    "sensitivecontentdetected": ("moderation_rejected", ""),
    "contentpolicyviolation": ("moderation_rejected", ""),
    "content_policy_violation": ("moderation_rejected", ""),
    "moderation_blocked": ("moderation_rejected", ""),
}


def _safe_api_error(status: Optional[int], data: Any, stage: str) -> ApiError:
    """解析内存中的响应，异常只携带白名单错误码，不回显响应或图片载荷。"""
    known = ""

    def scan(value, depth=0):
        nonlocal known
        if known or depth > 5 or not isinstance(value, dict):
            return
        code = value.get("code") or value.get("status_code")
        if isinstance(code, (str, int)) and str(code).lower() in _IMAGE_ERROR_CODES:
            known = str(code).lower()
        for key in ("error", "data", "raw", "task", "base_resp"):
            scan(value.get(key), depth + 1)

    scan(data)
    category, scope = _IMAGE_ERROR_CODES.get(known, ("api_error", ""))
    if status == 401:
        category = "auth_error"
    elif status == 429:
        category = "rate_limited"
    return ApiError(f"接口任务失败（阶段 {stage}，HTTP {status or '-'}）", status,
                    code=known or "unrecognized", category=category, stage=stage,
                    unsupported_scope=scope)


def _response_data(response) -> Any:
    try:
        return response.json()
    except ValueError:
        return {}


def _failure_detail(last: Any) -> str:
    """从轮询终态响应里提取人类可读的失败原因（err_code/err_msg 或 error.message）。

    各渠道字段名不一：千帆是顶层 err_code/err_msg，Ark/OpenAI 风格是 error 对象或
    message；万相统一格式嵌在 task.error，百炼官方格式嵌在 output.code/output.message。
    提取不到返回空串，调用方回退为只报状态。
    """
    raw = last.get("raw") if isinstance(last, dict) else None
    if not isinstance(raw, dict):
        return ""

    def _pick(node: dict) -> tuple[str, str]:
        code = str(node.get("err_code") or node.get("code") or "")
        msg = str(node.get("err_msg") or node.get("message") or "")
        if not msg:
            err = node.get("error")
            if isinstance(err, dict):
                msg = str(err.get("message") or err.get("msg") or "")
            elif isinstance(err, str) and err.strip():
                msg = err.strip()
        return code, msg

    code, msg = _pick(raw)
    if not msg:
        # 嵌套任务对象：task（万相统一格式）、output（百炼官方格式）里才带失败原因
        for key in ("task", "output"):
            node = raw.get(key)
            if isinstance(node, dict):
                code, msg = _pick(node)
                if msg:
                    break
    parts = [p for p in (code, msg) if p]
    return ": ".join(parts)[:300]


def _json_or_raise(response, stage: str, what: str) -> Any:
    """HTTP 200 但响应体不是 JSON 时给出可诊断的报错。

    中转网关在路径不对、后端异常或鉴权失效时常返回 HTML 错误页（HTTP 200 + text/html），
    直接调 r.json() 会抛裸 JSONDecodeError——报错信息里既没有 URL 也没有响应内容，
    排查时完全不知道渠道返回了什么。这里统一转成 ApiError：
    带上 URL、Content-Type 与响应正文前 200 字符（正文含中文，截断按字符而非字节）。
    """
    try:
        return response.json()
    except ValueError:
        ctype = (response.headers.get("content-type") or "").split(";")[0].strip()
        snippet = (response.text or "").strip().replace("\n", " ")[:200]
        raise ApiError(
            f"{what}响应不是 JSON（阶段 {stage}，HTTP {response.status_code}，"
            f"Content-Type: {ctype or '未知'}，POST/GET {response.url}）: {snippet}",
            response.status_code, (response.text or "")[:300], stage=stage)


def _origin(url: str):
    p = urlsplit(url)
    if p.scheme not in ("http", "https") or not p.hostname or p.username or p.password:
        raise ApiError("媒体 URL 无效", category="artifact_error", stage="download")
    return p.scheme, p.hostname.lower(), p.port or (443 if p.scheme == "https" else 80)


def _ark_base(base_url: str) -> str:
    """规整出 Ark 任务路径前缀（…/api/v3）。

    - 已含 /api/v3（Ark 官方直连写法 https://ark.cn-beijing.volces.com/api/v3）→ 原样
      返回，不能追加，否则提交 URL 叠成 /api/v3/api/v3/contents/generations/tasks 而 404；
    - …/v1（New API 网关习惯）→ 换成 …/api/v3；
    - 其余（裸域名）→ 补 /api/v3。
    """
    b = base_url.rstrip("/")
    if b.endswith("/api/v3"):
        return b
    if b.endswith("/v1"):
        return b[: -len("/v1")] + "/api/v3"
    return b + "/api/v3"


def _minimax_base(base_url: str) -> str:
    """规整出 MiniMax 基础路径（去掉末尾 /v2 或 /v1，避免拼接 /v2/video_generation 造成路径叠合）。"""
    b = (base_url or "https://api.minimax.cn").rstrip("/")
    if b.endswith("/v2"):
        return b[: -len("/v2")]
    if b.endswith("/v1"):
        return b[: -len("/v1")]
    return b


def _qianfan_base(base_url: str) -> str:
    """规整出千帆 Fire 系列基础路径（去掉末尾 /v1，避免拼出 /v1/beta/... 叠加）。

    千帆官方地址（https://qianfan.baidubce.com）没有版本段；平台侧会把裸 base
    统一补 /v1（与文本门类口径一致），这里剥掉以保证 {base}/beta/video/... 正确。
    """
    b = (base_url or "https://qianfan.baidubce.com").rstrip("/")
    if b.endswith("/v1"):
        return b[: -len("/v1")]
    return b


def _wan_base(base_url: str) -> str:
    """规整出万相基础路径（去掉末尾 /api/v1、/v1 或 /v2，避免与固定路径叠加）。

    万相两接口（统一格式 /v1/video/generate、百炼官方 /api/v1/...）的版本段固化在
    各自默认路径里，base 统一填裸域名 https://model.service-inference.ai；
    用户误带版本段时先剥掉（/api/v1 必须先于 /v1 判断，否则会被截成 /api）。
    """
    b = (base_url or "https://model.service-inference.ai").rstrip("/")
    for seg in ("/api/v1", "/v1", "/v2"):
        if b.endswith(seg):
            return b[: -len(seg)]
    return b


def _join(base: str, path: str) -> str:
    if path.startswith("http://") or path.startswith("https://"):
        return path
    if not path.startswith("/"):
        path = "/" + path
    return base.rstrip("/") + path


_TOKEN_KEYS = ("prompt_tokens", "completion_tokens", "total_tokens")


def _param_suffix(params: Dict[str, Any]) -> str:
    """把视频参数编码成 Ark 官方约定的 prompt 文本后缀（--resolution 720p …）。

    ark 与 openai_video 两种客户端都带（双形式携参）：某些 OpenAI 风格中转
    （如 token.caih）转发到 Ark 上游时丢弃 JSON 参数字段、只搬 prompt 文本，
    后缀是参数唯一能到达上游的通路。
    """
    parts = []
    res = params.get("resolution")
    if res:
        parts.append(f"--resolution {res}")
    dur = params.get("duration_s")
    if dur:
        parts.append(f"--duration {int(dur)}")
    fps = params.get("fps")
    if fps:
        parts.append(f"--fps {int(fps)}")
    ar = params.get("aspect_ratio")
    if ar:
        parts.append(f"--ratio {ar}")
    return (" " + " ".join(parts)) if parts else ""


def _extract_usage(data: Any) -> Dict[str, Any]:
    """从任务状态回应提取 token 用量（billing.audit 的输入）。

    兼容形状：{usage:{completion_tokens}}（Ark 官方）｜{data:{completion_tokens}}｜
    {data:{data:{completion_tokens}}}（vshiai 双层嵌套）。最多下钻 3 层；
    只认 _TOKEN_KEYS 里的 token 字段，quota 等非 token 字段不取。
    """
    found: Dict[str, Any] = {}

    def _scan(d: Any, depth: int = 0) -> None:
        if found or not isinstance(d, dict) or depth > 3:
            return
        u = d.get("usage")
        if isinstance(u, dict):
            for k in _TOKEN_KEYS:
                if isinstance(u.get(k), (int, float)):
                    found[k] = u[k]
            if found:
                return
        for k in ("completion_tokens", "total_tokens"):
            if isinstance(d.get(k), (int, float)):
                found[k] = d[k]
        if found:
            return
        for key in ("data", "result", "task"):
            _scan(d.get(key), depth + 1)

    _scan(data)
    return found


@dataclass
class SubmitResult:
    task_id: str
    raw: Dict[str, Any]


class BaseClient:
    # 响应头快照的口径：剥 Set-Cookie（响应不应携带可回放凭据）、值截断、限量。
    _HDR_DROP = {"set-cookie"}
    _HDR_VALUE_LIMIT = 256
    _HDR_MAX_COUNT = 50

    def __init__(self, target: Target):
        self.t = target
        self.session = requests.Session()
        if target.api_key:
            self.session.headers.update({"Authorization": f"Bearer {target.api_key}"})
        self.session.headers.update({"Content-Type": "application/json"})
        # 最近一次 HTTP 响应的头快照：single.py 在提交/完成两个节点快照进结果
        # JSON，供渠道对账（trace/请求 ID/限流头）。download 的匿名会话不走这里。
        self.last_resp_headers: Optional[Dict[str, str]] = None
        self.session.hooks["response"] = [self._capture_headers]

    @classmethod
    def sanitize_headers(cls, headers) -> Dict[str, str]:
        """把响应头压成可入 JSON 的紧凑形态（键小写、剥 Set-Cookie、值截断、限量）。"""
        out: Dict[str, str] = {}
        try:
            for k, v in headers.items():
                lk = str(k).lower()
                if lk in cls._HDR_DROP or not str(v):
                    continue
                out[lk] = str(v)[:cls._HDR_VALUE_LIMIT]
                if len(out) >= cls._HDR_MAX_COUNT:
                    break
        except Exception:
            return {}
        return out

    def _capture_headers(self, resp, *args, **kwargs):
        try:
            self.last_resp_headers = self.sanitize_headers(resp.headers)
        except Exception:
            pass
        return resp

    # --- 子类实现 ---
    def submit(self, prompt: str, params: Dict[str, Any]) -> SubmitResult:
        raise NotImplementedError

    def image_input_support(self, transport: str) -> bool:
        """本地协议实现声明，不代表远端渠道已经验证支持。"""
        return False

    def submit_image(self, prompt: str, params: Dict[str, Any], image_url: str) -> SubmitResult:
        raise ApiError("本工具尚未适配此协议的图片输入", category="tool_unsupported",
                       stage="prepare")

    def poll(self, task_id: str) -> Dict[str, Any]:
        raise NotImplementedError

    # --- 公共 ---
    def download(self, url: str) -> bytes:
        # 视频可能位于跨域签名 CDN；绝不先把渠道 Bearer 发给 CDN 再尝试匿名。
        api_origin = _origin(self.t.base_url)
        anonymous = requests.Session()
        anonymous.trust_env = False
        anonymous_only = False
        try:
            for _ in range(6):
                same_origin = _origin(url) == api_origin
                anonymous_only = anonymous_only or not same_origin
                session = self.session if not anonymous_only else anonymous
                r = session.get(url, timeout=self.t.api.timeout_s, stream=True,
                                allow_redirects=False)
                if session is self.session and r.status_code in (401, 403):
                    # 同源签名媒体可能拒绝多余认证头；只回退匿名一次，之后不再带 key。
                    r.close()
                    anonymous_only = True
                    r = anonymous.get(url, timeout=self.t.api.timeout_s, stream=True,
                                      allow_redirects=False)
                if r.status_code in (301, 302, 303, 307, 308):
                    location = r.headers.get("Location", "")
                    r.close()
                    if not location:
                        break
                    url = urljoin(url, location)
                    continue
                try:
                    r.raise_for_status()
                    return r.content
                finally:
                    r.close()
            raise ApiError("媒体下载重定向无效或次数超限", category="artifact_error",
                           stage="download")
        finally:
            anonymous.close()

    def wait_for_video(self, task_id: str,
                       log: Optional[Callable[[str], None]] = None) -> Tuple[str, float, Dict[str, Any]]:
        """轮询直到成功/失败/超时。返回 (video_url, elapsed_s, last_raw)。

        log 给定时每 30s 打一条进度（状态 + 已等时长），避免静默轮询像卡死。
        """
        start = time.time()
        deadline = start + self.t.api.max_wait_s
        last: Dict[str, Any] = {}
        next_log = start + 30
        while time.time() < deadline:
            last = self.poll(task_id)
            status = str(last.get("status", "")).lower()
            if log is not None and time.time() >= next_log:
                log(f"仍在生成… 状态: {status or 'unknown'}（已等 {time.time() - start:.0f}s / "
                    f"上限 {self.t.api.max_wait_s}s）")
                next_log = time.time() + 30
            if status in ("succeeded", "success", "completed", "done", "finished"):
                url = last.get("video_url")
                if not url:
                    raise ApiError("任务成功但未返回视频 URL", stage="poll",
                                   category="artifact_error", task_status="succeeded")
                return url, time.time() - start, last
            if status in ("failed", "error", "cancelled", "canceled", "expired"):
                error = _safe_api_error(None, last, "poll")
                # 失败原因必须透出（千帆 err_code/err_msg、通用 error.message）：
                # 否则平台任务里每个失败用例只剩干巴巴的 "任务失败: failed"，
                # 排障都得手 curl。唯一例外是审核拒绝——detail 可能原样携带被
                # 标记的内容（用户 prompt/图片数据），只报类目不回显。
                detail = "" if error.category == "moderation_rejected" else _failure_detail(last)
                error.args = (f"任务失败: {status}" + (f"（{detail}）" if detail else ""),)
                error.task_status = "failed"
                raise error
            time.sleep(self.t.api.poll_interval_s)
        raise ApiError(f"轮询超时（>{self.t.api.max_wait_s}s）", stage="poll", category="timeout")


class ArkClient(BaseClient):
    """火山方舟 Ark 风格：POST {ark_base}/contents/generations/tasks"""

    def __init__(self, target: Target):
        super().__init__(target)
        self.ark_base = _ark_base(target.base_url)
        self.submit_path = target.api.submit_path or "/contents/generations/tasks"
        self.query_path = target.api.query_path or "/contents/generations/tasks/{id}"

    def submit_url(self) -> str:
        return _join(self.ark_base, self.submit_path)

    def _build_body(self, prompt: str, params: Dict[str, Any]) -> Dict[str, Any]:
        # Ark 官方约定：参数以文本后缀传递（--resolution 1080p --duration 10 --fps 24）。
        # 部分中转网关不解析后缀、只读顶层 JSON 字段，故两路都带（标准 Ark 忽略未知字段）。
        suffix = _param_suffix(params)
        body: Dict[str, Any] = {
            "model": self.t.model,
            "content": [{"type": "text", "text": prompt + suffix}],
        }
        if params.get("resolution"):
            body["resolution"] = params["resolution"]
        if params.get("duration_s"):
            body["duration"] = int(params["duration_s"])
        if params.get("fps"):
            body["fps"] = int(params["fps"])
        if params.get("aspect_ratio"):
            # JSON 顶层 ratio：官方/tokenlio/Lumi 通行字段；标准 ark 忽略未知
            # 字段，双路携参（prompt 后缀 --ratio 同步由 _param_suffix 生成）。
            body["ratio"] = params["aspect_ratio"]
        return body

    def image_input_support(self, transport: str) -> bool:
        return transport in ("url", "base64")

    def _build_image_body(self, prompt: str, params: Dict[str, Any], image_url: str):
        body = self._build_body(prompt, params)
        body["content"].append({"type": "image_url", "image_url": {"url": image_url},
                                "role": "first_frame"})
        return body

    def submit_image(self, prompt: str, params: Dict[str, Any], image_url: str) -> SubmitResult:
        return self._submit_body(self._build_image_body(prompt, params, image_url), safe=True)

    def submit(self, prompt: str, params: Dict[str, Any]) -> SubmitResult:
        return self._submit_body(self._build_body(prompt, params))

    def _submit_body(self, body: Dict[str, Any], safe: bool = False) -> SubmitResult:
        url = self.submit_url()
        options = {"allow_redirects": False} if safe else {}
        r = self.session.post(url, json=body, timeout=self.t.api.timeout_s, **options)
        if r.status_code not in (200, 201, 202):
            if safe:
                raise _safe_api_error(r.status_code, _response_data(r), "submit")
            hint = f"\n{TYPE_HINT}" if r.status_code == 404 else ""
            raise ApiError(f"Ark 提交失败 HTTP {r.status_code}（POST {url}）: {r.text[:200]}{hint}",
                           r.status_code, r.text[:300])
        # safe=True 走图片输入探测，允许"响应体不是 JSON"并转成结构化 ApiError；
        # 普通文生视频提交同样不能裸调 r.json()——网关返回 HTML/空正文时会抛
        # 裸 JSONDecodeError（既无 URL 也无响应内容），与 poll 侧统一用 _json_or_raise。
        data = _response_data(r) if safe else _json_or_raise(r, "submit", "Ark 提交")
        if not isinstance(data, dict):
            raise _safe_api_error(r.status_code, {}, "submit")
        wrapped = data.get("data")
        if safe:
            error = _safe_api_error(r.status_code, data, "submit")
            if error.code != "unrecognized" or any(
                    isinstance(node, dict) and (node.get("error") or node.get("success") is False
                    or str(node.get("status", "")).strip().lower()
                    in ("failed", "error", "rejected", "cancelled", "canceled"))
                    for node in (data, wrapped)):
                raise error  # 即使含任务 ID，明确失败的响应也不能算参数接收成功。
        task_id = data.get("id") or data.get("task_id") or (
            wrapped.get("id") if isinstance(wrapped, dict) else None)
        if safe and not ((isinstance(task_id, str) and task_id.strip())
                         or (type(task_id) is int and task_id > 0)):
            raise _safe_api_error(r.status_code, data, "submit")
        if not task_id:
            if safe:
                raise _safe_api_error(r.status_code, data, "submit")
            raise ApiError(f"Ark 提交响应缺少任务 id: {r.text[:200]}", body=r.text[:300])
        return SubmitResult(task_id=str(task_id), raw=data)

    def poll(self, task_id: str) -> Dict[str, Any]:
        path = self.query_path.format(id=task_id)
        url = _join(self.ark_base, path)
        r = self.session.get(url, timeout=self.t.api.timeout_s)
        if r.status_code != 200:
            raise _safe_api_error(r.status_code, _response_data(r), "poll")
        data = _json_or_raise(r, "poll", "Ark 查询")
        if not isinstance(data, dict):
            raise _safe_api_error(r.status_code, {}, "poll")
        status = data.get("status") or (data.get("data") or {}).get("status") or ""
        video_url = (
            (data.get("content") or {}).get("video_url")
            or (data.get("data") or {}).get("video_url")
            or data.get("video_url")
        )
        return {"status": status, "video_url": video_url,
                "usage": _extract_usage(data), "raw": data}


class ArkLytokensClient(ArkClient):
    """lytokens 的 Ark 兼容入口：仅 JSON 携参，不发送 fps 或追加文本后缀。

    fps 留在调用方参数中作为评估期望值；网关输出帧率仍需实测验证。
    路径、任务 ID、状态、视频 URL 和 usage 解析复用 Ark 客户端。
    默认显式发送 16:9，与评估使用的分辨率宽高表一致。
    """

    def _build_body(self, prompt: str, params: Dict[str, Any]) -> Dict[str, Any]:
        body: Dict[str, Any] = {
            "model": self.t.model,
            "content": [{"type": "text", "text": prompt}],
            "ratio": params.get("aspect_ratio") or "16:9",
        }
        if params.get("resolution"):
            body["resolution"] = params["resolution"]
        if params.get("duration_s"):
            body["duration"] = int(params["duration_s"])
        return body


class OpenAIVideoClient(BaseClient):
    """OpenAI 风格：POST {base}/video/generations 或 {base}/videos，查询 GET 同路径/{id}"""

    def __init__(self, target: Target, variant: str = "video/generations"):
        super().__init__(target)
        self.variant = variant  # "video/generations" 或 "videos"
        self.submit_path = target.api.submit_path or f"/{variant}"
        self.query_path = target.api.query_path or f"/{variant}/{{id}}"

    def submit_url(self) -> str:
        return _join(self.t.base_url, self.submit_path)

    def _build_body(self, prompt: str, params: Dict[str, Any]) -> Dict[str, Any]:
        # Hailuo 系（海螺/Hailuo-2.3，经统一视频端点，实测 2026-11-05 token.caih）：
        # 上游严格校验、时长仅 6/10s、分辨率仅 768p/1080p、无 size/fps/aspect_ratio
        # 字段；文本后缀（--resolution 等）会被当提示词内容生成进画面，必须纯净。
        if _is_hailuo(self.t.model):
            body: Dict[str, Any] = {"model": self.t.model, "prompt": prompt}
            if params.get("resolution"):
                body["resolution"] = _map_hailuo_resolution(params["resolution"])
            body["duration"] = _clamp_hailuo_duration(params.get("duration_s"))
            return body
        # 参数双形式携带：JSON 显式字段（读 JSON 的网关，如 vshiai）+ prompt 文本
        # 后缀（"OpenAI 皮、Ark 里子"的中转——token.caih 实测丢弃 JSON 参数字段、
        # 上游只认后缀；JSON-only 请求全按上游默认 5s 出片）。两路值相同不冲突。
        body = {"model": self.t.model,
                "prompt": prompt + _param_suffix(params)}
        # 尽量以显式字段传参；不同网关字段名不同，多放几个常见键
        if params.get("resolution"):
            body["resolution"] = params["resolution"]
            body["size"] = params["resolution"]
        if params.get("duration_s"):
            body["duration"] = int(params["duration_s"])
        if params.get("fps"):
            body["fps"] = int(params["fps"])
        if params.get("aspect_ratio"):
            body["aspect_ratio"] = params["aspect_ratio"]
        return body

    def image_input_support(self, transport: str) -> bool:
        return transport in ("url", "base64")

    def _build_image_body(self, prompt: str, params: Dict[str, Any], image_url: str) -> Dict[str, Any]:
        body = self._build_body(prompt, params)
        body["image_url"] = image_url
        body["input_reference"] = image_url
        return body

    def submit_image(self, prompt: str, params: Dict[str, Any], image_url: str) -> SubmitResult:
        return self._submit_body(self._build_image_body(prompt, params, image_url), safe=True)

    def submit(self, prompt: str, params: Dict[str, Any]) -> SubmitResult:
        return self._submit_body(self._build_body(prompt, params))

    def _submit_body(self, body: Dict[str, Any], safe: bool = False) -> SubmitResult:
        url = self.submit_url()
        options = {"allow_redirects": False} if safe else {}
        r = self.session.post(url, json=body, timeout=self.t.api.timeout_s, **options)
        if r.status_code not in (200, 201, 202):
            if safe:
                raise _safe_api_error(r.status_code, _response_data(r), "submit")
            hint = f"\n{TYPE_HINT}" if r.status_code == 404 else ""
            raise ApiError(f"OpenAI视频 提交失败 HTTP {r.status_code}（POST {url}）: {r.text[:200]}{hint}",
                           r.status_code, r.text[:300])
        data = _response_data(r) if safe else _json_or_raise(r, "submit", "OpenAI视频 提交")
        if not isinstance(data, dict):
            raise _safe_api_error(r.status_code, {}, "submit")
        wrapped = data.get("data")
        if safe:
            error = _safe_api_error(r.status_code, data, "submit")
            if error.code != "unrecognized" or any(
                    isinstance(node, dict) and (node.get("error") or node.get("success") is False
                    or str(node.get("status", "")).strip().lower()
                    in ("failed", "error", "rejected", "cancelled", "canceled"))
                    for node in (data, wrapped)):
                raise error
        task_id = data.get("id") or data.get("task_id") or (
            wrapped.get("id") if isinstance(wrapped, dict) else None)
        if safe and not ((isinstance(task_id, str) and task_id.strip())
                         or (type(task_id) is int and task_id > 0)):
            raise _safe_api_error(r.status_code, data, "submit")
        if not task_id:
            if safe:
                raise _safe_api_error(r.status_code, data, "submit")
            raise ApiError(f"OpenAI视频 提交响应缺少任务 id: {r.text[:200]}", body=r.text[:300])
        return SubmitResult(task_id=str(task_id), raw=data)

    def poll(self, task_id: str) -> Dict[str, Any]:
        path = self.query_path.format(id=task_id)
        url = _join(self.t.base_url, path)
        r = self.session.get(url, timeout=self.t.api.timeout_s)
        if r.status_code != 200:
            raise ApiError(f"OpenAI视频 查询失败 HTTP {r.status_code}", r.status_code, r.text[:300])
        data = _json_or_raise(r, "poll", "OpenAI视频 查询")
        if not isinstance(data, dict):
            raise ApiError(f"OpenAI视频 查询响应格式无效（HTTP {r.status_code}）",
                           r.status_code, (r.text or "")[:300], stage="poll")
        status = data.get("status") or (data.get("data") or {}).get("status") or ""
        video_url = self._extract_url(data)
        return {"status": status, "video_url": video_url,
                "usage": _extract_usage(data), "raw": data}

    @staticmethod
    def _extract_url(data: Dict[str, Any]) -> Optional[str]:
        def _from_dict(d: Dict[str, Any]) -> Optional[str]:
            for key in ("video_url", "url", "download_url", "result_url"):
                v = d.get(key)
                if isinstance(v, str) and v and (v.startswith("http://") or v.startswith("https://")):
                    return v
            c = d.get("content")
            if isinstance(c, dict):
                u = c.get("url") or c.get("video_url")
                if isinstance(u, str) and u and (u.startswith("http://") or u.startswith("https://")):
                    return u
            t = d.get("task")
            if isinstance(t, dict):
                hit_task = _from_dict(t)
                if hit_task:
                    return hit_task
            return None

        if not isinstance(data, dict):
            return None
        # 顶层直接给
        hit = _from_dict(data)
        if hit:
            return hit
        # 常见包裹：{code, data:{...}}（如 vshiai）及再嵌一层 data/data.content
        d = data.get("data")
        if isinstance(d, dict):
            hit = _from_dict(d)
            if hit:
                return hit
            d2 = d.get("data")
            if isinstance(d2, dict):
                hit = _from_dict(d2) or _from_dict(d2.get("content") or {})
                if hit:
                    return hit
        # content 为 dict 的情况
        c = data.get("content")
        if isinstance(c, dict):
            hit = _from_dict(c)
            if hit:
                return hit
        # OpenAI 风格有时返回 output/content/data 数组
        for arr_key in ("output", "content", "data"):
            arr = data.get(arr_key)
            if isinstance(arr, list):
                for item in arr:
                    if isinstance(item, dict):
                        hit = _from_dict(item)
                        if hit:
                            return hit
        return None


class MockClient(BaseClient):
    """本地合成视频，模拟一个"参水渠道"，用于不花额度验证工具链路。

    通过 target.mock 可配置合成参数（分辨率/时长/帧率/码率），
    默认故意给一个 720p/5s/低码率 的"参水"结果，便于验证评分能抓出来。
    mock.inflate_tokens 可模拟"虚增 token 计费"渠道（如 2.0 = 上报翻倍）。
    """

    def __init__(self, target: Target):
        super().__init__(target)
        self._counter = 0
        self.image_fixtures: Dict[str, bytes] = {}
        self.image_submissions = []

    def image_input_support(self, transport: str) -> bool:
        return transport in ("url", "base64")

    def submit_image(self, prompt: str, params: Dict[str, Any], image_url: str) -> SubmitResult:
        import base64
        from .image_inputs import image_from_bytes
        if image_url.startswith("data:image/"):
            data = base64.b64decode(image_url.split(",", 1)[1], validate=True)
        else:
            data = self.image_fixtures.get(image_url)
        if not data:
            raise ApiError("Mock 未收到有效图片", category="input_invalid", stage="submit")
        image = image_from_bytes(data)
        self.image_submissions.append(image.safe_metadata())
        return self.submit(prompt, params)

    def submit(self, prompt: str, params: Dict[str, Any]) -> SubmitResult:
        self._counter += 1
        return SubmitResult(task_id=f"mock-{int(time.time())}-{self._counter}",
                            raw={"prompt": prompt, "params": params})

    def _fake_usage(self) -> Dict[str, Any]:
        from .billing import expected_tokens
        m = self.t.mock or {}
        base = expected_tokens(m.get("width"), m.get("height"),
                               m.get("fps"), m.get("duration_s"))
        if not base:
            return {}
        factor = float(m.get("inflate_tokens") or 1.0)
        return {"completion_tokens": int(round(base * factor))}

    def poll(self, task_id: str) -> Dict[str, Any]:
        return {"status": "succeeded", "video_url": f"mock://{task_id}",
                "usage": self._fake_usage(), "raw": {}}

    def wait_for_video(self, task_id: str, log=None):
        # 模拟生成时延（很短，避免拖慢 demo）
        time.sleep(0.05)
        return f"mock://{task_id}", 0.05, self.poll(task_id)

    def download(self, url: str) -> bytes:
        from .synth import synthesize_video_bytes
        return synthesize_video_bytes(self.t.mock)


def _is_minimax_max(model: str) -> bool:
    # 排除 MiniMax 品牌前缀自带的 "max"，识别 -Max / _Max 等变体
    m = (model or "").lower().replace("minimax", "").replace("mini-max", "")
    return "max" in m


def _is_hailuo(model: str) -> bool:
    """Hailuo 系（海螺/Hailuo-2.3 等）：分辨率/时长枚举与 H3 系不同。"""
    m = (model or "").lower()
    return "hailuo" in m


def _map_hailuo_resolution(res: Optional[str]) -> str:
    """Hailuo 系官方小写两档：768p / 1080p（实测 768p=1366x768）。"""
    r = str(res or "").strip().lower()
    return "1080p" if r in ("1080p", "1080", "1440p", "2160p", "2k") else "768p"


def _clamp_hailuo_duration(dur: Optional[Any]) -> int:
    """Hailuo 系官方时长仅 6s / 10s 两档（实测错误信息实锤），就近取档（平手取便宜的 6）。"""
    if dur is None:
        return 6
    try:
        v = int(round(float(dur)))
    except (ValueError, TypeError):
        return 6
    return 6 if v < 8 else 10


def _map_minimax_resolution(model: str, res: Optional[str]) -> str:
    """根据 MiniMax 模型规范映射分辨率：
    - Hailuo 系（Hailuo-2.3 等）: 官方小写枚举 768p / 1080p（实测 768p=1366x768）
    - MiniMax-H3: 支持 768P、2K（默认 2K，720p/768p -> 768P）
    - MiniMax-H3-Max: 支持 480P、768P（不支持 2K；默认 768P，480p -> 480P）
    """
    r = str(res or "").strip().lower()
    up = str(res or "").strip().upper()

    if _is_hailuo(model):
        return _map_hailuo_resolution(r)

    is_max = _is_minimax_max(model)
    if is_max:
        if r in ("480p", "480") or up == "480P":
            return "480P"
        return "768P"  # H3-Max 不支持 2K，1080p/2k/720p 等均限制到最高 768P

    # MiniMax-H3
    if r in ("720p", "768p", "768", "480p", "480") or up == "768P":
        return "768P"
    return "2K"


def _clamp_minimax_duration(model: str, dur: Optional[Any]) -> int:
    """Hailuo 系两档 6/10s；MiniMax-H3 时长 4~15s，MiniMax-H3-Max 时长 5~15s。"""
    if _is_hailuo(model):
        return _clamp_hailuo_duration(dur)
    min_s = 5 if _is_minimax_max(model) else 4
    if dur is None:
        return 5
    try:
        val = int(round(float(dur)))
        return max(min_s, min(15, val))
    except (ValueError, TypeError):
        return 5


class MiniMaxClient(BaseClient):
    """MiniMax V2 视频生成客户端：POST {base}/v2/video_generation，查询 GET {base}/v2/query/video_generation/{id}。

    仅支持文生视频（T2V）：纯净 JSON 提示词，无 Ark 文本后缀。
    模型适配：
      - MiniMax-H3: 分辨率 768P / 2K，时长 4~15 秒；
      - MiniMax-H3-Max: 分辨率 480P / 768P（不支持 2K），时长 5~15 秒。
    """

    def __init__(self, target: Target):
        super().__init__(target)
        self.minimax_base = _minimax_base(target.base_url)
        self.submit_path = target.api.submit_path or "/v2/video_generation"
        self.query_path = target.api.query_path or "/v2/query/video_generation/{id}"

    def submit_url(self) -> str:
        return _join(self.minimax_base, self.submit_path)

    def _build_body(self, prompt: str, params: Dict[str, Any]) -> Dict[str, Any]:
        model = self.t.model or "MiniMax-H3"
        resolution = _map_minimax_resolution(model, params.get("resolution"))
        duration = _clamp_minimax_duration(model, params.get("duration_s"))
        ratio = params.get("aspect_ratio") or "16:9"
        if ratio == "adaptive":
            ratio = "16:9"  # MiniMax 纯文本生成不支持 adaptive，须显式指定比例

        body: Dict[str, Any] = {
            "model": model,
            "content": [{"type": "text", "text": prompt}],
            "resolution": resolution,
            "duration": duration,
            "ratio": ratio,
        }
        return body

    def image_input_support(self, transport: str) -> bool:
        return transport in ("url", "base64")

    def _build_image_body(self, prompt: str, params: Dict[str, Any], image_url: str) -> Dict[str, Any]:
        body = self._build_body(prompt, params)
        body["first_frame_image"] = image_url
        return body

    def submit_image(self, prompt: str, params: Dict[str, Any], image_url: str) -> SubmitResult:
        return self._submit_body(self._build_image_body(prompt, params, image_url), safe=True)

    def submit(self, prompt: str, params: Dict[str, Any]) -> SubmitResult:
        return self._submit_body(self._build_body(prompt, params))

    def _submit_body(self, body: Dict[str, Any], safe: bool = False) -> SubmitResult:
        url = self.submit_url()
        options = {"allow_redirects": False} if safe else {}
        r = self.session.post(url, json=body, timeout=self.t.api.timeout_s, **options)
        if r.status_code not in (200, 201, 202):
            if safe:
                raise _safe_api_error(r.status_code, _response_data(r), "submit")
            hint = f"\n{TYPE_HINT}" if r.status_code == 404 else ""
            raise ApiError(f"MiniMax 提交失败 HTTP {r.status_code}（POST {url}）: {r.text[:200]}{hint}",
                           r.status_code, r.text[:300])
        data = _response_data(r) if safe else _json_or_raise(r, "submit", "MiniMax 提交")
        if not isinstance(data, dict):
            raise _safe_api_error(r.status_code, {}, "submit")
        base_resp = data.get("base_resp")
        if safe:
            error = _safe_api_error(r.status_code, data, "submit")
            if isinstance(base_resp, dict) and base_resp.get("status_code", 0) != 0:
                code = base_resp.get("status_code")
                msg = base_resp.get("status_msg") or ""
                if error.code != "unrecognized":
                    raise error
                raise ApiError(f"MiniMax 业务错误 ({code}): {msg}", r.status_code, code=str(code))
            if error.code != "unrecognized" or any(
                    isinstance(node, dict) and (node.get("error") or node.get("success") is False
                    or str(node.get("status", "")).strip().lower()
                    in ("failed", "error", "rejected", "cancelled", "canceled"))
                    for node in (data, data.get("task"))):
                raise error
        elif isinstance(base_resp, dict) and base_resp.get("status_code", 0) != 0:
            code = base_resp.get("status_code")
            msg = base_resp.get("status_msg") or ""
            raise ApiError(f"MiniMax 业务错误 ({code}): {msg}", r.status_code, r.text[:300], code=str(code))
        task_id = data.get("task_id") or data.get("id") or (data.get("task") or {}).get("id")
        if safe and not ((isinstance(task_id, str) and task_id.strip())
                         or (type(task_id) is int and task_id > 0)):
            raise _safe_api_error(r.status_code, data, "submit")
        if not task_id:
            if safe:
                raise _safe_api_error(r.status_code, data, "submit")
            raise ApiError(f"MiniMax 提交响应缺少 task_id: {r.text[:200]}", body=r.text[:300])
        return SubmitResult(task_id=str(task_id), raw=data)

    def poll(self, task_id: str) -> Dict[str, Any]:
        path = self.query_path.format(id=task_id)
        url = _join(self.minimax_base, path)
        r = self.session.get(url, timeout=self.t.api.timeout_s)
        if r.status_code != 200:
            raise _safe_api_error(r.status_code, _response_data(r), "poll")
        try:
            data = r.json()
        except Exception:
            raise ApiError(f"MiniMax 查询响应不是有效 JSON (HTTP {r.status_code}): {r.text[:200]}", r.status_code, r.text[:300])
        task = data.get("task") if isinstance(data.get("task"), dict) else data
        status = (task.get("status") or data.get("status") or "").strip().lower()
        content = task.get("content")
        video_url = (content.get("url") if isinstance(content, dict) else None) or task.get("video_url") or task.get("url")
        if status in ("success", "succeeded", "completed") and not video_url:
            # MiniMax 两段式（实测 2026-11-05 网关 /minimax 前缀）：完成态只回
            # file_id，需再调 files/retrieve（file_id 与**外部**任务号同时携带）
            # 换 OSS 签名直链；检索失败则回 None 让轮询循环重试
            file_id = task.get("file_id") or data.get("file_id")
            if file_id:
                try:
                    u2 = _join(self.minimax_base, "/v1/files/retrieve") + \
                        f"?file_id={file_id}&task_id={task_id}"
                    r2 = self.session.get(u2, timeout=self.t.api.timeout_s)
                    d2 = _response_data(r2)
                    file_node = d2.get("file") if isinstance(d2, dict) and isinstance(d2.get("file"), dict) else {}
                    video_url = file_node.get("download_url")
                    if video_url:
                        data = dict(data, file_retrieve=d2)
                except Exception:  # noqa: BLE001 — 检索失败交给轮询循环重试
                    pass
        usage = _extract_usage(data)
        return {"status": status, "video_url": video_url, "usage": usage, "raw": data}


# --- 客户端构造（协议类型由 config 显式指定，填错直接报错）---

def upstream_task_id_from_raw(raw: Any) -> Optional[str]:
    """从轮询终态响应提取上游厂商官方任务号。

    service-inference 系（wan / seedance-max）在 ``task.metadata.id`` 里透传火山
    ``cgt-`` 号；直连协议（ark/ztuo 等）的 task_id 本身就是上游号，raw 无 metadata
    返回 None。用于质检证据与渠道对账。
    """
    if not isinstance(raw, dict):
        return None
    task = raw.get("task") if isinstance(raw.get("task"), dict) else raw
    meta = task.get("metadata") if isinstance(task.get("metadata"), dict) else None
    if meta and meta.get("id"):
        return str(meta["id"])
    return None


TYPE_HINT = (
    "协议类型/路径可能填错。可选：\n"
    "  api.type: ark           → 火山方舟风格  POST <base>/../api/v3/contents/generations/tasks\n"
    "  api.type: ark-lytokens  → lytokens Ark 兼容（同 Ark 路径，仅 JSON 携参，不发 fps）\n"
    "  api.type: openai_video  → OpenAI 风格   POST <base>/video/generations（或 submit_path: /videos）\n"
    "  api.type: minimax       → MiniMax V2 视频  POST <base>/v2/video_generation\n"
    "  api.type: qianfan       → 百度千帆 Fire 系列（Seedance S2.0）  POST <base>/beta/video/generations/qianfan-video/fireseries\n"
    "  api.type: wan           → 万相 wan3.0 统一格式  POST <base>/v1/video/generate\n"
    "  api.type: wan-dashscope → 万相 wan3.0 百炼官方格式  POST <base>/api/v1/services/aigc/video-generation/video-synthesis\n"
    "  api.type: seedance-max  → Seedance 全能参考 /v2（dreamina 系）  POST <base>/v2/video/generate\n"
    "  api.type: doubao-seedance-max → Seedance 全能参考 /v2（doubao 系，与 seedance-max 同报文）\n"
    "  api.type: mock          → 本地合成演练\n"
    "不确定填什么：python newapi_smoke.py --api-type auto（自动适配并打印应固化的写法）。"
)


class QianfanClient(BaseClient):
    """百度千帆 Fire 系列（Seedance S2.0/S2.0-Fast/S2.0-Mini）客户端。

    异步任务制、Ark 近亲（content 数组 + resolution/duration/ratio），但三处硬差异：
    - 提交: POST {base}/beta/video/generations/qianfan-video/fireseries
      响应 {code, message, data:{task_id, task_status}}，code != 0 为业务失败，
      任务 ID 嵌在 data.task_id（Ark/OpenAI 客户端都解析不到这一层）；
    - 查询: GET 同路径?task_id={id}——query 参数而非路径段；响应扁平：
      status ∈ created|processing|success|failed（顶层），视频在 result.content.video_url；
    - 纯 JSON 携参：千帆是第一方网关不会丢 JSON 字段，**禁止** Ark 文本后缀
      （--resolution 会被当 prompt 正文生成进视频）。
    """

    DEFAULT_PATH = "/beta/video/generations/qianfan-video/fireseries"

    def __init__(self, target: Target):
        super().__init__(target)
        self.qianfan_base = _qianfan_base(target.base_url)
        # submit/query 同一路径；query_path 覆盖时 task_id 仍以 query 参数追加
        self.submit_path = target.api.submit_path or self.DEFAULT_PATH
        self.query_path = target.api.query_path or self.DEFAULT_PATH

    def submit_url(self) -> str:
        return _join(self.qianfan_base, self.submit_path)

    def _build_body(self, prompt: str, params: Dict[str, Any]) -> Dict[str, Any]:
        # 千帆实测（2026-10-13）：text 项不能带 role——文档示例里有 role: user，
        # 但接口报 "role is not supported in text content" 异步失败；role 只在
        # image 项上有意义（role: first_frame 标记首帧位置）。
        body: Dict[str, Any] = {
            "model": self.t.model,
            "content": [{"type": "text", "text": prompt}],
        }
        if params.get("resolution"):
            body["resolution"] = params["resolution"]
        if params.get("duration_s"):
            body["duration"] = int(params["duration_s"])
        if params.get("aspect_ratio"):
            body["ratio"] = params["aspect_ratio"]
        return body

    def image_input_support(self, transport: str) -> bool:
        return transport in ("url", "base64")

    def _build_image_body(self, prompt: str, params: Dict[str, Any], image_url: str) -> Dict[str, Any]:
        body = self._build_body(prompt, params)
        body["content"].append({"type": "image_url", "image_url": {"url": image_url},
                                "role": "first_frame"})
        return body

    def submit_image(self, prompt: str, params: Dict[str, Any], image_url: str) -> SubmitResult:
        return self._submit_body(self._build_image_body(prompt, params, image_url), safe=True)

    def submit(self, prompt: str, params: Dict[str, Any]) -> SubmitResult:
        return self._submit_body(self._build_body(prompt, params))

    def _submit_body(self, body: Dict[str, Any], safe: bool = False) -> SubmitResult:
        url = self.submit_url()
        options = {"allow_redirects": False} if safe else {}
        r = self.session.post(url, json=body, timeout=self.t.api.timeout_s, **options)
        if r.status_code not in (200, 201, 202):
            if safe:
                raise _safe_api_error(r.status_code, _response_data(r), "submit")
            hint = f"\n{TYPE_HINT}" if r.status_code == 404 else ""
            raise ApiError(f"千帆 提交失败 HTTP {r.status_code}（POST {url}）: {r.text[:200]}{hint}",
                           r.status_code, r.text[:300])
        data = _response_data(r) if safe else _json_or_raise(r, "submit", "千帆 提交")
        if not isinstance(data, dict):
            raise _safe_api_error(r.status_code, {}, "submit")
        if safe:
            error = _safe_api_error(r.status_code, data, "submit")
            if error.code != "unrecognized":
                raise error
        code = data.get("code")
        if isinstance(code, int) and code != 0:
            raise ApiError(f"千帆 业务错误 code={code}: {data.get('message') or ''}",
                           r.status_code, body=r.text[:300], code=str(code))
        wrapped = data.get("data")
        task_id = data.get("id") or data.get("task_id")
        if isinstance(wrapped, dict):
            task_id = task_id or wrapped.get("task_id") or wrapped.get("id")
        if safe and not ((isinstance(task_id, str) and task_id.strip())
                         or (type(task_id) is int and task_id > 0)):
            raise _safe_api_error(r.status_code, data, "submit")
        if not task_id:
            if safe:
                raise _safe_api_error(r.status_code, data, "submit")
            raise ApiError(f"千帆 提交响应缺少 task_id: {r.text[:200]}", body=r.text[:300])
        return SubmitResult(task_id=str(task_id), raw=data)

    def poll(self, task_id: str) -> Dict[str, Any]:
        # 查询端点用 query 参数携带任务 ID（文档约定），不做路径段替换
        url = _join(self.qianfan_base, self.query_path)
        sep = "&" if "?" in url else "?"
        r = self.session.get(f"{url}{sep}task_id={task_id}", timeout=self.t.api.timeout_s)
        if r.status_code != 200:
            raise _safe_api_error(r.status_code, _response_data(r), "poll")
        data = _json_or_raise(r, "poll", "千帆 查询")
        if not isinstance(data, dict):
            raise _safe_api_error(r.status_code, {}, "poll")
        status = str(data.get("status") or "").strip().lower()
        result = data.get("result") if isinstance(data.get("result"), dict) else {}
        content = result.get("content") if isinstance(result.get("content"), dict) else {}
        video_url = content.get("video_url") or data.get("video_url")
        return {"status": status, "video_url": video_url,
                "usage": _extract_usage(data), "raw": data}


class WanClient(BaseClient):
    """万相 wan3.0（service-inference 统一 content 数组格式）客户端。

    异步任务制：提交 POST {base}/v1/video/generate 返回 {task:{id,...}}，
    查询 GET {base}/v1/video/tasks/{id}，status ∈ pending|processing|completed|failed
    （小写），完成后从 task.outputs[] 取视频地址（限时约 24h）。
    - resolution 必填（480p/720p/1080p，大小写不敏感），用例未配时兜底 720p；
    - 纯净 content 文本：不发 Ark 文本后缀（--resolution 会被当提示词生成进画面）；
    - 无 fps 字段（固定 30fps），fps 不透传；/v2 变体仅路径不同，用
      api.submit_path=/v2/video/generate + api.query_path=/v2/video/tasks/{id} 覆盖。
    """

    def __init__(self, target: Target):
        super().__init__(target)
        self.wan_base = _wan_base(target.base_url)
        self.submit_path = target.api.submit_path or "/v1/video/generate"
        self.query_path = target.api.query_path or "/v1/video/tasks/{id}"

    def submit_url(self) -> str:
        return _join(self.wan_base, self.submit_path)

    def _build_body(self, prompt: str, params: Dict[str, Any]) -> Dict[str, Any]:
        body: Dict[str, Any] = {
            "model": self.t.model,
            "content": [{"type": "text", "text": prompt}],
            # resolution 为平台必填字段，缺失直接 400 Missing required field
            "resolution": str(params.get("resolution") or "720p").lower(),
        }
        if params.get("duration_s"):
            body["duration"] = int(params["duration_s"])
        if params.get("aspect_ratio"):
            body["ratio"] = params["aspect_ratio"]  # wan 原生支持 adaptive，原样透传
        return body

    def image_input_support(self, transport: str) -> bool:
        return transport in ("url", "base64")

    def _build_image_body(self, prompt: str, params: Dict[str, Any], image_url: str) -> Dict[str, Any]:
        body = self._build_body(prompt, params)
        body["content"].append({"type": "image_url", "image_url": {"url": image_url},
                                "role": "first_frame"})
        return body

    def submit_image(self, prompt: str, params: Dict[str, Any], image_url: str) -> SubmitResult:
        return self._submit_body(self._build_image_body(prompt, params, image_url), safe=True)

    def submit(self, prompt: str, params: Dict[str, Any]) -> SubmitResult:
        return self._submit_body(self._build_body(prompt, params))

    def _submit_body(self, body: Dict[str, Any], safe: bool = False) -> SubmitResult:
        url = self.submit_url()
        options = {"allow_redirects": False} if safe else {}
        r = self.session.post(url, json=body, timeout=self.t.api.timeout_s, **options)
        if r.status_code not in (200, 201, 202):
            if safe:
                raise _safe_api_error(r.status_code, _response_data(r), "submit")
            hint = f"\n{TYPE_HINT}" if r.status_code == 404 else ""
            raise ApiError(f"万相 提交失败 HTTP {r.status_code}（POST {url}）: {r.text[:200]}{hint}",
                           r.status_code, r.text[:300])
        data = _response_data(r) if safe else _json_or_raise(r, "submit", "万相 提交")
        if not isinstance(data, dict):
            raise _safe_api_error(r.status_code, {}, "submit")
        if safe:
            error = _safe_api_error(r.status_code, data, "submit")
            if error.code != "unrecognized":
                raise error
        task = data.get("task") if isinstance(data.get("task"), dict) else {}
        task_id = task.get("id") or task.get("task_id") or data.get("id") or data.get("task_id")
        if safe and not ((isinstance(task_id, str) and task_id.strip())
                         or (type(task_id) is int and task_id > 0)):
            raise _safe_api_error(r.status_code, data, "submit")
        if not task_id:
            if safe:
                raise _safe_api_error(r.status_code, data, "submit")
            raise ApiError(f"万相 提交响应缺少 task.id: {r.text[:200]}", body=r.text[:300])
        return SubmitResult(task_id=str(task_id), raw=data)

    def poll(self, task_id: str) -> Dict[str, Any]:
        path = self.query_path.format(id=task_id)
        url = _join(self.wan_base, path)
        r = self.session.get(url, timeout=self.t.api.timeout_s)
        if r.status_code != 200:
            raise _safe_api_error(r.status_code, _response_data(r), "poll")
        data = _json_or_raise(r, "poll", "万相 查询")
        if not isinstance(data, dict):
            raise _safe_api_error(r.status_code, {}, "poll")
        task = data.get("task") if isinstance(data.get("task"), dict) else {}
        status = str(task.get("status") or "").strip().lower()
        outputs = task.get("outputs")
        video_url = None
        if isinstance(outputs, list):
            video_url = next((u for u in outputs
                              if isinstance(u, str) and u.strip()), None)
        metadata = task.get("metadata") if isinstance(task.get("metadata"), dict) else {}
        meta_output = metadata.get("output") if isinstance(metadata.get("output"), dict) else {}
        video_url = video_url or meta_output.get("video_url")
        return {"status": status, "video_url": video_url,
                "usage": _extract_usage(data), "raw": data}


class WanDashscopeClient(BaseClient):
    """万相 wan3.0（阿里云百炼官方格式）客户端。

    提交 POST {base}/api/v1/services/aigc/video-generation/video-synthesis
    （input.prompt + parameters.*，X-DashScope-Async: enable），
    查询 GET {base}/api/v1/tasks/{id}：output.task_status ∈
    PENDING|RUNNING|SUCCEEDED|FAILED|CANCELED|UNKNOWN（大写）。
    - resolution 为大写 P 枚举（480P/720P/1080P），不传按 1080P 生成并计费，
      故用例未配时显式兜底 720P；
    - UNKNOWN = 任务不存在/已过期（该接口以 200+UNKNOWN 代替 404），按失败终态处理；
    - 纯净 input.prompt：不发 Ark 文本后缀。
    """

    DEFAULT_SUBMIT_PATH = "/api/v1/services/aigc/video-generation/video-synthesis"
    DEFAULT_QUERY_PATH = "/api/v1/tasks/{id}"

    def __init__(self, target: Target):
        super().__init__(target)
        self.wan_base = _wan_base(target.base_url)
        self.submit_path = target.api.submit_path or self.DEFAULT_SUBMIT_PATH
        self.query_path = target.api.query_path or self.DEFAULT_QUERY_PATH
        # 官方要求必带；本平台可带可不带，照官方带上
        self.session.headers.update({"X-DashScope-Async": "enable"})

    def submit_url(self) -> str:
        return _join(self.wan_base, self.submit_path)

    def _build_body(self, prompt: str, params: Dict[str, Any]) -> Dict[str, Any]:
        parameters: Dict[str, Any] = {
            "resolution": str(params.get("resolution") or "720p").upper(),
        }
        if params.get("duration_s"):
            parameters["duration"] = int(params["duration_s"])
        if params.get("aspect_ratio"):
            parameters["ratio"] = params["aspect_ratio"]
        return {
            "model": self.t.model,
            "input": {"prompt": prompt},
            "parameters": parameters,
        }

    def image_input_support(self, transport: str) -> bool:
        return transport in ("url", "base64")

    def _build_image_body(self, prompt: str, params: Dict[str, Any], image_url: str) -> Dict[str, Any]:
        body = self._build_body(prompt, params)
        body["input"]["media"] = [{"type": "first_frame", "url": image_url}]
        return body

    def submit_image(self, prompt: str, params: Dict[str, Any], image_url: str) -> SubmitResult:
        return self._submit_body(self._build_image_body(prompt, params, image_url), safe=True)

    def submit(self, prompt: str, params: Dict[str, Any]) -> SubmitResult:
        return self._submit_body(self._build_body(prompt, params))

    def _submit_body(self, body: Dict[str, Any], safe: bool = False) -> SubmitResult:
        url = self.submit_url()
        options = {"allow_redirects": False} if safe else {}
        r = self.session.post(url, json=body, timeout=self.t.api.timeout_s, **options)
        if r.status_code not in (200, 201, 202):
            if safe:
                raise _safe_api_error(r.status_code, _response_data(r), "submit")
            hint = f"\n{TYPE_HINT}" if r.status_code == 404 else ""
            raise ApiError(f"万相百炼 提交失败 HTTP {r.status_code}（POST {url}）: {r.text[:200]}{hint}",
                           r.status_code, r.text[:300])
        data = _response_data(r) if safe else _json_or_raise(r, "submit", "万相百炼 提交")
        if not isinstance(data, dict):
            raise _safe_api_error(r.status_code, {}, "submit")
        if safe:
            error = _safe_api_error(r.status_code, data, "submit")
            if error.code != "unrecognized":
                raise error
        output = data.get("output") if isinstance(data.get("output"), dict) else {}
        task_id = output.get("task_id") or data.get("task_id") or data.get("id")
        if safe and not ((isinstance(task_id, str) and task_id.strip())
                         or (type(task_id) is int and task_id > 0)):
            raise _safe_api_error(r.status_code, data, "submit")
        if not task_id:
            if safe:
                raise _safe_api_error(r.status_code, data, "submit")
            raise ApiError(f"万相百炼 提交响应缺少 output.task_id: {r.text[:200]}", body=r.text[:300])
        return SubmitResult(task_id=str(task_id), raw=data)

    def poll(self, task_id: str) -> Dict[str, Any]:
        path = self.query_path.format(id=task_id)
        url = _join(self.wan_base, path)
        r = self.session.get(url, timeout=self.t.api.timeout_s)
        if r.status_code != 200:
            raise _safe_api_error(r.status_code, _response_data(r), "poll")
        data = _json_or_raise(r, "poll", "万相百炼 查询")
        if not isinstance(data, dict):
            raise _safe_api_error(r.status_code, {}, "poll")
        output = data.get("output") if isinstance(data.get("output"), dict) else {}
        status = str(output.get("task_status") or "").strip().lower()
        if status == "unknown":
            # 查询不存在/已过期任务该接口回 200+UNKNOWN（与官方一致）；按失败终态
            # 处理，否则 wait_for_video 会把它当进行中空转到超时
            status = "failed"
        return {"status": status, "video_url": output.get("video_url"),
                "usage": _extract_usage(data), "raw": data}


class SdMaxClient(WanClient):
    """Seedance 全能参考 /v2（seedance-max=dreamina 系 / doubao-seedance-max=doubao 系）。

    与万相统一格式**完全同族**（同一 /v2/video/generate + /v2/video/tasks/{id}、
    {"task": {...}} 壳、preparing/completed/outputs[]/task.error——全部复用 WanClient），
    仅默认路径落到 /v2：模型填 dreamina-seedance-*-max 或 doubao-seedance-*-max 系
    （以 Key 的 GET /v1/models 实际返回为准，部分套餐不带 -max 后缀）。
    """

    def __init__(self, target: Target):
        super().__init__(target)
        if not target.api.submit_path:
            self.submit_path = "/v2/video/generate"
        if not target.api.query_path:
            self.query_path = "/v2/video/tasks/{id}"


def make_client(target: Target) -> BaseClient:
    """按 target.api.type 构造客户端。type 必填，取值见 config.VALID_API_TYPES。"""
    t = (target.api.type or "").strip().lower()
    if t == "ark":
        return ArkClient(target)
    if t == "ark-lytokens":
        return ArkLytokensClient(target)
    if t in ("openai_video", "openai-video", "openai"):
        # submit_path 含 videos 则用 /videos 变体，默认 /video/generations
        v = "videos" if "videos" in (target.api.submit_path or "") else "video/generations"
        return OpenAIVideoClient(target, v)
    if t in ("minimax", "minimax_video", "minimax-video", "minimax-h3"):
        return MiniMaxClient(target)
    if t == "qianfan":
        return QianfanClient(target)
    if t == "wan":
        return WanClient(target)
    if t == "wan-dashscope":
        return WanDashscopeClient(target)
    if t in ("seedance-max", "doubao-seedance-max"):
        return SdMaxClient(target)
    if t == "mock":
        return MockClient(target)
    raise ValueError(
        f"api.type 填写无效: {target.api.type!r}。必须为 {' | '.join(VALID_API_TYPES)}。\n{TYPE_HINT}"
    )


# --- 冒烟自动适配（仅 newapi_smoke.py 使用；全量质检仍要求 config 显式固化 type）---

def _candidate_specs():
    """候选协议与尝试顺序：OpenAI 风格在前（New API 网关以 OpenAI 兼容为主）。

    ark-lytokens 只允许显式选择，避免自动探测时静默移除其他渠道的 fps 参数。
    """
    return [
        ("openai_video", "video/generations"),
        ("openai_video", "videos"),
        ("ark", ""),
        ("minimax", ""),
    ]


def detect_client(target: Target, prompt: str, params: Dict[str, Any],
                  log=None, skip_urls=()) -> Tuple[str, str, BaseClient, SubmitResult]:
    """按候选顺序提交真实任务自动适配协议。

    404 → 换下一个候选（路径不存在，不耗额度）；其余错误（401/400/超时）
    直接抛出——说明路径存在但请求被拒，需人工看响应。
    全程至多一次真实生成（命中那条提交）。

    返回 (hit_type, hit_submit_path, client, submit_result)，
    其中 hit_type/hit_submit_path 即应回填 config 的 api.type/submit_path。
    """
    skip = set(skip_urls)
    saved_sp = target.api.submit_path
    target.api.submit_path = ""  # 自动适配一律用各候选默认路径
    try:
        for ctype, variant in _candidate_specs():
            if ctype == "ark":
                client = ArkClient(target)
            elif ctype == "minimax":
                client = MiniMaxClient(target)
            else:
                client = OpenAIVideoClient(target, variant)
            url = client.submit_url()
            if url in skip:
                continue
            if log:
                log(f"自动适配: 尝试 {ctype} → POST {client.submit_url()} …")
            try:
                sub = client.submit(prompt, params)
            except ApiError as e:
                if e.status == 404:
                    if log:
                        log("  → 404，换下一个候选")
                    continue
                raise
            if log:
                log("  → 命中 ✅")
            return ctype, client.submit_path, client, sub
    finally:
        target.api.submit_path = saved_sp
    raise ApiError(
        "自动适配失败：所有候选协议路径均 404。请检查 base_url 是否正确、"
        f"该网关是否提供视频生成（base_url={target.base_url}）。\n{TYPE_HINT}", 404
    )
