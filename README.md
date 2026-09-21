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
python newapi_smoke.py --config configs/lytokens/config-lytokens-sd2.0-480.yaml --api-type ark-lytokens
```

## 三、执行

```powershell
# 0) 本地演练（不花额度、不需要 key，验证工具链路 + 看报告长什么样）
python -m seedance_tester.run --config configs/demo.yaml

# 1) 冒烟：验 key → 列模型 → 自动适配协议 → 单发 1080p/5s → ffprobe 实测 → token 计费核对
python newapi_smoke.py --config configs/mychannel.yaml
#    --base-url 直连默认 auto 自动适配；--config 时按 config 的 api.type 提交，
#    404 自动回退其余候选并打印应固化的 api.type/submit_path（ark-lytokens 除外）
#    若单发即不足额（如直接回 720p），直接固定证据，无需全量
#    token 计费核对（必测）：上报用量 vs 推算值，比值 >1.30 判"明显虚增"并固定证据、退出码 1
#    渠道若直接拒绝 1080p（如 400 "resolution must be 720p"）→ 打印其分辨率上限；
#    --resolution 720p 临时摸底；长期适配在 config 对应目标设 resolution，
#    之后冒烟与全量都按该分辨率发请求（全量的兑现下限宽/高同步改写）

# 2) 全量质检（文生 10 用例 14 次运行；自动加 Base64 参数校验，最多 15 次提交）
python -m seedance_tester.run --config configs/mychannel.yaml --suite full

# 3) 固化满血基线（一次 full 套件即固化，无分数门槛；固化轮 10 次生成——自动跳过混池重复；固化值写入统一文件）
python -m seedance_tester.run --config configs/mychannel.yaml --save-baseline
#    固化值自动写入 baselines/baselines.yaml（键 渠道/模型/分辨率）→ 自己抄进 config 的 baseline: 字段后生效
#    机制详见下文「五、满血基线固化」

# 4) 日常巡检（真实渠道对当前用例库各跑 1 次，次数以确认清单为准）
python -m seedance_tester.run --config configs/mychannel.yaml --suite quick
```

一份 config 配多个目标时，全量会**串行逐个测试**，每个目标各产出独立结果文件夹。

### Base64 请求参数校验与超分证据

```powershell
# 小规模本地演练：不读取真实照片、不下载配置里的 URL，不代表渠道支持
# 产物写入独立的 output/capabilities-demo/，不影响普通报告索引
python -m seedance_tester.run --config _test/capabilities_demo.yaml --demo --suite full

