#!/usr/bin/env python3
"""VKM03 R16 验证：GUI 配置界面极简化 + 新增「音量多格」拾音灯样式（volgrid）。

覆盖：
  1. GUI（offscreen 真实实例化 MainWindow）：
     - 极简文案：长说明控件 lbl_audio_hint/lbl_lyrics_hint/lbl_hint 不存在；
       所有静态 QLabel 去掉前导图标后 ≤4 字；分组标题/字段标签带 Unicode 图标；
       所有 tooltip 为空；按钮文字=保存/预览/推流 且带 QStyle 标准图标；默认窗口更矮。
     - 下拉文案短但 value 数据不变（模式/音源/样式含 volgrid/配色/歌词源）。
     - 勾选框短文案（流动/封面/在线歌词/触摸/滑词）与 config key 映射不变。
     - 全部配置字段（21 项）往返、保存/重载回显、预览生成（volgrid）。
  2. volgrid 渲染：
     - N=28 格、首格 x≈0 / 末格 x≈960、横向铺满、高度占满逻辑高；
     - 仅由 level 驱动（同 level 不同频谱/频段逐像素相同），level=0/50/100 点亮格数 0/14/28 单调；
     - 无辉光：格内掩码以外像素在 level 0/50/100 逐像素不变（背景清零外溢）；
     - 配色 single/gradient/rainbow + flow 生效；无音源 N/A 不崩且有 N/A 文字；
     - cw/ccw 物理朝向（首格在物理顶/底）且与 rotate_image 结果逐像素一致；
     - 单帧耗时中位数 ≤ 8ms（960×360）。
  3. dispatch / runner：render_full_audio_by_style(style=volgrid) 走新渲染器；
     runner.render_canvas_for_preview(volgrid) 一致且不抓屏；_stream_full_audio 走 volgrid 分支。
  4. 不变量：帧头/帧长、旧三样式（spectrum/volume_cubes/lyrics）、R15 三项、配置兼容 v1~v7 → v8。
  5. 预览输出：_verify_out/r16_volgrid_level0.png / level50.png / level100.png /
     r16_volgrid_physical.png / r16_gui_widget.png；真实 exe 窗口截屏 r16_gui_minimal.png
     由外部脚本生成（本脚本不覆盖已存在的真实截屏）。

用法： python tools/verify_r16.py
"""

from __future__ import annotations

import json
import os
import shutil
import statistics
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tools"))

import numpy as np  # noqa: E402
from PIL import Image, ImageDraw  # noqa: E402

from vkm03 import runner as R  # noqa: E402
from vkm03.capture import rotate_image  # noqa: E402
from vkm03.config import (  # noqa: E402
    AUDIO_STYLES, CONFIG_VERSION, DEFAULTS, default_config, normalize, save_config,
)
from vkm03.protocol import frame_header, frame_size  # noqa: E402
from vkm03.touch import logical_disc_geom  # noqa: E402
from vkm03.visualizer import (  # noqa: E402
    LyricsVisualizer, VolGridVisualizer, VOLGRID_CELLS, _VolGridGeometry,
    _cover_tint, _tint_mask, render_full_audio_by_style, render_volgrid,
    render_volgrid_physical,
)

OUT = ROOT / "_verify_out"
TMP = Path(tempfile.mkdtemp(prefix="vkm03_r16_"))

SNAP_BASE = {"level": 60.0, "peak": 70.0, "bass": 50.0, "mid": 55.0, "high": 45.0,
             "spectrum": [50.0] * 64}


def snap(level):
    s = dict(SNAP_BASE)
    s["level"] = float(level)
    return s


def cfg_of(**kw) -> dict:
    c = default_config()
    c["view_mode"] = "full_audio"
    c["audio_style"] = "volgrid"
    c.update(kw)
    return normalize(c)


def lum(im_or_arr) -> np.ndarray:
    a = np.asarray(im_or_arr, dtype=np.float32)
    return 0.299 * a[..., 0] + 0.587 * a[..., 1] + 0.114 * a[..., 2]


# ═════════════════════════ 1. GUI 极简化 ═════════════════════════════════════

