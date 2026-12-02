"""素材库冒烟离线回归：本地 mock 网关（MOCK_MODE=asset）+ 子进程跑 asset_smoke.py。

运行：python -X utf8 _test/test_asset_smoke.py

覆盖：
  1) 完整 12+2 步：12 步 PASS + 人脸段 2 步 SKIP（未配置 face_image_url）、mp4 落盘
  2) --skip-video：跳过视频两步，删除两步仍执行
  3) 缺 key：退出码 2
  4) 跨域媒体下载不带 Authorization
  5) 隔离删除：主 group/asset 仍在，临时资源已删
  6) 报告/日志不含完整 key
  7) 失败不中止：CreateAsset 失败 → 依赖步 SKIP（注明前置），隔离删除照跑，exit 1
  8) ztuo 原生协议（MOCK_MODE=asset-ztuo + --protocol ztuo）：素材走 /api/v3/?Action=、
     提交体顶层 content（无 metadata 包装）、裸任务对象轮询出片、协议写入证据链
  9) 非法 --protocol：CLI choices 拦下，退出码 2
 10) 新灵犀协议（MOCK_MODE=asset-xinlingxi + --protocol xinlingxi）：素材走
     /api/v3/assets?Action=、列表请求体无 Filter 包装（mock 严格校验，出现即 422）、
     视频与 ztuo 同路径同报文
 11) 渠道怪癖容错（ASSET_MOCK_UPDATE_NO_ECHO + ASSET_MOCK_DEDUP_CREATE_URL，
     复现 LXRouter 实测行为）：Update 不回显改动字段 → 经 Get 复核判 PASS；
     CreateAsset 同组同 URL 去重返回主素材 Id → 第 11 步 FAIL 且跳过删除、
     主素材完好
 12) 火山官方直出（MOCK_MODE=asset-ark + --protocol ark）：直出 lite 2 步全 PASS、
     提交体纯文本 content（出现 image_url mock 即 400）、cgt- 任务号、
     methodology=direct-video-v1、跨域下载不带 Authorization
"""
import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import time
from pathlib import Path

sys.path.insert(0, ".")
sys.path.insert(0, "_test")

PASS, FAIL = [], []
KEY = "sk-asset-smoke-offline-1234567890"


def check(name, cond, detail=""):
    (PASS if cond else FAIL).append(name)
    print(("  ✅ " if cond else "  ❌ ") + name + (f"  {detail}" if detail and not cond else ""))


def wait_port(port, timeout=15):
    t0 = time.time()
    while time.time() - t0 < timeout:
        try:
            with socket.create_connection(("127.0.0.1", port), 0.5):
                return True
        except OSError:
            time.sleep(0.2)
    return False


def run_asset_smoke(port, out_root, extra_args=(), api_key=KEY):
    args = [sys.executable, "-X", "utf8", "asset_smoke.py",
            "--base-url", f"http://127.0.0.1:{port}",
            "--api-key", api_key,
            "--task-tag", "离线自检",
            "--config", str(Path(out_root) / "missing.yaml")]
    args += list(extra_args)
    return subprocess.run(args, capture_output=True, text=True, encoding="utf-8", timeout=180)


def make_config(out_root):
    """写一份临时配置：只改 output_root，其余用模板默认。"""
    cfg = Path(out_root) / "asset-smoke.yaml"
    cfg.write_text(
        "base_url: http://127.0.0.1:0\n"
        f"api_key: \"{KEY}\"\n"
        "task_tag: \"离线自检\"\n"
        f"output_root: \"{Path(out_root).as_posix()}/out\"\n"
        "video:\n"
        "  model: \"doubao-seedance-2-0-260128\"\n"
        "  prompt: \"离线自检\"\n"
        "  duration: 5\n"
        # 不显式写分辨率：同一 fixture 切换协议时跟随各协议默认值；显式值保留由配置回归覆盖。
        "  ratio: \"16:9\"\n"
        "asset:\n"
        "  test_image_url: \"https://example.test/test.png\"\n"
        "timeouts:\n"
        "  request: 10\n"
        "  asset_poll_timeout: 20\n"
        "  asset_poll_interval: 0\n"
        "  video_poll_timeout: 30\n"
        "  video_poll_interval: 0\n",
        encoding="utf-8")
    return cfg


def latest_run_dir(out_root):
    dirs = sorted((Path(out_root) / "out").glob("离线自检_*"), key=lambda p: p.name)
    return dirs[-1] if dirs else None


