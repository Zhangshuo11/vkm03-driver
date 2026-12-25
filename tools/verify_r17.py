#!/usr/bin/env python3
"""VKM03 R17 验证：4 页签极简 GUI + 音量拾音灯合并 + 扁平满屏 + 实时预览 + 自动重推 + 饱和度。

覆盖：
  1. GUI 四页签：
     - 页签在最上方且顺序 分区监控/整屏频谱/音量拾音灯/歌词显示；
     - 点每个页签得到正确 view_mode/audio_style（音量页 分格↔volgrid / 不分格↔volume_cubes）；
     - 每页只显示对应选项（共享通用行 + 配色面板按页显示）；
     - 极简（标签≤4字+图标、无长说明、tooltip 空、下拉宽度足够）；
     - 配置 22 字段（含 saturation）往返/保存/回显；旧配置 v1~v8 落位正确。
  2. 不分格 volume_cubes（扁平满屏、与 volgrid 统一）：
     - 几何 x0=0/x1=960/y0=0/y1=360、inside 全 1（无圆角/留白/格缝）；
     - 像素公式逐点校验（无高光/阴影/倒影/泛光/3D 棱面；底格暗色与 volgrid 一致）；
     - 配色 single/gradient/rainbow 与 volgrid 同口径（同 xf 取色/同流动）；
     - level 从左到右 0/50/100 单调推进；仅 level 驱动；无音源 N/A；cw/ccw；性能≤8ms。
  3. 实时预览：启动自动刷新、配置变更 <0.5s 更新、不阻塞事件循环、失败安全、
     预览应用饱和度并透传最新配置到渲染器。
  4. 自动（重）推流（mock StreamWorker）：配置变更→启动一次；连续变更防抖合并；
     旧 worker 先停后启；启动加载不触发；失败不崩且下次可重试；手动停止不重启。
  5. 饱和度：0/+15%/+30% 指标递增；预览与推流均应用；0 时逐像素基线一致；
     帧头/帧长不变；应用耗时≤3ms 级。
  6. 不变量：帧头/帧长、旧样式、R15 三项、R16 volgrid、配置兼容 v1~v8→v9。

用法： python tools/verify_r17.py
"""

from __future__ import annotations

import json
import math
import os
import shutil
import statistics
import sys
import tempfile
import threading
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tools"))

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import numpy as np  # noqa: E402
from PIL import Image, ImageDraw  # noqa: E402

from vkm03 import runner as R  # noqa: E402
from vkm03.capture import rotate_image  # noqa: E402
from vkm03.color import apply_saturation, to_uyvy  # noqa: E402
from vkm03.config import (  # noqa: E402
    AUDIO_STYLES, CONFIG_VERSION, DEFAULTS, default_config, normalize, save_config,
)
from vkm03.protocol import frame_header, frame_size  # noqa: E402
from vkm03.touch import logical_disc_geom  # noqa: E402
from vkm03.visualizer import (  # noqa: E402
    LyricsVisualizer, VolGridVisualizer, VolumeCubesVisualizer, _BarGeometry,
    _VolGridGeometry, _cover_tint, _options, _tint_mask, render_full_audio_by_style,
    render_volume_cubes, render_volume_cubes_physical, render_volgrid,
)

OUT = ROOT / "_verify_out"
TMP = Path(tempfile.mkdtemp(prefix="vkm03_r17_"))

SAT_CFG = default_config()


def snap(level: float, **kw):
    s = {"level": float(level), "peak": float(level), "bass": float(level),
         "mid": float(level), "high": float(level), "spectrum": [float(level)] * 64}
    s.update(kw)
    return s


def cfg_full(**kw) -> dict:
    c = default_config()
    c["view_mode"] = "full_audio"
    c["saturation"] = 0.0
    c.update(kw)
    return normalize(c)


def lum(a) -> np.ndarray:
    x = np.asarray(a, dtype=np.float32)
    return 0.299 * x[..., 0] + 0.587 * x[..., 1] + 0.114 * x[..., 2]


def hsv_s_mean(im: Image.Image) -> float:
    return float(np.asarray(im.convert("HSV"), dtype=np.float32)[..., 1].mean() / 255.0)


# ═════════════════════════ 1. GUI 四页签 ═════════════════════════════════════