# 实测：full 已包含 Base64 参数校验；先填写 capabilities 素材，再确认总提交次数
python -m seedance_tester.run --config configs/mychannel.yaml --suite full
```

- **Base64 请求参数校验已并入 full 全量评估，自动执行，不需要附加开关。** 每目标最多追加 **1 次 Base64 请求参数提交**，发送 `data:image/...;base64,...`；不发送 URL 对照请求，不自动重提、跟随提交重定向或切换协议。`quick` 和 `--save-baseline` 一律跳过，包括基线的本地演练；旧 `--with-capabilities` 仅兼容解析，不能绕过跳过规则。
- 参数校验仅适配 **Ark / ark-lytokens**，OpenAI 风格中转显示“工具未适配”，不是“渠道不支持”。不把图片悄悄当纯文本发送。
- `capabilities.control_image` 的 `path` / `url` 只是测试载荷的素材来源：配置 `path` 就读取本地，否则下载 `url` 并转 Base64；选定来源读取失败不自动换源，也不再比较两份素材。相对路径以配置文件目录为准，支持 PNG/JPEG，每图最多 10 MiB、2500 万像素。
- 本地解码、MIME 与 Base64 编码校验通过只说明载荷格式合法。接口成功提交且返回有效任务 ID 后记“请求参数已接收”，**不证明图片被实际使用或视频生成成功**。明确参数拒绝、审核拒绝、鉴权/限流/超时、缺素材分别列出；不把所有失败笼统判为不支持。
- **不轮询、不下载、不分析或保存专项视频**；接口没有独立校验端点时，这一次提交仍可能创建生成任务并计费，超时或无法识别的成功响应也可能已产生费用。`duration_s` 只是提交参数，`save_videos` 不适用于此项。
- 参数校验结果合并进全量评估的同一份 JSON/HTML/PDF，但不进入原五维评分、稳定性、混池或文生 token 推算；固化轮不读取素材、不做参数提交。缺少素材会明确标记“未配置所需素材”，不冒充已验证。源图、Base64 本体、完整路径、签名 URL、任务 ID 和原始响应不进入报告。
- 旧配置中的 `capabilities.face_image` 和 `control_image.authorized` 已移除，加载时会提示删除；不会读取这些字段对应的素材，也不会自动迁移到普通图配置。历史文件不改写；重新渲染时隐藏旧 URL/真人项，旧 Base64 出片记录明确标为历史记录，不冒充本版参数验证。
- 素材下载使用匿名会话，不继承 `.netrc`、环境代理或环境 CA bundle；限制 URL/DNS 私网地址、重定向、大小和超时，但并非完整 DNS 重绑定防护沙箱，只应配置可信素材 URL。回传媒体跨域下载不携带渠道 key。

**超分分析已并入 full 全量主流程，自动执行，无需单独开关。** `quick` 和 `--save-baseline` 强制跳过，包括显式 `--demo` 或全 Mock 配置的固化演练。跳过时不创建检测器、不计算超分指标，结果标明“未执行”及原因，不把跳过写成“证据不足”或“没有超分”。旧配置键 `run.detect_upscale` 的任何值均警告并忽略，`false` 不再关闭 full 分析；可从配置中删除。Base64 参数校验不等待生成结果，也不计算超分。自动执行分析**不等于通过校准或启用自动定性**。

**超分风险分析不增加生成调用**：复用已有视频的原像素抽帧，在区域重建误差、高频占比和频谱衰减之外，使用水平/垂直差分与梯度的有界多峰周期性证据，检查压缩块效应及真正重复的周期纹理。内部对重复/近重复帧、重复图块保守去重，只改变诊断统计，不改原质量指标。v3 将同一插值周期的互补比例合为一个证据组，同一图块只投一票；不同周期不能跨区域拼成结论。比例不能唯一确定时保留候选集合，不按最小重建误差反推原生尺寸。非重复样本不等于统计学独立；报告展示比例候选、证据计数、拒判理由和校准状态，完整指标保存在 `result.json.upscale_risk`。输出尺寸缩水仍由原参数兑现检查处理。

**自动“疑似低分放大”判定默认关闭**：只有冻结规则的离线校准、独立留出验证达到门槛并复核后，安装匹配的源码外凭证才允许启用实验性判定；不是翻转一个开关就算通过。缺失/损坏凭证、源码或参数不匹配均保持关闭。未命中不会输出“无超分”；采样不足、存在竞争周期或不能排除压缩等干扰时仍为“证据不足”，同一周期有多个比例解释本身不再否决存在性证据。检测范围是传统插值痕迹，不证明原生分辨率，也不鉴定神经网络超分；锐化或加噪可能破坏痕迹。算法不会修改原质量分或把诊断异常算成生成失败。

历史 v3 离线校准入口（仅说明旧版流程；本仓库 v3 留出已经消费，当前检测器为 v4，**不要原样执行这些命令或重跑旧留出**）：

```powershell
python -B -X utf8 -m _test.calibrate_upscale --phase calibration --output "$env:TEMP/seedance-upscale-calibration-v3-01"
# 只有校准和工程检查全部达标才产生 frozen.json；未达标不要运行下一条。
python -B -X utf8 -m _test.calibrate_upscale --phase validation --freeze "$env:TEMP/seedance-upscale-calibration-v3-01/frozen.json" --output "$env:TEMP/seedance-upscale-validation-v3"
# 留出也达标且已复核真实逐例证据后，才可显式发布；不会自动开启。
python -B -X utf8 -m _test.calibrate_upscale --phase publish --freeze "$env:TEMP/seedance-upscale-calibration-v3-01/frozen.json" --validation "$env:TEMP/seedance-upscale-validation-v3" --reviewer "实际审核者"
```

v3 在调参前预登记 `_test/upscale_protocol_v3.json`：280 例开发校准、536 例全新留出，开发与留出场景族及源组不交叉。四帧核心层与生产八帧层分别验收，不能用八帧成绩稀释四帧漏检；各层干净双线性/双三次×整数/非整数四组分别至少 80%，JPEG85/65 和真实 H.264 CRF20/28 分别至少 60%。新留出至少 100 个无插值源组，同源任何变体误报即整组误报，要求观察误报源组为 0。重压缩、模糊、降噪锐化、重复和周期纹理等困难样本全部保留；缺失、测量异常、非有限值、解码不完整或工程测试失败均使验收失败，不算普通弃权。

校准使用门控前 `evidence_eligible`，不能靠全部弃权通过。所有样本经实际视频容器和生产 `analyze_video()` 抽帧链路：clean/JPEG 用逐像素核验的 FFV1 无损传递，H.264 只编码一次。开发最多 12 组完整候选配置；校准达标后冻结源码、参数、协议、环境和证据。仓库共享的独占消费账本按留出内容绑定，一旦开始验证，失败或中断也消耗这次机会，换输出目录/冻结文件不能重跑同一留出。`summary.json` 和逐例 JSONL 保存真实分子、分母、错误、弃权及摘要链；发布时重新计算门槛，生产加载时校验相邻凭证与证据的内容摘要。这些本地记录用于审计和防意外重跑，不是不可篡改认证。合成样本通过也不代表真实渠道准确率，来源不明的渠道视频不能当作原生真值。

**历史 v2 结果（不是 v3/v4 的验证成绩）**：`interpolation-periodicity-v2-uncalibrated` 的 212 例校准与唯一一次 552 例留出验证均完成，但**检出率门槛未通过，未启用自动判定**。留出集 100 个无插值源组（312 个变体）观察到 0 个误报源组；干净整数双线性/双三次各检出 4/8，非整数各 0/8；轻/中度 JPEG 分别 8/32、6/32，真实 H.264 分别 9/32、3/32，均低于预登记门槛。这里的“检出”是门控前候选证据规则命中，不是已启用的产品结论；零观察误报也不代表总体误报率为零。旧留出已使用，不参与 v3 调参或再次验证。

**历史 v3 结论：可用检出率目标尚未达到，自动判定保持关闭。** 第 2/12 个开发候选的 280 例生产路径校准达标（651.599 秒），但冻结后的唯一一次 **536 例新留出验证未达标**（1284.362 秒）。新留出完整执行，100 个负例源组、224 个负例变体观察误报为 0，缺失和测量错误为 0；零观察误报不是总体误报率为零。未发布 `upscale_activation.json` 或任何可启用判定的证据文件。同版留出已消费，不能换目录重跑，也不能继续拿它调参后冒充独立验证。

新留出的门控前证据检出结果（不是实际渠道准确率）：
- 干净双线性整数/非整数，阈值各 80%：四帧 **4/6、3/6**；八帧 **3/6、5/6**。
- 干净双三次整数/非整数，阈值各 80%：四帧 **3/6、3/6**；八帧 **2/6、5/6**。
- JPEG85/JPEG65，阈值各 60%：四帧 **11/24、7/24**；八帧 **14/24、9/24**。
- H.264 CRF20/CRF28，阈值各 60%：四帧 **11/24、10/24**；八帧 **14/24、14/24**。
- 重压缩难例保留：JPEG25 **5/24**、H.264 CRF40 **0/24**；全部 536 例中证据命中 129、未命中/弃权 407（包含 224 个负例），并非漏检数为 407。

通过的开发校准不能替代上述独立验证：第二轮四帧/八帧层四个干净插值组均为 4/4，JPEG85 为 16/16，JPEG65 为 10/16，H.264 CRF20 为 16/16，CRF28 分别为 11/16、13/16；24 个负例源组、72 个变体零观察误报。生产运行仍可查看 full 自动诊断证据，但不能据此可靠判定渠道是否低分放大。

本轮完整审计产物保存在本机临时目录 `seedance-upscale-v3-nbmecaes/`：`cal-v3-01/`、`cal-v3-02/`、`cal-v3-02-source/`、`validation-v3-once/` 及 `final-verification.json`。冻结摘要为 `c3abc91234035343eceee64bd85f9020d8f79a7606e0d06cb4ca2fc2da684c3f`；新留出 summary 文件 SHA256 为 `9ab5c0504a7c9df59bc1561ad642ec67dc1d2cea31aa9978dd86a389488fdaaa`。已重算实际逐例验收并核对共享消费记录，源码和环境未漂移。环境为 Python 3.12.6、NumPy 2.5.3、OpenCV 5.0.0、FFmpeg 9.0.1/libx264；这些摘要和本机结果不是可移植的启用凭证。

首轮候选的未达标结果仍保留：280 例、658.443 秒，24 个负例源组零观察误报、零测量错误；四帧干净四组为 3/4、3/4、2/4、4/4，JPEG85/65 为 11/16、8/16，H.264 CRF20/28 为 12/16、5/16，没有生成冻结许可。第二轮修正了低频平滑谱与孤立周期谱峰的区分、候选局部频谱衰减，以及开发峰筛选阈值；没有降低样本数或验收门槛。数据版本不同，不能直接用 v2/v3 百分比宣称同数据上的提升。

**当前 v4 状态（2026-09-18）：可用检出率仍未达标，开发实验因 C08 进程中断停止，自动判定关闭。** 实验 `upscale-v4-20260917` 已登记固定候选和数据；当前检测器为 `interpolation-periodicity-v4`，增加条带独立归一化、局部谱背景、选择/确认分离及相位一致性检查，保留原始幅度、竞争周期与最小支持票数保护。工程回归和 full/固化 Mock 验证通过仅说明实现与调用链符合测试，不代表检出率达标或真实渠道支持。

- C01 是 v3 在新开发集上的参考；C02 是完整 v4 初始配置；C03–C07 是不可发布的五项消融。以上各完成 **744/744**（6 个正源、20 个负源，含困难/核控制层），每轮零观察误报源组、零测量错误，但 v4 的 C02–C07 **均未通过检出率验收**。C01 也不能作为 v4 发布证据。开发的 `development_eligible=true` 只表示完整、无错、零观察误报，不等于 `passed=true`。
- C08（完整 L49/R.85）运行中断，恢复检查时原 PID 不存在。已核验 **362 行落盘结果及对应诊断摘要绑定**，余下 **382 例缺失**；没有完整 summary、结束时环境核验或候选 outcome，不计算或声称 C08 完整检出率。退出原因未确定，不能归因于算法失败或宣称评估仍在后台运行。
- 已消耗 C01–C08 共 **8 个槽位**，C08 不退槽、不重跑；C09–C11 和 C12 尚未启动。共享账本新增明确的 `infrastructure-stop.json` 中断停止记录，未伪造 C08 summary/outcome，未改写原产物。固定比较不完整，不能选出最终配置，也不能拿 C04/C07 消融替代完整配置。
- 本轮 **2160 例完整校准未运行，3720 例新留出未消费**，没有 v4 冻结、发布或启用凭证。旧 v2/v3 留出继续保持已消费状态，不可用于本轮调参。不得换实验别名、目录或仓库身份重置预算。

已完成开发候选的门控前主要检出数如下（每行依次为整数/非整数；clean 分母各 12，压缩分母各 48）。这是合成开发证据，不是独立验证或真实渠道准确率，不能用较好的汇总组掩盖分族细格失败：

| 候选 | 层 | clean linear | clean cubic | JPEG85 / 65 | H.264 CRF20 / 28 |
|---|---|---|---|---|---|
| C01（v3 参考） | 四帧 | 10/12、9/12 | 9/12、9/12 | 37/48、26/48 | 36/48、19/48 |
| C01（v3 参考） | 八帧 | 12/12、11/12 | 11/12、11/12 | 45/48、34/48 | 44/48、36/48 |
| C02（完整 v4） | 四帧 | 5/12、4/12 | 9/12、9/12 | 18/48、5/48 | 24/48、7/48 |
| C02（完整 v4） | 八帧 | 6/12、5/12 | 11/12、11/12 | 29/48、10/48 | 35/48、22/48 |
| C03（去归一化） | 四帧 | 5/12、4/12 | 9/12、9/12 | 18/48、6/48 | 21/48、5/48 |
| C03（去归一化） | 八帧 | 6/12、5/12 | 11/12、11/12 | 28/48、12/48 | 34/48、22/48 |
| C04（恢复 fraction） | 四帧 | 10/12、8/12 | 9/12、9/12 | 35/48、16/48 | 32/48、5/48 |
| C04（恢复 fraction） | 八帧 | 12/12、10/12 | 11/12、11/12 | 42/48、24/48 | 40/48、13/48 |
| C05（去相位确认） | 四帧 | 5/12、4/12 | 9/12、9/12 | 18/48、5/48 | 24/48、7/48 |
| C05（去相位确认） | 八帧 | 6/12、5/12 | 11/12、11/12 | 29/48、10/48 | 35/48、22/48 |
| C06（旧竞争一律否决） | 四帧 | 5/12、4/12 | 9/12、9/12 | 18/48、5/48 | 24/48、7/48 |
| C06（旧竞争一律否决） | 八帧 | 6/12、5/12 | 11/12、11/12 | 29/48、10/48 | 35/48、22/48 |
| C07（旧提案策略） | 四帧 | 5/12、8/12 | 9/12、9/12 | 27/48、6/48 | 26/48、7/48 |
| C07（旧提案策略） | 八帧 | 6/12、10/12 | 11/12、11/12 | 35/48、11/48 | 37/48、23/48 |

四帧、八帧的 clean 四组仍分别要求 ≥80%，上述四个主要压缩组分别要求 ≥60%，还须通过每族×核×比例×层×主要变换细格验收。C02–C07 最差细格余量均为 -0.8。完整重压缩、后处理、nearest/lanczos 控制层记录仍保留，没有删除困难样本。逐例对照中 C05/C06 的命中判定与 C02 一致；C07 比 C02 救回 31 例且未新增失票，仍不足以通过验收。C02 比同集 v3 参考明显退化，不能描述为总体改进；额外稳定周期引起的竞争弃权是已观察到的主要失票机制，但不能据此认定竞争周期无害或删除保护。

本轮审计产物位于本机临时目录 `seedance-upscale-v4-b6hvwbi4/`：已完成的 `development-C01/` 至 `development-C07/`、不完整的 `development-C08/`、`development-notes.md`、`C08-interruption-inventory.json`、`C08-interrupted-row-audit.json`。协议 canonical SHA256 为 `53d7d96944e22607768003ccce3715a8eb96256362b57ef70dfaafa91c8def2e`；检测器源码 SHA256 为 `e158a9f52fff3943e036a9afc646a8a24ff88b53f81f0394d698f5db434c2479`。中断恢复检查确认 21 份封存源码、12 个受保护历史文件及 27 份原始源码快照未变；这些是审计记录，不是启用凭证。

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
python -m seedance_tester.run --config configs/caih.yaml --suite full --save-baseline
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
configs/                  # 渠道配置（example / caih / demo / guhua-sd2.0）
baselines/                # 固化值统一输出文件夹：baselines.yaml（--save-baseline 自动生成，键 渠道/模型/分辨率 区分；数值人工抄进 config 生效）
prompts.json              # 指纹用例库（10 条，S2.0 能力升级后需更新）
newapi_smoke.py           # 冒烟脚本
_test/                    # 离线回归测试（本地 mock 网关，可随时删除）
```

