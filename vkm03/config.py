"""监控项配置模型（R5）：可可视化编辑的监控项定义 + JSON 读写 + 校验。

所有监控项都有固定 id（数据来源），用户在 GUI 里可调整：
  - visible  是否显示
  - label    显示标题
  - color    强调色（十六进制 #RRGGBB）
  - 顺序（items 数组顺序）
  - section  所属分组（仅用于渲染分组标题，暂不在 GUI 暴露）
  - zone     "body"（主体卡片）或 "footer"（底部状态条）

配置保存为 JSON：
  - Windows: %APPDATA%/VKM03/config.json
  - 可用环境变量 VKM03_CONFIG 覆盖路径（便于测试）

MIT License.
"""

from __future__ import annotations

import copy
import json
import os
from pathlib import Path

CONFIG_VERSION = 14  # R32：打字仪表盘预设配色 typing_palette + 第 7 样式 blast
APP_DIR_NAME = "VKM03"
CONFIG_FILENAME = "config.json"

# 每个监控项的静态定义（顺序即默认顺序）。color 为默认强调色。
ITEM_DEFS: list[dict] = [
    {"id": "cpu", "label": "CPU", "kind": "gauge", "section": "系统资源",
     "zone": "body", "color": "#0A84FF", "visible": True},
    {"id": "mem", "label": "内存", "kind": "gauge", "section": "系统资源",
     "zone": "body", "color": "#30D158", "visible": True},
    {"id": "gpu", "label": "GPU", "kind": "gauge", "section": "系统资源",
     "zone": "body", "color": "#FF9F0A", "visible": True},
    {"id": "net", "label": "网络", "kind": "rate", "section": "系统资源",
     "zone": "body", "color": "#BF5AF2", "visible": True},
    {"id": "net_up", "label": "上行", "kind": "rate_up", "section": "系统资源",
     "zone": "body", "color": "#0A84FF", "visible": False},
    {"id": "net_down", "label": "下行", "kind": "rate_down", "section": "系统资源",
     "zone": "body", "color": "#BF5AF2", "visible": False},
    {"id": "wb_total", "label": "会话", "kind": "count", "section": "WorkBuddy",
     "zone": "body", "color": "#F5F7FA", "visible": True},
    {"id": "wb_running", "label": "运行中", "kind": "count", "section": "WorkBuddy",
     "zone": "body", "color": "#F5F7FA", "visible": True},
    {"id": "wb_model", "label": "模型", "kind": "text", "section": "WorkBuddy",
     "zone": "body", "color": "#96C8FF", "visible": True},
    {"id": "wb_status", "label": "状态", "kind": "text", "section": "WorkBuddy",
     "zone": "body", "color": "#96C8FF", "visible": True},
    {"id": "source", "label": "数据源", "kind": "text", "section": "",
     "zone": "footer", "color": "#96C8FF", "visible": True},
    {"id": "clock", "label": "时间", "kind": "text", "section": "",
     "zone": "footer", "color": "#96C8FF", "visible": True},
    # R6 拾音灯（音频可视化）：音量 LED 电平表 + 三频段频谱 + 低频单值
    {"id": "audio_level", "label": "音量", "kind": "audio_meter",
     "section": "拾音灯", "zone": "body", "color": "#FF375F", "visible": True},
    {"id": "audio_bands", "label": "频谱", "kind": "audio_bars",
     "section": "拾音灯", "zone": "body", "color": "#00C7BE", "visible": True},
    {"id": "audio_bass", "label": "低频", "kind": "audio_band",
     "section": "拾音灯", "zone": "body", "color": "#FF9F0A", "visible": False},
]

ITEM_BY_ID: dict[str, dict] = {d["id"]: d for d in ITEM_DEFS}

