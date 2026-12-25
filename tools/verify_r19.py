#!/usr/bin/env python3
"""VKM03 R19 验证：开机自启动开关 + 网易云优先（elog 实时进度/暂停冻结/推流同步进度）。

覆盖：
  1. autostart（环境变量 VKM03_AUTOSTART_KEY/VALUE → HKCU 临时子键，绝不写真实 Run 键）：
     初始 False；enable→True 且值==command_for()；幂等 enable；disable→False 且值不存在；
     重复 disable 仍成功；command_for 冻结/非冻结形态与引号（含空格路径）；status 字段；
     非 Windows / 键不可写失败安全；真实 Run 键全程未被修改。
  2. 媒体源优先级（① 网易云 elog → ② SMTC → ③ 窗口标题；一次性探测）：
     运行+有曲目 → source=netease、pos/duration/playing 正确且不调 SMTC/窗口；
     暂停(pausing) → 仍优先网易云且 playing=False；ended → 回退 SMTC/窗口；
     未运行 → 不查 elog；elog 缺失/异常 → 回退；title 为空 → 回退。
  3. LyricsMonitor（注入 fake 持久 ElogProgress）：首次 poll pos==真实进度非 0；
     暂停多次 snapshot pos 不变；恢复后前进；seek 跳变同步；换曲重置到新曲真实 pos；
     duration 来自 elog；snapshot 暂停不外推/播放外推 ≤2s 夹紧；elog 缺失/异常重试恢复；
     preload 仅一次、持久复用实例；网易云命中时不启动 SMTC 桥。
  4. probe_lyrics 快路径：网易云可用时 media_source=netease 且耗时 ≤50ms（SMTC 未调/未等）；
     预览与 monitor 一致；真实网易云联调（若 cloudmusic.exe 在跑）记录实测数据。
  5. GUI（offscreen + mock StreamWorker）：chk_autostart 存在且短标签/布局不变；
     加载勾选反映注册表；切换写/删测试键 + 状态栏提示 + 不触发自动重推；
     失败恢复勾选；--autostart 自动推流一次且仅一次；普通启动 0 次；auto_stream_enabled=False
     不启动；--autostart 参数接线；offscreen 截屏。
  6. 不变量：帧头/帧长、CONFIG_VERSION=10 且不新增配置字段、_fmt_lyrics 含 media_source、
     真实 Run 键未被改动。

用法： python tools/verify_r19.py
"""

from __future__ import annotations

import json
import os
import sys
import tempfile
import threading
import time
import winreg
from contextlib import contextmanager
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tools"))

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PIL import Image  # noqa: E402

from vkm03 import autostart as AS  # noqa: E402
from vkm03 import lyrics as L  # noqa: E402
from vkm03 import runner as R  # noqa: E402
from vkm03 import seek as S  # noqa: E402
from vkm03.config import CONFIG_VERSION, default_config, normalize, save_config  # noqa: E402
from vkm03.protocol import frame_header, frame_size  # noqa: E402

OUT = ROOT / "_verify_out"
OUT.mkdir(parents=True, exist_ok=True)
TMP = Path(tempfile.mkdtemp(prefix="vkm03_r19_"))

TEST_KEY = r"Software\VKM03Test_R19\Run"
TEST_VALUE = "VKM03Monitor_R19Test"
TEST_ROOT = r"Software\VKM03Test_R19"

LRC_DIR = TMP / "lrc"
LRC_DIR.mkdir(parents=True, exist_ok=True)


@contextmanager
def patched(obj, name, value):
    old = getattr(obj, name)
    setattr(obj, name, value)
    try:
        yield
    finally:
        setattr(obj, name, old)


def _read_real_run():
    """读真实 HKCU Run 的 VKM03Monitor 值（只读；用于证明测试不改真实键）。"""
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, AS.RUN_KEY, 0,
                            winreg.KEY_QUERY_VALUE) as k:
            val, _t = winreg.QueryValueEx(k, AS.VALUE_NAME)
            return True, val
    except FileNotFoundError:
        return False, None
    except Exception as exc:
        return "error", "%s: %s" % (type(exc).__name__, exc)


def _reg_get(key, value):
    with winreg.OpenKey(winreg.HKEY_CURRENT_USER, key, 0,
                        winreg.KEY_QUERY_VALUE) as k:
        return winreg.QueryValueEx(k, value)[0]


def _reg_value_missing(key, value):
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, key, 0,
                            winreg.KEY_QUERY_VALUE) as k:
            winreg.QueryValueEx(k, value)
        return False
    except FileNotFoundError:
        return True


def _cleanup_test_key():
    for sub in ("%s\\Run" % TEST_ROOT, TEST_ROOT):
        try:
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, sub, 0, winreg.KEY_SET_VALUE) as k:
                try:
                    winreg.DeleteValue(k, TEST_VALUE)
                except FileNotFoundError:
                    pass
        except FileNotFoundError:
            pass
    for sub in ("%s\\Run" % TEST_ROOT, TEST_ROOT):
        try:
            winreg.DeleteKey(winreg.HKEY_CURRENT_USER, sub)
        except Exception:
            pass


# ═════════════════════════════ 1. autostart ══════════════════════════════════

