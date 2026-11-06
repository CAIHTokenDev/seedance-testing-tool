"""Base64 参数校验：单次报文、故障归类、预算、隐私及原评分隔离。"""
import base64
import copy
import io
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

import requests

from seedance_tester import capabilities as cap, run, analyzer
from seedance_tester.client import (ApiError, ArkClient, ArkLytokensClient, BaseClient,
                                    OpenAIVideoClient, MiniMaxClient)
from seedance_tester.config import (ApiConf, Config, RunConf, Target, CapabilitiesConf,
                                    ImageAssetConf, _parse_capabilities)
from seedance_tester.image_inputs import demo_image, ImageInputError
from seedance_tester.report import render_report


def http_response(data, status=200):
    response = MagicMock()
    response.status_code = status
    response.json.return_value = data
    return response


class FakeClient(BaseClient):
    def __init__(self, target, failures=None):
        super().__init__(target)
        self.calls = []
        self.failures = failures or {}
        self.wait_for_video = MagicMock(side_effect=AssertionError("must not wait"))
        self.poll = MagicMock(side_effect=AssertionError("must not poll"))
        self.download = MagicMock(side_effect=AssertionError("must not download"))

    def image_input_support(self, transport):
        return True

    def submit_image(self, prompt, params, image_url):
        self.calls.append((prompt, params, image_url))
        if "base64" in self.failures:
            raise self.failures["base64"]
        return MagicMock(task_id="TASK_CANARY", raw={"secret": "RESPONSE_CANARY"})


class CapabilityTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.image = demo_image()
        (self.root / "control.png").write_bytes(self.image.data)
        self.target = Target("test", "https://api.test/v1", "model", api_key="API_KEY_CANARY",
                             api=ApiConf(type="ark"))
        self.cfg = Config(RunConf(output_root=str(self.root / "output")), [self.target],
                          config_path=str(self.root / "config.yaml"),
                          capabilities=CapabilitiesConf(
                              control_image=ImageAssetConf("https://images.test/control?secret=URL_CANARY", "control.png")))

    def prepared(self):
        cases = cap.plan_capabilities(self.cfg, self.target)
        with patch.object(cap, "load_url_image", side_effect=AssertionError("unexpected URL read")) as remote:
            cap.prepare_capabilities(self.cfg, cases)
            remote.assert_not_called()
        return cases

    def test_config_validation_and_default_compatibility(self):
        self.assertEqual(_parse_capabilities(None).duration_s, 5)
        for value in ({"duration_s": 0}, {"duration_s": True},
                      {"control_image": {"url": 123}}, []):
            with self.subTest(value=value), self.assertRaises(ValueError):
                _parse_capabilities(value)

    def test_removed_config_rejected_without_exposing_or_migrating_assets(self):
        for value in (None, {}, False, {"authorized": False},
                      {"url": "https://private.test/REMOVED_ASSET_CANARY", "authorized": True}):
            with self.subTest(value=value), self.assertRaisesRegex(ValueError, "face_image 已移除") as error:
                _parse_capabilities({"face_image": value})
            self.assertNotIn("REMOVED_ASSET_CANARY", str(error.exception))
        for value in (True, False, None, "AUTH_CANARY"):
            with self.subTest(value=value), self.assertRaisesRegex(ValueError, "authorized 已移除"):
                _parse_capabilities({"control_image": {"authorized": value}})
        self.assertFalse(hasattr(CapabilitiesConf(), "face_image"))
        self.assertFalse(hasattr(ImageAssetConf(), "authorized"))

    def test_plan_and_summary_only_contain_base64(self):
        for demo in (False, True):
            cases = cap.plan_capabilities(self.cfg, self.target, demo=demo)
            self.assertEqual([c.record["test_id"] for c in cases], ["image_base64"])
            self.assertEqual(cases[0].record["verification_mode"], "request_acceptance")
        self.assertEqual(set(cap.summarize_capabilities()["summary"]), {"image_base64"})
        legacy = [{"test_id": test_id, "attempted": True}
                  for test_id in ("real_person_image", "image_url_control")]
        before = copy.deepcopy(legacy)
        result = cap.summarize_capabilities(legacy + [None, {"test_id": []}], enabled=True)
        self.assertEqual(result["tests"], [])
        self.assertEqual(result["submission_attempts"], 0)
        self.assertEqual(legacy, before)

    def test_stale_or_duplicate_plan_rejected_before_reads_and_submits(self):
        valid = cap.plan_capabilities(self.cfg, self.target)
        invalid = []
        for change in ({"test_id": "real_person_image", "asset_id": "face"},
                       {"test_id": "image_url_control"}, {"transport": "url"},
                       {"verification_mode": None}, {"test_id": []}):
            case = copy.deepcopy(valid[0])
            case.record.update(change)
            invalid.append([case])
        for cases in invalid + [[valid[0], valid[0]]]:
            with patch.object(cap, "load_url_image") as remote, patch.object(cap, "load_local_image") as local:
                with self.assertRaises(ValueError):
                    cap.prepare_capabilities(self.cfg, cases)
                remote.assert_not_called()
                local.assert_not_called()
            client = FakeClient(self.target)
            with self.assertRaises(ValueError):
                cap.run_capabilities(client, cases)
            self.assertEqual(client.calls, [])

    def test_ark_image_contract_and_lytokens_whitelist(self):
        params = {"resolution": "720p", "duration_s": 5, "fps": 24}
        for cls in (ArkClient, ArkLytokensClient):
            with self.subTest(client=cls.__name__):
                client = cls(self.target)
                original = client._build_body("prompt", params)
                client.session.post = MagicMock(return_value=http_response({"id": "task"}))
                client.submit_image("prompt", params, self.image.data_url())
                client.session.post.assert_called_once()
                self.assertFalse(client.session.post.call_args.kwargs["allow_redirects"])
                body = client.session.post.call_args.kwargs["json"]
                self.assertEqual(body["content"][0], original["content"][0])
                self.assertEqual(body["content"][1]["role"], "first_frame")
                payload = body["content"][1]["image_url"]["url"]
                self.assertTrue(payload.startswith("data:image/png;base64,"))
                self.assertEqual(base64.b64decode(payload.split(",", 1)[1], validate=True), self.image.data)
                self.assertEqual(client._build_body("prompt", params), original)
                if cls is ArkLytokensClient:
                    self.assertEqual(set(body), {"model", "content", "resolution", "duration", "ratio"})
                    self.assertEqual(body["content"][0]["text"], "prompt")
                client.session.post.reset_mock()
                client.submit("prompt", params)
                self.assertNotIn("allow_redirects", client.session.post.call_args.kwargs)

    def test_accepted_and_ambiguous_responses_only_submit_once(self):
        responses = [(200, {"id": "task"}, True), (201, {"task_id": 123}, True),
                     (202, {"data": {"id": "task"}}, True), (204, {}, False),
                     (200, [], False), (200, {"id": {}}, False), (202, {"id": True}, False),
                     (200, {"id": " "}, False), (200, {"id": ["SECRET"]}, False),
                     (200, {"id": 1.5}, False), (200, {"id": -1}, False)]
        for status, data, accepted in responses:
            with self.subTest(status=status, data=data):
                client = ArkClient(self.target)
                client.session.post = MagicMock(return_value=http_response(data, status))
                client.wait_for_video = MagicMock(side_effect=AssertionError("wait"))
                result = cap.run_capabilities(client, self.prepared())
                rec = result["tests"][0]
                self.assertEqual(rec["outcome"], "request_accepted" if accepted else "api_error")
                self.assertIs(rec["submitted"], accepted)
                self.assertIs(rec["submission_uncertain"], not accepted)
                client.session.post.assert_called_once()
                client.wait_for_video.assert_not_called()

    def test_error_response_with_id_is_not_accepted(self):
        for data, expected in (
                ({"id": "task", "error": {"code": "unsupported_base64"}}, "api_unsupported"),
                ({"data": {"id": "task", "error": {"code": "invalid_image"}}}, "input_invalid"),
                ({"id": "task", "status": "failed"}, "api_error"),
                ({"id": "task", "status": "FAILED"}, "api_error"),
                ({"data": {"id": "task", "status": " Failed "}}, "api_error"),
                ({"id": "task", "status": "Rejected"}, "api_error"),
                ({"id": "task", "success": False}, "api_error"),
                ({"id": "task", "error": {"message": "RESPONSE_CANARY"}}, "api_error")):
            with self.subTest(data=data):
                client = ArkClient(self.target)
                client.session.post = MagicMock(return_value=http_response(data))
                result = cap.run_capabilities(client, self.prepared())
                self.assertEqual(result["tests"][0]["outcome"], expected)
                self.assertFalse(result["tests"][0]["submitted"])
                self.assertIs(result["tests"][0]["submission_uncertain"], expected == "api_error")
                client.session.post.assert_called_once()
                self.assertNotIn("RESPONSE_CANARY", json.dumps(result))

    def test_submission_redirect_is_not_followed(self):
        for status in (301, 302, 307, 308):
            client = ArkClient(self.target)
            response = http_response({}, status)
            response.headers = {"Location": "https://other.test/PRIVATE"}
            client.session.post = MagicMock(return_value=response)
            result = cap.run_capabilities(client, self.prepared())
            self.assertEqual(result["tests"][0]["outcome"], "api_error")
            client.session.post.assert_called_once()
            self.assertFalse(client.session.post.call_args.kwargs["allow_redirects"])
            self.assertNotIn("PRIVATE", json.dumps(result))

    def test_openai_video_image_contract(self):
        params = {"resolution": "720p", "duration_s": 5, "fps": 24}
        client = OpenAIVideoClient(self.target)
        self.assertTrue(client.image_input_support("base64"))
        self.assertTrue(client.image_input_support("url"))
        client.session.post = MagicMock(return_value=http_response({"id": "task-openai"}))
        client.submit_image("prompt", params, self.image.data_url())
        client.session.post.assert_called_once()
        self.assertFalse(client.session.post.call_args.kwargs["allow_redirects"])
        body = client.session.post.call_args.kwargs["json"]
        self.assertEqual(body["image_url"], self.image.data_url())
        self.assertEqual(body["input_reference"], self.image.data_url())
        self.assertIn("prompt", body)
        client.session.post.reset_mock()
        client.submit("prompt", params)
        self.assertNotIn("allow_redirects", client.session.post.call_args.kwargs)
        body_submit = client.session.post.call_args.kwargs["json"]
        self.assertNotIn("image_url", body_submit)
        self.assertNotIn("input_reference", body_submit)

    def test_minimax_image_contract(self):
        params = {"resolution": "768p", "duration_s": 5}
        client = MiniMaxClient(self.target)
        self.assertTrue(client.image_input_support("base64"))
        self.assertTrue(client.image_input_support("url"))
        client.session.post = MagicMock(return_value=http_response({
            "task_id": "task-minimax",
            "base_resp": {"status_code": 0, "status_msg": "success"}
        }))
        client.submit_image("prompt", params, self.image.data_url())
        client.session.post.assert_called_once()
        self.assertFalse(client.session.post.call_args.kwargs["allow_redirects"])
        body = client.session.post.call_args.kwargs["json"]
        self.assertEqual(body["first_frame_image"], self.image.data_url())
        self.assertEqual(body["model"], self.target.model)
        client.session.post.reset_mock()
        client.submit("prompt", params)
        self.assertNotIn("allow_redirects", client.session.post.call_args.kwargs)
        body_submit = client.session.post.call_args.kwargs["json"]
        self.assertNotIn("first_frame_image", body_submit)

    def test_unadapted_client_never_posts_or_reads(self):
        class UnadaptedClient(BaseClient):
            pass

        client = UnadaptedClient(self.target)
        client.session.post = MagicMock()
        self.assertFalse(client.image_input_support("base64"))
        with self.assertRaises(ApiError) as error:
            client.submit_image("prompt", {}, self.image.data_url())
        self.assertEqual(error.exception.category, "tool_unsupported")
        with patch("seedance_tester.capabilities.make_client", return_value=client):
            cases = cap.plan_capabilities(self.cfg, self.target)
        with patch.object(cap, "load_url_image") as remote, patch.object(cap, "load_local_image") as local:
            cap.prepare_capabilities(self.cfg, cases)
            result = cap.run_capabilities(client, cases)
            remote.assert_not_called()
            local.assert_not_called()
        client.session.post.assert_not_called()
        self.assertEqual(result["tests"][0]["outcome"], "tool_unsupported")

    def test_local_source_takes_precedence_without_reading_url(self):
        cases = self.prepared()
        self.assertEqual(len(cases), 1)
        self.assertEqual(cases[0].image_url, self.image.data_url())
        self.assertNotIn("pair_id", cases[0].record)
        self.assertNotIn("url_control_available", cases[0].record)

    def test_url_is_only_a_source_for_base64(self):
        self.cfg.capabilities.control_image.path = ""
        cases = cap.plan_capabilities(self.cfg, self.target)
        with patch.object(cap, "load_url_image", return_value=self.image) as remote, \
                patch.object(cap, "load_local_image") as local:
            cap.prepare_capabilities(self.cfg, cases)
            remote.assert_called_once_with(self.cfg.capabilities.control_image.url)
            local.assert_not_called()
        client = FakeClient(self.target)
        result = cap.run_capabilities(client, cases)
        self.assertEqual(len(client.calls), 1)
        self.assertEqual(client.calls[0][2], self.image.data_url())
        self.assertEqual(result["tests"][0]["outcome"], "request_accepted")

    def test_invalid_source_does_not_submit_or_fall_back(self):
        self.cfg.capabilities.control_image.path = "missing.png"
        cases = self.prepared()
        client = FakeClient(self.target)
        result = cap.run_capabilities(client, cases)
        self.assertEqual(client.calls, [])
        self.assertEqual(result["tests"][0]["outcome"], "input_invalid")
        self.cfg.capabilities.control_image.path = ""
        cases = cap.plan_capabilities(self.cfg, self.target)
        with patch.object(cap, "load_url_image", side_effect=ImageInputError("failed", "safe")):
            cap.prepare_capabilities(self.cfg, cases)
        self.assertEqual(cases[0].record["outcome"], "input_invalid")

    def test_tampered_base64_payload_is_not_submitted(self):
        for payload in ("https://other.test/image", "data:image/png;base64,invalid"):
            cases = self.prepared()
            cases[0].image_url = payload
            client = FakeClient(self.target)
            result = cap.run_capabilities(client, cases)
            self.assertEqual(client.calls, [])
            self.assertEqual(result["tests"][0]["outcome"], "input_invalid")

    def test_acceptance_never_waits_downloads_analyzes_or_leaks(self):
        client = FakeClient(self.target)
        messages = []
        before = set(self.root.rglob("*"))
        with patch.object(analyzer, "analyze_video", side_effect=AssertionError("analyze")) as analyze:
            result = cap.run_capabilities(client, self.prepared(), log=messages.append)
            analyze.assert_not_called()
        for method in (client.wait_for_video, client.poll, client.download):
            method.assert_not_called()
        self.assertEqual(set(self.root.rglob("*")), before)
        self.assertEqual(len(client.calls), 1)
        self.assertEqual(result["submission_attempts"], 1)
        rec = result["tests"][0]
        self.assertEqual(rec["outcome"], "request_accepted")
        for field in ("generation_status", "artifact_status", "meta", "video_ref", "usage_reported", "latency_s"):
            self.assertNotIn(field, rec)
        report = render_report({"capabilities": result, "total": 0})
        text = json.dumps(result) + report + "".join(messages)
        for secret in ("URL_CANARY", "API_KEY_CANARY", "RESPONSE_CANARY", "TASK_CANARY",
                       str(self.root), self.image.data_url()):
            self.assertNotIn(secret, text)
        self.assertIn("不证明图片被使用或生成成功", report)
        self.assertNotIn("有效出片", report)
        self.assertNotIn("真人", report)
        self.assertNotIn("活体", report)

    def test_submit_failures_never_retry_or_wait(self):
        for failure, expected, uncertain in (
                (ApiError("SECRET", category="api_unsupported", unsupported_scope="base64"), "api_unsupported", False),
                (ApiError("SECRET", category="moderation_rejected"), "moderation_rejected", False),
                (requests.ConnectionError("SECRET"), "network_error", True),
                (requests.Timeout("SECRET"), "timeout", True),
                (RuntimeError("SECRET"), "tool_error", True)):
            with self.subTest(outcome=expected):
                client = FakeClient(self.target, {"base64": failure})
                result = cap.run_capabilities(client, self.prepared())
                self.assertEqual(len(client.calls), 1)
                self.assertEqual(result["tests"][0]["outcome"], expected)
                self.assertIs(result["tests"][0]["submission_uncertain"], uncertain)
                for method in (client.wait_for_video, client.poll, client.download):
                    method.assert_not_called()
                self.assertNotIn("SECRET", json.dumps(result))

    def test_unknown_http_codes_and_poll_moderation(self):
        client = ArkClient(self.target)
        for status, code, expected in ((400, "invalid_parameter", "api_error"),
                                        (403, "forbidden", "api_error"),
                                        (401, "bad_key", "auth_error"),
                                        (429, "quota", "rate_limited"),
                                        (400, "unsupported_base64", "api_unsupported")):
            with self.subTest(status=status, code=code):
                client.session.post = MagicMock(return_value=http_response({
                    "error": {"code": code, "message": self.image.data_url()}}, status))
                with self.assertRaises(ApiError) as error:
                    client.submit_image("prompt", {}, self.image.data_url())
                self.assertEqual(error.exception.category, expected)
                self.assertNotIn(self.image.data_url(), str(error.exception))
        client.poll = MagicMock(return_value={"status": "failed", "raw": {
            "error": {"code": "InputImageSensitiveContentDetected", "message": "SECRET"}}})
        with self.assertRaises(ApiError) as error:
            client.wait_for_video("task")
        self.assertEqual(error.exception.category, "moderation_rejected")
        self.assertNotIn("SECRET", str(error.exception))

    def test_resp_headers_snapshot_sanitized(self):
        """会话钩子把最近响应头快照到 last_resp_headers：剥 Set-Cookie、值截断、异常安全。"""
        client = ArkClient(self.target)

        class _Resp:
            headers = {
                "Content-Type": "application/json",
                "Set-Cookie": "sid=SECRET_COOKIE",
                "X-Request-Id": "req-9" * 300,
                "Date": "Fri, 06 Nov 2026 00:00:00 GMT",
            }

        client._capture_headers(_Resp())
        snap = client.last_resp_headers
        self.assertNotIn("set-cookie", snap)
        self.assertNotIn("SECRET_COOKIE", json.dumps(snap))
        self.assertEqual(snap["x-request-id"], ("req-9" * 300)[:256])
        self.assertIn("date", snap)
        # 异常安全：无 headers 属性的对象不抛错，且不抹掉上一次的好快照
        prev = dict(client.last_resp_headers)
        client._capture_headers(object())
        self.assertEqual(client.last_resp_headers, prev)

    def test_media_cdn_and_redirect_do_not_receive_api_session(self):
        client = ArkClient(self.target)
        redirect = http_response({})
        redirect.status_code, redirect.headers = 302, {"Location": "https://cdn.test/video"}
        video = http_response({})
        video.content = b"video"
        client.session.get = MagicMock(return_value=redirect)
        anonymous = MagicMock()
        anonymous.get.return_value = video
        with patch("seedance_tester.client.requests.Session", return_value=anonymous):
            self.assertEqual(client.download("https://api.test/video"), b"video")
        self.assertEqual(client.session.get.call_count, 1)
        self.assertEqual(anonymous.get.call_args.args[0], "https://cdn.test/video")
        self.assertFalse(anonymous.trust_env)

    def test_same_origin_signed_media_retries_anonymously_once(self):
        for status in (401, 403):
            client = ArkClient(self.target)
            denied = http_response({}, status)
            denied.raise_for_status.side_effect = requests.HTTPError("denied")
            client.session.get = MagicMock(return_value=denied)
            video = http_response({})
            video.content = b"video"
            anonymous = MagicMock()
            anonymous.get.return_value = video
            with patch("seedance_tester.client.requests.Session", return_value=anonymous):
                self.assertEqual(client.download("https://api.test/signed"), b"video")
            client.session.get.assert_called_once()
            anonymous.get.assert_called_once_with("https://api.test/signed",
                timeout=self.target.api.timeout_s, stream=True, allow_redirects=False)
            denied.close.assert_called_once()
            video.close.assert_called_once()
            anonymous.close.assert_called_once()
            self.assertFalse(anonymous.trust_env)
            anonymous.get.reset_mock()
            anonymous.get.return_value = denied
            with patch("seedance_tester.client.requests.Session", return_value=anonymous):
                with self.assertRaises(requests.HTTPError):
                    client.download("https://api.test/signed")
            anonymous.get.assert_called_once()

    def test_anonymous_media_redirect_never_reenables_authentication(self):
        client = ArkClient(self.target)
        denied = http_response({}, 403)
        client.session.get = MagicMock(return_value=denied)
        cdn = http_response({}, 302)
        cdn.headers = {"Location": "https://cdn.test/video"}
        back = http_response({}, 302)
        back.headers = {"Location": "https://api.test/video"}
        video = http_response({})
        video.content = b"video"
        anonymous = MagicMock()
        anonymous.get.side_effect = [cdn, back, video]
        with patch("seedance_tester.client.requests.Session", return_value=anonymous):
            self.assertEqual(client.download("https://api.test/signed"), b"video")
        client.session.get.assert_called_once()
        self.assertEqual(anonymous.get.call_count, 3)
        self.assertTrue(all(c.kwargs["allow_redirects"] is False for c in anonymous.get.call_args_list))

    def test_budget_cancel_and_no_match_without_extra_flag(self):
        cases = [{"name": str(i), "quick": i == 0} for i in range(10)]
        for suite, baseline, count in (("full", False, 14), ("quick", False, 10), ("full", True, 10)):
            self.assertEqual(len(run.quality_plan(cases, suite, 3, baseline)[1]), count)
        with patch.object(run, "load_config", return_value=self.cfg), \
                patch.object(run, "require_ffprobe"), patch.object(run, "load_prompts", return_value=cases), \
                patch.object(run, "run_target") as execute, \
                patch.object(cap, "load_url_image") as remote, patch.object(cap, "load_local_image") as local, \
                patch("builtins.input", side_effect=EOFError), patch("sys.stdout", new_callable=io.StringIO) as output:
            self.assertEqual(run.main(["--config", "unused", "--suite", "full"]), 0)
            self.assertIn("生成提交上限 15 次（含 Base64 参数校验至多 1 次）", output.getvalue())
            self.assertIn("提交仍可能创建生成任务并计费", output.getvalue())
            self.assertNotIn("真人", output.getvalue())
            execute.assert_not_called()
            remote.assert_not_called()
            local.assert_not_called()
            self.assertEqual(run.main(["--config", "unused", "--only", "NO_MATCH"]), 2)
            execute.assert_not_called()
            for args in (["--suite", "quick"], ["--save-baseline"],
                         ["--save-baseline", "--with-capabilities"]):
                output.truncate(0)
                output.seek(0)
                self.assertEqual(run.main(["--config", "unused"] + args), 0)
                self.assertIn("生成提交上限 10 次（含 Base64 参数校验至多 0 次）", output.getvalue())
                execute.assert_not_called()
                remote.assert_not_called()
                local.assert_not_called()

    def test_full_auto_and_quick_baseline_skip_before_preparing(self):
        self.target.api.type = "mock"
        self.target.mock = {"width": 64, "height": 64, "duration_s": 1, "fps": 4, "seed": 42}
        self.cfg.run.repeats = 1
        self.cfg.run.save_frames = False
        cases = [{"name": "unit", "prompt": "test", "duration_s": 1, "fps": 4}]
        for suite, baseline, expected in (("full", False, True), ("quick", False, False),
                                          ("full", True, False)):
            with self.subTest(suite=suite, baseline=baseline):
                self.cfg.run.output_root = str(self.root / f"{suite}-{baseline}")
                with patch.object(run, "html_to_pdf", return_value=False), patch.object(run, "log"), \
                        patch.object(run, "_write_central_baseline", return_value=self.root / "baseline.yaml"), \
                        patch.object(run, "plan_capabilities", wraps=cap.plan_capabilities) as plan, \
                        patch.object(run, "prepare_capabilities", wraps=cap.prepare_capabilities) as prepare, \
                        patch.object(run, "run_capabilities", wraps=cap.run_capabilities) as verify, \
                        patch("requests.Session.request", side_effect=AssertionError("network")):
                    result = run.run_target(self.cfg, self.target, cases, suite, baseline, True)
                for method in (plan, prepare, verify):
                    self.assertEqual(method.call_count, int(expected))
                self.assertIs(result["capabilities"]["enabled"], expected)
                self.assertEqual(result["capabilities"]["submission_attempts"], int(expected))
                if not expected:
                    self.assertEqual(result["capabilities"]["tests"], [])
                    self.assertEqual(result["capabilities"]["reason_code"],
                                     "baseline_run" if baseline else "not_full")

    def test_cli_full_auto_and_baseline_demo_cannot_be_reenabled(self):
        cases = [{"name": "unit", "prompt": "test", "quick": True}]
        for args, expected in ((["--suite", "full"], True), (["--suite", "quick"], False),
                               (["--suite", "full", "--save-baseline"], False),
                               (["--suite", "full", "--save-baseline", "--with-capabilities"], False),
                               (["--suite", "quick", "--with-capabilities"], False)):
            cfg = copy.deepcopy(self.cfg)
            with self.subTest(args=args), patch.object(run, "load_config", return_value=cfg), \
                    patch.object(run, "load_prompts", return_value=cases), \
                    patch.object(run, "run_target", return_value={}) as execute, \
                    patch("sys.stdout", new_callable=io.StringIO):
                self.assertEqual(run.main(["--config", "unused", "--demo"] + args), 0)
                self.assertIs(execute.call_args.kwargs["with_capabilities"], expected)

    def test_demo_never_reads_configured_images_and_keeps_old_scores(self):
        self.target.api.type = "mock"
        self.target.mock = {"width": 64, "height": 64, "duration_s": 1, "fps": 4, "seed": 42}
        self.cfg.run.repeats = 1
        self.cfg.run.save_frames = False
        cases = [{"name": "unit", "prompt": "test", "duration_s": 1, "fps": 4}]
        self.cfg.run.output_root = str(self.root / "plain")
        with patch.object(run, "html_to_pdf", return_value=False), patch.object(run, "log"), \
                patch.object(cap, "load_url_image", side_effect=AssertionError("external")), \
                patch.object(cap, "load_local_image", side_effect=AssertionError("private")):
            plain = run.run_target(self.cfg, self.target, cases, "full", False, True, False)
            self.cfg.run.output_root = str(self.root / "extras")
            extra = run.run_target(self.cfg, self.target, cases, "full", False, True)
        for key in ("total", "dimensions", "weights", "token_audit", "stability", "consistency", "cases", "runs"):
            self.assertEqual(plain[key], extra[key], key)
        self.assertEqual(extra["capabilities"]["submission_attempts"], 1)
        self.assertTrue(extra["capabilities"]["simulated"])
        self.assertEqual(extra["capabilities"]["tests"][0]["outcome"], "request_accepted")
        self.assertEqual(list((self.root / "extras").rglob("videos/capabilities")), [])

    def test_cli_mock_uses_fresh_output_and_never_reads_configured_assets(self):
        prompts = self.root / "prompts.json"
        prompts.write_text(json.dumps([{"name": "unit", "prompt": "test", "quick": True,
                                       "duration_s": 1, "fps": 4}]), encoding="utf-8")
        output = self.root / "cli-output"
        config = self.root / "cli.yaml"
        data = {"run": {"suite": "full", "repeats": 1, "output_root": str(output),
                        "prompts_path": str(prompts), "save_frames": False, "save_videos": True},
                "models": [{"channel": "local", "model": "mock", "api": {"type": "mock"},
                            "mock": {"width": 64, "height": 64, "duration_s": 1, "fps": 4}}],
                "capabilities": {"control_image": {"url": "https://never.test/private", "path": "private.png"}}}
        config.write_text(run.yaml.safe_dump(data), encoding="utf-8")
        with patch.object(run, "html_to_pdf", return_value=False), patch.object(run, "log"), \
                patch("sys.stdout", new_callable=io.StringIO), \
                patch("requests.Session.request", side_effect=AssertionError("network")), \
                patch("socket.getaddrinfo", side_effect=AssertionError("dns")), \
                patch.object(cap, "load_url_image", side_effect=AssertionError("external asset")), \
                patch.object(cap, "load_local_image", side_effect=AssertionError("local asset")):
            self.assertEqual(run.main(["--config", str(config), "--demo"]), 0)
        index = json.loads((output / "index.json").read_text(encoding="utf-8"))
        self.assertEqual(len(index), 1)
        report_path = Path(index[0]["report"])
        self.assertTrue(report_path.is_relative_to(output))
        result = json.loads((report_path.parent / "result.json").read_text(encoding="utf-8"))
        self.assertEqual([r["test_id"] for r in result["capabilities"]["tests"]], ["image_base64"])
        self.assertEqual(result["capabilities"]["submission_attempts"], 1)
        self.assertTrue(result["capabilities"]["simulated"])
        self.assertEqual(result["capabilities"]["tests"][0]["outcome"], "request_accepted")
        self.assertFalse((report_path.parent / "videos" / "capabilities").exists())
        self.assertNotIn("真人", report_path.read_text(encoding="utf-8"))

    def test_diagnostic_failure_does_not_fail_generation(self):
        try:
            import seedance_tester.upscale  # noqa: F401
        except ImportError:
            self.skipTest("seedance_tester.upscale not installed")
        from seedance_tester.synth import synthesize_video_bytes
        path = self.root / "test.mp4"
        path.write_bytes(synthesize_video_bytes({"width": 64, "height": 64, "duration_s": 1, "fps": 4}))
        before = analyzer.analyze_video(str(path), detect_upscale=True)
        with patch("seedance_tester.upscale.UpscaleAccumulator", side_effect=RuntimeError("DIAGNOSTIC")) as detector:
            after = analyzer.analyze_video(str(path), detect_upscale=True)
            detector.assert_called_once()
        self.assertEqual(before["quality"], after["quality"])
        self.assertEqual(after["upscale_risk"]["status"], "insufficient_evidence")
        self.assertNotIn("DIAGNOSTIC", json.dumps(after))


if __name__ == "__main__":
    unittest.main()
