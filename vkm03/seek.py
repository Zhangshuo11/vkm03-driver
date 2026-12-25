"""R12 网易云精确 seek：orpheus 协议投递 + 窗口压制守卫 + elog 播放进度读取。

背景（产品方调研 + 参考开源项目 jx70/dsh-cloudmusic-player 的设计文档与 elog 实现）：
  · 网易云客户端 3.x 注册了私有协议 orpheus://，格式 `orpheus://<base64(JSON)>`，
    JSON 为 `{"cmd":"seek","value":<秒>}`（真跳转：audioplayer.cpp DoSeek）。
  · 客户端收到任何 orpheus 消息都会无条件 showWindow（2~3 拨迟到 show，最晚 ~7.3s），
    因此投递前必须先遮住窗口（空 region + alpha=0 layered 或记录 z 序），投递后起
    后台守卫盯满 8 秒以上，把后续 show 按回去、还原被写成假几何的 rcNormalPosition、
    清空 OrpheusShadow 边框窗 region（否则顶部留白带）；用户主动点任务栏/托盘时
    让位（光标落在 shell 且左键按下）。
  · 播放进度从 `%LOCALAPPDATA%\\NetEase\\CloudMusic\\cloudmusic.elog` 解出：逐字节
    替换解码表 + 行状态机（track / started / state / setPlayingPosition / end ...），
    只读事件行，不读也不落盘 musicurl。

本模块纯标准库（ctypes），不新增依赖；所有对外函数失败安全（不向主循环抛异常）。
MIT License.
"""

from __future__ import annotations

import base64
import collections
import ctypes
import json
import math
import os
import re
import threading
import time
from pathlib import Path

# ───────────────────────────── 常量 ──────────────────────────────────────────

SEEK_END_MARGIN_S = 0.5        # 目标秒数上限 = duration - 0.5s
PENDING_SEEK_MS = 2500         # 投递后日志确认前，按目标位置推算的最长时间
PENDING_SEEK_TOLERANCE_MS = 1500

# 窗口压制守卫（参考实测：最晚一拨 show 在 7.1~7.3s）
GUARD_MIN_S = 8.5              # 至少盯 8 秒以上
GUARD_QUIET_S = 1.5            # 且最近一次"被 show"后安静 1.5s 才收敛
GUARD_MAX_S = 12.0             # 硬上限
GUARD_TICK_S = 0.07            # 轮询间隔
GUARD_REHIDE_CAP = 40          # 最小化/隐藏态按回上限（同参考实现）
GUARD_ICONIC_RETRY = 8         # 收尾确认 IsIconic 重试次数
GUARD_ICONIC_RETRY_S = 0.04

GWL_EXSTYLE = -20
WS_EX_LAYERED = 0x00080000
LWA_ALPHA = 0x2
SW_HIDE = 0
SW_MINIMIZE = 6
SW_SHOWMINNOACTIVE = 7
SWP_NOSIZE = 0x0001
SWP_NOMOVE = 0x0002
SWP_NOACTIVATE = 0x0010
SWP_NOZORDER = 0x0004
HWND_BOTTOM = 1
GW_HWNDNEXT = 2
GW_HWNDPREV = 3
VK_LBUTTON = 0x01

ELOG_DIR_REL = ("NetEase", "CloudMusic")
ELOG_NAME = "cloudmusic.elog"


# ───────────────────────────── orpheus 协议 ──────────────────────────────────

