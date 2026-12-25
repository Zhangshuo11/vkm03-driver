#!/usr/bin/env python3
"""GUI 自动化验证（R5）：真实实例化 PySide6 主窗口，程序化模拟用户操作。

验证项：
  1. 勾选/取消监控项（隐藏 内存）
  2. 修改标题（CPU -> 处理器）
  3. 修改颜色（调用 _pick_color，颜色对话框打桩）
  4. 上移/下移排序（GPU 上移）
  5. 生成预览（输出 pixmap + preview.png）
  6. 保存配置到临时路径，重新加载后修改仍在
  7. 通过 GUI「开始推流/停止推流」真实推帧（2 秒）零报错

用法: python tools/verify_gui.py   （内部切 QT_QPA_PLATFORM=offscreen）
"""

from __future__ import annotations

import json
import os
import shutil
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))


def main() -> int:
    tmpdir = Path(tempfile.mkdtemp(prefix="vkm03_gui_"))
    cfg_file = tmpdir / "config.json"
    os.environ["VKM03_CONFIG"] = str(cfg_file)
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

    from PySide6 import QtCore, QtGui, QtWidgets
    import gui.app as app_mod

    QtWidgets.QColorDialog.getColor = staticmethod(
        lambda *a, **k: QtGui.QColor("#FFD60A"))

    app = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])
    win = app_mod.MainWindow()
    win.auto_stream_enabled = False
    win._preview_started = True
    win.show()
    app.processEvents()

    items = win.cfg["items"]
    ids = [i["id"] for i in items]
    assert len(ids) == 15, ids
    assert ids[-3:] == ["audio_level", "audio_bands", "audio_bass"], ids[-3:]
    print("[gui] 监控项列表 OK：15 项（含 R6 拾音灯 audio_level/audio_bands/audio_bass）")

    # 1) 取消勾选 内存
    r_mem = ids.index("mem")
    win.table.item(r_mem, 0).setCheckState(QtCore.Qt.Unchecked)
    assert win.cfg["items"][r_mem]["visible"] is False, "取消勾选未生效"
    print("[gui] 勾选/隐藏 OK: mem visible=False")

    # 2) 改标题 CPU -> 处理器
    r_cpu = ids.index("cpu")
    win.table.item(r_cpu, 1).setText("处理器")
    assert win.cfg["items"][r_cpu]["label"] == "处理器", "改标题未生效"
    print("[gui] 改标题 OK: cpu label=处理器")

    # 3) 改颜色（颜色对话框打桩返回 #FFD60A）
    win._pick_color("cpu")
    assert win.cfg["items"][r_cpu]["color"] == "#FFD60A", win.cfg["items"][r_cpu]
    print("[gui] 改颜色 OK: cpu color=#FFD60A")

    # 4) 上移 GPU（从索引 2 到 1）
    r_gpu = ids.index("gpu")
    win.table.selectRow(r_gpu)
    win._move_row(-1)
    new_ids = [i["id"] for i in win.cfg["items"]]
    assert new_ids.index("gpu") == r_gpu - 1, new_ids[:4]
    print("[gui] 排序 OK: gpu 上移 -> 前四项 %s" % new_ids[:4])

    # 4b) R6 拾音灯：勾选 audio_bass（默认隐藏）→ 改标题/颜色 + 切换音源
    r_bass = ids.index("audio_bass")
    assert win.cfg["items"][r_bass]["visible"] is False
    win.table.item(r_bass, 0).setCheckState(QtCore.Qt.Checked)
    assert win.cfg["items"][r_bass]["visible"] is True, "audio_bass 勾选未生效"
    win.table.item(r_bass, 1).setText("低音")
    assert win.cfg["items"][r_bass]["label"] == "低音", "audio_bass 改标题未生效"
    win._pick_color("audio_bass")
    assert win.cfg["items"][r_bass]["color"] == "#FFD60A", win.cfg["items"][r_bass]
    assert win.cb_audio.currentIndex() == 0, "默认音源应为系统声音 loopback"
    win.cb_audio.setCurrentIndex(1)
    assert win._collect()["audio_source"] == "mic", "音源下拉切换 mic 未生效"
    win.cb_audio.setCurrentIndex(0)
    assert win._collect()["audio_source"] == "loopback"
    print("[gui] 拾音灯项 OK：audio_bass 勾选/改标题/改色；音源下拉 loopback<->mic 切换生效")

    # 4c) R7/R17 模式切换（四页签独立切换）+ 配色面板联动
    assert win.cfg["view_mode"] == "split" and win.tab_bar.currentIndex() == 0
    assert win.panel_items.isVisibleTo(win) and not win.color_panel.isVisibleTo(win)
    assert win.sp_left.isEnabled() and win.sp_left.isVisibleTo(win)
    win.tab_bar.setCurrentIndex(1)   # 整屏频谱
    app.processEvents()
    assert win._collect()["view_mode"] == "full_audio"
    assert not win.panel_items.isVisibleTo(win) and win.color_panel.isVisibleTo(win)
    assert not win.sp_left.isVisibleTo(win)
    # 配色模式联动：默认单色 → 主色可改/辅色禁用/流动禁用
    assert win.cb_palette.currentIndex() == 0
    assert win.btn_color1.isEnabled() and not win.btn_color2.isEnabled()
    assert not win.chk_flow.isEnabled()
    win.cb_palette.setCurrentIndex(2)  # 彩虹
    assert not win.btn_color1.isEnabled() and not win.btn_color2.isEnabled()
    assert win.chk_flow.isEnabled()
    win.cb_palette.setCurrentIndex(1)  # 双色渐变
    assert win.btn_color1.isEnabled() and win.btn_color2.isEnabled()
    win._pick_audio_color(1)           # 对话框打桩返回 #FFD60A
    win._pick_audio_color(2)
    ct = win._collect()
    assert ct["audio_palette"] == "gradient", ct
    assert ct["audio_color"] == "#FFD60A" and ct["audio_color2"] == "#FFD60A", ct
    assert win.btn_color1.text() == "#FFD60A" and win.btn_color2.text() == "#FFD60A"
    win.cb_palette.setCurrentIndex(2)  # 回到彩虹
    win.chk_flow.setChecked(True)
    ct = win._collect()
    assert ct["view_mode"] == "full_audio" and ct["audio_palette"] == "rainbow"
    assert ct["audio_rainbow_flow"] is True
    print("[gui] R7/R17 模式切换 OK：四页签切换隐藏监控列表/显示配色面板；配色下拉联动；"
          "主/辅色=#FFD60A、彩虹流动=True 取值正确")

    # 4d) R8/R17 全屏样式 + 歌词字体/字号/在线开关
    assert win._collect()["audio_style"] == "spectrum", "整屏频谱页应为 spectrum"
    assert win.grp_lyrics.isHidden(), "非歌词页下歌词页应隐藏"
    assert win.cb_lyrics_font.count() >= 2, "精选字体下拉为空"
    win.tab_bar.setCurrentIndex(3)         # 歌词显示页
    app.processEvents()
    assert win.grp_lyrics.isVisibleTo(win), "歌词页应显示"
    ct = win._collect()
    assert ct["audio_style"] == "lyrics", ct
    # 切换字体下拉 + 字号 + 关闭在线歌词
    if win.cb_lyrics_font.count() > 1:
        win.cb_lyrics_font.setCurrentIndex(1)
    win.sp_lyrics_size.setValue(60)
    win.chk_lyrics_online.setChecked(False)
    ct = win._collect()
    assert ct["audio_style"] == "lyrics" and ct["lyrics_size"] == 60, ct
    assert ct["lyrics_online"] is False and ct["lyrics_font"] != "auto", ct
    print("[gui] R8 歌词设置 OK：样式=lyrics 显示字体/字号/在线开关；font=%s size=60 online=False"
          % ct["lyrics_font"])
    # 4e) R10 歌词来源 + 圆盘封面控件
    assert win.cb_lyrics_source.count() == 3, win.cb_lyrics_source.count()
    win.cb_lyrics_source.setCurrentIndex(1)          # LRCLIB 在线
    assert win._collect()["lyrics_source"] == "lrclib"
    win.cb_lyrics_source.setCurrentIndex(2)          # 仅本地
    assert win._collect()["lyrics_source"] == "local"
    win.cb_lyrics_source.setCurrentIndex(0)          # 网易云优先（默认）
    assert win._collect()["lyrics_source"] == "netease"
    assert win.chk_lyrics_cover.isChecked()
    win.chk_lyrics_cover.setChecked(False)
    assert win._collect()["lyrics_cover"] == "off"
    win.chk_lyrics_cover.setChecked(True)
    assert win._collect()["lyrics_cover"] == "on"
    print("[gui] R10 歌词源/封面 OK：来源下拉 netease/lrclib/local 切换生效；圆盘封面开关 on/off 生效")
    # 4f) R11 触摸开关（歌词模式分组内，默认勾选）
    assert win.grp_lyrics.isVisibleTo(win)
    assert win.chk_touch_enabled.isChecked(), "触摸开关默认应勾选"
    assert win.chk_touch_enabled.isVisibleTo(win)
    win.chk_touch_enabled.setChecked(False)
    assert win._collect()["touch_enabled"] == "off"
    win.chk_touch_enabled.setChecked(True)
    assert win._collect()["touch_enabled"] == "on"
    print("[gui] R11 触摸开关 OK：歌词分组内默认勾选，取消/勾选 -> touch_enabled off/on")
    # 4g) R12 滑动调进度开关（歌词分组内，默认勾选，hint 文案）
    assert win.chk_touch_seek.isChecked(), "滑动调进度开关默认应勾选"
    assert win.chk_touch_seek.isVisibleTo(win)
    # R16 极简文案：触摸/滑词短标签；长说明控件已删除（语义断言仍在下方 setChecked/_collect）
    assert win.chk_touch_enabled.text() == "触摸", win.chk_touch_enabled.text()
    assert win.chk_touch_seek.text() == "滑词", win.chk_touch_seek.text()
    assert not hasattr(win, "lbl_lyrics_hint"), "R16 删除 lbl_lyrics_hint"
    assert not hasattr(win, "lbl_audio_hint") and not hasattr(win, "lbl_hint")
    win.chk_touch_seek.setChecked(False)
    assert win._collect()["touch_seek"] == "off"
    win.chk_touch_seek.setChecked(True)
    assert win._collect()["touch_seek"] == "on"
    print("[gui] R13 歌词区滑动开关 OK：歌词分组内默认勾选，取消/勾选 -> touch_seek off/on，R16 短标签 触摸/滑词")
    win.tab_bar.setCurrentIndex(2)         # 音量拾音灯页
    app.processEvents()
    assert win.grp_lyrics.isHidden() and win._collect()["audio_style"] == "volgrid"
    win.cb_volume_style.setCurrentIndex(1)  # 不分格（volume_cubes）
    assert win._collect()["audio_style"] == "volume_cubes"
    win.cb_volume_style.setCurrentIndex(0)  # 分格（volgrid）
    assert win._collect()["audio_style"] == "volgrid"
    win.tab_bar.setCurrentIndex(1)          # 回到整屏频谱（保持原 R7 预览/保存回归）
    app.processEvents()
    assert win._collect()["audio_style"] == "spectrum"
    print("[gui] R8/R17 全屏样式 OK：歌词/音量页分格与不分格/整屏频谱切换，非歌词页隐藏歌词页")

    # 5) 生成预览（当前为 full_audio：整屏拾音灯预览）
    win.generate_preview()
    app.processEvents()
    assert win._preview_pixmap is not None and not win._preview_pixmap.isNull(), "预览未生成"
    prev = cfg_file.parent / "preview.png"
    assert prev.exists() and prev.stat().st_size > 1000, "preview.png 未写入"
    print("[gui] 生成预览 OK: %s (%d bytes)" % (prev, prev.stat().st_size))

    # 6) 保存配置 + 重新加载校验
    win.save_current()
    assert cfg_file.exists(), "配置未保存"
    raw = json.loads(cfg_file.read_text(encoding="utf-8"))
    saved_ids = [i["id"] for i in raw["items"]]
    assert saved_ids.index("gpu") == r_gpu - 1, saved_ids[:4]
    assert raw["items"][saved_ids.index("mem")]["visible"] is False
    assert raw["items"][saved_ids.index("cpu")]["label"] == "处理器"
    assert raw["items"][saved_ids.index("cpu")]["color"] == "#FFD60A"
    assert "audio_level" in saved_ids and "audio_bands" in saved_ids
    assert raw["items"][saved_ids.index("audio_bass")]["visible"] is True
    assert raw["items"][saved_ids.index("audio_bass")]["label"] == "低音"
    assert raw["audio_source"] == "loopback"
    assert raw["version"] == 14
    assert abs(raw["saturation"] - 0.15) < 1e-9
    assert raw["view_mode"] == "full_audio", raw["view_mode"]
    assert raw["audio_palette"] == "rainbow"
    assert raw["audio_color"] == "#FFD60A" and raw["audio_color2"] == "#FFD60A"
    assert raw["audio_rainbow_flow"] is True
    assert raw["audio_style"] == "spectrum", raw["audio_style"]
    assert raw["lyrics_size"] == 60 and raw["lyrics_online"] is False
    assert raw["lyrics_font"] == ct["lyrics_font"], raw["lyrics_font"]
    assert raw["lyrics_source"] == "netease" and raw["lyrics_cover"] == "on"
    assert raw["touch_enabled"] == "on" and raw["touch_volume_edge"] == 48
    assert raw["touch_seek"] == "on"
    win2 = app_mod.MainWindow()
    win2.auto_stream_enabled = False
    win2._preview_started = True
    ids2 = [i["id"] for i in win2.cfg["items"]]
    assert ids2.index("gpu") == r_gpu - 1
    assert win2.cfg["items"][ids2.index("cpu")]["label"] == "处理器"
    assert win2.cfg["items"][ids2.index("audio_bass")]["visible"] is True
    assert win2.cfg["items"][ids2.index("audio_bass")]["label"] == "低音"
    assert win2.cb_audio.currentIndex() == 0
    assert win2.cfg["view_mode"] == "full_audio" and win2.tab_bar.currentIndex() == 1
    assert win2.cb_palette.currentIndex() == 2 and win2.chk_flow.isChecked()
    assert win2.page_stack.currentIndex() == 1 and win2.cb_volume_style.currentData() == "volgrid"
    assert win2.btn_color1.text() == "#FFD60A" and win2.btn_color2.text() == "#FFD60A"
    assert win2.cfg["audio_color"] == "#FFD60A" and win2.cfg["audio_color2"] == "#FFD60A"
    assert win2.cfg["audio_style"] == "spectrum" and win2._collect()["audio_style"] == "spectrum"
    assert win2.sp_lyrics_size.value() == 60 and not win2.chk_lyrics_online.isChecked()
    assert win2.cb_lyrics_font.currentData() == ct["lyrics_font"]
    assert win2.cb_lyrics_source.currentData() == "netease" and win2.chk_lyrics_cover.isChecked()
    assert win2.chk_touch_enabled.isChecked() and win2.cfg["touch_enabled"] == "on"
    assert win2.chk_touch_seek.isChecked() and win2.cfg["touch_seek"] == "on"
    print("[gui] 保存/重新加载 OK: %s（含 R7 模式/配色/颜色/流动 + R8 样式/歌词设置）" % cfg_file)

    # 6b) 重新加载后切回分区监控，验证 split 模式回归
    win2.tab_bar.setCurrentIndex(0)
    app.processEvents()
    assert win2._collect()["view_mode"] == "split"
    assert win2.tab_bar.currentIndex() == 0 and win2.page_stack.currentIndex() == 0
    win2.show()
    app.processEvents()
    assert win2.panel_items.isVisibleTo(win2) and not win2.color_panel.isVisibleTo(win2)
    print("[gui] 切回分区监控 OK：监控项列表恢复，全屏配色面板隐藏")

    # 7) GUI 触发真实推流 2 秒后停止（要求设备空闲；split 模式回归）
    win2.toggle_stream()
    t0 = time.time()
    while time.time() - t0 < 2.5:
        app.processEvents()
        time.sleep(0.05)
    running = win2.worker is not None and win2.worker.isRunning()
    status_mid = win2.lbl_status.text()
    if win2.worker is not None:
        win2.toggle_stream()  # 请求停止
        deadline = time.time() + 4
        while win2.worker is not None and time.time() < deadline:
            app.processEvents()
            time.sleep(0.05)
    app.processEvents()
    status_end = win2.lbl_status.text()
    print("[gui] 推流状态(运行中)=%s | %s" % (running, status_mid))
    print("[gui] 推流状态(结束)=%s" % status_end)
    if "失败" in status_mid or "失败" in status_end:
        print("[gui] 推流失败（设备可能被 Myth.cool 占用），此步骤记为 SKIP/FAIL")
        win.close()
        shutil.rmtree(tmpdir, ignore_errors=True)
        return 2
    assert running, "推流线程未启动"

    win.close()
    win2.close()
    shutil.rmtree(tmpdir, ignore_errors=True)
    print("[gui] ALL GUI CHECKS PASSED")
    return 0


if __name__ == "__main__":
    sys.exit(main())
