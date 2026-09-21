"""Preregistered v3 scenes. Native controls never resize or warp.

The immutable protocol JSON contains both COMPLETE manifests, not a seed-only
holdout renaming. Rendering is deliberately separate from the production video
round trip; calibration evaluates analyze_video, never an accumulator directly.
"""
from __future__ import annotations

import hashlib
import json
import math
import shutil
import subprocess
import tempfile
from functools import lru_cache
from pathlib import Path

import cv2
import numpy as np

FIXTURE_VERSION = "continuous-scenes-v3-distance-cell-curve-20260916"
SHAPE = (512, 512)
FRAMES = 4
FAMILIES = {
    "calibration": ("cal_grain_rectangles", "cal_rounded_layers", "cal_lattice"),
    "validation": ("distance_islands_v3", "cellular_mosaic_v3", "bezier_brush_v3", "chirped_ridges_v3"),
}
ACCEPTANCE = {
    "negative_source_groups_min": 100, "false_positive_source_groups_max": 0,
    "clean_linear_integer": 0.80, "clean_linear_noninteger": 0.80,
    "clean_cubic_integer": 0.80, "clean_cubic_noninteger": 0.80,
    "jpeg_mild": 0.60, "jpeg_moderate": 0.60,
    "h264_mild": 0.60, "h264_moderate": 0.60,
}
PROTOCOL_PATH = Path(__file__).with_name("upscale_protocol_v3.json")
TRANSFORMS = [("clean", None), ("jpeg85", "jpeg_mild"), ("jpeg65", "jpeg_moderate"),
              ("h26420", "h264_mild"), ("h26428", "h264_moderate"),
              ("jpeg25", "jpeg_heavy"), ("h26440", "h264_heavy")]
NEGATIVE_TRANSFORMS = ("blur0.8", "blur1.6", "blur2.8", "jpeg90", "jpeg45", "h26420",
                       "h26428", "denoise", "sharpen", "jpeg25", "h26440")


class CodecUnavailable(RuntimeError):
    pass


def canonical_digest(value) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":"),
                                     allow_nan=False).encode()).hexdigest()


