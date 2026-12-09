"""掺水检测：任务链路真实性与跨用例视频相似度的判定口径。

设计（2026-11-04）：单用例侧（single.py）只产出信号——任务 ID 格式、音轨存在性、
黑屏/冻结比、视频 dHash 指纹；**跨用例聚合**（同渠道任务 ID 去重、两两视频比对）
在平台 Go 侧做——single.py 是平台逐用例调用的，没有全跑视角。

判定口径：
  - 复读硬信号（同渠道不同用例返回相同任务 ID / 相同视频内容）→ 平台侧一票否决
    判该用例失败，这两项没有任何正常服务的解释；
  - 其余（任务 ID 格式不符、期望音轨缺失、黑屏/冻结占比高）→ suspect 记录进
    anomalies，不扣分——各协议差异大，误报风险留给观察。
"""
from __future__ import annotations

import re
from typing import Any, Dict, Optional

# 任务 ID 官方格式表（值 = 允许的前缀集合）。没有官方口径的协议（openai_video、
# minimax、qianfan、mock 及各种自定义网关）不校验——格式虽怪但无从对照官方。
TASK_ID_PREFIXES: Dict[str, tuple] = {
    "ark": ("cgt-",),
    "ark-lytokens": ("cgt-",),
    "wan": ("mvt-",),
    "seedance-max": ("mvt-",),
    "doubao-seedance-max": ("mvt-",),
}
# 百炼官方格式：任务 ID 是标准 UUID（阿里云百炼侧任务号）
_UUID_RE = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$", re.I)

# 音轨期望表：官方默认带音轨（实测实锤 2026-11-04：Ark 官方 seedance 2.0 / 2.0-mini
# 直出均带 mp4a 立体声），无声视为降级/转码丢轨信号。
AUDIO_EXPECTED: Dict[str, bool] = {
    "ark": True,
    "ark-lytokens": True,
    "wan": True,
    "wan-dashscope": True,
    "seedance-max": True,
    "doubao-seedance-max": True,
}

# 官方固定帧率表（fps 不是这些协议的用户参数）：实测偏离 >10% = 插帧/后处理嫌疑。
# seedance 2.0=24fps（实测实锤）、wan3.0=30fps（文档口径）。
OFFICIAL_FPS: Dict[str, float] = {
    "wan": 30.0,
    "wan-dashscope": 30.0,
    "seedance-max": 24.0,
    "doubao-seedance-max": 24.0,
}
# fps 是真实请求参数的协议：只查上偏（实测远高于请求 = 插帧嫌疑；下限由参数兑现管）。
FPS_PARAM_PROTOCOLS = {"ark", "ark-lytokens", "openai_video"}

# 官方档位尺寸表（宽x高，含竖排互换；实测实锤 2026-11-04：720p=1280x720、
# 480p 16:9=864x496，其余来自 seedance/wan 文档）。档位方式下原生生成必然落在
# 表内；不在 = 后处理放大/裁切（如超分管线输出 1256x720）的指纹。
OFFICIAL_SIZES: Dict[str, list] = {
    "480p": [(864, 496), (496, 864), (752, 560), (560, 752), (640, 640), (980, 420), (420, 980)],
    "720p": [(1280, 720), (720, 1280)],
    # 1088：H.264 编码按 16px 宏块对齐的上取整高度，属正常出片而非放大/裁切指纹
    # （实测 skywork-h3 1080p → 1920x1088，2026-12-09）。720 本身是 16 的倍数不受影响。
    "1080p": [(1920, 1080), (1080, 1920), (1920, 1088), (1088, 1920)],
}
# MiniMax（api_type=minimax）专用：键 = **映射后的官方枚举**（768p/2k/480p，
# 见 client._map_minimax_resolution；调用方须先做模型映射再传入）。
# 768p 实测实锤（1366x768，2026-11-05）；2k/480p 按 16:9 官方口径，实测有出入再补。
MINIMAX_OFFICIAL_SIZES: Dict[str, list] = {
    "480p": [(854, 480), (480, 854)],
    "768p": [(1366, 768), (768, 1366)],
    "2k": [(2560, 1440), (1440, 2560)],
}
_SIZE_TOLERANCE_PX = 2

# C2PA 扫描窗口（清单位于 mdat 之前，实测偏移 ~21KB，128KB 窗口足够）
_C2PA_SCAN_LIMIT = 131072

