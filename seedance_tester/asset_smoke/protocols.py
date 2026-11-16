"""接口协议注册表：素材库冒烟支持的全部协议，一处声明、客户端只认维度。

新增一个「乖」协议（官方 Ark / 网关同族的换皮）= 在 ``PROTOCOL_REGISTRY``
加一个条目即可，asset_client / video_client / settings 零改动；只有出现
**新的行为怪癖**（响应形状、去重语义、轮询时序等，注册表维度表达不了的）
才需要新增维度值或在客户端加对应风格的分支。

每个条目的维度（其余键固定为 ``base_url`` / ``video_model`` 两个默认值，
用户显式配置仍可覆盖）：

  asset_family         — 素材面协议族，决定冒烟步骤模板（runner 分流）：
                           ark_action   — Ark Action 信封族（PascalCase + Result/
                                          ResponseMetadata），12 步完整模板：
                                          组/素材 CRUD + asset:// 出片 + 隔离删除
                           handle_rest  — REST 句柄族（{success, data} 信封，只有
                                          上传+查询两个动作、无删除端点），4 步
                                          lite 模板：上传 → Active → 句柄渲染 → 出片
                           direct       — 无素材面（火山官方素材库 API 仅支持
                                          AK/SK 签名鉴权，与视频生成的 API Key
                                          Bearer 是两套），3 步直出 lite 模板：
                                          纯文本提交 → 轮询 → 出片下载
  asset_action_endpoint — （仅 ark_action）素材 Action 统一入口路径，
                          ``POST {base}<path>?Action=<Action>&Version=``
  handle_endpoint       — （仅 handle_rest）句柄统一路径，
                          ``POST {base}<path>`` 上传 / ``GET {base}<path>/{id}`` 查询
  asset_list_style      — （仅 ark_action）列表类 Action 的过滤字段形态：
                            filter_wrapped — 过滤字段包在 ``body["Filter"]``（caih / ztuo），
                                             另支持 SortBy/SortOrder
                            top_level      — 过滤字段在 body 顶层、无 Filter 包装（LXRouter）；
                                             规范未定义的 Statuses/SortBy 一律不传
  video_style           — 视频生成报文族（决定提交体与轮询解析，见 video_client）：
                            ark_native    — 顶层 content[] 提交、裸任务对象轮询
                                            （小写状态，content.video_url，官方同族）
                            gateway_shell — metadata 包装提交、{code, data:{status(大写), result_url}}
                                            壳轮询（caih 网关门面）
  asset_base_url        — （可选）素材面独立域名：官方素材库在
                          ark.cn-beijing.volcengineapi.com，与视频域名
                          （ark.cn-beijing.volces.com）不同；缺省随 base_url
  asset_review_relaxed  — （可选）True 时 GetAsset 轮询至 Active 改为记录不判定
                          （官方素材库为虚拟人像 preview 库，合规审核排队不可控，
                          素材未 Active 时 asset:// 出片步 SKIP）
  video_submit_endpoint / video_status_endpoint — 视频提交与查单路径（{task_id} 占位）
"""
from __future__ import annotations

from typing import Any, Dict, Optional

