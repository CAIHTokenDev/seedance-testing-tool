"""Immutable v4 native-canvas designs; metadata generation never renders sources.

Only engineering smoke seeds may be rendered before experiment registration.
The caller must consume the one-shot holdout in the shared audit ledger before
entering holdout_access; this module does not write or consume audit records.
"""
from __future__ import annotations

import copy
import hashlib
import json
import math
from contextlib import contextmanager
from contextvars import ContextVar
from functools import lru_cache
from pathlib import Path

import cv2
import numpy as np

from _test import upscale_fixtures as legacy

EXPERIMENT_ID = "upscale-v4-20260917"
FIXTURE_VERSION = "native-canvas-v4-mechanisms-20260917"
PROTOCOL_PATH = Path(__file__).with_name("upscale_protocol_v4.json")
SOURCE_FILES = ("_test/upscale_fixtures_v4.py", "_test/upscale_fixtures.py")
SHAPE = (512, 512)
CANVAS_SHAPE = (1024, 1024)
CROP_ORIGIN_XY = (224, 224)
RATIOS = (0.5, 0.25, 2 / 3, 0.4)
POSITIVE_FAMILIES = {
    "calibration": ("cal_grain_rectangles", "cal_rounded_layers", "spatial_ar_v4"),
    "validation": ("gray_scott_lattice_v4", "multiplicative_cascade_v4", "particle_deposition_v4"),
}
FAMILIES = {
    "calibration": POSITIVE_FAMILIES["calibration"] + ("cal_lattice", "sparse_impulse_lattice_v4"),
    "validation": POSITIVE_FAMILIES["validation"] + ("cut_project_quasiperiodic_v4", "periodic_variance_field_v4"),
}
ENCODING_TRANSFORMS = ("jpeg90", "jpeg85", "jpeg65", "jpeg45", "jpeg25", "h26420", "h26428", "h26440")
NONENCODING_TRANSFORMS = ("blur0.8", "blur1.6", "blur2.8", "denoise", "sharpen", "repeat", "near_repeat")
TRANSFORMS = tuple(legacy.TRANSFORMS)
ACCEPTANCE = dict(legacy.ACCEPTANCE)
# IDs of reused calibration mechanisms deliberately retain their historical names.
MECHANISMS = {
    "cal_grain_rectangles": {
        "lineage": "historical-calibration-grain-rectangles", "new_mechanism": False,
        "construction": "legacy._canvas(cal_grain_rectangles, seed, (1024,1024))",
        "grain": "PCG64 standard_normal float32", "base": 125, "grain_gain": 20,
        "gaussian_sigma": 1.1, "gaussian_gain": 22, "rectangles": 36,
        "rectangle_extent_xy": [35, 25], "rectangle_thickness": 2,
        "rectangle_intensity": [50, 205], "boundary": "OpenCV default reflect101; clipped rectangles",
    },
    "cal_rounded_layers": {
        "lineage": "historical-calibration-rounded-layers", "new_mechanism": False,
        "construction": "legacy._canvas(cal_rounded_layers, seed, (1024,1024))",
        "grain": "PCG64 standard_normal float32", "base": 120, "grain_gain": 16,
        "gaussian_sigma": 3, "normalized_gaussian_gain": 25, "circles": 24,
        "radius_integers": [3, 22], "circle_intensity": [50, 200], "circle_thickness": 2,
        "boundary": "OpenCV default reflect101; clipped circles",
    },
    "spatial_ar_v4": {
        "lineage": "spatially-varying-variance-causal-2d-ar-v4", "new_mechanism": True,
        "construction": "native independent innovations, causal x then y AR recurrences",
        "alpha_x": 0.72, "alpha_y": 0.61, "innovation": "PCG64 standard_normal float32",
        "variance_envelope": "0.35 + 0.9*exp(-((x-.27)^2+(y-.36)^2)/.07) + .65*x + .25*y",
        "base": 126, "gain": 33, "boundary": "zero state before first row/column",
    },
    "cal_lattice": {
        "lineage": "historical-calibration-native-lattice", "new_mechanism": False,
        "construction": "legacy._canvas(cal_lattice, seed, (1024,1024))",
        "period_choices": [4, 8, 16], "levels": [60, 190], "grain_gain": 0.2,
        "boundary": "native index formula, no tile replication",
    },
    "sparse_impulse_lattice_v4": {
        "lineage": "native-sparse-impulse-grid-v4", "new_mechanism": True,
        "construction": "integer modulo coordinate masks with independent native sensor noise",
        "period_choices": [8, 16, 24], "impulse_width": 1, "base": 60, "impulse_gain": 165,
        "grain_gain": 0.4, "phase": "two independent uniform integers in [0,period)",
        "boundary": "native integer index formula",
    },
    "gray_scott_lattice_v4": {
        "lineage": "native-gray-scott-reaction-diffusion-v4", "new_mechanism": True,
        "construction": "explicit Euler Gray-Scott U,V reaction on full native 1024 lattice",
        "diffusion_u": 0.16, "diffusion_v": 0.08, "feed": 0.035, "kill": 0.062,
        "dt": 1.0, "iterations": 192, "laplacian": "four axial neighbors minus 4*center",
        "initial_u": 1.0, "initial_v": 0.0, "initial_noise": 0.008,
        "patch_count": 80, "patch_halfwidth_integers": [4, 19],
        "patch_u": 0.50, "patch_v": 0.25, "patch_center_integers": [20, 1004],
        "boundary": "periodic finite difference, no image tile or resize",
        "readout": "clip(28 + 470*V + 35*(1-U),0,255), uint8",
    },
    "multiplicative_cascade_v4": {
        "lineage": "non-gaussian-hierarchical-multiplicative-cascade-v4", "new_mechanism": True,
        "construction": "ten independent dyadic multiplier levels evaluated at native lattice indices",
        "levels": 10, "branching_xy": [2, 2], "multiplier": "Gamma(shape=2,scale=.5) ** (.48/sqrt(level))",
        "gamma_shape": 2.0, "gamma_scale": 0.5, "strength": 0.48,
        "log_gamma_mean": -0.2703628454614782,
        "boundary": "root [0,1024)^2; level10 independent multiplier at every native pixel",
        "readout": "127 + 87*tanh(log(product of centered non-Gaussian multipliers))",
    },
    "particle_deposition_v4": {
        "lineage": "integer-lattice-ballistic-particle-deposition-v4", "new_mechanism": True,
        "construction": "32 synchronous integer particle arrival batches; local ballistic max height",
        "rounds": 32, "particles_per_round": 32768, "particle_mass_integers": [1, 4],
        "arrival": "independent uniform integer x,y; max.at resolves simultaneous arrivals",
        "update": "height(x,y)=max(height at center and four axial neighbors)+integer mass",
        "boundary": "periodic integer neighbor indexing",
        "light_xyz": [0.4, -0.3, 0.8660254037844386], "normal_strength": 0.45,
        "readout": "35+155*max(0,normal dot light)+45*tanh((height-mean(height))/8)",
    },
    "cut_project_quasiperiodic_v4": {
        "lineage": "four-dimensional-lattice-cut-and-project-product-v4", "new_mechanism": True,
        "construction": "Cartesian product of two irrational Z2 strip projections, not chirped sine fields",
        "irrational_slopes": [1.618033988749895, 1.7320508075688772],
        "lattice_extent_inclusive": [-160, 160], "acceptance_halfwidth": 0.48,
        "parallel_spacing": 13.0, "internal_shift_uniform": [-0.3, 0.3],
        "physical_shift_uniform": [-6.0, 6.0], "ridge_sigma": 0.85,
        "readout": "45+75*gx+65*gy+60*gx*gy; gx/gy Gaussian distance to projected coordinates",
        "boundary": "finite superspace enumeration clipped to canvas plus 3-pixel halo",
    },
    "periodic_variance_field_v4": {
        "lineage": "native-periodic-variance-independent-random-field-v4", "new_mechanism": True,
        "construction": "independent non-repeated Gaussian lattice noise times periodic variance envelope",
        "period_choices": [4, 8, 16], "phase_uniform": [0.0, 6.283185307179586],
        "sigma_formula": "9 + 20*(1+cos(2*pi*x/p+phase_x))/2 + 15*(1+cos(2*pi*y/p+phase_y))/2",
        "base": 128, "boundary": "native pointwise coordinate formula; no tile replication",
    },
}

