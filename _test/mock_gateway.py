"""本地 mock 网关：模拟 New API 三套视频路由，用于离线验证冒烟脚本/客户端。

用法：python _test/mock_gateway.py [port]
  - 默认模式：Ark 路径可用（detect_client 应命中 ark）
  - 环境变量 MOCK_MODE=openai：Ark 404，/v1/video/generations 可用
  - 环境变量 MOCK_MODE=videos：Ark 与 video/generations 404，/v1/videos 可用
  - 环境变量 MOCK_MODE=cap720：Ark 路径可用但只收 720p（400 invalid_resolution，
    模拟只读 JSON 字段、不解析文本后缀的中转网关），出片为 1280×720
"""
import json
import sys
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer

sys.path.insert(0, ".")
from seedance_tester.synth import synthesize_video_bytes  # noqa: E402

MODE = __import__("os").environ.get("MOCK_MODE", "ark")
MP4 = None  # 懒合成：首次请求 /video.mp4 时才生成，保证网关端口秒开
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
            else:
                t["done"] = True
                self._send(200, json.dumps({"id": tid, "status": "running"}).encode())
        elif p.startswith("/v1/video/generations/") and MODE == "openai":
            tid = p.rsplit("/", 1)[-1]
            t = TASKS.get(tid, {})
            if t.get("done"):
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
        elif p == "/video.mp4":
            self._send(200, _mp4(), ctype="video/mp4")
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
        elif p == "/v1/video/generations" and MODE == "openai":
            tid = f"vg-{len(TASKS)+1:04d}"
            TASKS[tid] = {}
            self._send(200, json.dumps({"id": tid}).encode())
        elif p == "/v1/videos" and MODE == "videos":
            tid = f"v-{len(TASKS)+1:04d}"
            TASKS[tid] = {}
            self._send(200, json.dumps({"id": tid}).encode())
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
