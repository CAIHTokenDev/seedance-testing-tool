"""Versioned offline registration, development, calibration and reviewed release.

V3 remains the default historical workflow. V4 fixes twelve named attempts to a
persistent experiment identity: failed/partial attempts consume their slots.
Shared repository audit records consume holdout CONTENT on start independently
of output/freeze/worktree names. This is an audit aid, not tamper-proof signing.
No evaluation command automatically publishes or activates the detector.
"""
from __future__ import annotations

import argparse
import base64
import hashlib
import json
import os
import platform
import secrets
import subprocess
import sys
import tempfile
import time
from contextlib import contextmanager, nullcontext
from contextvars import ContextVar
from pathlib import Path

import cv2
import numpy as np

from seedance_tester import upscale
from seedance_tester.analyzer import analyze_video
from seedance_tester.upscale_validation import (PRODUCTION_FILES, V4_EXPERIMENT_ID, assess, finite_tree,
                                                experiment_version, release_version, is_v4_manifest,
                                                holdout_identity, row_errors, runtime_environment,
                                                parameter_hash, analysis_projection, select_development_candidate,
                                                validate_protocol, verify_evidence, verify_final_source_transition)
from _test.upscale_fixtures import (ACCEPTANCE, build_manifest, canonical_digest, codec_info,
                                   fixture_module, load_protocol, render, write_video)

ROOT = Path(__file__).resolve().parents[1]
FILES = (*PRODUCTION_FILES, "seedance_tester/run.py", "seedance_tester/config.py",
         "seedance_tester/report.py", "_test/upscale_fixtures.py", "_test/calibrate_upscale.py",
         "_test/test_upscale.py", "_test/test_upscale_validation.py", "_test/upscale_protocol_v3.json",
         "_test/test_upscale_execution.py", "_test/test_capabilities.py", "_test/test_image_inputs.py",
         "_test/test_report.py")


def _write(path: Path, data) -> None:
    with path.open("x", encoding="utf-8") as handle:
        json.dump(data, handle, ensure_ascii=False, indent=2, sort_keys=True, allow_nan=False)
        handle.write("\n")
        handle.flush()
        os.fsync(handle.fileno())


def _load(path: Path):
    from seedance_tester.upscale_validation import _json_bytes
    return _json_bytes(path.read_bytes())


V4_FILES = ("_test/upscale_fixtures_v4.py", "_test/upscale_protocol_v4.json",
            "_test/test_upscale_protocol_v4.py", "_test/test_upscale_fixtures_v4.py",
            "_test/test_upscale_sampling.py")
V4_DETECTOR_FILES = ("_test/test_upscale_features_v4.py",)


def source_digests(experiment: str = "v3", *, reference: bool = False) -> dict:
    if experiment not in ("v3", "v4"):
        raise ValueError("unknown experiment")
    files = FILES if experiment == "v3" else (*FILES, *V4_FILES, *(V4_DETECTOR_FILES if not reference else ()))
    return {name: hashlib.sha256((ROOT / name).read_bytes()).hexdigest() for name in files}


def engineering_check(experiment: str = "v3", *, reference: bool = False) -> dict:
    command = [sys.executable, "-B", "-X", "utf8", "-m", "unittest",
               "_test.test_upscale", "_test.test_upscale_validation", "_test.test_upscale_execution",
               "_test.test_capabilities", "_test.test_image_inputs", "_test.test_report"]
    if experiment == "v4":
        command += ["_test.test_upscale_protocol_v4", "_test.test_upscale_fixtures_v4", "_test.test_upscale_sampling"]
        if not reference:
            command += ["_test.test_upscale_features_v4"]
    command += ["-v"]
    try:
        child_env = dict(os.environ, SEEDANCE_PDF_INTEGRATION="1")
        proc = subprocess.run(command, cwd=ROOT, capture_output=True, timeout=600, env=child_env,
                              text=True, encoding="utf-8", errors="replace")
        return {"passed": proc.returncode == 0, "returncode": proc.returncode, "command": command,
                "stdout": proc.stdout, "stderr": proc.stderr}
    except (OSError, subprocess.SubprocessError) as exc:
        return {"passed": False, "returncode": -1, "command": command, "error": type(exc).__name__}


def environment() -> dict:
    return {"python": sys.version, "executable": sys.executable, "platform": platform.platform(),
            "numpy": np.__version__, "opencv": cv2.__version__, "codec": codec_info(),
            "runtime": runtime_environment()}


def repository_audit() -> tuple[Path, str]:
    """Use a persistent common-dir identity WITHOUT writing inside .git.

    An absent identity beside any old audit data requires explicit migration;
    never create a new namespace that would reset candidate/holdout consumption.
    The strict two-field identity may adopt the existing 64-hex legacy directory
    name during that review. Its separate migration audit must not replace data.
    """
    # Git 2.20 prints unknown --path-format literally instead of rejecting it.
    # Resolve the supported command's relative output against its explicit cwd.
    proc = subprocess.run(["git", "rev-parse", "--git-common-dir"],
                          cwd=ROOT, capture_output=True, text=True, encoding="utf-8", check=True)
    lines = proc.stdout.strip().splitlines()
    if len(lines) != 1 or not lines[0].strip() or lines[0].startswith("--"):
        raise RuntimeError("git common directory is unavailable")
    common = Path(lines[0])
    if not common.is_absolute():
        common = ROOT / common
    if not common.is_dir():
        raise RuntimeError("git common directory is unavailable")
    common = common.resolve()
    audit = common.parent / ".seedance-upscale-audit"
    audit.mkdir(parents=True, exist_ok=True)
    identity_path = audit / "repository-identity.json"
    schema = "seedance-upscale-repository-identity-v1"
    if not identity_path.exists():
        if any(audit.iterdir()):
            raise RuntimeError("Existing audit data without persistent identity: explicit migration required")
        try:
            _write(identity_path, {"schema": schema, "repository_identity": secrets.token_hex(32)})
        except FileExistsError:
            pass  # Another creator won; only its complete, valid identity is usable.
    if identity_path.is_symlink() or not identity_path.is_file():
        raise ValueError("repository identity must be a regular JSON file")
    record = _load(identity_path)
    if not isinstance(record, dict) or set(record) != {"schema", "repository_identity"} or record["schema"] != schema:
        raise ValueError("invalid repository identity schema")
    identity = record["repository_identity"]
    if not isinstance(identity, str) or len(identity) != 64 or any(c not in "0123456789abcdef" for c in identity):
        raise ValueError("invalid repository identity value")
    # A mistaken migration/new ID must not silently ignore any existing ledger.
    if any(p.is_dir() and p.name != identity for p in audit.iterdir()):
        raise RuntimeError("Repository identity conflicts with existing audit namespace")
    return audit / identity, identity


