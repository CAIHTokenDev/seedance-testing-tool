"""Bounded, experimental evidence for traditional interpolation, not provenance.

Second-difference and gradient curves are correlated diagnostics, NOT independent
probabilities.  A negative/abstained result cannot prove native resolution.  No
neural-super-resolution detector or image cache is involved.
"""
from __future__ import annotations

import copy
import hashlib
import json
from collections import Counter
from contextlib import contextmanager
from types import MappingProxyType

import cv2
import numpy as np

ALGORITHM_VERSION = "interpolation-periodicity-v4"
_PATCH = 256
_MIN_FRAMES, _MIN_PATCHES = 4, 16
_MAX_FRAMES, _MAX_PATCHES, _MAX_SCALES = 16, 12, 12
_MAX_PIXELS, _MAX_SIDE = 4096 * 4096, 8192
PARAMETERS = {
    "difference_amplitude_min": 0.055, "gradient_amplitude_min": 0.045,
    "peak_fraction_min": 0.30, "peak_prominence_min": 7.0,
    "frequency_tolerance": 0.014, "reconstruction_error_max": 0.24,
    "high_frequency_max": 0.12, "cutoff_drop_min": 1.6, "knee_strength_min": 0.6,
    "block_ratio_min": 3.5, "block_isolation_min": 1.7,
    "periodic_autocorrelation_max": 0.94, "repeat_peak_rise_min": 0.08,
    "repeat_lag_max": 32, "spectrum_concentration_max": 0.30,
    "spectrum_ring_prominence_min": 2.0, "spectrum_ring_flank_bins": 2,
    "spectrum_top_energy_max": 0.48, "spectrum_top_bins": 8,
    "duplicate_mae_max": 1.0, "duplicate_rms_max": 1.5, "texture_std_min": 4.0,
    "peak_frequency_min": 0.06, "peaks_per_curve": 4, "peaks_per_direction": 8,
    "proposal_frames": 3, "proposal_regions": 4,
    "candidate_scale_min": 0.12, "candidate_scale_max": 0.88,
    "min_frames": _MIN_FRAMES, "min_patches": _MIN_PATCHES, "min_regions": 4,
    "min_frame_patches": 4, "frame_support_fraction": 0.5,
    "frame_consistency_min": 0.75, "patch_consistency_min": 0.5,
    "max_frames": _MAX_FRAMES, "max_patches_per_frame": _MAX_PATCHES,
    "max_scales": _MAX_SCALES, "max_pixels": _MAX_PIXELS, "max_side": _MAX_SIDE,
    "diagnostic_patches_per_frame": 3,
    # Development-only ablations, frozen into the same parameter digest. These
    # never enable automatic decisions; only the external verifier can do that.
    "period_group_consensus": 1, "local_repeat_peak_required": 1,
    "candidate_conditioned_peaks": 1,
    "normalization_enabled": 1, "normalization_window": 33,
    "normalization_median_floor": 0.1, "normalization_energy_floor": 1e-8,
    "normalization_clip": 3.0,
    "strip_count": 4, "strip_width": 64, "selection_strip_parity": 0,
    "minimum_passing_strips": 3,
    "local_peak_radius": 1, "local_guard_radius": 2,
    "local_background_radius": 10, "local_background_min_points": 8,
    "spectral_power_floor": 1e-12,
    "phase_confirmation_enabled": 1, "phase_concentration_min": 0.85,
    "phase_confirmation_max": float(np.pi / 4),
    "fraction_gate_enabled": 0, "legacy_competition_veto": 0,
    "legacy_proposal_strategy": 0, "first_frame_proposal_pairs": 1,
    "input_frame_consistency_min": 0.75,
    "scalar_diagnostic_patches_per_frame": 12,
    "fixed_scale_0": 0.5, "fixed_scale_1": 1 / 3, "fixed_scale_2": 2 / 3,
    "fixed_scale_3": 0.25, "fixed_scale_4": 0.75, "fixed_scale_5": 0.4,
    "fixed_scale_6": 0.6,
    "gradient_lag_1": 1, "gradient_lag_2": 2, "gradient_lag_3": 3,
}
_DEFAULT_PARAMETERS = MappingProxyType(dict(PARAMETERS))
DEFAULT_CANDIDATE_ID = "C02"
_CANDIDATE_OVERRIDES = {
    "C02": {}, "C03": {"normalization_enabled": 0},
    "C04": {"fraction_gate_enabled": 1}, "C05": {"phase_confirmation_enabled": 0},
    "C06": {"legacy_competition_veto": 1}, "C07": {"legacy_proposal_strategy": 1},
    "C08": {"normalization_window": 49}, "C09": {"phase_concentration_min": 0.90},
    "C10": {"normalization_window": 49, "phase_concentration_min": 0.90},
    "C11": {"normalization_window": 65},
}


def candidate_parameters(candidate_id: str) -> dict:
    """Only registered development configurations; release is verifier-owned."""
    if candidate_id not in _CANDIDATE_OVERRIDES:
        raise ValueError("Unknown v4 development candidate")
    return {**_DEFAULT_PARAMETERS, **_CANDIDATE_OVERRIDES[candidate_id]}


PARAMETERS = candidate_parameters(DEFAULT_CANDIDATE_ID)


@contextmanager
def configured_candidate(candidate_id: str):
    """Serial development context, restoring parameters even after failure."""
    parameters = candidate_parameters(candidate_id)
    previous = dict(PARAMETERS)
    try:
        PARAMETERS.clear()
        PARAMETERS.update(parameters)
        _validate_parameters()
        yield parameters.copy()
    finally:
        PARAMETERS.clear()
        PARAMETERS.update(previous)
SCOPE = "synthetic traditional linear/cubic interpolation; not real-channel accuracy"
LIMITATIONS = (
    "仅分析传统插值放大痕迹；不证明原生分辨率，不检测神经网络超分，不输出概率。"
    "相关指标不视为独立概率，nonduplicate 仅表示去重后、不代表统计学独立。"
    "模糊、周期纹理、编码、锐化和加噪可能混淆或掩盖证据；混淆时保守弃权。"
    "未安装匹配的验证凭证时自动判定关闭；即使合成验证通过，也不代表真实渠道准确率。"
)
_WINDOW = np.outer(np.hanning(_PATCH), np.hanning(_PATCH)).astype(np.float32)
_FREQ = np.fft.fftfreq(_PATCH)
_RADIUS = np.hypot(_FREQ[:, None], _FREQ[None, :])
_BINS = np.minimum((_RADIUS * 128).astype(np.int32), 90)
_BIN_COUNTS = np.bincount(_BINS.ravel(), minlength=91)


def parameter_digest() -> str:
    return hashlib.sha256(json.dumps(PARAMETERS, sort_keys=True).encode()).hexdigest()


def _spectrum(patch: np.ndarray) -> tuple[np.ndarray, float, float, float]:
    centered = patch - float(np.sum(patch * _WINDOW) / np.sum(_WINDOW))
    power = np.abs(np.fft.fft2(centered * _WINDOW)) ** 2
    total = max(float(power.sum()), 1e-12)
    radial = np.bincount(_BINS.ravel(), weights=power.ravel(), minlength=91)
    density = radial / np.maximum(_BIN_COUNTS, 1)
    log_power = np.log(np.maximum(density[:64] / total, 1e-14))
    smooth = np.convolve(log_power, np.ones(5) / 5, mode="valid")
    drops = smooth[:-4] - smooth[4:]
    index = int(np.argmax(drops[3:52])) + 3
    return (power / total, float((index + 4.5) / 128),
            float(drops[index]), float(np.max(radial) / total))


def _legacy_peak_quality(peak: dict) -> float:
    return peak["fraction"] * min(peak["amplitude"], 1.0)


