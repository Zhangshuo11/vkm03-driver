#!/usr/bin/env python3
"""VKM03 R27 验证：大屏时钟 6 种桌搭样式（字号加大 + 默认无日期 + 字体选择）。

覆盖：
  1. config：CONFIG_VERSION=12 / CLOCK_STYLES 6 种 / clock_font 默认 auto /
     clock_show_date 默认 False / v1~v11 旧配置升级 / 脏值回退 / needs_audio；
  2. 渲染：6 种样式均 960×360、两两像素不同；秒/日期/颜色/12h 开关各样式均生效；
     样式异常回退 classic 不崩；字体异常/时间源异常安全降级；时间字号明显加大；
  3. 字体：3 种字体渲染逐像素不同；缺失字体逐级回退不崩；segment 忽略字体；
  4. 性能：6 种样式单帧耗时 <40ms；
  5. 预览图：输出 _verify_out/r27_style_previews/{style}.png 与 1920×1080 总览；
  6. runner：_render_clock 每帧 poll 触摸；clock 样式热更新不重连面板（connect=1）；
     clock 不启动 audio/lyrics；6 种样式 preview 均 960×360；
  7. GUI：样式下拉 6 项中文名/data、字体下拉中文名/data、cfg↔控件双向映射、
     默认无日期、is_media 三处判断不错位；
  8. 静态：无 dev.reset()；clock.py 不 import 网络库；selftest 含 style/font 文案。

用法： python tools/verify_r27_clock_styles.py
"""

from __future__ import annotations

import ast
import os
import sys
import threading
import time
import traceback
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
OUT = ROOT / "_verify_out"
OUT.mkdir(parents=True, exist_ok=True)
PREV_DIR = OUT / "r27_style_previews"
PREV_DIR.mkdir(parents=True, exist_ok=True)
os.environ["QT_QPA_PLATFORM"] = "offscreen"
TMP_DIR = OUT / "r27_tmp"
TMP_DIR.mkdir(parents=True, exist_ok=True)
TMP_CFG = TMP_DIR / "config.json"
os.environ["VKM03_CONFIG"] = str(TMP_CFG)
os.environ["VKM03_AUTOSTART_KEY"] = r"Software\VKM03R27Test\Run"
os.environ["VKM03_AUTOSTART_VALUE"] = "VKM03R27Test"

from PIL import Image, ImageChops  # noqa: E402

from vkm03 import clock as C  # noqa: E402
from vkm03 import runner as R  # noqa: E402
from vkm03.config import (  # noqa: E402
    CLOCK_AUTO_FONT, CLOCK_FONT_FILES, CLOCK_FONT_LABELS, CLOCK_FONTS,
    CLOCK_STYLE_LABELS, CLOCK_STYLES, CONFIG_VERSION, DEFAULTS, default_config,
    load_config, needs_audio, normalize, save_config,
)
from vkm03.protocol import frame_header  # noqa: E402

STYLES = ("classic", "flip", "segment", "neon", "dotmatrix", "glass")
NOW = datetime(2026, 12, 22, 14, 5, 9)


def _cleanup_test_key():
    try:
        import winreg
        for sub in (r"Software\VKM03R27Test\Run", r"Software\VKM03R27Test"):
            try:
                if "\\Run" in sub:
                    with winreg.OpenKey(winreg.HKEY_CURRENT_USER, sub, 0,
                                        winreg.KEY_SET_VALUE) as k:
                        try:
                            winreg.DeleteValue(k, "VKM03R27Test")
                        except Exception:
                            pass
            except Exception:
                pass
            try:
                winreg.DeleteKey(winreg.HKEY_CURRENT_USER, sub)
            except Exception:
                pass
    except Exception:
        pass


def _cfg(**upd):
    c = default_config()
    c["view_mode"] = "clock"
    c.update(upd)
    return normalize(c)


def _diff(a, b):
    return ImageChops.difference(a, b).getbbox() is not None


