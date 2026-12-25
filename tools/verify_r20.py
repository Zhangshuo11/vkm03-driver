#!/usr/bin/env python3
"""VKM03 R20 验证：歌词区双击 = 暂停/播放（只测本功能 + 直接相关旧行为）。

覆盖：
  1. GestureEngine 双击识别（合成 HID report / 精确逻辑事件，不碰真实设备与真实播放器）：
     歌词区双击 → 1 个 media_toggle（lx/ly/dt 合理）、play_pauses==1、monitor.snapshot stats；
     单击无动作且 ignored++；间隔 0.46/0.5s 不触发；相距 60px 不触发（第二次成为新待配对）；
     三击只 1 个；双击后再双击共 2 个；长按 0.55s / 位移 20px / 竖滑 / 横滑 / 圆盘滑入歌词区不触发；
     圆盘双击=2 个 track 0 个 media_toggle；右缘双击无动作；非歌词模式 allow_vertical=False 无动作；
     seek_enabled=False / lines_n=0 仍可双击；seek_enabled=False 滑动 acts==[] 且 ignored>=1；
     rotate=ccw 正确；边界 x=331.0/912.0 触发、x=330.9/912.1 不触发。
  2. TouchActionHandler：media_toggle → toggle_fn 1 次、media_fn 0 次、feedback.tap 0 次、
     play_pauses==1、log ok=True；异常/False 失败安全；40 次日志 ≤32；track 回归走 media_fn+tap。
  3. send_play_pause_key：VK=0xB3、down(extended)/up(extended|keyup) 各 1 次；_load_win None/异常 → False。
  4. runner：_start_touch 日志新文案；_stop_touch 日志与 _stream_full_audio res["touch"] 含 play_pauses=；
     _merge_touch_state 收到 media_toggle → toggle_fn 1 次、不崩、返回 state 含 touch。
  5. 日志：_verify_out/r20_verify.log。

用法： python tools/verify_r20.py
"""

from __future__ import annotations

import os
import sys
import threading
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tools"))

from vkm03 import runner as R  # noqa: E402
from vkm03 import touch as T  # noqa: E402
from vkm03.config import default_config, normalize  # noqa: E402
import vkm03  # noqa: E402

import verify_r11 as V11  # noqa: E402

OUT = ROOT / "_verify_out"
OUT.mkdir(parents=True, exist_ok=True)

REL = V11.REL
rep = V11.rep


# ───────────────────────────── 工具 ──────────────────────────────────────────

def phys_of(lx: float, ly: float, rotate: str = "cw"):
    lx, ly = float(lx), float(ly)
    if rotate == "ccw":
        return ly, 959.0 - lx
    return 359.0 - ly, lx


def lrep(lx: float, ly: float, rotate: str = "cw", n: int = 1) -> bytes:
    px, py = phys_of(lx, ly, rotate)
    return rep(px, py, n)


def new_mon(rotate: str = "cw", seek_enabled: bool = True, lines_n: int = 14,
            base: int = 5, allow_vertical: bool = True) -> T.TouchMonitor:
    mon = T.TouchMonitor(rotate=rotate, edge_px=48.0, seek_enabled=seek_enabled,
                         allow_vertical=allow_vertical, reader=object())
    mon.set_lyrics_info(base, lines_n)
    return mon


def feed(mon, frames):
    out = []
    for data, t in frames:
        out.extend(mon.process_report(data, now=t))
    return out


def tap_frames(lx, ly, t_down, press=0.08, rotate="cw"):
    return [(lrep(lx, ly, rotate), t_down), (REL, t_down + press)]


def dtap_frames(lx=600.0, ly=180.0, t0=10.0, press=0.08, gap=0.15, rotate="cw",
                lx2=None, ly2=None):
    """两次轻点：gap = 第二次抬起时刻 − 第一次抬起时刻（秒）。"""
    lx2 = lx if lx2 is None else lx2
    ly2 = ly if ly2 is None else ly2
    up1 = t0 + press
    t2 = up1 + max(0.0, gap - press)
    return tap_frames(lx, ly, t0, press, rotate) + tap_frames(lx2, ly2, t2, press, rotate)


