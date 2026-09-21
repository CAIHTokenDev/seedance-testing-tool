"""视频分析：ffprobe 元数据核验 + OpenCV 抽帧质量指标。

- probe_metadata(path): 宽/高/时长/帧率/码率/编码（ffprobe，需安装 ffmpeg）
- analyze_frames(path): 抽帧计算清晰度（Laplacian 方差）、色彩、运动幅度
- analyze_video(path): 合并两者，输出统一 dict

ffprobe 不在 PATH 时给出清晰报错（用户自装 ffmpeg）。
"""
from __future__ import annotations

import json
import shutil
import subprocess
from dataclasses import dataclass, field, asdict
from pathlib import Path
from typing import Any, Dict, List, Optional

import cv2
import numpy as np


class ProbeError(RuntimeError):
    pass


FFPROBE_HINT = (
    "未找到 ffprobe。请先安装 ffmpeg（含 ffprobe）并加入 PATH：\n"
    "  winget install ffmpeg\n"
    "若刚装完仍提示未找到：老终端不会自动刷新 PATH，重开终端（或重启 VSCode）后再试。\n"
    "或下载 https://www.gyan.dev/ffmpeg/builds/ 后将 bin 加入 PATH。"
)

_FFPROBE_CACHE: Optional[str] = None


def _find_ffprobe() -> Optional[str]:
    """定位 ffprobe：先查 PATH，再查常见安装位置。

    winget 装完只改注册表 PATH，装之前就开着的终端/VSCode 看不到新值——
    这里主动探测 WinGet Links / Gyan.FFmpeg 包目录等位置，老会话也能用。
    """
    global _FFPROBE_CACHE
    if _FFPROBE_CACHE is not None:
        return _FFPROBE_CACHE or None
    exe = shutil.which("ffprobe")
    if not exe:
        import os
        cands = []
        local = os.environ.get("LOCALAPPDATA", "")
        if local:
            wg = Path(local) / "Microsoft" / "WinGet"
            cands.append(wg / "Links" / "ffprobe.exe")
            cands.extend(sorted(          # 多版本共存时取目录名最新的
                wg.glob("Packages/Gyan.FFmpeg*/ffmpeg-*/bin/ffprobe.exe"),
                key=lambda p: p.as_posix(), reverse=True))
        cands += [Path(r"C:\ffmpeg\bin\ffprobe.exe"),
                  Path(r"C:\ProgramData\chocolatey\bin\ffprobe.exe")]
        for c in cands:
            if c.is_file():
                exe = str(c)
                break
    _FFPROBE_CACHE = exe or ""
    return exe


def require_ffprobe() -> None:
    """真实渠道质检前的强制检查：ffprobe 必须可用。"""
    if not _find_ffprobe():
        raise ProbeError(FFPROBE_HINT)


def probe_metadata(path: str) -> Dict[str, Any]:
    """优先 ffprobe；不可用时回退 OpenCV（元数据缺码率/编码，用文件大小估算）。

    回退结果带 probe_source="opencv-fallback" 标记。真实渠道质检仍以 ffprobe 为准
    （run.py 对非 demo 运行强制检查 ffprobe）。
    """
    exe = _find_ffprobe()
    if exe:
        return _probe_with_ffprobe(path, exe)
    return _probe_with_cv2(path)


def _probe_with_cv2(path: str) -> Dict[str, Any]:
    p = Path(path)
    cap = cv2.VideoCapture(str(p))
    if not cap.isOpened():
        raise ProbeError(f"无法打开视频: {path}")
    try:
        fps = cap.get(cv2.CAP_PROP_FPS) or 0.0
        frames = cap.get(cv2.CAP_PROP_FRAME_COUNT) or 0
        duration = frames / fps if fps > 0 and frames > 0 else 0.0
        width = int(cap.get(cv2.CAP_PROP_FRAME_WIDTH)) or None
        height = int(cap.get(cv2.CAP_PROP_FRAME_HEIGHT)) or None
    finally:
        cap.release()
    size = p.stat().st_size if p.exists() else None
    bitrate_kbps = None
    if size and duration > 0:
        bitrate_kbps = round(size * 8 / duration / 1000.0, 1)
    return {
        "width": width,
        "height": height,
        "duration_s": round(duration, 3) if duration else None,
        "fps": round(fps, 3) if fps else None,
        "bitrate_kbps": bitrate_kbps,   # 由文件大小估算
        "codec": None,
        "pix_fmt": None,
        "nb_frames": int(frames) if frames else None,
        "size_bytes": size,
        "probe_source": "opencv-fallback",
    }


