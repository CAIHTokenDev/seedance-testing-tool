"""彩色控制台 + 文件日志，``sk-`` 密钥自动脱敏。

ANSI 颜色与 ``newapi_smoke.py`` 的纯文本输出刻意不同：素材库冒烟步骤多、耗时长
（视频渲染常 1-3 分钟），一眼看清哪一步在等、哪一步挂了比整齐的纯文本更有用。
"""
from __future__ import annotations

import re
from datetime import datetime
from pathlib import Path
from typing import Optional


class SmokeLogger:
    RESET = "\033[0m"
    BOLD = "\033[1m"
    RED = "\033[31m"
    GREEN = "\033[32m"
    YELLOW = "\033[33m"
    BLUE = "\033[34m"
    CYAN = "\033[36m"
    WHITE = "\033[37m"

    def __init__(self, log_file: Optional[Path] = None):
        self.log_file = log_file
        if self.log_file:
            self.log_file.parent.mkdir(parents=True, exist_ok=True)

    @staticmethod
    def _mask_sensitive(text: str) -> str:
        return re.sub(r"sk-[a-zA-Z0-9_\-]{4,}",
                      lambda m: f"{m.group(0)[:6]}****{m.group(0)[-4:]}", text)

    def _log(self, level: str, color: str, msg: str) -> None:
        now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        safe = self._mask_sensitive(msg)
        print(f"{self.WHITE}[{now}]{self.RESET} {color}{self.BOLD}[{level}]{self.RESET} {safe}", flush=True)
        if self.log_file:
            try:
                with open(self.log_file, "a", encoding="utf-8") as f:
                    f.write(f"[{now}] [{level}] {safe}\n")
            except OSError:
                pass

    def info(self, msg: str) -> None:
        self._log("INFO", self.CYAN, msg)

    def step(self, msg: str) -> None:
        self._log("STEP", self.BLUE, msg)

    def success(self, msg: str) -> None:
        self._log("PASS", self.GREEN, msg)

    def wait(self, msg: str) -> None:
        self._log("WAIT", self.YELLOW, msg)

    def warn(self, msg: str) -> None:
        self._log("WARN", self.YELLOW, msg)

    def error(self, msg: str) -> None:
        self._log("FAIL", self.RED, msg)
