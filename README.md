# Seedance 视频测试工具

两大子模块（v1.2.0 起合并自 general-video-model-testing-tool）：

1. **满血质检**（`single.py`）：对任意 New API 网关上宣称"满血 Seedance 2.0"的渠道做**实证质检**：不轻信 API 声明参数，一切以下载回传视频的 **ffprobe 实测 + 能力指纹**为准，输出可直接用于商务对质的自包含 HTML 报告。抓什么：偷换旧版模型 · 降分辨率/砍时长/降帧率 · 压码率/二次转码 · 混池调度（部分请求满血、部分降级）。
2. **视频压测**（`seedance_tester/videostress/` + `videostress_single.py`）：文生视频 T2V 性能与容量压测——并发梯度（warmup→profiling，可爬坡）、端到端延迟/服务端纯推理耗时/显存峰值分布、请求吞吐、SLA 红线判定、Seedance 帧算力 Token 计费虚增审计。VLM（chat/completions 视频理解流式压测）代码已合入，平台接入为二期能力。

压测独立使用（不经平台）：

```powershell
# 独立 CLI：YAML 模板在 configs/stress_*.yaml（已迁移到 configs 根，共 6 份；standard_t2v/ark/ark-lytokens/openai_video/minimax/wan2.1/qwen2_vl）
python -m seedance_tester.videostress_cli -f configs\stress_openai_video_benchmark.yaml

# 平台逐档入口（平台内部调用；也可手动验证）：
python -m seedance_tester.videostress_single --config-json "<完整配置JSON>" --phase-index 0 --out-dir <目录>

# 自检（8 项，本地 Mock 不花额度）
python quick_test.py

# 本地 Mock 服务（联调用）
python -m seedance_tester.videostress_cli mock-server --port 8901 --t2v-duration 1.5
```

## 一、安装（一次性）

```powershell
# 1. Python 依赖
pip install -r requirements.txt

# 2. ffmpeg（含 ffprobe，分析视频必需）
winget install ffmpeg
# 装完重开终端，验证：
ffprobe -version
```

## 二、配置目标渠道

复制模板并编辑 `models:` 列表（一份 config 可配多个渠道/模型，串行逐个测）：

```powershell
copy configs\quality-check\quality-check.example.yaml configs\quality-check\mychannel.yaml
notepad configs\quality-check\mychannel.yaml
```

关键字段：

```yaml
run:
  suite: full            # quick | full
  repeats: 3             # 混池重复检测次数
models:
  - channel: caih                        # 渠道标签（用于结果目录/报告命名）
    base_url: https://token.caih.com/v1  # 网关地址（通常含 /v1）
    api_key: ${SEEDANCE_API_KEY}         # 环境变量占位，或直接填 key（勿入 git）
    model: doubao-seedance-2-5-260628    # /v1/models 里的确切模型名
    group: BJTH01/Seedance               # 分组备注（可选）
    resolution: ""                       # 目标级分辨率覆盖（唯一入口）：480p|720p|1080p|1440p|2160p；
                                         # 留空用用例默认 1080p。渠道锁分辨率时在这里指定
    api:
      type: ark                          # 协议类型（必填）：ark | ark-lytokens | openai_video | mock
      submit_path: ""                    # 留空用默认；openai_video 用 /videos 变体时填 /videos
      query_path: ""
```

冒烟/全量的实际请求分辨率优先级：**CLI `--resolution`（仅冒烟）> 目标级 `resolution` > 用例默认 1080p**。分辨率只按目标配置（models[].resolution），没有全局设置——不同渠道上限不同，逐目标指定最直观。

画幅比例：视频生成默认**显式发送 `aspect_ratio=16:9`**（与评估使用的分辨率宽高表一致）；指定非 16:9 的画幅时，请求宽高与全量质检的兑现下限均按画幅换算。

设置 key 环境变量（推荐）：

```powershell
$env:SEEDANCE_API_KEY = "sk-..."
```

### lytokens 专用协议

lytokens 使用 `api.type: ark-lytokens`，base_url 可以保留 `https://llm.lytokens.com/v1`，
`submit_path` / `query_path` 留空即可。工具会使用 `/api/v3/contents/generations/tasks` 创建与查询任务。

- 只以 JSON 发送 `model`、`content`、`resolution`、`duration`、`ratio`（默认 `16:9`），不自动拼接 prompt 参数后缀，不发送网关不接受的 `fps`。
- 用例里的 fps 仍作为**评估期望值**保留：24fps 是否达标仍检查实测视频，低帧率照常扣分，token 推算仍用实测值。报告中的请求参数在此协议下包含评估期望，并不等同于线上 JSON 报文。
- **仅显式选择**，不参与 `auto` 探测；选择该协议后，冒烟遇到 404 也不自动回退，避免换回通用报文。
- 其他渠道仍用原来的 `ark` / `openai_video`，其双形式携参不变。

```powershell
python newapi_smoke.py --config configs/quality-check/lytokens/config-lytokens-sd2.0-480.yaml --api-type ark-lytokens
```

## 三、执行

