"""VKM03 R30「打字仪表盘」渲染模块（view_mode="typing" 的全部视觉效果）。

本模块只负责画面绘制，键盘采集 / config / runner / GUI 集成由其它模块完成。
约束：
- 零新增第三方依赖：仅标准库 + Pillow + numpy + 现有系统字体；
- 不联网、不读写文件、不启动线程、不操作任何外部进程；
- 任何异常（字体缺失 / state 脏数据 / 非法尺寸）都在内部兜底：回退 neon 样式或
  ``placeholder_frame``，绝不把异常抛给推流循环。

接口：
    TYPING_STYLES       7 种样式 key（顺序固定，优先取 config.TYPING_STYLES）
    TYPING_STYLE_LABELS key -> 中文名（GUI 下拉用，顺序与 TYPING_STYLES 一致）
    TYPING_PALETTE_COLORS preset key -> (主色 hex, 辅色 hex)（与 config.TYPING_PALETTES 一一对应）
    render_typing(width, height, state, cfg=None, t=0.0) -> PIL.Image (RGB)
    placeholder_frame(width=960, height=360) -> PIL.Image (RGB)

7 种样式：
    neon      霓虹按键     —— 中央大字符霓虹描边+多层柔光，按下弹性放大 1.15→1.0，
                             底部发光键帽流（新键滑入闪白）+ 左上 HUD/速度条
    rain      字符雨       —— 多列字符自上而下落（列内随机符号+历史按键高亮），
                             按键后雨列加速/亮闪 2 秒后冻结，中央大字符高亮闪烁
    particle  粒子爆裂     —— 每次按键从中央爆出 20~40 个彩色粒子（确定性伪随机），
                             带初速度/重力/拖尾/衰减，连击越高越多越猛，历史残影
    ribbon    打字机纸带   —— 横向纸带/卷轴，输入依次“打”在纸带上（带字车/光标），
                             退格回退擦字、回车换行滚纸，墨迹刚打上加深
    wave      声波律动     —— 按键激起环形涟漪 + 底部律动条（随最近按键时间衰减），
                             字符漂浮，大字符随脉冲缩放，HUD 速度条
    glitch    故障艺术     —— RGB 通道错位、扫描线、横向撕裂/色块闪烁，按键触发
                             glitch 强度脉冲快速衰减，大字符撕裂重影 + 故障配色
    blast     炸裂         —— R32 新增：按键触发时大字符碎成块状碎片向外飞散 +
                             冲击波光环 + 火花粒子，2s 内衰减收敛；中央大字符居中

配色（R32）：
    cfg["typing_palette"] 命中 TYPING_PALETTE_COLORS 时用预设主/辅色；
    未指定/非法时回退旧逻辑（audio_color/audio_color2 混入默认主题色），向后兼容。

动画时间线（统一用 state["now"] - k["t"] 的秒差，不依赖 t）：
    0.00 ~ 0.25s  高潮：弹跳 / 爆裂 / 闪光 / 刚打上的墨迹
    0.25 ~ 1.20s  衰减拖尾
    1.20 ~ 2.00s  淡出 / 收敛
    >= 2.00s      完全静止（保留静态最近字符 / 历史流 / HUD，不再依赖 now，
                  连续两帧逐字节相同，配合 R28 自动降帧）
待机态（state 为 None / keys 为空）为完全静态的呼吸光晕 + “开始打字…”提示。
"""

from __future__ import annotations

import math
import os
import random

import numpy as np
from PIL import Image, ImageDraw, ImageFilter, ImageFont

# ───────────────────────────── 常量 / 接口契约 ─────────────────────────────

_DEFAULT_TYPING_STYLES = ("neon", "rain", "particle", "ribbon", "wave", "glitch", "blast")
try:  # 优先以 config.TYPING_STYLES 为准；config 尚未接入时用本地默认值
    from .config import TYPING_STYLES as _CFG_TYPING_STYLES  # type: ignore
    TYPING_STYLES = tuple(_CFG_TYPING_STYLES) if _CFG_TYPING_STYLES else _DEFAULT_TYPING_STYLES
except Exception:
    TYPING_STYLES = _DEFAULT_TYPING_STYLES

TYPING_STYLE_LABELS = {
    "neon": "霓虹按键",
    "rain": "字符雨",
    "particle": "粒子爆裂",
    "ribbon": "打字机纸带",
    "wave": "声波律动",
    "glitch": "故障艺术",
    "blast": "炸裂",
}

# R32：打字仪表盘预设配色（key 以 config.TYPING_PALETTES 为准，避免两处漂移）
_DEFAULT_TYPING_PALETTES = ("cyber", "flame", "aurora", "candy", "mono")
try:
    from .config import TYPING_PALETTES as _CFG_TYPING_PALETTES  # type: ignore
    TYPING_PALETTES = tuple(_CFG_TYPING_PALETTES) if _CFG_TYPING_PALETTES else _DEFAULT_TYPING_PALETTES
except Exception:
    TYPING_PALETTES = _DEFAULT_TYPING_PALETTES

_ALL_PALETTE_COLORS = {
    "cyber": ("#00E5FF", "#FF2D95"),    # 赛博青紫：青蓝 → 洋红
    "flame": ("#FFB020", "#FF3B30"),    # 烈焰橙红：琥珀橙 → 烈焰红
    "aurora": ("#00FFA6", "#3D7BFF"),   # 极光翠绿：翠绿 → 电光蓝
    "candy": ("#FF5FC8", "#4DD7FF"),    # 霓虹粉蓝：霓虹粉 → 亮天蓝
    "mono": ("#FFFFFF", "#B4BECE"),     # 极简白金：纯白 → 银灰
}
try:
    TYPING_PALETTE_COLORS = {k: _ALL_PALETTE_COLORS[k] for k in TYPING_PALETTES
                             if k in _ALL_PALETTE_COLORS}
except Exception:
    TYPING_PALETTE_COLORS = {}
if not TYPING_PALETTE_COLORS:
    TYPING_PALETTE_COLORS = dict(_ALL_PALETTE_COLORS)

_BG_TOP = (5, 8, 14)
_BG_BOTTOM = (12, 17, 28)
_BG_PLACEHOLDER = (5, 8, 14)
_DEF_C1 = (0, 229, 255)      # 默认主题 青蓝 #00E5FF
_DEF_C2 = (255, 45, 149)     # 默认主题 洋红 #FF2D95

_T_CLIMAX = 0.25
_T_DECAY = 1.20
_T_END = 2.00

# R31c/R32：中央大字符的小写高度比例。小写字母按 target_h * 此比例渲染，与大写拉开高度差，
# 避免 z/x/c/v/s/w 等大小写同形字母被缩放到同一墨水高度后无法区分大小写；R32 调为 0.90。
_LOWER_BIG_RATIO = 0.90

_KINDS = ("char", "space", "enter", "backspace", "tab")
_SPECIAL_SYMBOL = {"space": "␣", "enter": "↵", "backspace": "⌫", "tab": "⇥"}
_SPECIAL_FALLBACK = {"space": "SPACE", "enter": "ENTER", "backspace": "BACK", "tab": "TAB"}

_WIN_FONTS = r"C:\Windows\Fonts"
_FONT_CACHE: dict = {}
_FONT_PATH_CACHE: dict = {}
_GLYPH_CACHE: dict = {}
_GLYPH_NP_CACHE: dict = {}
_GLYPH_OK_CACHE: dict = {}
_MISSING_REF_CACHE: dict = {}
_DISPLAY_CACHE: dict = {}
_CHAR_KIND_CACHE: dict = {}
_BASE_CACHE: dict = {}
_RADIAL_CACHE: dict = {}
_PAPER_CACHE: dict = {}
_RAIN_COL_CACHE: dict = {}
_SCAN_CACHE: dict = {}

# 雨滴列使用的随机符号池（不含空格，避免空字形）
_RAIN_GLYPHS = "0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz<>[]{}()=+*#%&$@!?/|"


# ───────────────────────────── 基础工具 ─────────────────────────────

def _safe_size(width, height):
    """规范化画布尺寸；非法/非正尺寸回退 960x360。"""
    try:
        w = int(width)
        h = int(height)
    except (TypeError, ValueError):
        return 960, 360
    if w < 1 or h < 1 or w > 8192 or h > 8192:
        return 960, 360
    return w, h


def placeholder_frame(width: int = 960, height: int = 360) -> Image.Image:
    """深色底占位帧（绘制失败时兜底）。"""
    w, h = _safe_size(width, height)
    return Image.new("RGB", (w, h), _BG_PLACEHOLDER)


def _finite(v, default):
    try:
        f = float(v)
    except (TypeError, ValueError):
        return default
    if not math.isfinite(f):
        return default
    return f


def _as_int(v, default=0):
    try:
        if isinstance(v, bool):
            return int(v)
        f = float(v)
        if not math.isfinite(f):
            return default
        return int(f)
    except (TypeError, ValueError, OverflowError):
        return default


def _clamp_rgb(c):
    try:
        return (
            max(0, min(255, int(round(float(c[0]))))),
            max(0, min(255, int(round(float(c[1]))))),
            max(0, min(255, int(round(float(c[2]))))),
        )
    except Exception:
        return (255, 255, 255)


def _mix(c1, c2, t: float):
    t = max(0.0, min(1.0, float(t)))
    return (
        max(0, min(255, int(round(c1[0] + (c2[0] - c1[0]) * t)))),
        max(0, min(255, int(round(c1[1] + (c2[1] - c1[1]) * t)))),
        max(0, min(255, int(round(c1[2] + (c2[2] - c1[2]) * t)))),
    )


def _hex_rgb(value, fallback):
    if isinstance(value, (tuple, list)) and len(value) >= 3:
        try:
            return _clamp_rgb(value[:3])
        except Exception:
            return fallback
    if not isinstance(value, str):
        return fallback
    s = value.strip()
    if s.startswith("#"):
        s = s[1:]
    if len(s) == 3:
        s = "".join(ch * 2 for ch in s)
    if len(s) != 6:
        return fallback
    try:
        return (int(s[0:2], 16), int(s[2:4], 16), int(s[4:6], 16))
    except Exception:
        return fallback


