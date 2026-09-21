"""Fail-closed, source-external activation for a narrowly scoped synthetic check.

A local receipt/ledger is an audit aid, NOT a tamper-proof signature. This module
never writes activation files and never imports development fixtures. Receipt
publication is an explicit offline review command in _test.calibrate_upscale.
"""
from __future__ import annotations

import base64
import hashlib
import json
import math
import subprocess
import sys
from collections import Counter, defaultdict
from functools import lru_cache
from pathlib import Path

PACKAGE = Path(__file__).resolve().parent
PRODUCTION_FILES = ("seedance_tester/upscale.py", "seedance_tester/analyzer.py",
                    "seedance_tester/upscale_validation.py")
THRESHOLDS = {
    "clean_linear_integer": .8, "clean_linear_noninteger": .8,
    "clean_cubic_integer": .8, "clean_cubic_noninteger": .8,
    "jpeg_mild": .6, "jpeg_moderate": .6, "h264_mild": .6, "h264_moderate": .6,
}
REQUIRED_TRANSFORMS = {"clean", "blur0.8", "blur1.6", "blur2.8", "jpeg90", "jpeg45",
                       "h26420", "h26428", "denoise", "sharpen", "repeat", "near_repeat",
                       "jpeg85", "jpeg65", "jpeg25", "h26440"}
REQUIRED_STRATA = set(THRESHOLDS) | {"negative", "jpeg_heavy", "h264_heavy", "post_denoise",
                                    "post_sharpen", "control_nearest", "control_lanczos"}


V4_EXPERIMENT_ID = "upscale-v4-20260917"
# Exact complete deterministic preregistration, verified without importing test
# generators or rendering any source at a production video boundary.
V4_PROTOCOL_DIGEST = "53d7d96944e22607768003ccce3715a8eb96256362b57ef70dfaafa91c8def2e"
# Explicit release combinations; C01's v3 detector is a development reference,
# never a v4 release. No prefix/version guessing at the production boundary.
RELEASE_COMBINATIONS = {
    "v3": ("seedance-upscale-protocol-v3", "interpolation-periodicity-v3"),
    "v4": ("seedance-upscale-protocol-v4", "interpolation-periodicity-v4"),
}
V4_CANDIDATE_OVERRIDES = {
    "C01": {}, "C02": {}, "C03": {"normalization_enabled": 0}, "C04": {"fraction_gate_enabled": 1},
    "C05": {"phase_confirmation_enabled": 0}, "C06": {"legacy_competition_veto": 1},
    "C07": {"legacy_proposal_strategy": 1}, "C08": {"normalization_window": 49},
    "C09": {"phase_concentration_min": .90},
    "C10": {"normalization_window": 49, "phase_concentration_min": .90},
    "C11": {"normalization_window": 65}, "C12": {},
}
V4_MAIN_TRANSFORMS = {"clean": .8, "jpeg85": .6, "jpeg65": .6, "h26420": .6, "h26428": .6}
V4_ENCODINGS = {"jpeg90", "jpeg85", "jpeg65", "jpeg45", "jpeg25", "h26420", "h26428", "h26440"}
V4_NONENCODINGS = {"blur0.8", "blur1.6", "blur2.8", "denoise", "sharpen", "repeat", "near_repeat"}


def experiment_version(protocol: dict) -> str:
    for version, (schema, _) in RELEASE_COMBINATIONS.items():
        if protocol.get("schema") == schema:
            return version
    raise ValueError("protocol schema")


def release_version(protocol: dict, algorithm_version: str) -> str:
    version = experiment_version(protocol)
    if RELEASE_COMBINATIONS[version][1] != algorithm_version:
        raise ValueError("unsupported protocol/detector release combination")
    return version


def is_v4_manifest(manifest: dict) -> bool:
    return manifest.get("experiment_id") == V4_EXPERIMENT_ID


def canonical_digest(value) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":"),
                                     allow_nan=False).encode()).hexdigest()


def parameter_hash(parameters) -> str:
    # Matches upscale.parameter_digest's existing public serialization contract.
    return hashlib.sha256(json.dumps(parameters, sort_keys=True, allow_nan=False).encode()).hexdigest()


def finite_tree(value) -> bool:
    if isinstance(value, float):
        return math.isfinite(value)
    if isinstance(value, dict):
        return all(finite_tree(v) for v in value.values())
    if isinstance(value, (tuple, list)):
        return all(finite_tree(v) for v in value)
    return True


def holdout_identity(manifest: dict) -> str:
    # Excludes split/version/algorithm/output naming, including case IDs, which
    # are redundant labels. Sorting prevents ordering from resetting consumption.
    cases = [{k: v for k, v in c.items() if k != "case_id"} for c in manifest["cases"]]
    return canonical_digest(sorted(cases, key=canonical_digest))


ANALYSIS_EVIDENCE_FIELDS = (
    "algorithm_version", "evidence_eligible", "diagnostic_failed", "sampling", "skipped", "rejection_reasons",
    "input_frames", "valid_frames", "valid_patches", "nonduplicate_frames", "nonduplicate_patches",
    "nonduplicate_regions", "duplicate_frames", "duplicate_patches", "interpolation_evidence",
)


def analysis_projection(analysis: dict) -> dict:
    """Exact gate/acceptance projection; complete analysis remains in its sidecar."""
    return {key: analysis[key] for key in ANALYSIS_EVIDENCE_FIELDS if key in analysis}


