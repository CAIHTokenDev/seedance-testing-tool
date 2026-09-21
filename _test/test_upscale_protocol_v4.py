"""V4 engineering contracts only: metadata and fabricated rows, no source rendering.

All ledgers and publication targets are temporary. Fabricated success is not
empirical detector evidence and must never be used as a calibration artifact.
"""
from __future__ import annotations

import base64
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
from _test.test_upscale_validation import ENGINEERING, ENVIRONMENT, fabricated_rows
from _test.upscale_fixtures import load_protocol
from seedance_tester import upscale_validation as validation


def protocol_v4():
    return load_protocol("v4")


def rows_v4(manifest):
    rows = fabricated_rows(manifest)
    for row in rows:
        row["diagnostic_artifact"] = {"relative_path": "diagnostics/" + row["case_id"] + ".json",
                                      "sha256": hashlib.sha256(b"fabricated-unit-full-analysis").hexdigest()}
        row["analysis"].update(input_frames=row["frames"], nonduplicate_frames=row["frames"],
                               nonduplicate_patches=row["frames"] * 4, nonduplicate_regions=4)
        row["transport"]["preencode_prefix_sha256"] = [hashlib.sha256(f"mock-pixel-{i}".encode()).hexdigest() for i in range(4)]
        row["analysis"]["interpolation_evidence"] = {"groups": [{
            "consistent_evidence": True, "supporting_frames": row["frames"],
            "unconfounded_frames": row["frames"], "supporting_patches": row["frames"] * 4,
            "unconfounded_patches": row["frames"] * 4, "supporting_regions": 4}] if row["positive"] else []}
    return rows


def development_record(protocol, candidate_id, rows=None, seconds=1.):
    rows = rows_v4(protocol["development"]) if rows is None else rows
    parameters = copy.deepcopy(protocol["candidate_parameters"][candidate_id])
    summary = {"schema": "seedance-upscale-summary-v4", "phase": "development", "candidate_id": candidate_id,
               "protocol_digest": validation.canonical_digest(protocol),
               "manifest_digest": validation.canonical_digest(protocol["development"]),
               "results_digest": validation.canonical_digest(rows), "engineering": ENGINEERING,
               "environment": ENVIRONMENT, "seconds": seconds, "infrastructure_error": False,
               "unchanged_during_run": True, "parameters": parameters,
               "parameter_digest": validation.parameter_hash(parameters),
               "algorithm_version": "interpolation-periodicity-v3" if candidate_id == "C01" else "interpolation-periodicity-v4"}
    summary["statistics"] = validation.assess(rows, protocol["development"], ENGINEERING,
                                               ENVIRONMENT["codec"], reference=candidate_id == "C01")
    return {"summary": summary, "rows": rows}


class V4EngineeringBindingTests(unittest.TestCase):
    def test_c01_includes_sampling_but_not_v4_detector_features(self):
        process = SimpleNamespace(returncode=0, stdout="mock subprocess only", stderr="")
        with patch.object(calibrator.subprocess, "run", return_value=process) as run:
            calibrator.engineering_check("v4", reference=True)
            command = run.call_args.args[0]
            self.assertIn("_test.test_upscale_sampling", command)
            self.assertIn("_test.test_upscale_fixtures_v4", command)
            self.assertNotIn("_test.test_upscale_features_v4", command)
            self.assertEqual(run.call_args.kwargs["env"]["SEEDANCE_PDF_INTEGRATION"], "1")
            calibrator.engineering_check("v4", reference=False)
            self.assertIn("_test.test_upscale_features_v4", run.call_args.args[0])
        self.assertIn("_test/test_upscale_sampling.py", calibrator.V4_FILES)
        self.assertEqual(calibrator.V4_DETECTOR_FILES, ("_test/test_upscale_features_v4.py",))


