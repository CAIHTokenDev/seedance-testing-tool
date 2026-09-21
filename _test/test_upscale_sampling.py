"""Incomplete sampled decoding cannot leave an automatic upscale verdict."""
import copy
import unittest
from unittest.mock import Mock, patch

import cv2
import numpy as np

from seedance_tester import analyzer, upscale


class SampleCapture:
    def __init__(self, failed=()):
        self.failed = set(failed)
        self.index = 0
        self.released = False

    def isOpened(self):
        return True

    def get(self, key):
        return 8

    def set(self, key, value):
        self.index = int(value)
        return True

    def read(self):
        if self.index in self.failed:
            return False, None
        yy, xx = np.indices((32, 32))
        gray = ((xx * 3 + yy * 5 + self.index * 7) % 256).astype(np.uint8)
        return True, cv2.cvtColor(gray, cv2.COLOR_GRAY2BGR)

    def release(self):
        self.released = True


class UpscaleSamplingTests(unittest.TestCase):
    def analyze(self, failed=(), enabled=True):
        cap = SampleCapture(failed)
        detector = Mock()
        detector.result.return_value = {
            "status": "suspected", "evidence_eligible": True,
            "diagnostic_failed": False, "scales": [],
            "calibration": {"automatic_decision_enabled": True},
        }
        with patch.object(analyzer, "probe_metadata", return_value={"width": 32, "height": 32}), \
                patch.object(analyzer.cv2, "VideoCapture", return_value=cap), \
                patch.object(upscale, "UpscaleAccumulator", return_value=detector) as factory, \
                patch("seedance_tester.upscale_validation.validation_state", return_value={
                    "status": "synthetic_validated", "automatic_decision_enabled": True,
                }):
            result = analyzer.analyze_video("not-a-real-file.mp4", detect_upscale=enabled)
        self.assertTrue(cap.released)
        self.assertEqual(factory.call_count, int(enabled))
        return result, detector

    def test_incomplete_decode_closes_verdict_even_with_enabled_validation(self):
        result, detector = self.analyze(failed=(2, 6))
        risk = result["upscale_risk"]
        self.assertEqual(risk["status"], "insufficient_evidence")
        self.assertFalse(risk["evidence_eligible"])
        self.assertTrue(risk["diagnostic_failed"])
        self.assertTrue(risk["calibration"]["automatic_decision_enabled"])
        self.assertEqual(risk["sampling"]["requested_indices"], list(range(8)))
        self.assertEqual(risk["sampling"]["decoded_indices"], [0, 1, 3, 4, 5, 7])
        self.assertEqual(risk["sampling"]["decode_failures"], 2)
        self.assertEqual(detector.add_frame.call_count, 6)
        detector.result.assert_not_called()

    def test_partial_decode_does_not_change_original_quality(self):
        skipped, detector = self.analyze(failed=(2, 6), enabled=False)
        detector.add_frame.assert_not_called()
        detector.result.assert_not_called()
        measured, _ = self.analyze(failed=(2, 6))
        measured.pop("upscale_risk")
        self.assertEqual(measured, skipped)
        self.assertEqual(measured["quality"]["n_frames"], 6)

    def test_all_sampled_decodes_failing_still_preserves_quality(self):
        skipped, _ = self.analyze(failed=range(8), enabled=False)
        measured, detector = self.analyze(failed=range(8))
        self.assertTrue(measured["upscale_risk"]["diagnostic_failed"])
        self.assertFalse(measured["upscale_risk"]["evidence_eligible"])
        self.assertEqual(measured["upscale_risk"]["sampling"]["decode_failures"], 8)
        detector.result.assert_not_called()
        measured.pop("upscale_risk")
        self.assertEqual(measured, skipped)

    def test_complete_sampling_retains_detector_result(self):
        measured, detector = self.analyze()
        self.assertEqual(measured["upscale_risk"]["status"], "suspected")
        self.assertTrue(measured["upscale_risk"]["evidence_eligible"])
        self.assertFalse(measured["upscale_risk"]["diagnostic_failed"])
        self.assertEqual(measured["upscale_risk"]["sampling"]["decode_failures"], 0)
        detector.result.assert_called_once()
        self.assertEqual(detector.add_frame.call_count, 8)

    def test_missing_or_inconsistent_sampling_audit_fails_closed(self):
        audits = ({}, {"requested_indices": []},
                  {"requested_indices": [0, 1], "decoded_indices": [0, 0], "decode_failures": 0},
                  {"requested_indices": [0, 1], "decoded_indices": [0, 1], "decode_failures": 0})
        for audit in audits:
            with self.subTest(audit=audit):
                detector = Mock()

                def frames(*args, diagnostics=None, **kwargs):
                    diagnostics["sampling"] = copy.deepcopy(audit)
                    return analyzer.FrameMetrics(n_frames=1)

                with patch.object(analyzer, "probe_metadata", return_value={}), \
                        patch.object(analyzer, "analyze_frames", side_effect=frames), \
                        patch.object(upscale, "UpscaleAccumulator", return_value=detector):
                    result = analyzer.analyze_video("unused.mp4", detect_upscale=True)
                self.assertTrue(result["upscale_risk"]["diagnostic_failed"])
                self.assertFalse(result["upscale_risk"]["evidence_eligible"])
                detector.result.assert_not_called()


if __name__ == "__main__":
    unittest.main()