def build_seek_url(seconds: float) -> str:
    """`orpheus://<base64({"cmd":"seek","value":秒})>`（紧凑 JSON、UTF-8、标准 base64）。"""
    try:
        sec = float(seconds)
    except (TypeError, ValueError):
        sec = 0.0
    if sec != sec or not math.isfinite(sec):
        sec = 0.0
    sec = max(0.0, sec)
    payload = {"cmd": "seek", "value": round(sec, 3)}
    raw = json.dumps(payload, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    return "orpheus://" + base64.b64encode(raw).decode("ascii")


def parse_seek_url(url: str):
    """反向解析（测试/诊断用）：`orpheus://...` → dict 或 None。"""
    try:
        s = str(url or "")
        if not s.startswith("orpheus://"):
            return None
        raw = base64.b64decode(s[len("orpheus://"):], validate=True)
        obj = json.loads(raw.decode("utf-8"))
        return obj if isinstance(obj, dict) else None
    except Exception:
        return None


def seek_seconds_for_ratio(ratio: float, duration: float,
                           margin: float = SEEK_END_MARGIN_S) -> float:
    """ratio(0..1) × 总时长 → 目标秒数，夹紧在 [0, duration - margin]。"""
    try:
        r = float(ratio)
    except (TypeError, ValueError):
        r = 0.0
    if r != r:
        r = 0.0
    r = max(0.0, min(1.0, r))
    try:
        d = float(duration)
    except (TypeError, ValueError):
        d = 0.0
    if d != d or d <= 0.0 or not math.isfinite(d):
        return 0.0
    hi = max(0.0, d - max(0.0, float(margin)))
    return max(0.0, min(hi, r * d))


def default_elog_path() -> str:
    base = os.environ.get("LOCALAPPDATA") or ""
    if not base:
        return ""
    return str(Path(base).joinpath(*ELOG_DIR_REL, ELOG_NAME))


# ───────────────────────────── elog 解码 ─────────────────────────────────────

def _make_elog_tables():
    dec = bytearray(256)
    for b in range(256):
        high = b >> 4
        low = b & 0x0F
        hx = (high ^ ((low + 8) % 16)) % 16
        dec[b] = (hx * 16 + (b >> 6) * 4 + ((~high) & 3)) & 0xFF
    enc = bytearray(256)
    for b in range(256):
        enc[dec[b]] = b
    return bytes(dec), bytes(enc)


DECODE_TABLE, ENCODE_TABLE = _make_elog_tables()
ENCODED_NEWLINE = ENCODE_TABLE[0x0A]        # 本机实测 145 (0x91)，算出不硬编码


def decode_elog(buf) -> str:
    """把 elog 原始字节解成可读文本（逐字节替换，非压缩/加密）。"""
    try:
        b = bytes(buf)
    except Exception:
        return ""
    return b.translate(DECODE_TABLE).decode("utf-8", "replace")


def encode_elog(text: str) -> bytes:
    """把文本编码成 elog 字节（造 mock 日志用；decode_elog 的逆）。"""
    return str(text).encode("utf-8").translate(ENCODE_TABLE)


_HEADER_RE = re.compile(
    r"^\[(\d+):(\d+):(\d{4})/(\d{6}):(\d+):([A-Z]+):([\w.-]+)\((\d+)\)\]"
    r"(?:\s+\[(\d{4})-(\d{2})-(\d{2}) (\d{2}):(\d{2}):(\d{2})\])?")
_TAG_RE = re.compile(r"^\s*(?:【[^】]*】)?\s*")


def parse_elog_header(line: str):
    """解行头 → {"pid","uptime_ms","wall_ms","rest"}；解不出返回 None。"""
    if not isinstance(line, str) or len(line) < 20:
        return None
    m = _HEADER_RE.match(line)
    if not m:
        return None
    try:
        pid = int(m.group(1))
        uptime_ms = int(m.group(5))
    except (TypeError, ValueError):
        return None
    wall_ms = 0
    if m.group(9):
        try:
            y, mo, d = int(m.group(9)), int(m.group(10)), int(m.group(11))
            hh, mm, ss = int(m.group(12)), int(m.group(13)), int(m.group(14))
            wall_ms = int(time.mktime((y, mo, d, hh, mm, ss, 0, 0, -1)) * 1000.0)
        except Exception:
            wall_ms = 0
    rest = line[m.end():]
    rest = _TAG_RE.sub("", rest, count=1)
    return {"pid": pid, "uptime_ms": uptime_ms, "wall_ms": wall_ms, "rest": rest}


def event_time_of(header: dict, now_ms: float, uptime_now_ms: float) -> float:
    """开机毫秒 → Unix 毫秒；与墙钟差 >5s（休眠/对时）改用墙钟。"""
    base = float(now_ms) - (float(uptime_now_ms) - float(header["uptime_ms"]))
    w = float(header.get("wall_ms") or 0.0)
    if w > 0 and abs(w - base) > 5000.0:
        return w
    return base


def _first_string(text: str, key: str) -> str:
    m = re.search(r'"%s"\s*:\s*"((?:[^"\\]|\\.)*)"' % re.escape(key), text)
    return m.group(1) if m else ""


def _first_number(text: str, key: str) -> float:
    m = re.search(r'"%s"\s*:\s*(-?\d+(?:\.\d+)?)' % re.escape(key), text)
    if not m:
        return 0.0
    try:
        v = float(m.group(1))
    except (TypeError, ValueError):
        return 0.0
    return v if math.isfinite(v) else 0.0


def _unescape_json(s: str) -> str:
    if not s or "\\" not in s:
        return s
    try:
        return json.loads('"%s"' % s)
    except Exception:
        return s


def extract_track(text: str):
    """从曲目 JSON（可能被截断）里用正则抠出 songId/title/artist/album/duration。"""
    if not isinstance(text, str):
        return None
    head = text[:6000]
    song_id = _first_string(head, "id")
    if not song_id:
        return None
    title = _first_string(head, "name")
    if not title:
        return None
    artist = ""
    am = re.search(r'"artists"\s*:\s*\[\s*\{[\s\S]{0,400}?"name"\s*:\s*"((?:[^"\\]|\\.)*)"', head)
    if am:
        artist = am.group(1)
    album = ""
    bm = re.search(r'"album"\s*:\s*\{[\s\S]{0,300}?"name"\s*:\s*"((?:[^"\\]|\\.)*)"', head)
    if bm:
        album = bm.group(1)
    dur = int(_first_number(head, "duration"))
    return {"song_id": song_id, "title": _unescape_json(title),
            "artist": _unescape_json(artist), "album": _unescape_json(album),
            "duration_ms": dur if dur > 0 else 0}


MARK_TRACK_PLAY = '"playOneTrackInPlayingList"'
MARK_TRACK_PRIV = '"checkPlayPrivilege"'
MARK_STARTED = "native播放资源load完成，开始播放"
MARK_STATE = '"native播放state"'
MARK_SEEK = '"setPlayingPosition"'
MARK_META_PLAY = '"nativePlay"'
MARK_META_CUR = '"refreshCurPlaying"'
MARK_END = '"onPlayEnd handle reason"'
MARK_EXIT_APP = "exitApp"
_PROC_EXIT_RE = re.compile(r"Process\s+(\d+)\s+exited")


def classify_line(rest: str):
    """判断解码后的行正文属于哪种播放事件；无关行返回 None。"""
    if not isinstance(rest, str) or not rest:
        return None
    if MARK_TRACK_PLAY in rest:
        return "track"
    if MARK_TRACK_PRIV in rest:
        return "track"
    if MARK_STARTED in rest:
        return "started"
    if MARK_META_PLAY in rest:
        return "trackmeta"
    if MARK_META_CUR in rest:
        return "trackmeta"
    if MARK_STATE in rest:
        return "state"
    if MARK_SEEK in rest:
        return "seek"
    if MARK_END in rest:
        return "end"
    if MARK_EXIT_APP in rest:
        return "exit-app"
    if _PROC_EXIT_RE.search(rest):
        return "exit-process"
    return None


def _get_tick_count64() -> float:
    try:
        k32 = ctypes.windll.kernel32
        k32.GetTickCount64.restype = ctypes.c_ulonglong
        k32.GetTickCount64.argtypes = []
        return float(k32.GetTickCount64())
    except Exception:
        return float(time.monotonic() * 1000.0)


class ElogProgress:
    """只读增量读取 cloudmusic.elog 并回放播放状态机 → 精确播放位置。

    - preload()：从尾部按 1MB 块向前扫（上限 max_scan_bytes=16MB），找到最近一条
      曲目事件后正序回放它之后的行；
    - poll()：只读新增的尾部字节，按字节保留半行 carry（不劈坏 UTF-8 汉字）；
    - probe(now_ms) → {"pos_ms","dur_ms","playing","song_id","title",...} 或 None；
    - note_seek(ms)：投递后日志确认前按目标位置临时推算（最长 2.5s）。
    所有方法失败安全（日志不存在/轮转/脏行都只降级不抛异常）。
    """

    def __init__(self, path: str | None = None, max_scan_bytes: int = 16 * 1024 * 1024,
                 clock_ms=None, uptime_fn=None):
        self.path = str(path) if path else default_elog_path()
        self.max_scan_bytes = int(max_scan_bytes)
        self._clock_ms = clock_ms or (lambda: time.time() * 1000.0)
        self._uptime_fn = uptime_fn or _get_tick_count64
        self.loaded = False
        self.offset = 0
        self.carry = b""
        self.last_size = 0
        self.line_count = 0
        self.error_count = 0
        self.available = False
        self.reason = "not-started"
        self.app_pid = 0
        self._reset()

    def _reset(self):
        self.track = None
        self.song_id = ""
        self.anchor = None
        self.pending_seek = None
        self.pending_meta = None
        self.pausing = True
        self.ended = False
        self.last_event_at = 0.0
        self.last_track_start_at = 0.0

    def close(self) -> None:
        pass

    def _read_bytes(self, start: int, length: int) -> bytes:
        with open(self.path, "rb") as f:
            f.seek(max(0, int(start)))
            return f.read(int(length))

    # -- 预载 / 增量 --
    def preload(self, now_ms: float | None = None) -> bool:
        now_ms = self._clock_ms() if now_ms is None else float(now_ms)
        self._reset()
        self.loaded = True
        self.carry = b""
        self.line_count = 0
        try:
            st = os.stat(self.path)
        except Exception:
            self.available = False
            self.reason = "log-missing"
            return False
        size = int(st.st_size)
        self.last_size = size
        chunk_sz = 1024 * 1024
        limit = min(size, self.max_scan_bytes)
        tail_text = ""
        scanned = 0
        found_track = False
        started_at_zero = False
        while scanned < limit:
            read_size = min(chunk_sz, limit - scanned)
            start = size - scanned - read_size
            if start <= 0:
                started_at_zero = True
            try:
                chunk = self._read_bytes(max(0, start), read_size)
            except Exception:
                self.error_count += 1
                self.available = False
                self.reason = "log-read-failed"
                return False
            tail_text = decode_elog(chunk) + tail_text
            scanned += read_size
            if MARK_TRACK_PLAY in tail_text or MARK_TRACK_PRIV in tail_text:
                found_track = True
                break
        body = tail_text
        if not started_at_zero:
            i = tail_text.find("\n")
            body = tail_text[i + 1:] if i >= 0 else ""
        elif body.startswith("\n"):
            body = body[1:]
        if found_track:
            cut = max(body.rfind(MARK_TRACK_PLAY), body.rfind(MARK_TRACK_PRIV))
            if cut > 0:
                ls = body.rfind("\n", 0, cut)
                if ls >= 0:
                    body = body[ls + 1:]
        self.offset = size
        self._replay(body, now_ms)
        self.available = bool(self.track)
        self.reason = "ok" if self.track else (
            "track-incomplete" if found_track else "no-track-yet")
        return True

    def poll(self, now_ms: float | None = None) -> bool:
        if not self.loaded:
            return self.preload(now_ms)
        now_ms = self._clock_ms() if now_ms is None else float(now_ms)
        try:
            st = os.stat(self.path)
        except Exception:
            self.available = False
            self.reason = "log-missing"
            return False
        size = int(st.st_size)
        if size < self.offset:                 # 轮转/清空：重来
            self.preload(now_ms)
            return True
        self.last_size = size
        if size == self.offset:
            return False
        try:
            chunk = self._read_bytes(self.offset, size - self.offset)
        except Exception:
            self.error_count += 1
            self.reason = "log-read-failed"
            return False
        self.offset = size
        merged = self.carry + chunk
        last_nl = merged.rfind(bytes((ENCODED_NEWLINE,)))
        if last_nl < 0:
            self.carry = merged if len(merged) <= 1024 * 1024 else b""
            return False
        complete = merged[:last_nl + 1]
        self.carry = bytes(merged[last_nl + 1:])
        self._replay(decode_elog(complete), now_ms)
        if self.track and not self.available:
            self.available = True
            self.reason = "ok"
        return True

    # -- 回放 --
    def _replay(self, text: str, now_ms: float) -> None:
        if not text:
            return
        try:
            uptime_now = float(self._uptime_fn())
        except Exception:
            uptime_now = 0.0
        for line in text.split("\n"):
            if not line or line[0] != "[":
                continue
            self.line_count += 1
            h = parse_elog_header(line)
            if not h:
                continue
            if h["pid"]:
                self.app_pid = h["pid"]
            ev = classify_line(h["rest"])
            if not ev:
                continue
            t = event_time_of(h, now_ms, uptime_now)
            try:
                self._apply(ev, h["rest"], t, now_ms)
            except Exception:
                self.error_count += 1

    def _apply(self, ev: str, rest: str, t: float, now_ms: float) -> None:
        if ev == "track":
            i = rest.find("{")
            raw = extract_track(rest[i:] if i >= 0 else rest)
            if not raw:
                return
            same = bool(self.track and self.track.get("song_id") == raw["song_id"])
            dup = same and self.last_track_start_at > 0 and abs(t - self.last_track_start_at) < 1500
            self.track = dict(raw)
            self.song_id = raw["song_id"]
            if not dup:
                self.anchor = {"at": t, "pos_ms": 0.0}
                self.pausing = False
                self.ended = False
            self.last_track_start_at = t
            self.last_event_at = t
        elif ev == "trackmeta":
            i = rest.find("{")
            raw = extract_track(rest[i:] if i >= 0 else rest)
            if not raw:
                return
            if self.track and self.track.get("song_id") == raw["song_id"]:
                for k in ("title", "artist", "album"):
                    if not self.track.get(k) and raw.get(k):
                        self.track[k] = raw[k]
                if not self.track.get("duration_ms") and raw.get("duration_ms"):
                    self.track["duration_ms"] = raw["duration_ms"]
            else:
                self.pending_meta = raw
            self.last_event_at = t
        elif ev == "started":
            m = re.search(r'"songId"\s*:\s*"(\d+)"', rest)
            dm = re.search(r'"songDuration"\s*:\s*"(\d+)"', rest)
            sid = m.group(1) if m else ""
            pm = self.pending_meta
            if sid and (not self.track or self.track.get("song_id") != sid):
                if pm and pm.get("song_id") == sid:
                    self.track = dict(pm)
                else:
                    self.track = {"song_id": sid, "title": "", "artist": "",
                                  "album": "", "duration_ms": 0}
                self.song_id = sid
            if pm and self.track and self.track.get("song_id") == pm.get("song_id"):
                for k in ("title", "artist", "album"):
                    if not self.track.get(k) and pm.get(k):
                        self.track[k] = pm[k]
                if not self.track.get("duration_ms") and pm.get("duration_ms"):
                    self.track["duration_ms"] = pm["duration_ms"]
            if dm and self.track and not self.track.get("duration_ms"):
                try:
                    self.track["duration_ms"] = int(dm.group(1))
                except (TypeError, ValueError):
                    pass
            self.pending_meta = None
            self.anchor = {"at": t, "pos_ms": 0.0}
            self.pausing = False
            self.ended = False
            self.last_event_at = t
        elif ev == "state":
            pos = rest.find(MARK_STATE)
            after = rest[pos + len(MARK_STATE):] if pos >= 0 else ""
            m = re.match(r"^\s*,\s*(\d+)", after)
            if not m:
                return
            flag = int(m.group(1))
            at = self._position_at(t)
            self.anchor = {"at": t, "pos_ms": at}
            self.pausing = flag == 2
            if not self.pausing:
                self.ended = False
            idm = re.search(r'"(\d+)_[^"]*"', after)
            if idm and self.track and not self.track.get("song_id"):
                self.track["song_id"] = idm.group(1)
                self.song_id = idm.group(1)
            self.last_event_at = t
        elif ev == "seek":
            pos = rest.find(MARK_SEEK)
            after = rest[pos + len(MARK_SEEK):] if pos >= 0 else ""
            m = re.match(r"^\s*,\s*(-?\d+(?:\.\d+)?)", after)
            if not m:
                return
            try:
                sec = float(m.group(1))
            except (TypeError, ValueError):
                return
            if not math.isfinite(sec) or sec < 0:
                return
            self.anchor = {"at": t, "pos_ms": sec * 1000.0}
            self.pending_seek = None
            self.ended = False
            self.last_event_at = t
        elif ev == "end":
            dur = float((self.track or {}).get("duration_ms") or 0.0)
            self.anchor = {"at": t, "pos_ms": dur}
            self.pausing = True
            self.ended = True
            self.last_event_at = t
        elif ev == "exit-app":
            self._reset()
            self.available = False
            self.reason = "client-exited"
            self.last_event_at = now_ms
        elif ev == "exit-process":
            m = _PROC_EXIT_RE.search(rest)
            if m and self.app_pid and int(m.group(1)) == self.app_pid:
                self._reset()
                self.available = False
                self.reason = "client-exited"
                self.last_event_at = now_ms

    def note_seek(self, position_ms: float, now_ms: float | None = None) -> None:
        try:
            ms = float(position_ms)
        except (TypeError, ValueError):
            return
        if not math.isfinite(ms) or ms < 0:
            return
        now_ms = self._clock_ms() if now_ms is None else float(now_ms)
        dur = float((self.track or {}).get("duration_ms") or 0.0)
        target = min(dur, ms) if dur > 0 else ms
        self.pending_seek = {"at": now_ms, "pos_ms": target}
        self.ended = False
        self.last_event_at = now_ms

    def _position_at(self, now_ms: float) -> float:
        if not self.anchor:
            return 0.0
        dur = float((self.track or {}).get("duration_ms") or 0.0)
        delta = 0.0 if self.pausing else max(0.0, now_ms - self.anchor["at"])
        pos = float(self.anchor["pos_ms"]) + delta
        p = self.pending_seek
        if p:
            if now_ms - p["at"] > PENDING_SEEK_MS:
                self.pending_seek = None
            else:
                if abs(p["pos_ms"] - pos) < PENDING_SEEK_TOLERANCE_MS:
                    self.pending_seek = None
                else:
                    pos = p["pos_ms"] + (0.0 if self.pausing else max(0.0, now_ms - p["at"]))
        if dur > 0:
            return min(dur, max(0.0, pos))
        return max(0.0, pos)

    def probe(self, now_ms: float | None = None):
        """当前进度 → {"pos_ms","dur_ms","playing","song_id","title","available"}；无曲目 None。"""
        now_ms = self._clock_ms() if now_ms is None else float(now_ms)
        track = self.track if (self.track and (self.track.get("title") or self.track.get("song_id"))) else None
        if not track:
            return None
        dur = int(track.get("duration_ms") or 0)
        pos = int(round(self._position_at(now_ms)))
        return {"pos_ms": max(0, pos), "dur_ms": max(0, dur),
                "playing": bool(not self.pausing and not self.ended),
                "song_id": str(track.get("song_id") or ""),
                "title": str(track.get("title") or ""),
                "artist": str(track.get("artist") or ""),
                "available": True, "reason": self.reason}

    def debug(self) -> dict:
        return {"path": self.path, "loaded": self.loaded, "offset": self.offset,
                "lines": self.line_count, "errors": self.error_count,
                "available": self.available, "reason": self.reason,
                "song_id": self.song_id, "track": dict(self.track) if self.track else None,
                "anchor": dict(self.anchor) if self.anchor else None}


def probe_position(path: str | None = None, now_ms: float | None = None):
    """从 elog 尾部解出当前进度：返回 {"pos_ms","dur_ms",...}，失败/无曲目返回 None。"""
    try:
        e = ElogProgress(path=path)
        if not e.preload(now_ms):
            return None
        return e.probe(now_ms)
    except Exception:
        return None


# ───────────────────────────── 协议注册 / 进程探测 ───────────────────────────

def orpheus_command() -> str:
    """读注册表 HKLM\\SOFTWARE\\Classes\\orpheus\\shell\\open\\command；失败返回 ''。"""
    try:
        import winreg
        with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE,
                            r"SOFTWARE\Classes\orpheus\shell\open\command") as k:
            val, _typ = winreg.QueryValueEx(k, "")
            return str(val or "")
    except Exception:
        return ""


