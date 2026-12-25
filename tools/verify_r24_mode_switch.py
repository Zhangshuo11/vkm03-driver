#!/usr/bin/env python3
"""VKM03 R24 验证：模式切换丝滑化（热切换，不重启推流）+ 触摸语义热配置 + GUI 热更新。

不依赖真机设备：mock Vkm03Panel / mock 音频/歌词/触摸监视器即可运行。
覆盖：
  1. runner.StreamSession 热切换：split / spectrum / volgrid / volume_cubes / lyrics / media
     面板 connect 仅 1 次、close 仅 1 次（stop 时）；每次 update_cfg→新模式首帧写出 ≤150ms
     （首次 media ≤500ms）；切换期间相邻写帧最大间隔、切换后帧率；快速连续 20 次切换；
     音频/歌词/触摸监视器只创建 1 次不重建；触摸 allow_vertical/seek_enabled 随模式更新。
  2. 真实 TouchMonitor.configure + mock reader 报告注入：非歌词模式只认横滑；歌词模式
     竖滑/点圆盘/音量生效；切回非歌词后竖滑不再产生动作，语义不串。
  3. GUI：MainWindow 页签切换走 StreamWorker.update_cfg 热更新（不重启、不等待 350ms）；
     滑块仍走 350ms 防抖；真实 StreamWorker 热切换写 lifecycle [MODE_SWITCH]。
  4. 源码/回归：无 dev.reset()；单实例 Mutex 逻辑；verify_r23 仍全过；--render 960×360。

用法： python tools/verify_r24_mode_switch.py
"""

from __future__ import annotations

import ast
import ctypes
import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import traceback
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
OUT = ROOT / "_verify_out"
OUT.mkdir(parents=True, exist_ok=True)
os.environ["QT_QPA_PLATFORM"] = "offscreen"
TMP_CFG_DIR = OUT / "r24_tmp"
TMP_CFG_DIR.mkdir(parents=True, exist_ok=True)
TMP_CFG = TMP_CFG_DIR / "config.json"
os.environ["VKM03_CONFIG"] = str(TMP_CFG)
os.environ["VKM03_AUTOSTART_KEY"] = r"Software\VKM03R24Test\Run"
os.environ["VKM03_AUTOSTART_VALUE"] = "VKM03R24Test"

from PIL import Image, ImageDraw  # noqa: E402

from vkm03.config import default_config, normalize, save_config  # noqa: E402
from vkm03.protocol import frame_header  # noqa: E402
from vkm03 import runner as R  # noqa: E402
from vkm03 import touch as T  # noqa: E402
from vkm03 import audio as audio_mod  # noqa: E402
from vkm03 import lyrics as lyrics_mod  # noqa: E402


def _cleanup_test_key():
    try:
        import winreg
        for sub in (r"Software\VKM03R24Test\Run", r"Software\VKM03R24Test"):
            try:
                if "\\Run" in sub:
                    with winreg.OpenKey(winreg.HKEY_CURRENT_USER, sub, 0,
                                        winreg.KEY_SET_VALUE) as k:
                        try:
                            winreg.DeleteValue(k, "VKM03R24Test")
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


# ───────────────────────────── mock 组件 ────────────────────────────────────
class FakePanel:
    connects = 0
    closes = 0
    frames: list[dict] = []
    lock = threading.Lock()
    mode_fn = None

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
        mode = ""
        if FakePanel.mode_fn is not None:
            try:
                mode = str(FakePanel.mode_fn() or "")
            except Exception:
                mode = ""
        return ("%.9f|%s" % (time.perf_counter(), mode)).encode("utf-8")

    def show_bytes(self, frame):
        try:
            s = frame.decode("utf-8")
            bt_s, mode = s.split("|", 1)
            bt = float(bt_s)
        except Exception:
            bt, mode = 0.0, ""
        with FakePanel.lock:
            FakePanel.frames.append({"build": bt, "show": time.perf_counter(),
                                     "mode": mode})


class FakeAudio:
    starts = 0
    stops = 0

    def __init__(self, *a, **k):
        self.snap = {"level": 55.0, "peak": 70.0, "bass": 45.0, "mid": 30.0,
                     "high": 20.0, "spectrum": [50.0] * 64,
                     "source": "mock", "device": "mock"}

    def start(self):
        FakeAudio.starts += 1
        return self

    def stop(self, timeout: float = 1.5):
        FakeAudio.stops += 1

    def snapshot(self):
        return dict(self.snap)

    def last_error(self):
        return None


class FakeLyrics:
    starts = 0
    stops = 0
    cfg_updates = 0

    def __init__(self, cfg=None, *a, **k):
        self.cfg = dict(cfg or {})
        self.snap = {"status": "ok", "source": "mock", "media_source": "mock",
                     "pos": 12.0, "duration": 180.0, "playing": True,
                     "track": {"title": "Mock Song", "artist": "Mock Artist"},
                     "lines": [{"t": 0.0, "text": "hello"}, {"t": 10.0, "text": "world"}]}

    def start(self):
        FakeLyrics.starts += 1
        return self

    def stop(self, timeout: float = 2.0):
        FakeLyrics.stops += 1

    def snapshot(self):
        return dict(self.snap)

    def update_cfg(self, cfg):
        FakeLyrics.cfg_updates += 1
        self.cfg = dict(cfg)