def main():
    port = 8933
    tmp = Path(tempfile.mkdtemp(prefix="asset-smoke-"))
    env = dict(os.environ, MOCK_MODE="asset")
    proc = subprocess.Popen([sys.executable, "-X", "utf8", "_test/mock_gateway.py", str(port)],
                            env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
    try:
        assert wait_port(port), "asset mock gateway not up"
        cfg = make_config(tmp)
        base_url = f"http://127.0.0.1:{port}"

        def run(extra=(), key=KEY):
            args = [sys.executable, "-X", "utf8", "asset_smoke.py",
                    "--config", str(cfg),
                    "--base-url", base_url,
                    "--api-key", key,
                    "--task-tag", "离线自检"] + list(extra)
            return subprocess.run(args, capture_output=True, text=True,
                                  encoding="utf-8", timeout=180)

        # ---- 1) 完整 12 步 ----
        print("[完整 12 步]")
        r = run()
        check("exit 0", r.returncode == 0, r.stdout[-1500:] + r.stderr[-1500:])
        run_dir = latest_run_dir(tmp)
        check("产物目录已创建", run_dir is not None)
        if run_dir:
            report = (run_dir / "smoke_report.md").read_text(encoding="utf-8")
            check("报告 12 条 PASS + 人脸段 2 条 SKIP", report.count("✅ PASS") == 12, report)
            check("报告无 FAIL", "❌ FAIL" not in report)
            retained = json.loads((run_dir / "retained_assets.json").read_text(encoding="utf-8"))
            res = retained["metrics"]["retained"]
            check("留存清单有 group_id", str(res.get("group_id", "")).startswith("group-"))
            check("留存清单有 asset_id", str(res.get("asset_id", "")).startswith("asset-"))
            check("留存清单有 video_task_id", bool(res.get("video_task_id")))
            check("留存清单记录 video_url", str(res.get("video_url", "")).startswith("http"))
            check("顶层 verdict=pass", retained.get("verdict") == "pass")
            check("顶层 status=succeeded", retained.get("status") == "succeeded")
            face = {d["case_id"]: d["verdict"] for d in retained["details"]
                    if d["case_id"] in ("create-face-asset", "face-render-download")}
            check("details 14 条：12 步 PASS + 人脸段 2 步 SKIP（未配置 face_image_url）",
                  len(retained["details"]) == 14
                  and face == {"create-face-asset": "SKIP", "face-render-download": "SKIP"}
                  and all(d["verdict"] == "PASS" for d in retained["details"]
                          if d["case_id"] not in face))
            check("每步保留 request_id（PASS 步；SKIP 步无请求豁免）",
                  len(retained["details"]) == 14
                  and all(d.get("request_id") or d.get("upstream_request_id")
                          for d in retained["details"] if d["verdict"] != "SKIP"))
            first = retained["details"][0]
            check("details 关键字段齐全",
                  all(k in first for k in ("artifact", "request_id", "case_id", "group",
                                           "expect", "verdict", "http_status", "latency_ms",
                                           "request_url", "request_body", "response_body")))
            check("artifact 指向 steps/ 文件",
                  (run_dir / first["artifact"]).exists())
            video_step = next(d for d in retained["details"] if d["case_id"] == "download-video")
            check("视频明细含 sha256 与字节数",
                  bool(video_step["videos"][0]["sha256"]) and video_step["videos"][0]["bytes"] > 0)
            check("metrics.video 已记录", retained["metrics"]["video"]["bytes"] > 0)
            video = run_dir / "generated_video.mp4"
            check("视频落盘且非空", video.exists() and video.stat().st_size > 0)
            log = (run_dir / "execution.log").read_text(encoding="utf-8")
            check("报告不含完整 key", KEY not in report)
            check("日志不含完整 key", KEY not in log)
            check("JSON 不含完整 key", KEY not in json.dumps(retained, ensure_ascii=False))
            check("JSON 顶层为英文键",
                  set(retained) == {"details", "effective_params", "error", "failures",
                                    "job_meta", "metrics", "notes", "status", "verdict"},
                  str(sorted(retained)))

            # ---- 4) 跨域媒体下载不带 Bearer ----
            audit = json.loads(subprocess.run(
                [sys.executable, "-X", "utf8", "-c",
                 f"import urllib.request;print(urllib.request.urlopen('{base_url}/__audit').read().decode())"],
                capture_output=True, text=True, encoding="utf-8").stdout)
            check("跨域媒体未被塞 Authorization",
                  all(h == "" for h in audit["media_auth"]), str(audit["media_auth"]))
            check("媒体请求确实发生过", len(audit["media_auth"]) >= 1)

            # ---- 5) 隔离删除 ----
            main_group = res["group_id"]
            main_asset = res["asset_id"]
            check("主素材组仍在", main_group in audit["groups"] and main_group not in audit["deleted"])
            check("主素材仍在", main_asset in audit["assets"] and main_asset not in audit["deleted"])
            temp_groups = [g for g in audit["deleted"] if g.startswith("group-") and g != main_group]
            temp_assets = [a for a in audit["deleted"] if a.startswith("asset-") and a != main_asset]
            check("临时素材组已删除", len(temp_groups) >= 1)
            check("临时素材已删除", len(temp_assets) >= 1)

        # ---- 2) --skip-video ----
        print("[--skip-video]")
        shutil.rmtree(tmp / "out", ignore_errors=True)
        r2 = run(["--skip-video"])
        check("skip-video exit 0", r2.returncode == 0, r2.stdout[-1200:] + r2.stderr[-1200:])
        run_dir2 = latest_run_dir(tmp)
        if run_dir2:
            report2 = (run_dir2 / "smoke_report.md").read_text(encoding="utf-8")
            check("skip-video 10 条 PASS", report2.count("✅ PASS") == 10, report2)
            check("skip-video 无 mp4", not (run_dir2 / "generated_video.mp4").exists())

        # 档案只承诺创建/读取：不发送列表、更新和删除请求，相关步骤注明不适用。
        print("[素材能力编排]")
        shutil.rmtree(tmp / "out", ignore_errors=True)
        supported = ["CreateAssetGroup", "GetAssetGroup", "CreateAsset", "GetAsset"]
        limited = run(["--skip-video", "--protocol-profile", json.dumps({"asset_operations": supported})])
        check("能力子集 exit 0", limited.returncode == 0, limited.stdout[-1000:] + limited.stderr[-500:])
        limited_dir = latest_run_dir(tmp)
        if limited_dir:
            details = json.loads((limited_dir / "retained_assets.json").read_text(encoding="utf-8"))["details"]
            by_case = {row["case_id"]: row for row in details}
            check("不支持的列表/更新/删除全部 SKIP", all(by_case[case]["verdict"] == "SKIP" for case in (
                "list-asset-groups", "update-asset-group", "list-assets", "update-asset",
                "delete-asset-isolated", "delete-asset-group-isolated")))
            check("不支持操作没有 HTTP 往返", all(not by_case[case].get("exchanges") for case in (
                "list-asset-groups", "update-asset-group", "delete-asset-isolated", "delete-asset-group-isolated")))

        # ---- 3) 缺 key ----
        print("[缺 key]")
        no_key_cfg = Path(tmp) / "asset-smoke-nokey.yaml"
        no_key_cfg.write_text(
            "base_url: http://127.0.0.1:0\n"
            "api_key: \"\"\n"
            "task_tag: \"离线自检\"\n"
            f"output_root: \"{Path(tmp).as_posix()}/out-nokey\"\n",
            encoding="utf-8")
        env_no_key = {k: v for k, v in os.environ.items() if k not in ("API_KEY", "SEEDANCE_API_KEY")}
        r3 = subprocess.run(
            [sys.executable, "-X", "utf8", "asset_smoke.py", "--config", str(no_key_cfg),
             "--base-url", base_url, "--api-key", ""],
            capture_output=True, text=True, encoding="utf-8", timeout=60, env=env_no_key)
        check("缺 key exit 2", r3.returncode == 2, f"rc={r3.returncode} {r3.stdout[-500:]}{r3.stderr[-500:]}")
        check("缺 key 有提示", "API Key" in (r3.stdout + r3.stderr))

        # ---- 7) 失败不中止：CreateAsset 首次失败 → 依赖步 SKIP、隔离删除照跑 ----
        print("[失败不中止]")
        shutil.rmtree(tmp / "out", ignore_errors=True)
        env_fail = dict(env, ASSET_MOCK_FAIL_CREATE_ASSET="1")
        fail_port = port + 1
        proc_fail = subprocess.Popen([sys.executable, "-X", "utf8", "_test/mock_gateway.py", str(fail_port)],
                                     env=env_fail, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
        try:
            assert wait_port(fail_port), "fail-inject mock gateway not up"
            rf = subprocess.run(
                [sys.executable, "-X", "utf8", "asset_smoke.py",
                 "--config", str(cfg),
                 "--base-url", f"http://127.0.0.1:{fail_port}",
                 "--api-key", KEY,
                 "--task-tag", "离线自检"],
                capture_output=True, text=True, encoding="utf-8", timeout=180)
            check("有失败时 exit 1", rf.returncode == 1, rf.stdout[-1200:] + rf.stderr[-1200:])
            run_dirf = latest_run_dir(tmp)
            if run_dirf:
                retained_f = json.loads((run_dirf / "retained_assets.json").read_text(encoding="utf-8"))
                by_id = {d["case_id"]: d["verdict"] for d in retained_f["details"]}
                check("失败步不中止，details 仍 14 条", len(retained_f["details"]) == 14, str(sorted(by_id)))
                check("素材组 4 步 PASS", all(by_id.get(x) == "PASS" for x in
                      ("create-asset-group", "list-asset-groups", "get-asset-group", "update-asset-group")), str(by_id))
                check("CreateAsset FAIL", by_id.get("create-asset") == "FAIL")
                check("依赖步 6~10 SKIP", all(by_id.get(x) == "SKIP" for x in
                      ("get-asset", "list-assets", "update-asset", "submit-video", "download-video")), str(by_id))
                check("隔离删除照跑 PASS", by_id.get("delete-asset-isolated") == "PASS"
                      and by_id.get("delete-asset-group-isolated") == "PASS", str(by_id))
                check("SKIP 注明前置原因", "前置 CreateAsset 失败" in next(
                    d["detail"] for d in retained_f["details"] if d["case_id"] == "get-asset"))
                check("顶层 verdict=fail", retained_f.get("verdict") == "fail")
                counts = retained_f["metrics"]["verdict_counts"]
                check("计数 PASS=6 FAIL=1 SKIP=7",
                      counts.get("PASS") == 6 and counts.get("FAIL") == 1 and counts.get("SKIP") == 7, str(counts))
        finally:
            proc_fail.terminate()
            try:
                proc_fail.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc_fail.kill()

        # ---- 8) ztuo 原生协议：/api/v3/?Action + 顶层 content 提交 + 裸任务对象轮询 ----
        print("[ztuo 协议]")
        shutil.rmtree(tmp / "out", ignore_errors=True)
        ztuo_port = port + 2
        proc_ztuo = subprocess.Popen([sys.executable, "-X", "utf8", "_test/mock_gateway.py", str(ztuo_port)],
                                     env=dict(os.environ, MOCK_MODE="asset-ztuo"),
                                     stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
        try:
            assert wait_port(ztuo_port), "ztuo mock gateway not up"
            rz = subprocess.run(
                [sys.executable, "-X", "utf8", "asset_smoke.py",
                 "--config", str(cfg),
                 "--base-url", f"http://127.0.0.1:{ztuo_port}",
                 "--api-key", KEY,
                 "--protocol", "ztuo",
                 "--task-tag", "离线自检"],
                capture_output=True, text=True, encoding="utf-8", timeout=180)
            check("ztuo 完整 12 步 exit 0", rz.returncode == 0, rz.stdout[-1500:] + rz.stderr[-1500:])
            run_dirz = latest_run_dir(tmp)
            if run_dirz:
                retained_z = json.loads((run_dirz / "retained_assets.json").read_text(encoding="utf-8"))
                by_idz = {d["case_id"]: d for d in retained_z["details"]}
                check("ztuo details 14 条：12 PASS + 人脸段 2 SKIP",
                      len(retained_z["details"]) == 14
                      and all(d["verdict"] == "PASS" for d in retained_z["details"]
                              if d["case_id"] not in ("create-face-asset", "face-render-download")))
                check("effective_params 记录协议", retained_z["effective_params"].get("protocol") == "ztuo")
                check("job_meta.target 记录协议",
                      retained_z["job_meta"].get("target", {}).get("api_protocol") == "ztuo")
                d1 = by_idz.get("create-asset-group", {})
                check("素材走 /api/v3/?Action=", "/api/v3/?Action=CreateAssetGroup" in d1.get("request_url", ""),
                      d1.get("request_url", ""))
                d9 = by_idz.get("submit-video", {})
                body9 = d9.get("request_body", "")
                check("视频提交走 ztuo 原生路径",
                      d9.get("request_url", "").endswith("/api/v3/contents/generations/tasks"),
                      d9.get("request_url", ""))
                check("ztuo 提交体为顶层 content（无 metadata 包装）",
                      '"content"' in body9 and "asset://" in body9 and '"metadata"' not in body9, body9[:300])
                d10 = by_idz.get("download-video", {})
                check("ztuo 出片已下载", d10.get("verdict") == "PASS"
                      and (run_dirz / "generated_video.mp4").exists())
                audit_z = json.loads(subprocess.run(
                    [sys.executable, "-X", "utf8", "-c",
                     f"import urllib.request;print(urllib.request.urlopen('http://127.0.0.1:{ztuo_port}/__audit').read().decode())"],
                    capture_output=True, text=True, encoding="utf-8").stdout)
                check("ztuo 跨域媒体未被塞 Authorization",
                      audit_z["media_auth"] and all(h == "" for h in audit_z["media_auth"]),
                      str(audit_z["media_auth"]))
        finally:
            proc_ztuo.terminate()
            try:
                proc_ztuo.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc_ztuo.kill()

        # ---- 12) 火山官方直出：直出 lite 2 步、纯文本提交、cgt- 任务号 ----
        print("[ark 官方直出]")
        shutil.rmtree(tmp / "out", ignore_errors=True)
        ark_port = port + 4
        proc_ark = subprocess.Popen([sys.executable, "-X", "utf8", "_test/mock_gateway.py", str(ark_port)],
                                    env=dict(os.environ, MOCK_MODE="asset-ark"),
                                    stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
        try:
            assert wait_port(ark_port), "ark mock gateway not up"
            ra = subprocess.run(
                [sys.executable, "-X", "utf8", "asset_smoke.py",
                 "--config", str(cfg),
                 "--base-url", f"http://127.0.0.1:{ark_port}",
                 "--api-key", KEY,
                 "--protocol", "ark",
                 # 该 mock 有意只接受纯文本直出（证明直出报文不带素材字段）；
                 # 参考图默认值会带 image_url，这里显式关闭以保留原断言口径。
                 "--reference-image-url", "off",
                 "--task-tag", "离线自检"],
                capture_output=True, text=True, encoding="utf-8", timeout=180)
            check("ark 直出 2 步 exit 0", ra.returncode == 0, ra.stdout[-1500:] + ra.stderr[-1500:])
            run_dira = latest_run_dir(tmp)
            if run_dira:
                retained_a = json.loads((run_dira / "retained_assets.json").read_text(encoding="utf-8"))
                by_ida = {d["case_id"]: d for d in retained_a["details"]}
                # 直出族模板 3 条：前两步实测、第 3 步被 off 显式关闭 → SKIP
                check("ark details 3 条：2 PASS + 参考图被 off 关闭",
                      len(retained_a["details"]) == 3
                      and all(d["verdict"] == "PASS" for d in retained_a["details"]
                              if d["case_id"] != "reference-image-render")
                      and {d["case_id"]: d["verdict"] for d in retained_a["details"]}
                          .get("reference-image-render") == "SKIP",
                      str([d["case_id"] + d["verdict"] for d in retained_a["details"]]))
                check("ark off 后证据里参考图为未启用",
                      str(retained_a.get("effective_params", {}).get("reference_image_url", "")) == "(未启用)",
                      str(retained_a.get("effective_params", {}).get("reference_image_url")))
                check("ark methodology=direct-video-v1",
                      retained_a.get("job_meta", {}).get("methodology_version") == "direct-video-v1",
                      str(retained_a.get("job_meta", {}).get("methodology_version")))
                d1a = by_ida.get("submit-video", {})
                body1 = d1a.get("request_body", "")
                check("ark 提交走官方 /api/v3 路径",
                      d1a.get("request_url", "").endswith("/api/v3/contents/generations/tasks"),
                      d1a.get("request_url", ""))
                check("ark 提交体为纯文本 content（无 image_url / 无 metadata）",
                      '"content"' in body1 and '"text"' in body1
                      and "image_url" not in body1 and '"metadata"' not in body1, body1[:300])
                check("ark 任务号为 cgt- 前缀",
                      str(retained_a.get("metrics", {}).get("video", {}).get("task_id", "")).startswith("cgt-"),
                      str(retained_a.get("metrics", {}).get("video", {})))
                d2a = by_ida.get("download-video", {})
                check("ark 出片已下载", d2a.get("verdict") == "PASS"
                      and (run_dira / "generated_video.mp4").exists())
                audit_a = json.loads(subprocess.run(
                    [sys.executable, "-X", "utf8", "-c",
                     f"import urllib.request;print(urllib.request.urlopen('http://127.0.0.1:{ark_port}/__audit').read().decode())"],
                    capture_output=True, text=True, encoding="utf-8").stdout)
                check("ark 跨域媒体未被塞 Authorization",
                      audit_a["media_auth"] and all(h == "" for h in audit_a["media_auth"]),
                      str(audit_a["media_auth"]))
        finally:
            proc_ark.terminate()
            try:
                proc_ark.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc_ark.kill()

        # ---- 10) 新灵犀协议：/api/v3/assets?Action + 顶层 GroupIds + 视频同 ztuo ----
        print("[xinlingxi 协议]")
        shutil.rmtree(tmp / "out", ignore_errors=True)
        xlx_port = port + 3
        proc_xlx = subprocess.Popen([sys.executable, "-X", "utf8", "_test/mock_gateway.py", str(xlx_port)],
                                    env=dict(os.environ, MOCK_MODE="asset-xinlingxi"),
                                    stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
        try:
            assert wait_port(xlx_port), "xinlingxi mock gateway not up"
            rx = subprocess.run(
                [sys.executable, "-X", "utf8", "asset_smoke.py",
                 "--config", str(cfg),
                 "--base-url", f"http://127.0.0.1:{xlx_port}",
                 "--api-key", KEY,
                 "--protocol", "xinlingxi",
                 "--task-tag", "离线自检"],
                capture_output=True, text=True, encoding="utf-8", timeout=180)
            check("xinlingxi 完整 12 步 exit 0", rx.returncode == 0, rx.stdout[-1500:] + rx.stderr[-1500:])
            run_dirx = latest_run_dir(tmp)
            if run_dirx:
                retained_x = json.loads((run_dirx / "retained_assets.json").read_text(encoding="utf-8"))
                by_idx = {d["case_id"]: d for d in retained_x["details"]}
                check("xinlingxi details 14 条：12 PASS + 人脸段 2 SKIP",
                      len(retained_x["details"]) == 14
                      and all(d["verdict"] == "PASS" for d in retained_x["details"]
                              if d["case_id"] not in ("create-face-asset", "face-render-download")))
                check("effective_params 记录协议", retained_x["effective_params"].get("protocol") == "xinlingxi")
                d1x = by_idx.get("create-asset-group", {})
                check("素材走 /api/v3/assets?Action=", "/api/v3/assets?Action=CreateAssetGroup" in d1x.get("request_url", ""),
                      d1x.get("request_url", ""))
                d2x = by_idx.get("list-asset-groups", {})
                check("列表素材组请求体无 Filter（mock 严格校验会 422）",
                      d2x.get("verdict") == "PASS" and '"Filter"' not in d2x.get("request_body", ""),
                      d2x.get("request_body", "")[:300])
                d7x = by_idx.get("list-assets", {})
                body7 = d7x.get("request_body", "")
                check("ListAssets 的 GroupIds 在顶层",
                      d7x.get("verdict") == "PASS" and '"GroupIds"' in body7 and '"Filter"' not in body7,
                      body7[:300])
                d9x = by_idx.get("submit-video", {})
                body9x = d9x.get("request_body", "")
                check("视频提交路径与 ztuo 同形",
                      d9x.get("request_url", "").endswith("/api/v3/contents/generations/tasks"),
                      d9x.get("request_url", ""))
                check("xinlingxi 提交体为顶层 content（无 metadata 包装）",
                      '"content"' in body9x and "asset://" in body9x and '"metadata"' not in body9x, body9x[:300])
                d10x = by_idx.get("download-video", {})
                check("xinlingxi 出片已下载", d10x.get("verdict") == "PASS"
                      and (run_dirx / "generated_video.mp4").exists())
                audit_x = json.loads(subprocess.run(
                    [sys.executable, "-X", "utf8", "-c",
                     f"import urllib.request;print(urllib.request.urlopen('http://127.0.0.1:{xlx_port}/__audit').read().decode())"],
                    capture_output=True, text=True, encoding="utf-8").stdout)
                check("xinlingxi 跨域媒体未被塞 Authorization",
                      audit_x["media_auth"] and all(h == "" for h in audit_x["media_auth"]),
                      str(audit_x["media_auth"]))
        finally:
            proc_xlx.terminate()
            try:
                proc_xlx.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc_xlx.kill()

        # ---- 11) 渠道怪癖容错：Update 不回显（复核 PASS）+ CreateAsset URL 去重（保护主素材） ----
        print("[渠道怪癖容错]")
        shutil.rmtree(tmp / "out", ignore_errors=True)
        quirk_port = port + 4
        proc_quirk = subprocess.Popen(
            [sys.executable, "-X", "utf8", "_test/mock_gateway.py", str(quirk_port)],
            env=dict(os.environ, MOCK_MODE="asset",
                     ASSET_MOCK_UPDATE_NO_ECHO="1", ASSET_MOCK_DEDUP_CREATE_URL="1"),
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
        try:
            assert wait_port(quirk_port), "quirk mock gateway not up"
            rq = subprocess.run(
                [sys.executable, "-X", "utf8", "asset_smoke.py",
                 "--config", str(cfg),
                 "--base-url", f"http://127.0.0.1:{quirk_port}",
                 "--api-key", KEY,
                 "--task-tag", "离线自检"],
                capture_output=True, text=True, encoding="utf-8", timeout=180)
            check("怪癖模式 exit 1（第 11 步判 FAIL）", rq.returncode == 1,
                  rq.stdout[-1200:] + rq.stderr[-1200:])
            run_dirq = latest_run_dir(tmp)
            if run_dirq:
                retained_q = json.loads((run_dirq / "retained_assets.json").read_text(encoding="utf-8"))
                by_idq = {d["case_id"]: d for d in retained_q["details"]}
                d4q = by_idq.get("update-asset-group", {})
                check("UpdateAssetGroup 不回显 → 复核 PASS",
                      d4q.get("verdict") == "PASS" and "复核" in str(d4q.get("detail", "")),
                      f"{d4q.get('verdict')} | {d4q.get('detail')}")
                d8q = by_idq.get("update-asset", {})
                check("UpdateAsset 不回显 → 复核 PASS",
                      d8q.get("verdict") == "PASS" and "复核" in str(d8q.get("detail", "")),
                      f"{d8q.get('verdict')} | {d8q.get('detail')}")
                d11q = by_idq.get("delete-asset-isolated", {})
                check("CreateAsset 去重返回主素材 → 第 11 步 FAIL 且拒绝删除",
                      d11q.get("verdict") == "FAIL" and "幂等去重" in str(d11q.get("error", "")),
                      f"{d11q.get('verdict')} | {d11q.get('error')}")
                main_asset_q = retained_q["metrics"]["retained"].get("asset_id", "")
                audit_q = json.loads(subprocess.run(
                    [sys.executable, "-X", "utf8", "-c",
                     f"import urllib.request;print(urllib.request.urlopen('http://127.0.0.1:{quirk_port}/__audit').read().decode())"],
                    capture_output=True, text=True, encoding="utf-8").stdout)
                check("主素材未被误删",
                      main_asset_q in audit_q["assets"] and main_asset_q not in audit_q["deleted"],
                      f"asset={main_asset_q} deleted={audit_q['deleted']}")
                check("其余 11 步无新增失败",
                      sum(1 for d in retained_q["details"] if d["verdict"] == "FAIL") == 1,
                      str({d["case_id"]: d["verdict"] for d in retained_q["details"]}))
        finally:
            proc_quirk.terminate()
            try:
                proc_quirk.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc_quirk.kill()

        # ---- 12) seedance-max 句柄族 lite 模板：4 步（上传→Active→句柄渲染→出片）----
        print("[seedance-max 句柄族]")
        shutil.rmtree(tmp / "out", ignore_errors=True)
        sdm_port = port + 5
        proc_sdm = subprocess.Popen([sys.executable, "-X", "utf8", "_test/mock_gateway.py", str(sdm_port)],
                                    env=dict(os.environ, MOCK_MODE="asset-sdmax"),
                                    stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
        try:
            assert wait_port(sdm_port), "sdmax mock gateway not up"

            def run_sdm(extra=(), protocol="seedance-max"):
                return subprocess.run(
                    [sys.executable, "-X", "utf8", "asset_smoke.py",
                     "--config", str(cfg),
                     "--base-url", f"http://127.0.0.1:{sdm_port}",
                     "--api-key", KEY,
                     "--protocol", protocol,
                     "--task-tag", "离线自检"] + list(extra),
                    capture_output=True, text=True, encoding="utf-8", timeout=180)

            rs = run_sdm()
            check("seedance-max lite 4 步 exit 0", rs.returncode == 0, rs.stdout[-1500:] + rs.stderr[-1500:])
            run_dirs_ = latest_run_dir(tmp)
            if run_dirs_:
                retained_s = json.loads((run_dirs_ / "retained_assets.json").read_text(encoding="utf-8"))
                by_ids_ = {d["case_id"]: d for d in retained_s["details"]}
                lite_face = {d["case_id"]: d["verdict"] for d in retained_s["details"]
                             if d["case_id"] in ("upload-face-asset", "face-render-download")}
                check("lite details 6 条：4 PASS + 人脸段 2 SKIP（未配置）",
                      len(retained_s["details"]) == 6
                      and lite_face == {"upload-face-asset": "SKIP", "face-render-download": "SKIP"}
                      and all(d["verdict"] == "PASS" for d in retained_s["details"]
                              if d["case_id"] not in lite_face),
                      str({d["case_id"]: d["verdict"] for d in retained_s["details"]}))
                check("lite 无删除步骤", all("delete" not in d["case_id"] for d in retained_s["details"]))
                check("lite 方法版本 handle-rest-asset-v1",
                      retained_s["job_meta"]["methodology_version"] == "handle-rest-asset-v1")
                check("lite target.protocol=handle-rest-asset",
                      retained_s["job_meta"]["target"]["protocol"] == "handle-rest-asset")
                check("notes 提及句柄自过期", any("7 天自过期" in n for n in retained_s.get("notes", [])))
                check("retained 有 mva- 句柄",
                      str(retained_s["metrics"]["retained"].get("handle_id", "")).startswith("mva-"))
                check("retained 提取上游官方任务号（metadata.id）",
                      str(retained_s["metrics"]["retained"].get("upstream_task_id", "")).startswith("cgt-"),
                      str(retained_s["metrics"]["retained"].get("upstream_task_id")))
                d4s_up = by_ids_.get("download-video", {})
                check("出片步骤明细含上游任务号",
                      "上游任务号: cgt-" in str(d4s_up.get("detail", "")),
                      d4s_up.get("detail"))
                d1s = by_ids_.get("upload-asset", {})
                check("上传走 /v2/sd-max/assets",
                      d1s.get("request_url", "").endswith("/v2/sd-max/assets"),
                      d1s.get("request_url", ""))
                d2s = by_ids_.get("get-asset-active", {})
                check("Active 轮询保留多次往返",
                      d2s.get("verdict") == "PASS" and (d2s.get("exchange_count") or 0) >= 2,
                      str(d2s.get("exchange_count")))
                d3s = by_ids_.get("submit-video", {})
                body3 = d3s.get("request_body", "")
                check("渲染提交走 /v2/video/generate 且带 asset://mva- 句柄（无 metadata 包装）",
                      d3s.get("request_url", "").endswith("/v2/video/generate")
                      and "asset://mva-" in body3 and '"metadata"' not in body3,
                      d3s.get("request_url", "") + " | " + body3[:200])
                check("task 壳提交响应成功提取任务 ID",
                      "TaskId: mvt-" in str(d3s.get("detail", "")), d3s.get("detail"))
                d4s = by_ids_.get("download-video", {})
                check("出片已下载且详情含 TaskId",
                      d4s.get("verdict") == "PASS" and "TaskId: mvt-" in str(d4s.get("detail", ""))
                      and (run_dirs_ / "generated_video.mp4").exists())
                audit_s = json.loads(subprocess.run(
                    [sys.executable, "-X", "utf8", "-c",
                     f"import urllib.request;print(urllib.request.urlopen('http://127.0.0.1:{sdm_port}/__audit').read().decode())"],
                    capture_output=True, text=True, encoding="utf-8").stdout)
                check("lite 跨域媒体未被塞 Authorization",
                      audit_s["media_auth"] and all(h == "" for h in audit_s["media_auth"]),
                      str(audit_s["media_auth"]))
                check("mock 句柄最终 Active",
                      any(h.get("Status") == "Active" for h in audit_s.get("handles", {}).values()),
                      str(audit_s.get("handles")))

            # skip_video：句柄 2 步 PASS + 出片 2 步 SKIP
            shutil.rmtree(tmp / "out", ignore_errors=True)
            rs2 = run_sdm(("--skip-video",))
            check("lite skip_video exit 0", rs2.returncode == 0, rs2.stdout[-1200:] + rs2.stderr[-1200:])
            run_dir_s2 = latest_run_dir(tmp)
            if run_dir_s2:
                retained_s2 = json.loads((run_dir_s2 / "retained_assets.json").read_text(encoding="utf-8"))
                counts_s2 = retained_s2["metrics"]["verdict_counts"]
                check("lite skip_video 2 PASS + 4 SKIP（视频步 3/4 + 人脸段 5/6 未配置跳过）",
                      counts_s2.get("PASS") == 2 and counts_s2.get("SKIP") == 4
                      and counts_s2.get("FAIL") == 0, str(counts_s2))
                check("lite skip_video 无 mp4", not (run_dir_s2 / "generated_video.mp4").exists())

            # doubao-seedance-max：与 seedance-max 完全同族，仅句柄路径多 db 前缀、模型不同
            shutil.rmtree(tmp / "out", ignore_errors=True)
            rs3 = run_sdm(protocol="doubao-seedance-max")
            check("doubao-seedance-max lite 4 步 exit 0",
                  rs3.returncode == 0, rs3.stdout[-1500:] + rs3.stderr[-1500:])
            run_dir_s3 = latest_run_dir(tmp)
            if run_dir_s3:
                retained_s3 = json.loads((run_dir_s3 / "retained_assets.json").read_text(encoding="utf-8"))
                by_id_s3 = {d["case_id"]: d for d in retained_s3["details"]}
                s3_face = {d["case_id"]: d["verdict"] for d in retained_s3["details"]
                           if d["case_id"] in ("upload-face-asset", "face-render-download")}
                check("doubao-seedance-max 6 条：4 PASS + 人脸段 2 SKIP（未配置）",
                      len(retained_s3["details"]) == 6
                      and s3_face == {"upload-face-asset": "SKIP", "face-render-download": "SKIP"}
                      and all(d["verdict"] == "PASS" for d in retained_s3["details"]
                              if d["case_id"] not in s3_face),
                      str({d["case_id"]: d["verdict"] for d in retained_s3["details"]}))
                d1s3 = by_id_s3.get("upload-asset", {})
                check("doubao 句柄走 /v2/db-sd-max/assets",
                      d1s3.get("request_url", "").endswith("/v2/db-sd-max/assets"),
                      d1s3.get("request_url", ""))
                d3s3 = by_id_s3.get("submit-video", {})
                check("doubao 渲染提交与 dreamina 同路径 /v2/video/generate",
                      d3s3.get("request_url", "").endswith("/v2/video/generate")
                      and "asset://mva-" in d3s3.get("request_body", ""),
                      d3s3.get("request_url", ""))
                check("doubao-seedance-max 出片已下载",
                      by_id_s3.get("download-video", {}).get("verdict") == "PASS"
                      and (run_dir_s3 / "generated_video.mp4").exists())
        finally:
            proc_sdm.terminate()
            try:
                proc_sdm.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc_sdm.kill()

        # ---- 12b) sandai multipart 族 lite 模板：3 步（multipart 上传 → 引用出片 → 下载）----
        print("[sandai multipart 族]")
        shutil.rmtree(tmp / "out", ignore_errors=True)
        sdp_port = port + 9
        proc_sdp = subprocess.Popen(
            [sys.executable, "-X", "utf8", "_test/mock_gateway.py", str(sdp_port)],
            env=dict(os.environ, MOCK_MODE="asset-sandai"),
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
        try:
            assert wait_port(sdp_port), "sandai mock gateway not up"
            # 该族需本地文件：直传仓库自带测试图，避开公网图床（离线自检）
            rsp = subprocess.run(
                [sys.executable, "-X", "utf8", "asset_smoke.py",
                 "--config", str(cfg),
                 "--base-url", f"http://127.0.0.1:{sdp_port}/compatible/ark",
                 "--asset-base-url", f"http://127.0.0.1:{sdp_port}",
                 "--api-key", KEY,
                 "--protocol", "sandai",
                 "--task-tag", "离线自检"],
                env=dict(os.environ, TEST_IMAGE_URL=str(Path("assets/test_image.png").resolve())),
                capture_output=True, text=True, encoding="utf-8", timeout=180)
            check("sandai lite exit 0", rsp.returncode == 0,
                  rsp.stdout[-1500:] + rsp.stderr[-1500:])
            run_dir_p = latest_run_dir(tmp)
            if run_dir_p:
                retained_p = json.loads((run_dir_p / "retained_assets.json").read_text(encoding="utf-8"))
                by_idp = {d["case_id"]: d for d in retained_p["details"]}
                check("sandai details 5 条：3 PASS + 人脸段 2 SKIP",
                      len(retained_p["details"]) == 5
                      and {d["case_id"]: d["verdict"] for d in retained_p["details"]
                           if d["case_id"] in ("upload-face-asset", "face-render-download")}
                      == {"upload-face-asset": "SKIP", "face-render-download": "SKIP"}
                      and all(d["verdict"] == "PASS" for d in retained_p["details"]
                              if d["case_id"] not in ("upload-face-asset", "face-render-download")),
                      str({d["case_id"]: d["verdict"] for d in retained_p["details"]}))
                check("sandai 上传走 multipart 到 /v1/assets",
                      by_idp.get("upload-asset", {}).get("request_url", "").endswith("/v1/assets")
                      and "multipart" in str(by_idp.get("upload-asset", {}).get("request_body", "")),
                      by_idp.get("upload-asset", {}).get("request_url", ""))
                check("sandai 提交走 /compatible/ark/api/v3/contents/generations/tasks",
                      by_idp.get("submit-video", {}).get("request_url", "").endswith(
                          "/compatible/ark/api/v3/contents/generations/tasks"),
                      by_idp.get("submit-video", {}).get("request_url", ""))
                dsv = by_idp.get("submit-video", {})
                check("sandai 出片用 asset:// 引用上传拿到的 id",
                      "asset://" in str(dsv.get("request_body", "")),
                      str(dsv.get("request_body", ""))[:200])
                check("sandai 出片已下载",
                      by_idp.get("download-video", {}).get("verdict") == "PASS"
                      and (run_dir_p / "generated_video.mp4").exists())
                check("sandai 无删除步骤（该族无公开删除契约）",
                      all("delete" not in d["case_id"] for d in retained_p["details"]))
                check("sandai 方法版本 multipart-asset-v1",
                      retained_p["job_meta"]["methodology_version"] == "multipart-asset-v1")
                check("sandai notes 提及无状态机",
                      any("没有 Processing/Active 轮询" in n for n in retained_p.get("notes", [])))
        finally:
            proc_sdp.terminate()
            try:
                proc_sdp.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc_sdp.kill()

        # ---- 12c) sandai-native 原生 /v2 族：同素材面，视频报文族不同 ----
        print("[sandai-native 原生 /v2 族]")
        shutil.rmtree(tmp / "out", ignore_errors=True)
        sdn_port = port + 12
        proc_sdn = subprocess.Popen(
            [sys.executable, "-X", "utf8", "_test/mock_gateway.py", str(sdn_port)],
            env=dict(os.environ, MOCK_MODE="asset-sandai-native"),
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
        try:
            assert wait_port(sdn_port), "sandai-native mock gateway not up"
            rsn = subprocess.run(
                [sys.executable, "-X", "utf8", "asset_smoke.py",
                 "--config", str(cfg),
                 "--base-url", f"http://127.0.0.1:{sdn_port}",
                 # 注册表把素材面钉在 https://api.sandai.cn（与视频同域），mock
                 # 端口必须显式覆盖，否则素材步会打到真实端点（漏这一行实测
                 # 会拿到真实 API 的 401 Unauthorized）。
                 "--asset-base-url", f"http://127.0.0.1:{sdn_port}",
                 "--api-key", KEY,
                 "--protocol", "sandai-native",
                 "--task-tag", "离线自检"],
                env=dict(os.environ, TEST_IMAGE_URL=str(Path("assets/test_image.png").resolve())),
                capture_output=True, text=True, encoding="utf-8", timeout=180)
            check("sandai-native lite exit 0", rsn.returncode == 0,
                  rsn.stdout[-1500:] + rsn.stderr[-1500:])
            run_dir_n = latest_run_dir(tmp)
            if run_dir_n:
                retained_n = json.loads((run_dir_n / "retained_assets.json").read_text(encoding="utf-8"))
                by_id_n = {d["case_id"]: d for d in retained_n["details"]}
                dsn = by_id_n.get("submit-video", {})
                check("sandai-native 详情 5 条：3 PASS + 人脸段 2 SKIP",
                      len(retained_n["details"]) == 5
                      and all(d["verdict"] == "PASS" for d in retained_n["details"]
                              if d["case_id"] not in ("upload-face-asset", "face-render-download")),
                      str({d["case_id"]: d["verdict"] for d in retained_n["details"]}))
                check("sandai-native 提交走 /v2/generations（202 亦判成功）",
                      dsn.get("verdict") == "PASS"
                      and dsn.get("request_url", "").endswith("/v2/generations"),
                      f"{dsn.get('request_url')} / {str(dsn.get('error'))[:200]}")
                body_n = str(dsn.get("request_body", ""))
                # 报文族断言：parts[]/aspectRatio 且不带方舟族的 content[]/ratio
                check("sandai-native 报文为 parts[] + aspectRatio（无 content[]/ratio）",
                      '"parts"' in body_n and '"aspectRatio"' in body_n
                      and '"content"' not in body_n and '"ratio"' not in body_n,
                      body_n[:300])
                check("sandai-native 素材引用用 parts[].image.assetId",
                      '"assetId"' in body_n and "asset://" not in body_n,
                      body_n[:300])
                check("sandai-native 出片已下载（output.videoUrl）",
                      by_id_n.get("download-video", {}).get("verdict") == "PASS"
                      and (run_dir_n / "generated_video.mp4").exists(),
                      str(by_id_n.get("download-video", {}).get("error"))[:200])
                check("sandai-native 方法版本 multipart-asset-v1",
                      retained_n["job_meta"]["methodology_version"] == "multipart-asset-v1")
        finally:
            proc_sdn.terminate()
            try:
                proc_sdn.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc_sdn.kill()

        # ---- 12d) sandai-native 取消态：canceled（单 L）必须立即判失败 ----
        # 若照抄 ark 族只认 cancelled（双 L），这里会一路轮询到超时（默认 600s）。
        # 用 --protocol-profile 把轮询超时压到 12s + 间隔 1s，超时判失败的话断言
        # 里的 error 会是"等待视频生成超时"而不是 canceled——两者可区分。
        print("[sandai-native 取消态]")
        shutil.rmtree(tmp / "out", ignore_errors=True)
        sdc_port = port + 13
        proc_sdc = subprocess.Popen(
            [sys.executable, "-X", "utf8", "_test/mock_gateway.py", str(sdc_port)],
            env=dict(os.environ, MOCK_MODE="asset-sandai-native",
                     ASSET_MOCK_SANDAI_CANCEL="1"),
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
        try:
            assert wait_port(sdc_port), "sandai-native cancel mock not up"
            cfg_c = tmp / "asset-smoke-cancel.yaml"
            # 必须自己带 output_root：自定义 cfg 不会继承主 cfg 的产物根目录，
            # 漏了就会把产物写进仓库默认 output/asset_smoke，latest_run_dir(tmp)
            # 找不到目录、断言被整段静默跳过（本用例第一版就这么漏了）。
            cfg_c.write_text(
                f"output_root: \"{Path(tmp).as_posix()}/out\"\n"
                "video:\n  duration: 5\n"
                "timeouts:\n  video_poll_timeout: 12\n  video_poll_interval: 1\n",
                encoding="utf-8")
            rsc = subprocess.run(
                [sys.executable, "-X", "utf8", "asset_smoke.py",
                 "--config", str(cfg_c),
                 "--base-url", f"http://127.0.0.1:{sdc_port}",
                 "--asset-base-url", f"http://127.0.0.1:{sdc_port}",
                 "--api-key", KEY,
                 "--protocol", "sandai-native",
                 "--task-tag", "离线自检"],
                env=dict(os.environ, TEST_IMAGE_URL=str(Path("assets/test_image.png").resolve())),
                capture_output=True, text=True, encoding="utf-8", timeout=120)
            run_dir_c = latest_run_dir(tmp)
            if run_dir_c:
                retained_c = json.loads((run_dir_c / "retained_assets.json").read_text(encoding="utf-8"))
                by_id_c = {d["case_id"]: d for d in retained_c["details"]}
                err_c = str(by_id_c.get("download-video", {}).get("error", ""))
                check("canceled 判失败且原因是取消（非轮询超时）",
                      by_id_c.get("download-video", {}).get("verdict") == "FAIL"
                      and "canceled" in err_c and "超时" not in err_c,
                      err_c[:300])
        finally:
            proc_sdc.terminate()
            try:
                proc_sdc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc_sdc.kill()

        # ---- 12e) magi-doubao 方舟报文中转网关：直出 2 步 ----
        print("[magi-doubao 直出族]")
        shutil.rmtree(tmp / "out", ignore_errors=True)
        mgd_port = port + 14
        proc_mgd = subprocess.Popen(
            [sys.executable, "-X", "utf8", "_test/mock_gateway.py", str(mgd_port)],
            env=dict(os.environ, MOCK_MODE="asset-magi-doubao"),
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
        try:
            assert wait_port(mgd_port), "magi-doubao mock not up"
            # Base URL 填到端点路径之前（/v2/llm），端点 /doubao/... 由注册表拼
            rmg = subprocess.run(
                [sys.executable, "-X", "utf8", "asset_smoke.py",
                 "--config", str(cfg),
                 "--base-url", f"http://127.0.0.1:{mgd_port}/v2/llm",
                 "--api-key", KEY,
                 "--protocol", "magi-doubao",
                 "--task-tag", "离线自检"],
                capture_output=True, text=True, encoding="utf-8", timeout=180)
            check("magi-doubao 直出 exit 0", rmg.returncode == 0,
                  rmg.stdout[-1500:] + rmg.stderr[-1500:])
            run_dir_mg = latest_run_dir(tmp)
            if run_dir_mg:
                retained_mg = json.loads((run_dir_mg / "retained_assets.json").read_text(encoding="utf-8"))
                by_id_mg = {d["case_id"]: d for d in retained_mg["details"]}
                check("magi-doubao 详情 3 条全 PASS（含默认参考图段）",
                      len(retained_mg["details"]) == 3
                      and all(d["verdict"] == "PASS" for d in retained_mg["details"]),
                      str({d["case_id"]: d["verdict"] for d in retained_mg["details"]}))
                dm = by_id_mg.get("submit-video", {})
                check("magi-doubao 提交走 /v2/llm/doubao/contents/generations/tasks",
                      dm.get("request_url", "").endswith("/v2/llm/doubao/contents/generations/tasks"),
                      dm.get("request_url", ""))
                body_mg = str(dm.get("request_body", ""))
                check("magi-doubao 报文为 content[]+ratio（方舟族）",
                      '"content"' in body_mg and '"ratio"' in body_mg
                      and '"parts"' not in body_mg and '"aspectRatio"' not in body_mg,
                      body_mg[:300])
                check("magi-doubao 自动带 1080p（该通道唯一档位）",
                      '"1080p"' in body_mg and "720p" not in body_mg, body_mg[:300])
                check("magi-doubao 出片已下载（content.video_url）",
                      by_id_mg.get("download-video", {}).get("verdict") == "PASS"
                      and (run_dir_mg / "generated_video.mp4").exists(),
                      str(by_id_mg.get("download-video", {}).get("error"))[:200])
                check("magi-doubao 方法版本 direct-video-v1",
                      retained_mg["job_meta"]["methodology_version"] == "direct-video-v1")
                check("magi-doubao 未传参考图时默认内置测试图自动启用（第 3 步 PASS）",
                      by_id_mg.get("reference-image-render", {}).get("verdict") == "PASS",
                      str({d["case_id"]: d["verdict"] for d in retained_mg["details"]}))
                ref_used = str(retained_mg.get("effective_params", {}).get("reference_image_url", ""))
                check("默认参考图来自仓库内置测试图",
                      ref_used.startswith("https://") and ref_used.endswith("/assets/test_image.png"),
                      ref_used)
        finally:
            proc_mgd.terminate()
            try:
                proc_mgd.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc_mgd.kill()

        # ---- 12e-2) magi-doubao 参考图段：配 reference_image_url 后第 3 步实测 ----
        print("[magi-doubao 参考图段]")
        shutil.rmtree(tmp / "out", ignore_errors=True)
        mgr_port = port + 15
        proc_mgr = subprocess.Popen(
            [sys.executable, "-X", "utf8", "_test/mock_gateway.py", str(mgr_port)],
            env=dict(os.environ, MOCK_MODE="asset-magi-doubao"),
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
        try:
            assert wait_port(mgr_port), "magi-doubao ref mock not up"
            rmg2 = subprocess.run(
                [sys.executable, "-X", "utf8", "asset_smoke.py",
                 "--config", str(cfg),
                 "--base-url", f"http://127.0.0.1:{mgr_port}/v2/llm",
                 "--api-key", KEY,
                 "--protocol", "magi-doubao",
                 "--reference-image-url", "https://cdn.example.test/ref.png",
                 "--task-tag", "离线自检"],
                capture_output=True, text=True, encoding="utf-8", timeout=240)
            check("magi-doubao 参考图段 exit 0", rmg2.returncode == 0,
                  rmg2.stdout[-1200:] + rmg2.stderr[-1200:])
            run_dir_r = latest_run_dir(tmp)
            if run_dir_r:
                retained_r = json.loads((run_dir_r / "retained_assets.json").read_text(encoding="utf-8"))
                by_id_r = {d["case_id"]: d for d in retained_r["details"]}
                check("magi-doubao 参考图段 3 步全 PASS",
                      len(retained_r["details"]) == 3
                      and all(d["verdict"] == "PASS" for d in retained_r["details"]),
                      str({d["case_id"]: d["verdict"] for d in retained_r["details"]}))
                dr = by_id_r.get("reference-image-render", {})
                # 该步把「提交→轮询→下载」收在同一步里，details[].request_body 落在
                # 最后一次交换（下载 GET，无 body）上。报文实体看 resources.request_payload
                # ——这是 build_payload 的原样输出，也正是要验证的东西。
                body_r = json.dumps(dr.get("resources", {}).get("request_payload", {}),
                                    ensure_ascii=False)
                check("参考图段落盘为 generated_video_reference.mp4",
                      (run_dir_r / "generated_video_reference.mp4").exists(),
                      dr.get("verdict", ""))
                check("参考图报文带 role=reference_image 与公网直链",
                      '"role": "reference_image"' in body_r
                      and "https://cdn.example.test/ref.png" in body_r,
                      body_r[:300])
                check("参考图段未走素材库（无 asset:// / assetId）",
                      "asset://" not in body_r and "assetId" not in body_r, body_r[:300])
                check("参考图段最后一次交换是媒体下载（GET 无 body）",
                      str(dr.get("request_body", "")) in ("", "None"),
                      str(dr.get("request_body", ""))[:100])
        finally:
            proc_mgr.terminate()
            try:
                proc_mgr.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc_mgr.kill()

        # ---- 12e-3) 查询 429 退避：不能一步判死 ----
        # 复现 2026-11-30 实测：网关上游读不到响应体 → 回 429 + read_response_body_failed，
        # 任务实际仍在渲染。客户端应退避重试而不是 FAIL。
        print("[查询 429 退避]")
        shutil.rmtree(tmp / "out", ignore_errors=True)
        rl_port = port + 16
        proc_rl = subprocess.Popen(
            [sys.executable, "-X", "utf8", "_test/mock_gateway.py", str(rl_port)],
            env=dict(os.environ, MOCK_MODE="asset-magi-doubao",
                     ASSET_MOCK_RATE_LIMIT="2"),
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
        try:
            assert wait_port(rl_port), "rate-limit mock not up"
            cfg_rl = tmp / "asset-smoke-ratelimit.yaml"
            cfg_rl.write_text(
                "output_root: '" + Path(tmp).as_posix() + "/out'\n"
                "timeouts:\n"
                "  video_poll_timeout: 90\n"
                "  video_poll_interval: 1\n",
                encoding="utf-8")
            rrl = subprocess.run(
                [sys.executable, "-X", "utf8", "asset_smoke.py",
                 "--config", str(cfg_rl),
                 "--base-url", f"http://127.0.0.1:{rl_port}/v2/llm",
                 "--api-key", KEY, "--protocol", "magi-doubao",
                 "--task-tag", "离线自检"],
                capture_output=True, text=True, encoding="utf-8", timeout=300)
            check("429 退避后仍跑通（不判死）", rrl.returncode == 0,
                  rrl.stdout[-1500:] + rrl.stderr[-1500:])
            run_dir_rl = latest_run_dir(tmp)
            if run_dir_rl:
                ret_rl = json.loads((run_dir_rl / "retained_assets.json").read_text(encoding="utf-8"))
                by_rl = {d["case_id"]: d for d in ret_rl["details"]}
                check("限流 2 次后 download-video 仍 PASS",
                      by_rl.get("download-video", {}).get("verdict") == "PASS",
                      str(by_rl.get("download-video", {}).get("error"))[:300])
                check("退避未把限流误报成渠道不可用",
                      "429" not in str(by_rl.get("download-video", {}).get("error", "")),
                      str(by_rl.get("download-video", {}).get("error"))[:200])
        finally:
            proc_rl.terminate()
            try:
                proc_rl.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc_rl.kill()

        # ---- 12g) sky-video（SP AI）：Idempotency-Key 必填 + data[].url 出片 ----
        print("[sky-video 直出族]")
        shutil.rmtree(tmp / "out", ignore_errors=True)
        sky_port = port + 17
        proc_sky = subprocess.Popen(
            [sys.executable, "-X", "utf8", "_test/mock_gateway.py", str(sky_port)],
            env=dict(os.environ, MOCK_MODE="asset-skyvideo"),
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
        try:
            assert wait_port(sky_port), "sky-video mock not up"
            rsky = subprocess.run(
                [sys.executable, "-X", "utf8", "asset_smoke.py",
                 "--config", str(cfg),
                 "--base-url", f"http://127.0.0.1:{sky_port}",
                 "--api-key", KEY,
                 "--protocol", "sky-video",
                 "--task-tag", "离线自检"],
                capture_output=True, text=True, encoding="utf-8", timeout=240)
            check("sky-video 直出 exit 0（Idempotency-Key 被接受）", rsky.returncode == 0,
                  rsky.stdout[-1200:] + rsky.stderr[-1200:])
            run_dir_sky = latest_run_dir(tmp)
            if run_dir_sky:
                ret_sky = json.loads((run_dir_sky / "retained_assets.json").read_text(encoding="utf-8"))
                by_sky = {d["case_id"]: d for d in ret_sky["details"]}
                ds = by_sky.get("submit-video", {})
                check("sky-video 提交走 /openapi/v1/videos/generations",
                      ds.get("request_url", "").endswith("/openapi/v1/videos/generations"),
                      ds.get("request_url", ""))
                hdr = ds.get("request_headers") or {}
                check("sky-video 提交带 Idempotency-Key（1–128 位合法字符）",
                      bool(hdr.get("idempotency-key")),
                      str(hdr)[:200])
                body_sky = str(ds.get("request_body", ""))
                check("sky-video 报文为方舟族 content[]+ratio（无 parts/aspectRatio）",
                      '"content"' in body_sky and '"ratio"' in body_sky
                      and '"parts"' not in body_sky and "aspectRatio" not in body_sky,
                      body_sky[:300])
                check("sky-video 出片从 data[].url 提取并下载",
                      by_sky.get("download-video", {}).get("verdict") == "PASS"
                      and (run_dir_sky / "generated_video.mp4").exists(),
                      str(by_sky.get("download-video", {}).get("error"))[:200])
                check("sky-video 默认参考图段 3 步全 PASS",
                      len(ret_sky["details"]) == 3
                      and all(d["verdict"] == "PASS" for d in ret_sky["details"]),
                      str({d["case_id"]: d["verdict"] for d in ret_sky["details"]}))
        finally:
            proc_sky.terminate()
            try:
                proc_sky.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc_sky.kill()

        # ---- 12h) sky-video 终态 timeout：必须立即判失败，不能空转到轮询超时 ----
        print("[sky-video timeout 终态]")
        shutil.rmtree(tmp / "out", ignore_errors=True)
        skt_port = port + 18
        proc_skt = subprocess.Popen(
            [sys.executable, "-X", "utf8", "_test/mock_gateway.py", str(skt_port)],
            env=dict(os.environ, MOCK_MODE="asset-skyvideo", ASSET_MOCK_SKYVIDEO_TIMEOUT="1"),
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
        try:
            assert wait_port(skt_port), "sky-video timeout mock not up"
            cfg_skt = tmp / "asset-smoke-skytimeout.yaml"
            cfg_skt.write_text(
                "output_root: '" + Path(tmp).as_posix() + "/out'\n"
                "timeouts:\n"
                "  video_poll_timeout: 30\n"
                "  video_poll_interval: 1\n",
                encoding="utf-8")
            rskt = subprocess.run(
                [sys.executable, "-X", "utf8", "asset_smoke.py",
                 "--config", str(cfg_skt),
                 "--base-url", f"http://127.0.0.1:{skt_port}",
                 "--api-key", KEY, "--protocol", "sky-video",
                 "--task-tag", "离线自检"],
                capture_output=True, text=True, encoding="utf-8", timeout=180)
            run_dir_skt = latest_run_dir(tmp)
            if run_dir_skt:
                ret_skt = json.loads((run_dir_skt / "retained_assets.json").read_text(encoding="utf-8"))
                by_skt = {d["case_id"]: d for d in ret_skt["details"]}
                err_skt = str(by_skt.get("download-video", {}).get("error", ""))
                check("timeout 终态立即判失败（非本地轮询超时）",
                      by_skt.get("download-video", {}).get("verdict") == "FAIL"
                      and "timeout" in err_skt and "等待视频生成超时" not in err_skt,
                      err_skt[:300])
        finally:
            proc_skt.terminate()
            try:
                proc_skt.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc_skt.kill()

        # ---- 12f) magi-doubao 缺 Base URL / 误含端点路径 → 退出码 2 ----
        print("[magi-doubao Base URL 防呆]")
        for label, extra in (
            ("缺 Base URL", []),
            ("Base URL 含端点路径", ["--base-url", "https://x.test/v2/llm/doubao/contents/generations"]),
        ):
            rr = subprocess.run(
                [sys.executable, "-X", "utf8", "asset_smoke.py",
                 "--config", str(cfg), "--api-key", KEY,
                 "--protocol", "magi-doubao", "--task-tag", "离线自检"] + extra,
                capture_output=True, text=True, encoding="utf-8", timeout=120)
            check(f"magi-doubao {label} → exit 2", rr.returncode == 2,
                  f"code={rr.returncode} {rr.stderr[-400:]}")

        # ---- 13) 句柄上传失败：失败不中止，后续三步 SKIP ----
        print("[句柄上传失败]")
        shutil.rmtree(tmp / "out", ignore_errors=True)
        sdmf_port = port + 6
        proc_sdmf = subprocess.Popen(
            [sys.executable, "-X", "utf8", "_test/mock_gateway.py", str(sdmf_port)],
            env=dict(os.environ, MOCK_MODE="asset-sdmax", ASSET_MOCK_FAIL_UPLOAD="1"),
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
        try:
            assert wait_port(sdmf_port), "sdmax fail mock gateway not up"
            rsf = subprocess.run(
                [sys.executable, "-X", "utf8", "asset_smoke.py",
                 "--config", str(cfg),
                 "--base-url", f"http://127.0.0.1:{sdmf_port}",
                 "--api-key", KEY,
                 "--protocol", "seedance-max",
                 "--task-tag", "离线自检"],
                capture_output=True, text=True, encoding="utf-8", timeout=180)
            check("上传失败 exit 1", rsf.returncode == 1, rsf.stdout[-1200:] + rsf.stderr[-1200:])
            run_dirf = latest_run_dir(tmp)
            if run_dirf:
                retained_f2 = json.loads((run_dirf / "retained_assets.json").read_text(encoding="utf-8"))
                by_idf = {d["case_id"]: d for d in retained_f2["details"]}
                check("上传步 FAIL（含渠道 message）",
                      by_idf.get("upload-asset", {}).get("verdict") == "FAIL"
                      and "Failed to download media" in str(by_idf.get("upload-asset", {}).get("error", "")),
                      str(by_idf.get("upload-asset", {}).get("error")))
                check("2~4 步 SKIP 注明前置原因",
                      all(by_idf.get(x, {}).get("verdict") == "SKIP"
                          for x in ("get-asset-active", "submit-video", "download-video"))
                      and all("前置 UploadAsset 失败" in str(by_idf.get(x, {}).get("detail", ""))
                              for x in ("get-asset-active", "submit-video"))
                      and "前置视频提交失败" in str(by_idf.get("download-video", {}).get("detail", "")),
                      str({d["case_id"]: (d["verdict"], d.get("detail")) for d in retained_f2["details"]}))
                counts_f2 = retained_f2["metrics"]["verdict_counts"]
                check("计数 PASS=0 FAIL=1 SKIP=5",
                      counts_f2.get("PASS") == 0 and counts_f2.get("FAIL") == 1
                      and counts_f2.get("SKIP") == 5, str(counts_f2))
                check("顶层 verdict=fail", retained_f2.get("verdict") == "fail")
        finally:
            proc_sdmf.terminate()
            try:
                proc_sdmf.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc_sdmf.kill()

        # ---- 9) 非法协议名：CLI choices 拦下（exit 2） ----
        print("[非法协议]")
        rb = subprocess.run(
            [sys.executable, "-X", "utf8", "asset_smoke.py",
             "--config", str(cfg), "--base-url", base_url, "--api-key", KEY,
             "--protocol", "bogus", "--task-tag", "离线自检"],
            capture_output=True, text=True, encoding="utf-8", timeout=60)
        check("非法 --protocol exit 2", rb.returncode == 2, f"rc={rb.returncode} {rb.stderr[-300:]}")

    finally:
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()
        shutil.rmtree(tmp, ignore_errors=True)

    print(f"\n通过 {len(PASS)} / {len(PASS) + len(FAIL)}")
    if FAIL:
        print("失败: " + ", ".join(FAIL))
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