def _legacy_curve_peaks(curve: np.ndarray, normalizer: float) -> list[dict]:
    """Bounded local maxima, including Nyquist; do not discard weaker cycles."""
    curve = np.asarray(curve, dtype=np.float64)
    n = len(curve)
    x = np.linspace(-1.0, 1.0, n)
    residual = curve - curve.mean()
    residual -= x * float(np.dot(residual, x) / np.dot(x, x))
    window = np.hanning(n)
    fft = np.fft.rfft(residual * window)
    power = np.abs(fft) ** 2
    frequencies = np.fft.rfftfreq(n)
    active = frequencies >= PARAMETERS["peak_frequency_min"]
    power[~active] = 0
    maxima = [i for i in range(1, len(power)) if active[i] and power[i] > 0
              and power[i] >= power[i - 1]
              and (i == len(power) - 1 or power[i] > power[i + 1])]
    selected = []
    limit = PARAMETERS["peaks_per_curve"] if PARAMETERS["candidate_conditioned_peaks"] else 1
    for index in sorted(maxima, key=lambda i: power[i], reverse=True):
        if any(abs(index - other) <= 2 for other in selected):
            continue
        selected.append(index)
        if len(selected) >= limit:
            break
    peaks = []
    for index in selected:
        local = np.arange(max(1, index - 1), min(len(power), index + 2))
        background = power[active & (np.abs(np.arange(len(power)) - index) > 2)]
        floor = max(float(np.median(background)) if background.size else 0.0, 1e-12)
        fraction = float(power[local].sum() / max(float(power.sum()), 1e-12))
        amplitude = float(2 * abs(fft[index]) / max(float(window.sum()) * normalizer, 1e-12))
        peaks.append({"frequency": float(frequencies[index]), "amplitude": min(amplitude, 1e6),
                      "fraction": fraction, "prominence": min(float(power[index]) / floor, 1e6)})
    return peaks


def _curve_peak(curve: np.ndarray, normalizer: float) -> dict:
    """Compatibility descriptor; detection uses the full bounded bank."""
    return max(_curve_peaks(curve, normalizer), key=_peak_quality,
               default={"frequency": 0.0, "amplitude": 0.0, "fraction": 0.0, "prominence": 0.0})


def _legacy_direction_features(patch: np.ndarray, axis: int) -> tuple[list[dict], list[dict]]:
    """The old full-curve explanation bank is competition-only, never an OR vote."""
    gradient = np.diff(patch, axis=axis)
    second = np.diff(gradient, axis=axis)
    transverse = 1 - axis
    first = np.take(second, np.arange(second.shape[axis] - 1), axis=axis)
    next_ = np.take(second, np.arange(1, second.shape[axis]), axis=axis)
    curves = [np.mean(second * second, axis=transverse),
              np.mean(((first + next_) * 0.5) ** 2, axis=transverse)]
    differences = []
    for index, curve in enumerate(curves):
        differences.extend({**p, "statistic": f"difference_{index}"}
                           for p in _legacy_curve_peaks(curve, max(float(curve.mean()), 1e-8)))
    correlations = []
    for lag in (1, 2, 3):
        a = np.take(gradient, np.arange(gradient.shape[axis] - lag), axis=axis)
        b = np.take(gradient, np.arange(lag, gradient.shape[axis]), axis=axis)
        denominator = np.sqrt(np.mean(a * a, axis=transverse) * np.mean(b * b, axis=transverse))
        correlation = np.mean(a * b, axis=transverse) / np.maximum(denominator, 1e-8)
        correlations.extend({**p, "statistic": f"gradient_lag_{lag}"}
                            for p in _legacy_curve_peaks(correlation, 1.0))

    def bank(peaks):
        # One slot per frequency, so multiple covariance lags cannot crowd out
        # a second peak. These descriptors are correlated, never separate votes.
        result = []
        limit = PARAMETERS["peaks_per_direction"] if PARAMETERS["candidate_conditioned_peaks"] else 1
        for peak in sorted(peaks, key=_legacy_peak_quality, reverse=True):
            if all(abs(peak["frequency"] - p["frequency"]) > 1 / _PATCH for p in result):
                result.append(peak)
            if len(result) >= limit:
                break
        return result

    return bank(differences), bank(correlations)


def _curve_spectrum(curve: np.ndarray, normalizer: float) -> dict:
    curve = np.asarray(curve, dtype=np.float64)
    if (curve.ndim != 1 or len(curve) < 24 or not np.isfinite(curve).all()
            or not np.isfinite(normalizer) or normalizer <= 0):
        raise ValueError("Invalid periodicity curve")
    x = np.linspace(-1.0, 1.0, len(curve))
    residual = curve - curve.mean()
    residual -= x * float(np.dot(residual, x) / np.dot(x, x))
    window = np.hanning(len(curve))
    fft = np.fft.rfft(residual * window)
    return {"fft": fft, "power": np.abs(fft) ** 2,
            "frequencies": np.fft.rfftfreq(len(curve)),
            "amplitude_denominator": max(float(window.sum()) * normalizer, 1e-12)}


def _spectral_peak(spectrum: dict, index: int) -> dict:
    """A fixed-bin local background, including one-sided Nyquist; no wrap."""
    power, frequencies = spectrum["power"], spectrum["frequencies"]
    bins = np.arange(len(power))
    distance = np.abs(bins - index)
    active = frequencies >= PARAMETERS["peak_frequency_min"]
    local = (distance <= PARAMETERS["local_peak_radius"]) & (bins > 0)
    background = power[(distance > PARAMETERS["local_guard_radius"])
                       & (distance <= PARAMETERS["local_background_radius"]) & active]
    floor = PARAMETERS["spectral_power_floor"]
    enough = len(background) >= PARAMETERS["local_background_min_points"]
    baseline = float(np.exp(np.median(np.log(np.maximum(background, floor))))) if enough else floor
    ratio = float(power[local].sum() / (max(int(local.sum()), 1) * max(baseline, floor))) if enough else 0.0
    coefficient = spectrum["fft"][index]
    amplitude_factor = 1 if frequencies[index] == 0.5 else 2
    return {"frequency": float(frequencies[index]),
            "amplitude": min(float(amplitude_factor * abs(coefficient) / spectrum["amplitude_denominator"]), 1e6),
            "fraction": float(power[local].sum() / max(float(power[active].sum()), floor)),
            "prominence": min(ratio, 1e6), "background_points": int(len(background)),
            "phase": float(np.angle(coefficient)), "coefficient_magnitude": float(abs(coefficient))}


def _curve_peaks(curve: np.ndarray, normalizer: float) -> list[dict]:
    spectrum = _curve_spectrum(curve, normalizer)
    power, frequencies = spectrum["power"], spectrum["frequencies"]
    maxima = [i for i in range(1, len(power))
              if frequencies[i] >= PARAMETERS["peak_frequency_min"] and power[i] > 0
              and power[i] >= power[i - 1]
              and (i == len(power) - 1 or power[i] > power[i + 1])]
    selected = []
    limit = PARAMETERS["peaks_per_curve"] if PARAMETERS["candidate_conditioned_peaks"] else 1
    for index in sorted(maxima, key=lambda i: power[i], reverse=True):
        if any(abs(index - old) <= PARAMETERS["local_guard_radius"] for old in selected):
            continue
        selected.append(index)
        if len(selected) >= limit:
            break
    return [_spectral_peak(spectrum, index) for index in selected]


def _peak_quality(peak: dict) -> float:
    # Selection quality never looks at confirmation strips or global fraction.
    return peak.get("selection_quality", min(peak["prominence"], 1e3) * min(peak["amplitude"], 1.0))


def _normalize_response(response: np.ndarray, axis: int | None = None) -> np.ndarray:
    if not np.isfinite(response).all():
        raise ValueError("Nonfinite directional response")
    if not PARAMETERS["normalization_enabled"]:
        return response
    if axis is not None:
        if axis not in (0, 1) or response.shape[1 - axis] != _PATCH:
            raise ValueError("Invalid transverse normalization axis")
        # A strip's energy floor and reflected box support are strictly local;
        # confirmation pixels cannot choose selection-stage frequencies/lags.
        parts = np.split(response, PARAMETERS["strip_count"], axis=1 - axis)
        return np.concatenate([_normalize_response(part) for part in parts], axis=1 - axis)
    side = PARAMETERS["normalization_window"]
    energy = cv2.boxFilter(response * response, -1, (side, side), normalize=True,
                           borderType=cv2.BORDER_REFLECT_101)
    floor = max(PARAMETERS["normalization_median_floor"] * float(np.median(energy)),
                PARAMETERS["normalization_energy_floor"])
    clip = PARAMETERS["normalization_clip"]
    return np.clip(response / np.sqrt(np.maximum(energy, floor)), -clip, clip)


def _strip_curves(response: np.ndarray, axis: int, lag: int | None = None) -> list[np.ndarray]:
    """Split transversely only: each statistic retains the entire measured axis."""
    curves = []
    for strip in range(PARAMETERS["strip_count"]):
        slices = [slice(None), slice(None)]
        width = PARAMETERS["strip_width"]
        slices[1 - axis] = slice(strip * width, (strip + 1) * width)
        part = response[tuple(slices)]
        if lag is None:
            curve = np.mean(part * part, axis=1 - axis)
        else:
            a = np.take(part, np.arange(part.shape[axis] - lag), axis=axis)
            b = np.take(part, np.arange(lag, part.shape[axis]), axis=axis)
            denominator = np.sqrt(np.mean(a * a, axis=1 - axis) * np.mean(b * b, axis=1 - axis))
            curve = np.mean(a * b, axis=1 - axis) / np.maximum(denominator, 1e-8)
        curves.append(curve)
    return curves