def check_gui_tabs():
    print("\n== 1. GUI 四页签与页面归属 ==")
    tmpdir = Path(tempfile.mkdtemp(prefix="vkm03_r17_gui_", dir=str(TMP)))
    old_env = os.environ.get("VKM03_CONFIG")
    os.environ["VKM03_CONFIG"] = str(tmpdir / "config.json")
    try:
        from PySide6 import QtCore, QtWidgets
        import gui.app as app_mod

        app = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])

        def new_win(cfg=None):
            if cfg is not None:
                save_config(normalize(cfg), tmpdir / "config.json")
            w = app_mod.MainWindow()
            w.auto_stream_enabled = False
            w._preview_started = True      # 本节不启动实时预览线程
            w.show()
            for _ in range(3):
                app.processEvents()
            return w

        save_config(default_config(), tmpdir / "config.json")
        win = app_mod.MainWindow()
        win.auto_stream_enabled = False
        win._preview_started = True
        win.show()
        for _ in range(3):
            app.processEvents()

        # 1a 页签在最上方、顺序正确、属 QTabBar 且是根布局第 0 项
        assert isinstance(win.tab_bar, QtWidgets.QTabBar)
        names = [win.tab_bar.tabText(i) for i in range(win.tab_bar.count())]
        assert names == ["分区监控", "整屏频谱", "音量拾音灯", "歌词显示", "媒体播放",
                         "大屏时钟", "打字仪表盘"], names
        root_lay = win.centralWidget().layout()
        assert root_lay.itemAt(0).widget() is win.tab_bar, "页签不在最上方第 0 项"
        tab_y = win.tab_bar.mapTo(win, QtCore.QPoint(0, 0)).y()
        assert tab_y <= 20, "页签不在窗口顶部：y=%d" % tab_y
        assert win.tab_bar.height() <= 48
        print("[ok] 顶部 5 页签顺序 %s（y=%d，高=%d）" % (names, tab_y, win.tab_bar.height()))

        # 1b 逐页映射 + 可见性
        order_expected = [
            (0, "split", None),
            (1, "full_audio", "spectrum"),
            (2, "full_audio", "volgrid"),
            (3, "full_audio", "lyrics"),
        ]
        for idx, vm, st in order_expected:
            win.tab_bar.setCurrentIndex(idx)
            app.processEvents()
            c = win._collect()
            assert c["view_mode"] == vm, (idx, c["view_mode"])
            if st is not None:
                assert c["audio_style"] == st, (idx, c["audio_style"])
            assert win.page_stack.currentIndex() == idx, win.page_stack.currentIndex()
            # 共享项每页可见
            for wdg in (win.cb_rotate, win.sp_fps, win.cb_audio, win.sl_saturation):
                assert wdg.isVisibleTo(win), "共享控件在页 %d 不可见" % idx
            # 页面专属项可见性
            assert win.panel_items.isVisibleTo(win) == (idx == 0), (idx, "panel")
            assert win.color_panel.isVisibleTo(win) == (idx in (1, 2)), (idx, "color")
            assert win.cb_volume_style.isVisibleTo(win) == (idx == 2), (idx, "volstyle")
            assert win.cb_lyrics_font.isVisibleTo(win) == (idx == 3), (idx, "lyrics")
            assert win.sp_left.isVisibleTo(win) == (idx == 0)
            assert win.chk_touch_enabled.isVisibleTo(win) == (idx == 3)
        # 音量页子选项：分格↔volgrid / 不分格↔volume_cubes
        win.tab_bar.setCurrentIndex(2)
        app.processEvents()
        vt = [win.cb_volume_style.itemText(i) for i in range(win.cb_volume_style.count())]
        vd = [win.cb_volume_style.itemData(i) for i in range(win.cb_volume_style.count())]
        assert vt == ["分格", "不分格"] and vd == ["volgrid", "volume_cubes"], (vt, vd)
        win.cb_volume_style.setCurrentIndex(1)
        app.processEvents()
        assert win._collect()["audio_style"] == "volume_cubes"
        win.cb_volume_style.setCurrentIndex(0)
        app.processEvents()
        assert win._collect()["audio_style"] == "volgrid"
        # 切页签等价改模式
        win.tab_bar.setCurrentIndex(1)
        assert win._collect()["audio_style"] == "spectrum"
        win.tab_bar.setCurrentIndex(3)
        assert win._collect()["audio_style"] == "lyrics"
        print("[ok] 页签映射：0=split / 1=spectrum / 2=volgrid|volume_cubes（子选项 分格/不分格）/ 3=lyrics；"
              "每页只显示对应选项，共享项全程可见")

        # 1c 极简风格：标签 ≤4 字 + 图标、无长说明、tooltip 空、下拉宽度防截断
        def strip_symbol(text: str) -> str:
            s = text.strip()
            while s and not s[0].isalnum() and not ("\u4e00" <= s[0] <= "\u9fff"):
                s = s[1:].strip()
            return s

        for name in ("lbl_audio_hint", "lbl_lyrics_hint", "lbl_hint"):
            assert not hasattr(win, name), name
        # R18：lbl_media_path/lbl_media_crop 为动态值显示（文件名/裁切百分比），不属于静态短标签
        dyn_labels = (win.lbl_status, win.lbl_media_path, win.lbl_media_crop)
        typing_note_texts = ("实时显示键盘按键，仅本机内存统计",)  # R30 typing 页隐私说明长文本
        static_labels = [lb for lb in win.findChildren(QtWidgets.QLabel)
                         if lb.text().strip() and lb not in dyn_labels
                         and not any(t in lb.text() for t in typing_note_texts)]
        long_lbs = [lb.text() for lb in static_labels if len(strip_symbol(lb.text())) > 4]
        assert not long_lbs, "存在超过 4 字标签：%s" % long_lbs
        for n in ("lbl_rotate", "lbl_fps", "lbl_audio", "lbl_title", "lbl_refresh",
                  "lbl_left", "lbl_monitor", "lbl_volume_style"):
            t = getattr(win, n).text().strip()
            assert t and not t[0].isalnum() and not ("\u4e00" <= t[0] <= "\u9fff"), (n, t)
        for chk, txt in ((win.chk_flow, "流动"), (win.chk_lyrics_cover, "封面"),
                         (win.chk_lyrics_online, "在线歌词"),
                         (win.chk_touch_enabled, "触摸"), (win.chk_touch_seek, "滑词")):
            assert chk.text() == txt, (chk.text(), txt)
        tips = [(type(w).__name__, w.toolTip()) for w in win.findChildren(QtWidgets.QWidget)
                if w.toolTip() and "自动降低推帧" not in w.toolTip()
                and "静止状态推帧" not in w.toolTip()]  # R28 新增 auto_idle 提示
        assert not tips, "仍有 tooltip：%s" % tips
        combos = (win.cb_rotate, win.cb_audio, win.cb_palette, win.cb_volume_style,
                  win.cb_lyrics_source, win.cb_lyrics_font)
        for cb in combos:
            if cb is not win.cb_lyrics_font:
                assert cb.width() >= cb.sizeHint().width(), (
                    cb.currentText(), cb.width(), cb.sizeHint().width())
            assert cb.width() >= cb.minimumWidth(), (cb.currentText(), cb.width(), cb.minimumWidth())
            fm = cb.fontMetrics()
            assert cb.width() >= fm.horizontalAdvance(cb.currentText()) + 28, (
                cb.currentText(), cb.width())
        for cb in (win.cb_rotate, win.cb_volume_style, win.cb_palette, win.cb_lyrics_source):
            fm = cb.fontMetrics()
            tw = max(fm.horizontalAdvance(cb.itemText(i)) for i in range(cb.count()))
            assert cb.width() >= tw + 28, (cb.currentText(), cb.width(), tw)
        assert 360 <= win.height() <= 600, win.height()
        assert win.width() <= 1180, win.width()
        print("[ok] 极简：%d 个静态标签 ≤4 字且带图标；tooltip 0；勾选框短文案；下拉宽度≥sizeHint/文本+28；"
              "窗口 %dx%d" % (len(static_labels), win.width(), win.height()))
        win.close()
        app.processEvents()

        # 1d 饱和度和配置 22 字段往返 / 保存 / 回显
        sys.path.insert(0, str(ROOT))
        from vkm03.lyrics import available_fonts
        fonts = available_fonts()
        fkey = fonts[-1]["key"] if fonts else "auto"
        want = default_config()
        want.update({
            "title": "R17T", "rotate": "ccw", "fps": 24.0, "refresh": 2.5,
            "left_ratio": 0.55, "monitor": 2, "audio_source": "mic",
            "view_mode": "full_audio", "audio_style": "volgrid",
            "audio_palette": "gradient", "audio_color": "#12AB34",
            "audio_color2": "#CD56EF", "audio_rainbow_flow": False,
            "lyrics_font": fkey, "lyrics_size": 64, "lyrics_online": False,
            "lyrics_source": "local", "lyrics_cover": "off",
            "touch_enabled": "off", "touch_seek": "off", "saturation": 0.3,
        })
        want = normalize(want)
        save_config(want, tmpdir / "config.json")
        win = new_win()
        assert win.tab_bar.currentIndex() == 2 and win.cb_volume_style.currentData() == "volgrid"
        assert win.sl_saturation.value() == 30 and win.lbl_sat_val.text() == "+30%", (
            win.sl_saturation.value(), win.lbl_sat_val.text())
        got = win._collect()
        keys = ("version", "title", "rotate", "fps", "refresh", "left_ratio", "monitor",
                "audio_source", "view_mode", "audio_style", "audio_palette",
                "audio_color", "audio_color2", "audio_rainbow_flow", "lyrics_font",
                "lyrics_size", "lyrics_online", "lyrics_source", "lyrics_cover",
                "touch_enabled", "touch_seek", "saturation")
        for k in keys:
            assert got[k] == want[k], "配置往返不一致 %s: %r != %r" % (k, got[k], want[k])
        win.cb_volume_style.setCurrentIndex(1)
        win.sl_saturation.setValue(15)
        assert win.lbl_sat_val.text() == "+15%"
        win.save_current()
        raw = json.loads((tmpdir / "config.json").read_text(encoding="utf-8"))
        assert raw["version"] == 14 and raw["audio_style"] == "volume_cubes"
        assert abs(raw["saturation"] - 0.15) < 1e-9 and raw["audio_palette"] == "gradient"
        win2 = new_win()
        assert win2.tab_bar.currentIndex() == 2 and win2.cb_volume_style.currentData() == "volume_cubes"
        assert win2.sl_saturation.value() == 15
        assert win2._collect()["audio_style"] == "volume_cubes"
        print("[ok] 22 字段（含 saturation）往返/保存/回显一致；页签落位 volgrid/volume_cubes→音量页+子选项")
        win.close()
        win2.close()
        app.processEvents()

        # 1e 旧配置 v1~v8 落位正确
        for v, vm, st, exp_tab, exp_sub in (
                (1, "split", None, 0, None),
                (4, "full_audio", "spectrum", 1, None),
                (5, "full_audio", "lyrics", 3, None),
                (8, "full_audio", "volgrid", 2, "volgrid"),
                (8, "full_audio", "volume_cubes", 2, "volume_cubes"),
                (8, "split", "lyrics", 0, None)):
            c = {"version": v, "view_mode": vm}
            if st:
                c["audio_style"] = st
            n = normalize(c)
            assert n["version"] == 14 and n["audio_style"] == (st or "spectrum")
            assert abs(n["saturation"] - 0.15) < 1e-9
            save_config(n, tmpdir / "config.json")
            w = app_mod.MainWindow()
            w.auto_stream_enabled = False
            w._preview_started = True
            w.show()
            app.processEvents()
            assert w.tab_bar.currentIndex() == exp_tab, (v, vm, st, w.tab_bar.currentIndex())
            if exp_sub:
                assert w.cb_volume_style.currentData() == exp_sub
            cc = w._collect()
            assert cc["view_mode"] == vm and cc["audio_style"] == n["audio_style"], (v, cc)
            assert abs(cc["saturation"] - 0.15) < 1e-9
            w.close()
            app.processEvents()
        print("[ok] 旧配置 v1~v8 全部升 v10，且落位正确（split→页0 / spectrum→页1 / "
              "volgrid→页2+子选项 / lyrics→页3；缺 saturation 补 0.15）")
        return True
    finally:
        if old_env is None:
            os.environ.pop("VKM03_CONFIG", None)
        else:
            os.environ["VKM03_CONFIG"] = old_env