# 面板/推流默认参数（GUI 可改并保存）
DEFAULTS = {
    "title": "WorkBuddy",
    "left_ratio": 0.667,
    "rotate": "cw",
    "fps": 30.0,                  # R14：默认 30（USB 实测上限 ~29.8fps；用户仍可在 GUI 1~30 调低）
    "auto_idle": True,            # R28：画面静止自动降帧（变化时保持用户设定 fps）
    "idle_fps": 5.0,              # R28：静止状态推帧/检查频率（1~15）
    "refresh": 1.0,
    "monitor": 1,
    "audio_source": "loopback",   # R6 拾音灯音源：loopback 系统声音（默认）| mic 麦克风
    "audio_device": "",           # R6 可选设备名子串（空=系统默认输出/默认麦克风）
    # R7 显示模式与全屏拾音灯配色
    "view_mode": "split",         # split 分区监控（默认，左桌面+右面板）| full_audio 全屏拾音灯（不抓屏）
    "audio_palette": "single",    # single 单色 | gradient 双色渐变 | rainbow 彩虹
    "audio_color": "#FF375F",     # 主色（单色 / 渐变起点）
    "audio_color2": "#0A84FF",    # 辅色（渐变终点）
    "audio_rainbow_flow": True,   # 彩虹是否随时间沿频段流动
    # R8 全屏样式与歌词
    "audio_style": "spectrum",    # spectrum 频谱 | volume_cubes 音量长条 | lyrics 歌词 | volgrid 音量多格(R16)
    "lyrics_font": "auto",        # 歌词字体 key（auto=按优先级取本机可用精选字体）
    "lyrics_size": 52,            # 歌词当前行字号（逻辑像素，24~96）
    "lyrics_online": True,        # 在线歌词总开关（网易云 + LRCLIB；失败静默降级）
    # R10 歌词源细分与封面圆盘（旧配置缺字段自动补默认）
    "lyrics_source": "netease",   # netease（网易云→本地→LRCLIB）| lrclib（本地→LRCLIB）| local（仅本地）
    "lyrics_cover": "on",         # on 显示唱片/封面（无封面画占位黑胶）| off 隐藏唱片、歌词占满整宽
    # R11 歌词模式触摸交互（仅 full_audio + lyrics 生效；旧配置缺字段自动补默认）
    "touch_enabled": "on",        # R13：on 启用触摸（点圆盘任意处下一曲 · 歌词区上下滑滚动歌词 · 最右缘上下滑调音量）| off 关闭
    "touch_volume_edge": 48,      # R13：横屏最右缘音量感应宽度（逻辑 px，960 宽画布；16~120，默认 48 → 逻辑 x > 912）
    # R12/R13 歌词区上下滑动（仅歌词模式 + touch_enabled=on 时生效）
    "touch_seek": "on",           # R13：on 歌词区上下滑动滚动歌词并播放该句（orpheus 精确 seek 网易云）| off 关闭
    # R17 推流/预览饱和度（0.0~0.50；0.15=+15%，0=不处理时逐像素等同旧输出）
    "saturation": 0.15,
    # R18 媒体播放模式（图片/视频 8:3 裁切，归一化裁切框）
    "media_path": "",             # 媒体文件路径（strip 后最长 512 字符；空=未选择）
    "media_crop_x": 0.5,          # 裁切框中心归一化 x（0.0~1.0）
    "media_crop_y": 0.5,          # 裁切框中心归一化 y（0.0~1.0）
    "media_crop_scale": 1.0,      # 相对源画面内最大 8:3 框的比例（0.1~1.0）
    # R26 第 6 模式「大屏时钟」（纯本地系统时钟，不联网、零依赖）
    "clock_24h": True,            # 24 小时制（False=12 小时制带 AM/PM）
    "clock_show_seconds": True,   # 显示秒
    "clock_show_date": False,     # R27：默认只显示大时间、不画日期行；勾选才显示年月日+星期
    "clock_style": "classic",     # R27：classic/flip/segment/neon/dotmatrix/glass
    "clock_font": "auto",         # R27：字体 key；auto=按样式推荐字体
    "clock_color": "#0A84FF",     # 时间主色
    # R30 第 7 模式「打字仪表盘」（键盘采集，纯本机内存统计）
    "typing_style": "neon",       # neon/rain/particle/ribbon/wave/glitch/blast(R32)
    "typing_palette": "cyber",    # R32：打字仪表盘预设配色 key（独立于音频配色）
}

