#!/usr/bin/env python3
"""常驻镜像 + 自动重连（BUG-02 方案）。

持续抓屏推流；若因官方守护进程短暂抢回导致中断，自动等待并重新接管。
只要本进程存活，就持续持有 USB 接口，官方画面无法恢复。
停止方式：Ctrl+C（停止后官方画面会在数秒内自动恢复，属正常现象）。

合规说明：本脚本不提权、不注入、不修改系统设置，仅反复尝试以普通用户
身份占用本就属于用户自己的 USB 接口。用户需自行先退出 Myth.cool。

用法：
  python examples/daemon.py                       # 常驻，fit 模式 10fps，默认 cw 旋转
  python examples/daemon.py --mode crop --fps 12
  python examples/daemon.py --rotate ccw          # 逆时针90°
  python examples/daemon.py --rotate none         # 不旋转（旧行为）
"""

from __future__ import annotations

import argparse
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from vkm03 import Vkm03Panel, PanelError
from vkm03.capture import grab_monitor, rotate_image, fit_to_panel


def run_once(args) -> bool:
    """建立一次连接并持续推流直到中断/出错。返回是否因错误退出。"""
    with Vkm03Panel(width=args.width, height=args.height,
                    verbose=not args.quiet) as panel:
        print("[daemon] 已接管副屏，开始常驻推流 rotate=%s（Ctrl+C 停止）"
              % args.rotate, flush=True)
        interval = 1.0 / max(args.fps, 0.1)
        try:
            while True:
                t0 = time.perf_counter()
                img = rotate_image(grab_monitor(args.monitor), args.rotate)
                img = fit_to_panel(img, args.width, args.height, args.mode)
                panel.show(img)
                rest = interval - (time.perf_counter() - t0)
                if rest > 0:
                    time.sleep(rest)
        except KeyboardInterrupt:
            print("\n[daemon] 收到停止信号，退出。", flush=True)
            raise SystemExit(0)


def main():
    ap = argparse.ArgumentParser(description="VKM03 常驻镜像（自动重连）")
    ap.add_argument("--mode", choices=("fit", "stretch", "crop"), default="fit")
    ap.add_argument("--rotate", choices=("none", "cw", "ccw"), default="cw",
                    help="抓屏后先旋转90°再缩放：cw 顺时针(默认)/ccw 逆时针/none 不旋转")
    ap.add_argument("--monitor", type=int, default=1)
    ap.add_argument("--fps", type=float, default=10.0)
    ap.add_argument("--width", type=int, default=360)
    ap.add_argument("--height", type=int, default=960)
    ap.add_argument("--retry", type=float, default=3.0, help="重连间隔秒")
    ap.add_argument("--quiet", action="store_true")
    args = ap.parse_args()

    print("[daemon] 常驻模式启动。若提示接口占用，请先退出 Myth.cool 全部进程。",
          flush=True)
    while True:
        try:
            run_once(args)
        except PanelError as exc:
            print("[daemon] 接管失败：%s" % exc, flush=True)
            print("[daemon] %g 秒后重试（请先手动退出 Myth.cool）..." % args.retry,
                  flush=True)
            time.sleep(args.retry)
        except KeyboardInterrupt:
            print("\n[daemon] 退出。", flush=True)
            break


if __name__ == "__main__":
    main()