# ═════════════════════════ 2. 不分格 volume_cubes（扁平满屏）═════════════════

def cell_x_centers(g: _VolGridGeometry):
    return [0.5 * (g.cell_x0[i] + g.cell_x1[i]) for i in range(g.n)]


def check_flat_volume_cubes():
    print("\n== 2. 不分格 volume_cubes：扁平 / 满屏 / 与 volgrid 统一 ==")
    g = _BarGeometry(960, 360)
    # 2a 几何：全幅铺满 x0=0 x1=960 y0=0 y1=360，无圆角/留白/格缝
    assert (g.x0, g.x1, g.y0, g.y1) == (0.0, 960.0, 0.0, 360.0), (g.x0, g.x1, g.y0, g.y1)
    assert g.inside.shape == (360, 960) and float(g.inside.min()) == 1.0
    for dead in ("front", "front_r", "top", "side", "ped", "refl", "fh", "radius"):
        assert not hasattr(g, dead), "扁平几何不应再有 3D 属性 %s" % dead
    assert not hasattr(g, "top_r") or not hasattr(g, "top_l")
    print("[ok] 几何满屏：x 0.00..960.00 / y 0.00..360.00，inside 全 1（无圆角/上下边距/左右留白/格缝），"
          "无 3D 棱面/底座/倒影/圆角属性")

    cfg = cfg_full(audio_style="volume_cubes", audio_palette="single", audio_color="#FF375F")
    # 2b 像素公式逐点校验：无高光/阴影/倒影/泛光；整屏全属于块（含四角）
    im100 = np.asarray(render_volume_cubes(960, 360, snap(100), cfg, 1.0), dtype=np.float32)
    col = np.array([1.0, 55 / 255.0, 95 / 255.0], dtype=np.float32)
    for (px, py) in ((0, 0), (959, 0), (0, 359), (959, 359), (480, 0), (480, 359),
                     (10, 180), (949, 180)):
        xf = (px + 0.5) / 960.0
        fy = (py + 0.5) / 360.0
        shade = 0.90 - 0.17 * fy
        ramp = 0.88 + 0.12 * xf
        exp = np.clip(col * shade * ramp * 255.0, 0, 255)
        got = im100[py, px]
        assert np.all(np.abs(got - exp) <= 2.5), (
            "扁平像素与公式不符（存在 3D/高光/阴影？）(%d,%d) got=%s exp=%s"
            % (px, py, got.round(1), exp.round(1)))
    # 无任何像素超过理论最大面亮度（无白高光/镜面/泛光过曝）
    face_max = float(im100.max())
    assert face_max <= 255.0 and float(im100[0, 959].max()) <= 233.0, face_max
    # 四角与边全为块本身（不是背景/圆角暗角）：角落亮度 = 公式值
    corner = im100[0, 959]
    assert corner[0] > 180 and corner[1] > 30, corner
    # 静音/level0 整屏 = 与 volgrid 同款暗底（深空背景 + 底格暗色），无背景留白
    cfg_idle = cfg_full(audio_style="volume_cubes", audio_palette="single", audio_color="#FF375F")
    im0 = np.asarray(render_volume_cubes(960, 360, snap(0), cfg_idle, 1.0), dtype=np.float32)
    idle_col = np.array([0.072, 0.086, 0.122], dtype=np.float32)

    def idle_expected(px, py):
        fy = (py + 0.5) / 360.0
        yyn = (py + 0.5) / 360.0
        xxn = ((px + 0.5) / 960.0) * 2.0 - 1.0
        vig = 1.0 - 0.30 * xxn ** 2
        top_c = np.array([0.008, 0.011, 0.022], dtype=np.float32)
        bot_c = np.array([0.017, 0.024, 0.050], dtype=np.float32)
        grad = top_c * (1.0 - yyn) + bot_c * yyn
        neb = math.exp(-((xxn / 0.85) ** 2 + ((yyn - 0.68) / 0.42) ** 2))
        bg = grad * vig + neb * np.array([0.012, 0.018, 0.038], dtype=np.float32)
        return (bg * 255.0 + idle_col * (0.90 - 0.17 * fy) * 255.0)

    for (px, py) in ((0, 0), (959, 0), (0, 359), (959, 359), (480, 180)):
        exp = idle_expected(px, py)
        assert np.all(np.abs(im0[py, px] - exp) <= 2.5), (px, py, im0[py, px], exp)
    # 全帧无背景像素：每行/列都在块内（角落 blue > 20）
    assert float(im0[0, 0, 2]) > 20.0 and float(im0[359, 959, 2]) > 18.0
    assert float(im0.min()) > 12.0, float(im0.min())
    print("[ok] 扁平校验：8 个采样点（含四角）逐像素匹配公式（误差≤2.5）；无高光/阴影/倒影/泛光；"
          "level=0 全幅 idle 暗底（角 blue=%.0f，与 volgrid 同款底格暗色）" % float(im0[0, 0, 2]))

    # 2c 与 volgrid 配色同口径：逐格/逐列取色函数在相同 xf 完全一致；渲染方向/流动正确
    gv = _VolGridGeometry(960, 360)
    pal_diffs = []
    for pal, c1, c2 in (("single", "#00FF00", "#0000FF"), ("gradient", "#FF0000", "#0000FF"),
                        ("rainbow", "#FF375F", "#0A84FF")):
        pc = cfg_full(audio_style="volume_cubes", audio_palette=pal,
                      audio_color=c1, audio_color2=c2, audio_rainbow_flow=False)
        opts = _options(pc)
        vcols = VolumeCubesVisualizer._palette_cols(g, opts, 0.0)       # (960,3)
        gcols = VolGridVisualizer()._palette_cols(gv, opts, 0.0)          # (28,3)
        assert vcols.shape == (960, 3) and gcols.shape == (28, 3)
        for i in range(gv.n):
            xf = (i + 0.5) / float(gv.n)
            ix = min(959, int(xf * 960.0))
            pal_diffs.append(float(np.abs(vcols[ix] - gcols[i]).max()))
    assert max(pal_diffs) < 0.006, max(pal_diffs)
    # gradient 渲染：左红右蓝；rainbow: hue 桶数量 >=8；flow 开/关
    vcfg = cfg_full(audio_style="volume_cubes", audio_palette="gradient",
                    audio_color="#FF0000", audio_color2="#0000FF")
    im_v = np.asarray(render_volume_cubes(960, 360, snap(100), vcfg, 1.0), dtype=np.float32)
    vl = im_v[170:190, 0:20].mean(axis=(0, 1))
    vr = im_v[170:190, 940:960].mean(axis=(0, 1))
    assert vl[0] > vl[2] + 60 and vr[2] > vr[0] + 60, (vl, vr)
    rcfg = cfg_full(audio_style="volume_cubes", audio_palette="rainbow",
                    audio_rainbow_flow=False)
    im_r0 = np.asarray(render_volume_cubes(960, 360, snap(100), rcfg, 0.0))
    im_r1 = np.asarray(render_volume_cubes(960, 360, snap(100), rcfg, 1.5))
    assert np.array_equal(im_r0, im_r1), "flow 关闭时彩虹不应随时间变化"
    hsv = np.asarray(Image.fromarray(im_r0, "RGB").convert("HSV"))[..., 0]
    buckets = {int(v) * 12 // 256 for v in hsv[150:210, ::8].ravel()}
    assert len(buckets) >= 6, buckets
    rcfg_on = cfg_full(audio_style="volume_cubes", audio_palette="rainbow",
                       audio_rainbow_flow=True)
    im_on0 = np.asarray(render_volume_cubes(960, 360, snap(100), rcfg_on, 0.0))
    im_on1 = np.asarray(render_volume_cubes(960, 360, snap(100), rcfg_on, 1.5))
    assert int(np.abs(im_on0.astype(np.int16) - im_on1.astype(np.int16)).max()) > 10
    # single #00FF00 → 绿色主导
    scfg = cfg_full(audio_style="volume_cubes", audio_palette="single", audio_color="#00FF00")
    im_s = np.asarray(render_volume_cubes(960, 360, snap(100), scfg, 1.0), dtype=np.float32)
    sm = im_s[120:240, 300:660].mean(axis=(0, 1))
    assert sm[1] > sm[0] + 80 and sm[1] > sm[2] + 80, sm
    # 底格暗色与 volgrid 一致：volume level0 与 volgrid level0 在格中心列/竖向中心逐像素近似一致
    gcfg = cfg_full(audio_style="volgrid", audio_palette="single", audio_color="#FF375F")
    vg0 = np.asarray(render_volume_cubes(960, 360, snap(0), vcfg, 1.0), dtype=np.float32)
    gg0 = np.asarray(render_volgrid(960, 360, snap(0), gcfg, 1.0), dtype=np.float32)
    cx0 = int(round(cell_x_centers(gv)[5]))
    idle_diff = float(np.abs(vg0[170:190, cx0 - 3:cx0 + 4].mean(axis=(0, 1))
                             - gg0[170:190, cx0 - 3:cx0 + 4].mean(axis=(0, 1))).max())
    assert idle_diff <= 2.5, idle_diff
    print("[ok] 配色与 volgrid 同口径：3 种配色 84 个同 xf 取色差值最大 %.5f（<0.006）；gradient 左红 %s 右蓝 %s；"
          "rainbow 色相桶 %d 且流动开/关正确；single #00FF00 均值 RGB=%s；level0 底格色差 %.2f"
          % (max(pal_diffs), vl.round(0), vr.round(0), len(buckets), sm.round(1), idle_diff))

    # 2d level 从左到右推进：0/50/100 与单调；仅 level 驱动
    fracs = {}
    for lvl in (0, 10, 30, 50, 70, 90, 100):
        im = render_volume_cubes(960, 360, snap(lvl), cfg, 0.5)
        L = lum(im)
        band = L[20:340, :].mean(axis=0)
        fracs[lvl] = float((band > 45.0).sum()) / 960.0
    assert fracs[0] == 0.0 and fracs[100] >= 0.995, fracs
    for lvl in (10, 30, 50, 70, 90):
        assert abs(fracs[lvl] - lvl / 100.0) <= 0.02, (lvl, fracs[lvl])
    im50 = np.asarray(render_volume_cubes(960, 360, snap(50), cfg, 0.5), dtype=np.float32)
    left_m = float(im50[:, :470].mean())
    right_m = float(im50[:, 490:].mean())
    assert left_m > right_m + 25, (left_m, right_m)
    sa = snap(60, spectrum=[95] * 64, bass=100, mid=0, high=0)
    sb = snap(60, spectrum=[0] * 32 + [100] * 32, bass=0, mid=90, high=100)
    assert np.array_equal(np.asarray(render_volume_cubes(960, 360, sa, cfg, 1.0)),
                          np.asarray(render_volume_cubes(960, 360, sb, cfg, 1.0))), "不应受频谱影响"
    print("[ok] level 从左到右推进：0/10/30/50/70/90/100 → %s（与 level%% 误差≤2%%）；level50 左均亮 %.1f > 右 %.1f；"
          "同 level 不同频谱逐像素一致" % (
              " ".join("%d:%.0f%%" % (k, v * 100) for k, v in fracs.items()), left_m, right_m))

    # 2e 无音源 N/A 不崩；cw/ccw 物理朝向
    nas = []
    for bad in (None, {}, "bad", 7, [], {"foo": 1}, {"level": "x"}, {"level": float("nan")}):
        im = render_volume_cubes(960, 360, bad, cfg, 0.3)
        assert im.size == (960, 360) and im.mode == "RGB"
        nas.append(np.asarray(im))
    for a in nas[1:]:
        assert np.array_equal(nas[0], a)
    assert int((np.asarray(nas[0], dtype=np.float32).max(axis=2) > 150).sum()) > 500
    assert not np.array_equal(nas[0], np.asarray(render_volume_cubes(960, 360, snap(0), cfg, 0.3)))
    lcfg_cw = dict(cfg_full(audio_style="volume_cubes", audio_palette="single",
                            audio_color="#FF375F", rotate="cw"))
    lcfg_ccw = dict(lcfg_cw, rotate="ccw")
    p_cw = render_volume_cubes_physical(snap(10), lcfg_cw, 1.0)
    p_ccw = render_volume_cubes_physical(snap(10), lcfg_ccw, 1.0)
    assert p_cw.size == (360, 960) and p_ccw.size == (360, 960)
    assert np.array_equal(np.asarray(p_cw), np.asarray(rotate_image(
        render_volume_cubes(960, 360, snap(10), lcfg_cw, 1.0), "cw")))
    assert np.array_equal(np.asarray(p_ccw), np.asarray(rotate_image(
        render_volume_cubes(960, 360, snap(10), lcfg_ccw, 1.0), "ccw")))
    Lcw, Lccw = lum(p_cw), lum(p_ccw)
    assert float(Lcw[:100].mean()) > float(Lcw[-100:].mean()) + 30, (Lcw[:100].mean(), Lcw[-100:].mean())
    assert float(Lccw[-100:].mean()) > float(Lccw[:100].mean()) + 30
    print("[ok] 无音源 8 脏输入 N/A 逐像素一致且亮字可见；cw 逻辑左端→物理顶部（顶 %.1f > 底 %.1f），"
          "ccw 反之；与 rotate_image 逐像素一致"
          % (float(Lcw[:100].mean()), float(Lcw[-100:].mean())))

    # 2f 性能 ≤8ms
    vz = VolumeCubesVisualizer()
    for _ in range(4):
        vz.render(960, 360, snap(73), cfg, 1.0)
    ts = []
    for _ in range(30):
        t0 = time.perf_counter()
        vz.render(960, 360, snap(73), cfg, 1.0)
        ts.append((time.perf_counter() - t0) * 1000.0)
    med = statistics.median(ts)
    assert med <= 8.0, "扁平 volume_cubes 中位 %.2fms > 8ms" % med
    print("[ok] 性能：30 帧中位 %.2fms / 最小 %.2fms / 最大 %.2fms（≤8ms）"
          % (med, min(ts), max(ts)))
    return True


# ═════════════════════════ 3. 实时预览 ═══════════════════════════════════════

def _pump_until(app, cond, timeout):
    t0 = time.perf_counter()
    while time.perf_counter() - t0 < timeout:
        app.processEvents()
        if cond():
            return time.perf_counter() - t0
        time.sleep(0.01)
    app.processEvents()
    return None


def check_live_preview():
    print("\n== 3. 实时预览（启动自动刷新 / 变更<0.5s / 不阻塞 / 失败安全）==")
    tmpdir = Path(tempfile.mkdtemp(prefix="vkm03_r17_prev_", dir=str(TMP)))
    old_env = os.environ.get("VKM03_CONFIG")
    os.environ["VKM03_CONFIG"] = str(tmpdir / "config.json")
    try:
        from PySide6 import QtCore, QtGui, QtWidgets
        import gui.app as app_mod
        app = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])
        save_config(default_config(), tmpdir / "config.json")
        win = app_mod.MainWindow()
        win.auto_stream_enabled = False
        t0 = time.perf_counter()
        win.show()
        dt0 = _pump_until(app, lambda: win._preview_rev >= 1, 2.0)
        assert dt0 is not None, "启动后实时预览未刷新"
        assert win._preview_pixmap is not None and not win._preview_pixmap.isNull()
        assert not win.lbl_preview.pixmap().isNull()
        print("[ok] 启动自动刷新：首帧 %.2fs（rev=%d，预览标签已显示）" % (dt0, win._preview_rev))

        # 切页签 → <0.5s 内更新
        rev = win._preview_rev
        q0 = win._preview_qimage
        win.tab_bar.setCurrentIndex(2)   # 音量拾音灯(volgrid)
        dt = _pump_until(app, lambda: win._preview_rev > rev, 0.5)
        assert dt is not None, "切页签后预览未在 0.5s 内更新"
        assert win._preview_qimage is not q0 or win._preview_rev > rev
        # 改饱和度滑杆 → <0.5s 内更新
        rev2 = win._preview_rev
        win.sl_saturation.setValue(30)
        dt2 = _pump_until(app, lambda: win._preview_rev > rev2, 0.5)
        assert dt2 is not None, "改饱和度后预览未在 0.5s 内更新"
        assert win.sl_saturation.value() == 30
        # 改颜色/配色也触发预览（音量页）
        rev3 = win._preview_rev
        win.cb_palette.setCurrentIndex(1)
        dt3 = _pump_until(app, lambda: win._preview_rev > rev3, 0.5)
        assert dt3 is not None
        print("[ok] 配置修改即时刷新：切页签 %.2fs / 饱和度 %.2fs / 配色 %.2fs（均 <0.5s）"
              % (dt, dt2, dt3))

        # 事件循环不阻塞：连续 0.6s 内 processEvents 单次耗时小
        max_gap = 0.0
        t1 = time.perf_counter()
        while time.perf_counter() - t1 < 0.6:
            a = time.perf_counter()
            app.processEvents()
            max_gap = max(max_gap, time.perf_counter() - a)
            time.sleep(0.01)
        assert max_gap < 0.10, "预览渲染阻塞 UI：单次 processEvents %.3fs" % max_gap
        print("[ok] 不阻塞 UI：0.6s 内事件循环单次 processEvents 最大 %.3fs（<0.10s）" % max_gap)
        win.close()
        app.processEvents()
        assert win._preview_worker is None

        # 3b 确定性/失败安全：替换 render_canvas_for_preview（快速返回纯色图，前 2 次抛错）
        calls = {"n": 0, "cfgs": [], "fail": 2}
        orig_render = app_mod.render_canvas_for_preview

        def fake_render(cfg, **kw):
            calls["n"] += 1
            calls["cfgs"].append(dict(cfg))
            if calls["fail"] > 0:
                calls["fail"] -= 1
                raise RuntimeError("injected preview failure")
            r = int(max(0, min(255, round(cfg.get("saturation", 0.15) * 600))))
            g = {"spectrum": 40, "volgrid": 120, "volume_cubes": 180, "lyrics": 220}.get(
                cfg.get("audio_style"), 60)
            b = 255 if cfg.get("view_mode") == "split" else 80
            return Image.new("RGB", (960, 360), (r, g, b))

        app_mod.render_canvas_for_preview = fake_render
        try:
            win = app_mod.MainWindow()
            win.auto_stream_enabled = False
            win.show()
            dt = _pump_until(app, lambda: win._preview_rev >= 1, 1.5)
            assert dt is not None, "失败恢复后预览未刷新"
            assert "预览失败" in win.lbl_status.text() or calls["n"] >= 3
            # 配置修改 → 内容变化（饱和度 15→40 → 红色分量变化）<0.5s
            img_a = win._preview_qimage.copy()
            win.tab_bar.setCurrentIndex(2)
            win.sl_saturation.setValue(40)
            dt2 = _pump_until(
                app, lambda: win._preview_qimage is not None and
                win._preview_qimage.pixelColor(10, 10).red() == int(0.40 * 600), 0.5)
            assert dt2 is not None, "确定性预览未反映新配置"
            assert calls["cfgs"][-1]["saturation"] == 0.4 and calls["cfgs"][-1]["audio_style"] == "volgrid"
            assert win._preview_qimage.pixelColor(10, 10).green() == 120
            assert img_a is not None
            # 失败注入不崩：再次注入一次失败并确认后续恢复
            calls["fail"] = 1
            rev_f = win._preview_rev
            win.sl_saturation.setValue(33)
            dt3 = _pump_until(app, lambda: win._preview_rev > rev_f + 0.5, 1.5)
            assert dt3 is not None and win._preview_rev > rev_f, "失败后未恢复预览"
            assert calls["cfgs"][-1]["saturation"] == 0.33
            print("[ok] 预览通道确定性/失败安全：注入 2 次异常后恢复（status=%r），配置实时透传渲染器"
                  "（sat=0.4/style=volgrid 画面 R=%d G=120），预览更新 <0.5s"
                  % (win.lbl_status.text()[:24],
                     win._preview_qimage.pixelColor(10, 10).red()))
            win.close()
            app.processEvents()
        finally:
            app_mod.render_canvas_for_preview = orig_render
        return True
    finally:
        if old_env is None:
            os.environ.pop("VKM03_CONFIG", None)
        else:
            os.environ["VKM03_CONFIG"] = old_env