def row_errors(row: dict, case: dict, *, experiment: str = "v3", reference: bool = False) -> list[str]:
    errors = []
    if any(row.get(k) != v for k, v in case.items()):
        errors.append("case_metadata_mismatch")
    if not finite_tree(row):
        errors.append("nonfinite")
    if row.get("missing") is not False or row.get("error"):
        errors.append("missing_or_failed")
    if not isinstance(row.get("seconds"), (int, float)) or row.get("seconds", -1) < 0:
        errors.append("invalid_runtime")
    analysis = row.get("analysis", {})
    if not isinstance(analysis, dict):
        return errors + ["invalid_analysis"]
    if analysis.get("diagnostic_failed"):
        errors.append("detector_failed")
    if "measurement_error" in analysis.get("rejection_reasons", []):
        errors.append("measurement_error")
    if analysis.get("skipped", {}).get("measurement_error", 0):
        errors.append("measurement_error")
    if type(row.get("detected")) is not bool or type(analysis.get("evidence_eligible")) is not bool:
        errors.append("missing_evidence_boolean")
    elif row["detected"] != analysis["evidence_eligible"]:
        errors.append("evidence_mismatch")
    expected = list(range(case["frames"]))
    sampling = analysis.get("sampling", {})
    if (sampling.get("requested_indices") != expected or sampling.get("decoded_indices") != expected
            or sampling.get("decode_failures") != 0 or row.get("quality_frames") != case["frames"]):
        errors.append("incomplete_production_sampling")
    transport = row.get("transport", {})
    lossy = case["transform"].startswith("h264")
    if (transport.get("frames") != case["frames"] or transport.get("encode_count") != 1
            or transport.get("codec") != ("h264" if lossy else "ffv1")):
        errors.append("invalid_video_transport")
    if not lossy and (transport.get("lossless_verified") is not True
                      or transport.get("source_sha256") != transport.get("decoded_sha256")):
        errors.append("lossless_pixel_mismatch")
    for name in ("source_sha256", "decoded_sha256", "video_sha256"):
        digest = transport.get(name, "")
        if not isinstance(digest, str) or len(digest) != 64 or any(c not in "0123456789abcdef" for c in digest):
            errors.append("missing_transport_digest")
    if experiment == "v4":
        artifact = row.get("diagnostic_artifact")
        if (not isinstance(artifact, dict) or set(artifact) != {"relative_path", "sha256"}
                or artifact.get("relative_path") != "diagnostics/" + case["case_id"] + ".json"
                or not _sha256_string(artifact.get("sha256"))):
            errors.append("missing_or_invalid_complete_analysis_binding")
        if analysis != analysis_projection(analysis):
            errors.append("unbounded_analysis_projection")
        prefix = transport.get("preencode_prefix_sha256")
        if (not isinstance(prefix, list) or len(prefix) != 4
                or any(not _sha256_string(v) for v in prefix)):
            errors.append("missing_preencode_prefix")
        if row.get("detected") is True and not reference:
            groups = analysis.get("interpolation_evidence", {}).get("groups", [])
            winners = [g for g in groups if g.get("consistent_evidence") is True]
            if len(winners) != 1:
                errors.append("missing_unique_support_group")
            else:
                group = winners[0]
                minimum = max(4, math.ceil(.75 * case["frames"]))
                counts = [group.get(k) for k in ("supporting_frames", "unconfounded_frames",
                                                "supporting_patches", "unconfounded_patches", "supporting_regions")]
                if (any(type(n) is not int or n < 0 for n in counts)
                        or not minimum <= counts[1] <= counts[0] <= case["frames"]
                        or not 16 <= counts[3] <= counts[2] <= case["frames"] * 12
                        or not 4 <= counts[4] <= 12):
                    errors.append("insufficient_actual_group_support")
                if (analysis.get("input_frames") != case["frames"]
                        or type(analysis.get("nonduplicate_frames")) is not int
                        or type(analysis.get("nonduplicate_patches")) is not int
                        or type(analysis.get("nonduplicate_regions")) is not int):
                    errors.append("missing_actual_sampling_counts")
                elif all(type(n) is int for n in counts) and (counts[0] > analysis["nonduplicate_frames"] or counts[2] > analysis["nonduplicate_patches"]
                      or counts[4] > analysis["nonduplicate_regions"]):
                    errors.append("group_counts_exceed_actual_nonduplicate_samples")
    return errors


def _sha256_string(value) -> bool:
    return isinstance(value, str) and len(value) == 64 and all(c in "0123456789abcdef" for c in value)


def assess(rows: list[dict], manifest: dict, engineering: dict, codec: dict, *, reference: bool = False) -> dict:
    """Recompute all criteria from complete per-case evidence, never passed flags."""
    expected = {c["case_id"]: c for c in manifest["cases"]}
    ids = [r.get("case_id") for r in rows]
    checks = {"complete_manifest": len(expected) == len(manifest["cases"]) == len(rows)
              and Counter(ids) == Counter(expected.keys())}
    errors = {}
    by_stratum, by_transform, by_tier = {}, {}, {}
    negatives, false_sources = set(), set()
    for row in rows:
        case = expected.get(row.get("case_id"))
        if case is None:
            errors[str(row.get("case_id"))] = ["unexpected_case"]
            continue
        try:
            failures = row_errors(row, case, experiment="v4" if is_v4_manifest(manifest) else "v3",
                                  reference=reference)
        except (TypeError, ValueError, AttributeError, KeyError):
            failures = ["malformed_result"]
        if failures:
            errors[case["case_id"]] = failures
        hit = row.get("detected") is True
        if not case["positive"]:
            negatives.add(case["source_id"])
            if hit:
                false_sources.add(case["source_id"])
        tier_groups = by_tier.setdefault(case["tier"], {})
        groups = [(by_stratum, case["stratum"]), (tier_groups, case["stratum"]),
                  (by_transform, ("positive:" if case["positive"] else "negative:") + case["transform"])]
        for mapping, key in groups:
            group = mapping.setdefault(key, {"samples": 0, "detected": 0, "false_positives": 0,
                                             "abstained": 0, "errors": 0})
            group["samples"] += 1
            group["detected"] += int(hit)
            group["false_positives"] += int(hit and not case["positive"])
            group["errors"] += int(bool(failures))
            group["abstained"] += int(not hit and not failures)
    minimum = 100 if manifest["split"] == "validation" else manifest["negative_source_groups"]
    checks["negative_source_groups"] = len(negatives) >= minimum
    checks["zero_false_positive_source_groups"] = not false_sources
    for tier in ("core4", "production8"):
        for group, threshold in THRESHOLDS.items():
            stat = by_tier.get(tier, {}).get(group, {})
            checks[f"{tier}:{group}"] = bool(stat.get("samples", 0) and not stat.get("errors", 0)
                                                       and stat["detected"] / stat["samples"] >= threshold)
    for group in THRESHOLDS:
        checks[group] = checks[f"core4:{group}"] and checks[f"production8:{group}"]
    checks["no_missing_or_failed_cases"] = not errors and finite_tree(rows)
    checks["required_strata"] = REQUIRED_STRATA <= set(by_stratum)
    checks["required_transforms"] = REQUIRED_TRANSFORMS <= {r.get("transform") for r in rows}
    checks["real_h264_available"] = codec.get("available") is True and codec.get("encoder") == "libx264"
    checks["engineering_tests"] = (engineering.get("passed") is True and engineering.get("returncode") == 0
                                    and bool(engineering.get("command")))
    for mapping in [by_stratum, by_transform, *by_tier.values()]:
        for stat in mapping.values():
            stat["detection_rate"] = round(stat["detected"] / stat["samples"], 6)
    result = {"passed": all(checks.values()), "checks": checks, "errors": errors,
            "negative_source_groups": len(negatives), "false_positive_source_groups": len(false_sources),
            "false_positive_source_ids": sorted(false_sources), "by_stratum": by_stratum,
            "by_transform": by_transform, "by_tier": by_tier,
            "rule": "evidence_eligible before deployment gate; errors are not abstentions",
            "caution": "Zero observed synthetic false-positive source groups is not zero population risk."}
    if is_v4_manifest(manifest):
        _assess_v4(result, rows, manifest, reference=reference)
    return result


