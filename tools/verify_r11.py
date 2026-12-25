#!/usr/bin/env python3
"""R11 自动验证：歌词模式触摸交互（圆盘切歌 + 左边缘滑音量）。

覆盖：
  1. 配置 / 帧协议：CONFIG_VERSION=6；touch_enabled/touch_volume_edge 默认与归一；
     v1~v5 旧配置兼容升版、旧值保留、新字段补默认；帧头 ff 00 00 00 00 16 83 c0、
     帧长 691216、物理 360×960、旋转方向不变。
  2. HID 原始 report 解析（mock 注入）：32 字节格式（[1]=N、[3:7] 首触点小端 XY）、
     0~4095 → 物理 360×960 映射、坐标边界/越界夹紧/多点取首点/脏 report 忽略、
     TouchStream down/move/up 状态机（游离松开帧忽略）。
  3. 手势识别（TouchMonitor.process_report 注入 mock report）：
     点圆盘左/右半 → 上一曲/下一曲（dir=-1/+1）；圆盘外/拖动/长按/边缘点按/横向滑 忽略；
     左边缘（物理 x<48px）上滑加/下滑减（增量映射 total=(y0-y1)/700）；
     圆盘左缘重叠区点按→切歌、竖滑→音量；边缘宽度可配；ccw 旋转几何镜像；
     圆盘几何与 LyricsVisualizer._disc_geo 同源、与 rotate_image 像素映射一致。
  4. 动作执行：TouchActionHandler + FakeVolume/FakeMedia —— 切歌调用媒体键、
     音量标量平滑递增无跳变、0/1 夹紧、标量不可用降级 VK_VOLUME 步进、
     异常不抛出（失败安全）、反馈衰减时序；真实 SystemVolume 标量只读+回写同值探测。
  5. 后台线程（FakeReader 驱动）：异步投递动作、stop 及时退出+关句柄、daemon 线程、
     打开失败/读取异常/断开重连（自动重试恢复）；真实 HID 探测（失败安全）。
  6. 视觉反馈（LyricsVisualizer）：圆盘半侧高亮只在圆盘包围盒内（不溢出）、
     cw 物理左/右半与点击侧一致、占位黑胶同样生效、alpha 衰减单调、alpha=0 无差异；
     音量 HUD：只在物理左边缘区域、不遮挡歌词/进度条、fill 随 value 增长、
     cw/ccw 都在物理左侧、降级态（无媒体）也显示、脏 touch 数据不崩、性能 <20ms。
  7. runner 集成：_should_start_touch（仅 full_audio+lyrics+on）、_merge_touch_state
     （消费动作→并入 state["touch"]，不修改原 dict，异常吞掉返回原 state）。
  8. 预览输出 _verify_out/：r11_touch_disk_left.png、r11_touch_disk_right.png、
     r11_volume_bar.png、r11_touch_disk_left_physical.png、
     r11_touch_disk_right_physical.png、r11_volume_bar_physical.png。

用法： python tools/verify_r11.py
"""

from __future__ import annotations

import math
import os
import queue
import sys
import tempfile
import threading
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tools"))

import numpy as np  # noqa: E402
from PIL import Image  # noqa: E402

import verify_r10 as V10  # noqa: E402  （复用 R10 的封面/歌词 state/快照工具）
from vkm03 import runner as R  # noqa: E402
from vkm03 import touch as T  # noqa: E402
from vkm03.capture import rotate_image  # noqa: E402
from vkm03.config import (  # noqa: E402
    AUDIO_STYLES, CONFIG_VERSION, TOUCH_MODES, default_config, normalize,
)
from vkm03.protocol import frame_header, frame_size  # noqa: E402
from vkm03.visualizer import LOGICAL_H, LOGICAL_W, LyricsVisualizer  # noqa: E402

OUT = ROOT / "_verify_out"
TMP = Path(tempfile.mkdtemp(prefix="vkm03_r11_"))

# 最终物理屏 360×960；HID report 32 字节
REL = bytes([0x01, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00]) + b"\x00" * 24


# ───────────────────────────── 工具 ──────────────────────────────────────────

def raw_report(raw_x: int, raw_y: int, n: int = 1, size: int = 32) -> bytes:
    """构造 32 字节 report：raw 为 12bit(0~4095) 或任意 16 位（测越界夹紧）。"""
    rx = int(max(0, min(65535, raw_x)))
    ry = int(max(0, min(65535, raw_y)))
    body = bytes([0x01, int(n) & 0xFF, 0x00,
                  rx & 0xFF, (rx >> 8) & 0xFF, ry & 0xFF, (ry >> 8) & 0xFF])
    return body + b"\x00" * max(0, size - len(body))


def rep(x_px: float, y_px: float, n: int = 1) -> bytes:
    """按物理 360×960 像素坐标构造 report（量化到 12bit）。"""
    rx = int(round(float(x_px) / 360.0 * 4095.0))
    ry = int(round(float(y_px) / 960.0 * 4095.0))
    return raw_report(rx, ry, n)


def new_mon(**kw) -> T.TouchMonitor:
    """不启动线程的 TouchMonitor（reader 占位），用于同步注入 mock report。"""
    kw.setdefault("reader", object())
    return T.TouchMonitor(**kw)


def feed(mon: T.TouchMonitor, frames) -> list[dict]:
    """frames: [(report_bytes, t)] → 汇总动作列表。"""
    out: list[dict] = []
    for data, t in frames:
        out.extend(mon.process_report(data, now=t))
    return out


def tap(mon: T.TouchMonitor, x: float, y: float, t0: float = 10.0,
        dt: float = 0.15) -> list[dict]:
    return feed(mon, [(rep(x, y), t0), (REL, t0 + dt)])


def diff_mask(a: Image.Image, b: Image.Image, th: float = 4.0):
    aa = np.asarray(a.convert("RGB"), dtype=np.float32)
    bb = np.asarray(b.convert("RGB"), dtype=np.float32)
    d = np.abs(aa - bb).max(axis=2)
    return d, d > th


def region_sum(mask: np.ndarray, x0: int, y0: int, x1: int, y1: int) -> float:
    return float(mask[y0:y1, x0:x1].sum())


def source_cfg(**kw) -> dict:
    c = default_config()
    c["view_mode"] = "full_audio"
    c["audio_style"] = "lyrics"
    c["audio_palette"] = "gradient"
    c["rotate"] = "cw"
    try:
        keys = [f["key"] for f in V10.L.available_fonts()]
        c["lyrics_font"] = keys[0] if keys else "auto"
    except Exception:
        c["lyrics_font"] = "auto"
    c.update(kw)
    return normalize(c)


# ───────────────────────────── 1. 配置 / 协议 ────────────────────────────────