def _probe_with_ffprobe(path: str, exe: str) -> Dict[str, Any]:
    cmd = [
        exe, "-v", "error",
        "-print_format", "json",
        "-show_format", "-show_streams",
        str(path),
    ]
    try:
        # ffprobe 的 JSON 输出恒为 UTF-8（format.filename 含中文路径）；
        # 中文 Windows 上 text=True 不指定 encoding 会按 GBK 解码，readerthread
        # 直接 UnicodeDecodeError 崩掉且 stdout 变 None（表面症状"未找到视频流"）
        out = subprocess.run(cmd, capture_output=True, text=True, timeout=60,
                             encoding="utf-8", errors="replace")
    except subprocess.TimeoutExpired:
        raise ProbeError(f"ffprobe 超时: {path}")
    if out.returncode != 0:
        raise ProbeError(f"ffprobe 失败: {out.stderr.strip()[:300]}")
    try:
        data = json.loads(out.stdout or "{}")
    except json.JSONDecodeError:
        raise ProbeError("ffprobe 输出无法解析为 JSON")

    fmt = data.get("format", {}) or {}
    vstream = None
    for s in data.get("streams", []) or []:
        if s.get("codec_type") == "video":
            vstream = s
            break
    if vstream is None:
        raise ProbeError("未找到视频流")

    # 帧率可能是 "24/1" 或 "24000/1001"
    def parse_fps(r: str) -> Optional[float]:
        try:
            if not r:
                return None
            if "/" in r:
                num, den = r.split("/", 1)
                den = float(den)
                return float(num) / den if den else None
            return float(r)
        except Exception:
            return None

    fps = parse_fps(vstream.get("avg_frame_rate")) or parse_fps(vstream.get("r_frame_rate"))
    duration = None
    for cand in (vstream.get("duration"), fmt.get("duration")):
        try:
            if cand is not None:
                duration = float(cand)
                break
        except Exception:
            pass
    # 码率：优先流级，其次容器级
    bitrate = None
    for cand in (vstream.get("bit_rate"), fmt.get("bit_rate")):
        try:
            if cand is not None:
                bitrate = float(cand)
                break
        except Exception:
            pass

    return {
        "width": vstream.get("width"),
        "height": vstream.get("height"),
        "duration_s": round(duration, 3) if duration is not None else None,
        "fps": round(fps, 3) if fps is not None else None,
        "bitrate_kbps": round(bitrate / 1000.0, 1) if bitrate is not None else None,
        "codec": vstream.get("codec_name"),
        "pix_fmt": vstream.get("pix_fmt"),
        "nb_frames": vstream.get("nb_frames"),
        "size_bytes": int(fmt.get("size")) if fmt.get("size") else None,
    }


@dataclass
class FrameMetrics:
    sharpness: float = 0.0          # Laplacian 方差（清晰度，越高越清晰）
    brightness: float = 0.0         # 平均亮度
    contrast: float = 0.0           # 灰度标准差
    colorfulness: float = 0.0       # Hasler-Süsstrunk 色彩丰富度
    motion: float = 0.0             # 相邻帧平均差（运动幅度）
    n_frames: int = 0
    frames: List[str] = field(default_factory=list)  # 抽帧保存路径（相对）


def _colorfulness(img_bgr: np.ndarray) -> float:
    (B, G, R) = cv2.split(img_bgr.astype("float"))
    rg = R - G
    yb = 0.5 * (R + G) - B
    std_rg, std_yb = np.std(rg), np.std(yb)
    mean_rg, mean_yb = np.mean(rg), np.mean(yb)
    return float(np.sqrt(std_rg ** 2 + std_yb ** 2) + 0.3 * np.sqrt(mean_rg ** 2 + mean_yb ** 2))


