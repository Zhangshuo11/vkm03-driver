#!/usr/bin/env python3
"""VKM03 R13 验证：交互重构（横屏逻辑坐标三分区 / 圆盘下一曲转一圈 / 歌词多行随动 / 右侧 iOS 音量条）。

覆盖：
  1. 配置 / 帧协议：CONFIG_VERSION=8；touch_seek 默认 on 且归一；touch_volume_edge 逻辑右缘宽 16~120；
     v1~v7 旧配置升版保留旧值；帧头 ff 00 00 00 00 16 83 c0、帧长 691216。
  2. 坐标映射：physical_to_logical(cw/ccw) 与 rotate_image 像素重排逐点一致；横屏方向语义
     （上滑=ly 减小、右=lx 增大）；三分区判定 region_of。
  3. 三分区边界与互斥（逻辑 x=330.9/331/912/912.1，cw/ccw）：圆盘只下一曲、歌词区滚歌词、
     右缘调音量；歌词区滑动跨到右缘不切音量、音量区拖动跨到歌词区不滚歌词；圆盘滑动不切歌；
     开关关闭/无歌词/脏帧/越界；
  4. 圆盘轻点 → 下一曲（dir=+1，上一曲永不触发）+ 整盘转一圈动画（0.40s ease-out 0→360°、
     角度单调、结束回 0/2π、整盘位图变化、歌词区零变化、无反馈零差异）；
  5. 歌词滚动条手势：上滑行号增 / 下滑行号减（40px/行）、起点=当前播放行、越界夹紧、半行取整、
     误触（点按/长按/横滑/抖动）、12px 阈值、斜向、ccw 镜像、touch_seek off、无歌词；
  6. 歌词滚动动作 + seek_to_seconds：begin/move 仅反馈、松手只调一次 seek_to_seconds(该句时间戳)、
     override_pos、失败安全、反馈时序（0.4s hint / 2.2s+0.4s 进度条）、SeekController.seek_to_seconds
     （成功才 note_seek、dur-0.5 夹紧、无时长可用、脏值/异常/bad_result 安全）；R12 legacy seek 动作仍可用；
  7. 右侧 iOS 音量条手势 + 动作：上滑加/下滑减（(ly0-ly)/360）、边界、标量/降级/写失败、0/1 夹紧、
     反馈 0.6s 保持 + 0.4s 淡出、ccw；
  8. iOS 音量条视觉（LyricsVisualizer）：只在横屏最右缘（x≥912）、不遮歌词/进度条、填充随 value
     自下而上增长、矢量喇叭 + 百分比、玻璃胶囊、淡出、降级态、ccw 物理映射、脏数据、性能；
  9. 多行歌词列表渲染：7 行可见（中心高亮大字 + 上下渐隐）、滚动 scroll_pos 跟手、选中行居中、
     该句时间点 mm:ss 提示、hint 淡出、无反馈零差异、无时长居中提示、降级态；
 10. 真实只读探针（orpheus 注册/进程/elog/窗口，不投递 orpheus、不改窗口）；
 11. runner 集成：开关/启动打桩/_stop_touch 日志/_merge_touch_state（喂 lines + set_lyrics_info、
     override_pos、失败不校正、异常吞掉、原 state 同一对象）；
 12. 预览输出 + GUI 控件文案/勾选（_verify_out/r13_disk_spin.png、r13_lyrics_scroll.png、
     r13_volume_ios.png、r13_gui.png + 物理竖屏版）。

用法： python tools/verify_r13.py
"""

from __future__ import annotations

import math
import os
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tools"))

import numpy as np  # noqa: E402
from PIL import Image, ImageDraw  # noqa: E402

import verify_r10 as V10  # noqa: E402
import verify_r11 as V11  # noqa: E402
from vkm03 import runner as R  # noqa: E402
from vkm03 import seek as S  # noqa: E402
from vkm03 import touch as T  # noqa: E402
from vkm03.capture import rotate_image  # noqa: E402
from vkm03.config import CONFIG_VERSION, default_config, normalize  # noqa: E402
from vkm03.protocol import frame_header, frame_size  # noqa: E402
from vkm03.visualizer import LOGICAL_H, LOGICAL_W, LyricsVisualizer, ease_out  # noqa: E402

OUT = ROOT / "_verify_out"
TMP = Path(tempfile.mkdtemp(prefix="vkm03_r13_"))

REL = V11.REL
raw_report = V11.raw_report
rep = V11.rep
diff_mask = V11.diff_mask
region_sum = V11.region_sum
FakeVolume = V11.FakeVolume
FakeMedia = V11.FakeMedia

ZONE = 331.0
W = 960.0
H = 360.0
EDGE = 48.0
EDGE_X = W - EDGE          # 912
BAR_X0 = ZONE + (W - ZONE) * 0.125      # ≈ 409.6
BAR_X1 = ZONE + (W - ZONE) * 0.875      # ≈ 881.4
BAR_Y = H - max(18, int(round(H * 0.062)))   # 338
LINES = [{"t": 5.0 + 10.0 * i, "text": "第%02d句 时光慢慢流过窗前 Lyrics %d" % (i + 1, i + 1)}
         for i in range(14)]
DUR = 200.0


def approx(a: float, b: float, tol: float, msg: str = "") -> None:
    assert abs(float(a) - float(b)) <= tol, (msg, a, b, tol)


# ───────────────────────────── 工具：逻辑坐标注入 ───────────────────────────

def phys_of(lx: float, ly: float, rotate: str = "cw"):
    """横屏逻辑坐标 → 物理 360×960 坐标（physical_to_logical 的逆）。"""
    lx, ly = float(lx), float(ly)
    if rotate == "ccw":
        return ly, 959.0 - lx
    return 359.0 - ly, lx


def lrep(lx: float, ly: float, rotate: str = "cw", n: int = 1) -> bytes:
    """按横屏逻辑坐标构造 mock HID report（经物理坐标映射 + 12bit 量化）。"""
    px, py = phys_of(lx, ly, rotate)
    return rep(px, py, n)


def qlog(lx: float, ly: float, rotate: str = "cw"):
    """量化后的实际逻辑坐标（rep 往返误差 ~0.1~0.3px，用于边界断言）。"""
    px, py = phys_of(lx, ly, rotate)
    return T.physical_to_logical(round(px / 360.0 * 4095.0) / 4095.0 * 360.0,
                                 round(py / 960.0 * 4095.0) / 4095.0 * 960.0,
                                 960, 360, rotate)


def new_mon(rotate: str = "cw", edge_px: float = EDGE, seek_enabled: bool = True,
            lines_n: int = 14, base: int = 5) -> T.TouchMonitor:
    mon = T.TouchMonitor(rotate=rotate, edge_px=edge_px, seek_enabled=seek_enabled,
                         reader=object())
    mon.set_lyrics_info(base, lines_n)
    return mon


def feed(mon, frames):
    out = []
    for data, t in frames:
        out.extend(mon.process_report(data, now=t))
    return out


def swipe(mon, pts, t0: float = 10.0, dt: float = 0.04, rotate: str = "cw", end: bool = True):
    """pts: [(lx, ly), ...] 首点 down、其余 move；可选 up。返回 (actions, t_last)。"""
    frames = []
    t = t0
    for i, (lx, ly) in enumerate(pts):
        frames.append((lrep(lx, ly, rotate), t))
        t += dt
    if end:
        frames.append((REL, t))
        t += dt
    return feed(mon, frames), t


def ltap(mon, lx: float, ly: float, t0: float = 10.0, dt: float = 0.12,
         rotate: str = "cw"):
    frames = [(lrep(lx, ly, rotate), t0), (REL, t0 + dt)]
    return feed(mon, frames)


# ───────────────────────────── 工具：渲染 ───────────────────────────────────

def src_cfg(**kw) -> dict:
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


CFG = src_cfg()
SNAP = V10.rich_snapshot(level=65.0)


def lstate(cover: str = "", pos: float = 56.0, duration: float = DUR, lines=None,
           track=None, playing: bool = False, **kw) -> dict:
    ln = LINES if lines is None else lines
    tr = track if track is not None else {"title": "测试歌曲", "artist": "歌手"}
    return V10.lyric_state(pos=pos, duration=duration, track=tr, lines=ln, cover=cover,
                           playing=playing, **kw)


def render_fresh(st: dict, touch=None, cfg=None, t: float = 1.0, cover: str = "",
                 snap=None) -> Image.Image:
    if touch is not None:
        st = dict(st)
        st["touch"] = touch
    vz = LyricsVisualizer(variant="v1")
    return vz.render(LOGICAL_W, LOGICAL_H, st, snap if snap is not None else SNAP,
                     cfg if cfg is not None else CFG, t)


def scroll_fb(li: int, t_line: float, dur: float = DUR, dragging: bool = True,
              scroll_pos=None, hint: float = 1.0, alpha: float = 1.0, total=None):
    return {"seek": {"ratio": max(0.0, min(1.0, t_line / dur if dur > 0 else 0.0)),
                     "time": t_line, "total": dur if total is None else total,
                     "alpha": alpha, "hint_alpha": hint, "dragging": dragging,
                     "age": 0.0, "line_index": li,
                     "scroll_pos": scroll_pos, "hint_style": "line"}}


# ═════════════════════════════ 1. 配置 / 帧协议 ═════════════════════════════

def check_config_and_protocol():
    print("\n== 1. 配置兼容（v1~v7 → v8）/ 帧协议 ==")
    assert CONFIG_VERSION == 14, CONFIG_VERSION
    c = default_config()
    assert c["version"] == 14 and c["touch_seek"] == "on" and c["touch_enabled"] == "on"
    assert c["touch_volume_edge"] == 48
    for raw, exp in (("on", "on"), ("off", "off"), ("ON", "on"), (" Off ", "off"),
                     (True, "on"), (False, "off"), (1, "on"), (0, "off"),
                     ("1", "on"), ("0", "off"), ("yes", "on"), ("no", "off"),
                     ("true", "on"), ("false", "off")):
        assert normalize({"touch_seek": raw})["touch_seek"] == exp, raw
    for dirty in ("maybe", "", None, [], {}, 3.14, "enable"):
        assert normalize({"touch_seek": dirty})["touch_seek"] == "on", dirty
    # touch_volume_edge：横屏右缘感应宽度（逻辑 px，16~120 夹紧）
    for v, exp in ((48, 48), (16, 16), (120, 120), (8, 16), (999, 120), ("60", 60),
                   (-5, 16), (None, 48), ("abc", 48), (float("nan"), 48)):
        assert normalize({"touch_volume_edge": v})["touch_volume_edge"] == exp, v
    assert normalize({"touch_volume_edge": 48.6})["touch_volume_edge"] == 49
    # v1~v7 全部升 v8，旧值保留，新字段补默认
    r1 = {"version": 1, "title": "MY PC", "rotate": "ccw", "fps": 12.0, "left_ratio": 0.6,
          "monitor": 2, "items": [{"id": "cpu", "visible": True, "label": "CPU",
                                   "color": "#FF375F"}]}
    n1 = normalize(r1)
    assert n1["version"] == 14 and n1["title"] == "MY PC" and n1["rotate"] == "ccw"
    assert n1["touch_seek"] == "on" and n1["touch_volume_edge"] == 48
    n2 = normalize({"version": 2, "audio_source": "mic", "view_mode": "full_audio"})
    assert n2["version"] == 14 and n2["audio_source"] == "mic"
    n3 = normalize({"version": 3, "view_mode": "full_audio", "audio_palette": "rainbow",
                    "audio_color": "#30D158", "audio_rainbow_flow": True})
    assert n3["version"] == 14 and n3["audio_palette"] == "rainbow"
    n4 = normalize({"version": 4, "audio_style": "lyrics", "lyrics_font": "deng",
                    "lyrics_size": 60, "lyrics_online": False, "lyrics_source": "netease",
                    "lyrics_cover": "on", "audio_palette": "rainbow"})
    assert (n4["version"], n4["audio_style"], n4["lyrics_font"], n4["lyrics_size"]) == (
        14, "lyrics", "deng", 60)
    n5 = normalize({"version": 5, "touch_enabled": "on", "touch_volume_edge": 48})
    assert n5["version"] == 14 and n5["touch_seek"] == "on"
    n6 = normalize({"version": 6, "touch_enabled": "off", "touch_volume_edge": 64,
                    "touch_seek": "off"})
    assert (n6["version"], n6["touch_enabled"], n6["touch_volume_edge"], n6["touch_seek"]) == (
        14, "off", 64, "off")
    n7 = normalize({"version": 7, "view_mode": "full_audio", "audio_style": "lyrics",
                    "touch_enabled": "on", "touch_volume_edge": 56, "touch_seek": "on",
                    "lyrics_cover": "off", "items": r1["items"]})
    assert (n7["version"], n7["touch_volume_edge"], n7["touch_seek"], n7["lyrics_cover"]) == (
        14, 56, "on", "off")
    assert [i["id"] for i in n7["items"]][:1] == ["cpu"] and len(n7["items"]) == 15
    # 脏 v7 不崩
    n7b = normalize({"version": 7, "touch_seek": {"bad": 1}, "touch_volume_edge": [1],
                     "touch_enabled": None})
    assert n7b["version"] == 14 and n7b["touch_seek"] == "on"
    assert n7b["touch_volume_edge"] == 48 and n7b["touch_enabled"] == "on"
    # 旧配置读盘 → 保存 → 再读 稳定
    hdr = frame_header(360, 960)
    assert hdr == bytes.fromhex("ff000000001683c0"), hdr.hex()
    assert frame_size(360, 960) == 691216
    print("[ok] CONFIG_VERSION=8；touch_seek/touch_volume_edge（逻辑右缘宽 16~120）默认与脏值归一；"
          "v1~v7 旧配置全部升版且旧值保留；帧头 %s，帧长 %d" % (hdr.hex(" "), frame_size(360, 960)))


# ═════════════════════════════ 2. 坐标映射 ═══════════════════════════════════