class V4ProtocolTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.protocol = protocol_v4()

    def test_exact_design_counts_and_strict_v3_dispatch(self):
        validation.validate_protocol(self.protocol)
        self.assertEqual(validation.canonical_digest(self.protocol), validation.V4_PROTOCOL_DIGEST)
        self.assertEqual([len(self.protocol["manifests"][s]["cases"]) for s in ("calibration", "validation")], [2160, 3720])
        self.assertEqual(len(self.protocol["development"]["cases"]), 744)
        old = load_protocol()
        self.assertEqual(validation.canonical_digest(old), "fc63962785813cc7efd86d3f0b89548aeb5d7c9341b1d1fffd23f56a5ea5abeb")
        self.assertEqual([len(old["manifests"][s]["cases"]) for s in ("calibration", "validation")], [280, 536])
        with self.assertRaises(ValueError):
            load_protocol("v4-alias")

    def test_changed_budget_alias_candidate_and_history_are_rejected(self):
        mutations = [lambda p: p.update(experiment_id="renamed"), lambda p: p.update(max_candidate_configurations=13),
                     lambda p: p["candidate_table"][2].update(selectable=True),
                     lambda p: p["candidate_table"][1]["overrides"].update(normalization_window=65),
                     lambda p: p["history_exclusions"].update(source_ids=[]),
                     lambda p: p["history_exclusions"].update(result_policy="inspect-old-results")]
        for mutate in mutations:
            protocol = copy.deepcopy(self.protocol)
            mutate(protocol)
            with self.subTest(mutate=mutate), self.assertRaises(ValueError):
                validation.validate_protocol(protocol)

    def test_deleted_family_source_heavy_or_control_not_saved_by_rehash(self):
        for stratum in ("negative", "jpeg_heavy", "h264_heavy", "post_denoise", "control_lanczos"):
            protocol = copy.deepcopy(self.protocol)
            manifest = protocol["manifests"]["calibration"]
            index = next(i for i, c in enumerate(manifest["cases"]) if c["stratum"] == stratum)
            manifest["cases"].pop(index)
            protocol["manifest_digests"]["calibration"] = validation.canonical_digest(manifest)
            with self.subTest(stratum=stratum), self.assertRaises(ValueError):
                validation.validate_protocol(protocol)

    def test_core_eight_pair_metadata_and_latent_identity_are_strict(self):
        mutations = [lambda c: c["full_trajectory_xy"][7].__setitem__(0, .5),
                     lambda c: c.update(source_id="a"*64), lambda c: c.update(canvas_shape=[512, 512]),
                     lambda c: c["crop_origin_xy"].__setitem__(0, 100)]
        for mutate in mutations:
            protocol = copy.deepcopy(self.protocol)
            manifest = protocol["manifests"]["validation"]
            case = manifest["cases"][0]
            mutate(case)
            case["case_id"] = validation.canonical_digest({k: v for k, v in case.items() if k != "case_id"})
            protocol["manifest_digests"]["validation"] = validation.canonical_digest(manifest)
            with self.assertRaises(ValueError):
                validation.validate_protocol(protocol)

    def test_explicit_release_whitelist_rejects_v3_detector_with_v4_protocol(self):
        for protocol, version in ((self.protocol, "interpolation-periodicity-v3"),
                                  (load_protocol(), "interpolation-periodicity-v4"),
                                  (self.protocol, "interpolation-periodicity-v4-alias")):
            with self.assertRaises(ValueError):
                validation.release_version(protocol, version)


