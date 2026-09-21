"""Engineering-only v3 tests. Fabricated evidence is NEVER empirical validation.

No holdout/calibration image is rendered and no real evaluation/receipt published
by this module. Temporary package fixtures exercise both open and closed gates.
"""
from __future__ import annotations

import copy
import hashlib
import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import numpy as np

from _test import calibrate_upscale as calibrator
from _test.upscale_fixtures import (FAMILIES, build_manifest, canonical_digest, load_protocol,
                                   source_frames)
from seedance_tester import upscale_validation as validation

ENGINEERING = {"passed": True, "returncode": 0, "command": ["mock-unit-evidence-not-real-validation"]}
RUNTIME = {"python": "mock-python", "numpy": "mock-numpy", "opencv": "mock-opencv",
           "opencv_build_sha256": "a"*64, "ffprobe": "ffprobe version mock-only"}
ENVIRONMENT = {"python": "mock-only", "codec": {"available": True, "encoder": "libx264"},
               "runtime": RUNTIME}
VERSION, SCOPE = "interpolation-periodicity-v3", "unit-fixture synthetic scope, not a real pass"
PARAMETERS = {"unit_fixture_not_empirical": True}
PARAMETER_DIGEST = validation.parameter_hash(PARAMETERS)
DIGEST = hashlib.sha256(b"unit-fixture-pixels").hexdigest()


def fabricated_rows(manifest):
    rows = []
    for case in manifest["cases"]:
        lossy = case["transform"].startswith("h264")
        rows.append({**copy.deepcopy(case), "detected": case["positive"], "seconds": .001,
                     "missing": False, "quality_frames": case["frames"],
                     "analysis": {"evidence_eligible": case["positive"], "skipped": {},
                                  "rejection_reasons": [], "sampling": {
                                      "requested_indices": list(range(case["frames"])),
                                      "decoded_indices": list(range(case["frames"])), "decode_failures": 0}},
                     "transport": {"codec": "h264" if lossy else "ffv1", "frames": case["frames"],
                                   "encode_count": 1, "lossless_verified": not lossy,
                                   "source_sha256": DIGEST, "decoded_sha256": DIGEST,
                                   "video_sha256": DIGEST}})
    return rows


def fabricated_evidence(production):
    protocol = load_protocol()
    records = {}
    for split, manifest in protocol["manifests"].items():
        rows = fabricated_rows(manifest)
        summary = {"phase": split, "algorithm_version": VERSION, "parameter_digest": PARAMETER_DIGEST,
                   "source_digests": production, "scope": SCOPE, "manifest_digest": canonical_digest(manifest),
                   "protocol_digest": canonical_digest(protocol), "results_digest": canonical_digest(rows),
                   "engineering": ENGINEERING, "environment": ENVIRONMENT,
                   "statistics": validation.assess(rows, manifest, ENGINEERING, ENVIRONMENT["codec"])}
        records[split] = {"summary": summary, "rows": rows}
    frozen = {"algorithm_version": VERSION, "parameter_digest": PARAMETER_DIGEST, "parameters": PARAMETERS,
              "source_digests": production, "scope": SCOPE, "protocol_digest": canonical_digest(protocol),
              "environment": ENVIRONMENT, "calibration_evidence_digest": canonical_digest(records["calibration"])}
    frozen["freeze_digest"] = canonical_digest(frozen)
    consumption = {"holdout_identity": validation.holdout_identity(protocol["manifests"]["validation"]),
                   "attempt": 1, "state": "consumed", "repository_identity": "unit-test-repository",
                   "freeze_digest": frozen["freeze_digest"]}
    records["validation"]["summary"].update(consumption_digest=canonical_digest(consumption),
                                             freeze_digest=frozen["freeze_digest"])
    return {"schema": "seedance-upscale-evidence-v3", "protocol": protocol, "frozen": frozen,
            **records, "consumption": consumption,
            "review": {"reviewed": True, "reviewer": "fabricated-unit-test-only",
                       "calibration_digest": canonical_digest(records["calibration"]),
                       "validation_digest": canonical_digest(records["validation"])}}