class FakeTouchMonitor:
    starts = 0
    stops = 0
    configure_calls: list[dict] = []

    def __init__(self, **kw):
        self.kwargs = dict(kw)
        self.allow_vertical = bool(kw.get("allow_vertical", True))
        self.seek_enabled = bool(kw.get("seek_enabled", True))
        self.rotate = kw.get("rotate", "cw")
        self.edge_px = float(kw.get("edge_px", 48))
        self.configure_calls = []

    def start(self):
        FakeTouchMonitor.starts += 1
        return True

    def stop(self, timeout: float = 2.0):
        FakeTouchMonitor.stops += 1

    def configure(self, allow_vertical=None, seek_enabled=None, edge_px=None, rotate=None):
        if allow_vertical is not None:
            self.allow_vertical = bool(allow_vertical)
        if seek_enabled is not None:
            self.seek_enabled = bool(seek_enabled)
        if edge_px is not None:
            self.edge_px = float(edge_px)
        if rotate is not None:
            self.rotate = rotate
        rec = {"allow_vertical": self.allow_vertical,
               "seek_enabled": self.seek_enabled}
        self.configure_calls.append(rec)
        FakeTouchMonitor.configure_calls.append(rec)

    def set_lyrics_info(self, index, n_lines):
        pass

    def poll_actions(self):
        return []

    def snapshot(self):
        return {"connected": True, "events": 0, "actions": 0,
                "stats": {"taps": 0, "swipes": 0, "hswipes": 0, "mode_swipes": 0,
                          "play_pauses": 0, "scrolls": 0},
                "error": "", "seek_enabled": self.seek_enabled,
                "allow_vertical": self.allow_vertical}


class DummySeekCtrl:
    def __init__(self, *a, **k):
        self.seeks = 0

    def set_state(self, *a, **k):
        pass

    def current(self, *a, **k):
        return 0.0

    def seek_ratio(self, *a, **k):
        return {"ok": True}

    def seek_to_seconds(self, *a, **k):
        return {"ok": True}

    def close(self):
        pass


def _make_cfg(view_mode="full_audio", audio_style="spectrum", media_path=""):
    c = normalize(default_config())
    c["view_mode"] = view_mode
    c["audio_style"] = audio_style
    c["fps"] = 30.0
    c["refresh"] = 0.5
    c["saturation"] = 0.0
    c["touch_enabled"] = "on"
    c["touch_seek"] = "on"
    if media_path:
        c["media_path"] = media_path
    return normalize(c)


def _wait_until(cond, timeout=2.0, step=0.002):
    t0 = time.perf_counter()
    while time.perf_counter() - t0 < timeout:
        if cond():
            return time.perf_counter() - t0
        time.sleep(step)
    return None