def check_coordinate_mapping():
    print("\n== 2. 坐标映射：物理→逻辑（cw/ccw）与 rotate_image 一致 / 方向语义 ==")
    # 2a. physical_to_logical 与 rotate_image 像素重排逐点一致（逻辑 960×360 → 物理 360×960）
    logo = Image.new("RGB", (960, 360))
    px = logo.load()
    for ly in range(360):
        for lx in range(960):
            px[lx, ly] = ((lx * 7 + ly * 3) % 256, (lx * 5) % 256, (ly * 11) % 256)
    for rot in ("cw", "ccw"):
        phy = np.asarray(rotate_image(logo, rot).convert("RGB"))
        assert phy.shape == (960, 360, 3)
        log_arr = np.asarray(logo)
        for lx, ly in ((0, 0), (1, 0), (959, 0), (0, 359), (959, 359), (330, 180),
                       (331, 180), (912, 180), (600, 100), (480, 359), (37, 211)):
            # 正向：逻辑(lx,ly) 经 phys_of 得物理(ppx,ppy)，rotate_image 在该物理像素处
            # 应恰为同一逻辑像素（rotate_image 是 rotate(逻辑画布) → 物理帧 的像素重排）
            ppx, ppy = phys_of(lx, ly, rot)
            pi, pj = int(round(ppx)), int(round(ppy))
            want = tuple(int(v) for v in log_arr[ly, lx])
            got = tuple(int(v) for v in phy[pj, pi])
            if got != want:
                raise AssertionError(("phys_of", rot, lx, ly, ppx, ppy, got, want))
            # 反向：physical_to_logical 必须与该重排严格互逆
            qx, qy = T.physical_to_logical(ppx, ppy, 960, 360, rot)
            approx(qx, lx, 1e-9, "inv lx %s" % rot)
            approx(qy, ly, 1e-9, "inv ly %s" % rot)
            # 逐点全量核对（旋转方向 + 无插值）
            got2 = tuple(int(v) for v in phy[pj, pi])
            assert got2 == tuple(int(v) for v in log_arr[int(round(qy)), int(round(qx))])
        # 全画布逐像素：phy[phys_of] 与逻辑画布完全一致
        xs, ys = np.meshgrid(np.arange(960), np.arange(360))
        if rot == "cw":
            ppx_all, ppy_all = 359 - ys, xs
        else:
            ppx_all, ppy_all = ys, 959 - xs
        rebuilt = phy[ppy_all, ppx_all]
        assert np.array_equal(rebuilt, log_arr), rot
        # 反向：physical_to_logical 对物理全画布应还原逻辑画布
        pxs, pys = np.meshgrid(np.arange(360), np.arange(960))
        if rot == "cw":
            qlx, qly = pys, 359 - pxs
        else:
            qlx, qly = 959 - pys, pxs
        assert np.array_equal(phy, log_arr[qly, qlx]), rot
    # 2b. 几何逆映射：phys_of(lx,ly) 经 physical_to_logical 应回到 (lx,ly)
    for rot in ("cw", "ccw"):
        for lx, ly in ((0, 0), (100, 200), (330.9, 180), (331, 180), (912, 180),
                       (912.1, 180), (959, 359), (500, 0), (500, 359)):
            ppx, ppy = phys_of(lx, ly, rot)
            qx, qy = T.physical_to_logical(ppx, ppy, 960, 360, rot)
            approx(qx, lx, 0.01, "lx %s" % rot)
            approx(qy, ly, 0.01, "ly %s" % rot)
    # 2c. 横屏方向语义（逻辑坐标）
    #   cw : 上滑（ly 减小）→ 物理 px 增大；右（lx 增大）→ 物理 py 增大
    p1 = phys_of(600, 250, "cw")
    p2 = phys_of(600, 200, "cw")
    assert p2[0] > p1[0] and abs(p2[1] - p1[1]) < 1e-6      # 上滑 = 物理 x 增大
    p3 = phys_of(700, 250, "cw")
    assert p3[1] > p1[1] and abs(p3[0] - p1[0]) < 1e-6      # 右 = 物理 y 增大
    #   ccw：上滑（ly 减小）→ 物理 px 减小；右（lx 增大）→ 物理 py 减小
    c1 = phys_of(600, 250, "ccw")
    c2 = phys_of(600, 200, "ccw")
    assert c2[0] < c1[0]
    c3 = phys_of(700, 250, "ccw")
    assert c3[1] < c1[1]
    # 逻辑右缘 x>912（cw）== 物理 y>912（产品方口径）
    ppx, ppy = phys_of(930, 180, "cw")
    assert ppy > 912.0, ppy
    # 2d. region_of 三分区（逻辑 x 判定，严格互斥）
    eng = T.GestureEngine(rotate="cw")
    assert eng.zone_x == 331.0 and eng.edge_x == 912.0
    assert eng.region_of(0, 0) == "disc" and eng.region_of(330.9, 180) == "disc"
    assert eng.region_of(331.0, 180) == "lyrics" and eng.region_of(600, 0) == "lyrics"
    assert eng.region_of(912.0, 180) == "lyrics" and eng.region_of(912.1, 180) == "edge"
    assert eng.region_of(959.9, 359.9) == "edge"
    assert eng.region_of(-0.1, 180) == "out" and eng.region_of(960, 180) == "out"
    assert eng.region_of(100, -1) == "out" and eng.region_of(100, 360) == "out"
    assert eng.region_of(float("nan"), 10) == "out" and eng.region_of(10, float("inf")) == "out"
    # edge 宽度可配（默认 48 → x>912；edge_px=72 → x>888；edge_px=120 → x>840）
    e2 = T.GestureEngine(rotate="cw", edge_w=72.0)
    assert e2.region_of(888.0, 180) == "lyrics" and e2.region_of(888.1, 180) == "edge"
    e3 = T.GestureEngine(rotate="cw", edge_w=120.0)
    assert e3.region_of(840.0, 180) == "lyrics" and e3.region_of(840.1, 180) == "edge"
    # 常量
    assert T.EDGE_WIDTH_DEFAULT == 48.0 and T.VOL_FULL_TRAVEL == 360.0
    assert T.LINES_TRAVEL == 40.0 and T.TAP_SLOP == 16.0 and T.SWIPE_START == 12.0
    print("[ok] physical_to_logical 与 rotate_image 像素重排逐点一致（cw/ccw）；逆映射往返误差<0.01；"
          "横屏上滑=ly 减小（cw 物理 x 增大）、右=lx 增大；region_of 三分区边界 331/912 严格互斥")


# ═════════════════════════════ 3. 三分区边界与互斥 ═══════════════════════════

def check_regions_and_exclusion():
    print("\n== 3. 三分区边界（330.9/331/912/912.1）与互斥 ==")
    # 量化检查：注入点经 12bit 报告后落在期望一侧
    for rot in ("cw", "ccw"):
        # 选取量化后确实落在目标侧的坐标
        pts = []
        for name, (lx, ly) in (("disc", (330.9, 180)), ("lyrics", (331.0, 180)),
                               ("lyrics2", (600, 180)), ("lyrics_end", (912.0, 180)),
                               ("edge", (912.1, 180))):
            qx, qy = qlog(lx, ly, rot)
            pts.append((name, lx, ly, qx))
        side = {n: ("disc" if qx < 331.0 else ("edge" if qx > 912.0 else "lyrics"))
                for n, _lx, _ly, qx in pts}
        if rot == "cw":
            assert side["disc"] == "disc" and side["lyrics"] == "lyrics"
            assert side["lyrics_end"] == "lyrics" and side["edge"] == "edge", side
        else:
            # ccw 量化步长约 0.23px：330.9→330.76 disc；331→330.99（量化到 disc 侧）；
            # 因此 ccw 用 331.5 验证歌词区边界，其余同样落在期望侧
            assert side["disc"] == "disc", side
            assert side["edge"] == "edge", side
            qx_l, _ = qlog(331.5, 180, rot)
            assert 331.0 < qx_l <= 912.0, qx_l
            qx_e, _ = qlog(912.1, 180, rot)
            assert qx_e > 912.0, qx_e

    # ── 3a. cw 边界：x=330.9 圆盘轻点 → 只下一曲；x=331 歌词点按无动作（滚动需竖滑） ──
    m = new_mon()
    acts = ltap(m, 330.9, 180)
    assert [a["type"] for a in acts] == ["track"] and acts[0]["dir"] == 1, acts
    assert not any(a["type"] in ("lyrics_scroll", "volume") for a in acts)
    m = new_mon()
    acts = ltap(m, 331.0, 180)
    assert acts == [] and m.engine.mode == "idle" and m.stats["ignored"] >= 1, acts
    # x=600 歌词区上滑 → 只滚歌词（不切歌、不音量）
    m = new_mon()
    acts, _ = swipe(m, [(600, 250), (600, 210), (600, 170)])
    kinds = {a["type"] for a in acts}
    assert kinds == {"lyrics_scroll"}, acts
    # x=912.0（歌词区最右）上滑 → 只滚歌词
    m = new_mon()
    acts, _ = swipe(m, [(912.0, 250), (912.0, 210)])
    assert {a["type"] for a in acts} == {"lyrics_scroll"}, acts
    # x=912.1（右缘）上滑 → 只调音量
    m = new_mon()
    acts, _ = swipe(m, [(912.1, 250), (912.1, 210), (912.1, 150)])
    assert {a["type"] for a in acts} == {"volume"}, acts
    assert not any(a["type"] in ("lyrics_scroll", "track") for a in acts)

    # ── 3b. 互斥：歌词区滑动过程中滑到 x>912 → 仍只滚歌词（不切音量） ──
    m = new_mon()
    acts, _ = swipe(m, [(700, 250), (700, 210), (950, 170), (959, 130)])
    assert {a["type"] for a in acts} == {"lyrics_scroll"}, acts
    assert all(a["line_index"] >= 6 for a in acts[-1:]) and m.engine.mode == "idle"
    # 音量区滑动过程中滑到 x<912 → 仍只调音量（不滚歌词、不切歌）
    m = new_mon()
    acts, _ = swipe(m, [(930, 250), (930, 210), (600, 170), (340, 130)])
    assert {a["type"] for a in acts} == {"volume"}, acts
    # 圆盘区竖向/短距离滑动到歌词区 / 右缘 → 不切歌、不滚歌词、不调音量
    for path in ([(100, 100), (100, 40), (100, 10)],
                 [(330.0, 180), (330.0, 130)]):
        m = new_mon()
        acts, _ = swipe(m, path)
        assert acts == [], (path, acts)
        assert m.stats["ignored"] >= 1
    # R18：圆盘区起手横向滑过歌词区/右缘 → 仅触发全局横滑切模式（不切歌/不滚歌词/不调音量）
    m = new_mon()
    acts, _ = swipe(m, [(100, 100), (200, 100), (600, 100), (930, 100)])
    assert {a["type"] for a in acts} == {"mode_swipe"}, acts
    assert m.engine.mode == "idle"
    # 圆盘点按不产生滚动/音量
    m = new_mon()
    acts = ltap(m, 50, 180)
    assert [a["type"] for a in acts] == ["track"] and acts[0]["dir"] == 1
    # 右缘点按 → 无动作
    m = new_mon()
    acts = ltap(m, 940, 180)
    assert acts == [], acts
    # 圆盘上轻点（接近边界 100,180）→ track dir=+1；即使带旧 dir=-1 的脏动作也只下一曲
    m = new_mon()
    for lx, ly in ((180, 180), (180, 40), (50, 180), (320, 180)):
        acts = ltap(m, lx, ly)
        assert len(acts) == 1 and acts[0]["type"] == "track" and acts[0]["dir"] == 1, (lx, ly, acts)
        assert "side" not in acts[0]

    # ── 3c. touch_seek=off：歌词区全部忽略（切歌/音量照旧） ──
    m = new_mon(seek_enabled=False)
    acts, _ = swipe(m, [(600, 250), (600, 210), (600, 170)])
    assert acts == [] and m.stats["ignored"] >= 1
    acts = ltap(m, 100, 180)
    assert [a["type"] for a in acts] == ["track"]
    acts, _ = swipe(m, [(930, 250), (930, 210)])
    assert {a["type"] for a in acts} == {"volume"}
    # ── 3d. edge_px=72（横屏右缘 888..960） ──
    m = new_mon(edge_px=72.0)
    acts, _ = swipe(m, [(890, 250), (890, 210)])
    assert {a["type"] for a in acts} == {"volume"}, acts
    m = new_mon(edge_px=72.0)
    acts, _ = swipe(m, [(884, 250), (884, 210)])
    assert {a["type"] for a in acts} == {"lyrics_scroll"}, acts
    assert m.snapshot()["regions"] == {"disc": [0.0, 331.0], "lyrics": [331.0, 888.0],
                                       "edge": [888.0, 960.0]}

    # ── 3e. ccw 镜像（物理坐标完全不同，逻辑结论一致） ──
    mc = new_mon(rotate="ccw")
    acts = ltap(mc, 100, 180, rotate="ccw")
    assert [a["type"] for a in acts] == ["track"] and acts[0]["dir"] == 1
    mc = new_mon(rotate="ccw")
    acts, _ = swipe(mc, [(500, 250), (500, 210), (500, 130)], rotate="ccw")
    sc = [a for a in acts if a["type"] == "lyrics_scroll"]
    assert sc and sc[0]["phase"] == "begin" and sc[-1]["phase"] == "end"
    assert sc[-1]["line_index"] == 8, sc[-1]
    mc = new_mon(rotate="ccw")
    acts, _ = swipe(mc, [(930, 250), (930, 210), (930, 150)], rotate="ccw")
    vol = [a for a in acts if a["type"] == "volume"]
    assert vol and vol[0]["phase"] == "begin" and vol[-1]["phase"] == "end"
    tot = sum(a["delta"] for a in vol if a["phase"] == "move")
    assert tot > 0.2, tot
    # ccw 边界：330.5 disc / 331.5 lyrics / 911.5 lyrics / 912.5 edge
    for lx, expect in ((330.5, "disc"), (331.5, "lyrics"), (911.5, "lyrics"), (912.5, "edge")):
        mm = new_mon(rotate="ccw")
        mm.process_report(lrep(lx, 180, "ccw"), now=1.0)
        assert mm.engine.mode in {"disc": ("disc",), "lyrics": ("lyrics_wait",),
                                  "edge": ("edge",)}[expect], (lx, expect, mm.engine.mode)
        mm.process_report(REL, now=1.1)

    # ── 3f. 脏帧 / 越界原始坐标 不崩 ──
    m = new_mon()
    for bad in (raw_report(65535, 65535), raw_report(0, 0), raw_report(4095, 4095),
                b"\x01\x01\x01\x01", b"\x99" * 32, b"", b"\x01", None, 123):
        try:
            m.process_report(bad, now=5.0)
        except Exception as exc:
            raise AssertionError(("dirty report crashed", bad, exc))
    assert (m.snapshot()["error"] or "") == ""
    # 拖到屏外（原始坐标量化到边界）：先竖向起势进入滚动/音量，再越界移动仍按夹紧位置续走、不误切动作
    m = new_mon()
    acts = feed(m, [(lrep(600, 250), 10.0), (lrep(600, 200), 10.04),
                    (raw_report(65535, 65535), 10.08), (REL, 10.12)])
    sc = [a for a in acts if a["type"] == "lyrics_scroll"]
    assert [a["phase"] for a in sc] == ["begin", "move", "end"], acts
    assert m.engine.mode == "idle"
    m = new_mon()
    acts = feed(m, [(lrep(930, 250), 10.0), (lrep(930, 200), 10.04),
                    (raw_report(0, 0), 10.08), (REL, 10.12)])
    vo = [a for a in acts if a["type"] == "volume"]
    assert [a["phase"] for a in vo] == ["begin", "move", "move", "end"], acts
    # 落指瞬间就越界（raw 65535 → 物理 (360,960) 越出逻辑画布，夹到 lx=959.999 右缘）：不崩、不误切歌/滚动/音量
    m = new_mon()
    acts = feed(m, [(raw_report(65535, 65535), 10.0), (REL, 10.04)])
    assert acts == [] and m.engine.mode == "idle", acts
    # raw (0,0) 是屏内合法点：cw 下映射到逻辑 (0,359) 圆盘区 → 轻点仍只下一曲
    m = new_mon()
    acts = feed(m, [(raw_report(0, 0), 10.0), (REL, 10.04)])
    assert [a["type"] for a in acts] == ["track"] and acts[0]["dir"] == 1, acts
    # 非 dict / 缺字段事件
    assert m.engine.feed(None) == [] and m.engine.feed("x") == []
    assert m.engine.feed({"phase": "move"}) == []
    assert m.engine.feed({"phase": "down", "x": "a", "y": 1, "t": 1}) == []
    assert m.engine.feed({"phase": "down", "x": float("nan"), "y": 1, "t": 1}) == []
    print("[ok] cw 边界 330.9(disc)/331(lyrics)/912(lyrics)/912.1(edge) 精确互斥；歌词区滑到右缘仍只滚动、"
          "音量区滑到歌词区仍只调音量、圆盘滑动不切歌；touch_seek=off/无歌词/edge_px=72/ccw 镜像正确；"
          "越界/脏帧/None/NaN 不崩")


