"""素材库冒烟离线回归：本地 mock 网关（MOCK_MODE=asset）+ 子进程跑 asset_smoke.py。

运行：python -X utf8 _test/test_asset_smoke.py

覆盖：
  1) 完整 12 步：报告 12 条 PASS、留存清单齐全、mp4 落盘
  2) --skip-video：跳过视频两步，删除两步仍执行
  3) 缺 key：退出码 2
  4) 跨域媒体下载不带 Authorization
  5) 隔离删除：主 group/asset 仍在，临时资源已删
  6) 报告/日志不含完整 key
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
        "  resolution: \"720p\"\n"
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
            check("报告 12 条 PASS", report.count("✅ PASS") == 12, report)
            check("报告无 FAIL", "❌ FAIL" not in report)
            retained = json.loads((run_dir / "retained_assets.json").read_text(encoding="utf-8"))
            res = retained["metrics"]["retained"]
            check("留存清单有 group_id", str(res.get("group_id", "")).startswith("group-"))
            check("留存清单有 asset_id", str(res.get("asset_id", "")).startswith("asset-"))
            check("留存清单有 video_task_id", bool(res.get("video_task_id")))
            check("留存清单记录 video_url", str(res.get("video_url", "")).startswith("http"))
            check("顶层 verdict=pass", retained.get("verdict") == "pass")
            check("顶层 status=succeeded", retained.get("status") == "succeeded")
            check("details 12 条且全 PASS",
                  len(retained["details"]) == 12
                  and all(d["verdict"] == "PASS" for d in retained["details"]))
            check("每步保留 request_id",
                  len(retained["details"]) == 12
                  and all(d.get("request_id") or d.get("upstream_request_id")
                          for d in retained["details"]))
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