def analyze_frames(path: str, n_samples: int = 8,
                   frames_dir: Optional[str] = None,
                   frame_prefix: str = "frame", diagnostics: Optional[Dict] = None) -> FrameMetrics:
    cap = cv2.VideoCapture(str(path))
    if not cap.isOpened():
        raise ProbeError(f"无法打开视频: {path}")
    total = int(cap.get(cv2.CAP_PROP_FRAME_COUNT)) or 0
    if total <= 0:
        # 兜底：顺序读取
        total = n_samples * 30
    idxs = np.linspace(0, max(0, total - 1), num=min(n_samples, max(1, total))).astype(int)
    if diagnostics:
        diagnostics["sampling"] = {"requested_indices": [int(i) for i in idxs],
                                   "decoded_indices": [], "decode_failures": 0}

    sharp_vals, bright_vals, contrast_vals, color_vals = [], [], [], []
    prev_gray = None
    motion_vals = []
    saved: List[str] = []
    if frames_dir:
        Path(frames_dir).mkdir(parents=True, exist_ok=True)

    got = 0
    for fi in idxs:
        cap.set(cv2.CAP_PROP_POS_FRAMES, int(fi))
        ok, frame = cap.read()
        if not ok or frame is None:
            if diagnostics:
                diagnostics["sampling"]["decode_failures"] += 1
            continue
        got += 1
        if diagnostics:
            diagnostics["sampling"]["decoded_indices"].append(int(fi))
        gray = cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY)
        if diagnostics and not diagnostics.get("failed"):
            try:
                diagnostics["upscale"].add_frame(gray)
            except Exception:
                diagnostics["failed"] = True  # 新诊断故障不影响原出片和质量分。
        sharp_vals.append(float(cv2.Laplacian(gray, cv2.CV_64F).var()))
        bright_vals.append(float(np.mean(gray)))
        contrast_vals.append(float(np.std(gray)))
        color_vals.append(_colorfulness(frame))
        if prev_gray is not None:
            motion_vals.append(float(np.mean(cv2.absdiff(gray, prev_gray))))
        prev_gray = gray
        if frames_dir:
            fp = Path(frames_dir) / f"{frame_prefix}_{got:02d}.jpg"
            try:
                # cv2.imwrite 在 Windows 上不支持非 ASCII 路径，改用 imencode + Python IO
                ok2, buf = cv2.imencode(".jpg", frame)
                if ok2:
                    fp.write_bytes(buf.tobytes())
                    saved.append(fp.name)
            except Exception:
                pass  # 抽帧保存失败不影响指标
    cap.release()

    def avg(xs):
        return float(np.mean(xs)) if xs else 0.0

    return FrameMetrics(
        sharpness=round(avg(sharp_vals), 2),
        brightness=round(avg(bright_vals), 2),
        contrast=round(avg(contrast_vals), 2),
        colorfulness=round(avg(color_vals), 2),
        motion=round(avg(motion_vals), 3),
        n_frames=got,
        frames=saved,
    )


def analyze_video(path: str, frames_dir: Optional[str] = None,
                  frame_prefix: str = "frame", *, detect_upscale: bool = False) -> Dict[str, Any]:
    meta = probe_metadata(path)
    diagnostics = {}
    if detect_upscale:
        from .upscale import UpscaleAccumulator, ALGORITHM_VERSION, LIMITATIONS
        try:
            diagnostics["upscale"] = UpscaleAccumulator()
        except Exception:
            diagnostics["failed"] = True
    fm = analyze_frames(path, frames_dir=frames_dir, frame_prefix=frame_prefix,
                        diagnostics=diagnostics)
    out = dict(meta)
    out["quality"] = asdict(fm)
    if not detect_upscale:
        return out
    try:
        sampling = diagnostics.get("sampling", {})
        requested = sampling.get("requested_indices", [])
        if (not requested or sampling.get("decode_failures", 0)
                or sampling.get("decoded_indices") != requested
                or fm.n_frames != len(requested)):
            diagnostics["failed"] = True
        if diagnostics.get("failed"):
            raise RuntimeError("diagnostic failed")
        out["upscale_risk"] = diagnostics["upscale"].result()
    except Exception:
        calibration = {"status": "uncalibrated", "automatic_decision_enabled": False}
        try:
            from .upscale import parameter_digest, SCOPE
            from .upscale_validation import validation_state
            calibration = validation_state(ALGORITHM_VERSION, parameter_digest(), SCOPE)
        except Exception:
            pass  # 校验器故障同样不能影响质量分析，也不能冒充已经验证。
        out["upscale_risk"] = {
            "status": "insufficient_evidence", "algorithm_version": ALGORITHM_VERSION,
            "valid_frames": 0, "valid_patches": 0, "scales": [],
            "evidence_eligible": False, "diagnostic_failed": True, "calibration": calibration,
            "reasons": ["诊断处理失败；不影响原出片结果和质量评分。"], "limitations": LIMITATIONS,
        }
    out["upscale_risk"]["sampling"] = diagnostics.get("sampling", {})
    return out