def consume_holdout(manifest: dict, frozen: dict, output: Path, *, _ledger_root=None,
                    _repository_identity=None) -> dict:
    root, repository = repository_audit() if _ledger_root is None else (Path(_ledger_root), _repository_identity or "unit-test-only")
    root.mkdir(parents=True, exist_ok=True)
    identity = holdout_identity(manifest)
    version = "v4" if is_v4_manifest(manifest) else "v3"
    record = {"schema": "seedance-upscale-consumption-" + version, "holdout_identity": identity,
              "repository_identity": repository, "state": "consumed", "attempt": 1,
              "freeze_digest": frozen["freeze_digest"], "output": str(output.resolve()),
              "pid": os.getpid(), "started_ns": time.time_ns()}
    if version == "v4":
        record["experiment_id"] = V4_EXPERIMENT_ID
        record["registration_digest"] = frozen["registration_digest"]
    # Atomic O_EXCL through open('x'); marker remains even if everything else fails.
    _write(root / ("holdout-" + identity + ".json"), record)
    return record


def _v4_root(root: Path) -> Path:
    # The literal identity, NEVER the protocol digest/output/worktree/alias, owns
    # the budget. A different protocol can only be rejected, not get fresh slots.
    return root / ("development-" + V4_EXPERIMENT_ID)


def _registration(root: Path, protocol: dict, *, check_sources: bool = True) -> dict:
    validate_protocol(protocol)
    record = _load(root / ("experiment-" + V4_EXPERIMENT_ID + ".json"))
    if (record["experiment_id"] != V4_EXPERIMENT_ID or record["protocol"] != protocol
            or record["protocol_digest"] != canonical_digest(protocol)
            or record["holdout_identity"] != holdout_identity(protocol["manifests"]["validation"])):
        raise ValueError("fixed v4 registration changed; aliases/digests cannot reset budget")
    if check_sources:
        current = source_digests("v4", reference=True)
        if any(current.get(k) != v for k, v in record["generator_sources"].items()):
            raise ValueError("registered generator/transport/protocol source drift")
    return record


def register_experiment(protocol: dict, output: Path, *, _ledger_root=None,
                        _repository_identity=None) -> dict:
    """Exclusive metadata-only registration. No renderer, codec or runtime probe."""
    if experiment_version(protocol) != "v4":
        raise ValueError("register is only valid for v4")
    validate_protocol(protocol)
    if (upscale.ALGORITHM_VERSION != "interpolation-periodicity-v3"
            or dict(upscale.PARAMETERS) != protocol["candidate_parameters"]["C01"]):
        raise ValueError("register before detector replacement, using the exact preregistered C01 v3 defaults")
    if output.exists() or not output.parent.is_dir():
        raise FileExistsError("registration output must be new")
    root, repository = repository_audit() if _ledger_root is None else (Path(_ledger_root), _repository_identity or "unit-test-only")
    root.mkdir(parents=True, exist_ok=True)
    sources = source_digests("v4", reference=True)
    names = ("_test/upscale_fixtures.py", "_test/upscale_fixtures_v4.py",
             "_test/upscale_protocol_v3.json", "_test/upscale_protocol_v4.json")
    record = {"schema": "seedance-upscale-registration-v4", "experiment_id": V4_EXPERIMENT_ID,
              "repository_identity": repository, "protocol": protocol, "protocol_digest": canonical_digest(protocol),
              "holdout_identity": holdout_identity(protocol["manifests"]["validation"]),
              "generator_sources": {name: sources[name] for name in names},
              "registration_source_digests": sources,
              "detector_source_b64": base64.b64encode((ROOT / "seedance_tester/upscale.py").read_bytes()).decode("ascii"),
              "started_ns": time.time_ns()}
    _write(root / ("experiment-" + V4_EXPERIMENT_ID + ".json"), record)
    output.mkdir(exist_ok=False)
    _write(output / "registration.json", record)
    return record