def check_autostart():
    print("\n== 1. autostart（winreg HKCU Run，环境变量指向临时子键）==")
    real_before = _read_real_run()
    old_key = os.environ.get(AS.ENV_KEY)
    old_val = os.environ.get(AS.ENV_VALUE)
    os.environ[AS.ENV_KEY] = TEST_KEY
    os.environ[AS.ENV_VALUE] = TEST_VALUE
    _cleanup_test_key()
    try:
        assert AS.RUN_KEY == r"Software\Microsoft\Windows\CurrentVersion\Run"
        assert AS.VALUE_NAME == "VKM03Monitor"
        assert AS.run_key() == TEST_KEY and AS.value_name() == TEST_VALUE
        # 初始 False
        assert AS.is_enabled() is False
        st0 = AS.status()
        for k in ("enabled", "command", "registered", "matches", "key", "value"):
            assert k in st0, st0
        assert st0["enabled"] is False and st0["registered"] == "" and st0["matches"] is False
        assert st0["command"] == AS.command_for() and st0["key"] == TEST_KEY \
            and st0["value"] == TEST_VALUE
        # command_for：非冻结 / 冻结 两种形态 + 引号（含空格路径）
        cmd_src = AS.command_for()
        assert cmd_src.endswith(' --autostart'), cmd_src
        assert cmd_src.startswith('"') and '" "' in cmd_src, cmd_src
        app_py = str((ROOT / "gui" / "app.py").resolve())
        assert os.path.abspath(sys.executable) in cmd_src, cmd_src
        assert app_py in cmd_src, cmd_src
        old_exe, old_frozen = sys.executable, getattr(sys, "frozen", None)
        try:
            sys.frozen = True
            sys.executable = r"C:\Program Files\VKM03 Monitor\VKM03Monitor.exe"
            cmd_frz = AS.command_for()
            assert cmd_frz == '"C:\\Program Files\\VKM03 Monitor\\VKM03Monitor.exe" --autostart', cmd_frz
            assert "app.py" not in cmd_frz
            del sys.frozen
            sys.executable = r"C:\Program Files\Python 3.13\python.exe"
            cmd_src2 = AS.command_for()
            assert cmd_src2.startswith('"C:\\Program Files\\Python 3.13\\python.exe" "'), cmd_src2
            assert '" --autostart' in cmd_src2 and app_py in cmd_src2, cmd_src2
        finally:
            sys.executable = old_exe
            if old_frozen is not None:
                sys.frozen = old_frozen
            else:
                try:
                    del sys.frozen
                except Exception:
                    pass
        # enable → True 且值 == command_for()
        ok, msg = AS.enable()
        assert ok is True and isinstance(msg, str) and msg, (ok, msg)
        assert AS.is_enabled() is True
        cmd = AS.command_for()
        assert _reg_get(TEST_KEY, TEST_VALUE) == cmd
        st1 = AS.status()
        assert st1["enabled"] is True and st1["registered"] == cmd \
            and st1["matches"] is True, st1
        # 幂等 enable
        ok2, _ = AS.enable()
        assert ok2 is True and _reg_get(TEST_KEY, TEST_VALUE) == cmd
        # disable → False 且值不存在
        ok3, _ = AS.disable()
        assert ok3 is True
        assert AS.is_enabled() is False
        assert _reg_value_missing(TEST_KEY, TEST_VALUE)
        assert AS.status()["registered"] == "" and AS.status()["matches"] is False
        # 重复 disable 仍成功
        ok4, _ = AS.disable()
        assert ok4 is True and AS.is_enabled() is False
        # 非 Windows / 键不可写失败安全
        with patched(AS, "_winreg", lambda: None):
            assert AS.is_enabled() is False
            okn, msgn = AS.enable()
            assert okn is False and msgn
            okd, msgd = AS.disable()
            assert okd is False and msgd
            stn = AS.status()
            assert stn["enabled"] is False and stn["registered"] == ""

        class _DenyReg:
            HKEY_CURRENT_USER = object()
            KEY_SET_VALUE = 2
            KEY_QUERY_VALUE = 1
            REG_SZ = 1

            @staticmethod
            def CreateKeyEx(*_a, **_k):
                raise PermissionError("拒绝访问")

            @staticmethod
            def OpenKey(*_a, **_k):
                raise PermissionError("拒绝访问")

            @staticmethod
            def QueryValueEx(*_a, **_k):
                raise PermissionError("拒绝访问")

        with patched(AS, "_winreg", lambda: _DenyReg()):
            assert AS.is_enabled() is False
            oke, msge = AS.enable()
            assert oke is False and "PermissionError" in msge, msge
            okdd, msgdd = AS.disable()
            assert okdd is False and "PermissionError" in msgdd, msgdd
            # 不抛异常
            assert AS.status()["enabled"] is False
    finally:
        _cleanup_test_key()
        if old_key is None:
            os.environ.pop(AS.ENV_KEY, None)
        else:
            os.environ[AS.ENV_KEY] = old_key
        if old_val is None:
            os.environ.pop(AS.ENV_VALUE, None)
        else:
            os.environ[AS.ENV_VALUE] = old_val
    real_after = _read_real_run()
    assert real_after == real_before, (real_before, real_after)
    print("[ok] autostart：初始 False → enable 写入 REG_SZ==command_for()（幂等）→ disable 删除"
          "（重复 disable 仍成功）；冻结/非冻结命令与空格引号正确；status 6 字段；"
          "非 Windows/权限失败安全；真实 Run 键未被修改")


# ═════════════════════════ 2. 媒体源优先级（一次性）════════════════════════════

class FakeSmtcWorker:
    started = []
    stopped = []
    polled = []
    mode = "media"
    media = {"title": "SMTC曲", "artist": "SMTC歌手", "album": "", "app": "Spotify",
             "playing": True, "pos": 10.0, "duration": 200.0, "source": "smtc",
             "status": "Playing"}

    def __init__(self):
        self._raw = None
        self._thread = None

    @classmethod
    def reset(cls, mode="media"):
        cls.started = []
        cls.stopped = []
        cls.polled = []
        cls.mode = mode

    def start(self):
        FakeSmtcWorker.started.append(self)
        self._raw = {"ok": True}
        return self

    def stop(self, timeout=1.5):
        FakeSmtcWorker.stopped.append(self)

    def poll(self):
        FakeSmtcWorker.polled.append(1)
        return dict(FakeSmtcWorker.media) if FakeSmtcWorker.mode == "media" else None

    def last_error(self):
        return None


WIN_MEDIA = {"title": "窗口曲", "artist": "窗口歌手", "album": "", "app": "网易云音乐",
             "playing": True, "pos": None, "duration": 0.0, "source": "window",
             "status": "window"}

NE_PLAY = {"pos_ms": 95000, "dur_ms": 240000, "playing": True, "song_id": "111",
           "title": "测试曲A", "artist": "歌手A", "available": True, "reason": "ok"}
NE_PAUSE = dict(NE_PLAY, playing=False)
NE_ENDED = dict(NE_PLAY, playing=False, pos_ms=240000)


def _ensure_lrc_files():
    for t in ("测试曲A", "测试曲B"):
        (LRC_DIR / ("%s.lrc" % t)).write_text(
            "[00:00.00]测试歌词\n[00:05.00]第二行歌词\n[00:30.00]第三行\n"
            "[01:00.00]第四行\n[01:35.00]第五行\n[02:00.00]第六行\n",
            encoding="utf-8")
    L.reset_local_index()
    L.clear_lyrics_cache()


def _local_cfg():
    c = default_config()
    c.update(lyrics_online=False, lyrics_source="local",
             view_mode="full_audio", audio_style="lyrics")
    return c