# 视频相似度阈值（64 位 dHash 的汉明距离）：≤4 视为同一画面（复读实锤），
# 5~10 记 suspect（部分相似，如只换片头）；>10 无信号。
DUPLICATE_DISTANCE = 4
SIMILAR_DISTANCE = 10

# 黑屏/冻结占比阈值（12 帧均匀采样的近似口径，宁松勿紧，只做 suspect）
BLACK_RATIO_SUSPECT = 0.5
FROZEN_RATIO_SUSPECT = 0.5


def task_id_issue(api_type: str, task_id: Optional[str]) -> Optional[str]:
    """任务 ID 是否符合该协议的官方格式；无口径的协议返回 None（不校验）。"""
    t = (api_type or "").strip().lower()
    if t == "wan-dashscope":
        return dashscope_task_id_issue(task_id)
    prefixes = TASK_ID_PREFIXES.get(t)
    if prefixes is None:
        return None
    tid = (task_id or "").strip()
    if not tid:
        return "渠道未返回任务 ID"
    if not tid.startswith(tuple(prefixes)):
        return (f"任务 ID {tid!r} 不符合 {api_type} 官方格式"
                f"（应为 {' / '.join(prefixes)} 前缀）——疑似网关伪造或转发错上游")
    return None


def dashscope_task_id_issue(task_id: Optional[str]) -> Optional[str]:
    """wan-dashscope 专用：任务 ID 应为标准 UUID。"""
    tid = (task_id or "").strip()
    if not tid:
        return "渠道未返回任务 ID"
    if not _UUID_RE.match(tid):
        return f"任务 ID {tid!r} 不符合百炼官方格式（应为 UUID）——疑似网关伪造或转发错上游"
    return None


def audio_issue(api_type: str, audio_streams: Optional[int]) -> Optional[str]:
    """期望带音轨的协议检测音频流缺失（0 = 无轨；None = 探测降级未知，不判）。"""
    if AUDIO_EXPECTED.get((api_type or "").strip().lower()) is not True:
        return None
    if audio_streams is None:
        return None
    if audio_streams == 0:
        return "官方默认带音轨（generate_audio=true）但 ffprobe 未检测到音频流——疑似降级渲染或转码丢轨"
    return None


def hamming(hex_a: str, hex_b: str) -> int:
    """两个 16 进制 dHash 的汉明距离。"""
    try:
        return bin(int(hex_a, 16) ^ int(hex_b, 16)).count("1")
    except ValueError:
        return 64  # 非法哈希按最大距离处理（无相似信号）


def pair_min_distance(hashes_a, hashes_b) -> int:
    """两组帧哈希的最小汉明距离（任意一帧对得上即算最相似处）。"""
    if not hashes_a or not hashes_b:
        return 64
    return min(hamming(a, b) for a in hashes_a for b in hashes_b)


def stale_frames_issue(fp: Dict[str, Any]) -> Optional[str]:
    """黑屏/冻结占比是否达到 suspect 阈值（只记录不扣分）。"""
    black = float(fp.get("black_ratio") or 0.0)
    frozen = float(fp.get("frozen_ratio") or 0.0)
    if black >= BLACK_RATIO_SUSPECT:
        return f"黑屏/纯色帧占比 {black:.0%}（采样 {fp.get('hashes') and len(fp['hashes']) or 0} 帧）"
    if frozen >= FROZEN_RATIO_SUSPECT:
        return f"冻结/静止帧占比 {frozen:.0%}——疑似低成本渲染或源片复用"
    return None


# ======================== C2PA 溯源对账（2026-11-04 实测驱动） ========================
# 官方 Ark 直出嵌 C2PA 清单，其中 model_name 写明真实上游模型；任何后处理
# （超分/转码）都会剥掉 C2PA。推论：**有 C2PA 但模型名与请求不符 = 低价模型
# 冒充实锤**（平台侧一票否决）；无 C2PA 只记录（网关转存会合法地丢它，不判）。

def c2pa_scan(data: bytes, limit: int = _C2PA_SCAN_LIMIT) -> Dict[str, Any]:
    """扫描视频字节头部的 C2PA/JUMBF 清单，提取 model_name。

    C2PA 断言是 CBOR 编码：文本键 ``model_name``（CBOR 文本串）后紧跟值的 CBOR
    文本串头（0x60~0x77 短串 / 0x78 单字节长 / 0x79 双字节长）。实测
    2026-11-04：官方 2.0 → 'doubao-seedance-2-0'，2.0-mini → '...-mini'，
    超分产物 → 无 C2PA。
    """
    head = data[:limit] if data else b""
    present = b"c2pa" in head or b"jumb" in head
    model_name = None
    m = re.search(rb"model_name", head)
    if m:
        model_name = _cbor_text_after(head, m.end())
    return {"present": present, "model_name": model_name}


