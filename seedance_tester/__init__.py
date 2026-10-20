"""Seedance 视频测试工具（通用版）。

两大子模块：
- 满血质检（single.py）：对任意 New API 网关上宣称"满血 Seedance 2.0"的渠道做实证质检，
  不轻信 API 声明参数，一切以下载回传视频的 ffprobe 实测 + 能力指纹为准。
- 视频压测（videostress/ + videostress_single.py）：文生视频 T2V 性能与容量压测
  （并发梯度、端到端延迟、服务端推理耗时、吞吐、SLA 红线、Token 计费审计），
  移植自 general-video-model-testing-tool；VLM 视频理解压测为二期能力。
独立 CLI：python -m seedance_tester.videostress_cli -f configs/quality-check/stress_*.yaml
"""
import sys

__version__ = "1.2.0"


def ensure_utf8_stdio() -> None:
    """把 stdout/stderr 切到 UTF-8（errors=replace）。

    中文 Windows 控制台默认 GBK：本工具的日志含中文与 emoji（❌/✅/⛔），
    GBK 编不了 emoji，`print` 直接抛 UnicodeEncodeError 且工具中途崩掉。
    所有入口（run.py / newapi_smoke.py / single.py）在启动时调用它——
    平台子进程虽已设 PYTHONIOENCODING 环境变量，独立使用（终端直跑）时没有
    这个环境，必须在这里兜底。errors=replace 保证重定向到文件/管道时也不失败。
    """
    for stream in (sys.stdout, sys.stderr):
        try:
            if stream is not None:
                stream.reconfigure(encoding="utf-8", errors="replace")
        except (AttributeError, ValueError):
            pass  # 非文本流或已关闭时跳过