def dtap(mon, **kw):
    return feed(mon, dtap_frames(**kw))


def eframe(lx, ly, phase, t, rotate="cw"):
    """精确逻辑坐标 → GestureEngine 事件（无 12bit 量化误差，用于边界测试）。"""
    px, py = phys_of(lx, ly, rotate)
    return {"x": px, "y": py, "phase": phase, "t": t}


def efeed(engine, frames):
    out = []
    for ev in frames:
        out.extend(engine.feed(ev))
    return out


def e_dtap(engine, lx=600.0, ly=180.0, t0=10.0, press=0.08, gap=0.15, rotate="cw"):
    up1 = t0 + press
    t2 = up1 + max(0.0, gap - press)
    frames = [eframe(lx, ly, "down", t0, rotate), eframe(lx, ly, "up", up1, rotate),
              eframe(lx, ly, "down", t2, rotate), eframe(lx, ly, "up", t2 + press, rotate)]
    return efeed(engine, frames)


def only(acts, kind):
    return [a for a in acts if isinstance(a, dict) and a.get("type") == kind]


# ═════════════════════ 1. GestureEngine 双击识别 ═════════════════════════════

def check_gestures():
    print("\n== 1. GestureEngine 歌词区双击识别（合成 HID report / 精确逻辑事件）==")
    # 1a. 标准双击（lx=600, ly=180，间隔 0.15s，同位置）
    m = new_mon()
    acts = dtap(m)
    mt = only(acts, "media_toggle")
    assert len(mt) == 1 and len(acts) == 1, acts
    a = mt[0]
    assert abs(float(a["lx"]) - 600.0) <= 0.4 and abs(float(a["ly"]) - 180.0) <= 0.4, a
    assert abs(float(a["dt"]) - 0.08) <= 0.02, a
    assert m.engine.stats["play_pauses"] == 1
    assert m.snapshot()["stats"]["play_pauses"] == 1
    assert m.engine.mode == "idle"

    # 1b. 单击 → 无动作且 ignored>=1
    m = new_mon()
    acts = feed(m, tap_frames(600, 180, 10.0))
    assert acts == [] and m.engine.stats["ignored"] >= 1 and m.engine.stats["play_pauses"] == 0

    # 1c. 间隔 0.46s / 0.5s（>DOUBLE_TAP_S=0.45）→ 不触发
    for gap in (0.46, 0.50):
        m = new_mon()
        acts = dtap(m, gap=gap)
        assert only(acts, "media_toggle") == [], (gap, acts)
        assert m.engine.stats["play_pauses"] == 0 and m.engine.stats["ignored"] >= 1

    # 1d. 两次位置相距 60px（>DOUBLE_TAP_DIST=48）→ 不触发；第二次成为新的待配对
    m = new_mon()
    # 第一次 (500,180) → 第二次 (560,180)，相距 60px；第三次在 (562,180) 距第二次 ~2px 应触发
    frames = (tap_frames(500, 180, 10.0)
              + tap_frames(560, 180, 10.23)     # 抬起 10.31，与上次抬起 10.08 差 0.23s
              + tap_frames(562, 180, 10.40))    # 抬起 10.48，与上次 10.31 差 0.17s
    acts = feed(m, frames)
    mt = only(acts, "media_toggle")
    assert len(mt) == 1, acts
    assert abs(float(mt[0]["lx"]) - 562.0) <= 0.5, mt[0]
    assert m.engine.stats["play_pauses"] == 1
    # 单独验证 60px 两击（无第三击）不触发
    m = new_mon()
    acts = feed(m, tap_frames(500, 180, 10.0) + tap_frames(560, 180, 10.23))
    assert only(acts, "media_toggle") == [] and m.engine.stats["ignored"] >= 2

    # 1e. 三击 → 只 1 个 media_toggle
    m = new_mon()
    frames = (tap_frames(600, 180, 10.0) + tap_frames(600, 180, 10.23)
              + tap_frames(600, 180, 10.46))
    acts = feed(m, frames)
    assert len(only(acts, "media_toggle")) == 1, acts
    assert m.engine.stats["play_pauses"] == 1 and m.engine.stats["ignored"] >= 1

    # 1f. 双击后再等 0.5s 再双击 → 共 2 个
    # 第一组：按 10.00/抬 10.08、按 10.15/抬 10.23；等 0.5s 第二组：按 10.73/抬 10.81、按 10.88/抬 10.96
    m = new_mon()
    frames = dtap_frames(t0=10.0) + dtap_frames(t0=10.73)
    acts = feed(m, frames)
    assert len(only(acts, "media_toggle")) == 2, acts
    assert m.engine.stats["play_pauses"] == 2

    # 1g. 长按 0.55s → 不触发；按下后移动 20px 再抬起 → 不触发
    m = new_mon()
    acts = feed(m, tap_frames(600, 180, 10.0, press=0.55))
    assert only(acts, "media_toggle") == [] and acts == []
    assert m.engine.stats["ignored"] >= 1
    m = new_mon()
    frames = [(lrep(600, 180), 10.0), (lrep(600, 160), 10.04), (lrep(600, 160), 10.08)]
    # 注意 ly 变化 20 逻辑 px：物理移动；用 lrep 精确到位
    acts = feed(m, frames)
    assert only(acts, "media_toggle") == [], acts

    # 1h. 竖滑滚动或横滑后再单击 → 不触发（且滚动/横滑会清空之前待配对）
    m = new_mon()
    frames = (tap_frames(600, 180, 10.0)
              + [(lrep(600, 180), 10.15), (lrep(600, 150), 10.19),
                 (lrep(600, 120), 10.23), (REL, 10.27)]
              + tap_frames(600, 180, 10.38))   # 抬 10.46 与首击抬 10.08 差 0.38 ≤0.45
    acts = feed(m, frames)
    assert only(acts, "media_toggle") == [], acts
    assert only(acts, "lyrics_scroll") and m.engine.stats["play_pauses"] == 0
    m = new_mon()
    frames = (tap_frames(600, 180, 10.0)
              + [(lrep(600, 180), 10.15), (lrep(680, 180), 10.19), (REL, 10.23)]
              + tap_frames(600, 180, 10.30))   # 抬 10.38 与首击抬 10.08 差 0.30 ≤0.45
    acts = feed(m, frames)
    assert only(acts, "media_toggle") == [], acts
    assert only(acts, "mode_swipe") and m.engine.stats["play_pauses"] == 0

    # 1i. 圆盘按下后滑进歌词区抬起 → 不触发（先清待配对，且不产生 media_toggle）
    m = new_mon()
    frames = (tap_frames(600, 180, 10.0)
              + [(lrep(150, 180), 10.15), (lrep(600, 180), 10.19), (REL, 10.23)]
              + tap_frames(600, 180, 10.30))
    acts = feed(m, frames)
    assert only(acts, "media_toggle") == [], acts
    m = new_mon()
    acts = feed(m, [(lrep(150, 180), 10.0), (lrep(600, 180), 10.04), (REL, 10.08)])
    assert only(acts, "media_toggle") == [] and m.engine.stats["play_pauses"] == 0

    # 1j. 圆盘双击（lx=150）→ 2 个 track、0 个 media_toggle；右缘双击（lx=940）→ 无动作
    m = new_mon()
    acts = feed(m, tap_frames(150, 180, 10.0) + tap_frames(150, 180, 10.23))
    assert len(only(acts, "track")) == 2 and only(acts, "media_toggle") == [], acts
    assert m.engine.stats["play_pauses"] == 0 and m.engine.stats["taps"] == 2
    m = new_mon()
    acts = feed(m, tap_frames(940, 180, 10.0) + tap_frames(940, 180, 10.23))
    assert only(acts, "media_toggle") == [] and acts == [], acts

    # 1k. 非歌词模式 allow_vertical=False 歌词区双击 → 无动作（无 media_toggle/竖滑/点击）
    m = new_mon(allow_vertical=False)
    acts = dtap(m)
    assert acts == [] and m.engine.stats["play_pauses"] == 0, acts

    # 1l. seek_enabled=False / lines_n=0 仍可双击；seek_enabled=False 滑动仍忽略
    m = new_mon(seek_enabled=False)
    acts = dtap(m)
    assert len(only(acts, "media_toggle")) == 1 and m.engine.stats["play_pauses"] == 1, acts
    m = new_mon(seek_enabled=False)
    acts = feed(m, [(lrep(600, 250), 10.0), (lrep(600, 210), 10.04),
                    (lrep(600, 160), 10.08), (REL, 10.12)])
    assert acts == [] and m.engine.stats["ignored"] >= 1
    m = new_mon(lines_n=0, base=0)
    acts = dtap(m)
    assert len(only(acts, "media_toggle")) == 1 and m.engine.stats["play_pauses"] == 1, acts
    assert m.engine.stats["no_lyrics"] >= 2, m.engine.stats

    # 1m. rotate=ccw 歌词区双击同样触发
    m = new_mon(rotate="ccw")
    acts = dtap(m, rotate="ccw")
    mt = only(acts, "media_toggle")
    assert len(mt) == 1 and abs(float(mt[0]["lx"]) - 600.0) <= 0.4, acts
    assert m.engine.stats["play_pauses"] == 1

    # 1n. 边界：x=331.0 / 912.0 属于歌词区触发；x=330.9(圆盘) / x=912.1(右缘) 不触发
    for lx, expect in ((331.0, True), (912.0, True), (330.9, False), (912.1, False)):
        eng = T.GestureEngine(rotate="cw", seek=True, allow_vertical=True)
        eng.set_lyrics_info(5, 14)
        acts = e_dtap(eng, lx=lx, ly=180.0)
        mt = only(acts, "media_toggle")
        if expect:
            assert len(mt) == 1, (lx, acts)
            assert abs(float(mt[0]["lx"]) - lx) <= 0.01, (lx, mt[0])
        else:
            assert mt == [], (lx, acts)
            if lx == 330.9:
                assert len(only(acts, "track")) == 2, (lx, acts)
        assert (eng.stats["play_pauses"] == 1) is expect, (lx, eng.stats)

    # 越界（逻辑范围外）不产生 media_toggle
    eng = T.GestureEngine(rotate="cw", seek=True, allow_vertical=True)
    eng.set_lyrics_info(5, 14)
    acts = e_dtap(eng, lx=-5.0, ly=180.0)
    assert only(acts, "media_toggle") == [], acts

    print("[ok] GestureEngine：双击→恰好 1 个 media_toggle（lx/ly/dt 正确，play_pauses=1 且同步到 "
          "monitor.snapshot stats）；单击 ignored++ 无动作；0.46/0.5s 与 60px 不触发（第二次成新待配对）；"
          "三击只 1 个；再双击共 2 个；长按/位移 20px/竖滑/横滑/圆盘滑入均不触发；"
          "圆盘双击=2 track、右缘无动作、非歌词模式无动作；seek off/无歌词仍双击；ccw 正确；"
          "边界 331/912 触发、330.9/912.1 不触发")


