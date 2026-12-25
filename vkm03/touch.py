"""R11 副屏触摸交互：HID 原始 report 读取 + 手势识别 + 系统媒体键/音量控制。

背景：VKM03 机箱副屏的触摸层是 USB HID（VID_374A&PID_A401，UsagePage=0x0D /
Usage=0x04，InputReportByteLength=32），但 Windows 没有把它当作标准触摸屏
（SM_DIGITIZER=0），WM_TOUCH / Pointer / Raw Input 都不可用，必须直接读 HID 原始
report。本模块纯标准库（ctypes），不新增任何 pip 依赖。

链路：
  HidTouchReader（后台 daemon 线程，重叠 ReadFile，可被 stop 打断；按 VID/PID
    SetupDi 枚举，不硬编码实例 ID）
    → TouchStream（32 字节 report → 规范化事件 {x, y, phase: down/move/up}，
      坐标物理 360×960）
    → GestureEngine（歌词模式手势识别，**R13 起全部在横屏逻辑坐标 (lx, ly) 上判定**）：
        · 圆盘区（逻辑 x < 331）任意位置轻点 → 下一曲（dir=+1，媒体键 VK_MEDIA_NEXT_TRACK）；
          圆盘区内滑动不切歌
        · 歌词区（逻辑 331 ≤ x ≤ 912）上下滑动（横屏 ly 方向）→ 多行歌词列表滚动，
          松手由执行器按目标行时间戳精确 seek（orpheus）
        · 横屏最右缘（逻辑 x > 912，宽可用 touch_volume_edge 调）竖向滑动 →
          系统音量增/减（上滑 ly 减小=加、下滑 ly 增大=减）
    → TouchMonitor 动作队列（runner 每帧 poll_actions()，不阻塞主循环）
    → TouchActionHandler（keybd_event 媒体键 / IAudioEndpointVolume 标量音量 /
      vkm03.seek.SeekController 精确 seek / TouchFeedback 视觉反馈状态）

失败安全：设备缺失 / 被占用 / 拔出 / 读取异常 → 静默降级（触摸不生效，推屏/GUI
不受影响），后台按 retry_s 自动重连；所有异常都在模块内吞掉并记入状态。

坐标映射：触摸原始坐标 0~4095（12bit）→ 物理屏 360×960：
  x_px = raw_x / 4095 * 360，y_px = raw_y / 4095 * 960。
逻辑画布 960×360 经 rotate 旋转为物理 360×960：
  cw （顺时针 90°，默认）：物理 (px, py) ← 逻辑 (py, (h_log-1)-px)
  ccw（逆时针 90°）      ：物理 (px, py) ← 逻辑 ((w_log-1)-py, px)
横屏（逻辑）方向语义：上滑 = ly 减小（cw 对应物理 px 增大），下滑 = ly 增大；
                    右滑 = lx 增大（cw 对应物理 py 增大）。

MIT License.
"""

from __future__ import annotations

import collections
import ctypes
import math
import os
import threading
import time

# ───────────────────────────── 常量 ──────────────────────────────────────────

TOUCH_VID = 0x374A
TOUCH_PID = 0xA401
TOUCH_USAGE_PAGE = 0x0D
TOUCH_USAGE = 0x04
COORD_MAX = 4095
PHYS_W, PHYS_H = 360.0, 960.0
LOGICAL_W, LOGICAL_H = 960, 360

# 圆盘几何（必须与 LyricsVisualizer._disc_geo 一致：同源于 logical_disc_geom）
DISC_ZONE_FRAC = 0.345      # 逻辑左 1/3 唱片区（cw 后物理顶部）
DISC_R_H = 0.41             # 半径上限（占逻辑高）
DISC_R_ZONE = 0.452         # 半径上限（占唱片区宽）

# 手势阈值（R13 统一为横屏逻辑像素 / 秒；逻辑画布 960×360）
EDGE_WIDTH_DEFAULT = 48.0   # 横屏最右缘音量感应区宽度（逻辑 px；默认 48 → 逻辑 x > 912）
TAP_SLOP = 16.0             # 点击位移上限（逻辑 px）：超过视为拖动/滑动
TAP_MAX_S = 0.50            # 点击时长上限：超过视为长按（不切歌）
SWIPE_START = 12.0          # 竖向滑动提交阈值（逻辑 px，|dly|）
HSWIPE_START = 24.0         # R18：横向滑动（切模式）阈值（逻辑 px，|dx|）；左滑=下一个(+1)、右滑=上一个(-1)
DOUBLE_TAP_S = 0.45         # R20：歌词区双击最大间隔（两次抬起时刻差，秒）
DOUBLE_TAP_DIST = 48.0      # R20：歌词区双击两次按下位置最大距离（逻辑 px）

VOL_FULL_TRAVEL = 360.0     # 逻辑 px：横屏整屏高度（360）= 音量 0→100%
KBD_STEP = 0.05             # 标量音量不可用时的键盘步进累计阈值
LINES_TRAVEL = 40.0         # R13：歌词滚动 每 40 逻辑 px = 1 行（上滑 lyric 减小 = 行号增大）
SEEK_FULL_TRAVEL = 900.0    # R12 兼容常量（R13 不再用于手势；歌词滚动按行映射）

# 媒体键（keybd_event）：R13 只保留下一曲
VK_MEDIA_NEXT_TRACK = 0xB0
VK_MEDIA_PREV_TRACK = 0xB1          # 保留常量，不再由手势触发
VK_MEDIA_PLAY_PAUSE = 0xB3          # R20：歌词区双击 → 播放/暂停
VK_VOLUME_DOWN = 0xAE
VK_VOLUME_UP = 0xAF
KEYEVENTF_EXTENDEDKEY = 0x0001
KEYEVENTF_KEYUP = 0x0002
INPUT_KEYBOARD = 1
MAPVK_VK_TO_VSC = 0
WM_APPCOMMAND = 0x0319
APPCOMMAND_MEDIA_PLAY_PAUSE = 14


# ───────────────────────────── 几何 ──────────────────────────────────────────

def logical_disc_geom(w: int = LOGICAL_W, h: int = LOGICAL_H) -> dict:
    """歌词圆盘在逻辑画布上的几何（与 visualizer 圆盘渲染同源）。

    R15：圆心取 dcx = dcy = h/2，使圆盘到 **左/上/下** 三边边框等宽
    （960×360 下 R=147.6 → 三边均 32.4px），圆盘右缘 dcx+R=327.6 < zone=331
    仍不侵入歌词区（右侧余 3.4px）。R 仍由 h/zone 共同约束。
    """
    w, h = int(w), int(h)
    zone = max(100, int(round(w * DISC_ZONE_FRAC)))
    return {"zone": zone, "dcx": h * 0.5, "dcy": h * 0.5,
            "R": float(min(h * DISC_R_H, zone * DISC_R_ZONE))}


def physical_disc_geom(w: int = LOGICAL_W, h: int = LOGICAL_H,
                       rotate: str = "cw") -> dict:
    """圆盘在物理竖屏（360×960）上的圆心/半径：逻辑 (dcx, dcy) 经旋转映射。"""
    lg = logical_disc_geom(w, h)
    r = "ccw" if str(rotate).strip().lower() == "ccw" else "cw"
    lx, ly = lg["dcx"], lg["dcy"]
    if r == "ccw":
        px, py = ly, (float(w) - 1.0) - lx
    else:
        px, py = (float(h) - 1.0) - ly, lx
    return {"cx": float(px), "cy": float(py), "r": float(lg["R"]),
            "zone": int(lg["zone"]), "rotate": r,
            "lw": int(w), "lh": int(h), "phys_w": float(h), "phys_h": float(w),
            "logical": lg}


def physical_to_logical(px: float, py: float, w: int = LOGICAL_W,
                        h: int = LOGICAL_H, rotate: str = "cw") -> tuple[float, float]:
    """物理屏坐标 → 逻辑画布坐标（与 capture.rotate_image 的像素重排一致）。"""
    r = "ccw" if str(rotate).strip().lower() == "ccw" else "cw"
    if r == "ccw":
        return (float(w) - 1.0) - float(py), float(px)
    return float(py), (float(h) - 1.0) - float(px)


# ───────────────────────────── 原始 report 解析 ──────────────────────────────

def parse_report(data, phys_w: float = PHYS_W, phys_h: float = PHYS_H):
    """解析一条 32 字节 HID touch report。

    格式（实测）：[0]=0x01，[1]=触点数 N（0=松开），[2]=0x00，
    [3:5]=第 1 触点 X（小端 16 位），[5:7]=第 1 触点 Y（小端 16 位），
    后续触点每 4 字节（本模块单点手势只用第 1 触点）。
    返回 {"n", "x", "y", "raw_x", "raw_y"}；N=0 时 x/y=None；格式非法返回 None。
    """
    try:
        b = bytes(data)
    except Exception:
        return None
    if len(b) < 3 or b[0] != 0x01:
        return None
    n = int(b[1])
    if n == 0:
        return {"n": 0, "x": None, "y": None, "raw_x": 0, "raw_y": 0}
    if len(b) < 7:
        return None
    raw_x = int(b[3]) | (int(b[4]) << 8)
    raw_y = int(b[5]) | (int(b[6]) << 8)
    rx = max(0, min(COORD_MAX, raw_x))
    ry = max(0, min(COORD_MAX, raw_y))
    return {"n": n, "raw_x": raw_x, "raw_y": raw_y,
            "x": rx * float(phys_w) / float(COORD_MAX),
            "y": ry * float(phys_h) / float(COORD_MAX)}


class TouchStream:
    """原始 report → 规范化触摸事件 {x, y, phase: down/move/up, seq, t}（物理坐标）。"""

    def __init__(self, phys_w: float = PHYS_W, phys_h: float = PHYS_H):
        self.phys_w = float(phys_w)
        self.phys_h = float(phys_h)
        self.touching = False
        self.x = 0.0
        self.y = 0.0
        self.seq = 0
        self.last_frame = None

    def reset(self) -> None:
        self.touching = False
        self.x = 0.0
        self.y = 0.0

    def feed(self, data, now: float | None = None):
        f = parse_report(data, self.phys_w, self.phys_h)
        if f is None:
            return None                    # 脏/残缺 report：静默忽略
        self.last_frame = f
        if f["n"] > 0:
            self.x = float(f["x"])
            self.y = float(f["y"])
            if not self.touching:
                self.touching = True
                phase = "down"
            else:
                phase = "move"
        else:
            if not self.touching:
                return None                # 无按下帧的游离松开帧：忽略
            self.touching = False
            phase = "up"
        self.seq += 1
        t = time.monotonic() if now is None else float(now)
        return {"x": round(self.x, 3), "y": round(self.y, 3), "phase": phase,
                "seq": self.seq, "n": int(f["n"]), "t": t}


# ───────────────────────────── 手势识别 ──────────────────────────────────────

