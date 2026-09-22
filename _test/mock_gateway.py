"""本地 mock 网关：模拟 New API 三套视频路由，用于离线验证冒烟脚本/客户端。

用法：python _test/mock_gateway.py [port]
  - 默认模式：Ark 路径可用（detect_client 应命中 ark）
  - 环境变量 MOCK_MODE=lytokens：Ark 路径，仅接受 JSON 参数，不接受 fps/文本后缀；
    任务状态 queued → processing → succeeded，返回 video_task_* 平台 ID。
  - 环境变量 MOCK_MODE=openai：Ark 404，/v1/video/generations 可用
  - 环境变量 MOCK_MODE=videos：Ark 与 video/generations 404，/v1/videos 可用
  - 环境变量 MOCK_MODE=cap720：Ark 路径可用但只收 720p（400 invalid_resolution，
    模拟只读 JSON 字段、不解析文本后缀的中转网关），出片为 1280×720
  - 环境变量 MOCK_MODE=suffix：/v1/video/generations 可用但只认 prompt 文本后缀
    （--resolution/--duration/--fps），JSON 参数字段丢弃（模拟 token.caih 这类
    "OpenAI 皮、Ark 里子"中转）。不带后缀 → 按上游默认 5s 出片。
"""
import json
import math
import re
import sys
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer

sys.path.insert(0, ".")
from seedance_tester.synth import synthesize_video_bytes  # noqa: E402

MODE = __import__("os").environ.get("MOCK_MODE", "ark")
MP4 = None  # 懒合成：首次请求 /video.mp4 时才生成，保证网关端口秒开
MP4_BY_DUR = {}  # suffix 模式：按请求时长合成（验证客户端双形式携参用）
TASKS = {}


def _mp4():
    global MP4
    if MP4 is None:
        if MODE == "cap720":
            MP4 = synthesize_video_bytes({"width": 1280, "height": 720, "duration_s": 5,
                                          "fps": 24, "complexity": "high", "seed": 3})
        else:
            MP4 = synthesize_video_bytes({"width": 1920, "height": 1080, "duration_s": 5,
                                          "fps": 24, "complexity": "high", "seed": 3})
    return MP4


def _mp4_duration(dur: float, res: str = "1080p"):
    """suffix 模式：按后缀时长合成 1080p 视频（不指定或非法 → 上游默认 5s）。"""
    key = (dur, res)
    if key not in MP4_BY_DUR:
        w, h = (1920, 1080) if res == "1080p" else (1280, 720)
        MP4_BY_DUR[key] = synthesize_video_bytes({"width": w, "height": h,
                                                  "duration_s": dur, "fps": 24,
                                                  "complexity": "high", "seed": 3})
    return MP4_BY_DUR[key]


def _suffix_params(text: str) -> dict:
    """从 prompt 文本里解析 Ark 式后缀；解析不到的字段不出现。"""
    out = {}
    m = re.search(r"--resolution (\w+)", text)
    if m:
        out["resolution"] = m.group(1)
    m = re.search(r"--duration (\d+)", text)
    if m:
        out["duration_s"] = float(m.group(1))
    m = re.search(r"--fps (\d+)", text)
    if m:
        out["fps"] = float(m.group(1))
    return out