# ═════════════════════ 2. TouchActionHandler ══════════════════════════════════

class FakeFeedback:
    def __init__(self):
        self.tap_calls = []
        self.vol_calls = 0
        self.seek_calls = 0

    def tap(self, side=None, now=None):
        self.tap_calls.append((side, now))

    def volume(self, *a, **k):
        self.vol_calls += 1

    def seek(self, *a, **k):
        self.seek_calls += 1

    def scroll(self, *a, **k):
        pass

    def state(self, now=None):
        return {"disc": {"spin": 0.0, "age": 0.0}}


class FakeVolume:
    def __init__(self, v=0.5):
        self.v = v

    def get(self):
        return self.v

    def set(self, v):
        self.v = v
        return True

    def step(self, up):
        return True

    def close(self):
        pass


def check_handler():
    print("\n== 2. TouchActionHandler：media_toggle → toggle_fn（不切歌/不转圆盘/不动音量）==")
    calls = {"toggle": 0, "media": 0}

    def fake_toggle():
        calls["toggle"] += 1
        return True

    def fake_media(d):
        calls["media"] += 1
        return True

    fb = FakeFeedback()
    h = T.TouchActionHandler(volume=FakeVolume(), media_fn=fake_media, feedback=fb,
                             toggle_fn=fake_toggle)
    h.apply([{"type": "media_toggle", "lx": 600.0, "ly": 180.0, "dt": 0.08}], now=12.0)
    assert calls["toggle"] == 1 and calls["media"] == 0, calls
    assert fb.tap_calls == [] and fb.seek_calls == 0 and fb.vol_calls == 0, fb.tap_calls
    assert h.play_pauses == 1 and len(h.play_pause_log) == 1
    # R29：旧字段 ok/t 保持兼容，新增字段追加在后（attempts/confirmed/reason/done）
    ent0 = h.play_pause_log[0]
    assert ent0["ok"] is True and ent0["t"] == 12.0, h.play_pause_log
    for _k in ("attempts", "confirmed", "reason", "done"):
        assert _k in ent0, ent0
    assert ent0["reason"] == "no_state" and ent0["confirmed"] is False
    assert h.tracks == 0 and h.seeks == 0 and h.volume_events == 0

    # toggle 抛异常 → 不崩、play_pauses 仍 +1、ok=False、last_error 有内容
    calls["toggle"] = 0

    def boom_toggle():
        calls["toggle"] += 1
        raise RuntimeError("toggle boom")

    h2 = T.TouchActionHandler(volume=FakeVolume(), media_fn=fake_media, feedback=fb,
                              toggle_fn=boom_toggle)
    h2.apply([{"type": "media_toggle", "lx": 600.0, "ly": 180.0, "dt": 0.08}], now=13.0)
    assert calls["toggle"] == 1 and calls["media"] == 0
    assert h2.play_pauses == 1 and h2.play_pause_log[-1]["ok"] is False
    assert "RuntimeError" in h2.last_error and "toggle boom" in h2.last_error, h2.last_error

    # toggle 返回 False → 不崩、play_pauses +1、ok=False
    h3 = T.TouchActionHandler(volume=FakeVolume(), media_fn=fake_media, feedback=fb,
                              toggle_fn=lambda: False)
    h3.apply([{"type": "media_toggle", "lx": 600.0, "ly": 180.0, "dt": 0.08}], now=14.0)
    assert h3.play_pauses == 1
    e3 = h3.play_pause_log[-1]
    assert e3["ok"] is False and e3["t"] == 14.0 and e3["attempts"] == 1, e3

    # 连续 40 次 → play_pause_log 长度 ≤32（保留最近 32 条）
    h4 = T.TouchActionHandler(volume=FakeVolume(), media_fn=fake_media, feedback=fb,
                              toggle_fn=fake_toggle)
    for i in range(40):
        h4.apply([{"type": "media_toggle", "lx": 600.0, "ly": 180.0, "dt": 0.08}],
                 now=20.0 + i)
    assert h4.play_pauses == 40 and len(h4.play_pause_log) == 32, len(h4.play_pause_log)
    assert h4.play_pause_log[0]["t"] == 20.0 + 8 and h4.play_pause_log[-1]["t"] == 20.0 + 39

    # "track" 仍走 media_fn + feedback.tap（回归）
    calls["media"] = 0
    fb2 = FakeFeedback()
    ht = T.TouchActionHandler(volume=FakeVolume(), media_fn=fake_media, feedback=fb2,
                              toggle_fn=fake_toggle)
    ht.apply([{"type": "track", "dir": 1, "lx": 150.0, "ly": 180.0, "dt": 0.08}], now=30.0)
    assert calls["media"] == 1 and len(fb2.tap_calls) == 1 and ht.tracks == 1
    assert ht.play_pauses == 0
    print("[ok] TouchActionHandler：media_toggle → toggle_fn 1 次、media_fn 0 次、feedback.tap 0 次、"
          "play_pauses=1、log ok/t 兼容（R29 追加 attempts/confirmed/reason/done）；异常/返回 False 安全"
          "（play_pauses 仍 +1）；40 次日志截断为 32；track 仍走 media_fn+feedback.tap")


