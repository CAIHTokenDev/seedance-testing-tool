"""离线测试 newapi_smoke.py 全流程：本地 mock 网关 + 冒烟脚本子进程。

覆盖十种场景：
  1) 显式 --api-type ark（ark 网关）
  2) --base-url 直连不指定 type → 默认 auto 自动适配（openai 网关）
  3) 显式 --api-type ark 但网关是 openai → 404 自动回退其余候选
  4) 渠道只收 720p（400 invalid_resolution）→ 打印上限 + 摸底命令
  5) --resolution 720p 重试 → 相对请求足额，并提示渠道上限
  6) config 目标级 resolution: 720p → 冒烟不传 --resolution 也按 720p 请求
  7) 显式 --api-type ark-lytokens → 严格 JSON 报文，平台 ID 轮询与实测
  8) config 选择 ark-lytokens → 正常生成和评估
  9) 严格 lytokens 网关不通过 auto 隐式移除 fps
  10) ark-lytokens 遇到 404 不自动回退
"""
import os
import socket
import subprocess
import sys
import time


def wait_port(port, timeout=15):
    t0 = time.time()
    while time.time() - t0 < timeout:
        try:
            with socket.create_connection(("127.0.0.1", port), 0.5):
                return True
        except OSError:
            time.sleep(0.3)
    return False


def run_smoke(args, timeout=120):
    return subprocess.run(
        [sys.executable, "-X", "utf8", "newapi_smoke.py"] + args,
        capture_output=True, text=True, encoding="utf-8", timeout=timeout,
    )


def report(name, out, checks):
    print(f"---- {name} ----")
    print(out)
    ok = True
    for n, c in checks:
        print(("  ✅ " if c else "  ❌ ") + n)
        ok = ok and c
    return ok