def _assess_v4(result: dict, rows: list[dict], manifest: dict, *, reference: bool) -> None:
    checks, fine, pairs, source_rates = result["checks"], {}, defaultdict(dict), defaultdict(list)
    try:
        _validate_v4_manifest(manifest, manifest["split"])
        checks["manifest_design_valid"] = True
    except (KeyError, ValueError, TypeError, AttributeError):
        checks["manifest_design_valid"] = False
    lookup = {r.get("case_id"): r for r in rows}
    # Iterate expected cases, not only observed rows: early stop cannot erase a
    # denominator, turn missing negatives into success, or improve ranking.
    for case in manifest["cases"]:
        row = lookup.get(case["case_id"], {})
        key = (case["source_id"], case["kernel"], case["scale"], case["transform"])
        pairs[key][case["tier"]] = row.get("transport", {}).get("preencode_prefix_sha256")
        hit = row.get("detected") is True and case["case_id"] not in result["errors"]
        if case["positive"]:
            source_rates[case["source_id"]].append(int(hit))
        if case["positive"] and case["kernel"] in ("linear", "cubic") and case["transform"] in V4_MAIN_TRANSFORMS:
            cell = "|".join(map(str, (case["family"], case["kernel"], case["scale"], case["tier"], case["transform"])))
            stat = fine.setdefault(cell, {"samples": 0, "detected": 0, "required_rate": V4_MAIN_TRANSFORMS[case["transform"]]})
            stat["samples"] += 1
            stat["detected"] += int(hit)
    for key, stat in fine.items():
        stat["detection_rate"] = stat["detected"] / stat["samples"]
        stat["margin"] = stat["detection_rate"] - stat["required_rate"]
        checks["fine:" + key] = stat["detected"] >= math.ceil(stat["required_rate"] * stat["samples"])
    checks["paired_preencode_prefixes"] = all(
        isinstance(p["core4"], list) and p["core4"] == p["production8"]
        for p in pairs.values() if set(p) == {"core4", "production8"})
    for key, pair in pairs.items():
        if (set(pair) == {"core4", "production8"} and all(isinstance(v, list) for v in pair.values())
                and pair["core4"] != pair["production8"]):
            result["errors"]["pair:" + canonical_digest(key)] = ["preencode_pair_mismatch"]
            checks["no_missing_or_failed_cases"] = False
    minimum = 20 if manifest["split"] == "development" else 100
    checks["negative_source_groups"] = result["negative_source_groups"] >= minimum
    result.update(by_fine_cell=fine, expected_cases=len(manifest["cases"]), executed_cases=len(rows),
                  remaining_cases=len(set(c["case_id"] for c in manifest["cases"]) - set(lookup)),
                  worst_margin=min((s["margin"] for s in fine.values()), default=-1),
                  source_macro=sum(sum(v)/len(v) for v in source_rates.values()) / max(len(source_rates), 1),
                  reference_only=reference)
    complete = (checks["complete_manifest"] and checks["no_missing_or_failed_cases"]
                and checks["paired_preencode_prefixes"] and checks["engineering_tests"]
                and checks["real_h264_available"] and checks["negative_source_groups"] and checks["manifest_design_valid"])
    result["development_eligible"] = bool(complete and checks["zero_false_positive_source_groups"] and not reference)
    result["passed"] = all(checks.values()) and not reference


def validate_protocol(protocol: dict) -> None:
    if experiment_version(protocol) == "v4":
        _validate_protocol_v4(protocol)
        if canonical_digest(protocol) != V4_PROTOCOL_DIGEST:
            raise ValueError("v4 complete deterministic preregistration digest drift")
        return
    if (protocol.get("schema") != "seedance-upscale-protocol-v3"
            or canonical_digest(protocol) != "fc63962785813cc7efd86d3f0b89548aeb5d7c9341b1d1fffd23f56a5ea5abeb"):
        raise ValueError("v3 fixed protocol schema/digest")
    acceptance = dict(THRESHOLDS, negative_source_groups_min=100, false_positive_source_groups_max=0)
    if protocol.get("acceptance") != acceptance or protocol.get("max_candidate_configurations") != 12:
        raise ValueError("acceptance or development budget changed")
    manifests = protocol["manifests"]
    if set(manifests) != {"calibration", "validation"}:
        raise ValueError("protocol splits")
    source_sets, family_sets = [], []
    for split, manifest in manifests.items():
        if (manifest["split"] != split or manifest["acceptance"] != acceptance
                or canonical_digest(manifest) != protocol["manifest_digests"][split]):
            raise ValueError("manifest binding")
        sources, families, ids = set(), set(), set()
        balance = Counter()
        for case in manifest["cases"]:
            if case["case_id"] in ids:
                raise ValueError("duplicate manifest case")
            ids.add(case["case_id"])
            payload = {k: v for k, v in case.items() if k != "case_id"}
            if canonical_digest(payload) != case["case_id"]:
                raise ValueError("case identity drift")
            identity = canonical_digest({"generator": case["family"], "latent_seed": case["seed"]})
            if identity != case["source_id"]:
                raise ValueError("source identity must not include variants or split")
            if case["output_shape"] != [512, 512] or case["frames"] != {"core4": 4, "production8": 8}[case["tier"]]:
                raise ValueError("core frame/size drift")
            if len(case["trajectory_xy"]) != case["frames"] or any(type(v) is not int for xy in case["trajectory_xy"] for v in xy):
                raise ValueError("noninteger trajectory")
            if not case["positive"] and (case["kernel"] != "native" or case["scale"] != 1):
                raise ValueError("native interpolation")
            if case["positive"] and case["transform"] == "clean" and case["kernel"] in ("linear", "cubic"):
                balance[(case["family"], case["kernel"], case["scale"], case["tier"])] += 1
            sources.add(case["source_id"])
            families.add(case["family"])
        positive_families = {k[0] for k in balance}
        required = {(f, k, r, t) for f in positive_families for k in ("linear", "cubic")
                    for r in (.5, .25, 2/3, .4) for t in ("core4", "production8")}
        if set(balance) != required or len(set(balance.values())) != 1:
            raise ValueError("unbalanced family/kernel/ratio/tier")
        source_sets.append(sources)
        family_sets.append(families)
    if source_sets[0] & source_sets[1] or family_sets[0] & family_sets[1]:
        raise ValueError("calibration/holdout source or family leakage")


