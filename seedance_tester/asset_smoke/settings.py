"""配置加载：YAML + ${ENV} 占位 → 素材库冒烟所需的全部参数。

与 ``seedance_tester/config.py`` 的分工：那边是质检用的 models 列表，这里是素材库
冒烟的单一目标（一个 base_url + 一个 key），所以单独一个 Settings，不强行塞进
Target —— 两者的字段没有交集（素材库要 task_tag/测试图片/两套轮询超时）。
"""
from __future__ import annotations

import os
import re
from datetime import datetime
from pathlib import Path
from typing import Any, Dict

import yaml

from ..config import expand_env

ROOT_DIR = Path(__file__).resolve().parent.parent.parent

# 接口协议决定端点形态与默认目标。gateway 与 ztuo/xinlingxi 两族的素材库部分
# 同族（Action/信封一致，只有路径不同），视频生成部分报文结构不同：
#   gateway   — token.caih 网关门面：POST /openapi/v1/asset-api?Action=、
#               POST /v1/video/generations（参数包在 metadata 里）、响应壳 {code, data}
#   ztuo      — 正拓智能原生协议（www.ztuo.com）：POST /api/v3/?Action=、
#               POST /api/v3/contents/generations/tasks（参数在顶层）、裸任务对象响应
#   xinlingxi — 新灵犀 LXRouter（lxrouter.xinlx.com）：POST /api/v3/assets?Action=、
#               视频与 ztuo 同路径同报文（Ark 兼容）；差异在列表类 Action 无 Filter
#               包装层（GroupIds 等过滤字段在顶层）
PROTOCOLS = ("gateway", "ztuo", "xinlingxi")
DEFAULT_BASE_URLS = {
    "gateway": "https://token.caih.com",
    "ztuo": "https://www.ztuo.com",
    "xinlingxi": "https://lxrouter.xinlx.com",
}
DEFAULT_VIDEO_MODELS = {
    "gateway": "doubao-seedance-2-0-260128",
    "ztuo": "doubao-seedance-2.0",
    "xinlingxi": "seedance-2.0",
}
DEFAULT_TASK_TAG = "素材库视频生成冒烟测试"
# 默认测试图随仓库走（assets/test_image.png，1024x1024，满足素材库 300~6000px
# 尺寸校验），经 gitee raw 引用——第三方图床会被悄悄删（旧默认的火山 TOS view.png
# 就这样失效过），自持文件不受制于人。替换图片时保持边长 300~6000px。
DEFAULT_TEST_IMAGE = "https://gitee.com/he-bin-gitee/seedance-testing-tool/raw/master/assets/test_image.png"
PLACEHOLDER_KEY = "sk-your-token-here"


def normalize_base_url(url: str) -> str:
    """规整成不带版本段的服务根地址。

    素材接口是 ``{root}/openapi/v1/asset-api``（gateway）、``{root}/api/v3/``（ztuo）
    或 ``{root}/api/v3/assets``（xinlingxi），
    视频是 ``{root}/v1/video/generations`` / ``{root}/api/v3/contents/generations/tasks``。
    用户按文档习惯填 ``https://www.ztuo.com/api/v3`` 时，直接拼接会重复版本段，
    这里统一剥掉末尾的版本路径。
    """
    b = (url or DEFAULT_BASE_URLS["gateway"]).strip().rstrip("/")
    for suffix in ("/api/v3/assets", "/api/v3", "/v1"):
        if b.endswith(suffix):
            b = b[: -len(suffix)]
            break
    return b


def normalize_protocol(value: str | None) -> str:
    """协议名规整：大小写/空白容错，空值回落 gateway。非法值原样返回，由调用方报错。"""
    v = (value or "").strip().lower()
    return v or "gateway"


def _sanitize_tag(tag: str) -> str:
    """只去掉文件系统非法字符，保留中文与常用符号。"""
    cleaned = re.sub(r'[\\/:*?"<>|]', "_", (tag or "").strip())
    return cleaned or "AssetSmoke"


