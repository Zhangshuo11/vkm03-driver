# -*- coding: utf-8 -*-
"""VKM03 R28 验证：性能优化（画面静止自动降帧 + 全链路渲染/转换优化）。

覆盖：
  1. 指纹/整帧复用 / idle 降帧节拍 / 变化恢复全速；
  2. idle 触摸唤醒（mode_swipe ≤50ms 回调、随后恢复 fps）；
  3. auto_idle=False 与 R27 行为一致；
  4. clock 按内容缓存（命中<1ms/跨秒重渲染/上限/neon 单次≤8ms）；
  5. to_uyvy(saturation) 与旧路径误差表（s=0 逐字节一致）；
  6. grab_monitor 新旧转换逐像素一致 + 耗时 profile；
  7. 渲染基准（R27 基线对照）+ 歌词/频谱 R27 像素差；
  8. compileall / AST 无 dev.reset / --render；
  9. GUI 控件（auto_idle/idle_fps）。

用法： python tools/verify_r28_perf.py
"""
from __future__ import annotations

import ast
import datetime
import math
import os
import statistics
import subprocess
import sys
import tempfile
import threading
import time
import traceback

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, REPO)

import numpy as np  # noqa: E402
from PIL import Image, ImageChops, ImageDraw, ImageFilter  # noqa: E402

import vkm03  # noqa: E402
from vkm03 import clock as C  # noqa: E402
from vkm03 import color as color_mod  # noqa: E402
from vkm03 import capture as cap_mod  # noqa: E402
from vkm03 import runner as R  # noqa: E402
from vkm03.config import CONFIG_VERSION, default_config, normalize  # noqa: E402
from vkm03.visualizer import (FullAudioVisualizer, LyricsVisualizer,  # noqa: E402
                              VolGridVisualizer, VolumeCubesVisualizer)
from vkm03.protocol import frame_header  # noqa: E402
from vkm03.color import apply_saturation, to_uyvy  # noqa: E402

OUT_DIR = os.path.join(REPO, "_verify_out")
BASE_DIR = os.path.join(OUT_DIR, "r28_baseline")
NOW = datetime.datetime(2026, 12, 22, 14, 5, 9)
SPEC = [50 + 40 * math.sin(i * 0.3) for i in range(64)]
SNAP = {"level": 65.0, "bass": 55.0, "mid": 60.0, "high": 45.0,
        "spectrum": SPEC}
LYRICS_LINES = [{"t": 5.0 + 10.0 * i,
                 "text": "第%02d句 时光慢慢流过窗前 Lyrics %d" % (i + 1, i + 1)}
                for i in range(14)]
LYR_STATE = {"status": "ok", "track": {"title": "晴天", "artist": "周杰伦"},
             "lines": LYRICS_LINES, "pos": 56.0, "duration": 200.0,
             "synced": True, "playing": True}

# R27 微基准（来自任务书 / cpu_probe/micro_bench.log，供对照）
R27_BASE = {
    "color.apply_saturation": 2.18,
    "capture.rotate_image": 0.57,
    "color.to_uyvy": 3.07,
    "clock.classic": 0.78, "clock.flip": 1.38, "clock.segment": 0.35,
    "clock.dotmatrix": 1.89, "clock.glass": 4.19, "clock.neon": 19.71,
    "capture.grab_monitor": 16.41,
    "visualizer.spectrum": 8.74, "visualizer.cubes": 4.83,
    "visualizer.volgrid": 4.02, "visualizer.lyrics": 7.21,
}


def med_ms(fn, n=15, warm=3):
    for _ in range(warm):
        fn()
    ts = []
    for _ in range(n):
        t = time.perf_counter()
        fn()
        ts.append((time.perf_counter() - t) * 1000.0)
    return statistics.median(ts)


def _diff_stats(a: Image.Image, b: Image.Image):
    aa = np.asarray(a.convert("RGB"), dtype=np.int16)
    bb = np.asarray(b.convert("RGB"), dtype=np.int16)
    d = np.abs(aa - bb)
    return float(d.mean()), int(d.max())


# ─────────────────────────── fake 面板 / 触摸 ───────────────────────────────
class FakePanel:
    build_calls = 0
    frames: list[tuple[float, bytes]] = []
    lock = threading.Lock()

    @classmethod
    def reset(cls):
        cls.build_calls = 0
        cls.frames = []

    def __init__(self, **kw):
        self.header = frame_header(360, 960)
        self.width = 360
        self.height = 960

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def build_frame(self, physical, saturation: float = 0.0) -> bytes:
        FakePanel.build_calls += 1
        return to_uyvy(physical, 960, 360, saturation=saturation)

    def show_bytes(self, frame: bytes):
        with FakePanel.lock:
            FakePanel.frames.append((time.perf_counter(), bytes(frame)))


