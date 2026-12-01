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
from .protocols import (DEFAULT_PROTOCOL, PROTOCOL_NAMES, PROTOCOL_REGISTRY,
                        get_protocol, normalize_protocol)

ROOT_DIR = Path(__file__).resolve().parent.parent.parent

# 协议清单与维度声明全部收拢在 protocols.py 的注册表（唯一权威），这里只派生
# 兼容别名：base_url / 模型默认值按协议取，显式配置仍可覆盖。
PROTOCOLS = PROTOCOL_NAMES
DEFAULT_BASE_URLS = {name: spec["base_url"] for name, spec in PROTOCOL_REGISTRY.items()}
DEFAULT_VIDEO_MODELS = {name: spec["video_model"] for name, spec in PROTOCOL_REGISTRY.items()}
DEFAULT_TASK_TAG = "素材库视频生成冒烟测试"
# 默认测试图随仓库走（assets/test_image.png，1024x1024，满足素材库 300~6000px
# 尺寸校验），经 gitee raw 引用——第三方图床会被悄悄删（旧默认的火山 TOS view.png
# 就这样失效过），自持文件不受制于人。替换图片时保持边长 300~6000px。
DEFAULT_TEST_IMAGE = "https://gitee.com/he-bin-gitee/seedance-testing-tool/raw/master/assets/test_image.png"
PLACEHOLDER_KEY = "sk-your-token-here"
# reference_image_url 的"关闭"取值：直出族默认会跑参考图段，要跳过就显式置这些
# 值之一（命令行 --reference-image-url off / 环境变量 / yaml 均可）。
REFERENCE_IMAGE_OFF_VALUES = frozenset({"off", "none", "false", "0", "-", "no"})


def normalize_base_url(url: str, protocol: str | None = None) -> str:
    """规整成不带版本段的服务根地址。

    素材接口是 ``{root}/openapi/v1/asset-api``（gateway）、``{root}/api/v3/``（ztuo）、
    ``{root}/api/v3/assets``（xinlingxi）或 ``{root}/v2/sd-max/assets``（seedance-max），
    视频是 ``{root}/v1/video/generations`` / ``{root}/api/v3/contents/generations/tasks``
    / ``{root}/v2/video/generate``。用户按文档习惯填 ``https://www.ztuo.com/api/v3`` 时，
    直接拼接会重复版本段，这里统一剥掉末尾的版本路径。
    """
    b = (url or "").strip().rstrip("/")
    # 租户网关的 /v1、/v2 可能是路由前缀，不能当成公共版本段剥掉。
    if protocol == "custom" or (get_protocol(protocol) or {}).get("requires_base_url"):
        return b
    for suffix in ("/api/v3/assets", "/api/v3", "/v1", "/v2"):
        if b.endswith(suffix):
            b = b[: -len(suffix)]
            break
    return b


def _sanitize_tag(tag: str) -> str:
    """只去掉文件系统非法字符，保留中文与常用符号。"""
    cleaned = re.sub(r'[\\/:*?"<>|]', "_", (tag or "").strip())
    return cleaned or "AssetSmoke"