class GestureEngine:
    """R13 歌词模式手势（**所有区域/方向/位移均在横屏逻辑坐标 (lx, ly) 上判定**）。

    输入为 TouchStream 的规范化事件（物理 360×960 坐标）；feed() 首先用
    physical_to_logical() 转成逻辑画布坐标 (960×360)，之后一律用逻辑坐标：
      横屏上滑 = ly 减小，下滑 = ly 增大；横屏右 = lx 增大。

    三分区（逻辑 x 严格互斥）：
      圆盘区   lx < 331            → 轻点（位移≤TAP_SLOP 且 ≤TAP_MAX_S）= 下一曲；滑动忽略
      歌词区   331 ≤ lx ≤ 912      → 上下滑动滚动多行歌词列表，松手播放该句
      右缘音量 lx > 912（W-edge_w）→ 上下滑动调系统音量（上滑加、下滑减）
    输出动作 dict：
      {"type": "track", "dir": 1, "lx", "ly", "dt"}
      {"type": "media_toggle", "lx", "ly", "dt"}   # R20：歌词区双击（0.45s / 48px 内两次轻点）
      {"type": "volume", "phase": "begin"|"move"|"end", "delta", "total", "lx", "ly"}
      {"type": "lyrics_scroll", "phase": "begin"|"move"|"end",
       "line_index": int, "delta_lines": float, "base_index": int, "n_lines": int,
       "lx", "ly"}
    音量 delta 单位：标量（正=加，负=减），total 为本次滑动累计（逻辑 px / vol_travel）。
    歌词滚动：delta_lines = (down_ly - ly) / lines_travel（横屏上滑 ly 减小 → 正 = 往后看，
    行号增大；下滑 → 负 = 往前看）；line_index = clamp(round(base_index + delta_lines),
    0, n_lines-1)，base_index 为手势开始时当前播放行（由 set_lyrics_info 每帧喂入）。
    """

    def __init__(self, disc: dict | None = None, edge_w: float = EDGE_WIDTH_DEFAULT,
                 tap_slop: float = TAP_SLOP, tap_max_s: float = TAP_MAX_S,
                 swipe_start: float = SWIPE_START, vol_travel: float = VOL_FULL_TRAVEL,
                 seek: bool = True, lines_travel: float = LINES_TRAVEL,
                 rotate: str = "cw", lw: int = LOGICAL_W, lh: int = LOGICAL_H,
                 allow_vertical: bool = True):
        self.disc = dict(disc) if disc else physical_disc_geom(lw, lh, rotate)
        self.tap_slop = float(tap_slop)
        self.tap_max_s = float(tap_max_s)
        self.swipe_start = float(swipe_start)
        self.vol_travel = float(vol_travel)
        self.seek_enabled = bool(seek)          # R13：歌词区上下滑动滚动歌词开关（touch_seek）
        self.lines_travel = float(lines_travel)
        # R18：allow_vertical=False（非歌词模式）只识别横向滑动切模式，不产生竖滑/点击动作
        self.allow_vertical = bool(allow_vertical)
        self.rotate = "ccw" if str(rotate).strip().lower() == "ccw" else "cw"
        self.lw, self.lh = int(lw), int(lh)
        self.zone_x = float(logical_disc_geom(self.lw, self.lh)["zone"])   # 331
        self.edge_w = float(edge_w)
        self.edge_x = float(self.lw) - self.edge_w                         # 912（默认）
        self._lines_n = 0
        self._base_line = 0
        self.stats = {"downs": 0, "taps": 0, "swipes": 0, "scroll_swipes": 0,
                      "scrolls": 0, "ignored": 0, "no_lyrics": 0,
                      "hswipes": 0, "mode_swipes": 0, "play_pauses": 0}
        # R20：歌词区双击待配对轻点（不放在 reset() 里：每次 down 都会 reset）
        self._tap_prev_t: float | None = None
        self._tap_prev_lx = 0.0
        self._tap_prev_ly = 0.0
        self.reset()

    # -- 外部注入（每帧） --
    def set_lyrics_info(self, index, n_lines) -> None:
        """喂入当前播放行索引与歌词总行数（滚动起始行与夹紧边界；脏值安全）。"""
        try:
            n = int(n_lines)
        except (TypeError, ValueError):
            n = 0
        self._lines_n = max(0, n)
        try:
            idx = int(index)
        except (TypeError, ValueError):
            idx = 0
        if idx != idx:
            idx = 0
        if self._lines_n > 0:
            idx = max(0, min(self._lines_n - 1, idx))
        else:
            idx = 0
        self._base_line = idx

    # 兼容旧名（R12 曾用 set_seek_base 提供进度比例；R13 不再使用，保留无副作用空实现）
    def set_seek_base(self, ratio) -> None:
        return None

    def region_of(self, lx: float, ly: float) -> str:
        """逻辑坐标三分区：disc / lyrics / edge / out（越界）。"""
        lx = float(lx)
        ly = float(ly)
        if lx != lx or ly != ly or not (math.isfinite(lx) and math.isfinite(ly)):
            return "out"
        if lx < 0.0 or lx >= float(self.lw) or ly < 0.0 or ly >= float(self.lh):
            return "out"
        if lx < self.zone_x:
            return "disc"
        if lx > self.edge_x:
            return "edge"
        return "lyrics"

    def reset(self) -> None:
        # idle|disc|edge|lyrics_wait|lyrics_tap|lyrics_scroll|volume|ignore|hwait|hswipe
        self.mode = "idle"
        self.down_lx = 0.0
        self.down_ly = 0.0
        self.down_t = 0.0
        self.last_lx = 0.0
        self.last_ly = 0.0
        self.max_dist = 0.0
        self.vol_total = 0.0
        self.scroll_total = 0.0
        self.scroll_base = 0
        self.scroll_n = 0

    def configure(self, allow_vertical=None, seek_enabled=None,
                  rotate=None, edge_px=None) -> None:
        """R24：热切换轻量配置（不重建线程/手势对象；仅在模式切换时更新开关）。"""
        if allow_vertical is not None:
            self.allow_vertical = bool(allow_vertical)
        if seek_enabled is not None:
            self.seek_enabled = bool(seek_enabled)
        if edge_px is not None:
            self.edge_w = float(edge_px)
            self.edge_x = float(self.lw) - self.edge_w
        if rotate is not None:
            r = "ccw" if str(rotate).strip().lower() == "ccw" else "cw"
            if r != self.rotate:
                self.rotate = r
                self.disc = physical_disc_geom(self.lw, self.lh, self.rotate)
        # 模式切换时丢弃进行中的旧手势，避免横滑/竖滑语义串到新模式
        self.reset()
        if not self.allow_vertical:
            self._clear_pending_tap()

    def _clear_pending_tap(self) -> None:
        """R20：清空歌词区双击待配对轻点（reset() 不调用，避免每次 down 清掉配对）。"""
        self._tap_prev_t = None
        self._tap_prev_lx = 0.0
        self._tap_prev_ly = 0.0

    def _handle_lyrics_tap_up(self, t: float, out: list) -> None:
        """R20：歌词区轻点抬起 → 单击无动作(ignored++)并记为待配对；满足双击→media_toggle。"""
        dur = max(0.0, float(t) - float(self.down_t))
        is_tap = (self.max_dist <= self.tap_slop and dur <= self.tap_max_s)
        if not is_tap:
            self.stats["ignored"] += 1
            self._clear_pending_tap()          # 长按 / 位移过大 → 清空待配对
            return
        prev_t = self._tap_prev_t
        if prev_t is not None:
            gap = float(t) - float(prev_t)
            dist = math.hypot(self.down_lx - self._tap_prev_lx,
                              self.down_ly - self._tap_prev_ly)
            if 0.0 <= gap <= DOUBLE_TAP_S and dist <= DOUBLE_TAP_DIST:
                self.stats["play_pauses"] += 1
                out.append({"type": "media_toggle",
                            "lx": round(float(self.down_lx), 2),
                            "ly": round(float(self.down_ly), 2),
                            "dt": round(float(dur), 3)})
                self._clear_pending_tap()      # 三击只触发一次
                return
        # 单击（或间隔过久/相距过远）：无动作，ignored++，本次成为新的待配对轻点
        self.stats["ignored"] += 1
        self._tap_prev_t = float(t)
        self._tap_prev_lx = float(self.down_lx)
        self._tap_prev_ly = float(self.down_ly)

    def _vol_action(self, phase: str, delta: float = 0.0) -> dict:
        return {"type": "volume", "phase": phase, "delta": round(float(delta), 6),
                "total": round(float(self.vol_total), 6),
                "lx": round(float(self.last_lx), 2),
                "ly": round(float(self.last_ly), 2)}

    def _scroll_delta(self, ly: float) -> float:
        if self.lines_travel <= 0:
            return 0.0
        raw = (self.down_ly - float(ly)) / self.lines_travel
        if raw != raw or not math.isfinite(raw):
            return 0.0
        return max(-4096.0, min(4096.0, raw))

    def _scroll_index(self) -> int:
        n = int(self.scroll_n)
        if n <= 0:
            return 0
        v = int(math.floor(self.scroll_base + self.scroll_total + 0.5))
        return max(0, min(n - 1, v))

    def _scroll_action(self, phase: str, lx: float, ly: float) -> dict:
        return {"type": "lyrics_scroll", "phase": phase, "line_index": self._scroll_index(),
                "delta_lines": round(float(self.scroll_total), 4),
                "base_index": int(self.scroll_base), "n_lines": int(self.scroll_n),
                "lx": round(float(lx), 2), "ly": round(float(ly), 2)}

    def feed(self, ev) -> list[dict]:
        if not isinstance(ev, dict):
            return []
        phase = ev.get("phase")
        try:
            px = float(ev.get("x"))
            py = float(ev.get("y"))
            t = float(ev.get("t"))
        except (TypeError, ValueError):
            return []
        if not (math.isfinite(px) and math.isfinite(py) and math.isfinite(t)):
            return []
        # R13：物理 → 横屏逻辑坐标；全部判定在逻辑坐标上做
        lx, ly = physical_to_logical(px, py, self.lw, self.lh, self.rotate)
        lx = max(0.0, min(float(self.lw) - 0.001, float(lx)))
        ly = max(0.0, min(float(self.lh) - 0.001, float(ly)))
        out: list[dict] = []

        if phase == "down":
            self.reset()
            self.down_lx, self.down_ly, self.down_t = lx, ly, t
            self.last_lx, self.last_ly = lx, ly
            self.stats["downs"] += 1
            if not self.allow_vertical:
                # R18 非歌词模式：只等横向位移（中性状态，不进入任何竖滑/点击状态）
                self._clear_pending_tap()
                self.mode = "hwait"
                return out
            reg = self.region_of(lx, ly)
            if reg == "disc":
                self._clear_pending_tap()
                self.mode = "disc"          # 可能是点击（下一曲），也可能是拖动（忽略）
            elif reg == "edge":
                self._clear_pending_tap()
                self.mode = "edge"          # 右缘音量区：只能竖向滑动调音量
            elif reg == "lyrics":
                # R20：歌词区按下保留待配对轻点（供双击暂停/播放），不在此清空
                if self.seek_enabled and self._lines_n > 0:
                    self.mode = "lyrics_wait"
                    self.scroll_base = int(self._base_line)
                    self.scroll_n = int(self._lines_n)
                else:
                    # R20：seek 关闭 / 无歌词 → 可轻点状态（双击暂停/播放仍生效）；
                    # 无歌词保留 no_lyrics++ 语义，down 不再计 ignored（由 up/move 负责）
                    self.mode = "lyrics_tap"
                    if self._lines_n == 0:
                        self.stats["no_lyrics"] += 1
            else:
                self._clear_pending_tap()
                self.mode = "ignore"
                self.stats["ignored"] += 1
            return out

        if phase == "move":
            dx = lx - self.down_lx
            dy = ly - self.down_ly
            # R18：尚未锁定竖向手势（非 volume / lyrics_scroll）时优先判横向滑动：
            # |dx| ≥ HSWIPE_START 且 |dx| > |dy| → 进入 hswipe，本次手势不再触发竖滑/点击。
            if self.mode not in ("volume", "lyrics_scroll", "hswipe"):
                if abs(dx) >= HSWIPE_START and abs(dx) > abs(dy):
                    self.mode = "hswipe"
                    self._clear_pending_tap()
                    self.max_dist = max(self.max_dist, math.hypot(dx, dy))
                    self.stats["hswipes"] += 1
                    return out
            if self.mode == "hswipe":
                return out
            if self.mode in ("idle", "ignore"):
                return out
            if not self.allow_vertical:
                return out
            dist = math.hypot(dx, dy)
            self.max_dist = max(self.max_dist, dist)
            if self.mode == "disc":
                if dist > self.tap_slop:
                    self.mode = "ignore"     # 圆盘区内滑动不切歌、也不调音量
                    self.stats["ignored"] += 1
                return out
            if self.mode == "edge":
                if abs(dy) >= self.swipe_start and abs(dy) > abs(dx):
                    self.mode = "volume"
                    self.last_lx, self.last_ly = lx, self.down_ly
                    self.vol_total = 0.0
                    self.stats["swipes"] += 1
                    out.append(self._vol_action("begin"))
                    # 进入即计入本次已发生的位移（快速一滑/单次 move 也能调音量）
                    step0 = self.down_ly - ly
                    self.last_ly = ly
                    d0 = (step0 / self.vol_travel) if self.vol_travel > 0 else 0.0
                    if d0 != d0 or not math.isfinite(d0):
                        d0 = 0.0
                    self.vol_total = max(-4.0, min(4.0, d0))
                    out.append(self._vol_action("move", d0))
                elif dist > self.tap_slop:
                    self.mode = "ignore"
                    self.stats["ignored"] += 1
                return out
            if self.mode == "lyrics_wait":
                # R29：进入滚动的阈值必须 ≥ 点击容差（TAP_SLOP），点击容差内的
                # 手指抖动（≤16px）仍按轻点处理，可参与双击暂停/播放配对。
                scroll_thr = max(float(self.swipe_start), float(self.tap_slop))
                if abs(dy) >= scroll_thr and abs(dy) > abs(dx):
                    self.mode = "lyrics_scroll"
                    self._clear_pending_tap()
                    self.last_lx, self.last_ly = lx, ly
                    self.scroll_total = self._scroll_delta(ly)
                    self.stats["scroll_swipes"] += 1
                    self.stats["scrolls"] += 1
                    out.append(self._scroll_action("begin", lx, ly))
                    return out
                if dist > self.tap_slop:
                    self.mode = "ignore"
                    self.stats["ignored"] += 1
                    self._clear_pending_tap()
                return out
            if self.mode == "lyrics_tap":
                # R20：seek 关闭/无歌词时歌词区可轻点（双击暂停/播放）；位移过大→忽略并清待配对
                if dist > self.tap_slop:
                    self.mode = "ignore"
                    self.stats["ignored"] += 1
                    self._clear_pending_tap()
                return out
            if self.mode == "volume":
                step = self.last_ly - ly      # 逻辑上滑（ly 变小）→ 正增量（加音量）
                self.last_lx, self.last_ly = lx, ly
                d = (step / self.vol_travel) if self.vol_travel > 0 else 0.0
                self.vol_total = max(-4.0, min(4.0, self.vol_total + d))
                out.append(self._vol_action("move", d))
            elif self.mode == "lyrics_scroll":
                self.last_lx, self.last_ly = lx, ly
                self.scroll_total = self._scroll_delta(ly)
                out.append(self._scroll_action("move", lx, ly))
            return out

        if phase == "up":
            mode = self.mode
            self.mode = "idle"
            self.max_dist = max(self.max_dist,
                                math.hypot(lx - self.down_lx, ly - self.down_ly))
            if mode == "hswipe":
                # R18：左滑 = 下一个模式（页签 +1），右滑 = 上一个模式（页签 -1），5 个模式循环
                self._clear_pending_tap()
                dx = lx - self.down_lx
                if dx <= -HSWIPE_START:
                    d = 1
                elif dx >= HSWIPE_START:
                    d = -1
                else:
                    self.stats["ignored"] += 1
                    return out
                self.stats["mode_swipes"] += 1
                out.append({"type": "mode_swipe", "dir": d, "dx": round(dx, 2),
                            "lx": round(lx, 2), "ly": round(ly, 2)})
                return out
            if not self.allow_vertical:
                self.stats["ignored"] += 1
                return out
            if mode == "disc":
                dur = max(0.0, t - self.down_t)
                if self.max_dist <= self.tap_slop and dur <= self.tap_max_s:
                    self.stats["taps"] += 1
                    out.append({"type": "track", "dir": 1,
                                "lx": round(self.down_lx, 2), "ly": round(self.down_ly, 2),
                                "dt": round(dur, 3)})
                else:
                    self.stats["ignored"] += 1
            elif mode == "volume":
                self.last_lx, self.last_ly = lx, ly
                out.append(self._vol_action("end"))
            elif mode == "lyrics_scroll":
                self.last_lx, self.last_ly = lx, ly
                self.scroll_total = self._scroll_delta(ly)
                out.append(self._scroll_action("end", lx, ly))
            elif mode in ("lyrics_wait", "lyrics_tap"):
                # R20：歌词区轻点/双击（单击 ignored++ 并记待配对；双击→media_toggle 暂停/播放）
                self._handle_lyrics_tap_up(t, out)
            else:
                self.stats["ignored"] += 1
            return out

        return out


