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
                           multipart_file — multipart 文件直传族（Sand AI）：
                                          POST {asset_base}<path> 传本地文件拿
                                          数字 id，无状态机、无 URL 拉取形态，
                                          2 步模板：上传 → asset:// 引用出片
  asset_action_endpoint — （仅 ark_action）素材 Action 统一入口路径，
                          ``POST {base}<path>?Action=<Action>&Version=``
  handle_endpoint       — （仅 handle_rest）句柄统一路径，
                          ``POST {base}<path>`` 上传 / ``GET {base}<path>/{id}`` 查询
  asset_upload_endpoint — （仅 multipart_file）文件上传路径（multipart/form-data，
                          字段名 file），返回 {"id": <数字>}
  asset_query_endpoint  — （仅 multipart_file）素材查询路径（{asset_id} 占位），
                          只回签名 URL，没有 Processing/Active 状态机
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
                            sandai_native — parts[] 提交 + aspectRatio（无 ratio/content）、
                                            提交回 202、轮询 {status, output.videoUrl}
                                            （queued/processing/succeeded/failed/canceled，
                                            取消态单 L，与 ark 族 cancelled 不同拼写）
  asset_base_url        — （可选）素材面独立域名：官方素材库在
                          ark.cn-beijing.volcengineapi.com，与视频域名
                          （ark.cn-beijing.volces.com）不同；缺省随 base_url
  asset_review_relaxed  — （可选）True 时 GetAsset 轮询至 Active 改为记录不判定
                          （官方素材库为虚拟人像 preview 库，合规审核排队不可控，
                          素材未 Active 时 asset:// 出片步 SKIP）
  video_submit_endpoint / video_status_endpoint — 视频提交与查单路径（{task_id} 占位）
