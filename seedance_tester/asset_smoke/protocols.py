"""接口协议注册表：素材库冒烟支持的全部协议，一处声明、客户端只认维度。

新增一个「乖」协议（官方 Ark / 网关同族的换皮）= 在 ``PROTOCOL_REGISTRY``
加一个条目即可，asset_client / video_client / settings 零改动；只有出现
**新的行为怪癖**（响应形状、去重语义、轮询时序等，注册表维度表达不了的）
才需要新增维度值或在客户端加对应风格的分支。

每个条目的维度（其余键固定为 ``base_url`` / ``video_model`` 两个默认值，
用户显式配置仍可覆盖）：

  asset_action_endpoint — 素材 Action 统一入口路径，``POST {base}<path>?Action=<Action>&Version=``；
                          三套协议的 Action 信封同族（PascalCase + Result/ResponseMetadata）
  asset_list_style      — 列表类 Action 的过滤字段形态：
                            filter_wrapped — 过滤字段包在 ``body["Filter"]``（caih / ztuo），
                                             另支持 SortBy/SortOrder
                            top_level      — 过滤字段在 body 顶层、无 Filter 包装（LXRouter）；
                                             规范未定义的 Statuses/SortBy 一律不传
  video_style           — 视频生成报文族（决定提交体与轮询解析，见 video_client）：
                            ark_native    — 顶层 content[] 提交、裸任务对象轮询
                                            （小写状态 6 态，content.video_url，官方同族）
                            gateway_shell — metadata 包装提交、{code, data:{status(大写), result_url}}
                                            壳轮询（caih 网关门面）
  video_submit_endpoint / video_status_endpoint — 视频提交与查单路径（{task_id} 占位）
"""
from __future__ import annotations

from typing import Any, Dict, Optional

PROTOCOL_REGISTRY: Dict[str, Dict[str, Any]] = {
    "gateway": {
        # token.caih 网关门面（one-api 系）：素材换门面路径，视频为 OpenAI 皮 + Ark 里子
        "asset_action_endpoint": "/openapi/v1/asset-api",
        "asset_list_style": "filter_wrapped",
        "video_style": "gateway_shell",
        "video_submit_endpoint": "/v1/video/generations",
        "video_status_endpoint": "/v1/video/generations/{task_id}",
        "base_url": "https://token.caih.com",
        "video_model": "doubao-seedance-2-0-260128",
    },
    "ztuo": {
        # 正拓智能原生（www.ztuo.com）：官方 Ark 骨架，素材 Action 挂在 /api/v3/ 根路径
        "asset_action_endpoint": "/api/v3/",
        "asset_list_style": "filter_wrapped",
        "video_style": "ark_native",
        "video_submit_endpoint": "/api/v3/contents/generations/tasks",
        "video_status_endpoint": "/api/v3/contents/generations/tasks/{task_id}",
        "base_url": "https://www.ztuo.com",
        "video_model": "doubao-seedance-2.0",
    },
    "xinlingxi": {
        # 新灵犀 LXRouter（lxrouter.xinlx.com）：视频与 ztuo 完全同形；
        # 差异在素材路径（多 assets 后缀）与列表过滤字段在顶层（无 Filter 包装）
        "asset_action_endpoint": "/api/v3/assets",
        "asset_list_style": "top_level",
        "video_style": "ark_native",
        "video_submit_endpoint": "/api/v3/contents/generations/tasks",
        "video_status_endpoint": "/api/v3/contents/generations/tasks/{task_id}",
        "base_url": "https://lxrouter.xinlx.com",
        "video_model": "seedance-2.0",
    },
    # 新增协议照此格式追加；乖协议无需改任何客户端代码。
}

DEFAULT_PROTOCOL = "gateway"
PROTOCOL_NAMES = tuple(PROTOCOL_REGISTRY)


def normalize_protocol(value: str | None) -> str:
    """协议名规整：大小写/空白容错，空值回落默认协议。非法值原样返回，由调用方报错。"""
    v = (value or "").strip().lower()
    return v or DEFAULT_PROTOCOL


def get_protocol(name: str) -> Optional[Dict[str, Any]]:
    """按名取协议维度声明；未注册的协议返回 None（调用方决定报错口径）。"""
    if not name:
        return PROTOCOL_REGISTRY[DEFAULT_PROTOCOL]
    return PROTOCOL_REGISTRY.get(name)