# ───────────────────────────── 视觉反馈状态 ──────────────────────────────────

class TouchFeedback:
    """触摸视觉反馈的定时衰减（供 visualizer 消费；state() 输出纯 dict）。

    state() 形如：
      {"disc": {"spin": 0..1, "age": s},          # R13 圆盘整盘转一圈动画进度
       "vol":  {"value": 0..1, "alpha": 0..1, "active": bool, "age": s},
       "seek": {"ratio": 0..1, "time": 目标秒|None, "total": 总秒|None,
                "alpha": 进度条保持强度, "hint_alpha": 时间提示强度,
                "dragging": bool, "age": s,
                # R13 歌词滚动附加字段（hint_style="line" 时存在）：
                "line_index": int|None, "scroll_pos": float|None,
                "hint_style": "bar"|"line"}}
    圆盘轻点：整盘快速转一圈——SPIN_S=0.40s 内 spin 从 0 单调增到 1（渲染层按
      R9 的 cubic-bezier ease-out 映射到 0→360°，结束回 0/2π）；
    音量条（iOS）：滑动中全亮，停手后保持 0.6s 再 0.4s 淡出（共 1.0s）；
    seek / 歌词滚动：拖动中进度条/时间提示全亮；松手后进度条保持 2.2s 再 0.4s
      淡出，时间提示 0.4s 内淡出（松手后 400ms 消失）。
    """

    SPIN_S = 0.40
    VOL_HOLD_S = 0.60
    VOL_FADE_S = 0.40
    SEEK_HOLD_S = 2.2
    SEEK_BAR_FADE_S = 0.4
    SEEK_HINT_FADE_S = 0.40

    def __init__(self):
        self._disc_t = -1e9
        self._vol_value: float | None = None
        self._vol_t = -1e9
        self._vol_active = False
        self._seek: dict | None = None
        self.tap_seq = 0
        self.vol_seq = 0
        self.seek_seq = 0

    def tap(self, side: str | None = None, now: float | None = None) -> None:
        """R13：任意处轻点圆盘 → 整盘转一圈（side 参数保留兼容，被忽略）。"""
        now = time.monotonic() if now is None else float(now)
        self._disc_t = now
        self.tap_seq += 1

    def volume(self, value: float, now: float | None = None,
               active: bool = True) -> None:
        now = time.monotonic() if now is None else float(now)
        try:
            v = float(value)
        except (TypeError, ValueError):
            return
        if v != v:
            return
        self._vol_value = max(0.0, min(1.0, v))
        self._vol_t = now
        self._vol_active = bool(active)
        self.vol_seq += 1

    @staticmethod
    def _opt_sec(v):
        if v is None:
            return None
        try:
            x = float(v)
        except (TypeError, ValueError):
            return None
        if x != x or not math.isfinite(x):
            return None
        return max(0.0, x)

    @staticmethod
    def _opt_int(v):
        if v is None:
            return None
        try:
            x = float(v)
        except (TypeError, ValueError):
            return None
        if x != x or not math.isfinite(x):
            return None
        return max(0, int(x))

    @staticmethod
    def _opt_float(v):
        if v is None:
            return None
        try:
            x = float(v)
        except (TypeError, ValueError):
            return None
        if x != x or not math.isfinite(x):
            return None
        return x

    def seek(self, ratio: float, time_s=None, total_s=None,
             now: float | None = None, dragging: bool = True,
             line_index=None, scroll_pos=None, hint_style=None) -> None:
        """更新进度反馈：ratio 目标进度比例；time_s/total_s 为秒（None 显示 --:--）。

        R13 扩展（均可选，默认行为与 R12 完全一致）：line_index 目标歌词行、
        scroll_pos 滚动列表连续位置（行单位，浮点）、hint_style="line" 表示歌词
        滚动（时间提示显示该句时间点 mm:ss）。
        """
        now = time.monotonic() if now is None else float(now)
        try:
            r = float(ratio)
        except (TypeError, ValueError):
            return
        if r != r or not math.isfinite(r):
            return
        r = max(0.0, min(1.0, r))
        prev = self._seek
        if dragging:
            rel_t = None
        elif prev is not None and not prev.get("dragging"):
            rel_t = prev.get("release_t")
            if rel_t is None:
                rel_t = now
        else:
            rel_t = now
        self._seek = {"ratio": r, "time": self._opt_sec(time_s),
                      "total": self._opt_sec(total_s),
                      "dragging": bool(dragging), "release_t": rel_t,
                      "line_index": self._opt_int(line_index),
                      "scroll_pos": self._opt_float(scroll_pos),
                      "hint_style": ("line" if hint_style == "line" else
                                     ("bar" if hint_style == "bar" else None))}
        self.seek_seq += 1

    def scroll(self, line_index, time_s=None, total_s=None, scroll_pos=None,
               now: float | None = None, dragging: bool = True) -> None:
        """R13 歌词滚动反馈：目标行 line_index + 该句时间点 time_s + 滚动位置 scroll_pos。"""
        try:
            idx = int(line_index)
        except (TypeError, ValueError):
            idx = 0
        if idx != idx:
            idx = 0
        idx = max(0, idx)
        ratio = 0.0
        try:
            tm = float(time_s) if time_s is not None else None
            tt = float(total_s) if total_s is not None else None
        except (TypeError, ValueError):
            tm, tt = None, None
        if tm is not None and tt is not None and tm == tm and tt == tt \
                and math.isfinite(tm) and math.isfinite(tt) and tt > 0:
            ratio = max(0.0, min(1.0, tm / tt))
        self.seek(ratio, time_s, total_s, now=now, dragging=dragging,
                  line_index=idx, scroll_pos=scroll_pos, hint_style="line")

    def clear(self) -> None:
        self._disc_t = -1e9
        self._vol_value = None
        self._vol_t = -1e9
        self._vol_active = False
        self._seek = None

    def state(self, now: float | None = None) -> dict:
        now = time.monotonic() if now is None else float(now)
        out: dict = {}
        if self._disc_t > -1e8:
            age = now - self._disc_t
            if 0.0 <= age < self.SPIN_S:
                out["disc"] = {"spin": round(min(1.0, age / self.SPIN_S), 4),
                               "age": round(age, 4)}
        if self._vol_value is not None:
            age = now - self._vol_t
            if age < self.VOL_HOLD_S + self.VOL_FADE_S:
                age = max(0.0, age)
                if age <= self.VOL_HOLD_S:
                    alpha = 1.0
                else:
                    x = min(1.0, (age - self.VOL_HOLD_S) / self.VOL_FADE_S)
                    alpha = (1.0 - x) ** 1.6
                if alpha > 0.01:
                    out["vol"] = {"value": round(self._vol_value, 4),
                                  "alpha": round(alpha, 4),
                                  "active": bool(self._vol_active),
                                  "age": round(age, 4)}
        sd = self._seek
        if sd is not None:
            ext = {}
            if sd.get("hint_style") == "line" or sd.get("line_index") is not None:
                ext = {"line_index": sd.get("line_index"),
                       "scroll_pos": sd.get("scroll_pos"),
                       "hint_style": sd.get("hint_style") or "bar"}
            if sd.get("dragging"):
                d = {"ratio": round(sd["ratio"], 4), "time": sd["time"],
                     "total": sd["total"], "alpha": 1.0, "hint_alpha": 1.0,
                     "dragging": True, "age": 0.0}
                d.update(ext)
                out["seek"] = d
            else:
                rel = sd.get("release_t")
                age = max(0.0, now - (now if rel is None else rel))
                life = max(self.SEEK_HOLD_S + self.SEEK_BAR_FADE_S, self.SEEK_HINT_FADE_S)
                if age < life:
                    if age <= self.SEEK_HOLD_S:
                        bar_a = 1.0
                    else:
                        x = min(1.0, (age - self.SEEK_HOLD_S) / self.SEEK_BAR_FADE_S)
                        bar_a = (1.0 - x) ** 1.6
                    if age < self.SEEK_HINT_FADE_S:
                        hint_a = (1.0 - min(1.0, age / self.SEEK_HINT_FADE_S)) ** 1.6
                    else:
                        hint_a = 0.0
                    if bar_a > 0.01 or hint_a > 0.01:
                        d = {"ratio": round(sd["ratio"], 4),
                             "time": sd["time"], "total": sd["total"],
                             "alpha": round(bar_a if bar_a > 0.01 else 0.0, 4),
                             "hint_alpha": round(hint_a, 4),
                             "dragging": False, "age": round(age, 4)}
                        d.update(ext)
                        out["seek"] = d
        return out


# ───────────────────────────── Windows API 绑定 ──────────────────────────────

_WIN = None