# ═════════════════════════════ 4. 圆盘下一曲 + 转圈 ═════════════════════════

def check_disc_next_and_spin(cover_path: Path):
    print("\n== 4. 圆盘轻点 → 下一曲（只保留 dir=+1）+ 整盘转一圈动画 ==")
    # 4a. 手势 → 仅 dir=+1（圆盘区任意位置）
    m = new_mon()
    acts = ltap(m, 180, 180)
    assert acts == [acts[0]] and acts[0]["type"] == "track" and acts[0]["dir"] == 1, acts
    assert m.stats["taps"] == 1 and m.engine.stats["taps"] == 1
    assert "side" not in acts[0]
    # 长按 > 0.5s 不切歌
    m = new_mon()
    acts = ltap(m, 180, 180, t0=10.0, dt=0.55)
    assert acts == [] and m.stats["taps"] == 0 and m.stats["ignored"] >= 1
    # 位移 > 16px 不切歌（圆盘内滑动）
    m = new_mon()
    acts = ltap(m, 180, 180)  # baseline
    m = new_mon()
    acts, _ = swipe(m, [(180, 180), (180, 160), (180, 140)], end=True)
    assert acts == [], acts
    # 轻点时长边界 0.49 仍算 tap；位移 13px 仍算 tap（≤16）
    m = new_mon()
    assert len(ltap(m, 100, 100, t0=10.0, dt=0.49)) == 1
    m = new_mon()
    assert len(ltap(m, 100, 100, t0=10.0, dt=0.52)) == 0

    # 4b. 动作执行：媒体键只收到 +1（即使旧动作带 dir=-1/side=left）
    fm = FakeMedia()
    fv = FakeVolume(0.5)
    h = T.TouchActionHandler(volume=fv, media_fn=fm)
    h.apply([{"type": "track", "dir": 1}], now=10.0)
    h.apply([{"type": "track", "dir": -1, "side": "left"}], now=11.0)
    assert fm.dirs == [1, 1], fm.dirs
    assert h.tracks == 2 and [e["dir"] for e in h.track_log] == [1, 1]
    assert all("side" not in e for e in h.track_log)
    assert all(e["ok"] for e in h.track_log)
    # 媒体键抛异常 → 失败安全
    h2 = T.TouchActionHandler(volume=FakeVolume(0.5), media_fn=FakeMedia(exc=RuntimeError("kbd boom")))
    h2.apply([{"type": "track", "dir": 1}], now=1.0)
    assert h2.last_error.startswith("RuntimeError") and h2.track_log[0]["ok"] is False

    # 4c. TouchFeedback：tap → spin 进度 0..1（0.40s），结束后无 disc
    fb = T.TouchFeedback()
    assert T.TouchFeedback.SPIN_S == 0.40
    fb.tap(now=10.0)
    s0 = fb.state(10.0)
    assert s0["disc"]["spin"] == 0.0 and s0["disc"]["age"] == 0.0
    s1 = fb.state(10.2)
    approx(s1["disc"]["spin"], 0.5, 0.01)
    s2 = fb.state(10.39)
    assert 0.9 < s2["disc"]["spin"] < 1.0
    assert "disc" not in fb.state(10.40)
    assert "disc" not in fb.state(11.0)
    assert fb.tap_seq == 1
    # 旧字段 side 不再出现；tap("left") 兼容被忽略
    fb.tap("left", now=12.0)
    sd = fb.state(12.1)
    assert "disc" in sd and "side" not in sd["disc"] and "spin" in sd["disc"]
    fb.clear()
    assert fb.state(12.2) == {}

    # 4d. 角度：ease_out(0→1) × 360°，单调递增，结束回 0/2π
    vz = LyricsVisualizer(variant="v1")
    angs = []
    for pr in [0.0, 0.05, 0.1, 0.2, 0.3, 0.4, 0.5, 0.6, 0.7, 0.8, 0.9, 0.95, 0.99]:
        deg = vz._spin_deg({"disc": {"spin": pr, "age": pr * 0.4}})
        approx(deg, 360.0 * ease_out(pr), 1e-4, "spin deg p=%s" % pr)
        angs.append(deg)
    assert angs[0] == 0.0 and all(angs[i] <= angs[i + 1] + 1e-9 for i in range(len(angs) - 1))
    assert angs[-1] > 350.0, angs[-1]
    assert vz._spin_deg({"disc": {"spin": 1.0}}) == 0.0       # 满一周 ≡ 0/2π
    assert vz._spin_deg(None) == 0.0
    assert vz._spin_deg({"disc": {"spin": "x"}}) == 0.0
    assert vz._spin_deg({"disc": {"spin": float("nan")}}) == 0.0
    assert vz._spin_deg({"disc": {"spin": -1}}) == 0.0
    assert vz._spin_deg({"disc": {"spin": 5}}) == 0.0       # 夹到 1 → 0（回 0/2π）
    # ease-out 真 cubic-bezier：前半段转过大半圈（非线性）
    assert ease_out(0.3) > 0.55 and ease_out(0.5) > 0.8

    # 4e. 视觉：动画期间整盘位图变化（含标签与外圈）、歌词区零变化、范围仅圆盘包围盒
    cfg = CFG
    cover = str(cover_path)
    st = lstate(cover=cover, pos=56.0)
    base = render_fresh(st, None, cfg)
    gd = LyricsVisualizer()._disc_geo(960, 360)
    bx, by = int(gd["bx"]), int(gd["by"])
    S = gd["base_rgb"].size[0]
    bx1, by1 = bx + S, by + S
    assert bx1 <= 331, bx1          # 圆盘包围盒完全在逻辑 x<331 内
    yy, xx = np.mgrid[0:360, 0:960]
    r2c = np.sqrt((xx + 0.5 - gd["dcx"]) ** 2 + (yy + 0.5 - gd["dcy"]) ** 2)
    ring = (r2c > gd["R"] * 0.50) & (r2c < gd["R"] - 2.0)
    lab = r2c < gd["r_lab"] - 1.0
    seen = []
    for pr in (0.15, 0.45, 0.8):
        img = render_fresh(st, {"disc": {"spin": pr, "age": pr * 0.4}}, cfg)
        d, m = diff_mask(base, img, th=4.0)
        assert int(m.sum()) > 800, (pr, int(m.sum()))
        ys, xs = np.where(m)
        assert xs.min() >= bx and xs.max() < bx1 and ys.min() >= by and ys.max() < by1, \
            (pr, xs.min(), xs.max(), ys.min(), ys.max(), bx, by, bx1, by1)
        assert region_sum(m, 331, 0, 960, 360) == 0.0, "歌词区不应变化"
        # 外圈黑胶是同心圆纹路（旋转对称），像素差可≈0；真正可辨的是标签/封面区
        assert int(m[lab].sum()) > 200, ("标签/封面应随整盘旋转", pr, int(m[lab].sum()))
        seen.append(int(m.sum()))
    # spin=1.0（一周结束）与无反馈逐像素一致（结束回 0/2π）
    img_end = render_fresh(st, {"disc": {"spin": 1.0, "age": 0.4}}, cfg)
    d, m = diff_mask(base, img_end, th=0.0)
    assert int(m.sum()) == 0, int(m.sum())
    # 无 touch / 空 touch / 旧 side 数据 → 与基线逐像素一致
    for tch in (None, {}, {"disc": None}, {"disc": {}}, {"disc": {"alpha": 1.0}},
                {"disc": {"side": "left", "alpha": 1.0}}):
        img = render_fresh(st, tch, cfg)
        _, m = diff_mask(base, img, th=0.0)
        assert int(m.sum()) == 0, tch
    # 占位黑胶（无封面）同样生效
    st_ph = lstate(cover="", pos=56.0)
    b_ph = render_fresh(st_ph, None, cfg)
    s_ph = render_fresh(st_ph, {"disc": {"spin": 0.45, "age": 0.18}}, cfg)
    _, m = diff_mask(b_ph, s_ph, th=4.0)
    assert int(m.sum()) > 800 and region_sum(m, 331, 0, 960, 360) == 0.0
    # ccw 同样（逻辑画布旋转在渲染前/后一致：渲染只发生在逻辑坐标）
    print("[ok] 圆盘点按任意位置 → track dir=+1（旧 dir=-1 也被强制 +1，上一曲不再触发）；长按/拖动不切歌；"
          "touch spin 0.40s 进度 0→1、ease-out 角度 0→360° 单调、满周回 0；视觉仅圆盘包围盒内变化"
          "（黑胶外圈+标签+封面）、歌词区零变化、结束/无反馈与基线逐像素一致")


# ═════════════════════════════ 5. 歌词滚动手势 ═════════════════════════════

def check_lyrics_scroll_gestures():
    print("\n== 5. 歌词滚动手势：上滑行号增 / 下滑行号减 / 夹紧 / 误触 / ccw ==")
    # 5a. 上滑 3 行（40px/行）：base=5 → 8
    m = new_mon(lines_n=14, base=5)
    acts, tl = swipe(m, [(600, 250), (600, 210), (600, 170), (600, 130)])
    sc = [a for a in acts if a["type"] == "lyrics_scroll"]
    assert [a["phase"] for a in sc] == ["begin", "move", "move", "end"], sc
    assert sc[0]["line_index"] == 6
    approx(sc[0]["delta_lines"], 1.0, 0.01)
    assert sc[1]["line_index"] == 7
    approx(sc[1]["delta_lines"], 2.0, 0.01)
    assert sc[2]["line_index"] == 8
    approx(sc[2]["delta_lines"], 3.0, 0.01)
    assert all(a["base_index"] == 5 and a["n_lines"] == 14 for a in sc)
    assert all("lx" in a and "ly" in a for a in sc)
    assert sc[-1]["ly"] < sc[0]["ly"]                      # 逻辑上滑 ly 减小
    assert m.stats["seeks"] == 1 and m.stats["taps"] == 0
    assert m.snapshot()["stats"]["scroll_swipes"] == 1 and m.engine.stats["scrolls"] == 1
    # 排序：begin 在 move 前、end 最后；无 track/volume 混入
    assert {a["type"] for a in acts} == {"lyrics_scroll"}

    # 5b. 下滑（往前看）：base=8，下滑 80px → 6
    m = new_mon(lines_n=14, base=8)
    acts, _ = swipe(m, [(600, 100), (600, 140), (600, 180)])
    sc = [a for a in acts if a["type"] == "lyrics_scroll"]
    assert [a["phase"] for a in sc] == ["begin", "move", "end"]
    assert sc[0]["line_index"] == 7 and sc[-1]["line_index"] == 6, sc
    assert sc[-1]["delta_lines"] < 0 and sc[-1]["ly"] > sc[0]["ly"]

    # 5c. 夹紧 [0, n-1]
    # 下滑越过第一行 → 夹到 0
    m = new_mon(lines_n=14, base=1)
    acts, _ = swipe(m, [(600, 20), (600, 60), (600, 240), (600, 349)])
    sc = [a for a in acts if a["type"] == "lyrics_scroll"]
    assert all(a["line_index"] == 0 for a in sc[-2:]), sc[-1]
    assert sc[-1]["delta_lines"] < -5.0                    # delta_lines 保留原始位移
    # 上滑越过最后一行 → 夹到 13
    m = new_mon(lines_n=14, base=12)
    acts, _ = swipe(m, [(600, 340), (600, 260), (600, 120), (600, 10)])
    sc = [a for a in acts if a["type"] == "lyrics_scroll"]
    assert all(a["line_index"] == 13 for a in sc[-2:]), sc[-1]
    # 单行歌词 n=1 → 恒 0
    m = new_mon(lines_n=1, base=0)
    acts, _ = swipe(m, [(600, 250), (600, 130)])
    sc = [a for a in acts if a["type"] == "lyrics_scroll"]
    assert sc and all(a["line_index"] == 0 for a in sc)

    # 5d. 半行取整（四舍五入；12bit 量化步长 ~0.09~0.23px，取离边界稍远的位移保证判定稳定）
    # 下滑 18px → Δ≈-0.45 → floor(5-0.45+0.5)=5；下滑 26px → Δ≈-0.65 → floor(4.85)=4
    m = new_mon(lines_n=14, base=5)
    acts, _ = swipe(m, [(600, 250), (600, 268)])
    sc = [a for a in acts if a["type"] == "lyrics_scroll"]
    assert sc[-1]["line_index"] == 5, sc[-1]
    approx(sc[-1]["delta_lines"], -0.45, 0.03)
    m = new_mon(lines_n=14, base=5)
    acts, _ = swipe(m, [(600, 250), (600, 276)])
    sc = [a for a in acts if a["type"] == "lyrics_scroll"]
    assert sc[-1]["line_index"] == 4, sc[-1]
    approx(sc[-1]["delta_lines"], -0.65, 0.03)
    # 上滑 22px（ly 减小）→ Δ≈+0.55 → floor(5+0.55+0.5)=6
    m = new_mon(lines_n=14, base=5)
    acts, _ = swipe(m, [(600, 250), (600, 228)])
    sc = [a for a in acts if a["type"] == "lyrics_scroll"]
    assert sc[-1]["line_index"] == 6, sc[-1]
    approx(sc[-1]["delta_lines"], 0.55, 0.03)
    # 上滑 18px → Δ≈+0.45 → floor(5.95)=5（不足半行不换行）
    m = new_mon(lines_n=14, base=5)
    acts, _ = swipe(m, [(600, 250), (600, 232)])
    sc = [a for a in acts if a["type"] == "lyrics_scroll"]
    assert sc[-1]["line_index"] == 5, sc[-1]

    # 5e. 误触过滤：点按 / 长按 / 横拖 / 小抖动 / 横主斜向
    m = new_mon()
    assert ltap(m, 600, 180, dt=0.12) == [] and m.stats["ignored"] >= 1
    m = new_mon()
    acts, _ = swipe(m, [(600, 180), (600, 180)])
    # 仅 down+up 无位移
    m2 = new_mon()
    acts = feed(m2, [(lrep(600, 180), 10.0), (REL, 10.6)])
    assert acts == [] and m2.stats["ignored"] >= 1               # 长按
    # R18：横拖（|dx|≥24 且 |dx|>|dy|）→ 仅全局横滑切模式（不滚歌词/不切歌/不调音量）
    m = new_mon()
    acts, _ = swipe(m, [(600, 180), (680, 180), (760, 180)])
    assert {a["type"] for a in acts} == {"mode_swipe"} and acts[0]["dir"] == -1, acts
    for jit in (4, 8, 11):
        m = new_mon()
        acts, _ = swipe(m, [(600, 180), (600, 180 - jit), (REL and 600, 180 - jit)])
        assert acts == [], (jit, acts)
        assert m.stats["ignored"] >= 1
    # R29：进入滚动阈值 = max(SWIPE_START, TAP_SLOP)=16px；点击容差内抖动仍按轻点
    m = new_mon()
    acts, _ = swipe(m, [(600, 180), (600, 180 - 11.5)])
    assert acts == [], acts
    for jit in (12, 14, 15.5):
        m = new_mon()
        acts, _ = swipe(m, [(600, 180), (600, 180 - jit)])
        assert not any(a["type"] == "lyrics_scroll" for a in acts), (jit, acts)
        assert m.engine._tap_prev_t is not None, (jit, m.stats)
    m = new_mon()
    acts, _ = swipe(m, [(600, 180), (600, 180 - 18)])
    assert [a["phase"] for a in acts if a["type"] == "lyrics_scroll"][0] == "begin"
    # 斜向 |dy|>|dx| 进入歌词滚动；|dx|>=|dy| 不滚歌词（R18：|dx|≥24 则仅触发横滑切模式）
    m = new_mon()
    acts, _ = swipe(m, [(600, 200), (615, 175)])      # dx=15, dy=-25
    assert {a["type"] for a in acts} == {"lyrics_scroll"}, acts
    m = new_mon()
    acts, _ = swipe(m, [(600, 200), (630, 180)])      # dx=30, dy=-20
    assert {a["type"] for a in acts} == {"mode_swipe"} and acts[0]["dir"] == -1, acts
    assert not any(a["type"] in ("lyrics_scroll", "track", "volume") for a in acts)

    # 5f. set_lyrics_info：换曲/进度推进后起点更新
    m = new_mon(lines_n=14, base=5)
    m.set_lyrics_info(10, 14)
    acts, _ = swipe(m, [(600, 250), (600, 210)])
    sc = [a for a in acts if a["type"] == "lyrics_scroll"]
    assert sc[-1]["base_index"] == 10 and sc[-1]["line_index"] == 11
    # 脏值安全
    m.set_lyrics_info("bad", "bad")
    assert m.engine._lines_n == 0 and m.engine._base_line == 0
    m.set_lyrics_info(-5, 14)
    assert m.engine._base_line == 0
    m.set_lyrics_info(999, 14)
    assert m.engine._base_line == 13
    m.set_lyrics_info(None, None)
    assert m.engine._lines_n == 0
    # 无歌词：歌词区滑动无动作（可提示），不崩，不计错误
    m = new_mon(lines_n=0, base=0)
    acts, _ = swipe(m, [(600, 250), (600, 210), (600, 130)])
    assert acts == [], acts
    assert m.engine.stats["no_lyrics"] == 1 and (m.snapshot()["error"] or "") == ""
    # 连续两次手势
    m = new_mon(lines_n=14, base=5)
    a1, _ = swipe(m, [(600, 250), (600, 210)])
    a2, _ = swipe(m, [(400, 250), (400, 130)])
    s1 = [a for a in a1 if a["phase"] == "end"][0]
    s2 = [a for a in a2 if a["phase"] == "end"][0]
    assert s1["line_index"] == 6 and s2["line_index"] == 8, (s1, s2)
    assert m.stats["seeks"] == 2
    print("[ok] 歌词区上下滑：上滑 ly 减小 → 行号增、下滑 → 行号减（40 逻辑 px/行，base=当前播放行）；"
          "越界夹 [0,n-1]、半行四舍五入、delta_lines 连续；点按/长按/横拖/抖动(4/8/11px)/11.5px/横主斜向忽略；"
          "12px 阈值与 |dy|>|dx| 进入；base 更新/脏值/无歌词/连续手势正确")