PROTOCOL_REGISTRY: Dict[str, Dict[str, Any]] = {
    "gateway": {
        # token.caih 网关门面（one-api 系）：素材换门面路径，视频为 OpenAI 皮 + Ark 里子
        "asset_family": "ark_action",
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
        "asset_family": "ark_action",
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
        "asset_family": "ark_action",
        "asset_action_endpoint": "/api/v3/assets",
        "asset_list_style": "top_level",
        "video_style": "ark_native",
        "video_submit_endpoint": "/api/v3/contents/generations/tasks",
        "video_status_endpoint": "/api/v3/contents/generations/tasks/{task_id}",
        "base_url": "https://lxrouter.xinlx.com",
        "video_model": "seedance-2.0",
    },
    "tokenlio": {
        # TokenLio 网关（api.tokenlio.ai，API Key Bearer）：素材面 ark Action 家族
        # （Version 2024-01-01、ResponseMetadata 信封、asset:// 句柄、
        # Pending/Processing/Active/Failed 状态机；/api/v3/assets?Action= 与
        # /?Action= 双路径等价，取前者）。视频面 ark_native 同构：
        # /api/v3/contents/generations/tasks + /{id}，content[] 顶层、role 与
        # 媒体对象同级、status queued/running/succeeded/failed/cancelled/expired、
        # 出片 content.video_url；模型目录别名 seedance-2.0 / seedance-2.5 /
        # seedance-2.0-mini（非 doubao-seedance-* 原名）。怪癖：删组级联删组内
        # 素材；DELETE 不接受 running 态；删除不退款不撤任务；写操作幂等头
        # X-Tokenlio-Operation-Id（冒烟不依赖）。
        "asset_family": "ark_action",
        "asset_action_endpoint": "/api/v3/assets",
        "asset_list_style": "filter_wrapped",
        "video_style": "ark_native",
        "video_submit_endpoint": "/api/v3/contents/generations/tasks",
        "video_status_endpoint": "/api/v3/contents/generations/tasks/{task_id}",
        "base_url": "https://api.tokenlio.ai",
        "video_model": "seedance-2.0",
    },
    "seedance-max": {
        # dreamina Seedance 全能参考（model.service-inference.ai）：素材为 REST 句柄族
        # （POST /v2/sd-max/assets 上传拿 mva- 句柄、GET 同路径/{id} 轮询 Active；
        # {success, data} 信封，无组/列表/更新/删除端点——句柄 7 天自过期、素材接口
        # 不计费，故 lite 模板无隔离删除步骤）。视频为 /v2 统一格式：报文与官方同族
        # 但任务对象包在 {"task": {...}} 壳里，多 preparing 态（素材上传中），
        # 出片在 task.outputs[] 数组。
        "asset_family": "handle_rest",
        "handle_endpoint": "/v2/sd-max/assets",
        "video_style": "ark_native",
        "video_submit_endpoint": "/v2/video/generate",
        "video_status_endpoint": "/v2/video/tasks/{task_id}",
        "base_url": "https://model.service-inference.ai",
        "video_model": "dreamina-seedance-2-0-fast-260128-max",
    },
    "doubao-seedance-max": {
        # doubao Seedance 全能参考：与 seedance-max 完全同族（同一 /v2 统一格式视频
        # 接口、同样的句柄语义与信封），仅两处不同——素材句柄路径多 db 前缀、
        # 模型为 doubao-seedance-*-max 系。
        "asset_family": "handle_rest",
        "handle_endpoint": "/v2/db-sd-max/assets",
        "video_style": "ark_native",
        "video_submit_endpoint": "/v2/video/generate",
        "video_status_endpoint": "/v2/video/tasks/{task_id}",
        "base_url": "https://model.service-inference.ai",
        "video_model": "doubao-seedance-2-0-fast-260128-max",
    },
    "ark": {
        # 火山方舟官方直连（docs.volcengine.com/docs/ark）：视频提交/查询与官方
        # 文档一致（cgt- 任务号、content.video_url）；素材库（CreateAssetGroup/
        # CreateAsset，asset:// 引用）在 ark.cn-beijing.volcengineapi.com 上且
        # 仅支持 Access Key（HMAC-SHA256 签名）鉴权——与视频生成的 API Key
        # （Bearer）是两套鉴权，直出 lite 冒烟不触素材面（asset_family=direct，
        # 纯文本 content 提交）。旗舰能力开关见质检侧 VALID_API_TYPES=ark。
        "asset_family": "direct",
        "video_style": "ark_native",
        "video_submit_endpoint": "/api/v3/contents/generations/tasks",
        "video_status_endpoint": "/api/v3/contents/generations/tasks/{task_id}",
        "base_url": "https://ark.cn-beijing.volces.com",
        "video_model": "doubao-seedance-2-5-260628",
    },
    "ark-assets": {
        # 火山方舟官方素材库（A1b，12 步完整模板 + 宽松判定）：素材库 Action 系
        # 仅支持 Access Key（HMAC-SHA256 签名，volc_signer.py，域名
        # ark.cn-beijing.volcengineapi.com）。视频面走智能视觉 Lumi（2026-11-10
        # 真机测定：该通道 AK/SK 即可出片、支持 asset:// 引用素材库素材——假 ID
        # 同步报 asset not found 证明引用被解析；ark 数据面 API Key 对账户不可用
        # 时这是唯一视频通路）。判定放宽（asset_review_relaxed）：官方素材库为
        # 虚拟人像 preview 库（GroupType 仅 AIGC、合规审核排队不可控），GetAsset
        # 未 Active 记 SKIP 而非 FAIL，素材未 Active 时出片步连带 SKIP。
        # 前置：IAM AK/SK + 控制台签署授权函；测试素材需为合规虚拟人像图。
        "asset_family": "ark_action",
        "asset_action_endpoint": "/",
        "asset_list_style": "filter_wrapped",
        "asset_base_url": "https://ark.cn-beijing.volcengineapi.com",
        "asset_review_relaxed": True,
        "video_style": "ark_native",
        "video_client_style": "lumi",
        "lumi_base_url": "https://visual.volcengineapi.com",
        "video_submit_endpoint": "/",
        "video_status_endpoint": "/",
        "base_url": "https://ark.cn-beijing.volcengineapi.com",
        "video_model": "Seedance-2.0-fast",
    },
    "lumi": {
        # 火山智能视觉 Lumi 视频生成（visual.volcengineapi.com，服务 cv、区域
        # cn-north-1、AK/SK 签名，Version 2025-06-01）：直出 2 步（纯文本提交 →
        # 轮询出片）。任务语义与 ark 原生族同构（status succeeded/failed、
        # content.video_url 出片、asset:// 引用），全程不需要 API Key。模型别名
        # Seedance-2.0-fast（真机映射到 doubao-seedance-2-0-fast-260128）。
        "asset_family": "direct",
        "video_style": "ark_native",
        "video_client_style": "lumi",
        "lumi_base_url": "https://visual.volcengineapi.com",
        "video_submit_endpoint": "/",
        "video_status_endpoint": "/",
        "base_url": "https://visual.volcengineapi.com",
        "video_model": "Seedance-2.0-fast",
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


def is_handle_family(name: str) -> bool:
    """协议的素材面是否句柄族（决定冒烟步骤模板与平台冻结清单）。"""
    spec = get_protocol(name) or {}
    return spec.get("asset_family") == "handle_rest"


def is_direct_family(name: str) -> bool:
    """协议是否无素材面直出族（决定冒烟步骤模板与平台冻结清单）。"""
    spec = get_protocol(name) or {}
    return spec.get("asset_family") == "direct"