class V4AssessmentTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.protocol = protocol_v4()
        cls.manifest = cls.protocol["manifests"]["calibration"]
        cls.rows = rows_v4(cls.manifest)

    def assess(self, rows, manifest=None):
        return validation.assess(rows, manifest or self.manifest, ENGINEERING, ENVIRONMENT["codec"])

    def test_complete_mock_counts_fine_cells_and_negative_sources(self):
        stats = self.assess(self.rows)
        self.assertTrue(stats["passed"])
        self.assertEqual(stats["negative_source_groups"], 100)
        self.assertEqual(len(stats["by_fine_cell"]), 240)
        self.assertEqual({s["samples"] for s in stats["by_fine_cell"].values()}, {5})
        self.assertEqual(stats["remaining_cases"], 0)
        self.assertTrue(stats["checks"]["paired_preencode_prefixes"])

    def test_each_family_kernel_ratio_tier_cell_keeps_own_threshold(self):
        for transform, misses in (("clean", 2), ("jpeg85", 3)):
            rows = copy.deepcopy(self.rows)
            first = next(r for r in rows if r["positive"] and r["transform"] == transform and r["kernel"] == "linear")
            cell = [r for r in rows if all(r[k] == first[k] for k in ("family", "kernel", "scale", "tier", "transform"))]
            for row in cell[:misses]:
                row["detected"] = row["analysis"]["evidence_eligible"] = False
            stats = self.assess(rows)
            self.assertFalse(stats["passed"])
            self.assertEqual(sum(not value for key, value in stats["checks"].items() if key.startswith("fine:")), 1)

    def test_validation_has_ten_sources_per_fine_cell(self):
        manifest = self.protocol["manifests"]["validation"]
        stats = self.assess(rows_v4(manifest), manifest)
        self.assertTrue(stats["passed"])
        self.assertEqual({s["samples"] for s in stats["by_fine_cell"].values()}, {10})

    def test_positive_hit_requires_actual_unconfounded_six_of_eight(self):
        row = copy.deepcopy(next(r for r in self.rows if r["positive"] and r["frames"] == 8))
        case = next(c for c in self.manifest["cases"] if c["case_id"] == row["case_id"])
        group = row["analysis"]["interpolation_evidence"]["groups"][0]
        for count in (4, 5):
            group["unconfounded_frames"] = count
            self.assertIn("insufficient_actual_group_support", validation.row_errors(row, case, experiment="v4"))
        group["unconfounded_frames"] = 6
        self.assertEqual(validation.row_errors(row, case, experiment="v4"), [])
        group["unconfounded_patches"] = 15
        self.assertIn("insufficient_actual_group_support", validation.row_errors(row, case, experiment="v4"))

    def test_prefix_before_h264_not_decoded_prefix_is_required(self):
        rows = copy.deepcopy(self.rows)
        row = next(r for r in rows if r["transform"] == "h26420" and r["frames"] == 8)
        row["transport"]["decoded_sha256"] = "1"*64  # expected lossy difference
        self.assertTrue(self.assess(rows)["passed"])
        row["transport"]["preencode_prefix_sha256"][0] = "2"*64
        self.assertFalse(self.assess(rows)["checks"]["paired_preencode_prefixes"])

    def test_early_stop_missing_and_anyhit_never_count_as_success(self):
        rows = copy.deepcopy(self.rows[:1])
        rows[0]["detected"] = rows[0]["analysis"]["evidence_eligible"] = True
        stats = self.assess(rows)
        self.assertFalse(stats["passed"])
        self.assertFalse(stats["development_eligible"])
        self.assertEqual(stats["false_positive_source_groups"], 1)
        self.assertEqual(stats["remaining_cases"], 2159)
        self.assertEqual(sum(s["samples"] for s in stats["by_fine_cell"].values()), 1200)

    def test_missing_nonfinite_measurement_decode_are_hard_failures(self):
        mutations = [lambda r: r.update(missing=True), lambda r: r.update(seconds=float("inf")),
                     lambda r: r["analysis"].update(diagnostic_failed=True),
                     lambda r: r["analysis"]["sampling"].update(decode_failures=1),
                     lambda r: r["analysis"].update(skipped={"measurement_error": 1}),
                     lambda r: r["transport"].pop("preencode_prefix_sha256")]
        for mutate in mutations:
            rows = copy.deepcopy(self.rows)
            mutate(rows[0])
            self.assertFalse(self.assess(rows)["passed"])


class V4RankingTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.protocol = protocol_v4()
        rows = rows_v4(cls.protocol["development"])
        cls.records = [development_record(cls.protocol, f"C{i:02d}", rows=rows, seconds=float(i)) for i in range(1, 12)]

    def test_ablation_and_reference_never_selected(self):
        self.assertEqual(calibrator.select_candidate(self.records, self.protocol)["summary"]["candidate_id"], "C02")
        self.assertFalse(self.records[0]["summary"]["statistics"]["passed"])

    def test_time_then_id_break_equal_margin_macro_tie(self):
        records = copy.deepcopy(self.records)
        records[7]["summary"]["seconds"] = .5
        records[8]["summary"]["seconds"] = .5
        self.assertEqual(calibrator.select_candidate(records, self.protocol)["summary"]["candidate_id"], "C08")

    def test_missing_records_or_infrastructure_error_stops_selection(self):
        with self.assertRaises(ValueError):
            calibrator.select_candidate(self.records[:-1], self.protocol)
        records = copy.deepcopy(self.records)
        records[0]["summary"]["infrastructure_error"] = True
        with self.assertRaises(ValueError):
            calibrator.select_candidate(records, self.protocol)

    def test_forged_pass_stats_and_development_freeze_rejected(self):
        records = copy.deepcopy(self.records)
        records[1]["summary"]["statistics"]["worst_margin"] = 99
        with self.assertRaises(ValueError):
            calibrator.select_candidate(records, self.protocol)
        with patch.object(calibrator.upscale, "ALGORITHM_VERSION", "interpolation-periodicity-v4"):
            with self.assertRaises(ValueError):
                calibrator._verify_frozen({"schema": "seedance-upscale-freeze-v4", "candidate_id": "C02"}, self.protocol, ENVIRONMENT)