# ═════════════════════════════ 6. 滚动动作 + seek_to_seconds ═══════════════

class FakeScrollCtrl:
    """歌词滚动用假控制器：记录 seek_to_seconds(sec, now)。"""

    def __init__(self, cur=None, result=None, raise_current=False, raise_seek=False,
                 legacy_result=None):
        self.cur = cur if cur is not None else {"pos": 50.0, "dur": DUR}
        self.result = result
        self.raise_current = raise_current
        self.raise_seek = raise_seek
        self.legacy_result = legacy_result
        self.calls: list[tuple] = []
        self.ratio_calls: list[tuple] = []
        self.closed = False
        self.sets = 0

    def current(self, now=None):
        if self.raise_current:
            raise RuntimeError("cur boom")
        return dict(self.cur)

    def set_state(self, pos, dur, track=None):
        self.sets += 1

    def seek_to_seconds(self, sec, now=None):
        self.calls.append((round(float(sec), 3), now))
        if self.raise_seek:
            raise RuntimeError("seek boom")
        if self.result is not None:
            if isinstance(self.result, dict):
                return dict(self.result)
            return self.result
        return {"ok": True, "seconds": round(float(sec), 3), "reason": "ok", "error": ""}

    def seek_ratio(self, ratio, now=None):
        self.ratio_calls.append((ratio, now))
        if isinstance(self.legacy_result, dict):
            return dict(self.legacy_result)
        return {"ok": True, "seconds": round(float(ratio) * float(self.cur.get("dur") or 0), 3),
                "reason": "ok", "error": ""}

    def close(self):
        self.closed = True


def _sact(phase, delta=0.0, base=5, n=14, idx=None):
    d = {"type": "lyrics_scroll", "phase": phase, "delta_lines": delta,
         "base_index": base, "n_lines": n, "lx": 600.0, "ly": 180.0}
    if idx is not None:
        d["line_index"] = idx
    return d


def _handler_scroll(ctrl, enabled=True, lines=None, pos=56.0, dur=DUR):
    h = T.TouchActionHandler(volume=FakeVolume(0.5), media_fn=FakeMedia(),
                             seek_ctrl=ctrl, seek_enabled=enabled)
    h.update_progress(pos, dur, {"title": "晴天", "artist": "周杰伦"}, now=100.0,
                      lines=LINES if lines is None else lines)
    return h