def orpheus_registered() -> bool:
    cmd = orpheus_command()
    return bool(cmd) and ("--webcmd" in cmd.lower() or "cloudmusic" in cmd.lower())


def _parse_exe_from_command(cmd: str) -> str:
    s = str(cmd or "").strip()
    if not s:
        return ""
    if s.startswith('"'):
        end = s.find('"', 1)
        return s[1:end] if end > 1 else ""
    m = re.match(r"^(.+?\.exe)\b", s, re.IGNORECASE)
    return m.group(1) if m else s.split(" ")[0]


def cloudmusic_pids() -> list[int]:
    """Toolhelp32 枚举进程名 cloudmusic.exe 的 pid 列表；失败返回 []。"""
    if os.name != "nt":
        return []
    try:
        from ctypes import wintypes

        class PROCESSENTRY32W(ctypes.Structure):
            _fields_ = [("dwSize", wintypes.DWORD), ("cntUsage", wintypes.DWORD),
                        ("th32ProcessID", wintypes.DWORD),
                        ("th32DefaultHeapID", ctypes.c_void_p),
                        ("th32ModuleID", wintypes.DWORD), ("cntThreads", wintypes.DWORD),
                        ("th32ParentProcessID", wintypes.DWORD),
                        ("pcPriClassBase", ctypes.c_long), ("dwFlags", wintypes.DWORD),
                        ("szExeFile", wintypes.WCHAR * 260)]

        k32 = ctypes.windll.kernel32
        k32.CreateToolhelp32Snapshot.restype = wintypes.HANDLE
        k32.CreateToolhelp32Snapshot.argtypes = [wintypes.DWORD, wintypes.DWORD]
        k32.Process32FirstW.restype = wintypes.BOOL
        k32.Process32FirstW.argtypes = [wintypes.HANDLE, ctypes.POINTER(PROCESSENTRY32W)]
        k32.Process32NextW.restype = wintypes.BOOL
        k32.Process32NextW.argtypes = [wintypes.HANDLE, ctypes.POINTER(PROCESSENTRY32W)]
        k32.CloseHandle.restype = wintypes.BOOL
        k32.CloseHandle.argtypes = [wintypes.HANDLE]
        snap = k32.CreateToolhelp32Snapshot(0x2, 0)
        if not snap or snap == wintypes.HANDLE(-1).value:
            return []
        out: list[int] = []
        try:
            pe = PROCESSENTRY32W()
            pe.dwSize = ctypes.sizeof(pe)
            if k32.Process32FirstW(snap, ctypes.byref(pe)):
                while True:
                    name = str(pe.szExeFile or "").lower()
                    if name == "cloudmusic.exe":
                        out.append(int(pe.th32ProcessID))
                    if not k32.Process32NextW(snap, ctypes.byref(pe)):
                        break
        finally:
            k32.CloseHandle(snap)
        return out
    except Exception:
        return []


def cloudmusic_running() -> bool:
    return bool(cloudmusic_pids())


# ───────────────────────────── Win32 守卫后端 ────────────────────────────────

_GWIN = None


