# Seedance 渠道满血质检工具

对任意 New API 网关上宣称"满血 Seedance 2.0"的渠道做**实证质检**：不轻信 API 声明参数，一切以下载回传视频的 **ffprobe 实测 + 能力指纹**为准，输出可直接用于商务对质的自包含 HTML 报告。

抓什么：偷换旧版模型 · 降分辨率/砍时长/降帧率 · 压码率/二次转码 · 混池调度（部分请求满血、部分降级）。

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
copy configs\config.example.yaml configs\mychannel.yaml
notepad configs\mychannel.yaml
```

关键字段：

```yaml
run:
  resolution: ""        # 全局测试分辨率（冒烟+全量共用）：480p|720p|1080p|1440p|2160p
                        # 留空=全量按用例库各自分辨率（现为 1080p）、冒烟默认 1080p。
                        # 渠道有分辨率上限时填它（如锁 720p 的网关填 720p）：
                        # 全量按该分辨率发请求，兑现下限(宽/高)同步改写（时长/帧率下限不变）
models:
  - channel: caih                        # 渠道标签（用于结果目录/报告命名）
    base_url: https://token.caih.com/v1  # 网关地址（通常含 /v1）
    api_key: ${SEEDANCE_API_KEY}         # 环境变量占位，或直接填 key（勿入 git）
    model: doubao-seedance-2-5-260628    # /v1/models 里的确切模型名
    group: BJTH01/Seedance               # 分组备注（可选）
    resolution: ""                       # 目标级分辨率覆盖，优先于 run.resolution；
                                         # 多渠道混测、各渠道上限不同时用它分别指定
    api:
      type: ark                          # 协议类型（必填）：ark | openai_video | mock
      submit_path: ""                    # 留空用默认；openai_video 用 /videos 变体时填 /videos
      query_path: ""
```

冒烟/全量的实际请求分辨率优先级：**CLI `--resolution`（仅冒烟）> 目标级 `resolution` > `run.resolution` > 用例默认 1080p**。

设置 key 环境变量（推荐）：

```powershell
$env:SEEDANCE_API_KEY = "sk-..."
```

## 三、执行

```powershell
# 0) 本地演练（不花额度、不需要 key，验证工具链路 + 看报告长什么样）
python -m seedance_tester.run --config configs/demo.yaml

# 1) 冒烟：验 key → 列模型 → 自动适配协议 → 单发 1080p/5s → ffprobe 实测 → token 计费核对
python newapi_smoke.py --config configs/mychannel.yaml
#    --base-url 直连默认 auto 自动适配；--config 时按 config 的 api.type 提交，
#    404 自动回退其余候选并打印应固化的 api.type/submit_path（至多 1 次生成，404 不耗额度）
#    若单发即不足额（如直接回 720p），直接固定证据，无需全量
#    token 计费核对（必测）：上报用量 vs 推算值，比值 >1.30 判"明显虚增"并固定证据、退出码 1
#    渠道若直接拒绝 1080p（如 400 "resolution must be 720p"）→ 打印其分辨率上限；
#    --resolution 720p 临时摸底；长期适配在 config 设 resolution（目标级或 run 段），
#    之后冒烟与全量都按该分辨率发请求（全量的兑现下限宽/高同步改写）

# 2) 全量质检（10 用例 14 次运行，约 20-40 分钟，约 14 次生成额度）
python -m seedance_tester.run --config configs/mychannel.yaml --suite full

# 3) 连续两轮 ≥90 后固化满血基线（固化轮 10 次生成——自动跳过混池重复；自动校验+固化值写入统一文件）
python -m seedance_tester.run --config configs/mychannel.yaml --save-baseline
#    校验不通过会拒绝并说明原因；--force-baseline 可跳过校验（知情使用）
#    固化值自动写入 baselines/baselines.yaml（键 渠道/模型）→ 自己抄进 config 的 baseline: 字段后生效
#    机制详见下文「五、满血基线固化」

