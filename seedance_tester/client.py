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
from dataclasses import dataclass
from typing import Any, Callable, Dict, Optional, Tuple

import requests

from .config import Target


class ApiError(RuntimeError):
    def __init__(self, message: str, status: Optional[int] = None, body: str = ""):
        super().__init__(message)
        self.status = status
        self.body = body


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
        for key in ("data", "result"):
            _scan(d.get(key), depth + 1)

    _scan(data)
    return found


@dataclass
class SubmitResult:
    task_id: str
    raw: Dict[str, Any]


class BaseClient:
    def __init__(self, target: Target):
        self.t = target
        self.session = requests.Session()
        if target.api_key:
            self.session.headers.update({"Authorization": f"Bearer {target.api_key}"})
        self.session.headers.update({"Content-Type": "application/json"})

    # --- 子类实现 ---
    def submit(self, prompt: str, params: Dict[str, Any]) -> SubmitResult:
        raise NotImplementedError

    def poll(self, task_id: str) -> Dict[str, Any]:
        raise NotImplementedError

    # --- 公共 ---
    def download(self, url: str) -> bytes:
        r = self.session.get(url, timeout=self.t.api.timeout_s, stream=True)
        if r.status_code != 200:
            # 某些签名 URL 不需要鉴权头，重试一次不带自定义头
            r = requests.get(url, timeout=self.t.api.timeout_s, stream=True)
        r.raise_for_status()
        return r.content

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
                    raise ApiError("任务成功但未返回视频 URL", body=str(last)[:300])
                return url, time.time() - start, last
            if status in ("failed", "error", "cancelled", "canceled"):
                raise ApiError(f"任务失败: {status}", body=str(last)[:300])
            time.sleep(self.t.api.poll_interval_s)
        raise ApiError(f"轮询超时（>{self.t.api.max_wait_s}s）", body=str(last)[:300])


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
        return body

    def submit(self, prompt: str, params: Dict[str, Any]) -> SubmitResult:
        url = self.submit_url()
        r = self.session.post(url, json=self._build_body(prompt, params),
                              timeout=self.t.api.timeout_s)
        if r.status_code not in (200, 201, 202):
            hint = f"\n{TYPE_HINT}" if r.status_code == 404 else ""
            raise ApiError(f"Ark 提交失败 HTTP {r.status_code}（POST {url}）: {r.text[:200]}{hint}",
                           r.status_code, r.text[:300])
        data = r.json()
        task_id = data.get("id") or data.get("task_id") or (data.get("data") or {}).get("id")
        if not task_id:
            raise ApiError(f"Ark 提交响应缺少任务 id: {r.text[:200]}", body=r.text[:300])
        return SubmitResult(task_id=str(task_id), raw=data)

    def poll(self, task_id: str) -> Dict[str, Any]:
        path = self.query_path.format(id=task_id)
        url = _join(self.ark_base, path)
        r = self.session.get(url, timeout=self.t.api.timeout_s)
        if r.status_code != 200:
            raise ApiError(f"Ark 查询失败 HTTP {r.status_code}", r.status_code, r.text[:300])
        data = r.json()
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

    def submit(self, prompt: str, params: Dict[str, Any]) -> SubmitResult:
        url = self.submit_url()
        # 参数双形式携带：JSON 显式字段（读 JSON 的网关，如 vshiai）+ prompt 文本
        # 后缀（"OpenAI 皮、Ark 里子"的中转——token.caih 实测丢弃 JSON 参数字段、
        # 上游只认后缀；JSON-only 请求全按上游默认 5s 出片）。两路值相同不冲突。
        body: Dict[str, Any] = {"model": self.t.model,
                                "prompt": prompt + _param_suffix(params)}
        # 尽量以显式字段传参；不同网关字段名不同，多放几个常见键
        if params.get("resolution"):
            body["resolution"] = params["resolution"]
            body["size"] = params["resolution"]
        if params.get("duration_s"):
            body["duration"] = int(params["duration_s"])
            body["duration_s"] = int(params["duration_s"])
        if params.get("fps"):
            body["fps"] = int(params["fps"])
        if params.get("aspect_ratio"):
            body["aspect_ratio"] = params["aspect_ratio"]
        r = self.session.post(url, json=body, timeout=self.t.api.timeout_s)
        if r.status_code not in (200, 201, 202):
            hint = f"\n{TYPE_HINT}" if r.status_code == 404 else ""
            raise ApiError(f"OpenAI视频 提交失败 HTTP {r.status_code}（POST {url}）: {r.text[:200]}{hint}",
                           r.status_code, r.text[:300])
        data = r.json()
        task_id = data.get("id") or data.get("task_id") or (data.get("data") or {}).get("id")
        if not task_id:
            raise ApiError(f"OpenAI视频 提交响应缺少任务 id: {r.text[:200]}", body=r.text[:300])
        return SubmitResult(task_id=str(task_id), raw=data)

    def poll(self, task_id: str) -> Dict[str, Any]:
        path = self.query_path.format(id=task_id)
        url = _join(self.t.base_url, path)
        r = self.session.get(url, timeout=self.t.api.timeout_s)
        if r.status_code != 200:
            raise ApiError(f"OpenAI视频 查询失败 HTTP {r.status_code}", r.status_code, r.text[:300])
        data = r.json()
        status = data.get("status") or (data.get("data") or {}).get("status") or ""
        video_url = self._extract_url(data)
        return {"status": status, "video_url": video_url,
                "usage": _extract_usage(data), "raw": data}

    @staticmethod
    def _extract_url(data: Dict[str, Any]) -> Optional[str]:
        def _from_dict(d: Dict[str, Any]) -> Optional[str]:
            for key in ("video_url", "url", "download_url", "result_url"):
                v = d.get(key)
                if isinstance(v, str) and v:
                    return v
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


# --- 客户端构造（协议类型由 config 显式指定，填错直接报错）---

TYPE_HINT = (
    "协议类型/路径可能填错。可选：\n"
    "  api.type: ark           → 火山方舟风格  POST <base>/../api/v3/contents/generations/tasks\n"
    "  api.type: ark-lytokens  → lytokens Ark 兼容（同 Ark 路径，仅 JSON 携参，不发 fps）\n"
    "  api.type: openai_video  → OpenAI 风格   POST <base>/video/generations（或 submit_path: /videos）\n"
    "  api.type: mock          → 本地合成演练\n"
    "不确定填什么：python newapi_smoke.py --api-type auto（自动适配并打印应固化的写法）。"
)


def make_client(target: Target) -> BaseClient:
    """按 target.api.type 构造客户端。type 必填：ark | ark-lytokens | openai_video | mock。"""
    t = (target.api.type or "").strip().lower()
    if t == "ark":
        return ArkClient(target)
    if t == "ark-lytokens":
        return ArkLytokensClient(target)
    if t in ("openai_video", "openai-video", "openai"):
        # submit_path 含 videos 则用 /videos 变体，默认 /video/generations
        v = "videos" if "videos" in (target.api.submit_path or "") else "video/generations"
        return OpenAIVideoClient(target, v)
    if t == "mock":
        return MockClient(target)
    raise ValueError(
        f"api.type 填写无效: {target.api.type!r}。必须为 ark | ark-lytokens | openai_video | mock。\n{TYPE_HINT}"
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
            client = ArkClient(target) if ctype == "ark" else OpenAIVideoClient(target, variant)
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