# ───────────────────────────── 1. 会话热切换 ─────────────────────────────────
def check_session_hot_switch():
    print("\n== 1. StreamSession 热切换（mock 面板 / mock 监视器） ==")
    tmp_media = TMP_CFG_DIR / "r24_test.png"
    img = Image.new("RGB", (640, 240), (30, 90, 160))
    ImageDraw.Draw(img).rectangle([40, 40, 300, 200], fill=(220, 120, 60))
    img.save(tmp_media)

    # 合成桌面（不依赖当前桌面内容/速度），毛玻璃仍走真实 build_backdrop
    desk = Image.new("RGB", (1920, 1080), (80, 90, 110))
    d = ImageDraw.Draw(desk)
    d.rectangle([0, 0, 960, 1080], fill=(60, 100, 150))
    d.rectangle([960, 0, 1920, 1080], fill=(130, 90, 140))

    FakePanel.connects = 0
    FakePanel.closes = 0
    FakePanel.frames = []
    FakeAudio.starts = FakeAudio.stops = 0
    FakeLyrics.starts = FakeLyrics.stops = FakeLyrics.cfg_updates = 0
    FakeTouchMonitor.starts = FakeTouchMonitor.stops = 0
    FakeTouchMonitor.configure_calls = []

    orig = (R._panel_cls, R.grab_monitor, audio_mod.AudioMonitor,
            lyrics_mod.LyricsMonitor, T.TouchMonitor, R.seek_mod.SeekController)
    R._panel_cls = lambda: FakePanel
    R.grab_monitor = lambda *a, **k: desk
    audio_mod.AudioMonitor = FakeAudio
    lyrics_mod.LyricsMonitor = FakeLyrics
    T.TouchMonitor = FakeTouchMonitor
    R.seek_mod.SeekController = DummySeekCtrl

    switches = []
    logs = []
    cfg0 = _make_cfg("full_audio", "spectrum")
    sess = R.StreamSession(cfg0, on_log=logs.append,
                           on_mode_switch=lambda msg: switches.append(msg))
    FakePanel.mode_fn = lambda: sess.snapshot()["mode_key"]
    res_box = {}
    th = threading.Thread(target=lambda: res_box.setdefault("res", sess.run()),
                          name="r24-session-test", daemon=True)
    th.start()
    try:
        assert _wait_until(lambda: len(FakePanel.frames) >= 3, 3.0) is not None, \
            "mock 会话未启动/未出帧"
        assert FakePanel.connects == 1, FakePanel.connects
        assert FakePanel.closes == 0, "推流中面板不应关闭"
        assert FakeAudio.starts == 1 and FakeAudio.stops == 0, (FakeAudio.starts, FakeAudio.stops)
        assert FakeTouchMonitor.starts == 1 and FakeTouchMonitor.stops == 0
        assert FakeLyrics.starts == 0, "初始 spectrum 不应启动歌词监视器"
        print("[ok] 初始 full_audio/spectrum：面板 connect=1、close=0；音频/触摸各启动 1 次")

        seq = [
            ("full_audio", "volgrid", 150.0),
            ("full_audio", "volume_cubes", 150.0),
            ("full_audio", "lyrics", 150.0),
            ("split", "spectrum", 150.0),
            ("media", "spectrum", 500.0),
            ("full_audio", "spectrum", 150.0),
            ("split", "spectrum", 150.0),
            ("full_audio", "lyrics", 150.0),
            ("full_audio", "volume_cubes", 150.0),
        ]
        latencies = []
        for mode, style, limit_ms in seq:
            c = _make_cfg(mode, style, media_path=str(tmp_media) if mode == "media" else "")
            with FakePanel.lock:
                n0 = len(FakePanel.frames)
            exp_key = ("full_audio/%s" % style) if mode == "full_audio" else mode
            t0 = time.perf_counter()
            assert sess.update_cfg(c) is True
            # 新模式首帧：按 build_frame 时记录的会话模式匹配（排除在途旧帧）
            deadline = time.perf_counter() + 2.0
            first = None
            while time.perf_counter() < deadline:
                with FakePanel.lock:
                    cand = [f for f in FakePanel.frames[n0:]
                            if f["build"] >= t0 and f["mode"] == exp_key]
                if cand:
                    first = cand[0]
                    break
                time.sleep(0.002)
            assert first is not None, "切换 %s/%s 后 2s 内未写出新模式帧" % (mode, style)
            dt_ms = (first["show"] - t0) * 1000.0
            latencies.append(dt_ms)
            assert sess.snapshot()["mode_key"] == exp_key, (sess.snapshot(), exp_key)
            assert dt_ms <= limit_ms, "切换 %s/%s 首帧 %.1fms > %.0fms" % (mode, style, dt_ms, limit_ms)
            # 切换后帧数持续增长
            n_after = len(FakePanel.frames)
            assert _wait_until(lambda: len(FakePanel.frames) >= n_after + 3, 1.5) is not None, \
                "切换 %s/%s 后帧数未持续增长" % (mode, style)
            # 监视器不重建
            assert FakePanel.connects == 1 and FakePanel.closes == 0
            assert FakeAudio.starts == 1 and FakeAudio.stops == 0, (FakeAudio.starts, FakeAudio.stops)
            assert FakeTouchMonitor.starts == 1 and FakeTouchMonitor.stops == 0
            assert FakeLyrics.starts <= 1 and FakeLyrics.stops == 0
            if mode == "full_audio" and style == "lyrics":
                assert FakeLyrics.starts == 1, "首次进入歌词应启动且仅启动一次"
            print("[ok] 切到 %-18s 首帧 %6.1fms（≤%.0fms） 当前=%s 帧数=%d 监视器: audio=%d lyrics=%d touch=%d"
                  % (exp_key, dt_ms, limit_ms, sess.snapshot()["mode_key"],
                     len(FakePanel.frames), FakeAudio.starts, FakeLyrics.starts,
                     FakeTouchMonitor.starts))
        assert all("from=" in m and "to=" in m and "elapsed_ms=" in m for m in switches), switches
        assert any("to=full_audio/lyrics" in m for m in switches), switches
        assert any("to=split" in m for m in switches), switches
        assert any("to=media" in m for m in switches), switches
        # 触摸配置：进入歌词时 allow_vertical=True/seek_enabled=True；离开后回到 False/False
        assert any(c["allow_vertical"] and c["seek_enabled"]
                   for c in FakeTouchMonitor.configure_calls), FakeTouchMonitor.configure_calls
        last_cfg = FakeTouchMonitor.configure_calls[-1]
        assert not last_cfg["allow_vertical"] and not last_cfg["seek_enabled"], last_cfg
        assert FakeLyrics.cfg_updates >= 1
        print("[ok] 触摸 configure 随模式更新（歌词 True/True，非歌词 False/False，仅 1 个监视器实例）；"
              "音频/歌词/触摸均未重建")

        # 切换期间相邻写帧最大间隔（最近几次切换窗口）
        with FakePanel.lock:
            ts = [f["show"] for f in FakePanel.frames]
        gaps = [(ts[i + 1] - ts[i]) * 1000.0 for i in range(len(ts) - 1)]
        max_gap = max(gaps) if gaps else 0.0
        # 切换后 1 秒窗口平均帧率（取最近 1s）
        with FakePanel.lock:
            recent = [f["show"] for f in FakePanel.frames
                      if f["show"] >= time.perf_counter() - 1.0]
        if len(recent) >= 2:
            win_fps = (len(recent) - 1) / max(1e-6, recent[-1] - recent[0])
        else:
            win_fps = 0.0
        print("[ok] 全程相邻写帧最大间隔 %.1fms（≤120ms）；最近 1s 平均帧率 %.1f fps（≥28）"
              % (max_gap, win_fps))
        assert max_gap <= 120.0, "相邻写帧最大间隔 %.1fms > 120ms" % max_gap
        assert win_fps >= 28.0, "切换后 1s 平均帧率 %.1f < 28fps" % win_fps

        # 连续快速切换 20 次：不崩/不卡死/最终模式正确
        rapid_t0 = time.perf_counter()
        target_modes = [("full_audio", "volgrid"), ("full_audio", "volume_cubes"),
                        ("full_audio", "lyrics"), ("full_audio", "spectrum")]
        last_key = sess.snapshot()["mode_key"]
        for i in range(20):
            mode, style = target_modes[i % len(target_modes)]
            c = _make_cfg(mode, style)
            assert sess.update_cfg(c) is True
            last_key = "full_audio/%s" % style
            time.sleep(0.015)
        assert _wait_until(lambda: sess.snapshot()["mode_key"] == last_key, 1.5) is not None, \
            "20 次快速切换后最终模式未收敛：%s vs %s" % (sess.snapshot()["mode_key"], last_key)
        rapid_ms = (time.perf_counter() - rapid_t0) * 1000.0
        assert th.is_alive() and not sess.stop_event.is_set(), "20 次快速切换后会话线程异常退出"
        assert rapid_ms <= 3000.0, "20 次快速切换耗时 %.1fms > 3s" % rapid_ms
        assert FakePanel.connects == 1 and FakePanel.closes == 0
        print("[ok] 连续快速切换 20 次：耗时 %.0fms，最终模式=%s，会话存活、面板仍 connect=1/close=0"
              % (rapid_ms, sess.snapshot()["mode_key"]))

        # 停止：面板只 close 1 次、监视器全部停止、无残留线程；stop_event 立即打断循环
        n_before_stop = len(FakePanel.frames)
        t_stop0 = time.perf_counter()
        sess.stop_event.set()
        th.join(4.0)
        stop_ms = (time.perf_counter() - t_stop0) * 1000.0
        assert not th.is_alive(), "stop_event 后会话线程未退出"
        assert stop_ms <= 1000.0, "热切换后 stop_event 退出耗时 %.1fms > 1s" % stop_ms
        res = res_box.get("res") or {}
        assert FakePanel.connects == 1 and FakePanel.closes == 1, \
            (FakePanel.connects, FakePanel.closes)
        assert FakeAudio.stops == 1, FakeAudio.stops
        assert FakeLyrics.starts == 1 and FakeLyrics.stops == 1, (FakeLyrics.starts, FakeLyrics.stops)
        assert FakeTouchMonitor.starts == 1 and FakeTouchMonitor.stops == 1
        assert res.get("frames", 0) >= len(FakePanel.frames) - 1 and res.get("frames", 0) > 0, res
        assert res.get("switch_count", 0) >= len(seq), res
        assert res.get("errors") == 0 and res.get("mode_key") == last_key, res
        print("[ok] 停止会话：stop_event 后 %.1fms 退出（≤1000ms）；面板 connect=1/close=1；"
              "音频/歌词/触摸各 stop=1；结果 mode_key=%s frames=%d switch_count=%d errors=%d"
              % (stop_ms, res.get("mode_key"), res.get("frames"), res.get("switch_count"),
                 res.get("errors")))
        print("     切换首帧延迟(ms)：%s" % ", ".join("%.1f" % x for x in latencies))
    finally:
        FakePanel.mode_fn = None
        try:
            sess.stop_event.set()
        except Exception:
            pass
        (R._panel_cls, R.grab_monitor, audio_mod.AudioMonitor,
         lyrics_mod.LyricsMonitor, T.TouchMonitor, R.seek_mod.SeekController) = orig