def _phase_confirmation(strips: list[dict]) -> dict:
    selection = list(range(PARAMETERS["selection_strip_parity"], PARAMETERS["strip_count"], 2))
    confirmation = [i for i in range(PARAMETERS["strip_count"]) if i not in selection]
    phases = np.array([p["phase"] for p in strips])
    magnitudes = np.array([p["coefficient_magnitude"] for p in strips])
    units = np.exp(1j * phases) * magnitudes / (magnitudes + PARAMETERS["spectral_power_floor"])
    selected = units[selection].mean()
    concentration = float(abs(units.mean()))
    deviations = [float(abs(np.angle(units[i] * np.conjugate(selected)))) for i in confirmation]
    selection_signal = any(strips[i]["signal_pass"] for i in selection) and abs(selected) > 1e-8
    confirm_signal = all(strips[i]["signal_pass"] for i in confirmation)
    # Missing selection signal is not positive evidence against an old cycle.
    contradiction = bool(all(strips[i]["signal_pass"] for i in selection)
                         and selection_signal and confirm_signal
                         and any(d > PARAMETERS["phase_confirmation_max"] for d in deviations))
    passed = bool(selection_signal and concentration >= PARAMETERS["phase_concentration_min"]
                  and all(d <= PARAMETERS["phase_confirmation_max"] for d in deviations))
    return {"phase_concentration": concentration, "confirmation_phase_deviations": deviations,
            "confirmation_has_signal": bool(confirm_signal), "phase_contradiction": contradiction,
            "phase_pass": passed}


def _statistic_peaks(raw: list[np.ndarray], normalized: list[np.ndarray], statistic: str,
                     amplitude_min: float, locked_frequency: float | None = None) -> list[dict]:
    selection = list(range(PARAMETERS["selection_strip_parity"], PARAMETERS["strip_count"], 2))
    confirmation = [i for i in range(PARAMETERS["strip_count"]) if i not in selection]
    is_difference = statistic.startswith("difference")
    normalizer = lambda c: max(float(c.mean()), 1e-8) if is_difference else 1.0
    raw_spectra = [_curve_spectrum(c, normalizer(c)) for c in raw]
    norm_spectra = [_curve_spectrum(c, normalizer(c)) for c in normalized]
    proposed = set()
    # Merge proposals, never merge independent verdicts. Confirmation always uses
    # the configured response plus the same mandatory raw amplitude floor.
    for curves in (raw, normalized) if PARAMETERS["normalization_enabled"] else (raw,):
        curve = np.mean([curves[i] for i in selection], axis=0)
        proposed.update(int(round(p["frequency"] * len(curve))) for p in _curve_peaks(curve, normalizer(curve)))
    if locked_frequency is not None:
        proposed = {int(round(locked_frequency * len(raw[0])))}
    result = []
    for index in sorted(proposed):
        strips = []
        for raw_spectrum, normalized_spectrum in zip(raw_spectra, norm_spectra):
            r, n = _spectral_peak(raw_spectrum, index), _spectral_peak(normalized_spectrum, index)
            signal = r["amplitude"] >= amplitude_min and n["prominence"] >= PARAMETERS["peak_prominence_min"]
            fraction_pass = not PARAMETERS["fraction_gate_enabled"] or n["fraction"] >= PARAMETERS["peak_fraction_min"]
            strips.append({**n, "amplitude": r["amplitude"], "raw_fraction": r["fraction"],
                           "signal_pass": bool(signal), "pass": bool(signal and fraction_pass)})
        phase = _phase_confirmation(strips)
        passing = sum(s["pass"] for s in strips)
        selection_quality = min(_peak_quality(strips[i]) for i in selection)
        amplitude = min(strips[i]["amplitude"] for i in selection)
        prominence = min(strips[i]["prominence"] for i in selection)
        result.append({"frequency": strips[0]["frequency"], "amplitude": amplitude,
                       "fraction": min(strips[i]["fraction"] for i in selection),
                       "prominence": prominence, "statistic": statistic,
                       "selection_quality": selection_quality,
                       "selection_pass": any(strips[i]["pass"] for i in selection),
                       "passing_strips": passing,
                       "confirmation_pass": all(strips[i]["pass"] for i in confirmation),
                       **phase, "strips": strips})
    return result


def _direction_features(patch: np.ndarray, axis: int) -> tuple[list[dict], list[dict]]:
    if patch.shape != (_PATCH, _PATCH) or axis not in (0, 1) or not np.isfinite(patch).all():
        raise ValueError("Invalid directional patch")
    gradient = np.diff(patch, axis=axis)
    second = np.diff(gradient, axis=axis)
    first = np.take(second, np.arange(second.shape[axis] - 1), axis=axis)
    next_ = np.take(second, np.arange(1, second.shape[axis]), axis=axis)
    differences, correlations = [], []
    for index, response in enumerate((second, (first + next_) * 0.5)):
        differences.extend(_statistic_peaks(_strip_curves(response, axis),
                           _strip_curves(_normalize_response(response, axis), axis),
                           f"difference_{index}", PARAMETERS["difference_amplitude_min"]))
    normalized_gradient = _normalize_response(gradient, axis)
    for index in (1, 2, 3):
        lag = PARAMETERS[f"gradient_lag_{index}"]
        correlations.extend(_statistic_peaks(_strip_curves(gradient, axis, lag),
                            _strip_curves(normalized_gradient, axis, lag),
                            f"gradient_lag_{lag}", PARAMETERS["gradient_amplitude_min"]))

    def bank(peaks):
        result = []
        limit = PARAMETERS["peaks_per_direction"] if PARAMETERS["candidate_conditioned_peaks"] else 1
        # Only selection strips determine the statistic/frequency ranking.
        for peak in sorted(peaks, key=lambda p: (p["selection_pass"], _peak_quality(p)), reverse=True):
            if all(abs(peak["frequency"] - p["frequency"]) > 1 / _PATCH for p in result):
                result.append(peak)
            if len(result) >= limit:
                break
        return result
    return bank(differences), bank(correlations)


def _block_effect(patch: np.ndarray) -> tuple[float, int, int]:
    """Scan ALL phases for 4/8/16-pixel boundary energy, without masking peaks."""
    best = (0.0, 0, 0)
    for axis in (0, 1):
        energy = np.mean(np.diff(patch, axis=axis) ** 2, axis=1 - axis)
        for period in (4, 8, 16):
            phases = np.array([float(energy[p::period].mean()) for p in range(period)])
            ordered = np.sort(phases)
            ratio = float(ordered[-1] / max(float(np.median(phases)), 1e-8))
            isolation = float(ordered[-1] / max(float(ordered[-2]), 1e-8))
            if isolation >= PARAMETERS["block_isolation_min"] and ratio > best[0]:
                best = (min(ratio, 1e6), period, int(np.argmax(phases)))
    return best


