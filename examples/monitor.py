#!/usr/bin/env python3
"""横屏左右分区 + WorkBuddy 监控模式（R3 布局 / R4 iOS 风格毛玻璃 UI）。

逻辑：960x360 横屏画布 = 左侧桌面(默认 2/3) + 右侧监控面板(1/3)
      → 旋转90° → 物理 360x960 帧 → 照常 bulk 推屏（帧头沿用 R1 修复值）。

用户把机箱竖屏横过来看时，就是正常的横屏左右分区。方向用 --rotate 切换：
  cw  （顺时针，默认）：逻辑桌面在左→物理帧上部；横屏观看需把屏幕顶部朝左放
  ccw （逆时针）      ：逻辑桌面在左→物理帧下部；横屏观看需把屏幕顶部朝右放
两种都可得到「桌面在左、监控在右」，选哪个取决于你把机箱往哪边横放。

用法：
  python examples/monitor.py                       # 常驻，默认 cw
  python examples/monitor.py --rotate ccw          # 反向横放
  python examples/monitor.py --refresh 0.5 --fps 12
  python examples/monitor.py --seconds 30          # 只推 30 秒

运行前请先退出 Myth.cool（它会独占 HID 与 bulk 通道）。
"""

from __future__ import annotations

import argparse
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from vkm03 import Vkm03Panel, PanelError
from vkm03.capture import grab_monitor, rotate_image
from vkm03.config import default_config, has_audio_items
from vkm03.monitor_panel import (
    LOGICAL_W, LOGICAL_H, MetricsCollector, build_backdrop, build_canvas,
    draw_panel,
)