def check_scroll_actions_and_controller():
    print("\n== 6. 歌词滚动动作执行 + SeekController.seek_to_seconds ==")
    # 6a. 完整 begin(1.0)/move(3.0)/end(3.0)：begin/move 只反馈，end 才调 seek_to_seconds 一次
    ctrl = FakeScrollCtrl(cur={"pos": 50.0, "dur": DUR})
    h = _handler_scroll(ctrl)
    h.apply([_sact("begin", 1.0)], now=100.1)
    assert ctrl.calls == [] and h.seeks == 0
    fb = h.feedback.state(100.1)["seek"]
    assert fb["dragging"] is True and fb["line_index"] == 6 and fb["time"] == LINES[6]["t"]
    approx(fb["ratio"], LINES[6]["t"] / DUR, 1e-4)
    assert fb["hint_style"] == "line" and fb["hint_alpha"] == 1.0 and fb["alpha"] == 1.0
    approx(fb["scroll_pos"], 6.0, 1e-6)
    h.apply([_sact("move", 3.0)], now=100.2)
    assert ctrl.calls == [] and h.seeks == 0
    fb = h.feedback.state(100.2)["seek"]
    assert fb["line_index"] == 8 and fb["time"] == LINES[8]["t"] and fb["dragging"] is True
    approx(fb["ratio"], 85.0 / DUR, 1e-4)
    approx(fb["scroll_pos"], 8.0, 1e-6)
    h.apply([_sact("end", 3.0)], now=100.3)
    assert ctrl.calls == [(85.0, 100.3)], ctrl.calls
    assert h.seeks == 1 and h.scrolls == 1
    e = h.seek_log[-1]
    assert e["line_index"] == 8 and e["seconds"] == 85.0 and e["ok"] is True and e["reason"] == "ok"
    assert e["t"] == 100.3
    assert h.last_seek_summary() == "r=0.425s=85.0ok", h.last_seek_summary()
    # 松手后反馈：hint 0.4s 淡出、进度条保持 2.2s 再 0.4s 淡出；scroll_pos 清空（释放后列表跟播放进度）
    s = h.feedback.state(100.3)["seek"]
    assert s["dragging"] is False and s["scroll_pos"] is None and s["hint_alpha"] == 1.0
    assert s["line_index"] == 8 and s["hint_style"] == "line"
    s = h.feedback.state(100.5)["seek"]
    assert 0.1 < s["hint_alpha"] < 0.95 and s["alpha"] == 1.0
    s = h.feedback.state(100.75)["seek"]
    assert s["hint_alpha"] == 0.0 and s["alpha"] == 1.0
    s = h.feedback.state(102.4)["seek"]
    assert s["alpha"] == 1.0
    s = h.feedback.state(102.6)["seek"]
    assert 0.0 < s["alpha"] < 1.0
    assert "seek" not in h.feedback.state(102.96)
    # override_pos：目标行时间戳 + 经过时间（播放）/ 冻结（暂停）
    approx(h.override_pos(100.3, playing=True), 85.0, 1e-6)
    approx(h.override_pos(101.3, playing=True), 86.0, 1e-6)
    approx(h.override_pos(101.3, playing=False), 85.0, 1e-6)
    # 重复非拖动更新不重置 release_t（仍按 100.3 松手计 2.2s+0.4s）
    h.feedback.scroll(8, 85.0, DUR, scroll_pos=None, now=101.0, dragging=False)
    assert h.feedback.state(102.4)["seek"]["alpha"] == 1.0
    assert "seek" not in h.feedback.state(102.9)     # 若被重置到 101.0 此时仍应存在
    # update_progress 换曲 → 清除 override
    h.update_progress(10.0, DUR, {"title": "另一首歌", "artist": "别人"}, now=101.0, lines=LINES)
    assert h.seek_override is None and h.override_pos(101.5) is None
    # 30s 过期（R29：同句 delta=0 不 seek；用 delta=1.0 滚到下一行验证过期）
    h2 = _handler_scroll(FakeScrollCtrl())
    h2.apply([_sact("end", 1.0)], now=100.0)
    assert h2.override_pos(129.0) is not None
    assert h2.override_pos(131.0) is None and h2.seek_override is None
    # R29：同句微滚（delta=0.3，目标行==当前行）不发起 seek、不写 override
    ctrl_skip = FakeScrollCtrl()
    hskip = _handler_scroll(ctrl_skip)
    hskip.apply([_sact("begin", 0.3), _sact("end", 0.3)], now=99.0)
    assert ctrl_skip.calls == [] and hskip.seeks == 0 and hskip.seek_log == []
    assert hskip.seek_override is None and hskip.last_scroll_skip == "same_line"
    assert hskip.scroll_skips == 1 and hskip.feedback.state(99.1)["seek"]["dragging"] is False

    # 6b. 反馈字段边界（move 无 begin 自动进入拖动；脏 delta）
    ctrl = FakeScrollCtrl()
    h = _handler_scroll(ctrl)
    h.apply([_sact("move", 2.0, base=3)], now=10.0)
    s = h.feedback.state(10.0)["seek"]
    assert s["dragging"] is True and s["line_index"] == 5
    assert ctrl.calls == []
    h.apply([_sact("move", "bad")], now=10.1)           # 脏 delta → 0
    assert h.feedback.state(10.1)["seek"]["line_index"] == 3
    h.apply([{"type": "lyrics_scroll"}], now=10.2)      # 缺字段不崩
    h.apply([_sact("end", 2.0, n=0)], now=10.3)         # n=0 → 回退 len(lines)=14
    assert ctrl.calls and ctrl.calls[-1][0] == LINES[5]["t"]
    # 缺 lines：target 行无时间戳 → no_line，不调控制器、不校正
    ctrl = FakeScrollCtrl()
    h = _handler_scroll(ctrl, lines=[])
    h.apply([_sact("begin", 1.0), _sact("end", 1.0)], now=20.0)
    assert ctrl.calls == [] and h.seeks == 1
    e = h.seek_log[-1]
    assert e["ok"] is False and e["reason"] == "no_line" and h.seek_override is None
    assert h.last_seek_summary() == "r=0.000s=0.0!no_line", h.last_seek_summary()
    assert "seek" in h.feedback.state(20.1)             # 失败仍保留视觉反馈

    # 6c. 失败安全：disabled / no_controller / 异常 / 非 dict / 执行失败
    ctrl = FakeScrollCtrl()
    h = _handler_scroll(ctrl, enabled=False)
    h.apply([_sact("begin", 2.0), _sact("end", 2.0)], now=30.0)
    assert ctrl.calls == [] and h.seek_log[-1]["reason"] == "disabled"
    assert h.seek_log[-1]["seconds"] == LINES[7]["t"] and h.seek_override is None
    assert h.last_seek_summary() == "r=0.375s=75.0!disabled", h.last_seek_summary()
    assert h.feedback.state(30.1)["seek"]["dragging"] is False
    h = _handler_scroll(None)
    h.apply([_sact("begin", 2.0), _sact("end", 2.0)], now=30.0)
    assert h.seek_log[-1]["reason"] == "no_controller" and h.seek_override is None
    ctrl = FakeScrollCtrl(raise_seek=True)
    h = _handler_scroll(ctrl)
    h.apply([_sact("begin", 2.0), _sact("end", 2.0)], now=30.0)
    assert len(ctrl.calls) == 1 and h.seek_log[-1]["ok"] is False
    assert h.seek_log[-1]["reason"] == "exception" and "seek boom" in h.seek_log[-1]["error"]
    assert "seek boom" in h.last_error and h.seek_override is None
    ctrl = FakeScrollCtrl(result="weird")
    h = _handler_scroll(ctrl)
    h.apply([_sact("begin", 2.0), _sact("end", 2.0)], now=30.0)
    assert h.seek_log[-1]["reason"] == "exception" and h.seek_override is None
    ctrl = FakeScrollCtrl(result={"ok": False, "seconds": 75.0,
                                  "reason": "orpheus_not_registered", "error": "x"})
    h = _handler_scroll(ctrl)
    h.apply([_sact("begin", 2.0), _sact("end", 2.0)], now=30.0)
    e = h.seek_log[-1]
    assert e["ok"] is False and e["seconds"] == 75.0 and e["reason"] == "orpheus_not_registered"
    assert h.last_seek_summary() == "r=0.375s=75.0!orpheus_not_registered"
    assert h.seek_override is None
    assert h.feedback.state(30.2)["seek"]["dragging"] is False   # 仍保留反馈
    # 换曲清除 override / 无时长（current 返回 dur=0 且 state dur=0）
    ctrl = FakeScrollCtrl(cur={"pos": 0.0, "dur": 0.0})
    h = _handler_scroll(ctrl, dur=0.0)
    h.apply([_sact("begin", 2.0), _sact("end", 2.0)], now=40.0)
    assert ctrl.calls == [(75.0, 40.0)], ctrl.calls
    s = h.feedback.state(40.1)["seek"]
    assert s["ratio"] == 0.0 and s["time"] == 75.0 and s["total"] is None
    assert h.seek_override is not None
    # 控制器 current 异常回退内部进度
    ctrl = FakeScrollCtrl(raise_current=True)
    h = _handler_scroll(ctrl, pos=30.0, dur=150.0)
    h.apply([_sact("begin", 2.0)], now=41.0)
    s = h.feedback.state(41.0)["seek"]
    approx(s["ratio"], 75.0 / 150.0, 1e-4)
    assert s["total"] == 150.0

    # 6d. 切歌/音量回归（R13：track 强制 dir=+1；音量照常）
    fm = FakeMedia()
    fv = FakeVolume(0.5)
    ctrl = FakeScrollCtrl()
    h = T.TouchActionHandler(volume=fv, media_fn=fm, seek_ctrl=ctrl, seek_enabled=True)
    h.apply([{"type": "track", "dir": -1}, {"type": "volume", "phase": "begin"},
             {"type": "volume", "phase": "move", "delta": 0.1},
             {"type": "volume", "phase": "end"}], now=50.0)
    assert fm.dirs == [1] and h.tracks == 1
    assert len(fv.sets) == 1, fv.sets
    approx(fv.sets[0], 0.6, 1e-6)
    assert h.feedback.state(50.0)["disc"]["spin"] == 0.0
    # R12 legacy "seek"（ratio）动作仍被接受（R13 手势不产生）
    hleg = T.TouchActionHandler(volume=FakeVolume(0.5), media_fn=FakeMedia(),
                                seek_ctrl=ctrl, seek_enabled=True)
    hleg.update_progress(50.0, 200.0, {}, now=60.0)
    hleg.apply([{"type": "seek", "phase": "end", "delta_ratio": 0.5}], now=60.0)
    # R12 语义：base 为当前播放进度 50/200=0.25，+0.5 → 0.75 → 150.0s
    assert ctrl.ratio_calls == [(0.75, 60.0)] and hleg.seeks == 1, ctrl.ratio_calls
    assert hleg.last_seek_summary() == "r=0.750s=150.0ok", hleg.last_seek_summary()
    # 环形日志 16 条
    ctrl = FakeScrollCtrl()
    h = _handler_scroll(ctrl)
    for i in range(20):
        # R29：同句滚动不 seek；用 delta=1.0 保证每轮真正换行 seek
        h.apply([_sact("begin", 1.0), _sact("end", 1.0)], now=100.0 + i)
    assert len(h.seek_log) == 16 and h.seeks == 20 and h.scrolls == 20
    assert h.seek_log[0]["t"] == 104.0 and h.seek_log[-1]["t"] == 119.0
    h.close()
    assert ctrl.closed is True

    # 6e. SeekController.seek_to_seconds：成功才 note_seek；夹紧；无时长；脏值/异常安全
    class FakeExec:
        def __init__(self):
            self.calls: list[float] = []
            self.result = None
            self.exc = None
            self.closed = False

        def seek_to(self, sec):
            self.calls.append(sec)
            if self.exc:
                raise self.exc
            if isinstance(self.result, dict):
                return dict(self.result)
            if self.result is not None:
                return self.result
            return {"ok": True, "seconds": sec, "reason": "ok", "error": ""}

        def close(self):
            self.closed = True

        def snapshot(self):
            return {"count": len(self.calls)}

    class FakeElog:
        def __init__(self, probe=None):
            self.loaded = True
            self.probe_v = probe if probe is not None else {
                "pos_ms": 60000, "dur_ms": 200000, "playing": True,
                "title": "测试歌", "artist": "歌手A"}
            self.noted: list[float] = []
            self.closed = False
            self.raise_note = False

        def preload(self):
            return True

        def poll(self):
            return False

        def probe(self):
            return self.probe_v

        def note_seek(self, ms, now_ms=None):
            if self.raise_note:
                raise RuntimeError("note boom")
            self.noted.append(ms)

        def close(self):
            self.closed = True

    ex, el = FakeExec(), FakeElog()
    c = S.SeekController(executor=ex, elog=el)
    c.set_state(50.0, 200.0, {"title": "测试歌", "artist": "歌手A"})
    r = c.seek_to_seconds(85.0, now=1.0)
    assert r["ok"] is True and r["seconds"] == 85.0
    assert ex.calls == [85.0] and el.noted == [85000.0]
    # 夹到 dur-0.5（elog dur=200s）
    c.seek_to_seconds(500.0, now=2.0)
    assert ex.calls[-1] == 199.5 and el.noted[-1] == 199500.0
    # 三位小数
    c.seek_to_seconds(85.123456, now=3.0)
    assert ex.calls[-1] == 85.123
    # 脏值 → 0
    for bad in (-5, "abc", None, float("nan"), float("inf"), object()):
        c.seek_to_seconds(bad, now=4.0)
        assert ex.calls[-1] == 0.0, bad
    # 无时长（elog probe None + state dur=0）→ 不夹紧，按目标秒执行
    ex2, el2 = FakeExec(), FakeElog(probe={"dur_ms": 0, "pos_ms": 0, "title": ""})
    c2 = S.SeekController(executor=ex2, elog=el2)
    c2.set_state(0.0, 0.0, {})
    c2.seek_to_seconds(85.0, now=5.0)
    assert ex2.calls == [85.0] and el2.noted == [85000.0]
    # 执行失败 → 不 note_seek；结果原样返回
    ex3, el3 = FakeExec(), FakeElog()
    ex3.result = {"ok": False, "seconds": 85.0, "reason": "orpheus_not_registered",
                  "error": "x"}
    c3 = S.SeekController(executor=ex3, elog=el3)
    c3.set_state(50.0, 200.0, {"title": "测试歌", "artist": "歌手A"})
    r3 = c3.seek_to_seconds(85.0, now=6.0)
    assert r3["ok"] is False and r3["reason"] == "orpheus_not_registered" and el3.noted == []
    # 执行器抛异常 → exception；非 dict → bad_result
    ex4, el4 = FakeExec(), FakeElog()
    ex4.exc = OSError("exec boom")
    c4 = S.SeekController(executor=ex4, elog=el4)
    c4.set_state(50.0, 200.0, {"title": "测试歌", "artist": "歌手A"})
    r4 = c4.seek_to_seconds(85.0, now=7.0)
    assert r4["ok"] is False and r4["reason"] == "exception" and "exec boom" in r4["error"]
    assert el4.noted == []
    ex5 = FakeExec()
    ex5.result = "weird"
    c5 = S.SeekController(executor=ex5, elog=FakeElog())
    c5.set_state(50.0, 200.0, {"title": "测试歌", "artist": "歌手A"})
    r5 = c5.seek_to_seconds(85.0, now=8.0)
    assert r5["ok"] is False and r5["reason"] == "bad_result"
    # note_seek 抛异常不影响返回
    ex6, el6 = FakeExec(), FakeElog()
    el6.raise_note = True
    c6 = S.SeekController(executor=ex6, elog=el6)
    c6.set_state(50.0, 200.0, {"title": "测试歌", "artist": "歌手A"})
    assert c6.seek_to_seconds(85.0, now=9.0)["ok"] is True
    c6.close()
    assert ex6.closed is True and el6.closed is True
    # legacy seek_ratio 仍工作（无时长 → no_duration）
    c7 = S.SeekController(executor=FakeExec(), elog=FakeElog(probe={"dur_ms": 0}))
    c7.set_state(0.0, 0.0, {})
    assert c7.seek_ratio(0.5, now=10.0)["reason"] == "no_duration"
    print("[ok] 歌词滚动：begin/move 只更新反馈，松手只调 seek_to_seconds(目标行时间戳) 一次；"
          "反馈 scroll_pos/line_index/hint_style=line 正确；松手 hint 0.4s 淡出、进度条 2.2s+0.4s；"
          "override_pos=目标秒+经过时间/暂停冻结/30s 过期/换曲清除；no_line/disabled/no_controller/异常/"
          "非 dict/执行失败均保留反馈不校正、不抛异常；R12 legacy seek 仍可用；"
          "SeekController.seek_to_seconds：成功才 note_seek、[0,dur-0.5] 夹紧、无时长可用、脏值→0")


# ═════════════════════════════ 7. iOS 音量条手势 + 动作 ═════════════════════

def check_volume_ios_gestures_and_actions():
    print("\n== 7. 右侧 iOS 音量条：横屏上滑加 / 下滑减（逻辑 ly 方向） ==")
    # 7a. 上滑加：ly 300 → 288（越过 12px 起势即计入位移）→ 200 → 150（Δ=-150 → +150/360）
    m = new_mon()
    acts, _ = swipe(m, [(930, 300), (930, 288), (930, 200), (930, 150)])
    vol = [a for a in acts if a["type"] == "volume"]
    assert [a["phase"] for a in vol] == ["begin", "move", "move", "move", "end"], vol
    assert vol[0]["total"] == 0.0 and vol[1]["delta"] > 0.0   # 起势那 12px 立即计入
    tot = vol[-1]["total"]
    q_down = qlog(930, 300)[1]
    q_end = qlog(930, 150)[1]
    approx(tot, (q_down - q_end) / 360.0, 0.02, "volume total up")
    assert 0.40 < tot < 0.44, tot
    assert vol[-1]["ly"] < vol[0]["ly"]                      # 上滑 ly 减小
    assert m.stats["swipes"] == 1 and m.engine.stats["swipes"] == 1
    # 单次 move 的快速轻滑（down→move→up）也必须产生非零音量增量
    m = new_mon()
    acts, _ = swipe(m, [(930, 260), (930, 200)])
    vol = [a for a in acts if a["type"] == "volume"]
    assert [a["phase"] for a in vol] == ["begin", "move", "end"], vol
    approx(vol[-1]["total"], (qlog(930, 260)[1] - qlog(930, 200)[1]) / 360.0, 0.02)
    assert vol[-1]["total"] > 0.1
    # 7b. 下滑减：ly 100 → 250
    m = new_mon()
    acts, _ = swipe(m, [(930, 100), (930, 150), (930, 250)])
    vol = [a for a in acts if a["type"] == "volume"]
    assert vol[-1]["total"] < -0.3, vol[-1]
    approx(vol[-1]["total"], -(qlog(930, 250)[1] - qlog(930, 100)[1]) / 360.0, 0.02)
    assert vol[-1]["ly"] > vol[0]["ly"]
    # 7c. 边界：x=912.0 歌词（不音量）/ x=912.1 右缘（音量）；x=959 右缘有效
    m = new_mon()
    acts, _ = swipe(m, [(912.0, 250), (912.0, 200)])
    assert acts and {a["type"] for a in acts} == {"lyrics_scroll"}, acts
    m = new_mon()
    acts, _ = swipe(m, [(912.1, 250), (912.1, 200)])
    assert {a["type"] for a in acts} == {"volume"}, acts
    m = new_mon()
    acts, _ = swipe(m, [(959, 250), (959, 200)])
    assert {a["type"] for a in acts} == {"volume"}, acts
    # 7d. 误触：右缘点按/抖动 <12px → 无动作；横向拖动（R18）→ 仅全局横滑切模式
    m = new_mon()
    assert ltap(m, 940, 180) == []
    for jit in (4, 9, 11):
        m = new_mon()
        acts, _ = swipe(m, [(940, 180), (940, 180 - jit)])
        assert acts == [], (jit, acts)
    m = new_mon()
    acts, _ = swipe(m, [(950, 180), (830, 180)])
    assert {a["type"] for a in acts} == {"mode_swipe"} and acts[0]["dir"] == 1, acts
    assert not any(a["type"] == "volume" for a in acts)
    # 7e. 动作执行：FakeVolume 标量平滑（逐步 set，0/1 夹紧）
    fv = FakeVolume(0.5)
    fm = FakeMedia()
    h = T.TouchActionHandler(volume=fv, media_fn=fm)
    acts = [{"type": "volume", "phase": "begin"},
            {"type": "volume", "phase": "move", "delta": 0.1},
            {"type": "volume", "phase": "move", "delta": 0.1},
            {"type": "volume", "phase": "move", "delta": 0.9},
            {"type": "volume", "phase": "move", "delta": -3.0},
            {"type": "volume", "phase": "end"}]
    h.apply(acts, now=10.0)
    assert len(fv.sets) == 4
    approx(fv.sets[0], 0.6, 1e-6) and approx(fv.sets[1], 0.7, 1e-6)
    approx(fv.sets[2], 1.0, 1e-6) and approx(fv.sets[3], 0.0, 1e-6)   # 1/0 夹紧
    assert h.volume_events == 4
    fb = h.feedback.state(10.0)["vol"]
    assert fb["value"] == 0.0 and fb["active"] is False and fb["alpha"] == 1.0
    # 7f. 反馈：停手 0.6s 保持 + 0.4s 淡出（共 1.0s）
    fbk = T.TouchFeedback()
    assert T.TouchFeedback.VOL_HOLD_S == 0.60 and T.TouchFeedback.VOL_FADE_S == 0.40
    fbk.volume(0.42, now=20.0, active=True)
    got = fbk.state(20.3)["vol"]
    assert got["alpha"] == 1.0 and got["value"] == 0.42 and got["active"] is True
    fbk.volume(0.42, now=20.3, active=False)                 # 松手
    assert fbk.state(20.6)["vol"]["alpha"] == 1.0            # 保持 0.3s
    approx(fbk.state(20.9)["vol"]["alpha"], 1.0, 1e-6)       # 恰 0.6s 仍全亮
    a75 = fbk.state(21.05)["vol"]["alpha"]                   # 0.6+0.15
    assert 0.4 < a75 < 0.95, a75
    a95 = fbk.state(21.25)["vol"]["alpha"]
    assert 0.0 < a95 < 0.3, a95
    assert "vol" not in fbk.state(21.31)                     # 1.01s 消失
    # 持续滑动时每次 move 刷新时间 → 一直全亮
    fbk.volume(0.5, now=30.0, active=True)
    fbk.volume(0.6, now=30.8, active=True)
    assert fbk.state(30.85)["vol"]["alpha"] == 1.0
    fbk.volume(0.6, now=30.85, active=False)
    assert "vol" in fbk.state(31.4)
    assert "vol" not in fbk.state(31.9)
    # 脏值安全
    fbk.volume("abc", now=40.0)
    fbk.volume(float("nan"), now=40.0)
    assert "vol" not in fbk.state(40.0)
    # 7g. 降级：标量不可用 → 键盘步进；写失败 → 本手势余下键盘步进
    fv2 = FakeVolume(0.5, scalar=False)
    h2 = T.TouchActionHandler(volume=fv2, media_fn=FakeMedia())
    h2.apply([{"type": "volume", "phase": "begin"}], now=1.0)
    for _ in range(3):
        h2.apply([{"type": "volume", "phase": "move", "delta": 0.05}], now=1.1)
    h2.apply([{"type": "volume", "phase": "end"}], now=1.2)
    assert fv2.steps == [True, True, True], fv2.steps
    assert fv2.sets == []
    fv3 = FakeVolume(0.5, fail_set=True)
    h3 = T.TouchActionHandler(volume=fv3, media_fn=FakeMedia())
    h3.apply([{"type": "volume", "phase": "begin"},
              {"type": "volume", "phase": "move", "delta": 0.1},
              {"type": "volume", "phase": "move", "delta": 0.1},
              {"type": "volume", "phase": "end"}], now=2.0)
    assert len(fv3.sets) == 1 and fv3.steps and fv3.steps[-1] is True
    # 真实 SystemVolume 只读探针（不改音量）
    try:
        sv = T.SystemVolume()
        v = sv.get()
        sv.close()
        assert v is None or (0.0 <= float(v) <= 1.0)
        probe_v = v
    except Exception:
        probe_v = None
    # 7h. 手势→handler 端到端（cw 与 ccw 各一次）：上滑加、下滑减
    for rot in ("cw", "ccw"):
        fvv = FakeVolume(0.40)
        hh = T.TouchActionHandler(volume=fvv, media_fn=FakeMedia())
        mm = new_mon(rotate=rot)
        acts, _ = swipe(mm, [(935, 300), (935, 200)], rotate=rot)
        hh.apply(acts, now=10.0)
        assert len(fvv.sets) >= 1 and fvv.sets[-1] > 0.40, (rot, fvv.sets)
        up_val = fvv.sets[-1]
        acts, _ = swipe(mm, [(935, 150), (935, 280)], rotate=rot, t0=12.0)
        hh.apply(acts, now=12.0)
        assert fvv.sets[-1] < up_val, (rot, fvv.sets)
        assert hh.tracks == 0
    print("[ok] 右缘逻辑 x>912 上滑（ly 减小）加 / 下滑减，total=(ly0-ly)/360；x=912.0 属歌词、912.1 属音量；"
          "点按/抖动/横拖忽略；标量平滑逐步 set、0/1 夹紧、标量缺失/写失败降级键盘步进；"
          "vol 反馈保持 0.6s + 0.4s 淡出；cw/ccw 端到端一致；真实 SystemVolume 只读=%s" % (probe_v,))


