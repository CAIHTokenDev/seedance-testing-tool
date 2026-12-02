# 通过配置接入视频渠道

渠道目录、字段 Schema、请求构造和响应解析由工具统一维护。平台读取目录并冻结有效档案，冒烟、质检与压测复用同一个解释器。新增渠道的名称不需要加入 Python、Go 或 Vue 的枚举。

## 文件与接入步骤

- `channels/*.json`：正式渠道，每个渠道一个文件，原有渠道已迁入这里。
- `templates/*.json`：公共模板，可以逐级继承。`ark-video` 是声明式 Ark 模板，`nested-video` 演示完全不同的报文结构。
- `examples/channels/*.json`、`examples/fixtures/*.json`：离线示例与请求/响应样本，默认不加入正式渠道目录。

同族渠道通常只需新增如下文件：

```json
{
  "schema_version": 1,
  "id": "my-channel",
  "label": "新渠道",
  "extends": "ark-video",
  "base_url": "https://gateway.example:8443/tenant-a",
  "video_model": "my-video-model"
}
```

把它放到 `channels/my-channel.json`，补一份脱敏样本，再执行离线检查。若地址按租户分配，设置 `requires_base_url: true`，实际运行时在目标栏填写地址。密钥通过已有 API Key 或部署 AK/SK 配置提供，不写入渠道文件。

也可以把渠道保存在部署目录，避免修改工具检出文件：

```powershell
$env:SEEDANCE_PROTOCOL_DIR = 'D:/video-protocols'
# 目录结构：D:/video-protocols/channels/*.json、templates/*.json
python -X utf8 asset_smoke.py --list-protocols
```

工具自带目录与部署目录一起加载，重复 ID、继承循环、未知字段和无效定义会直接报错。平台服务和 Python 子进程须继承同一个环境变量。目录在每次子进程启动时读取，前端重新进入视频页读取最新目录。已有任务继续使用创建时冻结的定义。

## 请求与响应映射

`definition` 的完整结构以工具输出的 Schema 为准：

```powershell
python -X utf8 -m seedance_tester.protocol_packages schema
```

最小接入单元为 `definition.video.submit` 与 `poll`，两者各自声明 `method`、`path`、可选 `query/headers/body` 和 `response`。支持 GET、POST、PUT、PATCH、DELETE；GET 的参数放在 query 中。`path_mode` 默认 append，保留端口和租户前缀；显式 root 从主机根路径拼接。

请求模板保持 JSON 类型，不使用字符串拼接整个 JSON：

```json
{
  "input": {"text": {"$from": "prompt"}},
  "parameters": {
    "seconds": {"$from": "duration_s", "type": "integer"},
    "size": {"$from": "resolution", "map": {"720p": "1280x720", "1080p": "1920x1080"}},
    "reference": {"$from": "reference", "omit_if_empty": true}
  }
}
```

可用输入为 model、prompt、duration_s、resolution、aspect_ratio、fps、task_id、asset_id、image_url、image_role、reference、name、operation_id。`operation_id` 为本次请求生成的随机 ID，可用于自定义幂等请求头。测试要求的值不会被渠道默认分辨率覆盖。

- `$from`：读取输入；缺失默认报错，可以声明 `default` 或 `omit_if_empty`。
- `type`：string / integer / number / boolean；拒绝截断小数、非有限数字和把 1 当作布尔值。
- `map`：输入取值映射，未列出的取值报错，适用于分辨率名称、枚举值转换。
- `{"$when":"reference","value":{...}}`：有参考素材时才保留整个对象；在数组里可省略整条图片项。

`reference` 在有 asset_id 时由 `reference_template` 生成，默认 `asset://{asset_id}`；否则使用 image_url。声明 `supports_image: true` 才接受图片或素材引用；仅能以素材生成的协议另设 `requires_reference: true`，平台会将其限制在冒烟链路中。

响应使用 JSON Pointer，数组示例 `/payload/result/files/0/link`。submit 必须映射 task_id；poll 必须映射 status、state_map、video_url，可选 task_id、usage、error。状态映射的目标只有 WAITING、SUCCESS、FAILED。