class FakeTouchMon:
    def __init__(self):
        self._acts = []
        self._lock = threading.Lock()
        self.configured = {}
        self.poll_times = []

    def configure(self, **kw):
        self.configured.update(kw)

    def poll_actions(self):
        with self._lock:
            self.poll_times.append(time.perf_counter())
            out, self._acts = self._acts, []
        return out

    def has_pending_actions(self):
        with self._lock:
            return bool(self._acts)

    def add(self, act: dict):
        with self._lock:
            self._acts.append(dict(act))

    def snapshot(self):
        return {"connected": True, "events": 0, "actions": 0,
                "stats": {"hswipes": 0, "mode_swipes": 0}}

    def start(self, *a, **k):
        return self

    def stop(self, *a, **k):
        pass

    def close(self, *a, **k):
        pass


# ─────────────────────────── 1/2/3：runner 降帧 ────────────────────────────
def check_runner_idle():
    print("\n== 1. 画面静止自动降帧：指纹/整帧复用/节拍/变化恢复 ==")
    old_panel = vkm03.Vkm03Panel
    old_resolve = C._resolve_now
    vkm03.Vkm03Panel = FakePanel
    C._resolve_now = lambda now=None: NOW
    try:
        FakePanel.reset()
        cfg = normalize({"view_mode": "clock", "clock_style": "classic",
                         "clock_show_seconds": False, "fps": 30,
                         "auto_idle": True, "idle_fps": 5})
        logs = []
        res = R.StreamSession(cfg, on_log=logs.append, seconds=0.9).run()
        frames = list(FakePanel.frames)
        assert res["auto_idle"] is True and res["idle_fps"] == 5.0
        assert len(frames) >= 4, len(frames)
        uniq = {b for _t, b in frames}
        assert len(uniq) == 1, "静止帧字节必须逐字节一致，unique=%d" % len(uniq)
        assert res["idle_frames"] == len(frames) - 1, (res["idle_frames"], len(frames))
        assert res["idle_enter_count"] == 1, res["idle_enter_count"]
        assert FakePanel.build_calls == 1, FakePanel.build_calls
        gaps = [(frames[i + 1][0] - frames[i][0]) * 1000.0
                for i in range(len(frames) - 1)]
        idle_gaps = gaps[-3:]
        assert all(120 <= g <= 360 for g in idle_gaps), idle_gaps
        # 后 0.5s 窗口帧数 ≈ idle_fps * t
        t_end = frames[-1][0]
        n_win = sum(1 for t, _b in frames if t_end - 0.5 <= t <= t_end)
        assert 2 <= n_win <= 6, n_win
        assert any("静止降帧" in s and "idle_frames=" in s for s in logs), logs[-2:]
        print("[ok] 静止：frames=%d builds=%d idle_frames=%d idle_enter=%d "
              "gaps=%s byte-identical=True"
              % (len(frames), FakePanel.build_calls, res["idle_frames"],
                 res["idle_enter_count"], [round(g) for g in gaps]))

        # 切样式（update_cfg 热更新）→ 内容变化且恢复全速（1s hold）
        FakePanel.reset()
        cfg2 = dict(cfg)
        s2 = R.StreamSession(cfg2, seconds=1.15)
        t_update = {}

        def _do_update():
            t_update["t"] = time.perf_counter()
            nc = dict(cfg2)
            nc["clock_style"] = "flip"
            s2.update_cfg(nc)
        tt = threading.Timer(0.45, _do_update)
        tt.start()
        res2 = s2.run()
        tt.cancel()
        fr2 = list(FakePanel.frames)
        tu = t_update.get("t", 0.0)
        after = [(t, b) for t, b in fr2 if t >= tu]
        before_bytes = [b for t, b in fr2 if t < tu]
        assert before_bytes and after, (len(before_bytes), len(after))
        assert any(b != before_bytes[0] for _t, b in after), "切样式后帧内容未更新"
        win = [(t, b) for t, b in after if t <= tu + 0.55]
        assert len(win) >= 10, "切样式后 0.55s 仅 %d 帧" % len(win)
        print("[ok] 切样式热更新：帧内容更新，更新后 0.55s 内 %d 帧（≈fps 全速）"
              % len(win))

        # 时钟走秒（内容变化）→ idle 期间 ≤idle 节拍内检测并更新帧内容
        FakePanel.reset()
        state = {"dt": NOW}

        def _res_now(now=None):
            return state["dt"]
        C._resolve_now = _res_now
        cfg3 = normalize({"view_mode": "clock", "clock_style": "classic",
                          "clock_show_seconds": True, "fps": 30,
                          "auto_idle": True, "idle_fps": 5})
        s3 = R.StreamSession(cfg3, seconds=0.95)
        t_tick = {}

        def _tick():
            t_tick["t"] = time.perf_counter()
            state["dt"] = NOW + datetime.timedelta(seconds=1)
        tt2 = threading.Timer(0.40, _tick)
        tt2.start()
        res3 = s3.run()
        tt2.cancel()
        fr3 = list(FakePanel.frames)
        ttk = t_tick.get("t", 0.0)
        assert res3["idle_enter_count"] >= 1
        changed = [(t, b) for t, b in fr3 if t > ttk and b != fr3[0][1]]
        assert changed, "时钟走秒后帧内容未更新"
        assert changed[0][0] - ttk <= 0.35, "走秒更新延迟 %.3fs" % (changed[0][0] - ttk)
        print("[ok] 时钟走秒：idle 中 %.0fms 内检测变化并推新帧（帧内容更新）"
              % ((changed[0][0] - ttk) * 1000.0))

        # auto_idle=False：每帧完整管线、无复用、不降帧
        print("\n== 2. auto_idle=False（与 R27 行为一致） ==")
        FakePanel.reset()
        C._resolve_now = lambda now=None: NOW
        cfg4 = normalize({"view_mode": "clock", "clock_style": "classic",
                          "clock_show_seconds": False, "fps": 30,
                          "auto_idle": False, "idle_fps": 5})
        res4 = R.StreamSession(cfg4, seconds=0.5).run()
        fr4 = list(FakePanel.frames)
        assert res4["idle_frames"] == 0 and res4["idle_enter_count"] == 0
        assert FakePanel.build_calls == len(fr4), (FakePanel.build_calls, len(fr4))
        assert len(fr4) >= 8, len(fr4)
        print("[ok] auto_idle=False：frames=%d builds=%d idle_frames=0（完整管线未跳过）"
              % (len(fr4), FakePanel.build_calls))
    finally:
        vkm03.Vkm03Panel = old_panel
        C._resolve_now = old_resolve