# 4) 日常巡检（极限参数+时延，约 5 次额度）
python -m seedance_tester.run --config configs/mychannel.yaml --suite quick
```

一份 config 配多个目标时，全量会**串行逐个测试**，每个目标各产出独立结果文件夹。

## 四、产物

```
output/
├── index.json                                        # 跨渠道/跨轮次汇总索引
└── caih__doubao-seedance-2-5-260628__20260903_1530/  # 每目标每轮一个文件夹
    ├── seedance_quality_report_caih_20260903_1530.html  # ⭐ 自包含报告（直接转发）
    ├── result.json                                     # 机器可读原始数据
    ├── videos/*.mp4                                    # 回传视频原件（物证）
    └── frames/                                         # 抽帧图
```

报告含：总分+判定、五维雷达、**异常降级清单**（每条固定「用例+轮次+请求参数+实测返回」，如"请求 1920×1080/10s，实际 1280×720/5.0s/20fps/1460kbps"，供应商无法抵赖）、**token 计费核对**（每次生成的上报/推算/比值）、逐项明细+抽帧、处置建议。

## 五、满血基线固化（--save-baseline）

质量基线维度（20%）的打分需要「满血参考值」（码率/清晰度）作对照。流程：**自动校验 → 固化值自动写入统一文件 → 人工抄进 config 生效**——工具绝不自动改 config，基线用不用、用多少由你决定。

### 1. 跑多少：固化轮比普通全量少 4 次

`--save-baseline` 附在所选套件上执行，但**固化轮自动跳过混池重复**——基线值取 10 个用例的码率/清晰度平均即可，重复样本反而让前 2 个用例权重×3、偏置均值；混池稳定性由「连续两轮 ≥90」门槛保证。

| 轮次 | 生成次数 | 说明 |
|---|---|---|
| 普通全量 `--suite full` | 14 | 10 用例 + 前 2 用例各重复 3 轮（混池检测） |
| 固化轮 `--suite full --save-baseline` | **10** | 每用例只跑 1 次（自动跳过重复） |

固化轮**必须用 full 套件**——quick（2 用例）样本太少，会被拒绝（`--force-baseline` 可强制）。

由于校验要求「连续两轮 ≥90」，从零开始固化基线的总成本 = **14 + 10 = 24 次生成**：

```powershell
# 第 1 轮：普通全量（14 次）
python -m seedance_tester.run --config configs/caih.yaml --suite full
# 第 2 轮：固化轮（10 次 → 校验通过后固化值自动写入 baselines/baselines.yaml）
python -m seedance_tester.run --config configs/caih.yaml --suite full --save-baseline
```

第 1 轮就带上 `--save-baseline` 也行——会因「第一轮无历史」自动拒绝，第 2 轮自动通过，不用人为记时机。

### 2. 校验：连续两轮 ≥90

```powershell
python -m seedance_tester.run --config configs/caih.yaml --save-baseline
```

执行时自动读取 `output/index.json` 中该渠道/模型的历史轮次，校验**本轮与上一轮连续 ≥90**：

| 情形 | 结果 |
|---|---|
| 本轮 <90 | ⛔ 拒绝——基线必须来自满血轮 |
| 第一轮（无历史记录） | ⛔ 拒绝——再跑一轮后重试 |
| 上一轮 <90 | ⛔ 拒绝——上轮异常说明渠道不稳定，不宜作基线 |
| 本轮 + 上一轮均 ≥90 | ✅ 固化值写入 `baselines/baselines.yaml` + `baseline.json` 存档 |

`--force-baseline` 可跳过校验（确认知情使用）。

### 3. 生成：固化值统一写入一个文件（所有 config 共用）

校验通过后自动写两个文件：

- **`baselines/baselines.yaml`** — **固化值统一文件**：所有渠道/模型的固化值都集中在这一个文件，按 `渠道/模型` 为键区分（不同 config 测不同模型也互不干扰），放在独立的 `baselines/` 文件夹里。每次固化按键合并更新，其他模型的条目保留：

```yaml
# 满血基线固化记录（seedance_tester --save-baseline 自动生成）
# 键为 渠道/模型，所有 config 共用本文件；把数值抄进对应 config 的 baseline: 字段后生效（工具运行时不读本文件）
baselines:
  caih/doubao-seedance-2-5-260628:
    bitrate_kbps_ref: 8500.0
    sharpness_ref: 620.0
    saved_at: '20260903_163012'
    total: 94.4
    source_run: output/caih__doubao-seedance-2-5-260628__20260903_163012
  vshiai/doubao-seedance-2-0-260128:
    bitrate_kbps_ref: 6295.0
    sharpness_ref: 610.0
    ...
```

- **`output/<run目录>/baseline.json`** — 本轮实测基线（码率/清晰度均值），证据留档；结束日志也会直接打印「满血参考值实测结果 → 码率 X kbps / 清晰度 Y」。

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

## 七、目录结构

```
seedance_tester/          # 核心包
  config.py               # 配置加载（${ENV_VAR} 占位、models 列表、api.type 校验）
  client.py               # Ark / OpenAI 视频 / Mock 三种客户端 + 冒烟自动适配
  billing.py              # token 计费核对（上报 vs 推算，虚增判定）
  synth.py                # 本地合成视频（demo 用）
  analyzer.py             # ffprobe 元数据核验 + 抽帧质量指标
  scorer.py               # 五维加权评分、混池方差、判定
  report.py               # 自包含深色 HTML 报告
  run.py                  # 主程序（串行多目标 → 独立结果文件夹）
configs/                  # 渠道配置（example / caih / demo / guhua-sd2.0）
baselines/                # 固化值统一输出文件夹：baselines.yaml（--save-baseline 自动生成，键 渠道/模型 区分；数值人工抄进 config 生效）
prompts.json              # 指纹用例库（10 条，S2.0 能力升级后需更新）
newapi_smoke.py           # 冒烟脚本
_test/                    # 离线回归测试（本地 mock 网关，可随时删除）
```

## 八、注意事项

- **额度**：每个目标 full 一轮约 14 次 1080p/10s 生成（10 用例 + 前 2 用例各重复 3 轮测混池）；固化轮（`--save-baseline`）自动跳过重复、仅 10 次。跑前确认余额（全量运行前工具会提示确认）。
- **协议差异**：new-api 各部署视频路径不统一。**冒烟自动适配**：`--base-url` 直连默认 `--api-type auto`，按候选顺序真实提交探测（`/v1/video/generations` → `/v1/videos` → ark `/api/v3/contents/generations/tasks`），404 换下一个不耗额度，命中后打印回填写法；用 `--config` 时若配置的 type 提交 404 也会自动回退。**全量质检要求 config 显式固化** `api.type`（`ark`｜`openai_video`（网关用 `/v1/videos` 时加 `submit_path: /videos`）｜`mock`），不支持 auto。实测案例（vshiai）：其 `/api/v3` ark 路由是残缺兼容层（文本后缀参数传不进去、又拒绝 JSON 字段），真实接口是 `/v1/video/generations`（`openai_video`）——ark 提交屡屡 400 时先用 auto/openai_video 试。
- **基线公信力**：`--save-baseline` 自动校验「连续两轮 ≥90」，固化值写入统一文件 `baselines/baselines.yaml`（键 渠道/模型），由人工抄进 config 的 `baseline:` 后生效，机制详见第五节；该文件不含 key，可单独留存或共享给同事。
- **时延边界**：时延受网络与排队影响，单日时延异常不单独定参水，需结合参数与指纹维度。
- **安全**：API key 只经环境变量或本地 config（建议 gitignore `configs/`）使用，绝不写入源码、报告或 result.json。