class ProtocolTests(unittest.TestCase):
    def test_frozen_design_and_bounded_counts(self):
        protocol = load_protocol()
        self.assertEqual(canonical_digest(protocol), "fc63962785813cc7efd86d3f0b89548aeb5d7c9341b1d1fffd23f56a5ea5abeb")
        validation.validate_protocol(protocol)
        self.assertEqual(len(protocol["manifests"]["calibration"]["cases"]), 280)
        self.assertEqual(len(protocol["manifests"]["validation"]["cases"]), 536)
        self.assertFalse(set(FAMILIES["calibration"]) & set(FAMILIES["validation"]))
        for split in ("calibration", "validation"):
            manifest = protocol["manifests"][split]
            for case in manifest["cases"]:
                self.assertEqual(case["source_id"], canonical_digest({"generator": case["family"], "latent_seed": case["seed"]}))
                self.assertEqual(case["actual_ratio_xy"], [case["source_shape"][1]/case["resized_shape"][1],
                                                           case["source_shape"][0]/case["resized_shape"][0]])

    def test_native_integer_crop_handles_eight_frame_extrema_without_resampling(self):
        positions = [[0, 0], [21, -15], [-31, 14], [55, 39], [-21, -48], [35, 10], [0, 30], [99, -73]]
        # Small engineering canvas, not a calibration/holdout scene or evaluation.
        with patch("_test.upscale_fixtures.cv2.resize", side_effect=AssertionError("resize forbidden")), \
                patch("_test.upscale_fixtures.cv2.warpAffine", side_effect=AssertionError("warp forbidden")):
            frames = source_frames("cal_grain_rectangles", 21, (64, 80), 8, positions)
        self.assertEqual([f.shape for f in frames], [(64, 80)] * 8)
        # Pairwise overlap follows the registered integer trajectory exactly.
        self.assertTrue(np.array_equal(frames[0][:49, 21:], frames[1][15:, :59]))

    def test_holdout_identity_not_reset_by_labels_order_or_algorithm(self):
        manifest = build_manifest("validation")
        changed = copy.deepcopy(manifest)
        changed["split"], changed["fixture_version"], changed["algorithm_version"] = "renamed", "new", "new"
        changed["cases"].reverse()
        for case in changed["cases"]:
            case["case_id"] = "renamed-" + case["case_id"]
        self.assertEqual(validation.holdout_identity(manifest), validation.holdout_identity(changed))


class AssessmentTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.manifest = build_manifest("validation")
        cls.rows = fabricated_rows(cls.manifest)

    def assess(self, rows, engineering=ENGINEERING):
        return validation.assess(rows, self.manifest, engineering, ENVIRONMENT["codec"])

    def test_mock_evidence_meets_exact_thresholds_but_is_not_real_validation(self):
        stats = self.assess(self.rows)
        self.assertTrue(stats["passed"])
        self.assertEqual(stats["negative_source_groups"], 100)
        self.assertEqual(stats["false_positive_source_groups"], 0)
        self.assertIn("core4:clean_linear_integer", stats["checks"])
        self.assertIn("production8:clean_linear_integer", stats["checks"])

    def test_missing_duplicate_extra_ids_hard_fail(self):
        for rows in (self.rows[:-1], self.rows + [self.rows[0]], self.rows[1:] + [self.rows[-1]],
                     self.rows + [{"case_id": "extra"}]):
            with self.subTest(count=len(rows)):
                self.assertFalse(self.assess(rows)["passed"])

    def test_all_abstention_and_core_failure_cannot_be_diluted_by_eight_frames(self):
        for core_only in (False, True):
            rows = copy.deepcopy(self.rows)
            for row in rows:
                if not core_only or row["tier"] == "core4":
                    row["detected"] = row["analysis"]["evidence_eligible"] = False
            stats = self.assess(rows)
            self.assertFalse(stats["passed"])
            self.assertFalse(stats["checks"]["core4:clean_linear_integer"])
            if core_only:
                self.assertTrue(stats["checks"]["production8:clean_linear_integer"])

    def test_any_native_variant_counts_whole_source(self):
        rows = copy.deepcopy(self.rows)
        source = rows[0]["source_id"]
        variants = [r for r in rows if r["source_id"] == source]
        for row in variants:
            row["detected"] = row["analysis"]["evidence_eligible"] = True
        stats = self.assess(rows)
        self.assertEqual(stats["false_positive_source_groups"], 1)
        self.assertFalse(stats["passed"])

    def test_all_diagnostic_failures_are_errors_not_abstentions(self):
        mutations = [lambda r: r.update(missing=True), lambda r: r.update(seconds=float("nan")),
                     lambda r: r["analysis"].update(diagnostic_failed=True),
                     lambda r: r["analysis"].update(rejection_reasons=["measurement_error"]),
                     lambda r: r["analysis"].update(skipped={"measurement_error": 1}),
                     lambda r: r["analysis"]["sampling"].update(decode_failures=1),
                     lambda r: r["analysis"]["sampling"].update(decoded_indices=[0, 1, 2]),
                     lambda r: r["analysis"]["sampling"].update(requested_indices=[0, 2]),
                     lambda r: r.update(quality_frames=3), lambda r: r.update(detected="true"),
                     lambda r: r["transport"].update(encode_count=2),
                     lambda r: r["transport"].update(decoded_sha256="a"*64),
                     lambda r: r["transport"].update(lossless_verified=False),
                     lambda r: r.update(source_id="forged"), lambda r: r.update(error="engineering")]
        for mutate in mutations:
            rows = copy.deepcopy(self.rows)
            mutate(rows[0])
            stats = self.assess(rows)
            self.assertFalse(stats["passed"])
            self.assertTrue(stats["errors"])
        self.assertFalse(self.assess(self.rows, {**ENGINEERING, "returncode": 1})["passed"])

    def test_each_mild_moderate_codec_group_is_separately_required(self):
        for stratum in ("jpeg_mild", "jpeg_moderate", "h264_mild", "h264_moderate"):
            rows = copy.deepcopy(self.rows)
            for row in rows:
                if row["stratum"] == stratum:
                    row["detected"] = row["analysis"]["evidence_eligible"] = False
            self.assertFalse(self.assess(rows)["passed"])

    def test_heavy_compression_can_abstain_without_disappearing(self):
        rows = copy.deepcopy(self.rows)
        for row in rows:
            if row["stratum"] in ("jpeg_heavy", "h264_heavy"):
                row["detected"] = row["analysis"]["evidence_eligible"] = False
        self.assertTrue(self.assess(rows)["passed"])


class GateTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory(prefix="seedance-gate-unit-")
        self.addCleanup(self.temporary.cleanup)
        self.package = Path(self.temporary.name)
        self.production = {}
        for name in validation.PRODUCTION_FILES:
            path = self.package / Path(name).name
            path.write_text("# fabricated unit source " + name, encoding="utf-8")
            self.production[name] = hashlib.sha256(path.read_bytes()).hexdigest()
        self.evidence = fabricated_evidence(self.production)
        self.patcher = patch.object(validation, "PACKAGE", self.package)
        self.patcher.start()
        self.addCleanup(self.patcher.stop)
        runtime_patch = patch.object(validation, "runtime_environment", return_value=RUNTIME)
        self.runtime_probe = runtime_patch.start()
        self.addCleanup(runtime_patch.stop)
        validation._checked.cache_clear()

    def install(self):
        evidence_path = self.package / "upscale_evidence_unit.json"
        evidence_path.write_text(json.dumps(self.evidence, sort_keys=True), encoding="utf-8")
        receipt = {"schema": "seedance-upscale-activation-v3", "algorithm_version": VERSION,
                   "parameter_digest": PARAMETER_DIGEST, "scope": SCOPE,
                   "evidence_file": evidence_path.name, "evidence_sha256": hashlib.sha256(evidence_path.read_bytes()).hexdigest(),
                   "freeze_digest": self.evidence["frozen"]["freeze_digest"]}
        (self.package / "upscale_activation.json").write_text(json.dumps(receipt), encoding="utf-8")

    def state(self, version=VERSION, digest=PARAMETER_DIGEST, scope=SCOPE):
        return validation.validation_state(version, digest, scope)

    def test_default_missing_corrupt_and_valid_mock_receipt(self):
        self.assertFalse(self.state()["automatic_decision_enabled"])
        self.install()
        self.assertTrue(self.state()["automatic_decision_enabled"])
        self.assertEqual(self.state()["status"], "synthetic_validated")
        (self.package / "upscale_activation.json").write_text("{broken", encoding="utf-8")
        self.assertFalse(self.state()["automatic_decision_enabled"])

    def test_source_and_receipt_byte_changes_invalidate_cache(self):
        self.install()
        self.assertTrue(self.state()["automatic_decision_enabled"])
        path = self.package / "upscale.py"
        original = path.read_bytes()
        path.write_bytes(original.replace(b"unit", b"xxxx"))  # same length
        self.assertFalse(self.state()["automatic_decision_enabled"])
        path.write_bytes(original)
        self.assertTrue(self.state()["automatic_decision_enabled"])
        (self.package / "upscale_evidence_unit.json").write_text("{}", encoding="utf-8")
        self.assertFalse(self.state()["automatic_decision_enabled"])

    def test_algorithm_parameters_scope_drift_close_gate(self):
        self.install()
        for args in (("different", PARAMETER_DIGEST, SCOPE), (VERSION, "a"*64, SCOPE), (VERSION, PARAMETER_DIGEST, "different")):
            self.assertFalse(self.state(*args)["automatic_decision_enabled"])

    def test_missing_receipt_or_evidence_never_probes_runtime(self):
        self.assertFalse(self.state()["automatic_decision_enabled"])
        self.runtime_probe.assert_not_called()
        self.install()
        (self.package / "upscale_evidence_unit.json").unlink()
        self.assertFalse(self.state()["automatic_decision_enabled"])
        self.runtime_probe.assert_not_called()

    def test_runtime_drift_invalidates_cached_activation(self):
        self.install()
        self.assertTrue(self.state()["automatic_decision_enabled"])
        for key, value in RUNTIME.items():
            with self.subTest(dependency=key):
                self.runtime_probe.return_value = {**RUNTIME, key: value + "-changed"}
                self.assertFalse(self.state()["automatic_decision_enabled"])
                self.runtime_probe.return_value = RUNTIME
                self.assertTrue(self.state()["automatic_decision_enabled"])

    def test_runtime_probe_failure_closes_previously_open_gate(self):
        self.install()
        self.assertTrue(self.state()["automatic_decision_enabled"])
        self.runtime_probe.side_effect = RuntimeError("decoder version probe failed")
        self.assertFalse(self.state()["automatic_decision_enabled"])

    def test_recomputed_rows_defeat_claimed_pass_boolean(self):
        # Rebind the outer receipt digest: failed evidence still must close.
        for split in ("calibration", "validation"):
            original = copy.deepcopy(self.evidence)
            for row in self.evidence[split]["rows"]:
                row["detected"] = row["analysis"]["evidence_eligible"] = False
            self.install()
            self.assertFalse(self.state()["automatic_decision_enabled"])
            self.evidence = original

    def test_missing_review_freeze_protocol_and_consumption_drift(self):
        mutations = [lambda e: e["review"].update(reviewed=False),
                     lambda e: e["review"].update(reviewer=""),
                     lambda e: e["frozen"]["parameters"].update(unit_fixture_not_empirical=False),
                     lambda e: e["protocol"]["acceptance"].update(clean_linear_integer=.2),
                     lambda e: e["consumption"].update(attempt=2),
                     lambda e: e["consumption"].update(holdout_identity="a"*64),
                     lambda e: e["validation"]["rows"].pop(),
                     lambda e: e["calibration"]["summary"].update(environment={}),
                     lambda e: e["validation"]["rows"][0]["analysis"].update(diagnostic_failed=True)]
        for mutate in mutations:
            original = copy.deepcopy(self.evidence)
            mutate(self.evidence)
            self.install()
            self.assertFalse(self.state()["automatic_decision_enabled"])
            self.evidence = original

    def test_adjacent_only_duplicate_json_and_loader_exception(self):
        self.install()
        path = self.package / "upscale_activation.json"
        receipt = json.loads(path.read_text())
        receipt["evidence_file"] = "../upscale_evidence_unit.json"
        path.write_text(json.dumps(receipt), encoding="utf-8")
        self.assertFalse(self.state()["automatic_decision_enabled"])
        path.write_text('{"schema":"x","schema":"y"}', encoding="utf-8")
        self.assertFalse(self.state()["automatic_decision_enabled"])
        with patch.object(Path, "read_bytes", side_effect=PermissionError("unit permission failure")):
            self.assertFalse(self.state()["automatic_decision_enabled"])