def reserve_candidate(protocol: dict, configuration: dict, *, _ledger_root=None) -> dict:
    root, _ = repository_audit() if _ledger_root is None else (Path(_ledger_root), "test")
    if (protocol.get("schema") == "seedance-upscale-protocol-v4" or "experiment_id" in protocol
            or configuration.get("candidate_id", "").startswith("C")):
        if experiment_version(protocol) != "v4":
            raise ValueError("v4 cannot be aliased to another protocol budget")
        registration = _registration(root, protocol)
        candidate_id = configuration.get("candidate_id")
        table = {c["candidate_id"]: c for c in protocol["candidate_table"]}
        if candidate_id not in table or configuration.get("overrides") != table[candidate_id]["overrides"]:
            raise ValueError("candidate is not in fixed registered table")
        parameter_id = configuration.get("selected_candidate_id") if candidate_id == "C12" else candidate_id
        if (parameter_id not in protocol["candidate_parameters"]
                or configuration.get("parameters") != protocol["candidate_parameters"][parameter_id]
                or configuration.get("parameter_digest") != parameter_hash(configuration["parameters"])
                or configuration.get("sources") != source_digests("v4", reference=candidate_id == "C01")):
            raise ValueError("reservation requires exact registered full parameters and current source fingerprints")
        number = int(candidate_id[1:])
        candidate_root = _v4_root(root)
        candidate_root.mkdir(parents=True, exist_ok=True)
        if (candidate_root / f"candidate-{number:02d}.json").exists():
            raise FileExistsError("candidate slot already consumed")
        if (candidate_root / "infrastructure-stop.json").exists():
            raise RuntimeError("infrastructure failure paused experiment; do not spend another slot")
        for previous in range(1, number):
            outcome = _load(candidate_root / f"outcome-{previous:02d}.json")
            if outcome.get("infrastructure_error"):
                raise RuntimeError("prior infrastructure failure stops subsequent candidates")
        if candidate_id == "C12":
            selected = select_candidate(_development_records(root, protocol), protocol)
            if (parameter_id != selected["summary"]["candidate_id"]
                    or configuration.get("selected_candidate_digest") != canonical_digest(selected)):
                raise ValueError("C12 reservation must bind recomputed fixed selection")
        record = {"candidate": number, "candidate_id": candidate_id, "experiment_id": V4_EXPERIMENT_ID,
                  "registration_digest": canonical_digest(registration), "configuration": configuration,
                  "configuration_digest": canonical_digest(configuration), "started_ns": time.time_ns()}
        _write(candidate_root / f"candidate-{number:02d}.json", record)
        return record
    root = root / ("development-" + canonical_digest(protocol))
    root.mkdir(parents=True, exist_ok=True)
    for number in range(1, protocol["max_candidate_configurations"] + 1):
        record = {"candidate": number, "configuration": configuration,
                  "configuration_digest": canonical_digest(configuration), "started_ns": time.time_ns()}
        try:
            _write(root / f"candidate-{number:02d}.json", record)
            return record
        except FileExistsError:
            continue
    raise RuntimeError("Preregistered 12-candidate development budget exhausted")


def summarize_sources(rows: list[dict]) -> list[dict]:
    sources = {}
    for row in rows:
        source = sources.setdefault(row["source_id"], {
            "source_id": row["source_id"], "family": row["family"], "positive": row["positive"],
            "variants": 0, "detected": 0, "abstained": 0, "missing": 0,
            "false_positive_source": False, "seconds": 0.0, "detected_case_ids": [],
        })
        source["variants"] += 1
        source["missing"] += int(row.get("missing", False))
        source["detected"] += int(row.get("detected", False))
        source["abstained"] += int(not row.get("detected", False) and not row.get("missing", False))
        source["seconds"] += row["seconds"]
        if row.get("detected"):
            source["detected_case_ids"].append(row["case_id"])
            source["false_positive_source"] = not row["positive"]
    for source in sources.values():
        source["seconds"] = round(source["seconds"], 3)
    return [sources[key] for key in sorted(sources)]


def _safe_json(value):
    # JSON has no NaN/Inf. Preserve their exact location as diagnostic text and
    # mark the entire case failed, never silently convert to a successful null.
    if isinstance(value, float) and not np.isfinite(value):
        return {"invalid_nonfinite": repr(value)}
    if isinstance(value, dict):
        return {k: _safe_json(v) for k, v in value.items()}
    if isinstance(value, (tuple, list)):
        return [_safe_json(v) for v in value]
    return value


_V4_EVALUATION = ContextVar("registered_v4_evaluation", default=None)


@contextmanager
def _evaluation_authority(root: Path, protocol: dict, manifest: dict, candidate: dict | None,
                          consumption: dict | None, frozen: dict | None):
    registration = _registration(root, protocol)
    if candidate:
        candidate_id = candidate["candidate_id"]
        sources = source_digests("v4", reference=candidate_id == "C01")
        if sources != candidate["configuration"]["sources"]:
            raise ValueError("source drift after candidate reservation")
        if candidate_id == "C01":
            if sources["seedance_tester/upscale.py"] != registration["registration_source_digests"]["seedance_tester/upscale.py"]:
                raise ValueError("C01 reference source drift")
        else:
            seal = _load(_v4_root(root) / "v4-candidate-seal.json")
            if candidate_id == "C12":
                encoded = base64.b64encode((ROOT / "seedance_tester/upscale.py").read_bytes()).decode("ascii")
                verify_final_source_transition(seal, sources, encoded, candidate["configuration"]["selected_candidate_id"])
            elif sources != seal["source_digests"]:
                raise ValueError("development source differs from sealed v4 source")
        path = _v4_root(root) / f"candidate-{candidate['candidate']:02d}.json"
        record = candidate
        parameters = candidate["configuration"]["parameters"]
        expected = protocol["manifests"]["calibration"] if candidate["candidate_id"] == "C12" else protocol["development"]
    else:
        path = root / ("holdout-" + holdout_identity(manifest) + ".json")
        record = consumption
        parameters = frozen["parameters"]
        expected = protocol["manifests"]["validation"]
    if _load(path) != record or parameters != upscale.PARAMETERS or manifest != expected:
        raise ValueError("unreserved v4 evaluation or parameter/manifest override")
    token = _V4_EVALUATION.set((canonical_digest(manifest), upscale.parameter_digest()))
    try:
        yield
    finally:
        _V4_EVALUATION.reset(token)