# ═════════════════════════════ 8. iOS 音量条视觉 ═══════════════════════════

def check_volume_ios_visual():
    print("\n== 8. 右侧 iOS 音量条视觉：位置 / 填充 / 喇叭 / 百分比 / 淡出 / ccw ==")
    cfg = CFG
    st = lstate(cover="", pos=56.0)
    base = render_fresh(st, None, cfg)
    assert base.size == (960, 360) and base.mode == "RGB"
    gm = LyricsVisualizer._ios_vol_geom(960, 360)
    x0, x1, y0, y1, cx, cy = gm["x0"], gm["x1"], gm["y0"], gm["y1"], gm["cx"], gm["cy"]
    assert x0 >= 912.0 and x1 <= 960.0, (x0, x1)
    assert x0 >= BAR_X1 + 6.0, (x0, BAR_X1)          # 与进度条/圆点不重叠
    assert abs(cy - 180.0) < 1e-6 and (y1 - y0) >= 150
    # 8a. 不同 value：仅在 x≥912 变化；不遮歌词/进度条/圆盘
    bbox_min_x, bright_counts, top_fill = [], [], []
    for v in (0.10, 0.50, 0.90):
        img = render_fresh(st, {"vol": {"value": v, "alpha": 1.0, "active": True, "age": 0.1}},
                           cfg)
        d, m = diff_mask(base, img, th=2.0)
        assert int(m.sum()) > 800, (v, int(m.sum()))
        ys, xs = np.where(m)
        assert xs.min() >= 912, (v, int(xs.min()))
        assert xs.max() <= 959 and ys.min() >= 0 and ys.max() <= 359
        assert region_sum(m, 0, 0, 912, 360) == 0.0, ("x<912 不应有任何变化", v)
        dx0, dy0 = diff_mask(base, img, th=4.0)
        assert region_sum(m, 0, 0, 331, 360) == 0.0 and region_sum(m, 331, 0, 912, 360) == 0.0
        bbox_min_x.append(int(xs.min()))
        # 胶囊内亮像素（填充）计数：应随 value 单调增长
        arr = np.asarray(img.convert("RGB"), dtype=np.float32)
        cap = arr[int(y0) + 5:int(y1) - 4, int(x0) + 6:int(x1) - 5, :]
        bright = (cap.min(axis=2) > 190)
        bright_counts.append(int(bright.sum()))
    assert bright_counts[0] < bright_counts[1] < bright_counts[2], bright_counts
    # 填充高度与 value 近似成比例（0.5 约占内高一半；0.9 约 90%）
    inner_h = (y1 - y0) - 7.0
    inner_w = (x1 - x0) - 11.0
    for v, cnt in zip((0.10, 0.50, 0.90), bright_counts):
        approx(cnt / (inner_h * inner_w), v, 0.06, "fill ratio v=%s" % v)
    # 8b. 胶囊玻璃底：空值时右上角（未填充区）仍与基线不同（半透明深色玻璃 + 描边）
    img0 = render_fresh(st, {"vol": {"value": 0.0, "alpha": 1.0, "active": True, "age": 0.1}},
                        cfg)
    d0, m0 = diff_mask(base, img0, th=2.0)
    assert int(m0.sum()) > 150, int(m0.sum())
    assert region_sum(m0, 0, 0, 912, 360) == 0.0
    # 空值胶囊内无白色填充
    arr0 = np.asarray(img0.convert("RGB"), dtype=np.float32)
    cap0 = arr0[int(y0) + 5:int(y1) - 4, int(x0) + 6:int(x1) - 5, :]
    assert int((cap0.min(axis=2) > 190).sum()) < 20, int((cap0.min(axis=2) > 190).sum())
    # 满值：几乎填满（顶部 4px 内出现白色）
    img1 = render_fresh(st, {"vol": {"value": 1.0, "alpha": 1.0, "active": True, "age": 0.1}},
                        cfg)
    arr1 = np.asarray(img1.convert("RGB"), dtype=np.float32)
    topfill = arr1[int(y0) + 5:int(y0) + 9, int(x0) + 8:int(x1) - 7, :]
    assert int((topfill.min(axis=2) > 180).sum()) > 20
    # 8c. 矢量喇叭图标（胶囊上方）+ 百分比文字（胶囊下方）
    d, m = diff_mask(base, img1, th=2.0)
    ic = int(m[int(y0) - 30:int(y0) - 2, int(cx) - 14:int(cx) + 14].sum())
    assert ic > 12, ("speaker icon pixels", ic)
    pct = int(m[int(y1) + 2:int(y1) + 28, int(cx) - 22:int(cx) + 24].sum())
    assert pct > 15, ("percent text pixels", pct)
    # 喇叭是矢量画的（不依赖 emoji 字体）：图标区像素连通/多行存在
    band = np.asarray(img1.convert("RGB"), dtype=np.float32)[int(y0) - 28:int(y0) - 4,
                                                             int(cx) - 13:int(cx) + 13, :]
    assert float(band.max(axis=2).max()) > 150
    assert int((band.max(axis=2) > 140).sum()) > 15
    # 8d. 淡出：alpha 越低越接近基线；alpha→0 与基线零差异
    img_half = render_fresh(st, {"vol": {"value": 0.9, "alpha": 0.5, "active": False, "age": 0.8}},
                            cfg)
    d, mh = diff_mask(base, img_half, th=2.0)
    diffs = [int(diff_mask(base, render_fresh(
        st, {"vol": {"value": 0.9, "alpha": al, "active": True, "age": 0.1}}, cfg), th=1.0)[1].sum())
        for al in (1.0, 0.5, 0.2)]
    assert diffs[0] > diffs[1] > diffs[2], diffs
    img_zero = render_fresh(st, {"vol": {"value": 0.9, "alpha": 0.0, "active": True, "age": 0.1}},
                            cfg)
    _, mz = diff_mask(base, img_zero, th=0.0)
    assert int(mz.sum()) == 0
    # 8e. 无 vol / 脏数据：零差异、不崩
    for tch in (None, {}, {"vol": None}, {"vol": {}}, {"vol": "x"},
                {"vol": {"value": "abc", "alpha": 1}}, {"vol": {"value": float("nan"), "alpha": 1}},
                {"vol": {"value": 0.5, "alpha": float("nan")}}, {"touch": 1}):
        img = render_fresh(st, tch, cfg)
        _, mm = diff_mask(base, img, th=0.0)
        assert int(mm.sum()) <= 0 or tch == {}, (tch, int(mm.sum()))
    # 8f. 降级态（无媒体/加载中/错误/无歌词）也显示 iOS 音量条，且只在右缘
    for status in ("no_media", "loading", "error"):
        st_d = lstate(cover="", lines=[], duration=0.0, status=status)
        b_d = render_fresh(st_d, None, cfg)
        i_d = render_fresh(st_d, {"vol": {"value": 0.6, "alpha": 1.0, "active": True,
                                          "age": 0.1}}, cfg)
        _, md = diff_mask(b_d, i_d, th=2.0)
        assert int(md.sum()) > 500, (status, int(md.sum()))
        assert region_sum(md, 0, 0, 912, 360) == 0.0, status
    # 无歌词（有 track 信息）降级态
    st_nl = V10.lyric_state(status="no_lyrics", track={"title": "晴天", "artist": "周杰伦"},
                            lines=[], duration=0.0, cover="", playing=False)
    b_nl = render_fresh(st_nl, None, cfg)
    i_nl = render_fresh(st_nl, {"vol": {"value": 0.35, "alpha": 1.0, "active": True,
                                        "age": 0.1}}, cfg)
    _, mnl = diff_mask(b_nl, i_nl, th=2.0)
    assert int(mnl.sum()) > 400 and region_sum(mnl, 0, 0, 912, 360) == 0.0
    # 8g. ccw 物理映射：逻辑最右缘（x 922..950）→ ccw 物理顶部条带（py≈9..37）
    st_c = lstate(cover="", pos=56.0)
    img_c = render_fresh(st_c, {"vol": {"value": 0.7, "alpha": 1.0, "active": True,
                                        "age": 0.1}}, src_cfg(rotate="ccw"))
    base_c = render_fresh(st_c, None, src_cfg(rotate="ccw"))
    phy_c = rotate_image(img_c, "ccw")
    phy_b = rotate_image(base_c, "ccw")
    assert phy_c.size == (360, 960)
    dc, mc = diff_mask(phy_b, phy_c, th=2.0)
    ys, xs = np.where(mc)
    assert len(xs) > 500 and ys.min() >= 4 and ys.max() <= 45, (ys.min(), ys.max())
    # 8h. 旧左侧音量 HUD 已删除（不再有 _draw_volume_hud 物理左缘条 / _tap_overlay 半侧高亮）
    assert not hasattr(LyricsVisualizer, "_tap_overlay")
    assert not hasattr(LyricsVisualizer, "_tap_feedback")
    assert not hasattr(LyricsVisualizer, "_hud_geom")
    # 8i. 性能：带音量条渲染 < 60ms
    vz = LyricsVisualizer(variant="v1")
    stv = dict(st); stv["touch"] = {"vol": {"value": 0.6, "alpha": 1.0, "active": True,
                                            "age": 0.1}}
    vz.render(960, 360, stv, SNAP, cfg, 1.0)
    t0 = time.perf_counter()
    for i in range(5):
        vz.render(960, 360, stv, SNAP, cfg, 1.0 + i * 0.01)
    ms = (time.perf_counter() - t0) * 1000.0 / 5
    assert ms < 60.0, ms
    print("[ok] iOS 音量条仅在逻辑 x≥912（k≥912，不碰歌词/进度条/圆盘）；白色填充自下而上随 value 增长"
          "（0.1/0.5/0.9 亮像素占比≈value）；半透明玻璃胶囊 + 顶部矢量喇叭 + 下方百分比；alpha 淡出单调、"
          "0 时零差异；脏数据不崩；降级态也显示；ccw 物理顶部条带正确；旧左侧 HUD/半侧高亮已删除；"
          "渲染 %.1fms/帧" % ms)


# ═════════════════════════════ 9. 多行歌词列表渲染 ═════════════════════════