# R30：新增 typing（打字仪表盘）
VIEW_MODES = ("split", "full_audio", "media", "clock", "typing")
# R30/R32：打字仪表盘 7 种视觉样式（渲染模块 vkm03.typing 会 import 本常量，名字/顺序必须一致）
TYPING_STYLES = ("neon", "rain", "particle", "ribbon", "wave", "glitch", "blast")
# R32：打字仪表盘预设配色（顺序即 GUI 下拉顺序；渲染模块 vkm03.typing 以本 key 列表为准）
TYPING_PALETTES = ("cyber", "flame", "aurora", "candy", "mono")
TYPING_PALETTE_LABELS = {
    "cyber": "赛博青紫",
    "flame": "烈焰橙红",
    "aurora": "极光翠绿",
    "candy": "霓虹粉蓝",
    "mono": "极简白金",
}
AUDIO_PALETTES = ("single", "gradient", "rainbow")
AUDIO_STYLES = ("spectrum", "volume_cubes", "lyrics", "volgrid")  # R16 新增 volgrid（音量多格）
# R27：6 种大屏时钟桌搭样式
CLOCK_STYLES = ("classic", "flip", "segment", "neon", "dotmatrix", "glass")
# R27：可选字体 key（GUI 下拉显示中文名；数据保存 key）
CLOCK_FONTS = ("auto", "bahnschrift", "impact", "mono", "misans", "noto",
               "arial", "segoe", "yahei", "simhei", "iqyht")
CLOCK_STYLE_LABELS = (
    ("classic", "极简现代"),
    ("flip", "翻页钟"),
    ("segment", "数码管"),
    ("neon", "霓虹辉光"),
    ("dotmatrix", "点阵屏"),
    ("glass", "玻璃拟态"),
)
CLOCK_FONT_LABELS = (
    ("auto", "自动（按样式）"),
    ("bahnschrift", "几何无衬线"),
    ("impact", "粗体冲击"),
    ("mono", "等宽数码"),
    ("misans", "小米 MiSans"),
    ("noto", "思源黑"),
    ("arial", "Arial"),
    ("segoe", "Segoe UI"),
    ("yahei", "微软雅黑"),
    ("simhei", "黑体"),
    ("iqyht", "爱奇艺黑体"),
)
# R27：字体 key → 本机字体文件路径（缺失时逐级回退 Bahnschrift→Impact→Arial→默认）
CLOCK_FONT_FILES = {
    "auto": "",  # 按样式由 CLOCK_AUTO_FONT 解析，不直接对应文件
    "bahnschrift": r"C:\Windows\Fonts\bahnschrift.ttf",
    "impact": r"C:\Windows\Fonts\impact.ttf",
    "mono": r"C:\Windows\Fonts\consolab.ttf",
    "misans": r"C:\Windows\Fonts\MiSans-Regular.otf",
    "noto": r"C:\Windows\Fonts\Noto Sans SC (TrueType).otf",
    "arial": r"C:\Windows\Fonts\arialbd.ttf",
    "segoe": r"C:\Windows\Fonts\segoeuib.ttf",
    "yahei": r"C:\Windows\Fonts\msyhbd.ttc",
    "simhei": r"C:\Windows\Fonts\simhei.ttf",
    "iqyht": r"C:\Windows\Fonts\IQYHT-Black.ttf",
}
# R27：auto 字体按样式推荐
CLOCK_AUTO_FONT = {
    "classic": "bahnschrift",
    "flip": "bahnschrift",
    "segment": "bahnschrift",   # 七段自绘，字体仅用于日期/12h 后缀（默认不绘制）
    "neon": "impact",
    "dotmatrix": "mono",
    "glass": "misans",
}
LYRICS_SOURCES = ("netease", "lrclib", "local")
LYRICS_COVER_MODES = ("on", "off")
TOUCH_MODES = ("on", "off")