class RuntimeEnvironmentTests(unittest.TestCase):
    def test_probe_refreshes_decoder_versions_at_unchanged_path(self):
        outputs = [SimpleNamespace(stdout="ffprobe version unit-1\nlibavcodec 1 / 1\n"),
                   SimpleNamespace(stdout="ffprobe version unit-2\nlibavcodec 2 / 2\n")]
        with patch("seedance_tester.analyzer._find_ffprobe", return_value="unit-ffprobe"), \
                patch.object(validation.subprocess, "run", side_effect=outputs) as probe:
            before = validation.runtime_environment()
            after = validation.runtime_environment()
        self.assertEqual(set(before), set(RUNTIME))
        self.assertNotEqual(before["ffprobe"], after["ffprobe"])
        self.assertEqual(probe.call_count, 2)
        self.assertEqual(probe.call_args.args[0], ["unit-ffprobe", "-version"])

    def test_missing_or_incomplete_decoder_information_is_not_a_wildcard(self):
        with patch("seedance_tester.analyzer._find_ffprobe", return_value=None), \
                patch.object(validation.subprocess, "run") as probe:
            with self.assertRaises(RuntimeError):
                validation.runtime_environment()
            probe.assert_not_called()
        with patch("seedance_tester.analyzer._find_ffprobe", return_value="unit-ffprobe"), \
                patch.object(validation.subprocess, "run", return_value=SimpleNamespace(stdout="")):
            with self.assertRaises(ValueError):
                validation.runtime_environment()

    def test_calibration_environment_records_production_fingerprint(self):
        with patch.object(calibrator, "runtime_environment", return_value=RUNTIME), \
                patch.object(calibrator, "codec_info", return_value=ENVIRONMENT["codec"]):
            self.assertEqual(calibrator.environment()["runtime"], RUNTIME)


