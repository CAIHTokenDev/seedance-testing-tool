"""视频大模型轻量 Mock 服务端 (Mock Server for T2V & VLM & Multi-Protocols)

用于离线开发、自测验证与全协议功能演练，无需真实连接百万 GPU 集群：
- 同时提供：
  1. /v1/videos (SGLang / OpenAI 兼容文生视频异步任务提交与轮询)
  2. /api/v3/contents/generations/tasks (火山引擎方舟 Ark 及 Lytokens 白名单网关)
  3. /video/generations 与 /v1/video/generations (OpenAI 视频规范变体)
  4. /v2/video_generation 与 /v2/query/video_generation/{id} (MiniMax V2 规范)
  5. /media/{file_name} 与 /v1/videos/{id}/content (视频媒体流安全下载)
  6. /v1/chat/completions (多模态视频理解 SSE 流式对话)
- 可自定义延迟、TTFT、ITL、显存峰值及 Token 计费模拟。
"""

from __future__ import annotations

import argparse
import asyncio
import json
import time
import uuid
from typing import Any
from aiohttp import web


class MockServerState:
    def __init__(self, t2v_duration: float = 1.5, vlm_ttft: float = 0.15, vlm_itl: float = 0.02):
        self.t2v_duration = t2v_duration
        self.vlm_ttft = vlm_ttft
        self.vlm_itl = vlm_itl
        self.jobs: dict[str, dict[str, Any]] = {}


# =========================================================================
# 1. Standard T2V 路由 (/v1/videos)
# =========================================================================

async def handle_submit_video(request: web.Request) -> web.Response:
    """POST /v1/videos 提交文生视频任务"""
    state: MockServerState = request.app["state"]
    try:
        body = await request.json()
    except Exception:
        body = {}

    job_id = f"video_{uuid.uuid4().hex[:12]}"
    prompt = body.get("prompt", "default prompt")
    model = body.get("model", "Wan2.1")
    size = body.get("size", "1280x720")
    seconds = body.get("seconds", 4)

    state.jobs[job_id] = {
        "id": job_id,
        "model": model,
        "prompt": prompt,
        "size": size,
        "seconds": seconds,
        "status": "processing",
        "create_time": time.time(),
        "duration": state.t2v_duration,
        "protocol": "standard_t2v",
    }

    return web.json_response({
        "id": job_id,
        "status": "pending",
        "created_at": int(time.time()),
    }, status=200)


async def handle_poll_video(request: web.Request) -> web.Response:
    """GET /v1/videos/{id} 轮询文生视频任务状态"""
    state: MockServerState = request.app["state"]
    job_id = request.match_info.get("job_id", "")
    job = state.jobs.get(job_id)

    if not job:
        return web.json_response({"error": "Job not found"}, status=404)

    elapsed = time.time() - job["create_time"]
    if elapsed < job["duration"]:
        return web.json_response({
            "id": job_id,
            "status": "processing",
            "progress": min(95, int((elapsed / job["duration"]) * 100)),
        })

    # 已完成
    return web.json_response({
        "id": job_id,
        "status": "completed",
        "progress": 100,
        "inference_time_s": round(job["duration"] * 0.95, 2),
        "peak_memory_mb": 24576.0,
        "url": f"http://{request.host}/v1/videos/{job_id}/content",
    })


# =========================================================================
# 2. 火山方舟 (Ark) 及 Lytokens 白名单路由
# =========================================================================