def _validate_v4_manifest(manifest: dict, split: str) -> None:
    counts = {"calibration": (2160, 5, 20), "validation": (3720, 10, 20), "development": (744, 2, 4)}
    total, positive_seeds, negative_seeds = counts[split]
    if (manifest.get("experiment_id") != V4_EXPERIMENT_ID or manifest.get("split") != split
            or len(manifest["cases"]) != total):
        raise ValueError("v4 manifest count/split/experiment")
    sources, ids, families = defaultdict(list), set(), {True: defaultdict(set), False: defaultdict(set)}
    for case in manifest["cases"]:
        payload = {k: v for k, v in case.items() if k != "case_id"}
        if case["case_id"] in ids or canonical_digest(payload) != case["case_id"]:
            raise ValueError("v4 case identity/duplicate")
        ids.add(case["case_id"])
        if (type(case["positive"]) is not bool or type(case["seed"]) is not int
                or case["source_id"] != canonical_digest({"generator": case["mechanism_id"], "latent_seed": case["seed"]})):
            raise ValueError("v4 source identity")
        if (case.get("experiment_id") != V4_EXPERIMENT_ID
                or case["source_parameters_sha256"] != canonical_digest(case["source_parameters"])
                or case["source_parameters"]["mechanism_id"] != case["mechanism_id"]
                or case["source_parameters"]["canvas_shape"] != [1024, 1024]):
            raise ValueError("v4 native mechanism/parameter binding")
        if (case["frames"] != {"core4": 4, "production8": 8}[case["tier"]]
                or case["output_shape"] != [512, 512] or case["canvas_shape"] != [1024, 1024]):
            raise ValueError("v4 canvas/frame dimensions")
        trajectory = case["full_trajectory_xy"]
        if (len(trajectory) != 8 or any(len(xy) != 2 or any(type(n) is not int for n in xy) for xy in trajectory)
                or case["trajectory_xy"] != trajectory[:case["frames"]]):
            raise ValueError("v4 trajectory must derive from full eight-frame path")
        origin = case["crop_origin_xy"]
        if len(origin) != 2 or any(type(n) is not int for n in origin):
            raise ValueError("v4 crop origin")
        if case["actual_ratio_xy"] != [case["source_shape"][1]/case["resized_shape"][1],
                                        case["source_shape"][0]/case["resized_shape"][0]]:
            raise ValueError("v4 actual ratio")
        sources[case["source_id"]].append(case)
        families[case["positive"]][case["family"]].add(case["source_id"])
    if (len(families[True]) != 3 or len(families[False]) != 5
            or any(len(s) != positive_seeds for s in families[True].values())
            or any(len(s) != negative_seeds for s in families[False].values())
            or set().union(*families[True].values()) & set().union(*families[False].values())):
        raise ValueError("v4 independent family/source quotas")
    encodings, difficulties = defaultdict(Counter), defaultdict(Counter)
    for variants in sources.values():
        first = variants[0]
        stable = ("mechanism_id", "seed", "positive", "family", "canvas_shape", "crop_origin_xy", "full_trajectory_xy",
                  "source_parameters", "source_parameters_sha256")
        if any(any(v[k] != first[k] for k in stable) for v in variants):
            raise ValueError("v4 source metadata changes with variant")
        actual = Counter((v["kernel"], v["scale"], v["transform"], v["tier"]) for v in variants)
        expected = Counter()
        if first["positive"]:
            for kernel in ("linear", "cubic"):
                for ratio in (.5, .25, 2/3, .4):
                    for tier in ("core4", "production8"):
                        transforms = list(V4_MAIN_TRANSFORMS) + (["jpeg25", "h26440"] if tier == "core4" else [])
                        for transform in transforms:
                            expected[kernel, ratio, transform, tier] += 1
            for transform in ("denoise", "sharpen"):
                for kernel in ("linear", "cubic"):
                    expected[kernel, .5, transform, "core4"] += 1
            for kernel in ("nearest", "lanczos"):
                for ratio in (.5, 2/3):
                    expected[kernel, ratio, "clean", "core4"] += 1
        else:
            transforms = {v["transform"] for v in variants}
            encoding, difficulty = transforms & V4_ENCODINGS, transforms & V4_NONENCODINGS
            if len(encoding) != 1 or len(difficulty) != 1 or transforms != {"clean"} | encoding | difficulty:
                raise ValueError("v4 independent negative treatments")
            encodings[first["family"]].update(encoding)
            difficulties[first["family"]].update(difficulty)
            for transform in transforms:
                for tier in ("core4", "production8"):
                    expected["native", 1., transform, tier] += 1
        if actual != expected:
            raise ValueError("v4 complete per-source cross/quota drift")
        # Metadata prefix pairing is required even before rendering any source.
        paired = defaultdict(dict)
        for v in variants:
            paired[v["kernel"], v["scale"], v["transform"]][v["tier"]] = v
        for pair in paired.values():
            if set(pair) == {"core4", "production8"}:
                ignore = {"frames", "tier", "trajectory_xy", "case_id"}
                if ({k: v for k, v in pair["core4"].items() if k not in ignore}
                        != {k: v for k, v in pair["production8"].items() if k not in ignore}):
                    raise ValueError("v4 paired source/transform metadata drift")
    if split != "development":
        for quotas, categories in ((encodings, V4_ENCODINGS), (difficulties, V4_NONENCODINGS)):
            if any(set(q) != categories or min(q.values()) < 2 for q in quotas.values()):
                raise ValueError("v4 per-family negative rotation quotas")
    else:
        if set().union(*(set(q) for q in encodings.values())) != V4_ENCODINGS or set().union(*(set(q) for q in difficulties.values())) != V4_NONENCODINGS:
            raise ValueError("v4 screening omits difficult category")


