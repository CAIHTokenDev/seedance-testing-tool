"""Engineering-only v4 tests: registered manifests stay metadata, never rendered."""
from __future__ import annotations

import copy
import hashlib
import json
import unittest
from collections import Counter, defaultdict
from unittest.mock import patch

import cv2
import numpy as np

from _test import upscale_fixtures as legacy
from _test import upscale_fixtures_v4 as fixtures


class V4MetadataTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.protocol = fixtures.load_protocol()

    def test_complete_counts_and_digests(self):
        p = self.protocol
        self.assertEqual(p, fixtures.preregistration())
        self.assertEqual(set(p["manifests"]), {"calibration", "validation"})
        for split, total in (("calibration", 2160), ("validation", 3720)):
            manifest = p["manifests"][split]
            self.assertEqual(len(manifest["cases"]), total)
            self.assertEqual(len({c["case_id"] for c in manifest["cases"]}), total)
            self.assertEqual(fixtures.canonical_digest(manifest), p["manifest_digests"][split])
        self.assertEqual(len(p["development"]["cases"]), 744)
        self.assertEqual(fixtures.canonical_digest(p["development"]), p["development_digest"])

    def test_exact_positive_cross_product_and_controls(self):
        for split, manifest in self.protocol["manifests"].items():
            grouped = defaultdict(list)
            for case in manifest["cases"]:
                if case["positive"]:
                    grouped[case["source_id"]].append(case)
            self.assertEqual(len(grouped), 15 if split == "calibration" else 30)
            for cases in grouped.values():
                self.assertEqual(len(cases), 104)
                self.assertEqual(Counter(c["frames"] for c in cases), {4: 64, 8: 40})
                supported = [c for c in cases if c["kernel"] in ("linear", "cubic")
                             and not c["stratum"].startswith("post_")]
                self.assertEqual(len(supported), 96)
                keys = {(c["kernel"], c["scale"], c["frames"], c["transform"]) for c in supported}
                expected = {(k, r, n, t) for k in ("linear", "cubic") for r in fixtures.RATIOS
                            for n in (4, 8) for t, _ in (fixtures.TRANSFORMS if n == 4 else fixtures.TRANSFORMS[:5])}
                self.assertEqual(keys, expected)

    def test_negative_independent_variants_and_per_family_quotas(self):
        for manifest in self.protocol["manifests"].values():
            grouped = defaultdict(list)
            for case in manifest["cases"]:
                if not case["positive"]:
                    grouped[case["source_id"]].append(case)
            self.assertEqual(len(grouped), 100)
            family_encodings, family_noncodings = defaultdict(Counter), defaultdict(Counter)
            for cases in grouped.values():
                self.assertEqual(len(cases), 6)
                transforms = {c["transform"] for c in cases}
                self.assertEqual(len(transforms), 3)
                self.assertIn("clean", transforms)
                encoding = transforms & set(fixtures.ENCODING_TRANSFORMS)
                nonencoding = transforms & set(fixtures.NONENCODING_TRANSFORMS)
                self.assertEqual(len(encoding), 1)
                self.assertEqual(len(nonencoding), 1)
                for transform in transforms:
                    self.assertEqual({c["frames"] for c in cases if c["transform"] == transform}, {4, 8})
                family = cases[0]["family"]
                family_encodings[family].update(encoding)
                family_noncodings[family].update(nonencoding)
            self.assertEqual(len(family_encodings), 5)
            for family in family_encodings:
                for transform in fixtures.ENCODING_TRANSFORMS:
                    self.assertGreaterEqual(family_encodings[family][transform], 2)
                for transform in fixtures.NONENCODING_TRANSFORMS:
                    self.assertGreaterEqual(family_noncodings[family][transform], 2)

    def test_development_is_complete_source_subset_with_all_difficulties(self):
        cal = {c["case_id"]: c for c in self.protocol["manifests"]["calibration"]["cases"]}
        dev = self.protocol["development"]
        for case in dev["cases"]:
            self.assertEqual(case, cal[case["case_id"]])
        per_family = Counter((s["mechanism_id"], s["positive"]) for s in dev["source_groups"])
        for (family, positive), count in per_family.items():
            self.assertEqual(count, 2 if positive else 4)
        negatives = {c["transform"] for c in dev["cases"] if not c["positive"]}
        self.assertTrue(set(fixtures.ENCODING_TRANSFORMS) <= negatives)
        self.assertTrue(set(fixtures.NONENCODING_TRANSFORMS) <= negatives)
        keep = {c["source_id"] for c in dev["cases"]}
        self.assertEqual({c["case_id"] for c in dev["cases"]},
                         {c["case_id"] for c in cal.values() if c["source_id"] in keep})

    def test_identity_trajectory_parameters_and_ratio_are_explicit(self):
        for manifest in self.protocol["manifests"].values():
            source_metadata = {}
            for case in manifest["cases"]:
                self.assertEqual(case["source_id"], fixtures.source_id(case["mechanism_id"], case["seed"]))
                self.assertEqual(case["canvas_shape"], [1024, 1024])
                self.assertEqual(case["crop_origin_xy"], [224, 224])
                self.assertEqual(len(case["full_trajectory_xy"]), 8)
                self.assertEqual(case["trajectory_xy"], case["full_trajectory_xy"][:case["frames"]])
                self.assertEqual(case["full_trajectory_xy"], legacy.trajectory(case["seed"], 8))
                self.assertEqual(fixtures.canonical_digest(case["source_parameters"]), case["source_parameters_sha256"])
                self.assertEqual(case["source_parameters"], fixtures.source_parameters(case["mechanism_id"]))
                self.assertEqual(case["actual_ratio_xy"], [case["source_shape"][1] / case["resized_shape"][1],
                                                           case["source_shape"][0] / case["resized_shape"][0]])
                raw = {k: v for k, v in case.items() if k != "case_id"}
                self.assertEqual(case["case_id"], fixtures.canonical_digest(raw))
                invariant = (case["mechanism_id"], case["seed"], case["full_trajectory_xy"],
                             case["crop_origin_xy"], case["source_parameters"])
                self.assertEqual(source_metadata.setdefault(case["source_id"], invariant), invariant)
                h, w = case["source_shape"]
                for dx, dy in case["full_trajectory_xy"]:
                    self.assertTrue(0 <= 224 + dx <= 1024 - w)
                    self.assertTrue(0 <= 224 + dy <= 1024 - h)

    def test_historical_exclusions_and_smoke_seeds(self):
        history = self.protocol["history_exclusions"]
        self.assertEqual(history["versions"], ["v2", "v3"])
        self.assertEqual(len(history["mechanism_ids"]), 9)
        self.assertEqual(len(fixtures.V2_HOLDOUT_SOURCE_IDS), 264)
        self.assertEqual(len(history["source_ids"]), 367)
        all_cases = [c for m in self.protocol["manifests"].values() for c in m["cases"]]
        self.assertFalse({c["source_id"] for c in all_cases} & set(history["source_ids"]))
        val = self.protocol["manifests"]["validation"]
        self.assertFalse(set(val["families"]) & set(history["mechanism_ids"]))
        for family, seed in fixtures.SMOKE_SEEDS.items():
            self.assertNotIn(fixtures.source_id(family, seed), fixtures.REGISTERED_SOURCES)
        for family in ("cal_grain_rectangles", "cal_rounded_layers"):
            self.assertFalse(self.protocol["mechanisms"][family]["new_mechanism"])

    def test_fixed_candidate_parameters(self):
        table = self.protocol["candidate_table"]
        self.assertEqual([c["candidate_id"] for c in table], [f"C{i:02}" for i in range(1, 13)])
        self.assertEqual({c["candidate_id"] for c in table if c["selectable"]},
                         {"C02", "C08", "C09", "C10", "C11"})
        params = self.protocol["candidate_parameters"]
        self.assertEqual(set(params), {f"C{i:02}" for i in range(1, 12)})
        for entry in table[1:-1]:
            self.assertEqual(params[entry["candidate_id"]], {**params["C02"], **entry["overrides"]})
        for candidate, parameters in params.items():
            self.assertEqual(fixtures.canonical_digest(parameters), self.protocol["candidate_parameter_digests"][candidate])
        self.assertNotIn("normalization_window", params["C01"])
        self.assertEqual(params["C02"]["normalization_window"], 33)

    def test_protocol_drift_duplicate_keys_types_and_nonfinite_rejected(self):
        variants = []
        changed = copy.deepcopy(self.protocol)
        changed["manifests"]["validation"]["cases"].pop()
        variants.append(json.dumps(changed))
        changed = copy.deepcopy(self.protocol)
        changed["max_candidate_configurations"] = 12.0
        variants.append(json.dumps(changed))
        variants.extend(['{"duplicate":1,"duplicate":2}', '{"number":NaN}'])
        for text in variants:
            with self.subTest(text=text[:60]), patch.object(fixtures.Path, "read_text", return_value=text):
                with self.assertRaises(ValueError):
                    fixtures.load_protocol()

    def test_metadata_design_does_not_render(self):
        with patch.object(fixtures, "native_canvas", side_effect=AssertionError("must not render")), \
                patch.object(fixtures, "_generate_native", side_effect=AssertionError("must not render")):
            self.assertEqual(fixtures.preregistration(), self.protocol)

    def test_v3_protocol_unchanged(self):
        protocol = legacy.preregistration()
        self.assertEqual(protocol["manifest_digests"], {
            "calibration": "651f0dd72b624591506c7cde996bb3afa713944d7fd6a90dd9f44545213aa7b5",
            "validation": "2dc7bf47dde248a42ba9c496b777453c66809bf928ae721fbce78a339f520f6d"})
        self.assertEqual([len(protocol["manifests"][s]["cases"]) for s in ("calibration", "validation")], [280, 536])