def default_config() -> dict:
    """返回默认配置的深拷贝（每次调用都是全新 dict）。"""
    cfg = {
        "version": CONFIG_VERSION,
        "title": DEFAULTS["title"],
        "left_ratio": DEFAULTS["left_ratio"],
        "rotate": DEFAULTS["rotate"],
        "fps": DEFAULTS["fps"],
        "auto_idle": DEFAULTS["auto_idle"],
        "idle_fps": DEFAULTS["idle_fps"],
        "refresh": DEFAULTS["refresh"],
        "monitor": DEFAULTS["monitor"],
        "audio_source": DEFAULTS["audio_source"],
        "audio_device": DEFAULTS["audio_device"],
        "view_mode": DEFAULTS["view_mode"],
        "audio_palette": DEFAULTS["audio_palette"],
        "audio_color": DEFAULTS["audio_color"],
        "audio_color2": DEFAULTS["audio_color2"],
        "audio_rainbow_flow": DEFAULTS["audio_rainbow_flow"],
        "audio_style": DEFAULTS["audio_style"],
        "lyrics_font": DEFAULTS["lyrics_font"],
        "lyrics_size": DEFAULTS["lyrics_size"],
        "lyrics_online": DEFAULTS["lyrics_online"],
        "lyrics_source": DEFAULTS["lyrics_source"],
        "lyrics_cover": DEFAULTS["lyrics_cover"],
        "touch_enabled": DEFAULTS["touch_enabled"],
        "touch_volume_edge": DEFAULTS["touch_volume_edge"],
        "touch_seek": DEFAULTS["touch_seek"],
        "saturation": DEFAULTS["saturation"],
        "media_path": DEFAULTS["media_path"],
        "media_crop_x": DEFAULTS["media_crop_x"],
        "media_crop_y": DEFAULTS["media_crop_y"],
        "media_crop_scale": DEFAULTS["media_crop_scale"],
        "clock_24h": DEFAULTS["clock_24h"],
        "clock_show_seconds": DEFAULTS["clock_show_seconds"],
        "clock_show_date": DEFAULTS["clock_show_date"],
        "clock_style": DEFAULTS["clock_style"],
        "clock_font": DEFAULTS["clock_font"],
        "clock_color": DEFAULTS["clock_color"],
        "typing_style": DEFAULTS["typing_style"],
        "typing_palette": DEFAULTS["typing_palette"],
        "items": [],
    }
    for d in ITEM_DEFS:
        cfg["items"].append({
            "id": d["id"], "label": d["label"], "color": d["color"],
            "visible": d["visible"],
        })
    return cfg


def config_path() -> Path:
    """配置文件路径：VKM03_CONFIG 环境变量 > %APPDATA%/VKM03/config.json。"""
    env = os.environ.get("VKM03_CONFIG")
    if env:
        return Path(env)
    appdata = os.environ.get("APPDATA")
    base = Path(appdata) if appdata else Path.home() / ".config"
    return base / APP_DIR_NAME / CONFIG_FILENAME


def _clamp(v, lo, hi, default):
    try:
        v = float(v)
    except (TypeError, ValueError):
        return default
    if v != v:  # NaN
        return default
    return max(lo, min(hi, v))


def _clamp_finite(v, lo, hi, default):
    """R18：非有限值（NaN/±Inf）与脏值回退默认，其余夹紧到 [lo, hi]。"""
    try:
        x = float(v)
    except (TypeError, ValueError):
        return default
    if x != x or x in (float("inf"), float("-inf")):
        return default
    return max(lo, min(hi, x))


def _parse_bool_strict(value, default: bool) -> bool:
    """R26：布尔配置严格解析；NaN/±Inf/未知类型/未知字符串回退默认。"""
    if isinstance(value, bool):
        return value
    if isinstance(value, int):
        if value == 1:
            return True
        if value == 0:
            return False
        return default
    if isinstance(value, float):
        if value != value or value in (float("inf"), float("-inf")):
            return default
        if value == 1.0:
            return True
        if value == 0.0:
            return False
        return default
    if isinstance(value, str):
        s = value.strip().lower()
        if s in ("1", "true", "yes", "on"):
            return True
        if s in ("0", "false", "no", "off"):
            return False
    return default