canonical_digest = legacy.canonical_digest
write_video = legacy.write_video
codec_info = legacy.codec_info
CodecUnavailable = legacy.CodecUnavailable
_HOLDOUT_ACCESS = ContextVar("upscale_v4_holdout_access", default=None)


def source_id(mechanism_id: str, seed: int) -> str:
    return canonical_digest({"generator": mechanism_id, "latent_seed": seed})


def source_parameters(mechanism_id: str) -> dict:
    return {"mechanism_id": mechanism_id, "rng": "numpy.random.Generator(PCG64(seed))",
            "canvas_shape": list(CANVAS_SHAPE), "output_quantization": "clip [0,255], truncating uint8",
            "recipe": copy.deepcopy(MECHANISMS[mechanism_id])}


def _seed(split: str, positive: bool, family_index: int, index: int) -> int:
    base = {("calibration", True): 41000001, ("calibration", False): 42000001,
            ("validation", True): 51000001, ("validation", False): 52000001}[split, positive]
    return base + 10000 * family_index + 101 * index


def _registered_sources() -> dict[str, str]:
    result = {}
    for split in FAMILIES:
        for positive in (False, True):
            families = POSITIVE_FAMILIES[split] if positive else FAMILIES[split]
            count = (5 if split == "calibration" else 10) if positive else 20
            for fi, family in enumerate(families):
                for i in range(count):
                    result[source_id(family, _seed(split, positive, fi, i))] = split
    return result


REGISTERED_SOURCES = _registered_sources()
SMOKE_SEEDS = {family: 990000001 + 101 * i for i, family in enumerate(MECHANISMS)}