class V4SmokeTests(unittest.TestCase):
    def tearDown(self):
        fixtures._cached_native.cache_clear()

    def test_native_mechanisms_are_deterministic_finite_and_never_resized(self):
        with patch.object(cv2, "resize", side_effect=AssertionError("native resize")), \
                patch.object(cv2, "warpAffine", side_effect=AssertionError("native affine warp")), \
                patch.object(cv2, "warpPerspective", side_effect=AssertionError("native perspective warp")), \
                patch.object(cv2, "remap", side_effect=AssertionError("native remap")):
            for mechanism, seed in fixtures.SMOKE_SEEDS.items():
                with self.subTest(mechanism=mechanism):
                    first = fixtures.native_canvas(mechanism, seed)
                    self.assertEqual(first.shape, (1024, 1024))
                    self.assertEqual(first.dtype, np.uint8)
                    self.assertTrue(np.isfinite(first).all())
                    self.assertGreater(int(first.max()), int(first.min()))
                    self.assertFalse(first.flags.writeable)
                    fixtures._cached_native.cache_clear()
                    second = fixtures.native_canvas(mechanism, seed)
                    np.testing.assert_array_equal(first, second)
                    frames = fixtures.render(fixtures.smoke_case(mechanism))
                    self.assertEqual(len(frames), 4)
                    self.assertTrue(all(f.shape == (512, 512) for f in frames))

    def test_native_cache_single_source_immutable_and_crop_copies(self):
        mechanism = "spatial_ar_v4"
        seed = fixtures.SMOKE_SEEDS[mechanism]
        canvas = fixtures.native_canvas(mechanism, seed)
        before = hashlib.sha256(canvas.tobytes()).hexdigest()
        self.assertIs(canvas, fixtures.native_canvas(mechanism, seed))
        with self.assertRaises(ValueError):
            canvas.setflags(write=True)
        frames = fixtures.render(fixtures.smoke_case(mechanism, transform="sharpen"))
        frames[0][:] = 0
        self.assertEqual(hashlib.sha256(canvas.tobytes()).hexdigest(), before)
        fixtures.native_canvas("cal_lattice", fixtures.SMOKE_SEEDS["cal_lattice"])
        self.assertEqual(fixtures._cached_native.cache_info().currsize, 1)

    def test_positive_prefix_exact_for_all_supported_ratios_and_kernels(self):
        for kernel in ("linear", "cubic", "nearest", "lanczos"):
            for scale in fixtures.RATIOS:
                for transform in ("clean", "jpeg85", "jpeg65", "h26420", "h26428"):
                    four = fixtures.smoke_case("spatial_ar_v4", positive=True, kernel=kernel,
                                               scale=scale, transform=transform, frames=4)
                    eight = fixtures.smoke_case("spatial_ar_v4", positive=True, kernel=kernel,
                                                scale=scale, transform=transform, frames=8)
                    a = fixtures.render(four, defer_h264=True)
                    b = fixtures.render(eight, defer_h264=True)
                    self.assertEqual(fixtures.preencode_prefix_sha256(a), fixtures.preencode_prefix_sha256(b))
                    for x, y in zip(a, b):
                        np.testing.assert_array_equal(x, y)

    def test_negative_prefix_and_transforms_are_independent(self):
        mechanism = "spatial_ar_v4"
        clean = fixtures.render(fixtures.smoke_case(mechanism))
        for transform in fixtures.ENCODING_TRANSFORMS + fixtures.NONENCODING_TRANSFORMS:
            a = fixtures.render(fixtures.smoke_case(mechanism, transform=transform), defer_h264=True)
            b = fixtures.render(fixtures.smoke_case(mechanism, transform=transform, frames=8), defer_h264=True)
            self.assertEqual(fixtures.preencode_prefix_sha256(a), fixtures.preencode_prefix_sha256(b))
            expected = fixtures._apply_transform([f.copy() for f in clean], transform, defer_h264=True)
            for rendered, transformed in zip(a, expected):
                np.testing.assert_array_equal(rendered, transformed)
        again = fixtures.render(fixtures.smoke_case(mechanism))
        for x, y in zip(clean, again):
            np.testing.assert_array_equal(x, y)

    def test_integer_motion_crops_the_same_canvas(self):
        case = fixtures.smoke_case("multiplicative_cascade_v4", frames=8)
        canvas = fixtures.native_canvas(case["mechanism_id"], case["seed"])
        for frame, (dx, dy) in zip(fixtures.render(case), case["full_trajectory_xy"]):
            np.testing.assert_array_equal(frame, canvas[224+dy:736+dy, 224+dx:736+dx])

    def test_mechanism_semantics_not_historical_noise_aliases(self):
        with patch.object(legacy, "_canvas", side_effect=AssertionError("new mechanism used legacy generator")):
            for mechanism in fixtures.FAMILIES["validation"]:
                seed = fixtures.SMOKE_SEEDS[mechanism]
                image = fixtures.native_canvas(mechanism, seed)
                self.assertEqual(image.shape, fixtures.CANVAS_SHAPE)
        p = fixtures.MECHANISMS["cut_project_quasiperiodic_v4"]
        points = fixtures._cut_project_coordinates(np.random.default_rng(991111111), p["irrational_slopes"][0], p)
        gaps = np.diff(points)
        self.assertGreaterEqual(len(np.unique(np.round(gaps, 5))), 2)
        self.assertGreater(float(np.std(gaps)), 0.1)
        random_field = fixtures.native_canvas("periodic_variance_field_v4", fixtures.SMOKE_SEEDS["periodic_variance_field_v4"])
        for shift in (4, 8, 16):
            self.assertFalse(np.array_equal(random_field[:, :-shift], random_field[:, shift:]))

    def test_holdout_guard_checks_before_render_and_after_cache(self):
        case = next(c for c in fixtures.preregistration()["manifests"]["validation"]["cases"])
        with patch.object(fixtures, "_cached_native", side_effect=AssertionError("must not render holdout")):
            with self.assertRaises(PermissionError):
                fixtures.render(case)
            with self.assertRaises(PermissionError):
                fixtures.native_canvas(case["mechanism_id"], case["seed"])
        for receipt in ({}, {"experiment_id": fixtures.EXPERIMENT_ID, "state": "reserved", "holdout_identity": "x"}):
            with self.assertRaises(PermissionError):
                with fixtures.holdout_access(receipt):
                    pass
        # Scoped guard test only: never render, consume or fabricate real evidence.
        receipt = {"experiment_id": fixtures.EXPERIMENT_ID, "state": "consumed", "holdout_identity": "engineering-no-render"}
        with fixtures.holdout_access(receipt):
            fixtures._check_source_access(case["mechanism_id"], case["seed"])
        with self.assertRaises(PermissionError):
            fixtures._check_source_access(case["mechanism_id"], case["seed"])

    def test_changed_case_metadata_is_rejected(self):
        case = fixtures.smoke_case("spatial_ar_v4")
        for field, value in (("source_id", "alias"), ("family", "alias"), ("crop_origin_xy", [0, 0]),
                             ("full_trajectory_xy", [[0, 0]] * 8), ("actual_ratio_xy", [.5, .5])):
            changed = copy.deepcopy(case)
            changed[field] = value
            with self.assertRaises(ValueError):
                fixtures.render(changed)

    def test_transport_reuses_legacy_and_h264_is_deferred(self):
        self.assertIs(fixtures.write_video, legacy.write_video)
        case = fixtures.smoke_case("spatial_ar_v4", transform="h26420")
        with patch.object(legacy, "h264_roundtrip", side_effect=AssertionError("deferred must not encode")):
            self.assertEqual(len(fixtures.render(case, defer_h264=True)), 4)
        with patch.object(legacy, "h264_roundtrip", side_effect=lambda frames, crf: frames) as encode:
            fixtures.render(case)
            self.assertEqual(encode.call_count, 1)
            self.assertEqual(encode.call_args.args[1], 20)


if __name__ == "__main__":
    unittest.main()