# ─────────────────────────── 1b：全分辨率内容指纹精度 ───────────────────────
def check_fingerprint_precision():
    print("\n== 1b. 全分辨率内容指纹精度（单像素可检出） ==")
    fp = R._frame_fingerprint
    base = Image.new("RGB", (960, 360), (20, 20, 20))
    a = base.copy()
    b = base.copy()
    assert fp(a) == fp(b), "同一帧指纹应相同"

    dot = a.copy()
    dot.putpixel((100, 100), (255, 255, 255))
    assert fp(a) != fp(dot), "单像素白点未检出"

    l1 = a.copy()
    l1.paste((255, 255, 255), (100, 50, 101, 250))
    l2 = a.copy()
    l2.paste((255, 255, 255), (101, 50, 102, 250))
    assert fp(l1) != fp(l2), "1px 白线平移 1px 未检出"

    dark = a.copy()
    dark.putpixel((100, 100), (25, 25, 25))
    assert fp(a) != fp(dark), "暗像素 +5 未检出"

    cfg_sec = normalize({"view_mode": "clock", "clock_style": "classic",
                         "clock_show_seconds": True})
    c1 = C.render_clock(960, 360, now=datetime.datetime(2026, 12, 22, 14, 5, 9), cfg=cfg_sec)
    c2 = C.render_clock(960, 360, now=datetime.datetime(2026, 12, 22, 14, 5, 10), cfg=cfg_sec)
    assert fp(c1) != fp(c2), "真实时钟帧跨秒未检出"
    ms = med_ms(lambda: fp(c1), n=25)
    # R29：空闲实测 ~0.7ms；测试机并发负载下中位数偶有抖动，门限放宽到 1.2ms（仍 ≤1 帧预算）。
    assert ms <= 1.2, "全分辨率指纹 %.3fms > 1.2ms" % ms
    print("[ok] 同一帧相同；单像素白点/1px 白线平移/暗像素+5/时钟跨秒均检出；"
          "median=%.3fms（≤1.2ms，空闲 ~0.7ms）" % ms)


