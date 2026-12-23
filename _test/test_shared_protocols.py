"""三个视频引擎的共享协议回归：本地报文重放与 MockTransport，无渠道调用。"""
import hashlib
import json
from pathlib import Path
import sys
import unittest
from unittest.mock import Mock, patch

import httpx
import requests

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from seedance_tester.channel_profiles import PROFILE_FIELDS, PROTOCOL_REGISTRY, validate_profile
from seedance_tester.config import ApiConf, Target
from seedance_tester.client import ApiError, make_client, _ark_base
from seedance_tester.protocol_generation import ChannelProfile, parse_task
from seedance_tester.protocol_urls import origin, join_endpoint, same_origin
from seedance_tester.protocol_transport import ChannelSession, media_headers, fetch_media, fetch_media_async
from seedance_tester.protocol_assets import AssetCapabilities, ResourceLedger
from seedance_tester.asset_smoke.video_client import VideoClient
from seedance_tester.videostress.protocols import get_t2v_protocol, is_cross_origin
from seedance_tester.videostress.t2v_runner import T2VRunner
from seedance_tester.videostress.config import parse_config


PARAMS = {"resolution": "1080p", "duration_s": 5, "fps": 24, "aspect_ratio": "16:9"}


def quality(profile="ark", overrides=None):
    return make_client(Target(channel="offline", base_url="https://api.test:8443/tenant/v1",
        model="test-video", api_key="sk-offline",
        api=ApiConf(type="channel", channel_profile=profile, protocol_profile=overrides or {})))