def _load_win():
    """懒加载并声明全部 Win32 原型（64 位句柄/结构体必须显式声明 restype/argtypes）。"""
    global _WIN
    if _WIN is not None:
        return _WIN
    if os.name != "nt":
        _WIN = None
        return None
    try:
        from ctypes import wintypes

        k32 = ctypes.windll.kernel32
        setup = ctypes.windll.setupapi
        hid = ctypes.windll.hid
        user32 = ctypes.windll.user32
        ole32 = ctypes.windll.ole32

        class GUID(ctypes.Structure):
            _fields_ = [("Data1", wintypes.DWORD), ("Data2", wintypes.WORD),
                        ("Data3", wintypes.WORD), ("Data4", ctypes.c_ubyte * 8)]

        class SP_DEVICE_INTERFACE_DATA(ctypes.Structure):
            _fields_ = [("cbSize", wintypes.DWORD), ("InterfaceClassGuid", GUID),
                        ("Flags", wintypes.DWORD), ("Reserved", ctypes.c_void_p)]

        class SP_DEVICE_INTERFACE_DETAIL_DATA_W(ctypes.Structure):
            _fields_ = [("cbSize", wintypes.DWORD), ("DevicePath", wintypes.WCHAR * 1)]

        class HIDD_ATTRIBUTES(ctypes.Structure):
            _fields_ = [("Size", wintypes.DWORD), ("VendorID", wintypes.USHORT),
                        ("ProductID", wintypes.USHORT), ("VersionNumber", wintypes.USHORT)]

        class HIDP_CAPS(ctypes.Structure):
            _fields_ = [("Usage", wintypes.USHORT), ("UsagePage", wintypes.USHORT),
                        ("InputReportByteLength", wintypes.USHORT),
                        ("OutputReportByteLength", wintypes.USHORT),
                        ("FeatureReportByteLength", wintypes.USHORT),
                        ("Reserved", wintypes.USHORT * 17),
                        ("NumberLinkCollectionNodes", wintypes.USHORT),
                        ("NumberInputButtonCaps", wintypes.USHORT),
                        ("NumberInputValueCaps", wintypes.USHORT),
                        ("NumberInputDataIndices", wintypes.USHORT),
                        ("NumberOutputButtonCaps", wintypes.USHORT),
                        ("NumberOutputValueCaps", wintypes.USHORT),
                        ("NumberOutputDataIndices", wintypes.USHORT),
                        ("NumberFeatureButtonCaps", wintypes.USHORT),
                        ("NumberFeatureValueCaps", wintypes.USHORT),
                        ("NumberFeatureDataIndices", wintypes.USHORT)]

        class OVERLAPPED(ctypes.Structure):
            _fields_ = [("Internal", ctypes.c_void_p), ("InternalHigh", ctypes.c_void_p),
                        ("Offset", wintypes.DWORD), ("OffsetHigh", wintypes.DWORD),
                        ("hEvent", wintypes.HANDLE)]

        # kernel32
        k32.CreateFileW.restype = wintypes.HANDLE
        k32.CreateFileW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD,
                                    ctypes.c_void_p, wintypes.DWORD, wintypes.DWORD,
                                    wintypes.HANDLE]
        k32.ReadFile.restype = wintypes.BOOL
        k32.ReadFile.argtypes = [wintypes.HANDLE, ctypes.c_void_p, wintypes.DWORD,
                                 ctypes.POINTER(wintypes.DWORD), ctypes.c_void_p]
        k32.CloseHandle.restype = wintypes.BOOL
        k32.CloseHandle.argtypes = [wintypes.HANDLE]
        k32.GetLastError.restype = wintypes.DWORD
        k32.CreateEventW.restype = wintypes.HANDLE
        k32.CreateEventW.argtypes = [ctypes.c_void_p, wintypes.BOOL, wintypes.BOOL,
                                     wintypes.LPCWSTR]
        k32.SetEvent.restype = wintypes.BOOL
        k32.SetEvent.argtypes = [wintypes.HANDLE]
        k32.ResetEvent.restype = wintypes.BOOL
        k32.ResetEvent.argtypes = [wintypes.HANDLE]
        k32.WaitForMultipleObjects.restype = wintypes.DWORD
        k32.WaitForMultipleObjects.argtypes = [wintypes.DWORD, ctypes.POINTER(wintypes.HANDLE),
                                               wintypes.BOOL, wintypes.DWORD]
        k32.CancelIoEx.restype = wintypes.BOOL
        k32.CancelIoEx.argtypes = [wintypes.HANDLE, ctypes.c_void_p]
        k32.GetOverlappedResult.restype = wintypes.BOOL
        k32.GetOverlappedResult.argtypes = [wintypes.HANDLE, ctypes.c_void_p,
                                            ctypes.POINTER(wintypes.DWORD), wintypes.BOOL]

        # hid / setupapi
        hid.HidD_GetHidGuid.argtypes = [ctypes.POINTER(GUID)]
        hid.HidD_GetHidGuid.restype = None
        hid.HidD_GetAttributes.argtypes = [wintypes.HANDLE, ctypes.c_void_p]
        hid.HidD_GetAttributes.restype = wintypes.BOOL
        hid.HidD_GetPreparsedData.argtypes = [wintypes.HANDLE,
                                              ctypes.POINTER(wintypes.HANDLE)]
        hid.HidD_GetPreparsedData.restype = wintypes.BOOL
        hid.HidD_FreePreparsedData.argtypes = [wintypes.HANDLE]
        hid.HidD_FreePreparsedData.restype = wintypes.BOOL
        hid.HidP_GetCaps.argtypes = [wintypes.HANDLE, ctypes.c_void_p]
        hid.HidP_GetCaps.restype = ctypes.c_int

        setup.SetupDiGetClassDevsW.argtypes = [ctypes.POINTER(GUID), wintypes.LPCWSTR,
                                               wintypes.HWND, wintypes.DWORD]
        setup.SetupDiGetClassDevsW.restype = wintypes.HANDLE
        setup.SetupDiEnumDeviceInterfaces.argtypes = [wintypes.HANDLE, ctypes.c_void_p,
                                                      ctypes.POINTER(GUID), wintypes.DWORD,
                                                      ctypes.c_void_p]
        setup.SetupDiEnumDeviceInterfaces.restype = wintypes.BOOL
        setup.SetupDiGetDeviceInterfaceDetailW.argtypes = [
            wintypes.HANDLE, ctypes.c_void_p, ctypes.c_void_p, wintypes.DWORD,
            ctypes.POINTER(wintypes.DWORD), ctypes.c_void_p]
        setup.SetupDiGetDeviceInterfaceDetailW.restype = wintypes.BOOL
        setup.SetupDiDestroyDeviceInfoList.argtypes = [wintypes.HANDLE]
        setup.SetupDiDestroyDeviceInfoList.restype = wintypes.BOOL

        # user32：媒体键 / 音量键
        user32.keybd_event.argtypes = [wintypes.BYTE, wintypes.BYTE, wintypes.DWORD,
                                       ctypes.c_size_t]
        user32.keybd_event.restype = None

        # ole32：COM（IAudioEndpointVolume）
        ole32.CoInitializeEx.argtypes = [ctypes.c_void_p, wintypes.DWORD]
        ole32.CoInitializeEx.restype = ctypes.c_long
        ole32.CoUninitialize.argtypes = []
        ole32.CoUninitialize.restype = None
        ole32.CoCreateInstance.argtypes = [ctypes.POINTER(GUID), ctypes.c_void_p,
                                           wintypes.DWORD, ctypes.POINTER(GUID),
                                           ctypes.POINTER(ctypes.c_void_p)]
        ole32.CoCreateInstance.restype = ctypes.c_long

        def mkguid(s: str) -> GUID:
            a, b, c, d, e = s.strip("{}").split("-")
            return GUID(int(a, 16), int(b, 16), int(c, 16),
                        (ctypes.c_ubyte * 8)(*bytes.fromhex(d + e)))

        ns = {
            "k32": k32, "setup": setup, "hid": hid, "user32": user32, "ole32": ole32,
            "GUID": GUID, "DWORD": wintypes.DWORD,
            "SP_DEVICE_INTERFACE_DATA": SP_DEVICE_INTERFACE_DATA,
            "SP_DEVICE_INTERFACE_DETAIL_DATA_W": SP_DEVICE_INTERFACE_DETAIL_DATA_W,
            "HIDD_ATTRIBUTES": HIDD_ATTRIBUTES, "HIDP_CAPS": HIDP_CAPS,
            "OVERLAPPED": OVERLAPPED,
            "DIGCF_PRESENT": 0x2, "DIGCF_DEVICEINTERFACE": 0x10,
            "GENERIC_READ": 0x80000000, "GENERIC_WRITE": 0x40000000,
            "FILE_SHARE_READ": 0x1, "FILE_SHARE_WRITE": 0x2, "OPEN_EXISTING": 3,
            "FILE_FLAG_OVERLAPPED": 0x40000000,
            "INVALID_HANDLE_VALUE": wintypes.HANDLE(-1).value,
            "CLSID_MMDEVICE_ENUM": mkguid("{BCDE0395-E52F-467C-8E3D-C4579291692E}"),
            "IID_IMMDEVICE_ENUM": mkguid("{A95664D2-9614-4F35-A746-DE8DB63617E6}"),
            "IID_IAUDIO_ENDPOINT_VOLUME": mkguid("{5CDF2C82-841E-4546-9722-0CF74078229A}"),
        }
        _WIN = ns
        return ns
    except Exception:
        _WIN = None
        return None


def _vtbl(ptr: int):
    """COM 对象首成员是虚表指针：解两层取函数指针数组（ctypes c_void_p 数组）。"""
    obj = ctypes.cast(ctypes.c_void_p(ptr), ctypes.POINTER(ctypes.c_void_p))
    tbl = ctypes.cast(ctypes.c_void_p(obj.contents.value), ctypes.POINTER(ctypes.c_void_p))
    return tbl


def _release(ptr: int) -> None:
    try:
        v = _vtbl(ptr)
        fn = ctypes.CFUNCTYPE(ctypes.c_ulong, ctypes.c_void_p)(v[2])
        fn(ctypes.c_void_p(ptr))
    except Exception:
        pass


# ───────────────────────────── HID 枚举与读取 ────────────────────────────────

def enumerate_touch_paths(vid: int = TOUCH_VID, pid: int = TOUCH_PID) -> list[dict]:
    """SetupDi 枚举所有 HID 接口，按 VID/PID 过滤；优先标准触摸屏 collection。"""
    w = _load_win()
    if not w:
        return []
    out: list[dict] = []
    guid = w["GUID"]()
    w["hid"].HidD_GetHidGuid(ctypes.byref(guid))
    hdev = w["setup"].SetupDiGetClassDevsW(
        ctypes.byref(guid), None, None, w["DIGCF_PRESENT"] | w["DIGCF_DEVICEINTERFACE"])
    if not hdev or hdev == w["INVALID_HANDLE_VALUE"]:
        return []
    try:
        i = 0
        while True:
            devinfo = w["SP_DEVICE_INTERFACE_DATA"]()
            devinfo.cbSize = ctypes.sizeof(devinfo)
            if not w["setup"].SetupDiEnumDeviceInterfaces(
                    hdev, None, ctypes.byref(guid), i, ctypes.byref(devinfo)):
                break                       # ERROR_NO_MORE_ITEMS
            i += 1
            need = w["DWORD"](0)
            w["setup"].SetupDiGetDeviceInterfaceDetailW(
                hdev, ctypes.byref(devinfo), None, 0, ctypes.byref(need), None)
            if need.value == 0 or need.value > 8192:
                continue
            buf = (ctypes.c_ubyte * need.value)()
            detail = ctypes.cast(
                buf, ctypes.POINTER(w["SP_DEVICE_INTERFACE_DETAIL_DATA_W"])).contents
            # x64 必须为 8，x86 为 6（否则 err=1784）
            detail.cbSize = 6 if ctypes.sizeof(ctypes.c_void_p) == 4 else 8
            if not w["setup"].SetupDiGetDeviceInterfaceDetailW(
                    hdev, ctypes.byref(devinfo), buf, need.value,
                    ctypes.byref(need), None):
                continue
            try:
                path = ctypes.wstring_at(ctypes.addressof(buf) + 4)
            except Exception:
                continue
            h = w["k32"].CreateFileW(
                path, w["GENERIC_READ"] | w["GENERIC_WRITE"],
                w["FILE_SHARE_READ"] | w["FILE_SHARE_WRITE"], None,
                w["OPEN_EXISTING"], 0, None)
            if not h or h == w["INVALID_HANDLE_VALUE"]:
                continue
            try:
                attr = w["HIDD_ATTRIBUTES"]()
                attr.Size = ctypes.sizeof(attr)
                if not w["hid"].HidD_GetAttributes(h, ctypes.byref(attr)):
                    continue
                if int(attr.VendorID) != int(vid) or int(attr.ProductID) != int(pid):
                    continue
                rlen, up, us = 0, 0, 0
                prep = ctypes.c_void_p()
                if w["hid"].HidD_GetPreparsedData(h, ctypes.byref(prep)):
                    try:
                        caps = w["HIDP_CAPS"]()
                        # HIDP_STATUS_SUCCESS = 0x00110000（不是 0；参考脚本这里恒为 0）
                        if w["hid"].HidP_GetCaps(prep, ctypes.byref(caps)) == 0x00110000:
                            rlen = int(caps.InputReportByteLength)
                            up = int(caps.UsagePage)
                            us = int(caps.Usage)
                    finally:
                        w["hid"].HidD_FreePreparsedData(prep)
                out.append({"path": path, "report_len": rlen,
                            "usage_page": up, "usage": us})
            finally:
                w["k32"].CloseHandle(h)
    except Exception:
        pass
    finally:
        try:
            w["setup"].SetupDiDestroyDeviceInfoList(hdev)
        except Exception:
            pass
    out.sort(key=lambda d: 0 if (d["usage_page"] == TOUCH_USAGE_PAGE
                                 and d["usage"] == TOUCH_USAGE) else 1)
    return out


def probe_touch(vid: int = TOUCH_VID, pid: int = TOUCH_PID) -> dict:
    """轻量探测触摸 HID（只枚举不常驻读），失败安全。"""
    try:
        cands = enumerate_touch_paths(vid, pid)
        if not cands:
            return {"found": False, "path": "", "report_len": 0, "interfaces": 0,
                    "error": "touch hid not found (VID_%04X&PID_%04X)" % (vid, pid)}
        c = cands[0]
        return {"found": True, "path": c["path"], "report_len": int(c["report_len"]),
                "usage_page": int(c["usage_page"]), "usage": int(c["usage"]),
                "interfaces": len(cands), "error": ""}
    except Exception as exc:
        return {"found": False, "path": "", "report_len": 0, "interfaces": 0,
                "error": "%s: %s" % (type(exc).__name__, exc)}