# ─────────────────────────── 2b：idle 触摸唤醒 ──────────────────────────────
def check_idle_touch():
    print("\n== 3. idle 降帧期间触摸唤醒（tap 不唤醒 / mode_swipe 唤醒 / 歌词窥探） ==")
    old_panel = vkm03.Vkm03Panel
    old_start = R._start_touch
    old_resolve = C._resolve_now
    vkm03.Vkm03Panel = FakePanel
    C._resolve_now = lambda now=None: NOW
    mon = FakeTouchMon()
    R._start_touch = lambda cfg, on_log=None: (mon, None)  # noqa: ARG005
    try:
        FakePanel.reset()
        hits = []
        cfg = normalize({"view_mode": "clock", "clock_style": "classic",
                         "clock_show_seconds": False, "fps": 30,
                         "auto_idle": True, "idle_fps": 5,
                         "touch_enabled": "on"})

        def on_swipe(d):
            hits.append((time.perf_counter(), d))
        s = R.StreamSession(cfg, seconds=2.0,
                            on_mode_swipe=on_swipe)
        t_inj = {}

        def _inject_tap():
            t_inj["tap"] = time.perf_counter()
            mon.add({"type": "tap", "x": 10, "y": 10})

        def _inject_swipe():
            t_inj["swipe"] = time.perf_counter()
            mon.add({"type": "mode_swipe", "dir": 1})
        t1 = threading.Timer(0.45, _inject_tap)
        t2 = threading.Timer(1.10, _inject_swipe)
        t1.start()
        t2.start()
        res = s.run()
        t1.cancel()
        t2.cancel()
        tap_t = t_inj.get("tap", 0.0)
        # tap 后 0.6s 内：仍为 idle 节拍（≤6 帧）、无 mode_swipe 回调、idle 等待仍在轮询触摸
        fr = list(FakePanel.frames)
        n_tap_win = sum(1 for t, _b in fr if tap_t <= t <= tap_t + 0.6)
        polls_tap_win = sum(1 for t in mon.poll_times if tap_t <= t <= tap_t + 0.6)
        swipe_t = t_inj.get("swipe", float("inf"))
        assert not [1 for t, _d in hits if t < swipe_t - 0.02], "tap 不应触发 mode_swipe 回调"
        assert n_tap_win <= 6, "tap 误唤醒：0.6s 内 %d 帧" % n_tap_win
        assert polls_tap_win >= 20, "tap 期间 idle 轮询不足：%d 次" % polls_tap_win
        assert hits, "idle 状态未收到 mode_swipe 回调"
        hit_t, hit_d = hits[0]
        lat = hit_t - t_inj.get("swipe", hit_t)
        assert hit_d == 1 and lat <= 0.050, (hit_d, lat)
        n_after = sum(1 for t, _b in fr if hit_t <= t <= hit_t + 0.5)
        assert n_after >= 10, "触摸唤醒后 0.5s 仅 %d 帧" % n_after
        assert res["idle_enter_count"] >= 1
        print("[ok] clock idle 注入 tap：无回调、0.6s 内仅 %d 帧（idle 节拍），轮询 %d 次"
              % (n_tap_win, polls_tap_win))
        print("[ok] clock idle 注入 mode_swipe：回调延迟 %.1fms（≤50ms），随后 0.5s 内 %d 帧恢复全速"
              % (lat * 1000.0, n_after))

        # 歌词模式：idle 窥探 has_pending_actions，不消费队列（留给 _merge_touch_state）
        cfg_ly = normalize({"view_mode": "full_audio", "audio_style": "lyrics",
                            "touch_enabled": "on"})
        ses = R.StreamSession(cfg_ly, on_log=lambda _s: None)
        fake = type("T", (), {
            "pending": [{"type": "tap", "x": 1, "y": 2}],
            "has_pending_actions": lambda self: bool(self.pending),
            "poll_actions": lambda self: (_ for _ in ()).throw(
                AssertionError("lyrics 窥探不应消费队列")),
        })()
        ses._touch_active = True
        ses._touch_mon = fake
        ses._touch_handler = object()
        ret = ses._poll_touch_now()
        assert ret is True and len(fake.pending) == 1, (ret, len(fake.pending))
        print("[ok] 歌词模式 idle：has_pending_actions 窥探返回 True，队列未消费")
    finally:
        vkm03.Vkm03Panel = old_panel
        R._start_touch = old_start
        C._resolve_now = old_resolve


# ─────────────────────────── 4：clock 缓存/霓虹 ────────────────────────────
def _render_neon_r27(w, h, cur, opts):
    """R27 原始 neon：全分辨率 2 层 GaussianBlur；用于像素差/前后预览。"""
    img = C._draw_background(w, h)
    d = ImageDraw.Draw(img)
    color = opts["color"]
    show_date = bool(opts.get("clock_show_date")) and cur is not None
    groups, suffix = C._clock_digits(cur, opts)
    time_text = C.CLOCK_MSG_TIME_UNAVAILABLE if cur is None else ":".join(groups)
    ratio = 0.66 if show_date else 0.70
    font, tw, th, bb, _size = C._fit_text(d, time_text, opts, "neon", w, h,
                                          ratio, max_w_ratio=0.92, bold=True)
    if tw > w:
        return C.placeholder_frame(w, h)
    cy = h * (0.43 if show_date else 0.50)
    tx = w / 2.0 - tw / 2.0 - bb[0]
    ty = cy - th / 2.0 - bb[1]
    glow = Image.new("RGB", (w, h), (0, 0, 0))
    ImageDraw.Draw(glow).text((tx, ty), time_text, font=font, fill=color)
    g1 = glow.filter(ImageFilter.GaussianBlur(radius=max(4, int(round(h * 0.040)))))
    g2 = glow.filter(ImageFilter.GaussianBlur(radius=max(2, int(round(h * 0.014)))))
    img = ImageChops.add(ImageChops.add(img, g1), g2)
    d = ImageDraw.Draw(img)
    d.text((tx, ty), time_text, font=font, fill=C._mix(color, (255, 255, 255), 0.28))
    C._draw_suffix(d, suffix, opts, w, h, "neon", color)
    C._draw_date(d, cur, opts, w, h, "neon", color)
    return img