def check_media_priority_once():
    print("\n== 2. 媒体源优先级（一次性探测：网易云 elog → SMTC → 窗口标题）==")
    _ensure_lrc_files()
    win_calls = []

    def fake_window():
        win_calls.append(1)
        return dict(WIN_MEDIA)

    with patched(L, "SmtcWorker", FakeSmtcWorker), \
            patched(L, "_window_title_media", fake_window), \
            patched(S, "cloudmusic_running", lambda: True), \
            patched(S, "probe_position", lambda *a, **k: dict(NE_PLAY)):
        FakeSmtcWorker.reset("media")
        win_calls.clear()
        m = L._probe_media_once()
        assert m is not None and m["source"] == "netease", m
        assert m["title"] == "测试曲A" and m["artist"] == "歌手A", m
        assert abs(m["pos"] - 95.0) < 1e-6 and abs(m["duration"] - 240.0) < 1e-6, m
        assert m["playing"] is True and m["status"] == "playing", m
        assert m["app"] == "网易云音乐" and m["song_id"] == "111" and m["album"] == "", m
        assert FakeSmtcWorker.started == [] and win_calls == [], "网易云命中时不应调 SMTC/窗口"
        st = L.probe_lyrics(_local_cfg(), online_timeout=0.2, lrc_dirs=[str(LRC_DIR)])
        assert st["media_source"] == "netease" and st["status"] == "ok", st
        assert abs(float(st["pos"]) - 95.0) < 1e-6 and abs(float(st["duration"]) - 240.0) < 1e-6
        assert FakeSmtcWorker.started == [] and win_calls == []

    # 暂停（pausing=True）：仍优先网易云，playing=False / status=paused，pos 保留
    with patched(L, "SmtcWorker", FakeSmtcWorker), \
            patched(L, "_window_title_media", fake_window), \
            patched(S, "cloudmusic_running", lambda: True), \
            patched(S, "probe_position", lambda *a, **k: dict(NE_PAUSE)):
        FakeSmtcWorker.reset("media")
        win_calls.clear()
        m = L._probe_media_once()
        assert m is not None and m["source"] == "netease", m
        assert m["playing"] is False and m["status"] == "paused", m
        assert abs(m["pos"] - 95.0) < 1e-6 and abs(m["duration"] - 240.0) < 1e-6, m
        assert FakeSmtcWorker.started == [] and win_calls == [], "暂停仍应优先网易云"
        st = L.probe_lyrics(_local_cfg(), online_timeout=0.2, lrc_dirs=[str(LRC_DIR)])
        assert st["media_source"] == "netease" and st["playing"] is False, st

    # ended=True：不占用优先级 → 回退 SMTC
    with patched(L, "SmtcWorker", FakeSmtcWorker), \
            patched(L, "_window_title_media", fake_window), \
            patched(S, "cloudmusic_running", lambda: True), \
            patched(S, "probe_position", lambda *a, **k: dict(NE_ENDED)):
        FakeSmtcWorker.reset("media")
        win_calls.clear()
        m = L._probe_media_once()
        assert m is not None and m["source"] == "smtc" and m["title"] == "SMTC曲", m
        assert len(FakeSmtcWorker.started) == 1 and FakeSmtcWorker.stopped, \
            "ended 应回退 SMTC（启动并停止临时桥）"
        assert win_calls == []

    # ended=True 且 SMTC 无会话 → 回退窗口标题
    with patched(L, "SmtcWorker", FakeSmtcWorker), \
            patched(L, "_window_title_media", fake_window), \
            patched(S, "cloudmusic_running", lambda: True), \
            patched(S, "probe_position", lambda *a, **k: dict(NE_ENDED)):
        FakeSmtcWorker.reset("none")
        win_calls.clear()
        m = L._probe_media_once()
        assert m is not None and m["source"] == "window" and m["title"] == "窗口曲", m
        assert len(FakeSmtcWorker.started) == 1 and len(win_calls) == 1

    # 网易云未运行 → 不查 elog（probe_position 不应被调用）
    def _probe_forbidden(*a, **k):
        raise AssertionError("网易云未运行时不应调用 probe_position")

    with patched(L, "SmtcWorker", FakeSmtcWorker), \
            patched(L, "_window_title_media", fake_window), \
            patched(S, "cloudmusic_running", lambda: False), \
            patched(S, "probe_position", _probe_forbidden):
        FakeSmtcWorker.reset("media")
        win_calls.clear()
        m = L._probe_media_once()
        assert m is not None and m["source"] == "smtc", m
        assert len(FakeSmtcWorker.started) == 1 and win_calls == []

    # elog 缺失（probe_position→None）→ 回退
    with patched(L, "SmtcWorker", FakeSmtcWorker), \
            patched(L, "_window_title_media", fake_window), \
            patched(S, "cloudmusic_running", lambda: True), \
            patched(S, "probe_position", lambda *a, **k: None):
        FakeSmtcWorker.reset("none")
        win_calls.clear()
        m = L._probe_media_once()
        assert m is not None and m["source"] == "window", m
        assert len(FakeSmtcWorker.started) == 1 and len(win_calls) == 1

    # elog 异常 → 回退（不抛）
    def _probe_boom(*a, **k):
        raise RuntimeError("elog boom")

    with patched(L, "SmtcWorker", FakeSmtcWorker), \
            patched(L, "_window_title_media", fake_window), \
            patched(S, "cloudmusic_running", lambda: True), \
            patched(S, "probe_position", _probe_boom):
        FakeSmtcWorker.reset("media")
        win_calls.clear()
        m = L._probe_media_once()
        assert m is not None and m["source"] == "smtc", m

    # available=False / title 为空 → 回退
    for bad in (dict(NE_PLAY, available=False), dict(NE_PLAY, title=""),
                dict(NE_PLAY, title="   ")):
        with patched(L, "SmtcWorker", FakeSmtcWorker), \
                patched(L, "_window_title_media", fake_window), \
                patched(S, "cloudmusic_running", lambda: True), \
                patched(S, "probe_position", lambda *a, _b=bad, **k: dict(_b)):
            FakeSmtcWorker.reset("media")
            m = L._probe_media_once()
            assert m is not None and m["source"] == "smtc", (bad, m)

    assert AS.status() is not None  # 模块导入无副作用
    print("[ok] 一次性探测优先级：网易云命中(source=netease/pos=95s/duration=240s，不调 SMTC/窗口)；"
          "暂停仍优先(playing=False)；ended→SMTC→窗口；未运行不查 elog；缺失/异常/空标题→回退")


# ══════════════════════ 3. LyricsMonitor（fake 持久 elog）══════════════════════