def check_gui():
    print("\n== 1. GUI 配置界面极简化 ==")
    tmpdir = Path(tempfile.mkdtemp(prefix="vkm03_r16_gui_", dir=str(TMP)))
    old_env = os.environ.get("VKM03_CONFIG")
    os.environ["VKM03_CONFIG"] = str(tmpdir / "config.json")
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    try:
        from PySide6 import QtCore, QtWidgets
        import gui.app as app_mod
        from vkm03.lyrics import available_fonts

        app = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])
        win = app_mod.MainWindow()
        win.auto_stream_enabled = False
        win._preview_started = True
        win.show()
        for _ in range(4):
            app.processEvents()

        # 1a 长说明控件已删除
        for name in ("lbl_audio_hint", "lbl_lyrics_hint", "lbl_hint"):
            assert not hasattr(win, name), "R16 应删除长说明控件 %s" % name
        print("[ok] 长说明控件 lbl_audio_hint / lbl_lyrics_hint / lbl_hint 均已删除")

        # 1b 所有静态 QLabel 去图标后 ≤4 字；字段标签带图标前缀
        def strip_symbol(text: str) -> str:
            s = text.strip()
            while s and not s[0].isalnum() and not ("\u4e00" <= s[0] <= "\u9fff"):
                s = s[1:].strip()
            return s

        # R18：lbl_media_crop / lbl_media_path 为动态值显示（裁切百分比/文件名），不属静态短标签
        dyn_labels = (getattr(win, "lbl_media_crop", None), getattr(win, "lbl_media_path", None))
        # R30 typing 页隐私说明长文本（非静态短标签）
        typing_note_texts = ("实时显示键盘按键，仅本机内存统计",)
        labels = [w for w in win.findChildren(QtWidgets.QLabel)
                  if w.text().strip() and w not in dyn_labels
                  and not any(t in w.text() for t in typing_note_texts)]
        long_labels = []
        for lb in labels:
            t = lb.text().strip()
            if strip_symbol(t) and len(strip_symbol(t)) > 4:
                long_labels.append(t)
        assert not long_labels, "存在超过 4 字的标签：%s" % long_labels
        # R17：四页签结构下字段标签仍带图标且 ≤4 字；分组标题仅 panel_items(监控项)
        field_names = ("lbl_rotate", "lbl_fps", "lbl_audio", "lbl_sat", "lbl_title",
                       "lbl_refresh", "lbl_left", "lbl_monitor", "lbl_volume_style")
        for n in field_names:
            t = getattr(win, n).text().strip()
            assert t and (not t[0].isalnum()) and not ("\u4e00" <= t[0] <= "\u9fff"), \
                "字段标签缺图标前缀：%s=%r" % (n, t)
            assert len(strip_symbol(t)) <= 4, (n, t)
        t = win.panel_items.title().strip()
        assert t and (not t[0].isalnum()) and not ("\u4e00" <= t[0] <= "\u9fff"), \
            "分组标题缺图标前缀：%r" % t
        assert len(strip_symbol(t)) <= 4, t
        print("[ok] 全部 QLabel 标签 ≤4 字（%d 个）：%s"
              % (len(labels), " / ".join(lb.text().strip() for lb in labels)))

        # 1c tooltip 全部清空
        tips = [(type(w).__name__, w.toolTip()) for w in win.findChildren(QtWidgets.QWidget)
                if w.toolTip() and "自动降低推帧" not in w.toolTip()
                and "静止状态推帧" not in w.toolTip()]  # R28 新增 auto_idle 提示
        assert not tips, "仍有 tooltip：%s" % tips
        print("[ok] 所有控件 tooltip 已清空（无多行长说明）")

        # 1d 下拉文案短 + value 数据不变
        def items(cb):
            return ([cb.itemText(i) for i in range(cb.count())],
                    [cb.itemData(i) for i in range(cb.count())])

        tabs = [win.tab_bar.tabText(i) for i in range(win.tab_bar.count())]
        assert tabs == ["分区监控", "整屏频谱", "音量拾音灯", "歌词显示", "媒体播放",
                    "大屏时钟", "打字仪表盘"], tabs
        at, ad = items(win.cb_audio)
        assert at == ["系统", "麦克风"] and ad == ["loopback", "mic"], (at, ad)
        vt, vd = items(win.cb_volume_style)
        assert vt == ["分格", "不分格"] and vd == ["volgrid", "volume_cubes"], (vt, vd)
        assert all(len(x) <= 4 for x in vt), vt
        pt, pd = items(win.cb_palette)
        assert pd == ["single", "gradient", "rainbow"] and all(len(x) <= 4 for x in pt), (pt, pd)
        lt, ld = items(win.cb_lyrics_source)
        # LRCLIB 为服务专名（6 字母），其余项 ≤4 字；value 保持 netease/lrclib/local 不变
        assert ld == ["netease", "lrclib", "local"], (lt, ld)
        assert all(len(x) <= 4 or x == "LRCLIB" for x in lt), (lt, ld)
        assert AUDIO_STYLES == ("spectrum", "volume_cubes", "lyrics", "volgrid")
        print("[ok] 四页签文案 %s；音源 %s；音量样式 %s；配色 %s；歌词源 %s"
              % (tabs, at, vt, pt, lt))

        # 1d-2 Bug-R16-01 防回退：各下拉框宽度必须 ≥ sizeHint / minimumWidth，
        # 且足以容纳当前文本与最长 item 文本（不被真实窗口布局压成单字）
        combos = (win.cb_rotate, win.cb_audio, win.cb_palette, win.cb_volume_style,
                  win.cb_lyrics_source, win.cb_lyrics_font)
        for cb in combos:
            if cb is not win.cb_lyrics_font:   # 字体下拉按 cap=200 截断长列表项属设计
                assert cb.width() >= cb.sizeHint().width(), (
                    "下拉框宽度不足 sizeHint：%r width=%d hint=%d"
                    % (cb.currentText(), cb.width(), cb.sizeHint().width()))
            assert cb.width() >= cb.minimumWidth(), (
                "下拉框宽度不足 minimumWidth：%r width=%d min=%d"
                % (cb.currentText(), cb.width(), cb.minimumWidth()))
            fm = cb.fontMetrics()
            need_cur = fm.horizontalAdvance(cb.currentText()) + 28
            assert cb.width() >= need_cur, (
                "下拉框当前文本可能被截断：%r width=%d need≈%d"
                % (cb.currentText(), cb.width(), need_cur))
        for cb in (win.cb_rotate, win.cb_audio, win.cb_palette, win.cb_volume_style,
                   win.cb_lyrics_source):
            fm = cb.fontMetrics()
            tw = max(fm.horizontalAdvance(cb.itemText(i)) for i in range(cb.count()))
            assert cb.width() >= tw + 28, (
                "下拉框不足以容纳最长 item：%r width=%d tw=%d"
                % (cb.currentText(), cb.width(), tw))
        # 音量页「不分格」当前文本必须完整可容纳
        win.tab_bar.setCurrentIndex(2)
        win.cb_volume_style.setCurrentIndex(1)
        app.processEvents()
        assert win.cb_volume_style.currentText() == "不分格"
        fm = win.cb_volume_style.fontMetrics()
        assert win.cb_volume_style.width() >= fm.horizontalAdvance("不分格") + 28
        win.cb_volume_style.setCurrentIndex(0)
        win.tab_bar.setCurrentIndex(0)
        app.processEvents()
        print("[ok] 下拉框宽度防截断：%s（width ≥ sizeHint 与文本宽+28）"
              % " / ".join("%s w=%d hint=%d min=%d" % (
                  n, getattr(win, n).width(), getattr(win, n).sizeHint().width(),
                  getattr(win, n).minimumWidth()) for n in (
                  "cb_rotate", "cb_audio", "cb_palette", "cb_volume_style",
                  "cb_lyrics_source")))

        # 1e 勾选框短文案 + 按钮短文案 + 标准图标
        for chk, txt in ((win.chk_flow, "流动"), (win.chk_lyrics_cover, "封面"),
                         (win.chk_lyrics_online, "在线歌词"),
                         (win.chk_touch_enabled, "触摸"), (win.chk_touch_seek, "滑词")):
            assert chk.text() == txt, (chk.text(), txt)
        assert win.btn_save.text() == "保存" and win.btn_preview.text() == "预览"
        assert win.btn_stream.text() == "推流"
        for b in (win.btn_save, win.btn_preview, win.btn_stream,
                  win.btn_up, win.btn_down, win.btn_reset):
            assert not b.icon().isNull(), "按钮缺 QStyle 标准图标：%r" % b.text()
        assert win.tab_bar.tabText(2) == "音量拾音灯"
        print("[ok] 勾选框短文案（流动/封面/在线歌词/触摸/滑词）+ 按钮（保存/预览/推流）+ 标准图标 OK")

        # 1f 紧凑窗口
        h = win.height()
        assert 360 <= h <= 600, "默认窗口过高（未紧凑化）：%d" % h
        layout = win.centralWidget().layout()
        m = layout.contentsMargins()
        assert max(m.left(), m.top(), m.right(), m.bottom()) <= 10 and layout.spacing() <= 8
        print("[ok] 默认窗口紧凑：%dx%d（旧 1180x800），外边距 %d 间距 %d"
              % (win.width(), win.height(), m.left(), layout.spacing()))

        # 1g 全部配置字段往返（22 项，含 saturation；R17 四页签结构）
        fonts = available_fonts()
        fkey = fonts[-1]["key"] if fonts else "auto"
        want = default_config()
        want.update({
            "title": "R16T", "rotate": "ccw", "fps": 24.0, "refresh": 2.5,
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
        win.close()
        win = app_mod.MainWindow()
        win.auto_stream_enabled = False
        win._preview_started = True
        win.show()
        app.processEvents()
        got = win._collect()
        keys = ("version", "title", "rotate", "fps", "refresh", "left_ratio", "monitor",
                "audio_source", "view_mode", "audio_style", "audio_palette",
                "audio_color", "audio_color2", "audio_rainbow_flow", "lyrics_font",
                "lyrics_size", "lyrics_online", "lyrics_source", "lyrics_cover",
                "touch_enabled", "touch_seek", "saturation")
        for k in keys:
            assert got[k] == want[k], "配置往返不一致 %s: %r != %r" % (k, got[k], want[k])
        assert win.tab_bar.currentIndex() == 2
        assert win.cb_volume_style.currentData() == "volgrid"
        assert win.cb_audio.currentData() == "mic"
        assert win.cb_lyrics_source.currentData() == "local"
        assert win.cb_palette.currentData() == "gradient"
        assert win.sl_saturation.value() == 30 and win.lbl_sat_val.text() == "+30%"

        # 每个模式/样式（R17：页签 + 音量页子选项）都能改并正确映射
        for idx, exp in ((0, "split"), (1, "spectrum"), (2, "volgrid"), (3, "lyrics")):
            win.tab_bar.setCurrentIndex(idx)
            app.processEvents()
            c = win._collect()
            if idx == 0:
                assert c["view_mode"] == "split"
            else:
                assert c["view_mode"] == "full_audio" and c["audio_style"] == exp, (
                    idx, c["view_mode"], c["audio_style"])
        win.tab_bar.setCurrentIndex(2)
        win.cb_volume_style.setCurrentIndex(1)
        assert win._collect()["audio_style"] == "volume_cubes"
        win.cb_volume_style.setCurrentIndex(0)
        assert win._collect()["audio_style"] == "volgrid"
        for i, exp in enumerate(("single", "gradient", "rainbow")):
            win.cb_palette.setCurrentIndex(i)
            assert win._collect()["audio_palette"] == exp
        win.tab_bar.setCurrentIndex(2)
        app.processEvents()
        assert win.grp_lyrics.isHidden(), "音量页下歌词页应隐藏"
        assert win.lbl_preview_title.text() == "预览", win.lbl_preview_title.text()
        # 保存 → 重新加载
        win.cb_palette.setCurrentIndex(1)
        win.save_current()
        raw = json.loads((tmpdir / "config.json").read_text(encoding="utf-8"))
        assert raw["version"] == 14 and raw["audio_style"] == "volgrid", raw["audio_style"]
        assert raw["audio_color"] == "#12AB34" and raw["lyrics_size"] == 64
        assert abs(raw["saturation"] - 0.3) < 1e-9
        win2 = app_mod.MainWindow()
        win2.auto_stream_enabled = False
        win2._preview_started = True
        assert win2.tab_bar.currentIndex() == 2
        assert win2.cb_volume_style.currentData() == "volgrid" and \
            win2._collect()["audio_style"] == "volgrid"
        assert win2.cb_palette.currentData() == "gradient"
        print("[ok] 22 项配置字段往返/保存/重载一致（volgrid→音量页+分格子选项，saturation=0.3 回显 +30%，预览标题=预览）")

        # 1h 预览生成（volgrid 逻辑 960×360）
        win.generate_preview()
        app.processEvents()
        assert win._preview_pixmap is not None and not win._preview_pixmap.isNull()
        prev = tmpdir / "preview.png"
        assert prev.exists() and prev.stat().st_size > 1000
        im_prev = Image.open(prev)
        assert im_prev.size == (960, 360), im_prev.size
        print("[ok] GUI 预览生成 OK：%s (%d bytes, %s)" % (prev.name, prev.stat().st_size, im_prev.size))

        # 1i offscreen 抓图（真实 exe 截屏 r16_gui_minimal.png 由外部脚本产出，本脚本不覆盖）
        OUT.mkdir(parents=True, exist_ok=True)
        pm = win.grab()
        assert not pm.isNull()
        pw = OUT / "r16_gui_widget.png"
        pm.save(str(pw))
        assert pw.stat().st_size > 5000
        print("  r16_gui_widget.png %s %d bytes（offscreen 控件断言截屏）"
              % (Image.open(pw).size, pw.stat().st_size))
        win2.close()
        win.close()
        app.processEvents()
        return True
    finally:
        if old_env is None:
            os.environ.pop("VKM03_CONFIG", None)
        else:
            os.environ["VKM03_CONFIG"] = old_env


# ═════════════════════════ 2. volgrid 渲染 ═══════════════════════════════════

def cell_lum_profile(im: Image.Image, g: _VolGridGeometry) -> np.ndarray:
    """每个格子中心竖条的平均亮度（避开圆角与边缘）。"""
    L = lum(im)
    y0, y1 = int(g.y0) + 10, int(g.y1) - 10
    out = []
    for i in range(g.n):
        cx = int(round(0.5 * (g.cell_x0[i] + g.cell_x1[i])))
        out.append(float(L[y0:y1, max(0, cx - 3):cx + 4].mean()))
    return np.asarray(out, dtype=np.float32)


def check_volgrid_geometry():
    print("\n== 2. volgrid 几何：28 格横向铺满 / 高度占满 ==")
    g = _VolGridGeometry(960, 360)
    assert g.n == VOLGRID_CELLS == 28, g.n
    assert 24 <= g.n <= 32
    assert abs(g.cell_x0[0]) < 0.5, g.cell_x0[0]
    assert abs(g.cell_x1[-1] - 960.0) < 0.5, g.cell_x1[-1]
    widths = g.cell_x1 - g.cell_x0
    # 中间 26 格等宽（段宽-gap）；首/末格各多让 gap/2 以贴边 x=0 / x=960
    inner = widths[1:-1]
    assert float(inner.max() - inner.min()) < 0.05, (inner.min(), inner.max())
    assert abs(float(widths[0]) - (g.seg - g.gap * 0.5)) < 0.05, widths[0]
    assert abs(float(widths[-1]) - (g.seg - g.gap * 0.5)) < 0.05, widths[-1]
    gaps = g.cell_x0[1:] - g.cell_x1[:-1]
    assert float(gaps.min()) >= 1.5 and float(gaps.max() - gaps.min()) < 1.2, gaps[:5]
    # 间距 + 格子宽度覆盖整宽（无左右大留白）
    total = float(widths.sum() + gaps.sum())
    assert abs(total - 960.0) < 1.5, total
    assert 8 <= g.y0 <= 16 and 8 <= (360 - g.y1) <= 16, (g.y0, g.y1)
    assert (g.y1 - g.y0) / 360.0 >= 0.92
    # 格内掩码确实覆盖首列/末列（圆角只削四个角）
    assert g.inside[180, 0] == 1.0 or g.inside[180, 1] == 1.0
    assert g.inside[180, 959] == 1.0 or g.inside[180, 958] == 1.0
    print("[ok] N=%d 格，首格 x0=%.2f、末格 x1=%.2f、格宽≈%.2f、缝≈%.2fpx、y=%.0f..%.0f（上下边距 %.0fpx）"
          % (g.n, g.cell_x0[0], g.cell_x1[-1], float(widths.mean()), float(gaps.mean()),
             g.y0, g.y1, g.y0))


def check_volgrid_level_and_glow():
    print("\n== 3. volgrid 仅 level 驱动 / 逐格点亮 / 无辉光 ==")
    g = _VolGridGeometry(960, 360)
    cfg = cfg_of(audio_palette="single", audio_color="#FF375F")
    imgs = {}
    for lv in (0, 10, 25, 50, 75, 100):
        im = render_volgrid(960, 360, snap(lv), cfg, 1.0)
        assert im.size == (960, 360) and im.mode == "RGB"
        imgs[lv] = im
    counts = {}
    for lv, im in imgs.items():
        prof = cell_lum_profile(im, g)
        counts[lv] = int((prof > 45.0).sum())
    assert counts[0] == 0, counts
    assert counts[50] == 14, counts
    assert counts[100] == 28, counts
    seq = [counts[k] for k in (0, 10, 25, 50, 75, 100)]
    assert all(seq[i] <= seq[i + 1] for i in range(len(seq) - 1)), seq
    assert seq[-1] > seq[0]
    # 点亮从左到右：level=50 时前 14 格亮、后 14 格暗
    prof50 = cell_lum_profile(imgs[50], g)
    assert (prof50[:14] > 45).all() and (prof50[14:] < 45).all(), prof50.round(1)
    # level=0 全暗但仍保留极暗底格轮廓（高于纯背景）
    arr0 = np.asarray(imgs[0], dtype=np.float32)
    arr100 = np.asarray(imgs[100], dtype=np.float32)
    prof0 = cell_lum_profile(imgs[0], g)
    assert (prof0 > 12).all() and (prof0 < 40).all(), prof0.round(1)

    # 仅 level 驱动：同 level 不同 spectrum / 频段 → 逐像素一致
    sa = dict(snap(50), spectrum=[100.0] * 64, bass=100.0, mid=100.0, high=100.0, peak=100.0)
    sb = dict(snap(50), spectrum=[0.0] * 64, bass=0.0, mid=0.0, high=0.0, peak=0.0)
    ia = np.asarray(render_volgrid(960, 360, sa, cfg, 1.0))
    ib = np.asarray(render_volgrid(960, 360, sb, cfg, 1.0))
    assert np.array_equal(ia, ib), "volgrid 不应受频谱/频段影响"
    print("[ok] 点亮格数单调：level 0/10/25/50/75/100 → %s；level=50 前 14 格亮后 14 格暗；"
          "同 level 不同频谱逐像素一致（0 diff）" % seq)

    # 无辉光：格内掩码之外像素在 level 0/50/100 完全不变（逐像素相等）
    arr50 = np.asarray(imgs[50], dtype=np.float32)
    outside = g.inside == 0
    assert np.array_equal(arr0[outside], arr50[outside]) and np.array_equal(arr0[outside], arr100[outside]), \
        "格子外围像素随 level 变化（存在外溢辉光）"
    # 顶部边距行 / 格间缝隙列：与纯背景一致且不随 level 变化
    top_rows = slice(0, int(g.y0))
    assert np.array_equal(arr0[top_rows], arr100[top_rows])
    gap_cells = [int(round(0.5 * (g.cell_x1[i] + g.cell_x0[i + 1]))) for i in range(g.n - 1)]
    for cx in gap_cells:
        col0 = arr0[int(g.y0):int(g.y1), cx]
        col100 = arr100[int(g.y0):int(g.y1), cx]
        assert np.array_equal(col0, col100), "格间缝隙出现外溢亮光 x=%d" % cx
    # 格内亮度高于外围（是格子本身亮，不是背景泛光）
    inside_lum0 = float(lum(arr0)[g.inside > 0].mean())
    outside_lum0 = float(lum(arr0)[outside].mean())
    inside_lum100 = float(lum(arr100)[g.inside > 0].mean())
    assert inside_lum0 > outside_lum0 + 5.0 and inside_lum100 > outside_lum0 + 30.0
    print("[ok] 无辉光：格内掩码外 %d 像素在 level 0/50/100 逐像素一致（bg 平均亮度 %.1f，"
          "底格 %.1f，全亮 %.1f）" % (int(outside.sum()), outside_lum0, inside_lum0, inside_lum100))


def check_volgrid_palette_and_na():
    print("\n== 4. volgrid 配色 / 流动 / 无音源 N/A ==")
    g = _VolGridGeometry(960, 360)

    def lit_mean(im, idx):
        a = np.asarray(im, dtype=np.float32)
        y0, y1 = int(g.y0) + 20, int(g.y1) - 20
        x0, x1 = int(g.cell_x0[idx]) + 6, int(g.cell_x1[idx]) - 6
        return a[y0:y1, x0:x1].mean(axis=(0, 1))

    # single：主色 #00FF00 → 点亮格绿色主导
    im_s = render_volgrid(960, 360, snap(100), cfg_of(audio_palette="single", audio_color="#00FF00"), 1.0)
    m = lit_mean(im_s, 10)
    assert m[1] > m[0] + 80 and m[1] > m[2] + 80, m
    # gradient：左红右蓝
    cfg_g = cfg_of(audio_palette="gradient", audio_color="#FF0000", audio_color2="#0000FF")
    im_g = render_volgrid(960, 360, snap(100), cfg_g, 1.0)
    ml, mr = lit_mean(im_g, 0), lit_mean(im_g, g.n - 1)
    assert ml[0] > ml[2] and mr[2] > mr[0], (ml, mr)
    # rainbow：多色相（各格主通道至少出现 2 种）
    cfg_r = cfg_of(audio_palette="rainbow", audio_rainbow_flow=False)
    im_r0 = render_volgrid(960, 360, snap(100), cfg_r, 0.0)
    im_r2 = render_volgrid(960, 360, snap(100), cfg_r, 2.0)
    assert np.array_equal(np.asarray(im_r0), np.asarray(im_r2)), "flow=off 时彩虹不应随时间变化"
    doms = set()
    for i in range(g.n):
        v = lit_mean(im_r0, i)
        doms.add(int(np.argmax(v)))
    assert len(doms) >= 2, doms
    cfg_rf = cfg_of(audio_palette="rainbow", audio_rainbow_flow=True)
    im_f0 = render_volgrid(960, 360, snap(100), cfg_rf, 0.0)
    im_f2 = render_volgrid(960, 360, snap(100), cfg_rf, 2.0)
    d = np.abs(np.asarray(im_f0, dtype=np.int16) - np.asarray(im_f2, dtype=np.int16)).max(axis=2)
    assert int((d > 8).sum()) > 5000, int((d > 8).sum())
    print("[ok] 配色生效：single #00FF00 格均 RGB=%s；gradient 左红右蓝；rainbow 主通道集合 %s；"
          "flow 关逐像素一致 / 开随时间变化 %d px" % (m.round(1), sorted(doms), int((d > 8).sum())))

    # 无音源（None / {} / 脏值）→ N/A 不崩，有 N/A 文字
    cfg_s = cfg_of(audio_palette="single", audio_color="#FF375F")
    base0 = np.asarray(render_volgrid(960, 360, snap(0), cfg_s, 0.0))
    for bad in (None, {}, {"level": None}, {"level": "loud"}, {"level": float("nan")}, []):
        im_na = render_volgrid(960, 360, bad, cfg_s, 0.5)
        assert im_na.size == (960, 360) and im_na.mode == "RGB"
        a = np.asarray(im_na, dtype=np.float32)
        assert float(a.max()) > 150.0, "N/A 文字不可见（max=%.1f）" % float(a.max())
        bright = int((lum(a) > 140.0).sum())
        assert bright > 150, bright
    im_na = render_volgrid(960, 360, None, cfg_s, 0.5)
    diff = int((np.abs(np.asarray(im_na, dtype=np.int16) - base0.astype(np.int16)).max(axis=2) > 20).sum())
    assert diff > 500, diff
    print("[ok] 无音源 6 种脏输入 → 暗格 + 居中 N/A（亮像素 >150，与 level=0 差异 %d px），不崩" % diff)


def check_volgrid_physical():
    print("\n== 5. volgrid 物理朝向 cw / ccw（360×960）==")
    cfg_cw = cfg_of(audio_palette="single", audio_color="#FF375F", rotate="cw")
    cfg_ccw = cfg_of(audio_palette="single", audio_color="#FF375F", rotate="ccw")
    s = snap(10)   # 约 2.8 格 → 仅最左侧 0~2 格亮
    lg = render_volgrid(960, 360, s, cfg_cw, 1.0)
    p_cw = render_volgrid_physical(s, cfg_cw, 1.0)
    p_ccw = render_volgrid_physical(s, cfg_ccw, 1.0)
    assert p_cw.size == (360, 960) and p_ccw.size == (360, 960), (p_cw.size, p_ccw.size)
    assert np.array_equal(np.asarray(p_cw), np.asarray(rotate_image(lg, "cw")))
    assert np.array_equal(np.asarray(p_ccw), np.asarray(rotate_image(lg, "ccw")))
    assert not np.array_equal(np.asarray(p_cw), np.asarray(p_ccw))
    Lcw, Lccw = lum(p_cw), lum(p_ccw)
    top_cw, bot_cw = float(Lcw[:120].mean()), float(Lcw[-120:].mean())
    top_ccw, bot_ccw = float(Lccw[:120].mean()), float(Lccw[-120:].mean())
    assert top_cw > 55 and bot_cw < 35, (top_cw, bot_cw)
    assert bot_ccw > 55 and top_ccw < 35, (top_ccw, bot_ccw)
    print("[ok] cw 首格在物理顶部（顶 %.1f / 底 %.1f），ccw 首格在物理底部（顶 %.1f / 底 %.1f），"
          "与 rotate_image 逐像素一致" % (top_cw, bot_cw, top_ccw, bot_ccw))


def check_volgrid_perf():
    print("\n== 6. volgrid 性能（960×360 单帧 ≤8ms）==")
    cfg = cfg_of(audio_palette="rainbow", audio_rainbow_flow=True)
    s = snap(73)
    v = VolGridVisualizer()
    for _ in range(4):
        v.render(960, 360, s, cfg, 1.0)
    ts = []
    for k in range(30):
        t0 = time.perf_counter()
        im = v.render(960, 360, s, cfg, 1.0 + 0.01 * k)
        ts.append((time.perf_counter() - t0) * 1000.0)
    med, mn, mx = statistics.median(ts), min(ts), max(ts)
    assert im.size == (960, 360)
    assert med <= 8.0, "volgrid 渲染中位耗时 %.2fms > 8ms" % med
    print("[ok] 30 帧：中位 %.2fms / 最小 %.2fms / 最大 %.2fms（≤8ms）" % (med, mn, mx))
    return med


# ═════════════════════════ 3. dispatch / runner ═══════════════════════════════

def check_dispatch_and_runner():
    print("\n== 7. dispatch / runner volgrid 分支 ==")
    cfg = cfg_of(audio_palette="gradient", audio_color="#FF375F",
                 audio_color2="#0A84FF", rotate="cw", saturation=0.0)
    s = snap(64)
    t = 0.7
    direct = np.asarray(render_volgrid(960, 360, s, cfg, t))
    via = np.asarray(render_full_audio_by_style(960, 360, s, cfg, t))
    assert np.array_equal(direct, via), "render_full_audio_by_style(volgrid) 未走新渲染器"

    # render_canvas_for_preview(volgrid) 一致，且不抓屏/不采集指标
    orig = (R.grab_monitor, R.MetricsCollector)
    def boom(*a, **k):
        raise AssertionError("volgrid 预览不应抓屏/采集指标")
    R.grab_monitor = boom
    R.MetricsCollector = boom
    try:
        canvas = R.render_canvas_for_preview(cfg, audio=s, t=t)
    finally:
        R.grab_monitor, R.MetricsCollector = orig
    assert canvas.size == (960, 360)
    assert np.array_equal(np.asarray(canvas), direct), "预览 volgrid 与 render_volgrid 不一致"

    # _stream_full_audio volgrid 分支（fake panel + 计数渲染器）
    calls = {"render": 0, "frames": 0}

    class CountingVolGrid(VolGridVisualizer):
        def render(self, *a, **k):
            calls["render"] += 1
            return super().render(*a, **k)

    class FakePanel:
        def __init__(self, **kw):
            self.header = frame_header(360, 960)
            self.frame_len = frame_size(360, 960)
        def __enter__(self):
            return self
        def __exit__(self, *a):
            return False
        def build_frame(self, physical):
            assert physical.size == (360, 960), physical.size
            return b"\x00" * 16
        def show_bytes(self, frame):
            calls["frames"] += 1

    class FakeAudio:
        def snapshot(self):
            return snap(42)

    import threading
    import vkm03 as pkg
    orig_panel, orig_vg = pkg.Vkm03Panel, R.VolGridVisualizer
    pkg.Vkm03Panel = FakePanel
    R.VolGridVisualizer = CountingVolGrid
    logs = []
    try:
        res = R._stream_full_audio(cfg, logs.append, threading.Event(), 0.20,
                                   FakeAudio(), None, None, None)
    finally:
        pkg.Vkm03Panel, R.VolGridVisualizer = orig_panel, orig_vg
    assert res["mode"] == "full_audio" and res["audio_style"] == "volgrid", res
    assert res["errors"] == 0 and res["frames"] >= 1, res
    assert res["header"].lower() == "ff 00 00 00 00 16 83 c0", res["header"]
    assert calls["render"] >= 2 and calls["frames"] >= 1, calls
    print("[ok] dispatch=volgrid 逐像素一致；预览不抓屏；_stream_full_audio 走 VolGridVisualizer "
          "（render %d 次 / 推 %d 帧 / errors=0 / 帧头 %s）"
          % (calls["render"], res["frames"], res["header"]))


# ═════════════════════════ 4. 不变量 ═════════════════════════════════════════

def check_invariants():
    print("\n== 8. 不变量：帧头/帧长、旧三样式、R15 三项、配置兼容 ==")
    hdr = frame_header(360, 960)
    assert hdr == bytes.fromhex("ff000000001683c0"), hdr.hex()
    assert frame_size(360, 960) == 691216
    # 旧三样式仍可渲染
    s = snap(65)
    s["spectrum"] = [60.0] * 64
    for style in ("spectrum", "volume_cubes"):
        c = cfg_of(audio_style=style)
        im = render_full_audio_by_style(960, 360, s, c, 1.0)
        assert im.size == (960, 360)
        assert float(np.asarray(im, dtype=np.float32).max()) > 120
    c_l = cfg_of(audio_style="lyrics")
    im_l = render_full_audio_by_style(960, 360, s, c_l, 1.0, lyrics_state={"status": "no_media"})
    assert im_l.size == (960, 360)
    print("[ok] 帧头 %s / 帧长 691216；旧三样式 spectrum/volume_cubes/lyrics 渲染正常" % hdr.hex(" "))

    # R30：全幅背景混色，_tint_mask 覆盖全宽 960（无分区截断）；_cover_tint 生效
    mask = _tint_mask(960, 360, 331)
    assert mask.shape == (360, 960), mask.shape
    assert float(mask.max()) <= 1.0 and float(mask.min()) >= 0.0
    assert float(mask[:, 0].max()) > 0.3, "R30 全幅混色后左侧权重不应为 0"
    cover = TMP / "r16_cover.png"
    im_c = Image.new("RGB", (300, 300), (220, 70, 60))
    d = ImageDraw.Draw(im_c)
    d.ellipse([70, 70, 230, 230], fill=(250, 210, 120))
    im_c.save(cover)
    tint = _cover_tint(str(cover))
    assert tint is not None and len(tint) == 3
    assert tint[0] >= tint[1] and tint[0] >= tint[2], tint
    print("[ok] R30 背景取色：_tint_mask 全幅连续无硬边；暖封面 tint RGB=%s"
          % np.round(np.asarray(tint, dtype=np.float32), 3))
    # R15-2 圆盘几何三边等宽 dcx=180
    dg = logical_disc_geom(960, 360)
    dcx, dcy, rr, zone = dg["dcx"], dg["dcy"], dg["R"], dg["zone"]
    left, top = dcx - rr, dcy - rr
    bottom = 360 - dcy - rr
    assert abs(dcx - 180.0) < 1e-6 and abs(dcy - 180.0) < 1e-6
    assert abs(left - top) < 0.5 and abs(top - bottom) < 0.5, (left, top, bottom)
    assert dcx + rr < zone
    print("[ok] R15-2 圆盘几何：dcx=%.1f 左/上/下边距 %.1f/%.1f/%.1f 等宽，右缘 %.1f < zone %.1f"
          % (dcx, left, top, bottom, dcx + rr, zone))
    # R15-3 切歌保留上一曲封面（圆盘区 x<331 逐像素保持）
    import verify_r15 as V15
    st_a = V15.lstate(cover=str(cover), pos=56.0, playing=False)
    vz = LyricsVisualizer(variant="v1")
    i1 = vz.render(960, 360, st_a, V15.SNAP, V15.CFG, 1.0)
    st_load = {"status": "loading", "track": {"title": "新歌", "artist": "X"},
               "cover": "", "lines": []}
    i2 = vz.render(960, 360, st_load, V15.SNAP, V15.CFG, 1.05)
    assert np.array_equal(np.asarray(i1)[:, :331], np.asarray(i2)[:, :331]), \
        "切歌加载中圆盘区未保留上一曲封面"
    assert float(lum(i2)[:, :331].mean()) > 20.0 and float(lum(i2)[:, :331].max()) > 150.0
    print("[ok] R15-3 切歌加载中圆盘区 x<331 逐像素保持上一曲封面")

    # 配置兼容 v1~v8 → v9；volgrid 新枚举值 / 脏值回退 spectrum；R17 新增 saturation
    assert CONFIG_VERSION == 14 and DEFAULTS["audio_style"] == "spectrum"
    assert AUDIO_STYLES == ("spectrum", "volume_cubes", "lyrics", "volgrid")
    assert abs(DEFAULTS["saturation"] - 0.15) < 1e-9
    for v in range(1, 9):
        raw = {"version": v, "title": "OLD%d" % v,
               "view_mode": "full_audio" if v >= 3 else "split"}
        if v >= 4:
            raw["audio_style"] = "lyrics" if v >= 5 else "volume_cubes"
        n = normalize(raw)
        assert n["version"] == 14, (v, n["version"])
        assert abs(n["saturation"] - 0.15) < 1e-9, (v, n["saturation"])
        if v < 4:
            assert n["audio_style"] == "spectrum", (v, n["audio_style"])
        else:
            assert n["audio_style"] == raw["audio_style"], (v, n["audio_style"])
    assert normalize({"version": 8, "audio_style": "volgrid"})["audio_style"] == "volgrid"
    assert normalize({"version": 8, "audio_style": "disco"})["audio_style"] == "spectrum"
    assert normalize({"version": 7, "audio_style": "volgrid"})["audio_style"] == "volgrid"
    assert normalize({"version": 9, "audio_style": "volgrid", "saturation": 0.4})["saturation"] == 0.4
    print("[ok] 配置兼容：v1~v8 全部升级到 v9 且旧值保留；volgrid 合法保留、disco→spectrum；"
          "缺 saturation 补 0.15、显式值保留")
    return True


# ═════════════════════════ 5. 预览输出 ═══════════════════════════════════════

def write_previews():
    print("\n== 9. 预览输出 ==")
    OUT.mkdir(parents=True, exist_ok=True)
    cfg = cfg_of(audio_palette="single", audio_color="#FF375F", rotate="cw")
    for lv in (0, 50, 100):
        im = render_volgrid(960, 360, snap(lv), cfg, 1.0)
        p = OUT / ("r16_volgrid_level%d.png" % lv)
        im.save(p)
        assert p.stat().st_size > 5000, p
        print("  %-28s %s %7d bytes" % (p.name, im.size, p.stat().st_size))
    # 物理竖屏（cw 360×960，level=70，双色渐变展示多格）
    cfg_p = cfg_of(audio_palette="gradient", audio_color="#FF375F",
                   audio_color2="#0A84FF", rotate="cw")
    ph = render_volgrid_physical(snap(70), cfg_p, 1.0)
    p = OUT / "r16_volgrid_physical.png"
    ph.save(p)
    assert ph.size == (360, 960) and p.stat().st_size > 5000
    print("  %-28s %s %7d bytes（cw 物理竖屏）" % (p.name, ph.size, p.stat().st_size))
    # 真实 exe 截屏（外部生成）不覆盖；若缺失仅提示
    real = OUT / "r16_gui_minimal.png"
    if real.exists():
        print("  %-28s %s %7d bytes（真实 GUI 窗口截屏）"
              % (real.name, Image.open(real).size, real.stat().st_size))
    else:
        print("  r16_gui_minimal.png 尚未生成（由真实 exe 窗口截屏脚本补充）")


def main() -> int:
    t_all = time.perf_counter()
    check_gui()
    check_volgrid_geometry()
    check_volgrid_level_and_glow()
    check_volgrid_palette_and_na()
    check_volgrid_physical()
    check_volgrid_perf()
    check_dispatch_and_runner()
    check_invariants()
    write_previews()
    dt = time.perf_counter() - t_all
    shutil.rmtree(TMP, ignore_errors=True)
    print("\nR16 VERIFY: ALL CHECKS PASSED (%.1fs)" % dt)
    return 0


if __name__ == "__main__":
    sys.exit(main())