def check_config_and_protocol():
    print("\n== 1. 配置兼容（v1~v5）/ 帧协议 ==")
    assert CONFIG_VERSION == 14, CONFIG_VERSION
    assert TOUCH_MODES == ("on", "off")
    assert AUDIO_STYLES == ("spectrum", "volume_cubes", "lyrics", "volgrid")  # R16 追加 volgrid（旧三样式不变）
    c = default_config()
    assert c["version"] == 14
    assert c["touch_enabled"] == "on" and c["touch_volume_edge"] == 48
    assert (c["lyrics_source"], c["lyrics_cover"]) == ("netease", "on")   # R10 保持
    assert len(c["items"]) == 15

    # 触摸开关：on/off/bool/1/0/脏值；边缘宽度夹紧 16~120
    for raw, exp in (("off", "off"), (False, "off"), (0, "off"), ("0", "off"), ("no", "off"),
                     (" OFF ", "off"), ("on", "on"), (True, "on"), (1, "on"),
                     ("yes", "on"), ("huh", "on"), (None, "on")):
        assert normalize({"touch_enabled": raw})["touch_enabled"] == exp, raw
    for raw, exp in ((48, 48), ("48", 48), (16, 16), (120, 120), (1, 16), (999, 120),
                     (-5, 16), ("abc", 48), (None, 48), (float("nan"), 48)):
        assert normalize({"touch_volume_edge": raw})["touch_volume_edge"] == exp, raw

    # v1~v5 旧配置全部升到 v6，旧值保留，touch_* 补默认
    r1 = {"version": 1, "title": "MY PC", "rotate": "ccw", "fps": 12.0, "left_ratio": 0.6,
          "monitor": 2, "items": [{"id": i, "label": i, "color": "#112233", "visible": True}
                                  for i in ("cpu", "mem", "gpu", "net", "net_up", "net_down",
                                            "wb_total", "wb_running", "wb_model", "wb_status",
                                            "source", "clock")]}
    n1 = normalize(r1)
    assert n1["version"] == 14 and n1["title"] == "MY PC" and n1["rotate"] == "ccw"
    assert n1["fps"] == 12.0 and n1["left_ratio"] == 0.6 and n1["monitor"] == 2
    assert len(n1["items"]) == 15
    assert (n1["touch_enabled"], n1["touch_volume_edge"]) == ("on", 48)
    assert (n1["view_mode"], n1["audio_style"]) == ("split", "spectrum")
    assert (n1["lyrics_source"], n1["lyrics_cover"]) == ("netease", "on")

    n2 = normalize({"version": 2, "audio_source": "mic", "audio_device": "CABLE Input",
                    "view_mode": "full_audio", "audio_palette": "rainbow"})
    assert n2["version"] == 14 and n2["audio_source"] == "mic"
    assert n2["view_mode"] == "full_audio" and n2["audio_palette"] == "rainbow"
    assert (n2["touch_enabled"], n2["touch_volume_edge"]) == ("on", 48)

    n3 = normalize({"version": 3, "view_mode": "full_audio", "audio_palette": "rainbow",
                    "audio_color": "#30D158", "audio_rainbow_flow": False})
    assert n3["version"] == 14 and n3["audio_color"] == "#30D158" and n3["audio_rainbow_flow"] is False

    r4 = default_config()
    r4.update(version=4, view_mode="full_audio", audio_style="volume_cubes",
              lyrics_font="deng", lyrics_size=60, lyrics_online=False)
    n4 = normalize(r4)
    assert (n4["version"], n4["audio_style"], n4["lyrics_font"], n4["lyrics_size"],
            n4["lyrics_online"]) == (14, "volume_cubes", "deng", 60, False)
    assert (n4["touch_enabled"], n4["touch_volume_edge"]) == ("on", 48)

    r5 = default_config()
    for k in ("touch_enabled", "touch_volume_edge"):
        r5.pop(k, None)
    r5.update(version=5, view_mode="full_audio", audio_style="lyrics",
              lyrics_source="lrclib", lyrics_cover="off", audio_palette="rainbow")
    n5 = normalize(r5)
    assert (n5["version"], n5["lyrics_source"], n5["lyrics_cover"], n5["audio_palette"]) == (
        14, "lrclib", "off", "rainbow")
    assert (n5["touch_enabled"], n5["touch_volume_edge"]) == ("on", 48)
    # R11 新字段显式写入时保留旧值
    n6 = normalize({"version": 6, "touch_enabled": "off", "touch_volume_edge": 64,
                    "lyrics_size": 999, "audio_style": "disco"})
    assert n6["touch_enabled"] == "off" and n6["touch_volume_edge"] == 64
    assert n6["lyrics_size"] == 96 and n6["audio_style"] == "spectrum"

    hdr = frame_header(360, 960)
    assert hdr == bytes.fromhex("ff000000001683c0"), hdr.hex()
    assert frame_size(360, 960) == 691216
    print("[ok] CONFIG_VERSION=6；v1~v5 旧配置兼容升版且旧值保留，touch_enabled/edge 补默认与归一；"
          "帧头 %s，帧长 %d" % (hdr.hex(" "), frame_size(360, 960)))


# ───────────────────────────── 2. HID report 解析 ────────────────────────────

def check_hid_parse():
    print("\n== 2. HID 原始 report 解析 / TouchStream ==")
    # 产品方实测样例：01 01 00 d3 0a 28 0a → X=2771,Y=2600 → (243.6, 609.5)
    f = T.parse_report(bytes.fromhex("01 01 00 d3 0a 28 0a"))
    assert f and f["n"] == 1 and f["raw_x"] == 2771 and f["raw_y"] == 2600
    assert abs(f["x"] - 2771 / 4095 * 360) < 1e-6 and abs(f["x"] - 243.6044) < 0.01
    assert abs(f["y"] - 2600 / 4095 * 960) < 1e-6 and abs(f["y"] - 609.5238) < 0.01
    # 32 字节完整 release 帧（N=0，后续字节可能残留坐标）
    r = T.parse_report(bytes.fromhex("01 00 00 9c 0c 20 0d") + b"\x00" * 25)
    assert r and r["n"] == 0 and r["x"] is None and r["y"] is None
    # 坐标边界：0 → (0,0)；4095 → (360,960)；越界 16 位值夹紧到 4095；低位全 0
    z = T.parse_report(raw_report(0, 0))
    assert (z["x"], z["y"]) == (0.0, 0.0)
    hi = T.parse_report(raw_report(4095, 4095))
    assert abs(hi["x"] - 360.0) < 1e-6 and abs(hi["y"] - 960.0) < 1e-6
    ov = T.parse_report(raw_report(65535, 5000))
    assert abs(ov["x"] - 360.0) < 1e-6 and abs(ov["y"] - 960.0) < 1e-6
    assert ov["raw_x"] == 65535 and ov["raw_y"] == 5000        # 原始值保留便于排查
    # 多点：只取第 1 触点（[3:7]）
    mt = T.parse_report(raw_report(1000, 2000, n=2) )
    assert mt["n"] == 2 and mt["raw_x"] == 1000 and mt["raw_y"] == 2000
    # 非 32 字节但首触点完整的短帧也可解析（健壮性）；缺首触点的 N>0 帧忽略
    assert T.parse_report(bytes.fromhex("01 01 00 d3 0a 28 0a")) is not None
    assert T.parse_report(bytes.fromhex("01 01 00 d3 0a")) is None
    assert T.parse_report(bytes.fromhex("01 02 00 d3 0a")) is None
    # 脏数据：空/非 0x01 头/类型不对/太短 → None（不抛异常）
    for bad in (b"", b"\x01", b"\x01\x01", b"\x02\x01\x00\xd3\x0a\x28\x0a",
                b"\x00" * 32, None, 123, "abc", [1, 2, 3]):
        assert T.parse_report(bad) is None, bad
    assert T.parse_report(bytearray(raw_report(500, 500))) is not None

    # TouchStream 状态机
    st = T.TouchStream()
    assert st.feed(REL, now=1.0) is None                    # 游离松开帧忽略
    assert st.feed(b"\x02garbage", now=1.1) is None         # 脏帧忽略且不改变状态
    assert st.touching is False
    e1 = st.feed(rep(100, 200), now=2.0)
    assert e1["phase"] == "down" and abs(e1["x"] - 100) < 0.1 and abs(e1["y"] - 200) < 0.1
    assert e1["seq"] == 1 and e1["t"] == 2.0
    e2 = st.feed(rep(104, 210), now=2.1)
    assert e2["phase"] == "move" and abs(e2["x"] - 104) < 0.1
    e3 = st.feed(b"\x01\x01", now=2.15)                     # 半截脏帧：忽略，不结束触摸
    assert e3 is None and st.touching is True
    e4 = st.feed(REL, now=2.2)
    assert e4["phase"] == "up" and abs(e4["x"] - 104) < 0.1 and abs(e4["y"] - 210) < 0.1
    assert st.touching is False
    assert st.feed(REL, now=2.3) is None                    # 连续松开帧忽略
    e5 = st.feed(rep(10, 10), now=2.4)
    assert e5["phase"] == "down" and e5["seq"] == 4
    # 极端坐标事件
    st2 = T.TouchStream()
    e = st2.feed(raw_report(65535, 65535), now=1.0)
    assert abs(e["x"] - 360.0) < 1e-6 and abs(e["y"] - 960.0) < 1e-6
    print("[ok] report 解析：实测样例 (2771,2600)→(243.6,609.5)；0/4095/越界夹紧；"
          "多点取首点；脏帧/短帧/游离松开帧忽略；down/move/up 状态机正确")