def _texture_diagnostics(patch: np.ndarray, power: np.ndarray, concentration: float) -> dict:
    """Log the actual branches: smooth short-lag correlation is not repetition."""
    top = int(PARAMETERS["spectrum_top_bins"])
    top_energy = float(np.partition(power.ravel(), -top)[-top:].sum())
    branches = []
    # A smooth low-pass lobe can put >30% of its energy in one near-DC ring
    # after magnification. Repetition needs an isolated ring with two flanks,
    # not merely a steep, monotonically decaying spatial spectrum.
    radial = np.bincount(_BINS.ravel(), weights=power.ravel(), minlength=91)
    density = radial / np.maximum(_BIN_COUNTS, 1)
    flank = PARAMETERS["spectrum_ring_flank_bins"]
    ring_peaks = []
    for index in range(flank, len(radial) - flank):
        prominence = float(density[index] / max(density[index - flank], density[index + flank], 1e-14))
        if (radial[index] > PARAMETERS["spectrum_concentration_max"]
                and density[index] > density[index - 1] and density[index] >= density[index + 1]
                and prominence >= PARAMETERS["spectrum_ring_prominence_min"]):
            ring_peaks.append({"bin": index, "energy": round(float(radial[index]), 6),
                               "prominence": round(min(prominence, 1e6), 6)})
    if ring_peaks:
        branches.append("spectrum_radial_concentration")
    if top_energy > PARAMETERS["spectrum_top_energy_max"]:
        branches.append("spectrum_sparse_peaks")
    centered = patch - float(patch.mean())
    repeat_peaks = []
    short_lag_high = False
    for axis in (0, 1):
        correlations = []
        # Every integer lag plus the right neighbour. A high lag-2 value on a
        # monotonically decaying autocorrelation is expected after interpolation.
        for lag in range(1, int(PARAMETERS["repeat_lag_max"]) + 2):
            a = np.take(centered, np.arange(_PATCH - lag), axis=axis)
            b = np.take(centered, np.arange(lag, _PATCH), axis=axis)
            denominator = max(float(np.sqrt(np.mean(a * a) * np.mean(b * b))), 1e-8)
            correlations.append(float(np.mean(a * b) / denominator))
        short_lag_high |= max(correlations[:3]) > PARAMETERS["periodic_autocorrelation_max"]
        if not PARAMETERS["local_repeat_peak_required"] and any(
                correlations[lag - 1] > PARAMETERS["periodic_autocorrelation_max"]
                for lag in (2, 3, 4, 6, 8, 12, 16, 24, 32) if lag <= PARAMETERS["repeat_lag_max"]):
            branches.append("legacy_high_autocorrelation")
        for index in range(1, len(correlations) - 1):
            value = correlations[index]
            rise = value - min(correlations[:index])
            if (value > PARAMETERS["periodic_autocorrelation_max"]
                    and value > correlations[index - 1] and value >= correlations[index + 1]
                    and rise >= PARAMETERS["repeat_peak_rise_min"]):
                repeat_peaks.append({"axis": axis, "lag": index + 1,
                                     "correlation": round(value, 6), "rise": round(rise, 6)})
    if repeat_peaks:
        branches.append("autocorrelation_repeat_peak")
    return {"confounded": bool(branches), "branches": branches,
            "short_lag_high": bool(short_lag_high),
            "repeat_peaks": sorted(repeat_peaks, key=lambda p: -p["correlation"])[:4],
            "ring_peaks": sorted(ring_peaks, key=lambda p: -p["energy"])[:4],
            "radial_concentration": round(concentration, 6), "top_energy": round(top_energy, 6)}


def _periodic_texture(patch: np.ndarray, power: np.ndarray, concentration: float) -> bool:
    return _texture_diagnostics(patch, power, concentration)["confounded"]


def _peak_failures(peak: dict, amplitude: float) -> list[str]:
    if "strips" in peak:
        failures = []
        if peak["passing_strips"] < PARAMETERS["minimum_passing_strips"]:
            failures.append("strip_quorum")
        if not peak["confirmation_pass"]:
            failures.append("confirmation_signal")
        if PARAMETERS["phase_confirmation_enabled"] and not peak["phase_pass"]:
            failures.append("phase_confirmation")
        return failures
    # Scalar-only compatibility helper for curve-level engineering tests.
    failures = []
    if peak["amplitude"] < amplitude:
        failures.append("amplitude")
    if PARAMETERS["fraction_gate_enabled"] and peak["fraction"] < PARAMETERS["peak_fraction_min"]:
        failures.append("fraction")
    if peak["prominence"] < PARAMETERS["peak_prominence_min"]:
        failures.append("prominence")
    return failures


def _peak_pass(peak: dict, amplitude: float) -> bool:
    return not _peak_failures(peak, amplitude)


def _match_direction(features: tuple[list[dict], list[dict]], frequency: float) -> tuple[dict, dict, list[str]]:
    difference, gradient = features
    tolerance = PARAMETERS["frequency_tolerance"]
    pairs = [(d, g) for d in difference for g in gradient
             if abs(d["frequency"] - frequency) <= tolerance
             and abs(g["frequency"] - frequency) <= tolerance
             and abs(d["frequency"] - g["frequency"]) <= tolerance]
    if pairs:
        # Do not rescue a failed confirmation by choosing a different statistic.
        d, g = max(pairs, key=lambda pair: (all(p.get("selection_pass", True) for p in pair),
                                            min(_peak_quality(p) for p in pair)))
        failures = []
    else:
        empty = {"frequency": 0.0, "amplitude": 0.0, "fraction": 0.0, "prominence": 0.0}
        d = min(difference, key=lambda p: abs(p["frequency"] - frequency), default=empty)
        g = min(gradient, key=lambda p: abs(p["frequency"] - frequency), default=empty)
        failures = ["candidate_frequency_pair"]
    for name, peak in (("difference", d), ("gradient", g)):
        failures.extend(name + "_" + code for code in _peak_failures(peak, PARAMETERS[f"{name}_amplitude_min"]))
    return d, g, failures


def _match_axes(horizontal, vertical, frequency: float):
    tolerance = PARAMETERS["frequency_tolerance"]
    def pairs(features):
        return [(d, g) for d in features[0] for g in features[1]
                if max(abs(p["frequency"] - frequency) for p in (d, g)) <= tolerance
                and abs(d["frequency"] - g["frequency"]) <= tolerance]
    quartets = [(*h, *v) for h in pairs(horizontal) for v in pairs(vertical)
                if max(p["frequency"] for p in (*h, *v)) - min(p["frequency"] for p in (*h, *v)) <= tolerance]
    if quartets:
        # Lock a compatible quartet using selection only, then confirm once.
        hd, hg, vd, vg = max(quartets, key=lambda quartet: (
            all(p.get("selection_pass", True) for p in quartet), min(_peak_quality(p) for p in quartet)))
        horizontal, vertical = ([hd], [hg]), ([vd], [vg])
    return _match_direction(horizontal, frequency), _match_direction(vertical, frequency)


def _legacy_match_direction(features: tuple[list[dict], list[dict]], frequency: float) -> tuple[dict, dict, bool]:
    difference, gradient = features
    tolerance = PARAMETERS["frequency_tolerance"]
    pairs = [(d, g) for d in difference for g in gradient
             if abs(d["frequency"] - frequency) <= tolerance
             and abs(g["frequency"] - frequency) <= tolerance
             and abs(d["frequency"] - g["frequency"]) <= tolerance]

    def passes(pair):
        return all(p["amplitude"] >= PARAMETERS[f"{kind}_amplitude_min"]
                   and p["fraction"] >= PARAMETERS["peak_fraction_min"]
                   and p["prominence"] >= PARAMETERS["peak_prominence_min"]
                   for kind, p in zip(("difference", "gradient"), pair))

    if not pairs:
        return {}, {}, False
    d, g = max(pairs, key=lambda pair: (passes(pair), min(_legacy_peak_quality(p) for p in pair)))
    return d, g, passes((d, g))


def _legacy_phase_matches(patch: np.ndarray, axis: int, pair: tuple[dict, dict]) -> tuple[dict, dict]:
    """Test the OLD explanation's locked statistic, not a newly favourable lag."""
    gradient = np.diff(patch, axis=axis)
    result = []
    for kind, old in zip(("difference", "gradient"), pair):
        statistic = old["statistic"]
        lag = None
        if kind == "difference":
            response = np.diff(gradient, axis=axis)
            if statistic == "difference_1":
                a = np.take(response, np.arange(response.shape[axis] - 1), axis=axis)
                b = np.take(response, np.arange(1, response.shape[axis]), axis=axis)
                response = (a + b) * 0.5
        else:
            response = gradient
            lag = int(statistic.rsplit("_", 1)[1])
        result.append(_statistic_peaks(_strip_curves(response, axis, lag),
                      _strip_curves(_normalize_response(response, axis), axis, lag), statistic,
                      PARAMETERS[f"{kind}_amplitude_min"], old["frequency"])[0])
    return tuple(result)