def _load_guard_win():
    global _GWIN
    if _GWIN is not None:
        return _GWIN
    if os.name != "nt":
        return None
    try:
        from ctypes import wintypes

        user32 = ctypes.windll.user32
        gdi32 = ctypes.windll.gdi32
        shell32 = ctypes.windll.shell32

        class RECT(ctypes.Structure):
            _fields_ = [("left", ctypes.c_long), ("top", ctypes.c_long),
                        ("right", ctypes.c_long), ("bottom", ctypes.c_long)]

        class POINT(ctypes.Structure):
            _fields_ = [("x", ctypes.c_long), ("y", ctypes.c_long)]

        class WINDOWPLACEMENT(ctypes.Structure):
            _fields_ = [("length", wintypes.UINT), ("flags", wintypes.UINT),
                        ("showCmd", wintypes.UINT), ("ptMinPosition", POINT),
                        ("ptMaxPosition", POINT), ("rcNormalPosition", RECT)]

        HWND = wintypes.HWND
        WNDENUMPROC = ctypes.WINFUNCTYPE(wintypes.BOOL, HWND, wintypes.LPARAM)

        user32.EnumWindows.restype = wintypes.BOOL
        user32.EnumWindows.argtypes = [WNDENUMPROC, wintypes.LPARAM]
        user32.GetWindowThreadProcessId.restype = wintypes.DWORD
        user32.GetWindowThreadProcessId.argtypes = [HWND, ctypes.POINTER(wintypes.DWORD)]
        user32.IsWindowVisible.restype = wintypes.BOOL
        user32.IsWindowVisible.argtypes = [HWND]
        user32.IsIconic.restype = wintypes.BOOL
        user32.IsIconic.argtypes = [HWND]
        user32.IsWindow.restype = wintypes.BOOL
        user32.IsWindow.argtypes = [HWND]
        user32.GetClassNameW.restype = ctypes.c_int
        user32.GetClassNameW.argtypes = [HWND, wintypes.LPWSTR, ctypes.c_int]
        user32.GetWindowTextW.restype = ctypes.c_int
        user32.GetWindowTextW.argtypes = [HWND, wintypes.LPWSTR, ctypes.c_int]
        user32.GetWindowRect.restype = wintypes.BOOL
        user32.GetWindowRect.argtypes = [HWND, ctypes.POINTER(RECT)]
        user32.GetWindow.restype = HWND
        user32.GetWindow.argtypes = [HWND, wintypes.UINT]
        user32.GetWindowPlacement.restype = wintypes.BOOL
        user32.GetWindowPlacement.argtypes = [HWND, ctypes.POINTER(WINDOWPLACEMENT)]
        user32.SetWindowPlacement.restype = wintypes.BOOL
        user32.SetWindowPlacement.argtypes = [HWND, ctypes.POINTER(WINDOWPLACEMENT)]
        user32.SetWindowPos.restype = wintypes.BOOL
        user32.SetWindowPos.argtypes = [HWND, HWND, ctypes.c_int, ctypes.c_int,
                                        ctypes.c_int, ctypes.c_int, wintypes.UINT]
        user32.ShowWindow.restype = wintypes.BOOL
        user32.ShowWindow.argtypes = [HWND, ctypes.c_int]
        user32.SetWindowRgn.restype = ctypes.c_int
        user32.SetWindowRgn.argtypes = [HWND, wintypes.HRGN, wintypes.BOOL]
        user32.GetWindowLongPtrW.restype = ctypes.c_longlong
        user32.GetWindowLongPtrW.argtypes = [HWND, ctypes.c_int]
        user32.SetWindowLongPtrW.restype = ctypes.c_longlong
        user32.SetWindowLongPtrW.argtypes = [HWND, ctypes.c_int, ctypes.c_longlong]
        user32.SetLayeredWindowAttributes.restype = wintypes.BOOL
        user32.SetLayeredWindowAttributes.argtypes = [HWND, wintypes.DWORD,
                                                      wintypes.BYTE, wintypes.DWORD]
        user32.GetForegroundWindow.restype = HWND
        user32.GetForegroundWindow.argtypes = []
        user32.GetCursorPos.restype = wintypes.BOOL
        user32.GetCursorPos.argtypes = [ctypes.POINTER(POINT)]
        user32.WindowFromPoint.restype = HWND
        user32.WindowFromPoint.argtypes = [POINT]
        user32.GetAsyncKeyState.restype = ctypes.c_short
        user32.GetAsyncKeyState.argtypes = [ctypes.c_int]
        user32.FindWindowW.restype = HWND
        user32.FindWindowW.argtypes = [wintypes.LPCWSTR, wintypes.LPCWSTR]
        gdi32.CreateRectRgn.restype = wintypes.HRGN
        gdi32.CreateRectRgn.argtypes = [ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int]
        gdi32.DeleteObject.restype = wintypes.BOOL
        gdi32.DeleteObject.argtypes = [wintypes.HGDIOBJ]
        shell32.ShellExecuteW.restype = ctypes.c_void_p
        shell32.ShellExecuteW.argtypes = [HWND, wintypes.LPCWSTR, wintypes.LPCWSTR,
                                          wintypes.LPCWSTR, wintypes.LPCWSTR, ctypes.c_int]

        ns = {"user32": user32, "gdi32": gdi32, "shell32": shell32,
              "RECT": RECT, "POINT": POINT, "WINDOWPLACEMENT": WINDOWPLACEMENT,
              "HWND": HWND, "WNDENUMPROC": WNDENUMPROC, "DWORD": wintypes.DWORD,
              "PLACEMENT_SIZE": ctypes.sizeof(WINDOWPLACEMENT)}
        _GWIN = ns
        return ns
    except Exception:
        _GWIN = None
        return None


def _h(v) -> int:
    try:
        return int(v or 0)
    except Exception:
        return 0


def rect_degenerate(rc) -> bool:
    """窗口矩形是否退化成最小化占位假几何（<200px 或坐标 <= -20000）。"""
    try:
        l, t, r, b = (float(v) for v in rc)
    except Exception:
        return True
    return (r - l) < 200.0 or (b - t) < 200.0 or l <= -20000.0 or t <= -20000.0


def _placement_to_dict(pl) -> dict:
    rc = pl.rcNormalPosition
    return {"rc": (int(rc.left), int(rc.top), int(rc.right), int(rc.bottom)),
            "showCmd": int(pl.showCmd), "flags": int(pl.flags),
            "min": (int(pl.ptMinPosition.x), int(pl.ptMinPosition.y)),
            "max": (int(pl.ptMaxPosition.x), int(pl.ptMaxPosition.y))}


