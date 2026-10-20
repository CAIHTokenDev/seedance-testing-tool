"""Token 平台素材库冒烟测试：10 个 Action + asset:// 视频生成端到端验证。

与 ``newapi_smoke.py`` 并列的独立入口，由根目录 ``asset_smoke.py`` 调用::

    python asset_smoke.py --config configs/asset-smoke/asset-smoke.yaml
    python asset_smoke.py --config ... --skip-video   # 只验素材库 10 个 Action

验证范围（12 步）：
  素材组  CreateAssetGroup / ListAssetGroups / GetAssetGroup / UpdateAssetGroup
  素材    CreateAsset → 轮询 Active → GetAsset / ListAssets / UpdateAsset
  视频    以 asset://<asset_id> 提交 /v1/video/generations 并下载落盘
  删除    DeleteAsset / DeleteAssetGroup（只在临时资源上验证，主资源永久保留）

配置与产物目录见 ``configs/asset-smoke/asset-smoke.example.yaml``。
"""
from .runner import main, run_smoke

__all__ = ["main", "run_smoke"]