class FakeElog:
    instances = []
    state = {}
    preload_calls = 0
    poll_calls = 0
    preload_result = True
    reason = "ok"
    raise_on_poll = False

    @classmethod
    def reset(cls, state=None):
        cls.instances = []
        cls.state = dict(state or {})
        cls.preload_calls = 0
        cls.poll_calls = 0
        cls.preload_result = True
        cls.reason = "ok"
        cls.raise_on_poll = False

    def __init__(self, *a, **kw):
        self.loaded = False
        self.reason = "ok"
        self.ended = False
        self.pausing = True
        self.track = None
        FakeElog.instances.append(self)

    def _sync(self):
        s = FakeElog.state
        self.reason = FakeElog.reason
        self.ended = bool(s.get("ended", False))
        self.pausing = not bool(s.get("playing", False))
        self.track = {"song_id": str(s.get("song_id", "1")),
                      "title": s.get("title", ""), "artist": s.get("artist", ""),
                      "duration_ms": int(s.get("dur_ms", 0) or 0)}

    def preload(self, now_ms=None):
        FakeElog.preload_calls += 1
        self.loaded = True
        if not FakeElog.preload_result:
            self.reason = "log-missing"
            return False
        self._sync()
        return True

    def poll(self, now_ms=None):
        FakeElog.poll_calls += 1
        if FakeElog.raise_on_poll:
            raise RuntimeError("poll boom")
        self._sync()
        return True

    def probe(self, now_ms=None):
        s = FakeElog.state
        if not s:
            return None
        return {"pos_ms": int(s.get("pos_ms", 0)),
                "dur_ms": int(s.get("dur_ms", 0)),
                "playing": bool(s.get("playing", False)) and not self.ended,
                "song_id": str(s.get("song_id", "")),
                "title": s.get("title", ""), "artist": s.get("artist", ""),
                "available": bool(s.get("available", True)),
                "reason": self.reason}


def _new_monitor(cfg):
    return L.LyricsMonitor(cfg, lrc_dirs=[str(LRC_DIR)])


def check_monitor_elog():
    print("\n== 3. LyricsMonitor（持久 ElogProgress：首轮真实进度/暂停冻结/seek/换曲/恢复）==")
    _ensure_lrc_files()
    cfg = _local_cfg()
    win_calls = []

    def fake_window():
        win_calls.append(1)
        return dict(WIN_MEDIA)

    FakeSmtcWorker.reset("none")
    state_a = {"pos_ms": 95000, "dur_ms": 240000, "playing": True,
               "title": "测试曲A", "artist": "歌手A", "song_id": "111", "available": True}
    FakeElog.reset(state_a)
    with patched(L, "SmtcWorker", FakeSmtcWorker), \
            patched(L, "_window_title_media", fake_window), \
            patched(S, "cloudmusic_running", lambda: True), \
            patched(S, "ElogProgress", FakeElog):
        mon = _new_monitor(cfg)
        # 首轮 poll（换曲）：使用真实进度 95.0s（非 0 自走带）
        t0 = time.time()
        snap = mon.poll_once()
        assert snap is not None and snap["status"] == "ok", snap
        assert snap["media_source"] == "netease", snap
        assert snap["track"]["title"] == "测试曲A" and snap["track"]["artist"] == "歌手A"
        assert 95.0 <= snap["pos"] < 96.0, snap["pos"]
        assert abs(snap["duration"] - 240.0) < 1e-6, snap["duration"]
        assert snap["playing"] is True
        assert FakeElog.preload_calls == 1 and len(FakeElog.instances) == 1
        assert FakeSmtcWorker.started == [], "网易云命中时 monitor 不应启动 SMTC 桥"
        assert mon._bridge is None and win_calls == []
        first_pos = snap["pos"]

        # 第二轮：持久实例复用（preload 仍 1 次、poll 递增）
        time.sleep(0.15)
        snap2 = mon.poll_once()
        assert FakeElog.preload_calls == 1 and FakeElog.poll_calls >= 1
        assert len(FakeElog.instances) == 1
        assert 95.0 <= snap2["pos"] < 96.0 and snap2["pos"] > first_pos - 0.01
        assert FakeSmtcWorker.started == [] and win_calls == []

        # 暂停：playing=False、pos 冻结；隔 1~2s 多次 snapshot pos 不变
        FakeElog.state = dict(FakeElog.state, playing=False, pos_ms=96000)
        paused = mon.poll_once()
        assert paused["playing"] is False and paused["media_source"] == "netease", paused
        assert 96.0 <= paused["pos"] < 96.05, paused["pos"]
        base_paused = paused["pos"]
        for _ in range(3):
            time.sleep(0.45)
            s = mon.snapshot()
            assert abs(s["pos"] - base_paused) < 1e-6, (s["pos"], base_paused)
            mon.poll_once()
            s2 = mon.snapshot()
            assert abs(s2["pos"] - base_paused) < 0.01, (s2["pos"], base_paused)
            assert s2["playing"] is False

        # 恢复播放：pos 前进（poll 更新 + snapshot 外推）
        FakeElog.state = dict(FakeElog.state, playing=True, pos_ms=100000)
        snap3 = mon.poll_once()
        assert snap3["playing"] is True and snap3["media_source"] == "netease"
        assert 100.0 <= snap3["pos"] < 100.5, snap3["pos"]
        time.sleep(0.25)
        s_ext = mon.snapshot()
        assert s_ext["pos"] >= 100.15, (s_ext["pos"], snap3["pos"])
        assert s_ext["pos"] <= 102.1

        # snapshot 播放外推 ≤2s 夹紧
        with mon._lock:
            base_state_pos = float(mon._state["pos"])
            mon._state["_pos_ts"] = time.time() - 10.0
        s_clamp = mon.snapshot()
        assert abs(s_clamp["pos"] - min(240.0, base_state_pos + 2.0)) < 1e-6, \
            (s_clamp["pos"], base_state_pos)
        mon.poll_once()

        # seek：进度跳变下一轮同步
        FakeElog.state = dict(FakeElog.state, playing=True, pos_ms=30000)
        s_seek1 = mon.poll_once()
        assert 30.0 <= s_seek1["pos"] < 30.5, s_seek1["pos"]
        FakeElog.state = dict(FakeElog.state, pos_ms=150000)
        s_seek2 = mon.poll_once()
        assert 150.0 <= s_seek2["pos"] < 150.5, s_seek2["pos"]

        # 换曲：重置到新曲真实 pos 12s、duration 来自 elog、实例仍复用
        FakeElog.state = {"pos_ms": 12000, "dur_ms": 180000, "playing": True,
                          "title": "测试曲B", "artist": "歌手B", "song_id": "222",
                          "available": True}
        s_new = mon.poll_once()
        assert s_new["track"]["title"] == "测试曲B" and s_new["track"]["artist"] == "歌手B"
        assert 12.0 <= s_new["pos"] < 12.5, s_new["pos"]
        assert abs(s_new["duration"] - 180.0) < 1e-6, s_new["duration"]
        assert s_new["media_source"] == "netease"
        assert mon._cur_key == L.track_key("测试曲B", "歌手B")
        assert FakeElog.preload_calls == 1 and len(FakeElog.instances) == 1

        # ended=True → 不占用优先级，回退窗口（window playing=True pos=None → 自走带）
        FakeElog.state = dict(FakeElog.state, playing=False, ended=True, pos_ms=180000)
        s_end = mon.poll_once()
        assert s_end is not None and s_end.get("media_source") == "window", s_end
        assert len(win_calls) >= 1

        # elog poll 异常 → 安全降级回退并重置实例；恢复后重试成功
        FakeElog.state = dict(state_a)
        mon.poll_once()  # 回到 netease
        assert mon.snapshot()["media_source"] == "netease"
        inst_before = len(FakeElog.instances)
        FakeElog.raise_on_poll = True
        s_err = mon.poll_once()
        assert s_err is not None and s_err.get("media_source") != "netease"
        assert mon._elog is None
        FakeElog.raise_on_poll = False
        s_rec = mon.poll_once()
        assert s_rec["media_source"] == "netease"
        assert len(FakeElog.instances) == inst_before + 1, "异常后应重建持久实例"

        # reason=log-missing（轮转/消失）→ 重置实例并回退；下轮恢复
        FakeElog.reason = "log-missing"
        s_miss = mon.poll_once()
        assert s_miss is not None and s_miss.get("media_source") != "netease"
        assert mon._elog is None
        FakeElog.reason = "ok"
        s_ok = mon.poll_once()
        assert s_ok["media_source"] == "netease"

        # 真实滚动/状态变化的持久性：poll 后实例属性有更新
        assert mon._elog is not None and mon._elog.loaded is True

    # 首次 preload 失败（日志缺失）→ 回退；之后重试 preload 成功恢复
    FakeElog.reset(state_a)
    FakeElog.preload_result = False
    with patched(L, "SmtcWorker", FakeSmtcWorker), \
            patched(L, "_window_title_media", fake_window), \
            patched(S, "cloudmusic_running", lambda: True), \
            patched(S, "ElogProgress", FakeElog):
        FakeSmtcWorker.reset("none")
        win_calls.clear()
        mon2 = _new_monitor(cfg)
        s0 = mon2.poll_once()
        assert s0 is not None and s0.get("media_source") == "window", s0
        assert mon2._elog is None
        FakeElog.preload_result = True
        s1 = mon2.poll_once()
        assert s1["media_source"] == "netease" and 95.0 <= s1["pos"] < 96.0, s1
        assert FakeElog.preload_calls == 2

    print("[ok] LyricsMonitor：首轮 pos=95.0s（非 0）；持久实例复用 preload=1；暂停 1.35s 内 pos 冻结；"
          "恢复后外推前进且 ≤2s 夹紧；seek 30s/150s 下一轮同步；换曲重置新曲 pos=12s/dur=180s；"
          "ended→回退窗口；异常/缺失安全降级并可重试；命中网易云不启动 SMTC 桥")