class SharedProtocolTests(unittest.TestCase):
    def test_origins_normalize_default_ports_and_fail_closed(self):
        self.assertTrue(same_origin("https://API.test", "https://api.test:443/a?signature=x"))
        self.assertFalse(is_cross_origin("https://api.test", "https://api.test:443/a"))
        self.assertFalse(same_origin("https://api.test:8443", "https://api.test"))
        self.assertTrue(is_cross_origin("invalid", "https://api.test"))
        self.assertEqual(origin("http://[::1]:8080/a"), ("http", "::1", 8080))
        for url in ("https://host:0", "https://host:65536", "https://user:key@host", "file:///x"):
            with self.subTest(url=url), self.assertRaises(ValueError):
                origin(url)

    def test_urls_keep_tenant_path_port_and_explicit_join_mode(self):
        base = "https://[::1]:8443/v2/gws/tenant-a"
        self.assertEqual(join_endpoint(base, "/tasks"), base + "/tasks")
        self.assertEqual(join_endpoint(base, "/tasks", mode="root"), "https://[::1]:8443/tasks")
        profile = ChannelProfile.resolve("magi-doubao")
        self.assertEqual(profile.endpoint("https://api.test:8443/v1", "video_submit_endpoint"),
                         "https://api.test:8443/v1/doubao/contents/generations/tasks")
        self.assertEqual(_ark_base("https://api.test:8443/v1"), "https://api.test:8443/api/v3")
        with self.assertRaises(ValueError):
            join_endpoint(base, "//unexpected.test/tasks")

    def test_sora_legacy_rejects_direct_or_missing_base_and_preserves_fixture(self):
        profile = ChannelProfile.resolve("openai-sora2")
        payload = profile.payload("sora-2", "offline", PARAMS)
        for url in ("", "https://api.openai.com", "https://API.OPENAI.COM.:443/"):
            with self.subTest(url=url):
                for call in (
                    lambda: profile.endpoint(url, "video_submit_endpoint"),
                    lambda: profile.request(url, api_key="sk-test", payload=payload),
                    lambda: profile.request(url, api_key="sk-test", task_id="video_x"),
                ):
                    with self.assertRaisesRegex(ValueError, "兼容网关"):
                        call()
        base = "https://compat.example.test/tenant"
        wire = profile.request(base, api_key="sk-test", payload=payload)
        self.assertEqual(wire["url"], base + "/v1/videos")
        poll = profile.request(base, api_key="sk-test", task_id="video_x")
        self.assertEqual(poll["url"], base + "/v1/videos/video_x")
        result = profile.parse({"id": "video_x", "status": "completed"})
        self.assertEqual((result.state, result.video_url), ("SUCCESS", "/v1/videos/video_x/content"))

    def test_media_drops_all_credential_headers_across_origins(self):
        headers = {"Authorization":"secret", "X-Api-Key":"secret", "api-key":"secret",
                   "Cookie":"secret", "X-Date":"signed", "X-Security-Token":"secret",
                   "Vendor-Custom-Credential":"secret", "Accept":"video/*"}
        self.assertEqual(media_headers("https://api.test", "https://cdn.test/x", headers), {"Accept":"video/*"})
        self.assertEqual(media_headers("https://api.test", "https://api.test:443/x", headers), headers)

    def test_api_session_does_not_follow_submit_redirects(self):
        with patch.object(requests.Session, "request", return_value=Mock()) as send:
            ChannelSession().post("https://api.test/tasks", json={"model":"x"}, allow_redirects=True)
            self.assertFalse(send.call_args.kwargs["allow_redirects"])
            self.assertEqual(send.call_count, 1)

    def test_golden_requests_and_responses_are_shared_by_three_engines(self):
        fixtures = json.loads((Path(__file__).parent / "fixtures/channel_protocols.json").read_text())
        for fixture in fixtures:
            name = fixture["profile"]
            with self.subTest(profile=name):
                client = quality(name)
                self.addCleanup(client.session.close)
                asset = VideoClient("https://api.test", "sk-offline", protocol=name)
                self.addCleanup(asset.session.close)
                stress = get_t2v_protocol("channel", name)
                self.assertEqual(client._build_body("offline", PARAMS), fixture["body"])
                self.assertEqual(asset.build_payload("test-video", "offline", duration=5, resolution="1080p"), fixture["body"])
                wire = stress.build_submit_request("https://api.test", "test-video", "offline", PARAMS, "sk-offline", {})
                self.assertEqual(wire.json_data, fixture["body"])
                result = stress.parse_poll_response(fixture["response"], 200)
                self.assertEqual((result.state, result.video_url, result.usage),
                                 ("SUCCESS", "https://cdn.test/video.mp4", {"completion_tokens":42}))

    def test_gateway_reference_body_is_preserved(self):
        profile = ChannelProfile.resolve("gateway")
        body = profile.payload("m", "offline", PARAMS, asset_id="asset-1")
        self.assertEqual(body["metadata"]["content"][0]["image_url"]["url"], "asset://asset-1")
        self.assertNotIn("content", body)
        with self.assertRaises(ValueError):
            profile.payload("m", "offline", PARAMS)

    def test_protocol_defaults_never_lower_the_requested_resolution(self):
        client = quality("sandai-native", {"video_resolution":"720p"})
        self.addCleanup(client.session.close)
        self.assertEqual(client._build_body("offline", PARAMS)["resolution"], "1080p")

    def test_terminal_states_and_missing_artifact(self):
        for style, state in (("sandai_native","canceled"), ("ark_native","cancelled"), ("ark_native","timeout")):
            with self.subTest(style=style, state=state):
                self.assertEqual(parse_task(style, {"status":state}).state, "FAILED")
        result = parse_task("sandai_native", {"status":"succeeded", "output":{"videoUrl":None}})
        self.assertEqual(result.state, "FAILED")
        self.assertIn("output.videoUrl", result.error)
        self.assertEqual(parse_task("ark_native", {"status":"new-unrecognized-state"}).state, "WAITING")

    def test_unknown_protocol_is_rejected_before_request(self):
        with self.assertRaises(ValueError):
            get_t2v_protocol("misspelled-protocol")
        with self.assertRaises(ValueError):
            ChannelProfile.resolve("misspelled-channel")

    def test_submit_timeout_is_unknown_and_never_retried(self):
        client = quality("sky-video")
        self.addCleanup(client.session.close)
        with patch.object(client.session, "post", side_effect=requests.Timeout) as send:
            with self.assertRaises(ApiError) as caught:
                client.submit("offline", PARAMS)
            self.assertEqual(caught.exception.category, "submit_unknown")
            self.assertEqual(send.call_count, 1)
            self.assertIn("Idempotency-Key", send.call_args.kwargs["headers"])

    def test_poll_429_retries_queries_without_resubmitting(self):
        client = quality()
        self.addCleanup(client.session.close)
        client.t.api.poll_interval_s = 0
        with patch.object(client, "poll", side_effect=[ApiError("rate", 429),
            {"status":"succeeded", "video_url":"https://cdn.test/v.mp4"}]) as poll:
            self.assertEqual(client.wait_for_video("task-1")[0], "https://cdn.test/v.mp4")
            self.assertEqual(poll.call_count, 2)

    def test_asset_capabilities_and_ownership_guards(self):
        caps = AssetCapabilities.from_spec({"asset_family":"ark_action", "asset_operations":["CreateAssetGroup"]})
        self.assertIn("ListAssets", caps.skip_reason("list-assets"))
        self.assertTrue(caps.skip_reason("delete-asset-isolated"))
        ledger = ResourceLedger()
        ledger.protect("asset", "asset-main")
        with self.assertRaises(AssertionError):
            ledger.claim("asset", "asset-main", {"Id":"asset-main","Name":"temp"}, "temp")
        with self.assertRaises(AssertionError):
            ledger.claim("asset", "asset-old", {"Id":"asset-old","Name":"old"}, "temp")
        with self.assertRaises(AssertionError):
            ledger.authorize_delete("group", "group-foreign")
        ledger.claim("asset", "asset-temp", {"Id":"asset-temp","Name":"temp","GroupId":"g"}, "temp", "g")
        ledger.authorize_delete("asset", "asset-temp")

    def test_registry_profiles_validate(self):
        for name, spec in PROTOCOL_REGISTRY.items():
            with self.subTest(profile=name):
                self.assertEqual(validate_profile({k:v for k,v in spec.items()
                    if k in PROFILE_FIELDS and v != ""}), [])

    def test_signed_request_uses_the_signed_bytes_and_port(self):
        profile = ChannelProfile.resolve("lumi", {"lumi_base_url":"https://signed.test:8443"})
        payload = profile.payload("m", "中文 offline", PARAMS)
        wire = profile.request("https://signed.test:8443", payload=payload,
                               access_key="ak-offline", secret_key="sk-offline")
        self.assertTrue(wire["url"].startswith("https://signed.test:8443/"))
        self.assertEqual(wire["headers"]["X-Content-Sha256"], hashlib.sha256(wire["data"]).hexdigest())
        self.assertEqual(wire["headers"]["Host"], "signed.test:8443")
        self.assertIn("中文", wire["data"].decode())
        self.assertNotIn("json", wire)

    def test_platform_config_entry_accepts_shared_channel_fields(self):
        from seedance_tester.videostress_single import config_from_json
        config = config_from_json({"model":{"name":"m"}, "endpoint":{
            "protocol":"channel", "channel_profile":"sandai-native",
            "protocol_profile":{"base_path_policy":"exact"}, "ark_access_key":"ak-test",
            "ark_secret_key":"sk-test"}, "phases":[]})
        self.assertEqual(config.endpoint.channel_profile, "sandai-native")
        self.assertEqual(config.endpoint.protocol_profile["base_path_policy"], "exact")

    def test_smoke_named_override_preserves_explicit_tenant_prefix(self):
        import contextlib
        import io
        from seedance_tester.asset_smoke.runner import main
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            code = main(["--no-config", "--protocol", "ark", "--base-url", "https://api.test:8443/v1",
                         "--api-key", "sk-test", "--dry-run", "--reference-image-url", "off",
                         "--protocol-profile", '{"base_path_policy":"exact"}'])
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(output.getvalue())["base_url"], "https://api.test:8443/v1")