def evaluate(manifest: dict, output: Path, *, experiment: str = "v3", reference: bool = False) -> list[dict]:
    if experiment == "v4" and _V4_EVALUATION.get() != (canonical_digest(manifest), upscale.parameter_digest()):
        raise ValueError("v4 evaluation requires an exclusive registered execution context")
    if experiment not in ("v3", "v4") or (is_v4_manifest(manifest) and experiment != "v4"):
        raise ValueError("explicit matching experiment required")
    rows = []
    renderer = render if experiment == "v3" else fixture_module(experiment).render
    stop_reason = None
    prefixes = {}
    if experiment == "v4":
        (output / "diagnostics").mkdir(exist_ok=False)
    with (output / "results.jsonl").open("x", encoding="utf-8") as log:
        for i, case in enumerate(manifest["cases"]):
            start = time.perf_counter()
            row = dict(case)
            try:
                frames = renderer(case, defer_h264=True)
                prefix = [hashlib.sha256(frame.tobytes()).hexdigest() for frame in frames[:4]]
                if experiment == "v4":
                    pair = (case["source_id"], case["kernel"], case["scale"], case["transform"])
                    if pair in prefixes and prefixes[pair] != prefix:
                        raise RuntimeError("paired preencode prefix mismatch")
                    prefixes[pair] = prefix
                with tempfile.TemporaryDirectory(prefix="video-", dir=output) as temporary:
                    video = Path(temporary) / "sample.mkv"
                    transport = write_video(frames, video, case["transform"])
                    if experiment == "v4":
                        transport["preencode_prefix_sha256"] = prefix
                    result = analyze_video(str(video), detect_upscale=True)
                analysis = result.get("upscale_risk")
                if not isinstance(analysis, dict):
                    raise RuntimeError("production analyzer omitted upscale diagnostics")
                if experiment == "v4":
                    if not finite_tree(analysis):
                        row.update(missing=True, error="nonfinite_production_result")
                    if not isinstance(analysis.get("diagnostics"), dict):
                        raise RuntimeError("production detector omitted complete diagnostics")
                    detail_path = output / "diagnostics" / (case["case_id"] + ".json")
                    # Preserve the COMPLETE original analysis outside the bounded
                    # release payload, including explicit nonfinite failure text.
                    _write(detail_path, _safe_json(analysis))
                    analysis = analysis_projection(analysis)
                    row["diagnostic_artifact"] = {"relative_path": "diagnostics/" + case["case_id"] + ".json",
                                                   "sha256": hashlib.sha256(detail_path.read_bytes()).hexdigest()}
                row.update({"detected": analysis.get("evidence_eligible"), "analysis": analysis,
                            "quality_frames": result.get("quality", {}).get("n_frames"),
                            "transport": transport, "missing": False,
                            "seconds": round(time.perf_counter() - start, 4)})
                errors = row_errors(row, case, experiment=experiment, reference=reference)
                if not finite_tree(result):
                    errors.append("nonfinite_production_result")
                if errors:
                    row.update(missing=True, error=";".join(sorted(set(errors))))
            except (Exception, KeyboardInterrupt) as exc:
                if isinstance(exc, KeyboardInterrupt) and experiment == "v3":
                    raise  # preserve legacy interrupt behavior
                row.update({"detected": False, "missing": True, "error": f"{type(exc).__name__}: {exc}"})
            row["seconds"] = round(time.perf_counter() - start, 4)
            row = _safe_json(row)
            log.write(json.dumps(row, ensure_ascii=False, sort_keys=True, allow_nan=False) + "\n")
            log.flush()
            rows.append(row)
            if experiment == "v4" and (row.get("missing") or row.get("error")
                                        or (not reference and not case["positive"] and row.get("detected"))):
                stop_reason = "engineering_or_measurement_error" if row.get("missing") or row.get("error") else "false_positive"
                break
            if (i + 1) % 25 == 0 or i + 1 == len(manifest["cases"]):
                print(f"{manifest['split']}: {i+1}/{len(manifest['cases'])} cases", flush=True)
        os.fsync(log.fileno())
    if experiment == "v4":
        _write(output / "diagnostics_index.json", {r["case_id"]: r["diagnostic_artifact"] for r in rows if "diagnostic_artifact" in r})
        _write(output / "execution.json", {"expected_cases": len(manifest["cases"]),
               "executed_case_ids": [r["case_id"] for r in rows], "remaining_cases": len(manifest["cases"]) - len(rows),
               "stop_reason": stop_reason, "complete": len(rows) == len(manifest["cases"])})
    return rows


def _verify_diagnostic_artifacts(directory: Path, rows: list[dict]) -> None:
    expected = {}
    seen_ids = set()
    for row in rows:
        identity = row.get("case_id")
        if (not isinstance(identity, str) or len(identity) != 64 or any(c not in "0123456789abcdef" for c in identity)
                or identity in seen_ids):
            raise ValueError("duplicate/invalid diagnostic case identity")
        seen_ids.add(identity)
        artifact = row.get("diagnostic_artifact")
        if artifact is None:
            if row.get("missing") is False and not row.get("error"):
                raise ValueError("successful case has missing diagnostic sidecar")
            continue
        if (not isinstance(artifact, dict) or set(artifact) != {"relative_path", "sha256"}
                or artifact["relative_path"] != "diagnostics/" + identity + ".json"):
            raise ValueError("diagnostic sidecar path must exactly match case identity")
        path = directory / artifact["relative_path"]
        if path.is_symlink() or not path.is_file():
            raise ValueError("missing or symlink diagnostic artifact")
        raw = path.read_bytes()
        if hashlib.sha256(raw).hexdigest() != artifact["sha256"]:
            raise ValueError("diagnostic sidecar byte digest mismatch")
        from seedance_tester.upscale_validation import _json_bytes
        full_analysis = _json_bytes(raw)
        if not isinstance(full_analysis, dict) or not finite_tree(full_analysis):
            raise ValueError("malformed/nonfinite complete analysis sidecar")
        if analysis_projection(full_analysis) != row.get("analysis"):
            raise ValueError("compact analysis differs from complete original sidecar")
        expected[identity] = artifact
    detail_directory = directory / "diagnostics"
    if detail_directory.is_symlink():
        raise ValueError("symlink diagnostic directory")
    actual = {p.name for p in detail_directory.iterdir()} if detail_directory.is_dir() else set()
    if actual != {identity + ".json" for identity in expected}:
        raise ValueError("missing/extra diagnostic sidecar")
    if _load(directory / "diagnostics_index.json") != expected:
        raise ValueError("diagnostic sidecar index mismatch")