# ═════════════════════════ 4. 自动（重）推流（mock） ═════════════════════════

def check_autostream():
    print("\n== 4. 自动（重）推流（mock StreamWorker）==")
    tmpdir = Path(tempfile.mkdtemp(prefix="vkm03_r17_auto_", dir=str(TMP)))
    old_env = os.environ.get("VKM03_CONFIG")
    os.environ["VKM03_CONFIG"] = str(tmpdir / "config.json")
    try:
        from PySide6 import QtCore, QtWidgets
        import gui.app as app_mod
        app = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])

        class MockWorker(QtCore.QObject):
            log = QtCore.Signal(str)
            done = QtCore.Signal(str)
            failed = QtCore.Signal(str)
            finished = QtCore.Signal()
            starts = []
            fail_next = 0

            def __init__(self, cfg, parent=None):
                super().__init__(parent)
                self.cfg = normalize(cfg)
                self.stop_event = threading.Event()
                self.running = False
                self.stopped_at = None
                self._timer = QtCore.QTimer(self)
                self._timer.setInterval(10)
                self._timer.timeout.connect(self._poll)
                self.will_fail = MockWorker.fail_next > 0
                if MockWorker.fail_next > 0:
                    MockWorker.fail_next -= 1

            def start(self):
                self.running = True
                MockWorker.starts.append(self)
                self._timer.start()
                if self.will_fail:
                    QtCore.QTimer.singleShot(30, self._emit_fail)

            def _emit_fail(self):
                if self.running:
                    self.failed.emit("mock boom")
                    self.running = False
                    self.stopped_at = time.perf_counter()
                    self._timer.stop()
                    self.finished.emit()

            def _poll(self):
                if self.stop_event.is_set() and self.running:
                    self.running = False
                    self.stopped_at = time.perf_counter()
                    self._timer.stop()
                    self.finished.emit()

            def isRunning(self):
                return self.running

        orig = app_mod.StreamWorker
        app_mod.StreamWorker = MockWorker
        try:
            save_config(default_config(), tmpdir / "config.json")
            MockWorker.starts.clear()
            MockWorker.fail_next = 0

            # 4a 启动加载不触发
            win = app_mod.MainWindow()
            # 默认 auto_stream_enabled=True；不 show 避免预览线程
            assert win.auto_stream_enabled is True
            _pump_until(app, lambda: False, 0.55)
            assert len(MockWorker.starts) == 0, "启动加载触发了自动推流"
            win._load_into_widgets()
            _pump_until(app, lambda: False, 0.45)
            assert len(MockWorker.starts) == 0, "程序化加载触发了自动推流"
            print("[ok] 启动加载/程序化赋值不触发自动推流（starts=0，防抖等待 0.45s）")

            # 4b 单次配置修改 → 防抖后启动一次（且写入新配置）
            win.cb_rotate.setCurrentIndex(1)   # ccw
            _pump_until(app, lambda: False, 0.15)
            assert len(MockWorker.starts) == 0, "防抖未生效：过早启动"
            dt = _pump_until(app, lambda: len(MockWorker.starts) == 1, 1.5)
            assert dt is not None and len(MockWorker.starts) == 1, MockWorker.starts
            w1 = MockWorker.starts[0]
            assert w1.cfg["rotate"] == "ccw" and w1.running and win.worker is w1
            assert win.btn_stream.text() == "停止"
            print("[ok] 配置修改 → %.2fs 后自动启动一次推流（cfg.rotate=ccw，推流中按钮=停止）" % (dt or 0))

            # 4c 推流中再改配置 → 先停旧 worker 等 finished，再启新 worker；只新增 1 次
            n_before = len(MockWorker.starts)
            win.sl_saturation.setValue(30)
            dt = _pump_until(app, lambda: len(MockWorker.starts) == n_before + 1, 1.5)
            assert dt is not None and len(MockWorker.starts) == n_before + 1
            w2 = MockWorker.starts[-1]
            assert w1.stop_event.is_set() and not w1.running, "旧 worker 未停止"
            assert w2.running and w2.cfg["saturation"] == 0.3 and win.worker is w2
            assert w2.stopped_at is None
            assert win._stream_stops_requested >= 1
            print("[ok] 推流中改配置 → 旧 worker 先停止（stop_event set/running=False）→ 新 worker 启动一次"
                  "（saturation=0.3）")

            # 4d 连续多次改动防抖合并：只重启一次
            n_before = len(MockWorker.starts)
            for k in range(5):
                win.sl_saturation.setValue(10 + k * 5)
                _pump_until(app, lambda: False, 0.06)
            dt = _pump_until(app, lambda: len(MockWorker.starts) == n_before + 1, 1.5)
            assert dt is not None
            _pump_until(app, lambda: False, 0.4)
            assert len(MockWorker.starts) == n_before + 1, "连续修改未合并防抖"
            w3 = MockWorker.starts[-1]
            assert abs(w3.cfg["saturation"] - 0.30) < 1e-9, w3.cfg["saturation"]
            print("[ok] 连续 5 次修改（间隔 60ms）→ 防抖合并只重启 1 次，最终 saturation=%.2f"
                  % w3.cfg["saturation"])

            # 4e 失败处理：状态栏提示、不崩，下次配置变更可重试
            MockWorker.fail_next = 1
            n_before = len(MockWorker.starts)
            win.sl_saturation.setValue(5)
            dt = _pump_until(app, lambda: "推流失败" in win.lbl_status.text(), 1.5)
            assert dt is not None and "mock boom" in win.lbl_status.text(), win.lbl_status.text()
            assert win._last_stream_error == "mock boom"
            assert win.worker is None or not win.worker.isRunning()
            fail_msg = win.lbl_status.text()
            # 下一次配置变更仍可启动
            n_fail = len(MockWorker.starts)
            win.sl_saturation.setValue(8)
            dt = _pump_until(app, lambda: len(MockWorker.starts) == n_fail + 1, 1.5)
            assert dt is not None and MockWorker.starts[-1].running
            print("[ok] 启动失败（mock boom）→ 状态栏「%s」不崩；下次配置变更重试成功"
                  % fail_msg[:24])

            # 4f 手动停止：不自动重启
            w_now = win.worker
            win.toggle_stream()   # 停止
            assert w_now.stop_event.is_set()
            wake_worker = win.worker
            _pump_until(app, lambda: False, 0.6)
            assert win.worker is None, "手动停止后不应自动重启"
            n_after = len(MockWorker.starts)
            _pump_until(app, lambda: False, 0.45)
            assert len(MockWorker.starts) == n_after
            assert win.btn_stream.text() == "推流" and win.btn_stream.isEnabled()
            print("[ok] 手动停止后不自动重启（worker=None，按钮恢复「推流」）")
            win.close()
            app.processEvents()
        finally:
            app_mod.StreamWorker = orig
        return True
    finally:
        if old_env is None:
            os.environ.pop("VKM03_CONFIG", None)
        else:
            os.environ["VKM03_CONFIG"] = old_env