class Win32GuardBackend:
    """真实 Win32 后端：枚举网易云窗口 / 空 region+layered 遮挡 / 按回 / 还原几何。"""

    CLASS_SHADOW = "OrpheusShadow"
    CLASS_MAIN = ("OrpheusBrowserHost", "Chrome_WidgetWin_1", "Chrome_WidgetWin_0")
    SHELL_CLASSES = ("Shell_TrayWnd", "Shell_SecondaryTrayWnd", "NotifyIconOverflowWindow",
                     "Progman", "WorkerW")

    def __init__(self):
        self._ghosted: dict[int, bool] = {}
        self._w = None

    def _win(self):
        if self._w is None:
            self._w = _load_guard_win()
        return self._w

    # -- 枚举 --
    def find_targets(self):
        w = self._win()
        if not w:
            return None
        pids = set(cloudmusic_pids())
        if not pids:
            return None
        u = w["user32"]
        shadows: list[int] = []
        cands: list[tuple[int, int, str]] = []

        def cb(hwnd, _lp):
            try:
                h = _h(hwnd)
                pid = w["DWORD"](0)
                u.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
                if int(pid.value) not in pids:
                    return True
                buf = ctypes.create_unicode_buffer(128)
                u.GetClassNameW(hwnd, buf, 128)
                cls = buf.value or ""
                if cls == self.CLASS_SHADOW:
                    shadows.append(h)
                    return True
                vis = bool(u.IsWindowVisible(hwnd))
                ico = bool(u.IsIconic(hwnd))
                if not vis and not ico:
                    return True
                if cls in self.CLASS_MAIN or cls.startswith("Chrome_WidgetWin"):
                    rc = w["RECT"]()
                    u.GetWindowRect(hwnd, ctypes.byref(rc))
                    area = max(0, rc.right - rc.left) * max(0, rc.bottom - rc.top)
                    cands.append((area, h, cls))
            except Exception:
                pass
            return True

        try:
            u.EnumWindows(w["WNDENUMPROC"](cb), 0)
        except Exception:
            return None
        if not cands:
            return None
        cands.sort(key=lambda t: (-t[0], 0 if t[2] == self.CLASS_MAIN[0] else 1))
        main = cands[0][1]
        vis_raw = bool(u.IsWindowVisible(main))
        minimized = bool(u.IsIconic(main))
        hidden = (not vis_raw) and (not minimized)
        rc = w["RECT"]()
        u.GetWindowRect(main, ctypes.byref(rc))
        rect = (int(rc.left), int(rc.top), int(rc.right), int(rc.bottom))
        placement = self.get_placement(main) or {"rc": rect, "showCmd": 0}
        if rect_degenerate(rect) and not rect_degenerate(placement["rc"]):
            rect = tuple(placement["rc"])
        above = _h(u.GetWindow(main, GW_HWNDPREV))
        below = _h(u.GetWindow(main, GW_HWNDNEXT))
        mpid = w["DWORD"](0)
        try:
            u.GetWindowThreadProcessId(main, ctypes.byref(mpid))
        except Exception:
            pass
        return {"main": main, "shadows": list(dict.fromkeys(shadows)), "minimized": minimized,
                "hidden": hidden, "visible": (not minimized) and (not hidden),
                "rect": rect, "placement": placement, "above": above, "below": below,
                "pid": int(mpid.value)}

    # -- 遮挡 --
    def mute_shadows(self, shadows) -> int:
        w = self._win()
        if not w:
            return 0
        u, g = w["user32"], w["gdi32"]
        n = 0
        for h in shadows or []:
            try:
                rgn = g.CreateRectRgn(0, 0, 0, 0)
                if rgn and u.SetWindowRgn(h, rgn, True):
                    n += 1
                elif rgn:
                    g.DeleteObject(rgn)
            except Exception:
                pass
        return n

    def ghost_on(self, main) -> bool:
        w = self._win()
        if not w or not main:
            return False
        u, g = w["user32"], w["gdi32"]
        try:
            rgn = g.CreateRectRgn(0, 0, 0, 0)
            if rgn and not u.SetWindowRgn(main, rgn, True):
                g.DeleteObject(rgn)
            ex = int(u.GetWindowLongPtrW(main, GWL_EXSTYLE))
            had = bool(ex & WS_EX_LAYERED)
            if not had:
                u.SetWindowLongPtrW(main, GWL_EXSTYLE, ex | WS_EX_LAYERED)
            u.SetLayeredWindowAttributes(main, 0, 0, LWA_ALPHA)
            self._ghosted[int(main)] = had
            return True
        except Exception:
            return False

    def ghost_off(self, main) -> bool:
        w = self._win()
        if not w or not main:
            return False
        u = w["user32"]
        try:
            u.SetWindowRgn(main, None, True)
            u.SetLayeredWindowAttributes(main, 0, 255, LWA_ALPHA)
            had = self._ghosted.pop(int(main), False)
            if not had:
                ex = int(u.GetWindowLongPtrW(main, GWL_EXSTYLE))
                u.SetWindowLongPtrW(main, GWL_EXSTYLE, ex & ~WS_EX_LAYERED)
            return True
        except Exception:
            return False

    # -- 按回 / z 序 --
    def is_iconic(self, main) -> bool:
        w = self._win()
        try:
            return bool(w and w["user32"].IsIconic(main))
        except Exception:
            return False

    def is_visible(self, main) -> bool:
        w = self._win()
        try:
            return bool(w and w["user32"].IsWindowVisible(main) and not w["user32"].IsIconic(main))
        except Exception:
            return False

    def rehide_minimize(self, main) -> bool:
        w = self._win()
        try:
            return bool(w and w["user32"].ShowWindow(main, SW_MINIMIZE))
        except Exception:
            return False

    def rehide_hide(self, main) -> bool:
        w = self._win()
        try:
            return bool(w and w["user32"].ShowWindow(main, SW_HIDE))
        except Exception:
            return False

    def _z_order(self):
        w = self._win()
        order: list[int] = []
        if not w:
            return order

        def cb(hwnd, _lp):
            order.append(_h(hwnd))
            return True

        try:
            w["user32"].EnumWindows(w["WNDENUMPROC"](cb), 0)
        except Exception:
            pass
        return order

    def is_raised(self, main, above) -> bool:
        w = self._win()
        if not w or not main:
            return False
        try:
            if _h(w["user32"].GetForegroundWindow()) == int(main):
                return True
            if not above:
                return False
            order = self._z_order()
            try:
                return order.index(int(main)) < order.index(int(above))
            except ValueError:
                return False
        except Exception:
            return False

    def zorder_restore(self, main, above) -> bool:
        w = self._win()
        if not w or not main:
            return False
        try:
            after = int(above) if above and w["user32"].IsWindow(above) else HWND_BOTTOM
            return bool(w["user32"].SetWindowPos(
                main, after, 0, 0, 0, 0, SWP_NOMOVE | SWP_NOSIZE | SWP_NOACTIVATE))
        except Exception:
            return False

    # -- 几何 --
    def get_placement(self, main):
        w = self._win()
        if not w or not main:
            return None
        try:
            pl = w["WINDOWPLACEMENT"]()
            pl.length = w["PLACEMENT_SIZE"]
            if not w["user32"].GetWindowPlacement(main, ctypes.byref(pl)):
                return None
            return _placement_to_dict(pl)
        except Exception:
            return None

    def set_normal_rect(self, main, rect, placement=None) -> bool:
        w = self._win()
        if not w or not main:
            return False
        try:
            u = w["user32"]
            pl = w["WINDOWPLACEMENT"]()
            pl.length = w["PLACEMENT_SIZE"]
            if not u.GetWindowPlacement(main, ctypes.byref(pl)):
                # 用传入的保存几何重建
                if not placement:
                    return False
                pl.length = w["PLACEMENT_SIZE"]
                pl.flags = int(placement.get("flags", 0))
                pl.showCmd = int(placement.get("showCmd", 1))
                mn = placement.get("min", (0, 0)); mx = placement.get("max", (0, 0))
                pl.ptMinPosition.x, pl.ptMinPosition.y = int(mn[0]), int(mn[1])
                pl.ptMaxPosition.x, pl.ptMaxPosition.y = int(mx[0]), int(mx[1])
            # 只改 rcNormalPosition，不动 showCmd（最小化态下保持最小化）
            pl.rcNormalPosition.left = int(rect[0])
            pl.rcNormalPosition.top = int(rect[1])
            pl.rcNormalPosition.right = int(rect[2])
            pl.rcNormalPosition.bottom = int(rect[3])
            return bool(u.SetWindowPlacement(main, ctypes.byref(pl)))
        except Exception:
            return False

    # -- 用户主动操作（光标在任务栏/托盘 + 左键按下） --
    def user_taking_control(self) -> bool:
        w = self._win()
        if not w:
            return False
        u = w["user32"]
        try:
            if not (int(u.GetAsyncKeyState(VK_LBUTTON)) & 0x8000):
                return False
            pt = w["POINT"]()
            if not u.GetCursorPos(ctypes.byref(pt)):
                return False
            hw = _h(u.WindowFromPoint(pt))
            if hw:
                buf = ctypes.create_unicode_buffer(128)
                u.GetClassNameW(hw, buf, 128)
                if buf.value in self.SHELL_CLASSES:
                    return True
            tray = _h(u.FindWindowW("Shell_TrayWnd", None))
            if tray:
                rc = w["RECT"]()
                if u.GetWindowRect(tray, ctypes.byref(rc)):
                    if rc.left <= pt.x <= rc.right and rc.top <= pt.y <= rc.bottom:
                        return True
            return False
        except Exception:
            return False


# ───────────────────────────── 窗口压制守卫 ──────────────────────────────────

