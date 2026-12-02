"""接入验收：仅增加渠道文件与报文样本，三个入口都能执行不同形状的协议。"""
import asyncio
import copy
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch

import httpx

from seedance_tester.channel_profiles import PROTOCOL_REGISTRY, PROFILE_FIELDS, protocol_catalog
from seedance_tester.protocol_packages import PACKAGE_ROOT, load_profiles, validate_profile, merge
from seedance_tester.protocol_generation import ChannelProfile
from seedance_tester.protocol_mapping import render, pointer, MISSING
from seedance_tester.protocol_packages import check_fixtures
from seedance_tester.asset_smoke.mapped import MappedAssetClient
from types import SimpleNamespace
from seedance_tester.config import ApiConf, Target
from seedance_tester.client import make_client
from seedance_tester.asset_smoke.video_client import MappedVideoClient
from seedance_tester.videostress.protocols import get_t2v_protocol
from seedance_tester.videostress.config import parse_config
from seedance_tester.videostress.t2v_runner import T2VRunner

ROOT = Path(__file__).resolve().parents[1]
FIXTURE = json.loads((PACKAGE_ROOT / "examples/fixtures/nested-demo.json").read_text(encoding="utf-8"))


class Handler(BaseHTTPRequestHandler):
    calls = []

    def log_message(self, *args):
        pass

    def send_json(self, value, code=200):
        body = json.dumps(value).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def handle_call(self):
        body = self.rfile.read(int(self.headers.get("Content-Length", 0)))
        self.calls.append((self.command, self.path, body, dict(self.headers)))
        if self.path.endswith("/jobs/create"):
            self.send_json(FIXTURE["submit_response"], 201)
        elif "/jobs/status?view=full" in self.path:
            value = copy.deepcopy(FIXTURE["poll_response"])
            value["payload"]["result"]["files"][0]["link"] = f"http://127.0.0.1:{self.server.server_port}/video.mp4"
            self.send_json(value)
        elif self.path.endswith("/media"):
            self.send_json({"payload": {"media": {"key": "media-42"}}})
        elif self.path.endswith("/media/media-42"):
            self.send_json({"payload": {"media": {"key": "media-42", "phase": "ready"}}})
        elif self.path in ("/video.mp4", "/input.png"):
            content = b"offline-media"
            self.send_response(200)
            self.send_header("Content-Length", str(len(content)))
            self.end_headers()
            self.wfile.write(content)
        else:
            self.send_json({"message": "unexpected path"}, 404)

    do_PUT = handle_call
    do_POST = handle_call
    do_GET = handle_call


class ProtocolPackageTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.profiles = load_profiles([PACKAGE_ROOT, PACKAGE_ROOT / "examples"])
        cls.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()
        cls.base = f"http://127.0.0.1:{cls.server.server_port}/tenant/v1"

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()
        cls.thread.join()

    def setUp(self):
        self.registry = patch.dict(PROTOCOL_REGISTRY, self.profiles)
        self.registry.start()
        self.addCleanup(self.registry.stop)
        Handler.calls.clear()
        self.profile = ChannelProfile.resolve("nested-demo")

    def test_external_file_and_inheritance_produce_same_golden_body_for_three_engines(self):
        inputs = FIXTURE["inputs"]
        params = {key: value for key, value in inputs.items() if key not in ("model", "prompt")}
        q = make_client(Target(channel="offline", base_url=self.base, model=inputs["model"], api_key="offline-key",
                               api=ApiConf(type="channel", channel_profile="nested-demo")))
        self.addCleanup(q.session.close)
        s = get_t2v_protocol("channel", "nested-demo")
        a = MappedVideoClient(self.base, "offline-key", protocol="nested-demo", spec=self.profiles["nested-demo"])
        self.addCleanup(a.session.close)
        wire = s.build_submit_request(self.base, inputs["model"], inputs["prompt"], params, "offline-key", {})
        self.assertEqual(wire.method, "PUT")
        self.assertEqual(wire.url, self.base + FIXTURE["submit_path"])
        for body in (q._build_body(inputs["prompt"], params), a.build_payload(inputs["model"], inputs["prompt"]), wire.json_data):
            self.assertEqual(body, FIXTURE["submit_body"])
            self.assertIs(type(body["parameters"]["seconds"]), int)
        result = self.profile.parse(FIXTURE["poll_response"])
        self.assertEqual((result.state, result.video_url, result.usage), ("SUCCESS", "https://cdn.test/video.mp4", {"completion_tokens":42}))

    def test_quality_calls_configured_methods_and_nested_poll_body(self):
        q = make_client(Target(channel="offline", base_url=self.base, model="example-video", api_key="offline-key",
                               api=ApiConf(type="channel", channel_profile="nested-demo")))
        self.addCleanup(q.session.close)
        result = q.submit("离线测试", {"duration_s":5, "resolution":"720p"})
        q.poll(result.task_id)
        self.assertEqual([(m, p) for m, p, _, _ in Handler.calls], [("PUT", self.base_path("/jobs/create")), ("POST", self.base_path("/jobs/status?view=full"))])
        self.assertEqual(json.loads(Handler.calls[1][2]), FIXTURE["poll_body"])

    def base_path(self, path):
        return "/tenant/v1" + path

    def test_stress_runs_configured_submit_and_poll_without_adapter_changes(self):
        async def run():
            cfg = parse_config({"model":{"name":"example-video"}, "endpoint":{"url":self.base,
                "api_key":"offline-key", "protocol":"channel", "channel_profile":"nested-demo",
                "extra":{"resolution":"720p", "duration_s":5}}, "phases":[{"concurrency":1,"requests":1}]})
            async with httpx.AsyncClient() as client:
                runner = T2VRunner(cfg, client)
                runner.poll_interval = 0
                return await runner.execute_request("offline", "离线测试", "profile")
        result = asyncio.run(run())
        self.assertEqual(result.status, "SUCCESS")
        self.assertEqual(json.loads(Handler.calls[1][2]), FIXTURE["poll_body"])

    def test_smoke_cli_discovers_external_package_and_runs_asset_workflow(self):
        with tempfile.TemporaryDirectory() as tmp:
            config = Path(tmp) / "smoke.yaml"
            config.write_text(json.dumps({"output_root":tmp, "asset":{"test_image_url":f"http://127.0.0.1:{self.server.server_port}/input.png"},
                "timeouts":{"video_poll_interval":0,"asset_poll_interval":0}}), encoding="utf-8")
            env = {**os.environ, "SEEDANCE_PROTOCOL_DIR":str(PACKAGE_ROOT / "examples"), "PYTHONUTF8":"1"}
            result = subprocess.run([sys.executable, "asset_smoke.py", "--config",str(config), "--protocol","nested-assets",
                "--base-url",self.base,"--api-key","offline-key"], cwd=ROOT, env=env, text=True, encoding="utf-8", capture_output=True, timeout=20)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            reports = list(Path(tmp).rglob("retained_assets.json"))
            self.assertEqual(len(reports), 1)
            report = json.loads(reports[0].read_text(encoding="utf-8"))
            self.assertEqual([s["verdict"] for s in report["details"]], ["PASS"] * 4)
            create = next(json.loads(body) for _, path, body, _ in Handler.calls if path.endswith("/jobs/create"))
            self.assertEqual(create["input"]["reference"], "media:media-42")
            self.assertNotIn("offline-key", reports[0].read_text(encoding="utf-8"))

    def test_header_and_anonymous_auth_do_not_inherit_bearer(self):
        for auth in ({"plugin":"header","header":"X-Vendor-Key"}, {"plugin":"none"}):
            spec = copy.deepcopy(self.profiles["nested-demo"])
            spec["definition"]["auth"] = auth
            q = make_client(Target(channel="offline", base_url=self.base, model="m", api_key="offline-key",
                api=ApiConf(type="channel", channel_profile="nested-demo", protocol_profile={"definition":spec["definition"]})))
            self.addCleanup(q.session.close)
            q.submit("offline", {})
            headers = Handler.calls[-1][3]
            self.assertNotIn("Authorization", headers)
            if auth["plugin"] == "header":
                self.assertEqual(headers["X-Vendor-Key"], "offline-key")

    def test_reference_only_direct_profile_skips_text_and_runs_reference_case(self):
        definition = copy.deepcopy(self.profiles["nested-demo"]["definition"])
        definition["video"]["requires_reference"] = True
        with tempfile.TemporaryDirectory() as tmp:
            config = Path(tmp) / "smoke.yaml"
            config.write_text(json.dumps({"output_root":tmp,"timeouts":{"video_poll_interval":0}}), encoding="utf-8")
            env = {**os.environ, "SEEDANCE_PROTOCOL_DIR":str(PACKAGE_ROOT / "examples"), "PYTHONUTF8":"1"}
            command = [sys.executable,"asset_smoke.py","--config",str(config),"--protocol","nested-demo",
                "--base-url",self.base,"--api-key","offline-key","--protocol-profile",json.dumps({"definition":definition})]
            result = subprocess.run(command, cwd=ROOT, env=env, text=True, encoding="utf-8", capture_output=True, timeout=20)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            report = json.loads(next(Path(tmp).rglob("retained_assets.json")).read_text(encoding="utf-8"))
            self.assertEqual([s["verdict"] for s in report["details"]], ["SKIP","SKIP","PASS"])
            count = len(Handler.calls)
            result = subprocess.run([*command,"--reference-image-url","off"], cwd=ROOT, env=env, capture_output=True, timeout=20)
            self.assertEqual(result.returncode, 2)
            self.assertEqual(len(Handler.calls), count)

    def test_unknown_status_missing_artifact_and_business_error_fail_explicitly(self):
        for change, message in (("unknown", "未声明"), ("missing", "视频地址"), ("business", "拒绝")):
            raw = copy.deepcopy(FIXTURE["poll_response"])
            if change == "unknown": raw["payload"]["job"]["phase"] = "new-vendor-state"
            if change == "missing": raw["payload"]["result"] = {}
            if change == "business": raw.update(code=403, error={"message":"拒绝"})
            result = self.profile.parse(raw)
            self.assertEqual(result.state, "FAILED")
            self.assertIn(message, result.error)

    def test_render_preserves_types_and_omission_and_rejects_invalid_conversion(self):
        self.assertEqual(render({"x":{"$from":"fps","default":False}}, {}), {"x":False})
        self.assertEqual(render({"x":{"$from":"reference","omit_if_empty":True}}, {}), {})
        self.assertEqual(render({"$from":"duration_s","type":"integer"}, {"duration_s":"5"}), 5)
        for value in (True, "5.5", "nan"):
            with self.assertRaises(ValueError): render({"$from":"duration_s","type":"integer"}, {"duration_s":value})
        with self.assertRaises(ValueError): render({"$from":"model"}, {})
        self.assertEqual(pointer({"a/b":[{"~key":42}]}, "/a~1b/0/~0key"), 42)
        self.assertIs(pointer({}, "/absent"), MISSING)
        self.assertEqual(render([{"$when":"reference","value":{"url":{"$from":"reference"}}}], {}), [])
        self.assertEqual(render({"$from":"resolution","map":{"720p":"1280x720"}}, {"resolution":"720p"}), "1280x720")
        with self.assertRaises(ValueError): render({"$from":"resolution","map":{"720p":"1280x720"}}, {"resolution":"1080p"})
        with self.assertRaises(ValueError): render({"$from":"fps","type":"boolean"}, {"fps":1})

    def test_ark_template_can_reuse_legacy_wire_contract_with_optional_reference(self):
        profile = ChannelProfile.resolve("ark-config-demo")
        legacy = ChannelProfile.resolve("ark")
        for image in ({}, {"image_url":"https://images.test/one.png"}, {"asset_id":"asset-42"}):
            self.assertEqual(profile.payload("m", "offline", {"resolution":"720p"}, **image),
                             legacy.payload("m", "offline", {"resolution":"720p"}, **image))

    def test_multipart_asset_upload_uses_declared_field_and_real_boundary(self):
        spec = copy.deepcopy(self.profiles["nested-assets"])
        spec["definition"]["assets"]["upload"].update(encoding="multipart", file_field="image_file", body={"name":{"$from":"name"}})
        settings = SimpleNamespace(asset_base_url=None, base_url=self.base, api_key="offline-key", request_timeout=5,
                                   effective_spec=spec, ark_access_key="", ark_secret_key="")
        client = MappedAssetClient(settings)
        self.addCleanup(client.session.close)
        with tempfile.TemporaryDirectory() as tmp:
            image = Path(tmp) / "one.png"
            image.write_bytes(b"offline-test-image")
            result, _ = client.execute("upload", {"name":"sample"}, image)
        self.assertEqual(result["asset_id"], "media-42")
        _, _, body, headers = Handler.calls[-1]
        self.assertIn("multipart/form-data; boundary=", headers["Content-Type"])
        self.assertIn(b'name="image_file"', body)
        self.assertIn(b"offline-test-image", body)

    def test_fixture_checker_accepts_new_files_and_detects_wrong_contract_without_network(self):
        with patch("requests.sessions.Session.request", side_effect=AssertionError("network called")):
            self.assertTrue(check_fixtures(PACKAGE_ROOT / "examples/fixtures")["ok"])
            with tempfile.TemporaryDirectory() as tmp:
                fixture = copy.deepcopy(FIXTURE)
                fixture["submit_body"]["parameters"]["seconds"] = "5"
                path = Path(tmp) / "bad.json"
                path.write_text(json.dumps(fixture), encoding="utf-8")
                self.assertFalse(check_fixtures(path)["ok"])

    def test_schema_rejects_unknown_fields_sources_versions_and_invalid_workflows(self):
        for change in ("unknown", "source", "version", "workflow", "get-body", "plugin", "placeholder"):
            definition = copy.deepcopy(self.profiles["nested-assets"]["definition"])
            if change == "unknown": definition["unexpected"] = True
            if change == "source": definition["video"]["submit"]["body"] = {"x":{"$from":"api_key"}}
            if change == "version": definition["version"] = True
            if change == "workflow": definition["assets"]["workflow"] = ["upload","download","render"]
            if change == "get-body": definition["video"]["poll"]["method"] = "GET"
            if change == "plugin": definition["auth"]["plugin"] = "import:os.system"
            if change == "placeholder": definition["video"]["poll"]["path"] = "/jobs/{secret_key}"
            with self.subTest(change=change): self.assertTrue(validate_profile({"definition":definition}))

    def test_loader_rejects_cycles_duplicates_and_invalid_files(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "channels").mkdir()
            (root / "templates").mkdir()
            (root / "channels/x.json").write_text(json.dumps({"schema_version":1,"id":"x","extends":"loop"}))
            (root / "templates/loop.json").write_text(json.dumps({"schema_version":1,"id":"loop","extends":"loop"}))
            with self.assertRaisesRegex(ValueError, "循环"): load_profiles([root])
            with self.assertRaisesRegex(ValueError, "重复"): load_profiles([PACKAGE_ROOT, PACKAGE_ROOT])

    def test_template_inheritance_can_replace_or_delete_fields_without_mutating_parent(self):
        parent = {"body":{"old":1,"keep":2},"headers":{"X-Legacy":"yes"}}
        self.assertEqual(merge(parent, {"body":{"$replace":{"new":3}}, "headers":{"X-Legacy":{"$delete":True}}}),
                         {"body":{"new":3},"headers":{}})
        self.assertEqual(parent["body"], {"old":1,"keep":2})

    def test_catalog_and_cli_validator_export_single_schema_and_normalized_profile(self):
        catalog = protocol_catalog()
        self.assertEqual(set(catalog["profile_schema"]["properties"]), set(PROFILE_FIELDS))
        definition = self.profiles["nested-assets"]["definition"]
        result = subprocess.run([sys.executable,"-m","seedance_tester.protocol_packages","validate"],
            cwd=ROOT, input=json.dumps({"definition":definition}), text=True, capture_output=True, timeout=10)
        parsed = json.loads(result.stdout)
        self.assertTrue(parsed["ok"])
        self.assertEqual(parsed["profile"]["asset_family"], "mapped")
        self.assertEqual(parsed["profile"]["video_submit_endpoint"], "/jobs/create")


if __name__ == "__main__":
    unittest.main()