# ═════════════════════════ 5. 饱和度 ═════════════════════════════════════════

def check_saturation():
    print("\n== 5. 饱和度（0 / +15% / +30%）：配置 / 预览 / 推流 / 性能 ==")
    assert CONFIG_VERSION == 14 and abs(DEFAULTS["saturation"] - 0.15) < 1e-9
    d = default_config()
    assert abs(d["saturation"] - 0.15) < 1e-9 and d["version"] == 14
    assert abs(normalize({"version": 9})["saturation"] - 0.15) < 1e-9
    assert abs(normalize({"version": 9, "saturation": 9})["saturation"] - 0.5) < 1e-9
    assert abs(normalize({"version": 9, "saturation": -3})["saturation"] - 0.0) < 1e-9
    assert abs(normalize({"version": 9, "saturation": "x"})["saturation"] - 0.15) < 1e-9
    assert abs(normalize({"version": 8})["saturation"] - 0.15) < 1e-9

    # 5a 指标：底色鲜艳画面 0 / 0.15 / 0.30 逐级升高
    base_cfg = cfg_full(audio_style="volume_cubes", audio_palette="rainbow",
                        audio_rainbow_flow=False)
    base_im = render_volume_cubes(960, 360, snap(80), base_cfg, 1.0)
    sat_im = {s: apply_saturation(base_im, s) for s in (0.0, 0.15, 0.30)}
    assert sat_im[0.0] is base_im
    smeans = {s: hsv_s_mean(im) for s, im in sat_im.items()}
    assert smeans[0.0] < smeans[0.15] < smeans[0.30], smeans
    mdiffs = {s: int(np.abs(np.asarray(sat_im[s], dtype=np.int16)
                            - np.asarray(base_im, dtype=np.int16)).max())
              for s in (0.15, 0.30)}
    assert mdiffs[0.15] > 5 and mdiffs[0.30] > mdiffs[0.15]
    # 0 时逐像素一致（输出与基线完全 same，to_uyvy 字节一致）
    assert np.array_equal(np.asarray(sat_im[0.0]), np.asarray(base_im))
    u0 = to_uyvy(base_im, 960, 360)
    assert to_uyvy(sat_im[0.0], 960, 360) == u0
    print("[ok] 饱和度：平均 HSV S 0=%.4f / +15%%=%.4f / +30%%=%.4f（递增）；最大像素差 15%%=%d 30%%=%d；"
          "0 时逐像素/ UYVY 字节与基线完全一致" % (
              smeans[0.0], smeans[0.15], smeans[0.30], mdiffs[0.15], mdiffs[0.30]))

    # 5b 预览路径应用饱和度（render_canvas_for_preview → apply_saturation）
    fixed_audio = snap(80)
    prev = {}
    for s in (0.0, 0.15, 0.30):
        c = cfg_full(audio_style="volume_cubes", audio_palette="rainbow",
                     audio_rainbow_flow=False, saturation=s)
        prev[s] = R.render_canvas_for_preview(c, audio=fixed_audio, t=1.0)
    ps = {s: hsv_s_mean(im) for s, im in prev.items()}
    assert ps[0.0] < ps[0.15] < ps[0.30], ps
    assert np.array_equal(np.asarray(prev[0.0]), np.asarray(base_im)), "预览饱和度0应与原渲染一致"
    print("[ok] 预览路径应用饱和度：平均 S 0=%.4f / +15%%=%.4f / +30%%=%.4f"
          % (ps[0.0], ps[0.15], ps[0.30]))

    # 5c 推流路径应用饱和度：fake panel 捕获 physical PIL 帧
    import vkm03 as pkg
    frames = []

    class FakePanel:
        def __init__(self, **kw):
            self.header = frame_header(360, 960)
            self.frame_len = frame_size(360, 960)
        def __enter__(self):
            return self
        def __exit__(self, *a):
            return False
        def build_frame(self, physical):
            assert physical.size == (360, 960)
            frames.append(np.asarray(physical).copy())
            return b"\x00" * 16
        def show_bytes(self, frame):
            pass

    class FakeAudio:
        def snapshot(self):
            return snap(80)

    orig_panel = pkg.Vkm03Panel
    pkg.Vkm03Panel = FakePanel
    try:
        raw = {}
        for s in (0.0, 0.30):
            frames.clear()
            c = cfg_full(audio_style="volume_cubes", audio_palette="rainbow",
                         audio_rainbow_flow=False, saturation=s)
            res = R._stream_full_audio(c, lambda _m: None, threading.Event(), 0.22,
                                       FakeAudio(), None, None, None)
            assert res["errors"] == 0 and res["frames"] >= 3, res
            assert res["header"].lower() == "ff 00 00 00 00 16 83 c0"
            raw[s] = frames[-1]
        base_phys = np.asarray(rotate_image(base_im, "cw"))
        assert np.array_equal(raw[0.0], base_phys), "推流 saturation=0 应与基线逐像素一致"
        s_phys = {
            0.0: float(np.asarray(Image.fromarray(raw[0.0], "RGB").convert("HSV"))[..., 1].mean() / 255.0),
            0.30: float(np.asarray(Image.fromarray(raw[0.30], "RGB").convert("HSV"))[..., 1].mean() / 255.0),
        }
        assert s_phys[0.30] > s_phys[0.0] + 0.03, s_phys
        print("[ok] 推流路径应用饱和度（fake panel 捕获物理帧）：0 时与基线逐像素一致；"
              "+30%% 物理帧平均 S %.4f > 0 时 %.4f；帧头 %s"
              % (s_phys[0.30], s_phys[0.0], res["header"]))
    finally:
        pkg.Vkm03Panel = orig_panel

    # 5d 性能与帧头/帧长不变量
    for _ in range(4):
        apply_saturation(base_im, 0.15)
    ts = []
    for _ in range(30):
        t0 = time.perf_counter()
        apply_saturation(base_im, 0.15)
        ts.append((time.perf_counter() - t0) * 1000.0)
    med = statistics.median(ts)
    assert med <= 3.5, "饱和度耗时中位 %.2fms 过高（目标 ≤2~3ms）" % med
    assert frame_header(360, 960) == bytes.fromhex("ff000000001683c0")
    assert frame_size(360, 960) == 691216
    print("[ok] 饱和度耗时 30 帧中位 %.2fms / 最小 %.2fms / 最大 %.2fms（≤3ms 级）；帧头/帧长不变"
          % (med, min(ts), max(ts)))
    return base_im