def _record(directory: Path) -> dict:
    summary = _load(directory / "summary.json")
    # Strict JSONL: duplicate keys/nonfinite data also fail publication.
    from seedance_tester.upscale_validation import _json_bytes
    rows = [_json_bytes(line) for line in (directory / "results.jsonl").read_bytes().splitlines() if line.strip()]
    for name, digest in summary["artifact_sha256"].items():
        if Path(name).name != name or hashlib.sha256((directory / name).read_bytes()).hexdigest() != digest:
            raise ValueError("audit artifact mismatch: " + name)
    if summary.get("schema") == "seedance-upscale-summary-v4":
        if "diagnostics_index.json" not in summary["artifact_sha256"]:
            raise ValueError("missing diagnostic index byte binding")
        _verify_diagnostic_artifacts(directory, rows)
    return {"summary": summary, "rows": rows}


def _verify_frozen(frozen: dict, protocol: dict, env: dict) -> dict:
    version = release_version(protocol, upscale.ALGORITHM_VERSION)
    if version == "v4" and (frozen.get("schema") != "seedance-upscale-freeze-v4"
                             or frozen.get("candidate_id") != "C12"):
        raise ValueError("only complete v4 C12 calibration may freeze")
    payload = {k: v for k, v in frozen.items() if k != "freeze_digest"}
    if canonical_digest(payload) != frozen.get("freeze_digest"):
        raise ValueError("frozen checksum mismatch")
    if (frozen["source_digests"] != source_digests(version) or frozen["parameter_digest"] != upscale.parameter_digest()
            or frozen["algorithm_version"] != upscale.ALGORITHM_VERSION or frozen["parameters"] != upscale.PARAMETERS
            or frozen["scope"] != upscale.SCOPE or frozen["protocol_digest"] != canonical_digest(protocol)
            or frozen["environment"] != env):
        raise ValueError("frozen code/parameters/protocol/environment drift")
    record = _record(Path(frozen["calibration_directory"]))
    summary = record["summary"]
    if version == "v4" and (summary.get("phase") != "calibration" or summary.get("candidate_id") != "C12"
                            or summary.get("infrastructure_error") is not False or summary.get("unchanged_during_run") is not True
                            or summary.get("source_digests") != frozen["source_digests"]
                            or summary.get("parameters") != frozen["parameters"]
                            or summary.get("registration_digest") != frozen["registration_digest"]):
        raise ValueError("v4 calibration/final-source audit mismatch")
    stats = assess(record["rows"], protocol["manifests"]["calibration"], summary["engineering"], env["codec"])
    if (not stats["passed"] or stats != summary["statistics"]
            or canonical_digest(record) != frozen["calibration_evidence_digest"]):
        raise ValueError("calibration did not pass actual recomputed criteria")
    return record


def run(phase: str, output: Path, freeze_path: Path | None = None, *, experiment: str = "v3",
        candidate_id: str | None = None) -> dict:
    if experiment == "v4":
        return _run_v4(phase, output, freeze_path, candidate_id)
    if experiment != "v3" or candidate_id is not None:
        raise ValueError("v3 does not support v4 candidate selectors")
    if phase not in ("calibration", "validation"):
        raise ValueError(phase)
    if Path.cwd().resolve() != ROOT or not Path(upscale.__file__).resolve().is_relative_to(ROOT):
        raise RuntimeError("Run from this checkout root with its own detector import")
    if output.exists() or not output.parent.is_dir():
        raise FileExistsError("Output must be a new directory with an existing parent")
    protocol = load_protocol()
    validate_protocol(protocol)
    release_version(protocol, upscale.ALGORITHM_VERSION)
    manifest = protocol["manifests"][phase]
    env, before = environment(), source_digests()
    frozen, consumption, candidate = None, None, None
    if phase == "validation":
        if freeze_path is None:
            raise ValueError("validation requires --freeze from passing calibration")
        frozen = _load(freeze_path)
        _verify_frozen(frozen, protocol, env)  # failed cal cannot consume holdout
        consumption = consume_holdout(manifest, frozen, output)
    else:
        candidate = reserve_candidate(protocol, {"sources": before, "parameters": upscale.PARAMETERS,
                                                  "parameter_digest": upscale.parameter_digest()})
    output.mkdir(exist_ok=False)
    _write(output / "manifest.json", manifest)
    if consumption:
        _write(output / "consumption.json", consumption)
    if candidate:
        _write(output / "candidate.json", candidate)
    engineering = engineering_check()
    _write(output / "engineering.json", engineering)
    start = time.perf_counter()
    # Engineering/codec failures are hard failures with missing coverage; do not
    # waste compute or let diagnostics pretend an incomplete run passed.
    if engineering["passed"] and env["codec"].get("available"):
        rows = evaluate(manifest, output)
    else:
        rows = []
        with (output / "results.jsonl").open("x", encoding="utf-8"):
            pass
    statistics = assess(rows, manifest, engineering, env["codec"])
    if source_digests() != before or environment() != env:
        statistics["checks"]["unchanged_during_run"] = False
        statistics["passed"] = False
    _write(output / "source_summary.json", summarize_sources(rows))
    artifact_names = ["manifest.json", "results.jsonl", "source_summary.json", "engineering.json"]
    if consumption:
        artifact_names.append("consumption.json")
    if candidate:
        artifact_names.append("candidate.json")
    summary = {"schema": "seedance-upscale-summary-v3", "phase": phase,
               "algorithm_version": upscale.ALGORITHM_VERSION, "parameter_digest": upscale.parameter_digest(),
               "source_digests": before, "manifest_digest": canonical_digest(manifest),
               "protocol_digest": canonical_digest(protocol), "results_digest": canonical_digest(rows),
               "statistics": statistics, "scope": upscale.SCOPE, "environment": env,
               "engineering": engineering, "seconds": round(time.perf_counter() - start, 3),
               "artifact_sha256": {n: hashlib.sha256((output / n).read_bytes()).hexdigest() for n in artifact_names},
               "automatic_decision_enabled": False, "deployment_settings_modified": False,
               "warning": "Synthetic scope only; no native proof or real-channel accuracy."}
    if consumption:
        summary.update(consumption_digest=canonical_digest(consumption), freeze_digest=frozen["freeze_digest"])
    _write(output / "summary.json", summary)
    if phase == "calibration" and statistics["passed"]:
        frozen = {"schema": "seedance-upscale-freeze-v3", "algorithm_version": upscale.ALGORITHM_VERSION,
                  "parameter_digest": upscale.parameter_digest(), "parameters": upscale.PARAMETERS,
                  "source_digests": before, "protocol_digest": canonical_digest(protocol), "environment": env,
                  "calibration_evidence_digest": canonical_digest({"summary": summary, "rows": rows}),
                  "calibration_directory": str(output.resolve()), "scope": upscale.SCOPE,
                  "holdout_identity": holdout_identity(protocol["manifests"]["validation"])}
        frozen["freeze_digest"] = canonical_digest(frozen)
        _write(output / "frozen.json", frozen)
    print(json.dumps({"summary": str((output / 'summary.json').resolve()),
                      "phase_passed": statistics["passed"], "seconds": summary["seconds"],
                      "frozen": phase == "calibration" and statistics["passed"],
                      "automatic_decision_enabled": False}, ensure_ascii=False), flush=True)
    return summary