class RepositoryAuditTests(unittest.TestCase):
    # Every git lookup is mocked to a disposable fake common-dir. These tests
    # never inspect/write the real checkout's ledger or evaluate any image/video.
    PROTOCOL = {"max_candidate_configurations": 12, "unit_test_only": True}
    MANIFEST = {"cases": [{"source_id": "unit-audit-only", "case_id": "unit"}]}

    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="seedance-repository-audit-unit-")
        self.addCleanup(temporary.cleanup)
        self.parent = Path(temporary.name)
        self.repo = self.parent / "original"
        (self.repo / ".git").mkdir(parents=True)
        self.git_result = SimpleNamespace(stdout=str(self.repo / ".git"))
        git_patch = patch.object(calibrator.subprocess, "run", return_value=self.git_result)
        git_patch.start()
        self.addCleanup(git_patch.stop)
        root_patch = patch.object(calibrator, "ROOT", self.repo)
        root_patch.start()
        self.addCleanup(root_patch.stop)
        self.audit = self.repo / ".seedance-upscale-audit"

    def identity_record(self, identity):
        return {"schema": "seedance-upscale-repository-identity-v1", "repository_identity": identity}

    def test_relative_common_directory_is_resolved_against_repository(self):
        self.git_result.stdout = ".git\n"
        root, identity = calibrator.repository_audit()
        self.assertEqual(root, self.audit / identity)
        self.git_result.stdout = str(self.repo / ".git")
        self.assertEqual(calibrator.repository_audit(), (root, identity))

    def test_multiline_or_unknown_git_output_cannot_select_a_ledger(self):
        for output in ("", "--path-format=absolute\n.git\n", "--unknown", ".git\nother"):
            self.git_result.stdout = output
            with self.assertRaises(RuntimeError):
                calibrator.repository_audit()
            self.assertFalse(self.audit.exists())

    def test_repository_relocation_preserves_holdout_and_candidate_budget(self):
        first = calibrator.reserve_candidate(self.PROTOCOL, {"unit": 1})
        self.assertEqual(first["candidate"], 1)
        root, identity = calibrator.repository_audit()
        self.assertRegex(identity, r"^[0-9a-f]{64}$")
        calibrator.consume_holdout(self.MANIFEST, {"freeze_digest": "unit"}, self.parent / "not-rendered")
        original_identity_bytes = (self.audit / "repository-identity.json").read_bytes()
        relocated = self.parent / "renamed"
        self.repo.rename(relocated)
        calibrator.ROOT = relocated
        self.git_result.stdout = str(relocated / ".git")
        moved_root, moved_identity = calibrator.repository_audit()
        self.assertEqual(identity, moved_identity)
        self.assertEqual(moved_root.relative_to(relocated), root.relative_to(self.repo))
        self.assertEqual((moved_root.parent / "repository-identity.json").read_bytes(), original_identity_bytes)
        with self.assertRaises(FileExistsError):
            calibrator.consume_holdout(self.MANIFEST, {"freeze_digest": "other"}, self.parent / "still-not-rendered")
        for expected in range(2, 13):
            self.assertEqual(calibrator.reserve_candidate(self.PROTOCOL, {"unit": expected})["candidate"], expected)
        with self.assertRaises(RuntimeError):
            calibrator.reserve_candidate(self.PROTOCOL, {"unit": 13})

    def test_legacy_ledger_requires_explicit_identity_adoption_without_reset(self):
        legacy_identity = "a"*64
        legacy = self.audit / legacy_identity
        calibrator.reserve_candidate(self.PROTOCOL, {"legacy": 1}, _ledger_root=legacy)
        calibrator.consume_holdout(self.MANIFEST, {"freeze_digest": "legacy"}, self.parent / "unit-output",
                                   _ledger_root=legacy, _repository_identity=legacy_identity)
        candidate = legacy / ("development-" + canonical_digest(self.PROTOCOL)) / "candidate-01.json"
        previous = candidate.read_bytes()
        with self.assertRaisesRegex(RuntimeError, "explicit migration"):
            calibrator.repository_audit()
        self.assertFalse((self.audit / "repository-identity.json").exists())
        self.assertEqual(candidate.read_bytes(), previous)
        # Explicit migration in TEMP ONLY adopts the original ID; no directory
        # rename, old artifact rewrite, budget reset or real migration occurs.
        calibrator._write(self.audit / "repository-identity.json", self.identity_record(legacy_identity))
        calibrator._write(self.audit / "migration-unit.json", {"unit_only": True, "adopted": legacy_identity})
        self.assertEqual(calibrator.repository_audit(), (legacy, legacy_identity))
        self.assertEqual(calibrator.reserve_candidate(self.PROTOCOL, {"new": 2})["candidate"], 2)
        with self.assertRaises(FileExistsError):
            calibrator.consume_holdout(self.MANIFEST, {"freeze_digest": "new"}, self.parent / "unit-output-2")
        self.assertEqual(candidate.read_bytes(), previous)

    def test_invalid_identity_never_gets_replaced(self):
        self.audit.mkdir()
        identity_path = self.audit / "repository-identity.json"
        invalid = ["{broken", "[]", json.dumps(self.identity_record("../other")),
                   json.dumps(self.identity_record("A"*64)), json.dumps(self.identity_record(42)),
                   json.dumps({**self.identity_record("a"*64), "extra": True}),
                   '{"schema":"x","schema":"y","repository_identity":"' + "a"*64 + '"}']
        for text in invalid:
            with self.subTest(text=text):
                identity_path.write_text(text, encoding="utf-8")
                original = identity_path.read_bytes()
                with self.assertRaises(ValueError):
                    calibrator.repository_audit()
                self.assertEqual(identity_path.read_bytes(), original)

    def test_identity_cannot_select_an_empty_namespace_over_existing_data(self):
        calibrator.repository_audit()
        (self.audit / ("b"*64)).mkdir()
        with self.assertRaisesRegex(RuntimeError, "conflicts"):
            calibrator.repository_audit()

    def test_exclusive_creation_uses_winner_without_overwriting(self):
        write = calibrator._write
        winner = "c"*64

        def competing_creator(path, data):
            write(path, self.identity_record(winner))
            raise FileExistsError("another process exclusively created the identity")

        with patch.object(calibrator, "_write", side_effect=competing_creator):
            root, identity = calibrator.repository_audit()
        self.assertEqual((root, identity), (self.audit / winner, winner))
        self.assertEqual(calibrator._load(self.audit / "repository-identity.json"), self.identity_record(winner))