class WindowGuard:
    """投递 orpheus 前的遮挡 + 投递后的后台压制守卫（daemon 线程，盯满 8s+）。

    用法：arm() →（投递）→ begin_watch()；也可 start_thread=False 后手动 tick(now)（测试）。
    状态机：每拍检查主窗是否被 show（最小化态不再 IsIconic / 隐藏态变可见 / 可见态被抬高），
    是则按回并记 last_event；elapsed ≥ min_s 且安静 ≥ quiet_s（或 elapsed ≥ max_s）收敛。
    用户主动点任务栏/托盘（光标在外壳 + 左键按下）→ 立即让位（user_grace），不再按回。
    收尾：确认最小化真正生效 → rcNormalPosition 退化则写回原矩形 → 撤掉 ghost。
    """

    def __init__(self, backend=None, min_s: float = GUARD_MIN_S,
                 quiet_s: float = GUARD_QUIET_S, max_s: float = GUARD_MAX_S,
                 tick_s: float = GUARD_TICK_S, clock=None, sleeper=None):
        self.backend = backend if backend is not None else Win32GuardBackend()
        self.min_s = float(min_s)
        self.quiet_s = float(quiet_s)
        self.max_s = float(max_s)
        self.tick_s = float(tick_s)
        self.clock = clock or time.monotonic
        self.sleeper = sleeper or time.sleep
        self._lock = threading.RLock()
        self._thread: threading.Thread | None = None
        self._stop = threading.Event()
        self._info: dict | None = None
        self._t0: float | None = None
        self._last_event: float = 0.0
        self._armed = False
        self._finished = True
        self._watching = False
        self.stats = self._blank_stats()
        self.result: dict = {}

    @staticmethod
    def _blank_stats() -> dict:
        return {"armed": 0, "posts": 0, "ticks": 0, "rehide": 0, "reorder": 0,
                "mute_calls": 0, "shadows_muted": 0, "rc_fixed": 0, "rc_restored": 0,
                "user_grace": 0, "refind": 0, "errors": 0, "ghosted": 0}

    def _err(self):
        self.stats["errors"] += 1

    def arm(self, now: float | None = None) -> dict:
        """投递前调用：找窗口、清空 OrpheusShadow region、最小化/隐藏态遮住主窗。"""
        with self._lock:
            self.stats = self._blank_stats()
            self.result = {}
            self._stop.clear()
            self._finished = False
            self._watching = False
            self._t0 = None
            self._info = None
            self._armed = False
            try:
                info = self.backend.find_targets()
            except Exception:
                self._err()
                info = None
            if info:
                self._info = dict(info)
                self._info.setdefault("orig_rect", info.get("rect"))
                try:
                    n = int(self.backend.mute_shadows(info.get("shadows") or []) or 0)
                    self.stats["mute_calls"] += 1
                    self.stats["shadows_muted"] = n
                except Exception:
                    self._err()
                try:
                    if info.get("minimized") or info.get("hidden"):
                        if self.backend.ghost_on(info["main"]):
                            self._info["ghosted"] = True
                            self.stats["ghosted"] = 1
                except Exception:
                    self._err()
            self._armed = True
            self.stats["armed"] = 1
            return dict(self._info) if self._info else {}

    def begin_watch(self, now: float | None = None, start_thread: bool = True) -> None:
        """投递后调用：开始计时并启动后台守卫线程。"""
        with self._lock:
            if not self._armed:
                self.arm(now)
            self._t0 = float(self.clock() if now is None else now)
            self._last_event = self._t0
            self._finished = False
            self._watching = True
            self.stats["posts"] += 1
            if start_thread and (self._thread is None or not self._thread.is_alive()):
                self._stop.clear()
                self._thread = threading.Thread(target=self._run, name="vkm03-guard", daemon=True)
                self._thread.start()

    def _run(self) -> None:
        try:
            while not self._stop.is_set():
                if self.tick(self.clock()):
                    break
                self.sleeper(self.tick_s)
        except Exception:
            with self._lock:
                self._err()
                try:
                    self._finish_locked(self.clock(), user_took=False)
                except Exception:
                    self._finished = True

    def _placement(self, main):
        try:
            return self.backend.get_placement(main)
        except Exception:
            self._err()
            return None

    def _heal_rect(self, info: dict, now: float) -> bool:
        """检查并存 rcNormalPosition 是否退化；退化则写回原矩形。返回是否修过。"""
        main = info.get("main")
        orig = info.get("orig_rect")
        if not main or not orig or rect_degenerate(orig):
            return False
        pl = self._placement(main)
        if pl is None:
            return False
        if not rect_degenerate(pl.get("rc")):
            return False
        try:
            ok = bool(self.backend.set_normal_rect(main, orig, pl))
        except Exception:
            self._err()
            ok = False
        if ok:
            self.stats["rc_restored"] += 1
            self.stats["rc_fixed"] += 1
            self._last_event = now
        return ok

    def tick(self, now: float | None = None) -> bool:
        """守卫一拍：返回 True 表示已收敛/收尾完成。可被测试直接驱动。"""
        with self._lock:
            now = float(self.clock() if now is None else now)
            if self._finished:
                return True
            self.stats["ticks"] += 1
            info = self._info
            if not info:
                try:
                    got = self.backend.find_targets()
                except Exception:
                    self._err()
                    got = None
                if got:
                    self.stats["refind"] += 1
                    info = dict(got)
                    info.setdefault("orig_rect", got.get("rect"))
                    self._info = info
                    try:
                        n = int(self.backend.mute_shadows(got.get("shadows") or []) or 0)
                        self.stats["mute_calls"] += 1
                        self.stats["shadows_muted"] = n
                    except Exception:
                        self._err()
                    try:
                        if got.get("minimized") or got.get("hidden"):
                            if self.backend.ghost_on(info["main"]):
                                info["ghosted"] = True
                                self.stats["ghosted"] = 1
                    except Exception:
                        self._err()
            if info and info.get("main"):
                main = info["main"]
                # 用户主动操作：让位
                try:
                    if self.backend.user_taking_control():
                        self.stats["user_grace"] += 1
                        self._finish_locked(now, user_took=True)
                        return True
                except Exception:
                    self._err()
                # 几何自愈（每拍检查）
                self._heal_rect(info, now)
                # 按回
                try:
                    if info.get("minimized"):
                        if not self.backend.is_iconic(main):
                            if self.stats["rehide"] < GUARD_REHIDE_CAP:
                                self.backend.rehide_minimize(main)
                            self.stats["rehide"] += 1
                            self._last_event = now
                    elif info.get("hidden"):
                        if self.backend.is_visible(main):
                            if self.stats["rehide"] < GUARD_REHIDE_CAP:
                                self.backend.rehide_hide(main)
                            self.stats["rehide"] += 1
                            self._last_event = now
                    else:
                        if self.backend.is_raised(main, info.get("above", 0)):
                            self.backend.zorder_restore(main, info.get("above", 0))
                            self.stats["reorder"] += 1
                            self._last_event = now
                except Exception:
                    self._err()
            t0 = self._t0 if self._t0 is not None else now
            elapsed = now - t0
            quiet = now - self._last_event
            if (elapsed >= self.min_s and quiet >= self.quiet_s) or elapsed >= self.max_s:
                self._finish_locked(now, user_took=False)
                return True
            return False

    def _finish_locked(self, now: float, user_took: bool = False) -> None:
        if self._finished:
            return
        info = self._info or {}
        main = info.get("main")
        if main:
            try:
                if info.get("minimized") and not user_took:
                    for _ in range(GUARD_ICONIC_RETRY):
                        if self.backend.is_iconic(main):
                            break
                        try:
                            self.sleeper(GUARD_ICONIC_RETRY_S)
                        except Exception:
                            pass
                else:
                    if info.get("minimized"):
                        # 用户接管时：若已不是最小化则不再强按，但修几何仍做
                        pass
                self._heal_rect(info, now)
                try:
                    self.backend.ghost_off(main)
                except Exception:
                    if info.get("ghosted"):
                        self._err()
                info["ghosted"] = False
            except Exception:
                self._err()
        t0 = self._t0 if self._t0 is not None else now
        self._finished = True
        self._watching = False
        self.result = {"elapsed": round(max(0.0, now - t0), 3), "user_took": bool(user_took),
                       "stats": dict(self.stats), "ticks": self.stats["ticks"]}
        self._stop.set()

    def cancel(self) -> None:
        """投递失败时撤销遮挡（不等待、不启动线程）。"""
        with self._lock:
            info = self._info or {}
            main = info.get("main")
            if main and info.get("ghosted"):
                try:
                    self.backend.ghost_off(main)
                except Exception:
                    pass
            self._finished = True
            self._watching = False
            self._stop.set()

    def stop(self, timeout: float = 0.6) -> None:
        """停止守卫线程并收尾（runner 停止触摸时调用）。"""
        th = self._thread
        with self._lock:
            if not self._finished:
                try:
                    self._finish_locked(self.clock(), user_took=False)
                except Exception:
                    self._finished = True
            self._stop.set()
        if th is not None and th is not threading.current_thread():
            try:
                th.join(timeout)
            except Exception:
                pass
        self._thread = None

    @property
    def done(self) -> bool:
        return bool(self._finished)

    def snapshot(self) -> dict:
        with self._lock:
            out = dict(self.stats)
            t0 = self._t0
            out.update({"armed": bool(self._armed), "watching": bool(self._watching),
                        "done": bool(self._finished),
                        "elapsed": round(max(0.0, self.clock() - t0), 3) if t0 is not None else 0.0,
                        "result": dict(self.result)})
            return out


# ───────────────────────────── 投递与执行器 ──────────────────────────────────

_LAST_POST: dict = {}


def last_post_info() -> dict:
    """最近一次 post_orpheus 的投递细节（诊断用，返回副本）。"""
    return dict(_LAST_POST)


def post_orpheus(url: str) -> bool:
    """ShellExecute 投递 orpheus:// URL（经协议注册）；失败回退读注册表 exe + --webcmd。

    R35：把两次 ShellExecuteW 的返回码 / 走的分支记入 _LAST_POST，便于应用内排查
    「返回成功但网易云没收到」的投递问题。
    """
    _LAST_POST.clear()
    _LAST_POST.update({"url": str(url), "rc_url": None, "rc_exe": None,
                       "method": "", "err": ""})
    w = _load_guard_win()
    if not w:
        _LAST_POST["err"] = "guard_win_unavailable"
        return False
    try:
        rc = int(w["shell32"].ShellExecuteW(None, "open", str(url), None, None, 0) or 0)
        _LAST_POST["rc_url"] = rc
        if rc > 32:
            _LAST_POST["method"] = "shell_url"
            return True
    except Exception as exc:
        _LAST_POST["err"] = "url:%s: %s" % (type(exc).__name__, exc)
    try:
        exe = _parse_exe_from_command(orpheus_command())
        if exe:
            arg = '--webcmd="%s"' % url
            rc = int(w["shell32"].ShellExecuteW(None, "open", exe, arg, None, 0) or 0)
            _LAST_POST["rc_exe"] = rc
            if rc > 32:
                _LAST_POST["method"] = "shell_exe"
                return True
    except Exception as exc:
        _LAST_POST["err"] = ("%s exe:%s: %s" % (_LAST_POST["err"], type(exc).__name__, exc)).strip()
    return False