# ═════════════════════ 3. send_play_pause_key ════════════════════════════════

def check_send_play_pause_key():
    print("\n== 3. send_play_pause_key：VK_MEDIA_PLAY_PAUSE=0xB3 keybd_event ==")
    kcalls = []

    class FakeUser32:
        def keybd_event(self, vk, scan, flags, extra):
            kcalls.append((int(vk), int(scan), int(flags), int(extra)))

    orig = T._load_win
    try:
        T._load_win = lambda: {"user32": FakeUser32()}
        ok = T.send_play_pause_key()
        assert ok is True
        assert T.VK_MEDIA_PLAY_PAUSE == 0xB3
        # down：VK=0xB3 flags=EXTENDEDKEY(1)；up：flags=EXTENDEDKEY|KEYUP(3)
        assert kcalls == [(0xB3, 0, 1, 0), (0xB3, 0, 3, 0)], kcalls

        T._load_win = lambda: None
        assert T.send_play_pause_key() is False

        class BoomUser32:
            def keybd_event(self, *a):
                raise OSError("keybd boom")

        T._load_win = lambda: {"user32": BoomUser32()}
        assert T.send_play_pause_key() is False
    finally:
        T._load_win = orig
    print("[ok] send_play_pause_key：VK=0xB3、down(extended) + up(extended|keyup) 各 1 次、返回 True；"
          "_load_win=None / user32 抛异常 → False")


