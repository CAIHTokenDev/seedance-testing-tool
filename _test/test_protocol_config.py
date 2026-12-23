"""协议配置回归：全部离线，不调用渠道、不创建视频任务。"""
import contextlib
import io
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from seedance_tester.asset_smoke.protocols import protocol_catalog, validate_profile
from seedance_tester.asset_smoke.runner import main
from seedance_tester.asset_smoke.settings import Settings


class ProtocolConfigTests(unittest.TestCase):
    def setUp(self):
        self.env = patch.dict(os.environ, {}, clear=True)
        self.env.start()
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.env.stop)
        self.addCleanup(self.tmp.cleanup)

    def config(self, text):
        path = Path(self.tmp.name) / "config.yaml"
        path.write_text(text, encoding="utf-8")
        return str(path)

    def test_catalog_contains_all_protocols_and_required_defaults(self):
        by_id = {p["id"]: p for p in protocol_catalog()["items"]}
        self.assertIn("tokenlio", by_id)
        self.assertEqual(by_id["sandai-native"]["video_resolution"], "1080p")
        self.assertEqual(by_id["lumi"]["auth_mode"], "aksk")
        self.assertTrue(by_id["magi-doubao"]["requires_base_url"])

    def test_sora_legacy_requires_explicit_gateway(self):
        by_id = {p["id"]: p for p in protocol_catalog()["items"]}
        sora = by_id["openai-sora2"]
        self.assertTrue(sora["requires_base_url"])
        self.assertEqual(sora["base_url"], "")
        self.assertIn("旧版兼容", sora["label"])
        args = ["--no-config", "--protocol", "openai-sora2", "--api-key", "sk-test", "--dry-run"]
        with patch("requests.sessions.Session.request", side_effect=AssertionError("network called")):
            for extra in ([], ["--base-url", "https://api.openai.com"], ["--base-url", "https://API.OPENAI.COM.:443/"]):
                with self.subTest(extra=extra), contextlib.redirect_stderr(io.StringIO()) as err:
                    self.assertEqual(main(args + extra), 2)
                    self.assertIn("兼容网关", err.getvalue())
            for extra, env in ((["--base-url", "https://compat.example.test/tenant"], {}),
                               ([], {"BASE_URL": "https://compat.example.test/tenant"})):
                with self.subTest(extra=extra), patch.dict(os.environ, env), contextlib.redirect_stdout(io.StringIO()) as output:
                    self.assertEqual(main(args + extra), 0)
                    plan = json.loads(output.getvalue())
                    self.assertEqual(plan["base_url"], "https://compat.example.test/tenant")

    def test_profile_accepts_native_video_and_separate_origin(self):
        self.assertEqual(validate_profile({"video_style": "sandai_native",
            "asset_base_url": "https://assets.example.test"}), [])
        self.assertTrue(validate_profile({"asset_base_url": "/not-an-origin"}))
        self.assertTrue(validate_profile({"video_status_endpoint": "/tasks/{wrong}"}))
        self.assertTrue(validate_profile({"video_resolution": "999p"}))

    def test_protocol_switch_preserves_explicit_values_even_matching_old_defaults(self):
        settings = Settings(self.config('base_url: https://token.caih.com\nvideo:\n  model: doubao-seedance-2-0-260128\n  resolution: 720p\n'))
        settings.apply_overrides(protocol="sandai")
        self.assertEqual(settings.base_url, "https://token.caih.com")
        self.assertEqual(settings.video_model, "doubao-seedance-2-0-260128")
        self.assertEqual(settings.video_resolution, "720p")

    def test_implicit_defaults_follow_protocol(self):
        settings = Settings(self.config('{}'))
        settings.apply_overrides(protocol="sandai")
        self.assertEqual(settings.base_url, "https://api.sandai.cn/compatible/ark")
        self.assertEqual(settings.video_model, "magi-2")
        self.assertEqual(settings.video_resolution, "1080p")

    def test_tenant_version_prefix_is_preserved(self):
        settings = Settings(self.config('{}'))
        settings.apply_overrides(protocol="magi-doubao", base_url="https://tenant.test/v1")
        self.assertEqual(settings.base_url, "https://tenant.test/v1")
        with patch.dict(os.environ, {"BASE_URL": "https://tenant.test/v1"}):
            settings = Settings(self.config('{}'))
            settings.apply_overrides(protocol="magi-doubao")
            self.assertEqual(settings.base_url, "https://tenant.test/v1")

    def test_dry_run_does_not_call_network_or_create_output(self):
        secret = "sk-private-offline-test"
        config = self.config(f'api_key: {secret}\noutput_root: {Path(self.tmp.name).as_posix()}/out\n')
        output = io.StringIO()
        with patch("requests.sessions.Session.request", side_effect=AssertionError("network called")), contextlib.redirect_stdout(output):
            code = main(["--config", config, "--protocol", "sandai-native", "--dry-run",
                         "--model", "explicit-model", "--protocol-profile", '{"video_model":"profile-default"}'])
        self.assertEqual(code, 0)
        plan = json.loads(output.getvalue())
        self.assertEqual(plan["model"], "explicit-model")
        self.assertEqual(plan["resolution"], "1080p")
        self.assertNotIn(secret, output.getvalue())
        self.assertFalse((Path(self.tmp.name) / "out").exists())

    def test_no_config_ignores_local_yaml(self):
        config = self.config('protocol: gateway\nvideo:\n  resolution: 480p\n')
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            code = main(["--config", config, "--no-config", "--protocol", "sandai-native",
                         "--api-key", "sk-test", "--dry-run"])
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(output.getvalue())["resolution"], "1080p")

    def test_reference_image_defaults_only_for_direct_family(self):
        # 直出族：未配置 → 默认内置测试图，参考图步计划执行。
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            code = main(["--no-config", "--protocol", "magi-doubao",
                         "--base-url", "https://tenant.test/v2/llm",
                         "--api-key", "sk-test", "--dry-run"])
        self.assertEqual(code, 0)
        plan = json.loads(output.getvalue())
        self.assertTrue(plan["reference_image_url"].endswith("/assets/test_image.png"))
        step = next(x for x in plan["steps"] if x["case_id"] == "reference-image-render")
        self.assertTrue(step["planned"])
        # 显式 off → 关闭该段（不能被默认值补回去）。
        with contextlib.redirect_stdout(io.StringIO()):
            code = main(["--no-config", "--protocol", "magi-doubao",
                         "--base-url", "https://tenant.test/v2/llm",
                         "--api-key", "sk-test", "--dry-run",
                         "--reference-image-url", "off"])
        self.assertEqual(code, 0)
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            main(["--no-config", "--protocol", "magi-doubao",
                  "--base-url", "https://tenant.test/v2/llm",
                  "--api-key", "sk-test", "--dry-run",
                  "--reference-image-url", "off"])
        plan = json.loads(output.getvalue())
        self.assertEqual(plan["reference_image_url"], "(未启用)")
        step = next(x for x in plan["steps"] if x["case_id"] == "reference-image-render")
        self.assertFalse(step["planned"])
        # 素材库族：默认值不注入（否则预检会因"仅直出族支持"拒收整跑）。
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            code = main(["--no-config", "--protocol", "gateway", "--dry-run",
                         "--api-key", "sk-test"])
        self.assertEqual(code, 0)
        plan = json.loads(output.getvalue())
        self.assertEqual(plan["reference_image_url"], "(未启用)")

    def test_custom_profile_resolution_is_used_in_plan(self):
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            code = main(["--no-config", "--protocol", "custom", "--base-url", "https://x.test",
                         "--api-key", "sk-test", "--dry-run", "--protocol-profile",
                         '{"video_resolution":"1080p","video_model":"custom-model"}'])
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(output.getvalue())["resolution"], "1080p")

    def test_incompatible_options_and_invalid_profile_fail_before_network(self):
        config = self.config('{}')
        for args in (["--protocol", "ark", "--skip-video"],
                     ["--protocol", "gateway", "--reference-image-url", "https://x.test/a.png"],
                     ["--protocol", "lumi"], ["--protocol-profile", "[]"]):
            with self.subTest(args=args), contextlib.redirect_stderr(io.StringIO()), patch(
                "requests.sessions.Session.request", side_effect=AssertionError("network called")):
                self.assertEqual(main(["--config", config, "--api-key", "sk-test", "--dry-run", *args]), 2)


if __name__ == "__main__":
    unittest.main()