# ───────────────────────────── 2. 触摸语义热配置 ─────────────────────────────
def _raw_report(raw_x: int, raw_y: int, n: int = 1, size: int = 32) -> bytes:
    rx = int(max(0, min(65535, raw_x)))
    ry = int(max(0, min(65535, raw_y)))
    body = bytes([0x01, int(n) & 0xFF, 0x00,
                  rx & 0xFF, (rx >> 8) & 0xFF, ry & 0xFF, (ry >> 8) & 0xFF])
    return body + b"\x00" * max(0, size - len(body))


def _rep(x_px: float, y_px: float, n: int = 1) -> bytes:
    rx = int(round(float(x_px) / 360.0 * 4095.0))
    ry = int(round(float(y_px) / 960.0 * 4095.0))
    return _raw_report(rx, ry, n)


def _lrep(lx: float, ly: float) -> bytes:
    """逻辑坐标 (960x360) → 物理坐标 report（cw 旋转）。"""
    px = (360.0 - 1.0) - float(ly)
    py = float(lx)
    return _rep(px, py)


_REL = bytes([0x01, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00]) + b"\x00" * 24


def _feed(mon, pts, t0=10.0, dt=0.05):
    acts = []
    for i, (lx, ly) in enumerate(pts):
        if isinstance(lx, bytes):
            data = lx
        else:
            data = _lrep(lx, ly)
        acts.extend(mon.process_report(data, now=t0 + i * dt))
    acts.extend(mon.process_report(_REL, now=t0 + len(pts) * dt))
    return acts


def check_touch_configure():
    print("\n== 2. 真实 TouchMonitor.configure + mock reader 注入（语义不串） ==")
    mon = T.TouchMonitor(reader=object(), rotate="cw", allow_vertical=False,
                         seek_enabled=False)
    mon.set_lyrics_info(2, 10)
    # 非歌词：竖滑/点圆盘无动作，横滑正常
    assert not _feed(mon, [(600, 200), (600, 170), (600, 130), (600, 130)], t0=10.0), "非歌词不应有竖滑动作"
    assert not _feed(mon, [(180, 180), (180, 180)], t0=12.0), "非歌词点圆盘不应切歌"
    assert not _feed(mon, [(930, 200), (930, 170), (930, 130), (930, 130)], t0=14.0), "非歌词右缘不应调音量"
    h = _feed(mon, [(480, 180), (450, 180), (430, 180), (430, 180)], t0=16.0)
    assert any(a.get("type") == "mode_swipe" and a.get("dir") == 1 for a in h), h

    # configure → 歌词语义：竖滑/点圆盘/音量生效，横滑仍正常
    mon.configure(allow_vertical=True, seek_enabled=True)
    sn = mon.snapshot()
    assert sn.get("allow_vertical") is True and sn.get("seek_enabled") is True, sn
    assert mon.engine.allow_vertical is True and mon.engine.seek_enabled is True
    mon.set_lyrics_info(2, 10)
    lyr = _feed(mon, [(600, 200), (600, 170), (600, 130), (600, 130)], t0=20.0)
    assert any(a.get("type") == "lyrics_scroll" for a in lyr), lyr
    assert not any(a.get("type") == "mode_swipe" for a in lyr), lyr
    tap = _feed(mon, [(180, 180), (180, 180)], t0=22.0)
    assert any(a.get("type") == "track" for a in tap), tap
    edge = _feed(mon, [(930, 200), (930, 170), (930, 130), (930, 130)], t0=24.0)
    assert any(a.get("type") == "volume" for a in edge), edge
    h2 = _feed(mon, [(480, 180), (450, 180), (430, 180), (430, 180)], t0=26.0)
    assert any(a.get("type") == "mode_swipe" and a.get("dir") == 1 for a in h2), h2

    # 切回非歌词：竖滑/点圆盘不再产生动作，横滑正常（语义不串）
    mon.configure(allow_vertical=False, seek_enabled=False)
    sn2 = mon.snapshot()
    assert sn2.get("allow_vertical") is False and sn2.get("seek_enabled") is False, sn2
    assert not _feed(mon, [(600, 200), (600, 170), (600, 130), (600, 130)], t0=30.0), "切回非歌词仍产生竖滑动作"
    assert not _feed(mon, [(180, 180), (180, 180)], t0=32.0), "切回非歌词仍点圆盘切歌"
    h3 = _feed(mon, [(480, 180), (450, 180), (430, 180), (430, 180)], t0=34.0)
    assert any(a.get("type") == "mode_swipe" for a in h3), h3
    print("[ok] TouchMonitor.configure：非歌词仅横滑；歌词竖滑/点圆盘/音量生效；切回非歌词后竖滑不再触发；"
          "同一实例配置不重建线程")