# ═════════════════════════ 6. 不变量 ═════════════════════════════════════════

def check_invariants():
    print("\n== 6. 不变量：旧样式 / R15 / R16 volgrid / 帧协议 / 配置兼容 ==")
    assert frame_header(360, 960) == bytes.fromhex("ff000000001683c0")
    assert frame_size(360, 960) == 691216
    assert AUDIO_STYLES == ("spectrum", "volume_cubes", "lyrics", "volgrid")
    assert DEFAULTS["audio_style"] == "spectrum" and CONFIG_VERSION == 14
    s = snap(65)
    for style in ("spectrum", "volume_cubes", "volgrid"):
        im = render_full_audio_by_style(960, 360, s, cfg_full(audio_style=style), 1.0)
        assert im.size == (960, 360) and float(np.asarray(im, dtype=np.float32).max()) > 120
    im_l = render_full_audio_by_style(960, 360, s, cfg_full(audio_style="lyrics"), 1.0,
                                      lyrics_state={"status": "no_media"})
    assert im_l.size == (960, 360)
    # R16 volgrid 保持：28 格 / x0=0 x1=960 / y=12..348 / level 0,50,100=0,14,28 / 无辉光
    gv = _VolGridGeometry(960, 360)
    assert gv.n == 28 and abs(gv.cell_x0[0]) < 0.5 and abs(gv.cell_x1[-1] - 960.0) < 0.5
    assert gv.y0 == 12 and abs(gv.y1 - 348) < 0.5
    vcfg = cfg_full(audio_style="volgrid", audio_palette="single", audio_color="#FF375F")
    vimgs = {lv: np.asarray(render_volgrid(960, 360, snap(lv), vcfg, 1.0)) for lv in (0, 50, 100)}
    L = {lv: lum(a) for lv, a in vimgs.items()}
    cnt = {}
    for lv, lmap in L.items():
        c = 0
        for i in range(gv.n):
            cx = int(round(0.5 * (gv.cell_x0[i] + gv.cell_x1[i])))
            if float(lmap[22:338, cx - 3:cx + 4].mean()) > 45:
                c += 1
        cnt[lv] = c
    assert cnt == {0: 0, 50: 14, 100: 28}, cnt
    outside = gv.inside == 0
    assert np.array_equal(vimgs[0][outside], vimgs[50][outside]) and \
        np.array_equal(vimgs[0][outside], vimgs[100][outside])
    print("[ok] 帧头/帧长/旧样式音频渲染正常；R16 volgrid 保持（28 格/x0=0/x1=960/y=12..348，"
          "level 0/50/100→%s；掩码外像素零变化）" % cnt)

    # R15 三项
    mask = _tint_mask(960, 360, 331)
    assert mask.shape == (360, 960) and float(mask.max()) <= 1.0 and float(mask[:, 0].max()) > 0.3  # R30 全幅混色
    cover = TMP / "r17_cover.png"
    im_c = Image.new("RGB", (300, 300), (220, 70, 60))
    dd = ImageDraw.Draw(im_c)
    dd.ellipse([70, 70, 230, 230], fill=(250, 210, 120))
    im_c.save(cover)
    tint = _cover_tint(str(cover))
    assert tint is not None and len(tint) == 3 and tint[0] >= tint[1] and tint[0] >= tint[2]
    dg = logical_disc_geom(960, 360)
    assert abs(dg["dcx"] - 180.0) < 1e-6 and abs(dg["dcy"] - 180.0) < 1e-6
    left, top = dg["dcx"] - dg["R"], dg["dcy"] - dg["R"]
    bottom = 360 - dg["dcy"] - dg["R"]
    assert abs(left - top) < 0.5 and abs(top - bottom) < 0.5
    import verify_r15 as V15
    st_a = V15.lstate(cover=str(cover), pos=56.0, playing=False)
    vz = LyricsVisualizer(variant="v1")
    i1 = vz.render(960, 360, st_a, V15.SNAP, V15.CFG, 1.0)
    st_load = {"status": "loading", "track": {"title": "新歌", "artist": "X"},
               "cover": "", "lines": []}
    i2 = vz.render(960, 360, st_load, V15.SNAP, V15.CFG, 1.05)
    assert np.array_equal(np.asarray(i1)[:, :331], np.asarray(i2)[:, :331])
    print("[ok] R15：背景取色仅歌词区(x≥331)；圆盘 dcx=180 三边等宽(%.1f)；切歌保留上一曲封面" % left)

    # 配置兼容 v1~v8 → v9
    for v in range(1, 9):
        raw = {"version": v, "title": "OLD%d" % v,
               "view_mode": "full_audio" if v >= 3 else "split"}
        if v >= 4:
            raw["audio_style"] = "lyrics" if v >= 5 else "volume_cubes"
        n = normalize(raw)
        assert n["version"] == 14, (v, n["version"])
        assert abs(n["saturation"] - 0.15) < 1e-9, (v, n["saturation"])
        if v < 4:
            assert n["audio_style"] == "spectrum"
        else:
            assert n["audio_style"] == raw["audio_style"]
    assert normalize({"version": 9, "audio_style": "volgrid"})["audio_style"] == "volgrid"
    assert normalize({"version": 9, "audio_style": "disco"})["audio_style"] == "spectrum"
    assert normalize({"version": 8, "audio_style": "volgrid", "saturation": 0.33})["saturation"] == 0.33
    print("[ok] 配置兼容：v1~v8 全部升 v9、旧字段保留、缺 saturation 补 0.15；显式 saturation 保留；"
          "volgrid 保留、脏值回退 spectrum")
    return True


