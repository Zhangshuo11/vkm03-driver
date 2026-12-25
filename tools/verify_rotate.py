#!/usr/bin/env python3
"""离线验证 R2 旋转链路（不碰 USB，纯图像）。

用一张 1920x1080 带四角方向标记的测试图，跑 rotate(cw/ccw/none) ×
mode(fit/stretch/crop) 共 9 种组合：
  1) 断言旋转方向正确（逐像素核对四角色块位置）
  2) 断言 9 种组合输出均为 360x960
  3) 把结果存成 PNG 供肉眼核对

用法：
  python tools/verify_rotate.py
PNG 输出目录：vkm03-driver/_verify_out/
"""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from PIL import Image, ImageDraw
from vkm03.capture import rotate_image, fit_to_panel, ROTATIONS

OUT = Path(__file__).resolve().parent.parent / "_verify_out"
SW, SH = 1920, 1080          # 模拟主屏横屏
PW, PH = 360, 960            # 副屏竖屏

# 四角色块：红=左上 绿=右上 蓝=左下 黄=右下（用于判定旋转方向）
CORNERS = {
    "TL": ((220, 40, 40),   (0, 0)),
    "TR": ((40, 200, 80),   (1, 0)),
    "BL": ((40, 80, 220),   (0, 1)),
    "BR": ((230, 200, 40),  (1, 1)),
}
BW, BH = 360, 220            # 色块尺寸，足够大便于采样


def make_source() -> Image.Image:
    img = Image.new("RGB", (SW, SH), (22, 24, 30))
    d = ImageDraw.Draw(img)
    d.text((SW // 2 - 120, 300), "TOP", fill=(255, 255, 255))
    d.text((SW // 2 - 150, SH - 340), "BOTTOM", fill=(255, 255, 255))
    for name, (color, (cx, cy)) in CORNERS.items():
        left = 0 if cx == 0 else SW - BW
        top = 0 if cy == 0 else SH - BH
        d.rectangle([left, top, left + BW - 1, top + BH - 1], fill=color)
        d.text((left + 8, top + BH // 2 - 8), name, fill=(255, 255, 255))
    return img


def map_point(x: int, y: int, rotation: str) -> tuple[int, int]:
    """源图坐标 (x,y) 经旋转后落在新图的位置（W=SW,H=SH）。"""
    if rotation == "none":
        return x, y
    if rotation == "cw":
        return SH - 1 - y, x
    if rotation == "ccw":
        return y, SW - 1 - x
    raise ValueError(rotation)


def check_direction(src: Image.Image) -> None:
    """逐像素核对四角色块在旋转后图像中的位置，确认 cw/ccw 方向正确。"""
    for rotation in ROTATIONS:
        rot = rotate_image(src, rotation)
        expect_size = (SW, SH) if rotation == "none" else (SH, SW)
        assert rot.size == expect_size, (
            "rotate=%s 尺寸 %s != %s" % (rotation, rot.size, expect_size))
        for name, (color, (cx, cy)) in CORNERS.items():
            sx = BW // 2 if cx == 0 else SW - BW // 2
            sy = BH // 2 if cy == 0 else SH - BH // 2
            nx, ny = map_point(sx, sy, rotation)
            got = rot.getpixel((nx, ny))
            assert got == color, (
                "rotate=%s 角 %s 期望 %s，实得 %s @ (%d,%d)"
                % (rotation, name, color, got, nx, ny))
        print("  rotate=%-4s 方向 OK  旋转后尺寸 %dx%d" % (rotation, *rot.size))


def content_bbox(img: Image.Image) -> tuple[int, int]:
    """统计非黑像素的垂直范围，用于量化 fit 模式的画面利用率。"""
    px = img.load()
    rows = [y for y in range(img.height)
            if any(px[x, y] != (0, 0, 0) for x in range(0, img.width, 4))]
    return (rows[0], rows[-1]) if rows else (-1, -1)


def main() -> None:
    OUT.mkdir(exist_ok=True)
    src = make_source()
    src.save(OUT / "source_1920x1080.png")

    print("== 旋转方向逐像素校验 ==")
    check_direction(src)

    print("== 9 组合输出（rotate × mode）==")
    for rotation in ROTATIONS:
        rotated = rotate_image(src, rotation)
        for mode in ("fit", "stretch", "crop"):
            out = fit_to_panel(rotated, PW, PH, mode)
            assert out.size == (PW, PH), (
                "rotate=%s mode=%s 输出 %s != %dx%d"
                % (rotation, mode, out.size, PW, PH))
            name = "rotate-%s_mode-%s.png" % (rotation, mode)
            out.save(OUT / name)
            extra = ""
            if mode == "fit":
                y0, y1 = content_bbox(out)
                extra = "  非黑行 %d..%d (高 %d px)" % (y0, y1, y1 - y0 + 1)
            print("  %-34s %dx%d OK%s" % (name, out.size[0], out.size[1], extra))
        # 另存旋转后的原尺寸图，便于肉眼确认方向
        rotated.save(OUT / ("rotated-%s-source.png" % rotation))

    print("\n全部通过：9 组合输出均为 %dx%d；PNG 目录：%s" % (PW, PH, OUT))


if __name__ == "__main__":
    main()
