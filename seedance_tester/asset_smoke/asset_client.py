"""素材库 Action 风格统一入口的 10 个接口封装。

协议：``POST {base}<action_endpoint>?Action=<Action>&Version=2024-01-01``，
成功时业务数据在 ``Result``，失败时错误在 ``ResponseMetadata.Error``。
字段一律 PascalCase（Id/Name/GroupId/Status/Items/TotalCount）。

各协议的入口路径与列表过滤字段形态见 ``protocols.py`` 注册表（唯一权威）；
客户端只按 ``asset_list_style`` 维度走两个分支，新增协议不改本文件。
"""
from __future__ import annotations

import time
from typing import Any, Dict, List, Optional, Tuple

from .base_client import AssetApiError, BaseClient, describe_non_json_body
from .protocols import PROTOCOL_NAMES, get_protocol


class AssetClient(BaseClient):
    DEFAULT_VERSION = "2024-01-01"

    def __init__(self, base_url: str, api_key: str, timeout: int = 30,
                 recorder=None, protocol: str = "gateway",
                 ark_access_key: str = "", ark_secret_key: str = "",
                 project_name: str = "", spec: Optional[Dict[str, Any]] = None):
        # AK/SK 齐备时启用火山 V4 请求签名（官方素材库 Action 系仅支持 Access Key
        # 鉴权）；签名头覆盖 session 的 Bearer。二者任缺其一按 Bearer 走（在官方
        # 端点上会以验签失败暴露）。
        signer = None
        if ark_access_key and ark_secret_key:
            from urllib.parse import urlsplit

            from .volc_signer import sign_request

            def _signer(method, url, params, body_str,
                        _ak=ark_access_key, _sk=ark_secret_key):
                parts = urlsplit(url)
                return sign_request(
                    method=method, host=parts.hostname or "",
                    path=parts.path or "/", query_params=params, body=body_str,
                    access_key=_ak, secret_key=_sk)

            signer = _signer
        super().__init__(base_url, api_key, timeout=timeout, recorder=recorder,
                         request_signer=signer)
        spec = spec if spec is not None else get_protocol(protocol)
        if spec is None:
            raise ValueError(f"未知接口协议: {protocol!r}（注册表支持：{', '.join(PROTOCOL_NAMES)}）")
        self.protocol = protocol
        self.action_endpoint = spec["asset_action_endpoint"]
        self.asset_list_style = spec["asset_list_style"]
        # 火山项目名（可选）：非空时注入所有 Action 请求体的 ProjectName。官方
        # 默认 default；子账号项目级授权时须与授权项目一致，否则 IAM 拒绝。
        self.project_name = (project_name or "").strip()

    def invoke_action(
        self,
        action: str,
        body: Optional[Dict[str, Any]] = None,
        version: str = DEFAULT_VERSION,
        expected_status: int = 200,
    ) -> Tuple[Dict[str, Any], str]:
        """调用 Action 统一入口，返回 (Result 字典, RequestId)。"""
        params = {"Action": action, "Version": version}
        data = dict(body) if body is not None else {}
        if self.project_name and "ProjectName" not in data:
            data["ProjectName"] = self.project_name
        resp = self.request("POST", self.action_endpoint, params=params, data=data)

        header_req_id = resp.headers.get("X-Oneapi-Request-Id") or ""
        try:
            data = resp.json()
        except Exception:
            raise AssetApiError(
                message=f"接口返回非合法 JSON (HTTP {resp.status_code}): {describe_non_json_body(resp)}",
                status_code=resp.status_code,
                request_id=header_req_id,
                action=action,
            )

        req_id = self.extract_request_id(resp, data) or header_req_id

        if resp.status_code != expected_status:
            err_code = "UnknownError"
            err_msg = f"HTTP {resp.status_code}"
            if isinstance(data, dict):
                metadata = data.get("ResponseMetadata")
                if isinstance(metadata, dict) and isinstance(metadata.get("Error"), dict):
                    err = metadata["Error"]
                    err_code = err.get("Code", err_code)
                    err_msg = err.get("Message", err_msg)
                elif "error" in data:
                    err_code = str(data["error"])
                    err_msg = str(data.get("message") or data.get("error"))
                elif "message" in data:
                    err_msg = str(data["message"])

            raise AssetApiError(
                message=f"调用 {action} 失败: {err_msg}",
                status_code=resp.status_code,
                request_id=req_id,
                action=action,
                error_code=err_code,
                response_body=data,
            )

        result = data.get("Result", {}) if isinstance(data, dict) else {}
        return result, req_id

    # ---------------- 素材组 5 个 Action ----------------

    def create_asset_group(self, name: str, description: str = "",
                           group_type: str = "AIGC") -> Tuple[Dict[str, Any], str]:
        """1. CreateAssetGroup"""
        return self.invoke_action("CreateAssetGroup", body={
            "Name": name, "Description": description, "GroupType": group_type,
        })

    def list_asset_groups(
        self,
        filter_dict: Optional[Dict[str, Any]] = None,
        page_number: int = 1,
        page_size: int = 10,
        sort_by: Optional[str] = None,
        sort_order: Optional[str] = None,
    ) -> Tuple[Dict[str, Any], str]:
        """2. ListAssetGroups"""
        body: Dict[str, Any] = {"PageNumber": page_number, "PageSize": page_size}
        if self.asset_list_style == "top_level":
            # 规范只定义分页字段、没有 Filter/SortBy；多余字段有被 422 拒收的
            # 风险，宁可不传（全量列表的断言仍成立）。
            return self.invoke_action("ListAssetGroups", body=body)
        if filter_dict:
            body["Filter"] = filter_dict
        if sort_by:
            body["SortBy"] = sort_by
        if sort_order:
            body["SortOrder"] = sort_order
        return self.invoke_action("ListAssetGroups", body=body)

    def get_asset_group(self, group_id: str) -> Tuple[Dict[str, Any], str]:
        """3. GetAssetGroup"""
        return self.invoke_action("GetAssetGroup", body={"Id": group_id})

    def update_asset_group(self, group_id: str, name: Optional[str] = None,
                           description: Optional[str] = None) -> Tuple[Dict[str, Any], str]:
        """4. UpdateAssetGroup"""
        body: Dict[str, Any] = {"Id": group_id}
        if name is not None:
            body["Name"] = name
        if description is not None:
            body["Description"] = description
        return self.invoke_action("UpdateAssetGroup", body=body)

    def delete_asset_group(self, group_id: str) -> Tuple[Dict[str, Any], str]:
        """5. DeleteAssetGroup"""
        return self.invoke_action("DeleteAssetGroup", body={"Id": group_id})

    # ---------------- 素材 5 个 Action ----------------

    def create_asset(self, group_id: str, url: str, asset_type: str = "Image",
                     name: Optional[str] = None) -> Tuple[Dict[str, Any], str]:
        """6. CreateAsset（异步，需轮询至 Active）"""
        body: Dict[str, Any] = {"GroupId": group_id, "URL": url, "AssetType": asset_type}
        if name:
            body["Name"] = name
        return self.invoke_action("CreateAsset", body=body)

    def list_assets(
        self,
        group_ids: Optional[List[str]] = None,
        statuses: Optional[List[str]] = None,
        page_number: int = 1,
        page_size: int = 10,
        group_type: str = "AIGC",
    ) -> Tuple[Dict[str, Any], str]:
        """7. ListAssets"""
        body: Dict[str, Any] = {"PageNumber": page_number, "PageSize": page_size}
        if self.asset_list_style == "top_level":
            # 过滤字段在顶层、无 Filter 包装；Statuses 未在规范中定义，不透传
            # （冒烟流程只用 GroupIds 过滤）。
            if group_ids:
                body["GroupIds"] = group_ids
            return self.invoke_action("ListAssets", body=body)
        # 官方口径 Filter.GroupType 必选（AIGC/LivenessFace），缺失即
        # MissingParameter.Filter.GroupType；冒烟建组固定 AIGC（虚拟人像库）。
        filter_dict: Dict[str, Any] = {"GroupType": group_type}
        if group_ids:
            filter_dict["GroupIds"] = group_ids
        if statuses:
            filter_dict["Statuses"] = statuses
        body["Filter"] = filter_dict
        return self.invoke_action("ListAssets", body=body)

    def get_asset(self, asset_id: str) -> Tuple[Dict[str, Any], str]:
        """8. GetAsset"""
        return self.invoke_action("GetAsset", body={"Id": asset_id})

    def update_asset(self, asset_id: str, name: str) -> Tuple[Dict[str, Any], str]:
        """9. UpdateAsset"""
        return self.invoke_action("UpdateAsset", body={"Id": asset_id, "Name": name})

    def delete_asset(self, asset_id: str) -> Tuple[Dict[str, Any], str]:
        """10. DeleteAsset"""
        return self.invoke_action("DeleteAsset", body={"Id": asset_id})

    # ---------------- 轮询 ----------------

    def wait_for_asset_active(self, asset_id: str, timeout: int = 60, interval: int = 3,
                              callback=None) -> Tuple[Dict[str, Any], str]:
        """轮询 GetAsset 直到 Status == Active；Failed 立即报错，超时也报错。"""
        start = time.time()
        last_req_id = ""
        while time.time() - start < timeout:
            result, req_id = self.get_asset(asset_id)
            last_req_id = req_id
            status = result.get("Status", "")
            if callback:
                callback(status, round(time.time() - start, 1))
            if status == "Active":
                return result, req_id
            if status == "Failed":
                raise AssetApiError(
                    message=f"素材处理失败 (Status=Failed): {result}",
                    request_id=req_id,
                    action="GetAsset",
                )
            time.sleep(interval)

        raise AssetApiError(
            message=f"轮询素材状态超时 ({timeout}s)，当前状态仍未达到 Active",
            request_id=last_req_id,
            action="GetAsset",
        )
