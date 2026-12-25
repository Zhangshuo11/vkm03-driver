"""VKM03 R27 第 6 模式「大屏时钟」渲染器（纯本地系统时钟，6 种桌搭样式）。

约束：
- 只读取本机 ``datetime.now()``（失败回退 ``time.localtime()``），不联网、不拉天气；
- 零新增第三方依赖：仅标准库 + 现有 Pillow + 现有字体文件；
- 任何字体/参数/绘制异常都安全降级（回退 classic 或纯色占位帧），绝不把异常抛给推流循环；
- R27 用户追加：6 种样式时间字号明显加大（约 h*0.55~0.72），默认不画日期、时间垂直居中。
"""

from __future__ import annotations

import os
import time
from datetime import datetime

from PIL import Image, ImageChops, ImageDraw, ImageFilter, ImageFont

from .config import (
    CLOCK_AUTO_FONT, CLOCK_FONT_FILES, CLOCK_FONTS, CLOCK_STYLES,
)

CLOCK_MSG_NO_FONT = "字体不可用"
CLOCK_MSG_TIME_UNAVAILABLE = "时间不可用"

_WEEKDAYS = ("星期一", "星期二", "星期三", "星期四", "星期五", "星期六", "星期日")
_DEFAULT_COLOR = "#0A84FF"
_BG_TOP = (5, 8, 14)
_BG_BOTTOM = (12, 17, 28)

# 样式字体缺失时的逐级回退顺序（Bahnschrift → Impact → Arial → 默认）
_FONT_FALLBACK_KEYS = ("bahnschrift", "impact", "arial")
_FONT_CACHE: dict = {}
_BG_CACHE: dict = {}
_DOT_BASE_CACHE: dict = {}
_GLASS_BG_CACHE: dict = {}
_CLOCK_CACHE: dict = {}
_CLOCK_CACHE_MAX = 8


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
    """纯色占位帧（深色底，绘制失败时兜底）。"""
    w, h = _safe_size(width, height)
    return Image.new("RGB", (w, h), _BG_TOP)


def _as_bool(value, default: bool) -> bool:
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


def _clock_opts(cfg) -> dict:
    c = cfg if isinstance(cfg, dict) else {}
    color_hex = str(c.get("clock_color") or _DEFAULT_COLOR).strip()
    try:
        from .config import hex_to_rgb, normalize_color
        color_hex = normalize_color(color_hex, _DEFAULT_COLOR)
        color = hex_to_rgb(color_hex, _DEFAULT_COLOR)
    except Exception:
        color = (10, 132, 255)
        color_hex = _DEFAULT_COLOR
    style = str(c.get("clock_style") or "classic").strip().lower()
    if style not in CLOCK_STYLES:
        style = "classic"
    font_key = c.get("clock_font")
    if isinstance(font_key, str):
        font_key = font_key.strip().lower()
    else:
        font_key = "auto"
    if font_key not in CLOCK_FONTS:
        font_key = "auto"
    eff_key = CLOCK_AUTO_FONT.get(style, "bahnschrift") if font_key == "auto" else font_key
    if eff_key not in CLOCK_FONT_FILES:
        eff_key = "bahnschrift"
    font_path = CLOCK_FONT_FILES.get(eff_key, "")
    return {
        "clock_24h": _as_bool(c.get("clock_24h", True), True),
        "clock_show_seconds": _as_bool(c.get("clock_show_seconds", True), True),
        "clock_show_date": _as_bool(c.get("clock_show_date", False), False),
        "clock_style": style,
        "clock_font": font_key,
        "clock_font_effective": eff_key,
        "font_path": font_path,
        "clock_color": color,
        "color": color,
        "rgb": color,
        "clock_color_hex": color_hex,
    }


def _resolve_now(now=None):
    """获取本地当前时间；优先注入的 datetime，其次 datetime.now()，最后 localtime()。"""
    if now is not None and hasattr(now, "strftime") and hasattr(now, "weekday"):
        try:
            _ = now.hour
            _ = now.minute
            return now
        except Exception:
            pass
    try:
        return datetime.now()
    except Exception:
        try:
            lt = time.localtime()
            return datetime(lt.tm_year, lt.tm_mon, lt.tm_mday,
                            lt.tm_hour, lt.tm_min, lt.tm_sec)
        except Exception:
            return None


def format_clock_time(now, cfg=None) -> str:
    """格式化时间文本（24h / 12h，秒开关）；异常安全返回占位符。"""
    opts = _clock_opts(cfg)
    if now is None:
        return "--:--:--" if opts["clock_show_seconds"] else "--:--"
    try:
        if opts["clock_24h"]:
            fmt = "%H:%M:%S" if opts["clock_show_seconds"] else "%H:%M"
            return now.strftime(fmt)
        fmt = "%I:%M:%S" if opts["clock_show_seconds"] else "%I:%M"
        suffix = "AM" if int(now.hour) < 12 else "PM"
        return "%s %s" % (now.strftime(fmt), suffix)
    except Exception:
        return "--:--:--" if opts["clock_show_seconds"] else "--:--"


