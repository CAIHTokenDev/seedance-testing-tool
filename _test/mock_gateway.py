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
  - 环境变量 MOCK_MODE=asset：素材库冒烟用。提供 Action 风格
    /openapi/v1/asset-api（10 个 Action）+ 接受 asset:// 引用的
    /v1/video/generations；出片 URL 指向 localhost（与 127.0.0.1 跨域），
    用于验证下载时不会把渠道 Bearer 发给媒体域名。
  - 环境变量 MOCK_MODE=asset-ztuo：素材库冒烟 ztuo 原生协议。同样的 10 个 Action
    挂在 /api/v3/?Action=（信封与 asset 模式同族，只有路径不同），视频为
    /api/v3/contents/generations/tasks（顶层 content 参数、裸任务对象响应，
    queued→running→succeeded）；出片同样跨域指向 localhost。
  - 环境变量 MOCK_MODE=asset-xinlingxi：素材库冒烟新灵犀 LXRouter 协议。10 个
    Action 挂在 /api/v3/assets?Action=（信封同族），视频与 asset-ztuo 完全同形；
    列表类 Action 收到 Filter 包装层直接 422——mock 按规范严格校验，
    用于证明客户端确实把 GroupIds 等过滤字段提升到了顶层。
"""
import json
import math
import re
import sys
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from urllib.parse import parse_qs, urlsplit, urlunsplit

sys.path.insert(0, ".")
from seedance_tester.synth import synthesize_video_bytes  # noqa: E402

MODE = __import__("os").environ.get("MOCK_MODE", "ark")
ASSET_MODES = ("asset", "asset-ztuo", "asset-xinlingxi")  # 素材库冒烟的三套协议 mock，共享内存素材库
_FAIL_CREATE_LEFT = int(__import__("os").environ.get("ASSET_MOCK_FAIL_CREATE_ASSET", "0"))
# 渠道怪癖注入（回归 runner 的容错分支）：
#   ASSET_MOCK_DEDUP_CREATE_URL=1 — CreateAsset 对同组同 URL 幂等去重（LXRouter 实测行为），
#                                   直接返回已存在素材的 Id/Status
#   ASSET_MOCK_UPDATE_NO_ECHO=1   — UpdateAsset/UpdateAssetGroup 真实更新但不回显改动字段
#                                   （LXRouter 的 UpdateAsset 只回 Id）
_DEDUP_CREATE_URL = bool(int(__import__("os").environ.get("ASSET_MOCK_DEDUP_CREATE_URL", "0")))
_UPDATE_NO_ECHO = bool(int(__import__("os").environ.get("ASSET_MOCK_UPDATE_NO_ECHO", "0")))
MP4 = None  # 懒合成：首次请求 /video.mp4 时才生成，保证网关端口秒开
MP4_BY_DUR = {}  # suffix 模式：按请求时长合成（验证客户端双形式携参用）
TASKS = {}

# asset 模式：内存素材库 + 媒体下载审计
ASSET_GROUPS = {}       # group-id -> {...}
ASSETS = {}             # asset-id -> {...}
ASSET_DELETED = set()
ASSET_SEQ = {"group": 0, "asset": 0, "task": 0, "req": 0}
MEDIA_AUTH_HEADERS = []  # 媒体请求里出现过的 Authorization，供跨域断言



def _asset_response(result, req_id=None):
    return {
        "ResponseMetadata": {"RequestId": req_id or f"req-asset-{ASSET_SEQ['req']:04d}"},
        "Result": result,
    }


def _asset_error(code, message, status=400):
    return status, {
        "ResponseMetadata": {
            "RequestId": f"req-asset-{ASSET_SEQ['req']:04d}",
            "Error": {"Code": code, "Message": message},
        }
    }


def _handle_asset_action(action, body):
    """素材库 10 个 Action 的内存实现；返回 (http_status, response_dict)。"""
    ASSET_SEQ["req"] += 1
    if action == "CreateAssetGroup":
        ASSET_SEQ["group"] += 1
        gid = f"group-{ASSET_SEQ['group']:04d}"
        ASSET_GROUPS[gid] = {
            "Id": gid,
            "Name": body.get("Name", ""),
            "Description": body.get("Description", ""),
            "GroupType": body.get("GroupType", "AIGC"),
        }
        return 200, _asset_response(dict(ASSET_GROUPS[gid]))
    if action == "ListAssetGroups":
        flt = body.get("Filter") or {}
        ids = flt.get("GroupIds")
        items = [g for gid, g in ASSET_GROUPS.items()
                 if gid not in ASSET_DELETED and (not ids or gid in ids)]
        return 200, _asset_response({"Items": items, "TotalCount": len(items)})
    if action == "GetAssetGroup":
        gid = body.get("Id")
        if gid in ASSET_DELETED or gid not in ASSET_GROUPS:
            return _asset_error("ResourceNotFound", f"asset group {gid} not found", 404)
        return 200, _asset_response(dict(ASSET_GROUPS[gid]))
    if action == "UpdateAssetGroup":
        gid = body.get("Id")
        if gid in ASSET_DELETED or gid not in ASSET_GROUPS:
            return _asset_error("ResourceNotFound", f"asset group {gid} not found", 404)
        g = ASSET_GROUPS[gid]
        for k in ("Name", "Description"):
            if k in body:
                g[k] = body[k]
        if _UPDATE_NO_ECHO:
            return 200, _asset_response({"Id": gid})
        return 200, _asset_response(dict(g))
    if action == "DeleteAssetGroup":
        gid = body.get("Id")
        if gid not in ASSET_GROUPS:
            return _asset_error("ResourceNotFound", f"asset group {gid} not found", 404)
        ASSET_DELETED.add(gid)
        return 200, _asset_response({})
    if action == "CreateAsset":
        # 失败注入（离线回归用）：ASSET_MOCK_FAIL_CREATE_ASSET=N 时前 N 次返回 502
        global _FAIL_CREATE_LEFT
        if _FAIL_CREATE_LEFT > 0:
            _FAIL_CREATE_LEFT -= 1
            return 502, _asset_error("UpstreamError", "taiha素材库错误: [Failed to download media from the provided URL.]", 502)
        # 幂等去重注入（LXRouter 实测行为，且按最坏情况建模：忽略 query 的规范化
        # 匹配——模拟渠道按内容/去参后 URL 归一去重，runner 加 ?smoke_temp 也绕不开）
        if _DEDUP_CREATE_URL:
            def _canon(u):
                p = urlsplit(u or "")
                return urlunsplit((p.scheme, p.netloc, p.path, "", ""))
            want = _canon(body.get("URL"))
            for aid2, a2 in ASSETS.items():
                if aid2 not in ASSET_DELETED and a2["GroupId"] == body.get("GroupId") and _canon(a2["URL"]) == want:
                    return 200, _asset_response({"Id": aid2, "Status": a2["Status"]})
        ASSET_SEQ["asset"] += 1
        aid = f"asset-{ASSET_SEQ['asset']:04d}"
        ASSETS[aid] = {
            "Id": aid,
            "GroupId": body.get("GroupId", ""),
            "URL": body.get("URL", ""),
            "AssetType": body.get("AssetType", "Image"),
            "Name": body.get("Name", ""),
            "Status": "Processing",
            "_polls": 0,
        }
        return 200, _asset_response({"Id": aid})
    if action == "ListAssets":
        flt = body.get("Filter") or {}
        ids = flt.get("GroupIds")
        items = []
        for aid, a in ASSETS.items():
            if aid in ASSET_DELETED:
                continue
            if ids and a["GroupId"] not in ids:
                continue
            items.append({k: v for k, v in a.items() if not k.startswith("_")})
        return 200, _asset_response({"Items": items, "TotalCount": len(items)})
    if action == "GetAsset":
        aid = body.get("Id")
        if aid in ASSET_DELETED or aid not in ASSETS:
            return _asset_error("ResourceNotFound", f"asset {aid} not found", 404)
        a = ASSETS[aid]
        # 第一次查询返回 Processing，之后转 Active：覆盖轮询分支
        a["_polls"] += 1
        if a["_polls"] >= 2:
            a["Status"] = "Active"
        return 200, _asset_response({k: v for k, v in a.items() if not k.startswith("_")})
    if action == "UpdateAsset":
        aid = body.get("Id")
        if aid in ASSET_DELETED or aid not in ASSETS:
            return _asset_error("ResourceNotFound", f"asset {aid} not found", 404)
        a = ASSETS[aid]
        if "Name" in body:
            a["Name"] = body["Name"]
        if _UPDATE_NO_ECHO:
            return 200, _asset_response({"Id": aid})
        return 200, _asset_response({k: v for k, v in a.items() if not k.startswith("_")})
    if action == "DeleteAsset":
        aid = body.get("Id")
        if aid not in ASSETS:
            return _asset_error("ResourceNotFound", f"asset {aid} not found", 404)
        ASSET_DELETED.add(aid)
        return 200, _asset_response({})
    return _asset_error("InvalidAction", f"unknown action {action}", 400)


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
        if MODE in ASSET_MODES:
            # 真实网关对每个请求都回 RequestId；视频/媒体端点也带上，供证据链断言
            ASSET_SEQ["req"] += 1
            self.send_header("X-Oneapi-Request-Id", f"req-asset-{ASSET_SEQ['req']:04d}")
            self.send_header("X-Upstream-Request-Id", f"up-{ASSET_SEQ['req']:04d}")
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        p = self.path
        if p == "/v1/models":
            data = {"data": [{"id": "doubao-seedance-2-5-260628"}, {"id": "gpt-4o"}]}
            self._send(200, json.dumps(data).encode())
        elif p.startswith("/api/v3/contents/generations/tasks/") and MODE in ("asset-ztuo", "asset-xinlingxi"):
            # ztuo/xinlingxi 原生形状：裸任务对象，queued→running→succeeded；出片跨域指向 localhost
            tid = p.rsplit("/", 1)[-1]
            t = TASKS.get(tid, {})
            t["polls"] = t.get("polls", 0) + 1
            if t["polls"] >= 2:
                self._send(200, json.dumps({
                    "id": tid, "task_id": tid, "status": "succeeded",
                    "content": {"video_url": f"http://localhost:{self.server.server_port}/media.mp4"},
                    "usage": {"completion_tokens": 108000, "total_tokens": 108000},
                }).encode())
            else:
                status = "running" if t["polls"] == 1 else "queued"
                self._send(200, json.dumps({"id": tid, "task_id": tid, "status": status}).encode())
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
        elif p.startswith("/v1/video/generations/") and MODE in ("openai", "suffix", "asset"):
            tid = p.rsplit("/", 1)[-1]
            t = TASKS.get(tid, {})
            if t.get("done"):
                if MODE == "asset":
                    # 素材库冒烟形状：{code:"success", data:{status, result_url}}；
                    # URL 故意用 localhost（与 127.0.0.1 不同源），验证下载不带 Bearer
                    self._send(200, json.dumps({
                        "code": "success",
                        "data": {
                            "task_id": tid,
                            "status": "SUCCESS",
                            "progress": "100%",
                            "result_url": f"http://localhost:{self.server.server_port}/media.mp4",
                        },
                    }).encode())
                elif MODE == "suffix":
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
        elif p == "/media.mp4" and MODE in ASSET_MODES:
            # 跨域媒体：记录是否被塞了 Authorization，供离线断言
            MEDIA_AUTH_HEADERS.append(self.headers.get("Authorization", ""))
            self._send(200, _mp4(), ctype="video/mp4")
        elif p == "/__audit" and MODE in ASSET_MODES:
            self._send(200, json.dumps({
                "media_auth": MEDIA_AUTH_HEADERS,
                "groups": ASSET_GROUPS,
                "assets": {k: {kk: vv for kk, vv in v.items() if not kk.startswith("_")}
                           for k, v in ASSETS.items()},
                "deleted": sorted(ASSET_DELETED),
            }, ensure_ascii=False).encode())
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
        # asset 两族模式接受任意 sk- 前缀 key（冒烟用离线假 key），其余模式仍要求 sk-test
        allowed = auth.startswith("Bearer sk-") if MODE in ASSET_MODES else auth.startswith("Bearer sk-test")
        if not allowed:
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
        elif p == "/api/v3/contents/generations/tasks" and MODE in ("asset-ztuo", "asset-xinlingxi"):
            # ztuo/xinlingxi 原生提交：参数在顶层 content[]（text 必填 + asset:// 引用），
            # 响应为裸任务对象（id/task_id 同值）
            body = json.loads(raw or b"{}")
            content = body.get("content") or []
            text_ok = any(isinstance(i, dict) and i.get("type") == "text" and i.get("text") for i in content)
            ref = ""
            for item in content:
                url = ((item or {}).get("image_url") or {}).get("url", "")
                if isinstance(url, str) and url.startswith("asset://"):
                    ref = url[len("asset://"):]
            if not text_ok or not ref or ref in ASSET_DELETED or ref not in ASSETS:
                self._send(400, json.dumps({
                    "code": "InvalidParameter",
                    "message": f"invalid content or asset reference: {ref or '(none)'}",
                    "data": None,
                }).encode())
                return
            ASSET_SEQ["task"] += 1
            tid = f"task_ztuo_{ASSET_SEQ['task']:04d}"
            TASKS[tid] = {"asset_ref": ref}
            self._send(200, json.dumps({
                "id": tid, "task_id": tid, "object": "video", "model": body.get("model", ""),
                "status": "queued", "progress": 0,
            }).encode())
        elif p.startswith("/api/v3/") and MODE == "asset-ztuo" and "Action=" in p:
            # ztuo 原生素材库：与 gateway 同一 Action 信封，只有路径不同
            query = parse_qs(urlsplit(p).query)
            action = (query.get("Action") or [""])[0]
            body = json.loads(raw or b"{}")
            status_code, data = _handle_asset_action(action, body)
            self._send(status_code, json.dumps(data).encode())
        elif p.startswith("/api/v3/assets") and MODE == "asset-xinlingxi" and "Action=" in p:
            # 新灵犀素材库：信封同族，路径 /api/v3/assets；按其规范严格校验——
            # 列表 Action 出现 Filter 包装层直接 422（客户端必须把过滤字段放顶层）
            query = parse_qs(urlsplit(p).query)
            action = (query.get("Action") or [""])[0]
            body = json.loads(raw or b"{}")
            if "Filter" in body:
                self._send(422, json.dumps({"detail": [{
                    "loc": ["body", "Filter"],
                    "msg": "extra fields not permitted",
                    "type": "model_attributes_type",
                }]}).encode())
                return
            status_code, data = _handle_asset_action(action, body)
            self._send(status_code, json.dumps(data).encode())
        elif p.startswith("/v1/video/generations") and MODE == "asset" and "?" not in p:
            body = json.loads(raw or b"{}")
            content = ((body.get("metadata") or {}).get("content") or [])
            ref = ""
            for item in content:
                url = ((item or {}).get("image_url") or {}).get("url", "")
                if isinstance(url, str) and url.startswith("asset://"):
                    ref = url[len("asset://"):]
            if not ref or ref in ASSET_DELETED or ref not in ASSETS:
                self._send(400, json.dumps({"error": {
                    "message": f"invalid asset reference: {ref or '(none)'}"}}).encode())
                return
            ASSET_SEQ["task"] += 1
            tid = f"task-asset-{ASSET_SEQ['task']:04d}"
            TASKS[tid] = {"asset_ref": ref}
            self._send(200, json.dumps({"task_id": tid}).encode())
        elif p.startswith("/openapi/v1/asset-api") and MODE == "asset":
            query = parse_qs(urlsplit(p).query)
            action = (query.get("Action") or [""])[0]
            body = json.loads(raw or b"{}")
            status, data = _handle_asset_action(action, body)
            self._send(status, json.dumps(data).encode())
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
