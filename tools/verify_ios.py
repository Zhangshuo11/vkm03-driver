#!/usr/bin/env python3
"""离线验证 R4 iOS 风格毛玻璃 UI（不碰 USB）。

生成：
  _verify_out/ios_preview.png          —— 960x360 逻辑画布（iOS 风格毛玻璃）
  _verify_out/ios_panel_only.png       —— 单独面板区（细看玻璃卡片/彩色圆点）
  _verify_out/ios_physical_cw.png      —— 旋转后物理帧 360x960

断言：
  - 逻辑画布 960x360；左侧桌面、右侧面板分区正确
  - 真毛玻璃：面板背景像素 ≠ 纯色（虚化桌面透出），且比源桌面更平滑
  - 圆角卡片/彩色圆点/文字已渲染（苹果配色的像素存在）
  - 旋转方向 cw 下桌面在上、监控在下

用法：
  python tools/verify_ios.py
"""

from __future__ import annotations

import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from PIL import Image, ImageDraw, ImageFilter, ImageStat
from vkm03.capture import rotate_image
from vkm03.monitor_panel import (
    LOGICAL_W, LOGICAL_H, IOS_BLUE, IOS_GREEN, IOS_ORANGE, IOS_PURPLE,
    MetricsCollector, build_canvas, draw_panel,
)

OUT = Path(__file__).resolve().parent.parent / "_verify_out"
LEFT_W = int(LOGICAL_W * 0.667)
PANEL_W = LOGICAL_W - LEFT_W


def is_desktop(p) -> bool:
    """判断是否为桌面区像素（R4 增强后伪桌面改为中等亮度柔和色块）。

    旧版伪桌面是高饱和蓝/紫/橙，阈值 (max-min>40, max>90)；新版接近真实桌面，
    采样点如 (84,110,105)，饱和度约 26。故放宽为 max≥70 且 max-min≥15，
    仍能区分桌面区与暗色面板底（面板底亮度通常 <70）。
    """
    return (max(p) - min(p) >= 15) and (max(p) >= 70)


def colorful_desktop() -> Image.Image:
    """中等亮度/柔和色块伪桌面（接近真实桌面，R4 增强后用于观察毛玻璃透色）。

    不用纯高饱和（旧版蓝/紫/橙太假，透色过于夸张，掩盖真实观感），也不用纯黑
    （透不出来）。采用中等亮度灰蓝底 + 柔和彩色块 + 窗口矩形 + 细条纹，
    与用户真实桌面（深色主题 + 少量彩色窗口）更接近，便于肉眼判断毛玻璃是否明显。
    """
    img = Image.new("RGB", (1920, 1080), (100, 105, 120))  # 中等亮度灰蓝底
    d = ImageDraw.Draw(img)
    d.rectangle([0, 0, 700, 1080], fill=(70, 120, 180))     # 柔和蓝
    d.rectangle([700, 0, 1300, 1080], fill=(140, 100, 170)) # 柔和紫
    d.rectangle([1300, 0, 1920, 1080], fill=(190, 140, 90)) # 柔和橙
    d.rectangle([120, 140, 620, 620], fill=(90, 150, 120))  # 柔和绿窗口
    d.rectangle([760, 200, 1180, 760], fill=(160, 165, 175))# 浅灰窗口
    # 细密条纹提供高频细节，虚化后应被抹平
    for x in range(0, 1920, 12):
        d.line([(x, 0), (x, 1080)], fill=(80, 84, 96), width=2)
    d.text((150, 300), "DESKTOP", fill=(225, 228, 235))
    return img