def _validate_protocol_v4(protocol: dict) -> None:
    if not finite_tree(protocol) or protocol.get("experiment_id") != V4_EXPERIMENT_ID:
        raise ValueError("v4 fixed experiment identity/nonfinite")
    acceptance = dict(THRESHOLDS, negative_source_groups_min=100, false_positive_source_groups_max=0)
    if protocol.get("acceptance") != acceptance or protocol.get("max_candidate_configurations") != 12:
        raise ValueError("v4 acceptance/budget drift")
    if set(protocol["manifests"]) != {"calibration", "validation"}:
        raise ValueError("v4 complete dual manifest required")
    for split, manifest in protocol["manifests"].items():
        _validate_v4_manifest(manifest, split)
        if manifest.get("acceptance") != acceptance:
            raise ValueError("v4 manifest acceptance drift")
        for case in manifest["cases"]:
            if (case["source_parameters"]["recipe"] != protocol["mechanisms"][case["mechanism_id"]]
                    or case["crop_origin_xy"] != protocol["crop_origin_xy"]):
                raise ValueError("v4 declared native mechanism/crop metadata drift")
        if protocol["manifest_digests"][split] != canonical_digest(manifest):
            raise ValueError("v4 manifest digest")
    development = protocol["development"]
    _validate_v4_manifest(development, "development")
    if protocol["development_digest"] != canonical_digest(development):
        raise ValueError("v4 development digest")
    calibration = {c["case_id"]: c for c in protocol["manifests"]["calibration"]["cases"]}
    if any(calibration.get(c["case_id"]) != c for c in development["cases"]):
        raise ValueError("v4 screening not a fixed calibration subset")
    for manifest in [*protocol["manifests"].values(), development]:
        labels = [c["positive"] for c in manifest["cases"]]
        if labels != sorted(labels):
            raise ValueError("v4 negative-first order required")
    table = protocol["candidate_table"]
    if [c["candidate_id"] for c in table] != [f"C{i:02d}" for i in range(1, 13)]:
        raise ValueError("v4 fixed twelve candidate slots")
    for number, candidate in enumerate(table, 1):
        selectable = number in (2, 8, 9, 10, 11)
        role = "reference" if number == 1 else "final_calibration" if number == 12 else "full" if selectable else "ablation"
        if (candidate.get("selectable") is not selectable or candidate.get("role") != role
                or candidate.get("overrides") != V4_CANDIDATE_OVERRIDES[candidate["candidate_id"]]):
            raise ValueError("v4 candidate role/selection/parameters drift")
    parameters = protocol["candidate_parameters"]
    if (set(parameters) != {f"C{i:02d}" for i in range(1, 12)} or not parameters["C01"] or not parameters["C02"]
            or protocol.get("candidate_parameter_digests") != {k: canonical_digest(v) for k, v in parameters.items()}):
        raise ValueError("complete preregistered parameter table/digests required")
    for candidate in table[1:11]:
        if parameters[candidate["candidate_id"]] != dict(parameters["C02"], **candidate["overrides"]):
            raise ValueError("preregistered complete parameter table disagrees with fixed candidate construction")
    history = protocol["history_exclusions"]
    if history.get("result_policy") != "metadata-only; never read old holdout per-case results":
        raise ValueError("historical result access forbidden")
    excluded_mechanisms, excluded_sources = set(history["mechanism_ids"]), set(history["source_ids"])
    if not excluded_mechanisms or not excluded_sources or set(history["versions"]) != {"v2", "v3"}:
        raise ValueError("missing historical exclusions")
    splits = protocol["manifests"]
    cal_sources = {c["source_id"] for c in splits["calibration"]["cases"]}
    val_sources = {c["source_id"] for c in splits["validation"]["cases"]}
    cal_mechanisms = {c["mechanism_id"] for c in splits["calibration"]["cases"]}
    val_mechanisms = {c["mechanism_id"] for c in splits["validation"]["cases"]}
    if (cal_sources & val_sources or (cal_sources | val_sources) & excluded_sources
            or val_mechanisms & (cal_mechanisms | excluded_mechanisms)):
        raise ValueError("v4 historical/source/mechanism leakage")


def select_development_candidate(records: list[dict], protocol: dict) -> dict:
    if len(records) != 11 or {r["summary"].get("candidate_id") for r in records} != {f"C{i:02d}" for i in range(1, 12)}:
        raise ValueError("all eleven registered development outcomes required")
    selectable = {c["candidate_id"] for c in protocol["candidate_table"] if c["selectable"]}
    protocol_digest = canonical_digest(protocol)
    development_digest = canonical_digest(protocol["development"])
    ranked = []
    for record in records:
        summary = record["summary"]
        candidate_id = summary["candidate_id"]
        reference = candidate_id == "C01"
        if (summary.get("phase") != "development" or summary.get("schema") != "seedance-upscale-summary-v4"
                or summary["protocol_digest"] != protocol_digest
                or summary["manifest_digest"] != development_digest
                or summary["results_digest"] != canonical_digest(record["rows"])
                or summary["parameter_digest"] != parameter_hash(summary["parameters"])
                or summary["parameters"] != protocol["candidate_parameters"][candidate_id]
                or summary["algorithm_version"] != ("interpolation-periodicity-v3" if reference else "interpolation-periodicity-v4")):
            raise ValueError("development record/version binding drift")
        stats = assess(record["rows"], protocol["development"], summary["engineering"], summary["environment"]["codec"], reference=reference)
        if stats != summary["statistics"]:
            raise ValueError("development statistics differ from recomputed rows")
        if (summary.get("infrastructure_error") is not False or summary.get("unchanged_during_run") is not True
                or stats["errors"] or not stats["checks"]["engineering_tests"] or not stats["checks"]["real_h264_available"]):
            raise ValueError("infrastructure error blocks candidate selection")
        if not isinstance(summary.get("seconds"), (int, float)) or not math.isfinite(summary["seconds"]) or summary["seconds"] < 0:
            raise ValueError("invalid candidate runtime")
        if candidate_id in selectable and stats["development_eligible"]:
            ranked.append(((-stats["worst_margin"], -stats["source_macro"], summary["seconds"], candidate_id), record))
    if not ranked:
        raise ValueError("no complete error-free zero-FP full v4 candidate")
    return min(ranked, key=lambda x: x[0])[1]