@contextmanager
def holdout_access(consumption: dict):
    """Caller must first persist and verify a real one-shot ledger consumption.

    This scoped guard checks the passed receipt, not the shared ledger; ledger
    authenticity/freeze verification remain the calibrator's responsibility.
    """
    if (not isinstance(consumption, dict) or consumption.get("experiment_id") != EXPERIMENT_ID
            or consumption.get("state") != "consumed"
            or not isinstance(consumption.get("holdout_identity"), str)
            or not consumption["holdout_identity"].strip()):
        raise PermissionError("v4 holdout requires an explicit consumed experiment receipt")
    token = _HOLDOUT_ACCESS.set(copy.deepcopy(consumption))
    try:
        yield
    finally:
        _HOLDOUT_ACCESS.reset(token)


def _check_source_access(mechanism_id: str, seed: int) -> None:
    # Check the recomputed latent identity, never caller-controlled family/split aliases.
    identity = source_id(mechanism_id, seed)
    if REGISTERED_SOURCES.get(identity) == "validation" and _HOLDOUT_ACCESS.get() is None:
        raise PermissionError("registered v4 holdout cannot render outside consumed context")


def _gray_scott(rng: np.random.Generator, p: dict) -> np.ndarray:
    u = np.ones(CANVAS_SHAPE, np.float32)
    v = rng.uniform(0, p["initial_noise"], CANVAS_SHAPE).astype(np.float32)
    for _ in range(p["patch_count"]):
        x, y = rng.integers(*p["patch_center_integers"], size=2)
        half = int(rng.integers(*p["patch_halfwidth_integers"]))
        u[y-half:y+half, x-half:x+half] = p["patch_u"]
        v[y-half:y+half, x-half:x+half] = p["patch_v"]
    def lap(a):
        return np.roll(a, 1, 0) + np.roll(a, -1, 0) + np.roll(a, 1, 1) + np.roll(a, -1, 1) - 4 * a
    for _ in range(p["iterations"]):
        reaction = u * v * v
        du = p["diffusion_u"] * lap(u) - reaction + p["feed"] * (1 - u)
        dv = p["diffusion_v"] * lap(v) + reaction - (p["feed"] + p["kill"]) * v
        u += p["dt"] * du
        v += p["dt"] * dv
        if not (np.isfinite(u).all() and np.isfinite(v).all()):
            raise RuntimeError("nonfinite Gray-Scott state")
    return 28 + 470 * v + 35 * (1 - u)


def _cascade(rng: np.random.Generator, p: dict) -> np.ndarray:
    # Index evaluation is not image enlargement: independent multipliers combine
    # at every depth, including a full native-resolution leaf layer.
    indices = np.arange(CANVAS_SHAPE[0])
    log_product = np.zeros(CANVAS_SHAPE, np.float32)
    for level in range(1, p["levels"] + 1):
        side = 2 ** level
        multipliers = rng.gamma(p["gamma_shape"], p["gamma_scale"], (side, side))
        log_multiplier = (np.log(multipliers) - p["log_gamma_mean"]) * p["strength"] / math.sqrt(level)
        cells = indices // (CANVAS_SHAPE[0] // side)
        log_product += log_multiplier[cells[:, None], cells[None, :]].astype(np.float32)
    return 127 + 87 * np.tanh(log_product)


def _deposit(rng: np.random.Generator, p: dict) -> np.ndarray:
    height = np.zeros(CANVAS_SHAPE, np.int32)
    size = CANVAS_SHAPE[0]
    for _ in range(p["rounds"]):
        x, y = rng.integers(0, size, (2, p["particles_per_round"]))
        mass = rng.integers(*p["particle_mass_integers"], size=p["particles_per_round"])
        neighbors = np.maximum.reduce([height[y, x], height[(y-1) % size, x],
                                       height[(y+1) % size, x], height[y, (x-1) % size],
                                       height[y, (x+1) % size]])
        np.maximum.at(height, (y, x), neighbors + mass)
    h = height.astype(np.float32)
    dx = (np.roll(h, -1, 1) - np.roll(h, 1, 1)) * (0.5 * p["normal_strength"])
    dy = (np.roll(h, -1, 0) - np.roll(h, 1, 0)) * (0.5 * p["normal_strength"])
    lx, ly, lz = p["light_xyz"]
    light = np.maximum(0, (-dx * lx - dy * ly + lz) / np.sqrt(dx * dx + dy * dy + 1))
    return 35 + 155 * light + 45 * np.tanh((h - h.mean()) / 8)


def _cut_project_coordinates(rng: np.random.Generator, slope: float, p: dict) -> np.ndarray:
    lo, hi = p["lattice_extent_inclusive"]
    m, n = np.meshgrid(np.arange(lo, hi + 1), np.arange(lo, hi + 1), indexing="ij")
    norm = math.sqrt(1 + slope * slope)
    parallel = (m + slope * n) / norm
    perpendicular = (-slope * m + n) / norm
    internal_shift = rng.uniform(*p["internal_shift_uniform"])
    physical_shift = rng.uniform(*p["physical_shift_uniform"])
    keep = np.abs(perpendicular - internal_shift) <= p["acceptance_halfwidth"]
    points = parallel[keep] * p["parallel_spacing"] + 512 + physical_shift
    return np.sort(points[(points >= -3) & (points <= 1027)])


