"""数据集管理与多模态合成视频生成器 (Dataset & Synthetic Video Generator)

支持：
1. 提示词读取：支持 .jsonl、.txt、.json 以及纯本地合成文本
2. 多模态合成视频生成：支持 moving_shapes (移动形状)、grid_clock (网格时钟)、noise (噪点)
3. 本地已有视频文件加载转 Base64 / Data URI
4. 快速离线 Token 估算器
"""

from __future__ import annotations

import base64
import io
import json
import math
import mimetypes
from pathlib import Path
import random
import shutil
import subprocess
import tempfile
from typing import Any
import numpy as np
from PIL import Image, ImageDraw, ImageFont

from .config import DatasetConfig, VideoConfig


def estimate_tokens(text: str) -> int:
    """快速估算文本的 Token 数量（兼容中英文，无需额外模型权重）"""
    if not text:
        return 0
    # 中文字符按每个 ~0.7-1 Token 计算，英文按每单词或 4 字符计算
    chinese_chars = 0
    other_chars = 0
    for char in text:
        if '一' <= char <= '鿿':
            chinese_chars += 1
        else:
            other_chars += 1
    # 英文粗略估算：其他字符数 / 3.8 + 中文字符数 * 0.95
    estimated = int(other_chars / 3.8 + chinese_chars * 0.95)
    return max(1, estimated)


class PromptProvider:
    """提示词供给器"""

    DEFAULT_PROMPTS = [
        "A serene mountain landscape during golden hour sunset with a mirror-like lake.",
        "A cyberpunk city at night with neon lights reflecting in puddles of rain on asphalt.",
        "A close-up shot of a steaming cup of hot espresso coffee on a rustic wooden table.",
        "An astronaut walking slowly on the dusty red desert surface of planet Mars.",
        "Cherry blossom petals gently falling in the breeze through a peaceful traditional garden.",
        "Fast-paced aerial drone shot navigating through a dense futuristic metropolis with flying cars.",
        "A playful Golden Retriever running across a sunny grassy field chasing a red ball.",
        "Vintage steam locomotive crossing an ancient arched stone viaduct in autumn fog.",
        "A detailed macro view of honey dripping slowly from a wooden dipper.",
        "Time-lapse of starry night sky with Milky Way swirling above snow-covered peaks."
    ]

    def __init__(self, config: DatasetConfig):
        self.config = config
        self.prompts: list[str] = []
        self._load_prompts()

    def _load_prompts(self) -> None:
        """加载或生成提示词列表"""
        if self.config.type == "file" and self.config.path:
            file_path = Path(self.config.path)
            if file_path.exists():
                ext = file_path.suffix.lower()
                with open(file_path, "r", encoding="utf-8") as f:
                    if ext == ".jsonl":
                        for line in f:
                            line = line.strip()
                            if not line:
                                continue
                            try:
                                item = json.loads(line)
                                if isinstance(item, dict):
                                    text = item.get("text") or item.get("prompt") or item.get("content") or ""
                                    if text:
                                        self.prompts.append(text)
                                elif isinstance(item, str):
                                    self.prompts.append(item)
                            except Exception:
                                self.prompts.append(line)
                    elif ext == ".json":
                        data = json.load(f)
                        if isinstance(data, list):
                            for item in data:
                                if isinstance(item, dict):
                                    text = item.get("text") or item.get("prompt") or item.get("content") or ""
                                    if text:
                                        self.prompts.append(text)
                                elif isinstance(item, str):
                                    self.prompts.append(item)
                    else:  # .txt 等普通文本
                        for line in f:
                            text = line.strip()
                            if text:
                                self.prompts.append(text)

        if not self.prompts:
            # 合成或兜底默认提示词
            target_tokens = self.config.isl or 50
            self.prompts = [self._synthesize_prompt(target_tokens, i) for i in range(self.config.entries or 20)]

    def _synthesize_prompt(self, target_tokens: int, seed: int) -> str:
        """根据目标 token 长度合成测试提示词"""
        base = self.DEFAULT_PROMPTS[seed % len(self.DEFAULT_PROMPTS)]
        current_tokens = estimate_tokens(base)
        if current_tokens >= target_tokens:
            return base

        # 扩充细节修饰词
        modifiers = [
            "Rendered in photorealistic 8K resolution with cinematic lighting.",
            "Shot on 35mm lens, deep depth of field, vivid colors and crisp texture.",
            "Featuring hyper-detailed elements, intricate reflections and smooth atmospheric haze.",
            "Masterpiece quality, award-winning cinematography, ultra-high dynamic range."
        ]
        res = base
        idx = 0
        while estimate_tokens(res) < target_tokens and idx < len(modifiers) * 3:
            res += " " + modifiers[idx % len(modifiers)]
            idx += 1
        return res

    def get_prompt(self, index: int) -> str:
        """获取指定索引或随机采样的提示词"""
        if not self.prompts:
            return "Please describe this video in detail."
        if self.config.sampling == "random":
            return random.choice(self.prompts)
        return self.prompts[index % len(self.prompts)]