```powershell
# 0) 本地演练（不花额度、不需要 key，验证工具链路 + 看报告长什么样）
python -m seedance_tester.run --config configs/quality-check/demo.yaml

# 1) 冒烟：验 key → 列模型 → 自动适配协议 → 单发 1080p/5s → ffprobe 实测 → token 计费核对
python newapi_smoke.py --config configs/quality-check/mychannel.yaml
#    --base-url 直连默认 auto 自动适配；--config 时按 config 的 api.type 提交，
#    404 自动回退其余候选并打印应固化的 api.type/submit_path（ark-lytokens 除外）
#    若单发即不足额（如直接回 720p），直接固定证据，无需全量
#    token 计费核对（必测）：上报用量 vs 推算值，比值 >1.30 判"明显虚增"并固定证据、退出码 1
#    渠道若直接拒绝 1080p（如 400 "resolution must be 720p"）→ 打印其分辨率上限；
#    --resolution 720p 临时摸底；长期适配在 config 对应目标设 resolution，
#    之后冒烟与全量都按该分辨率发请求（全量的兑现下限宽/高同步改写）

# 2) 全量质检（文生 10 用例 14 次运行；自动加 Base64 参数校验，最多 15 次提交）
python -m seedance_tester.run --config configs/quality-check/mychannel.yaml --suite full

# 3) 固化满血基线（一次 full 套件即固化，无分数门槛；固化轮 10 次生成——自动跳过混池重复；固化值写入统一文件）
python -m seedance_tester.run --config configs/quality-check/mychannel.yaml --save-baseline
#    固化值自动写入 baselines/baselines.yaml（键 渠道/模型/分辨率）→ 自己抄进 config 的 baseline: 字段后生效
#    机制详见下文「五、满血基线固化」

# 4) 日常巡检（真实渠道对当前用例库各跑 1 次，次数以确认清单为准）
python -m seedance_tester.run --config configs/quality-check/mychannel.yaml --suite quick
```

一份 config 配多个目标时，全量会**串行逐个测试**，每个目标各产出独立结果文件夹。

### 素材库冒烟（asset_smoke.py）

与 `newapi_smoke.py` 并列的独立入口，验证 Token 平台素材库 **10 个 Action** 以及 `asset://<id>` 引用生成视频的可用性，共 12 步：

```powershell
copy configs\asset-smoke\asset-smoke.example.yaml configs\asset-smoke\asset-smoke.yaml
notepad configs\asset-smoke\asset-smoke.yaml      # 填 api_key（或用 $env:SEEDANCE_API_KEY）

# 1) 只验素材库 10 个 Action（快，不花视频额度）
python asset_smoke.py --config configs\asset-smoke\asset-smoke.yaml --skip-video

# 2) 完整 12 步：素材组/素材增删改查 → 轮询 Active → asset:// 生成视频 → 下载 → 隔离删除
python asset_smoke.py --config configs\asset-smoke\asset-smoke.yaml

# 自检（本地 mock 网关，不花额度）
python -X utf8 _test/test_asset_smoke.py
```

步骤与断言：

| # | Action | 校验点 |
|---|---|---|
| 1–4 | `CreateAssetGroup` / `ListAssetGroups` / `GetAssetGroup` / `UpdateAssetGroup` | `group-` 前缀、列表可见、详情一致、描述回显 |
| 5 | `CreateAsset` | `asset-` 前缀，异步任务已下发 |
| 6 | 轮询 `GetAsset` | 至 `Status=Active`，再核验 Id/Type/GroupId/URL |
| 7–8 | `ListAssets` / `UpdateAsset` | 组内可见、名称回显 |
| 9–10 | 提交视频任务（路径按协议，见下）+ 轮询下载 | 以 `asset://<asset_id>` 引用出片，`generated_video.mp4` 落盘 |
| 11–12 | `DeleteAsset` / `DeleteAssetGroup` | **只在临时资源上**验证，`Result == {}`；主素材组/素材永久保留 |

失败语义（2026-10-20 起）：**失败不中止**。某步失败只记该步 FAIL，依赖它的后续步骤记 SKIP（`detail` 注明前置原因，不计失败），自包含步骤（11/12 隔离删除）照常执行——一次运行暴露所有独立问题。退出码 `1` 表示有步骤失败。

**接口协议**（2026-10-21 起）：`protocol` 配置项（或 `--protocol` / 环境变量 `PROTOCOL`）决定端点形态，注册表共 21 档：