def check_clock_cache_neon():
    print("\n== 4. clock 按内容缓存 + neon 降本 ==")
    cfg = normalize({"clock_style": "neon", "clock_show_date": False})
    C._CLOCK_CACHE.clear()
    im1 = C.render_clock(960, 360, now=NOW, cfg=cfg)
    t0 = time.perf_counter()
    im2 = C.render_clock(960, 360, now=NOW, cfg=cfg)
    hit_ms = (time.perf_counter() - t0) * 1000.0
    assert hit_ms < 1.0, hit_ms
    assert im1.tobytes() == im2.tobytes()
    im3 = C.render_clock(960, 360, now=NOW + datetime.timedelta(seconds=1), cfg=cfg)
    assert im1.tobytes() != im3.tobytes()
    print("[ok] 缓存命中 %.2fms(<1ms)、内容一致；跨秒重渲染画面不同" % hit_ms)

    # 缓存上限 ≤8
    C._CLOCK_CACHE.clear()
    for i in range(12):
        c = normalize({"clock_style": "classic"})
        C.render_clock(960, 360, now=NOW + datetime.timedelta(seconds=i), cfg=c)
    assert len(C._CLOCK_CACHE) <= 8, len(C._CLOCK_CACHE)
    print("[ok] 缓存上限：连续 12 个不同内容后 len=%d（≤8）" % len(C._CLOCK_CACHE))

    # neon 单次（清缓存）耗时 + 与 R27 旧实现像素差/预览
    C._CLOCK_CACHE.clear()
    C.render_clock(960, 360, now=NOW, cfg=cfg)

    def _neon_once():
        C._CLOCK_CACHE.clear()
        return C.render_clock(960, 360, now=NOW, cfg=cfg)
    neon_ms = med_ms(_neon_once, n=11, warm=2)
    assert neon_ms <= 8.0, "neon 单次 %.2fms > 8ms" % neon_ms
    C._CLOCK_CACHE.clear()
    new_im = C.render_clock(960, 360, now=NOW, cfg=cfg)
    opts = C._clock_opts(cfg)
    old_im = _render_neon_r27(960, 360, NOW, opts)
    mean_d, max_d = _diff_stats(old_im, new_im)
    os.makedirs(OUT_DIR, exist_ok=True)
    old_p = os.path.join(OUT_DIR, "r28_neon_before.png")
    new_p = os.path.join(OUT_DIR, "r28_neon_after.png")
    old_im.save(old_p)
    new_im.save(new_p)
    print("[ok] neon 单次 %.2fms（R27 基线 %.2fms，目标 ≤8ms）；与旧版像素差 mean=%.2f max=%d；"
          "预览 %s / %s"
          % (neon_ms, R27_BASE["clock.neon"], mean_d, max_d, old_p, new_p))


