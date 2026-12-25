"""瓦尔基里 VK03M 副屏驱动 · 应用图标生成器（R22，产品工程师设计）。
设计：暗色圆角方形底 + 霓虹渐变「V」徽标 + 8:3 长条副屏（屏内彩虹拾音灯频谱）。
用法：python tools/make_icon.py  → 生成 assets/app_icon_1024.png / app_icon.png / app_icon.ico
"""
import colorsys
import math
import os

import numpy as np
from PIL import Image, ImageDraw, ImageFilter

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
OUT = os.path.join(ROOT, "assets")
os.makedirs(OUT, exist_ok=True)

N = 1024
S = 2                      # 超采样倍数
M = N * S


def lerp(a, b, t):
    return a + (b - a) * t


def hex_rgb(h):
    h = h.lstrip("#")
    return tuple(int(h[i:i + 2], 16) for i in (0, 2, 4))


def grad_stops(t, stops):
    """t: float array 0..1 → RGB float array; stops: [(pos, (r,g,b)), ...]"""
    t = np.clip(t, 0.0, 1.0)
    out = np.zeros(t.shape + (3,), dtype=np.float32)
    for i in range(len(stops) - 1):
        p0, c0 = stops[i]
        p1, c1 = stops[i + 1]
        m = (t >= p0) & (t <= p1)
        if not m.any():
            continue
        k = (t[m] - p0) / max(p1 - p0, 1e-6)
        for ch in range(3):
            out[m, ch] = c0[ch] + (c1[ch] - c0[ch]) * k
    return out


def to_img(rgb, alpha=None):
    arr = np.clip(rgb, 0, 255).astype(np.uint8)
    if alpha is None:
        return Image.fromarray(arr, "RGB")
    a = np.clip(alpha, 0, 255).astype(np.uint8)
    return Image.fromarray(np.dstack([arr, a]), "RGBA")


def paste_layer(base, layer):
    """alpha 合成 RGBA 图层到 RGBA 底图"""
    return Image.alpha_composite(base, layer)


# ── 坐标系 ──
yy, xx = np.mgrid[0:M, 0:M].astype(np.float32)
ux = (xx - M / 2) / (M / 2)
uy = (yy - M / 2) / (M / 2)

# ── 1. 圆角方形（超椭圆 squircle）底 ──
MARGIN = 34 * S
A = (M / 2 - MARGIN) / (M / 2)
SQ = np.abs(ux / A) ** 4.4 + np.abs(uy / A) ** 4.4
alpha_bg = np.clip((1.0 - SQ) * 90.0, 0, 1) * 255.0

# 底色：上 #1D2338 → 下 #090B12
t = (uy + 1) / 2
bg = grad_stops(t, [(0.0, hex_rgb("#20263D")), (0.55, hex_rgb("#131725")), (1.0, hex_rgb("#080A11"))])

# 左上柔光
gx, gy = (ux + 0.34) / 0.78, (uy + 0.42) / 0.78
glow = np.exp(-(gx ** 2 + gy ** 2) * 2.2)
for ch, c in enumerate(hex_rgb("#3D4C82")):
    bg[..., ch] = bg[..., ch] * (1 - 0.42 * glow) + c * (0.42 * glow)

# 右下暖光（粉）
gx2, gy2 = (ux - 0.55) / 0.75, (uy - 0.62) / 0.75
glow2 = np.exp(-(gx2 ** 2 + gy2 ** 2) * 2.6)
for ch, c in enumerate(hex_rgb("#5A1F3C")):
    bg[..., ch] = bg[..., ch] * (1 - 0.30 * glow2) + c * (0.30 * glow2)

base = to_img(bg, alpha_bg)

# 内侧描边（顶部亮、底部暗）
ring = np.clip((1.0 - SQ) * 90.0, 0, 1) - np.clip((1.0 - ((np.abs(ux / A) ** 4.4 + np.abs(uy / A) ** 4.4) + 0.0)) * 90.0, 0, 1)
# 用径向缩放近似内描边：计算内缩后超椭圆
A2 = A - (11 * S) / (M / 2)
SQ2 = np.abs(ux / A2) ** 4.4 + np.abs(uy / A2) ** 4.4
inner_mask = np.clip((1.0 - SQ2) * 90.0, 0, 1)
edge = np.clip(alpha_bg / 255.0 - inner_mask, 0, 1)
edge_alpha = edge * (150 - 95 * t)  # 顶部 ~150，底部 ~55
edge_rgb = np.zeros_like(bg)
for ch in range(3):
    edge_rgb[..., ch] = 255
