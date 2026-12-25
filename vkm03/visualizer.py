"""R7 全屏拾音灯渲染器：整屏音频可视化（逻辑 960x360 → 旋转后物理 360x960）。

视觉：
  - 整屏频谱柱（64 根，沿逻辑画布 960 宽铺开；cw 旋转后在物理竖屏上是一条竖向灯带）
  - LED 分段（4px 亮 + 1px 暗缝）+ 柱顶热白帽 + 白色峰值保持帽 + 基线倒影/光带
  - 节拍脉冲：低频能量快起慢落，驱动柱体亮度与背景泛光（不改变柱高，柱高完全由频谱驱动）
  - 三种配色：
      single   单色（audio_color）
      gradient 双色渐变（audio_color → audio_color2，沿横向）
      rainbow  彩虹（色相沿频段横向铺开；audio_rainbow_flow 开启时随时间整体流动）
  - 无可用音源（snapshot 为 None）时居中显示 N/A + 副标题，不崩溃
  - 纯 numpy 向量化渲染（单帧数毫秒），不阻塞推流主循环

数据：snapshot 为 vkm03.audio.AudioMonitor.snapshot() 的快照 dict
（level/peak/bass/mid/high + 64 段 spectrum）。旧快照 / mock 无 spectrum 时
用 audio.synth_spectrum 从三频段合成。

MIT License.
"""

from __future__ import annotations

import math
import os
import zlib

import numpy as np
from PIL import Image, ImageChops, ImageDraw

from .capture import rotate_image
from .config import normalize_color, hex_to_rgb
from .touch import logical_disc_geom

LOGICAL_W, LOGICAL_H = 960, 360
PALETTES = ("single", "gradient", "rainbow")
SEG_H = 5                      # LED 段高（逻辑像素）：4 亮 + 1 暗缝
RAINBOW_FLOW_SPEED = 0.15      # 彩虹流动速度（圈/秒）
DEFAULT_COLOR1 = "#FF375F"
DEFAULT_COLOR2 = "#0A84FF"


# ───────────────────────────── 颜色工具 ──────────────────────────────────────

def hsv_to_rgb(h, s: float = 0.88, v: float = 1.0) -> np.ndarray:
    """向量化 HSV→RGB：h 为 0~1 数组（可广播），s/v 标量或数组；返回 (..., 3) float32 0~1。"""
    h = np.mod(np.asarray(h, dtype=np.float32), 1.0) * 6.0
    i = np.floor(h).astype(np.int32)
    f = (h - i).astype(np.float32)
    p = v * (1.0 - s)
    q = v * (1.0 - s * f)
    t = v * (1.0 - s * (1.0 - f))
    i = np.mod(i, 6)
    z = np.zeros_like(f)
    r = np.choose(i, [v + z, q, p + z, p + z, t, v + z])
    g = np.choose(i, [t, v + z, v + z, q, p + z, p + z])
    b = np.choose(i, [p + z, p + z, t, v + z, v + z, q])
    return np.stack([r, g, b], axis=-1).astype(np.float32)


# ───────────────────────────── R9：缓动 / 调色板 ─────────────────────────────
# 缓动曲线来自 emil-design-eng / animate：
#   --ease-out      cubic-bezier(0.23, 1, 0.32, 1)  入场/出场（快起慢收）
#   --ease-in-out   cubic-bezier(0.77, 0, 0.175, 1) 屏幕内移动/跳转
# 用 257 点 LUT + 线性插值逼近，不用线性插值冒充缓动。

def _bezier_lut(x1: float, y1: float, x2: float, y2: float, n: int = 257) -> np.ndarray:
    xs = np.linspace(0.0, 1.0, n, dtype=np.float64)
    out = np.empty(n, dtype=np.float64)
    for k, x in enumerate(xs):
        lo, hi = 0.0, 1.0
        for _ in range(26):
            mid = (lo + hi) * 0.5
            bx = 3.0 * (1.0 - mid) ** 2 * mid * x1 + 3.0 * (1.0 - mid) * mid * mid * x2 + mid ** 3
            if bx < x:
                lo = mid
            else:
                hi = mid
        t = (lo + hi) * 0.5
        out[k] = 3.0 * (1.0 - t) ** 2 * t * y1 + 3.0 * (1.0 - t) * t * t * y2 + t ** 3
    out[0] = 0.0
    out[-1] = 1.0
    return out.astype(np.float32)


_EASE_OUT_LUT = _bezier_lut(0.23, 1.0, 0.32, 1.0)
_EASE_INOUT_LUT = _bezier_lut(0.77, 0.0, 0.175, 1.0)


def _lut_eval(lut: np.ndarray, x: float) -> float:
    if x != x:
        x = 0.0
    x = 0.0 if x < 0.0 else (1.0 if x > 1.0 else float(x))
    f = x * 256.0
    i = int(f)
    if i >= 256:
        return 1.0
    fr = f - i
    return float(lut[i] * (1.0 - fr) + lut[i + 1] * fr)


def ease_out(x: float) -> float:
    """强 ease-out（cubic-bezier(0.23,1,0.32,1)）：入场/出场/内容推进。"""
    return _lut_eval(_EASE_OUT_LUT, x)


def ease_in_out(x: float) -> float:
    """强 ease-in-out（cubic-bezier(0.77,0,0.175,1)）：屏幕内移动/seek 跳转。"""
    return _lut_eval(_EASE_INOUT_LUT, x)


def _smoothstep(a: float, b: float, x: float) -> float:
    if b == a:
        return 0.0 if x < a else 1.0
    t = (x - a) / (b - a)
    t = 0.0 if t < 0.0 else (1.0 if t > 1.0 else float(t))
    return t * t * (3.0 - 2.0 * t)


# R9 彩虹色板“Aurora”：Apple/Linear 风格的收敛饱和度（S 0.46~0.60, V 0.84~0.97），
# 暖色区（黄绿）快速带过、冷色区（青/蓝/紫/玫红）更饱满；避免 R8 纯 HSV 全饱和的廉价感。
# 锚点 (hue, sat, val) 按色相升序；循环铺满整轮色相。
_AURORA_HUE_STOPS = (
    (0.055, 0.56, 0.97),   # 珊瑚橙
    (0.105, 0.55, 0.93),   # 暖金
    (0.430, 0.50, 0.86),   # 薄荷
    (0.505, 0.58, 0.84),   # 青绿
    (0.575, 0.60, 0.94),   # 天蓝
    (0.640, 0.56, 0.96),   # 靛蓝
    (0.715, 0.52, 0.94),   # 紫罗兰
    (0.790, 0.48, 0.90),   # 兰紫
    (0.895, 0.50, 0.90),   # 玫红
    (0.945, 0.48, 0.93),   # 粉玫
    (0.985, 0.46, 0.96),   # 浅玫瑰
)


def _build_aurora_lut(n: int = 1024) -> np.ndarray:
    import colorsys
    stops = list(_AURORA_HUE_STOPS)
    lut = np.zeros((n + 1, 3), dtype=np.float32)
    for i in range(n):
        h = i / float(n)
        # 找 h 所在区间（跨 1.0 回绕）
        lo = stops[-1]
        hi = stops[0]
        for k in range(len(stops) - 1):
            if stops[k][0] <= h <= stops[k + 1][0]:
                lo, hi = stops[k], stops[k + 1]
                break
        if lo[0] <= hi[0]:
            span = hi[0] - lo[0]
            t = 0.0 if span <= 1e-9 else (h - lo[0]) / span
        else:  # 回绕区间（末锚点 → 首锚点 + 1.0）
            span = (hi[0] + 1.0) - lo[0]
            t = 0.0 if span <= 1e-9 else ((h if h >= lo[0] else h + 1.0) - lo[0]) / span
        s = lo[1] + (hi[1] - lo[1]) * t
        v = lo[2] + (hi[2] - lo[2]) * t
        r, g, b = colorsys.hsv_to_rgb(h, s, v)
        lut[i] = (r, g, b)
    lut[n] = lut[0]
    return lut


_AURORA_LUT = _build_aurora_lut()


def aurora_rgb(hue) -> np.ndarray:
    """Aurora 彩虹色板按色相（0~1，可广播数组）取 RGB，返回 (..., 3) float32 0~1。"""
    h = np.mod(np.asarray(hue, dtype=np.float32), 1.0)
    f = h * 1024.0
    i0 = np.floor(f).astype(np.int32)
    np.clip(i0, 0, 1023, out=i0)
    fr = (f - i0)[..., None]
    return (_AURORA_LUT[i0] * (1.0 - fr) + _AURORA_LUT[i0 + 1] * fr).astype(np.float32)


def _options(cfg) -> dict:
    """从完整配置（或 None）提取拾音灯配色选项，全部容错回退默认。"""
    c = cfg if isinstance(cfg, dict) else {}
    pal = c.get("audio_palette")
    if pal not in PALETTES:
        pal = "single"
    c1_hex = normalize_color(c.get("audio_color") or DEFAULT_COLOR1, DEFAULT_COLOR1)
    c2_hex = normalize_color(c.get("audio_color2") or DEFAULT_COLOR2, DEFAULT_COLOR2)
    c1 = np.asarray(hex_to_rgb(c1_hex, DEFAULT_COLOR1), dtype=np.float32) / 255.0
    c2 = np.asarray(hex_to_rgb(c2_hex, DEFAULT_COLOR2), dtype=np.float32) / 255.0
    flow = bool(c.get("audio_rainbow_flow", True))
    return {"palette": pal, "c1": c1, "c2": c2, "flow": flow,
            "c1_hex": c1_hex, "c2_hex": c2_hex}


def _clamp01(v) -> float:
    try:
        f = float(v)
    except (TypeError, ValueError):
        return 0.0
    if f != f:  # NaN
        return 0.0
    return max(0.0, min(1.0, f / 100.0))


def _valid_snapshot(snap) -> bool:
    """快照是否可用：必须是含数字 level 的 dict（None / {} / 垃圾 → N/A）。"""
    if not isinstance(snap, dict) or "level" not in snap:
        return False
    try:
        lv = float(snap.get("level"))
    except (TypeError, ValueError):
        return False
    return lv == lv  # NaN 视为不可用 → N/A


def _spectrum_bars(snap: dict, n: int) -> np.ndarray:
    """取 n 根柱的频谱值（0~100）。

    优先用快照里的 spectrum（64 段，重采样到 n 根）；没有/脏值时用
    audio.synth_spectrum 从 level/bass/mid/high 合成。
    """
    spec = snap.get("spectrum")
    arr = None
    if isinstance(spec, (list, tuple, np.ndarray)) and len(spec) >= 4:
        try:
            a = np.asarray(spec, dtype=np.float32).ravel()
            a = np.nan_to_num(a, nan=0.0, posinf=0.0, neginf=0.0)
            a = np.clip(a, 0.0, 100.0)
            if a.size == n:
                arr = a
            elif a.size > 1:
                xp = np.linspace(0.0, 1.0, a.size, dtype=np.float32)
                xq = np.linspace(0.0, 1.0, n, dtype=np.float32)
                arr = np.interp(xq, xp, a).astype(np.float32)
        except Exception:
            arr = None
    if arr is None:
        from .audio import synth_spectrum
        try:
            arr = np.asarray(synth_spectrum(snap, n), dtype=np.float32)
        except Exception:
            arr = np.zeros(n, dtype=np.float32)
    return np.clip(np.asarray(arr, dtype=np.float32).ravel()[:n], 0.0, 100.0)


# ───────────────────────────── 几何预计算 ────────────────────────────────────