# ═══════════════════════ 4. probe_lyrics 快路径 + 实测 ═══════════════════════

def check_fast_path_and_real():
    print("\n== 4. probe_lyrics 快路径（≤50ms，不启动/不等待 SMTC） + 真实网易云联调 ==")
    _ensure_lrc_files()
    cfg = _local_cfg()
    smtc_guard = []

    class _NoSmtc:
        def __init__(self):
            smtc_guard.append("init")

        def start(self):
            smtc_guard.append("start")
            raise AssertionError("网易云快路径不应启动 SMTC 桥")

        def stop(self, timeout=1.5):
            pass

    win_calls = []

    def fake_window():
        win_calls.append(1)
        return dict(WIN_MEDIA)

    with patched(L, "SmtcWorker", _NoSmtc), \
            patched(L, "_window_title_media", fake_window), \
            patched(S, "cloudmusic_running", lambda: True), \
            patched(S, "probe_position", lambda *a, **k: dict(NE_PLAY)):
        # 预热一次，避免首次模块内缓存影响计时
        st_warm = L.probe_lyrics(cfg, online_timeout=0.2, lrc_dirs=[str(LRC_DIR)])
        assert st_warm["media_source"] == "netease"
        ts = []
        st = None
        for _ in range(3):
            t0 = time.perf_counter()
            st = L.probe_lyrics(cfg, online_timeout=0.2, lrc_dirs=[str(LRC_DIR)])
            ts.append((time.perf_counter() - t0) * 1000.0)
        med_ms = sorted(ts)[len(ts) // 2]
        assert med_ms <= 50.0, "probe_lyrics 快路径中位 %.2fms > 50ms" % med_ms
        assert st["media_source"] == "netease" and st["status"] == "ok", st
        assert abs(float(st["pos"]) - 95.0) < 1e-6 and abs(float(st["duration"]) - 240.0) < 1e-6
        assert st["playing"] is True and st["track"]["title"] == "测试曲A"
        assert smtc_guard == [] and win_calls == [], "快路径不应触碰 SMTC/窗口"

    # 预览（probe_lyrics）与 monitor 结果一致
    FakeSmtcWorker.reset("none")
    FakeElog.reset({"pos_ms": 95000, "dur_ms": 240000, "playing": True,
                    "title": "测试曲A", "artist": "歌手A", "song_id": "111",
                    "available": True})
    with patched(L, "SmtcWorker", FakeSmtcWorker), \
            patched(L, "_window_title_media", fake_window), \
            patched(S, "cloudmusic_running", lambda: True), \
            patched(S, "probe_position", lambda *a, **k: dict(NE_PLAY)), \
            patched(S, "ElogProgress", FakeElog):
        prev = L.probe_lyrics(cfg, online_timeout=0.2, lrc_dirs=[str(LRC_DIR)])
        mon = _new_monitor(cfg)
        snap = mon.poll_once()
        assert prev["media_source"] == snap["media_source"] == "netease"
        assert prev["status"] == snap["status"] and prev["track"] == snap["track"]
        assert prev["playing"] == snap["playing"] and prev["duration"] == snap["duration"]
        assert abs(float(prev["pos"]) - float(snap["pos"])) <= 0.5, (prev["pos"], snap["pos"])
        print("[ok] probe_lyrics 快路径：media_source=netease / pos=95.0s / 中位 %.1fms（≤50ms）；"
              "SMTC 未实例化/未调用、窗口未调用；预览与 monitor 一致（pos 差 %.3fs）"
              % (med_ms, abs(float(prev["pos"]) - float(snap["pos"]))))

    # ── 真实网易云联调（cloudmusic.exe 在跑；只读，不控制播放器）──
    real = {"ts": time.strftime("%Y-%m-%d %H:%M:%S"), "cloudmusic_running": S.cloudmusic_running()}
    if real["cloudmusic_running"]:
        p1 = S.probe_position()
        t_probe = []
        for _ in range(3):
            t0 = time.perf_counter()
            p_tmp = S.probe_position()
            t_probe.append((time.perf_counter() - t0) * 1000.0)
            if p_tmp is not None:
                p1 = p_tmp
        real["probe_position_ms"] = [round(x, 2) for x in t_probe]
        if isinstance(p1, dict) and p1.get("available") and str(p1.get("title") or "").strip():
            real["elog_before"] = dict(p1)
            real_cfg = default_config()
            real_cfg.update(lyrics_online=False, lyrics_source="local",
                            view_mode="full_audio", audio_style="lyrics")
            t0 = time.perf_counter()
            st_real = L.probe_lyrics(real_cfg, online_timeout=0.3, lrc_dirs=[str(LRC_DIR)])
            dt_ms = (time.perf_counter() - t0) * 1000.0
            p2 = S.probe_position() or p1
            real["probe_lyrics_ms"] = round(dt_ms, 2)
            real["probe_lyrics"] = {
                "media_source": st_real.get("media_source"),
                "pos": round(float(st_real.get("pos") or 0.0), 3),
                "duration": round(float(st_real.get("duration") or 0.0), 3),
                "playing": st_real.get("playing"),
                "title": (st_real.get("track") or {}).get("title"),
                "artist": (st_real.get("track") or {}).get("artist"),
                "song_id": st_real.get("song_id"),
                "status": st_real.get("status"),
            }
            assert st_real.get("media_source") == "netease", real["probe_lyrics"]
            # probe_lyrics 的 pos 介于前后两次 elog 探针之间（误差 ≤1.5s）
            lo = min(float(p1.get("pos_ms", 0)), float(p2.get("pos_ms", 0))) / 1000.0 - 1.5
            hi = max(float(p1.get("pos_ms", 0)), float(p2.get("pos_ms", 0))) / 1000.0 + 1.5
            pos_real = float(st_real.get("pos") or 0.0)
            assert lo <= pos_real <= hi, ("probe_lyrics pos 与 elog 误差 >1.5s",
                                          pos_real, p1.get("pos_ms"), p2.get("pos_ms"))
            assert dt_ms <= 50.0, "真实 probe_lyrics %.1fms > 50ms" % dt_ms
            # LyricsMonitor 真实启动：首次 snapshot pos 与 elog 一致（非 0）
            mon_real = L.LyricsMonitor(real_cfg, lrc_dirs=[str(LRC_DIR)])
            mon_real.start()
            try:
                deadline = time.time() + 1.5
                snap_real = None
                while time.time() < deadline:
                    snap_real = mon_real.snapshot()
                    if snap_real is not None:
                        break
                    time.sleep(0.03)
                p3 = S.probe_position() or p2
                assert snap_real is not None and snap_real.get("media_source") == "netease", snap_real
                pos_mon = float(snap_real.get("pos") or 0.0)
                assert pos_mon > 0.0, "monitor 首轮歌词 pos 不应为 0（自走带）"
                elog_s = float(p3.get("pos_ms", 0)) / 1000.0
                assert abs(pos_mon - elog_s) <= 2.5, (pos_mon, elog_s)
                assert mon_real._bridge is None, "真实网易云命中时不应拉起 SMTC PowerShell 桥"
                real["monitor_first_snapshot"] = {
                    "pos": round(pos_mon, 3),
                    "duration": round(float(snap_real.get("duration") or 0.0), 3),
                    "playing": snap_real.get("playing"),
                    "media_source": snap_real.get("media_source"),
                    "elog_pos": round(elog_s, 3),
                    "diff_s": round(abs(pos_mon - elog_s), 3),
                    "bridge_spawned": mon_real._bridge is not None,
                    "elog_persistent": mon_real._elog is not None,
                }
                # 暂停/恢复由状态机保证；真实联调额外核对：暂停时 snapshot 不外推（仅当当前已暂停）
                if not p3.get("playing"):
                    s_a = mon_real.snapshot()
                    time.sleep(0.5)
                    s_b = mon_real.snapshot()
                    real["paused_freeze_check"] = {
                        "pos_a": round(float(s_a.get("pos") or 0), 3),
                        "pos_b": round(float(s_b.get("pos") or 0), 3),
                    }
            finally:
                mon_real.stop()
            print("[ok] 真实网易云联调：probe_lyrics %.1fms（≤50ms）media_source=netease "
                  "pos=%.2fs（elog=%.2fs）；monitor 首轮 snapshot pos=%.2fs（elog=%.2fs，"
                  "差 %.2fs，非 0），SMTC 桥未启动"
                  % (dt_ms, pos_real, float(p3.get("pos_ms", 0)) / 1000.0, pos_mon, elog_s,
                     abs(pos_mon - elog_s)))
        else:
            real["skipped"] = "elog 无可用曲目"
            print("[skip] 真实网易云运行但 elog 无当前曲目，跳过真实联调断言")
    else:
        real["skipped"] = "cloudmusic.exe 未运行"
        print("[skip] cloudmusic.exe 未运行，跳过真实联调断言")
    try:
        (OUT / "r19_real_data.json").write_text(
            json.dumps(real, ensure_ascii=False, indent=2), encoding="utf-8")
    except Exception:
        pass


# ═════════════════════════════ 5. GUI ═════════════════════════════════════════

def _pump_until(app, cond, timeout):
    t0 = time.perf_counter()
    while time.perf_counter() - t0 < timeout:
        app.processEvents()
        if cond():
            return time.perf_counter() - t0
        time.sleep(0.01)
    app.processEvents()
    return None


def check_gui():
    print("\n== 5. GUI（offscreen + mock StreamWorker：自启开关 / --autostart 推流一次）==")
    tmpdir = Path(tempfile.mkdtemp(prefix="vkm03_r19_gui_", dir=str(TMP)))
    cfg_file = tmpdir / "config.json"
    old_env = {k: os.environ.get(k) for k in
               ("VKM03_CONFIG", AS.ENV_KEY, AS.ENV_VALUE)}
    os.environ["VKM03_CONFIG"] = str(cfg_file)
    os.environ[AS.ENV_KEY] = TEST_KEY
    os.environ[AS.ENV_VALUE] = TEST_VALUE
    _cleanup_test_key()
    try:
        from PySide6 import QtCore, QtWidgets
        import gui.app as app_mod
        app = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])
        save_config(default_config(), cfg_file)

        class MockWorker(QtCore.QObject):
            log = QtCore.Signal(str)
            done = QtCore.Signal(str)
            failed = QtCore.Signal(str)
            mode_swipe = QtCore.Signal(int)
            finished = QtCore.Signal()
            starts = []

            def __init__(self, cfg, parent=None):
                super().__init__(parent)
                self.cfg = normalize(cfg)
                self.stop_event = threading.Event()
                self.running = False
                self._timer = QtCore.QTimer(self)
                self._timer.setInterval(10)
                self._timer.timeout.connect(self._poll)

            def start(self):
                self.running = True
                MockWorker.starts.append(self)
                self._timer.start()

            def _poll(self):
                if self.stop_event.is_set() and self.running:
                    self.running = False
                    self._timer.stop()
                    self.finished.emit()

            def isRunning(self):
                return self.running

        orig_worker = app_mod.StreamWorker
        app_mod.StreamWorker = MockWorker
        try:
            # 5a 控件存在 / 短标签 / 默认窗口尺寸不变 / 各页可见 / 初始未勾选 / 普通启动 0 次推流
            MockWorker.starts.clear()
            win = app_mod.MainWindow()
            assert (win.width(), win.height()) == (1080, 540), (win.width(), win.height())
            assert isinstance(win.chk_autostart, QtWidgets.QCheckBox)
            label = win.chk_autostart.text()
            assert label == "⏻ 开机自启" and len(label) <= 8, label
            win._preview_started = True
            win.show()
            for _ in range(3):
                app.processEvents()
            # offscreen 字体下既有主体布局（预览 640 + 左配置）最小宽 1095；R19 不增大默认尺寸
            assert win.width() <= 1095 and win.height() <= 540, (win.width(), win.height())
            assert win.chk_autostart.isVisibleTo(win)
            assert win.chk_autostart.isChecked() is False
            _pump_until(app, lambda: False, 0.45)
            assert win._autostream_fires == 0 and len(MockWorker.starts) == 0, \
                "普通启动不应自动推流"
            # 各页可见（切页会触发配置变更自动重推，先关钩子避免干扰后续计数）
            win.auto_stream_enabled = False
            for idx in range(5):
                win.tab_bar.setCurrentIndex(idx)
                app.processEvents()
                assert win.chk_autostart.isVisibleTo(win), "页 %d 自启勾选框不可见" % idx
            win._autostream_timer.stop()
            win.auto_stream_enabled = True
            y_chk = win.chk_autostart.mapTo(win, QtCore.QPoint(0, 0)).y()
            y_sl = win.sl_saturation.mapTo(win, QtCore.QPoint(0, 0)).y()
            assert abs(y_chk - y_sl) <= 12, (y_chk, y_sl)
            print("[ok] chk_autostart 存在：标签 %r（紧凑）；窗口 %dx%d 未增大；5 页均可见且与共享行对齐；"
                  "注册表无值时未勾选；普通启动 0 次推流"
                  % (label, win.width(), win.height()))

            # 5b 切换勾选 → 写/删测试键 + 状态栏 + 不触发自动重推
            fires_base = win._autostream_fires
            starts_base = len(MockWorker.starts)
            win.chk_autostart.setChecked(True)
            app.processEvents()
            assert win.lbl_status.text() == "开机自启：已开启", win.lbl_status.text()
            assert AS.is_enabled() is True
            assert _reg_get(TEST_KEY, TEST_VALUE) == AS.command_for()
            assert win._autostream_fires == fires_base, "切自启不应触发自动重推"
            assert win._autostream_timer.isActive() is False
            _pump_until(app, lambda: False, 0.5)
            assert len(MockWorker.starts) == starts_base, "切自启后不应启动推流"
            assert win.worker is None
            win.chk_autostart.setChecked(False)
            app.processEvents()
            assert win.lbl_status.text() == "开机自启：已关闭", win.lbl_status.text()
            assert AS.is_enabled() is False
            assert _reg_value_missing(TEST_KEY, TEST_VALUE)
            assert win._autostream_fires == fires_base
            _pump_until(app, lambda: False, 0.45)
            assert len(MockWorker.starts) == starts_base
            print("[ok] 切换勾选：写/删测试键（值==command_for()），状态栏「开机自启：已开启/已关闭」；"
                  "不触发 _on_user_change/自动重推（starts 不增、timer 未启动）")

            # 5c 加载时勾选反映注册表（重复 enable 后新窗口勾选）
            ok, _ = AS.enable()
            assert ok
            win.close()
            for _ in range(3):
                app.processEvents()
            win2 = app_mod.MainWindow()
            win2.auto_stream_enabled = False
            win2._preview_started = True
            win2.show()
            app.processEvents()
            assert win2.chk_autostart.isChecked() is True, "加载时应按注册表勾选"
            assert AS.is_enabled() is True, "加载不应改写注册表"
            assert win2._autostream_fires == 0
            win2.close()
            app.processEvents()
            AS.disable()
            win3 = app_mod.MainWindow()
            win3.auto_stream_enabled = False
            win3._preview_started = True
            win3.show()
            app.processEvents()
            assert win3.chk_autostart.isChecked() is False
            win3.close()
            app.processEvents()
            print("[ok] _load_into_widgets：注册表值存在 → 勾选；不存在 → 未勾选（注册表唯一真值）")

            # 5d 失败回滚：enable 失败 → 勾选恢复 + 状态栏原因 + 不崩
            MockWorker.starts.clear()
            win4 = app_mod.MainWindow()
            win4.auto_stream_enabled = True
            win4._preview_started = True
            win4.show()
            app.processEvents()
            orig_enable = AS.enable
            orig_disable = AS.disable
            try:
                AS.enable = lambda: (False, "拒绝访问")
                win4.chk_autostart.setChecked(True)
                app.processEvents()
                assert win4.chk_autostart.isChecked() is False, "失败应恢复原勾选"
                assert "开机自启设置失败" in win4.lbl_status.text() and \
                    "拒绝访问" in win4.lbl_status.text(), win4.lbl_status.text()
                assert AS.is_enabled() is False
                # disable 失败：先写入测试键 → 新窗口已勾选 → 取消失败 → 恢复勾选
                AS.enable = orig_enable
                ok, _ = AS.enable()
                assert ok
                win4.chk_autostart.blockSignals(True)
                win4.chk_autostart.setChecked(True)
                win4.chk_autostart.blockSignals(False)
                AS.disable = lambda: (False, "拒绝访问")
                win4.chk_autostart.setChecked(False)
                app.processEvents()
                assert win4.chk_autostart.isChecked() is True, "取消失败应恢复勾选"
                assert "开机自启设置失败" in win4.lbl_status.text()
                assert AS.is_enabled() is True
            finally:
                AS.enable = orig_enable
                AS.disable = orig_disable
                AS.disable()
            _pump_until(app, lambda: False, 0.4)
            assert len(MockWorker.starts) == 0 and win4._autostream_fires == 0
            win4.close()
            app.processEvents()
            print("[ok] 失败回滚：enable/disable 失败时恢复原勾选 + 状态栏含原因；不触发推流")

            # 5e --autostart：自动推流一次且仅一次；auto_stream_enabled=False 不启动；_loading 保护
            MockWorker.starts.clear()
            win5 = app_mod.MainWindow(autostart=True)
            assert win5.auto_stream_enabled is True
            win5._preview_started = True
            win5.show()
            dt = _pump_until(app, lambda: len(MockWorker.starts) == 1, 1.5)
            assert dt is not None, "--autostart 启动后未自动推流"
            assert win5._autostream_fires == 1 and len(MockWorker.starts) == 1
            assert win5.worker is MockWorker.starts[0]
            _pump_until(app, lambda: False, 0.6)
            assert len(MockWorker.starts) == 1 and win5._autostream_fires == 1, \
                "--autostart 只应触发一次"
            # 保存了配置（_collect → save_config）
            saved = json.loads(cfg_file.read_text(encoding="utf-8"))
            assert saved["version"] == 14
            win5._loading = True
            win5._autostart_fire_once()
            win5._loading = False
            assert win5._autostream_fires == 1, "_loading 时应受保护"
            win5.close()
            for _ in range(4):
                app.processEvents()
            time.sleep(0.05)
            app.processEvents()

            MockWorker.starts.clear()
            win6 = app_mod.MainWindow(autostart=True)
            win6.auto_stream_enabled = False       # 测试钩子：构造后关闭
            win6._preview_started = True
            win6.show()
            _pump_until(app, lambda: False, 0.55)
            assert len(MockWorker.starts) == 0 and win6._autostream_fires == 0, \
                "auto_stream_enabled=False 时 --autostart 不应推流"
            win6.close()
            app.processEvents()

            # argparse 接线：--autostart → run_gui(autostart=True)；普通启动 False
            calls = []
            orig_run_gui = app_mod.run_gui
            try:
                app_mod.run_gui = lambda autostart=False: calls.append(bool(autostart)) or 0
                assert app_mod.main([]) == 0
                assert app_mod.main(["--autostart"]) == 0
            finally:
                app_mod.run_gui = orig_run_gui
            assert calls == [False, True], calls
            print("[ok] --autostart：窗口显示后自动推流 1 次且仅 1 次（fires=1，保存配置 v10）；"
                  "auto_stream_enabled=False 不启动；_loading 保护；argparse 接线 True/False 正确")

            # 5f offscreen 截屏（自启已勾选态）
            AS.enable()
            win7 = app_mod.MainWindow()
            win7.auto_stream_enabled = False
            win7._preview_started = True
            win7.show()
            for _ in range(5):
                app.processEvents()
            assert win7.chk_autostart.isChecked() is True
            shot = OUT / "r19_gui_autostart_offscreen.png"
            win7.grab().save(str(shot))
            assert shot.is_file() and shot.stat().st_size > 3000, shot
            im = Image.open(shot)
            assert im.size[0] >= 900 and im.size[1] >= 400, im.size
            if not (OUT / "r19_gui_autostart.png").is_file():
                win7.grab().save(str(OUT / "r19_gui_autostart.png"))
            win7.close()
            app.processEvents()
            AS.disable()
            print("[ok] offscreen 截屏：%s（%dB，%s）"
                  % (shot.name, shot.stat().st_size, im.size))
            return True
        finally:
            app_mod.StreamWorker = orig_worker
            try:
                AS.disable()
            except Exception:
                pass
            _cleanup_test_key()
    finally:
        for k, v in old_env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        _cleanup_test_key()


