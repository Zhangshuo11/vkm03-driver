#!/usr/bin/env python3
"""离线验证 R3 分区监控（不碰 USB）。

用构造的伪桌面图（左半亮青/右半品红，带标识）代替真实抓屏：
  1) 生成 _verify_out/split_preview.png —— 960x360 逻辑画布（桌面在左、监控在右）
  2) 生成 _verify_out/split_physical_cw.png / _ccw.png —— 旋转后的 360x960 物理帧
  3) 逐像素断言分区位置正确、文字非空、数据面板已渲染

用法：
  python tools/verify_split.py
"""

from __future__ import annotations

import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from PIL import Image, ImageDraw
from vkm03.capture import rotate_image
from vkm03.monitor_panel import (
    LOGICAL_W, LOGICAL_H, MetricsCollector, build_canvas, draw_panel,
)

OUT = Path(__file__).resolve().parent.parent / "_verify_out"
LEFT_W = int(LOGICAL_W * 0.667)


def fake_desktop() -> Image.Image:
    """构造一张伪桌面：左侧亮青、右侧品红，便于断言桌面未变形/未丢失。"""
    img = Image.new("RGB", (1920, 1080), (30, 30, 40))
    d = ImageDraw.Draw(img)
    d.rectangle([0, 0, 959, 1079], fill=(0, 220, 220))     # 桌面左半
    d.rectangle([960, 0, 1919, 1079], fill=(220, 0, 220))  # 桌面右半
    d.text((60, 500), "DESKTOP-LEFT", fill=(0, 0, 0))
    d.text((1020, 500), "DESKTOP-RIGHT", fill=(0, 0, 0))
    return img


def main() -> None:
    OUT.mkdir(exist_ok=True)
    collector = MetricsCollector()
    collector.collect()  # 预热网络计数器基线
    time.sleep(0.2)
    metrics = collector.collect()
    print("[metrics] cpu=%s mem=%s gpu=%s up=%s down=%s"
          % (metrics["cpu"], metrics["mem"], metrics["gpu"],
             metrics["up"], metrics["down"]))
    print("[metrics] sessions=%s running=%s model=%s db_ok=%s"
          % (metrics["wb_total"], metrics["wb_running"],
             metrics["wb_model"], metrics["db_ok"]))

    # R4 起 build_canvas 默认用桌面做毛玻璃底；本工具验证 R3 纯色面板路径，
    # 显式传入旧式纯色面板（desktop_bg=None），保持 R3 断言语义不变。
    plain_panel = draw_panel(LOGICAL_W - LEFT_W, LOGICAL_H, metrics)
    canvas = build_canvas(fake_desktop(), metrics, panel_bg=plain_panel)
    assert canvas.size == (LOGICAL_W, LOGICAL_H), canvas.size
    canvas.save(OUT / "split_preview.png")

    # 断言 1：逻辑画布左侧是桌面（青/品红），右侧是深色监控面板
    px = canvas.load()
    # 取伪桌面色块中心区，避开青/品红交界（LANCZOS 缩放会在边界插值混色）
    left_pixel = px[LEFT_W // 4, LOGICAL_H // 3]
    right_pixel = px[LEFT_W + 160, LOGICAL_H // 2]
    assert left_pixel in ((0, 220, 220), (220, 0, 220)), (
        "逻辑左侧应为桌面色，实得 %s" % (left_pixel,))
    assert sum(right_pixel) < 220, (
        "逻辑右侧应为深色监控面板，实得 %s" % (right_pixel,))
    print("[check] 逻辑画布分区 OK：左侧桌面色 %s / 右侧面板色 %s"
          % (left_pixel, right_pixel))

    # 断言 2：监控面板确有异议（non-背景像素存在 => 文字已绘制）
    panel_only = draw_panel(LOGICAL_W - LEFT_W, LOGICAL_H, metrics)
    bg = (16, 20, 28)
    non_bg = sum(1 for p in panel_only.getdata() if p != bg)
    assert non_bg > 800, "监控面板文字/图形过少：%d" % non_bg
    print("[check] 监控面板已绘制：非背景像素 %d" % non_bg)

    # 断言 3：旋转后物理帧 360x960，且桌面/监控位置符合方向
    for rotation in ("cw", "ccw"):
        physical = rotate_image(canvas, rotation)
        assert physical.size == (LOGICAL_H, LOGICAL_W), physical.size
        physical.save(OUT / ("split_physical_%s.png" % rotation))
        p = physical.load()
        # 逻辑画布 x∈[0,640) 是桌面，其中青色 [0,320)、品红 [320,640)。
        # 旋转后逻辑 x 变成物理 y，故取物理 y 落在青色区中心、避开交界。
        # 物理 x=180 对应逻辑 y=180（画布高 360 的中部），落在色块内。
        if rotation == "cw":
            # 顺时针(ROTATE_270)：逻辑 x -> 物理 y（正序），桌面在上部
            desk_y, panel_y = 80, 880
        else:
            # 逆时针(ROTATE_90)：逻辑 x -> 物理 y（倒序），桌面在下部
            desk_y, panel_y = 880, 80
        desk_pixel = p[180, desk_y]
        panel_pixel = p[180, panel_y]
        assert desk_pixel in ((0, 220, 220), (220, 0, 220)), (
            "rotate=%s 物理 y=%d 应为桌面色，实得 %s"
            % (rotation, desk_y, desk_pixel))
        assert sum(panel_pixel) < 220, (
            "rotate=%s 物理 y=%d 应为监控面板色，实得 %s"
            % (rotation, panel_y, panel_pixel))
        print("[check] rotate=%s 物理帧分区 OK：桌面@%s=%s 监控@%s=%s"
              % (rotation, desk_y, desk_pixel, panel_y, panel_pixel))

    print("\n全部通过。预览文件：")
    print("  逻辑画布：", OUT / "split_preview.png")
    print("  物理帧：  ", OUT / "split_physical_cw.png")
    print("  物理帧：  ", OUT / "split_physical_ccw.png")


if __name__ == "__main__":
    main()