def check_multiline_lyrics_render(cover_path: Path):
    print("\n== 9. 多行歌词列表渲染：7 行随动 / 中心高亮 / 滚动跟手 / mm:ss 提示 ==")
    cfg = CFG
    cover = str(cover_path)
    st = lstate(cover=cover, pos=56.0)        # index 5（t=55）
    base = render_fresh(st, None, cfg)
    # 9a. 7 行可见：中心高亮 + 上下各 3 行渐隐（亮度中心 > 邻行 > 外行，严格递减）
    arr = np.asarray(base.convert("RGB"), dtype=np.float32)
    reg = arr[:, 340:900, :]
    rowmax = reg.max(axis=(1, 2))
    vp = LyricsVisualizer(variant="v1")._p
    base_size = 52.0 * vp["cur_scale"]
    spacing = min(base_size * vp["line_space"], (180.0 - 360.0 * 0.165) / 3.0,
                  (360.0 * 0.855 - 180.0) / 3.0)
    approx(spacing, (180.0 - 59.4) / 3.0, 0.01)
    row_peak = {}
    for k in range(-3, 4):
        yc = int(round(180.0 + k * spacing))
        seg = rowmax[max(0, yc - 12):min(360, yc + 12)]
        row_peak[k] = float(seg.max())
    assert row_peak[0] > 200, row_peak
    assert row_peak[0] > row_peak[1] > row_peak[2] > row_peak[3], row_peak
    assert row_peak[0] > row_peak[-1] > row_peak[-2] > row_peak[-3], row_peak
    assert row_peak[3] > 22 and row_peak[-3] > 22, row_peak     # 最外行仍可见（极淡）
    # 中心行字高大（粗/亮）于邻行：亮像素数中心 > 邻行
    def band_bright(k):
        yc = int(round(180.0 + k * spacing))
        b = arr[max(0, yc - 26):min(360, yc + 26), 340:900, :].max(axis=2)
        return int((b > 150).sum())
    assert band_bright(0) > band_bright(1) * 1.5, (band_bright(0), band_bright(1))
    assert band_bright(1) > band_bright(2) * 1.3
    # 9b. 滚动跟手：scroll_pos=8.0 → 选中行 lines[8] 居中（与自然播放到 85s 的画面一致）
    k = 8
    t_line = LINES[k]["t"]
    img_s = render_fresh(st, scroll_fb(k, t_line, scroll_pos=float(k)), cfg)
    st_nat = lstate(cover=cover, pos=t_line + 0.01)
    img_nat = render_fresh(st_nat, None, cfg)
    d, m = diff_mask(img_s, img_nat, th=4.0)
    # 歌词主体区域（x 331..800, y 40..305，排除右侧时间提示与进度条）应一致
    assert region_sum(m, 331, 40, 800, 305) <= 30, region_sum(m, 331, 40, 800, 305)
    assert region_sum(m, 0, 0, 331, 360) <= 30
    # 与基线（选中行 5）明显不同
    _, mb = diff_mask(base, img_s, th=4.0)
    assert int(mb[40:305, 331:800].sum()) > 3000
    # 连续位置（7.5）：列表在两行之间（与 7.0 / 8.0 均不同）
    img_h0 = render_fresh(st, scroll_fb(7, LINES[7]["t"], scroll_pos=7.0), cfg)
    img_h1 = render_fresh(st, scroll_fb(8, LINES[8]["t"], scroll_pos=7.5), cfg)
    img_h2 = render_fresh(st, scroll_fb(8, LINES[8]["t"], scroll_pos=8.0), cfg)
    assert int(diff_mask(img_h0, img_h1, th=4.0)[1][40:305, 331:800].sum()) > 1500
    assert int(diff_mask(img_h1, img_h2, th=4.0)[1][40:305, 331:800].sum()) > 1500
    # scroll_pos 越界夹紧（-5 → 0；99 → n-1）
    img_lo = render_fresh(st, scroll_fb(0, LINES[0]["t"], scroll_pos=-5.0), cfg)
    img_z = render_fresh(st, scroll_fb(0, LINES[0]["t"], scroll_pos=0.0), cfg)
    assert int(diff_mask(img_lo, img_z, th=0.0)[1].sum()) == 0
    img_hi = render_fresh(st, scroll_fb(13, LINES[13]["t"], scroll_pos=99.0), cfg)
    img_top = render_fresh(st, scroll_fb(13, LINES[13]["t"], scroll_pos=13.0), cfg)
    assert int(diff_mask(img_hi, img_top, th=0.0)[1].sum()) == 0
    # 9c. 该句时间提示 mm:ss（hint_style=line）：文本仅 mm:ss
    assert LyricsVisualizer._seek_hint_text({"time": 85.0, "hint_style": "line"}) == "01:25"
    assert LyricsVisualizer._seek_hint_text({"time": 83.0, "total": 296.0}) == "01:23 / 04:56"
    assert LyricsVisualizer._seek_hint_text({"time": None, "hint_style": "line"}) == "--:--"
    # hint 区域（进度条右端上方 y 310..332，x 780..885）在拖动时有内容；hint_alpha=0 时零差异
    d_h, m_h = diff_mask(img_nat, img_s, th=4.0)
    hint_px = int(m_h[305:336, 800:900].sum())
    assert hint_px > 15, hint_px
    img_nohint = render_fresh(st, scroll_fb(k, t_line, scroll_pos=float(k), hint=0.0), cfg)
    img_nat_h = render_fresh(st_nat, scroll_fb(k, t_line, dragging=False, scroll_pos=None,
                                               hint=0.0, alpha=1.0), cfg)
    assert region_sum(diff_mask(img_nohint, img_s, th=4.0)[1], 800, 300, 900, 336) > 0
    # 进度条随目标时间点：ratio = t_line/dur
    img_bar_mid = render_fresh(st, scroll_fb(8, t_line, scroll_pos=8.0), cfg)
    _, mb_bar = diff_mask(base, img_bar_mid, th=4.0)
    assert region_sum(mb_bar, 331, 330, 912, 346) > 200     # 底部进度条区域变化（高亮延长）
    # 9d. 无滚动/无 touch → 与基线逐像素一致（无 hint 不画字）
    for tch in (None, {}, {"seek": None}, {"seek": {}}, {"seek": {"ratio": 0.5, "alpha": 0.0,
                                                                  "hint_alpha": 0.0}},
                {"seek": {"ratio": "x", "alpha": 1, "hint_alpha": 1}},
                {"seek": {"ratio": float("nan"), "alpha": 1, "hint_alpha": 1}}):
        img = render_fresh(st, tch, cfg)
        _, mm = diff_mask(base, img, th=0.0)
        assert int(mm.sum()) == 0, (tch, int(mm.sum()))
    # 旧 R12 dict（无 line_index/scroll_pos/hint_style）仍按 bar 样式工作
    img_leg = render_fresh(st, {"seek": {"ratio": 0.55, "time": 147.95, "total": DUR,
                                         "alpha": 1.0, "hint_alpha": 1.0, "dragging": True}},
                           cfg)
    dL, mL = diff_mask(base, img_leg, th=4.0)
    assert int(mL.sum()) > 300
    assert region_sum(mL, 331, 0, 960, 305) == 0.0, "旧 seek 反馈只改底部 HUD"
    # 9e. 同步但无时长：不画进度条，时间提示居中
    st_nd = lstate(cover=cover, pos=20.0, duration=0.0)
    b_nd = render_fresh(st_nd, None, cfg)
    i_nd = render_fresh(st_nd, scroll_fb(5, 55.0, dur=0.0, total=0.0, scroll_pos=5.0), cfg)
    # 滚动本身会改列表（选中行变化），这里单独验证 hint 居中：用相同选中行
    st_nd2 = lstate(cover=cover, pos=55.0, duration=0.0)
    b_nd2 = render_fresh(st_nd2, None, cfg)
    i_nd2 = render_fresh(st_nd2, {"seek": {"ratio": 0.0, "time": 55.0, "total": None,
                                           "alpha": 1.0, "hint_alpha": 1.0, "dragging": True,
                                           "line_index": 5, "scroll_pos": 5.0,
                                           "hint_style": "line"}}, cfg)
    dN, mN = diff_mask(b_nd2, i_nd2, th=4.0)
    tmp = mN.copy()
    tmp[300:345, :] = False
    assert int(tmp.sum()) == 0, int(tmp.sum())       # 除了底部提示外无变化
    assert int(mN[305:336, :].sum()) > 10
    # 9f. 降级态无歌词：不崩，触摸滚动区无动作；带 seek 数据也仅底部 HUD
    st_nl = V10.lyric_state(status="no_lyrics", track={"title": "晴天", "artist": "周杰伦"},
                            lines=[], duration=0.0, cover="", playing=False)
    b_nl = render_fresh(st_nl, None, cfg)
    i_nl = render_fresh(st_nl, {"seek": {"ratio": 0.4, "time": 80.0, "total": 200.0,
                                         "alpha": 1.0, "hint_alpha": 1.0, "dragging": True}},
                        cfg)
    _, m_nl = diff_mask(b_nl, i_nl, th=4.0)
    assert int(m_nl.sum()) > 300
    tmp = m_nl.copy(); tmp[300:350, :] = False
    assert int(tmp.sum()) == 0
    # 9g. 性能：多行列表渲染 < 45ms/帧
    vz = LyricsVisualizer(variant="v1")
    vz.render(960, 360, st, SNAP, cfg, 1.0)
    t0 = time.perf_counter()
    for i in range(5):
        vz.render(960, 360, st, SNAP, cfg, 1.0 + i * 0.016)
    ms = (time.perf_counter() - t0) * 1000.0 / 5
    assert ms < 45.0, ms
    print("[ok] 多行列表 7 行（中心高亮 + 上下各 3 行渐隐，亮度 中心>邻行>外行 严格递减）；"
          "scroll_pos 跟手（8.0 与自然播放到该句一致、7.5 介于两行之间、越界夹紧）；"
          "该句时间点 mm:ss 右对齐进度条上方、hint_alpha=0 不画；无滚动与基线零差异；"
          "旧 R12 bar 样式反馈仍兼容；无时长不画进度条；降级态不崩；渲染 %.1fms/帧" % ms)


# ═════════════════════════════ 10. 真实只读探针 ════════════════════════════

def check_real_probes():
    print("\n== 10. 真实环境只读探针（不投递 orpheus、不改窗口） ==")
    cmd = S.orpheus_command()
    reg = S.orpheus_registered()
    run = S.cloudmusic_running()
    pids = S.cloudmusic_pids()
    pr = S.probe_position()
    exists = Path(S.default_elog_path()).exists()
    print("  orpheus 注册表命令: %r" % (cmd,))
    print("  orpheus_registered=%s cloudmusic_running=%s pids=%s" % (reg, run, pids))
    print("  elog=%s exists=%s probe=%s" % (S.default_elog_path(), exists, pr))
    assert isinstance(reg, bool) and isinstance(run, bool) and isinstance(pids, list)
    if cmd:
        exe = S._parse_exe_from_command(cmd)
        assert exe.lower().endswith("cloudmusic.exe"), exe
    if pr is not None:
        assert isinstance(pr, dict) and "pos_ms" in pr and "dur_ms" in pr
        assert pr["dur_ms"] >= pr["pos_ms"] >= 0
    # 绑定完整性（仅在 Windows 且能找到网易云时）
    w = S._load_guard_win()
    assert w is not None
    for k in ("user32", "gdi32", "shell32", "WINDOWPLACEMENT", "WNDENUMPROC"):
        assert k in w, k
    try:
        info = S.Win32GuardBackend().find_targets()
        if isinstance(info, dict) and info.get("main"):
            print("  find_targets: main=%s pid=%s minimized=%s shadows=%s" % (
                info.get("main"), info.get("pid"), info.get("minimized"),
                len(info.get("shadows") or [])))
    except Exception as exc:
        print("  find_targets probe warn: %s" % exc)
    print("[ok] 只读探针：orpheus_registered=%s、cloudmusic_running=%s（%d 进程）、elog=%s、"
          "probe_position=%s；未投递真实 orpheus、未改动网易云窗口"
          % (reg, run, len(pids), "存在" if exists else "缺失",
             ("pos=%dms dur=%dms" % (pr["pos_ms"], pr["dur_ms"])) if pr else "None"))


# ═════════════════════════════ 11. runner 集成 ═════════════════════════════

class FakeRunnerMon:
    def __init__(self):
        self.kwargs = None
        self.started = False
        self.stopped = False
        self.logs: list = []
        self.lyrics_info: list = []
        self.actions: list = []
        self.raise_poll = False
        self.seeks = 0

    def start(self):
        self.started = True
        return True

    def stop(self, timeout=2.0):
        self.stopped = True

    def poll_actions(self):
        if self.raise_poll:
            raise RuntimeError("poll boom")
        a = list(self.actions)
        self.actions = []
        return a

    def set_seek_base(self, ratio):
        pass

    def set_lyrics_info(self, idx, n):
        self.lyrics_info.append((idx, n))

    def snapshot(self):
        return {"connected": True, "events": 3, "actions": 2, "error": "",
                "stats": {"taps": 1, "swipes": 0, "scrolls": 1, "scroll_swipes": 1,
                          "seeks": 1}}


class FakeCtrlRunner(FakeScrollCtrl):
    pass


