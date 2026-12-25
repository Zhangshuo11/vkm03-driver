#!/usr/bin/env python3
"""推一张测试卡到 VKM03 副屏，用于验证链路是否打通。

  python tools/testcard.py            # 彩色测试卡（竖屏）
  python tools/testcard.py --solid 255 0 0   # 纯色填充
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from PIL import Image, ImageDraw
from vkm03 import Vkm03Panel


def make_card(w: int, h: int) -> Image.Image:
    img = Image.new("RGB", (w, h), (10, 14, 22))
    d = ImageDraw.Draw(img)
    # 顶部色带
    bands = [(220, 60, 60), (240, 180, 50), (80, 200, 110), (70, 140, 230)]
    bw = w // len(bands)
    for i, c in enumerate(bands):
        d.rectangle([i * bw, 0, (i + 1) * bw - 1, 40], fill=c)
    # 中间棋盘格
    cell = 40
    for y in range(80, h - 80, cell):
        for x in range(0, w, cell):
            if ((x // cell) + (y // cell)) % 2 == 0:
                d.rectangle([x, y, x + cell - 1, y + cell - 1], fill=(45, 50, 62))
    d.text((12, 55), "VKM03  360x960  OK", fill=(255, 255, 255))
    d.text((12, h - 60), "mirror test card", fill=(180, 190, 210))
    return img


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--solid", nargs=3, type=int, metavar=("R", "G", "B"))
    ap.add_argument("--width", type=int, default=360)
    ap.add_argument("--height", type=int, default=960)
    args = ap.parse_args()

    if args.solid:
        img = Image.new("RGB", (args.width, args.height), tuple(args.solid))
    else:
        img = make_card(args.width, args.height)

    with Vkm03Panel(width=args.width, height=args.height) as panel:
        dt = panel.show(img)
        print("测试卡已推送，单帧 %.1f ms" % (dt * 1000))
        # 低速保活 3 秒，避免面板回到 mem freeze
        panel.stream([img], fps=2, seconds=3)


if __name__ == "__main__":
    main()