def _candidate_parameters(protocol: dict) -> dict:
    if upscale.ALGORITHM_VERSION != "interpolation-periodicity-v4":
        raise ValueError("v4 candidate requires v4 detector, not a reference")
    base = upscale.candidate_parameters("C02")
    table = {}
    for row in protocol["candidate_table"][1:11]:
        parameters = upscale.candidate_parameters(row["candidate_id"])
        if (parameters != dict(base, **row["overrides"])
                or parameters != protocol["candidate_parameters"][row["candidate_id"]]):
            raise ValueError("detector candidate differs from preregistered full parameters")
        table[row["candidate_id"]] = parameters
    return table


def _seal_candidates(root: Path, protocol: dict, sources: dict, table: dict, candidate_id: str) -> dict:
    path = _v4_root(root) / "v4-candidate-seal.json"
    seal = {"source_digests": sources, "parameters": table,
            "detector_source_b64": base64.b64encode((ROOT / "seedance_tester/upscale.py").read_bytes()).decode("ascii"),
            "protocol_digest": canonical_digest(protocol), "experiment_id": V4_EXPERIMENT_ID}
    if candidate_id == "C02" and not path.exists():
        _write(path, seal)
    if _load(path) != seal:
        raise ValueError("v4 sealed candidate source/parameter table changed")
    return seal


def select_candidate(records: list[dict], protocol: dict) -> dict:
    """Shared pure recomputation is also used by the production receipt verifier."""
    return select_development_candidate(records, protocol)


def _development_records(root: Path, protocol: dict) -> list[dict]:
    records = []
    for number in range(1, 12):
        outcome = _load(_v4_root(root) / f"outcome-{number:02d}.json")
        record = _record(Path(outcome["output"]))
        reservation = _load(_v4_root(root) / f"candidate-{number:02d}.json")
        if (outcome["record_digest"] != canonical_digest(record)
                or record["summary"]["candidate_digest"] != canonical_digest(reservation)):
            raise ValueError("development ledger/evidence binding drift")
        records.append(record)
    return records