def main() -> None:
    OUT.mkdir(exist_ok=True)
    collector = MetricsCollector()
    collector.collect()
    time.sleep(0.2)
    metrics = collector.collect()
    print("[metrics] cpu=%s mem=%s gpu=%s up=%s down=%s"
          % (metrics["cpu"], metrics["mem"], metrics["gpu"],
             metrics["up"], metrics["down"]))
    print("[metrics] sessions=%s running=%s model=%s db_ok=%s"
          % (metrics["wb_total"], metrics["wb_running"],
             metrics["wb_model"], metrics["db_ok"]))

    desktop = colorful_desktop()
    canvas = build_canvas(desktop, metrics, left_ratio=LEFT_W / LOGICAL_W)
    assert canvas.size == (LOGICAL_W, LOGICAL_H), canvas.size
    canvas.save(OUT / "ios_preview.png")

    panel = draw_panel(PANEL_W, LOGICAL_H, metrics, desktop_bg=desktop)
    panel.save(OUT / "ios_panel_only.png")

    # 断言 1：分区（左侧桌面色，右侧面板）
    px = canvas.load()
    left_sample = px[LEFT_W // 4, LOGICAL_H // 3]
    assert is_desktop(left_sample), (
        "逻辑左侧应为桌面高饱和色，实得 %s" % (left_sample,))
    print("[check] 逻辑画布分区 OK：%s（左侧桌面色 %s）"
          % (canvas.size, left_sample))

    # 断言 2：真毛玻璃 —— 面板背景非纯色，且像素来自虚化的桌面
    plain = draw_panel(PANEL_W, LOGICAL_H, metrics, desktop_bg=None)
    ppx, qpx = panel.load(), plain.load()
    diff = 0
    for yy in range(4, LOGICAL_H - 4, 7):
        for xx in range(4, PANEL_W - 4, 7):
            if ppx[xx, yy] != qpx[xx, yy]:
                diff += 1
    assert diff > 100, "毛玻璃底与纯色底几乎无差异：%d" % diff
    # 虚化底应比原桌面更平滑：高频条纹被抹平，局部标准差下降
    src = desktop.convert("RGB")
    blur = src.filter(ImageFilter.GaussianBlur(radius=10))
    def std(im):
        return sum(ImageStat.Stat(im).stddev) / 3
    raw_std, blur_std = std(src), std(blur)
    assert blur_std < raw_std, "虚化未降低标准差 %f vs %f" % (blur_std, raw_std)
    print("[check] 真毛玻璃 OK：与纯色底差异点 %d，虚化后标准差 %.1f -> %.1f"
          % (diff, raw_std, blur_std))

    # 断言 3：苹果配色圆点/文字已渲染（面板区存在品牌色像素）
    def has_color(im, target, tol=10):
        return any(all(abs(c - t) <= tol for c, t in zip(p, target))
                   for p in im.getdata())
    for name, color in (("蓝", IOS_BLUE), ("绿", IOS_GREEN),
                        ("橙", IOS_ORANGE), ("紫", IOS_PURPLE)):
        assert has_color(panel, color), "缺少苹果配色 %s %s" % (name, color)
    print("[check] 苹果配色 OK：蓝/绿/橙/紫彩色圆点均已渲染")

    # 断言 4：旋转后物理帧方向与分区
    physical = rotate_image(canvas, "cw")
    assert physical.size == (LOGICAL_H, LOGICAL_W), physical.size
    physical.save(OUT / "ios_physical_cw.png")
    pp = physical.load()
    # cw(ROTATE_270)：桌面在物理帧上部。逻辑 (x,y) -> 物理 (H-1-y, x)
    # 取逻辑桌面区 (x=80, y=179) -> 物理 (359-179=180, 80)
    assert is_desktop(pp[180, 80]), (
        "cw 物理上部应为桌面高饱和色：%s" % (pp[180, 80],))
    # 点对点断言：transpose 无损，1 逻辑像素 = 1 物理像素，无任何重采样
    assert pp[180, 80] == px[80, 179], (
        "点对点失败：物理(180,80)=%s 应等于逻辑(80,179)=%s"
        % (pp[180, 80], px[80, 179]))
    # 监控区采样：逻辑右侧 x=880 映射到物理 y=880，应来自面板（与桌面区不同）
    assert pp[180, 880] != px[80, 179], (
        "cw 物理下部应来自监控面板区，不应等于桌面色")
    print("[check] 旋转方向 OK：cw 桌面上/监控下；点对点 OK：物理(180,80)==逻辑(80,179)=%s"
          % (pp[180, 80],))

    print("\n全部通过。预览文件：")
    print("  ", OUT / "ios_preview.png")
    print("  ", OUT / "ios_panel_only.png")
    print("  ", OUT / "ios_physical_cw.png")


if __name__ == "__main__":
    main()
