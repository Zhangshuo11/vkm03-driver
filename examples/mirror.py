#!/usr/bin/env python3
"""把电脑桌面镜像/推流到 VKM03 副屏（360x960 竖屏）。

用法：
  python examples/mirror.py                      # 默认 fit 模式，抓主屏
  python examples/mirror.py --mode stretch       # 整屏拉伸铺满（变形）
  python examples/mirror.py --mode crop          # 中心竖带裁切
  python examples/mirror.py --monitor 2 --fps 12 # 抓第二块屏、12fps
  python examples/mirror.py --rotate cw          # 顺时针90°后再缩放（默认）
  python examples/mirror.py --rotate ccw         # 逆时针90°
  python examples/mirror.py --rotate none        # 不旋转（旧行为）

运行前请先退出 Myth.cool（它会独占 HID 与 bulk 通道）。
"""

from __future__ import annotations

import argparse
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from vkm03 import Vkm03Panel, PanelError
from vkm03.capture import grab_monitor, rotate_image, fit_to_panel


def main():
    ap = argparse.ArgumentParser(description="VKM03 副屏桌面镜像")
    ap.add_argument("--mode", choices=("fit", "stretch", "crop"), default="fit",
                    help="桌面到 360x960 的变换模式（默认 fit，不变形）")
    ap.add_argument("--rotate", choices=("none", "cw", "ccw"), default="cw",
                    help="抓屏后先旋转90°再缩放：cw 顺时针(默认)/ccw 逆时针/none 不旋转")
    ap.add_argument("--monitor", type=int, default=1, help="抓取的显示器序号（mss 从 1 开始）")
    ap.add_argument("--fps", type=float, default=10.0, help="目标帧率（默认 10）")
    ap.add_argument("--seconds", type=float, default=None, help="推流时长；默认无限直到 Ctrl+C")
    ap.add_argument("--width", type=int, default=360)
    ap.add_argument("--height", type=int, default=960)
    ap.add_argument("--quiet", action="store_true")
    args = ap.parse_args()

    try:
        with Vkm03Panel(width=args.width, height=args.height,
                        verbose=not args.quiet) as panel:
            print("开始推流：mode=%s rotate=%s monitor=%s target=%dx%d fps=%.1f （Ctrl+C 停止）"
                  % (args.mode, args.rotate, args.monitor, args.width, args.height, args.fps))
            interval = 1.0 / max(args.fps, 0.1)
            deadline = (time.perf_counter() + args.seconds
                        if args.seconds else None)
            pushed = 0
            t_start = time.perf_counter()
            try:
                while True:
                    if deadline and time.perf_counter() >= deadline:
                        break
                    t0 = time.perf_counter()
                    screen = grab_monitor(args.monitor)
                    screen = rotate_image(screen, args.rotate)
                    frame_img = fit_to_panel(screen, args.width, args.height, args.mode)
                    panel.show(frame_img)
                    pushed += 1
                    rest = interval - (time.perf_counter() - t0)
                    if rest > 0:
                        time.sleep(rest)
            except KeyboardInterrupt:
                print("\n已停止。")
            elapsed = time.perf_counter() - t_start
            print("共推 %d 帧，用时 %.1fs，平均 %.1f fps"
                  % (pushed, elapsed, pushed / elapsed if elapsed else 0))
    except PanelError as exc:
        print("失败：%s" % exc, file=sys.stderr)
        sys.exit(2)


if __name__ == "__main__":
    main()
