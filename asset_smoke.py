"""素材库冒烟入口：10 个素材库 Action + asset:// 视频生成（12 步）。

与 ``newapi_smoke.py``（文生视频协议冒烟）并列，互不影响：

    python asset_smoke.py --config configs/asset-smoke/asset-smoke.yaml
    python asset_smoke.py --config configs/asset-smoke/asset-smoke.yaml --skip-video

配置模板：``configs/asset-smoke/asset-smoke.example.yaml``（api_key 建议用
``${SEEDANCE_API_KEY}`` 占位，避免明文落盘）。

退出码：0 全通过 | 1 有步骤失败 | 2 配置/用法错误。
"""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))

from seedance_tester import ensure_utf8_stdio  # noqa: E402
from seedance_tester.asset_smoke import main  # noqa: E402

if __name__ == "__main__":
    ensure_utf8_stdio()
    sys.exit(main())
