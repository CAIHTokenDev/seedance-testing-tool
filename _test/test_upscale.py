"""Small deterministic engineering regressions; the full matrix is opt-in."""
import json
import sys
import types
import unittest
from unittest.mock import Mock, patch

import cv2
import numpy as np

from seedance_tester import upscale
from _test.upscale_fixtures import SHAPE, render, source_frames


def sample(**overrides):
    case = {"positive": True, "scale": 0.5, "phase": 0, "kernel": "linear",
            "family": "cal_grain_rectangles", "seed": 719, "transform": "clean"}
    case.update(overrides)
    return render(case)


def analyze(frames):
    accumulator = upscale.UpscaleAccumulator()
    for frame in frames:
        accumulator.add_frame(frame)
    # Diagnostic exceptions are swallowed in production, but NEVER by a test.
    if accumulator.result()["diagnostic_failed"]:
        raise AssertionError("Unexpected measurement_error in engineering fixture")
    return accumulator


def verifier(enabled=False):
    module = types.ModuleType("seedance_tester.upscale_validation")
    module.validation_state = Mock(return_value={
        "status": "synthetic_validated" if enabled else "uncalibrated",
        "automatic_decision_enabled": enabled, "scope": upscale.SCOPE,
        "reason": "unit_test_verifier_not_an_activation_receipt"})
    return module


def fake_measurement(scales, active=(0.25,), confounders=()):
    """Aggregation-only fixture, not detector performance evidence."""
    rows = {}
    for frequency, members in upscale._scale_groups(scales).items():
        for scale in members:
            rows[scale] = {**dict.fromkeys(upscale._METRICS, 0.1),
                           "period_group": frequency, "periodic_match": frequency in active,
                           "scale_ambiguous": len(members) > 1, "support": frequency in active,
                           "confounders": list(confounders), "failed_gates": list(confounders),
                           "texture_diagnostics": {}, "peak_banks": {}}
    return rows, bool(confounders)


def random_frames(count=4, shape=SHAPE):
    rng = np.random.default_rng(91827)
    return [rng.integers(0, 256, shape, dtype=np.uint8) for _ in range(count)]