def format_clock_date(now, cfg=None) -> str:
    """格式化日期 + 中文星期（YYYY-MM-DD 星期X）；异常返回空串。"""
    if now is None:
        return ""
    try:
        wd = _WEEKDAYS[int(now.weekday()) % 7]
        return "%04d-%02d-%02d %s" % (int(now.year), int(now.month),
                                      int(now.day), wd)
    except Exception:
        return ""


def _clock_digits(now, opts):
    """拆出时间数字组与 12h 后缀，供翻页/数码管/点阵等样式布局。"""
    show_sec = bool(opts.get("clock_show_seconds", True))
    if now is None:
        groups = ["--", "--"] + (["--"] if show_sec else [])
        return groups, ""
    try:
        hour = int(now.hour)
        minute = int(now.minute)
        second = int(now.second)
        if opts.get("clock_24h", True):
            hh = hour
            suffix = ""
        else:
            hh = hour % 12 or 12
            suffix = "AM" if hour < 12 else "PM"
        groups = ["%02d" % hh, "%02d" % minute]
        if show_sec:
            groups.append("%02d" % second)
        return groups, suffix
    except Exception:
        groups = ["--", "--"] + (["--"] if show_sec else [])
        return groups, ""


def _load_truetype(path: str, size: int):
    key = (path, int(size))
    f = _FONT_CACHE.get(key)
    if f is not None:
        return f
    f = ImageFont.truetype(path, int(size))
    if len(_FONT_CACHE) > 256:
        _FONT_CACHE.clear()
    _FONT_CACHE[key] = f
    return f


def _get_font(size: int, bold: bool = False, path: str | None = None):
    """取本机字体：优先指定字体文件 → visualizer._cached_font → monitor_panel._font → 默认字体。"""
    if path:
        try:
            return _load_truetype(str(path), int(size))
        except Exception:
            pass
    try:
        from .visualizer import _cached_font
        f = _cached_font(int(size), bool(bold))
        if f is not None:
            return f
    except Exception:
        raise
    try:
        from .monitor_panel import _font
        return _font(int(size), bold=bool(bold))
    except Exception:
        return ImageFont.load_default()


def _style_font(opts: dict, style: str, size: int, bold: bool = True):
    """R27：按 clock_font 解析字体；指定文件缺失逐级回退 Bahnschrift→Impact→Arial→默认。"""
    if style == "segment":
        return None
    paths = []
    p = opts.get("font_path")
    if p:
        paths.append(p)
    for k in _FONT_FALLBACK_KEYS:
        fp = CLOCK_FONT_FILES.get(k)
        if fp:
            paths.append(fp)
    for fp in paths:
        try:
            if fp and os.path.isfile(fp):
                return _get_font(size, bold, fp)
        except Exception:
            # _get_font 被测试注入异常 / 环境损坏：向上抛，由 render_clock 降级
            raise
    return _get_font(size, bold, None)


def _draw_background(w: int, h: int) -> Image.Image:
    """深色竖向微渐变底（缓存母版，返回新副本，调用方修改不污染缓存）。"""
    key = (w, h)
    master = _BG_CACHE.get(key)
    if master is None:
        grad = Image.new("RGB", (1, h))
        denom = max(1, h - 1)
        for y in range(h):
            t = y / denom
            grad.putpixel((0, y), (
                int(round(_BG_TOP[0] + (_BG_BOTTOM[0] - _BG_TOP[0]) * t)),
                int(round(_BG_TOP[1] + (_BG_BOTTOM[1] - _BG_TOP[1]) * t)),
                int(round(_BG_TOP[2] + (_BG_BOTTOM[2] - _BG_TOP[2]) * t)),
            ))
        master = grad.resize((w, h))
        if len(_BG_CACHE) > 8:
            _BG_CACHE.clear()
        _BG_CACHE[key] = master
    return master.copy()


def _text_size(draw: ImageDraw.ImageDraw, text: str, font):
    bb = draw.textbbox((0, 0), text, font=font)
    return max(0, bb[2] - bb[0]), max(0, bb[3] - bb[1]), bb


def _mix(c1, c2, t: float):
    t = max(0.0, min(1.0, float(t)))
    return tuple(max(0, min(255, int(round(c1[i] + (c2[i] - c1[i]) * t))))
                 for i in range(3))