class Settings:
    def __init__(self, config_path: str | None = None, *, load_config: bool = True):
        self.root_dir = ROOT_DIR
        self.config_path = Path(config_path) if config_path else self.root_dir / "configs" / "asset-smoke" / "asset-smoke.yaml"
        self.raw_data: Dict[str, Any] = self._load_yaml() if load_config else {}

        # 协议优先级：环境变量 > yaml > 默认协议（注册表 DEFAULT_PROTOCOL）。协议决定 base_url 与模型的默认值；
        # 显式配置（环境变量/yaml）仍可覆盖各自默认。
        self.protocol = normalize_protocol(
            os.getenv("PROTOCOL") or self.raw_data.get("protocol") or DEFAULT_PROTOCOL
        )

        self._configured_base_url = os.getenv("BASE_URL") or self.raw_data.get("base_url")
        self.base_url = normalize_base_url(
            self._configured_base_url
            or DEFAULT_BASE_URLS.get(self.protocol, ""), self.protocol
        )
        self.api_key = (
            os.getenv("SEEDANCE_API_KEY") or os.getenv("API_KEY")
            or self.raw_data.get("api_key") or ""
        ).strip()

        self.task_tag = _sanitize_tag(
            os.getenv("TASK_TAG") or self.raw_data.get("task_tag") or DEFAULT_TASK_TAG
        )

        video_cfg = self.raw_data.get("video") or {}
        # 记录配置来源，而不是用“值恰好等于默认值”猜测是否由用户填写。
        self._explicit_base_url = bool(os.getenv("BASE_URL") or self.raw_data.get("base_url"))
        self._explicit_model = bool(os.getenv("VIDEO_MODEL") or video_cfg.get("model"))
        self._explicit_resolution = bool(video_cfg.get("resolution"))
        self.video_model = (
            os.getenv("VIDEO_MODEL") or video_cfg.get("model")
            or DEFAULT_VIDEO_MODELS.get(self.protocol, DEFAULT_VIDEO_MODELS[DEFAULT_PROTOCOL])
        )
        self.video_prompt = video_cfg.get(
            "prompt", "一段5秒的电影级写实风格视频，镜头缓慢向前推进，展现画面细节，真实光影质感。"
        )
        self.video_duration = int(video_cfg.get("duration", 5))
        # 分辨率默认跟随协议注册表的 video_resolution（缺省 720p）：部分供应商
        # 只接受单一档位——Sand AI 方舟兼容版仅支持 1080p，发 720p 会被
        # InvalidParameter 拒绝。显式配置仍可覆盖。
        # 注：__init__ 阶段 effective_spec 尚未注入（runner 在 apply_overrides
        # 前赋值），这里按协议名直接查注册表兜底。
        _spec = getattr(self, "effective_spec", None) or get_protocol(self.protocol) or {}
        self.video_resolution = video_cfg.get("resolution") \
            or _spec.get("video_resolution") or "720p"
        self.video_ratio = video_cfg.get("ratio", "16:9")

        asset_cfg = self.raw_data.get("asset") or {}
        self.test_image_url = (
            os.getenv("TEST_IMAGE_URL") or asset_cfg.get("test_image_url") or DEFAULT_TEST_IMAGE
        )
        # 虚拟人脸测试图（可选段）：配置了才执行各模板的人脸段（未配置时人脸段
        # SKIP 并注明）。火山官方语义：参考图含人脸需用虚拟人像/已授权素材。
        self.face_image_url = (
            os.getenv("FACE_IMAGE_URL") or asset_cfg.get("face_image_url") or ""
        ).strip()
        # 参考图测试图（可选段，仅直出族）：公网 HTTPS 直链，走
        # content[].image_url + role=reference_image 提交，不经素材库。给"文档
        # 只支持外链引用、没有上传端点"的渠道（如 magi-doubao）留一条可测的
        # 报文层路径。
        #
        # 默认值在 runner 里按素材族补（DEFAULT_REFERENCE_IMAGE，只有直出族用
        # 得上；素材库族带上它会被预检拒收）。这里只负责两件事：把 off/none/
        # false/0/- 归一成空串（表示显式关闭该段），以及记录"用户是否显式给过"
        # ——否则无法区分"没配（该用默认）"与"明确关掉（不该用默认）"。
        raw_ref = (
            os.getenv("REFERENCE_IMAGE_URL") or asset_cfg.get("reference_image_url") or ""
        ).strip()
        self._reference_image_explicit = bool(raw_ref)
        self.reference_image_url = "" if raw_ref.lower() in REFERENCE_IMAGE_OFF_VALUES else raw_ref
        # 火山 IAM AK/SK（账户级部署凭据，只服务 ark-assets 素材面签名；视频面
        # 仍走 API Key Bearer）。官方素材库 Action 系仅支持 Access Key 鉴权。
        self.ark_access_key = (
            os.getenv("ARK_ACCESS_KEY") or self.raw_data.get("ark_access_key") or ""
        ).strip()
        self.ark_secret_key = (
            os.getenv("ARK_SECRET_KEY") or self.raw_data.get("ark_secret_key") or ""
        ).strip()
        # 火山项目名（可选）：素材库全家族 Action 支持 ProjectName（官方默认
        # default）。子账号授权为项目级时必填正确项目名，否则 IAM 按 project/*
        # 通配评估直接 AccessDenied。
        self.project_name = (
            os.getenv("ARK_PROJECT_NAME") or self.raw_data.get("project_name") or ""
        ).strip()
        # 自定义协议档案（custom 协议 / 命名协议微调）：yaml protocol_profile 段；
        # CLI --protocol-profile（内联 JSON）在 apply_overrides 里覆盖。
        self.protocol_profile = self.raw_data.get("protocol_profile", {})
        self.effective_spec: dict = {}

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
                        protocol: str | None = None,
                        ark_access_key: str | None = None,
                        ark_secret_key: str | None = None,
                        face_image_url: str | None = None,
                        reference_image_url: str | None = None,
                        project_name: str | None = None,
                        protocol_profile: dict | None = None) -> None:
        if api_key:
            self.api_key = api_key.strip()
        if protocol:
            new_protocol = normalize_protocol(protocol)
            if new_protocol != self.protocol:
                self.protocol = new_protocol
                # 用原始配置按新协议规整地址，保留租户网关的版本前缀。
                if not base_url:
                    source_url = self._configured_base_url if self._explicit_base_url else DEFAULT_BASE_URLS.get(self.protocol, "")
                    self.base_url = normalize_base_url(source_url, self.protocol)
                if not model and not self._explicit_model:
                    default_model = DEFAULT_VIDEO_MODELS.get(self.protocol, "")
                    if default_model:
                        self.video_model = default_model
                # 只有未显式配置的分辨率跟随协议默认值。
                if not self._explicit_resolution:
                    self.video_resolution = PROTOCOL_REGISTRY.get(
                        self.protocol, {}).get("video_resolution") or "720p"
        if base_url:
            self.base_url = normalize_base_url(base_url, self.protocol)
            self._configured_base_url = base_url
            self._explicit_base_url = True
        if ark_access_key:
            self.ark_access_key = ark_access_key.strip()
        if ark_secret_key:
            self.ark_secret_key = ark_secret_key.strip()
        if face_image_url:
            self.face_image_url = face_image_url.strip()
        if reference_image_url is not None and reference_image_url.strip():
            # 显式给过（含 off/none）就记下来：off 归一成空表示关闭该段，
            # 不能再被 runner 的默认值补回去。
            raw = reference_image_url.strip()
            self._reference_image_explicit = True
            self.reference_image_url = "" if raw.lower() in REFERENCE_IMAGE_OFF_VALUES else raw
        if project_name is not None and project_name.strip():
            self.project_name = project_name.strip()
        if protocol_profile is not None:
            self.protocol_profile = protocol_profile or {}
        if task_tag:
            self.task_tag = _sanitize_tag(task_tag)
            self.output_dir = self.output_root / f"{self.task_tag}_{self.task_timestamp}"
        if model:
            self.video_model = model
            self._explicit_model = True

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
                return self._parse_yaml(f)
        example = self.config_path.parent / "asset-smoke.example.yaml"
        if example.exists():
            with open(example, "r", encoding="utf-8") as f:
                return self._parse_yaml(f)
        return {}

    @staticmethod
    def _parse_yaml(stream) -> Dict[str, Any]:
        try:
            data = yaml.safe_load(stream) or {}
        except yaml.YAMLError as exc:
            raise ValueError("YAML 格式错误") from exc
        if not isinstance(data, dict):
            raise ValueError("YAML 顶层须为对象")
        for key in ("video", "asset", "timeouts"):
            if key in data and not isinstance(data[key], dict):
                raise ValueError(f"{key} 须为对象")
        return expand_env(data)