def normalize(cfg: dict | None) -> dict:
    """把任意（可能缺失/脏）配置规范化成完整合法配置，未知项丢弃、缺失项补默认。"""
    base = default_config()
    if not isinstance(cfg, dict):
        return base

    out = {"version": CONFIG_VERSION}
    out["title"] = str(cfg.get("title") or DEFAULTS["title"])[:24]
    out["left_ratio"] = round(_clamp(cfg.get("left_ratio"), 0.3, 0.9,
                                     DEFAULTS["left_ratio"]), 4)
    rot = cfg.get("rotate")
    out["rotate"] = rot if rot in ("cw", "ccw") else DEFAULTS["rotate"]
    # R14：fps 默认 30（上限 30）。旧版（v1~v7）配置里没有 fps 或缺省为旧默认 10.0
    # 一律升到新默认 30；用户显式保存的其他值（如 12）保留；v8 配置原样保留（尊重用户值）。
    try:
        old_ver = int(cfg.get("version", 1))
    except (TypeError, ValueError):
        old_ver = 1
    fp = _clamp(cfg.get("fps"), 1.0, 30.0, DEFAULTS["fps"])
    # 注意：阈值固定为 < 8（fps 默认在 v8 改为 30）；R17 升到 v9 后 v8 的用户值仍原样保留
    if old_ver < 8 and abs(fp - 10.0) < 1e-6:
        fp = DEFAULTS["fps"]
    out["fps"] = round(fp, 2)
    # R28：静止自动降帧（旧配置缺字段补 True/5.0；脏值回退默认；idle_fps 夹紧 1~15）
    out["auto_idle"] = _parse_bool_strict(
        cfg.get("auto_idle", DEFAULTS["auto_idle"]), DEFAULTS["auto_idle"])
    out["idle_fps"] = round(_clamp_finite(
        cfg.get("idle_fps", DEFAULTS["idle_fps"]),
        1.0, 15.0, DEFAULTS["idle_fps"]), 2)
    out["refresh"] = round(_clamp(cfg.get("refresh"), 0.2, 10.0,
                                  DEFAULTS["refresh"]), 2)
    try:
        out["monitor"] = max(1, min(16, int(cfg.get("monitor", 1))))
    except (TypeError, ValueError):
        out["monitor"] = 1
    # R6 拾音灯：音源 loopback（默认）/ mic；可选设备名子串（空=默认设备）
    src = cfg.get("audio_source")
    out["audio_source"] = src if src in ("loopback", "mic") else DEFAULTS["audio_source"]
    dev = cfg.get("audio_device")
    out["audio_device"] = (str(dev).strip()[:64] if dev is not None else "")
    # R7 显示模式 + 全屏拾音灯配色（旧配置缺字段时回退默认：split / single）
    vm = cfg.get("view_mode")
    out["view_mode"] = vm if vm in VIEW_MODES else DEFAULTS["view_mode"]
    pal = cfg.get("audio_palette")
    out["audio_palette"] = pal if pal in AUDIO_PALETTES else DEFAULTS["audio_palette"]
    out["audio_color"] = normalize_color(
        cfg.get("audio_color") if cfg.get("audio_color") is not None else DEFAULTS["audio_color"],
        DEFAULTS["audio_color"])
    out["audio_color2"] = normalize_color(
        cfg.get("audio_color2") if cfg.get("audio_color2") is not None else DEFAULTS["audio_color2"],
        DEFAULTS["audio_color2"])
    flow = cfg.get("audio_rainbow_flow", DEFAULTS["audio_rainbow_flow"])
    out["audio_rainbow_flow"] = bool(flow)
    # R8 全屏样式（缺字段/脏值回退 spectrum，R7 旧配置行为不变）
    style = cfg.get("audio_style")
    out["audio_style"] = style if style in AUDIO_STYLES else DEFAULTS["audio_style"]
    font = cfg.get("lyrics_font")
    font = str(font).strip()[:24] if font is not None else ""
    out["lyrics_font"] = font or DEFAULTS["lyrics_font"]
    out["lyrics_size"] = int(round(_clamp(cfg.get("lyrics_size"), 24.0, 96.0,
                                          DEFAULTS["lyrics_size"])))
    online = cfg.get("lyrics_online", DEFAULTS["lyrics_online"])
    out["lyrics_online"] = bool(online)
    # R10 歌词源与封面圆盘：旧配置缺字段回退默认（netease / on）；兼容 bool 写法
    src = cfg.get("lyrics_source")
    src = str(src).strip().lower() if src is not None else ""
    out["lyrics_source"] = src if src in LYRICS_SOURCES else DEFAULTS["lyrics_source"]
    cov = cfg.get("lyrics_cover", DEFAULTS["lyrics_cover"])
    if isinstance(cov, bool):
        cov_s = "on" if cov else "off"
    else:
        cov_s = str(cov).strip().lower()
        if cov_s in ("1", "true", "yes"):
            cov_s = "on"
        elif cov_s in ("0", "false", "no"):
            cov_s = "off"
    out["lyrics_cover"] = cov_s if cov_s in LYRICS_COVER_MODES else DEFAULTS["lyrics_cover"]
    # R11 触摸开关（兼容 bool/1/0/on/off/脏值→on）+ R13 横屏右缘音量感应区宽度
    te = cfg.get("touch_enabled", DEFAULTS["touch_enabled"])
    if isinstance(te, bool):
        te_s = "on" if te else "off"
    else:
        te_s = str(te).strip().lower()
        if te_s in ("1", "true", "yes"):
            te_s = "on"
        elif te_s in ("0", "false", "no"):
            te_s = "off"
    out["touch_enabled"] = te_s if te_s in TOUCH_MODES else DEFAULTS["touch_enabled"]
    out["touch_volume_edge"] = int(round(_clamp(cfg.get("touch_volume_edge"),
                                                16.0, 120.0,
                                                DEFAULTS["touch_volume_edge"])))
    # R12/R13 歌词区上下滑动开关（同类归一：bool/1/0/yes/no/脏值→on）
    ts = cfg.get("touch_seek", DEFAULTS["touch_seek"])
    if isinstance(ts, bool):
        ts_s = "on" if ts else "off"
    else:
        ts_s = str(ts).strip().lower()
        if ts_s in ("1", "true", "yes"):
            ts_s = "on"
        elif ts_s in ("0", "false", "no"):
            ts_s = "off"
    out["touch_seek"] = ts_s if ts_s in TOUCH_MODES else DEFAULTS["touch_seek"]
    # R17 饱和度（0.0~0.50，默认 +15%；旧配置缺字段补 0.15，脏值回退默认，数值夹紧）
    out["saturation"] = round(_clamp(cfg.get("saturation", DEFAULTS["saturation"]),
                                     0.0, 0.5, DEFAULTS["saturation"]), 3)
    # R18 媒体播放：path（strip，最长 512）+ 归一化裁切三元组（旧配置 v1~v9 缺字段补默认）
    mp = cfg.get("media_path")
    out["media_path"] = (str(mp).strip()[:512] if mp is not None else "")
    out["media_crop_x"] = round(_clamp_finite(
        cfg.get("media_crop_x", DEFAULTS["media_crop_x"]),
        0.0, 1.0, DEFAULTS["media_crop_x"]), 4)
    out["media_crop_y"] = round(_clamp_finite(
        cfg.get("media_crop_y", DEFAULTS["media_crop_y"]),
        0.0, 1.0, DEFAULTS["media_crop_y"]), 4)
    out["media_crop_scale"] = round(_clamp_finite(
        cfg.get("media_crop_scale", DEFAULTS["media_crop_scale"]),
        0.1, 1.0, DEFAULTS["media_crop_scale"]), 4)
    # R26 大屏时钟：旧配置 v1~v10 缺字段自动补默认；布尔严格解析、颜色/样式脏值回退
    out["clock_24h"] = _parse_bool_strict(
        cfg.get("clock_24h", DEFAULTS["clock_24h"]), DEFAULTS["clock_24h"])
    out["clock_show_seconds"] = _parse_bool_strict(
        cfg.get("clock_show_seconds", DEFAULTS["clock_show_seconds"]),
        DEFAULTS["clock_show_seconds"])
    out["clock_show_date"] = _parse_bool_strict(
        cfg.get("clock_show_date", DEFAULTS["clock_show_date"]),
        DEFAULTS["clock_show_date"])
    cstyle = cfg.get("clock_style")
    out["clock_style"] = cstyle if cstyle in CLOCK_STYLES else DEFAULTS["clock_style"]
    cfont = cfg.get("clock_font")
    if isinstance(cfont, str):
        cfont = cfont.strip().lower()
    else:
        cfont = "auto"
    out["clock_font"] = cfont if cfont in CLOCK_FONTS else DEFAULTS["clock_font"]
    out["clock_color"] = normalize_color(
        cfg.get("clock_color") if cfg.get("clock_color") is not None
        else DEFAULTS["clock_color"], DEFAULTS["clock_color"])
    # R30 打字仪表盘样式：旧配置缺字段补默认 neon；不在 TYPING_STYLES 内回退 neon
    tstyle = cfg.get("typing_style")
    if isinstance(tstyle, str):
        tstyle = tstyle.strip().lower()
    else:
        tstyle = ""
    out["typing_style"] = tstyle if tstyle in TYPING_STYLES else DEFAULTS["typing_style"]
    # R32 打字仪表盘配色：旧配置缺字段补默认 cyber；不在 TYPING_PALETTES 内回退 cyber
    tpal = cfg.get("typing_palette")
    if isinstance(tpal, str):
        tpal = tpal.strip().lower()
    else:
        tpal = ""
    out["typing_palette"] = tpal if tpal in TYPING_PALETTES else DEFAULTS["typing_palette"]

    items_in = cfg.get("items")
    items_out: list[dict] = []
    seen: set[str] = set()
    if isinstance(items_in, list):
        for it in items_in:
            if not isinstance(it, dict):
                continue
            iid = it.get("id")
            if iid not in ITEM_BY_ID or iid in seen:
                continue
            d = ITEM_BY_ID[iid]
            seen.add(iid)
            label = str(it.get("label") if it.get("label") is not None
                        else d["label"])[:16] or d["label"]
            color = str(it.get("color") or d["color"])
            color = normalize_color(color, d["color"])
            visible = bool(it.get("visible", d["visible"]))
            items_out.append({"id": iid, "label": label,
                              "color": color, "visible": visible})
    # 缺失的监控项补到末尾（用默认定义）
    for d in ITEM_DEFS:
        if d["id"] not in seen:
            items_out.append({"id": d["id"], "label": d["label"],
                              "color": d["color"], "visible": d["visible"]})
    out["items"] = items_out
    return out