| 协议 | 素材库 | 视频生成 | 默认 base_url | 默认模型 |
|---|---|---|---|---|
| `gateway`（默认，caih 网关门面） | `POST /openapi/v1/asset-api?Action=` | `POST /v1/video/generations`（参数包在 `metadata` 里，响应壳 `{code, data}`） | `https://token.caih.com` | `doubao-seedance-2-0-260128` |
| `ztuo`（正拓原生） | `POST /api/v3/?Action=` | `POST /api/v3/contents/generations/tasks`（参数在顶层 `content[]`，裸任务对象响应，终态含 `cancelled`/`expired`） | `https://www.ztuo.com` | `doubao-seedance-2.0` |
| `xinlingxi`（新灵犀） | `POST /api/v3/assets?Action=`（列表 Action 无 `Filter` 包装层） | 同 `ztuo`（Ark 兼容，同路径同报文） | `https://lxrouter.xinlx.com` | `seedance-2.0` |
| `tokenlio`（TokenLio 网关） | `POST /api/v3/assets?Action=`（与 `/?Action=` 双路径等价；删组级联删组内素材） | 同 `ztuo` 形态（`/api/v3/contents/generations/tasks`，模型目录用 `seedance-2.0` 等别名） | `https://api.tokenlio.ai` | `seedance-2.0` |
| `seedance-max`（dreamina 全能参考） | REST 句柄族 `POST /v2/sd-max/assets`（`mva-` 句柄、7 天自过期、无组/列表/删改端点） | `POST /v2/video/generate`（任务对象包在 `{"task": ...}` 壳，多 `preparing` 态，出片在 `task.outputs[]`） | `https://model.service-inference.ai` | `dreamina-seedance-2-0-fast-260128-max` |
| `doubao-seedance-max`（doubao 全能参考） | 同 `seedance-max`，句柄路径多 `db` 前缀（`/v2/db-sd-max/assets`） | 同 `seedance-max`（`/v2` 统一格式） | `https://model.service-inference.ai` | `doubao-seedance-2-0-fast-260128-max` |
| `ark`（方舟直连） | 直出（`asset_family=direct` 纯文本提交，不触素材面；官方素材库为另一套 AK/SK 鉴权） | `/api/v3/contents/generations/tasks`（官方文档口径，`cgt-` 任务号） | `https://ark.cn-beijing.volces.com` | `doubao-seedance-2-5-260628` |
| `ark-assets`（官方素材库 12 步） | 素材库 Action 系，AK/SK V4 签名（`volc_signer.py`，`ark.cn-beijing.volcengineapi.com`；宽松判定 `asset_review_relaxed`） | 视频走智能视觉 Lumi 通道（AK/SK） | `https://ark.cn-beijing.volcengineapi.com` | `Seedance-2.0-fast` |
| `lumi`（火山智能视觉 cv 通道） | 直出 | Lumi `cv` 服务（AK/SK 签名，区域 `cn-north-1`，Version 2025-06-01），直出 2 步，不需要 API Key | `https://visual.volcengineapi.com` | `Seedance-2.0-fast` |
| `sandai`（Sand AI 方舟兼容版） | multipart 文件直传：`POST /v1/assets`（字段名 `file`，返回 `{"id": <int64>}`），上传即可引用、无状态机；无组/列表/更新/删除 | 方舟兼容 `content[]` 同族（`/compatible/ark/api/v3/contents/generations/tasks`，状态含 `cancelled`/`expired`，出片 `content.video_url`）；**仅接受 1080p** | `https://api.sandai.cn/compatible/ark`（素材域名根 `https://api.sandai.cn`） | `magi-2` |
| `sandai-native`（Sand AI 原生版） | 同 `sandai`（同一素材面：`POST /v1/assets` multipart 直传，上传即可引用） | 原生 `/v2/generations`：`parts[]` + `aspectRatio`（无 `content[]`/`ratio`/`role`，参考图走 `parts[].image.assetId`），创建回 **202**，轮询 `{status, output.videoUrl}`，状态 `queued/processing/succeeded/failed/canceled`（取消态**单 L**）；**仅接受 1080p** | `https://api.sandai.cn` | `magi-2` |
| `magi-doubao`（magi-2 方舟报文中转网关） | 直出（文档未公开素材上传端点，按 `asset_family=direct` 走） | 方舟报文同族：`/doubao/contents/generations/tasks`（`content[]`+`role`+`ratio`，出片 `content.video_url`，状态含 `cancelled`/`expired`）；**仅接受 1080p**。⚠ **Base URL 必须显式填**（新版 `https://{host}/v2/llm`、V2 `/v2/gws/{GATEWAY_ID}`、V1 `/v1/{tenant_id}`），留空或误含 `/doubao` 直接退出码 2 | 无默认（按租户填） | `magi-2` |
| `sky-video`（昆仑万维 SP AI） | 直出（文档仅说明"素材 active 后可用 `asset://`"，无上传端点） | 方舟报文同族：`/openapi/v1/videos/generations`（`content[]`+`role`+`ratio`，创建回 **202**，出片在 **`data[].url`**）；提交**必须带 `Idempotency-Key` 头**（客户端自动生成 uuid）；终态含 **`timeout`**；文档默认 720p | `https://api-v6.skyproduction.cn`（海外 `.ai`） | `sky-video-2` |
| `happywan`（千问AI HappyWan，DashScope 兼容） | 直出（声明式 `definition`：首帧参考走 `input.media[].url`，仅支持 first_frame 形态） | DashScope 异步格式：`POST /api/v1/services/aigc/video-generation/video-synthesis`（**必须带 `X-DashScope-Async: enable` 头**，`parameters.resolution` 大写 P、`duration` 整数秒、`audio`/`reference_task_type` 官方默认直填）；查询 `GET /api/v1/tasks/{task_id}`，状态 `PENDING/RUNNING/SUCCEEDED/FAILED/CANCELED/UNKNOWN`（**UNKNOWN=失败终态**，该接口以 200+UNKNOWN 代替 404）。最长 45s、按秒计费（480P/720P/1080P = ¥0.3/0.6/1.2 每秒）。质检/压测也可不走本渠道，直接用接口模式 `wan-dashscope`（同一报文，零适配） | `https://cn-beijing.maas.qianwenaiapi.com` | `happywan` |
| `skywork-h3`（昆仑万维 Skywork H3，video_generations 新接口） | 直出（content[] 支持首帧/尾帧/参考图/参考视频/参考音频；冒烟用 `reference_image`） | `POST /openapi/v1/videos/skywork-h3/video_generations` 返回 `{task_id}`；查询同路径 `/{id}` 返回嵌套 `task`：状态 `queued/running/succeeded/failed/timeout`，出片 `task.content.url`，计费 `task.usage`（cost/total_seconds/output_seconds）。分辨率仅 480P/720P/768P/1080P（**大写下发**），ratio 必填、纯文本须固定比例，`Idempotency-Key` 可选（不传由服务端生成）。另有 MiniMax 形态兼容路径 `POST /openapi/v1/videos/skywork-h3/v2/video_generation` + `GET /v2/query/video_generation/{id}`（参数与返回一致） | 国内 `https://api-v6.skyproduction.cn`（海外 `.ai`） | `skywork-h3` |
| `tokease-wan3`（Tokease / TokenFactory 中转的万相 3.0） | 直出（参考图走 `images[]` + `metadata.video_image_mode=reference`） | `POST /v1/video/generations` 返回 `{id, status: queued, progress}`；查询 `GET /v1/video/generations/{id}` → 状态 `queued/in_progress/completed/failed`，出片 `output.video_url`，计费 `usage`（duration/output_video_duration/SR/ratio）。模型 `wan3.0-video` / `wan3.0-video-prime`；分辨率 480P/720P/1080P（**大写下发**），ratio 默认 `adaptive`；音轨由 `metadata.generate_audio` 控制（默认 true）。Base URL 按控制台/部署域名填主机根（**不要带 `/v1`**） | 无默认（自部署，按租户填） | `wan3.0-video` |
| `openai-sora2`（Sora 2 旧版兼容） | 直出（input_reference 为 multipart 二进制上传，未覆盖图生视频） | `POST /v1/videos`（model/prompt/seconds/size）→ `video_*`；查询 `GET /v1/videos/{id}`，状态 `queued/in_progress/completed/failed`；**成功响应无视频地址**，成片按 `video_url_template` 生成 `GET /v1/videos/{id}/content`（同源带鉴权下载）。seconds 仅 `4/8/12`（其余时长就近取短档），size 720x1280/1280x720 等 | 无默认（必须显式填写已确认兼容的网关；官方 API 已退役） | `sora-2` |
| `google-veo`（Gemini API Veo） | 直出（predictLongRunning 无参考图上传） | `POST /v1beta/models/{model}:predictLongRunning`（`x-goog-api-key` 头，instances[].prompt + parameters.aspectRatio/resolution）→ `{name}`；轮询 `GET /v1beta/{name}`（`path_quote=literal`，资源名含路径分隔符），`done=true` 完成（LRO done 布尔态，无 status 字符串），出片 `response.generateVideoResponse.generatedSamples[0].video.uri`。模型 veo-3.1-generate-preview 等，固定 4~8s | `https://generativelanguage.googleapis.com` | `veo-3.1-generate-preview` |
| `kling`（可灵 Kling 快手开放 API） | 直出（图生视频走独立端点，未覆盖） | JWT 鉴权（`kling_jwt` 插件：access_key/secret_key HS256 签 30 分钟 token）；`POST /v1/videos/text2video`（model_name/prompt/duration/aspect_ratio）→ `data.task_id`；查询同路径 `{id}`，`data.task_status=submitted/processing/succeed/failed`，出片 `data.task_result.videos[0].url`。模型 kling-v2-1-master 等 | `https://api.klingai.com` | `kling-v2-1-master` |
| `vidu`（Vidu 生数科技） | 直出（图生视频走独立 /ent/v2/img2video，未覆盖） | Bearer；`POST /ent/v2/text2video`（model/prompt/duration）→ `data.task_id`；查询 `GET /ent/v2/tasks/{id}/creations`，`data.status=processing/success/failed`，出片 `data.creations[0].url`。模型 viduq2 等 | `https://api.vidu.cn` | `viduq2` |
| `custom`（自定义协议档案） | 由 `protocol_profile` 档案提供 | 由 `protocol_profile` 档案提供 | 档案必填 | 档案必填 |