def _fit_text(draw, text, opts, style, w, h, ratio, max_w_ratio=0.94,
              bold=True, max_w_px=None):
    """按画布高度比例取字号并自动缩小避免溢出；返回 (font, tw, th, bb, size)。"""
    size = max(12, int(round(h * float(ratio))))
    max_w = max(1, int(max_w_px if max_w_px is not None else w * max_w_ratio))
    font = _style_font(opts, style, size, bold)
    if font is None:
        raise RuntimeError(CLOCK_MSG_NO_FONT)
    tw, th, bb = _text_size(draw, text, font)
    for _ in range(5):
        if tw <= max_w or size <= 12:
            break
        size = max(12, int(size * max_w / max(1, tw)))
        font = _style_font(opts, style, size, bold)
        if font is None:
            raise RuntimeError(CLOCK_MSG_NO_FONT)
        tw, th, bb = _text_size(draw, text, font)
    return font, tw, th, bb, size


def _draw_centered(draw, text, font, cx, cy, fill, tw=None, th=None, bb=None):
    if tw is None or th is None or bb is None:
        tw, th, bb = _text_size(draw, text, font)
    x = cx - tw / 2.0 - bb[0]
    y = cy - th / 2.0 - bb[1]
    draw.text((x, y), text, font=font, fill=fill)
    return x + bb[0], y + bb[1], tw, th


def _date_font(size: int):
    """日期/中文星期专用字体：固定选含中文字形的字体，避免 Bahnschrift/Impact 缺字变方块。"""
    for k in ("yahei", "misans", "noto", "simhei"):
        fp = CLOCK_FONT_FILES.get(k)
        if fp and os.path.isfile(fp):
            return _get_font(size, False, fp)
    return _get_font(size, False, None)