class UpscaleTests(unittest.TestCase):
    def setUp(self):
        # Stable engineering profile, independent of the selected release default.
        self.enterContext(upscale.configured_candidate("C02"))

    def test_real_periodic_evidence_and_closed_default_gate(self):
        result = analyze(sample()).result()
        self.assertTrue(result["evidence_eligible"], "Do not replace the detector with permanent abstention")
        row = next(row for row in result["scales"] if row["scale"] == 0.5)
        # V4's normalized selection-strip fractions are diagnostics, not a gate.
        self.assertTrue(0 < row["difference_periodicity"] <= 1)
        self.assertTrue(0 < row["gradient_periodicity"] <= 1)
        self.assertGreaterEqual(row["difference_amplitude"], upscale.PARAMETERS["difference_amplitude_min"])
        self.assertGreaterEqual(row["gradient_amplitude"], upscale.PARAMETERS["gradient_amplitude_min"])
        self.assertEqual(row["unconfounded_frames"], 4)
        self.assertEqual(row["unconfounded_patches"], 16)
        self.assertEqual(result["status"], "insufficient_evidence")
        self.assertFalse(result["calibration"]["automatic_decision_enabled"])
        self.assertEqual(result["calibration"]["status"], "uncalibrated")
        self.assertFalse(hasattr(upscale, "SUSPECTED_ENABLED"))
        self.assertFalse(hasattr(upscale, "CALIBRATION_RECORD"))
        self.assertEqual(result["algorithm_version"], "interpolation-periodicity-v4")
        json.dumps(result, allow_nan=False)

    def test_external_verifier_is_the_only_gate_and_runs_at_result_boundary(self):
        module = verifier(True)
        with patch.dict(sys.modules, {module.__name__: module}):
            accumulator = upscale.UpscaleAccumulator()
            for frame in sample():
                accumulator.add_frame(frame)
            module.validation_state.assert_not_called()
            result = accumulator.result()
            module.validation_state.assert_called_once_with(upscale.ALGORITHM_VERSION,
                                                              upscale.parameter_digest(), upscale.SCOPE)
            self.assertTrue(result["evidence_eligible"])
            self.assertFalse(result["diagnostic_failed"])
            self.assertEqual(result["status"], "suspected")
            module.validation_state.side_effect = ValueError("bad receipt")
            self.assertEqual(accumulator.result()["status"], "insufficient_evidence")
            module.validation_state.side_effect = None
            for malformed in (None, {}, {"automatic_decision_enabled": True},
                              {**verifier(True).validation_state(), "scope": "wrong"},
                              {**verifier(True).validation_state(), "automatic_decision_enabled": "true"}):
                module.validation_state.return_value = malformed
                self.assertFalse(accumulator.result()["calibration"]["automatic_decision_enabled"])
        with patch.dict(sys.modules, {"seedance_tester.upscale_validation": None}):
            self.assertFalse(accumulator.result()["calibration"]["automatic_decision_enabled"])

    def test_alias_interpretations_do_not_veto_existence_and_three_frames_abstain(self):
        tile = sample(scale=0.4)[0][:256, :256].astype(np.float32)
        rows, confounded = upscale._measure(tile, [0.4, 0.6])
        self.assertTrue(any(row["support"] for row in rows.values()))
        self.assertFalse(confounded)
        self.assertTrue(all(row["scale_ambiguous"] for row in rows.values()))
        self.assertEqual({row["period_group"] for row in rows.values()}, {0.4})
        self.assertTrue(all("ambiguous_scale_alias" not in row["confounders"] for row in rows.values()))
        result = analyze(sample()[:3]).result()
        self.assertFalse(result["evidence_eligible"])
        self.assertIn("insufficient_nonduplicate_samples", result["rejection_reasons"])

    def test_native_and_blur_not_exonerated(self):
        for transform in ("clean", "blur1.6"):
            with self.subTest(transform=transform):
                result = analyze(sample(positive=False, transform=transform)).result()
                self.assertFalse(result["evidence_eligible"])
                self.assertEqual(result["status"], "insufficient_evidence")

    def test_noninteger_and_phase_metrics_are_finite_not_forced_verdicts(self):
        for scale, phase, kernel in ((2 / 3, 1, "linear"), (0.4, 3, "cubic"), (0.5, 1, "cubic")):
            with self.subTest(scale=scale, phase=phase, kernel=kernel):
                result = analyze(sample(scale=scale, phase=phase, kernel=kernel)).result()
                self.assertEqual(result["nonduplicate_frames"], 4)
                self.assertEqual(result["status"], "insufficient_evidence")
                self.assertLessEqual(len(result["scales"]), 12)
                self.assertTrue(any(abs(row["scale"] - scale) < 0.02 for row in result["scales"]))
                json.dumps(result, allow_nan=False)

    def test_repeat_near_repeat_and_repeated_tiles_do_not_vote(self):
        for transform in ("repeat", "near_repeat"):
            result = analyze(sample(transform=transform)).result()
            self.assertEqual(result["nonduplicate_frames"], 1)
            self.assertEqual(result["duplicate_frames"], 3)
            self.assertFalse(result["evidence_eligible"])
        tile = source_frames("cal_grain_rectangles", 997, (256, 256), 1)[0]
        result = analyze([np.tile(tile, (2, 2))]).result()
        self.assertEqual(result["nonduplicate_patches"], 1)
        self.assertEqual(result["duplicate_patches"], 3)

    def test_periodic_patterns_abstain(self):
        result = analyze(sample(positive=False, family="cal_lattice")).result()
        self.assertFalse(result["evidence_eligible"])
        self.assertGreater(result["skipped"].get("periodic_texture", 0), 0)

    def test_block_phase_scan_is_not_fixed_to_origin(self):
        rng = np.random.default_rng(31)
        for period in (4, 8, 16):
            for phase in (0, 1, 3):
                with self.subTest(period=period, phase=phase):
                    levels = rng.integers(30, 220, size=(256 // period + 2, 256 // period + 2))
                    blocks = np.repeat(np.repeat(levels, period, 0), period, 1).astype(np.float32)
                    block = blocks[phase:phase + 256, phase:phase + 256]
                    ratio, measured_period, _ = upscale._block_effect(block)
                    self.assertGreater(ratio, upscale.PARAMETERS["block_ratio_min"])
                    self.assertIn(measured_period, (4, 8, 16))
                    rows, ambiguous = upscale._measure(block, [0.5])
                    self.assertTrue(ambiguous)
                    self.assertIn("compression_block_phase", rows[0.5]["confounders"])

    def test_invalid_low_texture_mixed_shape_and_exception_safe(self):
        invalid = (None, np.zeros((0, 0)), np.zeros((20, 40)), np.zeros((512, 512, 3)),
                   np.full(SHAPE, np.nan), np.full(SHAPE, np.inf), np.full(SHAPE, -1),
                   np.full(SHAPE, 256), np.full(SHAPE, 1 + 2j), np.zeros(SHAPE))
        result = analyze(invalid).result()
        self.assertEqual(result["valid_frames"], 0)
        self.assertEqual(result["scales"], [])
        json.dumps(result, allow_nan=False)
        accumulator = analyze(sample())
        accumulator.add_frame(np.zeros((256, 512), np.uint8))
        self.assertIn("mixed_frame_shape", accumulator.result()["rejection_reasons"])
        self.assertFalse(accumulator.result()["evidence_eligible"])
        accumulator = upscale.UpscaleAccumulator()
        with patch.object(upscale, "_measure", side_effect=RuntimeError("fixture")):
            accumulator.add_frame(sample()[0])
        self.assertIn("measurement_error", accumulator.result()["rejection_reasons"])
        self.assertEqual(accumulator.valid_patches, 0)

    def test_input_frame_patch_candidate_and_descriptor_budgets(self):
        accumulator = upscale.UpscaleAccumulator()
        rng = np.random.default_rng(1249)
        for _ in range(20):
            # Cheaply exercise the cap without a calibration-sized matrix.
            accumulator.add_frame(rng.integers(0, 255, (256, 256), dtype=np.uint8))
        result = accumulator.result()
        self.assertEqual(result["input_frames"], 16)
        self.assertEqual(result["skipped"]["frame_budget_exhausted"], 4)
        self.assertLessEqual(len(accumulator._frame_descriptors), 16)
        self.assertLessEqual(len(accumulator._patch_descriptors), 192)
        self.assertLessEqual(len(result["scales"]), 12)
        large = rng.integers(0, 255, (1024, 1536), dtype=np.uint8)
        large_accumulator = analyze([large])
        self.assertEqual(large_accumulator.valid_patches, 12)
        for descriptor in accumulator._frame_descriptors + accumulator._patch_descriptors:
            self.assertLessEqual(descriptor.nbytes, 256)

    def test_multi_region_proposals_include_complementary_aliases(self):
        gray = sample(scale=0.4)[0].copy()
        gray[:256, :256] = sample(positive=False)[0][:256, :256]
        with patch.object(upscale, "_select_scales", wraps=upscale._select_scales) as select:
            accumulator = analyze([gray])
        select.assert_called_once()
        self.assertEqual(len(select.call_args.args[1]), 4)
        scales = accumulator._candidate_scales
        self.assertLessEqual(len(scales), 12)
        self.assertTrue(any(abs(s - 0.4) < 0.014 for s in scales))
        self.assertTrue(any(abs(s - 0.6) < 0.014 for s in scales))
        for scale in scales:
            self.assertTrue(any(abs(other - (1 - scale)) < 1e-5 for other in scales))
        # The unchanged linear .4 scene now confirms a second .2 period under
        # v4; preserve this sensitivity regression rather than merging harmonics.
        result = analyze(sample(scale=0.4)).result()
        self.assertFalse(result["evidence_eligible"])
        self.assertIn("competing_period_groups", result["skipped"])
        group = next(g for g in result["interpolation_evidence"]["groups"]
                     if g["period_frequency"] == 0.4)
        self.assertEqual(group["candidate_scales"], [0.4, 0.6])
        self.assertEqual(group["supporting_patches"], 16)
        self.assertLess(group["unconfounded_patches"], 16)
        self.assertIsNone(result["scale_estimation"]["estimated_source_size"])
        # Uncontested aliases remain existence evidence with no invented size.
        cubic = analyze(sample(scale=0.4, kernel="cubic")).result()
        self.assertTrue(cubic["evidence_eligible"])
        self.assertEqual(cubic["scale_estimation"]["status"], "ambiguous")
        self.assertTrue(all(s in cubic["scale_estimation"]["candidates"] for s in (0.4, 0.6)))

    def test_four_times_low_frequency_lobe_is_not_a_repeated_texture(self):
        result = analyze(sample(scale=0.25)).result()
        # V4 detects stable .25 AND .5 cycles on this unchanged engineering
        # scene. The texture safeguard is not the rejection; competition is.
        self.assertFalse(result["evidence_eligible"])
        self.assertIn("competing_period_groups", result["skipped"])
        groups = result["interpolation_evidence"]["groups"]
        self.assertEqual({g["period_frequency"] for g in groups}, {0.25, 0.5})
        self.assertTrue(all(g["supporting_patches"] == 16 and g["unconfounded_patches"] == 0
                            for g in groups))
        self.assertNotIn("ambiguous_scale_alias", result["skipped"])
        concentrated = []
        for frame in sample(scale=0.25):
            for y, x in ((0, 0), (0, 256), (256, 0), (256, 256)):
                tile = frame[y:y+256, x:x+256].astype(np.float32)
                power, _, _, concentration = upscale._spectrum(tile)
                if concentration > upscale.PARAMETERS["spectrum_concentration_max"]:
                    concentrated.append(upscale._texture_diagnostics(tile, power, concentration))
        self.assertTrue(concentrated)
        self.assertTrue(all(not d["ring_peaks"] for d in concentrated))
        self.assertTrue(all("spectrum_radial_concentration" not in d["branches"] for d in concentrated))

    def test_isolated_spectral_ring_remains_a_confounder(self):
        y, x = np.mgrid[:256, :256]
        tile = (128 + 40 * np.sin(2 * np.pi * x / 8)
                + 40 * np.sin(2 * np.pi * y / 8)).astype(np.float32)
        power, _, _, concentration = upscale._spectrum(tile)
        diagnostic = upscale._texture_diagnostics(tile, power, concentration)
        self.assertIn("spectrum_radial_concentration", diagnostic["branches"])
        self.assertTrue(diagnostic["ring_peaks"])
        self.assertTrue(diagnostic["confounded"])

    def test_candidate_cutoff_can_supply_spectral_drop_without_global_knee(self):
        tile = sample(scale=0.4)[0][:256, :256].astype(np.float32)
        power, knee, _, concentration = upscale._spectrum(tile)
        with patch.object(upscale, "_spectrum", return_value=(power, knee, 0.1, concentration)):
            rows, confounded = upscale._measure(tile, [0.4, 0.6])
        self.assertFalse(confounded)
        self.assertTrue(any(r["support"] for r in rows.values()))
        for row in rows.values():
            if row["support"]:
                self.assertGreaterEqual(np.log(row["cutoff_drop"]), upscale.PARAMETERS["knee_strength_min"])

    def test_development_ablations_are_effective_and_validated(self):
        tile = sample(scale=0.4)[0][:256, :256].astype(np.float32)
        before = upscale.parameter_digest()
        with patch.dict(upscale.PARAMETERS, period_group_consensus=0):
            upscale.UpscaleAccumulator()
            self.assertNotEqual(before, upscale.parameter_digest())
            rows, confounded = upscale._measure(tile, [0.4, 0.6])
            self.assertTrue(confounded)
            self.assertTrue(all("ambiguous_scale_alias" in r["confounders"] for r in rows.values()))
        with patch.dict(upscale.PARAMETERS, candidate_conditioned_peaks=0):
            upscale.UpscaleAccumulator()
            self.assertTrue(all(len(bank) <= 1 for bank in upscale._direction_features(tile, 1)))
        rng = np.random.default_rng(910)
        smooth = cv2.GaussianBlur(rng.normal(120, 25, (256, 256)).astype(np.float32), (0, 0), 4)
        power, _, _, concentration = upscale._spectrum(smooth)
        with patch.dict(upscale.PARAMETERS, local_repeat_peak_required=0):
            upscale.UpscaleAccumulator()
            diagnostic = upscale._texture_diagnostics(smooth, power, concentration)
            self.assertIn("legacy_high_autocorrelation", diagnostic["branches"])
        for value in (-1, 2, True, 0.5):
            with patch.dict(upscale.PARAMETERS, period_group_consensus=value):
                with self.assertRaises(ValueError):
                    upscale.UpscaleAccumulator()

    def test_oversized_views_rejected_before_full_frame_operations(self):
        for shape in ((4097, 4097), (256, 8193)):
            with self.subTest(shape=shape):
                huge = np.broadcast_to(np.zeros((1, 1), np.uint8), shape)
                accumulator = upscale.UpscaleAccumulator()
                with patch.object(upscale.np, "isfinite", side_effect=AssertionError("full frame scan")), \
                        patch.object(upscale, "_descriptor", side_effect=AssertionError("descriptor")):
                    accumulator.add_frame(huge)
                result = accumulator.result()
                self.assertEqual(result["skipped"], {"oversized_frame": 1})
                self.assertEqual(result["nonduplicate_frames"], 0)
                self.assertEqual(result["scales"], [])

    def test_no_input_mutation_float_layout_and_result_copy(self):
        gray = sample()[0][:, ::-1]
        before = gray.copy()
        a = analyze([gray])
        b = analyze([gray.astype(np.float32)])
        self.assertEqual(a.result(), b.result())
        self.assertTrue(np.array_equal(gray, before))
        result = a.result()
        result["scales"][0]["scale"] = 100
        result["reasons"].append("caller")
        self.assertNotIn("caller", a.result()["reasons"])
        self.assertNotEqual(a.result()["scales"][0]["scale"], 100)

    def test_native_fixture_is_integer_motion_without_resizing(self):
        with patch.object(cv2, "resize", side_effect=AssertionError("negative must not resize")), \
                patch.object(cv2, "warpAffine", side_effect=AssertionError("negative must not warp")):
            frames = sample(positive=False)
        self.assertFalse(np.array_equal(frames[0], frames[1]))
        self.assertTrue(np.array_equal(frames[0][5:, 7:], frames[1][:-5, :-7]))

    def test_four_clean_engineering_cases_preserve_hits_or_verified_competition(self):
        # Same pre-existing scenes and seeds; NOT an acceptance/calibration run.
        # The linear .4 hit regressed under the mandatory v4 competition rule.
        for kernel in ("linear", "cubic"):
            for scale in (0.5, 0.4):
                with self.subTest(kernel=kernel, scale=scale):
                    result = analyze(sample(kernel=kernel, scale=scale)).result()
                    if kernel == "linear" and scale == 0.4:
                        self.assertFalse(result["evidence_eligible"])
                        self.assertGreater(result["skipped"].get("competing_period_groups", 0), 0)
                        group = next(g for g in result["interpolation_evidence"]["groups"]
                                     if g["period_frequency"] == 0.4)
                        self.assertEqual(group["supporting_patches"], 16)
                    else:
                        self.assertTrue(result["evidence_eligible"], result["diagnostics"]["failed_gates"])
                    self.assertEqual(result["nonduplicate_frames"], 4)
                    self.assertEqual(result["nonduplicate_patches"], 16)
                    self.assertIsNone(result["scale_estimation"]["estimated_source_size"])

    def test_same_period_aliases_one_vote_and_error_does_not_pick_scale(self):
        scales = [0.25, 0.75]
        rows, _ = fake_measurement(scales)
        rows[0.25]["reconstruction_error"] = 0.23
        rows[0.75]["reconstruction_error"] = 0.001
        with patch.object(upscale, "_select_scales", return_value=scales), \
                patch.object(upscale, "_measure", return_value=(rows, False)):
            result = analyze(random_frames()).result()
        self.assertTrue(result["evidence_eligible"])
        self.assertEqual(result["scale_estimation"]["candidates"], scales)
        self.assertEqual(result["scale_estimation"]["status"], "ambiguous")
        group = result["interpolation_evidence"]["groups"][0]
        self.assertEqual(group["unconfounded_patches"], 16)
        self.assertEqual(group["unconfounded_frames"], 4)
        self.assertTrue(all(f["supporting_patches"] == 4 for f in result["diagnostics"]["frames"]))

    def test_incompatible_regions_cannot_union_and_competing_patch_cannot_vote(self):
        scales = [0.25, 0.5, 0.75]
        calls = 0

        def different_regions(tile, candidates):
            nonlocal calls
            frequency = 0.25 if calls % 4 < 2 else 0.5
            calls += 1
            return fake_measurement(candidates, (frequency,))

        with patch.object(upscale, "_select_scales", return_value=scales), \
                patch.object(upscale, "_measure", side_effect=different_regions):
            result = analyze(random_frames()).result()
        self.assertEqual(calls, 16)
        self.assertEqual(result["nonduplicate_regions"], 4)
        self.assertFalse(result["evidence_eligible"])
        self.assertEqual(len(result["interpolation_evidence"]["groups"]), 2)
        self.assertTrue(all(g["unconfounded_patches"] == 8 and g["supporting_regions"] == 2
                            for g in result["interpolation_evidence"]["groups"]))
        with patch.object(upscale, "_select_scales", return_value=scales), \
                patch.object(upscale, "_measure", return_value=fake_measurement(scales, (0.25, 0.5))):
            result = analyze(random_frames()).result()
        self.assertFalse(result["evidence_eligible"])
        self.assertTrue(all(g["unconfounded_patches"] == 0 for g in result["interpolation_evidence"]["groups"]))
        self.assertEqual(result["skipped"]["competing_period_groups"], 16)

    def test_consensus_requires_actual_support_regions_and_all_frame_denominator(self):
        accumulator = upscale.UpscaleAccumulator()
        accumulator.valid_frames = 4
        accumulator.valid_patches = 16
        self.assertFalse(accumulator._consistent(4, 16, 3))
        self.assertTrue(accumulator._consistent(4, 16, 4))
        accumulator.valid_frames = 6
        self.assertFalse(accumulator._consistent(4, 16, 4))
        # Five valid frames, only the last four support, so 4/5 is sufficient.
        scales = [0.25, 0.75]
        results = [fake_measurement(scales, ())] * 4 + [fake_measurement(scales)] * 16
        with patch.object(upscale, "_select_scales", return_value=scales), \
                patch.object(upscale, "_measure", side_effect=results):
            result = analyze(random_frames(5)).result()
        self.assertTrue(result["evidence_eligible"])
        results = [fake_measurement(scales, ())] * 8 + [fake_measurement(scales)] * 16
        with patch.object(upscale, "_select_scales", return_value=scales), \
                patch.object(upscale, "_measure", side_effect=results):
            result = analyze(random_frames(6)).result()
        self.assertFalse(result["evidence_eligible"])

    def test_later_nonduplicate_frames_can_propose_but_do_not_replay_old_frames(self):
        frames = random_frames(4)
        frames.insert(1, frames[0].copy())
        proposals = [[0.5], [0.25, 0.5, 0.75], [0.25, 0.5, 0.75]]
        with patch.object(upscale, "_select_scales", side_effect=proposals) as select, \
                patch.object(upscale, "_measure", side_effect=lambda tile, s: fake_measurement(s)):
            accumulator = analyze(frames)
        self.assertEqual(select.call_count, 3)
        self.assertEqual(accumulator.result()["duplicate_frames"], 1)
        group = accumulator.result()["interpolation_evidence"]["groups"][0]
        self.assertEqual(group["unconfounded_frames"], 3)
        self.assertEqual(group["unconfounded_patches"], 12)
        self.assertFalse(accumulator.result()["evidence_eligible"])

    def test_local_repeat_peak_not_smooth_short_lag_decay(self):
        rng = np.random.default_rng(910)
        smooth = cv2.GaussianBlur(rng.normal(120, 25, (256, 256)).astype(np.float32), (0, 0), 4)
        power, _, _, concentration = upscale._spectrum(smooth)
        diagnostic = upscale._texture_diagnostics(smooth, power, concentration)
        self.assertTrue(diagnostic["short_lag_high"])
        self.assertNotIn("autocorrelation_repeat_peak", diagnostic["branches"])
        periodic = np.tile(rng.normal(120, 25, (8, 8)).astype(np.float32), (32, 32))
        power, _, _, concentration = upscale._spectrum(periodic)
        diagnostic = upscale._texture_diagnostics(periodic, power, concentration)
        self.assertTrue(diagnostic["confounded"])
        self.assertIn("autocorrelation_repeat_peak", diagnostic["branches"])
        self.assertTrue(any(p["lag"] % 8 == 0 for p in diagnostic["repeat_peaks"]))
        self.assertLessEqual(len(diagnostic["repeat_peaks"]), 4)
        # Spectrum concentration remains an independent conservative branch.
        concentrated = np.zeros((256, 256)); concentrated[0, 1] = 0.8
        self.assertIn("spectrum_sparse_peaks", upscale._texture_diagnostics(smooth, concentrated, 0)["branches"])

    def test_candidate_conditioned_multipeak_pairing_ignores_unrelated_strongest(self):
        x = np.arange(256)
        bank = upscale._curve_peaks(2 + np.cos(2 * np.pi * x / 8)
                                   + 0.85 * np.cos(2 * np.pi * x / 4), 1)
        self.assertLessEqual(len(bank), upscale.PARAMETERS["peaks_per_curve"])
        self.assertTrue(any(abs(p["frequency"] - 0.25) < 0.01 for p in bank))
        self.assertEqual(max(bank, key=lambda p: p["fraction"])["frequency"], 0.125)
        d, g, failed = upscale._match_direction((bank, bank), 0.25)
        self.assertEqual(failed, [])
        self.assertEqual(d["frequency"], 0.25)
        self.assertEqual(g["frequency"], 0.25)
        _, _, failed = upscale._match_direction((bank, bank), 0.4)
        self.assertIn("candidate_frequency_pair", failed)

    def test_confounded_periods_cannot_be_evidence_even_with_gate_enabled(self):
        module = verifier(True)
        for confounder in ("periodic_texture", "compression_block_phase"):
            with self.subTest(confounder=confounder), \
                    patch.dict(sys.modules, {module.__name__: module}), \
                    patch.object(upscale, "_select_scales", return_value=[0.25, 0.75]), \
                    patch.object(upscale, "_measure", return_value=fake_measurement([0.25, 0.75], confounders=[confounder])):
                result = analyze(random_frames()).result()
            self.assertFalse(result["evidence_eligible"])
            self.assertEqual(result["status"], "insufficient_evidence")
            self.assertEqual(result["interpolation_evidence"]["groups"][0]["unconfounded_patches"], 0)

    def test_parameters_really_control_budgets_and_cannot_lower_safety_minima(self):
        original = upscale.parameter_digest()
        with patch.dict(upscale.PARAMETERS, {"max_frames": 2, "max_patches_per_frame": 2,
                                            "max_scales": 3, "diagnostic_patches_per_frame": 1}):
            self.assertNotEqual(upscale.parameter_digest(), original)
            result = analyze(random_frames(3)).result()
            self.assertEqual(result["input_frames"], 2)
            self.assertEqual(result["valid_patches"], 4)
            self.assertLessEqual(len(result["scales"]), 3)
            self.assertTrue(all(len(f["patch_samples"]) == 1 for f in result["diagnostics"]["frames"]))
        for key, value in (("min_frames", 3), ("min_patches", 15), ("min_regions", 3),
                           ("frame_consistency_min", 0.74), ("max_frames", 17),
                           ("max_scales", 13), ("max_pixels", 4096 * 4096 + 1)):
            with self.subTest(key=key), patch.dict(upscale.PARAMETERS, {key: value}), self.assertRaises(ValueError):
                upscale.UpscaleAccumulator()

    def test_summary_old_fields_unknown_and_nonmutation(self):
        for statuses, expected in (([], "insufficient_evidence"),
                                   (["no_obvious_signs"], "no_obvious_signs"),
                                   (["suspected", "insufficient_evidence"], "suspected"),
                                   (["no_obvious_signs", "unexpected"], "insufficient_evidence")):
            items = [{"case": str(i), "analysis": {"status": s}} for i, s in enumerate(statuses)]
            before = json.dumps(items)
            result = upscale.summarize_upscale(items)
            self.assertEqual(result["status"], expected)
            self.assertEqual(sum(result["counts"].values()), len(items))
            self.assertEqual(json.dumps(items), before)
        self.assertEqual(upscale.summarize_upscale([{"analysis": None}])["status"], "insufficient_evidence")


if __name__ == "__main__":
    unittest.main()