def main():
    procs = []
    try:
        # 网关 1：ark 模式（显式 ark 测试沿用）
        procs.append(subprocess.Popen(
            [sys.executable, "-X", "utf8", "_test/mock_gateway.py", "8910"],
            env=dict(os.environ, MOCK_MODE="ark"),
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT))
        assert wait_port(8910), "ark gateway not up"
        r1 = run_smoke(["--base-url", "http://127.0.0.1:8910/v1",
                        "--key", "sk-test", "--model", "doubao-seedance-2-5-260628",
                        "--api-type", "ark"])
        ok1 = report("explicit ark", r1.stdout or "", [
            ("key 有效", "key 有效" in (r1.stdout or "")),
            ("模型在列", "doubao-seedance-2-5-260628" in (r1.stdout or "")),
            ("协议类型打印", "协议类型: ark" in (r1.stdout or "")),
            ("提交路径打印", "提交路径" in (r1.stdout or "")),
            ("任务提交", "任务已提交" in (r1.stdout or "")),
            ("ffprobe 实测段", "分辨率" in (r1.stdout or "")),
            ("token 计费核对打印", "token计费" in (r1.stdout or "")),
            ("token 计费正常", "✅" in (r1.stdout or "") and "推算" in (r1.stdout or "")),
            ("参数足额通过", "单发参数足额" in (r1.stdout or "")),
        ]) and r1.returncode == 0

        # 网关 2：openai 模式（auto 自动适配 + 错填回退测试）
        procs.append(subprocess.Popen(
            [sys.executable, "-X", "utf8", "_test/mock_gateway.py", "8911"],
            env=dict(os.environ, MOCK_MODE="openai"),
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT))
        assert wait_port(8911), "openai gateway not up"

        r2 = run_smoke(["--base-url", "http://127.0.0.1:8911/v1",
                        "--key", "sk-test", "--model", "doubao-seedance-2-5-260628"])
        ok2 = report("auto detect (default)", r2.stdout or "", [
            ("默认 auto", "auto（自动适配）" in (r2.stdout or "")),
            ("自动适配过程打印", "自动适配" in (r2.stdout or "")),
            ("命中 openai_video", "协议自动适配命中: openai_video" in (r2.stdout or "")),
            ("提交路径命中 /video/generations", "POST /video/generations" in (r2.stdout or "")),
            ("config 固化建议", "固化" in (r2.stdout or "") and "openai_video" in (r2.stdout or "")),
            ("token 计费核对（vshiai 双层嵌套 usage）", "token计费" in (r2.stdout or "")),
            ("参数足额通过", "单发参数足额" in (r2.stdout or "")),
        ]) and r2.returncode == 0

        r3 = run_smoke(["--base-url", "http://127.0.0.1:8911/v1",
                        "--key", "sk-test", "--model", "doubao-seedance-2-5-260628",
                        "--api-type", "ark"])
        ok3 = report("wrong type 404 fallback", r3.stdout or "", [
            ("404 回退提示", "404" in (r3.stdout or "") and "候选" in (r3.stdout or "")),
            ("回退命中 openai_video", "回退命中: openai_video" in (r3.stdout or "")),
            ("固化建议", "固化" in (r3.stdout or "")),
            ("参数足额通过", "单发参数足额" in (r3.stdout or "")),
        ]) and r3.returncode == 0

        # 网关 3：cap720 模式（渠道只收 720p，模拟 400 invalid_resolution）
        procs.append(subprocess.Popen(
            [sys.executable, "-X", "utf8", "_test/mock_gateway.py", "8912"],
            env=dict(os.environ, MOCK_MODE="cap720"),
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT))
        assert wait_port(8912), "cap720 gateway not up"

        r4 = run_smoke(["--base-url", "http://127.0.0.1:8912/v1",
                        "--key", "sk-test", "--model", "doubao-seedance-2-5-260628",
                        "--api-type", "ark"])
        ok4 = report("resolution cap rejected", r4.stdout or "", [
            ("渠道拒绝 1080p", "渠道拒绝 1080p" in (r4.stdout or "")),
            ("上限 720p 解析", "分辨率上限 720p" in (r4.stdout or "")),
            ("摸底建议命令", "--resolution 720p" in (r4.stdout or "")),
            ("key 不回显", "sk-test" not in (r4.stdout or "")),
        ]) and r4.returncode == 1

        r5 = run_smoke(["--base-url", "http://127.0.0.1:8912/v1",
                        "--key", "sk-test", "--model", "doubao-seedance-2-5-260628",
                        "--api-type", "ark", "--resolution", "720p"])
        ok5 = report("retry at 720p", r5.stdout or "", [
            ("相对 720p 请求足额", "相对 720p 请求参数足额" in (r5.stdout or "")),
            ("提示测试分辨率与全量适配方法", "当前测试分辨率 720p" in (r5.stdout or "")
             and "resolution: 720p" in (r5.stdout or "")),
            ("提示全量会被拒", "全量" in (r5.stdout or "")),
            ("请求分辨率打印", "请求 1280×720" in (r5.stdout or "")),
            ("token 计费核对打印", "token计费" in (r5.stdout or "")),
        ]) and r5.returncode == 0

        # 场景 6：config 目标级 resolution: 720p → 不传 --resolution 也按 720p 请求
        cfgp = "_test/tmp_res720.yaml"
        with open(cfgp, "w", encoding="utf-8") as f:
            f.write(
                "models:\n"
                "  - channel: cap720ch\n"
                "    base_url: http://127.0.0.1:8912/v1\n"
                "    api_key: sk-test\n"
                "    model: doubao-seedance-2-5-260628\n"
                "    resolution: 720p\n"
                "    api: { type: ark }\n")
        try:
            r6 = run_smoke(["--config", cfgp])
            ok6 = report("config resolution 720p", r6.stdout or "", [
                ("分辨率来自 config", "测试分辨率: 720p" in (r6.stdout or "")),
                ("按 720p 请求", "请求 1280×720" in (r6.stdout or "")),
                ("相对请求足额", "相对 720p 请求参数足额" in (r6.stdout or "")),
                ("key 不回显", "sk-test" not in (r6.stdout or "")),
            ]) and r6.returncode == 0
        finally:
            if os.path.exists(cfgp):
                os.remove(cfgp)

        # 网关 4：lytokens 严格报文，只能显式选择专用协议
        procs.append(subprocess.Popen(
            [sys.executable, "-X", "utf8", "_test/mock_gateway.py", "8913"],
            env=dict(os.environ, MOCK_MODE="lytokens"),
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT))
        assert wait_port(8913), "lytokens gateway not up"
        lyargs = ["--base-url", "http://127.0.0.1:8913/v1",
                  "--key", "sk-test", "--model", "doubao-seedance-2-5-260628"]
        r7 = run_smoke(lyargs + ["--api-type", "ark-lytokens"])
        ok7 = report("explicit ark-lytokens", (r7.stdout or "") + (r7.stderr or ""), [
            ("新协议类型打印", "协议类型: ark-lytokens" in r7.stdout),
            ("使用 Ark 路径", "提交路径: /contents/generations/tasks" in r7.stdout),
            ("平台任务 ID", "任务已提交: video_task_" in r7.stdout),
            ("帧率标注为评估期望", "评估期望 24fps，未发送 fps 参数" in r7.stdout),
            ("严格网关接受报文，轮询出片并实测通过", "单发参数足额" in r7.stdout),
        ]) and r7.returncode == 0

        import tempfile
        with tempfile.TemporaryDirectory() as tmp:
            cfgp = os.path.join(tmp, "lytokens.yaml")
            with open(cfgp, "w", encoding="utf-8") as f:
                f.write("models:\n- channel: lytokens\n"
                        "  base_url: http://127.0.0.1:8913/v1\n"
                        "  api_key: sk-test\n  model: doubao-seedance-2-5-260628\n"
                        "  resolution: 1080p\n"
                        "  api: {type: ark-lytokens, poll_interval_s: 1}\n")
            r8 = run_smoke(["--config", cfgp])
        ok8 = report("config ark-lytokens", (r8.stdout or "") + (r8.stderr or ""), [
            ("配置识别新协议", "协议类型: ark-lytokens" in r8.stdout),
            ("参数足额通过", "单发参数足额" in r8.stdout),
        ]) and r8.returncode == 0

        r9 = run_smoke(lyargs)
        ok9 = report("auto never drops fps for lytokens", (r9.stdout or "") + (r9.stderr or ""), [
            ("通用 Ark 报文仍被严格网关拒绝", "video_parameter_not_supported" in r9.stderr),
            ("不自动切到专用协议", "任务已提交" not in r9.stdout),
        ]) and r9.returncode == 4

        r10 = run_smoke(["--base-url", "http://127.0.0.1:8911/v1",
                         "--key", "sk-test", "--model", "doubao-seedance-2-5-260628",
                         "--api-type", "ark-lytokens"])
        ok10 = report("ark-lytokens 404 without fallback", (r10.stdout or "") + (r10.stderr or ""), [
            ("404 明确失败", "404" in r10.stderr),
            ("不回退到通用协议", "自动尝试" not in r10.stdout and "任务已提交" not in r10.stdout),
        ]) and r10.returncode == 4

        sys.exit(0 if all((ok1, ok2, ok3, ok4, ok5, ok6, ok7, ok8, ok9, ok10)) else 1)
    finally:
        for p in procs:
            p.kill()


if __name__ == "__main__":
    main()