素材库 Action 同族协议（gateway/ztuo/xinlingxi/tokenlio/ark-assets）的信封完全同族（PascalCase + `Result`/`ResponseMetadata`），只有路径与列表过滤字段形态不同；`seedance-max`/`doubao-seedance-max` 为 REST 句柄族，`ark`/`lumi` 直出不触素材面，`sandai`/`sandai-native` 为 multipart 文件直传族（同一素材面、两套视频报文族）。`custom` 的全部维度来自 `protocol_profile`（平台只读探测 `POST /api/v1/asset-smoke/probe` 可回填档案，CLI 也可 `--protocol-profile` 传内联 JSON）。**协议清单与维度声明的唯一权威是 `seedance_tester/protocols/channels/*.json` 渠道包（公共模板继承在 `templates/`；声明式收发映射与鉴权插件见 `seedance_tester/protocols/README.md`）**：新增同族协议只需增加一个渠道文件（端点路径、素材族、视频报文族、默认 base_url/模型，可用 `extends` 继承模板或 `definition` 声明差异），客户端代码零改动；平台侧协议名只做格式校验、前端协议下拉随运行时目录自动出现，均不随协议发版。`base_url` 与 `video.model` 未显式配置时跟随协议取默认，显式配置则覆盖（声明式渠道的 `base_path_policy` 固定 exact、保留全部路径前缀）。