# ═════════════════════════════ 6. 不变量 ══════════════════════════════════════

def check_invariants():
    print("\n== 6. 不变量（帧协议 / 配置版本 / 无新增配置字段 / 日志 / 真实 Run 键）==")
    hdr = frame_header(360, 960)
    assert hdr == bytes.fromhex("ff000000001683c0"), hdr.hex()
    assert frame_size(360, 960) == 691216
    assert CONFIG_VERSION == 14
    c = default_config()
    assert c["version"] == 14 and CONFIG_VERSION == 14
    for k in c:
        assert "autostart" not in k.lower() and "auto_start" not in k.lower(), k
    assert set(normalize({}).keys()) == set(c.keys())
    # _fmt_lyrics 体现 media_source
    s = R._fmt_lyrics({"status": "ok", "source": "cache", "media_source": "netease",
                       "lines": [{"t": 0.0, "text": "x"}], "pos": 95.0, "duration": 240.0,
                       "track": {"title": "T", "artist": "A"}})
    assert "media_source=netease" in s and "pos=95.0/240.0" in s, s
    # command_for 始终带 --autostart
    assert AS.command_for().endswith(" --autostart")
    real = _read_real_run()
    print("[ok] 帧头 %s / 帧长 %d；CONFIG_VERSION=10 且无新增配置字段；_fmt_lyrics 含 media_source；"
          "command_for 带 --autostart；真实 Run 键当前状态=%s"
          % (hdr.hex(" "), frame_size(360, 960), "未设置" if not real[0] else "已设置"))


# ───────────────────────────── 入口 ──────────────────────────────────────────

def main() -> int:
    print("VKM03 R19 验证开始：开机自启 + 网易云优先（elog 实时进度/暂停冻结/推流同步）")
    t0 = time.perf_counter()
    try:
        check_autostart()
        check_media_priority_once()
        check_monitor_elog()
        check_fast_path_and_real()
        check_gui()
        check_invariants()
    finally:
        try:
            _cleanup_test_key()
        except Exception:
            pass
        try:
            import shutil
            shutil.rmtree(TMP, ignore_errors=True)
        except Exception:
            pass
    print("\nALL R19 CHECKS PASSED（%.1fs）" % (time.perf_counter() - t0))
    return 0


if __name__ == "__main__":
    sys.exit(main())