# ═════════════════════ 4. runner 集成 ═════════════════════════════════════════

class FakeRunnerMon:
    """runner 打桩用：不含真实设备；可配置 snapshot stats 与 actions。"""

    def __init__(self, **kw):
        self.kwargs = kw
        self.started = False
        self.stopped = False
        self.actions = []
        self.lyrics_info = []
        self.play_pauses = 0

    def start(self):
        self.started = True
        return True

    def stop(self, timeout=2.0):
        self.stopped = True

    def poll_actions(self):
        a = list(self.actions)
        self.actions = []
        return a

    def set_lyrics_info(self, idx, n):
        self.lyrics_info.append((idx, n))

    def snapshot(self):
        return {"connected": True, "events": 8, "actions": 3, "error": "",
                "stats": {"taps": 1, "swipes": 0, "hswipes": 0, "mode_swipes": 0,
                          "play_pauses": 2, "scrolls": 1, "seeks": 0}}


class FakeCtrl:
    def __init__(self, *a, **k):
        self.closed = False

    def close(self):
        self.closed = True


class FakeHandler:
    def __init__(self):
        self.seeks = 0
        self.closed = False

    def last_seek_summary(self):
        return "-"

    def close(self):
        self.closed = True


def runner_cfg(**kw):
    c = default_config()
    c.update(view_mode="full_audio", audio_style="lyrics", touch_enabled="on",
             touch_seek="on", touch_volume_edge=48, rotate="cw")
    c.update(kw)
    return normalize(c)