class HidTouchReader:
    """按 VID/PID 打开触摸 HID 并读取原始 report（重叠 I/O，可被 stop 打断）。"""

    def __init__(self, vid: int = TOUCH_VID, pid: int = TOUCH_PID):
        self.vid = int(vid)
        self.pid = int(pid)
        self.handle = None
        self.path = ""
        self.report_len = 64
        self.last_error = ""
        self.open_count = 0
        self._stop = threading.Event()
        self._w = None
        self._evt = None
        self._stop_handle = None
        self._ov = None
        self._buf = None
        # R23b：close() 可与阻塞中的 read() 并发调用（TouchMonitor.stop 先 close 再 join）。
        # 用引用计数延迟释放 Win32 句柄，避免内核仍在使用 OVERLAPPED/句柄时被关闭导致崩溃。
        self._life_lock = threading.Lock()
        self._active_reads = 0
        self._close_requested = False
        self._pending_close = None

    def clear_stop(self) -> None:
        self._stop.clear()
        try:
            if self._w and self._stop_handle:
                self._w["k32"].ResetEvent(self._stop_handle)
        except Exception:
            pass

    def request_stop(self) -> None:
        self._stop.set()
        try:
            if self._w and self._stop_handle:
                self._w["k32"].SetEvent(self._stop_handle)
        except Exception:
            pass

    def open(self) -> bool:
        self.close()
        w = _load_win()
        if not w:
            self.last_error = "win32 unavailable"
            return False
        try:
            cands = enumerate_touch_paths(self.vid, self.pid)
            if not cands:
                self.last_error = "touch hid not found (VID_%04X&PID_%04X)" % (
                    self.vid, self.pid)
                return False
            c = cands[0]
            h = w["k32"].CreateFileW(
                c["path"], w["GENERIC_READ"] | w["GENERIC_WRITE"],
                w["FILE_SHARE_READ"] | w["FILE_SHARE_WRITE"], None,
                w["OPEN_EXISTING"], w["FILE_FLAG_OVERLAPPED"], None)
            if not h or h == w["INVALID_HANDLE_VALUE"]:
                self.last_error = "CreateFile failed err=%d" % w["k32"].GetLastError()
                return False
            evt = w["k32"].CreateEventW(None, True, False, None)
            stop_h = w["k32"].CreateEventW(None, True, False, None)
            buf = (ctypes.c_ubyte * max(self.report_len, 64))()
            ov = w["OVERLAPPED"]()
            with self._life_lock:
                self._w = w
                self.handle = h
                self.path = c["path"]
                self.report_len = max(int(c["report_len"] or 0), 32)
                self._evt = evt
                self._stop_handle = stop_h
                self._buf = buf
                self._ov = ov
                self._close_requested = False
            self.open_count += 1
            self.last_error = ""
            return True
        except Exception as exc:
            self.last_error = "%s: %s" % (type(exc).__name__, exc)
            self.close()
            return False

    @staticmethod
    def _close_handles(w, handle, evt, stop_h) -> None:
        """关闭一组 Win32 句柄（幂等、异常安全；仅在无并发 read 时调用）。"""
        try:
            if w and stop_h:
                w["k32"].SetEvent(stop_h)
        except Exception:
            pass
        try:
            if w and handle and handle != w["INVALID_HANDLE_VALUE"]:
                w["k32"].CloseHandle(handle)
        except Exception:
            pass
        try:
            if w and evt:
                w["k32"].CloseHandle(evt)
            if w and stop_h:
                w["k32"].CloseHandle(stop_h)
        except Exception:
            pass

    def read(self):
        """等下一条 report：bytes（数据）；b''（超时无数据）；None（停止/断开/错误）。"""
        with self._life_lock:
            w = self._w
            handle = self.handle
            evt = self._evt
            stop_h = self._stop_handle
            buf = self._buf
            ov = self._ov
            if (not w or not handle or handle == w["INVALID_HANDLE_VALUE"]
                    or evt is None or stop_h is None or buf is None or ov is None
                    or self._close_requested):
                self.last_error = "not open"
                return None
            if self._stop.is_set():
                return None
            self._active_reads += 1
        try:
            w["k32"].ResetEvent(evt)
            ctypes.memset(ctypes.byref(ov), 0, ctypes.sizeof(ov))
            ov.hEvent = evt
            rd = w["DWORD"](0)
            n = len(buf)
            ok = w["k32"].ReadFile(handle, buf, n, ctypes.byref(rd),
                                   ctypes.byref(ov))
            if not ok:
                err = int(w["k32"].GetLastError())
                if err != 997:                 # ERROR_IO_PENDING 之外 → 真错误
                    self.last_error = "ReadFile err=%d" % err
                    return None
                handles = (ctypes.c_void_p * 2)(evt, stop_h)
                wres = int(w["k32"].WaitForMultipleObjects(2, handles, False, 400))
                if wres == 1:                  # stop
                    w["k32"].CancelIoEx(handle, ctypes.byref(ov))
                    r2 = w["DWORD"](0)
                    w["k32"].GetOverlappedResult(handle, ctypes.byref(ov),
                                                 ctypes.byref(r2), True)
                    return None
                if wres == 258:                # WAIT_TIMEOUT：取消这次读，下轮重来
                    w["k32"].CancelIoEx(handle, ctypes.byref(ov))
                    r2 = w["DWORD"](0)
                    ok2 = w["k32"].GetOverlappedResult(handle, ctypes.byref(ov),
                                                       ctypes.byref(r2), True)
                    if ok2 and r2.value > 0:
                        return bytes(buf[:r2.value])
                    return b""
                if wres != 0:
                    self.last_error = "Wait failed %d" % wres
                    return None
                if not w["k32"].GetOverlappedResult(handle, ctypes.byref(ov),
                                                    ctypes.byref(rd), False):
                    err = int(w["k32"].GetLastError())
                    if err == 995:             # ERROR_OPERATION_ABORTED
                        return None
                    self.last_error = "GetOverlappedResult err=%d" % err
                    return None
            if rd.value <= 0:
                return b""
            return bytes(buf[:rd.value])
        except Exception as exc:
            self.last_error = "%s: %s" % (type(exc).__name__, exc)
            return None
        finally:
            pending = None
            with self._life_lock:
                self._active_reads -= 1
                if self._active_reads == 0 and self._close_requested:
                    self._close_requested = False
                    pending = self._pending_close
                    self._pending_close = None
            if pending is not None:
                self._close_handles(*pending)

    def close(self) -> None:
        with self._life_lock:
            w = self._w
            handle = self.handle
            evt = self._evt
            stop_h = self._stop_handle
            ov = self._ov
            self.handle = None
            self._evt = None
            self._stop_handle = None
            self._ov = None
            self._buf = None
            active = self._active_reads > 0
            if active:
                # 读线程仍在用这些句柄/OVERLAPPED：先只发停止信号并取消 IO，
                # 真正 CloseHandle 延迟到 read() 的 finally 里（避免并发关闭崩溃）
                self._close_requested = True
                self._pending_close = (w, handle, evt, stop_h)
            else:
                self._close_requested = False
        try:
            if w and stop_h:
                w["k32"].SetEvent(stop_h)
        except Exception:
            pass
        try:
            if w and handle and handle != w["INVALID_HANDLE_VALUE"] and ov is not None:
                w["k32"].CancelIoEx(handle, ctypes.byref(ov))
        except Exception:
            pass
        if not active:
            self._close_handles(w, handle, evt, stop_h)


# ───────────────────────────── 系统媒体键 / 音量 ────────────────────────────

def send_media_key(direction: int) -> bool:
    """向系统发送媒体键（keybd_event）：+1 下一曲（VK_MEDIA_NEXT_TRACK）/ -1 上一曲。

    作用于系统当前媒体会话（网易云音乐等注册了媒体键的播放器）；失败返回 False。
    """
    w = _load_win()
    if not w:
        return False
    try:
        vk = VK_MEDIA_NEXT_TRACK if int(direction) >= 0 else VK_MEDIA_PREV_TRACK
        w["user32"].keybd_event(vk, 0, KEYEVENTF_EXTENDEDKEY, 0)
        w["user32"].keybd_event(vk, 0, KEYEVENTF_EXTENDEDKEY | KEYEVENTF_KEYUP, 0)
        return True
    except Exception:
        return False


# R29：SendInput 的 KEYBDINPUT/INPUT 结构（Windows x64 INPUT=40 字节；发送媒体键更可靠）
_DWORD = ctypes.c_uint32
_WORD = ctypes.c_uint16
_ULONG_PTR = ctypes.c_size_t


class MOUSEINPUT(ctypes.Structure):
    _fields_ = [("dx", ctypes.c_long), ("dy", ctypes.c_long),
                ("mouseData", _DWORD), ("dwFlags", _DWORD),
                ("time", _DWORD), ("dwExtraInfo", _ULONG_PTR)]


class KEYBDINPUT(ctypes.Structure):
    _fields_ = [("wVk", _WORD), ("wScan", _WORD),
                ("dwFlags", _DWORD), ("time", _DWORD),
                ("dwExtraInfo", _ULONG_PTR)]


class HARDWAREINPUT(ctypes.Structure):
    _fields_ = [("uMsg", _DWORD), ("wParamL", _WORD), ("wParamH", _WORD)]


class _INPUTUNION(ctypes.Union):
    _fields_ = [("mi", MOUSEINPUT), ("ki", KEYBDINPUT), ("hi", HARDWAREINPUT)]


class INPUT(ctypes.Structure):
    _anonymous_ = ("u",)
    _fields_ = [("type", _DWORD), ("u", _INPUTUNION)]


def _send_play_pause_sendinput(user32) -> bool:
    """R29：通过 SendInput 发一次 VK_MEDIA_PLAY_PAUSE 按下+抬起（含扫描码/扩展键）。"""
    try:
        fn = getattr(user32, "SendInput", None)
        if not callable(fn):
            return False
        scan = 0
        mvk = getattr(user32, "MapVirtualKeyW", None)
        if callable(mvk):
            try:
                scan = int(mvk(VK_MEDIA_PLAY_PAUSE, MAPVK_VK_TO_VSC)) & 0xFFFF
            except Exception:
                scan = 0
        arr = (INPUT * 2)()
        flags_seq = (KEYEVENTF_EXTENDEDKEY, KEYEVENTF_EXTENDEDKEY | KEYEVENTF_KEYUP)
        for i, fl in enumerate(flags_seq):
            arr[i].type = INPUT_KEYBOARD
            arr[i].ki.wVk = VK_MEDIA_PLAY_PAUSE
            arr[i].ki.wScan = scan
            arr[i].ki.dwFlags = fl
            arr[i].ki.time = 0
            arr[i].ki.dwExtraInfo = 0
        sent = int(fn(2, ctypes.byref(arr), ctypes.sizeof(INPUT)))
        return sent == 2
    except Exception:
        return False


def send_play_pause_key() -> bool:
    """R29：向系统发送媒体键 播放/暂停（VK_MEDIA_PLAY_PAUSE=0xB3）。

    优先 SendInput（KEYBDINPUT + MapVirtualKey 扫描码 + EXTENDEDKEY/KEYUP）；
    SendInput 不可用/失败/返回值异常时回退旧 keybd_event；失败安全返回 False。
    """
    w = _load_win()
    if not w:
        return False
    user32 = w["user32"]
    if _send_play_pause_sendinput(user32):
        return True
    try:
        user32.keybd_event(VK_MEDIA_PLAY_PAUSE, 0, KEYEVENTF_EXTENDEDKEY, 0)
        user32.keybd_event(VK_MEDIA_PLAY_PAUSE, 0,
                           KEYEVENTF_EXTENDEDKEY | KEYEVENTF_KEYUP, 0)
        return True
    except Exception:
        return False


def _enum_cloudmusic_windows() -> list:
    """R29：枚举网易云音乐顶层窗口（进程 cloudmusic.exe 或标题/类名匹配）。"""
    if os.name != "nt":
        return []
    try:
        from ctypes import wintypes
        user32 = ctypes.windll.user32
        kernel32 = ctypes.windll.kernel32
        EnumProc = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
        user32.EnumWindows.argtypes = [EnumProc, wintypes.LPARAM]
        user32.EnumWindows.restype = wintypes.BOOL
        user32.GetWindowThreadProcessId.argtypes = [wintypes.HWND,
                                                    ctypes.POINTER(wintypes.DWORD)]
        user32.GetWindowThreadProcessId.restype = wintypes.DWORD
        user32.GetWindowTextW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
        user32.GetWindowTextW.restype = ctypes.c_int
        user32.GetClassNameW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
        user32.GetClassNameW.restype = ctypes.c_int
        kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        kernel32.OpenProcess.restype = wintypes.HANDLE
        kernel32.QueryFullProcessImageNameW.argtypes = [
            wintypes.HANDLE, wintypes.DWORD, wintypes.LPWSTR,
            ctypes.POINTER(wintypes.DWORD)]
        kernel32.QueryFullProcessImageNameW.restype = wintypes.BOOL
        kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
        kernel32.CloseHandle.restype = wintypes.BOOL
        found: list = []

        def _cb(hwnd, _lp):  # noqa: ANN001
            try:
                pid = wintypes.DWORD(0)
                user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
                proc = ""
                h = kernel32.OpenProcess(0x1000, False, int(pid.value))
                if h:
                    try:
                        buf = ctypes.create_unicode_buffer(512)
                        sz = wintypes.DWORD(512)
                        if kernel32.QueryFullProcessImageNameW(h, 0, buf, ctypes.byref(sz)):
                            proc = os.path.basename(buf.value).lower()
                    finally:
                        kernel32.CloseHandle(h)
                tb = ctypes.create_unicode_buffer(256)
                cb = ctypes.create_unicode_buffer(128)
                user32.GetWindowTextW(hwnd, tb, 256)
                user32.GetClassNameW(hwnd, cb, 128)
                title_l = tb.value.lower()
                cls_l = cb.value.lower()
                if (proc in ("cloudmusic.exe", "cloudmusicmini.exe")
                        or "cloudmusic" in proc
                        or "网易云音乐" in tb.value
                        or "cloudmusic" in title_l
                        or "orpheus" in cls_l
                        or "cloudmusic" in cls_l):
                    found.append(hwnd)
            except Exception:
                pass
            return True

        user32.EnumWindows(EnumProc(_cb), 0)
        return found
    except Exception:
        return []


def send_play_pause_fallback() -> bool:
    """R29：备选播放/暂停 —— 向网易云音乐当前窗口投递 WM_APPCOMMAND。

    用于媒体键被其它媒体会话抢走/未生效时的确认重试；无窗口/失败安全返回 False。
    """
    try:
        w = _load_win()
        if not w:
            return False
        user32 = w["user32"]
        post = getattr(user32, "PostMessageW", None)
        if not callable(post):
            return False
        hwnds = _enum_cloudmusic_windows()
        if not hwnds:
            return False
        lparam = int(APPCOMMAND_MEDIA_PLAY_PAUSE) << 16
        sent = False
        for hwnd in hwnds[:3]:
            try:
                if post(hwnd, WM_APPCOMMAND, 0, lparam):
                    sent = True
            except Exception:
                pass
        return sent
    except Exception:
        return False


def _key_press(vk: int) -> bool:
    w = _load_win()
    if not w:
        return False
    try:
        w["user32"].keybd_event(vk, 0, 0, 0)
        w["user32"].keybd_event(vk, 0, KEYEVENTF_KEYUP, 0)
        return True
    except Exception:
        return False