def _lift(col, floor=96):
    """过暗的用户主题色向白色提亮，保证可读性。"""
    m = max(col)
    if m >= floor:
        return col
    t = min(0.75, (floor - m) / max(1.0, 255.0 - m))
    return _mix(col, (255, 255, 255), t)


def _theme(cfg):
    """主题色 (c1, c2) 两个 RGB tuple。

    R32：优先读取 cfg["typing_palette"] 查 TYPING_PALETTE_COLORS 预设主/辅色；
    未指定/非法时回退旧逻辑（默认主题色混入 audio_color/audio_color2），保持向后兼容。
    两种路径都经 _lift 保证亮度（过暗向白色提亮）。
    """
    c = cfg if isinstance(cfg, dict) else {}
    pal = c.get("typing_palette")
    pal = pal.strip().lower() if isinstance(pal, str) else ""
    pair = TYPING_PALETTE_COLORS.get(pal)
    if pair:
        c1 = _hex_rgb(pair[0], _DEF_C1)
        c2 = _hex_rgb(pair[1], _DEF_C2)
        return _lift(c1, 96), _lift(c2, 96)
    c1 = _hex_rgb(c.get("audio_color"), _DEF_C1)
    c2 = _hex_rgb(c.get("audio_color2"), _DEF_C2)
    c1 = _mix(_DEF_C1, c1, 0.45)
    c2 = _mix(_DEF_C2, c2, 0.45)
    return _lift(c1, 96), _lift(c2, 96)


def _style(cfg):
    c = cfg if isinstance(cfg, dict) else {}
    s = c.get("typing_style")
    s = s.strip().lower() if isinstance(s, str) else ""
    return s if s in TYPING_STYLES else "neon"


# ───────────────────────────── 字体 / 字形缓存 ─────────────────────────────

def _font_path(bold: bool, kind: str):
    key = (bool(bold), str(kind))
    if key in _FONT_PATH_CACHE:
        return _FONT_PATH_CACHE[key]
    if kind == "cjk":
        cands = [
            os.path.join(_WIN_FONTS, "msyhbd.ttc" if bold else "msyh.ttc"),
            os.path.join(_WIN_FONTS, "msyhbd.ttc"),
            os.path.join(_WIN_FONTS, "msyh.ttc"),
            os.path.join(_WIN_FONTS, "simhei.ttf"),
        ]
    elif kind == "sym":
        cands = [
            os.path.join(_WIN_FONTS, "seguisym.ttf"),
            os.path.join(_WIN_FONTS, "segoeuib.ttf"),
            os.path.join(_WIN_FONTS, "msyhbd.ttc"),
        ]
    else:
        cands = [
            os.path.join(_WIN_FONTS, "bahnschrift.ttf"),
            os.path.join(_WIN_FONTS, "consolab.ttf" if bold else "consola.ttf"),
            os.path.join(_WIN_FONTS, "segoeuib.ttf"),
            os.path.join(_WIN_FONTS, "segoeui.ttf"),
            os.path.join(_WIN_FONTS, "msyhbd.ttc"),
            os.path.join(_WIN_FONTS, "simhei.ttf"),
        ]
    found = None
    for p in cands:
        try:
            if os.path.isfile(p):
                found = p
                break
        except Exception:
            continue
    _FONT_PATH_CACHE[key] = found
    return found


def _font(size: int, bold: bool = False, kind: str = "main"):
    size = max(4, int(size))
    key = (size, bool(bold), str(kind))
    f = _FONT_CACHE.get(key)
    if f is not None:
        return f
    path = _font_path(bold, kind)
    f = None
    if path:
        try:
            f = ImageFont.truetype(path, size)
        except Exception:
            f = None
    if f is None:
        try:
            f = ImageFont.load_default(size=size)
        except Exception:
            try:
                f = ImageFont.load_default()
            except Exception:
                f = None
    if len(_FONT_CACHE) > 256:
        _FONT_CACHE.clear()
    _FONT_CACHE[key] = f
    return f


def _glyph_ok(ch: str, bold: bool = False, kind: str = "main") -> bool:
    """判断字体是否含该字形（与 .notdef 缺字方块对比；结果缓存）。"""
    if not ch:
        return False
    key = (ch, bool(bold), str(kind))
    v = _GLYPH_OK_CACHE.get(key)
    if v is not None:
        return v
    ok = False
    try:
        f = _font(32, bold, kind)
        if f is not None:
            a = Image.new("L", (64, 64), 0)
            ImageDraw.Draw(a).text((2, 2), ch, font=f, fill=255)
            ref_key = (bool(bold), str(kind))
            ref = _MISSING_REF_CACHE.get(ref_key)
            if ref is None:
                b = Image.new("L", (64, 64), 0)
                ImageDraw.Draw(b).text((2, 2), "\U0010FFFF", font=f, fill=255)
                ref = b.tobytes()
                _MISSING_REF_CACHE[ref_key] = ref
            ok = a.tobytes() != ref
    except Exception:
        ok = False
    if len(_GLYPH_OK_CACHE) > 512:
        _GLYPH_OK_CACHE.clear()
    _GLYPH_OK_CACHE[key] = ok
    return ok


def _char_kind(ch: str) -> str:
    v = _CHAR_KIND_CACHE.get(ch)
    if v is not None:
        return v
    if ch and ch.strip() and _glyph_ok(ch, False, "main"):
        v = "main"
    elif ch and _glyph_ok(ch, False, "cjk"):
        v = "cjk"
    elif ch and _glyph_ok(ch, False, "sym"):
        v = "sym"
    else:
        v = "main"
    if len(_CHAR_KIND_CACHE) > 256:
        _CHAR_KIND_CACHE.clear()
    _CHAR_KIND_CACHE[ch] = v
    return v


def _key_display(kind: str, ch: str):
    """把按键映射为 (显示文本, 字体类)；特殊键缺字形时回退 SPACE/ENTER/BACK/TAB。"""
    key = (str(kind), str(ch))
    cached = _DISPLAY_CACHE.get(key)
    if cached is not None:
        return cached
    if kind in _SPECIAL_SYMBOL:
        sym = _SPECIAL_SYMBOL[kind]
        if _glyph_ok(sym, True, "sym"):
            res = (sym, "sym")
        else:
            res = (_SPECIAL_FALLBACK[kind], "main")
    else:
        c = ch or ""
        if c.strip() == "":
            if _glyph_ok(_SPECIAL_SYMBOL["space"], True, "sym"):
                res = (_SPECIAL_SYMBOL["space"], "sym")
            else:
                res = ("SPACE", "main")
        elif _glyph_ok(c, True, "main"):
            res = (c, "main")
        elif _glyph_ok(c, True, "cjk"):
            res = (c, "cjk")
        elif _glyph_ok(c, True, "sym"):
            res = (c, "sym")
        else:
            res = ("?", "main")
    if len(_DISPLAY_CACHE) > 512:
        _DISPLAY_CACHE.clear()
    _DISPLAY_CACHE[key] = res
    return res


def _text_mask(text: str, size: int, bold: bool = False, kind: str = "main"):
    """渲染文本为 L 掩码（裁剪到墨水外接框），按 (text,size,bold,kind) 缓存。"""
    text = "" if text is None else str(text)
    size = max(4, int(size))
    key = (text, size, bool(bold), str(kind))
    m = _GLYPH_CACHE.get(key)
    if m is not None:
        return m
    if not text:
        m = Image.new("L", (1, 1), 0)
        _GLYPH_CACHE[key] = m
        return m
    try:
        f = _font(size, bold, kind)
        bb = f.getbbox(text)
        l, t, r, b = bb
        tw = max(1, int(r - l))
        th = max(1, int(b - t))
        pad = max(2, int(size * 0.12))
        img = Image.new("L", (tw + 2 * pad, th + 2 * pad), 0)
        ImageDraw.Draw(img).text((pad - l, pad - t), text, font=f, fill=255)
        ink = img.getbbox()
        m = img.crop(ink) if ink else Image.new("L", (1, 1), 0)
    except Exception:
        m = Image.new("L", (1, 1), 0)
    if len(_GLYPH_CACHE) > 512:
        _GLYPH_CACHE.clear()
    _GLYPH_CACHE[key] = m
    return m


def _fit_mask(text: str, size: int, kind: str, bold: bool, max_w: int):
    m = _text_mask(text, size, bold, kind)
    max_w = max(1, int(max_w))
    if m.width > max_w and m.width > 0:
        r = max_w / float(m.width)
        m = m.resize((max(1, int(m.width * r)), max(1, int(m.height * r))), Image.BILINEAR)
    return m


def _big_mask(text: str, target_h: int, kind: str = "main", bold: bool = True):
    """大字掩码：以 200px 基准渲染后缩放到目标墨水高度（尺寸动画不必重复栅格化）。

    R31c：首字符为小写字母时目标墨水高度乘以 _LOWER_BIG_RATIO（明显矮于大写）；
    大写、符号、特殊键、中文等保持原 target_h 不变。
    """
    base = _text_mask(text, 200, bold, kind)
    if base.height <= 0 or base.width <= 0:
        return base
    th = max(4, int(target_h))
    try:
        ch = ("" if text is None else str(text))[:1]
        if ch and ch.islower():
            th = max(4, int(round(th * _LOWER_BIG_RATIO)))
    except Exception:
        pass
    tw = max(1, int(round(base.width * th / float(base.height))))
    if base.height == th and base.width == tw:
        return base
    return base.resize((tw, th), Image.BILINEAR)


def _glyph_np(text: str, size: int, kind: str = "main", bold: bool = True):
    key = (text, int(size), bool(bold), str(kind))
    v = _GLYPH_NP_CACHE.get(key)
    if v is None:
        v = np.asarray(_text_mask(text, size, bold, kind), dtype=np.uint8)
        if len(_GLYPH_NP_CACHE) > 256:
            _GLYPH_NP_CACHE.clear()
        _GLYPH_NP_CACHE[key] = v
    return v


# ───────────────────────────── 合成 / 绘制辅助 ─────────────────────────────

def _paste_mask(canvas: Image.Image, mask: Image.Image, x, y, color, alpha: float = 1.0):
    if mask is None or alpha <= 0.004:
        return
    if mask.width < 1 or mask.height < 1:
        return
    try:
        a = max(0.0, min(1.0, float(alpha)))
        if a < 0.996:
            mask = mask.point([int(i * a) for i in range(256)])
        layer = Image.new("RGB", mask.size, _clamp_rgb(color))
        canvas.paste(layer, (int(round(x)), int(round(y))), mask)
    except Exception:
        pass