class Settings:
    def __init__(self, config_path: str | None = None):
        self.root_dir = ROOT_DIR
        self.config_path = Path(config_path) if config_path else self.root_dir / "configs" / "asset-smoke" / "asset-smoke.yaml"
        self.raw_data: Dict[str, Any] = self._load_yaml()

        # 协议优先级：环境变量 > yaml > gateway。协议决定 base_url 与模型的默认值；
        # 显式配置（环境变量/yaml）仍可覆盖各自默认。
        self.protocol = normalize_protocol(
            os.getenv("PROTOCOL") or self.raw_data.get("protocol") or "gateway"
        )

        self.base_url = normalize_base_url(
            os.getenv("BASE_URL") or self.raw_data.get("base_url")
            or DEFAULT_BASE_URLS.get(self.protocol, DEFAULT_BASE_URLS["gateway"])
        )
        self.api_key = (
            os.getenv("SEEDANCE_API_KEY") or os.getenv("API_KEY")
            or self.raw_data.get("api_key") or ""
        ).strip()

        self.task_tag = _sanitize_tag(
            os.getenv("TASK_TAG") or self.raw_data.get("task_tag") or DEFAULT_TASK_TAG
        )

        video_cfg = self.raw_data.get("video") or {}
        self.video_model = (
            os.getenv("VIDEO_MODEL") or video_cfg.get("model")
            or DEFAULT_VIDEO_MODELS.get(self.protocol, DEFAULT_VIDEO_MODELS["gateway"])
        )
        self.video_prompt = video_cfg.get(
            "prompt", "一段5秒的电影级写实风格视频，镜头缓慢向前推进，展现画面细节，真实光影质感。"
        )
        self.video_duration = int(video_cfg.get("duration", 5))
        self.video_resolution = video_cfg.get("resolution", "720p")
        self.video_ratio = video_cfg.get("ratio", "16:9")

        asset_cfg = self.raw_data.get("asset") or {}
        self.test_image_url = (
            os.getenv("TEST_IMAGE_URL") or asset_cfg.get("test_image_url") or DEFAULT_TEST_IMAGE
        )

        timeouts = self.raw_data.get("timeouts") or {}
        self.request_timeout = int(timeouts.get("request", 30))
        self.asset_poll_timeout = int(timeouts.get("asset_poll_timeout", 60))
        self.asset_poll_interval = int(timeouts.get("asset_poll_interval", 3))
        self.video_poll_timeout = int(timeouts.get("video_poll_timeout", 600))
        self.video_poll_interval = int(timeouts.get("video_poll_interval", 10))

        self.output_root = Path(self.raw_data.get("output_root") or "output/asset_smoke")
        if not self.output_root.is_absolute():
            self.output_root = self.root_dir / self.output_root
        self.task_timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        self.output_dir = self.output_root / f"{self.task_tag}_{self.task_timestamp}"

    # ---- 目录 ----

    def prepare_output_dir(self) -> Path:
        """建目录放在显式调用里。

        原项目在 Settings 构造时就 mkdir，pytest 收集阶段会凭空建出一堆空目录；
        这里由 runner 在真正开跑前调用。
        """
        self.output_dir.mkdir(parents=True, exist_ok=True)
        return self.output_dir

    def apply_overrides(self, *, api_key: str | None = None, base_url: str | None = None,
                        task_tag: str | None = None, model: str | None = None,
                        protocol: str | None = None) -> None:
        if api_key:
            self.api_key = api_key.strip()
        if protocol:
            new_protocol = normalize_protocol(protocol)
            if new_protocol != self.protocol:
                self.protocol = new_protocol
                # base_url 是按旧协议自动推导的（当前值还是某协议的默认目标，用户没显式给）
                # 时跟随新协议切换；显式配置过的地址不动。
                if not base_url and self.base_url in set(DEFAULT_BASE_URLS.values()):
                    self.base_url = normalize_base_url(
                        DEFAULT_BASE_URLS.get(self.protocol, self.base_url))
        if base_url:
            self.base_url = normalize_base_url(base_url)
        if task_tag:
            self.task_tag = _sanitize_tag(task_tag)
            self.output_dir = self.output_root / f"{self.task_tag}_{self.task_timestamp}"
        if model:
            self.video_model = model

    def has_valid_key(self) -> bool:
        return bool(self.api_key) and self.api_key != PLACEHOLDER_KEY

    # ---- 产物路径 ----

    @property
    def video_output_path(self) -> Path:
        return self.output_dir / "generated_video.mp4"

    @property
    def retained_assets_path(self) -> Path:
        return self.output_dir / "retained_assets.json"

    @property
    def report_path(self) -> Path:
        return self.output_dir / "smoke_report.md"

    @property
    def log_path(self) -> Path:
        return self.output_dir / "execution.log"

    # ---- 加载 ----

    def _load_yaml(self) -> Dict[str, Any]:
        if self.config_path.exists():
            with open(self.config_path, "r", encoding="utf-8") as f:
                return expand_env(yaml.safe_load(f) or {})
        example = self.config_path.parent / "asset-smoke.example.yaml"
        if example.exists():
            with open(example, "r", encoding="utf-8") as f:
                return expand_env(yaml.safe_load(f) or {})
        return {}