class _Geometry:
    """与分辨率相关的静态坐标/背景缓存（同一尺寸只算一次）。R9 视觉重做。"""

    def __init__(self, width: int, height: int):
        w, h = int(width), int(height)
        self.w, self.h = w, h
        n = max(8, min(72, int(round(w / 15.0))))
        self.n_bars = n
        # R8 修复保留：频谱柱填满逻辑画布整宽（pad=0，cw 旋转后物理竖屏最下方无黑边）
        self.pad = 0.0
        usable = max(4.0, float(w))
        self.step = usable / n
        gap = max(2, int(round(self.step * 0.27)))     # 柱间暗缝（内部 4px/960w）
        self.bar_w = max(2, int(round(self.step)) - gap)
        self.base_y = h - max(8, int(round(h * 0.085)))
        self.top = max(4, int(round(h * 0.05)))
        self.max_h = float(max(1, self.base_y - self.top))
        self.refl_h = int(max(0, min(h - self.base_y - 2, max(4, int(round(h * 0.08))))))

        # 每列所属柱（-1 = 柱间隙）与外侧光晕列
        col_bar = np.full(w, -1, dtype=np.int32)
        halo_cols = np.zeros(w, dtype=bool)
        self.bar_x0 = []
        self.bar_x1 = []
        for i in range(n):
            c0 = int(round(i * self.step))
            c1 = int(round((i + 1) * self.step))
            # 首柱左缘贴 0、末柱右缘贴 w；暗缝只出现在柱与柱之间
            x0 = c0 + (gap // 2 if i > 0 else 0)
            x1 = c1 - ((gap - gap // 2) if i < n - 1 else 0)
            x0 = max(0, min(w - 1, x0))
            x1 = max(x0 + 1, min(w, x1))
            col_bar[x0:x1] = i
            halo_cols[max(0, x0 - 5):min(w, x1 + 5)] = True
            self.bar_x0.append(x0)
            self.bar_x1.append(x1)
        self.col_bar = col_bar
        self.bar_cols = col_bar >= 0
        self.halo_cols = halo_cols
        self.bar_x_frac = np.clip(
            (np.arange(w, dtype=np.float32) - self.pad) / usable, 0.0, 1.0)

        # R9 柱体玻璃质感 x 剖面：bar_u(-1..1 柱内)、高光条（左侧 1/4 柔光带）、外缘暗角
        bar_u = np.zeros(w, dtype=np.float32)
        bar_spec = np.zeros(w, dtype=np.float32)
        bar_edge = np.zeros(w, dtype=np.float32)
        for i in range(n):
            x0, x1 = self.bar_x0[i], self.bar_x1[i]
            bw = max(1, x1 - x0)
            u = ((np.arange(x0, x1, dtype=np.float32) + 0.5 - x0) / float(bw)) * 2.0 - 1.0
            bar_u[x0:x1] = u
            bar_spec[x0:x1] = np.exp(-((u + 0.42) / 0.24) ** 2)
            bar_edge[x0:x1] = np.clip((np.abs(u) - 0.78) / 0.22, 0.0, 1.0)
        self.bar_u = bar_u
        self.bar_spec = bar_spec
        self.bar_edge = bar_edge
        # R28：预计算 x 剖面与按变体的 gloss 系数，避免每帧/每柱重复算术
        self.bar_xprof = 1.0 + 0.26 * bar_spec - 0.24 * bar_edge
        self.bar_spec_v1 = bar_spec * 0.105
        self.bar_spec_v2 = bar_spec * 0.060
        self.bar_spec_v1n = bar_spec * (0.105 * 0.78)
        self.bar_spec_v2n = bar_spec * (0.060 * 0.87)
        self.dy_rows_all = np.arange(self.base_y, 0, -1, dtype=np.float32)

        # y 网格：dy > 0 在基线上方，dy = 0 基线行，dy < 0 倒影区
        y_idx = np.arange(h, dtype=np.float32)
        self.dy = (self.base_y - y_idx).astype(np.float32)[:, None]          # (h,1)
        dy_int = (self.base_y - np.arange(h, dtype=np.int32))
        self.seg_on = (((dy_int % SEG_H) != 0) & (dy_int >= 1))[:, None]     # (h,1) 兼容保留
        self.refl_rows = np.arange(1, self.refl_h + 1, dtype=np.float32)     # (R,)
        self.refl_seg = (((self.refl_rows.astype(np.int32) % SEG_H) != 0)
                         & (self.refl_rows <= max(0, h - self.base_y - 2)))[:, None]

        # R10 干净深空底：极暗蓝黑竖向微渐变，无星云/泛光/暗角（柱体周围不发光）
        yy = np.linspace(0.0, 1.0, h, dtype=np.float32)[:, None]
        top_c = np.array([0.0045, 0.0060, 0.0105], dtype=np.float32)
        bot_c = np.array([0.0105, 0.0140, 0.0240], dtype=np.float32)
        grad = top_c[None, None, :] * (1.0 - yy[..., None]) + bot_c[None, None, :] * yy[..., None]
        self.bg = np.broadcast_to(grad, (h, w, 3)).astype(np.float32).copy()


_FONT_CACHE: dict[tuple[int, bool], object] = {}


def _cached_font(size: int, bold: bool = False):
    """缓存字体对象（N/A 文本每帧复用，避免重复加载 ttc 的几毫秒开销）。"""
    key = (int(size), bool(bold))
    f = _FONT_CACHE.get(key)
    if f is not None:
        return f
    try:
        from .monitor_panel import _font
        f = _font(int(size), bold=bool(bold))
    except Exception:
        try:
            from PIL import ImageFont
            f = ImageFont.load_default()
        except Exception:
            f = None
    if f is not None:
        _FONT_CACHE[key] = f
    return f


# ───────────────────────────── 渲染器 ────────────────────────────────────────

class FullAudioVisualizer:
    """R10 整屏频谱渲染器：干净暗底 + 高饱和玻璃柱 + 无周围发光。

    variant:
      v1 "Neon Clean"（推荐）：高饱和 HSV 色板 + 半透明玻璃柱（高光条/热白帽/圆角收口）
         + 克制倒影 + 峰值帽；背景与柱体周围无任何泛光/光晕
      v2 "Flat Satin"：更实心、更少高光的平绒玻璃柱（同一干净暗底、无发光）
    """

    def __init__(self, variant: str = "v1"):
        self.variant = "v2" if str(variant).strip().lower() == "v2" else "v1"
        self._geo_cache: dict[tuple[int, int], _Geometry] = {}
        self._peaks: np.ndarray | None = None
        self._pulse = 0.0
        self._last_t: float | None = None
        self._fbuf: np.ndarray | None = None
        self._vgrad_cache: dict = {}
        self._bbody_cache: dict = {}

    def reset(self) -> None:
        self._peaks = None
        self._pulse = 0.0
        self._last_t = None
        self._vgrad_cache.clear()
        self._bbody_cache.clear()

    # ---- 入口 ----
    def render(self, width: int, height: int, snapshot, cfg=None, t: float = 0.0) -> Image.Image:
        """渲染一帧全屏拾音灯（逻辑 width x height，通常 960x360）。失败安全。"""
        opts = _options(cfg)
        try:
            t = float(t)
            if t != t:
                t = 0.0
        except (TypeError, ValueError):
            t = 0.0
        try:
            if not _valid_snapshot(snapshot):
                return self._render_na(width, height, opts, t)
            return self._render_active(width, height, snapshot, opts, t)
        except Exception:
            try:
                return self._render_na(width, height, opts, t)
            except Exception:
                return Image.new("RGB", (int(width), int(height)), (5, 7, 12))

    def _geo(self, width: int, height: int) -> _Geometry:
        key = (int(width), int(height))
        g = self._geo_cache.get(key)
        if g is None:
            g = _Geometry(*key)
            if len(self._geo_cache) > 6:
                self._geo_cache.clear()
            self._geo_cache[key] = g
        return g

    def _dt(self, t: float) -> float:
        dt = 0.0 if self._last_t is None else max(0.0, t - self._last_t)
        self._last_t = t
        return min(dt, 0.5)

    # ---- 配色 ----
    @staticmethod
    def _palette_cols(g: _Geometry, opts: dict, t: float) -> np.ndarray:
        pal = opts["palette"]
        w = g.w
        if pal == "rainbow":
            # R10：撤销 R9 Aurora 收敛色板，改回高饱和 HSV（S 0.94 / V 1.0）
            flow = RAINBOW_FLOW_SPEED * t if opts["flow"] else 0.0
            hue = np.mod(g.bar_x_frac + flow, 1.0).astype(np.float32)
            rgb = hsv_to_rgb(hue, 0.94, 1.0)
        elif pal == "gradient":
            # 余弦缓入缓出：两端更稳，中间过渡更柔（无生硬折线）
            tx = (0.5 - 0.5 * np.cos(np.pi * g.bar_x_frac))[:, None].astype(np.float32)
            rgb = opts["c1"][None, :] * (1.0 - tx) + opts["c2"][None, :] * tx
        else:
            rgb = np.broadcast_to(opts["c1"][None, :], (w, 3)).copy()
        return rgb.astype(np.float32)

    # ---- 有声渲染 ----
    def _render_active(self, width: int, height: int, snap: dict,
                       opts: dict, t: float) -> Image.Image:
        g = self._geo(width, height)
        n = g.n_bars

        spec = _spectrum_bars(snap, n)                 # (n,) 0~100
        v = np.clip(spec / 100.0, 0.0, 1.0).astype(np.float32)
        lvl = _clamp01(snap.get("level", 0.0))
        bass = _clamp01(snap.get("bass", 0.0))

        # 节拍脉冲：低频快起慢落（从当前值衰减，可被打断），只驱动柱体亮度，不改变柱高
        dt = self._dt(t)
        if dt > 0:
            self._pulse = max(bass, self._pulse * math.exp(-dt / 0.16))
        else:
            self._pulse = max(bass, self._pulse)
        pulse = float(min(1.0, max(0.0, self._pulse)))

        # 峰值保持帽：随 t 缓慢回落，始终不低于当前柱高
        if self._peaks is None or self._peaks.shape != (n,):
            self._peaks = v.copy()
        else:
            if dt > 0:
                self._peaks = np.maximum(self._peaks - 0.45 * dt, 0.0)
            self._peaks = np.maximum(self._peaks, v)
        peaks = self._peaks

        # 柱高（像素）：轻微 gamma 让低电平更可见；纯静音柱保留 0px（只画 idle 灯点）
        v_disp = np.power(v, 1.15)
        heights = np.where(v > 0.004,
                           2.0 + v_disp * (g.max_h - 2.0), 0.0).astype(np.float32)
        bar_idx = np.clip(g.col_bar, 0, n - 1)
        col_h = np.where(g.col_bar >= 0, heights[bar_idx], 0.0).astype(np.float32)
        col_alive = g.bar_cols & (col_h > 0.0)

        col_rgb = self._palette_cols(g, opts, t)       # (w,3) 0~1
        avg_rgb = (col_rgb[g.bar_cols].mean(axis=0) if g.bar_cols.any()
                   else col_rgb.mean(axis=0))

        # R28：复用 scratch 帧缓冲（np.copyto 远快于 g.bg.copy 的整帧分配）
        if self._fbuf is None or self._fbuf.shape != g.bg.shape:
            self._fbuf = np.empty_like(g.bg)
        img = self._fbuf
        np.copyto(img, g.bg)
        dy = g.dy                                      # (h,1)
        # R10：无周围发光（撤销极光泛光/地平线柔光/柱顶光晕）；节拍只驱动柱体亮度
        boost = 0.78 + 0.44 * pulse

        # 2) 主柱体：逐柱只处理柱内区域（干净高饱和玻璃柱，周围无光晕）
        by0 = g.base_y
        pl = 0.92 + 0.08 * pulse
        is_v1 = self.variant == "v1"
        um = 0.22 if is_v1 else 0.13
        spec_map = g.bar_spec_v1n if is_v1 else g.bar_spec_v2n
        inv_p = 1.0 - um
        color_sig = zlib.crc32(col_rgb.tobytes())
        body_common = (is_v1, round(boost, 4), round(pl, 4), color_sig)
        for i in range(n):
            hi_f = float(heights[i])
            if hi_f <= 0.5:
                continue
            hh_i = int(math.floor(hi_f))
            if hh_i < 1:
                continue
            hh_i = min(hh_i, by0)
            x0, x1 = g.bar_x0[i], g.bar_x1[i]
            bw = x1 - x0
            if bw < 1:
                continue

            # 主体：玻璃竖向渐变 × x 剖面（高光条/外缘暗角）× 节拍 boost
            # R28：预计算剖面/extract；body 直接含 inv_p，减少整柱临时数组与遍历
            # R28：按柱号/高度/节拍/配色缓存整柱 body（静态/重复高度直接复用）
            bkey = (body_common, i, hi_f, hh_i)
            body = self._bbody_cache.get(bkey)
            if body is None:
                vkey = (is_v1, hh_i, hi_f)
                vgrad = self._vgrad_cache.get(vkey)
                dy_rows = g.dy_rows_all[by0 - hh_i:by0]
                frac = dy_rows / max(hi_f, 1.0)
                if vgrad is None:
                    if is_v1:
                        vgrad = (0.50 + 0.25 * (frac * np.sqrt(frac))
                                 + 0.16 * np.exp(-((1.0 - frac) / 0.085) ** 2))
                    else:
                        vgrad = (0.57 + 0.23 * np.power(frac, 1.3)
                                 + 0.09 * np.exp(-((1.0 - frac) / 0.10) ** 2))
                    if len(self._vgrad_cache) >= 512:
                        self._vgrad_cache.clear()
                    self._vgrad_cache[vkey] = vgrad
                xprof = g.bar_xprof[x0:x1]
                shade = vgrad[:, None] * xprof[None, :]
                shade *= (boost * inv_p)
                fclip = frac * 1.35
                np.minimum(fclip, 1.0, out=fclip)
                gloss = spec_map[x0:x1][None, :] * fclip[:, None]
                cs = col_rgb[x0:x1]
                body = np.empty((hh_i, bw, 3), dtype=np.float32)
                body[:, :, 0] = cs[None, :, 0] * shade + gloss
                body[:, :, 1] = cs[None, :, 1] * shade + gloss
                body[:, :, 2] = cs[None, :, 2] * shade + gloss * 0.86
                # 柱顶热白帽（顶部 2.2px：白 0.68 + 配色 0.36）
                cap_n = int(math.ceil(hh_i - hi_f + 2.2))
                if cap_n > 0:
                    if cap_n > hh_i:
                        cap_n = hh_i
                    cap_rgb = np.clip(cs * 0.36 + 0.68, 0.0, 1.0) * (pl * inv_p)
                    body[:cap_n, :, :] = cap_rgb[None, :, :]
                if len(self._bbody_cache) >= 512:
                    self._bbody_cache.clear()
                self._bbody_cache[bkey] = body
            sl = img[by0 - hh_i:by0, x0:x1, :]
            # 圆角收口：柱顶最上一行两侧外缘 1px 略收（保留底色/辉光，不出现硬直角）
            round_top = hh_i > (hi_f - 1.4)
            if round_top and bw > 2:
                tl = sl[0, 0, :].copy()
                tr = sl[0, -1, :].copy()
                sl *= um
                sl += body
                sl[0, 0, :] = tl
                sl[0, -1, :] = tr
            else:
                sl *= um
                sl += body

        # 4) 峰值保持帽：克制的 2px 半透明短横（悬在柱顶上方）
        peak_h = np.where(peaks > 0.004,
                          2.0 + np.power(peaks, 1.15) * (g.max_h - 2.0),
                          0.0).astype(np.float32)
        pcol_h = np.where(g.col_bar >= 0, peak_h[bar_idx], 0.0)[None, :]
        pmark = (g.bar_cols[None, :] & (pcol_h > col_h[None, :] + 2.5)
                 & (dy <= pcol_h) & (dy > pcol_h - 2.0))
        if pmark.any():
            ys, xs = np.nonzero(pmark)
            pc = np.clip(col_rgb[xs] * 0.30 + 0.66, 0.0, 1.0)
            img[ys, xs, :] = img[ys, xs, :] * 0.25 + pc * (0.75 * (0.86 + 0.10 * pulse))

        # 5) 静音柱：基线上方 3px 暗色余烬（保持整排结构）
        idle = g.bar_cols[None, :] & (col_h[None, :] <= 0.0) & (dy >= 1.0) & (dy <= 3.0)
        if idle.any():
            ys, xs = np.nonzero(idle)
            img[ys, xs, :] = col_rgb[xs] * (0.16 + 0.06 * pulse) + 0.012

        # 6) 基线：一行克制的基线（不做整片渐隐光带/泛光）
        by = g.base_y
        if 0 <= by < g.h:
            img[by, :, :] = img[by, :, :] * 0.58 + avg_rgb * (0.20 + 0.10 * pulse)

        # 7) 底部倒影：加色叠加、快速衰减（克制，且不向上扩散成光晕）
        R = int(g.refl_h)
        if R > 0:
            r = g.refl_rows[:R]                                  # (R,)
            r_col_h = np.minimum(col_h * 0.50, float(R))         # (w,)
            rmask = ((r[:, None] <= r_col_h[None, :]) & col_alive[None, :]
                     & g.bar_cols[None, :])
            amp = 0.19 if self.variant == "v1" else 0.11
            rfade = np.power(1.0 - r[:, None] / (R + 1.0), 2.0) * (amp * boost)
            y0 = g.base_y + 1
            y1 = min(g.h, y0 + R)
            rows = y1 - y0
            if rows > 0:
                wr = (rmask[:rows] * rfade[:rows]).astype(np.float32)
                img[y0:y1, :, :] += wr[:, :, None] * col_rgb[None, :, :]

        img *= 255.0
        img += 0.5
        np.clip(img, 0.0, 255.0, out=img)
        return Image.fromarray(img.astype(np.uint8), "RGB")

    # ---- 无音源 N/A ----
    def _render_na(self, width: int, height: int, opts: dict, t: float) -> Image.Image:
        g = self._geo(width, height)
        img = g.bg.copy()
        # 基线暗灯槽 + 柔和基线（冷蓝，不用配色）
        blue = np.array([0.38, 0.55, 0.84], dtype=np.float32)
        dy = g.dy
        slot = g.bar_cols[None, :] & (dy >= 1.0) & (dy <= 3.0)
        if slot.any():
            ys, xs = np.nonzero(slot)
            img[ys, xs, :] = blue * 0.16
        if 0 <= g.base_y < g.h:
            img[g.base_y, :, :] = img[g.base_y, :, :] * 0.62 + blue * 0.16

        base = Image.fromarray(
            np.clip(img * 255.0 + 0.5, 0.0, 255.0).astype(np.uint8), "RGB")
        return _draw_na_text(base, g.w, g.h, t)


def _draw_na_text(base: Image.Image, w: int, h: int, t: float) -> Image.Image:
    """在 base(RGB) 上叠加居中 N/A + 副标题 + 两侧短线（频谱与立方块 N/A 共用）。"""
    d = ImageDraw.Draw(base)
    breathe = 0.88 + 0.12 * math.sin(t * 2.2)
    white = (245, 247, 250)
    soft = (150, 200, 255)

    # 大号 N/A（居中偏上）
    f_big = _cached_font(max(20, int(h * 0.205)), True)
    if f_big is not None:
        bb = d.textbbox((0, 0), "N/A", font=f_big)
        tw, th = bb[2] - bb[0], bb[3] - bb[1]
        x = (w - tw) / 2.0 - bb[0]
        y = h * 0.42 - th / 2.0 - bb[1]
        d.text((x, y), "N/A", font=f_big,
               fill=tuple(int(c * breathe) for c in white))
    # 副标题
    f_sub = _cached_font(max(10, int(h * 0.050)))
    sub = "无可用音源 · NO AUDIO SOURCE"
    if f_sub is not None:
        bb = d.textbbox((0, 0), sub, font=f_sub)
        tw, th = bb[2] - bb[0], bb[3] - bb[1]
        x = (w - tw) / 2.0 - bb[0]
        y = h * 0.68 - th / 2.0 - bb[1]
        d.text((x, y), sub, font=f_sub,
               fill=tuple(int(c * (0.82 + 0.18 * breathe)) for c in soft))
    # 两侧短线装饰
    ly = int(h * 0.68)
    for sgn in (-1, 1):
        x0 = int(w / 2 + sgn * (w * 0.19))
        x1 = int(w / 2 + sgn * (w * 0.30))
        d.line([(min(x0, x1), ly), (max(x0, x1), ly)],
               fill=(60, 84, 122), width=1)
    return base


# ═════════════════════════ R8：音量立方块（volume_cubes） ═══════════════════════
# 只和音量大小（snapshot["level"]）有关，不使用频谱；每盏灯是带顶面高光/侧面阴影/
# 正面渐变的 3D 立方体，沿逻辑画布整宽铺开（cw 旋转后物理竖屏上是一条竖向灯带），
# 带底部倒影与底座泛光；点亮数量/亮度随 level 连续变化。配色沿用 single/gradient/
# rainbow + 主辅色 + 彩虹流动。无音源 → N/A；静音 → 暗色 idle 方块。

# ═════════════════════════ R17：扁平满屏音量块（volume_cubes 不分格） ═════════
# 用户要求「不分格版本去掉 3D 效果，使其视觉风格与分格版本保持统一，并且占满整个屏幕」：
#   - 逻辑 960×360 全幅铺满：x 0..960、y 0..360，无左右留白/上下边距/圆角/格缝；
#   - 与 volgrid 同一视觉语言：高饱和扁平实色、干净暗底、无高光/阴影/倒影/泛光/3D 棱面；
#   - 配色沿用 volgrid 同口径 single / gradient（余弦缓动）/ rainbow（Aurora + 流动）；
#   - 竖向明暗 0.90→0.73 与横向微亮 0.88→1.0 与 volgrid 一致；底格暗色同款；
#   - 仅由 snapshot["level"]（0~100）驱动：从左到右推进点亮（level=0 全暗底、50 左半亮、
#     100 全亮），不使用频谱；无音源 N/A 不崩；cw/ccw 物理朝向由 rotate_image 负责。
#   - 保留 VolumeCubesVisualizer / _BarGeometry / _CubesGeometry / render_volume_cubes
#     等名字与调用签名（variant 参数兼容保留但不再区分玻璃/金属材质）。

class _BarGeometry:
    """R17 扁平满屏音量块几何缓存（同一尺寸只算一次）。"""

    def __init__(self, width: int, height: int, variant: str = "glass"):
        w, h = int(width), int(height)
        self.w, self.h = w, h
        vv = str(variant).strip().lower()
        # 兼容旧 v1/v2 参数（旧测试/旧调用）；扁平渲染不再区分材质
        self.variant = "metal" if vv in ("v2", "metal") else "glass"
        # 全幅铺满：无左右留白、无上下边距
        self.x0, self.y0 = 0.0, 0.0
        self.x1, self.y1 = float(w), float(h)
        self.xs = np.arange(w, dtype=np.float32) + 0.5
        self.ys = np.arange(h, dtype=np.float32) + 0.5
        self.inside = np.ones((h, w), dtype=np.float32)
        # 与 volgrid 一致的底格暗色与竖向明暗 / 横向微亮
        self.idle_col = np.array([0.072, 0.086, 0.122], dtype=np.float32)
        fy = (self.ys / max(1.0, float(h)))[:, None]       # (h,1) 0..1（顶 0 → 底 1）
        fx = self.xs / max(1.0, float(w))                  # (w,)  0..1（左 0 → 右 1）
        self.shade = (0.90 - 0.17 * fy).astype(np.float32) * np.ones((h, w), dtype=np.float32)
        self.ramp = (0.88 + 0.12 * fx).astype(np.float32)
        self.shade_ramp255 = (self.shade * self.ramp[None, :] * 255.0).astype(np.float32)
        # 与 volgrid 完全同款的暗底：深空背景 + 底格暗色（未点亮/静音时整屏可见）
        yy = np.linspace(0.0, 1.0, h, dtype=np.float32)[:, None]
        xx = np.linspace(-1.0, 1.0, w, dtype=np.float32)[None, :]
        vig = (1.0 - 0.30 * np.abs(xx) ** 2.0).astype(np.float32)
        top_c = np.array([0.008, 0.011, 0.022], dtype=np.float32)
        bot_c = np.array([0.017, 0.024, 0.050], dtype=np.float32)
        grad = (top_c[None, None, :] * (1.0 - yy[..., None])
                + bot_c[None, None, :] * yy[..., None])
        neb = np.exp(-((xx / 0.85) ** 2.0 + ((yy - 0.68) / 0.42) ** 2.0)).astype(np.float32)
        neb_c = np.array([0.012, 0.018, 0.038], dtype=np.float32)
        bg = (grad * vig[..., None] + neb[..., None] * neb_c[None, None, :]).astype(np.float32)
        idle_m = (self.idle_col[None, None, :] * self.shade[..., None] * 255.0
                  ).astype(np.float32)
        self.idle_rgb255 = (bg * 255.0 + idle_m).astype(np.float32)
        self.xf = (self.xs / max(1.0, float(w))).astype(np.float32)  # 逐列位置（配色采样）


# 兼容旧 import（R8/R9/R10 验证脚本引用 _CubesGeometry）
_CubesGeometry = _BarGeometry


class VolumeCubesVisualizer:
    """R17 扁平满屏音量块渲染器：仅由 snapshot["level"] 驱动（不使用频谱）。"""

    def __init__(self, variant: str = "v1"):
        vv = str(variant).strip().lower()
        self.variant = "metal" if vv in ("v2", "metal") else "glass"
        self._geo_cache: dict[tuple[int, int], _BarGeometry] = {}

    def reset(self) -> None:
        self._geo_cache.clear()

    def render(self, width: int, height: int, snapshot, cfg=None, t: float = 0.0) -> Image.Image:
        opts = _options(cfg)
        try:
            t = float(t)
            if t != t:
                t = 0.0
        except (TypeError, ValueError):
            t = 0.0
        try:
            if not _valid_snapshot(snapshot):
                return self._render_na(width, height, opts, t)
            return self._render_active(width, height, snapshot, opts, t)
        except Exception:
            try:
                return self._render_na(width, height, opts, t)
            except Exception:
                return Image.new("RGB", (int(width), int(height)), (5, 7, 12))

    def _geo(self, width: int, height: int) -> _BarGeometry:
        key = (int(width), int(height))
        g = self._geo_cache.get(key)
        if g is None:
            g = _BarGeometry(*key, variant=self.variant)
            if len(self._geo_cache) > 6:
                self._geo_cache.clear()
            self._geo_cache[key] = g
        return g

    @staticmethod
    def _palette_cols(g: _BarGeometry, opts: dict, t: float) -> np.ndarray:
        """逐列取色（与 R16 volgrid 完全同一口径：single / gradient 余弦 / rainbow Aurora+流动）。"""
        xf = g.xf
        pal = opts["palette"]
        if pal == "rainbow":
            flow = RAINBOW_FLOW_SPEED * 0.55 * t if opts["flow"] else 0.0
            rgb = aurora_rgb(np.mod(xf * 0.96 + flow, 1.0))
        elif pal == "gradient":
            tx = (0.5 - 0.5 * np.cos(np.pi * xf))[:, None].astype(np.float32)
            rgb = opts["c1"][None, :] * (1.0 - tx) + opts["c2"][None, :] * tx
        else:
            rgb = np.broadcast_to(opts["c1"][None, :], (g.w, 3)).copy()
        return np.asarray(rgb, dtype=np.float32)

    def _compose(self, g: _BarGeometry, cols: np.ndarray, lvl: float) -> np.ndarray:
        """按 level(0~1) 合成整帧（0~255 float32）：左→右推进点亮，扁平无辉光。

        性能：每帧仅 (h,w,3) 的 3 组乘加（无 3D 面、无倒影/泛光/高光），单帧 ≤8ms。
        """
        a = np.clip(lvl * g.w - g.xs + 0.5, 0.0, 1.0).astype(np.float32)   # (w,) 左→右点亮剖面
        inv = (1.0 - a)[None, :]                                            # (1,w)
        col_a = (cols * a[:, None]).astype(np.float32)                      # (w,3)
        img = np.empty((g.h, g.w, 3), dtype=np.float32)
        shade = g.shade_ramp255
        idle = g.idle_rgb255
        for c in range(3):
            face = shade * col_a[:, c][None, :]
            face += idle[..., c] * inv
            img[..., c] = face
        return img

    @staticmethod
    def _to_image(img: np.ndarray) -> Image.Image:
        np.clip(img, 0.0, 255.0, out=img)
        img += 0.5
        np.clip(img, 0.0, 255.0, out=img)
        return Image.fromarray(img.astype(np.uint8), "RGB")

    def _render_active(self, width, height, snap, opts, t) -> Image.Image:
        g = self._geo(width, height)
        lvl = _clamp01(snap.get("level", 0.0))
        cols = self._palette_cols(g, opts, t)
        return self._to_image(self._compose(g, cols, lvl))

    def _render_na(self, width, height, opts, t) -> Image.Image:
        g = self._geo(width, height)
        cols = np.broadcast_to(np.array([0.38, 0.55, 0.84], dtype=np.float32)[None, :],
                               (g.w, 3)).copy()
        base = self._to_image(self._compose(g, cols, 0.0))
        return _draw_na_text(base, g.w, g.h, t)


# ═════════════════════════ R16：音量多格（volgrid） ═══════════════════════════
# 横屏逻辑 960×360 内 N=28 个圆角格从左到右铺满整宽（首格左缘≈0、末格右缘≈960），
# 格高占满逻辑高（上下各留 ~12px）。仅由 snapshot["level"]（0~100）驱动：
# 从左到右逐格点亮（level=0 全暗、level=100 全亮），不使用频谱；
# 配色沿用 single / gradient / rainbow（彩虹可选随时间流动）+ 主辅色；
# 无辉光晕染（格间为纯背景细缝，格内高饱和 + 克制亮度渐变），无音源居中 N/A。

VOLGRID_CELLS = 28


class _VolGridGeometry:
    """R16 音量多格几何 / 圆角面掩码 / 背景与底格缓存（同一尺寸只算一次）。"""

    def __init__(self, width: int, height: int, cells: int = VOLGRID_CELLS):
        w, h = int(width), int(height)
        n = max(4, min(64, int(cells)))
        self.w, self.h, self.n = w, h, n
        seg = w / float(n)
        gap = float(max(2.0, round(seg * 0.12)))     # 格间细缝（960/28 → 4px）
        my = float(max(6, int(round(h * 0.033))))    # 上下边距（360 → 12px）
        y0, y1 = my, float(h) - my
        r = float(max(3.0, min(seg * 0.20, 7.0)))    # 圆角半径
        self.seg, self.gap, self.y0, self.y1 = seg, gap, y0, y1
        self.radius = r

        xs = np.arange(w, dtype=np.float32) + 0.5
        ys = np.arange(h, dtype=np.float32) + 0.5
        cell_x0 = np.zeros(n, dtype=np.float32)
        cell_x1 = np.zeros(n, dtype=np.float32)
        inside = np.zeros((h, w), dtype=np.float32)
        r0 = max(0, int(math.floor(y0)))
        r1 = min(h, int(math.ceil(y1)))
        yy_blk = ys[r0:r1][:, None]
        fy_blk = np.clip((yy_blk - y0) / max(1.0, y1 - y0), 0.0, 1.0).astype(np.float32)
        shade_rows = (0.90 - 0.17 * fy_blk).astype(np.float32)
        spec_rows = (0.16 * np.exp(-((yy_blk - (y0 + 2.2)) / 2.2) ** 2)).astype(np.float32)
        idle_col = np.array([0.072, 0.086, 0.122], dtype=np.float32)
        # 深空背景（与频谱 / 长条统一语言；格间缝隙与外围保持纯背景，无辉光外溢）
        yy = np.linspace(0.0, 1.0, h, dtype=np.float32)[:, None]
        xx = np.linspace(-1.0, 1.0, w, dtype=np.float32)[None, :]
        vig = (1.0 - 0.30 * np.abs(xx) ** 2.0).astype(np.float32)
        top_c = np.array([0.008, 0.011, 0.022], dtype=np.float32)
        bot_c = np.array([0.017, 0.024, 0.050], dtype=np.float32)
        grad = (top_c[None, None, :] * (1.0 - yy[..., None])
                + bot_c[None, None, :] * yy[..., None])
        neb = np.exp(-((xx / 0.85) ** 2.0 + ((yy - 0.68) / 0.42) ** 2.0)).astype(np.float32)
        neb_c = np.array([0.012, 0.018, 0.038], dtype=np.float32)
        bg = (grad * vig[..., None] + neb[..., None] * neb_c[None, None, :]).astype(np.float32)
        base = (bg * 255.0).astype(np.float32)      # 深空底 + 所有暗格（0~255）
        blocks = []
        for i in range(n):
            # 首格左缘=0、末格右缘=w，格间缝隙两侧各让 gap/2
            xa = i * seg + (0.0 if i == 0 else gap * 0.5)
            xb = (i + 1) * seg - (0.0 if i == n - 1 else gap * 0.5)
            cell_x0[i], cell_x1[i] = xa, xb
            cx, cy = 0.5 * (xa + xb), 0.5 * (y0 + y1)
            hw, hh = 0.5 * (xb - xa), 0.5 * (y1 - y0)
            c0 = max(0, int(math.floor(xa - 0.5)))
            c1 = min(w, int(math.ceil(xb + 0.5)))
            xx = xs[c0:c1][None, :]
            yy = ys[r0:r1][:, None]
            front = (xx >= xa) & (xx <= xb) & (yy >= y0) & (yy <= y1)
            ddx = np.abs(xx - cx) - (hw - r)
            ddy = np.abs(yy - cy) - (hh - r)
            corner = ((np.maximum(ddx, 0.0) ** 2 + np.maximum(ddy, 0.0) ** 2)
                      <= r * r + 0.25)
            m = front & corner
            inside[r0:r1, c0:c1][m] = 1.0
            m3 = m.astype(np.float32)[..., None]
            sh3 = np.ascontiguousarray(
                np.broadcast_to(shade_rows, m.shape))[..., None]
            sp3 = np.ascontiguousarray(
                np.broadcast_to(spec_rows, m.shape))[..., None]
            # 点亮面 = A*col + C + idle_m（0~255）；A / C 预乘掩码，逐格着色只需 1 乘 1 加
            A = (m3 * sh3 * 255.0).astype(np.float32)
            idle_m = (m3 * idle_col[None, None, :] * sh3 * 255.0).astype(np.float32)
            C = (m3 * sp3 * (0.62 * 255.0) - idle_m).astype(np.float32)
            blocks.append((r0, r1, c0, c1, A, C, i))
            base[r0:r1, c0:c1] += idle_m
        self.cell_x0, self.cell_x1 = cell_x0, cell_x1
        self.inside = inside
        self.base_img = base
        self.blocks = blocks


class VolGridVisualizer:
    """R16 音量多格渲染器：仅由 snapshot["level"] 驱动（不使用频谱）。"""

    def __init__(self, cells: int = VOLGRID_CELLS):
        self.cells = max(4, min(64, int(cells)))
        self._geo_cache: dict[tuple[int, int], _VolGridGeometry] = {}

    def reset(self) -> None:
        self._geo_cache.clear()

    def _geo(self, width: int, height: int) -> _VolGridGeometry:
        key = (int(width), int(height))
        g = self._geo_cache.get(key)
        if g is None:
            g = _VolGridGeometry(*key, cells=self.cells)
            if len(self._geo_cache) > 6:
                self._geo_cache.clear()
            self._geo_cache[key] = g
        return g

    def _palette_cols(self, g: _VolGridGeometry, opts: dict, t: float) -> np.ndarray:
        """逐格取色（与音量长条同一套 single / gradient / rainbow 逻辑）。"""
        n = g.n
        xf = (np.arange(n, dtype=np.float32) + 0.5) / float(n)
        pal = opts["palette"]
        if pal == "rainbow":
            flow = RAINBOW_FLOW_SPEED * 0.55 * t if opts["flow"] else 0.0
            rgb = aurora_rgb(np.mod(xf * 0.96 + flow, 1.0))
        elif pal == "gradient":
            tx = (0.5 - 0.5 * np.cos(np.pi * xf))[:, None].astype(np.float32)
            rgb = opts["c1"][None, :] * (1.0 - tx) + opts["c2"][None, :] * tx
        else:
            rgb = np.broadcast_to(opts["c1"][None, :], (n, 3)).copy()
        return np.asarray(rgb, dtype=np.float32)

    def _compose(self, g: _VolGridGeometry, cols: np.ndarray, lvl: float) -> np.ndarray:
        """按 level(0~1) 合成整帧：从左到右逐格点亮（无外溢辉光）。

        性能：只对每格包围块（~10k 像素）做着色再写回，背景仅拷贝一次；
        无整帧 3 通道浮点中间数组，单帧 ~2~4ms。
        """
        n = g.n
        idx_n = np.arange(n, dtype=np.float32)
        ramp = 0.88 + 0.12 * (idx_n / max(1, n - 1))          # 左→右微亮
        cell_rgb = (cols * ramp[:, None]).astype(np.float32)
        lit = np.clip(lvl * n - idx_n, 0.0, 1.0)              # 每格点亮量 0~1
        img = g.base_img.copy()
        for (r0, r1, c0, c1, A, C, i) in g.blocks:
            ai = float(lit[i])
            if ai <= 0.0:
                continue
            add = A * cell_rgb[i][None, None, :]
            add += C
            if ai < 1.0:
                add *= ai
            img[r0:r1, c0:c1] += add
        return img

    @staticmethod
    def _to_image(img: np.ndarray) -> Image.Image:
        np.clip(img, 0.0, 255.0, out=img)
        img += 0.5
        np.clip(img, 0.0, 255.0, out=img)
        return Image.fromarray(img.astype(np.uint8), "RGB")

    def render(self, width: int = LOGICAL_W, height: int = LOGICAL_H,
               snapshot=None, cfg=None, t: float = 0.0) -> Image.Image:
        opts = _options(cfg)
        try:
            t = float(t)
            if t != t:
                t = 0.0
        except (TypeError, ValueError):
            t = 0.0
        try:
            if not _valid_snapshot(snapshot):
                return self._render_na(width, height, opts, t)
            return self._render_active(width, height, snapshot, opts, t)
        except Exception:
            try:
                return self._render_na(width, height, opts, t)
            except Exception:
                return Image.new("RGB", (int(width), int(height)), (5, 7, 12))

    def _render_active(self, width, height, snap, opts, t) -> Image.Image:
        g = self._geo(width, height)
        lvl = _clamp01(snap.get("level", 0.0))
        cols = self._palette_cols(g, opts, t)
        return self._to_image(self._compose(g, cols, lvl))

    def _render_na(self, width, height, opts, t) -> Image.Image:
        g = self._geo(width, height)
        cols = self._palette_cols(g, {"palette": "single", "c1": np.array([0.38, 0.55, 0.84],
                                                                          dtype=np.float32),
                                      "c2": np.array([0.38, 0.55, 0.84], dtype=np.float32),
                                      "flow": False, "c1_hex": "", "c2_hex": ""}, t)
        base = self._to_image(self._compose(g, cols, 0.0))
        return _draw_na_text(base, g.w, g.h, t)


# ═════════════════════════ R8：歌词模式（lyrics） ═══════════════════════════════
# 大字歌词居中、当前行高亮、上下行淡出、逐行平滑过渡；背景用当前配色做柔和动态
# 渐变泛光（跟随音频节拍轻微呼吸）；支持精选字体/字号；无歌词/无播放器/加载中
# 都友好降级。

_WHITE = np.array([0.965, 0.972, 0.985], dtype=np.float32)
_SOFT = np.array([0.640, 0.750, 0.900], dtype=np.float32)   # R9：更克制的冷灰蓝（上/下行）

_ADV_CACHE: dict[tuple[int, str], float] = {}


def _char_font(font, ch: str):
    """R29：取字符实际绘制字体（FontStack 按字符区间回退；普通字体原样返回）。"""
    fn = getattr(font, "font_for", None)
    if callable(fn):
        try:
            return fn(ch)
        except Exception:
            pass
    return font


def _font_cache_sig(font):
    """R29：文本图层缓存的实际字体签名（含主/回退路径，避免不同字体串缓存）。"""
    paths = getattr(font, "paths", None)
    if paths:
        return tuple(str(p) for p in paths)
    p = getattr(font, "path", None)
    if p:
        return (str(p), "")
    return ("id:%d" % id(font), "")


def _char_adv(font, ch: str) -> float:
    key = (id(font), ch)
    v = _ADV_CACHE.get(key)
    if v is None:
        try:
            v = float(font.getlength(ch))
        except Exception:
            v = 0.0
        if len(_ADV_CACHE) > 4096:
            _ADV_CACHE.clear()
        _ADV_CACHE[key] = v
    return v


def _tracked_width(font, text: str, tracking: float) -> float:
    if not text or font is None:
        return 0.0
    try:
        return float(font.getlength(text)) + tracking * max(0, len(text) - 1)
    except Exception:
        return 0.0


def _draw_tracked(draw, cx: float, cy: float, text: str, font, fill, tracking: float,
                  mask_draw=None, mask_fill=None) -> None:
    """以 (cx, cy) 为视觉中心逐字绘制带字距（tracking px，负=收紧）的文本。

    Pillow 没有 letter-spacing，这里按字形 advance 累加；当前行大字用负字距、
    上标签小字用正字距（Apple Typography：tracking 随字号反向变化）。
    """
    if not text or font is None:
        return
    adv = [_char_adv(font, ch) for ch in text]
    total = sum(adv) + tracking * max(0, len(text) - 1)
    try:
        asc, desc = font.getmetrics()
    except Exception:
        asc, desc = 0.0, 0.0
    base_y = cy + (asc - desc) / 2.0
    x = cx - total / 2.0
    for ch, w in zip(text, adv):
        if ch not in (" ", "\u3000"):
            cf = _char_font(font, ch)
            draw.text((x, base_y), ch, font=cf, fill=fill, anchor="ls")
            if mask_draw is not None:
                mask_draw.text((x, base_y), ch, font=cf, fill=mask_fill, anchor="ls")
        x += w + tracking


_FIT_CACHE: dict[tuple, tuple] = {}

# ── R15：封面主色提取（按 (路径, mtime) 缓存；用于歌词区背景融合唱片色） ──
_TINT_CACHE: dict[tuple, "np.ndarray | None"] = {}
TINT_STRENGTH = 0.34          # 歌词区背景向唱片主色融合的最大权重（保持暗/柔/低饱和）
TINT_V_MAX = 0.36             # 主色明度上限（0~1）：保证近白歌词对比度
TINT_S_MAX = 0.50             # 主色饱和度上限（0~1）：不出现大面积高饱和色块
TINT_TAU = 0.30               # 换封面时背景色平滑过渡时间常数（秒）


def _cover_tint(path: str) -> "np.ndarray | None":
    """从封面位图提取主色并转成「暗、柔、低饱和」的基色（float32 RGB 0~1）。

    做法：降采样到 32×32 → 排除近黑/近白像素 → 以「饱和度^1.5 × √明度」为权重取加权均值
    （比单纯像素计数更贴近人眼感知的"唱片主色"，避免大面积暗部/留白主导）
    → HSV 压明度/饱和度（保留色相）。任何失败返回 None（调用方回退默认深空底）。
    结果按 (路径, mtime) 缓存，不每帧重算。
    """
    if not path:
        return None
    try:
        p = str(path)
        mt = int(os.path.getmtime(p) * 1000.0)
    except Exception:
        return None
    key = (p, mt)
    if key in _TINT_CACHE:
        return _TINT_CACHE[key]
    tint = None
    try:
        with Image.open(p) as im0:
            im0.load()
            im = im0.convert("RGB")
        if min(im.size) < 8:
            raise ValueError("tiny cover")
        small = im.resize((32, 32), Image.BOX)
        arr = np.asarray(small, dtype=np.float32) / 255.0
        flat = arr.reshape(-1, 3)
        mx = flat.max(axis=1)
        mn = flat.min(axis=1)
        sat = np.where(mx > 1e-6, (mx - mn) / np.maximum(mx, 1e-6), 0.0)
        # 排除近黑（无信息）与近白（会冲淡背景）像素，除非整张图都是
        usable = (mx > 0.12) & (mn < 0.88)
        if not bool(usable.any()):
            usable = np.ones(flat.shape[0], dtype=bool)
        w = (sat[usable] ** 1.5) * np.sqrt(np.clip(mx[usable], 0.0, 1.0))
        wsum = float(w.sum())
        if wsum <= 1e-9:
            w = np.ones(int(usable.sum()), dtype=np.float32)
            wsum = float(w.sum())
        dom = ((flat[usable] * w[:, None]).sum(axis=0) / wsum).astype(np.float32)
        # 压明度 / 饱和度：保留色相，背景始终暗而柔（HSV 变换，饱和度/明度硬上限）
        import colorsys
        h, s, v = colorsys.rgb_to_hsv(float(dom[0]), float(dom[1]), float(dom[2]))
        s = max(0.0, min(TINT_S_MAX, s))
        v = max(0.10, min(TINT_V_MAX, v * 0.55))
        r2, g2, b2 = colorsys.hsv_to_rgb(h, s, v)
        tint = np.array([r2, g2, b2], dtype=np.float32)
    except Exception:
        tint = None
    if len(_TINT_CACHE) > 24:
        _TINT_CACHE.clear()
    _TINT_CACHE[key] = tint
    return tint


_TINT_MASK_CACHE: dict[tuple, np.ndarray] = {}


def _tint_mask(w: int, h: int, zone: int | None = None) -> np.ndarray:
    """R30：整幅背景融合权重图（全宽，无分区截断）：横向柔和缓升 + 纵向中间略强。

    zone 仅为兼容旧调用保留，不再参与计算。
    """
    key = (int(w), int(h))
    m = _TINT_MASK_CACHE.get(key)
    if m is not None:
        return m
    xs = (np.arange(int(w), dtype=np.float32) + 0.5) / float(max(1, int(w)))
    ramp = 0.78 + 0.22 * (xs * xs * (3.0 - 2.0 * xs))   # 左 0.78 → 右 1.00，全幅连续无硬边
    ys = (np.arange(int(h), dtype=np.float32) + 0.5) / float(max(1, int(h)))
    vy = 0.72 + 0.28 * np.exp(-((ys - 0.5) / 0.45) ** 2)
    m = (vy[:, None] * ramp[None, :]).astype(np.float32)
    if len(_TINT_MASK_CACHE) > 6:
        _TINT_MASK_CACHE.clear()
    _TINT_MASK_CACHE[key] = m
    return m

# ── R14：文本图层缓存（逐字 tracking 渲染一次，之后按帧贴图，避免每帧重绘上百字形） ──
_TEXT_PAD = 6
_ALPHA_LUTS: dict[int, bytes] = {}
_GLOW_LUT_CACHE: dict = {}
_MASK_SCALE_LUTS: dict[float, bytes] = {}


def _mask_scale_lut(factor: float) -> bytes:
    key = round(float(factor), 4)
    lut = _MASK_SCALE_LUTS.get(key)
    if lut is None:
        lut = bytes(min(255, int(v * key)) for v in range(256))
        if len(_MASK_SCALE_LUTS) > 32:
            _MASK_SCALE_LUTS.clear()
        _MASK_SCALE_LUTS[key] = lut
    return lut


def _glow_combined_layer(glow_mask: "Image.Image", acc_rgb: tuple,
                         halo: float) -> "Image.Image":
    """R28：把柔光(acc, halo)与暗影(2,4,10, 0.34)合并为单张 RGBA LUT 图层。"""
    key = (tuple(int(v) for v in acc_rgb), round(float(halo), 4))
    luts = _GLOW_LUT_CACHE.get(key)
    if luts is None:
        shadow = (2, 4, 10)
        lr, lg, lb, la = bytearray(256), bytearray(256), bytearray(256), bytearray(256)
        for m in range(256):
            a1 = min(255, int(m * halo)) / 255.0
            a2 = min(255, int(m * 0.34)) / 255.0
            aeff = 1.0 - (1.0 - a1) * (1.0 - a2)
            la[m] = int(round(aeff * 255.0))
            if aeff > 1e-9:
                k1 = a1 * (1.0 - a2)
                k2 = a2
                lr[m] = int(round((acc_rgb[0] * k1 + shadow[0] * k2) / aeff))
                lg[m] = int(round((acc_rgb[1] * k1 + shadow[1] * k2) / aeff))
                lb[m] = int(round((acc_rgb[2] * k1 + shadow[2] * k2) / aeff))
        luts = (bytes(lr), bytes(lg), bytes(lb), bytes(la))
        if len(_GLOW_LUT_CACHE) > 32:
            _GLOW_LUT_CACHE.clear()
        _GLOW_LUT_CACHE[key] = luts
    r = glow_mask.point(luts[0])
    g = glow_mask.point(luts[1])
    b = glow_mask.point(luts[2])
    a = glow_mask.point(luts[3])
    return Image.merge("RGBA", (r, g, b, a))


def _alpha_lut(a: int) -> bytes:
    a = max(0, min(255, int(a)))
    lut = _ALPHA_LUTS.get(a)
    if lut is None:
        lut = bytes((v * a + 127) // 255 for v in range(256))
        if len(_ALPHA_LUTS) > 96:
            _ALPHA_LUTS.clear()
        _ALPHA_LUTS[a] = lut
    return lut


def _build_text_mask(font, text: str, tracking: float) -> "tuple[Image.Image, float]":
    """把一行文本按 _draw_tracked 的字距逐字画进 L 掩码图；返回 (mask, total_advance)。

    掩码局部坐标：字形基线 y=_TEXT_PAD+asc，起始 x=_TEXT_PAD；调用方按
    (cx - total/2 - _TEXT_PAD, cy - H/2) 贴回，与逐字 draw.text 等价（±1px 取整）。
    """
    adv = [_char_adv(font, ch) for ch in text]
    total = sum(adv) + tracking * max(0, len(text) - 1)
    try:
        asc, desc = font.getmetrics()
    except Exception:
        asc, desc = 0, 0
    W = max(1, int(math.ceil(max(total, 0.0))) + 2 * _TEXT_PAD + 2)
    H = max(1, int(asc + desc) + 2 * _TEXT_PAD)
    mask = Image.new("L", (W, H), 0)
    dm = ImageDraw.Draw(mask)
    x = float(_TEXT_PAD)
    base_y = float(_TEXT_PAD + asc)
    for ch, w in zip(text, adv):
        if ch not in (" ", "\u3000"):
            dm.text((x, base_y), ch, font=_char_font(font, ch), fill=255, anchor="ls")
        x += w + tracking
    return mask, total


def _blit_rgba(dst: "Image.Image", layer: "Image.Image", left: float, top: float) -> None:
    """把 RGBA 图层贴到 dst（RGBA）上，自动裁剪越界部分（坐标为浮点，四舍五入取整）。"""
    x = int(round(left))
    y = int(round(top))
    dw, dh = dst.size
    lw, lh = layer.size
    x0, y0 = max(0, x), max(0, y)
    x1, y1 = min(dw, x + lw), min(dh, y + lh)
    if x1 <= x0 or y1 <= y0:
        return
    if (x0, y0, x1, y1) != (x, y, x + lw, y + lh):
        layer = layer.crop((x0 - x, y0 - y, x1 - x, y1 - y))
    dst.alpha_composite(layer, dest=(x0, y0))


def _fit_font(text: str, font_key: str | None, size: int, max_w: float,
              bold: bool = False, tracking: float = 0.0):
    """取能放下 text 的最大字号字体（逐级缩小至 ~55%，仍超宽则 O(n) 截断加 …）。"""
    from .lyrics import get_font_for_text, font_file, fallback_font_file
    try:
        path_sig = (str(font_file(font_key, bold) or ""),
                    str(fallback_font_file(bold) or ""))
    except Exception:
        path_sig = ("", "")
    key = (text, font_key, int(size), round(float(max_w), 1), bool(bold),
           round(float(tracking), 2), path_sig)
    hit = _FIT_CACHE.get(key)
    if hit is not None:
        return hit
    fs = max(8, int(size))
    min_fs = max(9, int(size * 0.55))
    f = get_font_for_text(font_key, fs, bold, text)
    if f is None:
        return None, text

    def _meas(font, t):
        try:
            return float(font.getlength(t)) + tracking * max(0, len(t) - 1)
        except Exception:
            return 0.0

    length = _meas(f, text)
    while length > max_w and fs > min_fs:
        fs = max(min_fs, int(fs * 0.92))
        f2 = get_font_for_text(font_key, fs, bold, text)
        if f2 is None:
            break
        f = f2
        length = _meas(f, text)
    out_text = text
    if length > max_w and len(text) > 1:
        # O(n) 截断：前缀 advance 累加（逐字 getlength 有缓存），避免逐字符重测 O(n^2)
        ell_w = _char_adv(f, "…")
        best_k = 0
        tot_adv = 0.0
        tot_len = 0
        seg_adv = 0.0       # text[:k+1].rstrip() 的 advance 与字符数
        seg_len = 0
        for k, ch in enumerate(text):
            wch = _char_adv(f, ch)
            tot_adv += wch
            tot_len += 1
            if ch != " ":
                seg_adv = tot_adv
                seg_len = tot_len
            # 候选 = text[:k+1].rstrip() + "…"：宽度 = seg_adv + tracking*seg_len + ell_w
            if seg_len > 0 and (seg_adv + tracking * seg_len + ell_w) <= max_w:
                best_k = k + 1
        if best_k >= 1:
            out_text = text[:best_k].rstrip() + "…"
        else:
            out_text = (text[:1].rstrip() or text[:1]) + "…"
    res = (f, out_text)
    if len(_FIT_CACHE) > 2048:
        _FIT_CACHE.clear()
    _FIT_CACHE[key] = res
    return res


class LyricsVisualizer:
    """R9 歌词渲染器：杂志式排版（tracking / 字重 / 层级）+ 可打断缓动 + 可读性优先。

    variant:
      v1 "Editorial Calm"（推荐）：克制的柔光泛光、清晰的字号/字重/字距层级、
           发丝进度条 + 强调色圆点
      v2 "Cinematic Glow"：更大字号、更强双色泛光、极细进度线
    """

    DUR_ADVANCE = 0.28      # 顺序切行（入场/出场 → 强 ease-out）
    DUR_SEEK = 0.30         # 跳转/回退（屏幕内移动 → 强 ease-in-out）
    SMALL_BACK_S = 0.80     # R29：进度小幅回跳(<0.8s)跨行时不触发 seek 跳转动画
    DISC_DEG_PER_S = 36.0   # R10：黑胶圆盘匀速旋转 36°/s = 1 圈 / 10s（仅播放时转）

    def __init__(self, variant: str = "v1"):
        self.variant = "v2" if str(variant).strip().lower() == "v2" else "v1"
        if self.variant == "v2":
            self._p = dict(cur_scale=1.05, cur_track=-0.030, nb_scale=0.56, nb_track=-0.008,
                           nb_alpha=0.36, halo=0.40, k1b=0.052, k1a=0.062,
                           k2b=0.045, k2a=0.048, meta_track=2.2, prog_w=1, knob=False,
                           line_space=1.42, meta_alpha=0.74, bar_alpha=214,
                           track_alpha=20, track_w=1)
        else:
            self._p = dict(cur_scale=1.0, cur_track=-0.022, nb_scale=0.60, nb_track=-0.006,
                           nb_alpha=0.44, halo=0.30, k1b=0.044, k1a=0.060,
                           k2b=0.028, k2a=0.040, meta_track=1.6, prog_w=2, knob=True,
                           line_space=1.44, meta_alpha=0.80, bar_alpha=232,
                           track_alpha=32, track_w=1)
        self._bg_cache: dict[tuple[int, int], dict] = {}
        self._last_t: float | None = None
        self._pulse: float = 0.0
        self._track_key: tuple | None = None
        self._idx: int = -1
        self._disp: float = 0.0
        self._tw: dict | None = None
        self._last_lyric_pos: "float | None" = None
        # R10：圆盘封面（几何/黑胶底缓存、封面与占位标签缓存、匀速旋转状态）
        self._disc_cache: dict[tuple, dict] = {}
        self._label_cache: dict[tuple, "Image.Image | None"] = {}
        self._disc_angle: float = 0.0
        self._lab_rot: "Image.Image | None" = None
        self._lab_rot_key: tuple | None = None
        # R11：圆盘点击叠层缓存（R13 已改为整盘转圈，保留字段以兼容外部引用）
        self._tap_cache: dict[tuple, "Image.Image"] = {}
        # R13：最近一帧的圆盘转圈角度（0..360°，供验证读取）
        self.last_spin_deg: float = 0.0
        self.last_spin_progress: float = 0.0
        # R14：文本掩码/着色图层缓存（静态逐字渲染一次，之后每帧贴图）
        self._tmask_cache: dict[tuple, tuple] = {}
        self._timg_cache: dict[tuple, tuple] = {}
        self._tpaint_cache: dict[tuple, tuple] = {}
        self._glow_cache: dict[tuple, "Image.Image"] = {}
        # R14：背景泛光缓存（breathe/色板量化桶命中时跳过低分辨率合成 + 放大）
        self._bg_last_key: tuple | None = None
        self._bg_last_arr: "np.ndarray | None" = None
        self._bg_last_img: "Image.Image | None" = None
        # R14：缓存总开关（验证用：False 时退回逐帧全量重绘，用于逐像素/耗时对照）
        self.cache_enabled: bool = True
        # R15：切歌/加载期保留上一张有效封面（不再闪回占位唱片）
        self._last_cover_path: "str | None" = None
        # R15：歌词区背景融合唱片主色（当前色/强度，按 dt 平滑过渡）
        self._tint_rgb: "np.ndarray | None" = None
        self._tint_a: "float | None" = None
        self._tint_path: "str | None" = None
        self._tint_last_key: tuple | None = None
        self._tint_last_img: "Image.Image | None" = None

    def reset(self) -> None:
        self._last_t = None
        self._pulse = 0.0
        self._track_key = None
        self._idx = -1
        self._disp = 0.0
        self._tw = None
        self._last_lyric_pos = None
        self._disc_angle = 0.0
        self._lab_rot = None
        self._lab_rot_key = None
        self.last_spin_deg = 0.0
        self.last_spin_progress = 0.0

    def _geo(self, w: int, h: int) -> dict:
        """低分辨率（1/8）背景/泛光权重缓存：平滑渐变放大后无差别，且每帧零大数组开销。"""
        key = (int(w), int(h))
        g = self._bg_cache.get(key)
        if g is not None:
            return g
        w, h = key
        lw = max(24, w // 8)
        lh = max(12, h // 8)
        yy = np.linspace(0.0, 1.0, lh, dtype=np.float32)[:, None]    # (lh,1)
        xx = np.linspace(-1.0, 1.0, lw, dtype=np.float32)[None, :]   # (1,lw)
        top = np.array([0.013, 0.017, 0.035], dtype=np.float32)
        bot = np.array([0.025, 0.032, 0.066], dtype=np.float32)
        bg = top[None, None, :] * (1.0 - yy[..., None]) + bot[None, None, :] * yy[..., None]
        vig = np.clip(1.0 - 0.44 * (np.abs(xx) ** 2.2 + np.abs(yy - 0.5) ** 2.0 * 0.6),
                      0.22, 1.0).astype(np.float32)
        bg = (bg * vig[..., None]).astype(np.float32)
        cy = 0.50
        wc = np.exp(-((xx / 0.95) ** 2.0 + ((yy - cy) / 0.62) ** 2.0)).astype(np.float32)
        wl = np.exp(-(((xx + 0.85) / 0.75) ** 2.0 + ((yy - 0.95) / 0.75) ** 2.0)).astype(np.float32)
        wr = np.exp(-(((xx - 0.85) / 0.75) ** 2.0 + ((yy - 0.05) / 0.75) ** 2.0)).astype(np.float32)
        # R30：取消歌词页背景分区——配色泛光恢复全宽叠加（整幅背景参与混色，无 gm 掩码/无贴回）
        g = {"w": w, "h": h, "bg": bg, "wc": wc, "wl": wl, "wr": wr}
        if len(self._bg_cache) > 6:
            self._bg_cache.clear()
        self._bg_cache[key] = g
        return g

    def render(self, width: int, height: int, state, audio_snap=None,
               cfg=None, t: float = 0.0) -> Image.Image:
        try:
            t = float(t)
            if t != t:
                t = 0.0
        except (TypeError, ValueError):
            t = 0.0
        opts = _options(cfg)
        c = cfg if isinstance(cfg, dict) else {}
        try:
            lsize = int(c.get("lyrics_size", 52))
        except (TypeError, ValueError):
            lsize = 52
        lsize = max(24, min(96, lsize))
        font_key = c.get("lyrics_font") or "auto"
        rotate = str(c.get("rotate") or "cw").strip().lower()
        g = self._geo(width, height)
        w, h = int(width), int(height)
        try:
            return self._render(g, w, h, state, audio_snap, opts, t, lsize, font_key,
                                cover_on=self._cover_on(c), rotate=rotate)
        except Exception:
            try:
                base = Image.fromarray(
                    np.clip(g["bg"] * 255.0 + 0.5, 0.0, 255.0).astype(np.uint8),
                    "RGB").resize((w, h), Image.BILINEAR)
                x0 = 0.0
                try:
                    gd = self._disc_geo(w, h)
                    base = self._draw_disc(base, gd, {}, opts, False, 0.0,
                                           touch=None, rotate=rotate)
                    x0 = float(gd["zone"])
                except Exception:
                    x0 = 0.0
                return _draw_lyrics_message(
                    base, w, h, "歌词暂不可用", "Lyrics unavailable",
                    variant=self.variant,
                    cx=(x0 + (w - x0) * 0.5) if x0 > 0.0 else None,
                    region_w=(w - x0) if x0 > 0.0 else None)
            except Exception:
                return Image.new("RGB", (w, h), (7, 9, 16))

    # ---- 色板（背景泛光 / 进度条 / 语言强调） ----
    @staticmethod
    def _accent_cols(opts: dict, t: float) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
        pal = opts["palette"]
        if pal == "rainbow":
            flow = 0.04 * t if opts["flow"] else 0.0
            a = aurora_rgb(np.array([0.62 + flow], np.float32))[0]
            b = aurora_rgb(np.array([0.90 + flow], np.float32))[0]
            c = aurora_rgb(np.array([0.46 + flow], np.float32))[0]
            return a.astype(np.float32), b.astype(np.float32), c.astype(np.float32)
        c1, c2 = opts["c1"], opts["c2"]
        if pal == "gradient":
            mid = (c1 + c2) * 0.5
            return mid.astype(np.float32), c1, c2
        return (c1.astype(np.float32), (c1 * 0.78).astype(np.float32),
                (c1 * 0.92).astype(np.float32))

    def _render(self, g, w, h, state, audio_snap, opts, t, lsize, font_key,
                cover_on: bool = True, rotate: str = "cw") -> Image.Image:
        p = self._p
        # 呼吸：跟随音频电平/低频节拍（快起慢落，可被打断，幅度克制）
        dt = 0.0 if self._last_t is None else max(0.0, t - self._last_t)
        self._last_t = t
        dt = min(dt, 0.5)
        lvl = _clamp01(audio_snap.get("level", 0.0)) if _valid_snapshot(audio_snap) else 0.0
        bass = _clamp01(audio_snap.get("bass", 0.0)) if _valid_snapshot(audio_snap) else 0.0
        drive = max(lvl, bass)
        if dt > 0:
            if drive >= self._pulse:
                self._pulse += (drive - self._pulse) * 0.55
            else:
                self._pulse *= math.exp(-dt / 0.50)
        else:
            self._pulse = max(self._pulse, drive)
        breathe = float(min(1.0, max(0.0, self._pulse)))

        acc, acc_l, acc_r = self._accent_cols(opts, t)
        # R14：k1/k2 量化到 1/256 步进 —— 背景泛光只随呼吸做极缓变化，量化后肉眼无差，
        # 且相同 (w,h,色板,k1,k2) 直接复用上帧背景（跳过低分辨率合成 + 双线性放大）
        k1 = round((p["k1b"] + p["k1a"] * breathe) * 256.0) / 256.0
        k2 = round((p["k2b"] + p["k2a"] * breathe) * 256.0) / 256.0
        bg_key = (w, h, opts["palette"], opts["c1_hex"], opts["c2_hex"], k1, k2,
                  tuple(acc.tolist()), tuple(acc_l.tolist()), tuple(acc_r.tolist()))
        if self.cache_enabled and self._bg_last_key == bg_key and self._bg_last_img is not None:
            bg = self._bg_last_img.copy()
        else:
            # 低分辨率合成背景泛光 → 双线性放大（平滑渐变，不与文字抢焦点）
            # R30：取消分区，整幅背景全宽参与混色（无 gm 掩码、无 base_img 贴回）
            low = (g["bg"]
                   + g["wc"][..., None] * (acc * k1 + 0.010)
                   + g["wl"][..., None] * (acc_l * k2)
                   + g["wr"][..., None] * (acc_r * k2))
            bg_low = Image.fromarray(
                np.clip(low * 255.0 + 0.5, 0.0, 255.0).astype(np.uint8), "RGB")
            bg_new = bg_low.resize((w, h), Image.BILINEAR)
            if self.cache_enabled:
                self._bg_last_key = bg_key
                self._bg_last_img = bg_new.copy()
            bg = bg_new

        st = state if isinstance(state, dict) else None
        # R15/R30：整幅背景融合唱片主色（取消 x≥zone 分区截断，全幅柔和权重）
        if cover_on:
            bg = self._apply_cover_tint(bg, bg_key, w, h, st, dt)

        status = st.get("status") if st else "no_media"
        lines = st.get("lines") if st else None
        track = (st.get("track") if st else None) or {}
        # R11：触摸反馈（圆盘点击半侧高亮 / 左侧音量条），由 runner 或测试注入 state["touch"]
        touch = st.get("touch") if isinstance(st, dict) else None
        if not isinstance(touch, dict):
            touch = None
        if status == "ok" and isinstance(lines, list) and len(lines) > 0:
            img = self._render_lyrics(bg, g, w, h, st, lines, track, acc, t, lsize, font_key,
                                      opts=opts, cover_on=cover_on,
                                      playing=bool(st.get("playing", True)) if st else True,
                                      dt=dt, touch=touch, rotate=rotate)
        else:
            # ---- 降级提示态（R14：圆盘常驻——有封面用真实封面，无封面用 R10 占位黑胶） ----
            lx0 = 0.0
            if cover_on:
                try:
                    gd = self._disc_geo(w, h)
                    play0 = bool(st.get("playing", False)) if isinstance(st, dict) else False
                    bg = self._draw_disc(bg, gd, st if isinstance(st, dict) else {},
                                         opts, play0, dt, touch=touch, rotate=rotate)
                    lx0 = float(gd["zone"])
                except Exception:
                    lx0 = 0.0
            title_txt, sub_txt, icon = self._message_for(status, st, track)
            img = _draw_lyrics_message(
                bg, w, h, title_txt, sub_txt, icon=icon,
                accent=acc, track=track, font_key=font_key, variant=self.variant,
                cx=(lx0 + (w - lx0) * 0.5) if lx0 > 0.0 else None,
                region_w=(w - lx0) if lx0 > 0.0 else None)
            # R12：降级态也显示 seek 拖动反馈（进度条 + 时间提示）
            sfb = self._seek_feedback(touch)
            if sfb is not None:
                img = self._apply_seek_hud(img, w, h, sfb, opts, acc)
        # 音量反馈条独立于歌词状态（无歌词/无媒体时也显示，不遮挡歌词）
        return self._apply_volume_hud(img, w, h, touch, opts, rotate, acc)

    def _apply_cover_tint(self, bg: "Image.Image", bg_key: tuple, w: int, h: int,
                          st, dt: float) -> "Image.Image":
        """R15/R30：把当前唱片封面的主色融合进整幅背景（全宽柔和权重，无分区截断）。

        - 取色结果按 (路径, mtime) 缓存（_cover_tint），不每帧重算；
        - 换封面/封面消失时按 dt 做指数平滑过渡（TINT_TAU），不突变闪烁；
        - 无有效封面（占位唱片/降级态）→ 目标强度 0，平滑回退默认深空底；
        - 融合结果按 (背景 key, 量化后的色/强度) 缓存，稳态帧零开销。
        """
        try:
            gd = self._disc_geo(w, h)
            path = self._effective_cover(st, gd)
        except Exception:
            return bg
        tgt = _cover_tint(path) if path else None
        tgt_rgb = tgt if tgt is not None else np.zeros(3, dtype=np.float32)
        tgt_a = 1.0 if tgt is not None else 0.0
        if self._tint_rgb is None or self._tint_a is None:
            self._tint_rgb = np.array(tgt_rgb, dtype=np.float32)
            self._tint_a = float(tgt_a)
        elif dt > 0.0:
            k = 1.0 - math.exp(-dt / TINT_TAU)
            self._tint_rgb = self._tint_rgb + (tgt_rgb - self._tint_rgb) * k
            self._tint_a = self._tint_a + (tgt_a - self._tint_a) * k
        else:
            # dt=0（首帧 / 同时间戳重渲染 / 暂停）：直接对齐目标，避免背景色卡在旧封面
            self._tint_rgb = np.array(tgt_rgb, dtype=np.float32)
            self._tint_a = float(tgt_a)
        self._tint_path = path or None
        a = float(self._tint_a)
        if a <= 0.004:
            return bg
        q = (tuple(int(round(float(v) * 255.0)) for v in self._tint_rgb),
             int(round(a * 64.0)))
        key = (bg_key, q)
        if self.cache_enabled and self._tint_last_key == key and self._tint_last_img is not None:
            return self._tint_last_img.copy()
        try:
            arr = np.array(bg, dtype=np.float32)
            m = (_tint_mask(w, h) * (TINT_STRENGTH * a))[..., None]
            tint255 = (np.clip(self._tint_rgb, 0.0, 1.0) * 255.0).astype(np.float32)
            arr = arr * (1.0 - m) + tint255[None, None, :] * m
            out = Image.fromarray(np.clip(arr + 0.5, 0.0, 255.0).astype(np.uint8), "RGB")
        except Exception:
            return bg
        if self.cache_enabled:
            self._tint_last_key = key
            self._tint_last_img = out.copy()
        return out

    @staticmethod
    def _cover_on(cfg) -> bool:
        """配置 lyrics_cover（"on"/"off"，兼容 bool/1/0/脏值→on）。"""
        v = (cfg if isinstance(cfg, dict) else {}).get("lyrics_cover", "on")
        if isinstance(v, bool):
            return v
        return str(v).strip().lower() not in ("off", "0", "false", "no", "none", "disabled")

    # ---- R10：圆盘封面（黑胶底 + 中央封面/占位音符 + 匀速旋转） ----
    def _disc_geo(self, w: int, h: int) -> dict:
        """预渲染圆盘静态层（每尺寸一次）：黑胶沟槽+固定光源光泽+标签浅色圆环+中心孔。"""
        key = (int(w), int(h), self.variant)
        gd = self._disc_cache.get(key)
        if gd is not None:
            return gd
        w, h = int(w), int(h)
        lg = logical_disc_geom(w, h)                    # 与 vkm03.touch 手势几何同源
        zone, dcx, dcy, R = lg["zone"], lg["dcx"], lg["dcy"], float(lg["R"])
        r_lab = R * 0.40                                 # 标签/封面半径 ≈ 59
        r_hole = max(3.5, R * 0.040)                     # 中心孔
        pad = 2.0
        S = int(math.ceil(2.0 * (R + pad)))
        bx = int(round(dcx - S * 0.5))
        by = int(round(dcy - S * 0.5))
        yy, xx = np.mgrid[0:S, 0:S].astype(np.float32)
        xx = xx + 0.5
        yy = yy + 0.5
        dx = xx - (dcx - bx)
        dy = yy - (dcy - by)
        r = np.sqrt(dx * dx + dy * dy)
        rn = r / R
        theta = np.arctan2(dy, dx)
        th0 = -2.30                                      # 主光方向：逻辑左上（与频谱/长条一致）
        lit_ang = 0.5 + 0.5 * np.cos(theta - th0)
        aa = np.clip((R - r) + 0.5, 0.0, 1.0)

        # 黑胶盘面：细密同心沟槽（34 圈 + 慢调制）+ 双瓣固定光泽（不随盘转）
        groove = 0.5 + 0.5 * np.sin(rn * (2.0 * math.pi) * 34.0)
        groove2 = 0.5 + 0.5 * np.sin(rn * (2.0 * math.pi) * 9.0 + 0.8)
        wedge = (0.5 + 0.5 * np.cos(2.0 * (theta - th0))) ** 2.6
        shell = np.clip((rn - 0.40) / 0.56, 0.0, 1.0)
        sheen = wedge * (0.45 + 0.55 * groove) * (0.40 + 0.60 * shell)
        lum = 0.028 + 0.011 * groove + 0.009 * groove2 + 0.135 * sheen
        # 外缘倒角高光 + 极细外沿暗线
        rim = np.exp(-((r - (R - 1.1)) / 1.25) ** 2)
        lum = lum + rim * (0.045 + 0.13 * lit_ang)
        lum = lum * (1.0 - 0.40 * np.exp(-((r - (R - 3.2)) / 1.7) ** 2))
        # 标签区压暗底（会被旋转标签覆盖，仅作边缘兜底）
        lab_zone = np.clip((rn - 0.40) / 0.03, 0.0, 1.0)
        lum = lum * (0.35 + 0.65 * lab_zone) + 0.030 * (1.0 - lab_zone)
        col = lum[..., None] * np.array([0.96, 0.985, 1.06], dtype=np.float32)
        # 标签边界：浅色圆环（静态，不随盘转；亮度克制在 190 以下避免抢歌词焦点）
        ring_w = np.exp(-((r - (r_lab + 1.15)) / 1.10) ** 2)
        ring_c = (np.array([0.640, 0.685, 0.775], dtype=np.float32)[None, None, :]
                  * (0.80 + 0.20 * lit_ang)[..., None])
        col = col * (1.0 - ring_w[..., None]) + ring_c * ring_w[..., None]
        col = np.clip(col, 0.0, 1.0)
        base_rgb = Image.fromarray((col * 255.0 + 0.5).astype(np.uint8), "RGB")
        base_mask = Image.fromarray((aa * 255.0 + 0.5).astype(np.uint8), "L")

        # 旋转标签（封面/占位音符）圆遮罩：直径 d
        d = int(math.ceil(2.0 * r_lab))
        lab_mask_u8 = None
        ly, lx = np.mgrid[0:d, 0:d].astype(np.float32)
        rr_l = np.sqrt((lx + 0.5 - d * 0.5) ** 2 + (ly + 0.5 - d * 0.5) ** 2)
        lm = np.clip((r_lab - 0.15 - rr_l) + 0.5, 0.0, 1.0)
        lab_mask_u8 = (lm * 255.0 + 0.5).astype(np.uint8)

        # 中心孔 + 孔缘高光（静态顶层，覆盖在旋转标签之上）
        top_d = int(math.ceil(2.0 * (r_hole + 4.0)))
        ty, tx = np.mgrid[0:top_d, 0:top_d].astype(np.float32)
        tdx = tx + 0.5 - top_d * 0.5
        tdy = ty + 0.5 - top_d * 0.5
        tr = np.sqrt(tdx * tdx + tdy * tdy)
        tth = np.arctan2(tdy, tdx)
        tlit = 0.5 + 0.5 * np.cos(tth - th0)
        hole_a = np.clip((r_hole - tr) + 0.5, 0.0, 1.0)
        hrim = np.exp(-((tr - (r_hole + 0.9)) / 0.95) ** 2) * (0.30 + 0.34 * tlit)
        top_a = np.clip(hole_a + hrim * (1.0 - hole_a), 0.0, 1.0)
        top_col = (np.array([0.55, 0.60, 0.70], dtype=np.float32)[None, None, :]
                   * hrim[..., None] + np.array([0.012, 0.014, 0.020], dtype=np.float32)[None, None, :])
        top_col = np.clip(top_col, 0.0, 1.0)
        top_rgba = Image.fromarray(np.dstack([
            (top_col * 255.0 + 0.5).astype(np.uint8),
            (top_a * 255.0 + 0.5).astype(np.uint8)]), "RGBA")
        gd = {
            "w": w, "h": h, "zone": zone, "dcx": dcx, "dcy": dcy, "R": R,
            "r_lab": r_lab, "r_hole": r_hole, "label_d": d,
            "base_rgb": base_rgb, "base_mask": base_mask, "bx": bx, "by": by,
            "label_x": int(round(dcx - d * 0.5)), "label_y": int(round(dcy - d * 0.5)),
            "label_mask": lab_mask_u8,
            "top_rgba": top_rgba,
            "top_x": int(round(dcx - top_d * 0.5)), "top_y": int(round(dcy - top_d * 0.5)),
        }
        if len(self._disc_cache) > 6:
            self._disc_cache.clear()
        self._disc_cache[key] = gd
        return gd

    def _placeholder_label(self, d: int, r_lab: float, acc0: np.ndarray) -> Image.Image:
        """占位黑胶标签：深色压纹盘芯 + 强调色细环 + 矢量音符（3x 超采样抗锯齿）。"""
        ss = 3
        n = int(d * ss)
        c = n * 0.5
        R = c - 1.0
        img = Image.new("RGBA", (n, n), (0, 0, 0, 0))
        dr = ImageDraw.Draw(img)
        dr.ellipse([c - R, c - R, c + R, c + R], fill=(16, 19, 27, 255))
        for f, col in ((0.93, (27, 31, 44)), (0.84, (21, 25, 35)), (0.50, (28, 32, 45))):
            rr = R * f
            dr.ellipse([c - rr, c - rr, c + rr, c + rr], fill=col + (255,))
        acc_255 = [float(v) * 255.0 for v in acc0]
        ring = tuple(int(round(0.55 * a + 0.45 * bgc)) for a, bgc in zip(acc_255, (24, 28, 39)))
        rr = R * 0.88
        dr.ellipse([c - rr, c - rr, c + rr, c + rr], outline=ring + (255,),
                   width=max(2, int(round(ss * 0.85))))
        note = tuple(int(round(min(255.0, 0.86 * a + 24.0))) for a in acc_255)
        _draw_music_note(dr, c, c, R * 0.90, note + (255,))
        return img.resize((d, d), Image.LANCZOS)

    def _load_cover_label(self, path: str, d: int, gd: dict):
        """加载并缓存封面圆裁标签；返回 (RGBA 图, 缓存 key)；任何失败返回 (None, None)。"""
        try:
            p = str(path)
            mt = int(os.path.getmtime(p) * 1000.0)
            ck = ("cover", p, mt, d)
            if ck in self._label_cache:
                lab = self._label_cache[ck]
                return (lab, ck) if lab is not None else (None, None)
            lab = None
            try:
                with Image.open(p) as im0:
                    im0.load()
                    im = im0.convert("RGB")
                w0, h0 = im.size
                if w0 < 8 or h0 < 8:
                    raise ValueError("tiny cover")
                side = min(w0, h0)
                l = (w0 - side) // 2
                t = (h0 - side) // 2
                im = im.crop((l, t, l + side, t + side)).resize((d, d), Image.LANCZOS)
                arr = np.asarray(im, dtype=np.float32) / 255.0
                ly, lx = np.mgrid[0:d, 0:d].astype(np.float32)
                rr = np.sqrt((lx + 0.5 - d * 0.5) ** 2
                             + (ly + 0.5 - d * 0.5) ** 2) / (d * 0.5)
                vig = 1.0 - 0.20 * np.clip((rr - 0.72) / 0.28, 0.0, 1.0) ** 1.5
                arr = arr * vig[..., None]
                rgba = np.dstack([
                    np.clip(arr * 255.0 + 0.5, 0.0, 255.0).astype(np.uint8),
                    gd["label_mask"]])
                lab = Image.fromarray(rgba, "RGBA")
            except Exception:
                lab = None
            if len(self._label_cache) > 10:
                self._label_cache.clear()
            self._label_cache[ck] = lab
            return (lab, ck) if lab is not None else (None, None)
        except Exception:
            return None, None

    def _effective_cover(self, st, gd: dict) -> str:
        """R15：当前应显示的封面路径。

        优先用 state 里的封面；封面为空/None/加载中/文件损坏时**沿用上一张有效封面**
        （切歌转圈与新封面加载期间不再闪回占位唱片）；只有从未见过有效封面时才返回 ""，
        由调用方回退 R10 占位黑胶。记忆失效（文件被删/损坏）时清空并回退占位。
        """
        d = int(gd["label_d"])
        cur = ""
        if isinstance(st, dict):
            cur = st.get("cover") or ""
        cur = str(cur) if cur else ""
        if cur and self._load_cover_label(cur, d, gd)[0] is not None:
            self._last_cover_path = cur
            return cur
        last = self._last_cover_path
        if last and self._load_cover_label(last, d, gd)[0] is not None:
            return last
        self._last_cover_path = None
        return ""

    def _label_for(self, st: dict, gd: dict, opts: dict):
        """取当前曲目的旋转标签（真实封面圆裁 / 保留的上一曲封面 / 占位黑胶）；返回 (img, 身份 key)。"""
        d = int(gd["label_d"])
        path = self._effective_cover(st, gd)
        if path:
            lab, ck = self._load_cover_label(path, d, gd)
            if lab is not None:
                return lab, ck
        acc0, _, _ = self._accent_cols(opts, 0.0)
        pk = ("ph", d, self.variant, opts["palette"], opts["c1_hex"], opts["c2_hex"])
        lab = self._label_cache.get(pk)
        if lab is None:
            lab = self._placeholder_label(d, float(gd["r_lab"]), acc0)
            if len(self._label_cache) > 10:
                self._label_cache.clear()
            self._label_cache[pk] = lab
        return lab, pk

    def _spin_deg(self, touch) -> float:
        """R13：从 state["touch"]["disc"]["spin"]（0..1 进度）取整盘转圈角度（0..360°）。

        使用 R9 的 cubic-bezier ease-out（_EASE_OUT_LUT），0 → 0°，1 → 360°（≡ 0/2π）。
        """
        self.last_spin_progress = 0.0
        if not isinstance(touch, dict):
            return 0.0
        d = touch.get("disc")
        if not isinstance(d, dict):
            return 0.0
        try:
            pr = float(d.get("spin", 0.0))
        except (TypeError, ValueError):
            return 0.0
        if pr != pr or not math.isfinite(pr):
            return 0.0
        pr = max(0.0, min(1.0, pr))
        if pr <= 0.0:
            return 0.0
        self.last_spin_progress = pr
        if pr >= 1.0:
            return 0.0           # 转满一周 = 360° ≡ 0（回 0/2π，画面与未转逐像素一致）
        return 360.0 * ease_out(pr)

    def _draw_disc(self, bg: "Image.Image", gd: dict, st: dict, opts: dict,
                   playing: bool, dt: float, touch: dict | None = None,
                   rotate: str = "cw") -> "Image.Image":
        """合成一帧圆盘：静态黑胶底 → 旋转标签（封面/占位）→ 中心孔 → R13 整盘转圈。

        正常播放时整盘匀速 36°/s；R13 切歌反馈 = 整张唱片位图在 0.40s 内额外旋转
        +360°（ease-out，作用到包含黑胶底/标签/中心孔的整张圆盘位图，不动歌词区）。
        """
        if playing and dt > 0.0:
            self._disc_angle = (self._disc_angle + dt * self.DISC_DEG_PER_S) % 360.0
        lab, lkey = self._label_for(st, gd, opts)
        ang = float(self._disc_angle)
        rk = (lkey, round(ang, 3))
        if self._lab_rot_key != rk or self._lab_rot is None:
            if abs(ang) < 1e-4:
                self._lab_rot = lab
            else:
                self._lab_rot = lab.rotate(-ang, resample=Image.BICUBIC)
            self._lab_rot_key = rk
        spin = self._spin_deg(touch)
        self.last_spin_deg = spin
        S = gd["base_rgb"].size[0]
        bx, by = int(gd["bx"]), int(gd["by"])
        if spin <= 0.0:
            # R14：常规帧直接分层贴到背景，省掉中间 RGBA 画布与一次整盘 paste
            bg.paste(gd["base_rgb"], (bx, by), gd["base_mask"])
            bg.paste(self._lab_rot, (int(gd["label_x"]), int(gd["label_y"])), self._lab_rot)
            top0 = gd["top_rgba"]
            bg.paste(top0, (int(gd["top_x"]), int(gd["top_y"])), top0)
            return bg
        canvas = Image.new("RGBA", (S, S), (0, 0, 0, 0))
        canvas.paste(gd["base_rgb"], (0, 0), gd["base_mask"])
        canvas.paste(self._lab_rot, (int(gd["label_x"]) - bx, int(gd["label_y"]) - by),
                     self._lab_rot)
        top = gd["top_rgba"]
        canvas.paste(top, (int(gd["top_x"]) - bx, int(gd["top_y"]) - by), top)
        # 绕圆盘真实圆心旋转（不用画布几何中心，避免半像素偏心晃动）
        canvas = canvas.rotate(-spin, resample=Image.BICUBIC,
                               center=(float(gd["dcx"]) - bx, float(gd["dcy"]) - by))
        bg.paste(canvas, (bx, by), canvas)
        return bg

    # ---- R13：右侧 iOS 风格竖直音量条（横屏最右缘；取代 R11/R12 的左侧物理音量 HUD） ----
    IOS_VOL_W = 28              # 胶囊宽（逻辑 px）
    IOS_VOL_H = 196             # 胶囊高（逻辑 px）：占逻辑高 360 的 54%
    IOS_VOL_CX_MARGIN = 24.0    # 胶囊中心距逻辑右缘 24px → 胶囊 x∈[922,950]（在右缘 912..960 内）

    @classmethod
    def _ios_vol_geom(cls, w: int, h: int) -> dict:
        bw, bh = cls.IOS_VOL_W, cls.IOS_VOL_H
        cx = float(w) - cls.IOS_VOL_CX_MARGIN
        cy = float(h) * 0.5
        return {"cx": cx, "cy": cy, "w": float(bw), "h": float(bh),
                "x0": cx - bw * 0.5, "x1": cx + bw * 0.5,
                "y0": cy - bh * 0.5, "y1": cy + bh * 0.5}

    def _apply_volume_hud(self, img: "Image.Image", w: int, h: int, touch,
                          opts: dict, rotate: str = "cw", acc=None) -> "Image.Image":
        if not isinstance(touch, dict):
            return img
        vd = touch.get("vol")
        if not isinstance(vd, dict):
            return img
        try:
            alpha = float(vd.get("alpha", 0.0))
            value = float(vd.get("value", 0.0))
        except (TypeError, ValueError):
            return img
        if alpha != alpha or value != value:
            return img
        alpha = max(0.0, min(1.0, alpha))
        value = max(0.0, min(1.0, value))
        if alpha <= 0.02:
            return img
        try:
            return self._draw_volume_hud(img, w, h, value, alpha, opts, rotate, acc)
        except Exception:
            return img

    def _draw_volume_hud(self, img: "Image.Image", w: int, h: int, value: float,
                         alpha: float, opts: dict, rotate: str = "cw",
                         acc=None) -> "Image.Image":
        """横屏最右缘竖直 iOS 音量条：半透明玻璃胶囊 + 自下而上白色填充 + 矢量喇叭 + 百分比。

        全部绘制在逻辑画布最右 48px 区（x∈[912,960]），不进入歌词区（x≤912），
        最终由 runner 旋转到物理屏（cw 下 逻辑 x>912 = 物理 y>912）。
        """
        gm = self._ios_vol_geom(w, h)
        cx, cy = gm["cx"], gm["cy"]
        bw, bh = gm["w"], gm["h"]
        x0, x1, y0, y1 = gm["x0"], gm["x1"], gm["y0"], gm["y1"]
        a = max(0.0, min(1.0, float(alpha)))
        v = max(0.0, min(1.0, float(value)))
        overlay = Image.new("RGBA", (w, h), (0, 0, 0, 0))
        d = ImageDraw.Draw(overlay)
        # 胶囊半径（全圆角）
        rad = bw * 0.5
        bg_a = int(round(196.0 * a))
        pill = [x0, y0, x1, y1]
        # 1) 半透明深色毛玻璃底
        d.rounded_rectangle(pill, radius=rad, fill=(10, 14, 26, bg_a))
        # 2) 白色填充：自下往上，随 value 增长（圆角）；空值不画
        ins = 3.5
        inner_h = bh - ins * 2.0
        fh = inner_h * v
        if fh > 0.6:
            fy0 = (y1 - ins) - fh
            fy1 = y1 - ins
            frad = min((bw - ins * 2.0) * 0.5, fh * 0.5)
            # 填充主体（近白）+ 顶端 1px 高光提亮
            d.rounded_rectangle([x0 + ins, fy0, x1 - ins, fy1], radius=frad,
                                fill=(246, 249, 253, int(round(244.0 * a))))
            if fh > 6:
                hx0 = x0 + ins + frad * 0.75
                hx1 = x1 - ins - frad * 0.75
                if hx1 > hx0 + 1:
                    d.line([(hx0, fy0 + 1.2), (hx1, fy0 + 1.2)],
                           fill=(255, 255, 255, int(round(255.0 * a))), width=1)
        # 3) 玻璃边界细描边（淡白）
        d.rounded_rectangle(pill, radius=rad, outline=(255, 255, 255, int(round(52.0 * a))),
                            width=1)
        # 4) 顶部矢量喇叭图标（不依赖 emoji 字体）
        s = 8.4
        iy = y0 - 15.0
        ic_a = int(round(240.0 * a))
        ic_col = (234, 240, 251, ic_a)
        d.polygon([(cx - s * 0.72, iy - s * 0.26), (cx - s * 0.34, iy - s * 0.26),
                   (cx + s * 0.10, iy - s * 0.62), (cx + s * 0.10, iy + s * 0.62),
                   (cx - s * 0.34, iy + s * 0.26), (cx - s * 0.72, iy + s * 0.26)],
                  fill=ic_col)
        arc_col = (216, 228, 246, int(round((205.0 if v > 0.0 else 90.0) * a)))
        try:
            d.arc([cx - s * 0.10, iy - s * 0.50, cx + s * 0.86, iy + s * 0.50],
                  start=-52, end=52, fill=arc_col, width=1)
            d.arc([cx - s * 0.10, iy - s * 0.90, cx + s * 1.46, iy + s * 0.90],
                  start=-46, end=46, fill=arc_col, width=1)
        except Exception:
            pass
        # 5) 百分比文字（胶囊下方居中）
        txt = "%d%%" % int(round(v * 100.0))
        fs = 12
        font = _cached_font(fs, bold=True)
        ty = y1 + 15.0
        if font is not None:
            _draw_tracked(d, cx + 0.6, ty + 0.7, txt, font, (2, 4, 10, int(round(150.0 * a))), 0.0)
            _draw_tracked(d, cx, ty, txt, font, (228, 236, 249, int(round(238.0 * a))), 0.0)
        return Image.alpha_composite(img.convert("RGBA"), overlay).convert("RGB")

    @staticmethod
    def _message_for(status: str, st: dict | None, track: dict) -> tuple[str, str, str]:
        online = True if not st else bool(st.get("online", True))
        detail = (st or {}).get("detail") or ""
        if status == "loading":
            return "正在获取歌词…", "Loading lyrics", "♪"
        if status == "no_lyrics":
            if not online:
                return "未找到歌词", "No lyrics · 可在设置中开启在线歌词", "♪"
            if track.get("title"):
                return "未找到歌词", "No lyrics found · 暂无匹配歌词", "♪"
            return "未找到歌词", "No lyrics found", "♪"
        if status == "error":
            return "歌词暂不可用", "Lyrics unavailable", "♪"
        return "未检测到正在播放的媒体", "No media playing · 播放音乐后自动显示歌词", "♪"

    def _disp_at(self, t: float) -> float:
        """当前屏幕上的歌词位置（行单位，浮点）；缓动可随时从当前值重定向。"""
        tw = self._tw
        if tw is None:
            return self._disp
        prog = (t - tw["t0"]) / tw["dur"]
        if prog >= 1.0:
            self._disp = tw["to"]
            self._tw = None
            return self._disp
        if prog <= 0.0:
            return tw["from"]
        e = ease_out(prog) if tw["ease"] == "out" else ease_in_out(prog)
        self._disp = tw["from"] + (tw["to"] - tw["from"]) * e
        return self._disp

    @staticmethod
    def _line_alpha(ap: float, nb_alpha: float) -> float:
        """离中心的距离 → 透明度（R13 多行列表）：当前行 1.0，相邻行 nb_alpha，
        ±2 行约 0.45*nb_alpha，±3 行再减半（最外行极淡渐隐）。"""
        if ap <= 0.0:
            return 1.0
        if ap <= 1.0:
            return 1.0 - (1.0 - nb_alpha) * _smoothstep(0.12, 1.0, ap)
        if ap <= 2.0:
            return nb_alpha * (1.0 - 0.55 * _smoothstep(1.0, 2.0, ap))
        return nb_alpha * 0.45 * (1.0 - 0.63 * _smoothstep(2.0, 3.0, ap))

    # ---- R12/R13：进度反馈（进度条高亮 + 时间提示，Editorial Calm 风格） ----
    @staticmethod
    def _seek_feedback(touch):
        """从 state["touch"]["seek"] 取反馈；无效/已淡出返回 None。

        R13 扩展字段（旧 dict 缺省时行为与 R12 完全一致）：
          line_index 目标歌词行、scroll_pos 滚动列表连续位置、hint_style "line"（mm:ss）。
        """
        if not isinstance(touch, dict):
            return None
        sd = touch.get("seek")
        if not isinstance(sd, dict):
            return None
        try:
            ratio = float(sd.get("ratio", 0.0))
            alpha = float(sd.get("alpha", 0.0))
            hint = float(sd.get("hint_alpha", 0.0))
        except (TypeError, ValueError):
            return None
        if ratio != ratio or alpha != alpha or hint != hint:
            return None
        if alpha <= 0.01 and hint <= 0.01:
            return None
        tm = sd.get("time")
        tt = sd.get("total")
        try:
            tm = None if tm is None else float(tm)
            tt = None if tt is None else float(tt)
        except (TypeError, ValueError):
            tm = tt = None
        if tm is not None and (tm != tm or not math.isfinite(tm)):
            tm = None
        if tt is not None and (tt != tt or not math.isfinite(tt)):
            tt = None
        fb = {"ratio": max(0.0, min(1.0, ratio)),
              "alpha": max(0.0, min(1.0, alpha)),
              "hint_alpha": max(0.0, min(1.0, hint)),
              "dragging": bool(sd.get("dragging", False)),
              "time": tm, "total": tt,
              "line_index": None, "scroll_pos": None, "hint_style": "bar"}
        li = sd.get("line_index")
        if li is not None:
            try:
                li = int(li)
            except (TypeError, ValueError):
                li = None
        fb["line_index"] = li
        sp = sd.get("scroll_pos")
        if sp is not None:
            try:
                sp = float(sp)
            except (TypeError, ValueError):
                sp = None
            if sp is not None and (sp != sp or not math.isfinite(sp)):
                sp = None
        fb["scroll_pos"] = sp
        fb["hint_style"] = "line" if sd.get("hint_style") == "line" else "bar"
        return fb

    @staticmethod
    def _fmt_mmss(sec) -> str:
        try:
            v = float(sec)
        except (TypeError, ValueError):
            return "--:--"
        if v != v or v < 0 or not math.isfinite(v):
            return "--:--"
        v = int(v)
        return "%02d:%02d" % (v // 60, v % 60)

    @classmethod
    def _seek_hint_text(cls, fb: dict) -> str:
        """时间提示文本：R12 bar 样式 "目标 / 总时长"；R13 line 样式仅该句时间点 mm:ss。"""
        tm = fb.get("time")
        if fb.get("hint_style") == "line":
            return cls._fmt_mmss(tm) if tm is not None else "--:--"
        tt = fb.get("total")
        t_s = cls._fmt_mmss(tm) if tm is not None else "--:--"
        d_s = cls._fmt_mmss(tt) if (tt is not None and tt > 0) else "--:--"
        return "%s / %s" % (t_s, d_s)

    def _draw_seek_hint(self, d_ov, w: int, h: int, fb: dict, x1: float, by: float,
                        align: str = "right", cx: float | None = None) -> None:
        """进度条旁时间提示（浅蓝白 + 贴字暗影；不遮挡歌词主体）。"""
        ha = float(fb.get("hint_alpha", 0.0))
        if ha <= 0.02:
            return
        text = self._seek_hint_text(fb)
        fs = max(11, int(round(h * 0.036)))
        font = _cached_font(fs, bold=True)
        if font is None:
            return
        tr = fs * 0.04
        try:
            adv = [_char_adv(font, ch) for ch in text]
        except Exception:
            return
        tw = sum(adv) + tr * max(0, len(text) - 1)
        if align == "right":
            scx = x1 - tw * 0.5
        else:
            scx = (cx if cx is not None else w * 0.5)
        scy = by - fs * 1.05
        a = int(round(255.0 * ha))
        _draw_tracked(d_ov, scx + 0.6, scy + 0.7, text, font, (2, 4, 10, int(a * 0.55)), tr)
        _draw_tracked(d_ov, scx, scy, text, font, (214, 228, 246, a), tr)

    def _apply_seek_hud(self, img: "Image.Image", w: int, h: int, seek_fb: dict,
                        opts: dict, acc=None) -> "Image.Image":
        """降级态（无歌词/无媒体）也显示进度条 + 时间提示（独立覆盖层）。"""
        if seek_fb is None:
            return img
        try:
            overlay = Image.new("RGBA", (w, h), (0, 0, 0, 0))
            d_ov = ImageDraw.Draw(overlay)
            p = self._p
            if acc is not None:
                acc_rgb = tuple(int(round(float(v) * 255.0)) for v in acc)
            else:
                acc_rgb = (245, 248, 252)
            x0, x1 = w * 0.125, w * 0.875
            by = float(h - max(18, int(round(h * 0.062))))
            frac = seek_fb["ratio"]
            bar_mul = seek_fb["alpha"]
            dragging = seek_fb["dragging"]
            d_ov.line([(x0, by), (x1, by)], fill=(255, 255, 255, p["track_alpha"]),
                      width=max(1, p["track_w"]))
            if frac > 0.0 and bar_mul > 0.02:
                xe = x0 + (x1 - x0) * frac
                mix = 0.30 if dragging else 0.16
                hc = tuple(int(round(float(v) * (1.0 - mix) + 255.0 * mix)) for v in acc_rgb)
                bw = max(1, p["prog_w"]) + (1 if dragging else 0)
                d_ov.line([(x0, by), (xe, by)],
                          fill=hc + (int(max(140, p["bar_alpha"]) * bar_mul),), width=bw)
                r = 3.4 if dragging else 2.7
                d_ov.ellipse([xe - r, by - r, xe + r, by + r],
                             fill=hc + (int(246 * bar_mul),))
            self._draw_seek_hint(d_ov, w, h, seek_fb, x1, by)
            base = img.convert("RGBA")
            return Image.alpha_composite(base, overlay).convert("RGB")
        except Exception:
            return img

    def _text_layer(self, text: str, font, tracking: float, rgb, a: int):
        """R14：取 (RGBA 文本图层, total_advance)；掩码与着色图层按内容缓存。"""
        mk = (text, font, _font_cache_sig(font), round(float(tracking), 2))
        hit = self._tmask_cache.get(mk)
        if hit is None:
            mask, total = _build_text_mask(font, text, tracking)
            hit = (mask, total)
            if len(self._tmask_cache) > 192:
                self._tmask_cache.clear()
            self._tmask_cache[mk] = hit
        mask, total = hit
        a = max(0, min(255, int(a)))
        fk = (mk, tuple(int(v) for v in rgb), a)
        layer = self._timg_cache.get(fk)
        if layer is None:
            layer = Image.new("RGBA", mask.size, tuple(int(v) for v in rgb) + (0,))
            layer.putalpha(mask.point(_alpha_lut(a)))
            if len(self._timg_cache) > 160:
                self._timg_cache.clear()
            self._timg_cache[fk] = layer
        return layer, total

    def _text_paint(self, text: str, font, tracking: float, rgb, a: int):
        """R28：取 (纯色 RGB 图, 着色 alpha L 掩码, total)，供 RGB 底直接 paste 绘制。"""
        mk = (text, font, _font_cache_sig(font), round(float(tracking), 2))
        hit = self._tmask_cache.get(mk)
        if hit is None:
            mask, total = _build_text_mask(font, text, tracking)
            hit = (mask, total)
            if len(self._tmask_cache) > 192:
                self._tmask_cache.clear()
            self._tmask_cache[mk] = hit
        mask, total = hit
        a = max(0, min(255, int(a)))
        fk = (mk, tuple(int(v) for v in rgb), a)
        hitp = self._tpaint_cache.get(fk)
        if hitp is None:
            alpha_mask = mask.point(_alpha_lut(a))
            rgb_img = Image.new("RGB", mask.size, tuple(int(v) for v in rgb))
            hitp = (rgb_img, alpha_mask, total)
            if len(self._tpaint_cache) > 160:
                self._tpaint_cache.clear()
                self._glow_cache.clear()
            self._tpaint_cache[fk] = hitp
        return hitp

    def _render_lyrics(self, bg: Image.Image, g, w, h, st, lines, track,
                       acc, t, lsize, font_key, opts=None, cover_on: bool = True,
                       playing: bool = True, dt: float = 0.0, touch=None,
                       rotate: str = "cw") -> Image.Image:
        p = self._p
        pos = float(st.get("pos") or 0.0)
        duration = float(st.get("duration") or 0.0)
        synced = bool(st.get("synced", True))
        from .lyrics import index_at
        idx = index_at(lines, pos)
        n = len(lines)
        seek_fb = self._seek_feedback(touch)
        # R13：歌词滚动中 —— 列表按连续滚动位置跟手（scroll_pos = base_index + delta_lines）
        scroll_pos = None
        if (seek_fb is not None and seek_fb.get("dragging")
                and seek_fb.get("scroll_pos") is not None and n > 0):
            scroll_pos = max(0.0, min(float(n - 1), float(seek_fb["scroll_pos"])))
        # 切行/跳转：从当前屏幕上的位置起步，可被下一次切行打断（不回跳目标值）
        tkey = (track.get("title", ""), track.get("artist", ""), n,
                round(float(lines[0].get("t", 0.0)), 2) if n else 0.0,
                round(float(lines[-1].get("t", 0.0)), 2) if n else 0.0)
        prev_pos = self._last_lyric_pos
        self._last_lyric_pos = pos
        if self._track_key != tkey:
            self._track_key = tkey
            self._idx = idx
            self._disp = float(idx)
            self._tw = None
        elif scroll_pos is None and idx != self._idx:
            # R29：进度小幅回跳（如暂停同步误差 <0.8s）导致跨行时不触发跳转动画，
            # 保持当前显示行，避免画面来回跳动；大幅 seek 才播放跳转动画。
            small_back = (idx < self._idx and prev_pos is not None
                          and 0.0 <= (prev_pos - pos) < self.SMALL_BACK_S)
            if not small_back:
                cur = self._disp_at(t)
                step = abs(idx - self._idx)
                # 前进单行 = 顺序切行（ease-out）；后退或多步 = seek 跳转（ease-in-out）
                back = idx < self._idx
                advance = (step == 1) and (not back)
                self._tw = {"from": float(cur), "to": float(idx), "t0": t,
                            "dur": self.DUR_ADVANCE if advance else self.DUR_SEEK,
                            "ease": "out" if advance else "inout"}
                self._idx = idx
        if scroll_pos is not None:
            ydisp = float(scroll_pos)
            self._disp = ydisp
            self._idx = int(math.floor(ydisp + 0.5))
            self._tw = None
        else:
            ydisp = self._disp_at(t)

        # R10 布局：逻辑左 1/3 圆盘（cw 旋转后物理顶部），右 2/3 歌词；圆盘不遮挡文字
        lx0 = 0.0
        disc_on = False
        if cover_on and opts is not None:
            try:
                gd = self._disc_geo(w, h)
                bg = self._draw_disc(bg, gd, st, opts, playing, dt,
                                     touch=touch, rotate=rotate)
                lx0 = float(gd["zone"])
                disc_on = True
            except Exception:
                disc_on = False
                lx0 = 0.0
        region_w = float(w) - lx0
        center_x = lx0 + region_w * 0.5

        base_size = float(lsize) * p["cur_scale"]
        center_y = h * 0.50
        # R13：多行滚动列表 —— 中心高亮行 + 上下各 3 行渐隐（共 7 行）；行距同时受
        # 垂直安全区约束（上不压曲名标签、下不压进度条）
        spacing = min(base_size * p["line_space"],
                      max(8.0, (center_y - h * 0.165) / 3.0),
                      max(8.0, (h * 0.855 - center_y) / 3.0))
        max_w = region_w * (0.88 if disc_on else 0.86)

        lo = max(0, int(math.floor(ydisp)) - 3)
        hi = min(n - 1, int(math.ceil(ydisp)) + 3)
        items = []
        for j in range(lo, hi + 1):
            if j < 0 or j >= n:
                continue
            pj = float(j) - ydisp              # 0 = 视觉中心；负=上方；正=下方
            ap = abs(pj)
            if ap > 3.05:
                continue
            y = center_y + pj * spacing
            # 极外行不侵入顶部标签/底部进度区域
            if y < h * 0.14 or y > h * 0.885:
                continue
            alpha = self._line_alpha(ap, p["nb_alpha"])
            if alpha <= 0.02:
                continue
            text = str(lines[j].get("text", ""))
            if not text:
                continue
            is_cur = ap < 0.35
            tt = _smoothstep(0.0, 1.0, min(1.0, ap))
            scale = 1.0 + (p["nb_scale"] - 1.0) * tt
            if ap > 1.0:
                scale *= max(0.80, 1.0 - 0.10 * (ap - 1.0))
            fs = max(11, int(round(base_size * scale)))
            bold = is_cur
            track_em = p["cur_track"] if is_cur else p["nb_track"]
            tracking = fs * track_em
            font, text = _fit_font(text, font_key, fs, max_w, bold=bold, tracking=tracking)
            if font is None:
                continue
            if is_cur:
                rgb = (246, 248, 252)          # 实色近白，不透明度 100%，不压在半透明亮面上
            else:
                mix = min(1.0, ap)
                col = _WHITE * (1.0 - mix) + _SOFT * mix
                rgb = tuple(int(round(float(v) * 255.0)) for v in col)
            a = int(round(255.0 * alpha))
            items.append((ap, text, font, y, rgb, a, float(tracking)))
        items.sort(key=lambda it: -it[0])
        # R28 快速路径：稳态（无转场/无 seek 反馈/缓存开启）在 RGB 底直接绘制，
        # 避免整帧 RGBA 叠层与多次全帧 alpha_composite；异常/重叠时回退旧路径。
        if self.cache_enabled and self._tw is None and bg.mode == "RGB":
            try:
                fast_img = self._render_lyrics_fast_rgb(
                    bg, w, h, items, synced, duration, pos, lx0, region_w,
                    center_x, acc, opts, track, font_key, lsize, p, seek_fb)
                if fast_img is not None:
                    return fast_img
            except Exception:
                pass
        overlay = Image.new("RGBA", (w, h), (0, 0, 0, 0))
        d_ov = ImageDraw.Draw(overlay)
        # R14：文本走图层缓存贴图（逐字渲染只在内容/样式变化时发生）
        # R28：不重叠且不越界的行直接 paste（透明底等价、免 alpha_composite 裁剪/回写）
        placed_rects: list[tuple[int, int, int, int]] = []

        def _place_layer(layer: "Image.Image", left: float, top: float) -> None:
            lx, ly = int(round(left)), int(round(top))
            lw, lh = layer.size
            rect = (lx, ly, lx + lw, ly + lh)
            overlap = any(not (rect[2] <= r[0] or rect[0] >= r[2]
                               or rect[3] <= r[1] or rect[1] >= r[3])
                          for r in placed_rects)
            if (not overlap and lx >= 0 and ly >= 0
                    and lx + lw <= w and ly + lh <= h):
                overlay.paste(layer, (lx, ly))
            else:
                _blit_rgba(overlay, layer, left, top)
            placed_rects.append(rect)

        for _ap, text, font, y, rgb, a, tracking in items:
            if self.cache_enabled:
                layer, total = self._text_layer(text, font, tracking, rgb, a)
                _place_layer(layer, center_x - total / 2.0 - _TEXT_PAD,
                             y - layer.size[1] / 2.0)
            else:
                _draw_tracked(d_ov, center_x, y, text, font, rgb + (a,), tracking)
        # 文字层 alpha 直接作为柔光/暗影 mask（避免逐字重复绘制到第二张掩码图）
        mask = overlay.getchannel("A")

        # 过渡期间给文字加极轻运动模糊（emil：blur 弥合两行交叠，转场更整体）
        if self._tw is not None:
            tw = self._tw
            prog = (t - tw["t0"]) / tw["dur"]
            prog = 0.0 if prog < 0.0 else (1.0 if prog > 1.0 else prog)
            r_blur = 0.9 * (1.0 - prog)
            if r_blur > 0.06:
                try:
                    from PIL import ImageFilter
                    overlay = overlay.filter(ImageFilter.GaussianBlur(r_blur))
                    d_ov = ImageDraw.Draw(overlay)
                except Exception:
                    pass

        acc_rgb = tuple(int(round(float(v) * 255.0)) for v in acc)
        # 顶部上标签：曲名 · 歌手（小字号 + 正字距 tracking + 弱化亮度）
        meta = self._meta_text(track)
        if meta:
            ms = max(11, int(round(h * 0.041)))
            mtr = p["meta_track"] * ms / 15.0
            mf, meta2 = _fit_font(meta, font_key, ms, region_w * 0.84, bold=False, tracking=mtr)
            if mf is not None:
                ma = int(round(255.0 * p["meta_alpha"]))
                if self.cache_enabled:
                    _mlayer, _mtot = self._text_layer(meta2, mf, float(mtr),
                                                      (184, 202, 226), ma)
                    _place_layer(_mlayer, center_x - _mtot / 2.0 - _TEXT_PAD,
                                 h * 0.086 - _mlayer.size[1] / 2.0)
                else:
                    _draw_tracked(d_ov, center_x, h * 0.086, meta2, mf,
                                  (184, 202, 226, ma), float(mtr))
                hy = h * 0.086 + ms * 1.02
                hw2 = 11.0 if self.variant == "v1" else 16.0
                d_ov.line([(center_x - hw2, hy), (center_x + hw2, hy)],
                          fill=acc_rgb + (150,), width=1)

        # 文本柔光（R14：1/4 低分辨率模糊，半径按比例减半，等效柔光范围不变）
        try:
            from PIL import ImageFilter
            lw2, lh2 = max(8, w // 4), max(8, h // 4)
            mlow = mask.resize((lw2, lh2), Image.BOX)
            gblur = mlow.filter(ImageFilter.GaussianBlur(radius=max(0.8, lsize * 0.055)))
            glow_mask = gblur.resize((w, h), Image.BILINEAR)
            # R28：柔光+暗影合并单层，且仅在非零 bbox 区域合成（其余区域不变）
            base = bg.convert("RGBA")
            gbox = glow_mask.getbbox()
            if gbox:
                combined = _glow_combined_layer(glow_mask, acc_rgb, p["halo"])
                base.paste(Image.alpha_composite(base.crop(gbox), combined.crop(gbox)),
                           gbox)
        except Exception:
            base = bg.convert("RGBA")

        # 底部进度条：细线 + 强调色 + 圆点（仅同步歌词且有时长；R10 起对齐歌词区）
        # R12/R13：反馈期间进度条按目标 ratio 跟手高亮、时间提示随 ratio 更新
        # （R13 歌词滚动时它只是进度指示，随选中句时间点移动，不是滑动对象）
        if synced and duration > 0:
            x0, x1 = lx0 + region_w * 0.125, lx0 + region_w * 0.875
            by = float(h - max(18, int(round(h * 0.062))))
            frac = max(0.0, min(1.0, pos / duration))
            bar_mul = 1.0
            dragging = False
            if seek_fb is not None:
                frac = seek_fb["ratio"]
                bar_mul = seek_fb["alpha"]
                dragging = seek_fb["dragging"]
            d_ov.line([(x0, by), (x1, by)], fill=(255, 255, 255, p["track_alpha"]),
                      width=p["track_w"])
            if frac > 0.0 and bar_mul > 0.02:
                xe = x0 + (x1 - x0) * frac
                if seek_fb is not None:
                    # 高亮：强调色向亮白混合（拖动中更亮），线宽 +1，圆点略大 + 极细外圈
                    mix = 0.30 if dragging else 0.16
                    hc = tuple(int(round(float(v) * (1.0 - mix) + 255.0 * mix))
                               for v in acc_rgb)
                    bw = p["prog_w"] + (1 if dragging else 0)
                    d_ov.line([(x0, by), (xe, by)],
                              fill=hc + (int(p["bar_alpha"] * bar_mul),), width=bw)
                    if p["knob"] or dragging:
                        r = 3.4 if dragging else 2.7
                        d_ov.ellipse([xe - r, by - r, xe + r, by + r],
                                     fill=hc + (int(246 * bar_mul),))
                    if dragging:
                        d_ov.ellipse([xe - 5.6, by - 5.6, xe + 5.6, by + 5.6],
                                     outline=hc + (int(110 * bar_mul),), width=1)
                else:
                    d_ov.line([(x0, by), (xe, by)], fill=acc_rgb + (p["bar_alpha"],),
                              width=p["prog_w"])
                    if p["knob"]:
                        r = 2.7
                        d_ov.ellipse([xe - r, by - r, xe + r, by + r],
                                     fill=acc_rgb + (246,))
            if seek_fb is not None and seek_fb["hint_alpha"] > 0.02:
                self._draw_seek_hint(d_ov, w, h, seek_fb, x1, by)
        elif seek_fb is not None and seek_fb["hint_alpha"] > 0.02:
            x0, x1 = lx0 + region_w * 0.125, lx0 + region_w * 0.875
            by = float(h - max(18, int(round(h * 0.062))))
            self._draw_seek_hint(d_ov, w, h, seek_fb, x1, by, align="center", cx=center_x)
        # R28：最终文字/进度条叠层只在 overlay 非零 bbox 区域 alpha_composite
        obox = overlay.getbbox()
        base_rgb = base.convert("RGB")
        if obox:
            comp = Image.alpha_composite(base.crop(obox), overlay.crop(obox))
            base_rgb.paste(comp.convert("RGB"), obox)
        return base_rgb

    def _render_lyrics_fast_rgb(self, bg, w, h, items, synced, duration, pos,
                                lx0, region_w, center_x, acc, opts, track,
                                font_key, lsize, p, seek_fb=None):
        """R28：稳态歌词 RGB 直绘快速路径；失败或布局重叠返回 None 走旧路径。"""
        from PIL import ImageFilter
        work = bg.copy()
        acc_rgb = tuple(int(round(float(v) * 255.0)) for v in acc)

        def _check_rect(lw, lh, left, top):
            lx, ly = int(round(left)), int(round(top))
            if lx < 0 or ly < 0 or lx + lw > w or ly + lh > h:
                return None
            return lx, ly

        line_ops = []
        for _ap, text, font, y, rgb, a, tracking in items:
            rgb_img, amask, total = self._text_paint(text, font, tracking, rgb, a)
            pos_xy = _check_rect(rgb_img.size[0], rgb_img.size[1],
                                 center_x - total / 2.0 - _TEXT_PAD,
                                 y - rgb_img.size[1] / 2.0)
            if pos_xy is None:
                return None
            line_ops.append((rgb_img, amask, pos_xy[0], pos_xy[1]))

        # 文字 alpha 掩码/柔光（仅歌词行参与柔光；按行图层对象+位置缓存模糊结果）
        if line_ops:
            gkey = (w, h, round(float(lsize), 2),
                    tuple((id(amask), lx, ly) for _rgb, amask, lx, ly in line_ops))
            glow_mask = self._glow_cache.get(gkey)
            if glow_mask is None:
                mask = Image.new("L", (w, h), 0)
                for _rgb, amask, lx, ly in line_ops:
                    lw, lh = amask.size
                    sub = mask.crop((lx, ly, lx + lw, ly + lh))
                    # screen(a,b)=a+b-a*b/255 等价 alpha-over 的 alpha 合并（支持行间重叠）
                    mask.paste(ImageChops.screen(sub, amask), (lx, ly))
                lw2, lh2 = max(8, w // 4), max(8, h // 4)
                mlow = mask.reduce(4) if (w % 4 == 0 and h % 4 == 0) else mask.resize(
                    (lw2, lh2), Image.BOX)
                gblur = mlow.filter(ImageFilter.GaussianBlur(
                    radius=max(0.8, lsize * 0.055)))
                glow_mask = gblur.resize((w, h), Image.BILINEAR)
                if len(self._glow_cache) >= 8:
                    self._glow_cache.clear()
                self._glow_cache[gkey] = glow_mask
            gbox = glow_mask.getbbox()
            if gbox:
                reg = work.crop(gbox)
                mreg = glow_mask.crop(gbox)
                m1 = mreg.point(_mask_scale_lut(p["halo"]))
                reg.paste(acc_rgb, (0, 0), m1)
                m2 = mreg.point(_mask_scale_lut(0.34))
                reg.paste((2, 4, 10), (0, 0), m2)
                work.paste(reg, gbox)

        for rgb_img, amask, lx, ly in line_ops:
            work.paste(rgb_img, (lx, ly), amask)

        # 顶部曲名/歌手 + 下划线（独立小条叠层）
        meta = self._meta_text(track)
        if meta:
            ms = max(11, int(round(h * 0.041)))
            mtr = p["meta_track"] * ms / 15.0
            mf, meta2 = _fit_font(meta, font_key, ms, region_w * 0.84,
                                  bold=False, tracking=mtr)
            if mf is not None:
                ma = int(round(255.0 * p["meta_alpha"]))
                rgb_img, amask, total = self._text_paint(
                    meta2, mf, float(mtr), (184, 202, 226), ma)
                pos_xy = _check_rect(rgb_img.size[0], rgb_img.size[1],
                                     center_x - total / 2.0 - _TEXT_PAD,
                                     h * 0.086 - rgb_img.size[1] / 2.0)
                if pos_xy is None:
                    return None
                work.paste(rgb_img, pos_xy, amask)
                hy = h * 0.086 + ms * 1.02
                hw2 = 11.0 if self.variant == "v1" else 16.0
                lx0b = max(0, int(math.floor(center_x - hw2)) - 1)
                lx1b = min(w, int(math.ceil(center_x + hw2)) + 1)
                lyb = max(0, int(math.floor(hy)))
                ly1b = min(h, lyb + 2)
                if lx1b > lx0b and ly1b > lyb:
                    ov = Image.new("RGBA", (lx1b - lx0b, ly1b - lyb),
                                   (0, 0, 0, 0))
                    do = ImageDraw.Draw(ov)
                    do.line([(center_x - hw2 - lx0b, hy - lyb),
                             (center_x + hw2 - lx0b, hy - lyb)],
                            fill=acc_rgb + (150,), width=1)
                    box = (lx0b, lyb, lx1b, ly1b)
                    comp = Image.alpha_composite(
                        work.crop(box).convert("RGBA"), ov).convert("RGB")
                    work.paste(comp, box)

        # 底部进度条 / R12-R13 seek 反馈（小条或局部 bbox 叠层）
        if seek_fb is not None or (synced and duration > 0):
            x0, x1 = lx0 + region_w * 0.125, lx0 + region_w * 0.875
            by = float(h - max(18, int(round(h * 0.062))))
            if seek_fb is not None:
                # 反馈含时间提示（y≈305..337 区域），用局部 bbox 的全尺寸透明层绘制后合成
                ov = Image.new("RGBA", (w, h), (0, 0, 0, 0))
                d_ov = ImageDraw.Draw(ov)
                if synced and duration > 0:
                    frac = seek_fb["ratio"]
                    bar_mul = seek_fb["alpha"]
                    dragging = seek_fb["dragging"]
                    d_ov.line([(x0, by), (x1, by)],
                              fill=(255, 255, 255, p["track_alpha"]), width=p["track_w"])
                    if frac > 0.0 and bar_mul > 0.02:
                        xe = x0 + (x1 - x0) * frac
                        mix = 0.30 if dragging else 0.16
                        hc = tuple(int(round(float(v) * (1.0 - mix) + 255.0 * mix))
                                   for v in acc_rgb)
                        bw = p["prog_w"] + (1 if dragging else 0)
                        d_ov.line([(x0, by), (xe, by)],
                                  fill=hc + (int(p["bar_alpha"] * bar_mul),), width=bw)
                        if p["knob"] or dragging:
                            r = 3.4 if dragging else 2.7
                            d_ov.ellipse([xe - r, by - r, xe + r, by + r],
                                         fill=hc + (int(246 * bar_mul),))
                        if dragging:
                            d_ov.ellipse([xe - 5.6, by - 5.6, xe + 5.6, by + 5.6],
                                         outline=hc + (int(110 * bar_mul),), width=1)
                if seek_fb["hint_alpha"] > 0.02:
                    if synced and duration > 0:
                        self._draw_seek_hint(d_ov, w, h, seek_fb, x1, by)
                    else:
                        self._draw_seek_hint(d_ov, w, h, seek_fb, x1, by,
                                             align="center", cx=center_x)
                obox = ov.getbbox()
                if obox:
                    comp = Image.alpha_composite(
                        work.crop(obox).convert("RGBA"), ov.crop(obox)).convert("RGB")
                    work.paste(comp, obox)
            else:
                frac = max(0.0, min(1.0, pos / duration))
                bx0 = max(0, int(math.floor(min(x0, x1))) - 5)
                bx1 = min(w, int(math.ceil(max(x0, x1))) + 5)
                by0 = max(0, int(math.floor(by)) - 6)
                by1 = min(h, int(math.ceil(by)) + 6)
                if bx1 > bx0 and by1 > by0:
                    ov = Image.new("RGBA", (bx1 - bx0, by1 - by0), (0, 0, 0, 0))
                    do = ImageDraw.Draw(ov)
                    do.line([(x0 - bx0, by - by0), (x1 - bx0, by - by0)],
                            fill=(255, 255, 255, p["track_alpha"]), width=p["track_w"])
                    if frac > 0.0:
                        xe = x0 + (x1 - x0) * frac
                        do.line([(x0 - bx0, by - by0), (xe - bx0, by - by0)],
                                fill=acc_rgb + (p["bar_alpha"],), width=p["prog_w"])
                        if p["knob"]:
                            r = 2.7
                            do.ellipse([xe - r - bx0, by - r - by0,
                                        xe + r - bx0, by + r - by0],
                                       fill=acc_rgb + (246,))
                    box = (bx0, by0, bx1, by1)
                    comp = Image.alpha_composite(
                        work.crop(box).convert("RGBA"), ov).convert("RGB")
                    work.paste(comp, box)
        return work

    @staticmethod
    def _meta_text(track: dict) -> str:
        t = str(track.get("title") or "").strip()
        a = str(track.get("artist") or "").strip()
        if t and a:
            return "%s  ·  %s" % (t, a)
        return t or a


def _draw_music_note(d, cx: float, cy: float, s: float, fill) -> None:
    """矢量八分音符：符头（椭圆）+ 符干 + 符尾（任意字体下都不会缺字）。"""
    hx, hy = cx - s * 0.20, cy + s * 0.28
    d.ellipse([hx - s * 0.30, hy - s * 0.21, hx + s * 0.30, hy + s * 0.21], fill=fill)
    sx = cx + s * 0.01
    stem_w = max(2.0, s * 0.095)
    d.rectangle([sx, cy - s * 0.52, sx + stem_w, hy], fill=fill)
    top = cy - s * 0.52
    d.polygon([(sx + stem_w, top),
               (sx + s * 0.46, top + s * 0.15),
               (sx + s * 0.46, top + s * 0.34),
               (sx + stem_w, top + s * 0.21)], fill=fill)


def _draw_lyrics_message(base: Image.Image, w: int, h: int, title: str, sub: str,
                         icon: str = "♪", accent=None, track=None,
                         font_key: str = "auto", variant: str = "v1",
                         cx: "float | None" = None, region_w: "float | None" = None) -> Image.Image:
    """歌词降级态（无媒体/无歌词/加载中）：R9 排版——暗玻璃图标 + 主副提示层级。

    R14：可选 cx / region_w —— 圆盘常驻时提示只画在歌词区（x≥331）内，不遮圆盘。
    """
    cx = float(w) / 2.0 if cx is None else float(cx)
    rw = float(w) if region_w is None else float(region_w)
    acc = accent if accent is not None else np.array([0.42, 0.60, 0.95], dtype=np.float32)
    acc_rgb = tuple(int(round(float(v) * 255.0)) for v in acc)
    overlay = Image.new("RGBA", (w, h), (0, 0, 0, 0))
    d = ImageDraw.Draw(overlay)
    # 曲目信息（若有）：上标签，小字号 + 正字距
    meta = LyricsVisualizer._meta_text(track or {})
    if meta:
        ms = max(11, int(round(h * 0.041)))
        mtr = 1.6 * ms / 15.0
        mf, meta2 = _fit_font(meta, font_key, ms, rw * 0.82, bold=False, tracking=mtr)
        if mf is not None:
            _draw_tracked(d, cx, h * 0.086, meta2, mf, (184, 202, 226, 205), float(mtr))
            hy = h * 0.086 + ms * 1.02
            d.line([(cx - 11, hy), (cx + 11, hy)], fill=acc_rgb + (140,), width=1)
    # 图标：暗玻璃圆底（不是半透明亮面）+ 强调色细环 + 矢量八分音符
    cy = h * 0.335
    r = h * 0.112
    try:
        d.ellipse([cx - r, cy - r, cx + r, cy + r],
                  fill=(255, 255, 255, 10), outline=acc_rgb + (150,), width=1)
        r2 = r * 0.82
        d.ellipse([cx - r2, cy - r2, cx + r2, cy + r2], fill=acc_rgb + (20,))
        _draw_music_note(d, cx, cy, r * 0.80, acc_rgb + (236,))
    except Exception:
        pass
    # 主提示（亮白、加粗、负字距）
    fsize = max(20, int(round(h * 0.102)))
    tr_m = -fsize * 0.018
    f_main, t_main = _fit_font(title, font_key, fsize, rw * 0.86, bold=True, tracking=tr_m)
    if f_main is not None:
        _draw_tracked(d, cx, h * 0.565, t_main, f_main, (246, 248, 252, 246), float(tr_m))
    # 副提示（冷灰蓝、小字号、微正字距）
    ssize = max(12, int(round(h * 0.047)))
    tr_s = ssize * 0.055
    f_sub, t_sub = _fit_font(sub, font_key, ssize, rw * 0.86, bold=False, tracking=tr_s)
    if f_sub is not None:
        _draw_tracked(d, cx, h * 0.705, t_sub, f_sub, (168, 190, 220, 214), float(tr_s))
    # 强调色细线（一个视觉锚点，不用硬分割线）
    ly = int(round(h * 0.80))
    d.line([(cx - 17, ly), (cx + 17, ly)], fill=acc_rgb + (120,), width=1)
    out = Image.alpha_composite(base.convert("RGBA"), overlay)
    return out.convert("RGB")


# ───────────────────────────── 模块级便捷接口 ────────────────────────────────

_DEFAULT_VZ: FullAudioVisualizer | None = None


def _default_vz() -> FullAudioVisualizer:
    global _DEFAULT_VZ
    if _DEFAULT_VZ is None:
        _DEFAULT_VZ = FullAudioVisualizer()
    return _DEFAULT_VZ


def reset_visualizer() -> None:
    """重置模块默认渲染器的时间状态（峰值帽 / 脉冲 / 歌词过渡）；离线预览与测试用。"""
    if _DEFAULT_VZ is not None:
        _DEFAULT_VZ.reset()
    if _DEFAULT_CUBES is not None:
        _DEFAULT_CUBES.reset()
    if _DEFAULT_LYRICS is not None:
        _DEFAULT_LYRICS.reset()
    if _DEFAULT_VOLGRID is not None:
        _DEFAULT_VOLGRID.reset()


def render_full_audio(width: int = LOGICAL_W, height: int = LOGICAL_H,
                      snapshot=None, cfg=None, t: float = 0.0) -> Image.Image:
    """渲染一帧全屏拾音灯（逻辑画布，默认 960x360）。snapshot=None → N/A。"""
    return _default_vz().render(width, height, snapshot, cfg, t)


def render_full_audio_physical(snapshot=None, cfg=None, t: float = 0.0,
                               width: int = LOGICAL_W,
                               height: int = LOGICAL_H) -> Image.Image:
    """渲染逻辑画布后按 cfg['rotate']（默认 cw）旋转成物理 360x960（预览/测试用）。"""
    c = cfg if isinstance(cfg, dict) else {}
    rot = c.get("rotate", "cw")
    if rot not in ("none", "cw", "ccw"):
        rot = "cw"
    logical = render_full_audio(width, height, snapshot, c, t)
    return rotate_image(logical, rot)


# ═════════════════════════ R8 模块级便捷接口 ═══════════════════════════════════

_DEFAULT_CUBES: VolumeCubesVisualizer | None = None
_DEFAULT_LYRICS: LyricsVisualizer | None = None
_DEFAULT_VOLGRID: VolGridVisualizer | None = None


def _default_cubes() -> VolumeCubesVisualizer:
    global _DEFAULT_CUBES
    if _DEFAULT_CUBES is None:
        _DEFAULT_CUBES = VolumeCubesVisualizer()
    return _DEFAULT_CUBES


def _default_lyrics() -> LyricsVisualizer:
    global _DEFAULT_LYRICS
    if _DEFAULT_LYRICS is None:
        _DEFAULT_LYRICS = LyricsVisualizer()
    return _DEFAULT_LYRICS


def _default_volgrid() -> VolGridVisualizer:
    global _DEFAULT_VOLGRID
    if _DEFAULT_VOLGRID is None:
        _DEFAULT_VOLGRID = VolGridVisualizer()
    return _DEFAULT_VOLGRID


def render_volume_cubes(width: int = LOGICAL_W, height: int = LOGICAL_H,
                        snapshot=None, cfg=None, t: float = 0.0) -> Image.Image:
    """渲染一帧音量立方块（仅由 level 驱动）。"""
    return _default_cubes().render(width, height, snapshot, cfg, t)


def render_volume_cubes_physical(snapshot=None, cfg=None, t: float = 0.0,
                                 width: int = LOGICAL_W,
                                 height: int = LOGICAL_H) -> Image.Image:
    c = cfg if isinstance(cfg, dict) else {}
    rot = c.get("rotate", "cw")
    if rot not in ("none", "cw", "ccw"):
        rot = "cw"
    return rotate_image(render_volume_cubes(width, height, snapshot, c, t), rot)


def render_volgrid(width: int = LOGICAL_W, height: int = LOGICAL_H,
                   snapshot=None, cfg=None, t: float = 0.0) -> Image.Image:
    """渲染一帧音量多格（R16，仅由 level 驱动，从左到右逐格点亮）。"""
    return _default_volgrid().render(width, height, snapshot, cfg, t)


def render_volgrid_physical(snapshot=None, cfg=None, t: float = 0.0,
                            width: int = LOGICAL_W,
                            height: int = LOGICAL_H) -> Image.Image:
    c = cfg if isinstance(cfg, dict) else {}
    rot = c.get("rotate", "cw")
    if rot not in ("none", "cw", "ccw"):
        rot = "cw"
    return rotate_image(render_volgrid(width, height, snapshot, c, t), rot)


def render_lyrics(width: int = LOGICAL_W, height: int = LOGICAL_H,
                  state=None, audio_snapshot=None, cfg=None,
                  t: float = 0.0) -> Image.Image:
    """渲染一帧歌词画面；state 为 vkm03.lyrics 的状态 dict（None → 友好降级）。"""
    return _default_lyrics().render(width, height, state, audio_snapshot, cfg, t)


def render_lyrics_physical(state=None, audio_snapshot=None, cfg=None, t: float = 0.0,
                           width: int = LOGICAL_W, height: int = LOGICAL_H) -> Image.Image:
    c = cfg if isinstance(cfg, dict) else {}
    rot = c.get("rotate", "cw")
    if rot not in ("none", "cw", "ccw"):
        rot = "cw"
    return rotate_image(render_lyrics(width, height, state, audio_snapshot, c, t), rot)


def render_full_audio_by_style(width: int, height: int, snapshot, cfg=None,
                               t: float = 0.0, lyrics_state=None) -> Image.Image:
    """按 cfg['audio_style'] 分派全屏渲染器：spectrum / volume_cubes / lyrics / volgrid。"""
    c = cfg if isinstance(cfg, dict) else {}
    style = c.get("audio_style", "spectrum")
    if style == "volume_cubes":
        return render_volume_cubes(width, height, snapshot, c, t)
    if style == "lyrics":
        return render_lyrics(width, height, lyrics_state, snapshot, c, t)
    if style == "volgrid":
        return render_volgrid(width, height, snapshot, c, t)
    return render_full_audio(width, height, snapshot, c, t)