## 八、注意事项

- **额度**：每个目标 full 一轮文生约 14 次（10 用例 + 前 2 用例各重复 3 轮测混池），另自动做最多 1 次 Base64 参数提交，总计最多 15 次，均可能计费；固化轮（`--save-baseline`）不做 Base64 校验，自动跳过混池重复，仅 10 次。跑前确认余额与素材发送清单。
- **协议差异**：new-api 各部署视频路径不统一。**冒烟自动适配**：`--base-url` 直连默认 `--api-type auto`，按候选顺序真实提交探测（`/v1/video/generations` → `/v1/videos` → ark `/api/v3/contents/generations/tasks`），404 换下一个不耗额度，命中后打印回填写法；用 `--config` 时若配置的 type 提交 404 也会自动回退（`ark-lytokens` 除外）。**全量质检要求 config 显式固化** `api.type`（`ark`｜`ark-lytokens`（专用协议，不参与 auto）｜`openai_video`（网关用 `/v1/videos` 时加 `submit_path: /videos`）｜`mock`），不支持 auto。实测案例（vshiai）：其 `/api/v3` ark 路由是残缺兼容层（文本后缀参数传不进去、又拒绝 JSON 字段），真实接口是 `/v1/video/generations`（`openai_video`）——ark 提交屡屡 400 时先用 auto/openai_video 试。
- **基线公信力**：`--save-baseline` 一次 full 固化轮（10 次生成）即固化，无分数门槛——固化的是渠道该轮实测均值，自己核对 `result.json` 和视频/抽帧确认这轮可信，再采用固化值；固化值写入统一文件 `baselines/baselines.yaml`（键 渠道/模型/分辨率），由人工抄进 config 的 `baseline:` 后生效，机制详见第五节；该文件不含 key，可单独留存或共享给同事。
- **时延边界**：时延受网络与排队影响，单日时延异常不单独定参水，需结合参数与指纹维度。
- **安全**：API key 只经环境变量或本地 config（建议 gitignore `configs/`）使用，绝不写入源码、报告或 result.json。