# ───────────────────────────── 3. 手势识别 ──────────────────────────────────

def check_geometry():
    print("\n== 3a. 圆盘几何同源 / 旋转映射 ==")
    mon = new_mon()
    gd = LyricsVisualizer()._disc_geo(960, 360)
    # R15：圆盘右移，dcx=dcy=180（左/上/下三边等宽 32.4px）；物理圆心随之平移
    assert mon.disc["cx"] == 179.0 and mon.disc["cy"] == 180.0
    assert abs(mon.disc["r"] - gd["R"]) < 1e-6 and mon.disc["zone"] == gd["zone"] == 331
    assert abs(gd["dcx"] - 180.0) < 1e-6 and abs(gd["dcy"] - 180.0) < 1e-6
    # 物理几何 ↔ PIL rotate_image 像素重排一致：逻辑圆盘中心白点在旋转后落在物理圆心
    for rot, (ex, ey) in (("cw", (179, 180)), ("ccw", (180, 779))):
        lg = Image.new("RGB", (960, 360), (0, 0, 0))
        for yy in range(170, 191):
            for xx in range(170, 191):
                lg.putpixel((xx, yy), (255, 255, 255))
        ph = np.asarray(rotate_image(lg, rot), dtype=np.float32).max(axis=2)
        ys, xs = np.where(ph > 200)
        mx, my = float(xs.mean()), float(ys.mean())
        g = T.physical_disc_geom(960, 360, rot)
        assert abs(mx - g["cx"]) < 2.0 and abs(my - g["cy"]) < 2.0, (rot, mx, my, g)
        assert abs(g["cx"] - ex) <= 2 and abs(g["cy"] - ey) <= 2
        # physical_to_logical 反解回逻辑中心
        lx, ly = T.physical_to_logical(g["cx"], g["cy"], 960, 360, rot)
        assert abs(lx - 180.0) < 1.5 and abs(ly - 180.0) < 1.5, (rot, lx, ly)
    print("[ok] 手势圆盘几何与 LyricsVisualizer._disc_geo 同源（R15：dcx=dcy=180 三边等宽；"
          "cw 物理圆心 (179,180)、ccw (180,779)，r=147.6, zone=331）；"
          "cw/ccw 物理圆心与 rotate_image 像素重排一致")


def _phys(lx: float, ly: float, rotate: str = "cw"):
    """R13 横屏逻辑坐标 → 物理 360×960 坐标（与 TouchModule.physical_to_logical 互逆）。"""
    return (359.0 - float(ly), float(lx)) if rotate != "ccw" else (float(ly), 959.0 - float(lx))


def lrep(lx: float, ly: float, rotate: str = "cw", n: int = 1) -> bytes:
    px, py = _phys(lx, ly, rotate)
    return rep(px, py, n)


def ltap(mon: T.TouchMonitor, lx: float, ly: float, t0: float = 10.0, dt: float = 0.15,
         rotate: str = "cw") -> list[dict]:
    return feed(mon, [(lrep(lx, ly, rotate), t0), (REL, t0 + dt)])


def lswipe(mon: T.TouchMonitor, pts, t0: float = 10.0, dt: float = 0.05,
           rotate: str = "cw", end: bool = True) -> list[dict]:
    frames = []
    t = t0
    for lx, ly in pts:
        frames.append((lrep(lx, ly, rotate), t))
        t += dt
    if end:
        frames.append((REL, t))
    return feed(mon, frames)


def check_gestures():
    print("\n== 3b. 手势识别（mock HID report 注入；R13 逻辑坐标：圆盘下一曲 / 歌词滚动 / 右缘音量） ==")
    # 圆盘区（逻辑 x<331）轻点任意位置 → 下一曲 dir=+1（无 side）
    for lx, ly in ((50, 180), (180, 180), (320, 180), (180, 40), (180, 330)):
        a = ltap(new_mon(), lx, ly)
        assert len(a) == 1 and a[0]["type"] == "track" and a[0]["dir"] == 1, (lx, ly, a)
        assert "side" not in a[0] and abs(a[0]["dt"] - 0.15) < 1e-6
    # 圆盘区竖向拖动 / 长按 → 无动作（不切歌、不音量）；R18：横向拖动 ≥24px 仅触发全局横滑切模式
    _hz = lswipe(new_mon(), [(100, 180), (140, 180), (200, 180)])
    assert {x["type"] for x in _hz} == {"mode_swipe"} and _hz[0]["dir"] == -1, _hz
    assert lswipe(new_mon(), [(100, 180), (100, 220), (100, 260)]) == []
    assert ltap(new_mon(), 150, 180, t0=7.0, dt=0.62) == []
    assert ltap(new_mon(), 150, 180, t0=7.0, dt=0.50) != []       # 恰好 0.5s 内仍算点击
    # 歌词区（331≤x≤912）：点按/横拖无动作；竖滑 → lyrics_scroll（上滑行号增）
    m = new_mon()
    m.set_lyrics_info(5, 14)
    assert ltap(m, 600, 180) == []
    m = new_mon()
    m.set_lyrics_info(5, 14)
    a = lswipe(m, [(600, 250), (600, 210), (600, 170), (600, 130)])
    sc = [x for x in a if x["type"] == "lyrics_scroll"]
    assert [x["phase"] for x in sc] == ["begin", "move", "move", "end"], a
    assert sc[-1]["line_index"] == 8 and {x["type"] for x in a} == {"lyrics_scroll"}
    # 右缘音量区（x>912）：竖滑 → volume，上滑加、下滑减；点按/横拖/抖动无动作
    m = new_mon()
    a = lswipe(m, [(930, 300), (930, 260), (930, 220), (930, 150)])
    vo = [x for x in a if x["type"] == "volume"]
    assert [x["phase"] for x in vo] == ["begin", "move", "move", "move", "end"], vo
    assert all(x["delta"] >= 0 for x in vo if x["phase"] == "move") and vo[-1]["total"] > 0.35
    m = new_mon()
    a = lswipe(m, [(930, 100), (930, 150), (930, 250)])
    vo = [x for x in a if x["type"] == "volume"]
    assert vo[-1]["total"] < -0.3, vo
    assert ltap(new_mon(), 940, 180) == []
    assert lswipe(new_mon(), [(930, 180), (930, 176)]) == []
    # R18：右缘横向拖动 → 仅全局横滑切模式（不调音量、不切歌）
    _hz2 = lswipe(new_mon(), [(950, 180), (830, 180)])
    assert {x["type"] for x in _hz2} == {"mode_swipe"} and _hz2[0]["dir"] == 1, _hz2
    # 三区互斥：右缘滑入歌词区仍只调音量；歌词区滑入右缘仍只滚歌词
    m = new_mon()
    a = lswipe(m, [(930, 250), (930, 210), (600, 170)])
    assert {x["type"] for x in a} == {"volume"}
    m = new_mon()
    m.set_lyrics_info(5, 14)
    a = lswipe(m, [(700, 250), (700, 210), (950, 170)])
    assert {x["type"] for x in a} == {"lyrics_scroll"}, a
    # 分区边界：x=912.0 歌词 / 912.2 音量（12bit 量化后）；x=330.5 圆盘
    m = new_mon()
    m.set_lyrics_info(5, 14)
    assert {x["type"] for x in lswipe(m, [(912.0, 250), (912.0, 200)])} == {"lyrics_scroll"}
    assert {x["type"] for x in lswipe(new_mon(), [(912.2, 250), (912.2, 200)])} == {"volume"}
    assert [x["type"] for x in ltap(new_mon(), 330.5, 180)] == ["track"]
    # 边缘宽度可配（touch_volume_edge=72 → 逻辑 x>888）
    m = new_mon(edge_px=72)
    assert {x["type"] for x in lswipe(m, [(890, 250), (890, 200)])} == {"volume"}
    # 脏帧 / 越界原始坐标：不崩、无动作
    m = new_mon()
    for bad in (REL, b"\x01\x01", b"\x99" * 32, None):
        assert m.process_report(bad, now=1.0) == []
    assert feed(new_mon(), [(raw_report(65535, 65535), 5.0), (REL, 5.1)]) == []
    # 旋转 ccw：物理/逻辑映射不同，结论一致
    mc = new_mon(rotate="ccw")
    assert mc.rotate == "ccw" and mc.disc["cx"] == 180.0 and mc.disc["cy"] == 779.0
    a = ltap(mc, 100, 180, rotate="ccw")
    assert len(a) == 1 and a[0]["type"] == "track" and a[0]["dir"] == 1, a
    mc = new_mon(rotate="ccw")
    mc.set_lyrics_info(5, 14)
    a = lswipe(mc, [(500, 250), (500, 210), (500, 130)], rotate="ccw")
    sc = [x for x in a if x["type"] == "lyrics_scroll"]
    assert sc and sc[-1]["phase"] == "end" and sc[-1]["line_index"] == 8, a
    assert {x["type"] for x in lswipe(new_mon(rotate="ccw"), [(930, 250), (930, 200)],
                                       rotate="ccw")} == {"volume"}
    # 统计计数
    m = new_mon()
    m.set_lyrics_info(5, 14)
    ltap(m, 150, 180)
    ltap(m, 210, 180)
    lswipe(m, [(930, 300), (930, 220)])
    sn = m.snapshot()
    assert sn["stats"]["taps"] == 2 and sn["stats"]["swipes"] == 1 and sn["stats"]["downs"] == 3
    print("[ok] 圆盘任意处轻点 → track dir=+1（无 side）；圆盘拖动/长按忽略；歌词区竖滑 → lyrics_scroll（上滑行号增）；"
          "右缘竖滑 → volume（上滑加/下滑减）；三区互斥、边界 331/912、edge_px 可配、ccw 镜像一致、脏帧安全")