class H(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def _send(self, code, body=b"", ctype="application/json"):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        p = self.path
        if p == "/v1/models":
            data = {"data": [{"id": "doubao-seedance-2-5-260628"}, {"id": "gpt-4o"}]}
            self._send(200, json.dumps(data).encode())
        elif p.startswith("/api/v3/contents/generations/tasks/"):
            tid = p.rsplit("/", 1)[-1]
            t = TASKS.get(tid, {})
            if t.get("done"):
                # usage 与合成视频匹配（1080p/24fps/5s ≈ 2025×120=243k tokens，cap720 为 900×120=108k）
                tokens = 108000 if MODE == "cap720" else 243000
                self._send(200, json.dumps({
                    "id": tid, "status": "succeeded",
                    "content": {"video_url": f"http://127.0.0.1:{self.server.server_port}/video.mp4"},
                    "usage": {"completion_tokens": tokens, "total_tokens": tokens},
                }).encode())
            elif MODE == "lytokens" and not t.get("queued"):
                t["queued"] = True
                self._send(200, json.dumps({"id": tid, "status": "queued"}).encode())
            else:
                t["done"] = True
                status = "processing" if MODE == "lytokens" else "running"
                self._send(200, json.dumps({"id": tid, "status": status}).encode())
        elif p.startswith("/v1/video/generations/") and MODE in ("openai", "suffix"):
            tid = p.rsplit("/", 1)[-1]
            t = TASKS.get(tid, {})
            if t.get("done"):
                if MODE == "suffix":
                    # token.caih 形状：顶层 id/status + usage；URL 按后缀时长出片
                    dur = t.get("duration_s", 5.0)
                    tokens = round(math.ceil(1920 * 1080 / 1024) * 24 * dur)
                    self._send(200, json.dumps({
                        "id": tid, "status": "succeeded",
                        "video_url": f"http://127.0.0.1:{self.server.server_port}/dur{dur:g}.mp4",
                        "usage": {"completion_tokens": tokens, "total_tokens": tokens},
                    }).encode())
                else:
                    # vshiai 形状：{code, data:{result_url, data:{completion_tokens, video_url}}}
                    self._send(200, json.dumps({
                        "code": "success",
                        "data": {
                            "status": "SUCCESS",
                            "result_url": f"http://127.0.0.1:{self.server.server_port}/video.mp4",
                            "data": {"completion_tokens": 243000, "status": "completed"},
                        },
                    }).encode())
            else:
                t["done"] = True
                self._send(200, json.dumps({"id": tid, "status": "processing"}).encode())
        elif p.startswith("/v1/videos/") and MODE == "videos":
            tid = p.rsplit("/", 1)[-1]
            t = TASKS.get(tid, {})
            if t.get("done"):
                self._send(200, json.dumps({
                    "id": tid, "status": "succeeded",
                    "data": [{"url": f"http://127.0.0.1:{self.server.server_port}/video.mp4"}],
                    "usage": {"completion_tokens": 243000},
                }).encode())
            else:
                t["done"] = True
                self._send(200, json.dumps({"id": tid, "status": "processing"}).encode())
        elif p.startswith("/v2/query/video_generation/") and MODE == "minimax":
            tid = p.rsplit("/", 1)[-1]
            t = TASKS.get(tid, {})
            if t.get("done"):
                res = t.get("resolution", "2K")
                dur = t.get("duration", 5)
                tokens = 243000 if res == "2K" else 108000
                self._send(200, json.dumps({
                    "task": {
                        "id": tid,
                        "model": t.get("model", "MiniMax-H3"),
                        "status": "succeeded",
                        "content": {"url": f"http://127.0.0.1:{self.server.server_port}/video.mp4"},
                        "usage": {"total_seconds": dur, "completion_tokens": tokens, "total_tokens": tokens},
                    }
                }).encode())
            elif not t.get("queued"):
                t["queued"] = True
                self._send(200, json.dumps({
                    "task": {"id": tid, "status": "queued"}
                }).encode())
            else:
                t["done"] = True
                self._send(200, json.dumps({
                    "task": {"id": tid, "status": "running"}
                }).encode())
        elif p == "/video.mp4":
            self._send(200, _mp4(), ctype="video/mp4")
        elif p.startswith("/dur") and MODE == "suffix":
            # /dur{秒}.mp4：按任务记录的后缀时长出片（无后缀任务为 /dur5.mp4）
            dur = float(p[len("/dur"): -len(".mp4")] or 5)
            self._send(200, _mp4_duration(dur, TASKS.get("_res", {}).get("res", "1080p")),
                       ctype="video/mp4")
        else:
            self._send(404, json.dumps({"error": {"message": f"Invalid URL (GET {p})"}}).encode())

    def do_POST(self):
        p = self.path
        ln = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(ln)
        auth = self.headers.get("Authorization", "")
        if not auth.startswith("Bearer sk-test"):
            self._send(401, json.dumps({"error": {"message": "Invalid token"}}).encode())
            return
        if p == "/api/v3/contents/generations/tasks" and MODE == "ark":
            tid = f"cgt-{len(TASKS)+1:04d}"
            TASKS[tid] = {}
            self._send(200, json.dumps({"id": tid}).encode())
        elif p == "/api/v3/contents/generations/tasks" and MODE == "lytokens":
            body = json.loads(raw or b"{}")
            text = (body.get("content") or [{}])[0].get("text", "")
            expected = {"model", "content", "resolution", "duration", "ratio"}
            if set(body) != expected or re.search(r"--(fps|duration|resolution|ratio)\b", text):
                self._send(400, json.dumps({"error": {
                    "code": "video_parameter_not_supported",
                    "message": "lytokens requires JSON-only fields without fps or parameter suffixes",
                }}).encode())
                return
            tid = f"video_task_{len(TASKS)+1:04d}"
            TASKS[tid] = {}
            self._send(200, json.dumps({"id": tid}).encode())
        elif p == "/api/v3/contents/generations/tasks" and MODE == "cap720":
            # 只读顶层 JSON 字段 resolution、不解析文本后缀（模拟 vshiai 这类中转网关）
            res = ""
            try:
                res = json.loads(raw or b"{}").get("resolution", "")
            except Exception:
                pass
            if res != "720p":
                self._send(400, json.dumps({"error": {
                    "code": "invalid_resolution", "message": "resolution must be 720p"}}).encode())
                return
            tid = f"cgt-{len(TASKS)+1:04d}"
            TASKS[tid] = {}
            self._send(200, json.dumps({"id": tid}).encode())
        elif p == "/v1/video/generations" and MODE in ("openai", "suffix"):
            tid = f"vg-{len(TASKS)+1:04d}"
            # suffix 模式：只认 prompt 里的文本后缀，JSON 参数字段（resolution/duration/
            # duration_s/fps/size）全部丢弃——JSON-only 请求按上游默认 5s 出片（token.caih 行为）
            t = {"duration_s": 5.0}
            if MODE == "suffix":
                sp = _suffix_params(json.loads(raw or b"{}").get("prompt", ""))
                t.update(sp)
            TASKS[tid] = t
            self._send(200, json.dumps({"id": tid}).encode())
        elif p == "/v1/videos" and MODE == "videos":
            tid = f"v-{len(TASKS)+1:04d}"
            TASKS[tid] = {}
            self._send(200, json.dumps({"id": tid}).encode())
        elif p == "/v2/video_generation" and MODE == "minimax":
            body = json.loads(raw or b"{}")
            content = body.get("content") or []
            text = (content[0].get("text") if content and isinstance(content[0], dict) else "")
            if re.search(r"--(fps|duration|resolution|ratio)\b", text):
                self._send(400, json.dumps({
                    "base_resp": {"status_code": 1001, "status_msg": "prompt text should not contain command flags"}
                }).encode())
                return
            model = body.get("model", "MiniMax-H3")
            res = body.get("resolution", "768P")
            is_max = "max" in model.lower().replace("minimax", "").replace("mini-max", "")
            # 严格校验 MiniMax-H3-Max 不支持 2K
            if is_max and res == "2K":
                self._send(400, json.dumps({
                    "base_resp": {"status_code": 1002, "status_msg": "MiniMax-H3-Max does not support 2K resolution"}
                }).encode())
                return
            tid = f"mm-task-{len(TASKS)+1:04d}"
            TASKS[tid] = {"model": model, "resolution": res, "duration": body.get("duration", 5)}
            self._send(200, json.dumps({
                "task_id": tid,
                "base_resp": {"status_code": 0, "status_msg": "success"}
            }).encode())
        else:
            self._send(404, json.dumps({"error": {"message": f"Invalid URL (POST {p})"}}).encode())


def serve(port):
    srv = HTTPServer(("127.0.0.1", port), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv


if __name__ == "__main__":
    port = int(sys.argv[1]) if len(sys.argv) > 1 else 8901
    print(f"mock gateway on http://127.0.0.1:{port} mode={MODE}", flush=True)
    serve(port)
    threading.Event().wait()