def _cbor_text_after(data: bytes, pos: int) -> Optional[str]:
    """解析 pos 起始的 CBOR 文本字符串（major type 3）。非文本串返回 None。"""
    if pos >= len(data):
        return None
    b0 = data[pos]
    if 0x60 <= b0 <= 0x77:
        n, start = b0 & 0x1F, pos + 1
    elif b0 == 0x78:
        n, start = data[pos + 1], pos + 2
    elif b0 == 0x79:
        n, start = int.from_bytes(data[pos + 1:pos + 3], "big"), pos + 3
    else:
        return None
    if start + n > len(data):
        return None
    return data[start:start + n].decode("utf-8", errors="replace")


def _normalize_model(model: Optional[str]) -> str:
    """模型名归一：小写、点转连字符、剥 demo/ 前缀、-max/_ep/-ep 修饰、
    尾部日期快照（如 -260128）——把网关别名/接入点名折回上游规范名。"""
    m = (model or "").strip().lower()
    m = re.sub(r"^demo/", "", m)
    m = m.replace(".", "-")
    m = re.sub(r"-(max|ep)$", "", m)
    m = re.sub(r"_ep$", "", m)
    m = re.sub(r"-\d{6}$", "", m)
    return m.strip()


def c2pa_mismatch(requested_model: Optional[str], c2pa_model: Optional[str]) -> Optional[str]:
    """C2PA model_name 与请求模型是否对得上（归一后相等，或请求名以 C2PA 名为
    前缀——请求带更多限定词属同一模型系）。不符返回描述（一票否决信号）。"""
    if not c2pa_model:
        return None
    nreq, nc2pa = _normalize_model(requested_model), _normalize_model(c2pa_model)
    if not nreq or nc2pa == nreq or nreq.startswith(nc2pa):
        return None
    return (f"C2PA 溯源显示真实上游模型为 {c2pa_model!r}，与请求模型 {requested_model!r} 不符"
            "——疑似低价/不同模型冒充")


def fps_issue(api_type: str, requested_fps: Optional[float],
              actual_fps: Optional[float]) -> Optional[str]:
    """帧率真实性：固定帧率协议查官方值偏离，fps 参数协议查上偏（下限归参数兑现）。"""
    if not actual_fps:
        return None
    t = (api_type or "").strip().lower()
    fixed = OFFICIAL_FPS.get(t)
    if fixed:
        if abs(actual_fps - fixed) > fixed * 0.1:
            return (f"实测帧率 {actual_fps:g} 不符官方固定值 {fixed:g}fps"
                    "——疑似插帧或后处理转码")
        return None
    if t in FPS_PARAM_PROTOCOLS and requested_fps and actual_fps > requested_fps * 1.25:
        return (f"实测帧率 {actual_fps:g} 远高于请求 {requested_fps:g}fps"
                "——疑似插帧后处理")
    return None


def size_issue(api_type: str, resolution: Optional[str],
               width: Optional[int], height: Optional[int]) -> Optional[str]:
    """实测分辨率是否落在请求档位的官方尺寸表（含 ±2px 容差与竖排互换）。

    原生生成必然落在官方尺寸表；不在表内（如超分管线的 1256x720）= 后处理指纹。
    表外档位（2k/1440p/2160p/4k 等无官方尺寸口径）不校验。
    api_type=minimax 须传**模型映射后的官方档位**（768p/2k/480p，见
    client._map_minimax_resolution）——请求档位 720p/1080p 对 H3 是另一档，
    照请求档位断言会把官方出片（如 768p=1366x768）误报成放大/裁切。
    """
    if not width or not height:
        return None
    sizes = MINIMAX_OFFICIAL_SIZES if api_type == "minimax" else OFFICIAL_SIZES
    table = sizes.get(str(resolution or "").strip().lower())
    if table is None:
        return None
    for ow, oh in table:
        if abs(width - ow) <= _SIZE_TOLERANCE_PX and abs(height - oh) <= _SIZE_TOLERANCE_PX:
            return None
    return (f"实测 {width}x{height} 不在 {resolution} 档官方尺寸表"
            f"（{', '.join(f'{w}x{h}' for w, h in table)}）——疑似后处理放大/裁切")