def verify_final_source_transition(seal: dict, final_sources: dict, final_detector_b64: str, selected_id: str) -> None:
    if selected_id not in ("C02", "C08", "C09", "C10", "C11"):
        raise ValueError("ablation/reference cannot become production default")
    old = base64.b64decode(seal["detector_source_b64"], validate=True)
    new = base64.b64decode(final_detector_b64, validate=True)
    marker = b'DEFAULT_CANDIDATE_ID = "C02"'
    expected = old.replace(marker, f'DEFAULT_CANDIDATE_ID = "{selected_id}"'.encode("ascii"))
    detector = "seedance_tester/upscale.py"
    if (old.count(marker) != 1 or new != expected
            or hashlib.sha256(old).hexdigest() != seal["source_digests"][detector]
            or hashlib.sha256(new).hexdigest() != final_sources[detector]
            or {k: v for k, v in final_sources.items() if k != detector}
               != {k: v for k, v in seal["source_digests"].items() if k != detector}):
        raise ValueError("C12 permits only the reviewed default-profile literal source transition")


def _verify_v4_audit(evidence: dict) -> None:
    protocol, frozen, audit = evidence["protocol"], evidence["frozen"], evidence["audit"]
    registration, seal = audit["registration"], audit["candidate_seal"]
    if (frozen.get("schema") != "seedance-upscale-freeze-v4" or frozen.get("candidate_id") != "C12"
            or registration.get("schema") != "seedance-upscale-registration-v4"
            or registration["experiment_id"] != V4_EXPERIMENT_ID or registration["protocol"] != protocol
            or registration["protocol_digest"] != canonical_digest(protocol)
            or frozen["registration_digest"] != canonical_digest(registration)
            or seal["protocol_digest"] != canonical_digest(protocol)
            or seal["source_digests"] != frozen["development_source_digests"]):
        raise ValueError("v4 registration/freeze/seal binding")
    generator_names = {"_test/upscale_fixtures.py", "_test/upscale_fixtures_v4.py",
                       "_test/upscale_protocol_v3.json", "_test/upscale_protocol_v4.json"}
    if (set(registration["generator_sources"]) != generator_names
            or any(registration["generator_sources"][k] != seal["source_digests"].get(k) for k in generator_names)):
        raise ValueError("registered generator/transport/protocol fingerprints required")
    selected = select_development_candidate(audit["development"], protocol)
    selected_id = selected["summary"]["candidate_id"]
    if (frozen["selected_candidate_id"] != selected_id or frozen["selected_candidate_digest"] != canonical_digest(selected)
            or frozen["parameters"] != selected["summary"]["parameters"]
            or seal["source_digests"] != selected["summary"]["source_digests"]):
        raise ValueError("C12 did not use the fixed selected complete candidate")
    verify_final_source_transition(seal, frozen["source_digests"], frozen["detector_source_b64"], selected_id)
    base = seal["parameters"]["C02"]
    for candidate in protocol["candidate_table"][1:11]:
        if (seal["parameters"][candidate["candidate_id"]] != dict(base, **candidate["overrides"])
                or seal["parameters"][candidate["candidate_id"]] != protocol["candidate_parameters"][candidate["candidate_id"]]):
            raise ValueError("sealed candidate full parameters/overrides drift")
    records = {r["summary"]["candidate_id"]: r for r in audit["development"]}
    records["C12"] = evidence["calibration"]
    reservations = audit["candidates"]
    if len(reservations) != 12 or [r["candidate_id"] for r in reservations] != [f"C{i:02d}" for i in range(1, 13)]:
        raise ValueError("v4 exclusive twelve reservations required")
    for reservation in reservations:
        candidate_id = reservation["candidate_id"]
        configuration = reservation["configuration"]
        summary = records[candidate_id]["summary"]
        if (reservation["registration_digest"] != canonical_digest(registration)
                or reservation["configuration_digest"] != canonical_digest(configuration)
                or summary["candidate_digest"] != canonical_digest(reservation)
                or configuration["parameters"] != summary["parameters"]
                or configuration["sources"] != summary["source_digests"]
                or configuration["parameter_digest"] != summary["parameter_digest"]):
            raise ValueError("candidate ledger/actual source/parameter binding")
        if candidate_id == "C01":
            archived = base64.b64decode(registration["detector_source_b64"], validate=True)
            if (hashlib.sha256(archived).hexdigest() != summary["source_digests"]["seedance_tester/upscale.py"]
                    or summary["parameters"] != protocol["candidate_parameters"]["C01"]):
                raise ValueError("C01 reference differs from archived original source/parameters")
        if candidate_id != "C01":
            key = selected_id if candidate_id == "C12" else candidate_id
            expected_sources = frozen["source_digests"] if candidate_id == "C12" else seal["source_digests"]
            if summary["parameters"] != seal["parameters"][key] or summary["source_digests"] != expected_sources:
                raise ValueError("candidate changed after v4 source/parameter seal")
    if len(audit["outcomes"]) != 12:
        raise ValueError("missing complete candidate outcomes")
    for reservation, outcome in zip(reservations, audit["outcomes"]):
        candidate_id = reservation["candidate_id"]
        if (outcome.get("infrastructure_error") is not False
                or outcome["record_digest"] != canonical_digest(records[candidate_id])):
            raise ValueError("candidate outcome evidence digest drift")
    if (evidence["consumption"].get("experiment_id") != V4_EXPERIMENT_ID
            or evidence["consumption"].get("registration_digest") != canonical_digest(registration)):
        raise ValueError("v4 consumption registration mismatch")
    _v4_ledger_fingerprint(evidence)