class SyntheticVideoGenerator:
    """多模态合成视频生成器"""

    def __init__(self, config: VideoConfig):
        self.config = config
        self._cached_base64: str | None = None
        self._ffmpeg_available = shutil.which("ffmpeg") is not None

    def generate(self) -> str:
        """生成合成视频，返回 data:video/...;base64,... 字符串"""
        if self._cached_base64:
            return self._cached_base64

        frames = self._generate_frames()
        b64_str = self._encode_frames(frames)
        self._cached_base64 = b64_str
        return b64_str

    def _generate_frames(self) -> list[Image.Image]:
        """根据类型生成每一帧图像"""
        total_frames = max(1, int(self.config.duration * self.config.fps))
        w = self.config.width
        h = self.config.height

        if self.config.synth_type == "grid_clock":
            return self._generate_grid_clock_frames(total_frames, w, h)
        elif self.config.synth_type == "noise":
            return self._generate_noise_frames(total_frames, w, h)
        else:  # moving_shapes 默认
            return self._generate_moving_shapes_frames(total_frames, w, h)

    def _generate_moving_shapes_frames(self, total_frames: int, w: int, h: int) -> list[Image.Image]:
        """生成动态移动几何图形帧 (平滑移动、边缘反弹)"""
        frames = []
        # 初始化 3 个几何图形的位置与速度
        shapes = [
            {"type": "circle", "x": w * 0.2, "y": h * 0.3, "vx": 4.5, "vy": 3.2, "r": min(w, h) * 0.12, "color": (255, 87, 34)},
            {"type": "rect", "x": w * 0.6, "y": h * 0.5, "vx": -3.8, "vy": 4.1, "size": min(w, h) * 0.18, "color": (33, 150, 243)},
            {"type": "triangle", "x": w * 0.4, "y": h * 0.7, "vx": 2.9, "vy": -3.5, "r": min(w, h) * 0.15, "color": (76, 175, 80)},
        ]

        for frame_idx in range(total_frames):
            img = Image.new("RGB", (w, h), color=(20, 24, 35))
            draw = ImageDraw.Draw(img)

            # 绘制淡淡的背景网格线
            grid_step = max(20, min(w, h) // 10)
            for x in range(0, w, grid_step):
                draw.line([(x, 0), (x, h)], fill=(35, 40, 55), width=1)
            for y in range(0, h, grid_step):
                draw.line([(0, y), (w, y)], fill=(35, 40, 55), width=1)

            # 绘制并更新每个图形
            for s in shapes:
                s["x"] += s["vx"]
                s["y"] += s["vy"]

                # 边界碰撞检测与反弹
                bound_margin = 25
                if s["x"] < bound_margin or s["x"] > w - bound_margin:
                    s["vx"] *= -1
                    s["x"] = max(bound_margin, min(w - bound_margin, s["x"]))
                if s["y"] < bound_margin or s["y"] > h - bound_margin:
                    s["vy"] *= -1
                    s["y"] = max(bound_margin, min(w - bound_margin, s["y"]))

                # 绘制图形
                if s["type"] == "circle":
                    r = s["r"]
                    draw.ellipse([s["x"] - r, s["y"] - r, s["x"] + r, s["y"] + r], fill=s["color"], outline=(255, 255, 255), width=2)
                elif s["type"] == "rect":
                    sz = s["size"]
                    draw.rectangle([s["x"] - sz / 2, s["y"] - sz / 2, s["x"] + sz / 2, s["y"] + sz / 2], fill=s["color"], outline=(255, 255, 255), width=2)
                elif s["type"] == "triangle":
                    r = s["r"]
                    pts = [
                        (s["x"], s["y"] - r),
                        (s["x"] - r * 0.866, s["y"] + r * 0.5),
                        (s["x"] + r * 0.866, s["y"] + r * 0.5),
                    ]
                    draw.polygon(pts, fill=s["color"], outline=(255, 255, 255))

            # 绘制帧号与时间戳
            info_text = f"Frame {frame_idx + 1}/{total_frames}  t={frame_idx / self.config.fps:.2f}s"
            draw.text((15, 15), info_text, fill=(240, 240, 240))
            frames.append(img)

        return frames

    def _generate_grid_clock_frames(self, total_frames: int, w: int, h: int) -> list[Image.Image]:
        """生成网格时钟与旋转刻度盘指针帧"""
        frames = []
        center_x, center_y = w // 2, h // 2
        radius = min(w, h) * 0.35

        for frame_idx in range(total_frames):
            img = Image.new("RGB", (w, h), color=(15, 18, 25))
            draw = ImageDraw.Draw(img)

            # 绘制外圈圆盘与刻度
            draw.ellipse([center_x - radius, center_y - radius, center_x + radius, center_y + radius], outline=(100, 180, 255), width=3)
            for deg in range(0, 360, 30):
                rad = math.radians(deg)
                x1 = center_x + (radius - 12) * math.cos(rad)
                y1 = center_y + (radius - 12) * math.sin(rad)
                x2 = center_x + radius * math.cos(rad)
                y2 = center_y + radius * math.sin(rad)
                draw.line([(x1, y1), (x2, y2)], fill=(180, 210, 255), width=2)

            # 旋转指针
            angle = (frame_idx / total_frames) * 360.0
            rad = math.radians(angle - 90)
            hand_len = radius * 0.8
            hx = center_x + hand_len * math.cos(rad)
            hy = center_y + hand_len * math.sin(rad)
            draw.line([(center_x, center_y), (hx, hy)], fill=(255, 90, 90), width=4)
            draw.ellipse([center_x - 6, center_y - 6, center_x + 6, center_y + 6], fill=(255, 255, 255))

            # 文字标识
            text = f"CLK: {frame_idx + 1:03d} / {total_frames:03d} | {angle:.1f}deg"
            draw.text((20, 20), text, fill=(220, 230, 245))
            frames.append(img)

        return frames

    def _generate_noise_frames(self, total_frames: int, w: int, h: int) -> list[Image.Image]:
        """生成随机噪点动态帧"""
        frames = []
        for i in range(total_frames):
            # 使用 numpy 快速生成 RGB 噪点
            arr = np.random.randint(0, 256, (h, w, 3), dtype=np.uint8)
            img = Image.fromarray(arr)
            draw = ImageDraw.Draw(img)
            draw.text((15, 15), f"Noise Frame {i + 1}", fill=(255, 255, 0))
            frames.append(img)
        return frames

    def _encode_frames(self, frames: list[Image.Image]) -> str:
        """将帧列表编码为 Base64 视频流（优先 ffmpeg 编码，无 ffmpeg 时自动回退）"""
        target_fmt = self.config.format.lower()
        if target_fmt not in ("webm", "mp4"):
            target_fmt = "webm"

        if self._ffmpeg_available:
            try:
                return self._encode_with_ffmpeg(frames, target_fmt)
            except Exception:
                pass  # 若 ffmpeg 失败，优雅回退

        # 回退模式：编码为轻量动图或静态帧
        return self._encode_fallback(frames, target_fmt)

    def _encode_with_ffmpeg(self, frames: list[Image.Image], fmt: str) -> str:
        """调用 FFmpeg 将 RGB 图像帧序列压制为高质量 WebM / MP4 视频流"""
        w, h = self.config.width, self.config.height
        fps = self.config.fps

        if fmt == "webm":
            # VP8 / VP9 编码
            cmd = [
                "ffmpeg", "-y",
                "-f", "rawvideo",
                "-vcodec", "rawvideo",
                "-s", f"{w}x{h}",
                "-pix_fmt", "rgb24",
                "-r", str(fps),
                "-i", "-",
                "-c:v", "libvpx-vp9",
                "-lossless", "0",
                "-b:v", "800k",
                "-pix_fmt", "yuv420p",
                "-f", "webm",
                "pipe:1"
            ]
        else:
            # H.264 编码 (MP4)
            cmd = [
                "ffmpeg", "-y",
                "-f", "rawvideo",
                "-vcodec", "rawvideo",
                "-s", f"{w}x{h}",
                "-pix_fmt", "rgb24",
                "-r", str(fps),
                "-i", "-",
                "-c:v", "libx264",
                "-preset", "ultrafast",
                "-pix_fmt", "yuv420p",
                "-movflags", "frag_keyframe+empty_moov",
                "-f", "mp4",
                "pipe:1"
            ]

        proc = subprocess.Popen(
            cmd,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE
        )

        # 连续写入每一帧的原始字节
        raw_bytes = bytearray()
        for f in frames:
            if f.size != (w, h):
                f = f.resize((w, h))
            raw_bytes.extend(f.tobytes())

        stdout_data, stderr_data = proc.communicate(input=bytes(raw_bytes))

        if proc.returncode != 0 or not stdout_data:
            # 尝试最宽容的兜底编码
            return self._encode_fallback(frames, fmt)

        mime = f"video/{fmt}"
        b64 = base64.b64encode(stdout_data).decode("utf-8")
        return f"data:{mime};base64,{b64}"

    def _encode_fallback(self, frames: list[Image.Image], fmt: str) -> str:
        """无 FFmpeg 时的内建格式回退（输出多帧 GIF/WebP 或单帧作为测试载体）"""
        buf = io.BytesIO()
        duration_per_frame_ms = int(1000 / max(1, self.config.fps))
        if len(frames) > 1:
            frames[0].save(
                buf,
                format="GIF",
                save_all=True,
                append_images=frames[1:],
                duration=duration_per_frame_ms,
                loop=0
            )
            mime = "image/gif"
        else:
            frames[0].save(buf, format="JPEG", quality=85)
            mime = "image/jpeg"

        b64 = base64.b64encode(buf.getvalue()).decode("utf-8")
        return f"data:{mime};base64,{b64}"


def load_video_file_as_data_uri(video_path: str | Path) -> str:
    """读取本地实际视频文件并转为 Base64 Data URI"""
    p = Path(video_path)
    if not p.exists():
        raise FileNotFoundError(f"视频文件不存在: {p}")

    mime, _ = mimetypes.guess_type(str(p))
    if not mime:
        ext = p.suffix.lower()
        if ext in (".mp4", ".m4v"):
            mime = "video/mp4"
        elif ext in (".webm",):
            mime = "video/webm"
        elif ext in (".avi",):
            mime = "video/x-msvideo"
        elif ext in (".mov",):
            mime = "video/quicktime"
        else:
            mime = "video/mp4"

    with open(p, "rb") as f:
        data = f.read()

    b64 = base64.b64encode(data).decode("utf-8")
    return f"data:{mime};base64,{b64}"


class VideoBenchmarkDataset:
    """压测统一数据协调器"""

    def __init__(self, dataset_config: DatasetConfig):
        self.config = dataset_config
        self.prompt_provider = PromptProvider(dataset_config)
        self.video_generator: SyntheticVideoGenerator | None = None

        if dataset_config.video is not None:
            self.video_generator = SyntheticVideoGenerator(dataset_config.video)

        self._cached_custom_video_uri: str | None = None
        if dataset_config.custom_video_path:
            self._cached_custom_video_uri = load_video_file_as_data_uri(dataset_config.custom_video_path)

    def get_prompt(self, index: int) -> str:
        """获取提示词"""
        return self.prompt_provider.get_prompt(index)

    def get_video_uri(self) -> str:
        """获取视频 Data URI（合成或本地文件）"""
        if self._cached_custom_video_uri:
            return self._cached_custom_video_uri
        if self.video_generator:
            return self.video_generator.generate()
        return ""