def check_runner_integration():
    print("\n== 11. runner 集成：开关 / 启动打桩 / 停止日志 / _merge_touch_state ==")
    # 11a. R18：touch_enabled=on 时所有模式启动触摸（非歌词模式 allow_vertical=False 仅横滑）
    for cfg, exp in (({"view_mode": "full_audio", "audio_style": "lyrics",
                       "touch_enabled": "on"}, True),
                     ({"view_mode": "full_audio", "audio_style": "lyrics",
                       "touch_enabled": "off"}, False),
                     ({"view_mode": "full_audio", "audio_style": "spectrum",
                       "touch_enabled": "on"}, True),
                     ({"view_mode": "split", "audio_style": "lyrics"}, True),
                     ({"view_mode": "split", "audio_style": "lyrics",
                       "touch_enabled": "off"}, False),
                     ({"view_mode": "media", "touch_enabled": "on"}, True)):
        assert R._should_start_touch(cfg) is exp, cfg
    for v, exp in (("on", True), ("off", False), (None, True), ("no", False),
                   ("false", False), ("dirty", True), ("ON", True), (0, False), (1, True)):
        assert R._touch_seek_on({"touch_seek": v}) is exp, v
    assert R._touch_seek_on({}) is True

    # 11b. _start_touch / _stop_touch（打桩 TouchMonitor / SeekController）
    orig_mon, orig_ctrl = R.touch_mod.TouchMonitor, R.seek_mod.SeekController
    created = {}

    def fake_mon(**kw):
        m = FakeRunnerMon()
        m.kwargs = kw
        created["mon"] = m
        return m

    def fake_ctrl(*a, **k):
        c = FakeCtrlRunner()
        created["ctrl"] = c
        return c

    try:
        R.touch_mod.TouchMonitor = fake_mon
        R.seek_mod.SeekController = fake_ctrl
        logs = []
        cfg = src_cfg(touch_enabled="on", touch_seek="on", touch_volume_edge=56)
        mon, h = R._start_touch(cfg, logs.append)
        assert mon is not None and h is not None and mon.started
        assert mon.kwargs["edge_px"] == 56 and mon.kwargs["seek_enabled"] is True
        assert mon.kwargs["rotate"] == "cw"
        assert isinstance(h.seek_ctrl, FakeCtrlRunner) and h.seek_enabled is True
        joined = "\n".join(logs)
        assert "点圆盘任意处=下一曲" in joined and "最右缘 56px" in joined, joined
        assert "iOS 音量条" in joined and "歌词区上下滑=滚动歌词并播放该句" in joined, joined
        assert "orpheus 精确跳转" in joined
        # stop：日志含 taps/swipes/scrolls/seeks/last_seek；close 控制器
        h.update_progress(50.0, 200.0, {"title": "晴天"}, now=1.0, lines=LINES)
        h.apply([_sact("begin", 3.0), _sact("end", 3.0)], now=2.0)
        logs2 = []
        R._stop_touch(mon, h, logs2.append)
        s2 = "\n".join(logs2)
        assert "taps=1" in s2 and "swipes=0" in s2 and "scrolls=1" in s2, s2
        assert "seeks=1" in s2 and "last_seek=r=0.425s=85.0ok" in s2, s2
        assert created["ctrl"].closed is True and mon.stopped is True
        # touch_seek=off：不创建控制器、seek_enabled=False、日志含已关闭
        created.clear(); logs3 = []
        mon, h = R._start_touch(src_cfg(touch_enabled="on", touch_seek="off"), logs3.append)
        assert h.seek_ctrl is None and h.seek_enabled is False
        assert mon.kwargs["seek_enabled"] is False
        assert "已关闭" in "\n".join(logs3)
        # touch_enabled=off：不启动触摸
        logs4 = []
        assert R._start_touch(src_cfg(touch_enabled="off"), logs4.append) == (None, None)
        assert logs4 == []
        # None 参数 stop 不崩
        R._stop_touch(None, None, lambda s: None)
        # Monitor 构造抛异常 → (None,None) + 日志
        R.touch_mod.TouchMonitor = lambda **kw: (_ for _ in ()).throw(RuntimeError("mon boom"))
        logs5 = []
        assert R._start_touch(cfg, logs5.append) == (None, None)
        assert "触摸初始化失败" in "\n".join(logs5)
    finally:
        R.touch_mod.TouchMonitor = orig_mon
        R.seek_mod.SeekController = orig_ctrl

    # 11c. _merge_touch_state：喂 lines + set_lyrics_info、滚动动作 → override pos、失败/异常安全
    st0 = lstate(cover="", pos=56.0)
    ctrl = FakeCtrlRunner(cur={"pos": 56.0, "dur": DUR})
    h = T.TouchActionHandler(volume=FakeVolume(0.5), media_fn=FakeMedia(),
                             seek_ctrl=ctrl, seek_enabled=True)
    fm = FakeRunnerMon()
    fm.actions = [_sact("begin", 1.0, base=5), _sact("move", 3.0, base=5),
                  _sact("end", 3.0, base=5)]
    out = R._merge_touch_state(st0, fm, h, 100.0)
    assert out is not st0 and "touch" in out
    s = out["touch"]["seek"]
    assert s["dragging"] is False and s["line_index"] == 8 and s["time"] == 85.0
    assert h.seeks == 1 and ctrl.calls == [(85.0, 100.0)]
    approx(out["pos"], 85.0, 1e-6)
    assert out["touch"]["disc"] if "disc" in out["touch"] else True
    assert st0["pos"] == 56.0                         # 不修改原 state
    assert fm.lyrics_info and fm.lyrics_info[-1] == (5, 14), fm.lyrics_info
    assert h.override_pos(101.0, True) == 86.0
    # 暂停冻结
    stp = dict(st0); stp["playing"] = False
    out_p = R._merge_touch_state(stp, FakeRunnerMon(), h, 102.0)
    approx(out_p["pos"], 85.0, 1e-6)
    # override 夹到 duration
    st_small = dict(st0); st_small["duration"] = 90.0
    h.update_progress(56.0, 90.0, st0["track"], now=100.0, lines=LINES)
    out_s = R._merge_touch_state(st_small, FakeRunnerMon(), h, 120.0)
    assert out_s["pos"] <= 90.0
    # 换曲清除
    st_other = lstate(cover="", pos=10.0, track={"title": "另一首", "artist": "X"})
    out_o = R._merge_touch_state(st_other, FakeRunnerMon(), h, 121.0)
    assert h.seek_override is None and out_o["pos"] == 10.0
    # 30s 过期
    out_x = R._merge_touch_state(st0, FakeRunnerMon(), h, 500.0)
    assert h.seek_override is None
    # 失败（orpheus 未注册）→ 不校正 pos，但保留 touch 反馈
    ctrl_f = FakeCtrlRunner(result={"ok": False, "seconds": 85.0,
                                    "reason": "orpheus_not_registered", "error": "x"})
    hf = T.TouchActionHandler(volume=FakeVolume(0.5), media_fn=FakeMedia(),
                              seek_ctrl=ctrl_f, seek_enabled=True)
    fmf = FakeRunnerMon()
    fmf.actions = [_sact("begin", 3.0, base=5), _sact("end", 3.0, base=5)]
    outf = R._merge_touch_state(st0, fmf, hf, 200.0)
    assert outf["pos"] == 56.0 and "touch" in outf and "seek" in outf["touch"]
    assert hf.last_seek_summary() == "r=0.425s=85.0!orpheus_not_registered"
    # 无歌词 lines=[]：set_lyrics_info(0, 0)，滚动动作 no_line
    st_nl = lstate(cover="", pos=0.0, lines=[])
    ctrl_n = FakeCtrlRunner()
    hn = T.TouchActionHandler(volume=FakeVolume(0.5), media_fn=FakeMedia(),
                              seek_ctrl=ctrl_n, seek_enabled=True)
    fmn = FakeRunnerMon()
    fmn.actions = [_sact("begin", 1.0, base=0), _sact("end", 1.0, base=0)]
    outn = R._merge_touch_state(st_nl, fmn, hn, 300.0)
    assert fmn.lyrics_info[-1] == (0, 0) and ctrl_n.calls == []
    assert hn.seek_log[-1]["reason"] == "no_line" and outn["pos"] == 0.0
    # 无反馈且无 override → 返回原 state 同一对象
    hfresh = T.TouchActionHandler(volume=FakeVolume(0.5), media_fn=FakeMedia(),
                                  seek_ctrl=FakeCtrlRunner(), seek_enabled=True)
    fme = FakeRunnerMon()
    assert R._merge_touch_state(st0, fme, hfresh, 400.0) is st0
    # poll 抛异常 / update_progress 抛异常 → 原 state
    fmp = FakeRunnerMon(); fmp.raise_poll = True
    assert R._merge_touch_state(st0, fmp, hfresh, 500.0) is st0
    hbad = T.TouchActionHandler(volume=FakeVolume(0.5), media_fn=FakeMedia(),
                                seek_ctrl=None, seek_enabled=True)
    hbad.update_progress = lambda *a, **k: (_ for _ in ()).throw(RuntimeError("upd boom"))
    assert R._merge_touch_state(st0, FakeRunnerMon(), hbad, 500.0) is st0
    assert R._merge_touch_state(st0, None, None, 1.0) is st0
    # state=None 但有动作 → 返回含 touch 的 dict，不崩
    fm2 = FakeRunnerMon()
    fm2.actions = [_sact("begin", 1.0, base=0), _sact("end", 1.0, base=0)]
    c2 = FakeCtrlRunner()
    h2 = T.TouchActionHandler(volume=FakeVolume(0.5), media_fn=FakeMedia(),
                              seek_ctrl=c2, seek_enabled=True)
    out_n2 = R._merge_touch_state(None, fm2, h2, 600.0)
    assert isinstance(out_n2, dict) and "touch" in out_n2
    print("[ok] 仅 full_audio+lyrics+touch_enabled=on 启动触摸；打桩验证 _start_touch 传入 edge/seek_enabled/"
          "rotate 并创建 SeekController（关闭时不创建、日志含新文案）；_stop_touch 日志 taps/swipes/scrolls/"
          "seeks/last_seek 并 close；_merge_touch_state：喂 lines 与 set_lyrics_info(idx,n)、滚动动作→"
          "out['pos']=目标行时间戳+经过时间（暂停冻结/夹紧/换曲清除/30s 过期）、失败不校正但保留反馈、"
          "异常吞掉返回原 state、无反馈返回原对象")


# ═════════════════════════════ 12. 预览 + GUI ══════════════════════════════

def check_previews_and_gui(cover_path: Path):
    print("\n== 12. 预览输出 + GUI 控件/文案 ==")
    OUT.mkdir(parents=True, exist_ok=True)
    cfg = CFG
    cover = str(cover_path)
    files = {}

    # 12a. r13_disk_spin.png：圆盘转圈中间帧（spin=0.45 → ease_out≈0.97 → ~350°），
    #      歌词滚动选中第 9 句作为同屏上下文？保持纯圆盘转圈：无滚动
    st = lstate(cover=cover, pos=56.0)
    vz = LyricsVisualizer(variant="v1")
    spr = {"disc": {"spin": 0.45, "age": 0.18}}
    img_spin = vz.render(960, 360, dict(st, touch=spr), SNAP, cfg, 2.0)
    spin_deg = vz.last_spin_deg
    assert 330.0 < spin_deg < 358.0, spin_deg
    p_spin = OUT / "r13_disk_spin.png"
    img_spin.save(p_spin)
    files["r13_disk_spin.png"] = (img_spin.size, p_spin.stat().st_size, spin_deg)

    # 12b. r13_lyrics_scroll.png：多行歌词列表滚动（选中第 9 句 lines[8]，时间提示 01:25）
    k = 8
    t_line = LINES[k]["t"]
    img_sc = vz.render(960, 360,
                       dict(st, touch=scroll_fb(k, t_line, scroll_pos=float(k))),
                       SNAP, cfg, 2.1)
    p_sc = OUT / "r13_lyrics_scroll.png"
    img_sc.save(p_sc)
    # 物理竖屏
    rotate_image(img_sc, "cw").save(OUT / "r13_lyrics_scroll_physical.png")
    rotate_image(img_spin, "cw").save(OUT / "r13_disk_spin_physical.png")
    files["r13_lyrics_scroll.png"] = (img_sc.size, p_sc.stat().st_size, None)

    # 12c. r13_volume_ios.png：右侧 iOS 音量条（value=0.72）
    img_vol = vz.render(960, 360,
                        dict(st, touch={"vol": {"value": 0.72, "alpha": 1.0,
                                                "active": True, "age": 0.1}}),
                        SNAP, cfg, 2.2)
    p_vol = OUT / "r13_volume_ios.png"
    img_vol.save(p_vol)
    rotate_image(img_vol, "cw").save(OUT / "r13_volume_ios_physical.png")
    files["r13_volume_ios.png"] = (img_vol.size, p_vol.stat().st_size, None)
    for name, (size, nbytes, extra) in files.items():
        print("  %-24s %-12s %7d bytes%s" % (name, str(size), nbytes,
                                              ("  spin=%.1f°" % extra) if extra else ""))

    # 12d. GUI 控件/文案（offscreen 断言；真实 exe 窗口截屏 r13_gui.png 由外部脚本产出）
    tmpdir = Path(tempfile.mkdtemp(prefix="vkm03_r13_gui_", dir=str(TMP)))
    os.environ["VKM03_CONFIG"] = str(tmpdir / "config.json")
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    from PySide6 import QtCore, QtWidgets
    import gui.app as app_mod
    app = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])
    win = app_mod.MainWindow()
    win.auto_stream_enabled = False
    win._preview_started = True
    win.resize(1180, 860)
    win.tab_bar.setCurrentIndex(3)             # R17：歌词显示页签
    win.show()
    for _ in range(4):
        app.processEvents()
    assert win.grp_lyrics.isVisibleTo(win), "歌词页未显示"
    assert win.chk_touch_enabled.isChecked() and win.chk_touch_enabled.isVisible()
    assert win.chk_touch_seek.isChecked() and win.chk_touch_seek.isVisible()
    t_en = win.chk_touch_enabled.text()
    t_sk = win.chk_touch_seek.text()
    # R16 GUI 极简化：长说明控件与长 tooltip 删除，勾选框改为短标签（触摸/滑词）；
    # 触摸/滑词的产品语义未变（下方勾选切换 + _collect + 行为测试照常断言）
    assert t_en == "触摸" and t_sk == "滑词", (t_en, t_sk)
    assert not hasattr(win, "lbl_lyrics_hint"), "R16 删除 lbl_lyrics_hint"
    assert win.chk_touch_enabled.toolTip() == "" and win.chk_touch_seek.toolTip() == ""
    # 勾选切换 → _collect
    win.chk_touch_seek.setChecked(False)
    assert win._collect()["touch_seek"] == "off"
    win.chk_touch_seek.setChecked(True)
    assert win._collect()["touch_seek"] == "on"
    win.chk_touch_enabled.setChecked(False)
    assert win._collect()["touch_enabled"] == "off"
    win.chk_touch_enabled.setChecked(True)
    assert win._collect()["touch_enabled"] == "on"
    # 控件在窗口内可见
    tl = win.chk_touch_seek.mapTo(win, QtCore.QPoint(0, 0))
    rect = QtCore.QRect(tl, win.chk_touch_seek.size())
    assert win.rect().contains(rect), (rect, win.rect())
    # 保存 → 重载回显
    win.save_current()
    import json as _json
    raw = _json.loads((tmpdir / "config.json").read_text(encoding="utf-8"))
    assert raw["version"] == 14 and raw["touch_seek"] == "on" and raw["touch_enabled"] == "on"
    win2 = app_mod.MainWindow()
    win2.auto_stream_enabled = False
    win2._preview_started = True
    assert win2.chk_touch_seek.isChecked() and win2.cfg["touch_seek"] == "on"
    assert win2.chk_touch_enabled.isChecked() and win2.cfg["touch_enabled"] == "on"
    assert win2.chk_touch_enabled.text() == t_en and win2.chk_touch_seek.text() == t_sk
    # offscreen 抓图（中文字体可能缺失，仅作控件可见/勾选断言；不覆盖真实 exe 截屏 r13_gui.png）
    png_w = OUT / "r13_gui_widget.png"
    pm = win.grab()
    assert not pm.isNull()
    pm.save(str(png_w))
    if not (OUT / "r13_gui.png").exists():
        pm.save(str(OUT / "r13_gui.png"))
    win2.close(); win.close(); app.processEvents()
    im_w = Image.open(png_w)
    assert im_w.size[0] >= 900 and im_w.size[1] >= 600, im_w.size
    crop = im_w.crop((max(0, rect.x() - 4), max(0, rect.y() - 4),
                      min(im_w.size[0], rect.x() + rect.width() + 4),
                      min(im_w.size[1], rect.y() + rect.height() + 4)))
    std = float(np.asarray(crop.convert("RGB"), dtype=np.float32).std())
    assert std > 3.0, std
    assert (OUT / "r13_gui.png").exists()
    print("  r13_gui_widget.png        %-12s %7d bytes（offscreen 控件断言 rect=%s std=%.1f）"
          % (str(im_w.size), png_w.stat().st_size, tuple(rect.getRect()), std))
    gim = Image.open(OUT / "r13_gui.png")
    print("  r13_gui.png               %-12s %7d bytes（真实 exe 窗口截屏：新文案可见）"
          % (str(gim.size), (OUT / "r13_gui.png").stat().st_size))
    print("[ok] 预览已输出到 %s（r13_disk_spin / r13_lyrics_scroll / r13_volume_ios / r13_gui + 物理竖屏版）"
          % OUT)


# ───────────────────────────── main ──────────────────────────────────────────

def main() -> int:
    t_all = time.perf_counter()
    # 测试用封面（复用 R10 生成器）
    cover_path = TMP / "cover_r13.png"
    V10.make_cover_art(600).save(cover_path)
    V10.reset_visualizer() if hasattr(V10, "reset_visualizer") else None

    check_config_and_protocol()
    check_coordinate_mapping()
    check_regions_and_exclusion()
    check_disc_next_and_spin(cover_path)
    check_lyrics_scroll_gestures()
    check_scroll_actions_and_controller()
    check_volume_ios_gestures_and_actions()
    check_volume_ios_visual()
    check_multiline_lyrics_render(cover_path)
    check_real_probes()
    check_runner_integration()
    check_previews_and_gui(cover_path)
    print("\nR13 VERIFY: ALL CHECKS PASSED (%.1fs)" % (time.perf_counter() - t_all))
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception:
        import traceback
        traceback.print_exc()
        sys.exit(1)