def normalize_color(value: str, fallback: str = "#0A84FF") -> str:
    """把 #RGB / #RRGGBB / 非法值 规范成 #RRGGBB。"""
    s = str(value or "").strip()
    if s.startswith("#"):
        s = s[1:]
    if len(s) == 3 and all(c in "0123456789abcdefABCDEF" for c in s):
        s = "".join(c * 2 for c in s)
    if len(s) == 6 and all(c in "0123456789abcdefABCDEF" for c in s):
        return "#" + s.upper()
    return fallback


def hex_to_rgb(value: str, fallback: str = "#0A84FF") -> tuple[int, int, int]:
    s = normalize_color(value, fallback)[1:]
    return int(s[0:2], 16), int(s[2:4], 16), int(s[4:6], 16)


def rgb_to_hex(rgb) -> str:
    r, g, b = (max(0, min(255, int(v))) for v in rgb[:3])
    return "#%02X%02X%02X" % (r, g, b)


def load_config(path: str | os.PathLike | None = None) -> dict:
    """读取 JSON 配置并规范化；文件不存在/损坏时返回默认配置。"""
    p = Path(path) if path else config_path()
    try:
        with open(p, "r", encoding="utf-8") as f:
            raw = json.load(f)
        return normalize(raw)
    except Exception:
        return default_config()