class SessionRealTouchMonitor(T.TouchMonitor):
    """R24b：会话级触摸回归用真实 TouchMonitor（mock reader 无硬件线程）。"""
    instances: list = []

    def __init__(self, **kw):
        super().__init__(reader=object(), **kw)
        self.started = 0
        self.stopped = 0
        SessionRealTouchMonitor.instances.append(self)

    def start(self):
        self.started += 1
        return True

    def stop(self, timeout: float = 2.0):
        self.stopped += 1


def check_touch_swipe_all_modes():
    """R24b 回归：真实 TouchMonitor + mock reader 注入横滑，覆盖 split / full_audio /
    lyrics / media 全路径；touch_enabled=off 不轮询、不触发。"""
    print("\n== 2b. 全模式触摸横滑切模式（真实 TouchMonitor + mock reader；含 split 缺陷回归） ==")
    tmp_media = TMP_CFG_DIR / "r24b_test.png"
    img = Image.new("RGB", (640, 240), (20, 120, 90))
    img.save(tmp_media)
    FakePanel.connects = 0
    FakePanel.closes = 0
    FakePanel.frames = []
    FakeAudio.starts = FakeAudio.stops = 0
    FakeLyrics.starts = FakeLyrics.stops = 0
    SessionRealTouchMonitor.instances = []
    orig = (R._panel_cls, R.grab_monitor, audio_mod.AudioMonitor,
            lyrics_mod.LyricsMonitor, T.TouchMonitor, R.seek_mod.SeekController)
    R._panel_cls = lambda: FakePanel
    R.grab_monitor = lambda *a, **k: desk_r24()
    audio_mod.AudioMonitor = FakeAudio
    lyrics_mod.LyricsMonitor = FakeLyrics
    T.TouchMonitor = SessionRealTouchMonitor
    R.seek_mod.SeekController = DummySeekCtrl
    swipes: list[int] = []
    sess = None
    sess_off = None
    th = None
    try:
        cfg = _make_cfg("full_audio", "spectrum")
        cfg["touch_enabled"] = "on"
        cfg["touch_seek"] = "on"
        sess = R.StreamSession(cfg, on_log=lambda s: None,
                               on_mode_swipe=lambda d: swipes.append(int(d)))
        FakePanel.mode_fn = lambda: sess.snapshot()["mode_key"]
        th = threading.Thread(target=sess.run, name="r24b-touch-session", daemon=True)
        th.start()
        assert _wait_until(lambda: len(FakePanel.frames) >= 2, 3.0) is not None, "会话未出帧"
        assert len(SessionRealTouchMonitor.instances) == 1
        mon = SessionRealTouchMonitor.instances[0]
        assert mon.started == 1 and mon.stopped == 0

        def _inject_hswipe(t_base: float):
            pts = [(480, 180), (450, 180), (430, 180), (430, 180)]
            for i, (lx, ly) in enumerate(pts):
                mon.process_report(_lrep(lx, ly), now=t_base + i * 0.05)
            mon.process_report(_REL, now=t_base + 0.25)

        def _wait_swipe(n_before: int, timeout: float = 1.0) -> int:
            t0 = time.perf_counter()
            while time.perf_counter() - t0 < timeout:
                if len(swipes) > n_before:
                    return swipes[-1]
                time.sleep(0.004)
            raise AssertionError("横滑未触发 on_mode_swipe（当前 swipes=%s）" % swipes)

        # (1) full_audio 非歌词
        n0 = len(swipes)
        _inject_hswipe(100.0)
        d = _wait_swipe(n0)
        assert abs(d) == 1, d
        print("[ok] full_audio/spectrum 横滑 → on_mode_swipe(dir=%+d)" % d)

        # (2) split（R24b 本次缺陷：必须每帧 poll 触摸动作）
        c_split = _make_cfg("split", "spectrum")
        c_split["touch_enabled"] = "on"
        c_split["touch_seek"] = "on"
        assert sess.update_cfg(c_split)
        assert _wait_until(lambda: sess.snapshot()["mode_key"] == "split"
                           and any(f["mode"] == "split" for f in FakePanel.frames), 1.5) is not None
        n0 = len(swipes)
        _inject_hswipe(200.0)
        d = _wait_swipe(n0)
        assert abs(d) == 1, d
        print("[ok] split 横滑 → on_mode_swipe(dir=%+d)（R24b 修复：split 每帧 poll 触摸动作）" % d)

        # (3) full_audio/lyrics：横滑仍可切模式；竖滑不产生 mode_swipe（歌词专属手势保留）
        c_lyr = _make_cfg("full_audio", "lyrics")
        c_lyr["touch_enabled"] = "on"
        c_lyr["touch_seek"] = "on"
        assert sess.update_cfg(c_lyr)
        assert _wait_until(lambda: sess.snapshot()["mode_key"] == "full_audio/lyrics"
                           and any(f["mode"] == "full_audio/lyrics" for f in FakePanel.frames),
                           1.5) is not None
        n0 = len(swipes)
        _inject_hswipe(300.0)
        d = _wait_swipe(n0)
        assert abs(d) == 1, d
        n_after_h = len(swipes)
        # 歌词区竖滑：不应被当成 mode_swipe
        for i, (lx, ly) in enumerate([(600, 200), (600, 170), (600, 130), (600, 130)]):
            mon.process_report(_lrep(lx, ly), now=350.0 + i * 0.05)
        mon.process_report(_REL, now=350.25)
        time.sleep(0.15)
        assert len(swipes) == n_after_h, "歌词竖滑误触发 mode_swipe：%s" % swipes
        print("[ok] full_audio/lyrics 横滑 → on_mode_swipe(dir=%+d)；歌词竖滑不触发 mode_swipe" % d)

        # (4) media：横滑可切模式
        c_med = _make_cfg("media", "spectrum", media_path=str(tmp_media))
        c_med["touch_enabled"] = "on"
        c_med["touch_seek"] = "on"
        assert sess.update_cfg(c_med)
        assert _wait_until(lambda: sess.snapshot()["mode_key"] == "media"
                           and any(f["mode"] == "media" for f in FakePanel.frames), 1.5) is not None
        n0 = len(swipes)
        _inject_hswipe(400.0)
        d = _wait_swipe(n0)
        assert abs(d) == 1, d
        print("[ok] media 横滑 → on_mode_swipe(dir=%+d)" % d)

        # (5) touch_enabled=off：不轮询、不触发
        c_off = _make_cfg("full_audio", "spectrum")
        c_off["touch_enabled"] = "off"
        assert sess.update_cfg(c_off)
        assert _wait_until(lambda: sess.snapshot()["mode_key"] == "full_audio/spectrum"
                           and any(f["mode"] == "full_audio/spectrum" for f in FakePanel.frames),
                           1.5) is not None
        time.sleep(0.08)
        n0 = len(swipes)
        _inject_hswipe(500.0)
        time.sleep(0.25)
        assert len(swipes) == n0, "touch_enabled=off 仍触发 mode_swipe：%s" % swipes
        print("[ok] touch_enabled=off：横滑不触发 on_mode_swipe（不轮询）")

        # 停止并确认同一触摸监视器未重建
        sess.stop_event.set()
        th.join(3.0)
        assert not th.is_alive(), "触摸会话未退出"
        assert len(SessionRealTouchMonitor.instances) == 1
        assert mon.started == 1 and mon.stopped == 1
        assert FakePanel.connects == 1 and FakePanel.closes == 1
        print("[ok] 全程仅 1 个 TouchMonitor 实例（started=1/stopped=1），面板 connect=1/close=1")

        # (6) 初始 touch_enabled=off 的会话：不创建 TouchMonitor、不回调
        swipes_off: list[int] = []
        c0 = _make_cfg("split", "spectrum")
        c0["touch_enabled"] = "off"
        sess_off = R.StreamSession(c0, on_log=lambda s: None,
                                   on_mode_swipe=lambda d: swipes_off.append(int(d)))
        FakePanel.mode_fn = lambda: sess_off.snapshot()["mode_key"]
        n_frames_before_off = len(FakePanel.frames)
        th_off = threading.Thread(target=sess_off.run, name="r24b-touch-off", daemon=True)
        th_off.start()
        assert _wait_until(lambda: len(FakePanel.frames) > n_frames_before_off, 2.0) is not None
        time.sleep(0.15)
        assert len(SessionRealTouchMonitor.instances) == 1, "touch_enabled=off 不应创建 TouchMonitor"
        assert swipes_off == [], swipes_off
        sess_off.stop_event.set()
        th_off.join(3.0)
        assert not th_off.is_alive()
        print("[ok] 初始 touch_enabled=off：不创建 TouchMonitor、不触发横滑")
    finally:
        FakePanel.mode_fn = None
        for s in (sess, sess_off):
            try:
                if s is not None:
                    s.stop_event.set()
            except Exception:
                pass
        for t in (th,):
            try:
                if t is not None:
                    t.join(2.0)
            except Exception:
                pass
        (R._panel_cls, R.grab_monitor, audio_mod.AudioMonitor,
         lyrics_mod.LyricsMonitor, T.TouchMonitor, R.seek_mod.SeekController) = orig