# ─────────────────────────── 5：饱和度合并进 YUV ──────────────────────────
def check_to_uyvy_saturation():
    print("\n== 5. to_uyvy(saturation) 与旧路径误差 ==")
    frames = []
    frames.append(("clock", C.render_clock(
        960, 360, now=NOW, cfg=normalize({"clock_style": "classic"}))))
    frames.append(("spectrum", FullAudioVisualizer().render(
        960, 360, SNAP, normalize({"view_mode": "full_audio",
                                   "audio_style": "spectrum"}), 1.0)))
    yy, xx = np.mgrid[0:360, 0:960]
    grad = np.stack([40 + xx * 150 // 959, 30 + yy * 140 // 359,
                     15 + xx * 100 // 959], axis=2).astype(np.uint8)
    frames.append(("gradient", Image.fromarray(grad, "RGB")))
    placed = False
    for name, im in frames:
        o0 = to_uyvy(im, 960, 360)
        n0 = to_uyvy(im, 960, 360, saturation=0.0)
        assert o0 == n0, "%s saturation=0 未逐字节一致" % name
        s = 0.15
        old = to_uyvy(apply_saturation(im, s), 960, 360)
        new = to_uyvy(im, 960, 360, saturation=s)
        a = np.frombuffer(old, np.uint8).astype(np.int16)
        b = np.frombuffer(new, np.uint8).astype(np.int16)
        d = np.abs(a - b)
        mean_d, max_d = float(d.mean()), int(d.max())
        assert mean_d <= 2.0 and max_d <= 6, (name, s, mean_d, max_d)
        print("[ok] %s s=%.2f：mean=%.3f LSB max=%d LSB（≤2/≤6）；"
              "s=0 逐字节一致" % (name, s, mean_d, max_d))
        placed = True
    assert placed
    # 新路径耗时（单次转换，含饱和度）对照
    im = frames[1][1]
    t_new = med_ms(lambda: to_uyvy(im, 960, 360, saturation=0.15), n=15)
    t_old = med_ms(lambda: to_uyvy(apply_saturation(im, 0.15), 960, 360), n=15)
    print("[ok] 合并后单帧 to_uyvy(s=0.15)=%.2fms vs 旧路径(apply_saturation+to_uyvy)=%.2fms"
          % (t_new, t_old))


# ─────────────────────────── 6：grab_monitor 优化 profile ───────────────────
def check_capture():
    print("\n== 6. 分屏抓屏：raw BGRA→RGB 路径逐像素一致 & profile ==")
    rng = np.random.default_rng(28)
    raw = rng.integers(0, 256, (1080, 1920, 4), dtype=np.uint8).tobytes()
    size = (1920, 1080)
    old_im = cap_mod._bgra_to_image_pil(size, raw)
    new_im = cap_mod._bgra_to_image_numpy(size, raw)
    assert old_im.mode == "RGB" and old_im.size == size
    assert old_im.tobytes() == new_im.tobytes(), "新旧 raw→RGB 转换不逐像素一致"
    t_pil = med_ms(lambda: cap_mod._bgra_to_image_pil(size, raw), n=15)
    t_np = med_ms(lambda: cap_mod._bgra_to_image_numpy(size, raw), n=15)
    print("[ok] 固定 raw BGRA 1920×1080：新旧转换逐像素一致；PIL BGRX=%.2fms，numpy=%.2fms"
          % (t_pil, t_np))
    # 实际抓屏 profile（桌面不可抓/远程锁屏时跳过，不判失败）
    try:
        import mss
        with mss.mss() as sct:
            mon = sct.monitors[1]
            shot = sct.grab(mon)
            size2 = shot.size
            raw2 = shot.bgra
        t_grab = med_ms(lambda: sct.grab(mon), n=7, warm=2)
        t_conv = med_ms(lambda: cap_mod._bgra_to_image_pil(size2, raw2), n=15)
        t_total = med_ms(lambda: cap_mod.grab_monitor(1), n=7, warm=2)
        print("[ok] 实际抓屏 %dx%d：sct.grab≈%.2fms，PIL 转换≈%.2fms，grab_monitor≈%.2fms"
              "（R27 基线 %.2fms；sct.grab 本身占主导，保留旧 C 路径，numpy 更慢已放弃）"
              % (size2[0], size2[1], t_grab, t_conv, t_total,
                 R27_BASE["capture.grab_monitor"]))
    except Exception as exc:
        print("[skip] 当前桌面无法抓屏 profile（%s: %s）；已保留 R27 旧实现并验证转换一致"
              % (type(exc).__name__, exc))


# ─────────────────────────── 7：渲染基准 + 像素差 ──────────────────────────
def check_render_benchmark():
    print("\n== 7. 渲染基准（R27 基线对照）与 R27 像素差 ==")
    for st in ("classic", "flip", "segment", "neon", "dotmatrix", "glass"):
        cfg = normalize({"clock_style": st, "clock_show_seconds": True})

        def _once(c=cfg):
            C._CLOCK_CACHE.clear()
            return C.render_clock(960, 360, now=NOW, cfg=c)
        ms = med_ms(_once, n=9, warm=2)
        print("  clock.%-9s %6.2fms  (R27 %5.2fms)" % (st, ms, R27_BASE["clock." + st]))
        if st != "neon":
            assert ms <= 8.0, (st, ms)

    im = C.render_clock(960, 360, now=NOW,
                        cfg=normalize({"clock_style": "classic"}))
    fp_ms = med_ms(lambda: R._frame_fingerprint(im), n=25)
    assert fp_ms <= 1.2, "指纹 %.3fms > 1.2ms" % fp_ms
    print("  fingerprint           %.3fms (全分辨率，目标 ≤1.2ms，空闲 ~0.7ms)" % fp_ms)

    vcfg_full = normalize({"view_mode": "full_audio", "audio_style": "spectrum",
                           "audio_palette": "gradient"})
    vz = FullAudioVisualizer()
    vz.render(960, 360, SNAP, vcfg_full, 1.0)
    sp_ms = med_ms(lambda: vz.render(960, 360, SNAP, vcfg_full, 1.0), n=15)
    assert sp_ms <= 6.0, "spectrum %.2fms > 6.0ms" % sp_ms
    print("  spectrum              %.2fms (R27 %.2fms, 目标 ≤6.0ms)"
          % (sp_ms, R27_BASE["visualizer.spectrum"]))

    vc = VolumeCubesVisualizer()
    vc.render(960, 360, SNAP, vcfg_full, 1.0)
    cube_ms = med_ms(lambda: vc.render(960, 360, SNAP, vcfg_full, 1.0), n=15)
    vg = VolGridVisualizer()
    vg.render(960, 360, SNAP, vcfg_full, 1.0)
    grid_ms = med_ms(lambda: vg.render(960, 360, SNAP, vcfg_full, 1.0), n=15)
    assert cube_ms <= 7.0 and grid_ms <= 6.0, (cube_ms, grid_ms)
    print("  volume_cubes          %.2fms (R27 %.2fms, 不劣化)"
          % (cube_ms, R27_BASE["visualizer.cubes"]))
    print("  volgrid               %.2fms (R27 %.2fms, 不劣化)"
          % (grid_ms, R27_BASE["visualizer.volgrid"]))

    lcfg = normalize({"view_mode": "full_audio", "audio_style": "lyrics",
                      "audio_palette": "gradient"})
    vl = LyricsVisualizer()
    vl.render(960, 360, LYR_STATE, SNAP, lcfg, 1.0)
    ly_ms = med_ms(lambda: vl.render(960, 360, LYR_STATE, SNAP, lcfg, 1.0), n=15)
    assert ly_ms <= 5.5, "lyrics %.2fms > 5.5ms" % ly_ms
    # 变化 t 场景（唱片旋转）也给出实测
    vl2 = LyricsVisualizer()
    vl2.render(960, 360, LYR_STATE, SNAP, lcfg, 0.0)
    phase = {"t": 0.0}

    def _adv():
        phase["t"] += 0.033
        return vl2.render(960, 360, LYR_STATE, SNAP, lcfg, phase["t"])
    adv_ms = med_ms(_adv, n=15)
    print("  lyrics(有歌词)        %.2fms (R27 %.2fms, 目标 ≤5.5ms)；推进t %.2fms"
          % (ly_ms, R27_BASE["visualizer.lyrics"], adv_ms))

    # 与 R27 基线图（本目录 r28_baseline/*.png，改动前采集）做像素差
    pairs = [("spectrum", FullAudioVisualizer().render(960, 360, SNAP, vcfg_full, 1.0)),
             ("cubes", VolumeCubesVisualizer().render(960, 360, SNAP, vcfg_full, 1.0)),
             ("volgrid", VolGridVisualizer().render(960, 360, SNAP, vcfg_full, 1.0)),
             ("lyrics_same", LyricsVisualizer().render(960, 360, LYR_STATE, SNAP, lcfg, 1.0))]
    for name, cur_im in pairs:
        bp = os.path.join(BASE_DIR, name + ".png")
        if os.path.isfile(bp):
            old_im = Image.open(bp).convert("RGB")
            if name == "lyrics_same":
                # R30：歌词页背景取消分区，恢复全幅混色（与 R27 全宽泛光一致）；
                # 因此整个歌词区（含 x∈[331,451]）都应与 R27 基线几乎逐字节一致，
                # 仅 R28 快速路径 ~1 LSB 舍入差 —— 证明取消分区 + 字体回退未破坏排版。
                old_full = old_im.crop((331, 0, 960, 360))
                cur_full = cur_im.crop((331, 0, 960, 360))
                old_stable = old_im.crop((451, 0, 960, 360))
                cur_stable = cur_im.crop((451, 0, 960, 360))
                mean_full, max_full = _diff_stats(old_full, cur_full)
                mean_d, max_d = _diff_stats(old_stable, cur_stable)
                print("  vs R27 基线 %-13s 全歌词区 mean=%.4f/max=%d；稳定区(x≥451) mean=%.4f/max=%d"
                      % (name, mean_full, max_full, mean_d, max_d))
                # 全歌词区与 R27 几乎逐字节一致（R30 全幅混色，仅 ~1 LSB 舍入）
                assert mean_full <= 0.3 and max_full <= 2, ("全歌词区渲染回归", mean_full, max_full)
                assert mean_d <= 0.3 and max_d <= 2, ("稳定区歌词渲染回归", mean_d, max_d)
            else:
                mean_d, max_d = _diff_stats(old_im, cur_im)
                print("  vs R27 基线 %-13s mean=%.4f LSB max=%d LSB" % (name, mean_d, max_d))
        else:
            print("  [skip] 缺少 R27 基线图 %s" % bp)


# ─────────────────────────── 8：静态/编译/--render ─────────────────────────
def check_static_and_render():
    print("\n== 8. compileall / AST 无 dev.reset() / --render ==")
    env = dict(os.environ)
    env["QT_QPA_PLATFORM"] = "offscreen"
    r = subprocess.run([sys.executable, "-m", "compileall", "-q", "vkm03", "gui", "tools"],
                       cwd=REPO, capture_output=True, text=True, env=env)
    assert r.returncode == 0, r.stdout + r.stderr
    print("[ok] compileall -q vkm03 gui tools rc=0")

    bad = []
    for root in ("vkm03", "gui", "tools"):
        for dirpath, _dirs, files in os.walk(os.path.join(REPO, root)):
            for fn in files:
                if not fn.endswith(".py"):
                    continue
                fp = os.path.join(dirpath, fn)
                try:
                    tree = ast.parse(open(fp, "r", encoding="utf-8").read(), fp)
                except Exception:
                    continue
                for node in ast.walk(tree):
                    if (isinstance(node, ast.Call)
                            and isinstance(node.func, ast.Attribute)
                            and node.func.attr == "reset"
                            and isinstance(node.func.value, ast.Name)
                            and node.func.value.id == "dev"):
                        bad.append("%s:%d" % (os.path.relpath(fp, REPO), node.lineno))
    assert not bad, "发现 dev.reset(): %s" % bad
    print("[ok] AST 检查：无 dev.reset()")

    out_png = os.path.join(OUT_DIR, "r28_render_check.png")
    cfg_p = os.path.join(OUT_DIR, "r28_render_check.json")
    import json
    with open(cfg_p, "w", encoding="utf-8") as f:
        json.dump(normalize({"view_mode": "clock", "clock_style": "glass"}), f)
    rr = subprocess.run([sys.executable, os.path.join(REPO, "gui", "app.py"),
                         "--render", out_png, "--config", cfg_p],
                        cwd=REPO, capture_output=True, text=True, env=env, timeout=120)
    assert rr.returncode == 0, rr.stdout[-400:] + rr.stderr[-600:]
    im = Image.open(out_png)
    assert im.size == (960, 360), im.size
    print("[ok] 源码 --render rc=0 输出 %s %s" % (im.size, out_png))


# ─────────────────────────── 9：GUI 控件 ───────────────────────────────────
def check_gui():
    print("\n== 9. GUI：静止自动降帧控件/回显/收集 ==")
    try:
        from PySide6 import QtWidgets
    except Exception as exc:
        print("[skip] PySide6 不可用：%s" % exc)
        return
    app = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])
    tmp = tempfile.mkdtemp(prefix="vkm03_r28_gui_")
    old_cfg_env = os.environ.get("VKM03_CONFIG")
    os.environ["VKM03_CONFIG"] = os.path.join(tmp, "config.json")
    win = None
    try:
        import gui.app as app_mod
        win = app_mod.MainWindow()
        win.auto_stream_enabled = False
        win._preview_started = True
        assert win.chk_auto_idle.isChecked() is True
        assert win.sp_idle_fps.minimum() == 1 and win.sp_idle_fps.maximum() == 15
        assert win.sp_idle_fps.singleStep() == 1 and win.sp_idle_fps.value() == 5
        assert win.sp_idle_fps.isEnabled() is True
        win.chk_auto_idle.setChecked(False)
        assert win.sp_idle_fps.isEnabled() is False
        c = win._collect()
        assert c["auto_idle"] is False and c["idle_fps"] == 5.0
        win.chk_auto_idle.setChecked(True)
        win.sp_idle_fps.setValue(8)
        c = win._collect()
        assert c["auto_idle"] is True and abs(c["idle_fps"] - 8.0) < 1e-6
        win.cfg = normalize({"auto_idle": False, "idle_fps": 11})
        win._load_into_widgets()
        assert win.chk_auto_idle.isChecked() is False
        assert win.sp_idle_fps.value() == 11 and win.sp_idle_fps.isEnabled() is False
        print("[ok] chk_auto_idle 默认勾选 / sp_idle_fps 1~15 步进1 默认5；"
              "未勾选禁用；收集与回显双向一致")
    finally:
        try:
            if win is not None:
                win.close()
                win.deleteLater()
                app.processEvents()
        except Exception:
            pass
        if old_cfg_env is None:
            os.environ.pop("VKM03_CONFIG", None)
        else:
            os.environ["VKM03_CONFIG"] = old_cfg_env


