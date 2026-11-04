"""视频分析：ffprobe 元数据核验 + OpenCV 抽帧质量指标。

- probe_metadata(path): 宽/高/时长/帧率/码率/编码（ffprobe，需安装 ffmpeg）
- analyze_frames(path): 抽帧计算清晰度（Laplacian 方差）、色彩、运动幅度
- analyze_video(path): 合并两者，输出统一 dict

ffprobe 不在 PATH 时给出清晰报错（用户自装 ffmpeg）。

外部二进制路径与 OpenCV 线程数由入口脚本经 configure() 覆盖：平台侧把它们做成
配置项（弱服务器需要限制 OpenCV 线程数，且 ffmpeg 常不在 PATH）。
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


# ======================== 运行时配置（入口脚本调用 configure） ========================

FFPROBE_PATH: Optional[str] = None  # 显式指定 ffprobe 绝对路径；None = 自动探测
# ffmpeg 目前不参与分析链路（抽帧走 OpenCV，比 ffmpeg 抽帧快约 2.5 倍），
# 保留配置项供运维排查与后续扩展；None = 自动探测。
FFMPEG_PATH: Optional[str] = None
CV2_THREADS: int = 0  # >0 时限制 OpenCV 线程数（弱服务器设 1，避免并发任务线程争抢）


def configure(ffprobe: Optional[str] = None, ffmpeg: Optional[str] = None,
              cv2_threads: int = 0) -> None:
    """覆盖外部二进制路径与 OpenCV 线程数；由入口脚本（single.py / run.py）调用。

    OpenCV 默认按物理核数开线程：多任务并发时 4 个进程 × N 核会造成线程争抢，
    弱服务器上反而更慢。实测本工具的分析任务太小，单线程与多线程耗时几乎无差
    （1080p 单次 1624ms vs 1692ms），故并发场景设 1 是纯收益。
    """
    global FFPROBE_PATH, FFMPEG_PATH, CV2_THREADS, _FFPROBE_CACHE
    if ffprobe:
        FFPROBE_PATH = ffprobe
        _FFPROBE_CACHE = None  # 作废缓存，下次探测按新路径解析
    if ffmpeg:
        FFMPEG_PATH = ffmpeg
    if cv2_threads > 0:
        CV2_THREADS = cv2_threads
        cv2.setNumThreads(cv2_threads)


FFPROBE_HINT = (
    "未找到 ffprobe。请先安装 ffmpeg（含 ffprobe）并加入 PATH：\n"
    "  winget install ffmpeg\n"
    "若刚装完仍提示未找到：老终端不会自动刷新 PATH，重开终端（或重启 VSCode）后再试。\n"
    "或下载 https://www.gyan.dev/ffmpeg/builds/ 后将 bin 加入 PATH。"
)

_FFPROBE_CACHE: Optional[str] = None


def _find_ffprobe() -> Optional[str]:
    """定位 ffprobe：优先 configure() 指定的绝对路径，其次 PATH，再查常见安装位置。

    winget 装完只改注册表 PATH，装之前就开着的终端/VSCode 看不到新值——
    这里主动探测 WinGet Links / Gyan.FFmpeg 包目录等位置，老会话也能用。
    """
    global _FFPROBE_CACHE
    if _FFPROBE_CACHE is not None:
        return _FFPROBE_CACHE or None
    exe = None
    if FFPROBE_PATH:
        # 配置了绝对路径就以它为准：不存在直接判失败，不静默回退到别的 ffprobe
        # （服务器上 PATH 里可能躺着另一个版本，静默回退会让"配置没生效"难以察觉）
        if Path(FFPROBE_PATH).is_file():
            exe = FFPROBE_PATH
        else:
            _FFPROBE_CACHE = ""
            return None
    if not exe:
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
        "audio_streams": None,   # OpenCV 拿不到容器流信息，未知=不判音轨缺失
        "audio_codec": None,
        "profile": None,
        "encoder": None,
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
        # 掺水检测扩展：音轨（转码丢轨/降级渲染信号）与编码元数据（转码降质留痕，
        # 只记录不判定，基线样本积累后再定阈值）
        "audio_streams": sum(1 for s in data.get("streams", []) or []
                             if s.get("codec_type") == "audio"),
        "audio_codec": next((s.get("codec_name") for s in data.get("streams", []) or []
                             if s.get("codec_type") == "audio"), None),
        "profile": vstream.get("profile"),
        "encoder": (vstream.get("tags") or {}).get("encoder") or (fmt.get("tags") or {}).get("encoder"),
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
                   frame_prefix: str = "frame") -> FrameMetrics:
    cap = cv2.VideoCapture(str(path))
    if not cap.isOpened():
        raise ProbeError(f"无法打开视频: {path}")
    total = int(cap.get(cv2.CAP_PROP_FRAME_COUNT)) or 0
    if total <= 0:
        # 兜底：顺序读取
        total = n_samples * 30
    idxs = np.linspace(0, max(0, total - 1), num=min(n_samples, max(1, total))).astype(int)

    sharp_vals, bright_vals, contrast_vals, color_vals = [], [], [], []
    prev_gray = None
    motion_vals = []
    saved: List[str] = []
    if frames_dir:
        Path(frames_dir).mkdir(parents=True, exist_ok=True)

    got = 0
    # 抽帧走 grab()/retrieve() 而非 set(POS_FRAMES)+read()：
    # grab() 只推进解码器不返回像素，比逐次 seek 快一倍以上（实测 1080p/10s
    # 1274ms → 576ms，采样帧与指标值逐位相同）。seek 每次都要从最近关键帧重解，
    # 而本用例只需要 8 帧，seek 开销占了原耗时的六成。
    targets = list(idxs)
    ti = 0
    i = 0
    while ti < len(targets):
        if i == targets[ti]:
            if not cap.grab():
                break
            ok, frame = cap.retrieve()
            if not ok or frame is None:
                break
            got += 1
            gray = cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY)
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
            ti += 1
        else:
            if not cap.grab():
                break
        i += 1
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
                  frame_prefix: str = "frame") -> Dict[str, Any]:
    meta = probe_metadata(path)
    fm = analyze_frames(path, frames_dir=frames_dir, frame_prefix=frame_prefix)
    out = dict(meta)
    out["quality"] = asdict(fm)
    return out


# ======================== 掺水检测：视频指纹 ========================

def _dhash(img_bgr) -> int:
    """dHash 感知哈希：缩到 9x8 灰度，行内相邻像素亮暗比较出 64 位指纹。

    对分辨率/码率/编码变化不敏感——同一画面的不同编码版本哈希几乎一致，
    是"不同提示词返回同一视频"（复读掺水）检测的基础信号。
    """
    g = cv2.cvtColor(img_bgr, cv2.COLOR_BGR2GRAY)
    small = cv2.resize(g, (9, 8), interpolation=cv2.INTER_AREA)
    bits = 0
    for row in small:
        for i in range(8):
            bits = (bits << 1) | (1 if row[i] > row[i + 1] else 0)
    return bits


def video_fingerprint(path: str, samples: int = 12) -> Dict[str, Any]:
    """均匀抽 samples 帧算 dHash 指纹与黑屏/冻结比（掺水检测的输入）。

    - hashes：16 位十六进制字符串（JSON/跨语言安全，避免 64 位整数的精度坑）；
    - black_ratio：平均亮度 < 10 的帧占比（黑屏/纯色低成本渲染信号）；
    - frozen_ratio：相邻采样帧哈希完全相同的占比（静止/冻结画面信号，
      均匀采样的近似口径——精确冻结检测需连续帧，这里够用且便宜）。
    """
    cap = cv2.VideoCapture(str(path))
    if not cap.isOpened():
        raise ProbeError(f"无法打开视频: {path}")
    hashes: List[int] = []
    black = 0
    try:
        total = int(cap.get(cv2.CAP_PROP_FRAME_COUNT)) or 0
        positions = []
        if total > 0:
            positions = sorted({round(i * (total - 1) / max(samples - 1, 1))
                                for i in range(samples)})
            frames = []
            for p in positions:
                cap.set(cv2.CAP_PROP_POS_FRAMES, p)
                ok, frame = cap.read()
                if ok:
                    frames.append(frame)
        else:
            # 帧数未知（个别流头缺失）：顺序读取后均匀取样
            all_frames = []
            while True:
                ok, frame = cap.read()
                if not ok:
                    break
                all_frames.append(frame)
            if all_frames:
                pos = sorted({round(i * (len(all_frames) - 1) / max(samples - 1, 1))
                              for i in range(samples)})
                frames = [all_frames[i] for i in pos]
            else:
                frames = []
        for frame in frames:
            g = cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY)
            if float(np.mean(g)) < 10.0:
                black += 1
            hashes.append(_dhash(frame))
    finally:
        cap.release()
    frozen = sum(1 for a, b in zip(hashes, hashes[1:]) if a == b)
    return {
        "hashes": [format(h, "016x") for h in hashes],
        "black_ratio": round(black / max(len(hashes), 1), 3),
        "frozen_ratio": round(frozen / max(len(hashes) - 1, 1), 3),
    }