class AsyncTransportTests(unittest.IsolatedAsyncioTestCase):
    async def test_redirect_download_stays_anonymous_after_cross_origin(self):
        seen = []
        def serve(request):
            seen.append((str(request.url), dict(request.headers)))
            if request.url.host == "cdn.test":
                return httpx.Response(302, headers={"Location":"https://api.test/final"})
            if request.url.path == "/start":
                return httpx.Response(302, headers={"Location":"https://cdn.test/media"})
            return httpx.Response(200, content=b"video")
        async with httpx.AsyncClient(transport=httpx.MockTransport(serve), headers={"X-Api-Key":"client-default"},
                                    auth=("user","password")) as client:
            data = await fetch_media_async(client, "https://api.test", "https://api.test/start",
                                           {"Authorization":"Bearer channel-key", "Vendor-Key":"opaque-secret"})
        self.assertEqual(data, b"video")
        self.assertEqual(seen[0][1].get("authorization"), "Bearer channel-key")
        for _, headers in seen[1:]:
            self.assertNotIn("authorization", headers)
            self.assertNotIn("x-api-key", headers)
            self.assertNotIn("vendor-key", headers)

    async def test_channel_t2v_replays_real_lifecycle_and_retries_only_poll(self):
        calls = []
        def serve(request):
            calls.append(request.method)
            if request.method == "POST":
                self.assertEqual(json.loads(request.content)["resolution"], "1080p")
                return httpx.Response(202, json={"id":"task-1"})
            if len(calls) == 2:
                return httpx.Response(429, json={"error":"rate"})
            return httpx.Response(200, json={"id":"task-1","status":"succeeded","output":{"videoUrl":"https://cdn.test/v.mp4"}})
        config = parse_config({"model":"m", "endpoint":{"protocol":"channel","channel_profile":"sandai-native",
            "url":"https://api.test:8443", "poll_interval":0.001,"extra":PARAMS}})
        async with httpx.AsyncClient(transport=httpx.MockTransport(serve)) as client:
            result = await T2VRunner(config, client).execute_request("r", "offline")
        self.assertEqual(result.status, "SUCCESS")
        self.assertEqual(calls, ["POST", "GET", "GET"])


if __name__ == "__main__":
    unittest.main()