def main():
    ap = argparse.ArgumentParser(description="VKM03 横屏分区 + WorkBuddy 监控")
    ap.add_argument("--rotate", choices=("cw", "ccw"), default="cw",
                    help="逻辑画布旋转到物理竖屏的方向（默认 cw）")
    ap.add_argument("--monitor", type=int, default=1, help="抓取的显示器序号（mss 从 1 开始）")
    ap.add_argument("--fps", type=float, default=10.0, help="桌面刷新帧率（默认 10）")
    ap.add_argument("--refresh", type=float, default=1.0,
                    help="监控数据刷新间隔秒（默认 1）")
    ap.add_argument("--seconds", type=float, default=None, help="推流时长；默认无限直到 Ctrl+C")
    ap.add_argument("--left-ratio", type=float, default=0.667,
                    help="桌面占逻辑画布宽度的比例（默认 0.667）")
    ap.add_argument("--quiet", action="store_true")
    args = ap.parse_args()

    # R6 拾音灯：默认配置含可见的 audio_* 项 → 启动后台音频采集（失败安全 N/A）
    cfg = default_config()
    audio_mon = None
    if has_audio_items(cfg):
        try:
            from vkm03.audio import AudioMonitor
            audio_mon = AudioMonitor(source="loopback").start()
        except Exception as exc:
            print("[monitor] 拾音灯初始化失败（降级 N/A）：%s" % exc)
            audio_mon = None
    collector = MetricsCollector(audio=audio_mon)
    metrics = collector.collect()
    print("[monitor] 逻辑画布 %dx%d（桌面 %.0f%% + 监控 %.0f%%）→ rotate=%s → 物理 %dx%d"
          % (LOGICAL_W, LOGICAL_H, args.left_ratio * 100,
             (1 - args.left_ratio) * 100, args.rotate, LOGICAL_H, LOGICAL_W))
    print("[monitor] 数据源：psutil=%s workbuddy.db=%s 拾音灯=%s"
          % ("OK" if metrics["psutil_ok"] else "N/A",
             "OK" if metrics["db_ok"] else "N/A",
             "loopback 后台线程" if audio_mon is not None else "N/A"))
    print("[monitor] 横屏观看方向：--rotate %s → 把屏幕顶部朝%s放倒，桌面在左、监控在右"
          % (args.rotate, "左" if args.rotate == "cw" else "右"))
    print("[monitor] UI：iOS 风格真毛玻璃（桌面虚化做底 + 圆角玻璃卡片），模糊缓存 %gs"
          % max(args.refresh, 0.1))

    try:
        with Vkm03Panel(width=360, height=960, verbose=not args.quiet) as panel:
            print("[monitor] 已接管副屏，开始分区推流（Ctrl+C 停止）")
            interval = 1.0 / max(args.fps, 0.1)
            deadline = (time.perf_counter() + args.seconds
                        if args.seconds else None)
            pushed = 0
            next_refresh = time.perf_counter()
            t_start = time.perf_counter()
            # R4 性能：毛玻璃背景 + 玻璃卡片文字低频缓存（--refresh），
            # 桌面高频只更新左侧。避免每帧做高斯模糊拖垮帧率。
            panel_w = int(LOGICAL_W * (1 - args.left_ratio))
            # R6：毛玻璃底图低频缓存；内容（含拾音电平条）每帧在底图副本上重绘
            backdrop = build_backdrop(panel_w, LOGICAL_H,
                                      grab_monitor(args.monitor), cfg)
            panel_cache = draw_panel(panel_w, LOGICAL_H, metrics, config=cfg,
                                     _backdrop=backdrop)
            blur_count = 1
            try:
                while True:
                    if deadline and time.perf_counter() >= deadline:
                        break
                    t0 = time.perf_counter()
                    desktop = grab_monitor(args.monitor)
                    if audio_mon is not None:
                        metrics["audio"] = audio_mon.snapshot()
                    # 监控数据 + 模糊底图按 refresh 刷新一次；拾音灯每帧重绘内容
                    if time.perf_counter() >= next_refresh:
                        metrics = collector.collect()
                        backdrop = build_backdrop(panel_w, LOGICAL_H, desktop, cfg)
                        panel_cache = draw_panel(panel_w, LOGICAL_H, metrics,
                                                 config=cfg, _backdrop=backdrop)
                        blur_count += 1
                        next_refresh = time.perf_counter() + max(args.refresh, 0.1)
                    elif audio_mon is not None:
                        panel_cache = draw_panel(panel_w, LOGICAL_H, metrics,
                                                 config=cfg, _backdrop=backdrop)
                    logical = build_canvas(desktop, metrics,
                                           left_ratio=args.left_ratio,
                                           panel_bg=panel_cache)
                    physical = rotate_image(logical, args.rotate)
                    assert physical.size == (LOGICAL_H, LOGICAL_W), (
                        "旋转后尺寸 %s 应为 %dx%d"
                        % (physical.size, LOGICAL_H, LOGICAL_W))
                    panel.show(physical)
                    pushed += 1
                    rest = interval - (time.perf_counter() - t0)
                    if rest > 0:
                        time.sleep(rest)
            except KeyboardInterrupt:
                print("\n[monitor] 已停止。")
            elapsed = time.perf_counter() - t_start
            print("[monitor] 共推 %d 帧，用时 %.1fs，平均 %.1f fps"
                  % (pushed, elapsed, pushed / elapsed if elapsed else 0))
            print("[monitor] 高斯模糊仅执行 %d 次（%g 秒一次），桌面帧 %d 次"
                  % (blur_count, max(args.refresh, 0.1), pushed))
    except PanelError as exc:
        print("失败：%s" % exc, file=sys.stderr)
        sys.exit(2)
    finally:
        if audio_mon is not None:
            try:
                snap = audio_mon.snapshot()
                print("[monitor] 拾音灯：%s" % (
                    "N/A（无可用音源）" if snap is None else
                    "level=%d bass=%d mid=%d high=%d source=%s"
                    % (round(snap.get("level", 0)), round(snap.get("bass", 0)),
                       round(snap.get("mid", 0)), round(snap.get("high", 0)),
                       snap.get("source", "?"))))
            except Exception:
                pass
            try:
                audio_mon.stop()
            except Exception:
                pass


if __name__ == "__main__":
    main()