Sora 2 的 OpenAI 官方 API 已于 2026-09-24 [停止服务](https://help.openai.com/zh-hans-cn/articles/20001152-what-to-know-about-the-sora-discontinuation)。保留 `openai-sora2` 协议供离线回放及兼容网关使用，不代表第三方网关可用。冒烟入口必须通过 `--base-url` 或 `BASE_URL`（平台目标 Base URL 栏）显式指定兼容网关，质检或压测需在目标配置中填写；直接使用 `api.openai.com` 会被拒绝。

三个 Sand 相关条目是**不同的接入面**，别混：`sandai`=官方方舟兼容层（`/compatible/ark/...`）、`sandai-native`=官方原生 `/v2`（`parts[]`）、`magi-doubao`=第三方中转网关（`/v2/llm/doubao/...`，方舟报文）。前两者注册表带默认域名，后者必须用户填地址（`requires_base_url`）。

`requires_idempotency_key` 维度（sky-video 一类）：提交时由客户端自动附加 `Idempotency-Key` 头（uuid），每次提交新生成（我们不自动重发提交，重复键无意义）；custom 档案同样可用该维度。`video_style` 现有三族：`ark_native`（`content[]` + `content.video_url`，终态 `cancelled`）、`gateway_shell`（`metadata` 包装 + `{code, data}` 壳）、`sandai_native`（`parts[]` + `aspectRatio`、创建回 202、出片 `output.videoUrl`、取消态 **`canceled` 单 L**）。拼写差异不是笔误：照抄 `ark_native` 的失败态清单会让 Sand 原生版的取消任务一路空转到轮询超时，回归用例 `_test/test_asset_smoke.py` 的「canceled 判失败且原因是取消」专门守这条。

直出族（`ark`/`lumi`/`magi-doubao` 及 custom direct 档案）模板为 **3 步**：纯文本提交 → 轮询下载 → **参考图出片**。第 3 步用 `content[].image_url` + `role=reference_image` 的**公网 HTTPS 直链**提交，不经素材库、不需要上传接口——给"文档只承诺外链引用、没有素材端点"的渠道（如 magi-doubao）留一条可测的报文层路径。

参考图地址**默认使用仓库内置测试图**（`assets/test_image.png` 的 gitee raw 链接，与素材库测试图同源），所以直出族开箱即会跑第 3 步（意味着每次多一次出片计费）。通过 `--reference-image-url` / 环境变量 `REFERENCE_IMAGE_URL` / yaml `asset.reference_image_url` 覆盖；**要关闭该段，显式置 `off`/`none`/`false`/`0`/`-` 之一**（空值等于"没配"，仍会用默认图）。默认值只对直出族生效——素材库族带它会被开跑预检拒收。平台侧会在建任务时按 `--list-protocols` 的 `defaults` 补齐并冻结，`--dry-run` 计划里也能看到实际使用的地址。

`--skip-video`（跳过视频生成）只对有素材面的协议有意义（Action 族剩 10 步实测、句柄族剩 2 步、multipart 族剩 1 步）；直出协议（`ark`/`lumi` 及 custom direct 档案）模板仅剩出片两步，与该选项互斥——平台建任务校验直接拒收该组合，CLI 直跑同样在配置预检时拒绝（退出码 2）。

默认测试图随仓库自带（`assets/test_image.png`，经 gitee raw 引用，1024x1024——素材库要求边长 300~6000px），可按需在配置中覆盖。旧默认（火山 TOS 对象）曾被上游删除，故改为自持文件。

产物在 `output/asset_smoke/<task_tag>_<时间戳>/`：

```
retained_assets.json   # 完整证据链（英文键）
steps/step-NN-<case_id>.json  # 每步独立证据文件
generated_video.mp4    # 下载的生成视频
smoke_report.md        # 中文摘要（逐步耗时 + RequestId）
execution.log          # 全量执行日志
```

`retained_assets.json` 结构与专项报告对齐，顶层键 `details / effective_params / error / failures / job_meta / metrics / notes / status / verdict`。每条 `details[]` 保留该步骤的全部信息：

| 字段 | 含义 |
|---|---|
| `request_id` | 网关返回的 RequestId（响应体 `ResponseMetadata.RequestId` 或响应头） |
| `upstream_request_id` | 上游透传 RequestId（`X-Upstream-Request-Id`）；与网关 ID 不同则说明链路中间有中转 |
| `http_status` / `latency_ms` | 最后一次往返的状态码与步骤耗时 |
| `request_url` / `request_body` / `response_body` | 请求与响应原文 |
| `response_snippet` | 响应前 500 字符（便于快速扫读，不替代 `response_body`） |
| `exchange_count` / `exchanges` | 轮询类步骤的全部 HTTP 往返（每次的状态、请求体、响应体、RequestId 都单独保留） |
| `resources` | 该步涉及的资源标识（group_id/asset_id/task_id 等） |
| `videos` / `saved_files` / `speed` | 视频明细：sha256、文件名、格式、字节数；落盘文件名；下载耗时 |

`metrics.retained` 汇总线上保留的 group/asset/task 与视频 URL，`metrics.video` 记录视频的 sha256、字节数与渲染/下载耗时。退出码 `0` 全通过 / `1` 有步骤失败 / `2` 配置错误。

> 媒体下载走跨域签名 CDN（火山 TOS）时**不会**携带渠道 Bearer——只有同源请求才带认证，跨域一律匿名会话，避免把 key 发给第三方域名。

### 三个视频引擎共用渠道档案

协议数据统一在 `seedance_tester/channel_profiles.py`；`asset_smoke/protocols.py` 保留旧导入兼容。共享的 URL、传输与报文适配位于 `protocol_urls.py`、`protocol_transport.py`、`protocol_generation.py`，素材能力和资源归属位于 `protocol_assets.py`。

平台的质检/压测选择「渠道档案（与冒烟共用）」后，可使用同一份地址与报文定义。独立质检配置示例：

```yaml
models:
  - channel: sand-native
    base_url: https://api.sandai.cn
    model: magi-2
    api_key: ${SEEDANCE_API_KEY}
    api:
      type: channel
      channel_profile: sandai-native
      # protocol_profile: {base_path_policy: exact}  # 可选覆盖；平台创建时自动冻结有效档案
```

独立压测使用 `endpoint.protocol: channel`、`endpoint.channel_profile: sandai-native`，可选覆盖放在 `endpoint.protocol_profile`。Lumi 通道可通过环境变量 `ARK_ACCESS_KEY / ARK_SECRET_KEY` 提供凭据。需要素材引用的 gateway_shell 报文族在冒烟中执行，文本生成入口不自动改成其他协议。

档案默认分辨率不会覆盖质检/压测的用例要求。质检的单用例 result.json 记录 `wire_request`（实际 URL 与请求体，不含鉴权头），供对照用例 request 与实测 meta。提交结果未知时不自动重发；查询支持暂时性错误重试。跨源媒体请求只保留通用下载头，重定向回原站也不恢复渠道凭据。

Action 素材库可声明 `protocol_profile.asset_operations` 能力子集；不适用的步骤说明原因并记 SKIP，执行失败仍记 FAIL。删除临时资源前再查询核验 Id、随机名称与所属组，防止去重或级联删除影响主资源。

共享契约回归（无渠道调用）：`python -X utf8 -m unittest _test.test_shared_protocols _test.test_protocol_config -v`。

### 冒烟协议目录与开跑预检

平台与工具需要同步更新。平台从 `asset_smoke.py --list-protocols` 读取本地注册表，协议候选、默认地址/模型/分辨率、素材族与鉴权提示均由该目录提供。新增同族协议只需更新 `seedance_tester/channel_profiles.py`，无需再手工同步 Web 下拉列表。创建任务时合并并冻结实际协议档案，历史断点沿用冻结参数。

- 平台单选冒烟时，选择协议会补齐空值或上次自动填写的地址/模型；手填目标保留。租户网关地址仍须填写。
- 表单按素材族显示有效选项，切换协议会清理互斥项。未知协议、直出配跳过视频、无效独立域名、缺失 AK/SK 等在开跑前拒绝。
- 平台使用 `--no-config`，不再混入工具目录中的个人 YAML；独立 CLI 仍按原有 YAML / 环境变量配置。
- `--model`、环境变量或 YAML 中显式填写的模型优先于档案默认模型。切换协议保留显式地址、模型和分辨率；需跟随协议默认值时请删除对应 YAML 字段。

```powershell
# 读取全部协议与默认参数：不读渠道配置，不访问渠道
python asset_smoke.py --list-protocols

# 预检真实配置：检查配置并输出脱敏计划，不发送请求、不创建产物
python asset_smoke.py --config configs/asset-smoke/asset-smoke.yaml --dry-run

# 按协议默认值预览；API Key 可通过环境变量设置
python asset_smoke.py --no-config --protocol sandai-native --dry-run

# 配置回归（完全离线）
python -X utf8 -m unittest _test.test_protocol_config -v
```

`--dry-run` 成功退出码为 0，配置不兼容为 2；计划列出实际模型、分辨率、报文族、端点及各步骤是否计划执行，不输出 API Key / AK / SK。它只检查本地配置，渠道能力仍以真实冒烟结果为准。直出族与 `--skip-video` 的组合现在直接作为配置错误拒绝。

### Base64 请求参数校验

```powershell
# 小规模本地演练：不读取真实照片、不下载配置里的 URL，不代表渠道支持
# 产物写入独立的 output/capabilities-demo/，不影响普通报告索引
python -m seedance_tester.run --config _test/capabilities_demo.yaml --demo --suite full

# 实测：full 已包含 Base64 参数校验；先填写 capabilities 素材，再确认总提交次数
python -m seedance_tester.run --config configs/quality-check/mychannel.yaml --suite full
```

- **Base64 请求参数校验已并入 full 全量评估，自动执行，不需要附加开关。** 每目标最多追加 **1 次 Base64 请求参数提交**，发送 `data:image/...;base64,...`；不发送 URL 对照请求，不自动重提、跟随提交重定向或切换协议。`quick` 和 `--save-baseline` 一律跳过，包括基线的本地演练；旧 `--with-capabilities` 仅兼容解析，不能绕过跳过规则。
- 参数校验仅适配 **Ark / ark-lytokens**，OpenAI 风格中转显示“工具未适配”，不是“渠道不支持”。不把图片悄悄当纯文本发送。
- `capabilities.control_image` 的 `path` / `url` 只是测试载荷的素材来源：配置 `path` 就读取本地，否则下载 `url` 并转 Base64；选定来源读取失败不自动换源，也不再比较两份素材。相对路径以配置文件目录为准，支持 PNG/JPEG，每图最多 10 MiB、2500 万像素。
- 本地解码、MIME 与 Base64 编码校验通过只说明载荷格式合法。接口成功提交且返回有效任务 ID 后记“请求参数已接收”，**不证明图片被实际使用或视频生成成功**。明确参数拒绝、审核拒绝、鉴权/限流/超时、缺素材分别列出；不把所有失败笼统判为不支持。
- **不轮询、不下载、不分析或保存专项视频**；接口没有独立校验端点时，这一次提交仍可能创建生成任务并计费，超时或无法识别的成功响应也可能已产生费用。`duration_s` 只是提交参数，`save_videos` 不适用于此项。
- 参数校验结果合并进全量评估的同一份 JSON/HTML/PDF，但不进入原五维评分、稳定性、混池或文生 token 推算；固化轮不读取素材、不做参数提交。缺少素材会明确标记“未配置所需素材”，不冒充已验证。源图、Base64 本体、完整路径、签名 URL、任务 ID 和原始响应不进入报告。
- 旧配置中的 `capabilities.face_image` 和 `control_image.authorized` 已移除，加载时会提示删除；不会读取这些字段对应的素材，也不会自动迁移到普通图配置。历史文件不改写；重新渲染时隐藏旧 URL/真人项，旧 Base64 出片记录明确标为历史记录，不冒充本版参数验证。
- 素材下载使用匿名会话，不继承 `.netrc`、环境代理或环境 CA bundle；限制 URL/DNS 私网地址、重定向、大小和超时，但并非完整 DNS 重绑定防护沙箱，只应配置可信素材 URL。回传媒体跨域下载不携带渠道 key。

专项结论与全部跳过/失败记录合并进同一份 JSON/HTML/PDF；旧结果缺字段时显示未测试。真实 `quick` 保持现有行为：当前用例库每项一次；只有 demo 的 quick 使用标记子集。执行次数从实际任务清单计算，`--only` 无匹配时直接退出，不再回退到首个目标。

## 四、产物

```
output/
├── index.json                                             # 跨渠道/跨轮次汇总索引
└── caih__doubao-seedance-2-5-260628__720p__20260903_153000/
    ├── seedance_quality_report_caih_20260903_153000.html      # 自包含 HTML
    ├── seedance_quality_report_caih_720p_20260903_153000.pdf  # 深色 A4 PDF
    ├── result.json                                          # 机器可读原始数据
    ├── videos/*.mp4                                         # 回传视频原件（物证）
    └── frames/                                              # 抽帧图
```

普通 quick/full 评估同时生成 HTML 和 PDF。两者正文均标明**测试请求分辨率及宽高**，逐项明细区分请求与实测；混合分辨率用例会列出全部请求档位。PDF 等待图片和字体就绪后打印，保留每用例前 4 张缩略图；源图缺失会显示提示，不会静默省略。旧 `result.json` 可从 `runs[].request` 恢复请求分辨率，无记录则标未知。

PDF 为可选功能，首次安装（与运行工具使用同一 Python 环境）：

```powershell
python -m pip install playwright
python -m playwright install chromium
```

未安装依赖或转换失败时保留 HTML 并提示，不中断测试。**基线固化运行不生成 HTML/PDF**，仅保存测试结果、基线数据和按配置保留的视频/抽帧；索引的 `report` 为 `null`。

报告含：总分+判定、五维雷达、**异常降级清单**（每条固定「用例+轮次+请求参数+实测返回」，如"请求 1920×1080/10s，实际 1280×720/5.0s/20fps/1460kbps"，供应商无法抵赖）、**token 计费核对**（每次生成的上报/推算/比值）、逐项明细+抽帧、处置建议。

## 五、满血基线固化（--save-baseline）

质量基线维度（20%）的打分需要「满血参考值」（码率/清晰度）作对照。流程：**跑一次 full 固化轮 → 固化值自动写入统一文件 → 人工抄进 config 生效**——工具绝不自动改 config，基线用不用、用多少由你决定。

### 1. 跑多少：固化轮 10 次生成，一次即固化

`--save-baseline` 附在所选套件上执行，但**固化轮自动跳过混池重复**——基线值取 10 个用例的码率/清晰度平均即可，重复样本反而让前 2 个用例权重×3、偏置均值。

| 轮次 | 生成次数 | 说明 |
|---|---|---|
| 普通全量 `--suite full` | 最多 **15** | 文生 14 次（含混池重复）+ Base64 请求参数校验最多 1 次 |
| 固化轮 `--suite full --save-baseline` | **10** | 每用例只跑 1 次（自动跳过重复），跑完即固化 |

固化轮**必须用 full 套件**；quick 不用于基线固化。

```powershell
python -m seedance_tester.run --config configs/quality-check/caih.yaml --suite full --save-baseline
# 跑完这一轮（10 次生成），固化值自动写入 baselines/baselines.yaml
```

**两个终端同时固化可以**（比如同平台的两个模型各开一个终端跑各自 config）：固化值按 `渠道/模型/分辨率` 为键写入统一文件，读改写整段有文件锁串行化，并发不会互相覆盖丢条目；各自的结果文件夹按 `渠道__模型__分辨率__时间戳` 独立命名，固化轮不生成 HTML/PDF 报告。注意同平台并发会叠加请求频率，火山方舟有 QPS/并发额度限制——如果两个终端同时提交后频繁出现限流报错，改为先后跑更稳。

### 2. 生成：固化值统一写入一个文件（所有 config 共用）

跑完自动写两个文件：

- **`baselines/baselines.yaml`** — **固化值统一文件**：所有渠道/模型的固化值都集中在这一个文件，按 `渠道/模型/分辨率` 为键区分——基线值强依赖分辨率口径（720p 与 1080p 测出的码率/清晰度不可混用），同渠道模型换分辨率测各存各的键、互不覆盖；不同 config 测不同模型也互不干扰。每次固化按键合并更新，其他条目保留：

```yaml
# 满血基线固化记录（seedance_tester --save-baseline 自动生成）
# 键为 渠道/模型/分辨率（基线值强依赖分辨率口径，同模型不同分辨率分开存）
# 把数值抄进对应 config 的 baseline: 字段后生效（工具运行时不读本文件）
baselines:
  caih/doubao-seedance-2-5-260628/default:
    bitrate_kbps_ref: 8500.0
    sharpness_ref: 620.0
    latency_p50_ref: 182.9
    saved_at: '20260903_163012'
    source_run: output/caih__doubao-seedance-2-5-260628__20260903_163012
  vshiai/doubao-seedance-2-0-260128/720p:
    bitrate_kbps_ref: 6295.0
    sharpness_ref: 610.0
    ...
```

固化只记录基线值本身（码率/清晰度/时延 P50），**不记录分数**——基线是打分的尺子，尺子不带被测物的成绩。

- **`output/<run目录>/baseline.json`** — 本轮实测基线（码率/清晰度/时延 P50），证据留档；结束日志也会直接打印「满血参考值实测结果 → 码率 X kbps / 清晰度 Y / 时延 P50 Zs」。

文件夹位置可在 config 的 `run.baselines_dir` 改（默认 `baselines`）。

### 4. 生效：自己把数值抄进 config 的 baseline:

工具运行时**不读** `baselines/baselines.yaml`——它只是固化轮的输出记录，生效需要你把数值抄进 config 里对应目标的 `baseline:` 字段：

```yaml
  - channel: caih
    # ...
    baseline:
      bitrate_kbps_ref: 8500      # 从 baselines/baselines.yaml 抄过来
      sharpness_ref: 620
```

优先级：**config 显式填写的 `baseline:` > 内置默认值（码率 8000 kbps / 清晰度 500）**。config 留空（null）= 用内置默认值。用不用这份基线、数值改多少，完全由你抄写时决定。

## 六、五维评分与判定

| 维度 | 权重 | 检测手段 |
|---|---|---|
| 能力指纹 | 40% | 满血专属 prompt（复杂物理/多镜头/文字渲染/人物一致性/复杂运镜）+ 参数下限核验 |
| 参数兑现 | 25% | 请求 1080p/10s/24fps，ffprobe 实测回传视频 |
| 质量基线 | 20% | 清晰度（Laplacian 方差）+ 码率 vs 满血基线 |
| 稳定性 | 10% | 成功率、时延 P50/P90 |
| 一致性 | 5% | 同一请求重复多轮的分数方差（混池检测） |

判定：**≥90 满血** ｜ **70–89 疑似参水**（复跑一轮，连续两轮疑似→商务复核）｜ **<70 明显参水**（暂停结算→附报告要求书面说明→启用备用渠道）。

**token 计费核对（必测项，不计入五维分数）**：每次生成自动核对网关上报的 token 用量与按实测视频推算的参考值（`⌈宽×高/1024⌉ × 帧率 × 时长`，Seedance 计费口径，经真实渠道校准偏差 <0.01%）。比值 ≥1.10 判「疑似虚增」、≥1.30 判「明显虚增」并进异常清单与报告独立板块；网关不上报用量则记「无法核对」留档。计费作弊与画质参水分开呈现——两者都是对质证据，但不互相掩盖。

**掺水检测（authenticity.py，2026-11-04 起）**：单用例侧只产出信号——任务 ID 官方格式核对、音轨存在性（官方默认带音轨的协议无声即降级/转码嫌疑）、黑屏/冻结占比、实测 fps 对官方固定帧率（或请求参数）偏离、档位尺寸是否落在官方尺寸表、视频 dHash 指纹；这些信号记 **suspect** 进 anomalies，不扣分（各协议差异大，误报风险留给观察）。跨用例聚合在平台 Go 侧做：**复读硬信号**（同渠道不同用例返回相同任务 ID / 相同视频内容）与 **C2PA 冒充实锤**（视频嵌有 C2PA 清单但 `model_name` 与请求模型不符 = 低价模型冒充）一票否决判该用例失败；无 C2PA 只记录不判（网关转存会合法地丢它）。

## 七、目录结构

```
seedance_tester/          # 核心包
  config.py               # 配置加载（${ENV_VAR} 占位、models 列表、api.type 校验）
  client.py               # Ark / Ark-lytokens / OpenAI 视频 / Mock 四种客户端 + 冒烟自动适配
  billing.py              # token 计费核对（上报 vs 推算，虚增判定）
  synth.py                # 本地合成视频（demo 用）
  analyzer.py             # ffprobe 元数据核验 + 抽帧质量指标
  scorer.py               # 五维加权评分、混池方差、判定
  report.py               # 自包含深色 HTML 报告
  run.py                  # 主程序（串行多目标 → 独立结果文件夹）
  asset_smoke/            # 素材库冒烟（10 个 Action + asset:// 视频生成）
configs/                  # 配置：根下 stress_*.yaml（压测模板，6 份）；quality-check/（质检模板+渠道实例）、asset-smoke/（素材库冒烟模板）分目录
baselines/                # 固化值统一输出文件夹：baselines.yaml（--save-baseline 自动生成，键 渠道/模型/分辨率 区分；数值人工抄进 config 生效）
prompts.json              # 指纹用例库（10 条，S2.0 能力升级后需更新）
newapi_smoke.py           # 文生视频协议冒烟脚本
asset_smoke.py            # 素材库 + asset:// 视频生成冒烟脚本
_test/                    # 离线回归测试（本地 mock 网关，可随时删除）
```

## 八、注意事项

- **额度**：每个目标 full 一轮文生约 14 次（10 用例 + 前 2 用例各重复 3 轮测混池），另自动做最多 1 次 Base64 参数提交，总计最多 15 次，均可能计费；固化轮（`--save-baseline`）不做 Base64 校验，自动跳过混池重复，仅 10 次。跑前确认余额与素材发送清单。
- **协议差异**：new-api 各部署视频路径不统一。**冒烟自动适配**：`--base-url` 直连默认 `--api-type auto`，按候选顺序真实提交探测（`/v1/video/generations` → `/v1/videos` → ark `/api/v3/contents/generations/tasks`），404 换下一个不耗额度，命中后打印回填写法；用 `--config` 时若配置的 type 提交 404 也会自动回退（`ark-lytokens` 除外）。**全量质检要求 config 显式固化** `api.type`（`ark`｜`ark-lytokens`（专用协议，不参与 auto）｜`openai_video`（网关用 `/v1/videos` 时加 `submit_path: /videos`）｜`mock`），不支持 auto。实测案例（vshiai）：其 `/api/v3` ark 路由是残缺兼容层（文本后缀参数传不进去、又拒绝 JSON 字段），真实接口是 `/v1/video/generations`（`openai_video`）——ark 提交屡屡 400 时先用 auto/openai_video 试。
- **接口风格适配**：客户端已内置 Minimax / Hailuo（海螺）、wan、qianfan 等接口风格适配——按模型名识别自动切换报文形态、路径规整与分辨率映射（如 Hailuo 分辨率档位转换、MiniMax 纯文本生成显式 `ratio`），无需改客户端代码。
- **基线公信力**：`--save-baseline` 一次 full 固化轮（10 次生成）即固化，无分数门槛——固化的是渠道该轮实测均值，自己核对 `result.json` 和视频/抽帧确认这轮可信，再采用固化值；固化值写入统一文件 `baselines/baselines.yaml`（键 渠道/模型/分辨率），由人工抄进 config 的 `baseline:` 后生效，机制详见第五节；该文件不含 key，可单独留存或共享给同事。
- **时延边界**：时延受网络与排队影响，单日时延异常不单独定参水，需结合参数与指纹维度。
- **安全**：API key 只经环境变量或本地 config（`configs/` 已整体 gitignore，仅两份 `*.example.yaml` 模板入库）使用，绝不写入源码、报告或 result.json。素材库冒烟的配置文件请放到 `configs/asset-smoke/`，不要与质检配置混放。

### 通过独立配置接入新协议

渠道已迁入 `seedance_tester/protocols/channels/*.json`，支持模板继承、声明式请求/响应映射和素材流程组合。新增同族或可映射渠道只需增加配置和报文样本；特殊鉴权通过独立插件扩展。完整格式和离线检查命令见 [协议配置接入说明](seedance_tester/protocols/README.md)。