def _competition_resolution(confirmed: set[float], legacy: set[float], matches: dict) -> tuple[bool, list[dict]]:
    """A weak new score is not evidence against an old supported explanation."""
    details = []
    if len(confirmed) > 1:
        return True, [{"period_group": f, "resolution": "multiple_confirmed_periods"} for f in sorted(confirmed)]
    unresolved = False
    for frequency in sorted(legacy - confirmed):
        directions = []
        for peaks in matches[frequency]:
            signal = all(p.get("confirmation_has_signal", False) for p in peaks)
            contradiction = signal and any(p.get("phase_contradiction", False) for p in peaks)
            directions.append({"confirmation_has_signal": bool(signal),
                               "phase_contradiction": bool(contradiction),
                               "statistics": [
                                   {"statistic": p["statistic"], "frequency": p["frequency"],
                                    "phase_concentration": p["phase_concentration"],
                                    "confirmation_phase_deviations": p["confirmation_phase_deviations"],
                                    "phase_contradiction": p["phase_contradiction"],
                                    "confirmation_has_signal": p["confirmation_has_signal"],
                                    "strips": [{key: s[key] for key in
                                                ("amplitude", "prominence", "phase", "signal_pass")}
                                               for s in p["strips"]]}
                                   for p in peaks]})
        retract = (len(confirmed) == 1 and not PARAMETERS["legacy_competition_veto"]
                   and PARAMETERS["phase_confirmation_enabled"]
                   and all(d["confirmation_has_signal"] and d["phase_contradiction"] for d in directions))
        if retract:
            resolution = "retracted_two_axis_phase_contradiction"
        elif PARAMETERS["legacy_competition_veto"]:
            resolution = "retained_legacy_competition_veto"
        elif not all(d["confirmation_has_signal"] for d in directions):
            resolution = "retained_missing_or_weak_confirmation_signal"
        else:
            resolution = "retained_no_two_axis_phase_contradiction"
        details.append({"period_group": frequency, "legacy_supported": True,
                        "resolution": resolution, "directions": directions})
        unresolved |= not retract
    return bool(confirmed and unresolved), details


def _scale_groups(scales: list[float]) -> dict[float, list[float]]:
    """Anchored frequency clusters, not a transitive union of neighbouring bins."""
    groups = {}
    for scale in scales:
        # Insertion order is persistent. Later candidates cannot move an anchor
        # or transfer any historical votes between neighbouring groups.
        alias = round(min(scale, 1 - scale), 6)
        anchor = next((f for f in groups if abs(f - alias) <= PARAMETERS["frequency_tolerance"]), alias)
        groups.setdefault(anchor, []).append(scale)
    return groups


def _owned_features(features: tuple[list[dict], list[dict]], groups: dict, frequency: float) -> tuple[list[dict], list[dict]]:
    # First registered anchor owns a matching observation. Later anchors never
    # take it over, and overlapping windows cannot create duplicate period votes.
    tolerance = PARAMETERS["frequency_tolerance"]
    return tuple([p for p in bank if next((f for f in groups
                 if abs(p["frequency"] - f) <= tolerance), None) == frequency]
                 for bank in features)


def _unrepresented_legacy_periods(horizontal, vertical, groups: dict) -> list[dict]:
    details = []
    tolerance = PARAMETERS["frequency_tolerance"]
    for peak in horizontal[0]:
        frequency = peak["frequency"]
        if any(abs(frequency - f) <= tolerance for f in groups):
            continue
        if any(abs(frequency - d["period_group"]) <= tolerance for d in details):
            continue
        hd, hg, hp = _legacy_match_direction(horizontal, frequency)
        vd, vg, vp = _legacy_match_direction(vertical, frequency)
        if hp and vp and max(p["frequency"] for p in (hd, hg, vd, vg)) - min(
                p["frequency"] for p in (hd, hg, vd, vg)) <= tolerance:
            # No extra scale/reconstruction measurement or vote is created. An
            # untested auxiliary gate is not proof that this explanation failed.
            details.append({"period_group": frequency, "legacy_periodic_match": True,
                            "resolution": "retained_unproposed_legacy_period",
                            "auxiliary_status": "not_measured_within_candidate_budget"})
    return details


def _measure(patch: np.ndarray, scales: list[float]) -> tuple[dict, bool]:
    """Rows retain legacy metrics; bool means confounding, NOT scale ambiguity."""
    variance = float(np.var(patch))
    power, knee, knee_strength, concentration = _spectrum(patch)
    horizontal = _direction_features(patch, 1)
    vertical = _direction_features(patch, 0)
    legacy_horizontal = _legacy_direction_features(patch, 1)
    legacy_vertical = _legacy_direction_features(patch, 0)
    legacy_matches = {}
    block_ratio, block_period, block_phase = _block_effect(patch)
    texture = _texture_diagnostics(patch, power, concentration)
    confounders = ["periodic_texture"] if texture["confounded"] else []
    if block_ratio >= PARAMETERS["block_ratio_min"]:
        confounders.append("compression_block_phase")
    if float(patch.std()) < PARAMETERS["texture_std_min"]:
        confounders.append("low_texture")
    rows = {}
    groups = _scale_groups(scales)
    for frequency, members in groups.items():
        (hd, hg, hf), (vd, vg, vf) = _match_axes(_owned_features(horizontal, groups, frequency),
                                               _owned_features(vertical, groups, frequency), frequency)
        lhd, lhg, lhp = _legacy_match_direction(_owned_features(legacy_horizontal, groups, frequency), frequency)
        lvd, lvg, lvp = _legacy_match_direction(_owned_features(legacy_vertical, groups, frequency), frequency)
        legacy_pass = lhp and lvp
        if legacy_pass:
            legacy_frequencies = [p["frequency"] for p in (lhd, lhg, lvd, lvg)]
            legacy_pass = max(legacy_frequencies) - min(legacy_frequencies) <= PARAMETERS["frequency_tolerance"]
            legacy_matches[frequency] = ((lhd, lhg), (lvd, lvg))
        failures = ["horizontal_" + f for f in hf] + ["vertical_" + f for f in vf]
        # All four matched frequencies must agree; no axis/difference-only votes.
        matched_frequencies = [p["frequency"] for p in (hd, hg, vd, vg)]
        if max(matched_frequencies) - min(matched_frequencies) > PARAMETERS["frequency_tolerance"]:
            failures.append("direction_frequency_agreement")
        for scale in members:
            side = max(1, int(round(_PATCH * scale)))
            small = cv2.resize(patch, (side, side), interpolation=cv2.INTER_AREA)
            rebuilt = cv2.resize(small, (_PATCH, _PATCH), interpolation=cv2.INTER_CUBIC)
            error = float(np.mean((patch - rebuilt) ** 2) / max(variance, 1e-12))
            cutoff = 0.5 * scale
            high = float(power[_RADIUS >= cutoff].sum())
            inner = (_RADIUS >= cutoff * 0.75) & (_RADIUS < cutoff)
            outer = (_RADIUS >= cutoff) & (_RADIUS < cutoff * 1.25)
            drop = float(power[inner].mean() / max(float(power[outer].mean()), 1e-14))
            auxiliary_failures = []
            # A candidate-local cutoff is another spectral-drop measurement;
            # the strongest global radial knee need not lie on this scale.
            for failed, code in ((error > PARAMETERS["reconstruction_error_max"], "reconstruction_error"),
                                 (high > PARAMETERS["high_frequency_max"], "high_frequency"),
                                 (drop < PARAMETERS["cutoff_drop_min"], "cutoff_drop"),
                                 (max(knee_strength, float(np.log(max(drop, 1e-14))))
                                  < PARAMETERS["knee_strength_min"], "knee_strength")):
                if failed:
                    auxiliary_failures.append(code)
            rows[scale] = {
                "reconstruction_error": error, "high_frequency_ratio": high,
                "cutoff_drop": min(drop, 1e6), "knee_frequency": knee,
                "difference_periodicity": min(hd["fraction"], vd["fraction"]),
                "gradient_periodicity": min(hg["fraction"], vg["fraction"]),
                "difference_amplitude": min(hd["amplitude"], vd["amplitude"]),
                "gradient_amplitude": min(hg["amplitude"], vg["amplitude"]),
                "period_frequency": float(np.mean(matched_frequencies)),
                "horizontal_frequency": hd["frequency"], "vertical_frequency": vd["frequency"],
                "block_effect": block_ratio, "block_period": block_period, "block_phase": block_phase,
                "period_group": frequency, "periodic_match": not failures,
                "scale_ambiguous": len(members) > 1,
                "support": not failures and not auxiliary_failures,
                "legacy_support": bool(legacy_pass and not auxiliary_failures),
                "confounders": list(confounders),
                "failed_gates": failures + auxiliary_failures + confounders,
                "texture_diagnostics": texture,
                "peak_banks": {"horizontal": horizontal, "vertical": vertical},
            }
    supported_groups = {row["period_group"] for row in rows.values() if row["support"]}
    legacy_groups = {row["period_group"] for row in rows.values() if row["legacy_support"]}
    confirmations = {}
    if len(supported_groups) <= 1:
        for frequency in legacy_groups - supported_groups:
            hp, vp = legacy_matches[frequency]
            confirmations[frequency] = (_legacy_phase_matches(patch, 1, hp),
                                        _legacy_phase_matches(patch, 0, vp))
    competition, competition_details = _competition_resolution(supported_groups, legacy_groups, confirmations)
    unrepresented = _unrepresented_legacy_periods(legacy_horizontal, legacy_vertical, groups)
    competition |= bool(supported_groups and unrepresented)
    competition_details.extend(unrepresented)
    for row in rows.values():
        row["competition_diagnostics"] = competition_details
        if competition and row["support"]:
            row["confounders"].append("competing_period_groups")
            row["failed_gates"].append("competing_period_groups")
    alias_veto = False
    if not PARAMETERS["period_group_consensus"]:
        clusters = []
        for scale in sorted(s for s, row in rows.items() if row["support"]):
            if not clusters or scale - clusters[-1][-1] > PARAMETERS["frequency_tolerance"] * 2:
                clusters.append([scale])
            else:
                clusters[-1].append(scale)
        alias_veto = len(clusters) > 1
        if alias_veto:
            for row in rows.values():
                row["confounders"].append("ambiguous_scale_alias")
                row["failed_gates"].append("ambiguous_scale_alias")
    return rows, bool(confounders or competition or alias_veto)