def _cut_project(rng: np.random.Generator, p: dict) -> np.ndarray:
    axes = []
    for slope in p["irrational_slopes"]:
        points = _cut_project_coordinates(rng, slope, p)
        if len(points) < 3:
            raise RuntimeError("cut-and-project acceptance strip is empty")
        distance = np.min(np.abs(np.arange(1024)[:, None] - points[None, :]), axis=1)
        axes.append(np.exp(-distance * distance / (2 * p["ridge_sigma"] ** 2)))
    gx, gy = axes[0][None, :], axes[1][:, None]
    return 45 + 75 * gx + 65 * gy + 60 * gx * gy


def _generate_native(mechanism_id: str, seed: int) -> np.ndarray:
    _check_source_access(mechanism_id, seed)
    if mechanism_id not in MECHANISMS:
        raise ValueError("unknown v4 mechanism")
    p = MECHANISMS[mechanism_id]
    if not p["new_mechanism"]:
        return legacy._canvas(mechanism_id, seed, CANVAS_SHAPE)
    rng = np.random.default_rng(seed)
    if mechanism_id == "gray_scott_lattice_v4":
        image = _gray_scott(rng, p)
    elif mechanism_id == "multiplicative_cascade_v4":
        image = _cascade(rng, p)
    elif mechanism_id == "particle_deposition_v4":
        image = _deposit(rng, p)
    elif mechanism_id == "cut_project_quasiperiodic_v4":
        image = _cut_project(rng, p)
    elif mechanism_id == "spatial_ar_v4":
        yy, xx = np.indices(CANVAS_SHAPE, dtype=np.float32)
        xx /= 1023
        yy /= 1023
        sigma = 0.35 + 0.9 * np.exp(-((xx - .27) ** 2 + (yy - .36) ** 2) / .07) + .65 * xx + .25 * yy
        field = rng.standard_normal(CANVAS_SHAPE).astype(np.float32) * sigma
        ax, ay = p["alpha_x"], p["alpha_y"]
        field *= math.sqrt(1 - ax * ax)
        for x in range(1, 1024):
            field[:, x] += ax * field[:, x-1]
        field *= math.sqrt(1 - ay * ay)
        for y in range(1, 1024):
            field[y] += ay * field[y-1]
        image = p["base"] + p["gain"] * field
    elif mechanism_id == "sparse_impulse_lattice_v4":
        yy, xx = np.indices(CANVAS_SHAPE)
        period = int(rng.choice(p["period_choices"]))
        px, py = rng.integers(0, period, 2)
        impulses = ((xx - px) % period == 0) & ((yy - py) % period == 0)
        image = p["base"] + p["impulse_gain"] * impulses + p["grain_gain"] * rng.standard_normal(CANVAS_SHAPE)
    elif mechanism_id == "periodic_variance_field_v4":
        yy, xx = np.indices(CANVAS_SHAPE, dtype=np.float32)
        period = int(rng.choice(p["period_choices"]))
        px, py = rng.uniform(*p["phase_uniform"], size=2)
        sigma = 9 + 10 * (1 + np.cos(2 * np.pi * xx / period + px)) + 7.5 * (1 + np.cos(2 * np.pi * yy / period + py))
        image = p["base"] + sigma * rng.standard_normal(CANVAS_SHAPE)
    else:
        raise ValueError("unimplemented native mechanism")
    if image.shape != CANVAS_SHAPE or not np.isfinite(image).all():
        raise RuntimeError("native mechanism shape/nonfinite failure")
    return np.clip(image, 0, 255).astype(np.uint8)


@lru_cache(maxsize=1)
def _cached_native(mechanism_id: str, seed: int, parameters_digest: str) -> np.ndarray:
    if parameters_digest != canonical_digest(source_parameters(mechanism_id)):
        raise ValueError("native construction parameters drift")
    image = _generate_native(mechanism_id, seed)
    # Immutable bytes backing forbids setflags(write=True), not just normal writes.
    return np.frombuffer(image.tobytes(), dtype=np.uint8).reshape(CANVAS_SHAPE)


def native_canvas(mechanism_id: str, seed: int) -> np.ndarray:
    _check_source_access(mechanism_id, seed)  # also on cache hits after context exit
    return _cached_native(mechanism_id, seed, canonical_digest(source_parameters(mechanism_id)))


