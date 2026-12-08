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
  - 环境变量 MOCK_MODE=asset-ark：火山官方直出 lite（--protocol ark）。仅视频
    两端点（/api/v3/contents/generations/tasks 提交/查询，cgt- 任务号），纯文本
    content 提交（出现 image_url 即 400）、无素材端点
  - 环境变量 MOCK_MODE=asset-xinlingxi：素材库冒烟新灵犀 LXRouter 协议。10 个
    Action 挂在 /api/v3/assets?Action=（信封同族），视频与 asset-ztuo 完全同形；
    列表类 Action 收到 Filter 包装层直接 422——mock 按规范严格校验，
    用于证明客户端确实把 GroupIds 等过滤字段提升到了顶层。
  - 环境变量 MOCK_MODE=asset-skyvideo：SP AI/sky-video（昆仑万维）。创建
    POST /openapi/v1/videos/generations（**必须带 Idempotency-Key 头**，缺即
    400；成功回 202 + gen_ 号）、查询 GET 同路径/{id}（queued→running→
    succeeded，出片在 **data[].url**）；ASSET_MOCK_SKYVIDEO_TIMEOUT=1 时查询
    直接回终态 timeout，用于验证客户端把 timeout 当失败而非空转
  - 环境变量 MOCK_MODE=asset-sandai：Sand AI 方舟兼容版（multipart 素材族 +
    /compatible/ark/api/v3 视频；素材 multipart 直传 /v1/assets、返回数字 id）
  - 环境变量 MOCK_MODE=asset-magi-doubao：magi-2 方舟报文中转网关（协议栏
    "doubao 直连"）。仅视频两端点 /doubao/contents/generations/tasks（提交/
    查询，方舟 content[] 报文、queued→running→succeeded、出片 content.video_url、
    只收 1080p），无素材端点
  - 环境变量 MOCK_MODE=asset-sandai-native：Sand AI 原生版（素材面与上者同，
    视频走 /v2/generations：parts[]+aspectRatio 提交、**202** 创建、
    queued→processing→succeeded、出片 output.videoUrl、取消态单 L canceled）。
    mock 严格校验 parts[] 形状并拒绝 content[]/ratio/role，确保客户端没走错报文族。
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
ASSET_MODES = ("asset", "asset-ztuo", "asset-xinlingxi", "asset-sdmax", "asset-ark", "asset-sandai", "asset-sandai-native", "asset-magi-doubao", "asset-skyvideo")  # 素材/直出冒烟各协议 mock，共享审计
_FAIL_CREATE_LEFT = int(__import__("os").environ.get("ASSET_MOCK_FAIL_CREATE_ASSET", "0"))
# 句柄族（asset-sdmax）失败注入：前 N 次 UploadAsset 返回 400（模拟素材拉取失败）
_FAIL_UPLOAD_LEFT = int(__import__("os").environ.get("ASSET_MOCK_FAIL_UPLOAD", "0"))
# sandai 原生版失败注入：ASSET_MOCK_SANDAI_CANCEL=1 时每次查询直接回 canceled
# （单 L）——覆盖"取消态必须立即判失败"的分支（照抄 ark 的 cancelled 会空转）。
SANDAI_NATIVE_CANCEL = __import__("os").environ.get("ASSET_MOCK_SANDAI_CANCEL", "0") == "1"
# sky-video 终态注入：查询直接回 status=timeout（文档明列的终态之一）
SKYVIDEO_TIMEOUT = __import__("os").environ.get("ASSET_MOCK_SKYVIDEO_TIMEOUT", "0") == "1"
# 轮询限流注入：前 N 次查询回 429 + 网关错误体（复现 2026-11-30 magi-doubao
# 实测的 read_response_body_failed），用于验证客户端退避重试而非判死。
RATE_LIMIT_LEFT = int(__import__("os").environ.get("ASSET_MOCK_RATE_LIMIT", "0"))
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

# asset-sdmax 模式：内存句柄库（{success, data} 信封族，无删除端点）
HANDLES = {}            # mva-id -> {...}


def _handle_ok(data):
    return {"success": True, "data": data}