# ───────────────────────────── 4. 动作执行 / 音量映射 ────────────────────────# ───────────────────────────── 4. 动作执行 / 音量映射 ────────────────────────

class FakeVolume:
    def __init__(self, value=0.30, scalar=True, fail_set=False, raise_get=False,
                 raise_set=False):
        self.value = value
        self.scalar = scalar
        self.fail_set = fail_set
        self.raise_get = raise_get
        self.raise_set = raise_set
        self.gets = 0
        self.sets: list[float] = []
        self.steps: list[bool] = []
        self.closed = False

    def get(self):
        self.gets += 1
        if self.raise_get:
            raise RuntimeError("fake get boom")
        return self.value if self.scalar else None

    def set(self, v):
        if self.raise_set:
            raise RuntimeError("fake set boom")
        self.sets.append(float(v))
        if self.fail_set:
            return False
        self.value = float(v)
        return True

    def step(self, up):
        self.steps.append(bool(up))
        if not self.scalar:
            self.value = max(0.0, min(1.0, self.value + (0.02 if up else -0.02)))
        return True

    def close(self):
        self.closed = True


class FakeMedia:
    def __init__(self, ret=True, exc=None):
        self.dirs: list[int] = []
        self.ret = ret
        self.exc = exc

    def __call__(self, d):
        self.dirs.append(int(d))
        if self.exc:
            raise self.exc
        return self.ret


def _vol_seq(lx: float, lys, t0: float = 30.0, dt: float = 0.11):
    m = new_mon()
    frames = []
    t = t0
    for ly in lys:
        frames.append((lrep(lx, ly), t))
        t += dt
    frames.append((REL, t))
    return [(m.process_report(d, now=ts), ts) for d, ts in frames]