# ───────────────────────────── 1. config ────────────────────────────────────
def check_config():
    print("\n== 1. config：v12 / 6 样式 / clock_font / 默认无日期 / 旧配置升级 / 脏值 ==")
    assert CONFIG_VERSION == 14, CONFIG_VERSION
    assert CLOCK_STYLES == STYLES, CLOCK_STYLES
    assert len(CLOCK_STYLES) == 6
    assert set(CLOCK_STYLE_LABELS) == set(zip(CLOCK_STYLES,
        ("极简现代", "翻页钟", "数码管", "霓虹辉光", "点阵屏", "玻璃拟态")))
    assert [k for k, _ in CLOCK_STYLE_LABELS] == list(STYLES)
    assert len(CLOCK_FONT_LABELS) == len(CLOCK_FONTS) == 11
    assert [k for k, _ in CLOCK_FONT_LABELS] == list(CLOCK_FONTS)
    for k in CLOCK_FONTS:
        if k != "auto":
            assert k in CLOCK_FONT_FILES and CLOCK_FONT_FILES[k], k
    for st in STYLES:
        assert CLOCK_AUTO_FONT.get(st) in CLOCK_FONT_FILES, st
    d = default_config()
    assert d["version"] == 14 and d["clock_style"] == "classic"
    assert d["clock_font"] == "auto"
    assert d["clock_show_date"] is False, "R27：默认不显示日期"
    assert d["clock_24h"] is True and d["clock_show_seconds"] is True
    assert d["clock_color"] == "#0A84FF"
    for k in ("clock_style", "clock_font"):
        assert k in DEFAULTS and k in d, k
    print("[ok] CONFIG_VERSION=12；CLOCK_STYLES 6 种=%s；clock_font 默认 auto；clock_show_date 默认 False"
          % (CLOCK_STYLES,))

    # v1~v11 旧配置升级 v12：缺字段补默认；v11 的 clock_* 保留
    for v in range(1, 13):
        raw = {"version": v, "title": "OLD%d" % v, "rotate": "ccw",
               "view_mode": "full_audio" if v >= 3 else "split"}
        if v == 11:
            raw.update(view_mode="clock", clock_24h=False,
                       clock_show_seconds=False, clock_show_date=True,
                       clock_style="classic", clock_color="#FF375F")
        n = normalize(raw)
        assert n["version"] == 14, (v, n["version"])
        assert n["title"] == "OLD%d" % v and n["rotate"] == "ccw"
        if v == 11:
            assert n["view_mode"] == "clock" and n["clock_24h"] is False
            assert n["clock_show_seconds"] is False and n["clock_show_date"] is True
            assert n["clock_color"] == "#FF375F" and n["clock_font"] == "auto"
        else:
            assert n["clock_style"] == "classic" and n["clock_font"] == "auto"
            assert n["clock_show_date"] is False
    print("[ok] v1~v11 旧配置升级到 v12，clock_style/clock_font 补齐，v11 旧值保留")

    # 6 样式与字体合法值保留；非法值回退
    for st in STYLES:
        assert normalize({"clock_style": st})["clock_style"] == st
    for fk in CLOCK_FONTS:
        assert normalize({"clock_font": fk})["clock_font"] == fk
    assert normalize({"clock_font": "MiSans"})["clock_font"] == "misans"
    n = normalize({"clock_style": "disco", "clock_font": "comic",
                   "clock_show_date": "true"})
    assert n["clock_style"] == "classic" and n["clock_font"] == "auto"
    assert n["clock_show_date"] is True
    for bad in (float("nan"), float("inf"), float("-inf"), "maybe", 2, -1,
                [], {}, object()):
        nb = normalize({"clock_show_date": bad, "clock_style": bad,
                        "clock_font": bad})
        assert nb["clock_show_date"] is False, repr(bad)
        assert nb["clock_style"] == "classic" and nb["clock_font"] == "auto", repr(bad)
    assert normalize({"clock_style": ["flip"]})["clock_style"] == "classic"
    assert normalize({"clock_font": {"x": 1}})["clock_font"] == "auto"
    print("[ok] 6 样式/11 字体合法值保留；非法样式/字体/布尔/NaN/Inf 回退默认")

    # needs_audio(clock)=False；保存/读取往返
    assert needs_audio({"view_mode": "clock"}) is False
    assert needs_audio({"view_mode": "clock", "items": [
        {"id": "audio_level", "label": "音量", "color": "#FF375F", "visible": True}]}) is False
    want = _cfg(clock_style="flip", clock_font="impact", clock_show_date=True,
                clock_24h=False, clock_show_seconds=False, clock_color="#30D158")
    save_config(want, TMP_CFG)
    got = load_config(TMP_CFG)
    for k in ("version", "view_mode", "clock_style", "clock_font",
              "clock_show_date", "clock_24h", "clock_show_seconds", "clock_color"):
        assert got[k] == want[k], (k, got[k], want[k])
    print("[ok] needs_audio(clock)=False；clock_style/clock_font/clock_show_date 保存读取往返一致")


