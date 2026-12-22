"""离线回归测试：本地 mock 网关 + 显式协议类型客户端 + 评分 + 配置加载。

运行：python -X utf8 _test/test_offline.py
"""
import os
import subprocess
import sys
import time
from pathlib import Path

sys.path.insert(0, ".")
sys.path.insert(0, "_test")

PASS, FAIL = [], []


def check(name, cond, detail=""):
    (PASS if cond else FAIL).append(name)
    print(("  ✅ " if cond else "  ❌ ") + name + (f"  {detail}" if detail and not cond else ""))


def wait_port(port, timeout=15):
    import socket
    t0 = time.time()
    while time.time() - t0 < timeout:
        try:
            with socket.create_connection(("127.0.0.1", port), 0.5):
                return True
        except OSError:
            time.sleep(0.2)
    return False


def run_gateway(mode, port):
    env = dict(os.environ, MOCK_MODE=mode)
    p = subprocess.Popen([sys.executable, "-X", "utf8", "_test/mock_gateway.py", str(port)],
                         env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
    assert wait_port(port), f"gateway {mode} not up"
    return p


def mk_target(port, api_type, submit_path=""):
    from seedance_tester.config import Target, ApiConf
    return Target(channel="t", base_url=f"http://127.0.0.1:{port}/v1",
                  model="doubao-seedance-2-5-260628", api_key="sk-test",
                  api=ApiConf(type=api_type, submit_path=submit_path,
                              poll_interval_s=1, max_wait_s=30))


def test_config():
    print("[config]")
    from seedance_tester.config import load_config
    os.environ["SEEDANCE_API_KEY"] = "sk-envtest"
    cfg = load_config("configs/quality-check/caih.yaml")
    check("caih.yaml loads with 1 target", len(cfg.targets) == 1)
    t = cfg.targets[0]
    check("env var expansion for api_key", t.api_key == "sk-envtest")
    check("base_url keeps /v1", t.base_url.endswith("/v1"))
    check("model name", t.model == "doubao-seedance-2-5-260628")
    check("explicit api.type ark", t.api.type == "ark")
    cfg2 = load_config("configs/quality-check/demo.yaml")
    check("demo.yaml loads 2 mock targets",
          len(cfg2.targets) == 2 and all(t.api.type == "mock" for t in cfg2.targets))
    cfg3 = load_config("configs/quality-check/quality-check.example.yaml")
    check("example.yaml loads", len(cfg3.targets) >= 1)
    check("example target has caih sample", cfg3.targets[0].channel == "caih")
    del os.environ["SEEDANCE_API_KEY"]

    # api.type 缺失/非法 → 明确报错
    import tempfile, yaml
    bad = tempfile.NamedTemporaryFile("w", suffix=".yaml", delete=False, encoding="utf-8")
    bad.write("models:\n- channel: x\n  base_url: http://x/v1\n  model: m\n  api: {type: auto}\n")
    bad.close()
    try:
        load_config(bad.name)
        check("invalid api.type rejected", False, "no error raised")
    except ValueError as e:
        check("invalid api.type rejected w/ hint", "ark" in str(e) and "openai_video" in str(e))
    os.unlink(bad.name)

    # resolution：目标级指定 + 未填为 None + run 段已移除（报错引导迁移） + 非法值明确报错
    res = tempfile.NamedTemporaryFile("w", suffix=".yaml", delete=False, encoding="utf-8")
    res.write("models:\n"
              "- channel: a\n  base_url: http://a/v1\n  model: m1\n  api: {type: ark}\n"
              "  resolution: 1080p\n"
              "- channel: b\n  base_url: http://b/v1\n  model: m2\n  api: {type: ark}\n")
    res.close()
    cfg4 = load_config(res.name)
    check("目标级 resolution 解析、未填为 None",
          cfg4.targets[0].resolution == "1080p" and cfg4.targets[1].resolution is None)
    os.unlink(res.name)
    runres = tempfile.NamedTemporaryFile("w", suffix=".yaml", delete=False, encoding="utf-8")
    runres.write("run:\n  resolution: 720p\n"
                 "models:\n"
                 "- channel: a\n  base_url: http://a/v1\n  model: m1\n  api: {type: ark}\n")
    runres.close()
    try:
        load_config(runres.name)
        check("run.resolution 已移除（报错引导迁移）", False, "no error raised")
    except ValueError as e:
        check("run.resolution 已移除（报错引导迁移）",
              "run.resolution" in str(e) and "models[].resolution" in str(e))
    os.unlink(runres.name)
    badres = tempfile.NamedTemporaryFile("w", suffix=".yaml", delete=False, encoding="utf-8")
    badres.write("models:\n- channel: a\n  base_url: http://a/v1\n  model: m\n"
                 "  api: {type: ark}\n  resolution: 730p\n")
    badres.close()
    try:
        load_config(badres.name)
        check("非法 resolution 拒绝", False, "no error raised")
    except ValueError as e:
        check("非法 resolution 拒绝 w/ 可选值", "1080p" in str(e) and "730p" in str(e))
    os.unlink(badres.name)


def test_scorer():
    print("[scorer]")
    from seedance_tester import scorer
    meta = {"width": 1920, "height": 1080, "duration_s": 10, "fps": 24, "bitrate_kbps": 9000}
    req = {"width": 1920, "height": 1080, "duration_s": 10, "fps": 24}
    p = scorer.score_params(meta, req)
    check("full params score 100", p["score"] == 100.0, str(p))
    meta2 = {"width": 1280, "height": 720, "duration_s": 5, "fps": 20, "bitrate_kbps": 1500}
    p2 = scorer.score_params(meta2, req)
    # 720p/5s/20fps 兑现约 65%；配合能力指纹/质量维度，总分落到 <70 明显参水（demo 已验证）
    check("watered params score < 70", p2["score"] < 70, str(p2))
    check("verdict 95 -> 满血", scorer.verdict_for(95) == "满血")
    check("verdict 75 -> 疑似参水", scorer.verdict_for(75) == "疑似参水")
    check("verdict 50 -> 明显参水", scorer.verdict_for(50) == "明显参水")
    cons = scorer.score_consistency([[90, 91, 92]])
    check("consistent repeats no mixed pool", not cons["mixed_pool"])
    cons2 = scorer.score_consistency([[95, 50, 90]])
    check("mixed scores flagged", cons2["mixed_pool"])
    # 分组语义：跨用例分数差异不算混池（旧版扁平列表把用例间差异误当混池）
    cons3 = scorer.score_consistency([[100], [60]])
    check("cross-case variance not flagged",
          cons3["score"] == 100.0 and not cons3["mixed_pool"], str(cons3))
    # 单轮（如固化轮）无重复样本 → 一致性不参与判定
    cons4 = scorer.score_consistency([[90], [91], [88]])
    check("single-round groups skipped",
          cons4["score"] == 100.0 and "无重复样本" in cons4.get("note", ""), str(cons4))
    # 多用例分组：任何一个用例方差大即疑似混池
    cons5 = scorer.score_consistency([[90, 91, 92], [95, 50, 90]])
    check("worst per-case std decides", cons5["mixed_pool"] and cons5["std"] == cons2["std"])


def test_ark_body_fields():
    """Ark 报文双保险：文本后缀（官方约定）+ 顶层 JSON 字段（中转网关兼容）。"""
    print("[ark body fields]")
    from seedance_tester.client import make_client

    class FakeResp:
        status_code = 200
        text = '{"id": "cgt-x"}'

        def json(self):
            return {"id": "cgt-x"}

    captured = {}
    client = make_client(mk_target(8901, "ark"))

    def fake_post(url, json=None, timeout=None):
        captured["body"] = json
        return FakeResp()

    client.session.post = fake_post
    client.submit("prompt", {"resolution": "720p", "duration_s": 5, "fps": 24})
    b = captured["body"]
    check("ark 文本后缀保留（官方约定）",
          "--resolution 720p --duration 5 --fps 24" in b["content"][0]["text"], str(b))
    check("ark 同时带顶层 JSON 字段（中转网关读法）",
          b.get("resolution") == "720p" and b.get("duration") == 5 and b.get("fps") == 24,
          str(b))


def test_ark_lytokens_body_fields():
    """专用协议只改线上报文，不能改写用例的 fps 评估目标。"""
    print("[ark-lytokens body / polling / scoring]")
    from unittest.mock import Mock
    from seedance_tester.client import make_client, ArkLytokensClient, ApiError
    from seedance_tester.config import _parse_api
    from seedance_tester import scorer

    check("配置识别 ark-lytokens", _parse_api({"type": "ark-lytokens"}).type == "ark-lytokens")
    params = {"resolution": "480p", "duration_s": 5, "fps": 24}
    original = params.copy()
    prompt = "prompt 中用户原有的 --fps 30 文字应保留"
    client = make_client(mk_target(8901, "ark-lytokens"))
    check("独立客户端分发", isinstance(client, ArkLytokensClient))
    client.session.post = Mock(return_value=Mock(
        status_code=200, json=lambda: {"id": "video_task_test"}))
    sub = client.submit(prompt, params)
    body = client.session.post.call_args.kwargs["json"]
    check("lytokens 精确 JSON 字段，不带 fps/别名/参数后缀", body == {
        "model": client.t.model, "content": [{"type": "text", "text": prompt}],
        "resolution": "480p", "duration": 5, "ratio": "16:9",
    }, str(body))
    check("提交不修改调用方参数（仍保留 fps=24）", params == original)
    check("保留平台任务 ID", sub.task_id == "video_task_test")
    client.submit("prompt", dict(params, aspect_ratio="9:16"))
    check("比例显式映射为 ratio",
          client.session.post.call_args.kwargs["json"]["ratio"] == "9:16")

    for base in ("http://localhost/v1", "http://localhost", "http://localhost/api/v3/"):
        target = mk_target(8901, "ark-lytokens")
        target.base_url = base
        check(f"lytokens Ark 地址规整 {base}", make_client(target).submit_url()
              == "http://localhost/api/v3/contents/generations/tasks")
    target.api.submit_path = "/custom/tasks"
    target.api.query_path = "/custom/tasks/{id}"
    custom = make_client(target)
    custom.session.get = Mock(return_value=Mock(status_code=200, json=lambda: {"status": "processing"}))
    custom.poll(sub.task_id)
    check("lytokens 自定义提交/查询路径仍可用",
          custom.submit_url() == "http://localhost/api/v3/custom/tasks"
          and custom.session.get.call_args.args[0]
          == "http://localhost/api/v3/custom/tasks/video_task_test")

    client.t.api.poll_interval_s = 0
    video_url = "http://localhost/video.mp4"
    usage = {"completion_tokens": 48720}
    states = [{"status": "queued"}, {"status": "processing"}, {
        "status": "succeeded", "content": {"video_url": video_url}, "usage": usage,
    }]
    client.session.get = Mock(side_effect=[Mock(status_code=200, json=lambda d=d: d) for d in states])
    url, _, last = client.wait_for_video(sub.task_id)
    check("queued/processing 继续等待，succeeded 提取视频和 usage",
          url == video_url and last["usage"] == usage and client.session.get.call_count == 3)
    check("使用平台 ID 查询 Ark 路径", client.session.get.call_args.args[0]
          == "http://127.0.0.1:8901/api/v3/contents/generations/tasks/video_task_test")
    client.session.get = Mock(return_value=Mock(status_code=200, json=lambda: {"status": "failed"}))
    try:
        client.wait_for_video(sub.task_id)
        check("lytokens failed 立即终止", False)
    except ApiError as e:
        check("lytokens failed 立即终止", "failed" in str(e))

    # expired（方舟系任务超时终态）同样必须立即终止，不能空轮询到上限
    client.session.get = Mock(return_value=Mock(status_code=200, json=lambda: {"status": "expired"}))
    try:
        client.wait_for_video(sub.task_id)
        check("expired 终态立即终止", False)
    except ApiError as e:
        check("expired 终态立即终止", "expired" in str(e))

    req = dict(params, width=864, height=480)
    meta = {"width": 864, "height": 480, "duration_s": 5, "fps": 24}
    full = scorer.score_params(meta, req)
    low = scorer.score_params(dict(meta, fps=20), req)
    check("不发 fps 仍按 24fps 评分，20fps 仍扣分", full["score"] == 100 and low["score"] < 100)


def test_hailuo_openai_body():
    """Hailuo-2.3 经统一视频端点（openai_video）：纯净提示词、时长钳 6/10 两档、
    分辨率映射 768p/1080p、无 size/fps/aspect_ratio 字段（实测 token.caih
    2026-11-05：上游严格校验，duration 5s 直接被拒）。"""
    from seedance_tester.config import Target, ApiConf
    from seedance_tester.client import make_client
    t_h = Target(channel="h", base_url="https://token.caih.com", model="MiniMax-Hailuo-2.3",
                 api=ApiConf(type="openai_video"))
    c_h = make_client(t_h)
    body_h = c_h._build_body("测试画面", {"resolution": "720p", "duration_s": 5, "fps": 24})
    check("Hailuo(openai_video) 纯净提示词无 Ark 后缀", body_h["prompt"] == "测试画面")
    check("Hailuo(openai_video) 720p → 768p", body_h["resolution"] == "768p")
    check("Hailuo(openai_video) 5s 钳到 6s", body_h["duration"] == 6)
    check("Hailuo(openai_video) 无 size/fps/aspect_ratio 字段",
          "size" not in body_h and "fps" not in body_h and "aspect_ratio" not in body_h)
    check("Hailuo(openai_video) 15s 取 10s 档",
          c_h._build_body("p", {"duration_s": 15})["duration"] == 10)
    check("Hailuo(openai_video) 1080p 请求映射 1080p",
          c_h._build_body("p", {"resolution": "1080p"})["resolution"] == "1080p")


def test_openai_body_fields():
    """OpenAI 视频报文双保险：JSON 显式字段 + prompt 文本后缀（token.caih 只认后缀）。"""
    print("[openai body fields]")
    from seedance_tester.client import make_client

    class FakeResp:
        status_code = 200
        text = '{"id": "vg-x"}'

        def json(self):
            return {"id": "vg-x"}

    captured = {}
    client = make_client(mk_target(8901, "openai_video"))

    def fake_post(url, json=None, timeout=None):
        captured["body"] = json
        return FakeResp()

    client.session.post = fake_post
    client.submit("a red apple", {"resolution": "720p", "duration_s": 10, "fps": 24})
    b = captured["body"]
    check("openai JSON 字段保留（读 JSON 的网关，如 vshiai）",
          b.get("resolution") == "720p" and b.get("duration") == 10
          and b.get("fps") == 24 and b.get("size") == "720p", str(b))
    check("openai prompt 带参数后缀（token.caih 只认后缀通路）",
          b["prompt"].endswith("a red apple --resolution 720p --duration 10 --fps 24"),
          repr(b.get("prompt")))


def test_ark_base():
    """Ark 前缀规整：官方直连写法（base_url 已含 /api/v3）不得再叠加 /api/v3。"""
    print("[ark base]")
    from seedance_tester.client import _ark_base, make_client
    check("官方直连原样返回（不叠加）",
          _ark_base("https://ark.cn-beijing.volces.com/api/v3")
          == "https://ark.cn-beijing.volces.com/api/v3")
    check("官方直连末尾斜杠容忍",
          _ark_base("https://ark.cn-beijing.volces.com/api/v3/")
          == "https://ark.cn-beijing.volces.com/api/v3")
    check("New API 网关 /v1 换 /api/v3",
          _ark_base("https://token.caih.com/v1") == "https://token.caih.com/api/v3")
    check("裸域名补 /api/v3",
          _ark_base("https://api.vshiai.com") == "https://api.vshiai.com/api/v3")
    t = mk_target(8901, "ark")
    t.base_url = "http://127.0.0.1:8901/api/v3"
    c = make_client(t)
    check("已含 /api/v3 时提交 URL 正确（回归：曾叠加成 /api/v3/api/v3 而 404）",
          c.submit_url() == "http://127.0.0.1:8901/api/v3/contents/generations/tasks",
          c.submit_url())


def test_url_extraction():
    """视频 URL 提取兼容各网关回应形状（含 vshiai 双层嵌套）。"""
    print("[url extraction]")
    from seedance_tester.client import OpenAIVideoClient
    ex = OpenAIVideoClient._extract_url
    check("顶层 video_url", ex({"video_url": "http://a.mp4"}) == "http://a.mp4")
    check("vshiai 双层嵌套（data.result_url）",
          ex({"code": "success", "data": {"status": "SUCCESS",
              "result_url": "http://b.mp4", "data": {"video_url": "http://b.mp4"}}})
          == "http://b.mp4")
    check("内层 data.data.video_url",
          ex({"data": {"data": {"video_url": "http://c.mp4"}}}) == "http://c.mp4")
    check("data 数组 url", ex({"data": [{"url": "http://d.mp4"}]}) == "http://d.mp4")
    check("content dict url", ex({"content": {"url": "http://e.mp4"}}) == "http://e.mp4")


def test_billing():
    """token 计费核对：推算公式（真实数据校准）+ 虚增判定 + 用量提取形状。"""
    print("[billing]")
    from seedance_tester import billing
    from seedance_tester.client import _extract_usage

    # 公式：vshiai 真实任务上报 108,899，推算 900×121=108,900（偏差 <0.01%）
    exp = billing.expected_tokens(1280, 720, 24, 5.041667)
    check("720p/24fps/5.04s 推算 108,900（真实案例校准）", exp == 108900, str(exp))
    check("参数不全返回 None", billing.expected_tokens(1280, 720, None, 5) is None)

    a1 = billing.audit({"completion_tokens": 108899}, 1280, 720, 24, 5.041667)
    check("vshiai 实测数据 → ok（比值≈1.00）",
          a1["verdict"] == "ok" and abs(a1["ratio"] - 1.0) < 0.01, str(a1))
    a2 = billing.audit({"completion_tokens": 150000}, 1280, 720, 24, 5)
    check("超推算 39% → inflated", a2["verdict"] == "inflated", str(a2))
    a3 = billing.audit({"completion_tokens": 120000}, 1280, 720, 24, 5)
    check("超推算 11% → suspect", a3["verdict"] == "suspect", str(a3))
    a4 = billing.audit({}, 1280, 720, 24, 5)
    check("网关未上报 → unknown", a4["verdict"] == "unknown" and "未上报" in a4["note"])
    a5 = billing.audit({"total_tokens": 108900}, 1280, 720, 24, 5)
    check("只有 total_tokens 也可核对", a5["verdict"] == "ok", str(a5))

    # 用量提取形状
    check("Ark 官方形状 usage.completion_tokens",
          _extract_usage({"usage": {"completion_tokens": 100}}) ==
          {"completion_tokens": 100})
    check("vshiai 双层嵌套 data.data.completion_tokens",
          _extract_usage({"code": "success", "data": {"status": "SUCCESS",
           "data": {"completion_tokens": 108899}}}) == {"completion_tokens": 108899})
    check("单层 data.completion_tokens",
          _extract_usage({"data": {"completion_tokens": 5}}) == {"completion_tokens": 5})
    check("quota 等非 token 字段不取", _extract_usage({"quota": 1628040}) == {})
    check("无用量 → 空 dict", _extract_usage({"status": "succeeded"}) == {})


def test_mock_usage():
    """Mock 客户端用量：默认如实上报（比值≈1）；inflate_tokens 模拟虚增渠道。"""
    print("[mock usage]")
    from seedance_tester.client import make_client
    from seedance_tester.config import Target, ApiConf
    from seedance_tester import billing

    def mkmock(mock_cfg):
        t = Target(channel="m", base_url="mock://local", model="mock",
                   api_key="", api=ApiConf(type="mock"), mock=mock_cfg)
        return make_client(t)

    c = mkmock({"width": 1280, "height": 720, "duration_s": 5, "fps": 20,
                "complexity": "low", "seed": 1})
    _, _, raw = c.wait_for_video("t1")
    ta = billing.audit(raw.get("usage"), 1280, 720, 20, 5)
    check("mock 默认用量如实（比值≈1，ok）", ta["verdict"] == "ok", str(ta))

    c2 = mkmock({"width": 1280, "height": 720, "duration_s": 5, "fps": 20,
                 "complexity": "low", "seed": 1, "inflate_tokens": 2.0})
    _, _, raw2 = c2.wait_for_video("t2")
    ta2 = billing.audit(raw2.get("usage"), 1280, 720, 20, 5)
    check("inflate_tokens=2.0 → 明显虚增被抓出", ta2["verdict"] == "inflated"
          and abs(ta2["ratio"] - 2.0) < 0.01, str(ta2))


def test_ark(port):
    print(f"[ark client :{port}]")
    from seedance_tester.client import make_client
    client = make_client(mk_target(port, "ark"))
    sub = client.submit("a red apple", {"resolution": "1080p", "duration_s": 5, "fps": 24})
    check("ark submit returns task id", sub.task_id.startswith("cgt-"), sub.task_id)
    url, elapsed, _ = client.wait_for_video(sub.task_id)
    check("ark poll returns video url", url.endswith(".mp4"), url)
    data = client.download(url)
    check("ark download ~1MB mp4", len(data) > 100000, str(len(data)))


def test_openai(port):
    print(f"[openai_video client :{port}]")
    from seedance_tester.client import make_client
    client = make_client(mk_target(port, "openai_video"))
    check("default submit path video/generations",
          client.submit_path == "/video/generations", client.submit_path)
    sub = client.submit("a red apple", {"resolution": "1080p", "duration_s": 5, "fps": 24})
    check("openai submit task id", sub.task_id.startswith("vg-"), sub.task_id)
    url, _, _ = client.wait_for_video(sub.task_id)
    check("openai poll returns video url", url.endswith(".mp4"), url)
    check("openai download works", len(client.download(url)) > 100000)


def test_videos(port):
    print(f"[videos variant :{port}]")
    from seedance_tester.client import make_client
    client = make_client(mk_target(port, "openai_video", submit_path="/videos"))
    check("submit_path /videos switches variant",
          client.submit_path == "/videos", client.submit_path)
    sub = client.submit("a red apple", {"resolution": "1080p", "duration_s": 5, "fps": 24})
    check("videos submit task id", sub.task_id.startswith("v-"), sub.task_id)
    url, _, _ = client.wait_for_video(sub.task_id)
    check("videos poll returns url (data[].url)", url.endswith(".mp4"), url)


def test_suffix_only_gateway(port):
    """suffix 模式网关（token.caih 行为）：JSON 参数字段被丢、只认 prompt 后缀。

    客户端双形式携参后，请求 10s 应拿到 10s 视频与对应 token（回归 20260904_201031：
    JSON-only 请求曾全部按默认 5s 出片，10 条砍时长误报）。
    """
    print(f"[suffix-only gateway :{port}]")
    from seedance_tester.client import make_client
    client = make_client(mk_target(port, "openai_video"))
    sub = client.submit("a red apple", {"resolution": "1080p", "duration_s": 10, "fps": 24})
    url, _, raw = client.wait_for_video(sub.task_id)
    check("suffix 网关：10s 请求拿到 10s 出片 URL", "dur10" in url, url)
    data = client.download(url)
    out = Path(__file__).parent / "_tmp_suffix.mp4"
    out.write_bytes(data)
    from seedance_tester.analyzer import probe_metadata
    meta = probe_metadata(str(out))
    out.unlink(missing_ok=True)
    check("suffix 网关：实测视频时长 10s（回归）", (meta.get("duration_s") or 0) >= 9,
          str(meta.get("duration_s")))
    usage = (raw or {}).get("usage") or {}
    check("suffix 网关：token 按后缀时长计（10s ≈ 486k）",
          usage.get("completion_tokens", 0) > 400000, str(usage))


def test_auto_detect(port, mode):
    print(f"[auto detect :{port} mode={mode}]")
    from seedance_tester.client import detect_client
    label, spath, client, sub = detect_client(
        mk_target(port, "ark"), "a red apple",
        {"resolution": "1080p", "duration_s": 5, "fps": 24})
    if mode == "ark":
        check("auto-detect ark mode → ark", label == "ark")
        check("ark hit submit path default", spath == "/contents/generations/tasks")
    elif mode == "openai":
        check("auto-detect openai mode → openai_video", label == "openai_video")
        check("openai hit submit path", spath == "/video/generations")
    elif mode == "minimax":
        check("auto-detect minimax mode → minimax", label == "minimax")
        check("minimax hit submit path default", spath == "/v2/video_generation")
    else:
        check("auto-detect videos mode → openai_video", label == "openai_video")
        check("videos hit submit path", spath == "/videos")
    url, _, _ = client.wait_for_video(sub.task_id)
    check("detected client polls url", url.endswith(".mp4"), url)
    check("detected client downloads", len(client.download(url)) > 100000)


def test_auto_detect_exhausted(port):
    print(f"[auto detect exhausted :{port}]")
    from seedance_tester.client import detect_client, ApiError
    base = f"http://127.0.0.1:{port}"
    skip = {f"{base}/v1/video/generations", f"{base}/v1/videos",
            f"{base}/api/v3/contents/generations/tasks",
            f"{base}/v2/video_generation"}
    try:
        detect_client(mk_target(port, "ark"), "a red apple", {}, skip_urls=skip)
        check("all candidates skipped → error", False, "no error raised")
    except ApiError as e:
        check("all candidates skipped → error w/ hint",
              e.status == 404 and "自动适配失败" in str(e))


def test_baseline_flow():
    """基线固化流程：full 固化轮一次即固化（无分数门槛）→ 生成 baselines/baselines.yaml（固化值）→ 人工抄进 config 生效。"""
    import json as _json
    import tempfile
    from pathlib import Path
    import yaml as _yaml
    from seedance_tester import run as runmod
    from seedance_tester.config import load_config

    print("[baseline save flow]")
    # gate 已删除：一次 full 固化轮即固化，无分数门槛
    check("baseline_gate 已随 --force-baseline 一起删除",
          not hasattr(runmod, "baseline_gate")
          and not hasattr(runmod, "_prior_totals"))

    with tempfile.TemporaryDirectory() as td:
        tdp = Path(td)
        out_root = (tdp / "out").as_posix()
        bl_dir = (tdp / "bl").as_posix()
        cfgp = tdp / "bltest.yaml"
        cfgp.write_text(
            "run:\n"
            "  suite: quick\n"
            "  repeats: 3\n"
            f"  output_root: {out_root}\n"
            f"  baselines_dir: {bl_dir}\n"
            "  prompts_path: prompts.json\n"
            "models:\n"
            "  - channel: bltest\n"
            "    base_url: mock://local\n"
            '    api_key: ""\n'
            "    model: mock-seedance\n"
            "    api: {type: mock}\n"
            "    mock:\n"
            "      width: 1920\n"
            "      height: 1080\n"
            "      duration_s: 5\n"
            "      fps: 24\n"
            "      complexity: high\n"
            "      seed: 7\n",
            encoding="utf-8")
        cfg = load_config(str(cfgp))
        # 自定义单用例（5s/1080p/24fps，与 mock 输出一致）→ 参数/能力维度满额
        cases = [{"name": "e2e", "prompt": "e2e", "quick": True,
                  "resolution": "1080p", "duration_s": 5, "fps": 24,
                  "min_width": 1920, "min_height": 1080,
                  "min_duration_s": 4, "min_fps": 23, "weight": 1.0}]
        central = tdp / "bl" / "baselines.yaml"   # 统一固化值文件（固化轮生成）
        bl_jsons = lambda: list((tdp / "out").glob("*/baseline.json"))

        # 唯一一轮 full 固化（repeats=3 仍只跑 1 次/用例）→ 跑完即固化
        r1 = runmod.run_target(cfg, cfg.targets[0], cases, "full",
                               save_baseline=True, demo=True)
        check("固化轮跳过混池重复（repeats=3 仍每用例仅 1 次）",
              len(r1["runs"]) == len(cases), f"runs={len(r1['runs'])}")
        check("一次 full 固化轮即产出 baseline.json（实测值存档）", bool(bl_jsons()))
        bl = _json.loads(bl_jsons()[0].read_text(encoding="utf-8"))
        check("baseline.json 含码率/清晰度实测值",
              bl.get("bitrate_kbps_ref", 0) > 0 and bl.get("sharpness_ref", 0) > 0,
              str(bl))
        check("固化值已生成统一文件 baselines/baselines.yaml", central.exists())
        cent = _yaml.safe_load(central.read_text(encoding="utf-8"))["baselines"]
        check("统一文件键带渠道/模型/分辨率区分度",
              "bltest/mock-seedance/default" in cent, str(list(cent)))
        check("统一文件固化值与实测一致",
              cent["bltest/mock-seedance/default"]["bitrate_kbps_ref"] == bl["bitrate_kbps_ref"]
              and cent["bltest/mock-seedance/default"]["sharpness_ref"] == bl["sharpness_ref"],
              str(cent["bltest/mock-seedance/default"]))
        # baseline.json 记录本轮分辨率口径；固化只存基线值+时延，不存分数
        check("baseline.json 带分辨率口径", bl.get("resolution") == "default", str(bl))
        check("baseline.json 含时延 P50（新固化字段）", bl.get("latency_p50_ref") is not None,
              str(bl))
        check("固化产物不含分数字段 total", "total" not in bl, str(bl))
        # token 计费核对（必测项）：mock 用量已上报且比值≈1
        ta = r1.get("token_audit") or {}
        check("e2e token_audit 已汇总（ok）",
              ta.get("verdict") == "ok" and ta.get("n_reported") == len(cases), str(ta))
        check("e2e run 记录含 usage/expected/ratio",
              all(r.get("usage_tokens") and r.get("token_ratio") for r in r1["runs"]))

        # 同渠道模型换分辨率固化 → 键分开，不互相覆盖（基线值强依赖分辨率口径）
        cfgp_res = tdp / "blres.yaml"
        cfgp_res.write_text(cfgp.read_text(encoding="utf-8").replace(
            "    api: {type: mock}",
            "    api: {type: mock}\n    resolution: 720p"), encoding="utf-8")
        cfg_res = load_config(str(cfgp_res))
        # mock 出片是 1080p，覆盖 720p 时请求/下限改写但不影响固化键
        runmod.run_target(cfg_res, cfg_res.targets[0], cases, "full",
                          save_baseline=True, demo=True)
        cent2 = _yaml.safe_load(central.read_text(encoding="utf-8"))["baselines"]
        check("分辨率覆盖固化键分开（720p 独立成键）",
              "bltest/mock-seedance/720p" in cent2
              and "bltest/mock-seedance/default" in cent2, str(list(cent2)))
        check("分辨率不覆盖时键为 default（1080p 用例默认不写 run 段）",
              "bltest/mock-seedance/1080p" not in cent2, str(list(cent2)))

        # quick 套件 → 拒绝固化（样本太少），统一文件不被覆盖
        before = central.read_text(encoding="utf-8")
        runmod.run_target(cfg, cfg.targets[0], cases, "quick",
                          save_baseline=True, demo=True)
        check("quick 套件拒绝固化（统一文件不覆盖）",
              central.read_text(encoding="utf-8") == before)
        out = Path(out_root)
        check("固化轮不生成 HTML/PDF 报告（包括 quick 误用）",
              not list(out.glob("*/*.html")) and not list(out.glob("*/*.pdf")))
        check("固化轮仍保留 result.json", bool(list(out.glob("*/result.json"))))
        index = _json.loads((out / "index.json").read_text(encoding="utf-8"))
        check("固化轮索引保留记录但不写无效报告路径",
              len(index) == 3 and all(row["report"] is None for row in index))

        # 工具运行时不读统一文件：重载 config，baseline 仍为空（用内置默认值）
        cfg2 = load_config(str(cfgp))
        b = cfg2.targets[0].baseline
        check("统一文件不自动加载（需人工抄进 config 才生效）",
              b.bitrate_kbps_ref is None and b.sharpness_ref is None)

        # 人工把固化值抄进 config 的 baseline: → 生效
        cfgp2 = tdp / "bltest2.yaml"
        cfgp2.write_text(cfgp.read_text(encoding="utf-8").replace(
            "    api: {type: mock}",
            f"    api: {{type: mock}}\n"
            f"    baseline: {{bitrate_kbps_ref: {bl['bitrate_kbps_ref']}, "
            f"sharpness_ref: {bl['sharpness_ref']}}}"),
            encoding="utf-8")
        cfg3 = load_config(str(cfgp2))
        check("固化值抄进 config 的 baseline: 后生效",
              cfg3.targets[0].baseline.bitrate_kbps_ref == bl["bitrate_kbps_ref"]
              and cfg3.targets[0].baseline.sharpness_ref == bl["sharpness_ref"])


def test_resolution_override():
    """config resolution 覆盖：全量按覆盖分辨率发请求，兑现下限（宽/高）同步改写。"""
    print("[resolution override]")
    import tempfile
    from pathlib import Path
    from seedance_tester import run as runmod
    from seedance_tester.config import load_config

    with tempfile.TemporaryDirectory() as td:
        tdp = Path(td)
        cfgp = tdp / "resov.yaml"
        cfgp.write_text(
            "run:\n"
            f"  output_root: {(tdp / 'out').as_posix()}\n"
            "  prompts_path: prompts.json\n"
            "models:\n"
            "  - channel: resov\n"
            "    base_url: mock://local\n"
            '    api_key: ""\n'
            "    model: mock-seedance\n"
            "    resolution: 720p\n"          # 目标级覆盖（用例本身是 1080p）
            "    api: {type: mock}\n"
            "    mock:\n"
            "      width: 1280\n"           # mock 出片 720p，与覆盖一致
            "      height: 720\n"
            "      duration_s: 5\n"
            "      fps: 24\n"
            "      complexity: high\n"
            "      seed: 5\n",
            encoding="utf-8")
        cfg = load_config(str(cfgp))
        cases = [{"name": "r", "prompt": "r", "quick": True,
                  "resolution": "1080p", "duration_s": 5, "fps": 24,
                  "min_width": 1920, "min_height": 1080,
                  "min_duration_s": 4, "min_fps": 23, "weight": 1.0}]
        r = runmod.run_target(cfg, cfg.targets[0], cases, "full",
                              save_baseline=False, demo=True)
        req = r["runs"][0]["request"]
        check("请求分辨率被覆盖为 720p（1280×720）",
              req["resolution"] == "720p" and req["width"] == 1280
              and req["height"] == 720, str(req))
        check("参数维度按 720p 判足额（下限已同步改写）",
              r["cases"][0]["params_score"]["score"] >= 99,
              str(r["cases"][0]["params_score"]))
        check("能力维度下限同步改写（不误报降分辨率）",
              r["cases"][0]["capability_score"]["score"] >= 99,
              str(r["cases"][0]["capability_score"]))
        import json
        index = json.loads((tdp / "out" / "index.json").read_text(encoding="utf-8"))
        report = Path(index[-1]["report"])
        check("普通质检仍生成 HTML，索引指向实际报告", report.is_file())
        check("普通质检运行目录带分辨率标识",
              report.parent.name == f"resov__mock-seedance__720p__{r['timestamp']}")
        expected_res = [{"resolution": "720p", "width": 1280, "height": 720}]
        saved = json.loads((report.parent / "result.json").read_text(encoding="utf-8"))
        check("请求分辨率元数据返回并持久化",
              r["requested_resolutions"] == expected_res
              and saved["requested_resolutions"] == expected_res)
        check("逐项明细保留本次请求", r["cases"][0]["request"] == req)
        check("HTML 正文写明请求分辨率及尺寸",
              "测试请求分辨率：<b>720p（1280×720）" in report.read_text(encoding="utf-8"))


def test_minimax_unit():
    """MiniMax V2 协议单元测试：配置解析、地址规整、报文构造、分辨率与时长映射、查询解析。"""
    print("[minimax unit]")
    from unittest.mock import Mock
    from seedance_tester.client import make_client, MiniMaxClient, _minimax_base, ApiError
    from seedance_tester.config import _parse_api, Target, ApiConf

    check("配置识别 minimax", _parse_api({"type": "minimax"}).type == "minimax")
    check("配置识别 minimax_video", _parse_api({"type": "minimax_video"}).type == "minimax")
    check("配置识别 minimax-h3", _parse_api({"type": "minimax-h3"}).type == "minimax")

    # 地址规整
    check("MiniMax 地址规整裸域名", _minimax_base("https://api.minimax.cn") == "https://api.minimax.cn")
    check("MiniMax 地址规整末尾斜杠", _minimax_base("https://api.minimax.cn/") == "https://api.minimax.cn")
    check("MiniMax 地址规整剥离 /v2", _minimax_base("https://api.minimax.cn/v2") == "https://api.minimax.cn")
    check("MiniMax 地址规整剥离 /v1", _minimax_base("http://proxy.com/v1") == "http://proxy.com")

    # MiniMax-H3 客户端分发与报文构造
    target_h3 = Target(channel="mm", base_url="https://api.minimax.cn", model="MiniMax-H3",
                       api=ApiConf(type="minimax"))
    c_h3 = make_client(target_h3)
    check("make_client 分发 MiniMaxClient", isinstance(c_h3, MiniMaxClient))
    check("默认提交 URL", c_h3.submit_url() == "https://api.minimax.cn/v2/video_generation")
    check("支持图生视频（url 与 base64）", c_h3.image_input_support("url") is True
          and c_h3.image_input_support("base64") is True)

    # 报文构造与参数映射 - MiniMax-H3
    body_h3 = c_h3._build_body("test prompt", {"resolution": "1080p", "duration_s": 10, "aspect_ratio": "16:9"})
    check("H3 1080p 映射为 2k（官方小写）", body_h3["resolution"] == "2k")
    check("H3 保持纯净文本无后缀", body_h3["content"] == [{"type": "text", "text": "test prompt"}])
    check("H3 时长为 10", body_h3["duration"] == 10)
    check("H3 ratio 为 16:9", body_h3["ratio"] == "16:9")

    # H3 720p/768p 映射为 768p
    check("H3 720p 映射为 768p", c_h3._build_body("p", {"resolution": "720p"})["resolution"] == "768p")
    check("H3 768p 映射为 768p", c_h3._build_body("p", {"resolution": "768p"})["resolution"] == "768p")
    check("H3 2k 映射为 2k", c_h3._build_body("p", {"resolution": "2k"})["resolution"] == "2k")
    check("H3 大写 768P 输入同样归一为小写", c_h3._build_body("p", {"resolution": "768P"})["resolution"] == "768p")
    # H3 时长截断 4~15s
    check("H3 时长下限 4s", c_h3._build_body("p", {"duration_s": 2})["duration"] == 4)
    check("H3 时长上限 15s", c_h3._build_body("p", {"duration_s": 20})["duration"] == 15)
    check("纯文本 adaptive 回退 16:9", c_h3._build_body("p", {"aspect_ratio": "adaptive"})["ratio"] == "16:9")

    # 报文构造与参数映射 - MiniMax-H3-Max（不支持 2k，时长 5~15s）
    target_max = Target(channel="mm", base_url="https://api.minimax.cn", model="MiniMax-H3-Max",
                        api=ApiConf(type="minimax"))
    c_max = make_client(target_max)
    body_max_1080 = c_max._build_body("test", {"resolution": "1080p", "duration_s": 3})
    check("H3-Max 不支持 2k（1080p 限制为 768p）", body_max_1080["resolution"] == "768p")
    check("H3-Max 时长下限 5s（3s 截断为 5s）", body_max_1080["duration"] == 5)
    check("H3-Max 支持 480p", c_max._build_body("test", {"resolution": "480p"})["resolution"] == "480p")

    # 提交与查询 Mock 测试
    c_h3.session.post = Mock(return_value=Mock(status_code=200, text='{"task_id": "mm-test-123"}', json=lambda: {
        "task_id": "mm-test-123",
        "base_resp": {"status_code": 0, "status_msg": "success"},
    }))
    sub = c_h3.submit("a cute cat", {"resolution": "768p", "duration_s": 5})
    check("H3 提交成功并提取 task_id", sub.task_id == "mm-test-123")

    # base_resp 业务错误校验
    c_h3.session.post = Mock(return_value=Mock(status_code=200, text='{"base_resp": {"status_code": 1001, "status_msg": "param error"}}', json=lambda: {
        "task_id": "mm-err",
        "base_resp": {"status_code": 1001, "status_msg": "param error"},
    }))
    try:
        c_h3.submit("error prompt", {})
        check("base_resp 错误触发异常", False)
    except ApiError as e:
        check("base_resp 错误触发异常", "1001" in str(e) and "param error" in str(e))

    # 轮询状态与用量提取
    c_h3.session.get = Mock(return_value=Mock(status_code=200, json=lambda: {
        "task": {
            "id": "mm-test-123",
            "status": "succeeded",
            "content": {"url": "https://cdn.example.com/out.mp4"},
            "usage": {"total_seconds": 5, "total_tokens": 108000, "completion_tokens": 108000},
        }
    }))
    res = c_h3.poll("mm-test-123")
    check("poll 提取 status", res["status"] == "succeeded")
    check("poll 提取 video_url", res["video_url"] == "https://cdn.example.com/out.mp4")
    check("poll 从 task.usage 提取 token 用量", res["usage"].get("completion_tokens") == 108000)

    # Hailuo-2.3（海螺）适配：小写两档分辨率 + 时长 6~10 + 两段式 file_id 换链
    # （实测 2026-11-05 网关 /minimax 前缀：完成态只回 file_id，需 files/retrieve
    #   换 OSS 直链；retrieve 要求 file_id 与外部任务号同时携带）
    t_hl = Target(channel="hl", base_url="http://10.96.136.250/minimax", model="MiniMax-Hailuo-2.3",
                  api=ApiConf(type="minimax"))
    c_hl = make_client(t_hl)
    check("make_client 分发 MiniMaxClient (Hailuo)", isinstance(c_hl, MiniMaxClient))
    check("Hailuo 提交 URL 带 /minimax 前缀",
          c_hl.submit_url() == "http://10.96.136.250/minimax/v2/video_generation")
    check("Hailuo 720p → 768p（官方小写枚举）",
          c_hl._build_body("p", {"resolution": "720p"})["resolution"] == "768p")
    check("Hailuo 1080p → 1080p",
          c_hl._build_body("p", {"resolution": "1080p"})["resolution"] == "1080p")
    check("Hailuo 时长 5s 钳到 6s", c_hl._build_body("p", {"duration_s": 5})["duration"] == 6)
    check("Hailuo 时长 15s 钳到 10s", c_hl._build_body("p", {"duration_s": 15})["duration"] == 10)
    check("Hailuo 报文为 content 数组（适配器只认 content 取提示词）",
          c_hl._build_body("p", {})["content"] == [{"type": "text", "text": "p"}])

    calls = {"n": 0, "urls": []}

    def _get2(url, **kw):
        calls["n"] += 1
        calls["urls"].append(str(url))
        if calls["n"] == 1:
            return Mock(status_code=200, json=lambda: {"task_id": "460010579992769", "status": "Success",
                                                       "file_id": 460010291740926,
                                                       "base_resp": {"status_code": 0, "status_msg": "success"}})
        return Mock(status_code=200, json=lambda: {"file": {"file_id": 460010291740926,
                                                            "download_url": "https://oss/x.mp4?sig=1"}})

    c_hl.session.get = _get2
    res_hl = c_hl.poll("task_5B7ao9")
    check("Hailuo 完成态 file_id 两段式换链拿到 download_url",
          res_hl["video_url"] == "https://oss/x.mp4?sig=1", str(res_hl))
    check("files/retrieve 携带外部任务号",
          calls["n"] == 2 and calls["urls"][1] == "http://10.96.136.250/minimax/v1/files/retrieve"
          "?file_id=460010291740926&task_id=task_5B7ao9", str(calls["urls"]))


def test_authenticity():
    """掺水检测单元测试：任务 ID 规范表、音轨期望、dHash 指纹与相似距离、黑屏冻结阈值。"""
    print("[authenticity]")
    import tempfile
    from pathlib import Path
    from seedance_tester import authenticity, analyzer
    from seedance_tester.client import _is_hailuo, _map_hailuo_resolution

    # 任务 ID 规范表：有官方口径的协议严格校验，无口径的不校验
    check("ark 合规 cgt- 放行", authenticity.task_id_issue("ark", "cgt-2026x") is None)
    check("ark 非 cgt- 前缀报疑", authenticity.task_id_issue("ark", "task_123") is not None)
    check("wan 合规 mvt- 放行", authenticity.task_id_issue("wan", "mvt-abc") is None)
    check("wan-dashscope UUID 放行",
          authenticity.task_id_issue("wan-dashscope", "c19072d3-7c58-410b-862a-b5426969a3af") is None)
    check("wan-dashscope 非 UUID 报疑",
          authenticity.task_id_issue("wan-dashscope", "abc123") is not None)
    check("seedance-max 走 mvt- 口径",
          authenticity.task_id_issue("doubao-seedance-max", "task_1") is not None)
    check("openai_video 无口径不校验", authenticity.task_id_issue("openai_video", "任意") is None)
    check("mock 不校验", authenticity.task_id_issue("mock", "mock-1") is None)
    check("wan 缺任务 ID 报疑", authenticity.task_id_issue("wan", "") is not None)

    # 音轨期望：官方直出默认带音轨（2026-11-04 实测实锤：Ark 2.0/mini 均 mp4a 立体声）
    check("wan 无音轨报疑", authenticity.audio_issue("wan", 0) is not None)
    check("wan 有音轨放行", authenticity.audio_issue("wan", 1) is None)
    check("wan 音轨未知不判", authenticity.audio_issue("wan", None) is None)
    check("ark 无音轨也报疑（实测实锤已入表）", authenticity.audio_issue("ark", 0) is not None)

    # 汉明距离
    check("同哈希距离 0", authenticity.hamming("ab", "ab") == 0)
    check("全 0 全 1 距离 64",
          authenticity.hamming("0" * 16, "f" * 16) == 64)
    check("pair_min_distance 取最小", authenticity.pair_min_distance(
        ["0000000000000000", "ffffffffffffffff"], ["0000000000000000"]) == 0)

    # 黑屏/冻结阈值：低于阈值不报，高占比报疑
    check("低占比不报", authenticity.stale_frames_issue(
        {"black_ratio": 0.1, "frozen_ratio": 0.2, "hashes": ["ab"] * 3}) is None)
    check("高黑屏占比报疑", authenticity.stale_frames_issue(
        {"black_ratio": 0.9, "frozen_ratio": 0.0, "hashes": ["ab"] * 3}) is not None)
    check("高冻结占比报疑", authenticity.stale_frames_issue(
        {"black_ratio": 0.0, "frozen_ratio": 0.9, "hashes": ["ab"] * 3}) is not None)

    # C2PA 扫描与模型名对账（合成 CBOR 片段：jmodel_name + CBOR 文本串头/值）
    fake_head = (b"\x00\x00ftypisom" + b"c2pa" + b"\xa1jmodel_name\x78\x18"
                 + b"doubao-seedance-2-0-mini" + b"\x64name")
    sc = authenticity.c2pa_scan(fake_head)
    check("C2PA 扫到且提取 model_name",
          sc["present"] is True and sc["model_name"] == "doubao-seedance-2-0-mini",
          str(sc))
    check("无 C2PA 字节→不存在", authenticity.c2pa_scan(b"\x00\x00ftypisom")["present"] is False)
    check("C2PA mini vs 请求 2.0-max → 冒充实锤",
          authenticity.c2pa_mismatch("doubao-seedance-2-0-260128-max", "doubao-seedance-2-0-mini") is not None)
    check("C2PA 同系别名（点/横杠/max/日期）归一后匹配",
          authenticity.c2pa_mismatch("doubao-seedance-2.0-260128-max", "doubao-seedance-2-0") is None)
    check("C2PA 无 model_name 不判", authenticity.c2pa_mismatch("doubao-seedance-2.0", None) is None)
    check("C2PA demo 前缀剥离",
          authenticity.c2pa_mismatch("demo/doubao-seedance-2.0", "doubao-seedance-2-0") is None)

    # 帧率真实性：固定帧率协议查官方值偏离，fps 参数协议查上偏
    check("wan 官方 30fps 放行", authenticity.fps_issue("wan", 24, 30.0) is None)
    check("seedance-max 60fps 插帧报疑", authenticity.fps_issue("seedance-max", 24, 60.0) is not None)
    check("seedance-max 24fps 放行", authenticity.fps_issue("seedance-max", 24, 24.0) is None)
    check("ark 请求 24 实测 60 上偏报疑", authenticity.fps_issue("ark", 24, 60.0) is not None)
    check("ark 请求 24 实测 24 放行", authenticity.fps_issue("ark", 24, 24.0) is None)
    check("minimax 无口径不判", authenticity.fps_issue("minimax", 24, 60.0) is None)

    # 官方尺寸表：档位内标准尺寸放行，表外尺寸报疑（后处理指纹），无口径档位不判
    check("720p 标准 1280x720 放行", authenticity.size_issue("ark", "720p", 1280, 720) is None)
    check("480p 官方 864x496 放行", authenticity.size_issue("wan", "480p", 864, 496) is None)
    check("超分管线 1256x720 报疑", authenticity.size_issue("ark", "720p", 1256, 720) is not None)
    check("竖排 720x1280 放行", authenticity.size_issue("ark", "720p", 720, 1280) is None)
    check("2k 无官方尺寸口径不判", authenticity.size_issue("ark", "2k", 2048, 1152) is None)
    # 1080p 的 1088 变体：H.264 16px 宏块对齐的合法出片（skywork-h3 实测 1920x1088）
    check("1080p 16px 对齐 1920x1088 放行", authenticity.size_issue("channel", "1080p", 1920, 1088) is None)
    check("1080p 竖排 1088x1920 放行", authenticity.size_issue("channel", "1080p", 1088, 1920) is None)
    check("1080p 非对齐 1920x1096 仍报疑", authenticity.size_issue("channel", "1080p", 1920, 1096) is not None)

    # minimax 专用尺寸表：须传模型映射后的官方档位——请求 720p 对 H3 实际是 768p 档
    check("minimax 768p 档 1366x768 放行（H3 官方出片）",
          authenticity.size_issue("minimax", "768p", 1366, 768) is None)
    check("minimax 768p 档 1280x720 报疑（非官方尺寸）",
          authenticity.size_issue("minimax", "768p", 1280, 720) is not None)
    check("minimax 2k 档 2560x1440 放行", authenticity.size_issue("minimax", "2k", 2560, 1440) is None)
    check("minimax 480p 档 854x480 放行", authenticity.size_issue("minimax", "480p", 854, 480) is None)
    # 未映射的请求档位（720p/1080p）在 minimax 表无口径，宁可放过不误报
    check("minimax 请求档位 720p 无口径不判", authenticity.size_issue("minimax", "720p", 1366, 768) is None)

    # openai_video + Hailuo 系：请求 720p 官方出 768p（同 minimax 的映射后断言口径）
    check("Hailuo 判型", _is_hailuo("MiniMax-Hailuo-2.3") and not _is_hailuo("MiniMax-H3"))
    check("Hailuo 720p→768p 映射", _map_hailuo_resolution("720p") == "768p")
    check("Hailuo 768p 档 1366x768 放行（openai_video 映射后）",
          authenticity.size_issue("openai_video", _map_hailuo_resolution("720p"), 1366, 768) is None)
    check("Hailuo 1080p 档 1920x1080 放行",
          authenticity.size_issue("openai_video", _map_hailuo_resolution("1080p"), 1920, 1080) is None)
    check("openai_video 直查请求档位 720p 仍报疑（须先映射）",
          authenticity.size_issue("openai_video", "720p", 1366, 768) is not None)

    # tokease-wan3 声明式渠道：文本报文（resolution 大写下发、无 images）
    # 与参考图报文（images + metadata.video_image_mode=reference）两条形态
    from seedance_tester.protocol_generation import ChannelProfile
    _tk = ChannelProfile.resolve("tokease-wan3")
    _tk_text = _tk.payload("wan3.0-video", "p",
                           {"duration_s": 5, "resolution": "720p", "aspect_ratio": "16:9"})
    check("tokease-wan3 文本报文 720P 且不带 images",
          _tk_text["resolution"] == "720P" and "images" not in _tk_text
          and _tk_text["metadata"] == {"generate_audio": True, "watermark": False})
    _tk_ref = _tk.payload("wan3.0-video", "p",
                          {"duration_s": 5, "resolution": "1080p", "aspect_ratio": "adaptive"},
                          image_url="https://example.com/a.png")
    check("tokease-wan3 参考图报文 images + reference 模式",
          _tk_ref["resolution"] == "1080P"
          and _tk_ref["images"] == ["https://example.com/a.png"]
          and _tk_ref["metadata"]["video_image_mode"] == "reference")

    # 2026-12-22 新增主流渠道：kling_jwt 插件、veo done 布尔态、sora 模板地址
    from seedance_tester.protocol_plugins import apply_auth
    _kh = apply_auth({'plugin': 'kling_jwt'},
                     {'access_key': 'AKTEST', 'secret_key': 'SKTEST'},
                     'POST', 'https://api.klingai.com/v1/videos/text2video', b'', {})
    _ktok = _kh['Authorization'].removeprefix('Bearer ')
    check('kling_jwt 三段 JWT 且头部 HS256',
          len(_ktok.split('.')) == 3
          and __import__('base64').urlsafe_b64decode(_ktok.split('.')[0] + '==')
          == b'{"alg":"HS256","typ":"JWT"}')

    from seedance_tester.protocol_generation import ChannelProfile
    _veo = ChannelProfile.resolve('google-veo')
    _veo_fx = _veo.parse({
        'name': 'models/veo-3.1-generate-preview/operations/x1',
        'done': False,
    }, 200)
    check('veo done=false → WAITING', _veo_fx.state == 'WAITING')
    _veo_fx2 = _veo.parse({
        'name': 'models/veo-3.1-generate-preview/operations/x1',
        'done': True,
        'response': {'generateVideoResponse': {'generatedSamples': [
            {'video': {'uri': 'https://generativelanguage.googleapis.com/v1beta/files/f:download?alt=media'}}]}},
    }, 200)
    check('veo done=true → SUCCESS 且出片 uri',
          _veo_fx2.state == 'SUCCESS'
          and _veo_fx2.video_url.endswith('files/f:download?alt=media'))

    _sora = ChannelProfile.resolve('openai-sora2')
    _sora_fx = _sora.parse({
        'id': 'video_x', 'object': 'video', 'status': 'completed',
    }, 200)
    check('sora 模板生成相对 content 地址',
          _sora_fx.state == 'SUCCESS'
          and _sora_fx.video_url == '/v1/videos/video_x/content')

    # 凭据编码：HTTP 头只支持 latin-1。中文/全角 Key 必须在发包前转成可读错误，
    # 而不是让 requests 抛裸 UnicodeEncodeError（'latin-1' codec can't encode ...）
    try:
        _tk.request("https://gateway.tokease.example", api_key="你的API密钥请填写在这里",
                    payload=_tk_text)
        check("中文 API Key 在发包前拦截", False)
    except ValueError as exc:
        check("中文 API Key 在发包前拦截并说明非 ASCII",
              "非 ASCII" in str(exc) and "api_key" in str(exc), str(exc))
    try:
        _tk.request("https://gateway.tokease.example", api_key="sk-good\nX-Bad: 1",
                    payload=_tk_text)
        check("API Key 控制字符在发包前拦截", False)
    except ValueError as exc:
        check("API Key 控制字符在发包前拦截并说明控制字符",
              "控制字符" in str(exc), str(exc))

    # 视频指纹：对 mock 合成视频算 dHash——形状与值域校验
    from seedance_tester.config import Target, ApiConf
    from seedance_tester.client import make_client
    t = Target(channel="t", base_url="http://mock", model="m", api=ApiConf(type="mock"))
    data = make_client(t).download("mock://x")
    with tempfile.NamedTemporaryFile(suffix=".mp4", delete=False) as f:
        f.write(data)
        tmp = Path(f.name)
    try:
        fp = analyzer.video_fingerprint(str(tmp))
        check("指纹 12 帧", len(fp["hashes"]) == 12, str(len(fp["hashes"])))
        check("哈希为 16 位十六进制", all(len(h) == 16 for h in fp["hashes"]))
        check("同视频二次指纹一致", analyzer.video_fingerprint(str(tmp))["hashes"] == fp["hashes"])
        check("占比值域合法",
              0.0 <= fp["black_ratio"] <= 1.0 and 0.0 <= fp["frozen_ratio"] <= 1.0)
        check("不同视频（改哈希）距离判定正常",
              authenticity.pair_min_distance(fp["hashes"], ["0" * 16] * 3) >= 0)
    finally:
        tmp.unlink(missing_ok=True)

    # 单帧 dHash：同画面稳定、不同画面大概率不同
    # （dHash 只比行内相邻像素——垂直渐变行内无差、纯色块也无差，都退化成同值；
    # 用正/反水平渐变构造确定性的全 0 / 全 1 两个指纹）
    import numpy as np
    gx = np.tile(np.arange(64, dtype=np.uint8) * 3, (64, 1))
    img_a = np.stack([gx] * 3, axis=2)              # 左暗右亮 → 行内比较全 0
    img_b = np.stack([np.fliplr(gx)] * 3, axis=2)   # 左亮右暗 → 行内比较全 1
    ha, hb = analyzer._dhash(img_a), analyzer._dhash(img_b)
    check("渐变帧 dHash 稳定", analyzer._dhash(img_a) == ha)
    check("不同画面 dHash 有区分度", ha != hb)


def test_wan_unit():
    """万相两协议单元测试：配置解析、地址规整、报文构造、提交/查询解析、失败详情。"""
    print("[wan unit]")
    from unittest.mock import Mock
    from seedance_tester.client import (make_client, WanClient, WanDashscopeClient,
                                        _wan_base, _failure_detail, ApiError)
    from seedance_tester.config import _parse_api, Target, ApiConf

    check("配置识别 wan", _parse_api({"type": "wan"}).type == "wan")
    check("配置识别 wan-dashscope", _parse_api({"type": "wan-dashscope"}).type == "wan-dashscope")

    # 地址规整（裸域名 + 误带版本段均归一到裸域名；/api/v1 先于 /v1 判断）
    check("wan 地址规整裸域名", _wan_base("https://model.service-inference.ai") == "https://model.service-inference.ai")
    check("wan 地址规整末尾斜杠", _wan_base("https://model.service-inference.ai/") == "https://model.service-inference.ai")
    check("wan 地址规整剥离 /v1", _wan_base("https://model.service-inference.ai/v1") == "https://model.service-inference.ai")
    check("wan 地址规整剥离 /api/v1", _wan_base("https://model.service-inference.ai/api/v1") == "https://model.service-inference.ai")
    check("wan 地址规整剥离 /v2", _wan_base("https://model.service-inference.ai/v2") == "https://model.service-inference.ai")

    # --- wan 统一格式 ---
    t_wan = Target(channel="wan", base_url="https://model.service-inference.ai", model="wan3.0-video",
                   api=ApiConf(type="wan"))
    c_wan = make_client(t_wan)
    check("make_client 分发 WanClient", isinstance(c_wan, WanClient))
    check("wan 默认提交 URL", c_wan.submit_url() == "https://model.service-inference.ai/v1/video/generate")
    check("wan 默认查询 URL", c_wan.query_path == "/v1/video/tasks/{id}")
    check("wan 支持图生视频（url 与 base64）", c_wan.image_input_support("url") is True
          and c_wan.image_input_support("base64") is True)

    body = c_wan._build_body("a cat", {"resolution": "1080p", "duration_s": 8, "aspect_ratio": "21:9"})
    check("wan 报文 content 数组纯净文本", body["content"] == [{"type": "text", "text": "a cat"}])
    check("wan resolution 小写必填", body["resolution"] == "1080p")
    check("wan duration 整数秒", body["duration"] == 8)
    check("wan ratio 原样透传", body["ratio"] == "21:9")
    check("wan 缺 resolution 兜底 720p", c_wan._build_body("p", {})["resolution"] == "720p")
    check("wan 无 fps 字段", "fps" not in c_wan._build_body("p", {"fps": 24}))
    img_body = c_wan._build_image_body("p", {}, "https://example.com/first.png")
    check("wan 首帧图 role=first_frame", img_body["content"][-1] == {
        "type": "image_url", "image_url": {"url": "https://example.com/first.png"}, "role": "first_frame"})

    c_wan.session.post = Mock(return_value=Mock(status_code=200, text='{"task":{"id":"mvt-x"}}', json=lambda: {
        "task": {"id": "mvt-x", "status": "pending"},
    }))
    sub = c_wan.submit("a cat", {"resolution": "720p", "duration_s": 5})
    check("wan 提交提取 task.id", sub.task_id == "mvt-x")

    # 轮询：completed 从 outputs[] 取视频地址
    c_wan.session.get = Mock(return_value=Mock(status_code=200, json=lambda: {
        "task": {"id": "mvt-x", "status": "completed",
                 "outputs": ["https://oss.example.com/video.mp4?sig=1"], "error": None,
                 "metadata": {"id": "cgt-20261104142334-ie59a", "status": "succeeded"}},
    }))
    res = c_wan.poll("mvt-x")
    check("wan poll 提取 status=completed", res["status"] == "completed")
    check("wan poll 从 outputs 取视频地址", res["video_url"] == "https://oss.example.com/video.mp4?sig=1")
    from seedance_tester.client import upstream_task_id_from_raw
    check("wan poll 提取上游 cgt- 任务号",
          upstream_task_id_from_raw(res["raw"]) == "cgt-20261104142334-ie59a")
    check("直连协议无 metadata 返回 None", upstream_task_id_from_raw({"id": "cgt-x"}) is None)

    # 失败详情：task.error 字符串经 _failure_detail 透出
    fail_raw = {"task": {"id": "mvt-x", "status": "failed", "error": "DataInspectionFailed: 内容审核未通过"}}
    check("wan 失败详情提取", _failure_detail({"raw": fail_raw}) == "DataInspectionFailed: 内容审核未通过")

    # --- wan-dashscope 百炼官方格式 ---
    t_ds = Target(channel="wan-ds", base_url="https://model.service-inference.ai", model="wan3.0-video",
                  api=ApiConf(type="wan-dashscope"))
    c_ds = make_client(t_ds)
    check("make_client 分发 WanDashscopeClient", isinstance(c_ds, WanDashscopeClient))
    check("dashscope 默认提交 URL",
          c_ds.submit_url() == "https://model.service-inference.ai/api/v1/services/aigc/video-generation/video-synthesis")
    check("dashscope 带异步请求头", c_ds.session.headers.get("X-DashScope-Async") == "enable")

    ds_body = c_ds._build_body("a cat", {"resolution": "480p", "duration_s": 5, "aspect_ratio": "9:16"})
    check("dashscope 报文 input.prompt", ds_body["input"] == {"prompt": "a cat"})
    check("dashscope resolution 大写 P", ds_body["parameters"]["resolution"] == "480P")
    check("dashscope 缺 resolution 兜底 720P（不传按 1080P 计费）",
          c_ds._build_body("p", {})["parameters"]["resolution"] == "720P")
    check("dashscope ratio 进 parameters", ds_body["parameters"]["ratio"] == "9:16")
    ds_img = c_ds._build_image_body("p", {}, "https://example.com/first.png")
    check("dashscope 首帧图 input.media", ds_img["input"]["media"] == [
        {"type": "first_frame", "url": "https://example.com/first.png"}])

    c_ds.session.post = Mock(return_value=Mock(status_code=200, text='{"output":{"task_id":"ds-1"}}', json=lambda: {
        "output": {"task_id": "ds-1", "task_status": "PENDING"}, "request_id": "req-1",
    }))
    sub_ds = c_ds.submit("a cat", {"resolution": "720p", "duration_s": 5})
    check("dashscope 提交提取 output.task_id", sub_ds.task_id == "ds-1")

    # 轮询：SUCCEEDED → success + video_url；UNKNOWN 视为失败终态
    c_ds.session.get = Mock(return_value=Mock(status_code=200, json=lambda: {
        "request_id": "req-1",
        "output": {"task_id": "ds-1", "task_status": "SUCCEEDED",
                   "video_url": "https://oss.example.com/ds.mp4"},
        "usage": {"video_count": 1, "output_video_duration": 5, "SR": 720},
    }))
    res_ds = c_ds.poll("ds-1")
    check("dashscope poll SUCCEEDED→success", res_ds["status"] == "succeeded")
    check("dashscope poll 提取 video_url", res_ds["video_url"] == "https://oss.example.com/ds.mp4")

    c_ds.session.get = Mock(return_value=Mock(status_code=200, json=lambda: {
        "request_id": "req-2",
        "output": {"task_id": "ds-1", "task_status": "UNKNOWN"},
    }))
    res_unknown = c_ds.poll("ds-1")
    check("dashscope UNKNOWN 映射为 failed（不空转超时）", res_unknown["status"] == "failed")

    ds_fail_raw = {"output": {"task_status": "FAILED", "code": "InvalidParameter",
                              "message": "duration must be -1 or in [2,30]"}}
    check("dashscope 失败详情提取 output.code/message",
          _failure_detail({"raw": ds_fail_raw}) == "InvalidParameter: duration must be -1 or in [2,30]")

    # --- 压测协议注册表 ---
    from seedance_tester.videostress.protocols import get_t2v_protocol, PROTOCOL_REGISTRY
    check("压测注册表含 wan/wan-dashscope", "wan" in PROTOCOL_REGISTRY and "wan-dashscope" in PROTOCOL_REGISTRY)
    wp = get_t2v_protocol("wan")
    spec = wp.build_submit_request("https://model.service-inference.ai", "wan3.0-video", "p",
                                   {"resolution": "720p", "duration": 5, "fps": 24}, "sk", {})
    check("压测 wan 提交 URL", spec.url == "https://model.service-inference.ai/v1/video/generate")
    check("压测 wan 不透传 fps", "fps" not in spec.json_data)
    check("压测 wan resolution 小写", spec.json_data["resolution"] == "720p")
    job_id, err = wp.parse_submit_response({"task": {"id": "mvt-y", "status": "pending"}}, 200)
    check("压测 wan 提交解析 task.id", job_id == "mvt-y" and err is None)
    poll_req = wp.build_poll_request("https://model.service-inference.ai", "mvt-y", "sk", {})
    check("压测 wan 轮询 URL 含任务 ID", poll_req.url.endswith("/v1/video/tasks/mvt-y"))
    pr = wp.parse_poll_response({"task": {"id": "mvt-y", "status": "completed",
                                          "outputs": ["https://o/v.mp4"]}}, 200)
    check("压测 wan 轮询 completed→SUCCESS", pr.state == "SUCCESS" and pr.video_url == "https://o/v.mp4")
    pf = wp.parse_poll_response({"task": {"id": "mvt-y", "status": "failed",
                                          "error": "IPInfringementSuspect"}}, 200)
    check("压测 wan 轮询 failed→FAILED 带原因", pf.state == "FAILED" and pf.error_message == "IPInfringementSuspect")

    dp = get_t2v_protocol("wan-dashscope")
    dspec = dp.build_submit_request("https://model.service-inference.ai", "wan3.0-video", "p",
                                    {"resolution": "720p", "duration": 5}, "sk", {})
    check("压测 dashscope 提交 URL", dspec.url.endswith("/api/v1/services/aigc/video-generation/video-synthesis"))
    check("压测 dashscope 异步请求头", dspec.headers.get("X-DashScope-Async") == "enable")
    check("压测 dashscope resolution 大写", dspec.json_data["parameters"]["resolution"] == "720P")
    dj, derr = dp.parse_submit_response({"output": {"task_id": "ds-2", "task_status": "PENDING"}}, 200)
    check("压测 dashscope 提交解析 output.task_id", dj == "ds-2" and derr is None)
    dpr = dp.parse_poll_response({"output": {"task_id": "ds-2", "task_status": "SUCCEEDED",
                                             "video_url": "https://o/ds.mp4"}}, 200)
    check("压测 dashscope SUCCEEDED→SUCCESS", dpr.state == "SUCCESS" and dpr.video_url == "https://o/ds.mp4")
    dpf = dp.parse_poll_response({"output": {"task_id": "ds-2", "task_status": "FAILED",
                                             "code": "DataInspectionFailed", "message": "审核未通过"}}, 200)
    check("压测 dashscope FAILED→FAILED 带原因",
          dpf.state == "FAILED" and "DataInspectionFailed" in dpf.error_message)
    dpu = dp.parse_poll_response({"output": {"task_id": "ds-2", "task_status": "UNKNOWN"}}, 200)
    check("压测 dashscope UNKNOWN→FAILED", dpu.state == "FAILED")
    dpi = dp.parse_poll_response({"output": {"task_id": "ds-2", "task_status": "RUNNING"}}, 200)
    check("压测 dashscope RUNNING→WAITING", dpi.state == "WAITING")

    # --- seedance-max / doubao-seedance-max（Seedance 全能参考 /v2，与 wan 同族）---
    from seedance_tester.client import SdMaxClient
    t_sd = Target(channel="sd", base_url="https://model.service-inference.ai",
                  model="dreamina-seedance-2-0-fast-260128-max", api=ApiConf(type="seedance-max"))
    c_sd = make_client(t_sd)
    check("make_client 分发 SdMaxClient (seedance-max)", isinstance(c_sd, SdMaxClient))
    check("seedance-max 默认提交 URL /v2",
          c_sd.submit_url() == "https://model.service-inference.ai/v2/video/generate")
    check("seedance-max 默认查询路径 /v2", c_sd.query_path == "/v2/video/tasks/{id}")
    t_db = Target(channel="db", base_url="https://model.service-inference.ai",
                  model="doubao-seedance-2-0-fast-260128-max", api=ApiConf(type="doubao-seedance-max"))
    check("make_client 分发 SdMaxClient (doubao-seedance-max)", isinstance(make_client(t_db), SdMaxClient))
    t_sp = Target(channel="sp", base_url="https://model.service-inference.ai", model="m",
                  api=ApiConf(type="seedance-max", submit_path="/v9/video/generate"))
    check("seedance-max 显式路径覆盖仍生效", make_client(t_sp).submit_url().endswith("/v9/video/generate"))

    # preparing 归进行中（wait_for_video 的成功/失败集合都不含它，继续轮询）
    c_sd.session.get = Mock(return_value=Mock(status_code=200, json=lambda: {
        "task": {"id": "mvt-p", "status": "preparing"}}))
    res_p = c_sd.poll("mvt-p")
    check("seedance-max preparing 归进行中", res_p["status"] == "preparing")
    check("preparing 不在成功/失败终态集合",
          res_p["status"] not in ("succeeded", "success", "completed", "done", "finished",
                                  "failed", "error", "cancelled", "canceled", "expired"))
    # completed 从 outputs[] 取片 + usage 从 task.usage 提取（计费审计的输入）
    c_sd.session.get = Mock(return_value=Mock(status_code=200, json=lambda: {
        "task": {"id": "mvt-p", "status": "completed", "outputs": ["https://o/v.mp4"],
                 "usage": {"completion_tokens": 40000, "total_tokens": 40000}}}))
    res_c = c_sd.poll("mvt-p")
    check("seedance-max completed→outputs 取片", res_c["video_url"] == "https://o/v.mp4")
    check("seedance-max usage 从 task.usage 提取", res_c["usage"].get("completion_tokens") == 40000)
    # 失败详情：task.error 字符串（复用 wan 的嵌套提取）
    check("seedance-max 失败详情提取", _failure_detail(
        {"raw": {"task": {"status": "failed", "error": "Reference material @Image1 could not be prepared"}}}
    ) == "Reference material @Image1 could not be prepared")

    # 压测注册表：两协议名同分发 SdMaxProtocol、/v2 默认路径
    sp2 = get_t2v_protocol("doubao-seedance-max")
    check("压测 doubao-seedance-max 分发同族协议", type(sp2).__name__ == "SdMaxProtocol")
    sspec = sp2.build_submit_request("https://model.service-inference.ai",
                                     "doubao-seedance-2-0-fast-260128-max", "p",
                                     {"resolution": "480p", "duration": 4}, "sk", {})
    check("压测 seedance-max 提交 URL /v2",
          sspec.url == "https://model.service-inference.ai/v2/video/generate")
    check("压测 seedance-max 报文与 wan 同族（content 数组无后缀）",
          sspec.json_data["content"] == [{"type": "text", "text": "p"}]
          and sspec.json_data["resolution"] == "480p")
    spq = sp2.build_poll_request("https://model.service-inference.ai", "mvt-z", "sk", {})
    check("压测 seedance-max 轮询 URL /v2", spq.url.endswith("/v2/video/tasks/mvt-z"))
    spr = sp2.parse_poll_response({"task": {"id": "mvt-z", "status": "preparing"}}, 200)
    check("压测 seedance-max preparing→WAITING", spr.state == "WAITING")
    spc = sp2.parse_poll_response({"task": {"id": "mvt-z", "status": "completed",
                                            "outputs": ["https://o/z.mp4"],
                                            "usage": {"completion_tokens": 40000}}}, 200)
    check("压测 seedance-max completed→SUCCESS 带 usage",
          spc.state == "SUCCESS" and spc.video_url == "https://o/z.mp4"
          and spc.usage.get("completion_tokens") == 40000)

    # 压测 minimax：分辨率官方小写枚举；H3 不被品牌前缀自带的 "max" 误判成 H3-Max
    mmp = get_t2v_protocol("minimax")
    res_h3, dur_h3, _ = mmp._adapt_minimax_params("MiniMax-H3", {"resolution": "1080p", "duration": 3})
    check("压测 H3 1080p→2k（官方小写）、时长下限 4s", res_h3 == "2k" and dur_h3 == 4)
    res_h3_720, dur_h3_720, _ = mmp._adapt_minimax_params("MiniMax-H3", {"resolution": "720p", "duration": 20})
    check("压测 H3 720p→768p、时长上限 15s", res_h3_720 == "768p" and dur_h3_720 == 15)
    res_max, dur_max, _ = mmp._adapt_minimax_params("MiniMax-H3-Max", {"resolution": "2k", "duration": 3})
    check("压测 H3-Max 2k→768p、时长下限 5s", res_max == "768p" and dur_max == 5)
    res_max_480, dur_max_480, _ = mmp._adapt_minimax_params("MiniMax-H3-Max", {"resolution": "480p", "duration": 30})
    check("压测 H3-Max 480p、时长上限 15s", res_max_480 == "480p" and dur_max_480 == 15)


def test_minimax_gateway(port):
    print(f"[minimax client :{port}]")
    from seedance_tester.client import make_client
    target = mk_target(port, "minimax")
    target.model = "MiniMax-H3"
    client = make_client(target)
    sub = client.submit("a red apple", {"resolution": "768p", "duration_s": 5})
    check("minimax submit task id", sub.task_id.startswith("mm-task-"), sub.task_id)
    url, _, last = client.wait_for_video(sub.task_id)
    check("minimax poll returns video url", url.endswith(".mp4"), url)
    check("minimax poll extracts usage", last.get("usage", {}).get("completion_tokens") == 108000)
    data = client.download(url)
    check("minimax download mp4 works", len(data) > 100000)


def test_wrong_type(port):
    print(f"[wrong type error :{port}]")
    from seedance_tester.client import make_client, ApiError
    # ark 网关 + openai_video 客户端 → 404，报错应带修改提示
    client = make_client(mk_target(port, "openai_video"))
    try:
        client.submit("a red apple", {"resolution": "1080p", "duration_s": 5, "fps": 24})
        check("wrong type 404 raises w/ hint", False, "no error raised")
    except ApiError as e:
        check("wrong type 404 raises w/ hint", e.status == 404 and "api.type" in str(e),
              f"status={e.status}")
    # 非法 type → ValueError
    try:
        make_client(mk_target(port, "bogus"))
        check("bogus type rejected", False)
    except ValueError as e:
        check("bogus type rejected w/ options", "ark" in str(e) and "openai_video" in str(e))


def test_bad_key(port):
    print(f"[auth rejection :{port}]")
    from seedance_tester.client import make_client, ApiError
    from seedance_tester.config import Target, ApiConf
    t = Target(channel="bad", base_url=f"http://127.0.0.1:{port}/v1",
               model="doubao-seedance-2-5-260628", api_key="sk-WRONG",
               api=ApiConf(type="ark"))
    try:
        make_client(t).submit("a red apple", {})
        check("bad key rejected", False, "no error raised")
    except ApiError as e:
        check("bad key rejected (401)", e.status == 401)


if __name__ == "__main__":
    test_config()
    test_scorer()
    test_billing()
    test_mock_usage()
    test_url_extraction()
    test_ark_body_fields()
    test_ark_lytokens_body_fields()
    test_openai_body_fields()
    test_hailuo_openai_body()
    test_minimax_unit()
    test_authenticity()
    test_wan_unit()
    test_ark_base()
    test_resolution_override()
    test_baseline_flow()

    procs = []
    try:
        for mode, port, fn in [("ark", 8901, test_ark),
                               ("openai", 8902, test_openai),
                               ("videos", 8903, test_videos),
                               ("suffix", 8905, test_suffix_only_gateway),
                               ("minimax", 8906, test_minimax_gateway)]:
            procs.append(run_gateway(mode, port))
            fn(port)
            if mode != "suffix":  # suffix 网关不参与 detect 候选验证
                test_auto_detect(port, mode)
        procs.append(run_gateway("ark", 8904))
        test_wrong_type(8904)
        test_bad_key(8904)
        test_auto_detect_exhausted(8904)
    finally:
        for p in procs:
            p.kill()

    print(f"\n通过 {len(PASS)} / 失败 {len(FAIL)}")
    if FAIL:
        print("失败项:", FAIL)
        sys.exit(1)
