"""本地合成视频（demo / mock 用），不依赖 ffmpeg。

用 OpenCV 的 VideoWriter 直接生成 mp4，可控分辨率/时长/帧率/复杂度，
用于模拟一个"参水渠道"（默认故意给低清/短时长/低帧率），验证评分能抓出来。

mock 配置示例（config 里 target.mock）：
    width: 1280
    height: 720
    duration_s: 5
    fps: 20
    complexity: low        # low=大面积纯色(低清晰度) | high=丰富纹理(高清晰度)
    seed: 42
"""
from __future__ import annotations

from typing import Any, Dict

import cv2
import numpy as np


def _rng(seed):
    return np.random.default_rng(int(seed) if seed is not None else 42)


def _make_frame(width: int, height: int, t: float, complexity: str, rng) -> np.ndarray:
    """生成一帧 BGR 图像。complexity=high 时加入高频纹理（提高 Laplacian 方差）。"""
    if complexity == "high":
        # 结构化高频纹理（细棋盘格+渐变+少量噪点）：清晰度高但可压缩，
        # 避免纯白噪声导致合成文件/抽帧体积爆炸
        img = np.zeros((height, width, 3), dtype=np.uint8)
        cell = 8
        yy, xx = np.mgrid[0:height, 0:width]
        checker = ((xx // cell) + (yy // cell)) % 2
        img[...] = (checker * 60 + 40)[..., None]
        # 彩色渐变叠加
        grad = np.linspace(0, 180, width, dtype=np.uint8)
        img[..., 1] = np.tile(grad, (height, 1)) // 2 + img[..., 1] // 2
        grady = np.linspace(0, 180, height, dtype=np.uint8)
        img[..., 2] = np.tile(grady.reshape(-1, 1), (1, width)) // 2 + img[..., 2] // 2
        # 少量噪点提升细节（幅度小：棋盘格已提供高频，噪声过大会让文件体积爆炸）
        noise = rng.integers(0, 12, size=(height, width, 3), dtype=np.int16)
        img = np.clip(img.astype(np.int16) + noise, 0, 255).astype(np.uint8)
    else:
        # 大面积平滑渐变 + 少量色块（低细节 → 低 Laplacian 方差）
        x = np.linspace(0, 255, width, dtype=np.uint8)
        y = np.linspace(0, 255, height, dtype=np.uint8)
        img = np.zeros((height, width, 3), dtype=np.uint8)
        img[..., 0] = np.tile(x, (height, 1))
        img[..., 1] = np.tile(y.reshape(-1, 1), (1, width))
        img[..., 2] = 128
    # 一个随时间移动的亮色方块（制造运动）
    s = max(8, min(width, height) // 8)
    cx = int((width - s) * (0.5 + 0.5 * np.sin(2 * np.pi * t)))
    cy = int((height - s) * (0.5 + 0.5 * np.cos(2 * np.pi * t)))
    cv2.rectangle(img, (cx, cy), (cx + s, cy + s), (255, 255, 255), -1)
    return img


def synthesize_video_bytes(mock: Dict[str, Any]) -> bytes:
    width = int(mock.get("width", 1280))
    height = int(mock.get("height", 720))
    duration_s = float(mock.get("duration_s", 5))
    fps = int(mock.get("fps", 20))
    complexity = str(mock.get("complexity", "low")).lower()
    seed = mock.get("seed", 42)

    # OpenCV 需要偶数尺寸
    width -= width % 2
    height -= height % 2
    n_frames = max(1, int(round(duration_s * fps)))

    # 写到内存临时文件：OpenCV VideoWriter 需要文件路径，用 NamedTemporaryFile
    import tempfile
    import os

    fourcc = cv2.VideoWriter_fourcc(*"mp4v")
    fd, tmp_path = tempfile.mkstemp(suffix=".mp4")
    os.close(fd)
    try:
        writer = cv2.VideoWriter(tmp_path, fourcc, fps, (width, height))
        if not writer.isOpened():
            raise RuntimeError("无法创建合成视频（VideoWriter 打开失败）")
        rng = _rng(seed)
        for i in range(n_frames):
            t = i / max(1, n_frames - 1)
            frame = _make_frame(width, height, t, complexity, rng)
            writer.write(frame)
        writer.release()
        with open(tmp_path, "rb") as f:
            return f.read()
    finally:
        try:
            os.remove(tmp_path)
        except OSError:
            pass