async def handle_ark_submit(request: web.Request) -> web.Response:
    """POST /api/v3/contents/generations/tasks 提交火山方舟视频生成任务"""
    state: MockServerState = request.app["state"]
    try:
        body = await request.json()
    except Exception:
        body = {}

    model = body.get("model", "doubao-seedance-2-0")
    # Lytokens 严格白名单防御性校验模拟：
    # 如果请求带有 lytokens 渠道标识或 model 包含 lytokens，且传入了顶层 fps 字段，则拒绝报 400
    is_lytokens = "lytokens" in model.lower() or request.headers.get("X-Channel") == "lytokens"
    if is_lytokens and "fps" in body:
        return web.json_response({
            "code": "video_parameter_not_supported",
            "message": "Parameter 'fps' is strictly prohibited on lytokens gateway!",
        }, status=400)

    job_id = f"ark_task_{uuid.uuid4().hex[:12]}"
    state.jobs[job_id] = {
        "id": job_id,
        "model": model,
        "status": "processing",
        "create_time": time.time(),
        "duration": state.t2v_duration,
        "protocol": "ark",
        "resolution": body.get("resolution", "720p"),
        "duration_s": body.get("duration", 5),
    }

    return web.json_response({
        "id": job_id,
        "status": "processing",
        "created_at": int(time.time()),
    }, status=200)


async def handle_ark_poll(request: web.Request) -> web.Response:
    """GET /api/v3/contents/generations/tasks/{job_id} 轮询火山方舟任务状态"""
    state: MockServerState = request.app["state"]
    job_id = request.match_info.get("job_id", "")
    job = state.jobs.get(job_id)

    if not job:
        return web.json_response({"error": "Task not found"}, status=404)

    elapsed = time.time() - job["create_time"]
    if elapsed < job["duration"]:
        return web.json_response({
            "id": job_id,
            "status": "processing",
        })

    # 已完成，返回 Seedance 标准计费 Token (以 1280x720 / 24fps / 5s 约 108,900 tokens 模拟)
    return web.json_response({
        "id": job_id,
        "status": "succeeded",
        "inference_time_s": round(job["duration"] * 0.92, 2),
        "peak_memory_mb": 26800.0,
        "content": {
            "video_url": f"http://{request.host}/media/{job_id}.mp4"
        },
        "usage": {
            "completion_tokens": 108900,
            "total_tokens": 108900,
        }
    })


# =========================================================================
# 3. OpenAI 视频规范路由 (/video/generations)
# =========================================================================

async def handle_openai_video_submit(request: web.Request) -> web.Response:
    """POST /video/generations 提交 OpenAI 格式视频任务"""
    state: MockServerState = request.app["state"]
    try:
        body = await request.json()
    except Exception:
        body = {}

    job_id = f"oai_vid_{uuid.uuid4().hex[:12]}"
    state.jobs[job_id] = {
        "id": job_id,
        "model": body.get("model", "seedance-oai"),
        "status": "processing",
        "create_time": time.time(),
        "duration": state.t2v_duration,
        "protocol": "openai_video",
    }

    return web.json_response({
        "id": job_id,
        "status": "processing",
        "created": int(time.time()),
    }, status=200)


async def handle_openai_video_poll(request: web.Request) -> web.Response:
    """GET /video/generations/{job_id} 轮询 OpenAI 格式视频任务"""
    state: MockServerState = request.app["state"]
    job_id = request.match_info.get("job_id", "")
    job = state.jobs.get(job_id)

    if not job:
        return web.json_response({"error": "Video not found"}, status=404)

    elapsed = time.time() - job["create_time"]
    if elapsed < job["duration"]:
        return web.json_response({
            "id": job_id,
            "status": "processing",
        })

    return web.json_response({
        "id": job_id,
        "status": "succeeded",
        "inference_time_s": round(job["duration"] * 0.9, 2),
        "data": [
            {"url": f"http://{request.host}/media/{job_id}.mp4"}
        ],
        "usage": {
            "completion_tokens": 108900,
            "total_tokens": 108900,
        }
    })


# =========================================================================
# 4. MiniMax V2 视频路由 (/v2/video_generation)
# =========================================================================

async def handle_minimax_submit(request: web.Request) -> web.Response:
    """POST /v2/video_generation 提交 MiniMax 视频生成任务"""
    state: MockServerState = request.app["state"]
    try:
        body = await request.json()
    except Exception:
        body = {}

    job_id = f"minimax_task_{uuid.uuid4().hex[:12]}"
    state.jobs[job_id] = {
        "id": job_id,
        "model": body.get("model", "MiniMax-H3"),
        "status": "processing",
        "create_time": time.time(),
        "duration": state.t2v_duration,
        "protocol": "minimax",
    }

    return web.json_response({
        "base_resp": {
            "status_code": 0,
            "status_msg": "success"
        },
        "task_id": job_id
    }, status=200)