def _canvas(family: str, seed: int, shape: tuple[int, int]) -> np.ndarray:
    rng = np.random.default_rng(seed)
    h, w = shape
    yy, xx = np.indices(shape, dtype=np.float32)
    grain = rng.standard_normal(shape).astype(np.float32)
    if family == "cal_grain_rectangles":
        image = 125 + 20 * grain + 22 * cv2.GaussianBlur(grain, (0, 0), 1.1)
        for _ in range(36):
            x, y = int(rng.integers(w)), int(rng.integers(h))
            cv2.rectangle(image, (x, y), (min(w - 1, x + 35), min(h - 1, y + 25)),
                          float(rng.integers(50, 205)), 2)
    elif family == "cal_rounded_layers":
        coarse = cv2.GaussianBlur(grain, (0, 0), 3)
        image = 120 + 16 * grain + 25 * coarse / max(float(coarse.std()), 1e-6)
        for _ in range(24):
            cv2.circle(image, (int(rng.integers(w)), int(rng.integers(h))),
                       int(rng.integers(3, 22)), float(rng.integers(50, 200)), 2)
    elif family == "cal_lattice":
        period = int(rng.choice([4, 8, 16]))
        image = 60 + 130 * ((xx.astype(int) // period + yy.astype(int) // period) % 2)
        image = image.astype(np.float32) + grain * 0.2
    elif family == "distance_islands_v3":
        # Nearest random anisotropic signed-distance fields; no periodic carrier.
        distance = np.full(shape, np.inf, np.float32)
        for _ in range(34):
            cx, cy = rng.uniform(0, w), rng.uniform(0, h)
            ax, ay = rng.uniform(8, 65), rng.uniform(8, 65)
            d = np.sqrt(((xx - cx) / ax) ** 2 + ((yy - cy) / ay) ** 2) - 1
            distance = np.minimum(distance, d)
        image = 125 + 57 * np.tanh(distance * 2.5) + 21 * grain
    elif family == "cellular_mosaic_v3":
        # Poisson-position cells with independently drawn intensity/linear slopes.
        nearest = np.full(shape, np.inf, np.float32)
        image = np.zeros(shape, np.float32)
        for _ in range(52):
            cx, cy = rng.uniform(0, w), rng.uniform(0, h)
            distance = (xx - cx) ** 2 + (yy - cy) ** 2
            update = distance < nearest
            shade = rng.uniform(35, 210) + rng.uniform(-0.3, 0.3) * (xx - cx)
            image[update] = shade[update]
            nearest[update] = distance[update]
        image += 19 * grain
    elif family == "bezier_brush_v3":
        # Cubic Bezier strokes, not v2 straight filaments/polygons with new seeds.
        image = 122 + 21 * grain
        t = np.linspace(0, 1, 96)[:, None]
        for _ in range(42):
            p = rng.uniform([0, 0], [w, h], (4, 2))
            curve = ((1-t)**3*p[0] + 3*(1-t)**2*t*p[1] + 3*(1-t)*t*t*p[2] + t**3*p[3])
            cv2.polylines(image, [curve.astype(np.int32)], False,
                          float(rng.uniform(20, 230)), int(rng.integers(1, 5)))
    elif family == "chirped_ridges_v3":
        # A distinct native hard-control mechanism, including locally near-periodic
        # ridges and explicit grid harmonics. Never used as positive texture.
        period = int(rng.choice([4, 8, 16]))
        phase = 2*np.pi*(xx/period + 0.000035*xx*xx + yy/(period*1.7))
        image = 125 + 49*np.sin(phase) + 40*np.cos(2*np.pi*yy/period) + grain*0.2
    else:
        raise ValueError(f"Unknown fixture family: {family}")
    return np.clip(image, 0, 255).astype(np.uint8)


def trajectory(seed: int, frames: int) -> list[list[int]]:
    # Source-level deterministic integer camera motion, including negative steps.
    rng = np.random.default_rng(seed ^ 0x6193)
    steps = rng.integers(-8, 9, (frames, 2))
    steps[0] = [0, 0]
    return np.cumsum(steps, axis=0).tolist()


def source_frames(family: str, seed: int, shape=SHAPE, frames=FRAMES,
                  positions=None) -> list[np.ndarray]:
    # Legacy frame-unit callers retain their known integer translation. All v3
    # registered cases supply the explicit preregistered trajectory instead.
    positions = np.asarray(positions if positions is not None else [[7*t, 5*t] for t in range(frames)], dtype=int)
    if positions.shape != (frames, 2):
        raise ValueError("invalid trajectory")
    h, w = shape
    lo, hi = positions.min(axis=0), positions.max(axis=0)
    # Canvas bounds follow the ENTIRE trajectory, including all eight frames.
    canvas = _canvas(family, seed, (h + int(hi[1]-lo[1]) + 2, w + int(hi[0]-lo[0]) + 2))
    result = []
    for x, y in positions - lo + 1:
        frame = canvas[y:y+h, x:x+w].copy()
        if frame.shape != (h, w):
            raise RuntimeError("trajectory crop truncated")
        result.append(frame)
    return result


@lru_cache(maxsize=1)
def codec_info() -> dict:
    ffmpeg, ffprobe = shutil.which("ffmpeg"), shutil.which("ffprobe")
    if not ffmpeg or not ffprobe:
        from seedance_tester.analyzer import _find_ffprobe
        ffprobe = ffprobe or _find_ffprobe()
        if ffprobe:
            sibling = Path(ffprobe).with_name("ffmpeg.exe" if str(ffprobe).endswith(".exe") else "ffmpeg")
            ffmpeg = ffmpeg or (str(sibling) if sibling.is_file() else None)
    if not ffmpeg or not ffprobe:
        return {"available": False, "reason": "ffmpeg/ffprobe unavailable"}
    try:
        encoders = subprocess.run([ffmpeg, "-hide_banner", "-encoders"], capture_output=True,
                                  timeout=20, check=True).stdout.decode(errors="replace")
        version = subprocess.run([ffmpeg, "-version"], capture_output=True,
                                 timeout=20, check=True).stdout.decode(errors="replace").splitlines()[0]
        return {"available": "libx264" in encoders and "ffv1" in encoders,
                "ffmpeg": ffmpeg, "ffprobe": ffprobe, "encoder": "libx264", "version": version,
                "lossless": "ffv1/gray/mkv", "h264": "libx264/veryfast/yuv420p/threads=1",
                "fps": 12, "production_decoder": "OpenCV BGR -> GRAY"}
    except (OSError, subprocess.SubprocessError) as exc:
        return {"available": False, "reason": type(exc).__name__}


def render(case: dict, *, defer_h264: bool = False, experiment: str = "v3") -> list[np.ndarray]:
    if experiment != "v3":
        return fixture_module(experiment).render(case, defer_h264=defer_h264)
    shape = tuple(case.get("source_shape", SHAPE))
    count = case.get("frames", FRAMES)
    if case["positive"]:
        scale = case.get("scale", 1.0)
        if "source_shape" not in case:  # legacy unit-fixture callers only
            shape = tuple(int(round(n * scale)) + 8 for n in SHAPE)
        frames = source_frames(case["family"], case["seed"], shape, count, case.get("trajectory_xy"))
        method = {"linear": cv2.INTER_LINEAR, "cubic": cv2.INTER_CUBIC,
                  "nearest": cv2.INTER_NEAREST, "lanczos": cv2.INTER_LANCZOS4}[case["kernel"]]
        target = case.get("resized_shape", [int(round(n / scale)) for n in shape])
        enlarged = [cv2.resize(frame, (target[1], target[0]), interpolation=method) for frame in frames]
        px, py = case.get("phase_xy", [case.get("phase", 0)] * 2)
        frames = [frame[py:py+SHAPE[0], px:px+SHAPE[1]].copy() for frame in enlarged]
    else:
        # No resize/warp, including motion and all native hard controls.
        frames = source_frames(case["family"], case["seed"], SHAPE, count, case.get("trajectory_xy"))
    transform = case["transform"]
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
        frames = output
    elif transform.startswith("h264"):
        if not defer_h264:
            frames = h264_roundtrip(frames, int(transform[4:]))
    elif transform.startswith("blur"):
        frames = [cv2.GaussianBlur(frame, (0, 0), float(transform[4:])) for frame in frames]
    elif transform == "denoise":
        frames = [cv2.bilateralFilter(frame, 5, 35, 3) for frame in frames]
    elif transform == "sharpen":
        frames = [cv2.addWeighted(frame, 1.7, cv2.GaussianBlur(frame, (0, 0), 1.2), -0.7, 0) for frame in frames]
    elif transform == "repeat":
        frames = [frames[0].copy() for _ in frames]
    elif transform == "near_repeat":
        frames = [np.clip(frames[0].astype(np.int16) + t % 2, 0, 255).astype(np.uint8) for t in range(len(frames))]
    elif transform != "clean":
        raise ValueError(f"Unknown transform: {transform}")
    if any(f.shape != SHAPE or f.dtype != np.uint8 for f in frames) or len(frames) != count:
        raise RuntimeError("render frame count/shape mismatch")
    return frames


def write_video(frames: list[np.ndarray], path: Path, transform: str) -> dict:
    """Encode exactly once, then verify complete production-compatible decode.

    JPEG is already applied by render. FFV1 transports those exact pixels without
    a second lossy stage. H264 is applied here ONCE and only cv2 decodes it.
    """
    info = codec_info()
    if not info.get("available"):
        raise CodecUnavailable(str(info))
    if path.exists():
        raise FileExistsError(path)
    h, w = frames[0].shape
    lossy = transform.startswith("h264")
    cmd = [info["ffmpeg"], "-hide_banner", "-loglevel", "error", "-n", "-f", "rawvideo",
           "-pix_fmt", "gray", "-s", f"{w}x{h}", "-r", "12", "-i", "pipe:0", "-an"]
    cmd += (["-c:v", "libx264", "-preset", "veryfast", "-crf", transform[4:], "-pix_fmt", "yuv420p"]
            if lossy else ["-c:v", "ffv1", "-level", "3", "-pix_fmt", "gray"])
    cmd += ["-threads", "1", str(path)]
    subprocess.run(cmd, input=b"".join(f.tobytes() for f in frames), capture_output=True, check=True, timeout=60)
    probe = subprocess.run([info["ffprobe"], "-v", "error", "-select_streams", "v:0", "-show_entries",
                            "stream=codec_name", "-of", "csv=p=0", str(path)], capture_output=True, check=True, timeout=20)
    codec = probe.stdout.strip().decode()
    if codec != ("h264" if lossy else "ffv1"):
        raise RuntimeError("unexpected encoded codec")
    cap = cv2.VideoCapture(str(path))
    decoded_digest, source_digest = hashlib.sha256(), hashlib.sha256()
    decoded = 0
    try:
        if not cap.isOpened():
            raise RuntimeError("video cannot be opened")
        while True:
            ok, bgr = cap.read()
            if not ok:
                break
            gray = cv2.cvtColor(bgr, cv2.COLOR_BGR2GRAY)
            if decoded >= len(frames) or gray.shape != (h, w):
                raise RuntimeError("decode extra frame/shape mismatch")
            if not lossy and not np.array_equal(gray, frames[decoded]):
                raise RuntimeError("lossless transport changed pixels")
            decoded_digest.update(gray.tobytes())
            source_digest.update(frames[decoded].tobytes())
            decoded += 1
    finally:
        cap.release()
    if decoded != len(frames):
        raise RuntimeError("incomplete video decode")
    return {"codec": codec, "frames": decoded, "lossless_verified": not lossy,
            "encode_count": 1, "source_sha256": source_digest.hexdigest(),
            "decoded_sha256": decoded_digest.hexdigest(), "video_sha256": hashlib.sha256(path.read_bytes()).hexdigest()}


def h264_roundtrip(frames: list[np.ndarray], crf: int) -> list[np.ndarray]:
    # Frame tests only; evaluate() never calls this helper.
    with tempfile.TemporaryDirectory(prefix="seedance-upscale-codec-") as temporary:
        path = Path(temporary) / "one.mkv"
        write_video(frames, path, f"h264{crf}")
        cap = cv2.VideoCapture(str(path))
        output = []
        try:
            while True:
                ok, bgr = cap.read()
                if not ok:
                    break
                output.append(cv2.cvtColor(bgr, cv2.COLOR_BGR2GRAY))
        finally:
            cap.release()
        return output


def _source_id(family: str, seed: int) -> str:
    # No split, label, kernel, scale, transform or frame tier in latent identity.
    return canonical_digest({"generator": family, "latent_seed": seed})


def _design_manifest(split: str) -> dict:
    """Used ONLY to preregister; evaluation loads the frozen JSON instead."""
    families = FAMILIES[split]
    negative_count = 24 if split == "calibration" else 100
    cases = []

    def add(family, seed, positive, kernel, scale, transform, stratum, frames):
        source_id = _source_id(family, seed)
        phase_seed = int(canonical_digest([source_id, kernel, scale])[:16], 16)
        phase = [phase_seed % 8, (phase_seed // 8) % 8]
        source_shape = [int(round((n + 16) * scale)) for n in SHAPE] if positive else list(SHAPE)
        resized = [int(round(n / scale)) for n in source_shape] if positive else list(SHAPE)
        row = {"source_id": source_id, "family": family, "seed": seed, "positive": positive,
               "kernel": kernel, "scale": scale, "transform": transform, "stratum": stratum,
               "frames": frames, "tier": "core4" if frames == 4 else "production8",
               "source_shape": source_shape, "resized_shape": resized, "output_shape": list(SHAPE),
               "actual_ratio_xy": [source_shape[1]/resized[1], source_shape[0]/resized[0]],
               "phase_xy": phase if positive else [0, 0], "trajectory_xy": trajectory(seed, frames)}
        row["case_id"] = canonical_digest(row)
        cases.append(row)

    for i in range(negative_count):
        family = families[i % len(families)]
        seed = 730001 + i * 101  # family + seed separates actual latent recipes
        for transform in ("clean", NEGATIVE_TRANSFORMS[i % len(NEGATIVE_TRANSFORMS)]):
            add(family, seed, False, "native", 1.0, transform, "negative", 4)
        if i < 6:
            for transform in ("repeat", "near_repeat"):
                add(family, seed, False, "native", 1.0, transform, "negative", 4)
        if i < 12:
            add(family, seed, False, "native", 1.0, "clean", "negative", 8)
    for fi, family in enumerate(families[:-1]):
        seed = 1847003 + fi * 311
        for kernel in ("linear", "cubic"):
            for scale in (0.5, 0.25, 2/3, 0.4):
                clean = f"clean_{kernel}_{'integer' if scale in (0.5, 0.25) else 'noninteger'}"
                for frames in (4, 8):
                    transforms = TRANSFORMS if frames == 4 else TRANSFORMS[:5]
                    for transform, stratum in transforms:
                        add(family, seed, True, kernel, scale, transform, stratum or clean, frames)
        # Bounded post-processing and unsupported-kernel controls, not acceptance shortcuts.
        for transform in ("denoise", "sharpen"):
            for kernel in ("linear", "cubic"):
                add(family, seed, True, kernel, 0.5, transform, f"post_{transform}", 4)
        for kernel in ("nearest", "lanczos"):
            for scale in (0.5, 2/3):
                add(family, seed, True, kernel, scale, "clean", f"control_{kernel}", 4)
    return {"fixture_version": FIXTURE_VERSION, "split": split, "shape": list(SHAPE),
            "families": list(families), "negative_source_groups": negative_count,
            "acceptance": ACCEPTANCE, "cases": cases}


def preregistration() -> dict:
    manifests = {split: _design_manifest(split) for split in FAMILIES}
    return {"schema": "seedance-upscale-protocol-v3", "fixture_version": FIXTURE_VERSION,
            "registered_utc": "2026-09-16", "max_candidate_configurations": 12,
            "holdout_policy": "one new version; consume on start including crash; old v2 552 never reused",
            "native_policy": "analytic canvas + trajectory-bounded integer crops; no resize/warp",
            "source_identity": "SHA256(generator + latent_seed); no split/kernel/ratio/transform/tier",
            "mechanisms": {"calibration": "grain rectangles, Gaussian rounded layers; lattice native controls",
                           "validation": "random anisotropic distance islands, Poisson cells, cubic Bezier fields; chirped native ridges"},
            "balanced_axes": ["family", "kernel", "ratio", "tier"],
            "ratios": [0.5, 0.25, 2/3, 0.4], "tiers": {"core4": 4, "production8": 8},
            "acceptance": ACCEPTANCE,
            "error_policy": "missing/duplicate/extra IDs, nonfinite, measurement/decode/detector/engineering failures hard fail",
            "transport": {"clean_and_jpeg": "pixel-exact FFV1 gray MKV; cv2 verification",
                          "h264": "one libx264 veryfast CRF20/28/40 yuv420p threads=1 encode; cv2 decode",
                          "production": "analyze_video(detect_upscale=True), max eight samples"},
            "manifests": manifests,
            "manifest_digests": {k: canonical_digest(v) for k, v in manifests.items()},
            "caution": "Local audit prevents accidental reuse, not tamper-proof certification; synthetic scope only."}


def fixture_module(experiment: str = "v3"):
    """Explicit version dispatch; v3 recipes and frozen protocol stay untouched."""
    if experiment == "v3":
        import sys
        return sys.modules[__name__]
    if experiment == "v4":
        from _test import upscale_fixtures_v4
        return upscale_fixtures_v4
    raise ValueError("unknown experiment: " + str(experiment))


def load_protocol(experiment: str = "v3") -> dict:
    if experiment != "v3":
        return fixture_module(experiment).load_protocol()
    protocol = json.loads(PROTOCOL_PATH.read_text(encoding="utf-8"))
    if protocol != preregistration():
        raise ValueError("preregistered data design drift")
    return protocol


def build_manifest(split: str, experiment: str = "v3") -> dict:
    if experiment != "v3":
        return fixture_module(experiment).build_manifest(split)
    if split not in FAMILIES:
        raise ValueError(split)
    return load_protocol()["manifests"][split]