# ───────────────────────────── 3. GUI 热更新 / 防抖 ──────────────────────────
def check_gui_hot_update():
    print("\n== 3. GUI：页签热更新不重启/不等防抖；滑块保留 350ms 防抖；MODE_SWITCH 日志 ==")
    save_config(default_config(), TMP_CFG)
    import gui.app as A
    from PySide6 import QtCore, QtWidgets

    app = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])

    class MockHotWorker(QtCore.QObject):
        log = QtCore.Signal(str)
        done = QtCore.Signal(str)
        failed = QtCore.Signal(str)
        mode_swipe = QtCore.Signal(int)
        finished = QtCore.Signal()
        starts = []
        instances = []

        def __init__(self, cfg, parent=None):
            super().__init__(parent)
            self.cfg = normalize(cfg)
            self.stop_event = threading.Event()
            self.running = False
            self.updates = []
            self.wait_calls = []
            MockHotWorker.instances.append(self)

        def start(self):
            self.running = True
            MockHotWorker.starts.append(self)

        def isRunning(self):
            return self.running

        def update_cfg(self, cfg):
            self.cfg = normalize(cfg)
            self.updates.append(self.cfg)
            return True

        def wait(self, timeout=None):
            self.running = False
            self.wait_calls.append(timeout)
            return True

    orig_worker = A.StreamWorker
    A.StreamWorker = MockHotWorker
    MockHotWorker.starts.clear()
    MockHotWorker.instances.clear()
    win = None
    try:
        win = A.MainWindow()
        win._preview_started = True
        win.show()
        app.processEvents()
        win._start_stream_with_cfg(win.cfg)
        app.processEvents()
        assert len(MockHotWorker.starts) == 1, len(MockHotWorker.starts)
        w = win.worker
        assert w is not None and w.isRunning()
        assert w.cfg["view_mode"] == "split", w.cfg["view_mode"]

        # 页签点击：同步热更新（≤30ms）、不重启、不等待 350ms
        expected = [
            (1, "full_audio", "spectrum"),
            (2, "full_audio", "volgrid"),
            (3, "full_audio", "lyrics"),
            (4, "media", None),
            (0, "split", None),
        ]
        n_upd = 0
        for idx, exp_mode, exp_style in expected:
            t0 = time.perf_counter()
            win.tab_bar.setCurrentIndex(idx)
            dt_ms = (time.perf_counter() - t0) * 1000.0
            app.processEvents()
            assert len(w.updates) == n_upd + 1, (idx, len(w.updates), n_upd)
            upd = w.updates[-1]
            assert upd["view_mode"] == exp_mode, (idx, upd["view_mode"], exp_mode)
            if exp_style is not None:
                assert upd["audio_style"] == exp_style, (idx, upd["audio_style"], exp_style)
            assert len(MockHotWorker.starts) == 1, "页签切换不应重启 worker"
            assert win.worker is w and not w.stop_event.is_set()
            assert dt_ms <= 30.0, "页签 %d 热更新耗时 %.1fms > 30ms" % (idx, dt_ms)
            assert not win._autostream_timer.isActive(), "页签切换不应启动 350ms 防抖定时器"
            n_upd += 1
            print("[ok] 页签 %d → %s%s：同步热更新 %.1fms（≤30ms），update_cfg 次数=%d，worker 未重启"
                  % (idx, exp_mode, ("/" + exp_style) if exp_style else "", dt_ms, len(w.updates)))

        # 滑块连续改动：仍走 350ms 防抖
        base_upd = len(w.updates)
        win.sl_saturation.setValue(25)
        app.processEvents()
        assert len(w.updates) == base_upd, "滑块改动不应立即热更新"
        assert win._autostream_timer.isActive(), "滑块改动应启动防抖定时器"
        time.sleep(0.12)
        app.processEvents()
        assert len(w.updates) == base_upd, "120ms 内不应触发（350ms 防抖未到）"
        t_wait0 = time.perf_counter()
        while time.perf_counter() - t_wait0 < 1.2 and len(w.updates) == base_upd:
            app.processEvents()
            time.sleep(0.01)
        t_fire = (time.perf_counter() - t_wait0) if len(w.updates) == base_upd + 1 else None
        assert t_fire is not None, "滑块改动 350ms 防抖后未热更新"
        assert abs(w.updates[-1]["saturation"] - 0.25) < 1e-6, w.updates[-1]["saturation"]
        assert len(MockHotWorker.starts) == 1 and win.worker is w
        print("[ok] 滑块改动：立即不更新、timer 激活；120ms 未触发；%.2fs 后防抖热更新 saturation=%.2f，worker 未重启"
              % (t_fire, w.updates[-1]["saturation"]))

        # 停止推流仍走 stop_event（真正停流）
        win.toggle_stream()
        app.processEvents()
        assert w.stop_event.is_set(), "停止按钮应设置 stop_event"
        assert len(MockHotWorker.starts) == 1
        print("[ok] 停止按钮仍走真正停流：worker.stop_event.set()，未误用热更新")
    finally:
        A.StreamWorker = orig_worker
        try:
            if win is not None:
                win.auto_stream_enabled = False
                win._autostream_timer.stop()
                win.close()
                win.deleteLater()
                app.processEvents()
        except Exception:
            pass

    # 真实 StreamWorker：update_cfg 热切换写 lifecycle [MODE_SWITCH]；面板不重连
    print("\n== 3b. 真实 StreamWorker 热切换 + lifecycle MODE_SWITCH ==")
    life = TMP_CFG_DIR / "lifecycle.log"
    for p in (life, TMP_CFG_DIR / "lifecycle.log.1"):
        try:
            if p.exists():
                p.unlink()
        except Exception:
            pass
    FakePanel.connects = 0
    FakePanel.closes = 0
    FakePanel.frames = []
    FakeAudio.starts = FakeAudio.stops = 0
    FakeLyrics.starts = FakeLyrics.stops = 0
    orig2 = (R._panel_cls, R.grab_monitor, audio_mod.AudioMonitor,
             lyrics_mod.LyricsMonitor, T.TouchMonitor, R.seek_mod.SeekController)
    R._panel_cls = lambda: FakePanel
    R.grab_monitor = lambda *a, **k: desk_r24()
    audio_mod.AudioMonitor = FakeAudio
    lyrics_mod.LyricsMonitor = FakeLyrics
    T.TouchMonitor = FakeTouchMonitor
    R.seek_mod.SeekController = DummySeekCtrl
    worker = None
    try:
        cfg_a = _make_cfg("full_audio", "spectrum")
        worker = A.StreamWorker(cfg_a)
        worker.start()
        assert _wait_until(lambda: len(FakePanel.frames) >= 2, 3.0) is not None, \
            "真实 StreamWorker 未启动/未出帧"
        cfg_b = _make_cfg("full_audio", "volgrid")
        assert worker.update_cfg(cfg_b) is True
        assert _wait_until(lambda: life.is_file() and "[MODE_SWITCH]" in
                           life.read_text(encoding="utf-8", errors="replace"), 2.0) is not None, \
            "热切换后 lifecycle.log 未出现 [MODE_SWITCH]"
        txt = life.read_text(encoding="utf-8", errors="replace")
        assert "from=full_audio/spectrum to=full_audio/volgrid" in txt, txt
        assert "elapsed_ms=" in txt, txt
        assert "[STREAM_END]" not in txt and "[STREAM_START]" not in txt, \
            "热切换不应写 STREAM_END/STREAM_START：%s" % txt
        assert FakePanel.connects == 1 and FakePanel.closes == 0
        cfg_c = _make_cfg("split", "spectrum")
        assert worker.update_cfg(cfg_c) is True
        assert _wait_until(lambda: "to=split" in
                           life.read_text(encoding="utf-8", errors="replace"), 2.0) is not None
        assert FakePanel.connects == 1 and FakePanel.closes == 0, \
            "热切换 split 不应重连/关闭面板"
        worker.stop_event.set()
        assert worker.wait(4000), "worker 未在预算内退出"
        assert FakePanel.connects == 1 and FakePanel.closes == 1
        print("[ok] 真实 StreamWorker：update_cfg 热切换 spectrum→volgrid→split；面板 connect=1/close=1；"
              "lifecycle 写 MODE_SWITCH（from/to/elapsed_ms）且无 STREAM_END/STREAM_START 对")
        print("     lifecycle 原文：")
        for ln in life.read_text(encoding="utf-8", errors="replace").splitlines():
            if "[MODE_SWITCH]" in ln:
                print("       " + ln)
    finally:
        try:
            if worker is not None:
                worker.stop_event.set()
                worker.wait(3000)
        except Exception:
            pass
        (R._panel_cls, R.grab_monitor, audio_mod.AudioMonitor,
         lyrics_mod.LyricsMonitor, T.TouchMonitor, R.seek_mod.SeekController) = orig2