```json
{
  "task_id": "/payload/job/key",
  "status": "/payload/job/phase",
  "state_map": {"accepted": "WAITING", "drawing": "WAITING", "done": "SUCCESS", "rejected": "FAILED"},
  "video_url": "/payload/result/files/0/link",
  "usage": "/metering",
  "error": "/error/message",
  "business_code": {"path": "/code", "accepted": [0]}
}
```

未知状态、缺少已声明的状态字段、成功却没有有效视频地址、业务错误码均明确失败。HTTP 成功码默认 200/201/202，可用 `http_success` 缩小范围。JSON Pointer 中 `/` 和 `~` 分别写成 `~1` 和 `~0`。

## 继承与覆盖

`extends` 只能引用 templates 中的名称。对象递归合并，数组整体替换。对于结构完全变化的报文，用 `{"$replace": {...}}` 替换整段；用 `{"$delete": true}` 删除继承的字段。两者只在包继承阶段解释，不是运行时脚本。

例如在子渠道里把旧请求体整个换掉：

```json
{"definition":{"video":{"submit":{"body":{"$replace":{"input":{"text":{"$from":"prompt"}}}}}}}}
```

任务里的 `protocol_profile.definition` 则作为一份完整定义覆盖，不做隐式深层合并，便于冻结与复查。

## 素材流程

`definition.assets` 支持映射 upload 和可选 query。upload 可使用 JSON URL 拉取或 `encoding: multipart` 本地上传，`file_field` 设置表单文件名。响应须提取 asset_id；query 通过 status 和 state_map 判断就绪。素材服务可用 `asset_base_url` 独立配置地址。

`workflow` 选择 `upload → render → download`，或存在 query 时选择 `upload → wait_ready → render → download`。失败步骤记录 FAIL，依赖它的后续步骤 SKIP；`--skip-video` 仍可独立验证上传与就绪。完整例子见 `examples/channels/nested-assets.json`。

本版本的声明式素材流程保留主素材，不执行任意配置的删除。已有 Ark Action 等素材族的组/素材 CRUD、归属核验与隔离删除继续保留；可以给这些渠道配置新的声明式视频报文。新的素材交互原语仍需增加实现，再由多个渠道复用。

## 特殊鉴权插件

内置 `bearer`、`header`、`none`、`volc_v4`。例如：

```json
{"auth":{"plugin":"header","header":"X-Vendor-Key","prefix":""}}
```

鉴权只从运行时凭据取值；模板不能通过 `$from` 读取密钥。新算法在 `seedance_tester/protocol_plugins/` 新增可信 Python 文件，调用 `register_auth` 注册即可，启动时自动发现；JSON 只能选择注册名，不能填写模块路径或执行脚本。

```python
from . import register_auth

def sign(config, credentials, method, url, body_bytes):
    # 对最终 URL 和将实际发送的字节签名，返回鉴权头。
    return {"X-Vendor-Key": credentials["api_key"]}

register_auth("vendor", sign, required=("api_key",))
```

插件可声明字符串配置项 `options` 和必需凭据 `required`。当前桥接提供 api_key、access_key、secret_key。multipart 的签名若依赖实际 boundary/body，需要专门实现上传原语，不能套用 JSON 字节签名器。

## 离线接入验收

启用随仓示例并校验样本：

```powershell
$env:SEEDANCE_PROTOCOL_DIR = (Resolve-Path seedance_tester/protocols/examples).Path
python -X utf8 -m seedance_tester.protocol_packages check seedance_tester/protocols/examples/fixtures
python -X utf8 -m unittest _test.test_protocol_packages -v
```

`check` 接受一个样本文件或目录，核验 URL 后缀、提交/查询方法、请求体及类型、任务号、状态、视频地址与 usage。它不发送 HTTP 请求，失败返回非零退出码。新增样本的字段格式参考 `examples/fixtures/nested-demo.json`。

`test_protocol_packages` 另用本地 Mock 服务执行三个入口，包含素材上传、就绪、引用及下载的完整链路。以上验证适配契约，真实渠道的可用性仍由实际冒烟与质检确认。