def _paste_gradient_mask(canvas: Image.Image, mask: Image.Image, x, y, cA, cB, alpha: float = 1.0):
    """用水平渐变（cA→cB）填充掩码并叠加到画布。"""
    if mask is None or alpha <= 0.004:
        return
    mw, mh = mask.size
    if mw < 1 or mh < 1:
        return
    try:
        if alpha < 0.996:
            mask = mask.point([int(i * alpha) for i in range(256)])
        xs = np.linspace(0.0, 1.0, mw, dtype=np.float32)[None, :, None]
        ca = np.array(_clamp_rgb(cA), dtype=np.float32)[None, None, :]
        cb = np.array(_clamp_rgb(cB), dtype=np.float32)[None, None, :]
        row = np.clip(ca + (cb - ca) * xs, 0, 255).astype(np.uint8)
        arr = np.repeat(row, mh, axis=0)
        layer = Image.fromarray(arr, "RGB")
        canvas.paste(layer, (int(round(x)), int(round(y))), mask)
    except Exception:
        _paste_mask(canvas, mask, x, y, cA, alpha)


def _soft_glow(canvas: Image.Image, mask: Image.Image, x, y, color, alpha: float,
               spread: int = 10, down: int = 4):
    """低分辨率模糊再放大得到柔光，避免全屏大高斯。"""
    if mask is None or alpha <= 0.004:
        return
    mw, mh = mask.size
    if mw < 2 or mh < 2:
        return
    try:
        d = max(2, int(down))
        sw = max(2, mw // d)
        sh = max(2, mh // d)
        small = mask.resize((sw, sh), Image.BILINEAR)
        p = max(1, int(spread) // d)
        pad = Image.new("L", (sw + 2 * p, sh + 2 * p), 0)
        pad.paste(small, (p, p))
        pad = pad.filter(ImageFilter.GaussianBlur(radius=max(1.0, p * 0.55)))
        big = pad.resize((mw + 2 * spread, mh + 2 * spread), Image.BILINEAR)
        _paste_mask(canvas, big, x - spread, y - spread, color, alpha)
    except Exception:
        pass


def _radial_mask(radius: int):
    r = int(max(4, min(420, radius)))
    m = _RADIAL_CACHE.get(r)
    if m is None:
        n = 64
        yy, xx = np.mgrid[0:n, 0:n].astype(np.float32)
        c = (n - 1) / 2.0
        d = np.sqrt((xx - c) ** 2 + (yy - c) ** 2) / max(1.0, c)
        v = np.clip(1.0 - d, 0.0, 1.0) ** 2
        base = Image.fromarray((v * 255.0).astype(np.uint8), "L")
        m = base.resize((2 * r, 2 * r), Image.BICUBIC)
        if len(_RADIAL_CACHE) > 24:
            _RADIAL_CACHE.clear()
        _RADIAL_CACHE[r] = m
    return m


def _radial_glow(canvas: Image.Image, cx, cy, radius, color, alpha: float):
    if alpha <= 0.004:
        return
    r = int(max(4, min(420, radius)))
    m = _radial_mask(r)
    _paste_mask(canvas, m, cx - r, cy - r, color, alpha)


def _base_canvas(w: int, h: int) -> Image.Image:
    """深色微渐变底 + 中心微光 + 点阵网格（缓存母版，返回副本）。"""
    key = (w, h)
    master = _BASE_CACHE.get(key)
    if master is None:
        ys = np.linspace(0.0, 1.0, h, dtype=np.float32)[:, None, None]
        top = np.array(_BG_TOP, dtype=np.float32)
        bot = np.array(_BG_BOTTOM, dtype=np.float32)
        arr = np.broadcast_to(top + (bot - top) * ys, (h, w, 3)).astype(np.float32).copy()
        yy, xx = np.mgrid[0:h, 0:w].astype(np.float32)
        dx = (xx - w * 0.5) / max(1.0, w * 0.5)
        dy = (yy - h * 0.5) / max(1.0, h * 0.5)
        r = np.sqrt(dx * dx + dy * dy)
        lift = np.clip(1.0 - r, 0.0, 1.0)[..., None]
        arr += lift * np.array([7.0, 10.0, 18.0], dtype=np.float32) * 0.35
        grid = ((xx.astype(np.int32) % 32 == 0) | (yy.astype(np.int32) % 32 == 0)).astype(np.float32)[..., None]
        arr += grid * np.array([4.0, 6.0, 10.0], dtype=np.float32) * 0.22
        arr = np.clip(arr, 0, 255).astype(np.uint8)
        master = Image.fromarray(arr, "RGB")
        if len(_BASE_CACHE) > 8:
            _BASE_CACHE.clear()
        _BASE_CACHE[key] = master
    return master.copy()


def _scanline_mask(w: int, h: int):
    key = (w, h)
    m = _SCAN_CACHE.get(key)
    if m is None:
        arr = np.zeros((h, w), dtype=np.uint8)
        arr[0::3, :] = 255
        m = Image.fromarray(arr, "L")
        if len(_SCAN_CACHE) > 8:
            _SCAN_CACHE.clear()
        _SCAN_CACHE[key] = m
    return m


# ───────────────────────────── 动画时间线 ─────────────────────────────

def _env(age: float) -> float:
    """按键动画包络：0→1 高潮(≤0.25s) → 衰减(≤1.2s) → 淡出(≤2.0s) → 0。"""
    a = float(age)
    if a < 0.0:
        a = 0.0
    if a >= _T_END:
        return 0.0
    if a <= _T_CLIMAX:
        return 1.0
    if a <= _T_DECAY:
        u = (a - _T_CLIMAX) / (_T_DECAY - _T_CLIMAX)
        return 1.0 - 0.55 * u
    u = (a - _T_DECAY) / (_T_END - _T_DECAY)
    return 0.45 * (1.0 - u) * (1.0 - u)


def _bounce_scale(age: float, amp: float = 0.15) -> float:
    """按下弹性回弹：1+amp → 1（0.9s 后精确为 1.0，保证静止收敛）。"""
    a = float(age)
    if a < 0.0:
        a = 0.0
    if a >= 0.9:
        return 1.0
    return 1.0 + float(amp) * math.exp(-a * 7.0) * math.cos(a * 18.0)


def _rng(seed) -> random.Random:
    return random.Random(int(seed) & 0x7FFFFFFF)


def _seed_of(k: dict) -> int:
    ch = k.get("raw_ch") or k.get("ch") or ""
    cv = ord(ch[0]) if ch else 0
    kind_code = {"char": 1, "space": 2, "enter": 3, "backspace": 4, "tab": 5}.get(k.get("kind"), 9)
    t_ms = int(round(float(k.get("t") or 0.0) * 1000.0))
    return (t_ms * 7919 + cv * 131 + int(k.get("vk") or 0) * 17 + kind_code * 53) & 0x7FFFFFFF


# ───────────────────────────── state 解析（脏数据容错） ─────────────────────────────

def _parse_state(state) -> dict:
    s = state if isinstance(state, dict) else {}
    now = _finite(s.get("now"), None)
    last_t = _finite(s.get("last_t"), None)

    keys = []
    raw_keys = s.get("keys")
    if isinstance(raw_keys, (list, tuple)):
        for item in list(raw_keys)[-32:]:
            if not isinstance(item, dict):
                continue
            kind = item.get("kind")
            kind = kind.strip().lower() if isinstance(kind, str) else "char"
            if kind not in _KINDS:
                kind = "char"
            ch = item.get("ch")
            ch = ch if isinstance(ch, str) else ""
            raw_ch = ch
            if not ch:
                if kind in _SPECIAL_SYMBOL:
                    ch = _SPECIAL_SYMBOL[kind]
                else:
                    continue
            t = _finite(item.get("t"), None)
            if t is None:
                t = last_t if last_t is not None else (now if now is not None else 0.0)
            vk = _as_int(item.get("vk"), 0)
            text, fkind = _key_display(kind, ch)
            k = {
                "ch": ch,
                "raw_ch": raw_ch,
                "kind": kind,
                "t": t,
                "vk": vk,
                "text": text,
                "fkind": fkind,
            }
            k["seed"] = _seed_of(k)
            keys.append(k)

    try:
        keys.sort(key=lambda kk: kk["t"])
    except Exception:
        pass

    if last_t is None and keys:
        last_t = keys[-1]["t"]
    if now is None:
        now = last_t if last_t is not None else 0.0

    last_ch = s.get("last_ch")
    last_ch = last_ch if isinstance(last_ch, str) else ""

    act_raw = (now - last_t) if last_t is not None else _T_END
    if not math.isfinite(act_raw):
        act_raw = _T_END
    if act_raw < 0.0:
        act_raw = 0.0
    activity = min(_T_END, act_raw)

    for k in keys:
        raw = now - k["t"]
        if not math.isfinite(raw):
            raw = _T_END
        if raw < 0.0:
            raw = 0.0
        k["age_raw"] = raw
        k["age"] = min(_T_END, raw)
        k["active"] = raw < _T_END
        k["env"] = _env(raw)

    count = max(0, _as_int(s.get("count"), len(keys)))
    cpm = _finite(s.get("cpm"), 0.0)
    wpm = _finite(s.get("wpm"), 0.0)
    burst = max(0, min(999, _as_int(s.get("burst"), 0)))
    available = bool(s.get("available", True))

    idle = len(keys) == 0
    return {
        "idle": idle,
        "available": available,
        "keys": keys,
        "count": count,
        "cpm": max(0.0, min(9999.0, cpm)),
        "wpm": max(0.0, min(9999.0, wpm)),
        "last_ch": last_ch,
        "last_t": last_t,
        "burst": burst,
        "now": now,
        "activity": activity,
        "dynamic": (not idle) and act_raw < _T_END,
    }


# ───────────────────────────── 公共 HUD / 文本流 / 待机态 ─────────────────────────────

def _anchor_off(anchor: str, mw: int, mh: int):
    ax = anchor[0] if anchor else "l"
    ay = anchor[1] if len(anchor) > 1 else "t"
    dx = 0 if ax == "l" else (-mw // 2 if ax == "m" else -mw)
    dy = 0 if ay == "t" else (-mh // 2 if ay == "m" else -mh)
    return dx, dy


def _draw_text(canvas, text, x, y, size, color, alpha=1.0, bold=False,
               kind="cjk", anchor="lt"):
    try:
        m = _text_mask(text, size, bold, kind)
    except Exception:
        return 0, 0
    dx, dy = _anchor_off(anchor, m.width, m.height)
    _paste_mask(canvas, m, x + dx, y + dy, color, alpha)
    return m.width, m.height


def _hud_text(st: dict) -> str:
    return "CPM %d · 连击 %d · 共 %d 键" % (
        int(round(st.get("cpm", 0.0))), int(st.get("burst", 0)), int(st.get("count", 0)))


def _draw_hud(canvas, st, x, y, theme, anchor="lt", color=None, size=None,
              alpha=1.0, backdrop=False):
    w, h = canvas.size
    try:
        txt = _hud_text(st)
        if size is None:
            size = max(12, int(h * 0.044))
        col = color if color is not None else _mix(theme[0], (255, 255, 255), 0.45)
        m = _text_mask(txt, size, False, "cjk")
        dx, dy = _anchor_off(anchor, m.width, m.height)
        px, py = x + dx, y + dy
        if backdrop:
            try:
                draw = ImageDraw.Draw(canvas, "RGBA")
                draw.rounded_rectangle(
                    [px - 9, py - 5, px + m.width + 9, py + m.height + 5],
                    radius=8, fill=(4, 6, 12, int(155 * alpha)))
            except Exception:
                pass
        _paste_mask(canvas, m, px, py, col, alpha)
    except Exception:
        pass


def _draw_speed_bar(canvas, st, x, y, width, theme, alpha=1.0, height=6):
    try:
        width = max(8, int(width))
        height = max(3, int(height))
        draw = ImageDraw.Draw(canvas, "RGBA")
        draw.rounded_rectangle([x, y, x + width, y + height], radius=height // 2,
                               fill=(255, 255, 255, int(28 * alpha)))
        frac = max(0.0, min(1.0, float(st.get("cpm", 0.0)) / 600.0))
        if frac > 0.01:
            fw = max(4, int(width * frac))
            segs = 6
            for i in range(segs):
                x0 = x + int(fw * i / segs)
                x1 = x + int(fw * (i + 1) / segs)
                if x1 <= x0:
                    continue
                col = _mix(theme[0], theme[1], i / float(segs - 1))
                draw.rectangle([x0, y, x1 - 1, y + height],
                               fill=(col[0], col[1], col[2], int(238 * alpha)))
    except Exception:
        pass


def _draw_stream(canvas, st, x, y_center, max_n, size, theme, anchor="m",
                 min_alpha=0.20, flash=True, jitter=0.0, jitter_rng=None):
    """最近按键流（旧→新，越旧越小/越淡；新键上滑+白闪入场）。返回末端 x。"""
    keys = st.get("keys") or []
    if not keys:
        return x
    keys = keys[-int(max_n):]
    n = len(keys)
    items = []
    total = 0.0
    gap_base = max(3, int(size * 0.30))
    for i, k in enumerate(keys):
        pos = n - 1 - i
        sz = max(10, int(size * (1.0 if pos == 0 else max(0.62, 1.0 - pos * 0.028))))
        m = _fit_mask(k["text"], sz, k["fkind"], True, int(size * 2.4))
        gap = gap_base
        items.append((k, pos, m, gap))
        total += m.width + gap
    if items:
        total -= items[-1][3]
    x0 = (x - total / 2.0) if anchor == "m" else float(x)
    cx = x0
    for k, pos, m, gap in items:
        rec = max(0.0, 1.0 - pos * 0.055)
        a = max(min_alpha, min(1.0, 0.35 + 0.65 * rec))
        col = _mix(theme[0], theme[1], pos / float(max(1, n - 1)))
        col = _mix(col, (255, 255, 255), 0.35 if pos == 0 else 0.12)
        dx = 0.0
        dy = 0.0
        if jitter and jitter_rng is not None and pos < 6:
            dx = jitter_rng.uniform(-1.0, 1.0) * float(jitter) * (1.0 if pos < 4 else 0.4)
        if flash and k.get("active") and k.get("age", 9.0) < 0.30:
            u = 1.0 - k["age"] / 0.30
            dy = -size * 0.55 * u * u
            a = min(1.0, a + 0.45 * u)
            col = _mix(col, (255, 255, 255), 0.75 * u)
        _paste_mask(canvas, m, cx + dx, y_center - m.height / 2.0 + dy, col, a)
        cx += m.width + gap
    return cx


def _draw_idle(canvas, tag, theme):
    """待机态：静态呼吸光晕 + “开始打字…” + 淡出鬼影键位（不依赖时间，静止可降帧）。"""
    try:
        w, h = canvas.size
        c1, c2 = theme
        draw = ImageDraw.Draw(canvas, "RGBA")
        cx, cy = w * 0.5, h * 0.42
        _radial_glow(canvas, int(cx), int(cy), int(h * 0.62), c1, 0.16)
        _radial_glow(canvas, int(cx), int(cy), int(h * 0.36), c2, 0.12)
        for rr, aa in ((int(h * 0.34), 0.20), (int(h * 0.24), 0.28)):
            try:
                draw.ellipse([cx - rr, cy - rr * 0.62, cx + rr, cy + rr * 0.62],
                             outline=(c1[0], c1[1], c1[2], int(255 * aa)), width=2)
            except Exception:
                pass
        _draw_text(canvas, "开始打字…", cx, cy - 6, max(20, int(h * 0.14)),
                   _mix(c1, (255, 255, 255), 0.72), 0.95, True, "cjk", anchor="mm")
        _draw_text(canvas, "TYPING DASHBOARD · %s" % tag, cx, cy + int(h * 0.12),
                   max(10, int(h * 0.036)), _mix(c2, (255, 255, 255), 0.35),
                   0.85, False, "main", anchor="mm")
        _draw_text(canvas, "a s d f j k l ; ␣ ↵ ⌫ ⇥", cx, h - int(h * 0.10),
                   max(10, int(h * 0.044)), _mix(c1, (255, 255, 255), 0.15),
                   0.20, False, "sym", anchor="mm")
    except Exception:
        pass
    return canvas


# ───────────────────────────── 样式 1：neon 霓虹按键 ─────────────────────────────

def _render_neon(w, h, st, theme, t):
    c1, c2 = theme
    img = _base_canvas(w, h)
    draw = ImageDraw.Draw(img, "RGBA")
    if st["idle"]:
        return _draw_idle(img, "NEON", theme)

    last = st["keys"][-1]
    age = last["age"]
    env = last["env"]
    active = last["active"]
    cx, cy = int(w * 0.5), int(h * 0.45)

    # 背景光晕（静态基底 + 按键时增强）
    _radial_glow(img, cx, cy, int(h * 0.62), c1, 0.16 + 0.22 * env)

    # 大字符：弹性放大 1.15→1.0 + 多层柔光
    scale = _bounce_scale(age, 0.15) if active else 1.0
    gh = max(10, int(h * 0.50 * scale))
    mask = _big_mask(last["text"], gh, last["fkind"], True)
    maxw = int(w * 0.60)
    if mask.width > maxw and mask.width > 0:
        r = maxw / float(mask.width)
        mask = mask.resize((max(1, int(mask.width * r)), max(1, int(mask.height * r))), Image.BILINEAR)
    mx = int(cx - mask.width / 2.0)
    my = int(cy - mask.height / 2.0)

    base_glow = 0.42 + 0.50 * env
    _soft_glow(img, mask, mx, my, _mix(c1, c2, 0.20), base_glow,
               spread=max(8, int(gh * 0.12)))
    if env > 0.02:
        _soft_glow(img, mask, mx, my, c2, 0.36 * env, spread=max(4, int(gh * 0.06)))
    _paste_gradient_mask(img, mask, mx, my, _mix(c1, (255, 255, 255), 0.62),
                         _mix(c2, (255, 255, 255), 0.28), 0.98)
    if active and age < 0.16:
        _paste_mask(img, mask, mx, my, (255, 255, 255), 0.80 * (1.0 - age / 0.16))

    # 按下外扩光环
    if active and age < 0.55:
        u = age / 0.55
        rr = int(h * 0.17 + h * 0.22 * u)
        try:
            draw.ellipse([cx - rr, cy - rr, cx + rr, cy + rr],
                         outline=(c1[0], c1[1], c1[2], int(130 * (1.0 - u) ** 2)), width=2)
        except Exception:
            pass

    # HUD + 速度条（左上）
    _draw_hud(img, st, 20, 14, theme, anchor="lt")
    _draw_speed_bar(img, st, 22, 48, 170, theme, alpha=0.95, height=6)

    # 底部发光键帽流（最近 12 个键）
    keys = st["keys"][-12:]
    n = len(keys)
    cap = 42
    gap = 6
    step = cap + gap
    total = n * step - gap
    x0 = int((w - total) / 2.0)
    y0 = int(h - 22 - cap)
    for i, k in enumerate(keys):
        pos = n - 1 - i
        x = x0 + i * step
        y = y0
        rec = max(0.0, 1.0 - pos * 0.065)
        a = 0.32 + 0.68 * rec
        if k["active"] and k["age"] < 0.32:
            u = 1.0 - k["age"] / 0.32
            y += int(15 * u * u)
            a = max(a, 0.45 + 0.55 * u)
        col = _mix(c1, c2, pos / float(max(1, n - 1)))
        if pos == 0 and k["active"]:
            g = _env(k["age"]) * 0.55
            if g > 0.02:
                try:
                    draw.rounded_rectangle([x - 3, y - 3, x + cap + 3, y + cap + 3], radius=12,
                                           outline=(c1[0], c1[1], c1[2], int(255 * g)), width=3)
                except Exception:
                    pass
        try:
            draw.rounded_rectangle([x, y, x + cap, y + cap], radius=9,
                                   fill=(14, 20, 34, int(235 * a)),
                                   outline=(col[0], col[1], col[2], int(230 * a)), width=2)
        except Exception:
            pass
        m = _fit_mask(k["text"], 20, k["fkind"], True, cap - 12)
        _paste_mask(img, m, x + (cap - m.width) // 2, y + (cap - m.height) // 2,
                    _mix(col, (255, 255, 255), 0.30), 0.50 + 0.50 * a)
        if k["active"] and k["age"] < 0.22:
            u = 1.0 - k["age"] / 0.22
            try:
                draw.rounded_rectangle([x, y, x + cap, y + cap], radius=9,
                                       fill=(255, 255, 255, int(105 * u)))
            except Exception:
                pass
    return img


# ───────────────────────────── 样式 2：rain 字符雨 ─────────────────────────────

def _rain_strip(seed, cw, h, c1, c2, char_size):
    """生成一列 2h 高的 RGBA 字符雨纹理：返回 (rgb_img, alpha_img)，缓存复用。"""
    key = (int(seed), int(cw), int(h), tuple(c1), tuple(c2), int(char_size))
    hit = _RAIN_COL_CACHE.get(key)
    if hit is not None:
        return hit
    h2 = h * 2
    rgb = np.zeros((h2, cw, 3), dtype=np.uint8)
    alpha = np.zeros((h2, cw), dtype=np.uint8)
    rng = _rng(seed)
    step = max(char_size + 4, int(char_size * 1.24))
    y = rng.randint(0, step)
    n_glyph = len(_RAIN_GLYPHS)
    while y < h2 - char_size:
        if rng.random() < 0.84:
            ch = _RAIN_GLYPHS[rng.randrange(n_glyph)]
            gm = _glyph_np(ch, char_size, "main", True)
            gh, gw = gm.shape[0], gm.shape[1]
            if gh > 0 and gw > 0 and gh <= h2:
                gx = max(0, (cw - gw) // 2)
                gy = min(h2 - gh, max(0, int(y)))
                b = rng.uniform(0.35, 1.0)
                base = c1 if b >= 0.58 else c2
                col = np.clip(np.array(base, dtype=np.float32) * b, 0, 255).astype(np.uint8)
                reg = gm.astype(np.uint16)
                a = np.clip(reg * (0.65 + 0.35 * b), 0, 255).astype(np.uint8)
                sub_rgb = rgb[gy:gy + gh, gx:gx + gw]
                sub_a = alpha[gy:gy + gh, gx:gx + gw]
                sel = gm > 0
                if sel.any():
                    sub_rgb[sel] = col
                    sub_a[sel] = np.maximum(sub_a[sel], a[sel])
        y += step + rng.randint(0, max(2, step // 2))
    res = (Image.fromarray(rgb, "RGB"), Image.fromarray(alpha, "L"))
    if len(_RAIN_COL_CACHE) > 128:
        _RAIN_COL_CACHE.clear()
    _RAIN_COL_CACHE[key] = res
    return res


def _render_rain(w, h, st, theme, t):
    c1, c2 = theme
    img = _base_canvas(w, h)
    draw = ImageDraw.Draw(img, "RGBA")
    if st["idle"]:
        return _draw_idle(img, "RAIN", theme)

    ncols = max(8, w // 22)
    cw = max(12, w // ncols)
    x_left = (w - ncols * cw) // 2
    char_size = max(14, int(h * 0.05))
    a = st["activity"]  # 0..2 冻结值（>=2s 后恒定，画面静止）

    # 雨列纹理：按 action 时间下落，2s 后冻结
    for j in range(ncols):
        seed = 1000 + j * 97
        rgb, am = _rain_strip(seed, cw, h, c1, c2, char_size)
        speed = 150 + (j * 37 % 130)
        phase = (j * 53) % max(1, h)
        off = int((phase + a * speed) % max(1, h))
        try:
            img.paste(rgb.crop((0, off, cw, off + h)), (x_left + j * cw, 0),
                      am.crop((0, off, cw, off + h)))
        except Exception:
            pass

    # 历史按键高亮（落到各自雨列头部）
    keys = st["keys"][-18:]
    nk = len(keys)
    for i, k in enumerate(keys):
        pos = nk - 1 - i
        raw = k["raw_ch"] or k["ch"] or "?"
        j = (k["vk"] * 31 + ord(raw[0]) + i * 7) % ncols
        speed = 150 + (j * 37 % 130)
        phase = (j * 53) % max(1, h)
        y = int((phase + a * speed) % max(1, h))
        y = max(0, min(h - char_size - 4, y))
        x = x_left + j * cw
        size_k = char_size + (4 if pos == 0 else 0)
        m = _fit_mask(k["text"], size_k, k["fkind"], True, cw - 2)
        alpha = 0.42 + 0.50 * max(0.0, 1.0 - pos * 0.06)
        col = _mix(c1, (255, 255, 255), 0.55 if pos == 0 else 0.15)
        if pos == 0 and k["active"] and k["age"] < 0.30:
            u = 1.0 - k["age"] / 0.30
            _soft_glow(img, m, x + (cw - m.width) // 2, y, c1, 0.75 * u, spread=8, down=2)
            alpha = min(1.0, alpha + 0.35 * u)
            col = (255, 255, 255)
        _paste_mask(img, m, x + (cw - m.width) // 2, y, col, alpha)
        try:
            draw.rectangle([x + cw // 2 - 1, y + m.height, x + cw // 2 + 1, y + m.height + 3],
                           fill=(c1[0], c1[1], c1[2], int(200 * alpha)))
        except Exception:
            pass

    # 中央/上部大字符：高亮 + 闪烁
    last = st["keys"][-1]
    age = last["age"]
    env = last["env"]
    cx, cy = int(w * 0.5), int(h * 0.40)
    scale = 1.0 + 0.06 * env if last["active"] else 1.0
    flick = 1.0
    if last["active"] and age < 0.8:
        flick = 0.78 + 0.22 * (0.5 + 0.5 * math.cos(age * 46.0))
    gh = max(10, int(h * 0.44 * scale))
    mask = _big_mask(last["text"], gh, last["fkind"], True)
    maxw = int(w * 0.36)
    if mask.width > maxw and mask.width > 0:
        r = maxw / float(mask.width)
        mask = mask.resize((max(1, int(mask.width * r)), max(1, int(mask.height * r))), Image.BILINEAR)
    mx = int(cx - mask.width / 2.0)
    my = int(cy - mask.height / 2.0)
    _radial_glow(img, cx, cy, int(h * 0.30), _mix(c1, c2, 0.10), 0.22 + 0.16 * env)
    _soft_glow(img, mask, mx, my, c1, 0.55 * flick, spread=max(6, int(gh * 0.10)))
    _paste_gradient_mask(img, mask, mx, my, _mix(c1, (255, 255, 255), 0.75),
                         _mix(c2, (255, 255, 255), 0.50), 0.92 * flick)

    # HUD 角落（右上，带底衬）
    _draw_hud(img, st, w - 16, 12, theme, anchor="rt", backdrop=True)
    return img


# ───────────────────────────── 样式 3：particle 粒子爆裂 ─────────────────────────────

def _render_particle(w, h, st, theme, t):
    c1, c2 = theme
    img = _base_canvas(w, h)
    draw = ImageDraw.Draw(img, "RGBA")
    if st["idle"]:
        return _draw_idle(img, "PARTICLE", theme)

    cx, cy = w * 0.5, h * 0.42
    _radial_glow(img, int(cx), int(cy), int(h * 0.50), c1, 0.14)
    burst = st["burst"]
    last_key = st["keys"][-1]

    # 最近 6 键的粒子（确定性伪随机：按 键时间戳+字符 播种，不随帧跳变）
    for k in st["keys"][-6:]:
        if not k["active"]:
            continue
        age = k["age"]
        env = k["env"]
        if env <= 0.004:
            continue
        is_last = (k is last_key)
        n = 20 + (min(18, int(burst * 1.5)) if is_last else 0)
        rng = _rng(k["seed"])
        ox = cx + rng.uniform(-14.0, 14.0)
        oy = cy + rng.uniform(-14.0, 14.0)
        power = (1.0 + min(10, burst) * 0.025) if is_last else 1.0
        drag = 2.6
        tt = (1.0 - math.exp(-drag * age)) / drag
        age2 = max(0.0, age - 0.045)
        tt2 = (1.0 - math.exp(-drag * age2)) / drag
        for _p in range(n):
            ang = rng.uniform(0.0, math.tau)
            spd = rng.uniform(80.0, 420.0) * power
            life = rng.uniform(0.9, 2.0)
            size = rng.uniform(1.6, 3.8)
            pick = rng.random()
            if pick < 0.40:
                col = c1
            elif pick < 0.75:
                col = c2
            elif pick < 0.90:
                col = _mix(c1, (255, 255, 255), 0.45)
            else:
                col = _mix(c2, (255, 255, 255), 0.35)
            if age >= life:
                continue
            vx = math.cos(ang) * spd
            vy = math.sin(ang) * spd - 30.0
            x = ox + vx * tt
            y = oy + vy * tt + 120.0 * age * age
            x2 = ox + vx * tt2
            y2 = oy + vy * tt2 + 120.0 * age2 * age2
            a = (1.0 - age / life) ** 1.6 * (0.55 + 0.45 * env)
            if a <= 0.02:
                continue
            aa = int(255 * min(1.0, a))
            try:
                draw.line([x2, y2, x, y], fill=(col[0], col[1], col[2], aa), width=2)
                r = max(0.8, size * (1.0 - 0.4 * age / life))
                draw.ellipse([x - r, y - r, x + r, y + r],
                             fill=(col[0], col[1], col[2], min(255, aa + 30)))
            except Exception:
                pass

    # 历史字符残影（围绕中心的静态分布）
    old = st["keys"][-9:-1]
    for i, k in enumerate(old):
        rng = _rng(k["seed"] ^ 0x5BD1E995)
        ang = rng.uniform(0.0, math.tau)
        rad = rng.uniform(120.0, 190.0)
        ax = int(cx + math.cos(ang) * rad)
        ay = int(cy + math.sin(ang) * rad * 0.55)
        m = _fit_mask(k["text"], 34, k["fkind"], True, 60)
        a = 0.16 + 0.10 * (i / float(max(1, len(old))))
        _paste_mask(img, m, ax - m.width // 2, ay - m.height // 2,
                    _mix(c1, c2, 0.40), a)

    # 大字符：短暂放大出现并保留静态基态
    last = last_key
    age = last["age"]
    env = last["env"]
    scale = 1.0 + 0.28 * env if last["active"] else 1.0
    gh = max(10, int(h * 0.40 * scale))
    mask = _big_mask(last["text"], gh, last["fkind"], True)
    maxw = int(w * 0.34)
    if mask.width > maxw and mask.width > 0:
        r = maxw / float(mask.width)
        mask = mask.resize((max(1, int(mask.width * r)), max(1, int(mask.height * r))), Image.BILINEAR)
    mx = int(cx - mask.width / 2.0)
    my = int(cy - mask.height / 2.0)
    _soft_glow(img, mask, mx, my, _mix(c1, c2, 0.25), 0.40 + 0.45 * env,
               spread=max(8, int(gh * 0.12)))
    _paste_gradient_mask(img, mask, mx, my, _mix(c1, (255, 255, 255), 0.65),
                         _mix(c2, (255, 255, 255), 0.30), 0.96)
    if last["active"] and age < 0.20:
        _paste_mask(img, mask, mx, my, (255, 255, 255), 0.70 * (1.0 - age / 0.20))

    # 底部按键流 + 左上 HUD
    _draw_stream(img, st, w // 2, h - 26, 18, 20, theme, anchor="m")
    _draw_hud(img, st, 18, 12, theme, anchor="lt")
    _draw_speed_bar(img, st, 20, 46, 150, theme, alpha=0.9, height=5)
    return img


# ───────────────────────────── 样式 4：ribbon 打字机纸带 ─────────────────────────────

def _paper_master(tw, th, theme):
    """纸带母版（纸纹/横线/红边/链孔），缓存复用。"""
    key = (int(tw), int(th), tuple(theme[0]), tuple(theme[1]))
    m = _PAPER_CACHE.get(key)
    if m is not None:
        return m
    arr = np.zeros((th, tw, 3), dtype=np.float32)
    top = np.array([240, 231, 212], dtype=np.float32)
    bot = np.array([224, 211, 186], dtype=np.float32)
    ys = np.linspace(0.0, 1.0, th, dtype=np.float32)[:, None, None]
    arr[:] = top + (bot - top) * ys
    try:
        rs = np.random.RandomState(20261224)
        arr += rs.randint(-7, 8, size=(th, tw, 1)).astype(np.float32)
    except Exception:
        pass
    arr = np.clip(arr, 0, 255).astype(np.uint8)
    im = Image.fromarray(arr, "RGB")
    d = ImageDraw.Draw(im, "RGBA")
    try:
        for ly in range(44, th - 16, 45):
            d.line([(18, ly), (tw - 18, ly)], fill=(120, 100, 80, 55), width=1)
        d.line([(60, 8), (60, th - 8)], fill=(210, 90, 90, 80), width=2)
        for hy in range(16, th - 14, 34):
            for hx in (14, tw - 24):
                d.ellipse([hx, hy, hx + 10, hy + 10], fill=(30, 26, 22, 150))
                d.ellipse([hx + 2, hy + 2, hx + 8, hy + 8], fill=(242, 234, 216, 185))
        d.rectangle([0, 0, tw - 1, th - 1], outline=(60, 46, 30, 150), width=2)
    except Exception:
        pass
    if len(_PAPER_CACHE) > 8:
        _PAPER_CACHE.clear()
    _PAPER_CACHE[key] = im
    return im


def _render_ribbon(w, h, st, theme, t):
    c1, c2 = theme
    img = _base_canvas(w, h)
    draw = ImageDraw.Draw(img, "RGBA")
    if st["idle"]:
        return _draw_idle(img, "RIBBON", theme)

    # 纸带区域
    px0 = max(16, int(w * 0.235))
    py0 = int(h * 0.18)
    pw = max(60, w - px0 - 18)
    ph = int(h * 0.62)
    try:
        img.paste(_paper_master(pw, ph, theme), (px0, py0))
    except Exception:
        pass
    ink = _mix(c2, (20, 15, 14), 0.62)
    ink2 = _mix(c1, (20, 15, 14), 0.66)

    # 处理按键序列：字符/空格/Tab 追加，退格弹出，回车换行
    buf = []
    for k in st["keys"]:
        kind = k["kind"]
        if kind == "backspace":
            if buf:
                buf.pop()
        elif kind == "enter":
            buf.append("\n")
        elif kind == "tab":
            buf.extend([" ", " ", " "])
        elif kind == "space":
            buf.append(" ")
        else:
            for ch in (k["raw_ch"] or ""):
                buf.append(ch)

    size = max(14, int(h * 0.078))
    line_h = int(size * 1.55)
    text_x = px0 + int(pw * 0.10)
    max_w = max(40, pw - int(pw * 0.15))

    lines = [[]]
    cur_w = 0.0
    for item in buf:
        if item == "\n":
            lines.append([])
            cur_w = 0.0
            continue
        fk = _char_kind(item)
        try:
            f = _font(size, False, fk)
        except Exception:
            f = None
        if item == " ":
            try:
                adv = float(f.getlength(" ")) if f is not None else size * 0.42
            except Exception:
                adv = size * 0.42
            if cur_w + adv > max_w and lines[-1]:
                lines.append([])
                cur_w = 0.0
            lines[-1].append((" ", adv, None, 0.0))
            cur_w += adv
            continue
        try:
            bb = f.getbbox(item) if f is not None else (0, 0, size, size)
            adv = float(f.getlength(item)) + 1.0 if f is not None else float(size) * 0.6
        except Exception:
            bb = (0, 0, size, size)
            adv = float(size) * 0.6
        m = _text_mask(item, size, False, fk)
        if cur_w + adv > max_w and lines[-1]:
            lines.append([])
            cur_w = 0.0
        lines[-1].append((item, adv, m, float(bb[1])))
        cur_w += adv

    vis = lines[-3:]
    last = st["keys"][-1]
    age = last["age"]
    env = last["env"]
    active = last["active"]

    # 回车换行时纸带轻微上滚
    slide = 0
    if active and last["kind"] == "enter" and age < 0.28:
        u = 1.0 - age / 0.28
        slide = int(-line_h * 0.55 * u * u)
    base_y = py0 + int(ph * 0.16) + slide

    # R32：中央大号字符统一水平居中（原左侧印章），作为纸带上的水印先绘制，
    # 输入文本随后叠加其上保证可读；按下时放大 + 轻微旋转回正
    scx = int(w * 0.5)
    scy = int(h * 0.46)
    gh = max(10, int(h * 0.36))
    if active and age < 0.42:
        gh = max(10, int(gh * _bounce_scale(age, 0.18)))
    stamp = _big_mask(last["text"], gh, last["fkind"], True)
    maxw = max(60, int(w * 0.26))
    if stamp.width > maxw and stamp.width > 0:
        r = maxw / float(stamp.width)
        stamp = stamp.resize((max(1, int(stamp.width * r)), max(1, int(stamp.height * r))), Image.BILINEAR)
    if active and age < 0.42:
        try:
            ang = -9.0 * (1.0 - age / 0.42)
            stamp = stamp.rotate(ang, resample=Image.BILINEAR, expand=True)
        except Exception:
            pass
    smx = int(scx - stamp.width / 2.0)
    smy = int(scy - stamp.height / 2.0)
    _soft_glow(img, stamp, smx, smy, _mix(c1, c2, 0.30), 0.35 + 0.35 * env,
               spread=max(8, int(gh * 0.12)))
    _paste_gradient_mask(img, stamp, smx, smy, _mix(c1, (255, 255, 255), 0.58),
                         _mix(c2, (255, 255, 255), 0.42), 0.96)

    total_chars = 0
    for line in vis:
        for e in line:
            if e[2] is not None:
                total_chars += 1
    seen = 0
    cursor_x = text_x
    cursor_y = base_y
    last_line_i = len(vis) - 1
    for li, line in enumerate(vis):
        ly = base_y + li * line_h
        x = text_x
        for item, adv, m, top_off in line:
            if m is not None:
                seen += 1
                a = 0.70 + 0.30 * (seen / float(max(1, total_chars)))
                _paste_mask(img, m, int(x), int(ly + top_off), ink, min(1.0, max(0.60, a)))
            x += adv
            cursor_x = x
            cursor_y = ly
        if li == last_line_i:
            cursor_x = x
            cursor_y = ly

    # 字车/光标（新键入时轻微滑入）
    cx_draw = cursor_x
    if active and age < 0.22:
        u = 1.0 - age / 0.22
        cx_draw += int(12 * u * u)
    try:
        draw.line([(int(cx_draw), int(cursor_y + 2)), (int(cx_draw), int(cursor_y + line_h - 4))],
                  fill=(ink[0], ink[1], ink[2], 215), width=2)
        draw.rounded_rectangle([int(cx_draw) - 11, py0 - 7, int(cx_draw) + 11, py0 + 4],
                               radius=3, fill=(c2[0], c2[1], c2[2], 220))
        draw.line([(int(cx_draw), py0 + 4), (int(cx_draw), py0 + 14)],
                  fill=(c2[0], c2[1], c2[2], 180), width=2)
    except Exception:
        pass

    # 刚打上的墨迹加深 + 溅墨圈
    if active and age < 0.42 and last["kind"] in ("char", "space", "tab"):
        u = 1.0 - age / 0.42
        rr = int(5 + age * 34)
        try:
            draw.ellipse([int(cursor_x) - rr, int(cursor_y + line_h * 0.48) - rr,
                          int(cursor_x) + rr, int(cursor_y + line_h * 0.48) + rr],
                         outline=(ink[0], ink[1], ink[2], int(150 * u * u)), width=2)
            draw.ellipse([int(cursor_x) - 3, int(cursor_y + line_h * 0.48) - 3,
                          int(cursor_x) + 3, int(cursor_y + line_h * 0.48) + 3],
                         fill=(ink[0], ink[1], ink[2], int(120 * u)))
        except Exception:
            pass

    # HUD（右上，深色底衬保证可读）
    _draw_hud(img, st, w - 16, 12, theme, anchor="rt",
              color=_mix(c1, (255, 255, 255), 0.62), backdrop=True)
    return img


# ───────────────────────────── 样式 5：wave 声波律动 ─────────────────────────────

def _render_wave(w, h, st, theme, t):
    c1, c2 = theme
    img = _base_canvas(w, h)
    draw = ImageDraw.Draw(img, "RGBA")
    if st["idle"]:
        return _draw_idle(img, "WAVE", theme)

    cx, cy = int(w * 0.5), int(h * 0.36)
    _radial_glow(img, cx, cy, int(h * 0.48), c1, 0.12)
    last = st["keys"][-1]
    age = last["age"]
    env = last["env"]
    active = last["active"]
    burst = st["burst"]

    # 底部律动条：由最近按键时间衰减驱动
    n = 44
    x0 = 54
    x1 = w - 54
    step = max(4.0, (x1 - x0) / float(n))
    y_base = h - 58
    amps = [0.0] * n
    recent = st["keys"][-10:]
    spread = 3.0 + min(4.0, burst * 0.15)
    burst_gain = 1.0 + min(0.6, burst * 0.02)
    for k in recent:
        if not k["active"]:
            continue
        e = k["env"]
        if e <= 0.004:
            continue
        pos = (k["seed"] >> 3) % n
        for j in range(n):
            d = abs(j - pos)
            if d <= spread * 3.0:
                v = e * math.exp(-(d / spread) ** 2)
                if v > amps[j]:
                    amps[j] = v
        if k is last:
            for j in range(n):
                d = (j - (n - 1) / 2.0) / (n * 0.30)
                v = e * 0.55 * math.exp(-d * d)
                if v > amps[j]:
                    amps[j] = v
    hmax = h * 0.34
    for j in range(n):
        amp = amps[j]
        if amp < 0.012:
            continue
        bh = max(2, int(hmax * min(1.0, amp * burst_gain)))
        bx = int(x0 + j * step + step * 0.2)
        bw = max(2, int(step * 0.6))
        col = _mix(c1, c2, j / float(max(1, n - 1)))
        a = 0.35 + 0.60 * min(1.0, amp)
        try:
            draw.rounded_rectangle([bx, y_base - bh, bx + bw, y_base], radius=2,
                                   fill=(col[0], col[1], col[2], int(235 * a)))
            if amp > 0.35:
                draw.ellipse([bx + bw // 2 - 2, y_base - bh - 3, bx + bw // 2 + 2, y_base - bh + 1],
                             fill=(255, 255, 255, int(120 * amp)))
        except Exception:
            pass

    # 环形涟漪
    for k in st["keys"][-4:]:
        if not k["active"]:
            continue
        if k["env"] <= 0.02:
            continue
        kage = k["age"]
        for delay in (0.0, 0.16):
            ra = kage - delay
            if ra <= 0.0 or ra > 1.4:
                continue
            rr = int(28 + ra * 150)
            aa = int(150 * (1.0 - ra / 1.4) ** 2)
            if aa <= 3:
                continue
            col = _mix(c1, c2, min(1.0, ra / 1.2))
            try:
                draw.ellipse([cx - rr, cy - rr * 0.62, cx + rr, cy + rr * 0.62],
                             outline=(col[0], col[1], col[2], aa), width=2)
            except Exception:
                pass

    # 漂浮小字符（随节拍弹起/上浮，2s 内消失）
    for k in st["keys"][-9:-1]:
        if not k["active"]:
            continue
        e = k["env"]
        if e <= 0.02:
            continue
        rng = _rng(k["seed"])
        ang = rng.uniform(-2.6, -0.5)
        rad = rng.uniform(90.0, 200.0)
        x = cx + math.cos(ang) * rad
        y = cy + math.sin(ang) * rad * 0.5 - k["age"] * 26.0
        m = _fit_mask(k["text"], 30, k["fkind"], True, 60)
        _paste_mask(img, m, int(x - m.width / 2.0), int(y - m.height / 2.0),
                    _mix(c1, c2, 0.40), 0.50 * e)

    # 大字符随脉冲缩放
    scale = 1.0 + 0.16 * env if active else 1.0
    gh = max(10, int(h * 0.42 * scale))
    mask = _big_mask(last["text"], gh, last["fkind"], True)
    maxw = int(w * 0.36)
    if mask.width > maxw and mask.width > 0:
        r = maxw / float(mask.width)
        mask = mask.resize((max(1, int(mask.width * r)), max(1, int(mask.height * r))), Image.BILINEAR)
    mx = int(cx - mask.width / 2.0)
    my = int(cy - mask.height / 2.0)
    _soft_glow(img, mask, mx, my, _mix(c1, c2, 0.25), 0.38 + 0.45 * env,
               spread=max(8, int(gh * 0.12)))
    _paste_gradient_mask(img, mask, mx, my, _mix(c1, (255, 255, 255), 0.68),
                         _mix(c2, (255, 255, 255), 0.34), 0.96)
    if active and age < 0.18:
        _paste_mask(img, mask, mx, my, (255, 255, 255), 0.65 * (1.0 - age / 0.18))

    # 按键流（底部基线下方）+ 左上 HUD / 速度条
    _draw_stream(img, st, w // 2, h - 22, 16, 18, theme, anchor="m")
    _draw_hud(img, st, 18, 12, theme, anchor="lt")
    _draw_speed_bar(img, st, 20, 46, 150, theme, alpha=0.9, height=5)
    return img


# ───────────────────────────── 样式 6：glitch 故障艺术 ─────────────────────────────

def _render_glitch(w, h, st, theme, t):
    c1, c2 = theme
    img = _base_canvas(w, h)
    draw = ImageDraw.Draw(img, "RGBA")
    if st["idle"]:
        return _draw_idle(img, "GLITCH", theme)

    last = st["keys"][-1]
    age = last["age"]
    env = last["env"]
    active = last["active"]
    inten = min(1.0, env * (0.80 + min(0.45, st["burst"] * 0.025))) if active else 0.0

    cx, cy = int(w * 0.5), int(h * 0.43)
    _radial_glow(img, cx, cy, int(h * 0.46), c1, 0.10 + 0.10 * inten)

    # quantised 时间片 → 确定性伪随机 glitch 参数（2s 后 inten=0，完全静止）
    step = int(age * 30.0)
    rng = _rng((step + 1) * 7919 + (last["seed"] & 0xFFFF))

    gh = max(10, int(h * 0.44))
    mask = _big_mask(last["text"], gh, last["fkind"], True)
    maxw = int(w * 0.42)
    if mask.width > maxw and mask.width > 0:
        r = maxw / float(mask.width)
        mask = mask.resize((max(1, int(mask.width * r)), max(1, int(mask.height * r))), Image.BILINEAR)
    mx = int(cx - mask.width / 2.0)
    my = int(cy - mask.height / 2.0)
    dx = 0
    dy = 0
    if inten > 0.02:
        dx = int(round((1.5 + 6.0 * inten) * (0.6 + 0.4 * rng.random())))
        dy = int(round(2.0 * inten * (rng.random() - 0.5)))

    # RGB 通道错位重影
    if inten > 0.02:
        _paste_mask(img, mask, mx - dx, my - dy, (255, 64, 96), 0.55)
        _paste_mask(img, mask, mx + dx, my + dy, (0, 229, 255), 0.55)
    _soft_glow(img, mask, mx, my, _mix(c1, c2, 0.30), 0.25 + 0.35 * env, spread=10)
    _paste_gradient_mask(img, mask, mx, my, _mix(c1, (255, 255, 255), 0.70),
                         _mix(c2, (255, 255, 255), 0.55), 0.95)

    # 横向撕裂带 + 色块闪烁（仅活跃期）
    if inten > 0.04:
        bands = 2 + int(2 * inten) + (1 if st["burst"] > 8 else 0)
        for _b in range(bands):
            by = rng.randint(10, max(11, h - 40))
            bh = rng.randint(6, 26)
            bx = rng.randint(0, max(1, w // 3))
            bw = rng.randint(w // 4, w)
            span = int(10 + 26 * inten)
            shift = rng.randint(-span, span)
            if shift == 0:
                shift = 3
            box = (bx, by, min(w, bx + bw), min(h, by + bh))
            if box[2] <= box[0] or box[3] <= box[1]:
                continue
            try:
                region = img.crop(box)
                img.paste(region, (box[0] + shift, box[1]))
            except Exception:
                pass
        for _b in range(2 + int(2 * inten)):
            bw = rng.randint(50, 240)
            bh = rng.randint(3, 14)
            bx = rng.randint(0, max(1, w - bw))
            by = rng.randint(0, max(1, h - bh))
            col = c1 if rng.random() < 0.5 else c2
            try:
                draw.rectangle([bx, by, bx + bw, by + bh],
                               fill=(col[0], col[1], col[2], int(120 * inten)))
            except Exception:
                pass

    # 扫描线（静态叠层）
    try:
        _paste_mask(img, _scanline_mask(w, h), 0, 0, (0, 0, 0), 0.16)
    except Exception:
        pass

    # 历史按键残影（活跃期带横向抖动）
    try:
        jit_rng = _rng((step + 7) * 104729 + 31) if inten > 0.05 else None
        _draw_stream(img, st, w // 2, h - 24, 18, 20, theme, anchor="m",
                     jitter=8.0 * inten, jitter_rng=jit_rng)
    except Exception:
        pass

    # HUD（左上，活跃期轻微通道错位）
    if inten > 0.15:
        _draw_hud(img, st, 18 - int(3 * inten), 12, theme, anchor="lt",
                  color=(255, 70, 110), alpha=0.55 * inten)
        _draw_hud(img, st, 18 + int(3 * inten), 12, theme, anchor="lt",
                  color=(0, 229, 255), alpha=0.55 * inten)
    _draw_hud(img, st, 18, 12, theme, anchor="lt")
    _draw_speed_bar(img, st, 20, 46, 150, theme, alpha=0.9, height=5)
    return img


# ───────────────────────────── 样式 7：blast 炸裂（R32） ─────────────────────────────

def _blast_rings(draw, age, cx, cy, h, c1, c2):
    """冲击波光环：0~1.25s 内扩散并衰减（>=2s 不绘制，静止收敛）。"""
    if age <= 0.0 or age >= 1.25:
        return
    for delay, spd, width in ((0.0, 420.0, 3), (0.11, 300.0, 2)):
        ra = age - delay
        if ra <= 0.0 or ra >= 1.25:
            continue
        u = ra / 1.25
        rr = int(h * 0.08 + spd * (1.0 - math.exp(-2.6 * ra)) / 2.6)
        aa = int(200.0 * (1.0 - u) ** 2)
        if aa <= 2 or rr <= 2:
            continue
        col = _mix(c1, c2, min(1.0, u))
        try:
            draw.ellipse([cx - rr, cy - int(rr * 0.72), cx + rr, cy + int(rr * 0.72)],
                         outline=(col[0], col[1], col[2], aa), width=width)
        except Exception:
            pass


def _blast_sparks(draw, age, seed, cx, cy, c1, c2):
    """确定性火花粒子（仅活跃期 <2s 绘制；随 age 飞散并淡出）。"""
    if age >= _T_END:
        return
    rng = _rng(seed ^ 0x51ED270B)
    drag = 2.6
    tt = (1.0 - math.exp(-drag * age)) / drag
    age2 = max(0.0, age - 0.045)
    tt2 = (1.0 - math.exp(-drag * age2)) / drag
    for _ in range(22):
        ang = rng.uniform(0.0, math.tau)
        spd = rng.uniform(180.0, 620.0)
        life = rng.uniform(0.45, 1.40)
        size = rng.uniform(1.4, 3.2)
        pick = rng.random()
        if age >= life:
            continue
        if pick < 0.45:
            col = c1
        elif pick < 0.80:
            col = c2
        else:
            col = _mix(c1, (255, 255, 255), 0.55)
        vx = math.cos(ang) * spd
        vy = math.sin(ang) * spd
        x2 = cx + vx * tt2
        y2 = cy + vy * tt2 + 90.0 * age2 * age2
        x = cx + vx * tt
        y = cy + vy * tt + 90.0 * age * age
        a = max(0.0, 1.0 - age / life) ** 1.6
        if a <= 0.02:
            continue
        aa = int(240 * min(1.0, a))
        r = max(0.8, size * a)
        try:
            draw.line([x2, y2, x, y], fill=(col[0], col[1], col[2], aa), width=2)
            draw.ellipse([x - r, y - r, x + r, y + r],
                         fill=(col[0], col[1], col[2], min(255, aa + 20)))
        except Exception:
            pass


def _blast_shards(canvas, mask, age, seed, cx, cy, c1, c2):
    """把中央大字按墨水网格切成碎块向外飞散（确定性伪随机：同 seed/age 每帧一致）。"""
    mw, mh = mask.size
    if mw < 6 or mh < 6 or age >= _T_END:
        return
    try:
        arr = np.asarray(mask)
    except Exception:
        return
    cols = max(3, min(9, int(round(mw / 22.0))))
    rows = max(3, min(8, int(round(mh / 22.0))))
    rng = _rng(seed ^ 0x9E3779B9)
    drag = 3.2
    tt = (1.0 - math.exp(-drag * age)) / drag
    shrink = max(0.42, 1.0 - 0.50 * min(1.0, age / 1.7))
    ox0 = cx - mw / 2.0
    oy0 = cy - mh / 2.0
    for ri in range(rows):
        y0 = int(ri * mh / rows)
        y1 = int((ri + 1) * mh / rows)
        if y1 <= y0:
            continue
        for ci in range(cols):
            x0 = int(ci * mw / cols)
            x1 = int((ci + 1) * mw / cols)
            if x1 <= x0:
                continue
            cell = arr[y0:y1, x0:x1]
            if cell.size == 0 or float(cell.mean()) < 16.0:
                continue
            # 随机参数按固定顺序消耗（只对含墨水的格子，同一 mask 序列稳定）
            ang0 = rng.uniform(0.0, math.tau)
            spd = rng.uniform(140.0, 520.0)
            life = rng.uniform(1.10, 2.00)
            jitter = rng.uniform(-0.40, 0.40)
            pick = rng.random()
            if age >= life:
                continue
            a = max(0.0, 1.0 - age / life) ** 1.35
            if a <= 0.02:
                continue
            cell_cx = (x0 + x1) / 2.0
            cell_cy = (y0 + y1) / 2.0
            dx = cell_cx - mw / 2.0
            dy = cell_cy - mh / 2.0
            d = math.hypot(dx, dy)
            if d > 1.0:
                ang = math.atan2(dy, dx) + jitter
            else:
                ang = ang0
            push = min(1.0, age / 0.30) * 30.0
            px = ox0 + cell_cx + math.cos(ang) * spd * tt + (dx / max(1.0, d)) * push
            py = oy0 + cell_cy + math.sin(ang) * spd * tt + (dy / max(1.0, d)) * push + 80.0 * age * age
            # 碎块随飞散轻微内缩（裁切，不重采样）
            iw = int((x1 - x0) * (1.0 - shrink) / 2.0)
            ih = int((y1 - y0) * (1.0 - shrink) / 2.0)
            sx0 = x0 + iw
            sy0 = y0 + ih
            sx1 = max(sx0 + 1, x1 - iw)
            sy1 = max(sy0 + 1, y1 - ih)
            try:
                piece = mask.crop((sx0, sy0, sx1, sy1))
            except Exception:
                continue
            if pick < 0.42:
                col = c1
            elif pick < 0.78:
                col = c2
            else:
                col = _mix(c1, (255, 255, 255), 0.55)
            _paste_mask(canvas, piece, px - piece.width / 2.0, py - piece.height / 2.0, col, a)


def _render_blast(w, h, st, theme, t):
    c1, c2 = theme
    img = _base_canvas(w, h)
    draw = ImageDraw.Draw(img, "RGBA")
    if st["idle"]:
        return _draw_idle(img, "BLAST", theme)

    last = st["keys"][-1]
    age = last["age"]
    env = last["env"]
    active = last["active"]
    cx, cy = int(w * 0.5), int(h * 0.44)

    # 背景光晕（静态基底 + 按键时增强）
    _radial_glow(img, cx, cy, int(h * 0.58), c1, 0.14 + 0.20 * env)

    # 大字符：固定基准掩码（碎片网格稳定）+ 活跃期弹跳放大 1.12→1.0，水平居中
    gh0 = max(10, int(h * 0.42))
    base_mask = _big_mask(last["text"], gh0, last["fkind"], True)
    maxw = int(w * 0.34)
    if base_mask.width > maxw and base_mask.width > 0:
        r = maxw / float(base_mask.width)
        base_mask = base_mask.resize(
            (max(1, int(base_mask.width * r)), max(1, int(base_mask.height * r))),
            Image.BILINEAR)
    mask = base_mask
    if active:
        scale = _bounce_scale(age, 0.12)
        if abs(scale - 1.0) > 1e-4:
            gh = max(10, int(round(gh0 * scale)))
            if gh != gh0 and base_mask.height > 0:
                mw2 = max(1, int(round(base_mask.width * gh / float(base_mask.height))))
                try:
                    mask = base_mask.resize((mw2, gh), Image.BILINEAR)
                except Exception:
                    mask = base_mask
    mx = int(cx - mask.width / 2.0)
    my = int(cy - mask.height / 2.0)

    _soft_glow(img, mask, mx, my, _mix(c1, c2, 0.28), 0.40 + 0.42 * env,
               spread=max(8, int(gh0 * 0.12)))
    _paste_gradient_mask(img, mask, mx, my, _mix(c1, (255, 255, 255), 0.64),
                         _mix(c2, (255, 255, 255), 0.32), 0.97)

    # 动态层：仅活跃期绘制（>=2s 全跳过 → 逐字节静止，兼容 R28 降帧）
    if active:
        for k in st["keys"][-2:]:
            if not k["active"]:
                continue
            _blast_rings(draw, k["age"], cx, cy, h, c1, c2)
            _blast_sparks(draw, k["age"], k["seed"], cx, cy, c1, c2)
        _blast_shards(img, base_mask, age, last["seed"], cx, cy, c1, c2)
        if age < 0.18:
            _paste_mask(img, mask, mx, my, (255, 255, 255), 0.85 * (1.0 - age / 0.18))

    # 底部按键流 + 左上 HUD/速度条
    _draw_stream(img, st, w // 2, h - 24, 18, 20, theme, anchor="m")
    _draw_hud(img, st, 18, 12, theme, anchor="lt")
    _draw_speed_bar(img, st, 20, 46, 150, theme, alpha=0.9, height=5)
    return img


# ───────────────────────────── 分派入口 ─────────────────────────────

STYLE_RENDERERS = {
    "neon": _render_neon,
    "rain": _render_rain,
    "particle": _render_particle,
    "ribbon": _render_ribbon,
    "wave": _render_wave,
    "glitch": _render_glitch,
    "blast": _render_blast,
}


def render_typing(width: int = 960, height: int = 360, state=None,
                  cfg=None, t: float = 0.0) -> Image.Image:
    """渲染打字仪表盘一帧（RGB）。

    - state：键盘采集模块的字典快照（可为 None → 待机态）；脏数据内部容错；
    - cfg：完整配置 dict，读取 ``typing_style``、``typing_palette``（R32 预设配色，优先）
      与可选的 ``audio_color``/``audio_color2``（旧配色回退）；
    - t：仅保留用于背景缓动（当前实现全部以 state["now"] 计时，不依赖 t）。
    - 异常时回退 neon，仍失败回退 placeholder_frame，绝不抛异常。
    """
    w, h = _safe_size(width, height)
    st = None
    theme = (_DEF_C1, _DEF_C2)
    style = "neon"
    try:
        st = _parse_state(state)
        theme = _theme(cfg)
        style = _style(cfg)
        tf = _finite(t, 0.0)
        fn = STYLE_RENDERERS.get(style, _render_neon)
        try:
            img = fn(w, h, st, theme, tf)
            if img is None or img.size != (w, h):
                raise RuntimeError("invalid typing frame size")
            if img.mode != "RGB":
                img = img.convert("RGB")
            return img
        except Exception:
            if style != "neon":
                try:
                    img = _render_neon(w, h, st, theme, tf)
                    if img is not None and img.size == (w, h):
                        return img if img.mode == "RGB" else img.convert("RGB")
                except Exception:
                    pass
            raise
    except Exception:
        try:
            return placeholder_frame(w, h)
        except Exception:
            return Image.new("RGB", (w, h), _BG_PLACEHOLDER)