class V4AuditTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.protocol = protocol_v4()

    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="seedance-v4-unit-ledger-")
        self.addCleanup(temporary.cleanup)
        self.parent = Path(temporary.name)
        self.root = self.parent / "ledger"
        self.root.mkdir()
        self.sources = {name: hashlib.sha256(name.encode()).hexdigest() for name in (*calibrator.FILES, *calibrator.V4_FILES)}
        patcher = patch.object(calibrator, "source_digests", return_value=self.sources)
        patcher.start()
        self.addCleanup(patcher.stop)
        # This unit registration simulates the required pre-replacement C01
        # checkout even when the surrounding engineering suite uses v4.
        with patch.object(calibrator.upscale, "ALGORITHM_VERSION", "interpolation-periodicity-v3"), \
                patch.object(calibrator.upscale, "PARAMETERS", self.protocol["candidate_parameters"]["C01"]):
            calibrator.register_experiment(self.protocol, self.parent / "registered", _ledger_root=self.root)

    def reserve(self, number, protocol=None):
        protocol = protocol or self.protocol
        row = protocol["candidate_table"][number - 1]
        parameters = protocol["candidate_parameters"]["C02" if number == 12 else row["candidate_id"]]
        configuration = {"candidate_id": row["candidate_id"], "overrides": row["overrides"],
                         "parameters": parameters, "parameter_digest": validation.parameter_hash(parameters), "sources": self.sources}
        if number == 12:
            selected = {"summary": {"candidate_id": "C02"}, "unit_mock_only": True}
            configuration.update(selected_candidate_id="C02", selected_candidate_digest=validation.canonical_digest(selected))
            with patch.object(calibrator, "_development_records", return_value=[]), patch.object(calibrator, "select_candidate", return_value=selected):
                return calibrator.reserve_candidate(protocol, configuration, _ledger_root=self.root)
        return calibrator.reserve_candidate(protocol, configuration, _ledger_root=self.root)

    def test_registration_is_exclusive_and_does_not_render_or_probe(self):
        with patch.object(calibrator, "render", side_effect=AssertionError("render forbidden")), \
                patch.object(calibrator, "environment", side_effect=AssertionError("probe forbidden")), \
                patch.object(calibrator.upscale, "ALGORITHM_VERSION", "interpolation-periodicity-v3"), \
                patch.object(calibrator.upscale, "PARAMETERS", self.protocol["candidate_parameters"]["C01"]):
            with self.assertRaises(FileExistsError):
                calibrator.register_experiment(self.protocol, self.parent / "duplicate", _ledger_root=self.root)
        self.assertFalse((self.parent / "duplicate").exists())

    def test_registration_rejects_already_replaced_detector_without_consuming_identity(self):
        empty = self.parent / "other-unit-ledger"
        with patch.object(calibrator.upscale, "ALGORITHM_VERSION", "interpolation-periodicity-v4"):
            with self.assertRaises(ValueError):
                calibrator.register_experiment(self.protocol, self.parent / "wrong-order", _ledger_root=empty)
        self.assertFalse(empty.exists())

    def test_failed_slot_not_refunded_and_other_output_cannot_reset_budget(self):
        self.assertEqual(self.reserve(1)["candidate"], 1)
        with self.assertRaises(FileExistsError):
            self.reserve(1)
        with self.assertRaises(FileNotFoundError):
            self.reserve(2)  # no completed C01 outcome: interrupted run blocks onward work
        candidate_root = calibrator._v4_root(self.root)
        for number in range(1, 13):
            if number > 1:
                self.assertEqual(self.reserve(number)["candidate"], number)
            calibrator._write(candidate_root / f"outcome-{number:02d}.json", {"infrastructure_error": False})
        with self.assertRaises(FileExistsError):
            self.reserve(12)
        relocated = self.parent / "same-repository-new-directory"
        self.root.rename(relocated)
        self.root = relocated
        with self.assertRaises(FileExistsError):
            self.reserve(1)

    def test_protocol_digest_or_experiment_alias_cannot_reset_slots(self):
        self.reserve(1)
        for key, value in (("experiment_id", "alias"), ("caution", "changed-protocol-digest"), ("schema", "seedance-upscale-protocol-v3")):
            protocol = copy.deepcopy(self.protocol)
            protocol[key] = value
            with self.assertRaises(ValueError):
                self.reserve(1, protocol)

    def test_infrastructure_failure_stops_future_candidates(self):
        self.reserve(1)
        calibrator._write(calibrator._v4_root(self.root) / "outcome-01.json", {"infrastructure_error": True})
        with self.assertRaises(RuntimeError):
            self.reserve(2)

    def test_v4_holdout_consumed_on_start_and_never_refunded(self):
        frozen = {"freeze_digest": "test", "registration_digest": "test-registration"}
        first = calibrator.consume_holdout(self.protocol["manifests"]["validation"], frozen,
                                           self.parent / "validation-never-rendered", _ledger_root=self.root)
        self.assertEqual(first["experiment_id"], validation.V4_EXPERIMENT_ID)
        with self.assertRaises(FileExistsError):
            calibrator.consume_holdout(self.protocol["manifests"]["validation"], frozen,
                                       self.parent / "new-directory", _ledger_root=self.root)

    def test_unregistered_parameter_trial_cannot_call_v4_evaluate(self):
        with self.assertRaises(ValueError):
            calibrator.evaluate(self.protocol["development"], self.parent, experiment="v4")
        with self.assertRaises(ValueError):
            calibrator.evaluate(self.protocol["development"], self.parent)

    def test_c12_default_profile_only_source_transition_and_nondefault_winner(self):
        original = b'DEFAULT_CANDIDATE_ID = "C02"\n# unit synthetic source\n'
        final = original.replace(b'"C02"', b'"C08"')
        seal = {"source_digests": {"seedance_tester/upscale.py": hashlib.sha256(original).hexdigest(), "other": "unchanged"},
                "detector_source_b64": base64.b64encode(original).decode()}
        sources = {"seedance_tester/upscale.py": hashlib.sha256(final).hexdigest(), "other": "unchanged"}
        validation.verify_final_source_transition(seal, sources, base64.b64encode(final).decode(), "C08")
        for changed in (final + b'# changed detector', final.replace(b'"C08"', b'"C03"')):
            with self.assertRaises(ValueError):
                validation.verify_final_source_transition(seal, sources, base64.b64encode(changed).decode(), "C08")
        sources["other"] = "drift"
        with self.assertRaises(ValueError):
            validation.verify_final_source_transition(seal, sources, base64.b64encode(final).decode(), "C08")


