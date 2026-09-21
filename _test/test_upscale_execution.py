"""full 自动包含超分；quick/固化请求在构造检测器之前跳过。"""
import io
import json
import tempfile
import unittest
import warnings
from pathlib import Path
from unittest.mock import patch

import yaml

from seedance_tester import analyzer, run, upscale
from seedance_tester.config import ApiConf, Config, RunConf, Target, load_config
from seedance_tester.synth import synthesize_video_bytes


class UpscaleExecutionTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.target = Target("local", "mock://local", "mock", api=ApiConf(type="mock"),
                             mock={"width": 64, "height": 64, "duration_s": 1, "fps": 4, "seed": 42})
        self.cases = [{"name": "unit", "prompt": "test", "duration_s": 1, "fps": 4}]

    def test_removed_config_key_warns_without_leaking_or_controlling_execution(self):
        path = self.root / "config.yaml"
        base = {"models": [{"channel": "local", "api": {"type": "mock"},
                            "mock": self.target.mock}]}
        path.write_text(yaml.safe_dump(base), encoding="utf-8")
        with warnings.catch_warnings(record=True) as notices:
            warnings.simplefilter("always")
            self.assertFalse(hasattr(load_config(str(path)).run, "detect_upscale"))
        self.assertEqual(notices, [])
        for index, value in enumerate((True, False, "PRIVATE_SENTINEL", 0, 1, None, [], {})):
            with self.subTest(value=value):
                base["run"] = {"detect_upscale": value, "save_frames": False, "repeats": 1,
                               "output_root": str(self.root / f"legacy-{index}")}
                path.write_text(yaml.safe_dump(base), encoding="utf-8")
                with warnings.catch_warnings(record=True) as notices:
                    warnings.simplefilter("always")
                    cfg = load_config(str(path))
                self.assertFalse(hasattr(cfg.run, "detect_upscale"))
                self.assertEqual(len(notices), 1)
                self.assertIn("已移除并忽略", str(notices[0].message))
                self.assertNotIn("PRIVATE_SENTINEL", str(notices[0].message))
                with patch.object(run, "log"), patch.object(run, "html_to_pdf", return_value=False), \
                        patch.object(upscale, "UpscaleAccumulator", wraps=upscale.UpscaleAccumulator) as detector, \
                        patch("requests.Session.request", side_effect=AssertionError("network")) as network:
                    result = run.run_target(cfg, cfg.targets[0], self.cases, "full", False, True)
                detector.assert_called_once()
                network.assert_not_called()
                self.assertTrue(result["upscale_risk"]["enabled"])

    def test_analyzer_opt_in_does_not_change_quality(self):
        path = self.root / "video.mp4"
        path.write_bytes(synthesize_video_bytes(self.target.mock))
        with patch.object(upscale, "UpscaleAccumulator", side_effect=AssertionError("disabled")) as detector:
            skipped = analyzer.analyze_video(str(path))
            detector.assert_not_called()
        self.assertNotIn("upscale_risk", skipped)
        measured = analyzer.analyze_video(str(path), detect_upscale=True)
        sampling = measured["upscale_risk"]["sampling"]
        self.assertEqual(sampling["requested_indices"], sampling["decoded_indices"])
        self.assertEqual(sampling["decode_failures"], 0)
        measured.pop("upscale_risk")
        self.assertEqual(skipped, measured)
        with patch.object(upscale, "UpscaleAccumulator", side_effect=RuntimeError("diagnostic")) as detector:
            failed = analyzer.analyze_video(str(path), detect_upscale=True)
        detector.assert_called_once()
        self.assertTrue(failed["upscale_risk"]["diagnostic_failed"])
        self.assertFalse(failed["upscale_risk"]["evidence_eligible"])
        failed.pop("upscale_risk")
        self.assertEqual(skipped, failed)

    def test_full_auto_and_baseline_quick_skip_at_execution(self):
        for suite, baseline, requested, expected in (
                ("full", False, False, True), ("quick", False, False, False),
                ("full", True, False, False), ("full", False, True, False)):
            with self.subTest(suite=suite, baseline=baseline, requested=requested):
                output = self.root / f"{suite}-{baseline}-{requested}"
                cfg = Config(RunConf(output_root=str(output), save_frames=False, repeats=1), [self.target])
                with patch.object(run, "log"), patch.object(run, "html_to_pdf", return_value=False), \
                        patch.object(run, "_write_central_baseline", return_value=self.root / "baseline.yaml"), \
                        patch.object(upscale, "UpscaleAccumulator", wraps=upscale.UpscaleAccumulator) as detector, \
                        patch.object(run, "analyze_video", wraps=analyzer.analyze_video) as analyze, \
                        patch("requests.Session.request", side_effect=AssertionError("network")) as network:
                    result = run.run_target(cfg, self.target, self.cases, suite, baseline, True,
                                            baseline_requested=requested)
                network.assert_not_called()
                self.assertEqual(detector.call_count, int(expected))
                self.assertIs(analyze.call_args.kwargs["detect_upscale"], expected)
                self.assertIs(result["upscale_risk"]["enabled"], expected)
                if expected:
                    self.assertEqual(result["upscale_risk"]["status"], "insufficient_evidence")
                else:
                    self.assertEqual(result["upscale_risk"]["status"], "not_tested")
                    self.assertEqual(result["upscale_risk"]["items"], [])
                    self.assertNotIn("upscale_risk", result["cases"][0]["meta"])
                    self.assertFalse(result["capabilities"]["enabled"])
                if baseline or requested:
                    self.assertIn("固化基线", result["upscale_risk"]["reason"])
                if baseline:
                    self.assertEqual(list(output.rglob("*.html")), [])

    def test_diagnostic_verdict_does_not_change_original_scores(self):
        scores = []
        for status in ("suspected", "insufficient_evidence"):
            cfg = Config(RunConf(output_root=str(self.root / status), save_frames=False, repeats=1), [self.target])
            with patch.object(run, "log"), patch.object(run, "html_to_pdf", return_value=False), \
                    patch.object(upscale.UpscaleAccumulator, "result", return_value={"status": status, "scales": []}), \
                    patch("requests.Session.request", side_effect=AssertionError("network")) as network:
                result = run.run_target(cfg, self.target, self.cases, "full", False, True)
            network.assert_not_called()
            scores.append({k: result[k] for k in ("total", "dimensions", "token_audit", "stability", "consistency")})
        self.assertEqual(scores[0], scores[1])

    def test_cli_baseline_flag_skips_detector_for_explicit_and_implicit_demo(self):
        for explicit in (False, True):
            output = self.root / f"demo-{explicit}"
            cfg = Config(RunConf(output_root=str(output), save_frames=False, repeats=1), [self.target])
            args = ["--config", "unused", "--suite", "full", "--save-baseline", "--with-capabilities"]
            if explicit:
                args.append("--demo")
            with patch.object(run, "load_config", return_value=cfg), \
                    patch.object(run, "load_prompts", return_value=self.cases), \
                    patch.object(run, "log"), patch.object(run, "html_to_pdf", return_value=False), \
                    patch.object(upscale, "UpscaleAccumulator", side_effect=AssertionError("baseline")) as detector, \
                    patch.object(run, "prepare_capabilities", side_effect=AssertionError("baseline")) as prepare, \
                    patch.object(run, "_write_central_baseline", side_effect=AssertionError("demo")) as write_baseline, \
                    patch("requests.Session.request", side_effect=AssertionError("network")) as network, \
                    patch("sys.stdout", new_callable=io.StringIO):
                self.assertEqual(run.main(args), 0)
            detector.assert_not_called()
            prepare.assert_not_called()
            write_baseline.assert_not_called()
            network.assert_not_called()
            result_files = list(output.rglob("result.json"))
            self.assertEqual(len(result_files), 1)
            result = json.loads(result_files[0].read_text(encoding="utf-8"))
            self.assertFalse(result["upscale_risk"]["enabled"])
            self.assertIn("固化基线", result["upscale_risk"]["reason"])
            self.assertFalse(result["capabilities"]["enabled"])
            self.assertEqual(result["capabilities"]["reason_code"], "baseline_run")
            self.assertFalse(hasattr(cfg.run, "detect_upscale"))


if __name__ == "__main__":
    unittest.main()