async def handle_minimax_poll(request: web.Request) -> web.Response:
    """GET /v2/query/video_generation/{job_id} 轮询 MiniMax 视频生成任务"""
    state: MockServerState = request.app["state"]
    job_id = request.match_info.get("job_id", "")
    job = state.jobs.get(job_id)

    if not job:
        return web.json_response({
            "base_resp": {"status_code": 1001, "status_msg": "task not found"}
        }, status=200)

    elapsed = time.time() - job["create_time"]
    if elapsed < job["duration"]:
        return web.json_response({
            "base_resp": {"status_code": 0, "status_msg": "success"},
            "task": {
                "status": "Processing"
            }
        })

    return web.json_response({
        "base_resp": {"status_code": 0, "status_msg": "success"},
        "task_id": job_id,
        "task": {
            "status": "Success",
            "content": {
                "url": f"http://{request.host}/media/{job_id}.mp4"
            }
        },
        "usage": {
            "total_tokens": 90000
        }
    })


# =========================================================================
# 5. 视频二进制流与下载路由
# =========================================================================

async def handle_video_content(request: web.Request) -> web.Response:
    """GET /media/{file_name} 或 /v1/videos/{id}/content 下载视频数据"""
    # 构造合法的模拟 MP4 二进制头 + 数据体
    mock_bytes = b"\x00\x00\x00\x18ftypmp42\x00\x00\x00\x00isommp42" + b"\x00" * 2048
    return web.Response(body=mock_bytes, content_type="video/mp4")


# =========================================================================
# 6. 多模态视频理解 (VLM) 流式问答
# =========================================================================

async def handle_chat_completions(request: web.Request) -> web.StreamResponse:
    """POST /v1/chat/completions 多模态流式问答"""
    state: MockServerState = request.app["state"]
    try:
        body = await request.json()
    except Exception:
        body = {}

    is_stream = bool(body.get("stream", True))
    model = body.get("model", "Qwen2-VL")

    if not is_stream:
        await asyncio.sleep(state.vlm_ttft + state.vlm_itl * 10)
        return web.json_response({
            "id": f"chatcmpl_{uuid.uuid4().hex[:8]}",
            "object": "chat.completion",
            "created": int(time.time()),
            "model": model,
            "choices": [{
                "index": 0,
                "message": {"role": "assistant", "content": "This is a detailed description of the synthesized video scenes and moving patterns."},
                "finish_reason": "stop"
            }],
            "usage": {"prompt_tokens": 1500, "completion_tokens": 18, "total_tokens": 1518}
        })

    # SSE 流式返回
    response = web.StreamResponse(
        status=200,
        reason="OK",
        headers={
            "Content-Type": "text/event-stream",
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
        }
    )
    await response.prepare(request)

    # 1. 模拟 Prefill 视觉编码耗时 (TTFT)
    await asyncio.sleep(state.vlm_ttft)

    tokens = [
        "The ", "video ", "shows ", "a ", "clear ", "pattern ",
        "of ", "geometric ", "shapes ", "moving ", "across ", "the ",
        "canvas ", "with ", "consistent ", "speed ", "and ", "direction."
    ]

    # 2. 首 Token
    first_chunk = {
        "id": f"chatcmpl_{uuid.uuid4().hex[:8]}",
        "object": "chat.completion.chunk",
        "created": int(time.time()),
        "model": model,
        "choices": [{"index": 0, "delta": {"role": "assistant", "content": tokens[0]}, "finish_reason": None}]
    }
    await response.write(f"data: {json.dumps(first_chunk)}\n\n".encode("utf-8"))

    # 3. 逐 Token 流式吐出 (模拟 ITL)
    for tok in tokens[1:]:
        await asyncio.sleep(state.vlm_itl)
        chunk = {
            "id": f"chatcmpl_{uuid.uuid4().hex[:8]}",
            "object": "chat.completion.chunk",
            "created": int(time.time()),
            "model": model,
            "choices": [{"index": 0, "delta": {"content": tok}, "finish_reason": None}]
        }
        await response.write(f"data: {json.dumps(chunk)}\n\n".encode("utf-8"))

    # 结束标志
    await response.write(b"data: [DONE]\n\n")
    return response