"""
from __future__ import annotations

import re
from typing import Any, Dict, List, Optional
from urllib.parse import urlsplit

# 参考图测试图的默认值（仅直出族的 reference-image-render 段使用）：
# 与素材库测试图同源——仓库自持文件经 gitee raw 引用，第三方图床会被悄悄删。
# 直出族默认用它开跑，无需任何配置即可验证 role=reference_image 链路；
# 要关闭该段，把 reference_image_url 显式置为 off/none/false/0/- 之一。
DEFAULT_REFERENCE_IMAGE = (
    "https://gitee.com/he-bin-gitee/seedance-testing-tool/raw/master/assets/test_image.png"
)

PROTOCOL_REGISTRY: Dict[str, Dict[str, Any]] = {
    "gateway": {
        "base_path_policy": "strip_known_version",
        "label": "Token 网关（素材库）",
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
        "base_path_policy": "strip_known_version",
        "label": "正拓智能（素材库）",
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
        "base_path_policy": "strip_known_version",
        "label": "新灵犀 LXRouter（素材库）",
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
        "base_path_policy": "strip_known_version",
        "label": "TokenLio（素材库）",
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
        "base_path_policy": "strip_known_version",
        "label": "Dreamina 全能参考（句柄）",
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
        "base_path_policy": "strip_known_version",
        "label": "Doubao 全能参考（句柄）",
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
        "base_path_policy": "strip_known_version",
        "label": "火山方舟（视频直出）",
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
        "base_path_policy": "strip_known_version",
        "label": "火山官方素材库（AK/SK）",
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
        "base_path_policy": "strip_known_version",
        "label": "火山智能视觉（AK/SK 直出）",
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
    "sandai": {
        "base_path_policy": "strip_known_version",
        "label": "Sand AI（方舟兼容）",
        # Sand AI 开放平台（platform.sandai.cn，模型 magi-2）：官方提供两套 API，
        # 这里接**方舟兼容版**——视频面与 ark_native 完全同构（顶层 content[]、
        # duration/ratio/resolution、queued/running/succeeded/failed/cancelled/
        # expired 状态、content.video_url 出片），只用换 base_url：
        #   https://api.sandai.cn/compatible/ark/api/v3
        # 不选原生 /v2 版（报文为 parts[] + aspectRatio、出片在 output.videoUrl、
        # 状态叫 processing，需另写报文族与轮询分支）。
        #
        # 素材面是本协议唯一需要代码适配的地方：上传为 **multipart 文件直传**
        # （POST /v1/assets，字段名 file），返回 {"id": <int64>}，没有状态机也
        # 没有 URL 拉取形态——现有 Ark Action 族（信封 + URL）与句柄族（URL +
        # Processing→Active）都套不上，故新增 asset_family=multipart_file 族：
        # 上传 → 引用出片两步（无组/列表/更新/删除端点；查询 GET /v1/assets/{id}
        # 只回签名 URL，不用于 Active 轮询）。删除端点文档存在但未公开契约，
        # 冒烟不触。
        "asset_family": "multipart_file",
        "asset_upload_endpoint": "/v1/assets",
        "asset_query_endpoint": "/v1/assets/{asset_id}",
        "video_style": "ark_native",
        # 版本段 /api/v3 必须写进端点路径而不是 base_url：settings.normalize_base_url
        # 会剥掉末尾的 /api/v3（ztuo 等协议的填法），若 base_url 写成
        # .../compatible/ark/api/v3 会被剥成 .../compatible/ark，端点又只有
        # /contents/...，最终 URL 丢版本段（2026-11-30 实测踩过）。
        "video_submit_endpoint": "/api/v3/contents/generations/tasks",
        "video_status_endpoint": "/api/v3/contents/generations/tasks/{task_id}",
        # 素材在域名根 /v1/assets，视频在 /compatible/ark/api/v3，故素材面需
        # 独立域名（asset_base_url）；缺省回落 base_url 会拼出错误路径。
        "asset_base_url": "https://api.sandai.cn",
        "base_url": "https://api.sandai.cn/compatible/ark",
        "video_model": "magi-2",
        # 该通道只接受 1080p（官方文档：resolution 仅支持 1080p，省略时默认它）；
        # 冒烟默认 720p 会被 InvalidParameter 拒绝，故在此声明默认档。
        "video_resolution": "1080p",
    },
    "sandai-native": {
        "base_path_policy": "strip_known_version",
        "label": "Sand AI（原生 parts）",
        # Sand AI 开放平台**原生版**（platform.sandai.cn/docs/create-generation）：
        # 与 sandai（方舟兼容版）共用同一套素材面（POST /v1/assets multipart 直传、
        # GET /v1/assets/{id} 只回签名 URL），差异全在视频面：
        #   提交  POST /v2/generations → **HTTP 202** + {"id":"987654321"}
        #        （兼容版是 200；202 若按非 200 判失败会误报，见 video_client）
        #   报文  {model, parts:[{type:"text",text}, {type:"reference_image",
        #         image:{assetId:"<十进制 id>"}}], duration, aspectRatio}
        #        —— 无 content[]/ratio/role，参考素材放 parts[].image.assetId
        #   轮询  GET /v2/generations/{id} → {status, output:{videoUrl}, error}
        #        状态 queued/processing/succeeded/failed/**canceled**（单 L）；
        #        没有 progress 字段
        # 选原生版而非兼容版的理由：这是供应商的一等接口，兼容层只覆盖方舟报文
        # 子集（如 --generate_audio/watermark 等原生参数），两条链路的限流额度
        # 也各自计数。冒烟两版都测才能区分"兼容层坏了"还是"视频面坏了"。
        "asset_family": "multipart_file",
        "asset_upload_endpoint": "/v1/assets",
        "asset_query_endpoint": "/v1/assets/{asset_id}",
        "video_style": "sandai_native",
        "video_submit_endpoint": "/v2/generations",
        "video_status_endpoint": "/v2/generations/{task_id}",
        "asset_base_url": "https://api.sandai.cn",
        "base_url": "https://api.sandai.cn",
        "video_model": "magi-2",
        # 原生版同兼容版：resolution 仅接受 1080p（省略时默认它）。
        "video_resolution": "1080p",
    },
    "magi-doubao": {
        "base_path_policy": "exact",
        "label": "Magi 方舟中转（租户网关）",
        # magi-2 的**方舟报文中转网关**（供应商文档标题「magi-2-doubao 直连」，
        # 协议栏写 "doubao 直连"）：报文与端点语义跟 ark_native 完全同族——
        # content[] + role=reference_image + ratio + resolution、裸任务对象轮询、
        # 状态 queued/running/succeeded/failed/expired/**cancelled**（双 L）、出片
        # content.video_url。因此 video_style 直接复用 ark_native，零新代码。
        #
        # 与本仓库另外两个 Sand 条目的区别（三个是**不同**的接入面，别混）：
        #   sandai         — 官方方舟兼容层，/compatible/ark/api/v3/...
        #   sandai-native  — 官方原生 /v2，parts[] + aspectRatio
        #   magi-doubao    — 第三方网关，/v2/llm/doubao/contents/generations/tasks
        #
        # 域名与路径前缀因租户而异（新版统一 Base URL 形如 https://<host>/v2/llm，
        # V2/V1 版网关又是 /v2/gws/<GATEWAY_ID>、/v1/<tenant_id>），注册表给不出
        # 有意义的默认值，故 base_url 留空并声明 requires_base_url——缺 Base URL
        # 时直接退出码 2，不让它静默回落到默认协议的域名跑到别家去。
        #
        # 素材面：文档确认 content[].image_url.url 支持 asset://（"同组织上传素材"），
        # 但**未公开素材上传端点**，故按 direct（无素材面）走，只测
        # 文本提交 → 轮询 → 下载两步。
        "asset_family": "direct",
        "video_style": "ark_native",
        "video_submit_endpoint": "/doubao/contents/generations/tasks",
        "video_status_endpoint": "/doubao/contents/generations/tasks/{task_id}",
        "base_url": "",
        "requires_base_url": True,
        "video_model": "magi-2",
        # 该通道只接受 1080p（文档原文：仅支持 1080p，省略/null/空字符串均默认
        # 1080p）。冒烟默认 720p 会被参数层拒，故在此声明默认档。
        "video_resolution": "1080p",
    },
    "sky-video": {
        "base_path_policy": "strip_known_version",
        "label": "昆仑万维 SP AI（sky-video）",
        # SP AI MV video（昆仑万维 skyproduction，sky-video 系列）：报文与
        # ark_native 同族（content[] + role + ratio + resolution），创建回
        # **202**、id 形如 gen_xxx。三个档案表达不了的怪癖：
        #   1. 提交**必须**带 Idempotency-Key 头（1–128 位 [A-Za-z0-9._:-]），
        #      缺了直接 400 → requires_idempotency_key（客户端每次提交生成 uuid）
        #   2. 产物在 **data[].url**（数组；要尾帧时另有 data[].last_frame_url）
        #      → ark_native 出片提取已加该兜底
        #   3. 终态含 **timeout** → ARK_FAILED 已纳入，避免空转到本地轮询超时
        # 素材面：文档只写"图片 active 后可用 asset://<id>"，全文无上传端点，
        # 故按 direct（无素材面）走；参考图用公网 HTTPS 直链 + role=reference_image
        # （直出族默认参考图段正好覆盖）。模型目录：sky-video-2 / -4-fast /
        # -4-mini / -4-5 / -9-2.5 等，分辨率档位随模型不同，默认 720p 是共有档。
        "asset_family": "direct",
        "video_style": "ark_native",
        "video_submit_endpoint": "/openapi/v1/videos/generations",
        "video_status_endpoint": "/openapi/v1/videos/generations/{task_id}",
        "requires_idempotency_key": True,
        "base_url": "https://api-v6.skyproduction.cn",
        "video_model": "sky-video-2",
        "video_resolution": "720p",
    },
    "custom": {
        "base_path_policy": "exact",
        "label": "自定义协议",
        # 自定义协议档案（前端探测/填表生成 protocol_profile，CLI --protocol-profile
        # 内联 JSON 传入）：全部维度由档案提供/覆盖，此处仅是无害兜底（平台提交时
        # 仍会按白名单校验档案，custom 须显式给 base_url 与素材路径）。字段校验见
        # validate_profile；未知字段拒绝。
        "asset_family": "direct",
        "video_style": "ark_native",
        "video_submit_endpoint": "/api/v3/contents/generations/tasks",
        "video_status_endpoint": "/api/v3/contents/generations/tasks/{task_id}",
        "base_url": "",
        "video_model": "",
    },
    # 新增协议照此格式追加；乖协议无需改任何客户端代码。
}

# protocol_profile 允许覆盖的字段白名单（前端探测/填表与 CLI 档案共用）。
PROFILE_FIELDS = (
    "asset_family", "asset_action_endpoint", "handle_endpoint", "asset_list_style",
    "asset_upload_endpoint", "asset_query_endpoint",
    "video_style", "video_client_style", "video_submit_endpoint",
    "video_status_endpoint", "asset_base_url", "lumi_base_url",
    "video_model", "video_resolution", "requires_idempotency_key",
    "asset_review_relaxed", "base_path_policy", "asset_operations",
)
_PROFILE_PATH_RE = re.compile(r"^/[A-Za-z0-9/_.{}\-]*$")


def protocol_catalog() -> Dict[str, Any]:
    """平台与 CLI 共用的协议目录；默认参数、能力与档案均从注册表派生。

    defaults 是任务级可选段的默认值：平台建任务时按它补齐空值，让"页面上
    看到的"与"实际执行的"一致（否则直出族会静默用默认参考图多跑一次出片）。
    """
    from .protocol_assets import AssetCapabilities
    return {"version": 1, "default_protocol": DEFAULT_PROTOCOL,
            "defaults": {"reference_image_url": DEFAULT_REFERENCE_IMAGE},
            "items": [
                {
                    "id": name,
                    "label": spec.get("label", name),
                    "base_url": spec.get("base_url", ""),
                    "video_model": spec.get("video_model", ""),
                    "video_resolution": spec.get("video_resolution", "720p"),
                    "auth_mode": "aksk" if spec.get("video_client_style") == "lumi" else "bearer",
                    "requires_base_url": bool(spec.get("requires_base_url")),
                    "capabilities": AssetCapabilities.from_spec(spec).public(),
                    "profile": {**{k: v for k, v in spec.items() if k in PROFILE_FIELDS},
                                "base_path_policy": spec.get("base_path_policy", "exact"),
                                "video_resolution": spec.get("video_resolution", "720p"),
                                "requires_idempotency_key": bool(spec.get("requires_idempotency_key")),
                                "asset_review_relaxed": bool(spec.get("asset_review_relaxed")),
                                **({"asset_operations": sorted(AssetCapabilities.from_spec(spec).operations)}
                                   if spec.get("asset_family") == "ark_action" else {})},
                }
                for name, spec in PROTOCOL_REGISTRY.items()
            ]}


def validate_profile(profile: Any) -> List[str]:
    """protocol_profile 白名单校验，返回错误列表（空 = 通过）。与注册表同源：
    枚举取值与客户端分支一一对应，路径字段须以 / 开头（工具按 base_url + path 拼）。"""
    if not isinstance(profile, dict):
        return ["protocol_profile 须为 JSON 对象"]
    errs: List[str] = []
    unknown = sorted(set(map(str, profile)) - set(PROFILE_FIELDS))
    if unknown:
        errs.append(f"含未知字段: {', '.join(unknown)}（允许: {', '.join(PROFILE_FIELDS)}）")
    if profile.get("base_path_policy", "exact") not in ("exact", "strip_known_version"):
        errs.append("base_path_policy 仅限 exact / strip_known_version")
    operations = profile.get("asset_operations")
    if operations is not None:
        from .protocol_assets import ACTION_OPERATIONS
        if (not isinstance(operations, list) or any(not isinstance(v, str) or v not in ACTION_OPERATIONS for v in operations)
                or len(operations) != len(set(operations))):
            errs.append("asset_operations 须为不重复的素材 Action 名列表")
    fam = profile.get("asset_family")
    if fam is not None and fam not in ("ark_action", "handle_rest", "direct", "multipart_file"):
        errs.append("asset_family 仅限 ark_action / handle_rest / direct / multipart_file")
    ls = profile.get("asset_list_style")
    if ls is not None and ls not in ("filter_wrapped", "top_level"):
        errs.append("asset_list_style 仅限 filter_wrapped / top_level")
    vs = profile.get("video_style")
    if vs is not None and vs not in ("ark_native", "gateway_shell", "sandai_native"):
        errs.append("video_style 仅限 ark_native / gateway_shell / sandai_native")
    vcs = profile.get("video_client_style")
    if vcs is not None and vcs != "lumi":
        errs.append("video_client_style 仅限 lumi（留空走传统 API Key 客户端）")
    arr = profile.get("asset_review_relaxed")
    if arr is not None and not isinstance(arr, bool):
        errs.append("asset_review_relaxed 须为布尔")
    idem = profile.get("requires_idempotency_key")
    if idem is not None and not isinstance(idem, bool):
        errs.append("requires_idempotency_key 须为布尔")
    for key in ("asset_action_endpoint", "handle_endpoint", "asset_upload_endpoint",
                "asset_query_endpoint", "video_submit_endpoint",
                "video_status_endpoint"):
        v = profile.get(key)
        if v is None:
            continue
        if not isinstance(v, str) or not _PROFILE_PATH_RE.match(v):
            errs.append(f"{key} 须为以 / 开头的路径（允许字母数字与 / _ . {{ }} -）")
        elif len(v) > 256:
            errs.append(f"{key} 长度不得超过 256")
        elif "{" in v or "}" in v:
            placeholder = {"video_status_endpoint": "{task_id}",
                           "asset_query_endpoint": "{asset_id}"}.get(key, "")
            remainder = v.replace(placeholder, "") if placeholder else v
            if "{" in remainder or "}" in remainder:
                errs.append(f"{key} 含不支持的占位符")
    for key in ("asset_base_url", "lumi_base_url"):
        if key not in profile:
            continue
        if not valid_base_url(profile[key]):
            errs.append(f"{key} 须为无凭据/查询/片段的 http(s) 地址（≤2048 字符）")
    vm = profile.get("video_model")
    if vm is not None and (not isinstance(vm, str) or not 1 <= len(vm) <= 128):
        errs.append("video_model 须为 1~128 字符字符串")
    if "video_resolution" in profile and profile["video_resolution"] not in ("480p", "720p", "1080p", "1440p", "2160p"):
        errs.append("video_resolution 仅限 480p / 720p / 1080p / 1440p / 2160p")
    return errs


def valid_base_url(value: Any, *, allow_query: bool = False) -> bool:
    if not isinstance(value, str) or not value or len(value) > 2048:
        return False
    try:
        u = urlsplit(value)
        _ = u.port  # 同时校验端口格式。
        return (u.scheme in ("http", "https") and bool(u.hostname)
                and u.username is None and u.password is None
                and (allow_query or not u.query) and not u.fragment)
    except ValueError:
        return False


def effective_protocol(name: str, profile: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """注册表 spec 与 protocol_profile 合并（档案字段优先）。custom 协议的全部
    维度来自档案；命名协议也可用档案微调路径/风格而不改注册表。调用方先经
    validate_profile 校验。"""
    base = dict(get_protocol(name) or {})
    if profile:
        base.update({k: v for k, v in profile.items() if k in PROFILE_FIELDS})
    return base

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