def mocked_v4_evidence(directory, protocol):
    """Construct a disposable bytechain; no real audit namespace is consulted."""
    sources = {}
    detector = b'DEFAULT_CANDIDATE_ID = "C02"\n# fabricated engineering source\n'
    for name in (*calibrator.FILES, *calibrator.V4_FILES, *calibrator.V4_DETECTOR_FILES):
        path = directory / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(detector if name == "seedance_tester/upscale.py" else ("# unit-only " + name).encode())
        sources[name] = hashlib.sha256(path.read_bytes()).hexdigest()
    repository = "a" * 64
    ledger = directory / ".seedance-upscale-audit" / repository
    ledger.mkdir(parents=True)
    candidate_root = calibrator._v4_root(ledger)
    candidate_root.mkdir()
    original_detector = b'# archived v3 unit reference, not executable evidence\n'
    original_sources = dict(sources, **{"seedance_tester/upscale.py": hashlib.sha256(original_detector).hexdigest()})
    registration = {"schema": "seedance-upscale-registration-v4", "experiment_id": validation.V4_EXPERIMENT_ID,
                    "repository_identity": repository, "protocol": protocol, "protocol_digest": validation.canonical_digest(protocol),
                    "holdout_identity": validation.holdout_identity(protocol["manifests"]["validation"]),
                    "registration_source_digests": original_sources,
                    "generator_sources": {k: sources[k] for k in ("_test/upscale_fixtures.py", "_test/upscale_fixtures_v4.py", "_test/upscale_protocol_v3.json", "_test/upscale_protocol_v4.json")},
                    "detector_source_b64": base64.b64encode(original_detector).decode()}
    seal = {"source_digests": sources, "parameters": {k: v for k, v in protocol["candidate_parameters"].items() if k != "C01"},
            "detector_source_b64": base64.b64encode(detector).decode(),
            "protocol_digest": validation.canonical_digest(protocol), "experiment_id": validation.V4_EXPERIMENT_ID}
    shared_rows = rows_v4(protocol["development"])
    development = [development_record(protocol, f"C{i:02d}", shared_rows, float(i)) for i in range(1, 12)]
    records = {r["summary"]["candidate_id"]: r for r in development}
    full_records = {}
    for split in ("calibration", "validation"):
        manifest = protocol["manifests"][split]
        rows = rows_v4(manifest)
        summary = {"schema": "seedance-upscale-summary-v4", "phase": split,
                   "candidate_id": "C12" if split == "calibration" else None,
                   "algorithm_version": "interpolation-periodicity-v4", "parameters": protocol["candidate_parameters"]["C02"],
                   "parameter_digest": validation.parameter_hash(protocol["candidate_parameters"]["C02"]),
                   "source_digests": sources, "scope": "fabricated-unit-only-not-real-validation",
                   "protocol_digest": validation.canonical_digest(protocol), "manifest_digest": validation.canonical_digest(manifest),
                   "results_digest": validation.canonical_digest(rows), "engineering": ENGINEERING, "environment": ENVIRONMENT,
                   "unchanged_during_run": True, "infrastructure_error": False,
                   "registration_digest": validation.canonical_digest(registration),
                   "statistics": validation.assess(rows, manifest, ENGINEERING, ENVIRONMENT["codec"])}
        full_records[split] = {"summary": summary, "rows": rows}
    records["C12"] = full_records["calibration"]
    candidates = []
    for number in range(1, 13):
        candidate_id = f"C{number:02d}"
        summary = records[candidate_id]["summary"]
        summary.update(source_digests=original_sources if number == 1 else sources,
                       registration_digest=validation.canonical_digest(registration))
        configuration = {"candidate_id": candidate_id, "parameters": summary["parameters"],
                         "parameter_digest": summary["parameter_digest"], "sources": summary["source_digests"],
                         "overrides": protocol["candidate_table"][number-1]["overrides"]}
        reservation = {"candidate": number, "candidate_id": candidate_id, "experiment_id": validation.V4_EXPERIMENT_ID,
                       "registration_digest": validation.canonical_digest(registration), "configuration": configuration,
                       "configuration_digest": validation.canonical_digest(configuration)}
        summary["candidate_digest"] = validation.canonical_digest(reservation)
        candidates.append(reservation)
    selected = development[1]
    parameters = protocol["candidate_parameters"]["C02"]
    frozen = {"schema": "seedance-upscale-freeze-v4", "experiment_id": validation.V4_EXPERIMENT_ID,
              "candidate_id": "C12", "algorithm_version": "interpolation-periodicity-v4",
              "parameter_digest": validation.parameter_hash(parameters), "parameters": parameters,
              "source_digests": sources, "development_source_digests": sources,
              "detector_source_b64": base64.b64encode(detector).decode(),
              "protocol_digest": validation.canonical_digest(protocol), "environment": ENVIRONMENT,
              "registration_digest": validation.canonical_digest(registration), "selected_candidate_id": "C02",
              "selected_candidate_digest": validation.canonical_digest(selected),
              "calibration_evidence_digest": validation.canonical_digest(full_records["calibration"]),
              "scope": "fabricated-unit-only-not-real-validation"}
    frozen["freeze_digest"] = validation.canonical_digest(frozen)
    consumption = {"experiment_id": validation.V4_EXPERIMENT_ID, "holdout_identity": registration["holdout_identity"],
                   "attempt": 1, "state": "consumed", "repository_identity": repository,
                   "freeze_digest": frozen["freeze_digest"], "registration_digest": validation.canonical_digest(registration)}
    full_records["validation"]["summary"].update(consumption_digest=validation.canonical_digest(consumption), freeze_digest=frozen["freeze_digest"])
    outcomes = [{"output": str(directory / f"candidate-{number:02d}-not-real"),
                 "record_digest": validation.canonical_digest(records[f"C{number:02d}"]), "infrastructure_error": False}
                for number in range(1, 13)]
    evidence = {"schema": "seedance-upscale-evidence-v4", "protocol": protocol, "frozen": frozen,
                **full_records, "consumption": consumption,
                "audit": {"ledger_directory": str(ledger), "registration": registration, "candidate_seal": seal,
                          "development": development, "candidates": candidates, "outcomes": outcomes},
                "review": {"reviewed": True, "reviewer": "unit-fixture-not-real-review",
                           "calibration_digest": validation.canonical_digest(full_records["calibration"]),
                           "validation_digest": validation.canonical_digest(full_records["validation"])}}
    entries = [(ledger.parent / "repository-identity.json", {"schema": "seedance-upscale-repository-identity-v1", "repository_identity": repository}),
               (ledger / ("experiment-" + validation.V4_EXPERIMENT_ID + ".json"), registration),
               (candidate_root / "v4-candidate-seal.json", seal),
               (ledger / ("holdout-" + registration["holdout_identity"] + ".json"), consumption)]
    entries += [(candidate_root / f"candidate-{i:02d}.json", r) for i, r in enumerate(candidates, 1)]
    entries += [(candidate_root / f"outcome-{i:02d}.json", r) for i, r in enumerate(outcomes, 1)]
    for path, data in entries:
        calibrator._write(path, data)
    return evidence, sources