class SystemVolume:
    """系统主音量控制（0~1 标量）。

    优先 ctypes COM：MMDeviceEnumerator → GetDefaultAudioEndpoint(eRender, eConsole)
    → IMMDevice::Activate(IAudioEndpointVolume) → SetMasterVolumeLevelScalar(0..1)。
    失败自动降级 keybd_event(VK_VOLUME_UP/DOWN) 步进（由 TouchActionHandler 调用
    step()）。所有方法失败安全，不向调用方抛异常。COM 端点按线程缓存（thread-local）。
    """

    def __init__(self):
        self._tls = threading.local()
        self.last_error = ""
        self.scalar_ok = None           # None=未探测；True/False=标量是否可用

    # -- COM 端点（线程内缓存） --
    def _endpoint(self):
        w = _load_win()
        if not w or not w.get("ole32"):
            self.last_error = "win32 unavailable"
            return None
        tls = self._tls
        ptr = getattr(tls, "ep", None)
        if ptr:
            return ptr
        try:
            if not getattr(tls, "inited", False):
                hr = int(w["ole32"].CoInitializeEx(None, 0))
                # S_OK / S_FALSE 需要配对 CoUninitialize；RPC_E_CHANGED_MODE 仍可用 COM
                tls.inited = hr in (0, 1)
            en = ctypes.c_void_p()
            hr = int(w["ole32"].CoCreateInstance(
                ctypes.byref(w["CLSID_MMDEVICE_ENUM"]), None, 23,
                ctypes.byref(w["IID_IMMDEVICE_ENUM"]), ctypes.byref(en)))
            if hr != 0 or not en.value:
                self.last_error = "CoCreateInstance hr=0x%08X" % (hr & 0xFFFFFFFF)
                return None
            try:
                v = _vtbl(en.value)
                get_def = ctypes.CFUNCTYPE(ctypes.c_long, ctypes.c_void_p, ctypes.c_int,
                                           ctypes.c_int, ctypes.POINTER(ctypes.c_void_p))(v[4])
                dev = ctypes.c_void_p()
                hr = int(get_def(ctypes.c_void_p(en.value), 0, 0, ctypes.byref(dev)))
            finally:
                _release(en.value)
            if hr != 0 or not dev.value:
                self.last_error = "GetDefaultAudioEndpoint hr=0x%08X" % (hr & 0xFFFFFFFF)
                return None
            try:
                vd = _vtbl(dev.value)
                activate = ctypes.CFUNCTYPE(ctypes.c_long, ctypes.c_void_p,
                                            ctypes.POINTER(w["GUID"]), ctypes.c_uint,
                                            ctypes.c_void_p,
                                            ctypes.POINTER(ctypes.c_void_p))(vd[3])
                ep = ctypes.c_void_p()
                hr = int(activate(ctypes.c_void_p(dev.value),
                                  ctypes.byref(w["IID_IAUDIO_ENDPOINT_VOLUME"]), 23, None,
                                  ctypes.byref(ep)))
            finally:
                _release(dev.value)
            if hr != 0 or not ep.value:
                self.last_error = "Activate hr=0x%08X" % (hr & 0xFFFFFFFF)
                return None
            ve = _vtbl(ep.value)
            tls.get_scalar = ctypes.CFUNCTYPE(
                ctypes.c_long, ctypes.c_void_p, ctypes.POINTER(ctypes.c_float))(ve[9])
            tls.set_scalar = ctypes.CFUNCTYPE(
                ctypes.c_long, ctypes.c_void_p, ctypes.c_float, ctypes.c_void_p)(ve[7])
            tls.ep = ep.value
            self.last_error = ""
            return ep.value
        except Exception as exc:
            self.last_error = "%s: %s" % (type(exc).__name__, exc)
            return None

    def get(self):
        """读取系统主音量标量（0..1）；不可用返回 None。"""
        ep = self._endpoint()
        if ep is None:
            self.scalar_ok = False
            return None
        try:
            val = ctypes.c_float()
            hr = int(self._tls.get_scalar(ctypes.c_void_p(ep), ctypes.byref(val)))
            if hr != 0:
                self.last_error = "GetMasterVolumeLevelScalar hr=0x%08X" % (hr & 0xFFFFFFFF)
                self.scalar_ok = False
                return None
            v = float(val.value)
            if v != v:
                self.scalar_ok = False
                return None
            self.scalar_ok = True
            return max(0.0, min(1.0, v))
        except Exception as exc:
            self.last_error = "%s: %s" % (type(exc).__name__, exc)
            self.scalar_ok = False
            return None

    def set(self, value) -> bool:
        """设置系统主音量标量（0..1，自动夹紧）；成功返回 True。"""
        try:
            v = float(value)
        except (TypeError, ValueError):
            return False
        if v != v:
            return False
        v = max(0.0, min(1.0, v))
        ep = self._endpoint()
        if ep is None:
            return False
        try:
            hr = int(self._tls.set_scalar(ctypes.c_void_p(ep), ctypes.c_float(v), None))
            if hr != 0:
                self.last_error = "SetMasterVolumeLevelScalar hr=0x%08X" % (hr & 0xFFFFFFFF)
                return False
            self.scalar_ok = True
            return True
        except Exception as exc:
            self.last_error = "%s: %s" % (type(exc).__name__, exc)
            return False

    def step(self, up: bool) -> bool:
        """键盘步进（标量不可用时的降级方案）：VK_VOLUME_UP / VK_VOLUME_DOWN。"""
        return _key_press(VK_VOLUME_UP if up else VK_VOLUME_DOWN)

    def close(self) -> None:
        tls = self._tls
        ep = getattr(tls, "ep", None)
        if ep:
            _release(int(ep))
            tls.ep = None
        tls.get_scalar = None
        tls.set_scalar = None
        if getattr(tls, "inited", False):
            try:
                w = _load_win()
                if w and w.get("ole32"):
                    w["ole32"].CoUninitialize()
            except Exception:
                pass
            tls.inited = False


# ───────────────────────────── 动作执行（runner 消费） ──────────────────────