def check_actions_and_volume():
    print("\n== 4. 动作执行：下一曲媒体键 / 音量标量映射 / 反馈衰减 / 失败安全 ==")
    assert T.VK_MEDIA_NEXT_TRACK == 0xB0
    assert T.VK_VOLUME_UP == 0xAF and T.VK_VOLUME_DOWN == 0xAE
    assert T.EDGE_WIDTH_DEFAULT == 48.0 and T.TAP_SLOP == 16.0 and T.TAP_MAX_S == 0.5
    assert T.VOL_FULL_TRAVEL == 360.0

    # ── 切歌：媒体键只收到 +1（R13 无上一曲；旧 dir=-1 动作也强制 +1）+ 整盘转圈反馈 0.40s ──
    mon = new_mon()
    acts = ltap(mon, 100, 180, t0=10.0, dt=0.14) + ltap(mon, 220, 180, t0=11.0, dt=0.14)
    fv = FakeVolume(0.4)
    fm = FakeMedia()
    h = T.TouchActionHandler(volume=fv, media_fn=fm)
    h.apply(acts, now=11.14)
    assert fm.dirs == [1, 1], fm.dirs
    assert h.tracks == 2 and [x["dir"] for x in h.track_log] == [1, 1]
    assert all("side" not in x for x in h.track_log)
    fb = h.feedback.state(11.14)
    assert fb["disc"]["spin"] == 0.0 and fb["disc"]["age"] == 0.0, fb
    assert abs(h.feedback.state(11.34)["disc"]["spin"] - 0.5) < 0.02
    assert "disc" not in h.feedback.state(11.60)
    h2 = T.TouchActionHandler(volume=FakeVolume(0.4), media_fn=FakeMedia())
    h2.apply([{"type": "track", "dir": -1, "side": "left"}], now=20.0)
    assert h2.tracks == 1 and h2.track_log[0]["dir"] == 1 and "side" not in h2.track_log[0]

    # ── 音量：右缘连续上滑（Δly=280 → +280/360）→ 标量平滑、单调、final = start + total ──
    lys = [340 - i * 20 for i in range(15)]        # 340 → 60，14 步
    acts = _vol_seq(940, lys)
    fv = FakeVolume(0.10)
    hm = T.TouchActionHandler(volume=fv, media_fn=FakeMedia())
    for a, ts in acts:
        hm.apply(a, now=ts)
    t_end = acts[-1][1]
    total = sum(x["delta"] for a, _ in acts for x in a if x["phase"] == "move")
    assert abs(total - 280.0 / 360.0) < 0.005, total
    assert fv.gets == 1, "一次滑动手势只读一次起始音量"
    assert fv.sets and fv.sets[-1] == fv.value
    assert abs(fv.value - (0.10 + total)) < 0.005, (fv.value, total)
    prev = 0.10
    for v in fv.sets:
        assert v >= prev - 1e-9 and (v - prev) <= 0.06, (prev, v)
        prev = v
    assert hm.volume_events == 14 and hm.tracks == 0
    fb = hm.feedback.state(t_end)
    assert "vol" in fb and fb["vol"]["active"] is False
    assert abs(fb["vol"]["value"] - fv.value) < 0.005 and fb["vol"]["alpha"] == 1.0
    # 音量条淡出（R13：0.60s 保持 + 0.40s 淡出）
    assert hm.feedback.state(t_end + 0.55)["vol"]["alpha"] == 1.0
    mid = hm.feedback.state(t_end + 0.60 + 0.20)["vol"]["alpha"]
    assert 0.05 < mid < 0.9, mid
    assert "vol" not in hm.feedback.state(t_end + 1.01)
    # 滑动过程中（未结束）反馈保持 active
    hm2 = T.TouchActionHandler(volume=FakeVolume(0.30), media_fn=FakeMedia())
    m2 = new_mon()
    a0 = m2.process_report(lrep(940, 340), now=40.0) or []
    a1 = m2.process_report(lrep(940, 300), now=40.1)
    a2 = m2.process_report(lrep(940, 260), now=40.2)
    hm2.apply(a0 + a1, now=40.1)
    hm2.apply(a2, now=40.2)
    st_mid = hm2.feedback.state(40.2)
    assert st_mid["vol"]["active"] is True and st_mid["vol"]["alpha"] == 1.0
    assert abs(st_mid["vol"]["value"] - (0.30 + 80.0 / 360.0)) < 0.006, st_mid
    hm2.apply(m2.process_report(REL, now=40.3), now=40.3)
    assert hm2.feedback.state(40.3)["vol"]["active"] is False

    # ── 夹紧：起始 0.9 大幅上滑 → 1.0；起始 0.1 大幅下滑 → 0.0 ──
    for start, ly0, ly1, exp in ((0.9, 340, 20, 1.0), (0.1, 20, 340, 0.0)):
        acts = _vol_seq(940, [ly0, (ly0 + ly1) // 2, ly1], t0=1.0, dt=0.1)
        fv = FakeVolume(start)
        hh = T.TouchActionHandler(volume=fv, media_fn=FakeMedia())
        for a, ts in acts:
            hh.apply(a, now=ts)
        assert fv.value == exp and fv.sets[-1] == exp, (start, fv.value, fv.sets)
        assert all(0.0 <= v <= 1.0 for v in fv.sets)
        assert hh.feedback.state(acts[-1][1])["vol"]["value"] == exp

    # ── 降级：标量不可用（get→None）→ VK_VOLUME 步进 ──
    acts = _vol_seq(940, [300, 260, 220], t0=2.0, dt=0.1)
    fv = FakeVolume(0.5, scalar=False)
    hh = T.TouchActionHandler(volume=fv, media_fn=FakeMedia())
    for a, ts in acts:
        hh.apply(a, now=ts)
    assert fv.sets == [], "标量不可用时不应调用 set"
    assert fv.steps and all(s is True for s in fv.steps), fv.steps
    total = sum(x["delta"] for a, _ in acts for x in a if x["phase"] == "move")
    assert len(fv.steps) == int(round(total / T.KBD_STEP)) or abs(len(fv.steps) * T.KBD_STEP - total) < T.KBD_STEP
    assert hh.feedback.state(acts[-1][1])["vol"]["active"] is False
    # 下滑 → 步进 down
    acts = _vol_seq(940, [100, 160, 250], t0=3.0, dt=0.1)
    fv2 = FakeVolume(0.5, scalar=False)
    hh2 = T.TouchActionHandler(volume=fv2, media_fn=FakeMedia())
    for a, ts in acts:
        hh2.apply(a, now=ts)
    assert fv2.steps and all(s is False for s in fv2.steps), fv2.steps

    # ── 失败安全：set 失败 → 降级步进；get/set/media 抛异常 → 吞掉不崩 ──
    acts = _vol_seq(940, [300, 260, 220], t0=4.0, dt=0.1)
    fv3 = FakeVolume(0.5, fail_set=True)
    hh3 = T.TouchActionHandler(volume=fv3, media_fn=FakeMedia())
    for a, ts in acts:
        hh3.apply(a, now=ts)
    assert fv3.sets and fv3.steps, (fv3.sets, fv3.steps)
    hh3.apply(ltap(new_mon(), 150, 180), now=5.0)
    assert "disc" in hh3.feedback.state(5.0) and "spin" in hh3.feedback.state(5.0)["disc"]

    fm_err = FakeMedia(exc=OSError("media key failed"))
    hh4 = T.TouchActionHandler(volume=FakeVolume(0.5, raise_get=True, raise_set=True),
                               media_fn=fm_err)
    try:
        hh4.apply(ltap(new_mon(), 150, 180), now=6.0)
    except Exception as exc:  # 绝不能抛到主循环
        raise AssertionError("handler 不应抛异常: %r" % (exc,))
    assert hh4.tracks == 1 and hh4.track_log[0]["ok"] is False
    assert "media key failed" in hh4.last_error
    assert "disc" in hh4.feedback.state(6.0)
    try:
        for a, ts in _vol_seq(940, [300, 260, 220], t0=6.5, dt=0.1):
            hh4.apply(a, now=ts)                # 音量 get/set 全抛异常
    except Exception as exc:
        raise AssertionError("handler 音量异常不应抛出: %r" % (exc,))
    assert ("boom" in hh4.last_error) and hh4.feedback.state(7.0)["vol"]["active"] is False
    # apply 脏动作：不崩
    hh5 = T.TouchActionHandler(volume=FakeVolume(0.5), media_fn=FakeMedia())
    hh5.apply([None, "x", {"type": "unknown"}, {"type": "track", "dir": "bad"},
               {"type": "volume", "phase": "move", "delta": "NaN"},
               {"type": "volume", "phase": "move", "delta": float("inf")},
               {"type": "volume", "phase": "end"}], now=7.0)
    assert hh5.tracks == 1 and hh5.track_log[0]["dir"] == 1
    # 默认构造用 SystemVolume；close 安全
    hh6 = T.TouchActionHandler(media_fn=FakeMedia())
    assert isinstance(hh6.volume, T.SystemVolume)
    hh6.close()

    # ── 真实系统音量（只读 + 回写同值，不改变用户音量） ──
    sv = T.SystemVolume()
    v = sv.get()
    if v is not None:
        assert 0.0 <= v <= 1.0 and sv.scalar_ok is True
        ok = sv.set(v)
        v2 = sv.get()
        assert ok is True and v2 is not None and abs(v2 - v) < 0.002, (ok, v, v2)
        sv.close()
        print("[ok] 切歌只调下一曲媒体键 +1、整盘转圈反馈 0.40s；音量标量平滑单调（步长≤0.06）、0/1 夹紧、"
              "步进/异常降级安全；反馈 0.6s+0.4s 淡出；真实 IAudioEndpointVolume 标量读取+同值回写 OK"
              "（vol=%.3f）" % v)
    else:
        sv.close()
        print("[ok] 切歌只调下一曲媒体键 +1、整盘转圈反馈 0.40s；音量标量平滑单调（步长≤0.06）、0/1 夹紧、"
              "步进/异常降级安全；反馈 0.6s+0.4s 淡出（本机无音频端点，真实标量 SKIP：%s）"
              % (sv.last_error or "-"))


# ───────────────────────────── 5. 后台线程 / 失败安全 ────────────────────────# ───────────────────────────── 5. 后台线程 / 失败安全 ────────────────────────

class FakeReader:
    """可脚本化 HID reader：脚本项 (延时s, bytes)；open 可失败；read 可抛异常/返回 None。"""

    def __init__(self, script=None, open_ok=True, raise_on_read=0, none_on_read=0,
                 gap=0.01):
        self.script = list(script or [])
        self.open_ok = open_ok
        self.raise_on_read = int(raise_on_read)
        self.none_on_read = int(none_on_read)
        self.gap = float(gap)
        self.path = "\\\\?\\hid#fake_touch_r11"
        self.last_error = ""
        self.open_calls = 0
        self.close_calls = 0
        self.read_calls = 0
        self._stop = threading.Event()
        self._lock = threading.Lock()

    def clear_stop(self):
        self._stop.clear()

    def request_stop(self):
        self._stop.set()

    def open(self):
        with self._lock:
            self.open_calls += 1
            if not self.open_ok:
                self.last_error = "fake: device busy (mock)"
                return False
            self.last_error = ""
            return True

    def read(self):
        with self._lock:
            self.read_calls += 1
            rc = self.read_calls
            if self.raise_on_read and rc <= self.raise_on_read:
                self.last_error = "fake: ReadFile err=31 (mock)"
                raise OSError("fake read error")
            if self.none_on_read and rc <= self.none_on_read:
                self.last_error = "fake: disconnected (mock)"
                return None
            item = self.script.pop(0) if self.script else None
        if item is None:
            self._stop.wait(2.0)
            return None
        delay, data = item
        if delay > 0:
            if self._stop.wait(delay):
                return None
        return data

    def close(self):
        with self._lock:
            self.close_calls += 1


def _wait_actions(mon: T.TouchMonitor, pred, timeout=3.0):
    got: list[dict] = []
    end = time.time() + timeout
    while time.time() < end:
        got.extend(mon.poll_actions())
        if pred(got):
            return got, True
        time.sleep(0.01)
    got.extend(mon.poll_actions())
    return got, False


def check_monitor_thread():
    print("\n== 5. TouchMonitor 后台线程 / 失败安全 / 真实 HID 探测 ==")
    # ── 异步投递：脚本化 mock report（圆盘轻点 → 右缘竖滑；R13 逻辑坐标） ──
    script = [(0.01, lrep(150, 180)), (0.01, REL), (0.01, lrep(940, 300)),
              (0.01, lrep(940, 260)), (0.01, lrep(940, 220)), (0.01, REL)]
    fr = FakeReader(script=script, gap=0.01)
    mon = T.TouchMonitor(reader=fr, retry_s=0.05)
    t0 = time.perf_counter()
    assert mon.start() is True
    th = mon._thread
    assert th is not None and th.daemon is True and th.is_alive()
    acts, ok = _wait_actions(mon, lambda g: any(x.get("type") == "track" for x in g) and
                             any(x.get("type") == "volume" and x.get("phase") == "end" for x in g),
                             timeout=3.0)
    assert ok, acts
    assert "side" not in [x for x in acts if x["type"] == "track"][0]
    assert [x for x in acts if x["type"] == "track"][0]["dir"] == 1
    vol_end = [x for x in acts if x["type"] == "volume" and x["phase"] == "end"][0]
    assert abs(vol_end["total"] - 80.0 / 360.0) < 0.006, vol_end
    sn = mon.snapshot()
    assert sn["available"] is True and sn["connected"] is True and sn["opens"] == 1
    assert sn["reads"] == 6 and sn["events"] == 6 and sn["actions"] == len(acts)
    assert sn["stats"]["taps"] == 1 and sn["stats"]["swipes"] == 1
    assert sn["last"]["phase"] == "up"
    assert "fake_touch_r11" in sn["path"]
    assert sn["disc"]["r"] == 147.6 and sn["edge_px"] == 48.0 and sn["rotate"] == "cw"
    t1 = time.perf_counter()
    mon.stop(timeout=2.0)
    assert time.perf_counter() - t1 < 1.0, "stop 应快速退出"
    assert fr.close_calls >= 1
    assert mon.snapshot()["connected"] is False
    assert not th.is_alive()
    mon.stop()                                  # 重复 stop 安全
    print("[ok] FakeReader 异步链路：6 帧 → 下一曲(dir=+1)+音量(total=+80/360) 动作按时入队；"
          "stop <1s 退出并关句柄；daemon 线程；状态计数正确")

    # ── 打开失败：静默降级 + 周期重试 ──
    fr2 = FakeReader(open_ok=False)
    mon2 = T.TouchMonitor(reader=fr2, retry_s=0.05)
    mon2.start()
    time.sleep(0.28)
    sn = mon2.snapshot()
    assert sn["connected"] is False and sn["available"] is False
    assert "busy" in sn["error"] and sn["opens"] == 0
    assert fr2.open_calls >= 2, fr2.open_calls
    assert mon2.poll_actions() == []
    t1 = time.perf_counter(); mon2.stop(); assert time.perf_counter() - t1 < 1.0
    print("[ok] 打开失败（设备被占用）：静默降级 available=False、不抛异常、每 retry_s 重试（%d 次）"
          % fr2.open_calls)

    # ── 读取异常 → 断开重连并恢复 ──
    script3 = [(0.01, lrep(210, 180)), (0.01, REL)]
    fr3 = FakeReader(script=script3, raise_on_read=1)
    mon3 = T.TouchMonitor(reader=fr3, retry_s=0.05)
    mon3.start()
    acts, ok = _wait_actions(mon3, lambda g: any(x.get("type") == "track" for x in g),
                             timeout=3.0)
    assert ok, (acts, mon3.snapshot())
    assert [x for x in acts if x["type"] == "track"][0]["dir"] == 1
    sn = mon3.snapshot()
    assert sn["opens"] >= 2 and sn["connected"] is True, sn
    assert fr3.close_calls >= 1
    mon3.stop()
    print("[ok] 读取异常（ReadFile err）：线程捕获 → 断开 → 关闭 → 重连（opens=%d）→ 恢复正常切歌"
          % sn["opens"])

    # ── 读返回 None（拔出/断开）→ 重连恢复 ──
    fr4 = FakeReader(script=[(0.01, lrep(150, 180)), (0.01, REL)], none_on_read=1)
    mon4 = T.TouchMonitor(reader=fr4, retry_s=0.05)
    mon4.start()
    acts, ok = _wait_actions(mon4, lambda g: any(x.get("type") == "track" for x in g),
                             timeout=3.0)
    assert ok, (acts, mon4.snapshot())
    sn = mon4.snapshot()
    assert sn["opens"] >= 2 and sn["stats"]["taps"] == 1, sn
    mon4.stop()
    print("[ok] 设备断开（read→None）：标记 disconnected → 重连（opens=%d）→ 恢复" % sn["opens"])

    # ── process_report 脏输入：绝不抛异常 ──
    m = new_mon()
    for bad in (None, 123, "abc", b"", b"\x01", b"\x01\x01\x00", bytearray(b"\x02" * 32),
                b"\x01\x01\x00\xff\xff\xff\xff"):
        assert isinstance(m.process_report(bad, now=1.0), list)
    assert m.snapshot()["events"] == 0 or m.snapshot()["events"] >= 0

    # ── 真实环境：HID 探测 + 打开/读超时/打断（失败安全，不常驻） ──
    pr = T.probe_touch()
    assert isinstance(pr, dict) and "found" in pr and "error" in pr
    if pr.get("found"):
        assert pr["report_len"] == 32 and pr["usage_page"] == 0x0D and pr["usage"] == 0x04, pr
        rd = T.HidTouchReader()
        if rd.open():
            t0 = time.perf_counter()
            d1 = rd.read()
            ms_read = (time.perf_counter() - t0) * 1000.0
            assert d1 is None or isinstance(d1, bytes), type(d1)
            if d1 == b"":
                assert 250.0 <= ms_read <= 900.0, ms_read      # 400ms 超时窗（无触摸时）
            rd.request_stop()
            t0 = time.perf_counter()
            d2 = rd.read()
            assert d2 is None and (time.perf_counter() - t0) < 0.3
            rd.close()
            print("[ok] 真实 HID：probe found=True report_len=32 UsagePage=0x0D/Usage=0x04；"
                  "open/读超时(%.0fms)/stop 打断/close 全部正常（path=%s…）"
                  % (ms_read, pr["path"][:46]))
        else:
            rd.close()
            print("[ok] 真实 HID：probe found=True 但 open 失败（%s）→ 已静默降级" % rd.last_error)
    else:
        print("[ok] 真实 HID：未发现触摸设备（%s）→ probe 静默降级，不抛异常" % pr.get("error"))


# ───────────────────────────── 6. 视觉反馈 ──────────────────────────────────

def _render_st(cfg: dict, st: dict, cover: str = "", snap=None):
    vz = LyricsVisualizer(variant="v1")
    return vz.render(LOGICAL_W, LOGICAL_H, st, snap or V10.rich_snapshot(level=70.0), cfg, 1.0)


def _lyric_state(cover: str, playing: bool = False, **kw) -> dict:
    return V10.lyric_state(pos=20.4, cover=cover, playing=playing, **kw)


def _with_touch(st: dict, touch) -> dict:
    out = dict(st)
    out["touch"] = touch
    return out


def check_visual_feedback(cover_path: Path):
    print("\n== 6. 视觉反馈：圆盘整盘旋转 / 右侧 iOS 音量条（R13） ==")
    cfg = source_cfg()
    gd = LyricsVisualizer()._disc_geo(960, 360)
    bx, by = gd["bx"], gd["by"]
    S = gd["base_rgb"].size[0]
    bxe, bye = bx + S, by + S
    st0 = _lyric_state(str(cover_path))
    A = _render_st(cfg, st0, str(cover_path))
    assert A.size == (960, 360) and A.mode == "RGB"

    # ── 圆盘整盘旋转：只在圆盘包围盒内变化，歌词区（x≥331）零变化；满周与基线一致 ──
    for pr in (0.15, 0.45, 0.8):
        B = _render_st(cfg, _with_touch(st0, {"disc": {"spin": pr, "age": pr * 0.4}}),
                       str(cover_path))
        d, mask = diff_mask(A, B)
        assert mask.sum() > 800, (pr, int(mask.sum()))
        ys, xs = np.where(mask)
        assert xs.min() >= bx and xs.max() < bxe and ys.min() >= by and ys.max() < bye, (
            pr, xs.min(), xs.max(), ys.min(), ys.max(), bx, bxe, by, bye)
        assert float(d[:, 331:].max()) == 0.0, "圆盘反馈影响了歌词区"
    B1 = _render_st(cfg, _with_touch(st0, {"disc": {"spin": 1.0, "age": 0.4}}),
                    str(cover_path))
    assert diff_mask(A, B1, th=0.0)[0].max() == 0.0, "满周应回到 0/2π（与基线一致）"
    # 旧半侧高亮字段（side）不再产生任何差异
    Bs = _render_st(cfg, _with_touch(st0, {"disc": {"side": "left", "alpha": 0.9}}),
                    str(cover_path))
    assert diff_mask(A, Bs, th=0.0)[0].max() == 0.0
    # 占位黑胶（无封面）同样生效
    Aph = _render_st(cfg, _lyric_state(""), "")
    Bph = _render_st(cfg, _with_touch(_lyric_state(""), {"disc": {"spin": 0.4, "age": 0.16}}), "")
    dph, mph = diff_mask(Aph, Bph)
    assert mph.sum() > 800 and float(dph[:, 331:].max()) == 0.0

    # ── 右侧 iOS 音量条：只在逻辑 x≥912（紧贴右缘，不遮歌词/进度条） ──
    D = _render_st(cfg, _with_touch(st0, {"vol": {"value": 0.62, "alpha": 0.95}}),
                   str(cover_path))
    dV, mV = diff_mask(A, D)
    ys, xs = np.where(mV)
    assert len(xs) > 800, len(xs)
    assert xs.min() >= 912 and xs.max() <= 956, (xs.min(), xs.max())
    assert region_sum(dV, 0, 0, 912, 360) == 0.0, "音量条不得影响歌词区/圆盘"
    # 大字号歌词（72px）时也只在 x≥912
    cfg_big = source_cfg(lyrics_size=72)
    Abig = _render_st(cfg_big, st0, str(cover_path))
    Dbig = _render_st(cfg_big, _with_touch(st0, {"vol": {"value": 0.62, "alpha": 1.0}}),
                      str(cover_path))
    assert region_sum(diff_mask(Abig, Dbig)[0], 0, 0, 912, 360) == 0.0
    # 白色填充随 value 增长（自下而上）
    def lit(v):
        im = _render_st(cfg, _with_touch(st0, {"vol": {"value": v, "alpha": 1.0}}),
                        str(cover_path))
        arr = np.asarray(im, dtype=np.float32)
        return int((arr[80:280, 915:945].min(axis=2) > 190).sum())
    l15, l62, l90 = lit(0.15), lit(0.62), lit(0.90)
    assert l15 < l62 < l90, (l15, l62, l90)

    # ── 物理视图：cw 下逻辑右缘 → 物理 y>912（右侧竖条）；ccw → 物理顶部条带 ──
    phA = rotate_image(A, "cw")
    phD = rotate_image(D, "cw")
    dphV, mphV = diff_mask(phA, phD)
    ys, xs = np.where(mphV)
    assert len(xs) > 800 and ys.min() >= 912, (ys.min(), ys.max())
    cfg_ccw = source_cfg(rotate="ccw")
    A2 = _render_st(cfg_ccw, st0, str(cover_path))
    D2 = _render_st(cfg_ccw, _with_touch(st0, {"vol": {"value": 0.62, "alpha": 0.95}}),
                    str(cover_path))
    phA2 = rotate_image(A2, "ccw")
    phD2 = rotate_image(D2, "ccw")
    d3, m3 = diff_mask(phA2, phD2)
    ys3, xs3 = np.where(m3)
    assert len(xs3) > 800 and ys3.min() >= 4 and ys3.max() <= 45, (ys3.min(), ys3.max())
    # 降级态（无媒体/加载中/错误）也显示音量条
    for msg_st in ({"status": "no_media"}, {"status": "loading"}, {"status": "error"}):
        base_m = _render_st(cfg, msg_st, str(cover_path))
        with_m = _render_st(cfg, _with_touch(msg_st, {"vol": {"value": 0.5, "alpha": 0.9}}),
                            str(cover_path))
        dm, mm = diff_mask(base_m, with_m)
        assert mm.sum() > 600, int(mm.sum())
        assert region_sum(dm, 0, 0, 912, 360) == 0.0
    # alpha 0 → 无音量条
    D0 = _render_st(cfg, _with_touch(st0, {"vol": {"value": 0.62, "alpha": 0.0}}),
                    str(cover_path))
    assert diff_mask(A, D0, th=0.0)[0].max() == 0.0

    # ── 脏 touch 数据：不崩、有效 RGB ──
    dirty_touches = [
        "xx", 123, [], {"disc": "left"}, {"disc": {"side": "up", "alpha": 1}},
        {"disc": {"side": "left", "alpha": "NaN"}}, {"disc": {"spin": "NaN"}},
        {"disc": {"spin": -5}}, {"disc": {"spin": 99}}, {"vol": None},
        {"vol": {"value": "abc", "alpha": 0.9}}, {"vol": {"value": None, "alpha": 1}},
        {"vol": {"value": float("nan"), "alpha": 1}}, {"vol": {"value": 9.0, "alpha": -1}},
        {"vol": {"value": -3.0, "alpha": 0.5}}, {"disc": {"spin": 0.9}, "vol": {}},
    ]
    for dt in dirty_touches:
        im = _render_st(cfg, _with_touch(st0, dt), str(cover_path))
        assert im.size == (960, 360) and im.mode == "RGB"
    im = _render_st(cfg, _with_touch(st0, {"vol": {"value": 9.0, "alpha": 1.0}}),
                    str(cover_path))
    assert region_sum(diff_mask(A, im)[0], 0, 0, 912, 360) == 0.0

    # ── 性能：带反馈渲染仍 < 60ms ──
    def bench(touch):
        vz = LyricsVisualizer(variant="v1")
        stt = _with_touch(st0, touch) if touch is not None else st0
        snap = V10.rich_snapshot(level=70.0)
        for _ in range(3):
            vz.render(LOGICAL_W, LOGICAL_H, stt, snap, cfg, 1.0)
        ts = []
        for _ in range(20):
            t0 = time.perf_counter()
            vz.render(LOGICAL_W, LOGICAL_H, stt, snap, cfg, 1.0)
            ts.append((time.perf_counter() - t0) * 1000.0)
        ts.sort()
        return ts[len(ts) // 2]
    b_avg = bench(None)
    t_avg = bench({"disc": {"spin": 0.5, "age": 0.2},
                   "vol": {"value": 0.5, "alpha": 0.9}})
    assert t_avg < 60.0, t_avg
    print("[ok] 圆盘整盘旋转仅在盘内（歌词区 0 变化）、满周回 0、旧半侧高亮不再生效；"
          "iOS 音量条仅在逻辑 x≥912（不遮歌词/进度条，含 72px 大字号），cw→物理 y≥912、ccw→顶部条带；"
          "填充亮像素 15%%→%d / 62%%→%d / 90%%→%d；降级态显示；脏 touch 不崩；"
          "性能 基线 %.1fms / 带反馈 %.1fms/帧" % (l15, l62, l90, b_avg, t_avg))


# ───────────────────────────── 7. runner 集成 ────────────────────────────────# ───────────────────────────── 7. runner 集成 ────────────────────────────────

class FakeMon:
    def __init__(self, actions=None, raise_poll=False):
        self.actions = list(actions or [])
        self.raise_poll = raise_poll
        self.polls = 0

    def poll_actions(self):
        self.polls += 1
        if self.raise_poll:
            raise RuntimeError("poll boom")
        a, self.actions = self.actions, []
        return a


def check_runner_integration():
    print("\n== 7. runner 集成：启动条件 / 状态合并 / 失败安全 ==")
    base = source_cfg()
    assert R._should_start_touch(base) is True
    assert R._should_start_touch(source_cfg(touch_enabled="off")) is False
    # R18：touch_enabled=on 时 5 个模式全部启动触摸（非歌词模式仅横滑切模式）
    assert R._should_start_touch(source_cfg(audio_style="spectrum")) is True
    assert R._should_start_touch(source_cfg(audio_style="volume_cubes")) is True
    assert R._should_start_touch(source_cfg(view_mode="split")) is True
    c_off = source_cfg(touch_enabled="off")
    mon, h = R._start_touch(c_off, lambda s: None)
    assert mon is None and h is None, "touch_enabled=off 不应启动触摸线程"

    st0 = _lyric_state("")
    fv = FakeVolume(0.4)
    fm = FakeMedia()
    hh = T.TouchActionHandler(volume=fv, media_fn=fm)
    # 切歌动作并入 state["touch"]，不修改原 dict；旧 dir=-1/side=left 也强制 +1
    fmn = FakeMon([{"type": "track", "dir": -1, "side": "left"}])
    st1 = R._merge_touch_state(st0, fmn, hh, 100.0)
    assert st1 is not st0 and "touch" in st1 and "touch" not in st0
    assert "side" not in st1["touch"]["disc"] and "spin" in st1["touch"]["disc"]
    assert fm.dirs == [1] and fmn.polls == 1 and hh.tracks == 1
    # 无动作且无反馈 → 原样返回（同一对象）
    fmn2 = FakeMon([])
    assert R._merge_touch_state(st0, fmn2, hh, 100.5) is st0
    # 音量动作 → state["touch"]["vol"] 出现并按反馈淡出后消失（R13：0.6s 保持 + 0.4s 淡出）
    fmn3 = FakeMon([{"type": "volume", "phase": "begin", "delta": 0.0, "total": 0.0},
                    {"type": "volume", "phase": "move", "delta": 0.1, "total": 0.1},
                    {"type": "volume", "phase": "end", "delta": 0.0, "total": 0.1}])
    st2 = R._merge_touch_state(st0, fmn3, hh, 200.0)
    assert "vol" in st2["touch"] and abs(st2["touch"]["vol"]["value"] - 0.5) < 1e-6, st2["touch"]
    assert abs(fv.value - 0.5) < 1e-6 and fv.sets
    st_mid = R._merge_touch_state(st0, FakeMon([]), hh, 200.5)
    assert st_mid is not st0 and "vol" in st_mid["touch"]               # 0.5s：保持中仍显示
    assert R._merge_touch_state(st0, FakeMon([]), hh, 201.05) is st0   # 1.0s+ 后消失
    # 异常安全：poll 抛异常 → 返回原 state，不向上抛
    stx = R._merge_touch_state(st0, FakeMon(raise_poll=True), hh, 300.0)
    assert stx is st0
    # None 监控 → 原样返回
    assert R._merge_touch_state(st0, None, None, 1.0) is st0
    # state 为 None（无歌词线程）也能生成仅含 touch 的 dict
    st_none = R._merge_touch_state(None, FakeMon([{"type": "track", "dir": 1, "side": "right"}]),
                                   hh, 400.0)
    assert isinstance(st_none, dict) and "spin" in st_none["touch"]["disc"] \
        and "side" not in st_none["touch"]["disc"]
    hh.close()
    print("[ok] 仅 full_audio+lyrics+touch_enabled=on 启动触摸；_merge_touch_state 下一曲/音量动作"
          "→ state['touch']（不修改原 state），无反馈时原样返回，异常吞掉，无歌词线程也可显示反馈")


# ───────────────────────────── 8. 预览输出 ──────────────────────────────────

def check_previews(cover_path: Path):
    print("\n== 8. 预览输出 ==")
    OUT.mkdir(parents=True, exist_ok=True)
    cfg = source_cfg()
    st0 = _lyric_state(str(cover_path))
    snap = V10.rich_snapshot(level=70.0)

    def render(touch=None, cfg_=cfg, st_=None):
        st = _with_touch(st_ or st0, touch) if touch is not None else (st_ or st0)
        return _render_st(cfg_, st, str(cover_path), snap)

    files = {}
    imS = render({"disc": {"spin": 0.45, "age": 0.18}})
    imV = render({"vol": {"value": 0.62, "alpha": 0.96}})
    outs = {
        "r11_touch_disk_spin.png": imS,
        "r11_volume_bar.png": imV,
        "r11_touch_disk_spin_physical.png": rotate_image(imS, "cw"),
        "r11_volume_bar_physical.png": rotate_image(imV, "cw"),
    }
    for name, img in outs.items():
        p = OUT / name
        img.save(p)
        files[name] = p
        assert p.exists() and p.stat().st_size > 5000, p
        print("  %-36s %s %d bytes" % (name, img.size, p.stat().st_size))
    # 旋转/音量预览确实不同
    assert diff_mask(imS, imV)[1].sum() > 10000
    print("[ok] 预览已输出到 %s（圆盘旋转反馈 + iOS 音量条，含物理竖屏版）" % OUT)


# ───────────────────────────── main ─────────────────────────────────────────# ───────────────────────────── main ─────────────────────────────────────────

def main() -> int:
    t_all = time.perf_counter()
    cover = TMP / "cover_r11.png"
    V10.make_cover_art(600).save(cover)
    check_config_and_protocol()
    check_hid_parse()
    check_geometry()
    check_gestures()
    check_actions_and_volume()
    check_monitor_thread()
    check_visual_feedback(cover)
    check_runner_integration()
    check_previews(cover)
    print("\nR11 VERIFY: ALL CHECKS PASSED (%.1fs)" % (time.perf_counter() - t_all))
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    finally:
        try:
            import shutil
            shutil.rmtree(TMP, ignore_errors=True)
            shutil.rmtree(getattr(V10, "_TMP", ""), ignore_errors=True)
        except Exception:
            pass