class V4EvidenceGateTests(unittest.TestCase):
    def test_recomputed_v4_bytechain_and_live_ledger_invalidation(self):
        with tempfile.TemporaryDirectory(prefix="seedance-v4-gate-unit-") as temporary:
            directory = Path(temporary)
            evidence, sources = mocked_v4_evidence(directory, protocol_v4())
            frozen = evidence["frozen"]
            state = validation.verify_evidence(evidence, frozen["algorithm_version"], frozen["parameter_digest"], frozen["scope"], sources)
            self.assertTrue(state["automatic_decision_enabled"])
            package = directory / "seedance_tester"
            name = "upscale_evidence_unit.json"
            raw = json.dumps(evidence, sort_keys=True).encode()
            (package / name).write_bytes(raw)
            receipt = {"schema": "seedance-upscale-activation-v4", "algorithm_version": frozen["algorithm_version"],
                       "parameter_digest": frozen["parameter_digest"], "scope": frozen["scope"], "evidence_file": name,
                       "evidence_sha256": hashlib.sha256(raw).hexdigest(), "freeze_digest": frozen["freeze_digest"]}
            (package / "upscale_activation.json").write_text(json.dumps(receipt), encoding="utf-8")
            with patch.object(validation, "PACKAGE", package), patch.object(validation, "runtime_environment", return_value=ENVIRONMENT["runtime"]):
                validation._checked.cache_clear()
                args = frozen["algorithm_version"], frozen["parameter_digest"], frozen["scope"]
                self.assertTrue(validation.validation_state(*args)["automatic_decision_enabled"])
                ledger = Path(evidence["audit"]["ledger_directory"])
                path = calibrator._v4_root(ledger) / "candidate-02.json"
                original = path.read_bytes()
                path.write_bytes(b"{}")
                self.assertFalse(validation.validation_state(*args)["automatic_decision_enabled"])
                path.write_bytes(original)
                self.assertTrue(validation.validation_state(*args)["automatic_decision_enabled"])
                # Source-external validation is not just a claim that passed=True.
                evidence["validation"]["rows"][0]["missing"] = True
                with self.assertRaises(ValueError):
                    validation.verify_evidence(evidence, *args, sources)
                (directory / "_test/upscale_fixtures.py").write_text("# drift", encoding="utf-8")
                self.assertFalse(validation.validation_state(*args)["automatic_decision_enabled"])