class CalibrationEngineeringTests(unittest.TestCase):
    def test_holdout_consumption_survives_failure_and_relocation(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            manifest = build_manifest("validation")
            first = calibrator.consume_holdout(manifest, {"freeze_digest": "first"}, root / "one", _ledger_root=root)
            self.assertEqual(first["state"], "consumed")
            with self.assertRaises(FileExistsError):
                calibrator.consume_holdout(manifest, {"freeze_digest": "copied-or-new"}, root / "two", _ledger_root=root)
            manifest["fixture_version"] = "different-name"
            with self.assertRaises(FileExistsError):
                calibrator.consume_holdout(manifest, {"freeze_digest": "other"}, root / "three", _ledger_root=root)

    def test_development_has_twelve_attempt_cap(self):
        with tempfile.TemporaryDirectory() as temporary:
            protocol = load_protocol()
            for i in range(12):
                record = calibrator.reserve_candidate(protocol, {"unit_config": i}, _ledger_root=temporary)
                self.assertEqual(record["candidate"], i + 1)
            with self.assertRaises(RuntimeError):
                calibrator.reserve_candidate(protocol, {"unit_config": 13}, _ledger_root=temporary)

    def test_evaluate_uses_production_video_route_and_records_diagnostics(self):
        manifest = build_manifest("calibration")
        manifest["cases"] = manifest["cases"][:1]
        row = fabricated_rows(manifest)[0]
        with tempfile.TemporaryDirectory() as temporary, \
                patch.object(calibrator, "render", return_value=[np.zeros((8, 8), np.uint8)]*4) as render_mock, \
                patch.object(calibrator, "write_video", return_value=row["transport"]) as video_mock, \
                patch.object(calibrator, "analyze_video", return_value={"quality": {"n_frames": 4}, "upscale_risk": row["analysis"]}) as analyze_mock, \
                patch.object(calibrator.upscale, "UpscaleAccumulator", side_effect=AssertionError("direct accumulator forbidden")):
            results = calibrator.evaluate(manifest, Path(temporary))
        self.assertFalse(results[0]["missing"])
        self.assertTrue(render_mock.call_args.kwargs["defer_h264"])
        self.assertEqual(video_mock.call_count, 1)
        self.assertTrue(analyze_mock.call_args.kwargs["detect_upscale"])

    def test_evaluate_failure_not_abstention_and_nonfinite_json_preserved(self):
        manifest = build_manifest("calibration")
        manifest["cases"] = manifest["cases"][:1]
        row = fabricated_rows(manifest)[0]
        row["analysis"]["score"] = float("nan")
        with tempfile.TemporaryDirectory() as temporary, \
                patch.object(calibrator, "render", return_value=[]), \
                patch.object(calibrator, "write_video", return_value=row["transport"]), \
                patch.object(calibrator, "analyze_video", return_value={"quality": {"n_frames": 4}, "upscale_risk": row["analysis"]}):
            results = calibrator.evaluate(manifest, Path(temporary))
            self.assertTrue(results[0]["missing"])
            self.assertIn("nonfinite", results[0]["error"])
            self.assertIn("invalid_nonfinite", results[0]["analysis"]["score"])
            json.loads((Path(temporary) / "results.jsonl").read_text(encoding="utf-8"))

    def test_failed_calibration_never_freezes_and_cannot_consume_holdout(self):
        fake_digests = {"file": "a"*64}
        with tempfile.TemporaryDirectory() as temporary, \
                patch.object(calibrator.upscale, "ALGORITHM_VERSION", VERSION), \
                patch.object(calibrator, "source_digests", return_value=fake_digests), \
                patch.object(calibrator, "environment", return_value=ENVIRONMENT), \
                patch.object(calibrator, "reserve_candidate", return_value={"candidate": 1}), \
                patch.object(calibrator, "engineering_check", return_value={**ENGINEERING, "passed": False, "returncode": 1}), \
                patch.object(calibrator, "evaluate", side_effect=AssertionError("engineering failure must stop evaluation")), \
                patch.object(calibrator, "consume_holdout") as consume:
            output = Path(temporary) / "failed"
            summary = calibrator.run("calibration", output)
            self.assertFalse(summary["statistics"]["passed"])
            self.assertFalse((output / "frozen.json").exists())
            with self.assertRaises(ValueError):
                calibrator.run("validation", Path(temporary) / "holdout")
            consume.assert_not_called()


if __name__ == "__main__":
    unittest.main()