def check_runner():
    print("\n== 4. runner：_start_touch 日志 / _stop_touch 与 res['touch'] 含 play_pauses / _merge_touch_state ==")
    orig_mon, orig_ctrl = R.touch_mod.TouchMonitor, R.seek_mod.SeekController
    created = {}

    def fake_mon(**kw):
        m = FakeRunnerMon(**kw)
        created["mon"] = m
        return m

    def fake_ctrl(*a, **k):
        c = FakeCtrl()
        created["ctrl"] = c
        return c

    try:
        R.touch_mod.TouchMonitor = fake_mon
        R.seek_mod.SeekController = fake_ctrl
        logs = []
        cfg = runner_cfg()
        mon, h = R._start_touch(cfg, logs.append)
        assert mon is not None and h is not None and mon.started
        joined = "\n".join(logs)
        for needle in ("歌词区双击=暂停/播放", "iOS 音量条",
                       "歌词区上下滑=滚动歌词并播放该句", "点圆盘任意处=下一曲"):
            assert needle in joined, (needle, joined)
        assert isinstance(h, T.TouchActionHandler)
        # touch_seek=off 时启动日志仍含「歌词区双击=暂停/播放」（双击不依赖 seek 开关）
        logs_off = []
        R._start_touch(runner_cfg(touch_seek="off"), logs_off.append)
        assert "歌词区双击=暂停/播放" in "\n".join(logs_off), logs_off

        # _stop_touch 最终日志含 play_pauses=2（FakeMonitor snapshot stats）
        logs2 = []
        R._stop_touch(mon, FakeHandler(), logs2.append)
        s2 = "\n".join(logs2)
        for needle in ("taps=1", "hswipes=0", "mode_swipes=0", "play_pauses=2",
                       "scrolls=1", "seeks=0", "last_seek=-"):
            assert needle in s2, (needle, s2)
        assert mon.stopped is True
    finally:
        R.touch_mod.TouchMonitor = orig_mon
        R.seek_mod.SeekController = orig_ctrl

    # _merge_touch_state：FakeMonitor 产出 media_toggle → handler.toggle_fn 1 次、不崩、含 touch
    st0 = {"status": "ok", "pos": 56.0, "duration": 200.0, "playing": True,
           "track": {"title": "测试", "artist": "歌手"}, "lines": []}
    toggles = []
    fb = FakeFeedback()
    h = T.TouchActionHandler(volume=FakeVolume(), media_fn=lambda d: True, feedback=fb,
                             toggle_fn=lambda: (toggles.append(1) or True))
    fm = FakeRunnerMon()
    fm.actions = [{"type": "media_toggle", "lx": 600.0, "ly": 180.0, "dt": 0.08}]
    out = R._merge_touch_state(st0, fm, h, 50.0)
    assert toggles == [1] and h.play_pauses == 1, (toggles, h.play_pauses)
    assert out is not st0 and "touch" in out and fb.tap_calls == []
    # 真实 TouchMonitor 双击 → _merge_touch_state 端到端（合成 report，不碰设备）
    real_mon = new_mon()
    real_toggles = []
    fb_real = FakeFeedback()
    rh = T.TouchActionHandler(volume=FakeVolume(), media_fn=lambda d: True,
                              feedback=fb_real,
                              toggle_fn=lambda: (real_toggles.append(1) or True))
    # 注入两击 report
    for data, t in dtap_frames():
        real_mon.process_report(data, now=t + 50.0)
    out2 = R._merge_touch_state(st0, real_mon, rh, 60.0)
    assert real_toggles == [1] and rh.play_pauses == 1 and "touch" in out2
    assert fb_real.tap_calls == [], "media_toggle 不应触发圆盘转圈反馈"
    assert rh.media_fn is not None and real_mon.snapshot()["stats"]["play_pauses"] == 1

    # _stream_full_audio 的 res["touch"] 含 play_pauses=（mock 面板/音频/歌词/触摸，不碰真设备）
    class FakePanel:
        def __init__(self, **kw):
            self.header = bytes.fromhex("ff000000001683c0")
            self.shown = 0

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def build_frame(self, physical):
            return b"\x00" * 16

        def show_bytes(self, frame):
            self.shown += 1

    class FakeAudio:
        def snapshot(self):
            return {"level": 50.0, "peak": 60.0, "bass": 40.0, "mid": 50.0,
                    "high": 30.0, "source": "fake", "device": "fake"}

    class FakeLyricsMon:
        def snapshot(self):
            return dict(st0)

    class FakeTouchStream:
        def snapshot(self):
            return {"connected": True, "events": 8, "actions": 3, "error": "",
                    "stats": {"taps": 1, "swipes": 0, "hswipes": 0, "mode_swipes": 0,
                              "play_pauses": 2, "scrolls": 1, "seeks": 0}}

        def poll_actions(self):
            return []

        def set_lyrics_info(self, idx, n):
            pass

    orig_panel = vkm03.Vkm03Panel
    logs3 = []
    try:
        vkm03.Vkm03Panel = FakePanel
        stop_ev = threading.Event()
        res = R._stream_full_audio(runner_cfg(), logs3.append, stop_ev, 0.05,
                                   FakeAudio(), lyrics_mon=FakeLyricsMon(),
                                   touch_mon=FakeTouchStream(),
                                   touch_handler=T.TouchActionHandler(
                                       volume=FakeVolume(), media_fn=lambda d: True,
                                       toggle_fn=lambda: True))
    finally:
        vkm03.Vkm03Panel = orig_panel
    assert res.get("mode") == "full_audio" and res.get("audio_style") == "lyrics", res
    touch_s = res.get("touch", "")
    for needle in ("enabled=on", "taps=1", "mode_swipes=0", "play_pauses=2", "scrolls=1",
                   "seeks=0", "last_seek=-"):
        assert needle in touch_s, (needle, touch_s)
    print("[ok] runner：_start_touch 日志含「歌词区双击=暂停/播放」「iOS 音量条」"
          "「歌词区上下滑=滚动歌词并播放该句」（seek off 亦含双击文案）；_stop_touch 最终日志含 "
          "play_pauses=2 且保留旧字段；_merge_touch_state 收到 media_toggle → toggle_fn 1 次、"
          "返回 state 含 touch（真实 TouchMonitor 合成 report 端到端 1 次）；"
          "_stream_full_audio res['touch'] 含 play_pauses=2")


# ───────────────────────────── 入口 ──────────────────────────────────────────

class _Tee:
    def __init__(self, stream, path):
        self.stream = stream
        self.fh = open(path, "w", encoding="utf-8")

    def write(self, s):
        self.stream.write(s)
        try:
            self.fh.write(s)
            self.fh.flush()
        except Exception:
            pass
        return len(s)

    def flush(self):
        self.stream.flush()
        try:
            self.fh.flush()
        except Exception:
            pass

    def close(self):
        try:
            self.fh.close()
        except Exception:
            pass


def main() -> int:
    log_path = OUT / "r20_verify.log"
    tee = _Tee(sys.stdout, log_path)
    sys.stdout = tee
    t0 = time.perf_counter()
    try:
        print("VKM03 R20 验证：歌词区双击 = 暂停/播放")
        check_gestures()
        check_handler()
        check_send_play_pause_key()
        check_runner()
        print("\nALL R20 CHECKS PASSED（%.1fs）" % (time.perf_counter() - t0))
        return 0
    finally:
        sys.stdout = tee.stream
        tee.close()


if __name__ == "__main__":
    sys.exit(main())