def create_mock_app(t2v_duration: float = 1.5, vlm_ttft: float = 0.15, vlm_itl: float = 0.02) -> web.Application:
    """构建多协议一体化 Mock 路由应用"""
    app = web.Application()
    app["state"] = MockServerState(t2v_duration=t2v_duration, vlm_ttft=vlm_ttft, vlm_itl=vlm_itl)

    # 1. 原生 Standard T2V 路由
    app.router.add_post("/v1/videos", handle_submit_video)
    app.router.add_post("/videos", handle_submit_video)
    app.router.add_get("/v1/videos/{job_id}", handle_poll_video)
    app.router.add_get("/videos/{job_id}", handle_poll_video)
    app.router.add_get("/v1/videos/{job_id}/content", handle_video_content)

    # 2. 火山方舟 (Ark) 及 Lytokens 路由
    app.router.add_post("/api/v3/contents/generations/tasks", handle_ark_submit)
    app.router.add_get("/api/v3/contents/generations/tasks/{job_id}", handle_ark_poll)

    # 3. OpenAI 视频规范路由
    app.router.add_post("/video/generations", handle_openai_video_submit)
    app.router.add_post("/v1/video/generations", handle_openai_video_submit)
    app.router.add_get("/video/generations/{job_id}", handle_openai_video_poll)
    app.router.add_get("/v1/video/generations/{job_id}", handle_openai_video_poll)

    # 4. MiniMax V2 视频路由
    app.router.add_post("/v2/video_generation", handle_minimax_submit)
    app.router.add_get("/v2/query/video_generation/{job_id}", handle_minimax_poll)

    # 5. 媒体文件下载
    app.router.add_get("/media/{file_name}", handle_video_content)

    # 6. 多模态视频理解 (VLM) 路由
    app.router.add_post("/v1/chat/completions", handle_chat_completions)
    app.router.add_post("/chat/completions", handle_chat_completions)

    return app


def run_mock_server(host: str = "127.0.0.1", port: int = 8000, t2v_duration: float = 1.5, vlm_ttft: float = 0.15, vlm_itl: float = 0.02) -> None:
    """启动 Mock 服务"""
    app = create_mock_app(t2v_duration, vlm_ttft, vlm_itl)
    print(f"🎬 视频大模型多协议 Mock 服务已启动在 http://{host}:{port}")
    print(f"   • SGLang / OpenAI 路由: POST http://{host}:{port}/v1/videos")
    print(f"   • 火山方舟 (Ark) 路由: POST http://{host}:{port}/api/v3/contents/generations/tasks")
    print(f"   • OpenAI 视频规范路由: POST http://{host}:{port}/video/generations")
    print(f"   • MiniMax V2 视频路由: POST http://{host}:{port}/v2/video_generation")
    print(f"   • 视频理解 (VLM) 路由: POST http://{host}:{port}/v1/chat/completions")
    web.run_app(app, host=host, port=port, print=None)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="视频大模型多协议一体化 Mock 服务端")
    parser.add_argument("--host", type=str, default="127.0.0.1", help="绑定主机地址")
    parser.add_argument("--port", type=int, default=8000, help="监听端口 (默认 8000)")
    parser.add_argument("--t2v-duration", type=float, default=1.5, help="模拟文生视频生成耗时（秒）")
    parser.add_argument("--vlm-ttft", type=float, default=0.15, help="模拟多模态首字延迟（秒）")
    parser.add_argument("--vlm-itl", type=float, default=0.02, help="模拟多模态字间延迟（秒）")
    args = parser.parse_args()

    run_mock_server(args.host, args.port, args.t2v_duration, args.vlm_ttft, args.vlm_itl)