def save_config(cfg: dict, path: str | os.PathLike | None = None) -> Path:
    """规范化后保存 JSON（UTF-8、缩进 2），返回实际写入路径。"""
    p = Path(path) if path else config_path()
    p.parent.mkdir(parents=True, exist_ok=True)
    data = normalize(copy.deepcopy(cfg))
    with open(p, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
    return p


def visible_items(cfg: dict, zone: str | None = None) -> list[dict]:
    """返回配置中可见项（按配置顺序），可按 zone 过滤；附加 kind/section/def。"""
    cfg = normalize(cfg)
    out = []
    for it in cfg["items"]:
        if not it["visible"]:
            continue
        d = ITEM_BY_ID[it["id"]]
        if zone is not None and d["zone"] != zone:
            continue
        out.append({**it, "kind": d["kind"], "section": d["section"],
                    "zone": d["zone"], "default_label": d["label"]})
    return out


def has_audio_items(cfg: dict) -> bool:
    """R6：配置里是否有可见的拾音灯项（决定是否启动后台音频采集线程）。"""
    return any(it["kind"].startswith("audio")
               for it in visible_items(cfg, "body"))


def needs_audio(cfg: dict) -> bool:
    """R7：当前配置是否需要后台音频采集。

    - full_audio（全屏拾音灯）：整屏都是音频可视化，始终需要采集；
    - split（分区监控）：仅当有可见的 audio_* 监控项时需要（R6 语义不变）；
    - media（R18 媒体播放）：不采集音频、不抓屏，始终返回 False；
    - clock（R26 大屏时钟）：纯本地时钟，不采集音频、不抓屏，始终返回 False；
    - typing（R30 打字仪表盘）：键盘钩子采集，不采集音频、不抓屏，始终返回 False。
    """
    c = normalize(cfg)
    if c["view_mode"] in ("media", "clock", "typing"):
        return False
    return c["view_mode"] == "full_audio" or has_audio_items(c)
