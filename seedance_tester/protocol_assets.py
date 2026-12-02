"""素材能力与测试资源归属。能力决定步骤是否适用，远端失败仍照常判 FAIL。"""
from __future__ import annotations

from dataclasses import dataclass, field

ACTION_STEPS = {
    "create-asset-group": "CreateAssetGroup", "list-asset-groups": "ListAssetGroups",
    "get-asset-group": "GetAssetGroup", "update-asset-group": "UpdateAssetGroup",
    "create-asset": "CreateAsset", "get-asset": "GetAsset", "list-assets": "ListAssets",
    "update-asset": "UpdateAsset", "delete-asset-isolated": "DeleteAsset",
    "delete-asset-group-isolated": "DeleteAssetGroup", "create-face-asset": "CreateAsset",
}
ACTION_OPERATIONS = frozenset(ACTION_STEPS.values())


@dataclass(frozen=True)
class AssetCapabilities:
    family: str
    operations: frozenset[str]

    @classmethod
    def from_spec(cls, spec: dict):
        family = spec.get("asset_family", "direct")
        defaults = {"ark_action": ACTION_OPERATIONS, "handle_rest": frozenset(("UploadAsset", "GetAsset")),
                    "multipart_file": frozenset(("UploadAsset",)), "direct": frozenset(),
                    "mapped": frozenset(("UploadAsset", "GetAsset")) if "query" in spec.get("definition", {}).get("assets", {}) else frozenset(("UploadAsset",))}
        return cls(family, frozenset(spec.get("asset_operations", defaults[family])))

    def skip_reason(self, case_id: str) -> str:
        action = ACTION_STEPS.get(case_id)
        if action and self.family == "ark_action" and action not in self.operations:
            return f"渠道档案声明不支持 {action}，本步骤不适用"
        required = {"delete-asset-isolated": {"CreateAsset", "GetAsset"},
                    "delete-asset-group-isolated": {"CreateAssetGroup", "GetAssetGroup"},
                    "update-asset": {"GetAsset"}, "update-asset-group": {"GetAssetGroup"}}
        missing = required.get(case_id, set()) - self.operations
        if self.family == "ark_action" and missing:
            return f"缺少校验依赖能力 {', '.join(sorted(missing))}，本步骤不适用"
        return ""

    def public(self) -> dict:
        return {"family": self.family, "operations": sorted(self.operations),
                "readiness": "poll" if self.family in ("ark_action", "handle_rest") else "immediate"}


@dataclass
class ResourceLedger:
    retained: set[tuple[str, str]] = field(default_factory=set)
    temporary: set[tuple[str, str]] = field(default_factory=set)

    def protect(self, kind: str, resource_id: str):
        self.retained.add((kind, resource_id))

    def claim(self, kind: str, resource_id: str, observed: dict, expected_name: str,
              expected_group: str | None = None):
        if (kind, resource_id) in self.retained:
            raise AssertionError(f"渠道创建去重返回主素材/素材组 Id {resource_id}，已跳过删除以保护主素材")
        if observed.get("Id") != resource_id or observed.get("Name") != expected_name:
            raise AssertionError("无法核验临时资源的 Id/Name 归属，已跳过删除")
        if expected_group is not None and observed.get("GroupId") != expected_group:
            raise AssertionError("临时素材所属组不符，已跳过删除")
        self.temporary.add((kind, resource_id))

    def authorize_delete(self, kind: str, resource_id: str):
        if (kind, resource_id) not in self.temporary or (kind, resource_id) in self.retained:
            raise AssertionError("拒绝删除未核验归属或需保留的资源")
