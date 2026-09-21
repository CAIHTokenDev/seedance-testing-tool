"""V4 feature/aggregation engineering checks, not registered detection-rate evidence."""
import copy
import hashlib
import json
import unittest
from unittest.mock import patch

import cv2
import numpy as np

from seedance_tester import upscale
from _test.test_upscale import analyze, fake_measurement, random_frames


def phase_strips(phases=(0, 0, 0, 0), signals=(True, True, True, True)):
    return [{"phase": float(p), "signal_pass": s, "coefficient_magnitude": 1.0,
             "amplitude": 0.2, "prominence": 20.0}
            for p, s in zip(phases, signals)]


def locked_peak(phases=(0, 0, 0, 0), signals=(True, True, True, True)):
    strips = phase_strips(phases, signals)
    return {"statistic": "difference_0", "frequency": 0.25, "strips": strips,
            **upscale._phase_confirmation(strips)}


class UpscaleFeatureV4Tests(unittest.TestCase):
    def setUp(self):
        self.enterContext(upscale.configured_candidate("C02"))

    def test_candidate_table_is_complete_isolated_and_restored_on_error(self):
        initial = dict(upscale.PARAMETERS)
        digests = set()
        for candidate in range(2, 12):
            candidate_id = f"C{candidate:02d}"
            expected = upscale.candidate_parameters(candidate_id)
            with upscale.configured_candidate(candidate_id) as params:
                upscale.UpscaleAccumulator()
                self.assertEqual(expected, upscale.PARAMETERS)
                digests.add(upscale.parameter_digest())
                params["normalization_window"] = 1
                self.assertEqual(upscale.PARAMETERS, expected)
            self.assertEqual(upscale.PARAMETERS, initial)
        self.assertEqual(len(digests), 10)
        with self.assertRaisesRegex(RuntimeError, "smoke"):
            with upscale.configured_candidate("C08"):
                raise RuntimeError("smoke")
        self.assertEqual(upscale.PARAMETERS, initial)
        with self.assertRaises(ValueError):
            upscale.candidate_parameters("C12")
        with patch.object(upscale, "DEFAULT_CANDIDATE_ID", "C08"):
            self.assertEqual(upscale.candidate_parameters("C02"), initial)
        self.assertEqual(upscale.parameter_digest(), hashlib.sha256(
            json.dumps(initial, sort_keys=True).encode()).hexdigest())

    def test_parameters_reject_unknown_missing_nonfinite_and_weakened_minima(self):
        for key, value in (("unknown", 1), ("phase_concentration_min", 0.84),
                           ("phase_confirmation_max", np.pi / 4 + 0.001),
                           ("normalization_window", 34), ("normalization_window", 33.0),
                           ("input_frame_consistency_min", 0.74), ("strip_width", 32),
                           ("fixed_scale_0", 0.49), ("gradient_lag_3", 4),
                           ("normalization_enabled", True), ("phase_confirmation_enabled", 2),
                           ("normalization_clip", np.nan)):
            with self.subTest(key=key, value=value), patch.dict(upscale.PARAMETERS, {key: value}):
                with self.assertRaises(ValueError):
                    upscale.UpscaleAccumulator()
        reduced = dict(upscale.PARAMETERS)
        reduced.pop("strip_count")
        with patch.dict(upscale.PARAMETERS, reduced, clear=True):
            with self.assertRaises(ValueError):
                upscale.UpscaleAccumulator()

    def test_local_energy_normalization_formula_no_input_mutation(self):
        rng = np.random.default_rng(11391)
        response = rng.normal(size=(256, 254)).astype(np.float32)
        response[:, 120:] *= 20
        before = response.copy()
        for side in (33, 49, 65):
            with patch.dict(upscale.PARAMETERS, normalization_window=side):
                energy = cv2.boxFilter(response * response, -1, (side, side),
                                       normalize=True, borderType=cv2.BORDER_REFLECT_101)
                floor = max(0.1 * float(np.median(energy)), 1e-8)
                expected = np.clip(response / np.sqrt(np.maximum(energy, floor)), -3, 3)
                np.testing.assert_allclose(upscale._normalize_response(response), expected)
        np.testing.assert_array_equal(response, before)
        with upscale.configured_candidate("C03"):
            np.testing.assert_array_equal(upscale._normalize_response(response), response)
        np.testing.assert_array_equal(upscale._normalize_response(np.zeros((256, 254))), 0)
        with self.assertRaises(ValueError):
            upscale._normalize_response(np.full((256, 254), np.nan))

    def test_transverse_strips_retain_measurement_axis(self):
        horizontal = np.repeat(np.arange(256)[:, None], 254, axis=1).astype(float)
        curves = upscale._strip_curves(horizontal, 1)
        self.assertEqual([len(c) for c in curves], [254] * 4)
        for i, curve in enumerate(curves):
            self.assertTrue(np.allclose(curve, np.mean(np.arange(i * 64, (i + 1) * 64) ** 2)))
        for axis in (0, 1):
            response = horizontal.T if axis == 0 else horizontal
            self.assertEqual([len(c) for c in upscale._strip_curves(response, axis, 3)], [251] * 4)

    def test_distant_energy_does_not_dilute_local_ratio_but_background_does(self):
        power = np.ones(129)
        power[63:66] = 100
        spectrum = {"power": power, "fft": np.sqrt(power).astype(complex),
                    "frequencies": np.fft.rfftfreq(256), "amplitude_denominator": 128.0}
        initial = upscale._spectral_peak(spectrum, 64)
        power[100] = 1e6
        distant = upscale._spectral_peak(spectrum, 64)
        self.assertEqual(initial["prominence"], distant["prominence"])
        self.assertLess(distant["fraction"], 0.001)
        power[54:62] = 100
        power[67:75] = 100
        self.assertLess(upscale._spectral_peak(spectrum, 64)["prominence"], 7)

    def test_nyquist_one_sided_background_and_zero_energy(self):
        curve = 2 + (-1.0) ** np.arange(256)
        peak = upscale._curve_peaks(curve, 1)[0]
        self.assertEqual(peak["frequency"], 0.5)
        self.assertEqual(peak["background_points"], 8)
        self.assertGreater(peak["prominence"], 7)
        self.assertEqual(upscale._curve_peaks(np.zeros(256), 1), [])
        strips = phase_strips()
        for s in strips:
            s.update(coefficient_magnitude=0.0, signal_pass=False)
        state = upscale._phase_confirmation(strips)
        self.assertEqual(state["phase_concentration"], 0)
        self.assertFalse(state["phase_pass"])
        for curve in (np.full(256, np.inf), np.ones((4, 256)), np.ones(12)):
            with self.assertRaises(ValueError):
                upscale._curve_peaks(curve, 1)

    def test_confirming_phase_conflict_and_low_signal_are_distinct(self):
        clean = upscale._phase_confirmation(phase_strips())
        self.assertTrue(clean["phase_pass"])
        conflict = upscale._phase_confirmation(phase_strips((0, np.pi, 0, np.pi)))
        self.assertFalse(conflict["phase_pass"])
        self.assertTrue(conflict["phase_contradiction"])
        weak = upscale._phase_confirmation(phase_strips((0, np.pi, 0, np.pi), (True, False, True, False)))
        self.assertFalse(weak["confirmation_has_signal"])
        self.assertFalse(weak["phase_contradiction"])

    def test_confirmation_does_not_choose_another_statistic_or_lag(self):
        def peak(quality, passed, statistic):
            return {"frequency": 0.25, "amplitude": 0.2, "prominence": 20,
                    "fraction": 0.6, "selection_pass": True, "selection_quality": quality,
                    "statistic": statistic, "strips": phase_strips(),
                    "passing_strips": 4, "confirmation_pass": True, "phase_pass": passed}
        bad = peak(20, False, "gradient_lag_1")
        good = peak(10, True, "gradient_lag_3")
        d, g, failures = upscale._match_direction(([good], [bad, good]), 0.25)
        self.assertEqual(g["statistic"], "gradient_lag_1")
        self.assertIn("gradient_phase_confirmation", failures)
        with upscale.configured_candidate("C05"):
            self.assertEqual(upscale._match_direction(([good], [bad, good]), 0.25)[2], [])

    def test_raw_proposal_cannot_bypass_normalized_confirmation_or_amplitude(self):
        x = np.arange(256)
        raw = [2 + np.cos(2 * np.pi * x / 4)] * 4
        flat = [np.ones(256)] * 4
        peaks = upscale._statistic_peaks(raw, flat, "difference_0", 0.055)
        self.assertTrue(peaks)
        self.assertTrue(all(not upscale._peak_pass(p, 0.055) for p in peaks))
        weak = [2 + 0.001 * np.cos(2 * np.pi * x / 4)] * 4
        peaks = upscale._statistic_peaks(weak, raw, "difference_0", 0.055)
        self.assertTrue(all(not upscale._peak_pass(p, 0.055) for p in peaks))
        peaks = upscale._statistic_peaks(raw, raw, "difference_0", 0.055)
        self.assertTrue(any(upscale._peak_pass(p, 0.055) for p in peaks))

    def test_fraction_ablation_is_effective(self):
        x = np.arange(256)
        curves = [5 + np.cos(2 * np.pi * x / 4) + 3 * np.cos(2 * np.pi * x / 8)] * 4
        normal = upscale._statistic_peaks(curves, curves, "difference_0", 0.055, 0.25)[0]
        self.assertLess(normal["fraction"], 0.3)
        self.assertTrue(upscale._peak_pass(normal, 0.055))
        with upscale.configured_candidate("C04"):
            gated = upscale._statistic_peaks(curves, curves, "difference_0", 0.055, 0.25)[0]
            self.assertFalse(upscale._peak_pass(gated, 0.055))

    def test_stable_competing_periods_are_never_merged_as_harmonics(self):
        confounded, details = upscale._competition_resolution({0.25, 0.5}, set(), {})
        self.assertTrue(confounded)
        self.assertEqual({d["resolution"] for d in details}, {"multiple_confirmed_periods"})

    def test_legacy_competition_needs_positive_two_axis_phase_disproof(self):
        contradictory = locked_peak((0, np.pi, 0, np.pi))
        coherent = locked_peak()
        weak = locked_peak((0, np.pi, 0, np.pi), (True, False, True, False))
        for axes in (((weak, weak), (weak, weak)),
                     ((contradictory, contradictory), (coherent, coherent))):
            confounded, details = upscale._competition_resolution({0.5}, {0.25}, {0.25: axes})
            self.assertTrue(confounded)
            self.assertTrue(details[0]["resolution"].startswith("retained_"))
        matches = {0.25: ((contradictory, coherent), (contradictory, coherent))}
        confounded, details = upscale._competition_resolution({0.5}, {0.25}, matches)
        self.assertFalse(confounded)
        self.assertEqual(details[0]["resolution"], "retracted_two_axis_phase_contradiction")
        self.assertEqual(len(details[0]["directions"][0]["statistics"]), 2)
        json.dumps(details, allow_nan=False)
        for candidate in ("C05", "C06"):
            with upscale.configured_candidate(candidate):
                self.assertTrue(upscale._competition_resolution({0.5}, {0.25}, matches)[0])

    def test_locked_legacy_statistic_is_not_reselected(self):
        tile = random_frames(1, (256, 256))[0].astype(np.float32)
        old = ({"statistic": "difference_1", "frequency": 0.25},
               {"statistic": "gradient_lag_3", "frequency": 0.25})
        with patch.object(upscale, "_statistic_peaks", wraps=upscale._statistic_peaks) as statistic:
            peaks = upscale._legacy_phase_matches(tile, 1, old)
        self.assertEqual([p["statistic"] for p in peaks], [p["statistic"] for p in old])
        self.assertEqual([c.args[-1] for c in statistic.call_args_list], [0.25, 0.25])

    def test_first_frame_fixed_coverage_and_one_proposal_pair(self):
        gray = random_frames(1)[0]
        peaks = [{"frequency": f, "selection_pass": True, "selection_quality": q,
                  "amplitude": 0.2, "prominence": 20.0} for f, q in ((0.19, 20), (0.29, 10))]
        with patch.object(upscale, "_direction_features", return_value=(peaks, peaks)):
            first = upscale._select_scales(gray, [(0, 0)])
            self.assertEqual(len(first), 9)
            self.assertEqual(set(first[:7]), {0.5, 0.333333, 0.666667, 0.25, 0.75, 0.4, 0.6})
            self.assertIn(0.19, first)
            self.assertNotIn(0.29, first)
            second = upscale._select_scales(gray, [(0, 0)], first)
            self.assertEqual(second[:len(first)], first)
            self.assertIn(0.29, second)
            self.assertLessEqual(len(second), 12)
        with upscale.configured_candidate("C07"), \
                patch.object(upscale, "_legacy_direction_features", return_value=([], [])) as legacy, \
                patch.object(upscale, "_direction_features", side_effect=AssertionError("wrong proposal path")):
            old = upscale._select_scales(gray, [(0, 0)])
            self.assertNotIn(0.4, old)
            self.assertEqual(legacy.call_count, 2)

    def test_later_lower_frequency_does_not_move_anchor_or_add_covered_group(self):
        initial = [0.205, 0.795]
        self.assertEqual(upscale._scale_groups(initial + [0.198, 0.802]), {0.205: initial + [0.198, 0.802]})
        peak = {"frequency": 0.198, "selection_pass": True, "selection_quality": 20,
                "prominence": 20, "amplitude": 0.2}
        with patch.object(upscale, "_direction_features", return_value=([peak], [peak])):
            self.assertEqual(upscale._select_scales(random_frames(1)[0], [(0, 0)], initial), initial)

    def test_eight_inputs_four_distinct_supports_do_not_shrink_denominator(self):
        scales = [0.25, 0.75]
        frames = random_frames(4)
        with patch.object(upscale, "_select_scales", return_value=scales), \
                patch.object(upscale, "_measure", return_value=fake_measurement(scales)):
            result = analyze(frames + [f.copy() for f in frames]).result()
        self.assertEqual(result["input_frames"], 8)
        self.assertEqual(result["nonduplicate_frames"], 4)
        self.assertFalse(result["evidence_eligible"])
        self.assertEqual(result["interpolation_evidence"]["groups"][0]["unconfounded_frames"], 4)

    def test_weak_selection_phase_cannot_retract_reliable_competition(self):
        peaks = phase_strips((0, 0, 2 * np.pi / 3, 0), (True, True, False, True))
        peaks[2]["coefficient_magnitude"] = 1e-6
        state = upscale._phase_confirmation(peaks)
        self.assertFalse(state["phase_contradiction"])

    def test_confirmation_pixels_do_not_change_selection_normalization(self):
        rng = np.random.default_rng(39019)
        first = rng.normal(size=(256, 254)).astype(np.float32)
        changed = first.copy()
        changed[64:128] *= 100
        changed[192:256] *= 100
        a = upscale._normalize_response(first, axis=1)
        b = upscale._normalize_response(changed, axis=1)
        np.testing.assert_array_equal(a[:64], b[:64])
        np.testing.assert_array_equal(a[128:192], b[128:192])

    def test_nyquist_raw_amplitude_does_not_double_modulation(self):
        curve = 1 + 0.03 * (-1.0) ** np.arange(254)
        peak = upscale._curve_peaks(curve, 1)[0]
        self.assertAlmostEqual(peak["amplitude"], 0.03, places=5)
        self.assertLess(peak["amplitude"], upscale.PARAMETERS["difference_amplitude_min"])

    def test_accumulator_cannot_relabel_ablated_measurements_after_context_exit(self):
        scales = [0.25, 0.75]
        with upscale.configured_candidate("C05"):
            with patch.object(upscale, "_select_scales", return_value=scales), \
                    patch.object(upscale, "_measure", return_value=fake_measurement(scales)):
                accumulator = analyze(random_frames())
            digest = upscale.parameter_digest()
        result = accumulator.result()
        self.assertFalse(result["evidence_eligible"])
        self.assertTrue(result["diagnostic_failed"])
        self.assertIn("parameter_drift", result["rejection_reasons"])
        self.assertEqual(result["measurement_parameter_digest"], digest)

    def test_overlapping_windows_assign_observation_to_one_stable_anchor(self):
        peak = {"frequency": 0.25984, "amplitude": 0.2, "fraction": 0.6, "prominence": 20.0}
        features = ([peak], [peak])
        groups = upscale._scale_groups([0.25, 0.75, 0.267, 0.733])
        self.assertEqual(upscale._owned_features(features, groups, 0.25), features)
        self.assertEqual(upscale._owned_features(features, groups, 0.267), ([], []))
        # Even a later, closer anchor cannot steal the established observation.
        later = upscale._scale_groups([0.25, 0.75, 0.267, 0.733, 0.29, 0.71])
        self.assertEqual(upscale._owned_features(features, later, 0.25), features)

    def test_unproposed_legacy_signal_cannot_silently_disappear(self):
        def peak(frequency):
            return {"frequency": frequency, "amplitude": 0.2, "fraction": 0.6, "prominence": 20.0}
        new = ([peak(0.5)], [peak(0.5)])
        old = ([peak(0.5), peak(0.2)], [peak(0.5), peak(0.2)])
        tile = random_frames(1, (256, 256))[0].astype(np.float32)
        power = np.full((256, 256), 1 / 65536)
        with patch.object(upscale, "_direction_features", return_value=new), \
                patch.object(upscale, "_legacy_direction_features", return_value=old), \
                patch.object(upscale, "_texture_diagnostics", return_value={"confounded": False}), \
                patch.object(upscale, "_block_effect", return_value=(0, 0, 0)), \
                patch.object(upscale, "_spectrum", return_value=(power, .2, 10, 0)), \
                patch.dict(upscale.PARAMETERS, reconstruction_error_max=1e6, high_frequency_max=1.0,
                           cutoff_drop_min=.1):
            rows, confounded = upscale._measure(tile, [0.5])
        self.assertEqual(set(rows), {0.5})
        self.assertTrue(rows[0.5]["support"])
        self.assertTrue(confounded)
        self.assertIn("competing_period_groups", rows[0.5]["confounders"])
        self.assertEqual(rows[0.5]["competition_diagnostics"][0]["resolution"], "retained_unproposed_legacy_period")

    def test_joint_axes_selection_finds_compatible_quartet_before_confirmation(self):
        def peak(frequency, quality):
            return {"frequency": frequency, "amplitude": .2, "fraction": .6,
                    "prominence": 20, "selection_quality": quality, "selection_pass": True}
        high, low = peak(.24, 30), peak(.26, 20)
        h, v = upscale._match_axes(([high, low], [high, low]), ([low], [low]), .25)
        self.assertEqual([p["frequency"] for p in (*h[:2], *v[:2])], [.26] * 4)
        self.assertEqual(h[2] + v[2], [])

    def test_scale_support_does_not_borrow_alias_regions(self):
        scales = [0.25, 0.75]
        calls = 0
        def measure(tile, candidates):
            nonlocal calls
            rows, confounded = fake_measurement(candidates)
            supporting_scale = .25 if calls % 8 < 4 else .75
            calls += 1
            for scale, row in rows.items():
                row["support"] = scale == supporting_scale
            return rows, confounded
        with patch.dict(upscale.PARAMETERS, min_regions=8), \
                patch.object(upscale, "_select_scales", return_value=scales), \
                patch.object(upscale, "_measure", side_effect=measure):
            result = analyze(random_frames(4, (512, 1024))).result()
        self.assertTrue(result["evidence_eligible"])
        self.assertTrue(all(s["supporting_regions"] == 4 and not s["consistent_evidence"]
                            for s in result["scales"]))

    def test_fourth_patch_failure_is_visible_and_detail_is_bounded(self):
        scales = [0.25, 0.75]
        good = fake_measurement(scales)
        bad = fake_measurement(scales, ())
        for row in bad[0].values():
            row["failed_gates"] = ["engineering_fourth_patch"]
        with patch.object(upscale, "_select_scales", return_value=scales), \
                patch.object(upscale, "_measure", side_effect=[good, good, good, bad]):
            result = analyze(random_frames(1)).result()
        frame = result["diagnostics"]["frames"][0]
        self.assertEqual(len(frame["patch_samples"]), 3)
        self.assertEqual(len(frame["patches"]), 4)
        self.assertEqual(frame["patches"][3]["region"], [256, 256])
        self.assertIn("engineering_fourth_patch", frame["patches"][3]["failed_gates"])
        with patch.object(upscale, "_select_scales", return_value=scales), \
                patch.object(upscale, "_measure", return_value=good):
            large = analyze(random_frames(1, (1024, 1536))).result()
        self.assertEqual(len(large["diagnostics"]["frames"][0]["patches"]), 12)
        json.dumps(large, allow_nan=False)


class DefaultCandidateTests(unittest.TestCase):
    def test_real_default_matches_selectable_complete_profile(self):
        self.assertIn(upscale.DEFAULT_CANDIDATE_ID, {"C02", "C08", "C09", "C10", "C11"})
        self.assertEqual(upscale.PARAMETERS, upscale.candidate_parameters(upscale.DEFAULT_CANDIDATE_ID))
        accumulator = upscale.UpscaleAccumulator()
        self.assertEqual(accumulator.result()["measurement_parameter_digest"], upscale.parameter_digest())


if __name__ == "__main__":
    unittest.main()