class V4DiagnosticSidecarTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="seedance-v4-sidecar-unit-")
        self.addCleanup(temporary.cleanup)
        self.directory = Path(temporary.name)
        (self.directory / "diagnostics").mkdir()
        case = {"case_id": "a"*64}
        self.full = {"evidence_eligible": False, "diagnostic_failed": False,
                     "diagnostics": {"bounded_but_large_detail": [1, 2, 3]},
                     "scales": [{"engineering_only_detail": 7}], "input_frames": 4}
        self.path = self.directory / "diagnostics" / (case["case_id"] + ".json")
        calibrator._write(self.path, self.full)
        self.row = {**case, "missing": False, "analysis": validation.analysis_projection(self.full),
                    "diagnostic_artifact": {"relative_path": "diagnostics/" + case["case_id"] + ".json",
                                            "sha256": hashlib.sha256(self.path.read_bytes()).hexdigest()}}
        self.index = self.directory / "diagnostics_index.json"
        calibrator._write(self.index, {self.row["case_id"]: self.row["diagnostic_artifact"]})

    def test_complete_analysis_preserved_and_record_verifies_exact_projection(self):
        results = self.directory / "results.jsonl"
        results.write_text(json.dumps(self.row) + "\n", encoding="utf-8")
        summary = {"schema": "seedance-upscale-summary-v4", "artifact_sha256": {
            "results.jsonl": hashlib.sha256(results.read_bytes()).hexdigest(),
            "diagnostics_index.json": hashlib.sha256(self.index.read_bytes()).hexdigest()}}
        calibrator._write(self.directory / "summary.json", summary)
        record = calibrator._record(self.directory)
        self.assertEqual(record["rows"][0]["analysis"], self.row["analysis"])
        self.assertNotIn("diagnostics", self.row["analysis"])
        self.assertNotIn("scales", self.row["analysis"])
        self.assertEqual(json.loads(self.path.read_text())["scales"], self.full["scales"])

    def test_compact_projection_cannot_forge_full_analysis(self):
        forged = copy.deepcopy(self.row)
        forged["analysis"]["evidence_eligible"] = True
        with self.assertRaisesRegex(ValueError, "projection|differs"):
            calibrator._verify_diagnostic_artifacts(self.directory, [forged])

    def test_bad_hash_missing_extra_duplicate_and_path_alias_rejected(self):
        forged = copy.deepcopy(self.row)
        forged["diagnostic_artifact"]["relative_path"] = "diagnostics/../" + self.path.name
        with self.assertRaises(ValueError):
            calibrator._verify_diagnostic_artifacts(self.directory, [forged])
        with self.assertRaises(ValueError):
            calibrator._verify_diagnostic_artifacts(self.directory, [self.row, self.row])
        extra = self.directory / "diagnostics" / ("b"*64 + ".json")
        extra.write_text("{}", encoding="utf-8")
        with self.assertRaises(ValueError):
            calibrator._verify_diagnostic_artifacts(self.directory, [self.row])
        extra.unlink()
        self.path.write_text("{}", encoding="utf-8")
        with self.assertRaises(ValueError):
            calibrator._verify_diagnostic_artifacts(self.directory, [self.row])
        self.path.unlink()
        with self.assertRaises(ValueError):
            calibrator._verify_diagnostic_artifacts(self.directory, [self.row])

    def test_nonfinite_full_detail_fails_even_if_outer_digest_rebound(self):
        self.path.write_text('{"diagnostics":{"bad":NaN},"evidence_eligible":false}', encoding="utf-8")
        self.row["diagnostic_artifact"]["sha256"] = hashlib.sha256(self.path.read_bytes()).hexdigest()
        with self.assertRaises(ValueError):
            calibrator._verify_diagnostic_artifacts(self.directory, [self.row])

    def test_failed_before_analysis_may_lack_sidecar_but_success_may_not(self):
        self.path.unlink()
        self.index.write_text("{}", encoding="utf-8")
        failed = {"case_id": "a"*64, "missing": True, "error": "render interrupted"}
        calibrator._verify_diagnostic_artifacts(self.directory, [failed])
        failed.update(missing=False, error=None)
        with self.assertRaises(ValueError):
            calibrator._verify_diagnostic_artifacts(self.directory, [failed])