base = paste_layer(base, to_img(edge_rgb, edge_alpha))


def round_rect_mask(box, radius):
    m = Image.new("L", (M, M), 0)
    d = ImageDraw.Draw(m)
    d.rounded_rectangle([box[0] * S, box[1] * S, box[2] * S, box[3] * S], radius=radius * S, fill=255)
    return np.asarray(m, dtype=np.float32) / 255.0


def gradient_x(x0, x1, stops):
    t = (xx - x0 * S) / ((x1 - x0) * S)
    return grad_stops(t, stops)


# ── 2. 长条副屏（8:3）──
SB_X0, SB_X1 = 200, 824      # 宽 624
SB_Y0, SB_Y1 = 608, 842      # 高 234（≈8:3）
SB_R = 46
screen_mask = round_rect_mask((SB_X0, SB_Y0, SB_X1, SB_Y1), SB_R)
border_w = 10
inner_screen = round_rect_mask((SB_X0 + border_w, SB_Y0 + border_w, SB_X1 - border_w, SB_Y1 - border_w), SB_R - border_w)

# 屏体玻璃底
scr_t = np.clip((yy / S - SB_Y0) / (SB_Y1 - SB_Y0), 0, 1)
scr_rgb = grad_stops(scr_t, [(0.0, hex_rgb("#161C2E")), (0.5, hex_rgb("#0C101B")), (1.0, hex_rgb("#06080E"))])

# 屏边框渐变：蓝 → 紫 → 粉
STOPS = [(0.0, hex_rgb("#0A84FF")), (0.5, hex_rgb("#8A5CFF")), (1.0, hex_rgb("#FF375F"))]
border_rgb = gradient_x(SB_X0, SB_X1, STOPS)

# 边框外发光
glow_mask = np.asarray(Image.fromarray((screen_mask * 255).astype(np.uint8)).filter(ImageFilter.GaussianBlur(26 * S)), dtype=np.float32) / 255.0
base = paste_layer(base, to_img(border_rgb, glow_mask * 120))

# 屏体
base = paste_layer(base, to_img(scr_rgb, inner_screen * 255))

# ── 3. 屏内彩虹拾音灯（13 根圆角柱）──
heights = [0.26, 0.40, 0.54, 0.70, 0.86, 0.97, 0.80, 0.92, 0.68, 0.56, 0.44, 0.33, 0.22]
n_bars = len(heights)
BAR_W, BAR_GAP = 25, 18
total_w = n_bars * BAR_W + (n_bars - 1) * BAR_GAP
bx0 = (SB_X0 + SB_X1) / 2 - total_w / 2
base_y = SB_Y1 - 30
max_h = (SB_Y1 - 34) - (SB_Y0 + 46)   # 可用高度

bar_mask = Image.new("L", (M, M), 0)
bd = ImageDraw.Draw(bar_mask)
for i, hf in enumerate(heights):
    x0 = bx0 + i * (BAR_W + BAR_GAP)
    h = max_h * hf
    y0 = base_y - h
    bd.rounded_rectangle([x0 * S, y0 * S, (x0 + BAR_W) * S, base_y * S], radius=(BAR_W / 2) * S, fill=255)
bar_mask_np = np.asarray(bar_mask, dtype=np.float32) / 255.0

# 每根柱按 x 取彩虹色
bar_rgb = np.zeros((M, M, 3), dtype=np.float32)
for i in range(n_bars):
    x0 = bx0 + i * (BAR_W + BAR_GAP)
    x1 = x0 + BAR_W
    hue = lerp(0.56, 0.99, i / (n_bars - 1))
    r, g, b = colorsys.hsv_to_rgb(hue, 0.86, 1.0)
    col = (r * 255, g * 255, b * 255)
    sel = (xx >= x0 * S) & (xx <= x1 * S)
    for ch in range(3):
        bar_rgb[..., ch][sel] = col[ch]
# 柱体上下轻微渐变（底部更亮）
bar_rgb *= (0.82 + 0.18 * np.clip((yy / S - (base_y - max_h)) / max_h, 0, 1))[..., None]

