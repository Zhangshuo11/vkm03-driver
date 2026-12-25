#!/usr/bin/env python3
"""VKM03 R26 验证：第 6 模式「大屏时钟」（纯本地系统时钟，不联网、零依赖）。

覆盖：
  1. config：CONFIG_VERSION=11 / VIEW_MODES 含 clock / v1~v10 旧配置升级 /
     clock_* 默认、脏值回退、严格布尔、needs_audio(clock)=False；
  2. clock 渲染：960×360、24h/12h、显示秒、显示日期、颜色、秒/分/时变化、
     大字号不溢出、字体/时间异常安全降级不抛异常；
  3. runner：StreamSession._render_clock 每帧 poll 触摸（横滑回调生效）；
     split→clock→media→clock 热切换面板只 connect 1 次；clock 不启动 audio/lyrics；
     预览 render_canvas_for_preview(clock) 960×360；
  4. GUI：TAB_NAMES 6 项；cfg→tab（clock→5）/ tab→cfg（tab5→clock）双向映射；
     三个 is_media 判断不因第 6 页错位（tab5 非媒体、tab4 仍媒体）；
     clock 页配置控件回显/收集；
  5. 静态：无 dev.reset()；clock.py 不 import 网络库。

用法： python tools/verify_r26_clock.py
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
os.environ["QT_QPA_PLATFORM"] = "offscreen"
TMP_DIR = OUT / "r26_tmp"
TMP_DIR.mkdir(parents=True, exist_ok=True)
TMP_CFG = TMP_DIR / "config.json"
os.environ["VKM03_CONFIG"] = str(TMP_CFG)
os.environ["VKM03_AUTOSTART_KEY"] = r"Software\VKM03R26Test\Run"
os.environ["VKM03_AUTOSTART_VALUE"] = "VKM03R26Test"

from PIL import Image, ImageChops  # noqa: E402

from vkm03 import clock as C  # noqa: E402
from vkm03 import runner as R  # noqa: E402
from vkm03.config import (  # noqa: E402
    CONFIG_VERSION, DEFAULTS, VIEW_MODES, default_config, load_config, needs_audio,
    normalize, save_config,
)
from vkm03.protocol import frame_header  # noqa: E402


def _cleanup_test_key():
    try:
        import winreg
        for sub in (r"Software\VKM03R26Test\Run", r"Software\VKM03R26Test"):
            try:
                if "\\Run" in sub:
                    with winreg.OpenKey(winreg.HKEY_CURRENT_USER, sub, 0,
                                        winreg.KEY_SET_VALUE) as k:
                        try:
                            winreg.DeleteValue(k, "VKM03R26Test")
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


def _cfg_clock(**upd):
    c = default_config()
    c["view_mode"] = "clock"
    c.update(upd)
    return normalize(c)


# ───────────────────────────── 1. config ────────────────────────────────────
def check_config():
    print("\n== 1. config：v12 / clock 字段 / 旧配置升级 / 脏值 / needs_audio ==")
    assert CONFIG_VERSION == 14, CONFIG_VERSION
    assert "clock" in VIEW_MODES, VIEW_MODES
    assert VIEW_MODES == ("split", "full_audio", "media", "clock", "typing"), VIEW_MODES
    d = default_config()
    assert d["version"] == 14, d["version"]
    assert d["clock_24h"] is True and d["clock_show_seconds"] is True
    assert d["clock_show_date"] is False and d["clock_style"] == "classic"
    assert d["clock_font"] == "auto"
    assert d["clock_color"] == "#0A84FF"
    for k in ("clock_24h", "clock_show_seconds", "clock_show_date",
              "clock_style", "clock_font", "clock_color"):
        assert k in DEFAULTS and k in d, k
    print("[ok] CONFIG_VERSION=12，VIEW_MODES=%s，clock_* 默认齐全（默认无日期）" % (VIEW_MODES,))

    # v1~v10 旧配置自动升 v12 且补 clock 默认；旧值保留
    for v in range(1, 11):
        raw = {"version": v, "title": "OLD%d" % v, "rotate": "ccw",
               "view_mode": "full_audio" if v >= 3 else "split"}
        if v == 10:
            raw.update(audio_style="lyrics", saturation=0.35)
        n = normalize(raw)
        assert n["version"] == 14, (v, n["version"])
        assert n["title"] == "OLD%d" % v and n["rotate"] == "ccw"
        assert n["clock_24h"] is True and n["clock_show_seconds"] is True
        assert n["clock_show_date"] is False and n["clock_style"] == "classic"
        assert n["clock_font"] == "auto" and n["clock_color"] == "#0A84FF"
    print("[ok] v1~v10 旧配置升级到 v12，clock_* 字段补齐且旧值保留")

    # view_mode=clock 保留；非法 view_mode 回退 split
    assert normalize({"version": 10, "view_mode": "clock"})["view_mode"] == "clock"
    assert normalize({"view_mode": "disco"})["view_mode"] == "split"

    # 严格布尔 / 脏值回退
    n = normalize({"clock_24h": "false", "clock_show_seconds": "0",
                   "clock_show_date": "off", "clock_style": "weird",
                   "clock_color": "not-a-color"})
    assert n["clock_24h"] is False and n["clock_show_seconds"] is False
    assert n["clock_show_date"] is False and n["clock_style"] == "classic"
    assert n["clock_color"] == "#0A84FF", n["clock_color"]
    n = normalize({"clock_24h": "1", "clock_show_seconds": "true",
                   "clock_show_date": "yes", "clock_color": "#abc"})
    assert n["clock_24h"] is True and n["clock_show_seconds"] is True
    assert n["clock_show_date"] is True and n["clock_color"] == "#AABBCC"
    for bad in (float("nan"), float("inf"), float("-inf"), "maybe", 2, -1,
                [], {}, object()):
        nb = normalize({"clock_24h": bad, "clock_show_seconds": bad,
                        "clock_show_date": bad})
        assert nb["clock_24h"] is True and nb["clock_show_seconds"] is True
        assert nb["clock_show_date"] is False, repr(bad)
    print("[ok] 布尔严格解析（bool/1/0/true/false/on/off），NaN/Inf/未知类型/脏字符串回退默认")

    # needs_audio：clock 不采集音频（即使可见 audio 项）；media 仍 False；full_audio True
    assert needs_audio({"view_mode": "clock"}) is False
    assert needs_audio({"view_mode": "clock", "items": [
        {"id": "audio_level", "label": "音量", "color": "#FF375F", "visible": True}]}) is False
    assert needs_audio({"view_mode": "media"}) is False
    assert needs_audio({"view_mode": "full_audio"}) is True
    assert needs_audio({"view_mode": "split"}) is True
    # 保存/读取往返
    want = _cfg_clock(clock_24h=False, clock_show_seconds=False,
                      clock_show_date=False, clock_color="#FF375F")
    save_config(want, TMP_CFG)
    got = load_config(TMP_CFG)
    for k in ("version", "view_mode", "clock_24h", "clock_show_seconds",
              "clock_show_date", "clock_style", "clock_font", "clock_color"):
        assert got[k] == want[k], (k, got[k], want[k])
    print("[ok] needs_audio(clock)=False（不启动音源）；clock 配置保存/读取往返一致")


# ───────────────────────────── 2. 渲染器 ────────────────────────────────────
def _content_bbox(img):
    bg = C._draw_background(img.size[0], img.size[1])
    return ImageChops.difference(img, bg).getbbox()


def _assert_content_inside(img, tag):
    w, h = img.size
    bb = _content_bbox(img)
    assert bb is not None, "%s 没有绘制内容" % tag
    x0, y0, x1, y1 = bb
    assert 0 <= x0 and 0 <= y0 and x1 <= w and y1 <= h, (tag, bb)
    assert (x1 - x0) <= int(w * 0.95), "%s 内容横向溢出：%s" % (tag, bb)
    assert (y1 - y0) <= int(h * 0.95), "%s 内容纵向溢出：%s" % (tag, bb)
    return bb


def check_render():
    print("\n== 2. 渲染：960×360 / 24h·12h / 秒 / 日期 / 颜色 / 变化 / 降级 ==")
    now = datetime(2026, 12, 22, 14, 5, 9)
    base_cfg = _cfg_clock()
    img = C.render_clock(960, 360, now=now, cfg=base_cfg)
    assert isinstance(img, Image.Image) and img.size == (960, 360) and img.mode == "RGB"
    bb = _assert_content_inside(img, "24h")
    img.save(OUT / "r26_clock_preview.png")
    assert bb[1] < 360 * 0.35 and bb[3] > 360 * 0.55, bb
    # 大字号时间：内容高度应明显大于日期字号（约 h*0.105）
    assert (bb[3] - bb[1]) >= 360 * 0.25, "时间字号过小：%s" % (bb,)
    print("[ok] render_clock 输出 960×360 RGB，内容不溢出（bbox=%s），时间大字号" % (bb,))

    # 24h / 12h
    t24 = C.format_clock_time(now, base_cfg)
    c12 = _cfg_clock(clock_24h=False)
    t12 = C.format_clock_time(now, c12)
    assert t24 == "14:05:09" and t12 == "02:05:09 PM", (t24, t12)
    assert C.format_clock_time(datetime(2026, 12, 22, 0, 5, 9), c12) == "12:05:09 AM"
    assert C.format_clock_time(datetime(2026, 12, 22, 12, 5, 9), c12) == "12:05:09 PM"
    img12 = C.render_clock(960, 360, now=now, cfg=c12)
    assert img12.size == (960, 360)
    _assert_content_inside(img12, "12h")
    assert ImageChops.difference(img, img12).getbbox() is not None
    print("[ok] 24h=%r / 12h=%r（含 AM/PM 与 12 点边界），画面逐像素不同且不溢出"
          % (t24, t12))

    # 显示秒开关
    c_nosec = _cfg_clock(clock_show_seconds=False)
    assert C.format_clock_time(now, c_nosec) == "14:05"
    img_nosec = C.render_clock(960, 360, now=now, cfg=c_nosec)
    assert ImageChops.difference(img, img_nosec).getbbox() is not None
    print("[ok] 显示秒开关：14:05:09 → 14:05，画面不同")

    # 显示日期开关 + 中文星期（R27：默认无日期；勾选才显示）
    c_date = _cfg_clock(clock_show_date=True)
    c_nodate = _cfg_clock(clock_show_date=False)
    assert C.format_clock_date(now, c_date) == "2026-12-22 星期二"
    img_date = C.render_clock(960, 360, now=now, cfg=c_date)
    img_nodate = C.render_clock(960, 360, now=now, cfg=c_nodate)
    diff_date = ImageChops.difference(img_date, img_nodate).getbbox()
    assert diff_date is not None
    bb_date = _content_bbox(img_date)
    bb_nodate = _assert_content_inside(img_nodate, "nodate")
    assert bb_date[3] > 360 * 0.85, "开启日期时下方应有日期行：%s" % (bb_date,)
    assert bb_date[3] > bb_nodate[3] + 20, (bb_date, bb_nodate)
    assert bb_nodate[3] < 360 * 0.80, "默认无日期时下方不应有日期行：%s" % (bb_nodate,)
    print("[ok] 显示日期开关（默认关）：日期行「2026-12-22 星期二」开启 bbox=%s / 默认 bbox=%s"
          % (bb_date, bb_nodate))

    # 颜色
    c_color = _cfg_clock(clock_color="#FF375F")
    img_color = C.render_clock(960, 360, now=now, cfg=c_color)
    assert ImageChops.difference(img, img_color).getbbox() is not None
    assert C._clock_opts(c_color)["clock_color"] == (255, 55, 95)
    print("[ok] clock_color=#FF375F 生效（主色变化逐像素可见）")

    # 秒/分/时变化确实改变画面
    for delta, tag in (((0, 0, 1), "秒"), ((0, 1, 0), "分"), ((1, 0, 0), "时")):
        t = datetime(now.year, now.month, now.day, now.hour + delta[0],
                     now.minute + delta[1], now.second + delta[2])
        img2 = C.render_clock(960, 360, now=t, cfg=base_cfg)
        dbb = ImageChops.difference(img, img2).getbbox()
        assert dbb is not None, "%s变化未改变画面" % tag
        assert dbb[1] < 360 * 0.65, (tag, dbb)
    print("[ok] 秒/分/时变化均改变时间区域画面")

    # 字体异常：返回纯色占位帧，不抛异常
    orig_font = C._get_font

    def bad_font(*a, **k):
        raise RuntimeError("mock font failure")

    C._get_font = bad_font
    C._CLOCK_CACHE.clear()  # R28：按内容缓存，异常注入前清空
    try:
        fb = C.render_clock(960, 360, now=now, cfg=base_cfg)
    finally:
        C._get_font = orig_font
    assert fb.size == (960, 360)
    colors = fb.getcolors(maxcolors=4)
    assert colors is not None and len(colors) == 1, colors
    print("[ok] 字体异常降级：返回 960×360 纯色占位帧，不抛异常")

    # 时间源异常：datetime.now / time.localtime 都失败也不抛异常
    orig_dt = C.datetime
    orig_time = C.time

    class _BadDT:
        @staticmethod
        def now():
            raise RuntimeError("mock datetime failure")

    class _BadTime:
        @staticmethod
        def localtime():
            raise RuntimeError("mock localtime failure")

    C.datetime = _BadDT
    C.time = _BadTime
    try:
        fbt = C.render_clock(960, 360, now=None, cfg=base_cfg)
    finally:
        C.datetime = orig_dt
        C.time = orig_time
    assert fbt.size == (960, 360)
    assert C._resolve_now(None) is not None
    print("[ok] 时间源异常（datetime.now + localtime 同时失败）安全降级，不抛异常")

    # 非法 cfg / 尺寸安全兜底
    for bad_cfg in (None, {}, {"clock_24h": "bad", "clock_color": object()}):
        z = C.render_clock(960, 360, now=now, cfg=bad_cfg)
        assert z.size == (960, 360)
    z = C.render_clock(0, -1, now=now, cfg=base_cfg)
    assert z.size == (960, 360)
    print("[ok] 非法 cfg / 非正尺寸安全兜底为 960×360")


# ───────────────────────────── 3. runner ────────────────────────────────────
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
    stops = 0

    def __init__(self, *a, **k):
        pass

    def start(self):
        FakeAudio.starts += 1
        return self

    def stop(self, timeout=1.5):
        FakeAudio.stops += 1

    def snapshot(self):
        return {"level": 40.0, "peak": 50.0, "bass": 30.0, "mid": 20.0,
                "high": 10.0, "spectrum": [30.0] * 64, "source": "mock",
                "device": "mock"}


class FakeLyrics:
    starts = 0
    stops = 0

    def __init__(self, *a, **k):
        pass

    def start(self):
        FakeLyrics.starts += 1
        return self

    def stop(self, timeout=2.0):
        FakeLyrics.stops += 1

    def snapshot(self):
        return {"status": "no_media", "lines": [], "track": {}, "pos": 0.0,
                "duration": 0.0}

    def update_cfg(self, cfg):
        pass


class FakeTouch:
    starts = 0
    stops = 0

    def __init__(self, actions=None, **kw):
        self.actions = list(actions or [])
        self.poll_calls = 0
        self.allow_vertical = False
        self.seek_enabled = False

    def start(self):
        FakeTouch.starts += 1
        return True

    def stop(self, timeout=2.0):
        FakeTouch.stops += 1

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


class FakeMedia:
    opens = 0
    closes = 0

    def __init__(self, cfg, fps=30.0, on_log=None):
        FakeMedia.opens += 1
        self.kind = "placeholder"
        self.restarts = 0

    def read(self, stop_event, poll_fn=None):
        if stop_event.is_set():
            return None
        return Image.new("RGB", (960, 360), (30, 40, 60))

    def close(self):
        FakeMedia.closes += 1


class FakeMetrics:
    def __init__(self, *a, **k):
        self.audio = None

    def collect(self):
        return {"cpu": 10, "mem": 20, "gpu": "N/A", "up": 0, "down": 0,
                "wb_total": 0, "wb_running": 0, "wb_model": "N/A",
                "psutil_ok": True, "db_ok": False, "audio": None,
                "ts": "12:00:00"}


def check_runner():
    print("\n== 3. runner：clock 触摸轮询 / 热切换 / 不启 audio·lyrics / 预览 ==")
    # 3a 预览分支 960×360
    cfg_clock = _cfg_clock(saturation=0.0)
    pv = R.render_canvas_for_preview(cfg_clock)
    assert pv.size == (960, 360), pv.size
    print("[ok] render_canvas_for_preview(clock) 返回 960×360")

    # 3b _render_clock 每帧 poll 触摸，横滑回调生效（防 R24b 重演）
    swipes = []
    session = R.StreamSession(cfg_clock, on_log=lambda s: None,
                              on_mode_swipe=lambda d: swipes.append(d))
    ft = FakeTouch(actions=[{"type": "mode_swipe", "dir": 1}])
    session._touch_mon = ft
    session._touch_active = True
    for _ in range(3):
        im = session._render_clock(0.0, session.cfg)
        assert im.size == (960, 360)
    assert ft.poll_calls == 3, "clock 每帧应 poll 一次触摸，实际 %d" % ft.poll_calls
    assert swipes == [1, 1, 1], swipes
    session._touch_active = False
    session._render_clock(0.0, session.cfg)
    assert ft.poll_calls == 3, "touch_active=False 不应 poll"
    print("[ok] _render_clock 每帧 _poll_touch：3 帧 poll=3，横滑回调 dir=%s" % (swipes,))

    # 3c 初始 clock 完整会话：只 connect 一次、不启动 audio/lyrics、有帧输出
    orig = {
        "panel_cls": R._panel_cls, "start_audio": R._start_audio,
        "start_lyrics": R._start_lyrics, "start_touch": R._start_touch,
        "prewarm": R.StreamSession._prewarm_lyrics_async,
    }
    FakePanel.connects = FakePanel.closes = 0
    FakeAudio.starts = FakeAudio.stops = 0
    FakeLyrics.starts = FakeLyrics.stops = 0
    FakeTouch.starts = FakeTouch.stops = 0
    R._panel_cls = lambda: FakePanel
    R._start_audio = lambda cfg, on_log: FakeAudio().start()
    R._start_lyrics = lambda cfg, on_log: FakeLyrics().start()
    R._start_touch = lambda cfg, on_log: (FakeTouch(), object())
    R.StreamSession._prewarm_lyrics_async = lambda self: None
    logs = []
    try:
        res = R.StreamSession(_cfg_clock(), on_log=logs.append, seconds=0.35).run()
    finally:
        R._panel_cls = orig["panel_cls"]
        R._start_audio = orig["start_audio"]
        R._start_lyrics = orig["start_lyrics"]
        R._start_touch = orig["start_touch"]
        R.StreamSession._prewarm_lyrics_async = orig["prewarm"]
    assert res["mode"] == "clock" and res["frames"] > 0, res
    assert FakePanel.connects == 1 and FakePanel.closes == 1, (FakePanel.connects, FakePanel.closes)
    assert FakeAudio.starts == 0 and FakeLyrics.starts == 0, (FakeAudio.starts, FakeLyrics.starts)
    assert any("模式=clock（纯本地时钟，不联网）" in s for s in logs), logs[:5]
    assert any("时钟模式" in s for s in logs), logs[-3:]
    print("[ok] clock 初始会话：frames=%d，panel connect=1/close=1，audio/lyrics start=0，日志含模式与停止帧数"
          % res["frames"])

    # 3d 热切换 split→clock→media→clock：面板只 connect 1 次；clock 不启 audio/lyrics
    # 隐藏 audio 项，避免 split 按 R6 语义启动音频，便于验证全程 clock 不触发 audio/lyrics
    c_split = default_config()
    c_split["view_mode"] = "split"
    c_split["fps"] = 30.0
    c_split["refresh"] = 0.5
    c_split["saturation"] = 0.0
    for it in c_split["items"]:
        if it["id"].startswith("audio"):
            it["visible"] = False
    c_split = normalize(c_split)
    c_clock = normalize({**c_split, "view_mode": "clock"})
    c_media = normalize({**c_split, "view_mode": "media"})
    FakePanel.connects = FakePanel.closes = 0
    FakeAudio.starts = FakeAudio.stops = 0
    FakeLyrics.starts = FakeLyrics.stops = 0
    FakeTouch.starts = FakeTouch.stops = 0
    FakeMedia.opens = FakeMedia.closes = 0
    orig2 = {
        "panel_cls": R._panel_cls, "start_audio": R._start_audio,
        "start_lyrics": R._start_lyrics, "start_touch": R._start_touch,
        "prewarm": R.StreamSession._prewarm_lyrics_async,
        "grab": R.grab_monitor, "metrics": R.MetricsCollector,
        "backdrop": R.build_backdrop, "draw": R.draw_panel,
        "canvas": R.build_canvas, "media_cls": R.media_mod.MediaSource,
    }
    R._panel_cls = lambda: FakePanel
    R._start_audio = lambda cfg, on_log: FakeAudio().start()
    R._start_lyrics = lambda cfg, on_log: FakeLyrics().start()
    R._start_touch = lambda cfg, on_log: (FakeTouch(), object())
    R.StreamSession._prewarm_lyrics_async = lambda self: None
    R.grab_monitor = lambda monitor: Image.new("RGB", (640, 360), (50, 60, 70))
    R.MetricsCollector = FakeMetrics
    R.build_backdrop = lambda *a, **k: Image.new("RGB", (200, 360), (20, 25, 30))
    R.draw_panel = lambda *a, **k: Image.new("RGB", (200, 360), (20, 25, 30))
    R.build_canvas = lambda *a, **k: Image.new("RGB", (960, 360), (40, 50, 60))
    R.media_mod.MediaSource = FakeMedia
    logs2 = []
    sess = R.StreamSession(c_split, on_log=logs2.append, seconds=1.35)
    swipes2 = []
    sess.on_mode_swipe = lambda d: swipes2.append(d)

    def _driver():
        time.sleep(0.20)
        sess.update_cfg(c_clock)
        time.sleep(0.25)
        sess.update_cfg(c_media)
        time.sleep(0.25)
        sess.update_cfg(c_clock)

    th = threading.Thread(target=_driver, daemon=True)
    th.start()
    try:
        res2 = sess.run()
    finally:
        th.join(timeout=2.0)
        R._panel_cls = orig2["panel_cls"]
        R._start_audio = orig2["start_audio"]
        R._start_lyrics = orig2["start_lyrics"]
        R._start_touch = orig2["start_touch"]
        R.StreamSession._prewarm_lyrics_async = orig2["prewarm"]
        R.grab_monitor = orig2["grab"]
        R.MetricsCollector = orig2["metrics"]
        R.build_backdrop = orig2["backdrop"]
        R.draw_panel = orig2["draw"]
        R.build_canvas = orig2["canvas"]
        R.media_mod.MediaSource = orig2["media_cls"]
    assert FakePanel.connects == 1 and FakePanel.closes == 1, (FakePanel.connects, FakePanel.closes)
    assert FakeAudio.starts == 0 and FakeLyrics.starts == 0, (FakeAudio.starts, FakeLyrics.starts)
    assert res2["frames"] > 0, res2
    sws = res2.get("switches") or []
    pairs = [(x["from"], x["to"]) for x in sws]
    assert ("split", "clock") in pairs, pairs
    assert ("clock", "media") in pairs, pairs
    assert ("media", "clock") in pairs, pairs
    assert FakeMedia.opens >= 1 and FakeMedia.closes >= 1, (FakeMedia.opens, FakeMedia.closes)
    assert res2["mode_key"] == "clock", res2["mode_key"]
    print("[ok] 热切换 split→clock→media→clock：面板 connect=1/close=1，audio/lyrics start=0，"
          "switches=%s" % (pairs,))


# ───────────────────────────── 4. GUI ───────────────────────────────────────
def check_gui():
    print("\n== 4. GUI：6 页签 / 双向映射 / is_media 不错位 / clock 配置页 ==")
    import gui.app as A
    from PySide6 import QtCore, QtWidgets
    app = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])

    assert A.MainWindow.TAB_NAMES == (
        "分区监控", "整屏频谱", "音量拾音灯", "歌词显示", "媒体播放", "大屏时钟", "打字仪表盘")
    assert len(A.MainWindow.TAB_NAMES) == 7

    save_config(default_config(), TMP_CFG)
    win = A.MainWindow()
    win.auto_stream_enabled = False
    win._preview_started = True
    win.show()
    for _ in range(3):
        app.processEvents()
    try:
        names = [win.tab_bar.tabText(i) for i in range(win.tab_bar.count())]
        assert names == list(A.MainWindow.TAB_NAMES), names
        assert win.tab_bar.count() == 7
        assert win.page_stack.count() == 7
        print("[ok] TAB_NAMES 7 项：%s" % (names,))

        # is_media 判断：tab5 clock 非媒体，tab4 媒体
        assert win._is_media_index(4) is True
        assert win._is_media_index(5) is False
        assert win._is_media_index(0) is False

        # cfg→tab 映射
        for vm, style, exp in (
                ("split", "spectrum", 0),
                ("full_audio", "spectrum", 1),
                ("full_audio", "volgrid", 2),
                ("full_audio", "lyrics", 3),
                ("media", "volgrid", 4),
                ("clock", "lyrics", 5),
                ("typing", "lyrics", 6)):
            c = default_config()
            c["view_mode"] = vm
            c["audio_style"] = style
            c["clock_24h"] = False
            c["clock_show_seconds"] = False
            c["clock_show_date"] = False
            c["clock_color"] = "#FF375F"
            save_config(normalize(c), TMP_CFG)
            w = A.MainWindow()
            w.auto_stream_enabled = False
            w._preview_started = True
            w.show()
            app.processEvents()
            try:
                assert w.tab_bar.currentIndex() == exp, (vm, style, w.tab_bar.currentIndex())
                if vm == "clock":
                    assert w.chk_clock_24h.isChecked() is False
                    assert w.chk_clock_show_seconds.isChecked() is False
                    assert w.chk_clock_show_date.isChecked() is False
                    assert w._clock_color == "#FF375F"
                    assert w.btn_clock_color.text() == "#FF375F"
            finally:
                w.auto_stream_enabled = False
                w.close()
                app.processEvents()
        print("[ok] cfg→tab：split→0 / spectrum→1 / volgrid→2 / lyrics→3 / media→4 / clock→5")

        # tab→cfg 映射 + clock 不改写 audio_style
        win.tab_bar.setCurrentIndex(2)
        win.cb_volume_style.setCurrentIndex(0)  # volgrid
        app.processEvents()
        win.tab_bar.setCurrentIndex(5)
        app.processEvents()
        c = win._collect()
        assert c["view_mode"] == "clock" and c["audio_style"] == "volgrid", c
        assert c["clock_24h"] is True and c["clock_show_seconds"] is True
        assert c["clock_show_date"] is False and c["clock_color"] == "#0A84FF"
        assert c["clock_style"] == "classic" and c["clock_font"] == "auto"
        # clock 页改配置 → 收集生效
        win.chk_clock_24h.setChecked(False)
        win.chk_clock_show_seconds.setChecked(False)
        win.chk_clock_show_date.setChecked(False)
        win._clock_color = "#30D158"
        app.processEvents()
        c2 = win._collect()
        assert c2["view_mode"] == "clock" and c2["clock_24h"] is False
        assert c2["clock_show_seconds"] is False and c2["clock_show_date"] is False
        assert c2["clock_color"] == "#30D158", c2["clock_color"]
        # media tab 4 仍是 media 且保持 audio_style
        win.tab_bar.setCurrentIndex(4)
        app.processEvents()
        cm = win._collect()
        assert cm["view_mode"] == "media" and cm["audio_style"] == "volgrid", cm
        print("[ok] tab→cfg：tab5→clock（不改写 audio_style），tab4→media 仍正确；clock 控件收集生效")

        # 页签可见性：clock 页无颜色面板/裁切预览，显示预览标题「预览」
        win.tab_bar.setCurrentIndex(5)
        app.processEvents()
        assert win.page_stack.currentIndex() == 5
        assert win.lbl_preview.isVisibleTo(win) is True
        assert win.crop_widget.isVisibleTo(win) is False
        assert win.lbl_preview_title.text() == "预览"
        assert win.color_panel.isVisibleTo(win) is False
        assert win.chk_clock_24h.isVisibleTo(win) is True
        assert win.chk_clock_show_seconds.isVisibleTo(win) is True
        assert win.chk_clock_show_date.isVisibleTo(win) is True
        assert win.btn_clock_color.isVisibleTo(win) is True
        # media 页仍显示裁切预览
        win.tab_bar.setCurrentIndex(4)
        app.processEvents()
        assert win.lbl_preview.isVisibleTo(win) is False
        assert win.crop_widget.isVisibleTo(win) is True
        assert win.lbl_preview_title.text() == "裁切预览"
        print("[ok] clock 页显示实时预览与时钟配置；media 页仍显示裁切预览")

        # 三个 is_media 判断：_apply_tab_ui / _on_user_change / _on_discrete_change
        calls = []
        orig_refresh = win._refresh_preview_now
        win._refresh_preview_now = lambda: calls.append(1)
        try:
            win.tab_bar.setCurrentIndex(5)
            app.processEvents()
            calls.clear()
            win._on_user_change()
            assert len(calls) == 1, "clock 页 _on_user_change 应刷新预览"
            calls.clear()
            win._on_discrete_change()
            assert len(calls) == 1, "clock 页 _on_discrete_change 应刷新预览"
            win.tab_bar.setCurrentIndex(4)
            app.processEvents()
            calls.clear()
            win._on_user_change()
            assert len(calls) == 0, "media 页 _on_user_change 不应刷新 10fps 预览"
            calls.clear()
            win._on_discrete_change()
            assert len(calls) == 0, "media 页 _on_discrete_change 不应刷新 10fps 预览"
        finally:
            win._refresh_preview_now = orig_refresh
        print("[ok] is_media 三处判断：tab5 时钟刷新预览，tab4 媒体跳过预览（不因第 6 页错位）")

        # 触摸横滑循环 7 个页签（R30 新增 typing 页）
        win.tab_bar.setCurrentIndex(6)
        win._last_mode_swipe_t = 0.0
        win._on_touch_mode_swipe(1)
        app.processEvents()
        assert win.tab_bar.currentIndex() == 0, win.tab_bar.currentIndex()
        win._last_mode_swipe_t = 0.0
        win._on_touch_mode_swipe(-1)
        app.processEvents()
        assert win.tab_bar.currentIndex() == 6, win.tab_bar.currentIndex()
        print("[ok] 触摸横滑按 tab_bar.count() 循环 7 页：6→0→6")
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


# ───────────────────────────── 5. 静态约束 ─────────────────────────────────
def check_static():
    print("\n== 5. 静态约束：无 dev.reset() / clock.py 无网络库 import ==")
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
    # selftest 文案静态检查
    app_src = (ROOT / "gui" / "app.py").read_text(encoding="utf-8")
    assert "[selftest] clock:" in app_src and "共 7 个模式" in app_src
    print("[ok] AST 无 dev.reset()；clock.py 仅本地依赖（无 requests/urllib/socket/http）；selftest 含 clock 文案")


def main() -> int:
    try:
        check_config()
        check_render()
        check_runner()
        check_gui()
        check_static()
    except Exception:
        traceback.print_exc()
        print("\nR26 VERIFY FAILED")
        return 1
    finally:
        _cleanup_test_key()
        for n in ("stream.lock",):
            try:
                p = TMP_DIR / n
                if p.exists():
                    p.unlink()
            except Exception:
                pass
    print("\nALL R26 CHECKS PASSED")
    return 0


if __name__ == "__main__":
    sys.exit(main())