def _descriptor(image: np.ndarray) -> np.ndarray:
    """256 sampled pixels, not a retained frame; no probabilistic independence."""
    ys = np.linspace(0, image.shape[0] - 1, 16, dtype=int)
    xs = np.linspace(0, image.shape[1] - 1, 16, dtype=int)
    return np.rint(image[np.ix_(ys, xs)]).astype(np.uint8)


def _duplicate(descriptor: np.ndarray, previous: list[np.ndarray]) -> bool:
    for other in previous:
        delta = descriptor.astype(np.float32) - other.astype(np.float32)
        if (float(np.mean(np.abs(delta))) <= PARAMETERS["duplicate_mae_max"]
                and float(np.sqrt(np.mean(delta * delta))) <= PARAMETERS["duplicate_rms_max"]):
            return True
    return False


def _select_scales(gray: np.ndarray, positions: list[tuple[int, int]],
                   existing: list[float] | None = None) -> list[float]:
    """Append bounded proposals without changing existing evidence-group anchors."""
    scales = list(existing or [])
    first_frame = not scales
    legacy = PARAMETERS["legacy_proposal_strategy"]

    def add_pair(scale):
        if not PARAMETERS["candidate_scale_min"] <= scale <= PARAMETERS["candidate_scale_max"]:
            return False
        frequency = round(min(scale, 1 - scale), 6)
        if any(abs(frequency - f) <= PARAMETERS["frequency_tolerance"] for f in _scale_groups(scales)):
            return False
        additions = sorted({round(scale, 6), round(1 - scale, 6)})
        if len(scales) + len(additions) > PARAMETERS["max_scales"]:
            return False
        scales.extend(additions)
        return True

    if first_frame:
        fixed = ((0.5, 1 / 3, 0.25, 480 / min(gray.shape), 720 / min(gray.shape)) if legacy
                 else tuple(PARAMETERS[f"fixed_scale_{i}"] for i in range(7)))
        for scale in fixed:
            add_pair(scale)
    proposals = []
    for index in np.linspace(0, len(positions) - 1,
                             min(PARAMETERS["proposal_regions"], len(positions)), dtype=int):
        y, x = positions[index]
        tile = gray[y:y + _PATCH, x:x + _PATCH].astype(np.float32)
        if float(tile.std()) < PARAMETERS["texture_std_min"]:
            continue
        for axis in (0, 1):
            features = _legacy_direction_features(tile, axis) if legacy else _direction_features(tile, axis)
            for kind, bank in zip(("difference", "gradient"), features):
                for peak in bank:
                    if legacy:
                        eligible = (peak["amplitude"] >= PARAMETERS[f"{kind}_amplitude_min"]
                                    and peak["fraction"] >= PARAMETERS["peak_fraction_min"]
                                    and peak["prominence"] >= PARAMETERS["peak_prominence_min"])
                        quality = _legacy_peak_quality(peak)
                    else:
                        eligible = peak.get("selection_pass", False)
                        quality = _peak_quality(peak)
                    if eligible:
                        proposals.append((quality, peak["frequency"]))
    added = 0
    for _, frequency in sorted(proposals, reverse=True):
        if first_frame and not legacy and added >= PARAMETERS["first_frame_proposal_pairs"]:
            break
        added += int(add_pair(frequency))
    return scales


_METRICS = ("reconstruction_error", "high_frequency_ratio", "cutoff_drop", "knee_frequency",
            "difference_periodicity", "gradient_periodicity", "difference_amplitude",
            "gradient_amplitude", "period_frequency", "horizontal_frequency",
            "vertical_frequency", "block_effect")


def _validation_state() -> dict:
    """Only the external verifier may authorize a verdict; failures stay closed."""
    fallback = {"status": "uncalibrated", "automatic_decision_enabled": False,
                "scope": SCOPE, "reason": "validation_unavailable"}
    try:
        from .upscale_validation import validation_state
        state = validation_state(ALGORITHM_VERSION, parameter_digest(), SCOPE)
        if (not isinstance(state, dict) or state.get("scope") != SCOPE
                or not isinstance(state.get("status"), str)
                or not isinstance(state.get("reason"), str)
                or type(state.get("automatic_decision_enabled")) is not bool):
            fallback["reason"] = "invalid_validation_state"
            state = fallback
    except Exception:
        state = fallback
    return {**copy.deepcopy(state), "parameter_digest": parameter_digest()}


def _calibration_gate() -> bool:
    return _validation_state()["automatic_decision_enabled"]


def _validate_parameters() -> None:
    """Budgets are configurable downward, safety minima cannot be weakened."""
    ablations = {"period_group_consensus", "local_repeat_peak_required", "candidate_conditioned_peaks",
                 "normalization_enabled", "phase_confirmation_enabled", "fraction_gate_enabled",
                 "legacy_competition_veto", "legacy_proposal_strategy"}
    zero_allowed = ablations | {"selection_strip_parity"}
    if set(PARAMETERS) != set(_DEFAULT_PARAMETERS):
        raise ValueError("Missing or unknown interpolation parameter")
    if any(not isinstance(value, (float, int)) or isinstance(value, bool)
           or not np.isfinite(value) or (value <= 0 and key not in zero_allowed)
           for key, value in PARAMETERS.items()):
        raise ValueError("Invalid interpolation parameter")
    if any(type(PARAMETERS[key]) is not int or PARAMETERS[key] not in (0, 1) for key in ablations):
        raise ValueError("Invalid development ablation")
    bounds = {
        "max_frames": (1, _MAX_FRAMES), "max_patches_per_frame": (1, _MAX_PATCHES),
        "max_scales": (1, _MAX_SCALES), "max_pixels": (1, _MAX_PIXELS), "max_side": (1, _MAX_SIDE),
        "min_frames": (_MIN_FRAMES, _MAX_FRAMES), "min_patches": (_MIN_PATCHES, 192),
        "min_regions": (4, _MAX_PATCHES), "min_frame_patches": (4, _MAX_PATCHES),
        "peaks_per_curve": (1, 4), "peaks_per_direction": (1, 8),
        "proposal_frames": (1, 3), "proposal_regions": (1, 4),
        "diagnostic_patches_per_frame": (1, 3),
        "scalar_diagnostic_patches_per_frame": (1, _MAX_PATCHES),
        "normalization_window": (33, 65), "first_frame_proposal_pairs": (1, 1),
        "strip_count": (4, 4), "strip_width": (64, 64), "selection_strip_parity": (0, 0),
        "minimum_passing_strips": (3, 4), "local_peak_radius": (1, 1),
        "local_guard_radius": (2, 2), "local_background_radius": (10, 10),
        "local_background_min_points": (8, 8),
        "gradient_lag_1": (1, 1), "gradient_lag_2": (2, 2), "gradient_lag_3": (3, 3),
        "repeat_lag_max": (2, 32), "spectrum_top_bins": (1, _PATCH * _PATCH),
        "spectrum_ring_flank_bins": (1, 4),
    }
    for key, (low, high) in bounds.items():
        if type(PARAMETERS[key]) is not int or not low <= PARAMETERS[key] <= high:
            raise ValueError(f"Out-of-bounds interpolation parameter: {key}")
    for key, low in (("frame_consistency_min", 0.75), ("patch_consistency_min", 0.5),
                     ("frame_support_fraction", 0.5), ("input_frame_consistency_min", 0.75),
                     ("phase_concentration_min", 0.85)):
        if not low <= PARAMETERS[key] <= 1:
            raise ValueError(f"Unsafe interpolation evidence threshold: {key}")
    if PARAMETERS["normalization_window"] not in (33, 49, 65):
        raise ValueError("Unregistered normalization window")
    if PARAMETERS["phase_confirmation_max"] > np.pi / 4:
        raise ValueError("Unsafe phase confirmation threshold")
    fixed = (0.5, 1 / 3, 2 / 3, 0.25, 0.75, 0.4, 0.6)
    if any(PARAMETERS[f"fixed_scale_{i}"] != value for i, value in enumerate(fixed)):
        raise ValueError("Fixed candidate coverage changed")
    if not 0 < PARAMETERS["candidate_scale_min"] < 0.5 < PARAMETERS["candidate_scale_max"] < 1:
        raise ValueError("Invalid interpolation candidate interval")