def check_config():
    print("\n== 0. config v13：auto_idle / idle_fps ==")
    d = default_config()
    assert CONFIG_VERSION == 14 and d["version"] == 14
    assert d["auto_idle"] is True and d["idle_fps"] == 5.0
    n = normalize({"version": 12, "view_mode": "clock"})
    assert n["version"] == 14 and n["auto_idle"] is True and n["idle_fps"] == 5.0
    assert normalize({"auto_idle": "off"})["auto_idle"] is False
    assert normalize({"auto_idle": "bogus"})["auto_idle"] is True
    assert normalize({"idle_fps": 0})["idle_fps"] == 1.0
    assert normalize({"idle_fps": 99})["idle_fps"] == 15.0
    assert normalize({"idle_fps": "abc"})["idle_fps"] == 5.0
    print("[ok] 默认 auto_idle=True idle_fps=5.0；v12 旧配置补齐；脏值回退/夹紧 1~15")


def main():
    t_all = time.perf_counter()
    print("VKM03 R28 VERIFY: CONFIG_VERSION=%d" % CONFIG_VERSION)
    try:
        assert CONFIG_VERSION == 14, CONFIG_VERSION
        check_config()
        check_runner_idle()
        check_fingerprint_precision()
        check_idle_touch()
        check_clock_cache_neon()
        check_to_uyvy_saturation()
        check_capture()
        check_render_benchmark()
        check_static_and_render()
        check_gui()
    except Exception:
        traceback.print_exc()
        print("\nR28 VERIFY FAILED")
        return 1
    print("\nALL R28 CHECKS PASSED (%.1fs)" % (time.perf_counter() - t_all))
    return 0


if __name__ == "__main__":
    sys.exit(main())
