"""素材冒烟入口：Ark Action 族 12 步（组/素材 CRUD + asset:// 出片 + 隔离删除）、
句柄族协议（asset_family=handle_rest，如 seedance-max）4 步 lite（上传 → Active →
句柄渲染 → 出片，无删除端点、句柄自过期）；步骤模板按协议自动选择。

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