class UpscaleAccumulator:
    """Original-size grayscale frames; bounded descriptors/scalars only.

    Votes belong to a compatible periodic evidence group, not to its individual
    scale interpretations. Every group must independently meet all minima.
    """

    def __init__(self):
        _validate_parameters()
        self._measurement_parameter_digest = parameter_digest()
        self._parameter_drift = False
        self._scales: dict[float, dict] = {}
        self._groups: dict[float, dict] = {}
        self._candidate_scales: list[float] = []
        self.valid_frames = self.valid_patches = self.input_frames = 0
        self._frame_descriptors: list[np.ndarray] = []
        self._patch_descriptors: list[np.ndarray] = []
        self._shape = None
        self._mixed_shape = False
        self._rejections = Counter()
        self._failed_gates = Counter()
        self._regions: set[tuple[int, int]] = set()
        self._frame_logs: list[dict] = []

    def add_frame(self, gray: np.ndarray) -> None:
        if parameter_digest() != self._measurement_parameter_digest:
            self._parameter_drift = True
            return
        if self.input_frames >= PARAMETERS["max_frames"]:
            self._rejections["frame_budget_exhausted"] += 1
            return
        self.input_frames += 1
        before = self._rejections.copy()
        log = {"frame": self.input_frames, "valid_patches": 0, "supporting_patches": 0,
               "confounded_patches": 0, "ambiguous_scale_patches": 0,
               "groups": [], "patch_samples": [], "patches": [], "failed_gates": {}}
        try:
            self._add_frame(gray, log)
        except Exception:
            # Partial frame evidence is not committed. Calibration must treat
            # this explicit error as a hard failure, not a normal abstention.
            self._rejections["measurement_error"] += 1
            log["measurement_error"] = True
        log["rejections"] = dict(sorted((self._rejections - before).items()))
        self._frame_logs.append(log)

    def _add_frame(self, gray: np.ndarray, log: dict) -> None:
        if (not isinstance(gray, np.ndarray) or gray.ndim != 2
                or gray.dtype.kind not in "uif" or min(gray.shape, default=0) < _PATCH):
            self._rejections["invalid_frame"] += 1
            return
        if gray.size > PARAMETERS["max_pixels"] or max(gray.shape) > PARAMETERS["max_side"]:
            self._rejections["oversized_frame"] += 1
            return
        if not np.isfinite(gray).all() or float(gray.min()) < 0 or float(gray.max()) > 255:
            self._rejections["invalid_frame"] += 1
            return
        height, width = gray.shape
        if self._shape is None:
            self._shape = gray.shape
        elif self._shape != gray.shape:
            self._mixed_shape = True
            self._rejections["mixed_frame_shape"] += 1
            return
        descriptor = _descriptor(gray)
        if _duplicate(descriptor, self._frame_descriptors):
            self._rejections["duplicate_frame"] += 1
            return
        self._frame_descriptors.append(descriptor)
        ys = np.linspace(0, height - _PATCH, height // _PATCH, dtype=int)
        xs = np.linspace(0, width - _PATCH, width // _PATCH, dtype=int)
        count = len(ys) * len(xs)
        selected = np.linspace(0, count - 1, min(PARAMETERS["max_patches_per_frame"], count), dtype=int)
        positions = [(int(ys[i // len(xs)]), int(xs[i % len(xs)])) for i in selected]
        if len(self._frame_descriptors) <= PARAMETERS["proposal_frames"]:
            self._candidate_scales = _select_scales(gray, positions, self._candidate_scales)
        log["candidate_scales"] = list(self._candidate_scales)
        frame_rows = {}
        scale_regions = {}
        group_votes = {}
        new_descriptors = []
        regions = set()
        rejections = Counter()
        failures = Counter()
        for y, x in positions:
            patch_log = {"region": [y, x], "supported_groups": [], "unconfounded_groups": [],
                         "failed_gates": [], "skipped": None}
            if len(log["patches"]) < PARAMETERS["scalar_diagnostic_patches_per_frame"]:
                log["patches"].append(patch_log)
            tile = gray[y:y + _PATCH, x:x + _PATCH].astype(np.float32)
            if float(tile.std()) < PARAMETERS["texture_std_min"]:
                rejections["low_texture"] += 1
                patch_log["skipped"] = "low_texture"
                continue
            patch_descriptor = _descriptor(tile)
            if _duplicate(patch_descriptor, self._patch_descriptors + new_descriptors):
                rejections["duplicate_patch"] += 1
                patch_log["skipped"] = "duplicate_patch"
                continue
            rows, _ = _measure(tile, self._candidate_scales)
            if not rows or any(not np.isfinite(row[m]) for row in rows.values() for m in _METRICS):
                raise ValueError("Empty/nonfinite diagnostic")
            for scale, row in rows.items():
                frame_rows.setdefault(scale, []).append(row)
            patch_confounders = {c for row in rows.values() for c in row["confounders"]}
            rejections.update(patch_confounders)
            # A gate is counted at most once per patch, not once per alias.
            failures.update({c for row in rows.values() for c in row["failed_gates"]})
            supported = {row["period_group"] for row in rows.values() if row["support"]}
            clear = {row["period_group"] for row in rows.values()
                     if row["support"] and not row["confounders"]}
            if len(clear) > 1:
                # Defense in depth: mocked/future measurement implementations
                # must not merge mutually incompatible periods into a vote.
                clear.clear()
                rejections["competing_period_groups"] += 1
            for scale, row in rows.items():
                if row["support"] and not row["confounders"] and row["period_group"] in clear:
                    scale_regions.setdefault(scale, set()).add((y, x))
            patch_log.update(supported_groups=sorted(supported), unconfounded_groups=sorted(clear),
                             failed_gates=sorted({c for row in rows.values() for c in row["failed_gates"]}),
                             competition=next(iter(rows.values())).get("competition_diagnostics", []))
            for frequency in supported:
                vote = group_votes.setdefault(frequency, {"support": set(), "clear": set()})
                vote["support"].add((y, x))
                if frequency in clear:
                    vote["clear"].add((y, x))
            ambiguous = any(row["periodic_match"] and row["scale_ambiguous"] for row in rows.values())
            log["supporting_patches"] += bool(clear)
            log["confounded_patches"] += bool(patch_confounders or len(supported) > 1)
            log["ambiguous_scale_patches"] += ambiguous
            if len(log["patch_samples"]) < PARAMETERS["diagnostic_patches_per_frame"]:
                first = next(iter(rows.values()))
                log["patch_samples"].append({
                    "region": [y, x], "texture": first["texture_diagnostics"],
                    "peak_banks": first["peak_banks"],
                    "supported_groups": sorted(supported), "unconfounded_groups": sorted(clear),
                    "scale_ambiguous": ambiguous,
                    "candidates": [{"scale": s, "period_group": row["period_group"],
                                    "support": row["support"], "failed_gates": list(row["failed_gates"])}
                                   for s, row in sorted(rows.items())],
                })
            new_descriptors.append(patch_descriptor)
            regions.add((y, x))
        self._rejections.update(rejections)
        self._failed_gates.update(failures)
        log["failed_gates"] = dict(sorted(failures.items()))
        if not new_descriptors:
            self._rejections["no_usable_patch"] += 1
            return
        self._patch_descriptors.extend(new_descriptors)
        self._regions.update(regions)
        self.valid_frames += 1
        self.valid_patches += len(new_descriptors)
        log["valid_patches"] = len(new_descriptors)
        minimum = max(PARAMETERS["min_frame_patches"],
                      len(new_descriptors) * PARAMETERS["frame_support_fraction"])
        for frequency, votes in group_votes.items():
            state = self._groups.setdefault(frequency, {"supporting_frames": 0, "supporting_patches": 0,
                                                       "clear_frames": 0, "clear_patches": 0, "regions": set()})
            support, clear = len(votes["support"]), len(votes["clear"])
            state["supporting_frames"] += int(support >= minimum)
            state["supporting_patches"] += support
            state["clear_frames"] += int(clear >= minimum)
            state["clear_patches"] += clear
            state["regions"].update(votes["clear"])
            log["groups"].append({"period_frequency": frequency, "supporting_patches": support,
                                  "unconfounded_patches": clear, "supports_frame": clear >= minimum})
        for scale, rows in frame_rows.items():
            state = self._scales.setdefault(scale, {
                "frames": 0, "patches": 0, "sums": np.zeros(len(_METRICS)),
                "supporting_frames": 0, "supporting_patches": 0,
                "clear_supporting_frames": 0, "clear_supporting_patches": 0,
                "period_group": rows[0]["period_group"], "regions": set(),
            })
            state["regions"].update(scale_regions.get(scale, set()))
            supported = sum(row["support"] for row in rows)
            clear = len(scale_regions.get(scale, set()))
            state["frames"] += 1
            state["patches"] += len(rows)
            state["sums"] += np.array([[row[m] for m in _METRICS] for row in rows]).sum(axis=0)
            state["supporting_patches"] += supported
            state["supporting_frames"] += int(supported >= minimum)
            state["clear_supporting_frames"] += int(clear >= minimum)
            state["clear_supporting_patches"] += clear

    def _consistent(self, frames: int, patches: int, regions: int) -> bool:
        return bool(frames >= PARAMETERS["min_frames"] and patches >= PARAMETERS["min_patches"]
                    and regions >= PARAMETERS["min_regions"]
                    and frames / max(self.valid_frames, 1) >= PARAMETERS["frame_consistency_min"]
                    and frames / max(self.input_frames, 1) >= PARAMETERS["input_frame_consistency_min"]
                    and patches / max(self.valid_patches, 1) >= PARAMETERS["patch_consistency_min"])

    def result(self) -> dict:
        memberships = _scale_groups(self._candidate_scales)
        groups = []
        for frequency, state in sorted(self._groups.items()):
            groups.append({"period_frequency": frequency, "candidate_scales": sorted(memberships[frequency]),
                           "supporting_frames": state["supporting_frames"],
                           "supporting_patches": state["supporting_patches"],
                           "unconfounded_frames": state["clear_frames"],
                           "unconfounded_patches": state["clear_patches"],
                           "supporting_regions": len(state["regions"]),
                           "consistent_evidence": self._consistent(state["clear_frames"], state["clear_patches"],
                                                                  len(state["regions"]))})
        scales = []
        for scale, state in sorted(self._scales.items()):
            means = state["sums"] / state["patches"]
            group = self._groups.get(state["period_group"], {"regions": set()})
            scales.append({
                "scale": float(scale), "valid_frames": state["frames"], "valid_patches": state["patches"],
                "nonduplicate_frames": state["frames"], "nonduplicate_patches": state["patches"],
                **{name: round(float(value), 6) for name, value in zip(_METRICS, means)},
                "supporting_frames": state["supporting_frames"], "supporting_patches": state["supporting_patches"],
                "consistent_evidence": self._consistent(state["clear_supporting_frames"],
                                                        state["clear_supporting_patches"], len(state["regions"])),
                "supporting_regions": len(state["regions"]),
                "unconfounded_frames": state["clear_supporting_frames"],
                "unconfounded_patches": state["clear_supporting_patches"], "period_group": state["period_group"],
            })
        codes = []
        if (self.valid_frames < PARAMETERS["min_frames"] or self.valid_patches < PARAMETERS["min_patches"]
                or len(self._regions) < PARAMETERS["min_regions"]):
            codes.append("insufficient_nonduplicate_samples")
        if self._mixed_shape:
            codes.append("mixed_frame_shape")
        if self._rejections["measurement_error"]:
            codes.append("measurement_error")
        if parameter_digest() != self._measurement_parameter_digest:
            self._parameter_drift = True
        if self._parameter_drift:
            codes.append("parameter_drift")
        candidates = [group for group in groups if group["consistent_evidence"]]
        if len(candidates) > 1:
            codes.append("incompatible_period_groups")
        if not candidates:
            codes.append("no_consistent_periodic_evidence")
        evidence_eligible = bool(len(candidates) == 1 and not codes)
        interpretations = sorted(candidates[0]["candidate_scales"]) if evidence_eligible else []
        scale_state = "unavailable" if not interpretations else "unique" if len(interpretations) == 1 else "ambiguous"
        calibration = ({"status": "uncalibrated", "automatic_decision_enabled": False,
                        "scope": SCOPE, "reason": "measurement_parameter_drift",
                        "parameter_digest": self._measurement_parameter_digest}
                       if self._parameter_drift else _validation_state())
        gate = calibration["automatic_decision_enabled"]
        if not gate:
            codes.append("calibration_gate_closed")
        descriptions = {
            "insufficient_nonduplicate_samples": "有效采样不足：至少需要 4 个去重后帧、16 个图块及 4 个空间区域。",
            "mixed_frame_shape": "帧尺寸不一致，不能建立单一视频尺度结论。",
            "measurement_error": "度量异常，已安全弃权；不影响原质量评分，验证必须计为失败。",
            "parameter_drift": "度量期间或产出结果时参数不一致，不能将旧证据绑定到当前配置。",
            "incompatible_period_groups": "多个互不相容的周期证据组，不能跨区域并集计票。",
            "no_consistent_periodic_evidence": "未形成无混淆的跨帧/区域周期证据；不能据此证明原生。",
            "calibration_gate_closed": "外部验证凭证缺失、未通过或不匹配，suspected 已禁用；仅报告指标。",
        }
        reasons = [descriptions[c] for c in codes]
        if self._rejections["periodic_texture"] or self._rejections["compression_block_phase"]:
            reasons.append("周期纹理或 4/8/16 像素块边界混淆图块已弃权，没有屏蔽频率后强行判定。")
        if self._rejections["duplicate_frame"] or self._rejections["duplicate_patch"]:
            reasons.append("重复/近重复帧或图块不重复计票；去重不代表统计学独立。")
        if evidence_eligible:
            reasons.append("存在同周期证据组跨区域、去重后帧的一致插值证据；不是来源或原生尺寸证明。")
        if scale_state == "ambiguous":
            reasons.append("互补比例共享同一周期证据，仅计一票；无法唯一估计比例，不反推来源尺寸。")
        return {
            "status": "suspected" if evidence_eligible and gate else "insufficient_evidence",
            "algorithm_version": ALGORITHM_VERSION, "input_frames": self.input_frames,
            "valid_frames": self.valid_frames, "valid_patches": self.valid_patches,
            "nonduplicate_frames": self.valid_frames, "nonduplicate_patches": self.valid_patches,
            "nonduplicate_regions": len(self._regions),
            "duplicate_frames": self._rejections["duplicate_frame"],
            "duplicate_patches": self._rejections["duplicate_patch"],
            "skipped": dict(sorted(self._rejections.items())), "rejection_reasons": codes,
            "diagnostic_failed": bool(self._rejections["measurement_error"] or self._parameter_drift),
            "measurement_parameter_digest": self._measurement_parameter_digest,
            "evidence_eligible": evidence_eligible, "calibration": calibration,
            "interpolation_evidence": {"status": "supported" if evidence_eligible else "insufficient_evidence",
                                       "groups": groups},
            "scale_estimation": {"status": scale_state, "candidates": interpretations,
                                 "estimated_source_size": None,
                                 "reason": "周期的尺度解释，不鉴定来源尺寸；复原误差不用于强选比例。"},
            "diagnostics": {"failed_gates": dict(sorted(self._failed_gates.items())),
                            "frames": copy.deepcopy(self._frame_logs)},
            "scales": scales, "reasons": reasons, "limitations": LIMITATIONS,
        }


def summarize_upscale(items: list[dict]) -> dict:
    """Legacy clear statuses survive only unanimous input, never unknown votes."""
    counts = {s: 0 for s in ("suspected", "no_obvious_signs", "insufficient_evidence")}
    normalized = []
    for item in items:
        item = item if isinstance(item, dict) else {}
        analysis = item.get("analysis")
        analysis = copy.deepcopy(analysis) if isinstance(analysis, dict) else {}
        status = analysis.get("status")
        if not isinstance(status, str) or status not in counts:
            status = "insufficient_evidence"
            analysis["status"] = status
        counts[status] += 1
        normalized.append({**item, "analysis": analysis})
    status = "insufficient_evidence"
    if counts["suspected"]:
        status = "suspected"
    elif normalized and counts["no_obvious_signs"] == len(normalized):
        status = "no_obvious_signs"
    return {"status": status, "counts": counts, "items": normalized,
            "limitations": LIMITATIONS}