_DESK_CACHE = None


def desk_r24():
    global _DESK_CACHE
    if _DESK_CACHE is None:
        img = Image.new("RGB", (1920, 1080), (80, 90, 110))
        d = ImageDraw.Draw(img)
        d.rectangle([0, 0, 960, 1080], fill=(60, 100, 150))
        d.rectangle([960, 0, 1920, 1080], fill=(130, 90, 140))
        _DESK_CACHE = img
    return _DESK_CACHE


# ───────────────────────────── 4. 源码/回归/单实例 ───────────────────────────
def check_source_and_regressions():
    print("\n== 4. 源码/回归：无 dev.reset()；单实例 Mutex；verify_r23；--render 960×360 ==")
    import gui.app as A

    # 4a AST 无 dev.reset()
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
    assert not bad, "发现 dev.reset() 调用：%s" % bad
    assert "update_cfg" in __import__("inspect").getsource(A.StreamWorker)
    assert "update_cfg" in __import__("inspect").getsource(A.MainWindow._restart_stream_with)
    assert "_acquire_single_instance" in __import__("inspect").getsource(A.run_gui)
    print("[ok] gui/app.py 与 vkm03/*.py AST 无 dev.reset()；StreamWorker/MainWindow 热更新与单实例保护代码在位")

    # 4b 单实例 Mutex：用独立测试名避免与用户正在运行的新 exe 实例冲突；
    # 同进程二次获取应 already=True；释放后可再次获取
    orig_mutex_name = A._SINGLE_INSTANCE_MUTEX_NAME
    A._SINGLE_INSTANCE_MUTEX_NAME = "Local\\VKM03Monitor_R24Test_%d" % os.getpid()
    try:
        h1, already1 = A._acquire_single_instance()
        assert h1 is not None and already1 is False, (h1, already1)
        try:
            h2, already2 = A._acquire_single_instance()
            assert h2 is None and already2 is True, (h2, already2)
        finally:
            A._release_single_instance(h1)
        h3, already3 = A._acquire_single_instance()
        assert h3 is not None and already3 is False, (h3, already3)
        A._release_single_instance(h3)
    finally:
        A._SINGLE_INSTANCE_MUTEX_NAME = orig_mutex_name
    print("[ok] 命名 Mutex 单实例逻辑：首实例获取成功；第二实例 already=True 并退出；释放后可重新获取")

    # 4c verify_r23 仍全过（独立子进程，设置自己的 QT_QPA_PLATFORM=windows）
    env = dict(os.environ)
    env["QT_QPA_PLATFORM"] = "windows"
    log23 = OUT / "r24_verify_r23_sub.log"
    r23 = subprocess.run([sys.executable, "-u", str(ROOT / "tools" / "verify_r23.py")],
                         cwd=str(ROOT), env=env, capture_output=True, text=True,
                         encoding="utf-8", errors="replace", timeout=120)
    log23.write_text((r23.stdout or "") + (r23.stderr or ""), encoding="utf-8")
    assert r23.returncode == 0, "verify_r23 失败 rc=%s（见 %s）" % (r23.returncode, log23)
    assert "ALL R23 CHECKS PASSED" in (r23.stdout or ""), (r23.stdout or "")[-500:]
    print("[ok] verify_r23.py 子进程 rc=0 → ALL R23 CHECKS PASSED（输出 %s）" % log23.name)

    # 4d --render 仍 960×360
    save_config(default_config(), TMP_CFG)
    out_png = OUT / "r24_render.png"
    env2 = dict(os.environ)
    env2["QT_QPA_PLATFORM"] = "offscreen"
    rr = subprocess.run([sys.executable, str(ROOT / "gui" / "app.py"),
                         "--render", str(out_png), "--config", str(TMP_CFG)],
                        cwd=str(ROOT), env=env2, capture_output=True, text=True,
                        encoding="utf-8", errors="replace", timeout=60)
    assert rr.returncode == 0, "python --render rc=%s err=%s" % (rr.returncode, rr.stderr[-500:])
    assert out_png.is_file(), out_png
    im = Image.open(out_png)
    assert im.size == (960, 360), im.size
    print("[ok] python gui/app.py --render rc=0 → %s %dx%d %dB"
          % (out_png.name, im.size[0], im.size[1], out_png.stat().st_size))


def main() -> int:
    try:
        check_session_hot_switch()
        check_touch_configure()
        check_touch_swipe_all_modes()
        check_gui_hot_update()
        check_source_and_regressions()
    except Exception:
        traceback.print_exc()
        print("\nR24 VERIFY FAILED")
        return 1
    finally:
        _cleanup_test_key()
        try:
            for p in (TMP_CFG_DIR / "stream.lock",):
                if p.exists():
                    p.unlink()
        except Exception:
            pass
    print("\nALL R24 CHECKS PASSED")
    return 0


if __name__ == "__main__":
    sys.exit(main())