# ───────────────────────────── 2. 渲染 ──────────────────────────────────────
def check_render():
    print("\n== 2. 渲染：6 样式 960×360 / 两两不同 / 开关 / 异常降级 / 大字号 ==")
    imgs = {}
    for st in STYLES:
        cfg = _cfg(clock_style=st)
        im = C.render_clock(960, 360, now=NOW, cfg=cfg)
        assert isinstance(im, Image.Image) and im.size == (960, 360) and im.mode == "RGB", st
        imgs[st] = im
        im.save(PREV_DIR / ("%s.png" % st))
        # 默认无日期：时间为画面主体（非背景内容高度占比明显 > 0.45h；玻璃/点阵全幅底除外）
        if st in ("classic", "flip", "segment", "neon"):
            bg = C._draw_background(960, 360)
            bb = ImageChops.difference(im, bg).getbbox()
            assert bb is not None, st
            assert 0 <= bb[0] and bb[2] <= 960 and 0 <= bb[1] and bb[3] <= 360, (st, bb)
            assert (bb[3] - bb[1]) >= 360 * 0.45, "%s 时间高度不足：%s" % (st, bb)
    # 两两不同
    names = list(STYLES)
    for i in range(len(names)):
        for j in range(i + 1, len(names)):
            assert _diff(imgs[names[i]], imgs[names[j]]), (names[i], names[j])
    print("[ok] 6 种样式均输出 960×360 RGB，两两逐像素不同（大字号主体）")

    # 6 张预览 + 2×3 总览 1920×1080
    for st in STYLES:
        p = PREV_DIR / ("%s.png" % st)
        assert p.is_file() and Image.open(p).size == (960, 360), p
    overview = Image.new("RGB", (1920, 1080), (0, 0, 0))
    for k, st in enumerate(STYLES):
        overview.paste(imgs[st], ((k % 2) * 960, (k // 2) * 360))
    overview.save(PREV_DIR / "all_styles.png")
    assert Image.open(PREV_DIR / "all_styles.png").size == (1920, 1080)
    print("[ok] 6 张样式预览图 + 2×3 总览 1920×1080：%s" % (PREV_DIR,))

    # 秒/日期/颜色/12h 开关：每种样式均改变画面
    for st in STYLES:
        base_cfg = _cfg(clock_style=st)
        base = imgs[st]
        for tag, upd in (
                ("show_seconds", {"clock_show_seconds": False}),
                ("show_date", {"clock_show_date": True}),
                ("color", {"clock_color": "#FF375F"}),
                ("12h", {"clock_24h": False})):
            im2 = C.render_clock(960, 360, now=NOW, cfg=normalize({**base_cfg, **upd}))
            assert im2.size == (960, 360), (st, tag)
            assert _diff(base, im2), "%s 样式 %s 开关未改变画面" % (st, tag)
    print("[ok] 显示秒/显示日期/时间颜色/12h 开关在 6 种样式均逐像素生效")

    # 秒/分/时变化：6 种样式均改变画面
    for st in STYLES:
        cfg = _cfg(clock_style=st)
        base = imgs[st]
        for t, tag in (
                (datetime(2026, 12, 22, 14, 5, 10), "秒"),
                (datetime(2026, 12, 22, 14, 6, 9), "分"),
                (datetime(2026, 12, 22, 15, 5, 9), "时")):
            im2 = C.render_clock(960, 360, now=t, cfg=cfg)
            assert _diff(base, im2), "%s 样式%s变化未改变画面" % (st, tag)
    print("[ok] 秒/分/时变化在 6 种样式均改变画面")

    # 样式异常回退 classic（不崩）
    orig_neon = C.STYLE_RENDERERS["neon"]

    def bad_style(*a, **k):
        raise RuntimeError("mock neon failure")

    C.STYLE_RENDERERS["neon"] = bad_style
    C._CLOCK_CACHE.clear()  # R28：按内容缓存会命中旧图，异常注入前清空
    try:
        fb = C.render_clock(960, 360, now=NOW, cfg=_cfg(clock_style="neon"))
    finally:
        C.STYLE_RENDERERS["neon"] = orig_neon
    classic = C.render_clock(960, 360, now=NOW, cfg=_cfg(clock_style="classic"))
    assert fb.size == (960, 360) and not _diff(fb, classic), "neon 异常应回退 classic"
    print("[ok] 样式渲染异常回退 classic，不抛异常")

    # 字体异常 → 纯色占位帧，不抛异常
    orig_font = C._get_font

    def bad_font(*a, **k):
        raise RuntimeError("mock font failure")

    C._get_font = bad_font
    C._CLOCK_CACHE.clear()
    try:
        ff = C.render_clock(960, 360, now=NOW, cfg=_cfg(clock_style="classic"))
    finally:
        C._get_font = orig_font
    assert ff.size == (960, 360)
    cols = ff.getcolors(maxcolors=4)
    assert cols is not None and len(cols) == 1, cols
    print("[ok] 字体异常安全降级为纯色占位帧，不抛异常")

    # 时间源异常不抛
    orig_dt, orig_time = C.datetime, C.time

    class _BadDT:
        @staticmethod
        def now():
            raise RuntimeError("mock dt")

    class _BadTime:
        @staticmethod
        def localtime():
            raise RuntimeError("mock lt")

    C.datetime, C.time = _BadDT, _BadTime
    C._CLOCK_CACHE.clear()
    try:
        for st in STYLES:
            im = C.render_clock(960, 360, now=None, cfg=_cfg(clock_style=st))
            assert im.size == (960, 360), st
    finally:
        C.datetime, C.time = orig_dt, orig_time
    print("[ok] 时间源异常（datetime.now + localtime 失败）6 种样式均安全降级不抛异常")


# ───────────────────────────── 3. 字体 ──────────────────────────────────────
def check_fonts():
    print("\n== 3. 字体：3 字体像素不同 / 缺失回退 / segment 忽略字体 ==")
    fonts = ("bahnschrift", "impact", "mono")
    imgs = {}
    for fk in fonts:
        cfg = _cfg(clock_style="classic", clock_font=fk)
        opts = C._clock_opts(cfg)
        assert opts["clock_font_effective"] == fk, opts
        imgs[fk] = C.render_clock(960, 360, now=NOW, cfg=cfg)
    for i in range(len(fonts)):
        for j in range(i + 1, len(fonts)):
            assert _diff(imgs[fonts[i]], imgs[fonts[j]]), (fonts[i], fonts[j])
    print("[ok] classic 样式下 bahnschrift/impact/mono 三种字体逐像素不同")

    # 缺失字体文件：逐级回退不崩（输出 960×360 且仍有内容）
    orig_files = dict(C.CLOCK_FONT_FILES)
    try:
        for k in list(C.CLOCK_FONT_FILES.keys()):
            C.CLOCK_FONT_FILES[k] = r"C:\__no_such_font_dir__\%s.ttf" % k
        cfg = _cfg(clock_style="classic", clock_font="iqyht")
        im = C.render_clock(960, 360, now=NOW, cfg=cfg)
        assert im.size == (960, 360)
        assert _diff(im, C.placeholder_frame(960, 360)), "缺失字体应回退默认字体而非纯色占位"
    finally:
        C.CLOCK_FONT_FILES.clear()
        C.CLOCK_FONT_FILES.update(orig_files)
    print("[ok] 字体文件缺失逐级回退（Bahnschrift→Impact→Arial→默认），不崩且正常出字")

    # segment 忽略 clock_font：24h 无日期下不同字体像素完全一致
    segs = []
    for fk in ("bahnschrift", "impact", "mono", "iqyht"):
        segs.append(C.render_clock(960, 360, now=NOW,
                                   cfg=_cfg(clock_style="segment", clock_font=fk)))
    for s in segs[1:]:
        assert not _diff(segs[0], s), "segment 样式不应受 clock_font 影响"
    print("[ok] segment 七段自绘忽略 clock_font：不同字体像素完全一致")


# ───────────────────────────── 4. 性能 ──────────────────────────────────────
def check_performance():
    print("\n== 4. 性能：6 种样式单帧耗时 < 40ms ==")
    for st in STYLES:
        cfg = _cfg(clock_style=st)
        C.render_clock(960, 360, now=NOW, cfg=cfg)   # 预热字体/背景缓存
        ts = []
        for _ in range(5):
            t0 = time.perf_counter()
            C.render_clock(960, 360, now=NOW, cfg=cfg)
            ts.append((time.perf_counter() - t0) * 1000.0)
        ts.sort()
        med = ts[len(ts) // 2]
        assert med < 40.0, "%s 样式单帧中位耗时 %.1fms ≥ 40ms" % (st, med)
        print("[ok] %-10s 单帧中位 %.1fms（min %.1f / max %.1f）"
              % (st, med, ts[0], ts[-1]))


# ───────────────────────────── 5. runner ────────────────────────────────────
class FakePanel:
    connects = 0
    closes = 0

    def __init__(self, **kw):
        self.header = frame_header(360, 960)
        self.frame_len = 691216

    def __enter__(self):
        FakePanel.connects += 1
        return self

    def __exit__(self, *a):
        FakePanel.closes += 1
        return False

    def build_frame(self, physical):
        assert physical.size == (360, 960), physical.size
        return b"f" * 16

    def show_bytes(self, frame):
        pass


class FakeAudio:
    starts = 0

    def __init__(self, *a, **k):
        pass

    def start(self):
        FakeAudio.starts += 1
        return self

    def stop(self, timeout=1.5):
        pass

    def snapshot(self):
        return {"level": 40.0, "peak": 50.0, "bass": 30.0, "mid": 20.0,
                "high": 10.0, "spectrum": [30.0] * 64, "source": "mock",
                "device": "mock"}


class FakeLyrics:
    starts = 0

    def __init__(self, *a, **k):
        pass

    def start(self):
        FakeLyrics.starts += 1
        return self

    def stop(self, timeout=2.0):
        pass

    def snapshot(self):
        return {"status": "no_media", "lines": [], "track": {}, "pos": 0.0,
                "duration": 0.0}

    def update_cfg(self, cfg):
        pass


class FakeTouch:
    def __init__(self, actions=None, **kw):
        self.actions = list(actions or [])
        self.poll_calls = 0

    def start(self):
        return True

    def stop(self, timeout=2.0):
        pass

    def configure(self, **kw):
        pass

    def set_lyrics_info(self, *a, **k):
        pass

    def poll_actions(self):
        self.poll_calls += 1
        return list(self.actions)

    def snapshot(self):
        return {"connected": True, "events": 0, "actions": 0,
                "stats": {"taps": 0, "swipes": 0, "hswipes": 0, "mode_swipes": 0,
                          "play_pauses": 0, "scrolls": 0}}


def check_runner():
    print("\n== 5. runner：clock 样式触摸轮询 / 热更新不重连 / 预览 6 样式 / 不启 audio·lyrics ==")
    # 预览 6 样式均 960×360
    for st in STYLES:
        pv = R.render_canvas_for_preview(_cfg(clock_style=st, saturation=0.0))
        assert pv.size == (960, 360), (st, pv.size)
    print("[ok] render_canvas_for_preview 6 种 clock 样式均返回 960×360")

    # _render_clock 每帧 poll 触摸（防 R24b 重演）
    swipes = []
    sess = R.StreamSession(_cfg(clock_style="flip"), on_log=lambda s: None,
                           on_mode_swipe=lambda d: swipes.append(d))
    ft = FakeTouch(actions=[{"type": "mode_swipe", "dir": -1}])
    sess._touch_mon = ft
    sess._touch_active = True
    for _ in range(3):
        im = sess._render_clock(0.0, sess.cfg)
        assert im.size == (960, 360)
    assert ft.poll_calls == 3 and swipes == [-1, -1, -1], (ft.poll_calls, swipes)
    print("[ok] _render_clock 每帧 _poll_touch：3 帧 poll=3，横滑回调 dir=[-1,-1,-1]")

    # 运行会话：clock 起始 + 样式热更新 classic→flip→glass，面板只 connect 1 次
    FakePanel.connects = FakePanel.closes = 0
    FakeAudio.starts = 0
    FakeLyrics.starts = 0
    orig = {
        "panel_cls": R._panel_cls, "start_audio": R._start_audio,
        "start_lyrics": R._start_lyrics, "start_touch": R._start_touch,
        "prewarm": R.StreamSession._prewarm_lyrics_async,
    }
    R._panel_cls = lambda: FakePanel
    R._start_audio = lambda cfg, on_log: FakeAudio().start()
    R._start_lyrics = lambda cfg, on_log: FakeLyrics().start()
    R._start_touch = lambda cfg, on_log: (FakeTouch(), object())
    R.StreamSession._prewarm_lyrics_async = lambda self: None
    c0 = _cfg(clock_style="classic", fps=30.0, saturation=0.0)
    c1 = normalize({**c0, "clock_style": "flip"})
    c2 = normalize({**c0, "clock_style": "glass"})
    s2 = R.StreamSession(c0, on_log=lambda s: None, seconds=0.85)

    def _driver():
        time.sleep(0.18)
        s2.update_cfg(c1)
        time.sleep(0.20)
        s2.update_cfg(c2)

    th = threading.Thread(target=_driver, daemon=True)
    th.start()
    try:
        res = s2.run()
    finally:
        th.join(timeout=2.0)
        R._panel_cls = orig["panel_cls"]
        R._start_audio = orig["start_audio"]
        R._start_lyrics = orig["start_lyrics"]
        R._start_touch = orig["start_touch"]
        R.StreamSession._prewarm_lyrics_async = orig["prewarm"]
    assert res["mode"] == "clock" and res["frames"] > 0, res
    assert FakePanel.connects == 1 and FakePanel.closes == 1, (FakePanel.connects, FakePanel.closes)
    assert FakeAudio.starts == 0 and FakeLyrics.starts == 0, (FakeAudio.starts, FakeLyrics.starts)
    assert s2.cfg["clock_style"] == "glass", s2.cfg["clock_style"]
    print("[ok] clock 样式热更新 classic→flip→glass：frames=%d，panel connect=1/close=1，"
          "audio/lyrics start=0" % res["frames"])


# ───────────────────────────── 6. GUI ───────────────────────────────────────
def check_gui():
    print("\n== 6. GUI：样式/字体下拉双向映射 / 默认无日期 / is_media 不错位 ==")
    import gui.app as A
    from PySide6 import QtWidgets
    app = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])

    save_config(default_config(), TMP_CFG)
    win = A.MainWindow()
    win.auto_stream_enabled = False
    win._preview_started = True
    win.show()
    for _ in range(3):
        app.processEvents()
    try:
        # 样式下拉：6 项，中文名 + data=key
        assert win.cb_clock_style.count() == 6, win.cb_clock_style.count()
        style_items = [(win.cb_clock_style.itemData(i), win.cb_clock_style.itemText(i))
                       for i in range(win.cb_clock_style.count())]
        assert style_items == list(CLOCK_STYLE_LABELS), style_items
        # 字体下拉：11 项，中文名 + data=key
        assert win.cb_clock_font.count() == len(CLOCK_FONT_LABELS)
        font_items = [(win.cb_clock_font.itemData(i), win.cb_clock_font.itemText(i))
                      for i in range(win.cb_clock_font.count())]
        assert font_items == list(CLOCK_FONT_LABELS), font_items
        assert win.cb_clock_style.currentData() == "classic"
        assert win.cb_clock_font.currentData() == "auto"
        assert win.chk_clock_show_date.isChecked() is False, "GUI 默认不勾选显示日期"
        print("[ok] 样式下拉 6 项=%s；字体下拉 11 项；默认 classic/auto/无日期"
              % (style_items,))

        # 控件 → cfg（样式/字体/日期/开关/颜色）
        win.tab_bar.setCurrentIndex(5)
        app.processEvents()
        win.cb_clock_style.setCurrentIndex(win.cb_clock_style.findData("glass"))
        win.cb_clock_font.setCurrentIndex(win.cb_clock_font.findData("misans"))
        win.chk_clock_show_date.setChecked(True)
        win.chk_clock_24h.setChecked(False)
        win.chk_clock_show_seconds.setChecked(False)
        win._clock_color = "#30D158"
        app.processEvents()
        c = win._collect()
        assert c["view_mode"] == "clock" and c["clock_style"] == "glass", c
        assert c["clock_font"] == "misans" and c["clock_show_date"] is True
        assert c["clock_24h"] is False and c["clock_show_seconds"] is False
        assert c["clock_color"] == "#30D158"
        print("[ok] 控件→cfg：glass/misans/show_date=True/12h/无秒/#30D158 正确收集")

        # cfg → 控件（保存后新窗口回显，blockSignals 不误触发保存）
        save_config(c, TMP_CFG)
        w = A.MainWindow()
        w.auto_stream_enabled = False
        w._preview_started = True
        w.show()
        app.processEvents()
        try:
            assert w.cb_clock_style.currentData() == "glass"
            assert w.cb_clock_font.currentData() == "misans"
            assert w.chk_clock_show_date.isChecked() is True
            assert w.chk_clock_24h.isChecked() is False
            assert w.chk_clock_show_seconds.isChecked() is False
            assert w._clock_color == "#30D158"
            assert w.tab_bar.currentIndex() == 5
            wc = w._collect()
            assert wc["clock_style"] == "glass" and wc["clock_font"] == "misans"
            assert wc["clock_show_date"] is True
        finally:
            w.auto_stream_enabled = False
            w.close()
            app.processEvents()
        print("[ok] cfg→控件：新窗口回显 glass/misans/显示日期/12h/无秒/颜色，收集值一致")

        # is_media 三处判断不错位：tab5 clock 刷新预览，tab4 media 跳过
        assert win._is_media_index(4) is True and win._is_media_index(5) is False
        calls = []
        orig_refresh = win._refresh_preview_now
        win._refresh_preview_now = lambda: calls.append(1)
        try:
            win.tab_bar.setCurrentIndex(5)
            app.processEvents()
            calls.clear()
            win._on_user_change()
            assert len(calls) == 1
            calls.clear()
            win._on_discrete_change()
            assert len(calls) == 1
            win.tab_bar.setCurrentIndex(4)
            app.processEvents()
            calls.clear()
            win._on_user_change()
            assert len(calls) == 0
            calls.clear()
            win._on_discrete_change()
            assert len(calls) == 0
        finally:
            win._refresh_preview_now = orig_refresh
        print("[ok] is_media 三处判断：tab5 时钟刷新预览、tab4 媒体跳过（第 6 页不错位）")
    finally:
        try:
            win.auto_stream_enabled = False
            win._autostream_timer.stop()
            win._retry_timer.stop()
            win.close()
            win.deleteLater()
            app.processEvents()
        except Exception:
            pass


# ───────────────────────────── 7. 静态 ──────────────────────────────────────
def check_static():
    print("\n== 7. 静态约束：无 dev.reset() / clock.py 无网络库 / selftest 文案 ==")
    bad = []
    files = [ROOT / "gui" / "app.py"] + sorted((ROOT / "vkm03").glob("*.py"))
    for fp in files:
        try:
            tree = ast.parse(fp.read_text(encoding="utf-8"), filename=str(fp))
        except Exception:
            continue
        for node in ast.walk(tree):
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) \
                    and node.func.attr == "reset" and isinstance(node.func.value, ast.Name) \
                    and node.func.value.id == "dev":
                bad.append((str(fp), node.lineno))
    assert not bad, "发现 dev.reset()：%s" % bad
    tree = ast.parse((ROOT / "vkm03" / "clock.py").read_text(encoding="utf-8"))
    imports = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for a in node.names:
                imports.add(a.name.split(".")[0].lower())
        elif isinstance(node, ast.ImportFrom):
            if node.level == 0 and node.module:
                imports.add(node.module.split(".")[0].lower())
    forbidden = {"requests", "urllib", "urllib2", "urllib3", "socket", "http",
                 "httpx", "aiohttp", "ftplib", "websocket", "websockets"}
    hit = imports & forbidden
    assert not hit, "clock.py 导入了网络库：%s" % hit
    src = (ROOT / "vkm03" / "clock.py").read_text(encoding="utf-8")
    assert "set_feature" not in src and "protocol" not in src
    app_src = (ROOT / "gui" / "app.py").read_text(encoding="utf-8")
    assert "[selftest] clock:" in app_src and "style=%s font=%s" in app_src
    print("[ok] 无 dev.reset()；clock.py 无网络库 import；selftest 含 style/font 文案")


def main() -> int:
    try:
        check_config()
        check_render()
        check_fonts()
        check_performance()
        check_runner()
        check_gui()
        check_static()
    except Exception:
        traceback.print_exc()
        print("\nR27 VERIFY FAILED")
        return 1
    finally:
        _cleanup_test_key()
        try:
            p = TMP_DIR / "stream.lock"
            if p.exists():
                p.unlink()
        except Exception:
            pass
    print("\nALL R27 CHECKS PASSED")
    return 0


if __name__ == "__main__":
    sys.exit(main())