class TouchActionHandler:
    """消费 GestureEngine 动作：切歌（媒体键）/ 系统音量（标量）/ seek（orpheus）/ 视觉反馈。

    R12：seek 手势 begin/move 只更新视觉反馈（实时跟手）；end（松手）才调用
    seek_ctrl.seek_ratio(ratio) 精确跳转。失败安全：控制器缺失/异常/无时长 → 仍保留
    视觉反馈，记录 seeks/seek_log，不向主循环抛异常。
    """

    PLAY_PAUSE_DEBOUNCE_S = 0.30      # R29：同一 handler 300ms 防抖
    PLAY_PAUSE_CONFIRM_TIMEOUT = 1.10  # R29：发送后效果确认窗口（~1.0~1.2s）
    PLAY_PAUSE_CONFIRM_POLL = 0.06    # R29：确认轮询步长

    def __init__(self, volume=None, media_fn=None, feedback=None, seek_ctrl=None,
                 seek_enabled: bool = True, toggle_fn=None, state_fn=None,
                 fallback_fn=None, confirm_timeout: float | None = None,
                 confirm_poll: float | None = None,
                 debounce_s: float | None = None):
        self.volume = volume if volume is not None else SystemVolume()
        self.media_fn = media_fn if media_fn is not None else send_media_key
        self.feedback = feedback if feedback is not None else TouchFeedback()
        self.seek_ctrl = seek_ctrl
        self.seek_enabled = bool(seek_enabled)   # R13：歌词滚动开关（touch_seek）
        # R20：歌词区双击 → 播放/暂停（toggle_fn 可在测试注入，默认 VK_MEDIA_PLAY_PAUSE）
        self._custom_toggle = toggle_fn is not None
        self.toggle_fn = toggle_fn if toggle_fn is not None else send_play_pause_key
        # R29：确认失败重试的备选（默认仅在未注入自定义 toggle_fn 时启用真实 WM_APPCOMMAND，
        # 避免测试/注入场景误操作本机网易云）
        if fallback_fn is not None:
            self.fallback_fn = fallback_fn
        elif self._custom_toggle:
            self.fallback_fn = None
        else:
            self.fallback_fn = send_play_pause_fallback
        self.state_fn = state_fn
        self.confirm_timeout = (self.PLAY_PAUSE_CONFIRM_TIMEOUT
                                if confirm_timeout is None else max(0.0, float(confirm_timeout)))
        self.confirm_poll = (self.PLAY_PAUSE_CONFIRM_POLL
                             if confirm_poll is None else max(0.005, float(confirm_poll)))
        self.debounce_s = (self.PLAY_PAUSE_DEBOUNCE_S
                           if debounce_s is None else max(0.0, float(debounce_s)))
        self._last_toggle_at: "float | None" = None
        self._pp_lock = threading.RLock()
        self._confirm_threads: list[threading.Thread] = []
        self.ignored_toggles = 0
        self.play_pauses = 0
        self.play_pause_log: list[dict] = []
        self.tracks = 0
        self.volume_events = 0
        self.track_log: list[dict] = []
        self.seeks = 0
        self.seek_log: list[dict] = []
        self.scrolls = 0
        self.scroll_skips = 0
        self.last_scroll_skip: str = ""
        self.last_error = ""
        self._vol_on = False
        self._vol_scalar = False
        self._vol_target = 0.0
        self._kbd_acc = 0.0
        # R12 legacy（ratio seek 动作，R13 手势不再产生，保留兼容）
        self._seek_drag = False
        self._seek_base = 0.0
        self._seek_dur = 0.0
        # R13 歌词滚动
        self._scroll_drag = False
        self._scroll_base = 0
        self._scroll_n = 0
        self._lines: list[float] = []
        self._progress = {"pos": 0.0, "dur": 0.0, "track": {}}
        self.seek_override: dict | None = None    # 松手成功后供 runner 校正歌词进度
        self.on_event = None                      # 可选日志回调（runner 传 on_log）

    def _err(self, exc) -> None:
        self.last_error = "%s: %s" % (type(exc).__name__, exc)

    def _emit(self, msg: str) -> None:
        fn = self.on_event
        if callable(fn):
            try:
                fn(msg)
            except Exception:
                pass

    def _playing_now(self):
        """R29：取当前真实播放状态（bool）；未知返回 None。"""
        fn = self.state_fn
        if callable(fn):
            try:
                v = fn()
                if v is None:
                    return None
                return bool(v)
            except Exception:
                return None
        v = self._progress.get("playing")
        if v is None:
            return None
        return bool(v)

    def _finish_toggle(self, entry: dict, confirmed: bool, attempts: int,
                       reason: str, second_ok: bool = False) -> None:
        with self._pp_lock:
            try:
                entry["ok"] = bool(entry.get("ok") or second_ok)
            except Exception:
                pass
            entry["confirmed"] = bool(confirmed)
            entry["attempts"] = int(attempts)
            entry["reason"] = str(reason)
            entry["done"] = True
        if not confirmed:
            try:
                self.last_error = ("play_pause_unconfirmed attempts=%d reason=%s"
                                   % (int(attempts), reason))
            except Exception:
                pass

    def _confirm_toggle(self, entry: dict, before: bool, first_ok: bool) -> None:
        """R29：后台确认媒体键效果；未切换则重试一次（最多 2 次尝试）。

        第 2 次优先用备选 fallback_fn（默认向网易云窗口投递 WM_APPCOMMAND），
        没有备选时重试原 toggle_fn；始终只记录真实状态，不乐观改 UI。
        """
        try:
            def _changed(timeout: float) -> bool:
                end = time.monotonic() + max(0.0, float(timeout))
                while True:
                    cur = self._playing_now()
                    if cur is not None and bool(cur) != bool(before):
                        return True
                    if time.monotonic() >= end:
                        return False
                    time.sleep(self.confirm_poll)

            if _changed(self.confirm_timeout):
                self._finish_toggle(entry, True, 1, "state_changed")
                return

            used_fb = False
            second_ok = False
            second_err = ""
            if callable(self.fallback_fn):
                used_fb = True
                try:
                    second_ok = bool(self.fallback_fn())
                except Exception as exc:
                    self._err(exc)
                    second_err = self.last_error
            else:
                try:
                    second_ok = bool(self.toggle_fn())
                except Exception as exc:
                    self._err(exc)
                    second_err = self.last_error
            entry["attempts"] = 2
            entry["fallback_used"] = used_fb
            if second_err:
                entry["error"] = second_err

            if _changed(self.confirm_timeout):
                self._finish_toggle(
                    entry, True, 2,
                    "fallback_confirmed" if used_fb else "retry_confirmed",
                    second_ok=second_ok)
                return
            if used_fb and not second_ok:
                reason = "fallback_failed"
            elif not (bool(first_ok) or second_ok):
                reason = "send_failed"
            else:
                reason = "not_switched"
            self._finish_toggle(entry, False, 2, reason, second_ok=second_ok)
        except Exception as exc:
            self._err(exc)
            self._finish_toggle(entry, False, int(entry.get("attempts") or 1),
                                "confirm_error")

    def _media_toggle(self, now: float) -> None:
        """R29：媒体键播放/暂停（防抖 + 效果确认/重试，失败安全）。"""
        with self._pp_lock:
            if (self._last_toggle_at is not None
                    and 0.0 <= (float(now) - float(self._last_toggle_at)) < self.debounce_s):
                self.ignored_toggles += 1
                entry = {"ok": False, "t": now, "ignored": True, "confirmed": False,
                         "attempts": 0, "reason": "debounce", "done": True}
                self.play_pause_log.append(entry)
                if len(self.play_pause_log) > 32:
                    self.play_pause_log = self.play_pause_log[-32:]
                return
            self._last_toggle_at = float(now)

        before = self._playing_now()
        ok = False
        first_err = ""
        try:
            ok = bool(self.toggle_fn())
        except Exception as exc:
            self._err(exc)
            first_err = self.last_error
        self.play_pauses += 1
        entry = {"ok": ok, "t": now, "attempts": 1, "confirmed": False,
                 "reason": "", "done": False}
        if before is not None:
            entry["before_playing"] = bool(before)
        if first_err:
            entry["error"] = first_err
        self.play_pause_log.append(entry)
        if len(self.play_pause_log) > 32:
            self.play_pause_log = self.play_pause_log[-32:]

        if before is None:
            # 无真实播放状态来源：只记录发送结果，不盲重试、不乐观改状态
            entry["confirmed"] = False
            entry["reason"] = "no_state" if ok else "send_failed"
            entry["done"] = True
            if not ok:
                self.last_error = first_err or "play_pause_send_failed"
            return

        try:
            th = threading.Thread(target=self._confirm_toggle,
                                  args=(entry, bool(before), ok),
                                  name="vkm03-media-confirm", daemon=True)
            self._confirm_threads = [x for x in self._confirm_threads if x.is_alive()]
            if len(self._confirm_threads) > 3:
                self._confirm_threads = self._confirm_threads[-3:]
            self._confirm_threads.append(th)
            th.start()
        except Exception as exc:
            self._err(exc)
            entry["confirmed"] = False
            entry["reason"] = "confirm_thread_failed"
            entry["done"] = True

    def wait_play_pause_confirm(self, timeout: float = 3.0) -> None:
        """等待后台媒体键确认线程结束（测试/收尾用）。"""
        end = time.monotonic() + max(0.0, float(timeout))
        for th in list(self._confirm_threads):
            try:
                left = max(0.0, end - time.monotonic())
                th.join(left)
            except Exception:
                pass

    @staticmethod
    def _track_key(track) -> tuple:
        if not isinstance(track, dict):
            return ("", "")
        return (str(track.get("title") or "").strip().lower(),
                str(track.get("artist") or "").strip().lower())

    def update_progress(self, pos, dur, track=None, now: float | None = None,
                        lines=None, playing: bool | None = None) -> None:
        """每帧由 runner 喂入歌词 state 的进度/时长/曲目/歌词行（R13 增 lines；
        R29 增 playing 供媒体键效果确认；不传时保留上次已知 playing）。"""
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
        tr = dict(track) if isinstance(track, dict) else {}
        prog = {"pos": max(0.0, p), "dur": d, "track": tr}
        if playing is not None:
            prog["playing"] = bool(playing)
        elif "playing" in self._progress:
            prog["playing"] = self._progress.get("playing")
        self._progress = prog
        if lines is not None:
            ts: list[float] = []
            if isinstance(lines, (list, tuple)):
                for ln in lines:
                    if not isinstance(ln, dict):
                        continue
                    try:
                        v = float(ln.get("t", 0.0))
                    except (TypeError, ValueError):
                        v = None
                    if v is None or v != v or not math.isfinite(v) or v < 0:
                        v = 0.0
                    ts.append(v)
            self._lines = ts
        if self.seek_ctrl is not None:
            try:
                self.seek_ctrl.set_state(self._progress["pos"], d, tr)
            except Exception as exc:
                self._err(exc)
        ov = self.seek_override
        if ov is not None and self._track_key(tr) != ov.get("track_key"):
            self.seek_override = None

    def override_pos(self, now: float, playing: bool = True) -> float | None:
        """seek 成功后的进度锚点（秒）。

        R35b：有 elog 真实进度时不再按松手时刻外推（网易云实际跳转要 ~1~1.5s 才生效，
        外推会让显示领先真实进度 ~1.5s，每个换行点都提前一句 → 歌词错位一句）：
          · 松手后到 elog 确认落到目标句之前：冻结在目标句（立刻反馈，不领先）；
          · elog 已消费 seek 事件（pending_seek 清空）且进度 ≈ 目标句：交还真实进度；
          · 超过 4s 仍未到位（投递失败等）：放弃锚点回真实进度。
        无 elog 源（旧语义 / 测试桩）：目标秒 + 松手后经过时间（暂停冻结）。
        """
        ov = self.seek_override
        if not ov:
            return None
        t_rel = float(ov.get("t", 0.0))
        if now - t_rel > 30.0:
            self.seek_override = None
            return None
        target = float(ov["pos"])
        src = None
        cur_pos = None
        pend = None
        ctrl = self.seek_ctrl
        if ctrl is not None:
            try:
                cur = ctrl.current(now)
                if isinstance(cur, dict):
                    src = cur.get("source")
                    cur_pos = float(cur.get("pos") or 0.0)
                elog = getattr(ctrl, "elog", None)
                pend = getattr(elog, "pending_seek", None) if elog is not None else None
            except Exception as exc:
                self._err(exc)
        if src == "elog":
            if pend is None and cur_pos is not None \
                    and (target - 0.05) <= cur_pos <= (target + 4.0):
                self.seek_override = None
                return None
            if now - t_rel > 4.0:
                self.seek_override = None
                return None
            return target
        elapsed = max(0.0, now - t_rel) if playing else 0.0
        return target + elapsed

    def _read_vol(self):
        try:
            v = self.volume.get()
        except Exception as exc:
            self._err(exc)
            return None
        if v is None:
            return None
        try:
            v = float(v)
        except (TypeError, ValueError):
            return None
        if v != v:
            return None
        return max(0.0, min(1.0, v))

    def _volume_begin(self, now: float) -> None:
        self._vol_on = True
        self._kbd_acc = 0.0
        cur = self._read_vol()
        if cur is not None:
            self._vol_scalar = True
            self._vol_target = cur
        else:
            self._vol_scalar = False           # 标量不可用 → 键盘步进降级
            self._vol_target = 0.5
        self.feedback.volume(self._vol_target, now, active=True)

    # -- R12 seek --
    def _seek_progress(self, now: float):
        if self.seek_ctrl is not None:
            try:
                cur = self.seek_ctrl.current(now)
            except Exception as exc:
                self._err(exc)
                cur = None
            if isinstance(cur, dict):
                try:
                    d = float(cur.get("dur") or 0.0)
                    p = float(cur.get("pos") or 0.0)
                except (TypeError, ValueError):
                    d, p = 0.0, 0.0
                if d == d and d > 0:
                    return max(0.0, p if p == p else 0.0), d
        p = self._progress
        return float(p.get("pos") or 0.0), float(p.get("dur") or 0.0)

    def _seek_begin(self, now: float) -> None:
        self._seek_drag = True
        pos, dur = self._seek_progress(now)
        self._seek_dur = dur if (dur == dur and dur > 0) else 0.0
        self._seek_base = (max(0.0, min(1.0, pos / dur))
                           if self._seek_dur > 0 else 0.0)

    def _seek_show(self, ratio: float, now: float, dragging: bool) -> None:
        r = max(0.0, min(1.0, float(ratio)))
        dur = self._seek_dur
        if dur > 0:
            t_sec = r * dur
            total = dur
        else:
            t_sec = None
            total = None
        try:
            self.feedback.seek(r, t_sec, total, now, dragging=dragging)
        except Exception as exc:
            self._err(exc)

    def _seek_apply(self, act: dict, now: float) -> None:
        phase = act.get("phase")
        try:
            delta = float(act.get("delta_ratio") or 0.0)
        except (TypeError, ValueError):
            delta = 0.0
        if delta != delta or not math.isfinite(delta):
            delta = 0.0
        delta = max(-1.0, min(1.0, delta))
        if delta != delta:
            delta = 0.0
        if phase == "begin":
            self._seek_begin(now)
            self._seek_show(max(0.0, min(1.0, self._seek_base + delta)), now, True)
            return
        if phase == "move":
            if not self._seek_drag:
                self._seek_begin(now)
            self._seek_show(max(0.0, min(1.0, self._seek_base + delta)), now, True)
            return
        if phase == "end":
            if not self._seek_drag:
                self._seek_begin(now)
            ratio = max(0.0, min(1.0, self._seek_base + delta))
            dur = self._seek_dur
            res = None
            if not self.seek_enabled:
                res = {"ok": False, "seconds": 0.0, "reason": "disabled", "error": "disabled"}
            elif dur <= 0:
                res = {"ok": False, "seconds": 0.0, "reason": "no_duration",
                       "error": "no_duration"}
            elif self.seek_ctrl is None:
                res = {"ok": False, "seconds": 0.0, "reason": "no_controller",
                       "error": "no_controller"}
            else:
                try:
                    res = self.seek_ctrl.seek_ratio(ratio, now)
                except Exception as exc:
                    self._err(exc)
                    res = None
                if not isinstance(res, dict):
                    res = {"ok": False, "seconds": 0.0, "reason": "exception",
                           "error": self.last_error or "bad_result"}
            ok = bool(res.get("ok"))
            try:
                sec = float(res.get("seconds") or 0.0)
            except (TypeError, ValueError):
                sec = 0.0
            if sec != sec or not math.isfinite(sec):
                sec = 0.0
            if sec <= 0.0 and dur > 0:
                sec = round(max(0.0, min(max(0.0, dur - 0.5), ratio * dur)), 3)
            entry = {"ratio": round(ratio, 4), "seconds": round(sec, 2), "ok": ok,
                     "reason": str(res.get("reason") or ""),
                     "error": str(res.get("error") or ""), "t": round(float(now), 3)}
            self.seeks += 1
            self.seek_log.append(entry)
            if len(self.seek_log) > 16:
                self.seek_log = self.seek_log[-16:]
            if ok and dur > 0:
                self.seek_override = {"pos": sec, "t": float(now),
                                      "track_key": self._track_key(self._progress.get("track"))}
            self._seek_show(ratio, now, False)
            self._seek_drag = False
            return

    # -- R13：歌词滚动（滚动列表随动 → 松手按目标行时间戳精确 seek） --
    def _line_time(self, idx):
        """目标行时间戳（秒）；越界/无歌词返回 None。"""
        try:
            i = int(idx)
        except (TypeError, ValueError):
            return None
        if i < 0 or i >= len(self._lines):
            return None
        return float(self._lines[i])

    def _scroll_show(self, idx: int, base: int, delta_lines: float, now: float,
                     dragging: bool) -> None:
        t_line = self._line_time(idx)
        _pos, dur = self._seek_progress(now)
        d = dur if (dur == dur and dur > 0) else None
        sp = (float(base) + float(delta_lines)) if dragging else None
        try:
            self.feedback.scroll(idx, t_line, d, scroll_pos=sp, now=now, dragging=dragging)
        except Exception as exc:
            self._err(exc)

    def _scroll_apply(self, act: dict, now: float) -> None:
        phase = act.get("phase")
        try:
            delta = float(act.get("delta_lines") or 0.0)
        except (TypeError, ValueError):
            delta = 0.0
        if delta != delta or not math.isfinite(delta):
            delta = 0.0
        try:
            n = int(act.get("n_lines") or 0)
        except (TypeError, ValueError):
            n = 0
        n = max(0, n)
        if n <= 0:
            n = len(self._lines)
        try:
            base = int(act.get("base_index") or 0)
        except (TypeError, ValueError):
            base = 0
        if base != base:
            base = 0
        base = max(0, base)
        if n > 0:
            idx = max(0, min(n - 1, int(math.floor(base + delta + 0.5))))
        else:
            idx = 0
        if phase in ("begin", "move"):
            if phase == "begin" or not self._scroll_drag:
                self._scroll_drag = True
                self._scroll_base = base
                self._scroll_n = n
            else:
                # 拖动中：起点行/总行数以手势开始为准（防后续脏动作带错 base_index）
                base = self._scroll_base
                n = self._scroll_n if self._scroll_n > 0 else n
            if n > 0:
                idx = max(0, min(n - 1, int(math.floor(base + delta + 0.5))))
            else:
                idx = 0
            self._scroll_show(idx, base, delta, now, True)
            return
        if phase == "end":
            if not self._scroll_drag:
                self._scroll_drag = True
                self._scroll_base = base
                self._scroll_n = n
            else:
                base = self._scroll_base
                n = self._scroll_n if self._scroll_n > 0 else n
            if n > 0:
                idx = max(0, min(n - 1, int(math.floor(base + delta + 0.5))))
            else:
                idx = 0
            self.scrolls += 1
            # R29：松手目标行仍是当前行（同一句且 |delta|<0.5）→ 不发起 seek、
            # 不写 seek_override，只结束拖动并清理反馈，避免微小抖动把进度拉回句首。
            if idx == base and abs(delta) < 0.5:
                self.scroll_skips += 1
                self.last_scroll_skip = "same_line"
                self._emit("[touch] 歌词滚动松手跳过：same_line idx=%d base=%d delta=%.2f"
                           % (int(idx), int(base), float(delta)))
                self._scroll_show(idx, base, delta, now, False)
                self._scroll_drag = False
                return
            self.last_scroll_skip = ""
            t_line = self._line_time(idx)
            _pos, dur = self._seek_progress(now)
            dur_ok = dur == dur and dur > 0
            res = None
            if t_line is None:
                res = {"ok": False, "seconds": 0.0, "reason": "no_line", "error": "no_line"}
            elif not self.seek_enabled:
                res = {"ok": False, "seconds": t_line, "reason": "disabled", "error": "disabled"}
            elif self.seek_ctrl is None:
                res = {"ok": False, "seconds": t_line, "reason": "no_controller",
                       "error": "no_controller"}
            else:
                fn = getattr(self.seek_ctrl, "seek_to_seconds", None)
                try:
                    if callable(fn):
                        res = fn(t_line, now)
                    elif dur_ok:
                        res = self.seek_ctrl.seek_ratio(max(0.0, min(1.0, t_line / dur)), now)
                    else:
                        res = {"ok": False, "seconds": t_line, "reason": "no_duration",
                               "error": "no_duration"}
                except Exception as exc:
                    self._err(exc)
                    res = None
                if not isinstance(res, dict):
                    res = {"ok": False, "seconds": t_line, "reason": "exception",
                           "error": self.last_error or "bad_result"}
            ok = bool(res.get("ok"))
            entry = {"line_index": int(idx),
                     "ratio": round((t_line / dur) if (dur_ok and t_line is not None) else 0.0, 4),
                     "seconds": round(float(t_line), 2) if t_line is not None else 0.0,
                     "ok": ok, "reason": str(res.get("reason") or ""),
                     "error": str(res.get("error") or ""), "t": round(float(now), 3)}
            self.seeks += 1
            self.seek_log.append(entry)
            if len(self.seek_log) > 16:
                self.seek_log = self.seek_log[-16:]
            self._emit("[touch] 歌词滚动松手：idx=%d base=%d delta=%.2f target=%.3fs "
                       "ok=%s reason=%s error=%s"
                       % (int(idx), int(base), float(delta),
                          float(t_line) if t_line is not None else -1.0,
                          ok, entry.get("reason") or "-", (entry.get("error") or "-")[:120]))
            if ok:
                try:
                    g = res.get("guard") if isinstance(res.get("guard"), dict) else {}
                    self._emit("[touch] seek 投递：method=%s rc_url=%s rc_exe=%s pids=%s "
                               "guard=%s/%s/%s"
                               % (res.get("method") or "-", res.get("rc_url"),
                                  res.get("rc_exe"), res.get("pids"),
                                  g.get("armed"), g.get("ghosted"), g.get("shadows_muted")))
                except Exception:
                    pass
            if ok and t_line is not None:
                self.seek_override = {"pos": max(0.0, float(t_line)), "t": float(now),
                                      "track_key": self._track_key(self._progress.get("track"))}
            self._scroll_show(idx, base, delta, now, False)
            self._scroll_drag = False
            return

    def apply(self, actions, now: float | None = None) -> None:
        now = time.monotonic() if now is None else float(now)
        for act in actions or []:
            if not isinstance(act, dict):
                continue
            kind = act.get("type")
            if kind == "track":
                d = 1      # R13：只保留下一曲（圆盘任意处轻点 → dir=+1）
                ok = False
                try:
                    ok = bool(self.media_fn(d))
                except Exception as exc:
                    self._err(exc)
                self.tracks += 1
                self.track_log.append({"dir": d, "ok": ok, "t": now})
                if len(self.track_log) > 32:
                    self.track_log = self.track_log[-32:]
                try:
                    self.feedback.tap(None, now)
                except Exception as exc:
                    self._err(exc)
            elif kind == "media_toggle":
                # R20：歌词区双击 → 播放/暂停；不切歌（不调 media_fn）、不转圆盘（不调 feedback.tap）
                # R29：防抖 + 发送后按真实播放状态确认/重试（见 _media_toggle）
                self._media_toggle(now)
            elif kind == "volume":
                phase = act.get("phase")
                try:
                    delta = float(act.get("delta") or 0.0)
                except (TypeError, ValueError):
                    delta = 0.0
                if delta != delta or not math.isfinite(delta):
                    delta = 0.0
                if phase == "begin":
                    self._volume_begin(now)
                elif phase == "move":
                    if not self._vol_on:
                        self._volume_begin(now)
                    if self._vol_scalar:
                        self._vol_target = max(0.0, min(1.0, self._vol_target + delta))
                        ok = False
                        try:
                            ok = bool(self.volume.set(self._vol_target))
                        except Exception as exc:
                            self._err(exc)
                        if not ok:
                            # 标量写失败 → 本手势余下部分降级键盘步进
                            self._vol_scalar = False
                            self._kbd_acc = delta
                        self.feedback.volume(self._vol_target, now, active=True)
                    else:
                        self._vol_target = max(0.0, min(1.0, self._vol_target + delta))
                        self._kbd_acc += delta
                        guard = 0
                        while abs(self._kbd_acc) >= KBD_STEP and guard < 60:
                            guard += 1
                            up = self._kbd_acc > 0
                            self._kbd_acc -= KBD_STEP if up else -KBD_STEP
                            try:
                                self.volume.step(up)
                            except Exception as exc:
                                self._err(exc)
                        self.feedback.volume(self._vol_target, now, active=True)
                    self.volume_events += 1
                elif phase == "end":
                    if self._vol_on:
                        self._vol_on = False
                        self.feedback.volume(self._vol_target, now, active=False)
            elif kind == "seek":
                # R12 legacy：ratio 型进度拖动（R13 手势不再产生；保留给旧调用/测试）
                try:
                    self._seek_apply(act, now)
                except Exception as exc:
                    self._err(exc)
                    self._seek_drag = False
            elif kind == "lyrics_scroll":
                try:
                    self._scroll_apply(act, now)
                except Exception as exc:
                    self._err(exc)
                    self._scroll_drag = False

    def last_seek_summary(self) -> str:
        if not self.seek_log:
            return "-"
        e = self.seek_log[-1]
        return "r=%.3fs=%.1f%s" % (float(e.get("ratio") or 0.0),
                                   float(e.get("seconds") or 0.0),
                                   "ok" if e.get("ok") else ("!" + str(e.get("reason") or "fail")))

    def close(self) -> None:
        try:
            c = getattr(self.volume, "close", None)
            if callable(c):
                c()
        except Exception:
            pass
        try:
            sc = self.seek_ctrl
            c = getattr(sc, "close", None)
            if callable(c):
                c()
        except Exception:
            pass