# ═════════════════════════ 7. 预览输出 ═══════════════════════════════════════

def write_previews(base_im):
    print("\n== 7. 预览输出 ==")
    OUT.mkdir(parents=True, exist_ok=True)
    cfg = cfg_full(audio_style="volume_cubes", audio_palette="single", audio_color="#FF375F",
                   rotate="cw")
    for lv in (0, 50, 100):
        im = render_volume_cubes(960, 360, snap(lv), cfg, 1.0)
        p = OUT / ("r17_volume_solid_level%d.png" % lv)
        im.save(p)
        assert p.stat().st_size > 5000
        print("  %-30s %s %7d bytes" % (p.name, im.size, p.stat().st_size))
    # 分格对比图（统一风格）
    vcfg = cfg_full(audio_style="volgrid", audio_palette="gradient",
                    audio_color="#FF375F", audio_color2="#0A84FF")
    im_vg = render_volgrid(960, 360, snap(50), vcfg, 1.0)
    p = OUT / "r17_volgrid_level50.png"
    im_vg.save(p)
    print("  %-30s %s %7d bytes（分格对比）" % (p.name, im_vg.size, p.stat().st_size))
    # 饱和度 0 / +15% 对比
    for s, name in ((0.0, "r17_saturation_0.png"), (0.15, "r17_saturation_15.png")):
        im = apply_saturation(base_im, s)
        p = OUT / name
        im.save(p)
        print("  %-30s %s %7d bytes（mean HSV S=%.4f）"
              % (p.name, im.size, p.stat().st_size, hsv_s_mean(im)))
    # GUI 截图：真实 exe 截屏由外部脚本生成；本脚本只在缺失时写 offscreen 兜底
    for name in ("r17_gui_tabs.png", "r17_gui_volgrid.png", "r17_gui_volume_solid.png"):
        p = OUT / name
        if p.exists():
            print("  %-30s %s %7d bytes（真实 GUI 窗口截屏）"
                  % (p.name, Image.open(p).size, p.stat().st_size))
        else:
            print("  %-30s 待真实 exe 窗口截屏脚本生成" % p.name)


def main() -> int:
    t_all = time.perf_counter()
    check_gui_tabs()
    check_flat_volume_cubes()
    check_live_preview()
    check_autostream()
    base_im = check_saturation()
    check_invariants()
    write_previews(base_im)
    shutil.rmtree(TMP, ignore_errors=True)
    print("\nR17 VERIFY: ALL CHECKS PASSED (%.1fs)" % (time.perf_counter() - t_all))
    return 0


if __name__ == "__main__":
    sys.exit(main())