def _v4_ledger_fingerprint(evidence: dict) -> tuple:
    """Re-read shared audit bytes on EVERY gate call, outside the evidence cache."""
    audit = evidence["audit"]
    root = Path(audit["ledger_directory"])
    repository = audit["registration"]["repository_identity"]
    if (not root.is_absolute() or root.name != repository or root.parent.name != ".seedance-upscale-audit"
            or not _sha256_string(repository) or root.is_symlink()):
        raise ValueError("invalid shared ledger location/identity")
    expected = {
        root.parent / "repository-identity.json": {"schema": "seedance-upscale-repository-identity-v1", "repository_identity": repository},
        root / ("experiment-" + V4_EXPERIMENT_ID + ".json"): audit["registration"],
        root / ("holdout-" + holdout_identity(evidence["protocol"]["manifests"]["validation"]) + ".json"): evidence["consumption"],
        root / ("development-" + V4_EXPERIMENT_ID) / "v4-candidate-seal.json": audit["candidate_seal"],
    }
    candidate_root = root / ("development-" + V4_EXPERIMENT_ID)
    if (candidate_root / "infrastructure-stop.json").exists():
        raise ValueError("infrastructure stop forbids activation")
    for record in audit["candidates"]:
        expected[candidate_root / f"candidate-{record['candidate']:02d}.json"] = record
    for index, record in enumerate(audit["outcomes"], 1):
        expected[candidate_root / f"outcome-{index:02d}.json"] = record
    if len(audit["outcomes"]) != 12:
        raise ValueError("missing candidate outcomes")
    fingerprints = []
    for path, record in expected.items():
        if path.is_symlink():
            raise ValueError("symlink audit record")
        raw = path.read_bytes()
        if _json_bytes(raw) != record:
            raise ValueError("shared ledger bytechain mismatch")
        fingerprints.append((str(path), hashlib.sha256(raw).hexdigest()))
    return tuple(fingerprints)


def verify_evidence(evidence: dict, algorithm_version: str, parameter_digest: str,
                    scope: str, production_digests: dict) -> dict:
    if not finite_tree(evidence):
        raise ValueError("invalid evidence nonfinite")
    protocol, frozen = evidence["protocol"], evidence["frozen"]
    version = release_version(protocol, algorithm_version)
    if evidence.get("schema") != "seedance-upscale-evidence-" + version:
        raise ValueError("invalid evidence schema")
    validate_protocol(protocol)
    if version == "v4":
        _verify_v4_audit(evidence)
    freeze_payload = {k: v for k, v in frozen.items() if k != "freeze_digest"}
    if frozen.get("freeze_digest") != canonical_digest(freeze_payload):
        raise ValueError("freeze digest mismatch")
    if (frozen["algorithm_version"] != algorithm_version or frozen["parameter_digest"] != parameter_digest
            or parameter_hash(frozen["parameters"]) != parameter_digest or frozen["scope"] != scope
            or frozen["protocol_digest"] != canonical_digest(protocol)):
        raise ValueError("algorithm/parameters/scope/protocol mismatch")
    required_sources = frozen["source_digests"] if version == "v4" else PRODUCTION_FILES
    for name in required_sources:
        if frozen["source_digests"].get(name) != production_digests.get(name):
            raise ValueError("production source drift: " + name)
    review = evidence["review"]
    if review.get("reviewed") is not True or not str(review.get("reviewer", "")).strip():
        raise ValueError("missing explicit review")
    for split in ("calibration", "validation"):
        record = evidence[split]
        summary, rows = record["summary"], record["rows"]
        manifest = protocol["manifests"][split]
        if version == "v4" and (summary.get("schema") != "seedance-upscale-summary-v4"
                                or summary.get("phase") != split or summary.get("infrastructure_error") is not False
                                or summary.get("unchanged_during_run") is not True
                                or summary.get("parameters") != frozen["parameters"]):
            raise ValueError("v4 complete phase/source/parameter audit required")
        stats = assess(rows, manifest, summary["engineering"], summary["environment"]["codec"])
        if not stats["passed"] or summary["statistics"] != stats:
            raise ValueError(split + " evidence fails recomputed criteria")
        if (summary["algorithm_version"] != algorithm_version or summary["parameter_digest"] != parameter_digest
                or summary["source_digests"] != frozen["source_digests"] or summary["scope"] != scope
                or summary["manifest_digest"] != canonical_digest(manifest)
                or summary["protocol_digest"] != canonical_digest(protocol)
                or summary["results_digest"] != canonical_digest(rows)
                or summary["environment"] != frozen["environment"]):
            raise ValueError(split + " summary binding drift")
        if review.get(split + "_digest") != canonical_digest(record):
            raise ValueError("review digest mismatch")
    if frozen["calibration_evidence_digest"] != canonical_digest(evidence["calibration"]):
        raise ValueError("calibration was not frozen")
    validation_summary = evidence["validation"]["summary"]
    consumption = evidence["consumption"]
    identity = holdout_identity(protocol["manifests"]["validation"])
    if (consumption.get("holdout_identity") != identity or consumption.get("attempt") != 1
            or consumption.get("state") != "consumed" or not consumption.get("repository_identity")
            or consumption.get("freeze_digest") != frozen["freeze_digest"]
            or validation_summary.get("consumption_digest") != canonical_digest(consumption)
            or validation_summary.get("freeze_digest") != frozen["freeze_digest"]):
        raise ValueError("unique holdout consumption binding mismatch")
    return {"status": "synthetic_validated", "automatic_decision_enabled": True, "scope": scope,
            "reason": "Reviewed, complete synthetic calibration and one holdout meet every preregistered criterion; not real-channel accuracy."}