def post_orpheus_direct(url: str) -> bool:
    """R35 备选投递：绕过 ShellExecute，直接 CreateProcessW 启动注册的处理器 exe。

    命令行为 `<exe> --webcmd="<url>"`（与 orpheus 协议注册的 command 等价）；失败安全。
    """
    _LAST_POST.clear()
    _LAST_POST.update({"url": str(url), "rc_url": None, "rc_exe": None,
                       "method": "", "err": ""})
    if os.name != "nt":
        _LAST_POST["err"] = "not_nt"
        return False
    try:
        from ctypes import wintypes

        exe = _parse_exe_from_command(orpheus_command())
        if not exe or not os.path.isfile(exe):
            _LAST_POST["err"] = "exe_missing:%r" % exe
            return False
        k32 = ctypes.windll.kernel32
        k32.CreateProcessW.restype = wintypes.BOOL
        k32.CreateProcessW.argtypes = [wintypes.LPCWSTR, wintypes.LPWSTR, ctypes.c_void_p,
                                       ctypes.c_void_p, wintypes.BOOL, wintypes.DWORD,
                                       ctypes.c_void_p, wintypes.LPCWSTR,
                                       ctypes.c_void_p, ctypes.c_void_p]

        class STARTUPINFOW(ctypes.Structure):
            _fields_ = [("cb", wintypes.DWORD), ("lpReserved", wintypes.LPWSTR),
                        ("lpDesktop", wintypes.LPWSTR), ("lpTitle", wintypes.LPWSTR),
                        ("dwX", wintypes.DWORD), ("dwY", wintypes.DWORD),
                        ("dwXSize", wintypes.DWORD), ("dwYSize", wintypes.DWORD),
                        ("dwXCountChars", wintypes.DWORD), ("dwYCountChars", wintypes.DWORD),
                        ("dwFillAttribute", wintypes.DWORD), ("dwFlags", wintypes.DWORD),
                        ("wShowWindow", wintypes.WORD), ("cbReserved2", wintypes.WORD),
                        ("lpReserved2", ctypes.c_void_p),
                        ("hStdInput", wintypes.HANDLE), ("hStdOutput", wintypes.HANDLE),
                        ("hStdError", wintypes.HANDLE)]

        class PROCESS_INFORMATION(ctypes.Structure):
            _fields_ = [("hProcess", wintypes.HANDLE), ("hThread", wintypes.HANDLE),
                        ("dwProcessId", wintypes.DWORD), ("dwThreadId", wintypes.DWORD)]

        si = STARTUPINFOW()
        si.cb = ctypes.sizeof(si)
        pi = PROCESS_INFORMATION()
        cmd = ctypes.create_unicode_buffer('"%s" --webcmd="%s"' % (exe, url))
        ok = bool(k32.CreateProcessW(exe, cmd, None, None, False,
                                     0x08000000,  # CREATE_NO_WINDOW
                                     None, None, ctypes.byref(si), ctypes.byref(pi)))
        if ok:
            _LAST_POST["method"] = "create_process"
            _LAST_POST["rc_exe"] = int(pi.dwProcessId)
            try:
                k32.CloseHandle(pi.hThread)
                k32.CloseHandle(pi.hProcess)
            except Exception:
                pass
            return True
        _LAST_POST["err"] = "CreateProcess failed err=%d" % int(k32.GetLastError())
        return False
    except Exception as exc:
        _LAST_POST["err"] = "%s: %s" % (type(exc).__name__, exc)
        return False


def elog_size() -> int:
    """当前 cloudmusic.elog 字节数（投递前记锚点用）；失败返回 -1。"""
    try:
        return int(os.path.getsize(default_elog_path()))
    except Exception:
        return -1


def elog_seek_seen(since_size: int, max_bytes: int = 256 * 1024) -> bool:
    """R35 投递确认：since_size 之后的新增 elog 里是否出现 orpheus seek 消息。

    只读、失败安全；日志轮转（当前大小 < since_size）时退化为扫描末尾 max_bytes。
    """
    try:
        path = default_elog_path()
        if not path or not os.path.isfile(path):
            return False
        size = int(os.path.getsize(path))
        start = int(since_size)
        if start < 0 or size < start or (size - start) > 4 * 1024 * 1024:
            start = max(0, size - max_bytes)
        if size <= start:
            return False
        with open(path, "rb") as f:
            f.seek(start)
            chunk = f.read(min(size - start, max_bytes * 4))
        text = decode_elog(chunk)
        for line in text.split("\n"):
            if "orpheusMsgIn" in line and '"seek"' in line:
                return True
            if "DoSeek pos:" in line:
                return True
        return False
    except Exception:
        return False


class SeekExecutor:
    """seek_to(seconds)：校验协议/客户端 → guard.arm() → 投递 → guard.begin_watch()。

    失败安全：协议未注册 / 客户端未运行 / 投递失败 / 任何异常 → 返回 {"ok": False, ...}，
    不抛异常；guard 已遮挡时撤销（cancel）。

    R35：默认投递链路（未注入 poster）额外做两件事：
      · 主投递（ShellExecute）失败时自动回退 post_orpheus_direct（CreateProcessW）；
      · 成功后在后台线程用 elog 确认投递是否真的到达网易云（orpheusMsgIn / DoSeek，
        约 1.2~1.5s 落盘）；2s 内未确认且期间没有新的 seek → 用另一条路径重投一次。
        结果记入 last_confirm / confirms，并通过 on_log 输出诊断日志。
    注入 poster 的测试/桩场景不做后台确认与自动重投（行为与 R12 一致）。
    """

    def __init__(self, guard=None, guard_factory=None, protocol_check=None,
                 client_check=None, poster=None, direct_poster=None,
                 confirm_enabled=None, confirm_timeout_s: float = 2.2, on_log=None):
        self.guard = guard
        self._guard_factory = guard_factory or (lambda: WindowGuard())
        self.protocol_check = protocol_check or orpheus_registered
        self.client_check = client_check or cloudmusic_running
        self._custom_poster = poster is not None
        self.poster = poster or post_orpheus
        if direct_poster is not None:
            self.direct_poster = direct_poster
        elif self._custom_poster:
            self.direct_poster = None
        else:
            self.direct_poster = post_orpheus_direct
        if confirm_enabled is None:
            confirm_enabled = not self._custom_poster
        self.confirm_enabled = bool(confirm_enabled)
        self.confirm_timeout_s = float(confirm_timeout_s)
        self.on_log = on_log
        self.confirms: collections.deque = collections.deque(maxlen=16)
        self.last_confirm: dict | None = None
        self._lock = threading.Lock()
        self.history: collections.deque = collections.deque(maxlen=16)
        self.count = 0
        self.ok_count = 0
        self.last: dict | None = None
        self.last_error = ""

    def _log(self, msg: str) -> None:
        fn = self.on_log
        if callable(fn):
            try:
                fn(msg)
            except Exception:
                pass

    def _wait_seen(self, mark: int, timeout: float):
        """等 elog 出现新 seek 行：True/False；mark<0（拿不到日志大小）返回 None。"""
        if mark is None or int(mark) < 0:
            return None
        end = time.monotonic() + max(0.05, float(timeout))
        while True:
            if elog_seek_seen(mark):
                return True
            if time.monotonic() >= end:
                return False
            time.sleep(0.08)

    def _finish_confirm(self, info: dict) -> None:
        with self._lock:
            self.last_confirm = dict(info)
            self.confirms.append(dict(info))
        seen = info.get("seen")
        method = info.get("method") or "-"
        if seen:
            self._log("[touch] seek 确认：elog 已收到（method=%s%s）"
                      % (method, (" retry=" + str(info.get("retry"))) if info.get("retry") else ""))
        elif seen is None:
            self._log("[touch] seek 确认跳过（method=%s）：拿不到 elog 大小" % method)
        elif info.get("retry") == "skipped_newer_seek":
            self._log("[touch] seek 未确认（method=%s）：期间有新 seek，跳过重投" % method)
        else:
            self._log("[touch] seek 未确认（method=%s%s）→ 重投 %s 结果=%s"
                      % (method, (" rc_url=%s rc_exe=%s" % (info.get("rc_url"), info.get("rc_exe")))
                         if (info.get("rc_url") is not None or info.get("rc_exe") is not None) else "",
                         info.get("retry") or "-",
                         "已收到" if info.get("seen_after_retry") else "仍未收到"))

    def _start_confirm(self, mark: int, url: str, token: int, method: str,
                       rc_url=None, rc_exe=None) -> None:
        """后台确认投递是否到达网易云；未到达且无新 seek 时换另一条路径重投一次。"""
        def job():
            info = {"token": token, "method": method, "seen": None, "retry": "",
                    "retry_ok": None, "seen_after_retry": None,
                    "rc_url": rc_url, "rc_exe": rc_exe}
            try:
                seen = self._wait_seen(mark, self.confirm_timeout_s)
                info["seen"] = seen
                if seen is True:
                    return
                if seen is None:
                    info["retry"] = "skipped_no_elog"
                    return
                with self._lock:
                    stale = (self.count != token)
                if stale:
                    info["retry"] = "skipped_newer_seek"
                    return
                ok2 = False
                try:
                    if str(method).startswith("create_process") or str(method).startswith("direct"):
                        ok2 = bool(self.poster(url))
                        info["retry"] = "shell:" + str(last_post_info().get("method") or "")
                    elif self.direct_poster is not None:
                        ok2 = bool(self.direct_poster(url))
                        info["retry"] = "direct:" + str(last_post_info().get("method") or "")
                    else:
                        info["retry"] = "none"
                except Exception as exc:
                    info["retry"] = "exc:%s" % type(exc).__name__
                info["retry_ok"] = bool(ok2)
                if ok2:
                    info["seen_after_retry"] = self._wait_seen(mark, self.confirm_timeout_s)
                    if info["seen_after_retry"]:
                        info["seen"] = True
                else:
                    info["seen_after_retry"] = False
            except Exception as exc:
                info["error"] = "%s: %s" % (type(exc).__name__, exc)
            finally:
                try:
                    self._finish_confirm(info)
                except Exception:
                    pass
        try:
            threading.Thread(target=job, name="vkm03-seek-confirm", daemon=True).start()
        except Exception:
            pass

    def _record(self, r: dict) -> dict:
        self.count += 1
        if r.get("ok"):
            self.ok_count += 1
        self.last = dict(r)
        if not r.get("ok"):
            self.last_error = str(r.get("error") or r.get("reason") or "")
        self.history.append(dict(r))
        return r

    def _fail(self, reason: str, seconds: float = 0.0, error: str = "") -> dict:
        return self._record({"ok": False, "seconds": round(float(seconds or 0.0), 3),
                             "reason": reason, "error": error or reason})

    def seek_to(self, seconds: float) -> dict:
        try:
            sec = float(seconds)
        except (TypeError, ValueError):
            return self._fail("bad_seconds", 0.0)
        if not math.isfinite(sec) or sec < 0:
            return self._fail("bad_seconds", 0.0)
        sec = min(sec, 24 * 3600.0)
        try:
            proto_ok = bool(self.protocol_check())
        except Exception as exc:
            proto_ok = False
            self.last_error = "%s: %s" % (type(exc).__name__, exc)
        if not proto_ok:
            return self._fail("orpheus_not_registered", sec)
        try:
            running = bool(self.client_check())
        except Exception:
            running = False
        if not running:
            return self._fail("netease_not_running", sec)
        guard = self.guard
        if guard is None:
            try:
                guard = self._guard_factory()
            except Exception as exc:
                return self._fail("guard_init_failed", sec, "%s: %s" % (type(exc).__name__, exc))
            self.guard = guard
        try:
            guard.arm()
        except Exception:
            pass
        url = build_seek_url(sec)
        ok = False
        err = ""
        mark = elog_size()
        try:
            ok = bool(self.poster(url))
        except Exception as exc:
            err = "%s: %s" % (type(exc).__name__, exc)
        if not ok and self.direct_poster is not None:
            # R35：主投递失败 → 直接 CreateProcessW 启动注册的处理器重试一次
            try:
                if bool(self.direct_poster(url)):
                    ok = True
            except Exception as exc:
                err = (err + " direct:%s: %s" % (type(exc).__name__, exc)).strip()
        if not ok:
            try:
                guard.cancel()
            except Exception:
                pass
            return self._fail("post_failed", sec, err or "ShellExecute failed")
        try:
            guard.begin_watch()
        except Exception:
            pass
        post = last_post_info()
        try:
            gs = guard.snapshot()
            gsum = {k: gs.get(k) for k in ("armed", "ghosted", "mute_calls",
                                           "shadows_muted", "errors")}
        except Exception:
            gsum = {}
        rec = self._record({"ok": True, "seconds": round(sec, 3), "url": url,
                            "reason": "ok", "error": "",
                            "method": post.get("method", ""),
                            "rc_url": post.get("rc_url"), "rc_exe": post.get("rc_exe"),
                            "pids": len(cloudmusic_pids()), "guard": gsum,
                            "mark": mark})
        if self.confirm_enabled:
            self._start_confirm(mark, url, self.count, str(post.get("method") or ""),
                                post.get("rc_url"), post.get("rc_exe"))
        return rec

    def close(self) -> None:
        g = self.guard
        if g is not None:
            try:
                g.stop()
            except Exception:
                pass

    def snapshot(self) -> dict:
        g = self.guard
        return {"count": self.count, "ok": self.ok_count, "last": self.last,
                "error": self.last_error, "guard": g.snapshot() if g is not None else None,
                "last_confirm": dict(self.last_confirm) if self.last_confirm else None,
                "confirms": [dict(c) for c in self.confirms]}