def _handle_error(message, status=400):
    return status, {
        "success": False,
        "message": message,
        "request_id": f"req-sdmax-{ASSET_SEQ['req']:04d}",
    }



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
        elif p.startswith("/api/v3/contents/generations/tasks/") and MODE == "asset-ark":
            # 火山官方直出：裸任务对象（cgt- 任务号），queued→running→succeeded，
            # 出片跨域指向 localhost（覆盖『跨域下载不带 Authorization』审计）
            tid = p.rsplit("/", 1)[-1]
            t = TASKS.get(tid, {})
            t["polls"] = t.get("polls", 0) + 1
            if t["polls"] >= 2:
                self._send(200, json.dumps({
                    "id": tid, "status": "succeeded",
                    "content": {"video_url": f"http://localhost:{self.server.server_port}/media.mp4"},
                    "usage": {"completion_tokens": 108000},
                }).encode())
            else:
                status = "running" if t["polls"] == 1 else "queued"
                self._send(200, json.dumps({"id": tid, "status": status}).encode())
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
        elif MODE == "asset-sandai" and p.startswith("/compatible/ark/api/v3/contents/generations/tasks/"):
            tid = p.rsplit("/", 1)[-1]
            t = TASKS.get(tid)
            if t is None:
                self._send(404, json.dumps({"error": {
                    "code": "ResourceNotFound", "type": "NotFound",
                    "message": "task not found"}}).encode())
                return
            t["polls"] += 1
            n = t["polls"]
            data = {"id": tid, "model": "magi-2", "created_at": 1794614400}
            if n == 1:
                data["status"] = "queued"
            elif n == 2:
                data["status"] = "running"
            else:
                data["status"] = "succeeded"
                data["content"] = {
                    "video_url": f"http://127.0.0.1:{self.server.server_port}/media.mp4"}
                data["duration"] = 5
                data["resolution"] = "1080p"
                data["ratio"] = "16:9"
            self._send(200, json.dumps(data).encode())
        elif MODE == "asset-skyvideo" and "/openapi/v1/videos/generations/" in p:
            # SP AI 查询：queued→running→succeeded，产物在 **data 数组**里
            # （data[].url）；终态含 timeout（注入开关用于验证客户端处理）。
            tid = p.rsplit("/", 1)[-1]
            t = TASKS.get(tid)
            if t is None:
                self._send(404, json.dumps({"error": {
                    "code": "not_found", "message": "generation not found"}}).encode())
                return
            if SKYVIDEO_TIMEOUT:
                self._send(200, json.dumps({
                    "id": tid, "object": "video.generation",
                    "status": "timeout", "error": {"code": "timeout", "message": "generation timed out"},
                }).encode())
                return
            t["polls"] += 1
            n = t["polls"]
            if n >= 3:
                self._send(200, json.dumps({
                    "id": tid, "object": "video.generation", "status": "succeeded",
                    "data": [{
                        "url": f"http://127.0.0.1:{self.server.server_port}/media.mp4",
                        "last_frame_url": f"http://127.0.0.1:{self.server.server_port}/media.mp4",
                    }],
                }).encode())
            else:
                self._send(200, json.dumps({
                    "id": tid, "object": "video.generation",
                    "status": "queued" if n == 1 else "running",
                }).encode())
        elif MODE == "asset-magi-doubao" and "/doubao/contents/generations/tasks/" in p:
            # 方舟报文中转网关：裸任务对象，queued→running→succeeded，出片
            # content.video_url（与 asset-ztuo 同形，只是路径前缀不同）
            tid = p.rsplit("/", 1)[-1]
            t = TASKS.get(tid)
            if t is None:
                self._send(404, json.dumps({"error": {
                    "code": "NotFound", "message": "task not found"}}).encode())
                return
            global RATE_LIMIT_LEFT
            if RATE_LIMIT_LEFT > 0:
                RATE_LIMIT_LEFT -= 1
                # 与实测同形：网关自己回上游读不到响应体时映射成 429
                self._send(429, json.dumps({"error": {
                    "message": "status code error", "type": "aigateway_error",
                    "requestid": "mock_rate_limit",
                    "code": "read_response_body_failed"}}).encode())
                return
            t["polls"] += 1
            n = t["polls"]
            if n >= 3:
                self._send(200, json.dumps({
                    "id": tid, "model": "magi-2", "status": "succeeded",
                    "content": {"video_url": f"http://127.0.0.1:{self.server.server_port}/media.mp4"},
                    "duration": 5, "ratio": "16:9", "resolution": "1080p",
                    "framespersecond": 25, "seed": 1503049649,
                    "created_at": 1795625566, "updated_at": 1795625908,
                }).encode())
            else:
                self._send(200, json.dumps({
                    "id": tid, "model": "magi-2",
                    "status": "running" if n == 1 else "queued",
                    "created_at": 1795625566, "updated_at": 1795625842,
                }).encode())
        elif MODE == "asset-sandai-native" and p.startswith("/v2/generations/"):
            # 原生版查询：{id, status, output, error, createdAt}，没有 progress
            # 字段；非终态是 queued→processing（注意与兼容版 running 不同），
            # 出片在 output.videoUrl。
            tid = p.rsplit("/", 1)[-1]
            t = TASKS.get(tid)
            if t is None:
                self._send(404, json.dumps({"code": "generation_not_found",
                                            "message": "generation not found"}).encode())
                return
            t["polls"] += 1
            n = t["polls"]
            data = {"id": tid, "output": None, "error": None,
                    "createdAt": "2026-11-30T01:55:00.000Z"}
            if SANDAI_NATIVE_CANCEL:
                # 失败注入：首次查询即回 canceled（单 L，原生拼写）。用于证明
                # 客户端把取消态当终态立即判失败，而不是当进行中空转到超时。
                data["status"] = "canceled"
                data["error"] = {"code": "canceled", "message": "task was canceled"}
                self._send(200, json.dumps(data).encode())
                return
            if n == 1:
                data["status"] = "queued"
            elif n == 2:
                data["status"] = "processing"
            else:
                data["status"] = "succeeded"
                data["output"] = {
                    "videoUrl": f"http://127.0.0.1:{self.server.server_port}/media.mp4",
                    "urlExpiresAt": "2026-11-30T03:00:00.000Z",
                }
            self._send(200, json.dumps(data).encode())
        elif MODE == "asset-sandai" and p.startswith("/v1/assets/"):
            aid = p.rsplit("/", 1)[-1]
            self._send(200, json.dumps({
                "id": int(aid), "url": f"http://127.0.0.1:{self.server.server_port}/media.mp4"}).encode())
        elif MODE == "asset-sandai-native" and p.startswith("/v1/assets/"):
            # 原生版素材查询与兼容版同形（同一素材面）
            aid = p.rsplit("/", 1)[-1]
            self._send(200, json.dumps({
                "id": int(aid), "url": f"http://127.0.0.1:{self.server.server_port}/media.mp4"}).encode())
        elif MODE == "asset-sdmax" and (p.startswith("/v2/sd-max/assets/") or p.startswith("/v2/db-sd-max/assets/")):
            # 句柄族查询：首次 Processing、之后转 Active（覆盖轮询分支）；
            # {"success": true, "data": {...}} 信封。dreamina 与 doubao 两协议句柄
            # 路径同构（/v2/sd-max/assets 与 /v2/db-sd-max/assets），mock 双路径兼容
            hid = p.rsplit("/", 1)[-1]
            h = HANDLES.get(hid)
            if h is None:
                status_code, data = _handle_error(f"handle {hid} not found", 400)
                self._send(status_code, json.dumps(data).encode())
                return
            h["_polls"] = h.get("_polls", 0) + 1
            if h["_polls"] >= 2:
                h["Status"] = "Active"
            self._send(200, json.dumps(_handle_ok({k: v for k, v in h.items() if not k.startswith("_")})).encode())
        elif p.startswith("/v2/video/tasks/") and MODE == "asset-sdmax":
            # /v2 统一格式：任务对象包在 {"task": {...}} 壳里；preparing→processing→completed
            # （句柄预上传也保留 preparing 轮询分支，覆盖客户端的进行中状态处理）；
            # 出片在 outputs[] 数组，故意指向 localhost（与 127.0.0.1 不同源，验证下载不带 Bearer）
            tid = p.rsplit("/", 1)[-1]
            t = TASKS.get(tid, {})
            t["polls"] = t.get("polls", 0) + 1
            if t["polls"] >= 3:
                self._send(200, json.dumps({
                    "task": {
                        "id": tid, "status": "completed",
                        "outputs": [f"http://localhost:{self.server.server_port}/media.mp4"],
                        "error": None,
                        "usage": {"completion_tokens": 40000, "total_tokens": 40000},
                        # 上游官方任务号透传（service-inference 真实行为：metadata.id=cgt- 号）
                        "metadata": {"id": "cgt-20261104142334-ie59a", "status": "succeeded"},
                    },
                }).encode())
            else:
                status = "processing" if t["polls"] == 2 else "preparing"
                self._send(200, json.dumps({"task": {"id": tid, "status": status}}).encode())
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
                res = str(t.get("resolution", "2k")).lower()
                dur = t.get("duration", 5)
                tokens = 243000 if res == "2k" else 108000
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
                "handles": {k: {kk: vv for kk, vv in v.items() if not kk.startswith("_")}
                            for k, v in HANDLES.items()},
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
        elif p == "/api/v3/contents/generations/tasks" and MODE == "asset-ark":
            # 火山官方直出提交：纯文本 content[]，出现任何 image_url 即 400
            #（直出 lite 不应带素材引用），响应裸任务对象（cgt- 前缀）
            body = json.loads(raw or b"{}")
            content = body.get("content") or []
            text_ok = any(isinstance(i, dict) and i.get("type") == "text" and i.get("text") for i in content)
            has_image = any(isinstance(i, dict) and "image_url" in i for i in content)
            if not text_ok or has_image:
                self._send(400, json.dumps({
                    "code": "InvalidParameter",
                    "message": "direct submit must be text-only content",
                    "data": None,
                }).encode())
                return
            tid = f"cgt-20261109000000-{len(TASKS)+1:04d}"
            TASKS[tid] = {}
            self._send(200, json.dumps({"id": tid, "status": "queued"}).encode())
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
        elif MODE in ("asset-sandai", "asset-sandai-native") and p == "/v1/assets":
            # multipart 上传：只校验是 multipart、含 file 字段；真实端点按文件类型决定
            # id，这里统一发号。返回 {"id": <int>}（Sand 的 id 是 int64 数字）。
            ctype = self.headers.get("Content-Type", "")
            if not ctype.startswith("multipart/form-data") or b'name="file"' not in raw:
                self._send(400, json.dumps({"code": "00003", "message": "file is required"}).encode())
                return
            ASSET_SEQ["asset"] += 1
            self._send(200, json.dumps({"id": 100000 + ASSET_SEQ["asset"]}).encode())
        elif MODE == "asset-skyvideo" and p.endswith("/openapi/v1/videos/generations"):
            # SP AI 创建：Idempotency-Key **必填**（1–128 位 [A-Za-z0-9._:-]），
            # 缺了直接 400；content 至多 1 个 text + 可选 reference_image。
            idem = self.headers.get("Idempotency-Key", "")
            if not re.fullmatch(r"[A-Za-z0-9._:-]{1,128}", idem or ""):
                self._send(400, json.dumps({"error": {
                    "code": "invalid_parameter",
                    "message": "Idempotency-Key header is required (1-128 of A-Za-z0-9._:-)"}}).encode())
                return
            body = json.loads(raw or b"{}")
            content = body.get("content") or []
            texts = [c for c in content if isinstance(c, dict) and c.get("type") == "text"]
            if len(texts) != 1 or not str(texts[0].get("text") or "").strip():
                self._send(400, json.dumps({"error": {
                    "code": "invalid_parameter",
                    "message": "exactly one non-blank text item is required"}}).encode())
                return
            for c in content:
                if isinstance(c, dict) and c.get("type") == "image_url":
                    url = ((c.get("image_url") or {}).get("url") or "")
                    if not str(url).startswith(("http://", "https://")):
                        self._send(400, json.dumps({"error": {
                            "code": "invalid_parameter",
                            "message": "image_url.url must be public https"}}).encode())
                        return
                    if c.get("role") not in ("reference_image", "first_frame", "last_frame"):
                        self._send(400, json.dumps({"error": {
                            "code": "invalid_parameter",
                            "message": "unsupported image role"}}).encode())
                        return
            if not body.get("model") or body.get("duration") in (None,) or not body.get("ratio"):
                self._send(400, json.dumps({"error": {
                    "code": "invalid_parameter",
                    "message": "model/duration/ratio are required"}}).encode())
                return
            tid = f"gen_mock_{987680000 + len(TASKS) + 1}"
            TASKS[tid] = {"polls": 0}
            self._send(202, json.dumps({
                "id": tid, "object": "video.generation", "status": "queued",
                "model": body.get("model"), "created": 1787702400,
            }).encode())
        elif MODE == "asset-magi-doubao" and p.endswith("/doubao/contents/generations/tasks"):
            # 方舟报文：content[] + ratio + resolution。文档写明只收 1080p，
            # 且纯文本生成需恰好一个非空白文本项——mock 按文档严格校验，
            # 发 720p 或漏 text 即 400，用于证明客户端带对了参数。
            body = json.loads(raw or b"{}")
            content = body.get("content") or []
            texts = [c for c in content if isinstance(c, dict) and c.get("type") == "text"]
            if len(texts) != 1 or not str(texts[0].get("text") or "").strip():
                self._send(400, json.dumps({"error": {
                    "code": "InvalidParameter",
                    "message": "text-only generation requires exactly one non-blank text item"}}).encode())
                return
            if body.get("resolution") not in (None, "", "1080p"):
                self._send(400, json.dumps({"error": {
                    "code": "InvalidParameter",
                    "message": "resolution only supports 1080p"}}).encode())
                return
            if not body.get("model") or not body.get("duration") or not body.get("ratio"):
                self._send(400, json.dumps({"error": {
                    "code": "MissingParameter",
                    "message": "model/duration/ratio are required"}}).encode())
                return
            # 参考图：普通参考图必须显式 role=reference_image（文档原文：即使只传
            # 一张也要填）。其余 image_url 项若 role 缺失则按首帧语义解释——mock
            # 在这里严格要求，确保客户端参考图段真的带上了 role。
            for c in content:
                if not isinstance(c, dict) or c.get("type") != "image_url":
                    continue
                url = ((c.get("image_url") or {}).get("url") or "")
                if not isinstance(url, str) or not url.startswith(("http://", "https://")):
                    self._send(400, json.dumps({"error": {
                        "code": "InvalidParameter",
                        "message": "image_url.url must be a public http(s) link"}}).encode())
                    return
                if c.get("role") != "reference_image":
                    self._send(400, json.dumps({"error": {
                        "code": "InvalidParameter",
                        "message": "image item requires role=reference_image"}}).encode())
                    return
            tid = f"vid_{987670000 + len(TASKS) + 1}"
            TASKS[tid] = {"polls": 0}
            self._send(200, json.dumps({"id": tid}).encode())
        elif MODE == "asset-sandai-native" and p == "/v2/generations":
            # 原生版提交：parts[]（type 与内容字段同级、无 role）、aspectRatio；
            # 出现 content[]/ratio/role 即 400——mock 严格按文档校验，确保客户端
            # 没有把方舟兼容族的报文发到原生端点。成功回 **202** + Location。
            body = json.loads(raw or b"{}")
            parts = body.get("parts") or []
            texts = [x for x in parts if isinstance(x, dict) and x.get("type") == "text"]
            refs = [x for x in parts if isinstance(x, dict) and x.get("type") == "reference_image"]
            bad = []
            if "content" in body:
                bad.append("content[] is ark-compat only")
            if "ratio" in body:
                bad.append("ratio is ark-compat only, native uses aspectRatio")
            if not body.get("model") or not body.get("duration") \
                    or not body.get("aspectRatio"):
                bad.append("model/parts/duration/aspectRatio are required")
            if len(texts) != 1 or not texts[0].get("text"):
                bad.append("exactly one non-blank text part is required")
            for r in refs:
                asset_id = ((r.get("image") or {}).get("assetId"))
                if asset_id is not None and (not isinstance(asset_id, str) or not asset_id.isdigit()):
                    bad.append("image.assetId must be a decimal string")
                if "role" in r:
                    bad.append("role is not accepted by the native API")
                if not asset_id and not (r.get("image") or {}).get("url"):
                    bad.append("reference_image needs image.assetId or image.url")
            if bad:
                self._send(400, json.dumps({
                    "code": "invalid_parameter", "message": "; ".join(bad)}).encode())
                return
            tid = str(987660000 + len(TASKS) + 1)
            TASKS[tid] = {"polls": 0}
            self._send(202, json.dumps({"id": tid}).encode())
            # Location 头由 _send 之前的 send_header 无法追加，故 202 不带 Location；
            # 客户端按 body.id 取任务号（官方示例同样以 body 为准）。
        elif MODE == "asset-sandai" and p == "/compatible/ark/api/v3/contents/generations/tasks":
            body = json.loads(raw or b"{}")
            content = body.get("content") or []
            # 与真实文档一致：必须 1 个 text；asset:// 引用须为 reference_image
            texts = [c for c in content if c.get("type") == "text"]
            refs = [c for c in content if c.get("type") == "image_url"]
            if len(texts) != 1 or not body.get("model") or not body.get("duration") \
                    or not body.get("ratio"):
                self._send(400, json.dumps({"error": {
                    "code": "MissingParameter", "type": "BadRequest",
                    "message": "model/content/duration/ratio are required"}}).encode())
                return
            if refs and refs[0].get("role") != "reference_image":
                self._send(400, json.dumps({"error": {
                    "code": "InvalidParameter", "type": "BadRequest",
                    "message": "role must be reference_image"}}).encode())
                return
            if body.get("resolution") not in (None, "1080p"):
                self._send(400, json.dumps({"error": {
                    "code": "InvalidParameter", "type": "BadRequest",
                    "message": "resolution only supports 1080p"}}).encode())
                return
            tid = str(987650000 + len(TASKS) + 1)
            TASKS[tid] = {"polls": 0}
            self._send(200, json.dumps({"id": tid}).encode())
        elif MODE == "asset-sdmax" and p in ("/v2/sd-max/assets", "/v2/db-sd-max/assets"):
            # 句柄族上传：URL 须公网 http(s)，AssetType 枚举校验；失败注入模拟素材拉取
            # 失败。双路径兼容：/v2/sd-max/assets（dreamina）与 /v2/db-sd-max/assets（doubao）
            global _FAIL_UPLOAD_LEFT
            body = json.loads(raw or b"{}")
            url_ = body.get("URL")
            atype = body.get("AssetType")
            if not isinstance(url_, str) or not url_.startswith(("http://", "https://")) \
                    or atype not in ("Image", "Video", "Audio"):
                status_code, data = _handle_error("invalid URL or AssetType", 400)
                self._send(status_code, json.dumps(data).encode())
                return
            if _FAIL_UPLOAD_LEFT > 0:
                _FAIL_UPLOAD_LEFT -= 1
                status_code, data = _handle_error("Failed to download media from the provided URL", 400)
                self._send(status_code, json.dumps(data).encode())
                return
            ASSET_SEQ["asset"] += 1
            hid = f"mva-{ASSET_SEQ['asset']:04d}"
            HANDLES[hid] = {
                "Id": hid,
                "Ref": f"asset://{hid}",
                "Status": "Processing",
                "AssetType": atype,
                "Name": body.get("Name") or None,
                "Model": None,
                "URL": url_,
                "Error": None,
            }
            self._send(200, json.dumps(_handle_ok(dict(HANDLES[hid]))).encode())
        elif p == "/v2/video/generate" and MODE == "asset-sdmax":
            # /v2 统一格式提交：content[]（text 必填 + asset:// 句柄引用），
            # 响应任务对象包在 {"task": {...}} 壳里；句柄引用不合法直接 400
            body = json.loads(raw or b"{}")
            content = body.get("content") or []
            text_ok = any(isinstance(i, dict) and i.get("type") == "text" and i.get("text") for i in content)
            ref = ""
            for item in content:
                url = ((item or {}).get("image_url") or {}).get("url", "")
                if isinstance(url, str) and url.startswith("asset://"):
                    ref = url[len("asset://"):]
            if not text_ok or not ref or ref not in HANDLES:
                self._send(400, json.dumps({
                    "error": {"message": f"invalid content or handle reference: {ref or '(none)'}",
                              "type": "invalid_request_error"},
                    "request_id": f"req-sdmax-{ASSET_SEQ['req']:04d}",
                }).encode())
                return
            ASSET_SEQ["task"] += 1
            tid = f"mvt-{ASSET_SEQ['task']:04d}"
            TASKS[tid] = {"handle_ref": ref}
            self._send(200, json.dumps({
                "task": {
                    "id": tid, "status": "pending", "model": body.get("model", ""),
                    "duration_seconds": body.get("duration", 5), "outputs": [], "error": None,
                },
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
            res = body.get("resolution", "768p")
            is_max = "max" in model.lower().replace("minimax", "").replace("mini-max", "")
            # 严格校验 MiniMax-H3-Max 不支持 2k（大小写都拒，官方枚举为小写）
            if is_max and res.lower() == "2k":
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