def _json_bytes(raw: bytes) -> dict:
    def duplicate_keys(pairs):
        result = {}
        for k, v in pairs:
            if k in result:
                raise ValueError("duplicate JSON key")
            result[k] = v
        return result
    return json.loads(raw.decode("utf-8"), object_pairs_hook=duplicate_keys,
                      parse_constant=lambda _: (_ for _ in ()).throw(ValueError("nonfinite JSON")))


def runtime_environment() -> dict:
    """Fingerprint the loaded numerical/decoder stack at a video boundary.

    Do not cache this probe: ffprobe or its shared libraries may be replaced at
    the same path. Version output includes linked library versions; OpenCV build
    information also binds its video backend/FFmpeg versions. Missing probes are
    errors, not an environment wildcard. No fixture imports or network access.
    """
    import cv2
    import numpy as np
    from .analyzer import _find_ffprobe

    ffprobe = _find_ffprobe()
    if not ffprobe:
        raise RuntimeError("production ffprobe unavailable")
    proc = subprocess.run([ffprobe, "-version"], capture_output=True, check=True,
                          timeout=10, text=True, encoding="utf-8", errors="strict")
    version = proc.stdout.strip()
    build = cv2.getBuildInformation()
    if not version.startswith("ffprobe version ") or not build.strip():
        raise ValueError("incomplete decoder version information")
    return {"python": sys.version, "numpy": np.__version__, "opencv": cv2.__version__,
            "opencv_build_sha256": hashlib.sha256(build.encode("utf-8")).hexdigest(),
            "ffprobe": version}


@lru_cache(maxsize=1)
def _checked(receipt_raw: bytes, evidence_raw: bytes, algorithm_version: str,
             parameter_digest: str, scope: str, production_items: tuple, runtime_items: tuple,
             ledger_items: tuple = ()) -> dict:
    receipt, evidence = _json_bytes(receipt_raw), _json_bytes(evidence_raw)
    version = release_version(evidence["protocol"], algorithm_version)
    if (receipt.get("schema") != "seedance-upscale-activation-" + version
            or receipt.get("evidence_sha256") != hashlib.sha256(evidence_raw).hexdigest()
            or receipt.get("algorithm_version") != algorithm_version
            or receipt.get("parameter_digest") != parameter_digest or receipt.get("scope") != scope):
        raise ValueError("activation binding mismatch")
    if evidence["frozen"]["environment"].get("runtime") != dict(runtime_items):
        raise ValueError("production runtime environment drift")
    result = verify_evidence(evidence, algorithm_version, parameter_digest, scope, dict(production_items))
    if receipt.get("freeze_digest") != evidence["frozen"]["freeze_digest"]:
        raise ValueError("activation freeze mismatch")
    return result


@lru_cache(maxsize=1)
def _runtime_evidence_metadata(evidence_raw: bytes, algorithm_version: str) -> tuple:
    """Cache only immutable, bounded metadata; never expose a mutable JSON tree."""
    evidence = _json_bytes(evidence_raw)
    version = release_version(evidence["protocol"], algorithm_version)
    if version == "v3":
        return version, tuple(PRODUCTION_FILES), (), None
    audit = evidence["audit"]
    root = Path(audit["ledger_directory"])
    # First use checks full ledger semantics; thereafter immutable expected byte
    # hashes suffice. No parsed evidence dictionaries escape this private cache.
    fingerprints = _v4_ledger_fingerprint(evidence)
    stop_path = root / ("development-" + V4_EXPERIMENT_ID) / "infrastructure-stop.json"
    return version, tuple(sorted(evidence["frozen"]["source_digests"])), fingerprints, str(stop_path)


def _runtime_ledger_items(expected: tuple, stop_path: str | None) -> tuple:
    if stop_path is not None and Path(stop_path).exists():
        raise ValueError("infrastructure stop forbids activation")
    items = []
    for name, digest in expected:
        path = Path(name)
        if path.is_symlink() or path.parent.is_symlink():
            raise ValueError("symlink shared ledger record")
        raw = path.read_bytes()
        current_digest = hashlib.sha256(raw).hexdigest()
        if current_digest != digest:
            raise ValueError("live shared ledger drift")
        items.append((name, current_digest))
    return tuple(items)


def validation_state(algorithm_version: str, parameter_digest: str, scope: str) -> dict:
    """Call at video/result boundary, never per frame. Every failure closes gate.

    Cache key includes actual bytes, production source hashes and the current
    runtime fingerprint. Missing receipt/evidence returns before probing ffprobe.
    """
    closed = {"status": "uncalibrated", "automatic_decision_enabled": False, "scope": scope}
    try:
        receipt_raw = (PACKAGE / "upscale_activation.json").read_bytes()
        receipt = _json_bytes(receipt_raw)
        name = receipt.get("evidence_file", "")
        if not isinstance(name, str) or not name.startswith("upscale_evidence_") or not name.endswith(".json") or Path(name).name != name:
            raise ValueError("evidence must be adjacent versioned JSON")
        evidence_raw = (PACKAGE / name).read_bytes()
        version, names, expected_ledger, stop_path = _runtime_evidence_metadata(evidence_raw, algorithm_version)
        ledger = ()
        if version == "v4":
            ledger = _runtime_ledger_items(expected_ledger, stop_path)
            if not set(PRODUCTION_FILES) <= set(names):
                raise ValueError("missing production source fingerprints")
            for source in names:
                path = Path(source)
                if path.is_absolute() or ".." in path.parts or path.parts[0] not in ("seedance_tester", "_test"):
                    raise ValueError("invalid source fingerprint path")
            production = tuple((source, hashlib.sha256((PACKAGE.parent / source).read_bytes()).hexdigest()) for source in sorted(names))
        else:
            production = tuple((name, hashlib.sha256((PACKAGE / Path(name).name).read_bytes()).hexdigest())
                               for name in PRODUCTION_FILES)
        runtime = tuple(sorted(runtime_environment().items()))
        return dict(_checked(receipt_raw, evidence_raw, algorithm_version, parameter_digest, scope, production, runtime, ledger))
    except FileNotFoundError:
        return dict(closed, reason="No complete source-external validation receipt/evidence is installed.")
    except Exception as exc:
        return dict(closed, reason="Validation evidence rejected: " + type(exc).__name__)