def _case(family: str, seed: int, positive: bool, kernel: str, scale: float,
          transform: str, stratum: str, frames: int) -> dict:
    identity = source_id(family, seed)
    phase_seed = int(canonical_digest([identity, kernel, scale])[:16], 16)
    phase = [phase_seed % 8, (phase_seed // 8) % 8] if positive else [0, 0]
    source_shape = [int(round((n + 16) * scale)) for n in SHAPE] if positive else list(SHAPE)
    resized = [int(round(n / scale)) for n in source_shape] if positive else list(SHAPE)
    full_trajectory = legacy.trajectory(seed, 8)
    parameters = source_parameters(family)
    row = {"experiment_id": EXPERIMENT_ID, "fixture_version": FIXTURE_VERSION,
           "source_id": identity, "family": family, "mechanism_id": family, "seed": seed,
           "positive": positive, "kernel": kernel, "scale": scale, "transform": transform,
           "stratum": stratum, "frames": frames, "tier": "core4" if frames == 4 else "production8",
           "canvas_shape": list(CANVAS_SHAPE), "crop_origin_xy": list(CROP_ORIGIN_XY),
           "source_shape": source_shape, "resized_shape": resized, "output_shape": list(SHAPE),
           "actual_ratio_xy": [source_shape[1] / resized[1], source_shape[0] / resized[0]],
           "phase_xy": phase, "trajectory_xy": full_trajectory[:frames],
           "full_trajectory_xy": full_trajectory, "source_parameters": parameters,
           "source_parameters_sha256": canonical_digest(parameters)}
    row["case_id"] = canonical_digest(row)
    return row


def smoke_case(mechanism_id: str, *, positive: bool = False, frames: int = 4,
               transform: str = "clean", kernel: str = "linear", scale: float = .5) -> dict:
    """Separate nonregistered seeds for engineering only, never performance data."""
    if mechanism_id not in MECHANISMS or frames not in (4, 8):
        raise ValueError("invalid smoke mechanism/tier")
    return _case(mechanism_id, SMOKE_SEEDS[mechanism_id], positive,
                 kernel if positive else "native", scale if positive else 1.0,
                 transform, "smoke", frames)


def _apply_transform(frames: list[np.ndarray], transform: str, *, defer_h264: bool) -> list[np.ndarray]:
    # Same bounded transform operations as v3; its renderer and behavior stay intact.
    if transform.startswith("jpeg"):
        output = []
        for frame in frames:
            ok, encoded = cv2.imencode(".jpg", frame, [cv2.IMWRITE_JPEG_QUALITY, int(transform[4:])])
            if not ok:
                raise RuntimeError("JPEG encoding failed")
            decoded = cv2.imdecode(encoded, cv2.IMREAD_GRAYSCALE)
            if decoded is None:
                raise RuntimeError("JPEG decoding failed")
            output.append(decoded)
        return output
    if transform.startswith("h264"):
        return frames if defer_h264 else legacy.h264_roundtrip(frames, int(transform[4:]))
    if transform.startswith("blur"):
        return [cv2.GaussianBlur(f, (0, 0), float(transform[4:])) for f in frames]
    if transform == "denoise":
        return [cv2.bilateralFilter(f, 5, 35, 3) for f in frames]
    if transform == "sharpen":
        return [cv2.addWeighted(f, 1.7, cv2.GaussianBlur(f, (0, 0), 1.2), -0.7, 0) for f in frames]
    if transform == "repeat":
        return [frames[0].copy() for _ in frames]
    if transform == "near_repeat":
        return [np.clip(frames[0].astype(np.int16) + t % 2, 0, 255).astype(np.uint8) for t in range(len(frames))]
    if transform != "clean":
        raise ValueError("unknown transform")
    return frames


def render(case: dict, *, defer_h264: bool = False) -> list[np.ndarray]:
    mechanism, seed = case["mechanism_id"], case["seed"]
    _check_source_access(mechanism, seed)
    expected = _case(mechanism, seed, case["positive"], case["kernel"], case["scale"],
                     case["transform"], case["stratum"], case["frames"])
    if case != expected or case["frames"] not in (4, 8):
        raise ValueError("v4 case construction/identity drift")
    canvas = native_canvas(mechanism, seed)
    h, w = case["source_shape"]
    ox, oy = case["crop_origin_xy"]
    frames = []
    for dx, dy in case["trajectory_xy"]:
        x, y = ox + dx, oy + dy
        if x < 0 or y < 0 or x + w > 1024 or y + h > 1024:
            raise ValueError("native crop outside fixed canvas")
        frame = canvas[y:y+h, x:x+w].copy()
        if case["positive"]:
            method = {"linear": cv2.INTER_LINEAR, "cubic": cv2.INTER_CUBIC,
                      "nearest": cv2.INTER_NEAREST, "lanczos": cv2.INTER_LANCZOS4}[case["kernel"]]
            target_h, target_w = case["resized_shape"]
            frame = cv2.resize(frame, (target_w, target_h), interpolation=method)
            px, py = case["phase_xy"]
            frame = frame[py:py+SHAPE[0], px:px+SHAPE[1]].copy()
        frames.append(frame)
    frames = _apply_transform(frames, case["transform"], defer_h264=defer_h264)
    if len(frames) != case["frames"] or any(f.shape != SHAPE or f.dtype != np.uint8 for f in frames):
        raise RuntimeError("v4 frame count/shape mismatch")
    return frames


def preencode_prefix_sha256(frames: list[np.ndarray]) -> str:
    if len(frames) < 4:
        raise ValueError("four-frame prefix required")
    return hashlib.sha256(b"".join(f.tobytes() for f in frames[:4])).hexdigest()


def _negative_schedule(family_index: int, index: int) -> tuple[str, str]:
    # Every family has at least two sources in each encoding and nonencoding tier.
    return (ENCODING_TRANSFORMS[(index + 2 * family_index) % 8],
            NONENCODING_TRANSFORMS[(3 * index + family_index) % 7])


def _design_manifest(split: str) -> dict:
    if split not in FAMILIES:
        raise ValueError(split)
    cases, source_groups, schedule = [], [], []
    def add(family, seed, positive, kernel, scale, transform, stratum, frames):
        cases.append(_case(family, seed, positive, kernel, scale, transform, stratum, frames))
    # Native sources first. A candidate may stop on an error, never skip failures.
    for fi, family in enumerate(FAMILIES[split]):
        for i in range(20):
            seed = _seed(split, False, fi, i)
            encoding, nonencoding = _negative_schedule(fi, i)
            identity = source_id(family, seed)
            source_groups.append({"source_id": identity, "mechanism_id": family, "seed": seed,
                                  "positive": False, "source_index": i})
            schedule.append({"source_id": identity, "encoding": encoding, "nonencoding": nonencoding})
            for transform in ("clean", encoding, nonencoding):
                for frames in (4, 8):
                    add(family, seed, False, "native", 1.0, transform, "negative", frames)
    count = 5 if split == "calibration" else 10
    for fi, family in enumerate(POSITIVE_FAMILIES[split]):
        for i in range(count):
            seed = _seed(split, True, fi, i)
            source_groups.append({"source_id": source_id(family, seed), "mechanism_id": family,
                                  "seed": seed, "positive": True, "source_index": i})
            for kernel in ("linear", "cubic"):
                for scale in RATIOS:
                    clean = f"clean_{kernel}_{'integer' if scale in (.5,.25) else 'noninteger'}"
                    for frames in (4, 8):
                        for transform, stratum in (TRANSFORMS if frames == 4 else TRANSFORMS[:5]):
                            add(family, seed, True, kernel, scale, transform, stratum or clean, frames)
            for transform in ("denoise", "sharpen"):
                for kernel in ("linear", "cubic"):
                    add(family, seed, True, kernel, .5, transform, f"post_{transform}", 4)
            for kernel in ("nearest", "lanczos"):
                for scale in (.5, 2/3):
                    add(family, seed, True, kernel, scale, "clean", f"control_{kernel}", 4)
    return {"experiment_id": EXPERIMENT_ID, "fixture_version": FIXTURE_VERSION, "split": split,
            "shape": list(SHAPE), "canvas_shape": list(CANVAS_SHAPE), "families": list(FAMILIES[split]),
            "positive_families": list(POSITIVE_FAMILIES[split]), "positive_source_groups": 3 * count,
            "negative_source_groups": 100, "source_groups": source_groups,
            "negative_schedule": schedule, "acceptance": copy.deepcopy(ACCEPTANCE), "cases": cases}


def _development(calibration: dict) -> dict:
    manifest = copy.deepcopy(calibration)
    keep = {s["source_id"] for s in calibration["source_groups"]
            if s["source_index"] < (2 if s["positive"] else 4)}
    manifest.update({"split": "development", "positive_source_groups": 6, "negative_source_groups": 20,
                     "parent_split": "calibration", "selection": "source_index < 2 positive; < 4 negative, each family"})
    manifest["cases"] = [c for c in manifest["cases"] if c["source_id"] in keep]
    manifest["source_groups"] = [s for s in manifest["source_groups"] if s["source_id"] in keep]
    manifest["negative_schedule"] = [s for s in manifest["negative_schedule"] if s["source_id"] in keep]
    return manifest


def _candidate_table() -> list[dict]:
    overrides = {"C02": {}, "C03": {"normalization_enabled": 0},
                 "C04": {"fraction_gate_enabled": 1}, "C05": {"phase_confirmation_enabled": 0},
                 "C06": {"legacy_competition_veto": 1}, "C07": {"legacy_proposal_strategy": 1},
                 "C08": {"normalization_window": 49}, "C09": {"phase_concentration_min": .90},
                 "C10": {"normalization_window": 49, "phase_concentration_min": .90},
                 "C11": {"normalization_window": 65}}
    table = [{"candidate_id": "C01", "role": "reference", "selectable": False,
              "algorithm_version": "interpolation-periodicity-v3", "overrides": {}}]
    for number in range(2, 12):
        candidate = f"C{number:02d}"
        full = number == 2 or number >= 8
        table.append({"candidate_id": candidate, "role": "full" if full else "ablation",
                      "selectable": full, "algorithm_version": "interpolation-periodicity-v4",
                      "overrides": overrides[candidate]})
    table.append({"candidate_id": "C12", "role": "final_calibration", "selectable": False,
                  "algorithm_version": "interpolation-periodicity-v4", "overrides": {},
                  "parameters_from": "selected complete eligible full candidate; no parameter reselection"})
    return table


def _candidate_parameters() -> dict[str, dict]:
    # Frozen metadata copies, never imported from whichever detector is active.
    # C01 is the unmodified v3 snapshot; v4 adds the following actual parameters.
    v3 = {
        "difference_amplitude_min": .055, "gradient_amplitude_min": .045,
        "peak_fraction_min": .30, "peak_prominence_min": 7.0,
        "frequency_tolerance": .014, "reconstruction_error_max": .24,
        "high_frequency_max": .12, "cutoff_drop_min": 1.6, "knee_strength_min": .6,
        "block_ratio_min": 3.5, "block_isolation_min": 1.7,
        "periodic_autocorrelation_max": .94, "repeat_peak_rise_min": .08,
        "repeat_lag_max": 32, "spectrum_concentration_max": .30,
        "spectrum_ring_prominence_min": 2.0, "spectrum_ring_flank_bins": 2,
        "spectrum_top_energy_max": .48, "spectrum_top_bins": 8,
        "duplicate_mae_max": 1.0, "duplicate_rms_max": 1.5, "texture_std_min": 4.0,
        "peak_frequency_min": .06, "peaks_per_curve": 4, "peaks_per_direction": 8,
        "proposal_frames": 3, "proposal_regions": 4,
        "candidate_scale_min": .12, "candidate_scale_max": .88,
        "min_frames": 4, "min_patches": 16, "min_regions": 4,
        "min_frame_patches": 4, "frame_support_fraction": .5,
        "frame_consistency_min": .75, "patch_consistency_min": .5,
        "max_frames": 16, "max_patches_per_frame": 12, "max_scales": 12,
        "max_pixels": 4096 * 4096, "max_side": 8192,
        "diagnostic_patches_per_frame": 3, "period_group_consensus": 1,
        "local_repeat_peak_required": 1, "candidate_conditioned_peaks": 1,
    }
    base = {**v3,
        "normalization_enabled": 1, "normalization_window": 33,
        "normalization_median_floor": .1, "normalization_energy_floor": 1e-8,
        "normalization_clip": 3.0, "strip_count": 4, "strip_width": 64,
        "selection_strip_parity": 0, "minimum_passing_strips": 3,
        "local_peak_radius": 1, "local_guard_radius": 2,
        "local_background_radius": 10, "local_background_min_points": 8,
        "spectral_power_floor": 1e-12, "phase_confirmation_enabled": 1,
        "phase_concentration_min": .85, "phase_confirmation_max": math.pi / 4,
        "fraction_gate_enabled": 0, "legacy_competition_veto": 0,
        "legacy_proposal_strategy": 0, "first_frame_proposal_pairs": 1,
        "input_frame_consistency_min": .75, "scalar_diagnostic_patches_per_frame": 12,
        "fixed_scale_0": .5, "fixed_scale_1": 1/3, "fixed_scale_2": 2/3,
        "fixed_scale_3": .25, "fixed_scale_4": .75, "fixed_scale_5": .4,
        "fixed_scale_6": .6, "gradient_lag_1": 1, "gradient_lag_2": 2, "gradient_lag_3": 3,
    }
    result = {"C01": v3}
    for entry in _candidate_table()[1:-1]:
        result[entry["candidate_id"]] = {**base, **entry["overrides"]}
    return result


def _history_exclusions() -> dict:
    # Metadata only. Do not open any historical evidence, summary or per-case result.
    old = legacy.preregistration()["manifests"]["validation"]
    return {"versions": ["v2", "v3"],
            "mechanism_ids": sorted(set(old["families"]) | set(V2_HOLDOUT_MECHANISMS)),
            "source_ids": sorted({c["source_id"] for c in old["cases"]} | set(V2_HOLDOUT_SOURCE_IDS)),
            "result_policy": "metadata-only; never read old holdout per-case results",
            "legacy_calibration_lineage": ["cal_grain_rectangles", "cal_rounded_layers", "cal_lattice"],
            "legacy_calibration_policy": "reuse historical mechanism IDs with new latent seeds; not new mechanisms",
            "forbidden": "all v2/v3 holdout mechanisms and latent sources; aliases/reseeding cannot grant eligibility",
            "metadata_digests": dict(HISTORY_METADATA_DIGESTS)}


# Derived from read-only v2 generator constants/build_manifest, not result files.
V2_HOLDOUT_MECHANISMS = ("val_filaments", "val_polygon_field", "val_multiband",
                         "val_step_edges", "val_weave")


def _v2_source_ids() -> tuple[str, ...]:
    identities = set()
    for i in range(100):
        family = V2_HOLDOUT_MECHANISMS[i % 5]
        identities.add(f"validation:negative:{i:03d}:{family}")
        identities.add(source_id(family, 900000 + i))
    for cell in range(4):
        for i in range(8):
            family = V2_HOLDOUT_MECHANISMS[(cell + i) % 4]
            identities.add(f"validation:positive:{cell}:{i:02d}:{family}")
            identities.add(source_id(family, 901000 + cell * 50 + i))
    return tuple(sorted(identities))


V2_HOLDOUT_SOURCE_IDS = _v2_source_ids()
HISTORY_METADATA_DIGESTS = {
    "v2_generator_source_sha256": "877a1da49a7f67d509127400ed5af4f6a1cc60cd4358d6a90064b25f89f60a8d",
    "v3_protocol_file_sha256": "99580357a933c25fc24c1939ac7d350ce29e523824c27971be8296ad0b8f9a8b",
}


def preregistration() -> dict:
    manifests = {split: _design_manifest(split) for split in FAMILIES}
    development = _development(manifests["calibration"])
    return {"schema": "seedance-upscale-protocol-v4", "experiment_id": EXPERIMENT_ID,
            "fixture_version": FIXTURE_VERSION, "registered_utc": "2026-09-17",
            "max_candidate_configurations": 12, "candidate_table": _candidate_table(),
            "candidate_parameters": _candidate_parameters(),
            "candidate_parameter_digests": {k: canonical_digest(v) for k, v in _candidate_parameters().items()},
            "source_files": list(SOURCE_FILES), "history_exclusions": _history_exclusions(),
            "source_identity": "SHA256(generator=stable mechanism_id + latent_seed); no aliases/split/variant/tier",
            "native_policy": "fixed 1024x1024 native lattice; integer crops, never native resize/warp or tile copying",
            "source_cache": "single-source immutable bytes backing; authorization checked before cache lookup",
            "mechanisms": copy.deepcopy(MECHANISMS), "canvas_shape": list(CANVAS_SHAPE),
            "crop_origin_xy": list(CROP_ORIGIN_XY),
            "trajectory": "legacy.trajectory(seed,8): PCG64(seed xor 0x6193), 8 integer [-8,8] steps; first zero; cumulative sum",
            "seed_design": {"calibration_positive": 41000001, "calibration_negative": 42000001,
                            "validation_positive": 51000001, "validation_negative": 52000001,
                            "formula": "base + family_index*10000 + source_index*101",
                            "smoke_seeds": dict(SMOKE_SEEDS), "smoke_policy": "engineering only; never registered sources or performance evidence"},
            "balanced_axes": ["family", "kernel", "ratio", "tier"], "ratios": list(RATIOS),
            "tiers": {"core4": 4, "production8": 8}, "acceptance": copy.deepcopy(ACCEPTANCE),
            "fine_cell_acceptance": {"axes": ["family", "kernel", "ratio", "tier", "transform"],
                                     "clean": .8, "jpeg85": .6, "jpeg65": .6, "h26420": .6, "h26428": .6},
            "negative_assignment": {"encoding": list(ENCODING_TRANSFORMS), "nonencoding": list(NONENCODING_TRANSFORMS),
                                    "encoding_index": "(source_index+2*family_index)%8",
                                    "nonencoding_index": "(3*source_index+family_index)%7",
                                    "per_family_each_transform_min_sources": 2,
                                    "application": "independent clean/encoding/nonencoding, each core4 and production8; never chained"},
            "pair_policy": {"key": ["source_id", "kernel", "scale", "transform"],
                            "prefix": "identical first four preencode frames; core4 uses full trajectory prefix",
                            "clean_jpeg": "pixel-identical prefixes via FFV1 transport",
                            "h264": "separate single encodes have different context; decoded prefixes need not match",
                            "core4_only": "heavy JPEG25/H26440 positive, postprocessing and unsupported kernels lack production8 controls"},
            "holdout_policy": "one-shot new mechanisms; consume on start including crash, then explicit holdout_access context",
            "error_policy": "missing/duplicate/extra IDs, nonfinite, measurement/decode/detector/engineering failures hard fail",
            "execution_policy": {"order": "negative sources first, exact manifest case order",
                                 "C01": "false positives do not stop reference; engineering errors stop",
                                 "C02_C12": "false positive or engineering error may stop; unrun cases remain missing; slot never refunded",
                                 "selection": ["worst fine-cell acceptance margin", "source-level macro mean", "elapsed time ascending", "candidate ID ascending"],
                                 "eligibility": "complete full v4 configurations only; zero errors and zero false-positive sources",
                                 "C12": "one complete calibration of selected full candidate; failure stops experiment, no holdout",
                                 "maximum_cases": 14064},
            "transport": {"clean_and_jpeg": "pixel-exact FFV1 gray MKV; cv2 BGR->GRAY verification",
                          "h264": "one libx264 veryfast CRF20/28/40 yuv420p threads=1 encode; cv2 decode",
                          "production": "analyze_video(detect_upscale=True), max eight samples"},
            "manifests": manifests, "manifest_digests": {k: canonical_digest(v) for k, v in manifests.items()},
            "development": development, "development_digest": canonical_digest(development),
            "caution": "Synthetic traditional-interpolation scope only; no real-channel accuracy claim. Zero observed false positives is not zero population rate."}


def _unique_object(pairs: list[tuple[str, object]]) -> dict:
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate protocol key: " + key)
        result[key] = value
    return result


def _reject_constant(value: str):
    raise ValueError("nonfinite protocol value: " + value)


def load_protocol() -> dict:
    protocol = json.loads(PROTOCOL_PATH.read_text(encoding="utf-8"),
                          object_pairs_hook=_unique_object, parse_constant=_reject_constant)
    expected = preregistration()
    if protocol != expected or canonical_digest(protocol) != canonical_digest(expected):
        raise ValueError("preregistered v4 data design drift")
    return protocol


def build_manifest(split: str) -> dict:
    protocol = load_protocol()
    if split == "development":
        return protocol["development"]
    if split not in FAMILIES:
        raise ValueError(split)
    return protocol["manifests"][split]