# ───────────────────────────── 进度 + seek 控制器 ────────────────────────────

class SeekController:
    """手势层与控制层的胶水：提供当前进度（优先 elog，回退歌词 state）并执行 ratio seek。"""

    def __init__(self, executor=None, elog=None, elog_path=None, poll_s: float = 0.35,
                 clock=None):
        self.executor = executor if executor is not None else SeekExecutor()
        self.elog = elog if elog is not None else ElogProgress(path=elog_path)
        self.poll_s = float(poll_s)
        self.clock = clock or time.monotonic
        self.state = {"pos": 0.0, "dur": 0.0, "track": {}}
        self._last_poll = -1e9
        self.elog_probe = None
        self.elog_last_error = ""
        self.elog_polled = False

    def set_state(self, pos, dur, track=None) -> None:
        try:
            p = float(pos or 0.0)
        except (TypeError, ValueError):
            p = 0.0
        try:
            d = float(dur or 0.0)
        except (TypeError, ValueError):
            d = 0.0
        if p != p:
            p = 0.0
        if d != d or d < 0:
            d = 0.0
        self.state = {"pos": max(0.0, p), "dur": d,
                      "track": dict(track) if isinstance(track, dict) else {}}

    def _poll_elog(self, now: float) -> None:
        if self.elog_polled and (now - self._last_poll) < self.poll_s:
            return
        self._last_poll = now
        self.elog_polled = True
        try:
            if not self.elog.loaded:
                self.elog.preload()
            else:
                self.elog.poll()
            self.elog_probe = self.elog.probe()
            self.elog_last_error = ""
        except Exception as exc:
            self.elog_probe = None
            self.elog_last_error = "%s: %s" % (type(exc).__name__, exc)

    @staticmethod
    def _compatible(elog_probe: dict, track: dict) -> bool:
        """elog 当前曲目与 SMTC/歌词 state 曲目是否兼容（标题/歌手任一互相包含即可）。"""
        if not isinstance(track, dict) or not track:
            return True
        t_state = str(track.get("title") or "").strip().lower()
        a_state = str(track.get("artist") or "").strip().lower()
        if not t_state and not a_state:
            return True
        t_elog = str(elog_probe.get("title") or "").strip().lower()
        a_elog = str(elog_probe.get("artist") or "").strip().lower()
        if not t_elog:
            return False
        if t_state and (t_state in t_elog or t_elog in t_state or t_state in a_elog):
            return True
        if a_state and a_elog and (a_state in a_elog or a_elog in a_state):
            return True
        return False

    def current(self, now: float | None = None) -> dict:
        """当前进度：优先 elog（曲目兼容且 duration>0），否则歌词 state。"""
        now = float(self.clock() if now is None else now)
        self._poll_elog(now)
        pos = float(self.state.get("pos") or 0.0)
        dur = float(self.state.get("dur") or 0.0)
        src = "state"
        e = self.elog_probe
        if (isinstance(e, dict) and float(e.get("dur_ms") or 0) > 0
                and self._compatible(e, self.state.get("track") or {})):
            ep = float(e.get("pos_ms") or 0.0) / 1000.0
            ed = float(e.get("dur_ms") or 0.0) / 1000.0
            if ed > 0:
                pos, dur, src = ep, ed, "elog"
        return {"pos": max(0.0, pos), "dur": max(0.0, dur), "source": src,
                "ratio": (max(0.0, min(1.0, pos / dur)) if dur > 0 else 0.0),
                "elog": e}

    def seek_ratio(self, ratio: float, now: float | None = None) -> dict:
        cur = self.current(now)
        dur = float(cur["dur"])
        if not (dur > 0.0):
            return {"ok": False, "seconds": 0.0, "reason": "no_duration",
                    "error": "no_duration"}
        sec = seek_seconds_for_ratio(ratio, dur)
        try:
            res = self.executor.seek_to(sec)
        except Exception as exc:
            res = {"ok": False, "seconds": sec, "reason": "exception",
                   "error": "%s: %s" % (type(exc).__name__, exc)}
        if not isinstance(res, dict):
            res = {"ok": False, "seconds": sec, "reason": "bad_result", "error": "bad_result"}
        if res.get("ok"):
            try:
                self.elog.note_seek(sec * 1000.0)
            except Exception:
                pass
        return res

    def seek_to_seconds(self, seconds: float, now: float | None = None) -> dict:
        """R13：按绝对秒数精确跳转（歌词滚动松手 = 目标行时间戳）。

        与 seek_ratio 的区别：目标本身就是绝对秒数（不需要时长换算）；若当前有时长
        则夹到 [0, dur-0.5]，无时长时也允许（夹到 [0, 24h]）。成功才 note_seek。
        """
        try:
            sec = float(seconds)
        except (TypeError, ValueError):
            sec = 0.0
        if not math.isfinite(sec) or sec < 0:
            sec = 0.0
        dur = 0.0
        try:
            cur = self.current(now)
            dur = float(cur.get("dur") or 0.0)
        except Exception:
            dur = 0.0
        if dur > 0:
            sec = min(sec, max(0.0, dur - SEEK_END_MARGIN_S))
        else:
            sec = min(sec, 24 * 3600.0)
        sec = round(max(0.0, sec), 3)
        try:
            res = self.executor.seek_to(sec)
        except Exception as exc:
            res = {"ok": False, "seconds": sec, "reason": "exception",
                   "error": "%s: %s" % (type(exc).__name__, exc)}
        if not isinstance(res, dict):
            res = {"ok": False, "seconds": sec, "reason": "bad_result", "error": "bad_result"}
        if res.get("ok"):
            try:
                self.elog.note_seek(sec * 1000.0)
            except Exception:
                pass
        return res

    def close(self) -> None:
        for obj in (self.executor, self.elog):
            try:
                c = getattr(obj, "close", None)
                if callable(c):
                    c()
            except Exception:
                pass

    def snapshot(self) -> dict:
        e = self.elog_probe
        return {"executor": self.executor.snapshot() if hasattr(self.executor, "snapshot") else {},
                "elog": ({"pos_ms": e.get("pos_ms"), "dur_ms": e.get("dur_ms"),
                          "playing": e.get("playing"), "title": e.get("title")}
                         if isinstance(e, dict) else None),
                "elog_error": self.elog_last_error,
                "state": dict(self.state)}