def _draw_date(draw, cur, opts, w, h, style, color, cy=None, max_w_px=None):
    """按 clock_show_date 绘制日期行；无日期时不画任何东西。"""
    if not opts.get("clock_show_date") or cur is None:
        return
    text = format_clock_date(cur, opts)
    if not text:
        return
    cy = h * 0.875 if cy is None else cy
    size = max(10, int(round(h * 0.085)))
    max_w = max_w_px if max_w_px is not None else int(w * 0.92)
    font = _date_font(size)
    if font is None:
        raise RuntimeError(CLOCK_MSG_NO_FONT)
    tw, th, bb = _text_size(draw, text, font)
    for _ in range(3):
        if tw <= max_w or size <= 10:
            break
        size = max(10, int(size * max_w / max(1, tw)))
        font = _date_font(size)
        tw, th, bb = _text_size(draw, text, font)
    dc = _mix(color, (255, 255, 255), 0.42)
    if style == "classic":
        lw = max(12, int(w * 0.14))
        ly = int(cy - th * 0.85)
        draw.line([((w - lw) // 2, ly), ((w + lw) // 2, ly)],
                  fill=_mix(color, (0, 0, 0), 0.45),
                  width=max(1, int(round(h * 0.006))))
    _draw_centered(draw, text, font, w / 2.0, cy, dc, tw, th, bb)


def _draw_suffix(draw, suffix, opts, w, h, style, color, right=None, top=None):
    """12 小时制 AM/PM 小角标（不挤压大数字）。"""
    if not suffix:
        return
    size = max(10, int(round(h * 0.095)))
    if style == "segment":
        font = _get_font(size, True, None)
    else:
        font = _style_font(opts, style, size, True)
    if font is None:
        raise RuntimeError(CLOCK_MSG_NO_FONT)
    rx = w * 0.965 if right is None else right
    ty = h * 0.095 if top is None else top
    draw.text((rx, ty), suffix, font=font,
              fill=_mix(color, (255, 255, 255), 0.35), anchor="ra")


# ───────────────────────────── 1. classic ───────────────────────────────────
def _render_classic(w: int, h: int, cur, opts: dict) -> Image.Image:
    """极简现代：Bahnschrift 大字 + 深色渐变底 + 主色时间（默认无日期、垂直居中）。"""
    img = _draw_background(w, h)
    d = ImageDraw.Draw(img)
    color = opts["color"]
    show_date = bool(opts.get("clock_show_date")) and cur is not None
    groups, suffix = _clock_digits(cur, opts)
    if cur is None:
        time_text = CLOCK_MSG_TIME_UNAVAILABLE
    else:
        time_text = ":".join(groups)
        if suffix:
            time_text = time_text + " " + suffix
    ratio = 0.68 if show_date else 0.70
    font, tw, th, bb, _size = _fit_text(d, time_text, opts, "classic", w, h,
                                        ratio, max_w_ratio=0.95, bold=True)
    if tw > w:
        return placeholder_frame(w, h)
    cy = h * (0.43 if show_date else 0.50)
    _draw_centered(d, time_text, font, w / 2.0, cy, color, tw, th, bb)
    _draw_date(d, cur, opts, w, h, "classic", color)
    return img


# ───────────────────────────── 2. flip 翻页钟 ────────────────────────────────
def _render_flip(w: int, h: int, cur, opts: dict) -> Image.Image:
    """翻页钟：HH / MM / SS 独立翻转牌，牌面圆角深底 + 中缝 + 下半片明暗翻转。"""
    img = _draw_background(w, h)
    d = ImageDraw.Draw(img)
    color = opts["color"]
    show_date = bool(opts.get("clock_show_date")) and cur is not None
    groups, suffix = _clock_digits(cur, opts)
    cy = h * (0.42 if show_date else 0.50)
    max_w = int(w * 0.95)
    pad_x = max(6, int(round(h * 0.050)))
    pad_y = max(5, int(round(h * 0.072)))
    gap = max(4, int(round(h * 0.018)))
    radius = max(6, int(round(h * 0.052)))
    board_base = _mix((18, 22, 34), color, 0.04)
    board_top = _mix(board_base, color, 0.10)
    board_bot = _mix(board_base, (0, 0, 0), 0.30)
    sec_light = 1.0
    if cur is not None and opts.get("clock_show_seconds", True):
        sec_light = 1.14 if int(cur.second) % 2 == 0 else 0.82

    # 自适应字号 + 牌面宽度（按最大组宽统一牌面，整体居中不溢出）
    size = max(12, int(round(h * 0.68)))
    for _ in range(5):
        font = _style_font(opts, "flip", size, True)
        if font is None:
            raise RuntimeError(CLOCK_MSG_NO_FONT)
        widths = []
        max_th = 0
        for g in groups:
            tw, th, _bb = _text_size(d, g, font)
            widths.append(tw)
            max_th = max(max_th, th)
        bw = max(widths) + 2 * pad_x
        bh = max_th + 2 * pad_y
        colon_w = max(8, int(round(size * 0.24)))
        total_w = len(groups) * bw + (len(groups) - 1) * (colon_w + 2 * gap)
        if total_w <= max_w or size <= 12:
            break
        size = max(12, int(size * max_w / max(1, total_w)))
    if total_w > w or bh > h:
        return placeholder_frame(w, h)

    x = (w - total_w) / 2.0
    top = cy - bh / 2.0
    seam_y = int(round(cy))
    r_mask = Image.new("L", (int(bw), int(bh)), 0)
    md = ImageDraw.Draw(r_mask)
    md.rounded_rectangle([0, 0, int(bw) - 1, int(bh) - 1], radius=radius, fill=255)

    for gi, g in enumerate(groups):
        bx = int(round(x))
        by = int(round(top))
        # 上/下半片明暗（翻页牌面 + 跳秒翻转明暗）
        tile = Image.new("RGB", (int(bw), int(bh)), board_base)
        td = ImageDraw.Draw(tile)
        half = max(1, int(bh) // 2)
        td.rectangle([0, 0, int(bw), half], fill=board_top)
        bot_c = _mix(board_bot, color, 0.05 * max(0.0, sec_light - 1.0))
        if sec_light < 1.0:
            bot_c = _mix(bot_c, (0, 0, 0), 0.18)
        td.rectangle([0, half, int(bw), int(bh)], fill=bot_c)
        img.paste(tile, (bx, by), r_mask)
        d.rounded_rectangle([bx, by, bx + int(bw) - 1, by + int(bh) - 1],
                            radius=radius, outline=_mix(board_base, color, 0.35),
                            width=max(1, int(round(h * 0.004))))
        # 顶部高光
        d.line([(bx + radius, by + 2), (bx + int(bw) - radius, by + 2)],
               fill=_mix(board_top, (255, 255, 255), 0.10),
               width=max(1, int(round(h * 0.003))))
        # 数字（居中在牌面）
        tw, th, bb = _text_size(d, g, font)
        _draw_centered(d, g, font, bx + bw / 2.0, by + bh / 2.0, color,
                       tw, th, bb)
        # 牌中缝：深色分割线 + 下缘微高光
        d.line([(bx + 2, seam_y), (bx + int(bw) - 3, seam_y)],
               fill=(3, 5, 10), width=max(2, int(round(h * 0.008))))
        d.line([(bx + 2, seam_y + max(1, int(round(h * 0.006)))),
                (bx + int(bw) - 3, seam_y + max(1, int(round(h * 0.006))))],
               fill=_mix(board_base, color, 0.22), width=1)
        # 牌间冒号
        if gi < len(groups) - 1:
            cxx = bx + bw + gap + colon_w / 2.0
            rr = max(3, int(round(size * 0.060)))
            for sgn in (-1, 1):
                cyy = cy + sgn * bh * 0.19
                d.ellipse([cxx - rr, cyy - rr, cxx + rr, cyy + rr], fill=color)
        x += bw + gap
        if gi < len(groups) - 1:
            x += colon_w + gap

    _draw_suffix(d, suffix, opts, w, h, "flip", color)
    _draw_date(d, cur, opts, w, h, "flip", color)
    return img


# ───────────────────────────── 3. segment 数码管 ─────────────────────────────
_SEG_MAP = {
    "0": "abcdef", "1": "bc", "2": "abdeg", "3": "abcdg", "4": "bcfg",
    "5": "acdfg", "6": "acdefg", "7": "abc", "8": "abcdefg", "9": "abcdfg",
}


def _seg_h(draw, x0, x1, y, half, fill):
    draw.polygon([(x0, y), (x0 + half, y - half), (x1 - half, y - half),
                  (x1, y), (x1 - half, y + half), (x0 + half, y + half)],
                 fill=fill)


def _seg_v(draw, x, y0, y1, half, fill):
    draw.polygon([(x, y0), (x + half, y0 + half), (x + half, y1 - half),
                  (x, y1), (x - half, y1 - half), (x - half, y0 + half)],
                 fill=fill)


def _draw_segment_digit(draw, x, y, dw, dh, ch, color, off_color):
    """自绘七段数字：a~g 段；亮段主色，暗段淡色余辉。"""
    t = max(4.0, min(dw * 0.20, dh * 0.13))
    half = t / 2.0
    left = x + half
    right = x + dw - half
    top = y + half
    mid = y + dh / 2.0
    bot = y + dh - half
    segs = {
        "a": ("h", left, right, top),
        "g": ("h", left, right, mid),
        "d": ("h", left, right, bot),
        "f": ("v", left, top, mid),
        "b": ("v", right, top, mid),
        "e": ("v", left, mid, bot),
        "c": ("v", right, mid, bot),
    }
    on = set(_SEG_MAP.get(str(ch), ""))
    # 先画暗段（余辉感）
    for name in ("a", "b", "c", "d", "e", "f", "g"):
        kind, a, b, c = segs[name]
        fill = color if name in on else off_color
        if kind == "h":
            _seg_h(draw, a, b, c, half * 0.92, fill)
        else:
            _seg_v(draw, a, b, c, half * 0.92, fill)


def _render_segment(w: int, h: int, cur, opts: dict) -> Image.Image:
    """数码管：自绘七段 LED（忽略 clock_font），亮段主色 + 暗段余辉。"""
    img = _draw_background(w, h)
    d = ImageDraw.Draw(img)
    color = opts["color"]
    show_date = bool(opts.get("clock_show_date")) and cur is not None
    groups, suffix = _clock_digits(cur, opts)
    n_digits = sum(len(g) for g in groups)
    ng = len(groups)
    max_w = int(w * 0.94)
    # 宽度因子：每数字 0.54*dh，冒号/间隙 (0.26+0.12)*dh
    denom = max(0.1, n_digits * 0.54 + (ng - 1) * (0.26 + 0.12))
    target_h = h * (0.58 if show_date else 0.70)
    dh = min(target_h, max_w / denom)
    dw = dh * 0.54
    colon_w = dh * 0.26
    gap = dh * 0.06
    total_w = n_digits * dw + (ng - 1) * (colon_w + 2 * gap)
    cy = h * (0.42 if show_date else 0.50)
    top = cy - dh / 2.0
    if total_w > w or dh > h:
        return placeholder_frame(w, h)
    off_color = _mix((18, 24, 36), color, 0.16)
    x = (w - total_w) / 2.0
    rr = max(3, int(round(dh * 0.050)))
    for gi, g in enumerate(groups):
        for ch in g:
            _draw_segment_digit(d, x, top, dw, dh, ch, color, off_color)
            x += dw
        if gi < ng - 1:
            cxx = x + gap + colon_w / 2.0
            for sgn in (-1, 1):
                cyy = cy + sgn * dh * 0.20
                d.ellipse([cxx - rr, cyy - rr, cxx + rr, cyy + rr], fill=color)
            x += colon_w + 2 * gap
    _draw_suffix(d, suffix, opts, w, h, "segment", color)
    _draw_date(d, cur, opts, w, h, "segment", color)
    return img


# ───────────────────────────── 4. neon 霓虹辉光 ──────────────────────────────
def _render_neon(w: int, h: int, cur, opts: dict) -> Image.Image:
    """霓虹辉光：Impact 粗体 + 2 层 GaussianBlur 光晕 + 实心字（≤3 层）。

    R28：光晕层与平滑暗底在 1/2 分辨率合成（模糊半径减半），一次放大回全分辨率，
    再叠全分辨率实心亮芯字；避免整屏双次全分辨率模糊与多次整帧像素运算。
    """
    color = opts["color"]
    show_date = bool(opts.get("clock_show_date")) and cur is not None
    groups, suffix = _clock_digits(cur, opts)
    time_text = CLOCK_MSG_TIME_UNAVAILABLE if cur is None else ":".join(groups)
    ratio = 0.66 if show_date else 0.70
    probe = ImageDraw.Draw(Image.new("RGB", (8, 8), (0, 0, 0)))
    font, tw, th, bb, size = _fit_text(probe, time_text, opts, "neon", w, h,
                                       ratio, max_w_ratio=0.92, bold=True)
    if tw > w:
        return placeholder_frame(w, h)
    cy = h * (0.43 if show_date else 0.50)
    tx = w / 2.0 - tw / 2.0 - bb[0]
    ty = cy - th / 2.0 - bb[1]

    # 光晕层：1/2 分辨率直接绘制文字（字号/位置减半）+ 半径减半的 2 层模糊
    r_wide = max(4, int(round(h * 0.040)))
    r_near = max(2, int(round(h * 0.014)))
    gw, gh = max(1, w // 2), max(1, h // 2)
    bg_half = _draw_background(gw, gh)
    glow_half = Image.new("RGB", (gw, gh), (0, 0, 0))
    gd = ImageDraw.Draw(glow_half)
    f_half = _style_font(opts, "neon", max(8, int(size) // 2), True)
    if f_half is None:
        raise RuntimeError(CLOCK_MSG_NO_FONT)
    tw2, th2, bb2 = _text_size(gd, time_text, f_half)
    gd.text((gw / 2.0 - tw2 / 2.0 - bb2[0], (cy / 2.0) - th2 / 2.0 - bb2[1]),
            time_text, font=f_half, fill=color)
    # 宽/近两层光晕都在 1/4 分辨率模糊（半径 /4）后合并、放大回 1/2 再叠加
    qw, qh = max(1, w // 4), max(1, h // 4)
    glow_q = glow_half.resize((qw, qh), Image.BILINEAR)
    g1q = glow_q.filter(ImageFilter.GaussianBlur(radius=max(0.8, r_wide / 4.0)))
    g2q = glow_q.filter(ImageFilter.GaussianBlur(radius=max(0.6, r_near / 4.0)))
    gsq = ImageChops.add(g1q, g2q)
    gsum = gsq.resize((gw, gh), Image.BILINEAR) if (qw, qh) != (gw, gh) else gsq
    base_half = ImageChops.add(bg_half, gsum)
    img = base_half.resize((w, h), Image.BILINEAR) if (gw, gh) != (w, h) else base_half
    d = ImageDraw.Draw(img)
    core = _mix(color, (255, 255, 255), 0.28)
    d.text((tx, ty), time_text, font=font, fill=core)
    _draw_suffix(d, suffix, opts, w, h, "neon", color)
    _draw_date(d, cur, opts, w, h, "neon", color)
    return img


# ───────────────────────────── 5. dotmatrix 点阵屏 ───────────────────────────
def _dot_base(w: int, h: int, color):
    """点阵底图缓存：暗点阵网格（每帧 copy 后只画亮点）。"""
    key = (w, h, color)
    master = _DOT_BASE_CACHE.get(key)
    if master is not None:
        return master.copy()
    pitch = max(8, min(12, h // 36))
    cols = max(1, w // pitch)
    rows = max(1, h // pitch)
    ox = (w - cols * pitch) // 2
    oy = (h - rows * pitch) // 2
    img = Image.new("RGB", (w, h), (3, 5, 9))
    d = ImageDraw.Draw(img)
    off = _mix((10, 14, 22), color, 0.05)
    r_off = max(1, pitch * 0.20)
    for r in range(rows):
        cy = oy + r * pitch + pitch / 2.0
        for c in range(cols):
            cx = ox + c * pitch + pitch / 2.0
            d.ellipse([cx - r_off, cy - r_off, cx + r_off, cy + r_off], fill=off)
    if len(_DOT_BASE_CACHE) > 8:
        _DOT_BASE_CACHE.clear()
    _DOT_BASE_CACHE[key] = img
    return img.copy()


def _render_dotmatrix(w: int, h: int, cur, opts: dict) -> Image.Image:
    """点阵屏：大字渲染到小尺寸灰度图后按网格采样成圆点阵（间距 8~12px）。"""
    img = _dot_base(w, h, opts["color"])
    d = ImageDraw.Draw(img)
    color = opts["color"]
    show_date = bool(opts.get("clock_show_date")) and cur is not None
    groups, suffix = _clock_digits(cur, opts)
    time_text = CLOCK_MSG_TIME_UNAVAILABLE if cur is None else ":".join(groups)
    pitch = max(8, min(12, h // 36))
    cols = max(1, w // pitch)
    rows = max(1, h // pitch)
    ox = (w - cols * pitch) // 2
    oy = (h - rows * pitch) // 2

    # 高分辨率灰度字模（按 textbbox 裁剪成紧凑字模）
    size = max(12, int(round(h * 0.72)))
    font = _style_font(opts, "dotmatrix", size, True)
    if font is None:
        raise RuntimeError(CLOCK_MSG_NO_FONT)
    probe = ImageDraw.Draw(Image.new("L", (8, 8), 0))
    bb = probe.textbbox((0, 0), time_text, font=font)
    cw = max(1, bb[2] - bb[0])
    ch = max(1, bb[3] - bb[1])
    crop = Image.new("L", (cw, ch), 0)
    ImageDraw.Draw(crop).text((-bb[0], -bb[1]), time_text, font=font, fill=255)
    max_w_cells = int(cols * 0.90)
    target_h_cells = int(rows * (0.60 if show_date else 0.76))
    max_h_cells = rows if not show_date else int(rows * 0.64)
    target_h_cells = max(6, min(target_h_cells, max_h_cells))
    natural_w_cells = int(round(cw * target_h_cells / max(1, ch)))
    target_w_cells = max(4, min(max_w_cells, natural_w_cells))
    # 若宽度仍超出，进一步压缩高度保持比例
    if natural_w_cells > max_w_cells:
        target_h_cells = max(6, int(round(target_h_cells * max_w_cells / natural_w_cells)))
    small = Image.new("L", (cols, rows), 0)
    resized = crop.resize((target_w_cells, target_h_cells),
                          Image.Resampling.LANCZOS)
    gx = max(0, (cols - target_w_cells) // 2)
    gy = int(round((rows - target_h_cells) * (0.44 if show_date else 0.50)))
    gy = max(0, min(rows - target_h_cells, gy))
    small.paste(resized, (gx, gy))
    pix = small.load()
    r_on = max(2, int(round(pitch * 0.36)))
    lit = _mix(color, (255, 255, 255), 0.08)
    for r in range(rows):
        cy = oy + r * pitch + pitch / 2.0
        for c in range(cols):
            if pix[c, r] >= 58:
                cx = ox + c * pitch + pitch / 2.0
                d.ellipse([cx - r_on, cy - r_on, cx + r_on, cy + r_on], fill=lit)
    # 日期开启时清出底部小条，避免点阵与日期重叠
    if show_date:
        d.rectangle([0, int(h * 0.83), w, h], fill=(4, 6, 11))
    _draw_suffix(d, suffix, opts, w, h, "dotmatrix", color)
    _draw_date(d, cur, opts, w, h, "dotmatrix", color)
    return img


# ───────────────────────────── 6. glass 玻璃拟态 ─────────────────────────────
def _glass_bg(w: int, h: int, color):
    """玻璃拟态背景缓存：暗底 + 柔光色斑（每帧 copy）。"""
    key = (w, h, color)
    master = _GLASS_BG_CACHE.get(key)
    if master is not None:
        return master.copy()
    base = _draw_background(w, h).convert("RGBA")
    overlay = Image.new("RGBA", (w, h), (0, 0, 0, 0))
    od = ImageDraw.Draw(overlay)
    c1 = color + (54,)
    c2 = (76, 120, 255, 34)
    od.ellipse([-int(w * 0.10), -int(h * 0.45), int(w * 0.55), int(h * 0.85)], fill=c1)
    od.ellipse([int(w * 0.55), -int(h * 0.25), int(w * 1.08), int(h * 0.75)], fill=c2)
    overlay = overlay.filter(ImageFilter.GaussianBlur(radius=max(8, int(h * 0.10))))
    master = Image.alpha_composite(base, overlay).convert("RGB")
    if len(_GLASS_BG_CACHE) > 8:
        _GLASS_BG_CACHE.clear()
    _GLASS_BG_CACHE[key] = master
    return master.copy()


def _render_glass(w: int, h: int, cur, opts: dict) -> Image.Image:
    """玻璃拟态：半透明圆角卡片 + 顶部高光 + 内部柔光 + 大字时间。"""
    color = opts["color"]
    base = _glass_bg(w, h, color)
    show_date = bool(opts.get("clock_show_date")) and cur is not None
    groups, suffix = _clock_digits(cur, opts)
    time_text = CLOCK_MSG_TIME_UNAVAILABLE if cur is None else ":".join(groups)

    mx = max(8, int(round(w * 0.035)))
    my = max(6, int(round(h * 0.065)))
    card = [mx, my, w - mx, h - my]
    radius = max(10, int(round(h * 0.085)))
    overlay = Image.new("RGBA", (w, h), (0, 0, 0, 0))
    od = ImageDraw.Draw(overlay)
    od.rounded_rectangle(card, radius=radius,
                         fill=(min(255, color[0] // 2 + 18),
                               min(255, color[1] // 2 + 22),
                               min(255, color[2] // 2 + 30), 76),
                         outline=color + (128,),
                         width=max(1, int(round(h * 0.006))))
    # 顶部高光边 + 内部柔光
    inset = max(4, int(round(h * 0.020)))
    od.rounded_rectangle([card[0] + inset, card[1] + inset,
                          card[2] - inset, card[3] - inset],
                         radius=max(6, radius - inset // 2),
                         fill=(255, 255, 255, 12))
    od.line([(card[0] + radius, card[1] + 3), (card[2] - radius, card[1] + 3)],
            fill=(255, 255, 255, 95), width=max(1, int(round(h * 0.006))))
    img = Image.alpha_composite(base.convert("RGBA"), overlay).convert("RGB")
    d = ImageDraw.Draw(img)

    pad_x = max(18, int(round(w * 0.045)))
    max_w_px = (card[2] - card[0]) - 2 * pad_x
    ratio = 0.64 if show_date else 0.70
    font, tw, th, bb, _size = _fit_text(d, time_text, opts, "glass", w, h,
                                        ratio, max_w_ratio=0.88, bold=True,
                                        max_w_px=max_w_px)
    if tw > max_w_px + 2:
        return placeholder_frame(w, h)
    cy = h * (0.43 if show_date else 0.50)
    core = _mix(color, (255, 255, 255), 0.28)
    _draw_centered(d, time_text, font, w / 2.0, cy, core, tw, th, bb)
    _draw_suffix(d, suffix, opts, w, h, "glass", color,
                 right=card[2] - 22, top=card[1] + 18)
    if show_date:
        _draw_date(d, cur, opts, w, h, "glass", color,
                   cy=card[3] - h * 0.095, max_w_px=max_w_px)
    return img


STYLE_RENDERERS = {
    "classic": _render_classic,
    "flip": _render_flip,
    "segment": _render_segment,
    "neon": _render_neon,
    "dotmatrix": _render_dotmatrix,
    "glass": _render_glass,
}


def render_clock(width: int = 960, height: int = 360, now=None,
                 cfg=None) -> Image.Image:
    """渲染大屏时钟一帧（960x360 逻辑画布，6 种桌搭样式）。

    - 默认不显示日期，时间垂直居中占满画布主体（字号约 h*0.55~0.72，按样式自适应）；
    - clock_show_date 勾选时才在下方补一行小日期；
    - 秒开关 / 24h·12h / 主色 / 字体 / 样式均由 cfg 控制；
    - 任意样式异常回退 classic，仍异常则纯色占位帧，绝不抛异常。
    """
    w, h = _safe_size(width, height)
    try:
        opts = _clock_opts(cfg)
        cur = _resolve_now(now)
        time_key = format_clock_time(cur, cfg)
        date_key = format_clock_date(cur, cfg) if opts["clock_show_date"] else ""
        cache_key = (
            w, h, opts["clock_style"], opts["clock_font_effective"],
            opts["clock_color_hex"], opts["clock_24h"], opts["clock_show_seconds"],
            opts["clock_show_date"], time_key, date_key, cur is None,
        )
        cached = _CLOCK_CACHE.get(cache_key)
        if cached is not None:
            return cached.copy()
        renderer = STYLE_RENDERERS.get(opts["clock_style"], _render_classic)
        try:
            img = renderer(w, h, cur, opts)
            if img is None or img.size != (w, h):
                raise RuntimeError("invalid clock frame size")
            if len(_CLOCK_CACHE) >= _CLOCK_CACHE_MAX:
                _CLOCK_CACHE.clear()
            # 存原图不额外 copy（miss 路径零额外开销）；命中时返回 copy 防调用方就地修改
            _CLOCK_CACHE[cache_key] = img
            return img
        except Exception:
            # 任意样式异常回退 classic；auto 字体按 classic 推荐字体解析
            fb_opts = dict(opts)
            fb_opts["clock_style"] = "classic"
            if fb_opts.get("clock_font") == "auto":
                eff = CLOCK_AUTO_FONT.get("classic", "bahnschrift")
                fb_opts["clock_font_effective"] = eff
                fb_opts["font_path"] = CLOCK_FONT_FILES.get(eff, "")
            return _render_classic(w, h, cur, fb_opts)
    except Exception:
        try:
            return placeholder_frame(w, h)
        except Exception:
            return Image.new("RGB", (960, 360), _BG_TOP)