class V4EarlyStopTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.manifest = copy.deepcopy(protocol_v4()["development"])
        cls.manifest["cases"] = cls.manifest["cases"][:3]

    def evaluate(self, *, reference=False, error=False):
        sample = rows_v4(self.manifest)[0]
        analysis = sample["analysis"]
        analysis["diagnostics"] = {"unit_only_detail": "preserved, not embedded"}
        analysis["evidence_eligible"] = True
        analysis["interpolation_evidence"]["groups"] = [{"consistent_evidence": True,
            "supporting_frames": 4, "unconfounded_frames": 4, "supporting_patches": 16,
            "unconfounded_patches": 16, "supporting_regions": 4}]
        if error:
            analysis["diagnostic_failed"] = True
        token = calibrator._V4_EVALUATION.set((validation.canonical_digest(self.manifest), calibrator.upscale.parameter_digest()))
        try:
            with tempfile.TemporaryDirectory() as temporary, \
                    patch.object(calibrator, "fixture_module", return_value=SimpleNamespace(render=lambda *a, **k: [np.zeros((8, 8), np.uint8)] * 4)), \
                    patch.object(calibrator, "write_video", side_effect=lambda *a: copy.deepcopy(sample["transport"])), \
                    patch.object(calibrator, "analyze_video", return_value={"quality": {"n_frames": 4}, "upscale_risk": analysis}):
                # Force all three mock cases core4/clean; not a registered run.
                manifest = copy.deepcopy(self.manifest)
                for case in manifest["cases"]:
                    case["frames"] = 4
                    case["transform"] = "clean"
                calibrator._V4_EVALUATION.set((validation.canonical_digest(manifest), calibrator.upscale.parameter_digest()))
                rows = calibrator.evaluate(manifest, Path(temporary), experiment="v4", reference=reference)
                execution = json.loads((Path(temporary) / "execution.json").read_text())
                return rows, execution
        finally:
            calibrator._V4_EVALUATION.reset(token)

    def test_v4_false_positive_stops_and_saves_remaining(self):
        rows, execution = self.evaluate()
        self.assertEqual(len(rows), 1)
        self.assertEqual(execution["remaining_cases"], 2)
        self.assertEqual(execution["stop_reason"], "false_positive")

    def test_c01_false_positive_continues_but_engineering_failure_stops(self):
        rows, execution = self.evaluate(reference=True)
        self.assertEqual(len(rows), 3)
        self.assertTrue(execution["complete"])
        rows, execution = self.evaluate(reference=True, error=True)
        self.assertEqual(len(rows), 1)
        self.assertEqual(execution["stop_reason"], "engineering_or_measurement_error")


if __name__ == "__main__":
    unittest.main()