def _run_v4(phase: str, output: Path, freeze_path: Path | None, candidate_id: str | None) -> dict:
    if phase not in ("register", "development", "calibration", "validation"):
        raise ValueError(phase)
    if Path.cwd().resolve() != ROOT or not Path(upscale.__file__).resolve().is_relative_to(ROOT):
        raise RuntimeError("Run from this checkout root with its own detector import")
    protocol = load_protocol("v4")
    validate_protocol(protocol)
    if phase == "register":
        if candidate_id or freeze_path:
            raise ValueError("register takes no candidate/freeze")
        return register_experiment(protocol, output)
    if output.exists() or not output.parent.is_dir():
        raise FileExistsError("output must be new with existing parent")
    root, repository = repository_audit()
    registration = _registration(root, protocol)
    candidate = consumption = frozen = selected = None
    reference = candidate_id == "C01"
    env = environment()
    before = source_digests("v4", reference=reference)
    if phase == "development":
        if freeze_path or candidate_id not in {f"C{i:02d}" for i in range(1, 12)}:
            raise ValueError("development requires one registered C01..C11 and cannot freeze")
        manifest = protocol["development"]
        if reference:
            if upscale.ALGORITHM_VERSION != "interpolation-periodicity-v3":
                raise ValueError("C01 must run original v3 detector before replacement")
            if (before["seedance_tester/upscale.py"] != registration["registration_source_digests"]["seedance_tester/upscale.py"]
                    or dict(upscale.PARAMETERS) != protocol["candidate_parameters"]["C01"]):
                raise ValueError("C01 detector/parameters differ from preregistration")
            parameter_table = None
            parameter_context = nullcontext()
        else:
            parameter_table = _candidate_parameters(protocol)
            parameter_context = upscale.configured_candidate(candidate_id)
    elif phase == "calibration":
        if candidate_id != "C12" or freeze_path:
            raise ValueError("v4 full calibration is exclusively C12")
        selected = select_candidate(_development_records(root, protocol), protocol)
        selected_id = selected["summary"]["candidate_id"]
        parameter_table = _candidate_parameters(protocol)
        seal = _load(_v4_root(root) / "v4-candidate-seal.json")
        final_detector_b64 = base64.b64encode((ROOT / "seedance_tester/upscale.py").read_bytes()).decode("ascii")
        verify_final_source_transition(seal, before, final_detector_b64, selected_id)
        if (selected["summary"]["parameters"] != parameter_table[selected_id]
                or dict(upscale.PARAMETERS) != parameter_table[selected_id]
                or getattr(upscale, "DEFAULT_CANDIDATE_ID", None) != selected_id):
            raise ValueError("C12 production defaults must equal selected complete candidate")
        parameter_context = nullcontext()
        manifest = protocol["manifests"]["calibration"]
    else:
        if candidate_id or freeze_path is None:
            raise ValueError("validation requires freeze, no candidate override")
        frozen = _load(freeze_path)
        parameter_table = _candidate_parameters(protocol)
        parameter_context = nullcontext()
        manifest = protocol["manifests"]["validation"]
    with parameter_context:
        if not reference and upscale.PARAMETERS != parameter_table[candidate_id if phase == "development" else selected_id if phase == "calibration" else frozen["selected_candidate_id"]]:
            raise ValueError("effective detector parameters differ from selected table")
        if phase == "validation":
            _verify_frozen(frozen, protocol, env)
            records = _development_records(root, protocol)
            if frozen["selected_candidate_digest"] != canonical_digest(select_candidate(records, protocol)):
                raise ValueError("frozen selection differs from recomputed screening")
            if frozen["registration_digest"] != canonical_digest(registration):
                raise ValueError("frozen registration drift")
            seal = _load(_v4_root(root) / "v4-candidate-seal.json")
            verify_final_source_transition(seal, before, frozen["detector_source_b64"], frozen["selected_candidate_id"])
            consumption = consume_holdout(manifest, frozen, output)
        else:
            row = next(c for c in protocol["candidate_table"] if c["candidate_id"] == candidate_id)
            configuration = {"candidate_id": candidate_id, "overrides": row["overrides"], "sources": before,
                             "parameters": dict(upscale.PARAMETERS), "parameter_digest": upscale.parameter_digest()}
            if selected:
                configuration["selected_candidate_id"] = selected_id
                configuration["selected_candidate_digest"] = canonical_digest(selected)
            candidate = reserve_candidate(protocol, configuration)
            if not reference and phase == "development":
                _seal_candidates(root, protocol, before, parameter_table, candidate_id)
        output.mkdir(exist_ok=False)
        _write(output / "manifest.json", manifest)
        _write(output / "registration.json", registration)
        if candidate:
            _write(output / "candidate.json", candidate)
        if consumption:
            _write(output / "consumption.json", consumption)
        engineering = engineering_check("v4", reference=reference)
        _write(output / "engineering.json", engineering)
        start = time.perf_counter()
        if engineering["passed"] and env["codec"].get("available"):
            access = fixture_module("v4").holdout_access(consumption) if consumption else nullcontext()
            with _evaluation_authority(root, protocol, manifest, candidate, consumption, frozen), access:
                rows = evaluate(manifest, output, experiment="v4", reference=reference)
        else:
            rows = []
            (output / "results.jsonl").touch(exist_ok=False)
            (output / "diagnostics").mkdir(exist_ok=False)
            _write(output / "diagnostics_index.json", {})
            _write(output / "execution.json", {"expected_cases": len(manifest["cases"]), "executed_case_ids": [],
                   "remaining_cases": len(manifest["cases"]), "complete": False, "stop_reason": "engineering_or_codec_failure"})
        statistics = assess(rows, manifest, engineering, env["codec"], reference=reference)
        unchanged = source_digests("v4", reference=reference) == before and environment() == env
        infrastructure_error = bool(statistics["errors"] or not engineering["passed"] or not env["codec"].get("available") or not unchanged)
        if not unchanged:
            # Kept outside assess's statistics so re-assessment cannot mask this
            # independent before/after audit failure during publication.
            infrastructure_error = True
        _write(output / "source_summary.json", summarize_sources(rows))
        names = ["manifest.json", "registration.json", "results.jsonl", "execution.json", "engineering.json", "source_summary.json", "diagnostics_index.json"]
        if candidate:
            names.append("candidate.json")
        if consumption:
            names.append("consumption.json")
        summary = {"schema": "seedance-upscale-summary-v4", "experiment_id": V4_EXPERIMENT_ID,
                   "phase": phase, "candidate_id": candidate_id, "algorithm_version": upscale.ALGORITHM_VERSION,
                   "parameters": dict(upscale.PARAMETERS), "parameter_digest": upscale.parameter_digest(),
                   "source_digests": before, "manifest_digest": canonical_digest(manifest),
                   "protocol_digest": canonical_digest(protocol), "results_digest": canonical_digest(rows),
                   "registration_digest": canonical_digest(registration), "statistics": statistics,
                   "scope": upscale.SCOPE, "environment": env, "engineering": engineering,
                   "seconds": round(time.perf_counter() - start, 4), "unchanged_during_run": unchanged,
                   "infrastructure_error": infrastructure_error, "automatic_decision_enabled": False,
                   "deployment_settings_modified": False,
                   "artifact_sha256": {n: hashlib.sha256((output / n).read_bytes()).hexdigest() for n in names}}
        if candidate:
            summary["candidate_digest"] = canonical_digest(candidate)
        if consumption:
            summary.update(consumption_digest=canonical_digest(consumption), freeze_digest=frozen["freeze_digest"])
        if selected:
            summary.update(selected_candidate_id=selected_id, selected_candidate_digest=canonical_digest(selected))
        _write(output / "summary.json", summary)
        if candidate:
            outcome = {"output": str(output.resolve()), "record_digest": canonical_digest({"summary": summary, "rows": rows}),
                       "infrastructure_error": infrastructure_error}
            _write(_v4_root(root) / f"outcome-{candidate['candidate']:02d}.json", outcome)
            if infrastructure_error:
                _write(_v4_root(root) / "infrastructure-stop.json", outcome)
        if phase == "calibration" and statistics["passed"] and not infrastructure_error:
            frozen = {"schema": "seedance-upscale-freeze-v4", "experiment_id": V4_EXPERIMENT_ID,
                      "candidate_id": "C12", "algorithm_version": upscale.ALGORITHM_VERSION,
                      "parameter_digest": upscale.parameter_digest(), "parameters": dict(upscale.PARAMETERS),
                      "source_digests": before, "protocol_digest": canonical_digest(protocol), "environment": env,
                      "registration_digest": canonical_digest(registration), "selected_candidate_id": selected_id,
                      "selected_candidate_digest": canonical_digest(selected),
                      "detector_source_b64": final_detector_b64,
                      "development_source_digests": seal["source_digests"],
                      "calibration_evidence_digest": canonical_digest({"summary": summary, "rows": rows}),
                      "calibration_directory": str(output.resolve()), "scope": upscale.SCOPE,
                      "holdout_identity": holdout_identity(protocol["manifests"]["validation"])}
            frozen["freeze_digest"] = canonical_digest(frozen)
            _write(output / "frozen.json", frozen)
        return summary