# 柱体辉光
bar_glow = np.asarray(bar_mask.filter(ImageFilter.GaussianBlur(12 * S)), dtype=np.float32) / 255.0
bar_glow = np.clip(bar_glow * inner_screen, 0, 1)
base = paste_layer(base, to_img(bar_rgb, bar_glow * 150))
base = paste_layer(base, to_img(bar_rgb, bar_mask_np * inner_screen * 255))

# 屏边框（覆盖在屏体边缘）
ring_screen = np.clip(screen_mask - inner_screen, 0, 1)
base = paste_layer(base, to_img(border_rgb, ring_screen * 255))
# 屏内顶部高光
hl = np.zeros((M, M), dtype=np.float32)
hl_mask = round_rect_mask((SB_X0 + 26, SB_Y0 + 14, SB_X1 - 26, SB_Y0 + 20), 3)
base = paste_layer(base, to_img(np.full_like(bg, 255), hl_mask * 26))

# ── 4. 霓虹「V」徽标 ──
V_TOP = 200
V_BOT = 524
V_LX, V_RX = 290, 734
V_W = 106
vmask_img = Image.new("L", (M, M), 0)
vd = ImageDraw.Draw(vmask_img)
pts = [(V_LX * S, V_TOP * S), (512 * S, V_BOT * S), (V_RX * S, V_TOP * S)]
vd.line(pts, fill=255, width=V_W * S, joint="curve")
for px, py in pts:
    vd.ellipse([px - V_W * S / 2, py - V_W * S / 2, px + V_W * S / 2, py + V_W * S / 2], fill=255)
vmask = np.asarray(vmask_img, dtype=np.float32) / 255.0

V_STOPS = [(0.0, hex_rgb("#22A7FF")), (0.38, hex_rgb("#0A84FF")), (0.62, hex_rgb("#8A5CFF")), (1.0, hex_rgb("#FF375F"))]
v_rgb = gradient_x(240, 784, V_STOPS)
# 上下明暗（顶部略亮）
v_rgb *= (1.08 - 0.22 * np.clip((yy / S - 150) / 480, 0, 1))[..., None]

# V 外发光（两层）
vg1 = np.asarray(vmask_img.filter(ImageFilter.GaussianBlur(34 * S)), dtype=np.float32) / 255.0
base = paste_layer(base, to_img(v_rgb, np.clip(vg1 * 1.4, 0, 1) * 130))
vg2 = np.asarray(vmask_img.filter(ImageFilter.GaussianBlur(10 * S)), dtype=np.float32) / 255.0
base = paste_layer(base, to_img(v_rgb, np.clip(vg2 * 1.5, 0, 1) * 150))
# V 本体
base = paste_layer(base, to_img(v_rgb, vmask * 255))

# V 顶部高光（内缩上移的亮边）
hl_img = Image.new("L", (M, M), 0)
hd = ImageDraw.Draw(hl_img)
hl_pts = [(V_LX * S, (V_TOP - 16) * S), (512 * S, (V_BOT - 34) * S), (V_RX * S, (V_TOP - 16) * S)]
hd.line(hl_pts, fill=255, width=int(V_W * 0.34 * S), joint="curve")
for px, py in hl_pts:
    r = V_W * 0.34 * S / 2
    hd.ellipse([px - r, py - r, px + r, py + r], fill=255)
hl_mask = np.asarray(hl_img.filter(ImageFilter.GaussianBlur(3 * S)), dtype=np.float32) / 255.0
hl_mask = hl_mask * vmask
base = paste_layer(base, to_img(np.full_like(bg, 255), np.clip(hl_mask, 0, 1) * 70))

# ── 5. 输出 ──
final = base.resize((N, N), Image.LANCZOS)
# 预乘修正：LANCZOS 对 RGBA 可能有暗边，这里直接保存（背景透明区域 RGB=0 不影响）
final.save(os.path.join(OUT, "app_icon_1024.png"))
final.resize((512, 512), Image.LANCZOS).save(os.path.join(OUT, "app_icon.png"))

# 多尺寸 ico（每档从 1024 单独缩放，避免二次损失）
sizes = [(16, 16), (24, 24), (32, 32), (48, 48), (64, 64), (128, 128), (256, 256)]
final.save(os.path.join(OUT, "app_icon.ico"), format="ICO", sizes=sizes)
print("OK", os.path.join(OUT, "app_icon.ico"))