# ───────────────────────────── 触摸监控（后台线程） ──────────────────────────

class TouchMonitor:
    """后台 daemon 线程读触摸 HID → 事件流 → 手势 → 动作队列。

    - start()/stop()：stop 通过 Win32 事件打断阻塞读（≤400ms 线程退出），join 后关句柄；
    - poll_actions()：主循环每帧取走全部动作（非阻塞，不抛异常）；
    - snapshot()：状态/计数快照（connected/error/events/stats/几何）；
    - process_report(bytes, now)：线程与测试共用的一条 report 注入入口
      （verify_r11 用 mock report 直接驱动，不依赖真机硬件）；
    - reader 可注入（需提供 open()/read()/close()，可选 request_stop()/clear_stop()），
      测试用 FakeReader 驱动整条异步链路。
    """

    def __init__(self, vid: int = TOUCH_VID, pid: int = TOUCH_PID, rotate: str = "cw",
                 edge_px: float = EDGE_WIDTH_DEFAULT, reader=None,
                 phys_w: float = PHYS_W, phys_h: float = PHYS_H,
                 retry_s: float = 1.5, clock=None, seek_enabled: bool = True,
                 allow_vertical: bool = True):
        self.vid = int(vid)
        self.pid = int(pid)
        self.rotate = "ccw" if str(rotate).strip().lower() == "ccw" else "cw"
        self.edge_px = float(edge_px)
        self.phys_w = float(phys_w)
        self.phys_h = float(phys_h)
        self.retry_s = float(retry_s)
        self.clock = clock or time.monotonic
        self.seek_enabled = bool(seek_enabled)   # R13：歌词区滚动开关（touch_seek）
        self.allow_vertical = bool(allow_vertical)   # R18：非歌词模式只识别横滑切模式
        self.disc = physical_disc_geom(LOGICAL_W, LOGICAL_H, self.rotate)
        self.engine = GestureEngine(disc=self.disc, edge_w=self.edge_px,
                                    vol_travel=VOL_FULL_TRAVEL, seek=self.seek_enabled,
                                    lines_travel=LINES_TRAVEL, rotate=self.rotate,
                                    lw=LOGICAL_W, lh=LOGICAL_H,
                                    allow_vertical=self.allow_vertical)
        self.stream = TouchStream(self.phys_w, self.phys_h)
        self._reader = reader if reader is not None else HidTouchReader(self.vid, self.pid)
        self._injected = reader is not None
        self._actions: collections.deque = collections.deque(maxlen=64)
        self._lock = threading.Lock()
        self._thread: threading.Thread | None = None
        self._stop = threading.Event()
        self._state = {
            "available": False, "connected": False, "error": "", "path": "",
            "reads": 0, "events": 0, "actions": 0, "opens": 0,
            "last": None, "last_action": None,
        }
        self.stats = {"seeks": 0}

    def configure(self, allow_vertical=None, seek_enabled=None,
                  edge_px=None, rotate=None) -> None:
        """R24：热更新触摸语义（allow_vertical/seek_enabled/edge/rotate），不重建线程。"""
        with self._lock:
            if allow_vertical is not None:
                self.allow_vertical = bool(allow_vertical)
            if seek_enabled is not None:
                self.seek_enabled = bool(seek_enabled)
            if edge_px is not None:
                self.edge_px = float(edge_px)
            if rotate is not None:
                self.rotate = "ccw" if str(rotate).strip().lower() == "ccw" else "cw"
                self.disc = physical_disc_geom(LOGICAL_W, LOGICAL_H, self.rotate)
            try:
                self.engine.configure(allow_vertical=self.allow_vertical,
                                      seek_enabled=self.seek_enabled,
                                      edge_px=self.edge_px, rotate=self.rotate)
            except Exception:
                pass

    def set_seek_base(self, ratio) -> None:
        """R12 兼容空实现（R13 歌词滚动不再需要进度比例起点）。"""
        try:
            self.engine.set_seek_base(ratio)
        except Exception:
            pass

    def set_lyrics_info(self, index, n_lines) -> None:
        """R13：每帧喂入当前播放行索引与歌词行数（滚动起点与夹紧边界）。"""
        try:
            self.engine.set_lyrics_info(index, n_lines)
        except Exception:
            pass

    # -- 生命周期 --
    def start(self) -> bool:
        if self._thread is not None and self._thread.is_alive():
            return True
        self._stop.clear()
        try:
            clr = getattr(self._reader, "clear_stop", None)
            if callable(clr):
                clr()
        except Exception:
            pass
        self._thread = threading.Thread(target=self._run, name="vkm03-touch", daemon=True)
        self._thread.start()
        return True

    def stop(self, timeout: float = 2.0) -> None:
        """停止后台线程（R23b：先 close 打断阻塞读再 join，join 后再 close 一次保险）。

        只改停止顺序，不改任何手势/读取逻辑；重复调用/任意时刻调用均异常安全。
        """
        self._stop.set()
        try:
            rq = getattr(self._reader, "request_stop", None)
            if callable(rq):
                rq()
        except Exception:
            pass
        # R23b：先关闭 reader 打断阻塞在 HID ReadFile 上的读取线程（close 幂等）；
        # 若等 request_stop 生效后再 join，阻塞读可能拖满 timeout（2.0s）。
        try:
            self._reader.close()
        except Exception:
            pass
        th = self._thread
        if th is not None and th is not threading.current_thread():
            try:
                th.join(timeout)
            except Exception:
                pass
        self._thread = None
        # join 后再 close 一次（幂等兜底，避免线程退出路径与 stop 竞争时句柄残留）
        try:
            self._reader.close()
        except Exception:
            pass
        with self._lock:
            self._state["connected"] = False

    def poll_actions(self) -> list[dict]:
        out: list[dict] = []
        with self._lock:
            while self._actions:
                out.append(self._actions.popleft())
        return out

    def has_pending_actions(self) -> bool:
        """R28：是否有待消费动作（不消费队列；idle 等待唤醒用）。"""
        with self._lock:
            return bool(self._actions)

    def snapshot(self) -> dict:
        with self._lock:
            st = dict(self._state)
            stats = dict(self.stats)
            stats.update(self.engine.stats)
        st["stats"] = stats
        st["rotate"] = self.rotate
        st["edge_px"] = self.edge_px
        st["disc"] = {"cx": round(self.disc["cx"], 2), "cy": round(self.disc["cy"], 2),
                      "r": round(self.disc["r"], 2)}
        st["seek_enabled"] = self.seek_enabled
        st["allow_vertical"] = self.allow_vertical
        zx = float(self.engine.zone_x)
        ex = float(self.engine.edge_x)
        st["regions"] = {"disc": [0.0, zx], "lyrics": [zx, ex], "edge": [ex, float(self.engine.lw)]}
        st["lines_n"] = int(self.engine._lines_n)
        return st

    # -- 注入 / 处理 --
    def process_report(self, data, now: float | None = None) -> list[dict]:
        """注入一条 report：解析 → 事件流 → 手势 → 动作入队。返回本次动作列表。"""
        if now is None:
            now = self.clock()
        try:
            ev = self.stream.feed(data, now)
            if ev is None:
                return []
            with self._lock:
                # R24：engine.feed 与 configure 共用锁，保证模式切换瞬间语义一致
                actions = self.engine.feed(ev)
                self.stats.update(self.engine.stats)   # 同步手势计数到监视器 stats
                self._state["events"] = int(self._state["events"]) + 1
                self._state["last"] = {"x": ev["x"], "y": ev["y"], "phase": ev["phase"],
                                       "t": round(float(now), 3)}
                for a in actions:
                    self._actions.append(a)
                if actions:
                    self._state["actions"] = int(self._state["actions"]) + len(actions)
                    self._state["last_action"] = dict(actions[-1])
                    for a in actions:
                        if a.get("type") == "lyrics_scroll" and a.get("phase") == "end":
                            self.stats["seeks"] = int(self.stats.get("seeks", 0)) + 1
            return actions
        except Exception as exc:
            with self._lock:
                self._state["error"] = "%s: %s" % (type(exc).__name__, exc)
            return []

    # -- 后台线程 --
    def _set_state(self, **kw) -> None:
        with self._lock:
            self._state.update(kw)

    def _mark_disconnected(self, err: str) -> None:
        with self._lock:
            self._state["connected"] = False
            self._state["available"] = False
            self._state["error"] = str(err or "")

    def _run(self) -> None:
        try:
            while not self._stop.is_set():
                try:
                    if not self._state.get("connected"):
                        if not self._reader.open():
                            err = getattr(self._reader, "last_error", "") or "open failed"
                            self._set_state(available=False, connected=False, error=str(err))
                            self._stop.wait(self.retry_s)
                            continue
                        path = str(getattr(self._reader, "path", "") or "")
                        with self._lock:
                            self._state.update(available=True, connected=True, error="",
                                               path=path,
                                               opens=int(self._state["opens"]) + 1)
                    data = self._reader.read()
                    if self._stop.is_set():
                        break
                    if data is None:
                        err = getattr(self._reader, "last_error", "") or "disconnected"
                        self._mark_disconnected(err)
                        try:
                            self._reader.close()
                        except Exception:
                            pass
                        self._stop.wait(min(0.5, self.retry_s))
                        continue
                    if len(data) == 0:
                        continue
                    with self._lock:
                        self._state["reads"] = int(self._state["reads"]) + 1
                    self.process_report(data, now=self.clock())
                except Exception as exc:
                    self._mark_disconnected("%s: %s" % (type(exc).__name__, exc))
                    try:
                        self._reader.close()
                    except Exception:
                        pass
                    self._stop.wait(self.retry_s)
        finally:
            try:
                self._reader.close()
            except Exception:
                pass
            with self._lock:
                self._state["connected"] = False