def publish(freeze_path: Path, validation_directory: Path, reviewer: str, *, experiment: str = "v3") -> dict:
    if experiment not in ("v3", "v4"):
        raise ValueError("unknown experiment")
    return _publish(freeze_path, validation_directory, reviewer, experiment=experiment)


def _publish(freeze_path: Path, validation_directory: Path, reviewer: str, *, experiment: str) -> dict:
    """Explicit reviewed publication ONLY; all real rows/artifacts are rechecked.

    Copies self-contained evidence into the package. It does not edit production
    Python sources, parameters, frozen files or historical evaluation output.
    """
    if not reviewer.strip():
        raise ValueError("publication needs an explicit reviewer identity")
    protocol = load_protocol(experiment)
    release_version(protocol, upscale.ALGORITHM_VERSION)
    frozen = _load(freeze_path)
    calibration = _verify_frozen(frozen, protocol, environment())
    validation = _record(validation_directory)
    consumption = _load(validation_directory / "consumption.json")
    ledger, repository = repository_audit()
    identity = holdout_identity(protocol["manifests"]["validation"])
    if consumption != _load(ledger / ("holdout-" + identity + ".json")) or consumption["repository_identity"] != repository:
        raise ValueError("shared unique holdout ledger mismatch")
    evidence = {"schema": "seedance-upscale-evidence-" + experiment, "protocol": protocol, "frozen": frozen,
                "calibration": calibration, "validation": validation, "consumption": consumption,
                "review": {"reviewed": True, "reviewer": reviewer,
                           "calibration_digest": canonical_digest(calibration),
                           "validation_digest": canonical_digest(validation)}}
    if experiment == "v4":
        candidate_root = _v4_root(ledger)
        evidence["audit"] = {"ledger_directory": str(ledger.resolve()), "registration": _registration(ledger, protocol),
                             "candidate_seal": _load(candidate_root / "v4-candidate-seal.json"),
                             "development": _development_records(ledger, protocol),
                             "candidates": [_load(candidate_root / f"candidate-{i:02d}.json") for i in range(1, 13)],
                             "outcomes": [_load(candidate_root / f"outcome-{i:02d}.json") for i in range(1, 13)]}
        from seedance_tester.upscale_validation import _v4_ledger_fingerprint
        _v4_ledger_fingerprint(evidence)
    digests = source_digests(experiment)
    state = verify_evidence(evidence, upscale.ALGORITHM_VERSION, upscale.parameter_digest(),
                            upscale.SCOPE, digests if experiment == "v4" else {k: digests[k] for k in PRODUCTION_FILES})
    package = ROOT / "seedance_tester"
    activation = package / "upscale_activation.json"
    if activation.exists():
        raise FileExistsError("activation already installed; never overwrite a release implicitly")
    name = "upscale_evidence_" + frozen["freeze_digest"][:20] + ".json"
    _write(package / name, evidence)
    receipt = {"schema": "seedance-upscale-activation-" + experiment, "algorithm_version": upscale.ALGORITHM_VERSION,
               "parameter_digest": upscale.parameter_digest(), "scope": upscale.SCOPE,
               "freeze_digest": frozen["freeze_digest"], "evidence_file": name,
               "evidence_sha256": hashlib.sha256((package / name).read_bytes()).hexdigest()}
    _write(activation, receipt)  # last, exclusively; incomplete publication stays closed
    return {"activation": str(activation), "state": state}


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--experiment", choices=("v3", "v4"), default="v3")
    parser.add_argument("--phase", choices=("register", "development", "calibration", "validation", "publish"), required=True)
    parser.add_argument("--candidate", choices=tuple(f"C{i:02d}" for i in range(1, 13)), help="fixed v4 candidate slot; no arbitrary overrides")
    parser.add_argument("--output", type=Path, help="new evaluation directory; not used for publish")
    parser.add_argument("--freeze", type=Path)
    parser.add_argument("--validation", type=Path, help="completed validation directory for publish")
    parser.add_argument("--reviewer", help="explicit reviewer identity for publish")
    args = parser.parse_args()
    if args.phase == "publish":
        if not args.freeze or not args.validation or not args.reviewer or args.output or args.candidate:
            parser.error("publish requires --freeze --validation --reviewer, without --output or --candidate")
        print(json.dumps(publish(args.freeze, args.validation, args.reviewer, experiment=args.experiment), ensure_ascii=False))
        return
    if args.output is None:
        parser.error("evaluation requires --output")
    summary = run(args.phase, args.output, args.freeze, experiment=args.experiment, candidate_id=args.candidate)
    if args.phase == "register":
        print(json.dumps({"experiment_id": summary["experiment_id"], "registered": True, "rendered_cases": 0}))
        return
    raise SystemExit(0 if summary["statistics"]["passed"] and not summary.get("infrastructure_error") else 1)


if __name__ == "__main__":
    main()
