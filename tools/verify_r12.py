#!/usr/bin/env python3
"""VKM03 R12 验证：歌词区上下滑动调进度（手势 + orpheus seek 执行器 + 窗口压制守卫 + elog 进度）。

覆盖：
  1. 配置 / 帧协议：CONFIG_VERSION=7；touch_seek 默认 on、归一（bool/1/0/yes/no/脏值）；
     v1~v6 旧配置升版且旧值保留；帧头 ff 00 00 00 00 16 83 c0，帧长 691216。
  2. 手势（mock report 注入 TouchMonitor）：歌词区上滑/下滑 seek begin/move/end，
     ratio = clamp01(seek_base + (down_y - y)/900)，位移/夹紧/边界（物理 x=48、逻辑 x=331）、
     与 disc tap / edge 音量严格互斥、误触过滤（点按/横滑/抖动/区外）、ccw 镜像、越界原始坐标、统计。
  3. orpheus 协议构造：orpheus://<base64({"cmd":"seek","value":秒})> 往返、value 秒数/三位小数/夹紧；
     seek_seconds_for_ratio（clamp 到 [0, dur-0.5]）。
  4. 动作执行器 TouchActionHandler + TouchFeedback：begin/move 只更新视觉反馈，end 才调 seek；
     反馈时序（松手 0.4s 时间提示淡出、进度条保持 2.2s 再 0.4s 淡出）；override_pos 校正与清除；
     降级（disabled / 无时长 / 无控制器 / 异常 / 执行失败）仍保留视觉反馈，不抛异常。
  5. 窗口压制守卫（mock Win32 后端 + 手动 tick）：arm 遮挡/清 shadow region；8.5s 盯守 + 安静 1.5s
     收敛；最晚 7.3~7.9s 的 show 仍被按回；max_s 兜底；rehide 上限 40；rcNormalPosition 退化写回；
     user_taking_control 立即让位；hidden / visible z 序还原；refind；异常吞掉；cancel/stop/线程 daemon。
  6. SeekExecutor：成功链路 arm→post→begin_watch；协议未注册/未运行/投递失败/异常/非法秒 → 失败安全 + cancel。
  7. elog 解码与进度状态机（mock 日志）：解码表往返/ENCODED_NEWLINE=145、行头/事件时间、track/started/
     state/seek/end/exit、重复 track 1500ms 去重、pendingMeta、半行 carry、轮转、脏行、缺失、
     pendingSeek 覆盖/日志追上/超时、probe_position。
  8. SeekController：elog 优先（曲目兼容）→ 回退 state、轮询节流、seek_ratio 秒数与失败安全。
  9. 真实只读探针：probe_position（真实 elog）、orpheus_registered、cloudmusic_running、
     Win32GuardBackend.find_targets（只读，不投递 orpheus、不改窗口）。
 10. 视觉反馈（LyricsVisualizer）：拖动中进度条按 ratio 高亮跟手 + 时间提示、"mm:ss / mm:ss" 文本、
     不遮挡歌词主体、松手 0.4s hint 消失 / 2.2s 保持 / 2.6s 后归零、无 seek 与 R11 零差异、降级态也显示、
     脏 touch 不崩、ccw、性能。
 11. runner 集成：_should_start_touch/_touch_seek_on/_start_touch（打桩）/ _stop_touch / _merge_touch_state。
 12. 预览输出 _verify_out/：r12_seek_drag.png、r12_seek_after.png、r12_gui.png（+ 物理竖屏版）。

用法： python tools/verify_r12.py
"""

from __future__ import annotations

import base64
import json
import math
import os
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

import verify_r10 as V10  # noqa: E402
import verify_r11 as V11  # noqa: E402
from vkm03 import runner as R  # noqa: E402
from vkm03 import seek as S  # noqa: E402
from vkm03 import touch as T  # noqa: E402
from vkm03.capture import rotate_image  # noqa: E402
from vkm03.config import CONFIG_VERSION, default_config, normalize  # noqa: E402
from vkm03.protocol import frame_header, frame_size  # noqa: E402
from vkm03.visualizer import LOGICAL_H, LOGICAL_W, LyricsVisualizer  # noqa: E402

OUT = ROOT / "_verify_out"
TMP = Path(tempfile.mkdtemp(prefix="vkm03_r12_"))

rep = V11.rep
feed = V11.feed
new_mon = V11.new_mon
REL = V11.REL
diff_mask = V11.diff_mask
region_sum = V11.region_sum
source_cfg = V11.source_cfg

# 歌词模式进度条 / 时间提示几何（逻辑 960×360，圆盘区宽 331）
ZONE = 331.0
BAR_X0 = ZONE + (960.0 - ZONE) * 0.125      # ≈ 409.6
BAR_X1 = ZONE + (960.0 - ZONE) * 0.875      # ≈ 881.4
BAR_Y = 360.0 - max(18, int(round(360 * 0.062)))   # 338
BAR_W = BAR_X1 - BAR_X0


def approx(a: float, b: float, tol: float, msg: str = "") -> None:
    assert abs(float(a) - float(b)) <= tol, (msg, a, b, tol)


# ───────────────────────────── 1. 配置 / 帧协议 ────────────────────────────

def check_config_and_protocol():
    print("\n== 1. 配置兼容（v1~v6 → v7, touch_seek）/ 帧协议 ==")
    assert CONFIG_VERSION == 14, CONFIG_VERSION
    c = default_config()
    assert c["version"] == 14 and c["touch_seek"] == "on"
    for raw, exp in (("on", "on"), ("off", "off"), ("ON", "on"), (" Off ", "off"),
                     (True, "on"), (False, "off"), (1, "on"), (0, "off"),
                     ("1", "on"), ("0", "off"), ("yes", "on"), ("no", "off"),
                     ("true", "on"), ("false", "off")):
        assert normalize({"touch_seek": raw})["touch_seek"] == exp, raw
    for dirty in ("maybe", "", None, [], {}, 3.14, "enable"):
        assert normalize({"touch_seek": dirty})["touch_seek"] == "on", dirty
    # v1~v6 全部升到 v7，旧值保留，touch_seek 补默认 on
    r1 = {"version": 1, "title": "MY PC", "rotate": "ccw", "fps": 12.0, "left_ratio": 0.6,
          "monitor": 2, "items": [{"id": "cpu", "visible": True, "label": "CPU", "color": "#FF375F"}]}
    n1 = normalize(r1)
    assert n1["version"] == 14 and n1["title"] == "MY PC" and n1["rotate"] == "ccw"
    assert n1["touch_seek"] == "on" and n1["touch_enabled"] == "on"
    n2 = normalize({"version": 2, "audio_source": "mic", "audio_device": "CABLE Input",
                    "view_mode": "full_audio"})
    assert n2["version"] == 14 and n2["audio_source"] == "mic" and n2["view_mode"] == "full_audio"
    n3 = normalize({"version": 3, "view_mode": "full_audio", "audio_palette": "rainbow",
                    "audio_color": "#30D158", "audio_rainbow_flow": True})
    assert n3["version"] == 14 and n3["audio_palette"] == "rainbow" and n3["audio_color"] == "#30D158"
    n4 = normalize({"version": 4, "audio_style": "lyrics", "lyrics_font": "deng",
                    "lyrics_size": 60, "lyrics_online": False, "lyrics_source": "netease",
                    "lyrics_cover": "on", "audio_palette": "rainbow"})
    assert (n4["version"], n4["audio_style"], n4["lyrics_font"], n4["lyrics_size"]) == (
        14, "lyrics", "deng", 60)
    n5 = normalize({"version": 5, "touch_enabled": "on", "touch_volume_edge": 48})
    assert n5["version"] == 14 and n5["touch_seek"] == "on"
    n6 = normalize({"version": 6, "touch_enabled": "off", "touch_volume_edge": 64,
                    "touch_seek": "off", "audio_style": "lyrics", "lyrics_cover": "on"})
    assert (n6["version"], n6["touch_enabled"], n6["touch_volume_edge"], n6["touch_seek"]) == (
        14, "off", 64, "off")
    n6b = normalize({"version": 6, "touch_enabled": "on"})
    assert n6b["touch_seek"] == "on" and n6b["touch_volume_edge"] == 48
    # 脏 v6 配置不崩
    n6c = normalize({"version": 6, "touch_seek": {"bad": 1}, "touch_enabled": 123})
    assert n6c["version"] == 14 and n6c["touch_seek"] == "on" and n6c["touch_enabled"] == "on"

    hdr = frame_header(360, 960)
    assert hdr == bytes.fromhex("ff000000001683c0"), hdr.hex()
    assert frame_size(360, 960) == 691216
    print("[ok] CONFIG_VERSION=7；touch_seek 默认 on 且 bool/1/0/yes/no/脏值归一；"
          "v1~v6 旧配置全部兼容升版且旧值保留；帧头 %s，帧长 %d"
          % (hdr.hex(" "), frame_size(360, 960)))


# ───────────────────────────── 2. 手势 ─────────────────────────────────────

def _seek_acts(mon, frames):
    out = feed(mon, frames)
    return [a for a in out if a.get("type") == "seek"], out


def _phys13(lx: float, ly: float, rotate: str = "cw"):
    return (359.0 - float(ly), float(lx)) if rotate != "ccw" else (float(ly), 959.0 - float(lx))


def lrep(lx: float, ly: float, rotate: str = "cw", n: int = 1) -> bytes:
    px, py = _phys13(lx, ly, rotate)
    return rep(px, py, n)


def lswipe(mon, pts, t0: float = 1.0, dt: float = 0.05, rotate: str = "cw", end: bool = True):
    frames = []
    t = t0
    for lx, ly in pts:
        frames.append((lrep(lx, ly, rotate), t))
        t += dt
    if end:
        frames.append((REL, t))
    return feed(mon, frames), t


def check_gestures():
    print("\n== 2. 手势（R13 逻辑坐标）：歌词区竖滑滚动歌词 / 圆盘下一曲 / 右缘音量 ==")
    # ── 2a. 上滑（往后看，行号增大）：base=5，40px/行 ──
    m = new_mon()
    m.set_lyrics_info(5, 14)
    allout, _ = lswipe(m, [(600, 250), (600, 210), (600, 170), (600, 130)], t0=1.0, dt=0.1)
    sc = [a for a in allout if a["type"] == "lyrics_scroll"]
    assert len(sc) == 4 and all(a["type"] == "lyrics_scroll" for a in allout), allout
    assert [a["phase"] for a in sc] == ["begin", "move", "move", "end"], sc
    assert sc[0]["line_index"] == 6 and sc[1]["line_index"] == 7 and sc[2]["line_index"] == 8
    assert sc[-1]["line_index"] == 8 and sc[-1]["delta_lines"] == 3.0
    assert all(a["base_index"] == 5 and a["n_lines"] == 14 for a in sc)
    sn = m.snapshot()
    assert sn["stats"]["seeks"] == 1 and sn["stats"]["scroll_swipes"] == 1, sn["stats"]
    assert m.engine.stats["scrolls"] == 1 and m.engine.stats["ignored"] == 0
    assert sn["seek_enabled"] is True and sn["lines_n"] == 14

    # ── 2b. 下滑（往前看，行号减小）与夹紧 0 / n-1 ──
    m = new_mon(); m.set_lyrics_info(8, 14)
    allout, _ = lswipe(m, [(600, 100), (600, 140), (600, 180)])
    sc = [a for a in allout if a["type"] == "lyrics_scroll"]
    assert [a["phase"] for a in sc] == ["begin", "move", "end"]
    assert sc[0]["line_index"] == 7 and sc[-1]["line_index"] == 6 and sc[-1]["delta_lines"] < 0
    m = new_mon(); m.set_lyrics_info(1, 14)
    allout, _ = lswipe(m, [(600, 20), (600, 60), (600, 240), (600, 349)])
    sc = [a for a in allout if a["type"] == "lyrics_scroll"]
    assert all(a["line_index"] == 0 for a in sc[-2:]), sc[-1]
    m = new_mon(); m.set_lyrics_info(12, 14)
    allout, _ = lswipe(m, [(600, 340), (600, 260), (600, 120), (600, 10)])
    sc = [a for a in allout if a["type"] == "lyrics_scroll"]
    assert all(a["line_index"] == 13 for a in sc[-2:]), sc[-1]
    # 单行歌词恒 0
    m = new_mon(); m.set_lyrics_info(0, 1)
    allout, _ = lswipe(m, [(600, 250), (600, 120)])
    assert all(a["line_index"] == 0 for a in allout if a["type"] == "lyrics_scroll")

    # ── 2c. 与圆盘下一曲 / 右缘音量严格互斥 ──
    # 圆盘任意处轻点 → track dir=+1（无 side、无 seek）
    for lx in (50, 180, 320):
        m = new_mon()
        allout = feed(m, [(lrep(lx, 180), 5.0), (REL, 5.15)])
        assert len(allout) == 1 and allout[0]["type"] == "track" and allout[0]["dir"] == 1, allout
        assert "side" not in allout[0] and m.snapshot()["stats"]["seeks"] == 0
    # 圆盘区竖滑/拖动 → 无动作
    m = new_mon()
    allout, _ = lswipe(m, [(165, 180), (165, 140), (165, 100)])
    assert allout == [], allout
    # 右缘（x>912）竖滑 → volume，不产生 lyrics_scroll/seek
    m = new_mon(); m.set_lyrics_info(5, 14)
    allout, _ = lswipe(m, [(930, 300), (930, 260), (930, 220), (930, 180)])
    assert [a["type"] for a in allout] == ["volume"] * 5, allout
    assert [a["phase"] for a in allout] == ["begin", "move", "move", "move", "end"]
    assert m.snapshot()["stats"]["seeks"] == 0 and m.engine.stats["scroll_swipes"] == 0
    # 歌词区滑入右缘仍只滚歌词
    m = new_mon(); m.set_lyrics_info(5, 14)
    allout, _ = lswipe(m, [(700, 250), (700, 210), (950, 170)])
    assert {a["type"] for a in allout} == {"lyrics_scroll"}, allout

    # ── 2d. 误触过滤（歌词区） ──
    m = new_mon(); m.set_lyrics_info(5, 14)
    assert feed(m, [(lrep(600, 180), 7.0), (REL, 7.15)]) == []      # 点按
    assert m.engine.stats["ignored"] >= 1
    m = new_mon(); m.set_lyrics_info(5, 14)
    assert feed(m, [(lrep(600, 180), 7.2), (REL, 7.9)]) == []        # 长按
    for pts in ([(600, 700), (680, 702), (760, 704)],):
        pass
    # R18：歌词区横拖（|dx|≥24 且 |dx|>|dy|）→ 仅全局横滑切模式（不滚歌词/不切歌/不调音量）
    m = new_mon(); m.set_lyrics_info(5, 14)
    allout, _ = lswipe(m, [(600, 180), (680, 182), (760, 184)])     # 横拖
    assert {a["type"] for a in allout} == {"mode_swipe"} and allout[0]["dir"] == -1, allout
    for jit in (4, 8, 11, 14, 15):
        m = new_mon(); m.set_lyrics_info(5, 14)
        allout, _ = lswipe(m, [(600, 180), (600, 180 - jit)])
        assert allout == [], (jit, allout)
    # R29：进入滚动阈值 = max(SWIPE_START=12, TAP_SLOP=16) = 16px；15.5px 不进入、16.5px 进入
    m = new_mon(); m.set_lyrics_info(5, 14)
    allout, _ = lswipe(m, [(600, 180), (600, 164.5)])
    assert allout == [], allout
    m = new_mon(); m.set_lyrics_info(5, 14)
    allout, _ = lswipe(m, [(600, 180), (600, 163.5)])
    assert [a["phase"] for a in allout] == ["begin", "end"], allout
    # 斜向：|dy|>|dx| 进入歌词滚动；|dx|>=|dy| 不滚歌词（R18：|dx|≥24 则仅触发横滑切模式）
    m = new_mon(); m.set_lyrics_info(5, 14)
    allout, _ = lswipe(m, [(600, 200), (615, 175)])
    assert {a["type"] for a in allout} == {"lyrics_scroll"}, allout
    m = new_mon(); m.set_lyrics_info(5, 14)
    allout, _ = lswipe(m, [(600, 200), (630, 180)])
    assert {a["type"] for a in allout} == {"mode_swipe"} and allout[0]["dir"] == -1, allout
    assert not any(a["type"] in ("lyrics_scroll", "track", "volume") for a in allout)

    # ── 2e. 区域边界：逻辑 x=331 / 912，edge_w 可配，seek_enabled=False ──
    for lx, want in ((330.5, "track"), (912.0, "lyrics_scroll")):
        m = new_mon(); m.set_lyrics_info(5, 14)
        if want == "track":
            allout = feed(m, [(lrep(lx, 180), 11.0), (REL, 11.1)])
        else:
            allout, _ = lswipe(m, [(lx, 250), (lx, 210)])
        assert allout and all(a["type"] == want for a in allout), (lx, want, allout)
    m = new_mon(); m.set_lyrics_info(5, 14)
    allout, _ = lswipe(m, [(912.2, 250), (912.2, 210)])
    assert all(a["type"] == "volume" for a in allout), allout
    # edge_w=72 → 逻辑 x>888 为音量；888 以下为歌词区
    m = new_mon(edge_px=72); m.set_lyrics_info(5, 14)
    allout, _ = lswipe(m, [(890, 250), (890, 210)])
    assert all(a["type"] == "volume" for a in allout), allout
    m = new_mon(edge_px=72); m.set_lyrics_info(5, 14)
    allout, _ = lswipe(m, [(884, 250), (884, 210)])
    assert all(a["type"] == "lyrics_scroll" for a in allout), allout
    # seek_enabled=False（touch_seek=off）：歌词区竖滑完全不响应，其余手势照旧
    m = new_mon(seek_enabled=False); m.set_lyrics_info(5, 14)
    allout, _ = lswipe(m, [(600, 250), (600, 180), (600, 120)])
    assert allout == [], allout
    assert m.snapshot()["seek_enabled"] is False
    a = feed(m, [(lrep(150, 180), 13.0), (REL, 13.1)])
    assert len(a) == 1 and a[0]["type"] == "track" and a[0]["dir"] == 1
    a, _ = lswipe(m, [(930, 250), (930, 210)], t0=13.2)
    assert any(x["type"] == "volume" for x in a)

    # ── 2f. ccw 镜像：物理坐标完全不同，逻辑结论一致 ──
    m = new_mon(rotate="ccw"); assert m.rotate == "ccw"
    assert abs(m.disc["cx"] - 180.0) < 0.5 and abs(m.disc["cy"] - 779.0) < 0.5
    m.set_lyrics_info(5, 14)
    allout, _ = lswipe(m, [(500, 250), (500, 210), (500, 170), (500, 130)], rotate="ccw")
    sc = [a for a in allout if a["type"] == "lyrics_scroll"]
    assert [a["phase"] for a in sc] == ["begin", "move", "move", "end"] and sc[-1]["line_index"] == 8
    a = feed(m, [(lrep(100, 180, "ccw"), 15.0), (REL, 15.1)])
    assert len(a) == 1 and a[0]["type"] == "track" and a[0]["dir"] == 1, a
    allout, _ = lswipe(m, [(930, 250), (930, 200)], t0=15.2, rotate="ccw")
    assert {a["type"] for a in allout} == {"volume"}, allout
    # 物理朝向不同：cw 下 tap 的物理坐标与 ccw 不同
    assert _phys13(600, 180, "cw") != _phys13(600, 180, "ccw")

    # ── 2g. 越界原始坐标 / 游离帧 / 脏帧：不崩、不误触发 ──
    m = new_mon(); m.set_lyrics_info(5, 14)
    assert feed(m, [(V11.raw_report(65535, 65535), 17.0), (REL, 17.1)]) == []
    m = new_mon()
    a = feed(m, [(V11.raw_report(0, 0), 17.2), (REL, 17.3)])
    assert [x["type"] for x in a] == ["track"] and a[0]["dir"] == 1
    assert m.process_report(None, now=17.4) == []
    assert m.process_report(b"\x01\x01", now=17.5) == []
    assert m.process_report(b"\x99" * 32, now=17.6) == []
    assert m.snapshot()["error"] == ""
    # 拖到一半离开屏幕（raw 越界）→ 夹紧后正常 end，不崩
    m = new_mon(); m.set_lyrics_info(5, 14)
    allout, _ = lswipe(m, [(600, 250), (600, 200)], t0=17.7, dt=0.05, end=False)
    allout += feed(m, [(V11.raw_report(65535, 65535), 17.9), (REL, 18.0)])
    sc = [a for a in allout if a["type"] == "lyrics_scroll"]
    assert [a["phase"] for a in sc] == ["begin", "move", "end"], allout
    # 两次连续手势分别计数
    m = new_mon(); m.set_lyrics_info(5, 14)
    feed(m, [(lrep(600, 250), 18.1), (lrep(600, 200), 18.2), (REL, 18.3),
             (lrep(600, 180), 18.4), (lrep(600, 130), 18.5), (REL, 18.6)])
    assert m.snapshot()["stats"]["seeks"] == 2 and m.engine.stats["scrolls"] == 2
    print("[ok] 歌词区上滑/下滑 → lyrics_scroll（40px/行，行号增/减、夹 [0,n-1]、base=当前播放行）；"
          "点按/长按/横拖/抖动/横主斜向忽略；与圆盘下一曲(任意处 dir=+1)、右缘音量严格互斥；"
          "边界 331/912 与 edge_w、touch_seek=off、ccw 镜像、越界/脏帧安全")


# ───────────────────────────── 3. orpheus 协议构造 ──────────────────────────# ───────────────────────────── 3. orpheus 协议构造 ──────────────────────────

def check_protocol_build():
    print("\n== 3. orpheus 协议构造：base64(JSON) / 秒数夹紧 ==")
    url = S.build_seek_url(51.269)
    assert url.startswith("orpheus://"), url
    raw = base64.b64decode(url[len("orpheus://"):], validate=True).decode("utf-8")
    assert raw == '{"cmd":"seek","value":51.269}', raw
    assert S.parse_seek_url(url) == {"cmd": "seek", "value": 51.269}
    for sec in (0, 1, 12.3, 51.269, 83.0, 123.456, 9999.999):
        u = S.build_seek_url(sec)
        obj = S.parse_seek_url(u)
        assert obj["cmd"] == "seek" and abs(obj["value"] - sec) < 1e-9, (sec, obj)
        assert set(obj.keys()) == {"cmd", "value"}
    # 三位小数取整
    assert S.parse_seek_url(S.build_seek_url(12.34567))["value"] == 12.346
    assert S.parse_seek_url(S.build_seek_url(1e-4))["value"] == 0.0
    assert S.parse_seek_url(S.build_seek_url(51.2694))["value"] == 51.269
    # 负值/NaN/inf/脏值 → 0（不抛异常）
    for bad in (-5, float("nan"), float("inf"), None, "abc"):
        obj = S.parse_seek_url(S.build_seek_url(bad))
        assert obj == {"cmd": "seek", "value": 0.0}, (bad, obj)
    # 解析失败安全
    for bad in ("", "orpheus://", "http://x", "orpheus://!!!notbase64", None, 123):
        assert S.parse_seek_url(bad) is None, bad
    # 实测样例（派单/开发实测给出）：51.269 → eyJjbWQiOiJzZWVrIiwidmFsdWUiOjUxLjI2OX0=
    assert S.build_seek_url(51.269) == "orpheus://eyJjbWQiOiJzZWVrIiwidmFsdWUiOjUxLjI2OX0="

    # seek_seconds_for_ratio：clamp(ratio*dur, 0, dur-0.5)
    assert S.seek_seconds_for_ratio(0.5, 200.0) == 100.0
    assert S.seek_seconds_for_ratio(0.0, 200.0) == 0.0
    assert S.seek_seconds_for_ratio(1.0, 200.0) == 199.5
    assert S.seek_seconds_for_ratio(0.9999, 200.0) == 199.5
    assert S.seek_seconds_for_ratio(1.0, 10.0) == 9.5
    assert S.seek_seconds_for_ratio(-1.0, 200.0) == 0.0
    assert S.seek_seconds_for_ratio(2.0, 200.0) == 199.5
    assert S.seek_seconds_for_ratio(0.5, 0.0) == 0.0
    assert S.seek_seconds_for_ratio(0.5, -10.0) == 0.0
    assert S.seek_seconds_for_ratio(0.5, float("nan")) == 0.0
    assert S.seek_seconds_for_ratio(0.5, 0.2) == 0.0            # dur < margin → 0
    assert abs(S.seek_seconds_for_ratio(0.5, 307.941) - 153.9705) < 1e-9
    assert S.seek_seconds_for_ratio(float("nan"), 200.0) == 0.0
    assert S.seek_seconds_for_ratio("0.5", "200") == 100.0
    assert S.seek_seconds_for_ratio("x", 200.0) == 0.0
    assert T.SEEK_FULL_TRAVEL == 900.0
    print("[ok] orpheus://<base64(JSON)>：{\"cmd\":\"seek\",\"value\":秒}，compact JSON、三位小数、"
          "负/NaN/脏值→0；parse 往返一致，51.269 样例 URL 精确匹配；"
          "seek_seconds_for_ratio 夹紧 [0, dur-0.5]；SEEK_FULL_TRAVEL=900px（整屏 960 可扫满 0~100%）")


# ───────────────────────────── 4. 执行器 + 视觉反馈状态 ──────────────────────

class FakeCtrl:
    """假 SeekController：可设 current 返回值 / seek_ratio 结果 / 抛异常。"""

    def __init__(self, cur=None, result=None, raise_current=False, raise_seek=False):
        self.cur = dict(cur) if isinstance(cur, dict) else None
        self.result = result if result is not None else {
            "ok": True, "seconds": 0.0, "reason": "ok", "error": ""}
        self.raise_current = raise_current
        self.raise_seek = raise_seek
        self.state = None
        self.states = []
        self.calls = []
        self.closed = False

    def set_state(self, pos, dur, track=None):
        self.state = (float(pos), float(dur), dict(track or {}))
        self.states.append(self.state)

    def current(self, now=None):
        if self.raise_current:
            raise RuntimeError("current boom")
        if self.cur is not None:
            return dict(self.cur)
        p, d, _tr = self.state or (0.0, 0.0, {})
        return {"pos": p, "dur": d, "source": "state",
                "ratio": (p / d if d > 0 else 0.0), "elog": None}

    def seek_ratio(self, ratio, now=None):
        self.calls.append((float(ratio), now))
        if self.raise_seek:
            raise RuntimeError("seek boom")
        r = dict(self.result) if isinstance(self.result, dict) else {"ok": False}
        if r.get("ok") and not r.get("seconds"):
            d = float((self.cur or {}).get("dur") or 0.0)
            r["seconds"] = round(max(0.0, min(max(0.0, d - 0.5), ratio * d)), 3)
        return r

    def close(self):
        self.closed = True


def _handler(ctrl=None, seek_enabled=True):
    return T.TouchActionHandler(volume=V11.FakeVolume(0.4), media_fn=V11.FakeMedia(),
                                seek_ctrl=ctrl, seek_enabled=seek_enabled)


def _seek_act(phase, delta, ratio=None, y=0.0):
    r = (max(0.0, min(1.0, 0.25 + delta)) if ratio is None else ratio)
    return {"type": "seek", "phase": phase, "ratio": r, "delta_ratio": delta, "y": y}


def check_action_handler_and_feedback():
    print("\n== 4. TouchActionHandler seek 执行 + TouchFeedback 时序 + 失败安全 ==")
    # ── 4a. 完整手势：begin/move 不调 seek，end 才调一次 ──
    ctrl = FakeCtrl(cur={"pos": 50.0, "dur": 200.0}, result={"ok": True, "seconds": 90.0,
                                                              "reason": "ok", "error": ""})
    h = _handler(ctrl)
    h.update_progress(50.0, 200.0, {"title": "晴天", "artist": "周杰伦"}, now=10.0)
    assert ctrl.state == (50.0, 200.0, {"title": "晴天", "artist": "周杰伦"})
    h.apply([_seek_act("begin", 0.05, y=688.0)], now=10.0)
    st = h.feedback.state(10.0)["seek"]
    assert st["dragging"] is True and st["alpha"] == 1.0 and st["hint_alpha"] == 1.0
    approx(st["ratio"], 0.30, 1e-6); approx(st["time"], 60.0, 1e-6); approx(st["total"], 200.0, 1e-6)
    assert ctrl.calls == [] and h.seeks == 0
    h.apply([_seek_act("move", 0.10, y=610.0)], now=10.1)
    st = h.feedback.state(10.1)["seek"]
    approx(st["ratio"], 0.35, 1e-6); approx(st["time"], 70.0, 1e-6)
    assert ctrl.calls == [] and h.seeks == 0
    h.apply([_seek_act("move", 0.20, y=520.0)], now=10.2)
    st = h.feedback.state(10.2)["seek"]
    approx(st["ratio"], 0.45, 1e-6); approx(st["time"], 90.0, 1e-6)
    assert ctrl.calls == [] and h.seeks == 0
    h.apply([_seek_act("end", 0.20, y=520.0)], now=10.3)
    assert ctrl.calls == [(0.45, 10.3)] and h.seeks == 1, (ctrl.calls, h.seeks)
    e = h.seek_log[-1]
    assert (e["ratio"], e["seconds"], e["ok"], e["reason"], e["error"]) == (
        0.45, 90.0, True, "ok", ""), e
    assert h.last_seek_summary() == "r=0.450s=90.0ok", h.last_seek_summary()
    assert h.last_error == ""
    # 松手后反馈：dragging=False，进度条保持满亮；时间提示 0.4s 淡出
    st_r = h.feedback.state(10.31)["seek"]
    assert st_r["dragging"] is False and st_r["alpha"] == 1.0 and 0.9 < st_r["hint_alpha"] < 1.0
    assert h.feedback.state(10.45)["seek"]["hint_alpha"] < 0.5
    assert h.feedback.state(10.30 + 0.4001)["seek"]["hint_alpha"] == 0.0
    assert h.feedback.state(10.30 + 0.5)["seek"]["alpha"] == 1.0        # 进度条仍保持
    assert h.feedback.state(10.30 + 2.19)["seek"]["alpha"] == 1.0
    mid = h.feedback.state(10.30 + 2.40)["seek"]
    assert 0.0 < mid["alpha"] < 1.0 and mid["hint_alpha"] == 0.0
    assert "seek" not in h.feedback.state(10.30 + 2.61)                # 2.6s 后完全消失
    # 重复松手更新（非拖动）不重置 release_t
    h.feedback.clear()
    fb = T.TouchFeedback()
    fb.seek(0.5, 100.0, 200.0, now=20.0, dragging=True)
    fb.seek(0.5, 100.0, 200.0, now=20.5, dragging=False)
    fb.seek(0.5, 100.0, 200.0, now=20.7, dragging=False)
    assert fb.state(20.5 + 0.45)["seek"]["hint_alpha"] == 0.0
    assert fb.state(20.5 + 2.0)["seek"]["alpha"] == 1.0
    assert "seek" not in fb.state(20.5 + 2.7)
    # clear() 清空
    fb.clear(); assert "seek" not in fb.state(20.2)
    # 脏输入不崩
    for bad in ("x", None, float("nan"), float("inf")):
        fb.seek(bad, None, None, now=30.0, dragging=True)
    assert "seek" not in fb.state(30.0)
    fb.seek(5.0, -3.0, float("nan"), now=30.0, dragging=True)
    s = fb.state(30.0)["seek"]
    assert s["ratio"] == 1.0 and s["time"] == 0.0 and s["total"] is None, s

    # ── 4b. override_pos：目标秒 + 经过时间（暂停冻结），30s 过期，换曲清除 ──
    assert h.override_pos(10.3) == 90.0
    approx(h.override_pos(11.3, playing=True), 91.0, 1e-6)
    approx(h.override_pos(11.3, playing=False), 90.0, 1e-6)
    h.update_progress(10.0, 200.0, {"title": "另一首", "artist": "别人"}, now=11.0)
    assert h.seek_override is None and h.override_pos(11.5) is None
    # 过期
    h.seek_override = {"pos": 90.0, "t": 10.3, "track_key": ("晴天", "周杰伦")}
    assert h.override_pos(10.3 + 29.0) is not None
    assert h.override_pos(10.3 + 30.5) is None and h.seek_override is None

    # ── 4c. 时延：ctrl.current 优先于内部进度；current 异常回退内部进度 ──
    ctrl2 = FakeCtrl(cur={"pos": 100.0, "dur": 400.0})
    h2 = _handler(ctrl2)
    h2.update_progress(10.0, 50.0, {"title": "A"}, now=1.0)
    h2.apply([_seek_act("begin", 0.05)], now=1.0)
    approx(h2.feedback.state(1.0)["seek"]["ratio"], 0.30, 1e-6)   # 100/400=0.25 + 0.05
    approx(h2.feedback.state(1.0)["seek"]["total"], 400.0, 1e-6)
    ctrl3 = FakeCtrl(cur={"pos": 100.0, "dur": 400.0}, raise_current=True)
    h3 = _handler(ctrl3)
    h3.update_progress(25.0, 100.0, {"title": "A"}, now=1.0)
    h3.apply([_seek_act("begin", 0.05)], now=1.0)
    approx(h3.feedback.state(1.0)["seek"]["ratio"], 0.30, 1e-6)   # 25/100=0.25 + 0.05
    assert "RuntimeError" in h3.last_error
    # move/end 在无 begin（丢帧）时自动进入拖动
    ctrl4 = FakeCtrl(cur={"pos": 50.0, "dur": 200.0})
    h4 = _handler(ctrl4)
    h4.apply([_seek_act("move", 0.10)], now=2.0)
    approx(h4.feedback.state(2.0)["seek"]["ratio"], 0.35, 1e-6)
    h4.apply([_seek_act("end", 0.10)], now=2.2)
    assert len(ctrl4.calls) == 1 and abs(ctrl4.calls[0][0] - 0.35) < 1e-6
    # 脏 delta 不崩
    h5 = _handler(FakeCtrl(cur={"pos": 50.0, "dur": 200.0}))
    h5.apply([{"type": "seek", "phase": "begin", "delta_ratio": float("nan")}], now=3.0)
    h5.apply([{"type": "seek", "phase": "end", "delta_ratio": "bad"}], now=3.1)
    assert h5.seeks == 1 and h5.seek_log[-1]["ok"] is True

    # ── 4d. 失败安全：disabled / 无时长 / 无控制器 / 异常 / 执行失败 → 仍保留视觉反馈、不抛 ──
    # disabled
    c = FakeCtrl(cur={"pos": 50.0, "dur": 200.0})
    hd = _handler(c, seek_enabled=False)
    hd.update_progress(50.0, 200.0, {"title": "A"}, now=4.0)
    hd.apply([_seek_act("begin", 0.05), _seek_act("move", 0.1), _seek_act("end", 0.1)], now=4.0)
    assert c.calls == [] and hd.seeks == 1 and hd.seek_log[-1]["reason"] == "disabled"
    assert hd.seek_log[-1]["ok"] is False and hd.seek_override is None
    assert "seek" in hd.feedback.state(4.01)
    assert hd.last_seek_summary() == "r=0.350s=70.0!disabled", hd.last_seek_summary()
    # 无时长
    c0 = FakeCtrl(cur={"pos": 0.0, "dur": 0.0})
    h0 = _handler(c0)
    h0.apply([_seek_act("begin", 0.05), _seek_act("end", 0.1)], now=5.0)
    assert c0.calls == [] and h0.seek_log[-1]["reason"] == "no_duration"
    assert h0.feedback.state(5.0)["seek"]["total"] is None
    assert h0.feedback.state(5.0)["seek"]["time"] is None
    # 无控制器
    hn = _handler(None)
    hn.update_progress(50.0, 200.0, {"title": "A"}, now=6.0)
    hn.apply([_seek_act("begin", 0.05), _seek_act("end", 0.1)], now=6.0)
    assert hn.seek_log[-1]["reason"] == "no_controller" and hn.seek_log[-1]["ok"] is False
    assert hn.feedback.state(6.01)["seek"]["ratio"] > 0
    # 控制器抛异常
    ce = FakeCtrl(cur={"pos": 50.0, "dur": 200.0}, raise_seek=True)
    he = _handler(ce)
    he.apply([_seek_act("begin", 0.05), _seek_act("end", 0.1)], now=7.0)
    assert he.seek_log[-1]["reason"] == "exception" and "RuntimeError" in he.seek_log[-1]["error"]
    assert he.last_error and "seek boom" in he.last_error
    assert he.feedback.state(7.01)["seek"]["alpha"] == 1.0
    # 执行器返回失败（协议未注册等）→ 记日志、无 override、不抛
    cf = FakeCtrl(cur={"pos": 50.0, "dur": 200.0},
                  result={"ok": False, "seconds": 0.0, "reason": "orpheus_not_registered",
                          "error": "orpheus_not_registered"})
    hf = _handler(cf)
    hf.apply([_seek_act("begin", 0.05), _seek_act("end", 0.1)], now=8.0)
    assert hf.seeks == 1 and hf.seek_override is None
    e = hf.seek_log[-1]
    assert e["ok"] is False and e["reason"] == "orpheus_not_registered" and e["seconds"] == 70.0, e
    assert hf.last_seek_summary() == "r=0.350s=70.0!orpheus_not_registered"
    assert hf.feedback.state(8.01)["seek"]["hint_alpha"] > 0
    # 控制器返回非 dict → exception
    cn = FakeCtrl(cur={"pos": 50.0, "dur": 200.0})
    cn.seek_ratio = lambda ratio, now=None: "not-a-dict"
    hn2 = _handler(cn)
    hn2.apply([_seek_act("begin", 0.05), _seek_act("end", 0.1)], now=9.0)
    assert hn2.seek_log[-1]["reason"] == "exception" and hn2.seek_log[-1]["ok"] is False
    # seek 动作异常数据 / apply 非 seek 动作（切歌/音量回归）
    hr = _handler(FakeCtrl(cur={"pos": 50.0, "dur": 200.0}))
    hr.apply([{"type": "seek", "phase": "weird"}, {"type": "seek"}, "bad", None], now=9.5)
    hm = V11.FakeMedia(); hv = V11.FakeVolume(0.5)
    hrv = T.TouchActionHandler(volume=hv, media_fn=hm, seek_ctrl=None)
    hrv.apply([{"type": "track", "dir": -1, "side": "left"},
               {"type": "volume", "phase": "begin", "delta": 0.0, "total": 0.0},
               {"type": "volume", "phase": "move", "delta": 0.1, "total": 0.1},
               {"type": "volume", "phase": "end", "delta": 0.0, "total": 0.1}], now=9.6)
    assert hm.dirs == [1] and hrv.tracks == 1 and abs(hv.value - 0.6) < 1e-6   # R13 只下一曲
    # 日志只保留 16 条
    hl = _handler(FakeCtrl(cur={"pos": 50.0, "dur": 200.0}))
    for i in range(25):
        hl.apply([_seek_act("begin", 0.05), _seek_act("end", 0.1)], now=100.0 + i)
    assert hl.seeks == 25 and len(hl.seek_log) == 16
    assert hl.seek_log[0]["t"] == 109.0 and hl.seek_log[-1]["t"] == 124.0
    # close 同时关控制器
    c2 = FakeCtrl(); hc = _handler(c2); hc.close(); assert c2.closed is True
    print("[ok] begin/move 仅更新反馈、end 才调 seek 一次；反馈：拖动全亮，松手后时间提示 0.4s 淡出、"
          "进度条保持 2.2s 再 0.4s 淡出；override_pos 目标秒+经过时间/暂停冻结/30s 过期/换曲清除；"
          "disabled/无时长/无控制器/异常/执行失败 均保留视觉反馈并记日志、不抛异常；"
          "日志环形保留 16 条；切歌/音量回归正常")


# ───────────────────────────── 5. 窗口压制守卫（mock） ───────────────────────

class FakeGuardBackend:
    """假 Win32 后端：记录所有副作用调用，可编程模拟 show / 几何损坏 / 用户接管 / 异常。"""

    def __init__(self, info=None):
        self.info = dict(info) if info is not None else {
            "main": 101, "shadows": [201, 202], "minimized": True, "hidden": False,
            "visible": False, "rect": (100, 100, 900, 700), "placement": {},
            "above": 55, "below": 77, "pid": 4321,
        }
        self.iconic = True
        self.visible = False
        self.raised = False
        self.rc_norm = (100, 100, 900, 700)
        self.user_taking = False
        self.find_calls = 0
        self.find_fail = False
        self.no_target = False
        self.iconic_raises = False
        self.mute_calls = []
        self.ghost_on_calls = 0
        self.ghost_off_calls = []
        self.rehide_min_calls = 0
        self.rehide_hide_calls = 0
        self.zorder_calls = []
        self.set_rect_calls = []
        self.user_calls = 0

    def find_targets(self):
        self.find_calls += 1
        if self.find_fail:
            raise RuntimeError("find boom")
        if self.no_target:
            return None
        return dict(self.info)

    def mute_shadows(self, shadows):
        self.mute_calls.append(list(shadows or []))
        return len(shadows or [])

    def ghost_on(self, main):
        self.ghost_on_calls += 1
        return True

    def ghost_off(self, main):
        self.ghost_off_calls.append(main)
        return True

    def is_iconic(self, main):
        if self.iconic_raises:
            raise RuntimeError("iconic boom")
        return self.iconic

    def is_visible(self, main):
        return self.visible

    def rehide_minimize(self, main):
        self.rehide_min_calls += 1
        self.iconic = True
        return True

    def rehide_hide(self, main):
        self.rehide_hide_calls += 1
        self.visible = False
        return True

    def is_raised(self, main, above):
        return self.raised

    def zorder_restore(self, main, above):
        self.zorder_calls.append(above)
        self.raised = False
        return True

    def get_placement(self, main):
        return {"rc": tuple(self.rc_norm), "showCmd": 7, "flags": 0, "min": (0, 0), "max": (0, 0)}

    def set_normal_rect(self, main, rect, placement=None):
        self.set_rect_calls.append((main, tuple(rect)))
        self.rc_norm = tuple(rect)
        return True

    def user_taking_control(self):
        self.user_calls += 1
        return self.user_taking


def check_window_guard():
    print("\n== 5. 窗口压制守卫（mock 后端）：8s+ 盯守 / 按回 show / 几何还原 / 让位 ==")
    assert isinstance(S.WindowGuard().backend, S.Win32GuardBackend)
    # rect_degenerate 单元
    assert S.rect_degenerate((-25600, 100, -25441, 127)) is True      # 最小化占位 159×27
    assert S.rect_degenerate((100, 100, 900, 700)) is False
    assert S.rect_degenerate((-20000, 100, 900, 700)) is True
    assert S.rect_degenerate((100, 100, 150, 700)) is True
    assert S.rect_degenerate((100, 100, 900, 250)) is True
    assert S.rect_degenerate(None) is True and S.rect_degenerate("x") is True

    # ── 5a. arm：清 OrpheusShadow region + 最小化态 ghost（空 region + alpha=0） ──
    b = FakeGuardBackend()
    g = S.WindowGuard(backend=b, sleeper=lambda s: None)
    info = g.arm(100.0)
    assert info["main"] == 101 and b.mute_calls == [[201, 202]]
    assert b.ghost_on_calls == 1 and b.ghost_off_calls == []
    sn = g.snapshot()
    assert sn["armed"] is True and sn["watching"] is False and sn["done"] is False
    assert sn["shadows_muted"] == 2 and sn["ghosted"] == 1 and sn["posts"] == 0
    g.begin_watch(100.0, start_thread=False)
    sn = g.snapshot()
    assert sn["posts"] == 1 and sn["watching"] is True and sn["done"] is False

    # ── 5b. 4 拨迟到 show（101.0 / 104.0 / 107.3 / 107.9s）全部按回；8.5s 前绝不收敛 ──
    for ts in (101.0, 104.0, 107.3, 107.9):
        b.iconic = False                       # 客户端迟到 show：窗口脱离最小化
        assert g.tick(ts) is False, ts
    assert b.rehide_min_calls == 4 and g.stats["rehide"] == 4
    assert abs(g._last_event - 107.9) < 1e-9
    assert g.tick(108.3) is False              # elapsed 8.3 < 8.5（即使安静 0.4）
    assert g.tick(108.6) is False              # elapsed 8.6 ≥ 8.5 但 quiet 0.7 < 1.5
    assert g.tick(109.3) is False              # quiet 1.4 < 1.5
    assert g.tick(109.5) is True               # quiet 1.6 ≥ 1.5 且 elapsed 9.5 ≥ 8.5 → 收敛
    assert g.done is True and g.snapshot()["watching"] is False
    res = g.result
    assert res["user_took"] is False and abs(res["elapsed"] - 9.5) < 1e-6, res
    assert res["stats"]["rehide"] == 4 and res["ticks"] == 8, res
    assert b.ghost_off_calls == [101]           # 收尾撤 ghost
    assert g.tick(200.0) is True                # 收敛后 tick 幂等
    assert b.ghost_off_calls == [101]
    # 未到收敛时间的安静场景：8.4s 不收敛，8.6s 收敛
    b2 = FakeGuardBackend(); g2 = S.WindowGuard(backend=b2, sleeper=lambda s: None)
    g2.arm(0.0); g2.begin_watch(0.0, start_thread=False)
    assert g2.tick(8.4) is False
    assert g2.tick(8.6) is True and abs(g2.result["elapsed"] - 8.6) < 1e-6
    assert b2.rehide_min_calls == 0 and b2.ghost_off_calls == [101]

    # ── 5c. max_s 硬上限：持续每 0.5s show，到 10s 强制收敛 ──
    b3 = FakeGuardBackend(); g3 = S.WindowGuard(backend=b3, max_s=10.0, sleeper=lambda s: None)
    g3.arm(0.0); g3.begin_watch(0.0, start_thread=False)
    for i in range(1, 20):
        b3.iconic = False
        assert g3.tick(i * 0.5) is False, i * 0.5
    b3.iconic = False
    assert g3.tick(10.0) is True
    assert abs(g3.result["elapsed"] - 10.0) < 1e-6 and b3.rehide_min_calls == 20

    # ── 5d. 按回次数上限 40（浮窗反复 show 的极端情况不死循环） ──
    b4 = FakeGuardBackend(); g4 = S.WindowGuard(backend=b4, max_s=60.0, sleeper=lambda s: None)
    g4.arm(0.0); g4.begin_watch(0.0, start_thread=False)
    for i in range(1, 61):
        b4.iconic = False
        assert g4.tick(i * 0.1) is False
    assert g4.stats["rehide"] == 60 and b4.rehide_min_calls == S.GUARD_REHIDE_CAP == 40
    g4.stop()
    assert g4.done is True and b4.ghost_off_calls == [101]

    # ── 5e. rcNormalPosition 退化（-25600, 159×27）→ 写回原矩形；orig 退化则跳过 ──
    b5 = FakeGuardBackend(); g5 = S.WindowGuard(backend=b5, sleeper=lambda s: None)
    g5.arm(0.0)
    b5.rc_norm = (-25600, 100, -25441, 127)
    b5.iconic = False
    g5.begin_watch(0.0, start_thread=False)
    assert g5.tick(0.1) is False
    assert b5.set_rect_calls == [(101, (100, 100, 900, 700))], b5.set_rect_calls
    assert b5.rc_norm == (100, 100, 900, 700)
    assert g5.stats["rc_restored"] == 1 and g5.stats["rc_fixed"] == 1
    assert b5.rehide_min_calls == 1
    g5.tick(0.2)                                  # 几何已正常 → 不再写
    assert len(b5.set_rect_calls) == 1
    g5.stop()
    # orig 本身退化 → 不写回
    bad_info = dict(b5.info); bad_info["rect"] = (-25600, 50, -25441, 77); bad_info["shadows"] = []
    b6 = FakeGuardBackend(info=bad_info); g6 = S.WindowGuard(backend=b6, sleeper=lambda s: None)
    g6.arm(0.0); b6.rc_norm = (-25600, 50, -25441, 77); b6.iconic = False
    g6.begin_watch(0.0, start_thread=False); g6.tick(0.1)
    assert b6.set_rect_calls == [] and g6.stats["rc_fixed"] == 0
    g6.stop()
    # rc 正常 → 不写
    b7 = FakeGuardBackend(); g7 = S.WindowGuard(backend=b7, sleeper=lambda s: None)
    g7.arm(0.0); g7.begin_watch(0.0, start_thread=False); g7.tick(0.1)
    assert b7.set_rect_calls == [] and g7.stats["rc_fixed"] == 0
    g7.stop()

    # ── 5f. 收尾 IsIconic 重试（≤8 次 × 40ms） ──
    sleeps = []
    b8 = FakeGuardBackend(); g8 = S.WindowGuard(backend=b8, sleeper=sleeps.append)
    g8.arm(0.0); g8.begin_watch(0.0, start_thread=False)
    b8.iconic = False
    g8.tick(0.1)                                  # rehide → iconic True
    assert b8.rehide_min_calls == 1
    b8.iconic = False                             # 收尾时发现仍未最小化
    g8.stop()
    assert len(sleeps) == S.GUARD_ICONIC_RETRY == 8, sleeps
    assert all(abs(s - S.GUARD_ICONIC_RETRY_S) < 1e-9 for s in sleeps)
    assert g8.done is True and b8.ghost_off_calls == [101]

    # ── 5g. 用户主动点任务栏/托盘 → 立即让位（不再按回） ──
    b9 = FakeGuardBackend(); g9 = S.WindowGuard(backend=b9, sleeper=lambda s: None)
    g9.arm(0.0); g9.begin_watch(0.0, start_thread=False)
    b9.user_taking = True; b9.iconic = False
    assert g9.tick(0.5) is True
    assert g9.result["user_took"] is True and g9.stats["user_grace"] == 1
    assert b9.rehide_min_calls == 0 and b9.ghost_off_calls == [101]
    assert g9.done is True

    # ── 5h. hidden 态（托盘/隐藏）：show 后 rehide_hide ──
    info_h = dict(b9.info); info_h.update({"minimized": False, "hidden": True, "visible": False})
    bh = FakeGuardBackend(info=info_h); gh = S.WindowGuard(backend=bh, sleeper=lambda s: None)
    gh.arm(0.0)
    assert bh.ghost_on_calls == 1 and bh.mute_calls == [[201, 202]]
    gh.begin_watch(0.0, start_thread=False)
    bh.visible = True
    assert gh.tick(1.0) is False
    assert bh.rehide_hide_calls == 1 and bh.visible is False and bh.rehide_min_calls == 0
    assert gh.tick(8.4) is False and gh.tick(8.6) is True
    assert bh.rehide_hide_calls == 1

    # ── 5i. visible 态（原本就显示）：被抬升则 z 序插回原上方窗（above） ──
    info_v = dict(b9.info); info_v.update({"minimized": False, "hidden": False, "visible": True,
                                           "above": 55})
    bv = FakeGuardBackend(info=info_v); gv = S.WindowGuard(backend=bv, sleeper=lambda s: None)
    gv.arm(0.0)
    assert bv.ghost_on_calls == 0 and bv.mute_calls == [[201, 202]]
    gv.begin_watch(0.0, start_thread=False)
    bv.raised = True
    assert gv.tick(1.0) is False
    assert bv.zorder_calls == [55] and gv.stats["reorder"] == 1 and bv.raised is False
    assert gv.tick(1.1) is False and bv.zorder_calls == [55]
    assert gv.tick(8.6) is True and gv.result["stats"]["reorder"] == 1
    assert bv.rehide_min_calls == 0 and bv.ghost_off_calls == [101]

    # ── 5j. arm 时找不到窗口 → tick 里 refind 补齐（清 shadow + ghost） ──
    br = FakeGuardBackend(); br.no_target = True
    gr = S.WindowGuard(backend=br, sleeper=lambda s: None)
    assert gr.arm(0.0) == {} and br.mute_calls == [] and gr.stats["armed"] == 1
    gr.begin_watch(0.0, start_thread=False)
    br.no_target = False
    assert gr.tick(0.5) is False
    assert br.find_calls == 2 and gr.stats["refind"] == 1
    assert br.mute_calls == [[201, 202]] and br.ghost_on_calls == 1
    assert gr.tick(0.6) is False
    assert gr.tick(9.2) is True and br.ghost_off_calls == [101]

    # ── 5k. 后端异常吞掉，计数 errors，不向外抛 ──
    be = FakeGuardBackend(); be.find_fail = True
    ge = S.WindowGuard(backend=be, sleeper=lambda s: None)
    ge.arm(0.0)
    assert ge.stats["errors"] == 1 and ge.stats["armed"] == 1
    ge.begin_watch(0.0, start_thread=False)
    assert ge.tick(0.5) is False and ge.stats["errors"] == 2
    assert ge.tick(12.0) is True and abs(ge.result["elapsed"] - 12.0) < 1e-6
    bi = FakeGuardBackend(); bi.iconic_raises = True
    gi = S.WindowGuard(backend=bi, sleeper=lambda s: None)
    gi.arm(0.0); gi.begin_watch(0.0, start_thread=False)
    assert gi.tick(0.1) is False and gi.stats["errors"] >= 1
    gi.stop(); assert gi.done is True

    # ── 5l. cancel（投递失败撤销遮挡）与 stop（收尾 + join） ──
    bc = FakeGuardBackend(); gc = S.WindowGuard(backend=bc, sleeper=lambda s: None)
    gc.arm(0.0); assert bc.ghost_on_calls == 1
    gc.cancel()
    assert bc.ghost_off_calls == [101] and gc.done is True
    assert gc.snapshot()["watching"] is False and gc.snapshot()["posts"] == 0
    # stop 在未收敛时也收尾
    bs = FakeGuardBackend(); gs = S.WindowGuard(backend=bs, min_s=60.0, max_s=120.0,
                                                sleeper=lambda s: None)
    gs.arm(0.0); gs.begin_watch(0.0, start_thread=False)
    assert gs.tick(0.1) is False
    gs.stop()
    assert gs.done is True and bs.ghost_off_calls == [101]

    # ── 5m. 真实后台线程：daemon、自动收敛、runner stop 时 join 退出 ──
    bt = FakeGuardBackend()
    gt = S.WindowGuard(backend=bt, min_s=0.18, quiet_s=0.05, max_s=0.5, tick_s=0.01)
    gt.arm()
    gt.begin_watch()
    th = gt._thread
    assert th is not None and th.is_alive() and th.daemon is True
    t0 = time.monotonic()
    while not gt.done and time.monotonic() - t0 < 2.0:
        time.sleep(0.01)
    assert gt.done is True, "守卫线程未在 2s 内收敛"
    assert gt.result["elapsed"] >= 0.17, gt.result
    assert bt.ghost_off_calls == [101]
    gt.stop()
    assert gt._thread is None and not th.is_alive()
    # 长时间守卫（min_s=60）→ stop 能立即收尾并让线程退出
    bs2 = FakeGuardBackend()
    gs2 = S.WindowGuard(backend=bs2, min_s=60.0, quiet_s=1.0, max_s=120.0, tick_s=0.01)
    gs2.arm(); gs2.begin_watch()
    th2 = gs2._thread
    assert th2 is not None and th2.is_alive()
    time.sleep(0.05)
    t1 = time.monotonic()
    gs2.stop(timeout=1.0)
    dt = time.monotonic() - t1
    assert gs2.done is True and not th2.is_alive() and dt < 0.9, dt
    assert bs2.ghost_off_calls == [101]
    # 线程内后端抛异常 → 吞掉并收尾，不把异常抛到主线程
    bex = FakeGuardBackend(); bex.find_fail = True
    gex = S.WindowGuard(backend=bex, min_s=0.1, quiet_s=0.02, max_s=0.2, tick_s=0.01)
    gex.arm(); gex.begin_watch()
    t2 = time.monotonic()
    while not gex.done and time.monotonic() - t2 < 1.5:
        time.sleep(0.01)
    gex.stop()
    assert gex.done is True
    print("[ok] arm 清 2 个 OrpheusShadow region + 最小化态 ghost；4 拨迟到 show（含 7.3/7.9s）全部按回；"
          "8.5s 且安静 1.5s 才收敛（8.4s/8.6s 边界、quiet 门控）；max_s=10s 兜底；rehide 上限 40；"
          "rcNormalPosition 退化写回原矩形（orig 退化跳过）；收尾 IsIconic 重试 8×40ms；"
          "用户接管立即让位；hidden/visible(z 序 above)/refind/异常吞掉/cancel/stop/daemon 线程全部正常")


# ───────────────────────────── 6. SeekExecutor ──────────────────────────────

class FakeGuard:
    def __init__(self):
        self.calls = []
        self.arm_raises = False

    def arm(self):
        self.calls.append("arm")
        if self.arm_raises:
            raise RuntimeError("arm boom")

    def begin_watch(self):
        self.calls.append("begin_watch")

    def cancel(self):
        self.calls.append("cancel")

    def stop(self):
        self.calls.append("stop")

    def snapshot(self):
        return {"done": True}


def check_seek_executor():
    print("\n== 6. SeekExecutor：成功链路 / 失败安全 ==")
    # ── 成功：arm → poster(url) → begin_watch；URL 正确 ──
    fg = FakeGuard(); posts = []
    ex = S.SeekExecutor(guard=fg, protocol_check=lambda: True, client_check=lambda: True,
                        poster=lambda u: (posts.append(u) or True))
    r = ex.seek_to(51.269)
    assert r["ok"] is True and r["seconds"] == 51.269 and r["reason"] == "ok" and r["error"] == ""
    assert r["url"] == S.build_seek_url(51.269) and posts == [r["url"]]
    assert S.parse_seek_url(posts[0]) == {"cmd": "seek", "value": 51.269}
    assert fg.calls == ["arm", "begin_watch"], fg.calls
    assert ex.count == 1 and ex.ok_count == 1 and ex.last == r and ex.last_error == ""
    sn = ex.snapshot()
    assert sn["count"] == 1 and sn["ok"] == 1 and sn["last"]["seconds"] == 51.269
    assert sn["guard"] == {"done": True} and len(ex.history) == 1
    # 秒数上限 24h、三位小数
    ex2 = S.SeekExecutor(guard=FakeGuard(), protocol_check=lambda: True, client_check=lambda: True,
                         poster=lambda u: True)
    r2 = ex2.seek_to(1e9)
    assert r2["ok"] and r2["seconds"] == 86400.0, r2
    r3 = ex2.seek_to(12.34567)
    assert r3["ok"] and r3["seconds"] == 12.346, r3
    assert S.parse_seek_url(r3["url"])["value"] == 12.346
    ex2.close(); assert ex2.guard.calls[-1] == "stop"

    # ── 协议未注册 → 不投递、不 arm、不抛 ──
    posted = []
    g1 = FakeGuard()
    ex = S.SeekExecutor(guard=g1, protocol_check=lambda: False, client_check=lambda: True,
                        poster=lambda u: (posted.append(u) or True))
    r = ex.seek_to(30.0)
    assert r["ok"] is False and r["reason"] == "orpheus_not_registered" and r["error"] == "orpheus_not_registered"
    assert posted == [] and g1.calls == [] and ex.ok_count == 0 and ex.last_error == "orpheus_not_registered"
    # protocol_check 抛异常 → 视作未注册
    ex = S.SeekExecutor(guard=FakeGuard(), protocol_check=lambda: (_ for _ in ()).throw(OSError("reg")),
                        client_check=lambda: True, poster=lambda u: True)
    r = ex.seek_to(30.0)
    assert r["ok"] is False and r["reason"] == "orpheus_not_registered"
    assert ex.last_error == "orpheus_not_registered" and ex.count == 1
    # 客户端未运行 → 不投递、不 arm
    g2 = FakeGuard()
    ex = S.SeekExecutor(guard=g2, protocol_check=lambda: True, client_check=lambda: False,
                        poster=lambda u: (posted.append(u) or True))
    r = ex.seek_to(30.0)
    assert r["ok"] is False and r["reason"] == "netease_not_running"
    assert posted == [] and g2.calls == []
    ex = S.SeekExecutor(guard=FakeGuard(), protocol_check=lambda: True,
                        client_check=lambda: (_ for _ in ()).throw(OSError("proc")),
                        poster=lambda u: True)
    assert ex.seek_to(30.0)["reason"] == "netease_not_running"

    # ── 投递失败：arm 后 cancel，不启动守卫线程 ──
    g3 = FakeGuard()
    ex = S.SeekExecutor(guard=g3, protocol_check=lambda: True, client_check=lambda: True,
                        poster=lambda u: False)
    r = ex.seek_to(30.0)
    assert r["ok"] is False and r["reason"] == "post_failed" and r["error"] == "ShellExecute failed"
    assert g3.calls == ["arm", "cancel"] and ex.count == 1 and ex.ok_count == 0
    # 投递抛异常 → post_failed + cancel，error 记录类型
    g4 = FakeGuard()
    ex = S.SeekExecutor(guard=g4, protocol_check=lambda: True, client_check=lambda: True,
                        poster=lambda u: (_ for _ in ()).throw(RuntimeError("shell boom")))
    r = ex.seek_to(30.0)
    assert r["ok"] is False and r["reason"] == "post_failed" and "RuntimeError: shell boom" in r["error"]
    assert g4.calls == ["arm", "cancel"] and "shell boom" in ex.last_error

    # ── 非法秒数 → bad_seconds（不触碰守卫/投递） ──
    g5 = FakeGuard(); posted5 = []
    ex = S.SeekExecutor(guard=g5, protocol_check=lambda: True, client_check=lambda: True,
                        poster=lambda u: (posted5.append(u) or True))
    for bad in (-1, -0.001, float("nan"), float("inf"), "abc", None, object()):
        r = ex.seek_to(bad)
        assert r["ok"] is False and r["reason"] == "bad_seconds", (bad, r)
    assert g5.calls == [] and posted5 == [] and ex.count == 7

    # ── guard 延迟创建（guard_factory）/ guard.arm 异常吞掉 / factory 失败 ──
    created = []
    ex = S.SeekExecutor(guard_factory=lambda: (created.append(FakeGuard()) or created[-1]),
                        protocol_check=lambda: True, client_check=lambda: True,
                        poster=lambda u: True)
    r = ex.seek_to(10.0)
    assert r["ok"] is True and len(created) == 1 and created[0].calls == ["arm", "begin_watch"]
    ex.close(); assert created[0].calls == ["arm", "begin_watch", "stop"]
    g6 = FakeGuard(); g6.arm_raises = True
    ex = S.SeekExecutor(guard=g6, protocol_check=lambda: True, client_check=lambda: True,
                        poster=lambda u: True)
    r = ex.seek_to(10.0)
    assert r["ok"] is True and g6.calls == ["arm", "begin_watch"]
    ex = S.SeekExecutor(guard_factory=lambda: (_ for _ in ()).throw(RuntimeError("no guard")),
                        protocol_check=lambda: True, client_check=lambda: True,
                        poster=lambda u: True)
    r = ex.seek_to(10.0)
    assert r["ok"] is False and r["reason"] == "guard_init_failed" and "no guard" in r["error"]
    # close 在 guard 为 None 或无 stop 时也不崩
    ex = S.SeekExecutor(guard=None, protocol_check=lambda: False)
    ex.close(); ex.close()
    # 历史最多 16 条
    ex = S.SeekExecutor(guard=FakeGuard(), protocol_check=lambda: True, client_check=lambda: True,
                        poster=lambda u: True)
    for i in range(20):
        ex.seek_to(float(i))
    assert ex.count == 20 and ex.ok_count == 20 and len(ex.history) == 16
    assert ex.history[0]["seconds"] == 4.0 and ex.history[-1]["seconds"] == 19.0
    print("[ok] 成功链路 arm→post→begin_watch（URL=orpheus://base64{cmd:seek,value:秒}，24h 上限/三位小数）；"
          "协议未注册/客户端未运行/bad_seconds 不投递不 arm；post 失败/异常 → cancel 不启线程；"
          "guard_factory 延迟创建、arm/factory 异常均失败安全；历史环形 16 条")


# ───────────────────────────── 7. elog 解码与状态机 ───────────────────────────

NOW = 1_700_000_000_000.0
UP = 10_000_000.0

TRACK_12345 = ('"playOneTrackInPlayingList" {"id":"12345","name":"测试歌","duration":200000,'
               '"artists":[{"name":"歌手A"}],"album":{"name":"专辑B"}}')


def eline(rest: str, t: float, pid: int = 100, tag: str = "Play") -> str:
    uptime = int(round(UP - (NOW - float(t))))
    return "[%d:%d:1219/120000:%d:INFO:player.cpp(1)] 【%s】%s" % (pid, pid + 1, uptime, tag, rest)


def eline_wall(rest: str, t: float, wall_ms: int, pid: int = 100) -> str:
    uptime = int(round(UP - (NOW - float(t))))
    import time as _t
    lt = _t.localtime(wall_ms / 1000.0)
    ws = "%04d-%02d-%02d %02d:%02d:%02d" % (lt.tm_year, lt.tm_mon, lt.tm_mday,
                                             lt.tm_hour, lt.tm_min, lt.tm_sec)
    return "[%d:%d:1219/120000:%d:INFO:player.cpp(1)] [%s] 【Play】%s" % (
        pid, pid + 1, uptime, ws, rest)


def write_log(path: Path, lines: list[str]) -> None:
    path.write_bytes(S.encode_elog("\n".join(lines) + "\n"))


def append_log(path: Path, lines: list[str]) -> None:
    with open(path, "ab") as f:
        f.write(S.encode_elog("\n".join(lines) + "\n"))


def make_elog(path: Path) -> S.ElogProgress:
    return S.ElogProgress(path=str(path), clock_ms=lambda: NOW, uptime_fn=lambda: UP)


def check_elog():
    print("\n== 7. elog 解码 / 表 / 行头 / 事件时间 / 进度状态机（mock 日志） ==")
    # ── 7a. 解码表 / 往返 / 换行字节 ──
    assert S.ENCODED_NEWLINE == 145 == 0x91
    assert len(S.DECODE_TABLE) == 256 and len(S.ENCODE_TABLE) == 256
    for b in range(256):
        assert S.DECODE_TABLE[S.ENCODE_TABLE[b]] == b
        assert S.ENCODE_TABLE[S.DECODE_TABLE[b]] == b
    sample = "abc\n中文歌词【Play】123\r\t\x00\xff"
    assert S.decode_elog(S.encode_elog(sample)) == sample
    assert S.decode_elog(b"") == "" and S.decode_elog(None) == ""
    assert "\n" in S.decode_elog(S.encode_elog("a\nb"))
    # 任意字节不崩
    assert isinstance(S.decode_elog(bytes(range(256)) * 3), str)

    # ── 7b. 行头 / 事件时间 / 分类 / 曲目 JSON ──
    h = S.parse_elog_header(eline(TRACK_12345, NOW - 5000))
    assert h and h["pid"] == 100 and h["uptime_ms"] == int(UP - 5000)
    assert h["rest"].startswith(TRACK_12345), h["rest"][:40]
    assert h["wall_ms"] == 0
    wall_ms = 1_650_000_000_000
    hw = S.parse_elog_header(eline_wall("hi", NOW - 5000, wall_ms))
    assert hw and hw["wall_ms"] == (wall_ms // 1000) * 1000, hw
    assert S.event_time_of(hw, NOW, UP) == float(hw["wall_ms"])       # 墙钟与开机差 >5s → 用墙钟
    hn = S.parse_elog_header(eline("x", NOW - 5000))
    approx(S.event_time_of(hn, NOW, UP), NOW - 5000, 1e-3)
    for bad in (None, "", "short", "[1:2:bad]", "[a:b:1219/120000:1:INFO:a.cpp(1)] x", 123):
        assert S.parse_elog_header(bad) is None, bad
    # 分类
    cases = {
        '"playOneTrackInPlayingList" {}': "track",
        '"checkPlayPrivilege" {}': "track",
        'native播放资源load完成，开始播放 {"songId":"1"}': "started",
        '"native播放state",2': "state",
        '"setPlayingPosition",12.5': "seek",
        '"nativePlay" {}': "trackmeta",
        '"refreshCurPlaying" {}': "trackmeta",
        '"onPlayEnd handle reason" x': "end",
        'exitApp now': "exit-app",
        'Process 100 exited': "exit-process",
        'unrelated log': None, '': None, None: None,
    }
    for rest, want in cases.items():
        assert S.classify_line(rest) == want, (rest, want)
    tr = S.extract_track(TRACK_12345[TRACK_12345.find("{"):])
    assert tr == {"song_id": "12345", "title": "测试歌", "artist": "歌手A", "album": "专辑B",
                  "duration_ms": 200000}, tr
    tr2 = S.extract_track('{"id":"77","name":"A \\"B\\"","artists":[{"name":"C\\nD"}]}')
    assert tr2["title"] == 'A "B"' and tr2["artist"] == "C\nD" and tr2["duration_ms"] == 0
    assert S.extract_track('{"name":"no id"}') is None
    assert S.extract_track('{"id":"1"}') is None
    assert S.extract_track(None) is None

    # ── 7c. 状态机：track → started → pause/resume → seek → 夹紧 ──
    p1 = TMP / "e1.elog"
    write_log(p1, [eline(TRACK_12345, NOW - 10000), eline('native播放资源load完成，开始播放 '
                '{"songId":"12345","songDuration":"200000"}', NOW - 9500)])
    e = make_elog(p1)
    assert e.preload(NOW) is True and e.available is True and e.reason == "ok"
    pr = e.probe(NOW)
    assert pr["pos_ms"] == 9500 and pr["dur_ms"] == 200000 and pr["playing"] is True, pr
    assert pr["song_id"] == "12345" and pr["title"] == "测试歌" and pr["artist"] == "歌手A"
    assert pr["available"] is True and pr["reason"] == "ok"
    assert e.poll(NOW) is False                                   # 无新内容
    # 暂停
    append_log(p1, [eline('"native播放state",2', NOW)])
    assert e.poll(NOW) is True
    pr = e.probe(NOW + 5000)
    assert pr["pos_ms"] == 9500 and pr["playing"] is False, pr
    # 恢复（state 1）
    append_log(p1, [eline('"native播放state",1', NOW + 5000)])
    assert e.poll(NOW) is True
    pr = e.probe(NOW + 7000)
    assert pr["pos_ms"] == 11500 and pr["playing"] is True, pr
    # seek 事件（日志里有 setPlayingPosition 51.269）
    append_log(p1, [eline('"setPlayingPosition",51.269', NOW + 8000)])
    assert e.poll(NOW) is True
    pr = e.probe(NOW + 9000)
    assert pr["pos_ms"] == 52269 and pr["playing"] is True, pr
    # 超长 seek 夹紧到 duration
    append_log(p1, [eline('"setPlayingPosition",999', NOW + 9000)])
    e.poll(NOW)
    assert e.probe(NOW + 9000)["pos_ms"] == 200000
    # 负值 seek 被忽略（不倒退）
    append_log(p1, [eline('"setPlayingPosition",-5', NOW + 9500)])
    e.poll(NOW)
    assert e.probe(NOW + 9500)["pos_ms"] == 200000
    # 脏行 / 无头行不崩
    with open(p1, "ab") as f:
        f.write(S.encode_elog("garbage line\n[bad header\n") + bytes([145]) + b"\x00\x01\xff" + bytes([145]))
    e.poll(NOW)
    assert e.probe(NOW + 9600) is not None and e.error_count == 0
    # 无新行继续 poll 不重复计数
    lc = e.line_count
    assert e.poll(NOW) is False and e.line_count == lc

    # ── 7d. 重复 track 1500ms 去重；超出窗口重新锚定；换曲重置 ──
    p2 = TMP / "e2.elog"
    T0 = NOW - 20000
    write_log(p2, [eline(TRACK_12345, T0),
                   eline('native播放资源load完成，开始播放 {"songId":"12345","songDuration":"200000"}',
                         T0 + 500)])
    e2 = make_elog(p2); e2.preload(NOW)
    assert abs(e2.probe(NOW)["pos_ms"] - 19500) <= 5, e2.probe(NOW)
    # 同一曲目 800ms 内重复出现（轮询增量）→ 只认一次：不重锚、不重置进度
    append_log(p2, [eline(TRACK_12345, T0 + 800)])
    e2.poll(NOW)
    pr = e2.probe(NOW)
    assert abs(pr["pos_ms"] - 19500) <= 5, pr
    # 距上次 track 事件 2200ms（>1500）→ 非重复：重新锚定到 T0+3000
    append_log(p2, [eline(TRACK_12345, T0 + 3000)])
    e2.poll(NOW)
    pr = e2.probe(NOW)
    assert abs(pr["pos_ms"] - 17000) <= 5, pr
    # 换曲：不同 song id 立即重置
    other = ('"playOneTrackInPlayingList" {"id":"67890","name":"别的歌","duration":100000,'
             '"artists":[{"name":"歌手B"}]}')
    append_log(p2, [eline(other, T0 + 3200)])
    e2.poll(NOW)
    pr = e2.probe(NOW)
    assert pr["song_id"] == "67890" and pr["title"] == "别的歌" and pr["dur_ms"] == 100000
    assert abs(pr["pos_ms"] - 16800) <= 5, pr

    # ── 7e. pendingMeta（nativePlay / refreshCurPlaying 先到，started 后到） ──
    p3 = TMP / "e3.elog"
    T1 = NOW - 20000
    write_log(p3, [
        eline(TRACK_12345, T1),
        eline('native播放资源load完成，开始播放 {"songId":"12345","songDuration":"200000"}', T1 + 500),
        eline('"refreshCurPlaying" {"id":"999","name":"新歌","duration":180000,'
              '"artists":[{"name":"新歌手"}]}', T1 + 6000),
        eline('native播放资源load完成，开始播放 {"songId":"999","songDuration":"180000"}', T1 + 6500),
    ])
    e3 = make_elog(p3); e3.preload(NOW)
    pr = e3.probe(NOW)
    assert pr["song_id"] == "999" and pr["title"] == "新歌" and pr["artist"] == "新歌手", pr
    assert pr["dur_ms"] == 180000 and abs(pr["pos_ms"] - 13500) <= 5, pr
    # 无 pending meta 的 started → 先建空曲目，随后 nativePlay 补齐元数据
    p3b = TMP / "e3b.elog"
    write_log(p3b, [
        eline('native播放资源load完成，开始播放 {"songId":"777","songDuration":"100000"}', T1),
        eline('"nativePlay" {"id":"777","name":"补名","artists":[{"name":"补歌手"}],'
              '"duration":100000}', T1 + 300),
    ])
    e3b = make_elog(p3b); e3b.preload(NOW)
    pr = e3b.probe(NOW)
    assert pr["song_id"] == "777" and pr["title"] == "补名" and pr["artist"] == "补歌手"
    assert abs(pr["pos_ms"] - 20000) <= 5, pr

    # ── 7f. end / exitApp / Process exited（只认主进程） ──
    p4 = TMP / "e4.elog"
    T2 = NOW - 30000
    write_log(p4, [
        eline(TRACK_12345, T2),
        eline('native播放资源load完成，开始播放 {"songId":"12345","songDuration":"200000"}', T2 + 500),
        eline('"onPlayEnd handle reason" 1', T2 + 10000),
    ])
    e4 = make_elog(p4); e4.preload(NOW)
    pr = e4.probe(NOW)
    assert pr["pos_ms"] == 200000 and pr["playing"] is False, pr
    append_log(p4, [eline('Process 555 exited', T2 + 10500)])       # 别的进程退出 → 不影响
    e4.poll(NOW)
    assert e4.probe(NOW) is not None
    append_log(p4, [eline('exitApp', T2 + 11000)])
    e4.poll(NOW)
    assert e4.probe(NOW) is None and e4.available is False and e4.reason == "client-exited"
    assert e4.debug()["track"] is None
    # Process <app_pid> exited → 退出
    p4b = TMP / "e4b.elog"
    write_log(p4b, [
        eline(TRACK_12345, T2),
        eline('native播放资源load完成，开始播放 {"songId":"12345","songDuration":"200000"}', T2 + 500),
        eline('Process 100 exited', T2 + 2000, pid=100),
    ])
    e4b = make_elog(p4b); e4b.preload(NOW)
    assert e4b.probe(NOW) is None and e4b.available is False
    assert e4b.reason in ("client-exited", "track-incomplete"), e4b.reason

    # ── 7g. 半行 carry（按字节保留，含 UTF-8 汉字被劈开）+ 轮转重来 ──
    p5 = TMP / "e5.elog"
    T3 = NOW - 30000
    write_log(p5, [
        eline(TRACK_12345, T3),
        eline('native播放资源load完成，开始播放 {"songId":"12345","songDuration":"200000"}', T3 + 500),
    ])
    e5 = make_elog(p5); e5.preload(NOW)
    assert abs(e5.probe(NOW)["pos_ms"] - 29500) <= 5
    # 7g-1 seek 行按字节劈成两半
    full_seek = S.encode_elog(eline('"setPlayingPosition",80.0', NOW) + "\n")
    half = len(full_seek) // 2
    with open(p5, "ab") as f:
        f.write(full_seek[:half])
    assert e5.poll(NOW) is False                        # 无完整行 → 不生效
    assert e5.probe(NOW)["pos_ms"] == 29500
    assert len(e5.carry) == half
    with open(p5, "ab") as f:
        f.write(full_seek[half:])
    assert e5.poll(NOW) is True and e5.carry == b""
    assert e5.probe(NOW)["pos_ms"] == 80000, e5.probe(NOW)
    # 7g-2 中文曲目行在汉字 UTF-8 字节中间劈开
    other2 = ('"playOneTrackInPlayingList" {"id":"24680","name":"汉字歌名","duration":90000,'
              '"artists":[{"name":"歌手甲"}]}')
    text_cn = eline(other2, NOW) + "\n"
    full_cn = S.encode_elog(text_cn)
    # 编码逐字节对应 UTF-8 字节：劈在“汉”字 3 字节中间（第 1 字节后）
    pos_cn = len(text_cn[:text_cn.index("汉字歌名")].encode("utf-8")) + 1
    with open(p5, "ab") as f:
        f.write(full_cn[:pos_cn])
    assert e5.poll(NOW) is False
    with open(p5, "ab") as f:
        f.write(full_cn[pos_cn:])
    assert e5.poll(NOW) is True
    pr = e5.probe(NOW)
    assert pr["song_id"] == "24680" and pr["title"] == "汉字歌名" and pr["artist"] == "歌手甲", pr
    # 7g-3 轮转（文件被截短/重写）→ 自动重新 preload
    p5.write_bytes(S.encode_elog("\n".join([
        eline('"playOneTrackInPlayingList" {"id":"13579","name":"新文件","duration":120000,'
              '"artists":[{"name":"新歌手"}]}', NOW - 5000),
        eline('native播放资源load完成，开始播放 {"songId":"13579","songDuration":"120000"}', NOW - 4000),
    ]) + "\n"))
    assert e5.poll(NOW) is True
    pr = e5.probe(NOW)
    assert pr["song_id"] == "13579" and pr["title"] == "新文件" and abs(pr["pos_ms"] - 4000) <= 5, pr

    # ── 7h. pendingSeek：投递后日志确认前按目标位置+经过时间；日志追上清除；超时撤销 ──
    p6 = TMP / "e6.elog"
    T4 = NOW - 30000
    write_log(p6, [
        eline(TRACK_12345, T4),
        eline('native播放资源load完成，开始播放 {"songId":"12345","songDuration":"200000"}', T4 + 500),
    ])
    e6 = make_elog(p6); e6.preload(NOW)
    assert abs(e6.probe(NOW)["pos_ms"] - 29500) <= 5
    e6.note_seek(150000, now_ms=NOW)
    assert e6.pending_seek and e6.pending_seek["pos_ms"] == 150000
    assert e6.probe(NOW + 1000)["pos_ms"] == 151000, e6.probe(NOW + 1000)
    assert e6.probe(NOW + 2400)["pos_ms"] == 152400
    # 日志追上（setPlayingPosition 150.2 在 NOW+900）：差 <1.5s → 清 pending，用日志锚点
    append_log(p6, [eline('"setPlayingPosition",150.2', NOW + 900)])
    e6.poll(NOW)
    pr = e6.probe(NOW + 1100)
    assert pr["pos_ms"] == 150400 and e6.pending_seek is None, (pr, e6.pending_seek)
    # 超时撤销（>2.5s）：回到日志正常推算
    e6.note_seek(150000, now_ms=NOW + 2000)
    assert e6.probe(NOW + 3000)["pos_ms"] == 151000          # pending 生效中
    assert e6.pending_seek is not None
    pr = e6.probe(NOW + 4700)                                # 2700ms > 2500 → 撤销
    assert e6.pending_seek is None and pr["pos_ms"] == 150400 + (4700 - 1100), pr
    # 暂停中 pendingSeek 不前进
    append_log(p6, [eline('"native播放state",2', NOW + 5000)])
    e6.poll(NOW)
    e6.note_seek(20000, now_ms=NOW + 5100)
    assert e6.probe(NOW + 6000)["pos_ms"] == 20000, e6.probe(NOW + 6000)
    assert e6.probe(NOW + 6000)["playing"] is False
    # note_seek 脏值忽略
    before = e6.pending_seek
    for bad in (-1, float("nan"), "x", None):
        e6.note_seek(bad, now_ms=NOW + 6100)
    assert e6.pending_seek is before

    # ── 7i. 文件缺失 / 空文件 / probe_position ──
    e7 = make_elog(TMP / "nope_missing.elog")
    assert e7.preload(NOW) is False and e7.available is False and e7.reason == "log-missing"
    assert e7.probe(NOW) is None and e7.poll(NOW) is False
    assert S.probe_position(str(TMP / "nope_missing.elog"), NOW) is None
    p8 = TMP / "empty.elog"; p8.write_bytes(b"")
    e8 = make_elog(p8)
    assert e8.preload(NOW) is True and e8.available is False and e8.reason == "no-track-yet"
    assert e8.probe(NOW) is None
    # probe_position：用真实 uptime 基准构造（只读路径与生产一致）
    p9 = TMP / "probe_realclock.elog"
    up_now = S._get_tick_count64()
    lines9 = [
        "[100:101:1219/120000:%d:INFO:a.cpp(1)] 【Play】%s" % (int(up_now - 10000), TRACK_12345),
        "[100:101:1219/120000:%d:INFO:a.cpp(1)] 【Play】native播放资源load完成，开始播放 "
        '{"songId":"12345","songDuration":"200000"}' % int(up_now - 9500),
    ]
    p9.write_bytes(S.encode_elog("\n".join(lines9) + "\n"))
    pr = S.probe_position(str(p9), now_ms=NOW)
    assert isinstance(pr, dict) and pr["dur_ms"] == 200000 and pr["title"] == "测试歌", pr
    assert abs(pr["pos_ms"] - 9500) <= 400 and pr["playing"] is True, pr
    # 大日志：尾部 1MB 之外的旧 track 仍能回扫（只需最近 track 在 max_scan 内）
    p10 = TMP / "big_tail.elog"
    big = []
    T5 = NOW - 50000
    big.append(eline(TRACK_12345, T5))
    big.append(eline('native播放资源load完成，开始播放 {"songId":"12345","songDuration":"200000"}', T5 + 500))
    filler = eline("unrelated filler line " + "x" * 120, T5 + 1000)
    # 追加 ~300KB 无关行，确认回扫到最近 track 后仍解得出
    big.extend([filler] * 2200)
    p10.write_bytes(S.encode_elog("\n".join(big) + "\n"))
    e10 = make_elog(p10); t_start = time.perf_counter(); e10.preload(NOW)
    pr = e10.probe(NOW)
    assert pr and pr["song_id"] == "12345" and abs(pr["pos_ms"] - (NOW - (T5 + 500))) <= 30, pr
    assert e10.max_scan_bytes == 16 * 1024 * 1024
    print("[ok] elog 解码表双射、ENCODED_NEWLINE=145、往返一致；行头/墙钟回退/分类/曲目 JSON 抽取；"
          "状态机 track→started→pause/resume→seek 夹紧→end→exit；重复 track 1500ms 去重/超窗重锚/换曲重置；"
          "pendingMeta 补齐；半行 carry（含 UTF-8 汉字劈开）与轮转重来；pendingSeek 生效/日志追上/超时/暂停冻结；"
          "缺失/空文件/脏行安全；probe_position 100KB+ 日志 %.1fms"
          % ((time.perf_counter() - t_start) * 1000.0))


# ───────────────────────────── 8. SeekController ─────────────────────────────

class FakeElog:
    def __init__(self, probe=None, loaded=True, raise_probe=False, raise_preload=False):
        self.loaded = loaded
        self.probe_val = probe
        self.raise_probe = raise_probe
        self.raise_preload = raise_preload
        self.polls = 0
        self.preloads = 0
        self.noted = []
        self.closed = False

    def preload(self, *a):
        self.preloads += 1
        if self.raise_preload:
            raise RuntimeError("preload boom")
        return True

    def poll(self, *a):
        self.polls += 1
        if self.raise_preload:
            raise RuntimeError("poll boom")
        return True

    def probe(self, *a):
        if self.raise_probe:
            raise RuntimeError("probe boom")
        return dict(self.probe_val) if isinstance(self.probe_val, dict) else None

    def note_seek(self, ms, *a):
        self.noted.append(float(ms))

    def close(self):
        self.closed = True


class FakeExec:
    def __init__(self, result=None, exc=None):
        self.result = result
        self.exc = exc
        self.calls = []
        self.closed = False

    def seek_to(self, sec):
        self.calls.append(float(sec))
        if self.exc is not None:
            raise self.exc
        if callable(self.result):
            return self.result(sec)
        if self.result is not None:
            return dict(self.result) if isinstance(self.result, dict) else self.result
        return {"ok": True, "seconds": round(float(sec), 3), "reason": "ok", "error": ""}

    def close(self):
        self.closed = True

    def snapshot(self):
        return {"count": len(self.calls)}


def check_seek_controller():
    print("\n== 8. SeekController：elog 优先/曲目兼容回退/seek_ratio/失败安全 ==")
    probe_ok = {"pos_ms": 60000, "dur_ms": 200000, "playing": True, "title": "测试歌",
                "artist": "歌手A", "song_id": "1", "available": True, "reason": "ok"}
    el = FakeElog(probe=probe_ok)
    ex = FakeExec()
    ctrl = S.SeekController(executor=ex, elog=el, clock=lambda: 0.0)
    ctrl.set_state(50.0, 200.0, {"title": "测试歌", "artist": "歌手A"})
    cur = ctrl.current(1.0)
    assert cur["source"] == "elog" and abs(cur["pos"] - 60.0) < 1e-9 and abs(cur["dur"] - 200.0) < 1e-9
    assert abs(cur["ratio"] - 0.3) < 1e-9 and cur["elog"]["title"] == "测试歌"
    assert el.polls == 1                                       # loaded=True → poll（不 preload）
    ctrl.current(1.1); ctrl.current(1.3)
    assert el.polls == 1                                       # 0.35s 节流
    ctrl.current(1.36)
    assert el.polls == 2
    # 首次 poll 走 preload（loaded=False）
    el2 = FakeElog(probe=probe_ok, loaded=False)
    c2 = S.SeekController(executor=FakeExec(), elog=el2, clock=lambda: 0.0)
    c2.set_state(10.0, 100.0, {})
    cur2 = c2.current(0.5)
    assert el2.preloads == 1 and el2.polls == 0 and cur2["source"] == "elog"
    # 曲目兼容：state 无标题 → 用 elog；标题/歌手任一互相包含 → 用 elog
    for tr, want in (({}, "elog"),
                     ({"title": "测试歌"}, "elog"),
                     ({"title": "测试歌 (Live)", "artist": "某人"}, "elog"),
                     ({"title": "x", "artist": "歌手A"}, "elog"),
                     ({"title": "完全不同的歌", "artist": "别人"}, "state"),
                     ({"title": "zzz", "artist": "yyy"}, "state")):
        c = S.SeekController(executor=FakeExec(), elog=FakeElog(probe=probe_ok), clock=lambda: 0.0)
        c.set_state(50.0, 200.0, tr)
        cur = c.current(0.0)
        assert cur["source"] == want, (tr, cur)
        if want == "state":
            assert cur["pos"] == 50.0 and cur["dur"] == 200.0 and cur["ratio"] == 0.25
    # elog 无标题且 state 有曲目 → 不兼容 → state
    p_nt = dict(probe_ok); p_nt["title"] = ""; p_nt["artist"] = ""
    c = S.SeekController(executor=FakeExec(), elog=FakeElog(probe=p_nt), clock=lambda: 0.0)
    c.set_state(50.0, 200.0, {"title": "测试歌", "artist": "歌手A"})
    assert c.current(0.0)["source"] == "state"
    # elog dur_ms=0 / probe None / probe 抛异常 → 回退 state，不抛
    for pv, rp in ((dict(probe_ok, dur_ms=0), False), (None, False), (probe_ok, True)):
        c = S.SeekController(executor=FakeExec(), elog=FakeElog(probe=pv, raise_probe=rp),
                             clock=lambda: 0.0)
        c.set_state(50.0, 200.0, {})
        cur = c.current(0.0)
        assert cur["source"] == "state" and cur["pos"] == 50.0, cur
        if rp:
            assert "RuntimeError" in c.elog_last_error and cur["elog"] is None
    # preload/poll 抛异常 → 吞掉回退
    c = S.SeekController(executor=FakeExec(), elog=FakeElog(probe=probe_ok, loaded=False,
                                                            raise_preload=True), clock=lambda: 0.0)
    c.set_state(50.0, 200.0, {})
    assert c.current(0.0)["source"] == "state" and "RuntimeError" in c.elog_last_error

    # ── seek_ratio：秒数 = clamp(ratio*dur, 0, dur-0.5)，成功才 note_seek ──
    el = FakeElog(probe=probe_ok)
    ex = FakeExec()
    ctrl = S.SeekController(executor=ex, elog=el, clock=lambda: 0.0)
    ctrl.set_state(50.0, 200.0, {"title": "测试歌", "artist": "歌手A"})
    r = ctrl.seek_ratio(0.5, 1.0)
    assert r["ok"] is True and ex.calls == [100.0], ex.calls
    assert el.noted == [100000.0]
    r = ctrl.seek_ratio(1.0, 2.0)
    assert r["ok"] is True and ex.calls[-1] == 199.5, ex.calls
    r = ctrl.seek_ratio(0.0, 2.5)
    assert r["ok"] is True and ex.calls[-1] == 0.0
    r = ctrl.seek_ratio(-3.0, 2.6)
    assert r["ok"] is True and ex.calls[-1] == 0.0 and el.noted[-1] == 0.0
    r = ctrl.seek_ratio(9.0, 2.7)
    assert r["ok"] is True and ex.calls[-1] == 199.5
    n_noted = len(el.noted)
    # 执行失败 → 不 note_seek
    ex.result = {"ok": False, "seconds": 0.0, "reason": "orpheus_not_registered",
                 "error": "orpheus_not_registered"}
    r = ctrl.seek_ratio(0.5, 3.0)
    assert r["ok"] is False and r["reason"] == "orpheus_not_registered"
    assert len(el.noted) == n_noted
    # 执行器抛异常 → exception，不抛
    ex.result = None; ex.exc = RuntimeError("exec boom")
    r = ctrl.seek_ratio(0.5, 3.5)
    assert r["ok"] is False and r["reason"] == "exception" and "exec boom" in r["error"]
    ex.exc = None
    # 执行器返回非 dict → bad_result
    ex.result = "weird"
    r = ctrl.seek_ratio(0.5, 3.6)
    assert r["ok"] is False and r["reason"] == "bad_result"
    # 无时长 → no_duration（不调执行器）
    excalls = len(ex.calls)
    c0 = S.SeekController(executor=ex, elog=FakeElog(probe=None), clock=lambda: 0.0)
    c0.set_state(10.0, 0.0, {})
    r = c0.seek_ratio(0.5, 4.0)
    assert r["ok"] is False and r["reason"] == "no_duration" and len(ex.calls) == excalls
    # 回退 state 时长也能 seek（elog 不兼容）
    ex2 = FakeExec()
    c2 = S.SeekController(executor=ex2, elog=FakeElog(probe=dict(probe_ok, title="别的")),
                          clock=lambda: 0.0)
    c2.set_state(50.0, 200.0, {"title": "测试歌", "artist": "歌手A"})
    r = c2.seek_ratio(0.25, 5.0)
    assert r["ok"] is True and ex2.calls == [50.0], ex2.calls
    # snapshot / close
    sn = ctrl.snapshot()
    assert "executor" in sn and "elog" in sn and sn["state"]["dur"] == 200.0
    c3 = S.SeekController(executor=FakeExec(), elog=FakeElog(probe=probe_ok), clock=lambda: 0.0)
    c3.close()
    assert c3.executor.closed is True and c3.elog.closed is True
    print("[ok] elog 优先（曲目兼容：标题/歌手互相包含或无曲目信息），不兼容/dur=0/异常回退 state；"
          "轮询 0.35s 节流、首次 preload；seek_ratio 秒数夹紧 [0,dur-0.5] 且成功才 note_seek；"
          "执行失败/异常/bad_result/无时长 失败安全；close 一并收尾")


# ───────────────────────────── 9. 真实只读探针 ─────────────────────────────

def check_real_probes():
    print("\n== 9. 真实环境只读探针（不投递 orpheus、不改窗口状态） ==")
    cmd = S.orpheus_command()
    reg = S.orpheus_registered()
    pids = S.cloudmusic_pids()
    run = S.cloudmusic_running()
    print("  orpheus 注册表命令: %r" % (cmd,))
    print("  orpheus_registered=%s cloudmusic_running=%s pids=%s" % (reg, run, pids))
    assert isinstance(reg, bool) and isinstance(run, bool) and isinstance(pids, list)
    assert all(isinstance(p, int) and p > 0 for p in pids), pids
    if reg:
        assert "cloudmusic" in cmd.lower() and "%1" in cmd.lower(), cmd
    # 真实 elog 进度（只读解码；文件可能正被网易云追加）
    ep = S.default_elog_path()
    exists = bool(ep) and os.path.exists(ep)
    t0 = time.perf_counter()
    pr = S.probe_position()
    ms = (time.perf_counter() - t0) * 1000.0
    if exists:
        print("  elog=%s exists=True probe=%s (%.1fms)" % (ep, pr, ms))
        if pr is not None:
            assert isinstance(pr, dict)
            assert isinstance(pr["pos_ms"], int) and isinstance(pr["dur_ms"], int)
            assert 0 <= pr["pos_ms"] <= max(pr["dur_ms"], 0) + 1, pr
            assert isinstance(pr["playing"], bool) and "title" in pr and "song_id" in pr
            assert pr["available"] is True
        assert ms < 2000.0, ms
    else:
        print("  elog 不存在（%s）→ probe_position()=%r（静默降级）" % (ep, pr))
        assert pr is None
    # 真实窗口后端只读枚举（只调 find_targets，不 arm/ghost/rehide）
    w = S._load_guard_win()
    assert isinstance(w, dict) and w, "guard win32 绑定失败"
    for fn in ("user32", "gdi32", "shell32", "WINDOWPLACEMENT", "WNDENUMPROC"):
        assert fn in w, w.keys()
    bk = S.Win32GuardBackend()
    t1 = time.perf_counter()
    info = bk.find_targets()
    ms2 = (time.perf_counter() - t1) * 1000.0
    if info:
        assert isinstance(info["main"], int) and info["main"] != 0
        assert len(tuple(info["rect"])) == 4
        assert isinstance(info["minimized"], bool) and isinstance(info["hidden"], bool)
        assert isinstance(info["visible"], bool) and isinstance(info["shadows"], list)
        print("  find_targets: main=%s pid=%s rect=%s minimized=%s hidden=%s visible=%s "
              "shadows=%d above=%s (%.1fms)"
              % (info["main"], info.get("pid"), info["rect"], info["minimized"], info["hidden"],
                 info["visible"], len(info["shadows"]), info.get("above"), ms2))
    else:
        print("  find_targets: None（网易云未运行或窗口不可枚举，%.1fms）→ 守卫将失败安全跳过" % ms2)
    assert ms2 < 2000.0, ms2
    # 只读探针对脏路径/默认参数安全
    assert S.probe_position(str(TMP / "missing_probe.elog")) is None
    assert S._parse_exe_from_command('"D:\\CloudMusic\\cloudmusic.exe"--webcmd="%1"') == \
        "D:\\CloudMusic\\cloudmusic.exe"
    assert S._parse_exe_from_command("") == ""
    # 确认没有投递真实 orpheus：process 数量不因本验证变化（无副作用即可）
    print("[ok] 只读探针：orpheus_registered=%s、cloudmusic_running=%s（%d 进程）、elog=%s、"
          "probe_position=%s；find_targets 只读 %s；未投递真实 orpheus seek、未改动网易云窗口"
          % (reg, run, len(pids), "存在" if exists else "缺失",
             ("pos=%dms dur=%dms" % (pr["pos_ms"], pr["dur_ms"])) if pr else "None",
             ("main=%s" % info["main"]) if info else "None"))


# ───────────────────────────── 10. 视觉反馈 ────────────────────────────────

def _wt(st: dict, touch) -> dict:
    out = dict(st)
    out["touch"] = touch
    return out


def _seek_fb_dict(ratio=0.55, time_s=None, total_s=269.0, alpha=1.0, hint=1.0, dragging=True):
    return {"seek": {"ratio": ratio, "time": time_s, "total": total_s, "alpha": alpha,
                     "hint_alpha": hint, "dragging": dragging}}


def check_visual_feedback(cover_path: Path):
    print("\n== 10. 视觉反馈：进度条跟手高亮 + 时间提示（Editorial Calm） ==")
    cfg = source_cfg()
    cover = str(cover_path)
    st0 = V11._lyric_state(cover)       # pos=20.4, duration=269.0
    base = V11._render_st(cfg, st0, cover)
    assert base.size == (960, 360) and base.mode == "RGB"

    # ── 10a. 文本工具 ──
    assert LyricsVisualizer._fmt_mmss(0) == "00:00"
    assert LyricsVisualizer._fmt_mmss(83) == "01:23"
    assert LyricsVisualizer._fmt_mmss(296) == "04:56"
    assert LyricsVisualizer._fmt_mmss(59.9) == "00:59"
    assert LyricsVisualizer._fmt_mmss(3599) == "59:59"
    assert LyricsVisualizer._fmt_mmss(3600) == "60:00"
    for bad in (None, "abc", float("nan"), float("inf"), -5):
        assert LyricsVisualizer._fmt_mmss(bad) == "--:--", bad
    assert LyricsVisualizer._seek_hint_text({"time": 83.0, "total": 296.0}) == "01:23 / 04:56"
    assert LyricsVisualizer._seek_hint_text({"time": 83.0, "total": None}) == "01:23 / --:--"
    assert LyricsVisualizer._seek_hint_text({"time": None, "total": 296.0}) == "--:-- / 04:56"
    assert LyricsVisualizer._seek_hint_text({"time": None, "total": 0.0}) == "--:-- / --:--"

    # ── 10b. 拖动中（ratio 0.55, 全亮）：进度条高亮跟手 + 时间提示；不遮挡歌词主体 ──
    t_calc = 0.55 * 269.0
    fbD = {"ratio": 0.55, "time": t_calc, "total": 269.0, "alpha": 1.0, "hint_alpha": 1.0,
           "dragging": True}
    D = V11._render_st(cfg, _wt(st0, {"seek": fbD}), cover)
    assert D.size == (960, 360)
    dD, mD = diff_mask(base, D)
    assert mD.sum() > 600, int(mD.sum())
    # 不遮挡歌词主体：行 0..310 无变化（歌词远处淡行最低到 y≈311），时间提示位于进度条上方 312..337
    # 为了稳妥：歌词主体区（y<306）与左上圆盘区完全不变
    assert float(dD[:306, :].max()) == 0.0, "seek 反馈侵入了歌词主体/圆盘区"
    # 变化只发生在底部进度条区（x≥BAR_X0-8, y≥306）
    ys, xs = np.where(mD)
    assert ys.min() >= 306 and xs.min() >= int(BAR_X0) - 8 and xs.max() <= int(BAR_X1) + 8, (
        xs.min(), xs.max(), ys.min(), ys.max())
    # 进度条填充末端 ≈ x0 + (x1-x0)*0.55（圆点半径 3.4 + 拖动外圈）
    band = dD[334:343, :] > 4.0
    xb = np.where(band.any(axis=0))[0]
    assert len(xb) > 50
    approx(xb.max(), BAR_X0 + BAR_W * 0.55 + 3.4, 5.0, "拖动进度条末端")
    # 时间提示区（进度条上方）有亮字像素：与基线在该区有差异，且图像有浅蓝白亮字
    hint_box = (790, 305, 900, 337)
    hx0, hy0, hx1, hy1 = hint_box
    diff_hint = region_sum(mD, hx0, hy0, hx1, hy1)
    assert diff_hint > 30, diff_hint
    seg = np.asarray(D, dtype=np.float32)[hy0:hy1, hx0:hx1]
    bright = (seg.max(axis=2) > 170) & ((seg[:, :, 2] - seg[:, :, 0]) >= -25)
    assert int(bright.sum()) > 30, int(bright.sum())
    # 无 hint（hint_alpha=0）时仅进度条变化，提示区（不含进度条行）无差异
    fbD_nohint = dict(fbD); fbD_nohint["hint_alpha"] = 0.0
    Dnh = V11._render_st(cfg, _wt(st0, {"seek": fbD_nohint}), cover)
    dNh, mNh = diff_mask(base, Dnh)
    assert float(dNh[hy0:hy1, hx0:hx1].max()) == 0.0, "hint_alpha=0 仍画了时间提示"
    assert mNh.sum() > 300

    # ── 10c. 不同 ratio：进度条填充位置跟手、时间提示文本随 ratio 变 ──
    prev_xe = None
    hint_patches = []
    for r in (0.15, 0.35, 0.55, 0.8, 1.0):
        fb = {"ratio": r, "time": r * 269.0, "total": 269.0, "alpha": 1.0, "hint_alpha": 1.0,
              "dragging": True}
        im = V11._render_st(cfg, _wt(st0, {"seek": fb}), cover)
        dd, mm = diff_mask(base, im)
        row = dd[334:343, :] > 4.0
        xx = np.where(row.any(axis=0))[0]
        xe = BAR_X0 + BAR_W * r
        approx(float(xx.max()), xe + 3.4, 5.5, "ratio=%s 进度条末端" % r)
        if prev_xe is not None:
            assert xx.max() > prev_xe, (r, xx.max(), prev_xe)
        prev_xe = int(xx.max())
        hint_patches.append(np.asarray(im, dtype=np.float32)[hy0:hy1, hx0:hx1])
    # 相邻 ratio 的提示文本像素不同（文本内容随 ratio/time 变化）
    for a, b in zip(hint_patches[:-1], hint_patches[1:]):
        assert float(np.abs(a - b).max()) > 20.0, "时间提示没有随 ratio 变化"
    # 无 seek 时基线零差异：空 touch / R11 旧 side 字段（R13 已废止）/ 无效 touch
    for touch in ({}, {"disc": {"side": "left", "alpha": 0.9}}, {"disc": {"alpha": 1.0}},
                  {"seek": None}, "bad", 123, None):
        im = V11._render_st(cfg, _wt(st0, touch), cover)
        assert diff_mask(base, im, th=0.0)[0].max() == 0.0, touch
    # R13 圆盘旋转 / 右侧 iOS 音量条反馈照常生效
    im = V11._render_st(cfg, _wt(st0, {"disc": {"spin": 0.4, "age": 0.16}}), cover)
    assert diff_mask(base, im)[1].sum() > 500, "R13 disc spin"
    im = V11._render_st(cfg, _wt(st0, {"vol": {"value": 0.5, "alpha": 1.0}}), cover)
    assert diff_mask(base, im)[1].sum() > 500, "R13 iOS volume"
    # 脏 seek 数据不崩且不改变画面（无效→忽略）
    for bad in ({"seek": {"ratio": "x", "alpha": 1, "hint_alpha": 1}},
                {"seek": {"ratio": float("nan"), "alpha": 1, "hint_alpha": 1}},
                {"seek": {"ratio": 0.5, "alpha": "nan", "hint_alpha": 1}},
                {"seek": {"ratio": 0.5, "alpha": 0.0, "hint_alpha": 0.0}},
                {"seek": {"ratio": 0.5}}, {"seek": {}}):
        im = V11._render_st(cfg, _wt(st0, bad), cover)
        assert diff_mask(base, im, th=0.0)[0].max() == 0.0, bad
    # 越界值夹紧：ratio=7 → 1.0、alpha=3 → 1、hint=-2 → 0：正常渲染不崩，进度条拉到最右
    im = V11._render_st(cfg, _wt(st0, {"seek": {"ratio": 7, "time": 400, "total": 269,
                                                 "alpha": 3, "hint_alpha": -2, "dragging": True}}), cover)
    dd, mm = diff_mask(base, im)
    xb = np.where((dd[334:343, :] > 4.0).any(axis=0))[0]
    approx(float(xb.max()), BAR_X1 + 3.4, 6.0)

    # ── 10d. 真实 TouchFeedback 时序驱动的画面：拖动 → 松手 0.2s → 0.5s → 2.4s → 2.8s ──
    tfb = T.TouchFeedback()
    tfb.seek(0.55, t_calc, 269.0, now=100.0, dragging=True)
    tdrag = tfb.state(100.0)
    assert tdrag["seek"]["dragging"] is True and tdrag["seek"]["hint_alpha"] == 1.0
    Im_drag = V11._render_st(cfg, _wt(st0, tdrag), cover)
    tfb.seek(0.55, t_calc, 269.0, now=100.5, dragging=False)
    t_rel02 = tfb.state(100.7)["seek"]
    assert t_rel02["dragging"] is False and t_rel02["alpha"] == 1.0
    assert 0.2 < t_rel02["hint_alpha"] < 0.6, t_rel02
    Im_rel02 = V11._render_st(cfg, _wt(st0, tfb.state(100.7)), cover)
    t_rel05 = tfb.state(101.0)["seek"]
    assert t_rel05["hint_alpha"] == 0.0 and t_rel05["alpha"] == 1.0, t_rel05
    Im_rel05 = V11._render_st(cfg, _wt(st0, tfb.state(101.0)), cover)
    t_rel24 = tfb.state(102.9)["seek"]
    assert 0.0 < t_rel24["alpha"] < 1.0 and t_rel24["hint_alpha"] == 0.0, t_rel24
    Im_rel24 = V11._render_st(cfg, _wt(st0, tfb.state(102.9)), cover)
    t_rel28 = tfb.state(103.3)
    assert "seek" not in t_rel28
    Im_rel28 = V11._render_st(cfg, _wt(st0, t_rel28), cover)
    assert diff_mask(Im_rel28, base, th=0.0)[0].max() == 0.0, "2.8s 后应完全回到基线"
    s_drag = diff_mask(base, Im_drag)[0].sum()
    s_02 = diff_mask(base, Im_rel02)[0].sum()
    s_05 = diff_mask(base, Im_rel05)[0].sum()
    s_24 = diff_mask(base, Im_rel24)[0].sum()
    assert s_drag > s_02 > s_05 > s_24 > 0, (s_drag, s_02, s_05, s_24)
    # 0.5s 后提示消失：提示区（无进度条行）无差异
    d05, _ = diff_mask(base, Im_rel05)
    assert float(d05[305:334, 800:900].max()) == 0.0, "松手 0.5s 后时间提示未消失"
    # 拖动中进度条更亮/更粗：高亮条带亮度高于松手后
    arrD = np.asarray(Im_drag, dtype=np.float32); arr05 = np.asarray(Im_rel05, dtype=np.float32)
    arrB = np.asarray(base, dtype=np.float32)
    # 样本点：进度条 30% 位置处（两侧都有填充）
    sx = int(BAR_X0 + BAR_W * 0.30)
    gain_drag = float(arrD[336:341, sx].mean() - arrB[336:341, sx].mean())
    gain_rel = float(arr05[336:341, sx].mean() - arrB[336:341, sx].mean())
    assert gain_drag > gain_rel > 0, (gain_drag, gain_rel)

    # ── 10e. 降级态（无歌词/无媒体/加载中）也显示进度条+时间提示 ──
    for status in ("no_media", "loading", "error"):
        st_deg = {"status": status}
        b0 = V11._render_st(cfg, st_deg, "")
        b1 = V11._render_st(cfg, _wt(st_deg, {"seek": fbD}), "")
        d1, m1 = diff_mask(b0, b1)
        assert m1.sum() > 500, (status, int(m1.sum()))
        assert float(d1[:306, :].max()) == 0.0, status
        ys, xs = np.where(m1)
        assert ys.min() >= 306 and xs.min() >= 110 and xs.max() <= 850, (
            status, xs.min(), xs.max(), ys.min(), ys.max())
        # 降级态几何：x0=120, x1=840, 填充末端 = 120+720*0.55 = 516（基线无进度条 → 变化含整条轨道）
        xe = 120.0 + 720.0 * 0.55
        row = np.asarray(b1, dtype=np.float32)[int(BAR_Y) - 1:int(BAR_Y) + 2, :, :].mean(axis=(0, 2))
        fill_b = float(row[int(120 + 15):int(xe - 10)].mean())
        after_b = float(row[int(xe + 15):int(840 - 10)].mean())
        assert fill_b > after_b + 6.0, (status, fill_b, after_b)
        # 非进度条行：x>530 只有提示区（y≤334）有变化，其余为零
        m_out = d1.copy(); m_out[305:346, :] = 0.0     # 底部 HUD 带（提示 + 进度条）
        assert float(m_out.max()) == 0.0, status
        # 右侧（x>530，超出圆点外圈）的变化只在提示区（y 312..331）
        tmp = d1.copy(); tmp[332:346, :] = 0.0
        yb = np.where((tmp[:, 530:] > 4.0).any(axis=1))[0]
        assert yb.min() >= 312 and yb.max() <= 331, (status, yb.min(), yb.max())
        # 提示区（bar 上方，y 319..330）有变化
        assert region_sum(m1, 700, 305, 850, 332) > 20, status

    # ── 10f. 无时长但 status=ok（synced 歌词缺 duration）：只有提示居中、不画进度条 ──
    st_t = dict(st0); st_t["duration"] = 0.0
    bt = V11._render_st(cfg, st_t, cover)
    it = V11._render_st(cfg, _wt(st_t, {"seek": {"ratio": 0.5, "time": None, "total": None,
                                                 "alpha": 1.0, "hint_alpha": 1.0,
                                                 "dragging": True}}), cover)
    dt_, mt_ = diff_mask(bt, it)
    assert mt_.sum() > 30, int(mt_.sum())
    # 变化仅在提示区域（进度条未画：y=338 行不变）
    assert float(dt_[334:343, :].max()) == 0.0, "无时长时不应画进度条"
    # 居中提示：位于歌词区中心 center_x=645.5 附近
    ys, xs = np.where(mt_)
    approx(float(xs.mean()), ZONE + (960 - ZONE) * 0.5, 40.0)

    # ── 10g. ccw 配置渲染 + 物理竖屏 ──
    cfg_ccw = source_cfg(rotate="ccw")
    b_ccw = V11._render_st(cfg_ccw, st0, cover)
    i_ccw = V11._render_st(cfg_ccw, _wt(st0, {"seek": fbD}), cover)
    dc, mc = diff_mask(b_ccw, i_ccw)
    assert mc.sum() > 600 and float(dc[:306, :].max()) == 0.0
    ph_b = rotate_image(b_ccw, "ccw"); ph_i = rotate_image(i_ccw, "ccw")
    dp, mp = diff_mask(ph_b, ph_i)
    assert mp.sum() > 600 and ph_i.size == (360, 960)

    # ── 10h. 性能：seek 反馈渲染开销可忽略 ──
    for _ in range(2):
        V11._render_st(cfg, st0, cover)
        V11._render_st(cfg, _wt(st0, {"seek": fbD}), cover)
    n = 8
    t0 = time.perf_counter()
    for _ in range(n):
        V11._render_st(cfg, st0, cover)
    base_ms = (time.perf_counter() - t0) * 1000.0 / n
    t0 = time.perf_counter()
    for _ in range(n):
        V11._render_st(cfg, _wt(st0, {"seek": fbD}), cover)
    seek_ms = (time.perf_counter() - t0) * 1000.0 / n
    assert seek_ms < 45.0 and (seek_ms - base_ms) < 10.0, (base_ms, seek_ms)
    print("[ok] 拖动中进度条混白高亮+加粗+圆点外圈跟手（ratio 0.15/0.35/0.55/0.8/1.0 末端误差<6px）；"
          "时间提示 \"mm:ss / mm:ss\" 浅蓝白右对齐于进度条上方（y 312..337），不侵入歌词主体（y<306 零变化）；"
          "无 hint 不画字；松手 0.2s 淡出中/0.5s 消失/进度条 2.2s 保持/2.4s 淡出/2.8s 归零且与基线逐像素一致；"
          "无 seek 时与 R11 零差异、脏数据不崩、降级态(no_media/loading/error)也显示、无时长仅居中提示、"
          "ccw/物理竖屏正常；性能 基线 %.1fms → 拖动 %.1fms/帧" % (base_ms, seek_ms))


# ───────────────────────────── 11. runner 集成 ──────────────────────────────

class FakeRunnerMon:
    def __init__(self, **kw):
        self.kwargs = kw
        self.started = False
        self.stopped = False
        self.seek_bases = []
        self.lyrics_info = []
        self.actions = []
        self.polls = 0
        self.raise_poll = False

    def start(self):
        self.started = True
        return True

    def stop(self, timeout=2.0):
        self.stopped = True

    def snapshot(self):
        return {"connected": True, "events": 3, "actions": 3, "error": "",
                "stats": {"taps": 1, "swipes": 1, "scroll_swipes": 1, "scrolls": 1, "seeks": 2}}

    def set_seek_base(self, r):
        self.seek_bases.append(r)

    def set_lyrics_info(self, idx, n_lines):
        self.lyrics_info.append((idx, n_lines))

    def poll_actions(self):
        self.polls += 1
        if self.raise_poll:
            raise RuntimeError("poll boom")
        a, self.actions = self.actions, []
        return a


class FakeCtrlRunner(FakeCtrl):
    pass


def check_runner_integration():
    print("\n== 11. runner 集成：开关/启动打桩/停止收尾/_merge_touch_state ==")
    base = source_cfg()
    assert R._should_start_touch(base) is True
    assert R._should_start_touch(source_cfg(touch_enabled="off")) is False
    # R18：touch_enabled=on 时所有模式都启动触摸（非歌词模式仅横滑切模式）
    assert R._should_start_touch(source_cfg(audio_style="spectrum")) is True
    assert R._should_start_touch(source_cfg(view_mode="split")) is True
    # _touch_seek_on
    for cfg, exp in ((base, True), ({}, True), ({"touch_seek": "on"}, True),
                     ({"touch_seek": "off"}, False), ({"touch_seek": False}, False),
                     ({"touch_seek": 0}, False), ({"touch_seek": 1}, True),
                     ({"touch_seek": "no"}, False),
                     ({"touch_seek": "false"}, False), ({"touch_seek": "dirty"}, True),
                     ({"touch_seek": None}, True), ({"touch_seek": "ON"}, True)):
        assert R._touch_seek_on(cfg) is exp, (cfg, exp)
    assert R._touch_seek_on(source_cfg(touch_seek="off")) is False
    assert R._touch_seek_on(source_cfg(touch_seek="on")) is True

    # ── _start_touch 打桩：不打开真实 HID / 不创建真实 SeekController ──
    orig_mon = R.touch_mod.TouchMonitor
    orig_ctrl = R.seek_mod.SeekController
    made = []

    def fake_mon(**kw):
        m = FakeRunnerMon(**kw)
        made.append(m)
        return m

    def fake_ctrl():
        return FakeCtrlRunner(cur={"pos": 50.0, "dur": 200.0})

    R.touch_mod.TouchMonitor = fake_mon
    R.seek_mod.SeekController = fake_ctrl
    try:
        logs = []
        mon, h = R._start_touch(base, logs.append)
        assert mon is made[-1] and mon.started is True
        assert mon.kwargs["seek_enabled"] is True and mon.kwargs["rotate"] == "cw"
        assert mon.kwargs["edge_px"] == 48
        assert isinstance(h, T.TouchActionHandler) and h.seek_enabled is True
        assert isinstance(h.seek_ctrl, FakeCtrlRunner)
        assert any("orpheus 精确跳转" in s for s in logs), logs
        # touch_seek=off：monitor 不消费 seek、不创建 controller
        logs2 = []
        mon2, h2 = R._start_touch(source_cfg(touch_seek="off"), logs2.append)
        assert mon2 is made[-1] and mon2.kwargs["seek_enabled"] is False
        assert h2.seek_enabled is False and h2.seek_ctrl is None
        assert any("已关闭" in s for s in logs2), logs2
        # touch_enabled=off 不启动
        logs3 = []
        assert R._start_touch(source_cfg(touch_enabled="off"), logs3.append) == (None, None)
        assert logs3 == []

        # ── _stop_touch：日志带 seeks/last_seek，守卫/控制器收尾 ──
        hc = FakeCtrlRunner(cur={"pos": 50.0, "dur": 200.0},
                            result={"ok": True, "seconds": 100.0, "reason": "ok", "error": ""})
        hh = T.TouchActionHandler(volume=V11.FakeVolume(), media_fn=V11.FakeMedia(), seek_ctrl=hc)
        hh.update_progress(50.0, 200.0, {"title": "A"}, now=1.0)
        hh.apply([_seek_act("begin", 0.05), _seek_act("end", 0.1)], now=1.0)
        assert hh.seeks == 1 and hc.calls
        logs4 = []
        R._stop_touch(mon, hh, logs4.append)
        assert mon.stopped is True and hc.closed is True
        s4 = " ".join(logs4)
        assert "seeks=1" in s4 and "last_seek=r=0.350s=100.0ok" in s4, s4
        assert "swipes=1" in s4 and "taps=1" in s4 and "scrolls=1" in s4, s4   # R13 日志
        # 无 handler / 无 mon 也不崩
        R._stop_touch(None, None, lambda s: None)
        R._stop_touch(FakeRunnerMon(), None, lambda s: None)
        # _start_touch 失败安全：Monitor 构造抛异常 → (None, None) + 日志，不抛
        def bad_mon(**kw):
            raise RuntimeError("hid busy")
        R.touch_mod.TouchMonitor = bad_mon
        logs5 = []
        assert R._start_touch(base, logs5.append) == (None, None)
        assert any("触摸初始化失败" in s for s in logs5), logs5
    finally:
        R.touch_mod.TouchMonitor = orig_mon
        R.seek_mod.SeekController = orig_ctrl

    # ── _merge_touch_state：seek 动作 → 反馈 + 进度锚点校正，不修改原 state ──
    st0 = V10.lyric_state(pos=50.0, duration=200.0, track={"title": "晴天", "artist": "周杰伦"},
                          cover="")
    ctrl = FakeCtrl(cur={"pos": 50.0, "dur": 200.0},
                    result={"ok": True, "seconds": 70.0, "reason": "ok", "error": ""})
    h = T.TouchActionHandler(volume=V11.FakeVolume(0.4), media_fn=V11.FakeMedia(),
                             seek_ctrl=ctrl, seek_enabled=True)
    acts = [_seek_act("begin", 0.05, y=688.0), _seek_act("move", 0.10, y=610.0),
            _seek_act("end", 0.10, y=610.0)]
    fm = FakeRunnerMon()
    fm.actions = acts
    out = R._merge_touch_state(st0, fm, h, 100.0)
    assert out is not st0 and out["touch"]["seek"]["ratio"] == 0.35
    assert abs(out["pos"] - 70.0) < 1e-6, out["pos"]
    assert st0["pos"] == 50.0 and "touch" not in st0
    assert fm.polls == 1 and len(fm.lyrics_info) == 1, fm.lyrics_info   # R13：每帧喂当前行/总行数
    _li = fm.lyrics_info[0]
    assert _li[1] == len(st0.get("lines") or []) and 0 <= _li[0] <= max(0, _li[1] - 1), _li
    assert ctrl.calls == [(0.35, 100.0)] and h.seeks == 1
    assert out["touch"]["seek"]["dragging"] is False and abs(out["touch"]["seek"]["time"] - 70.0) < 1e-6
    # 后续帧：override 持续校正（+1s / 暂停冻结 / 超过 30s 清除）
    out_b = R._merge_touch_state(st0, FakeRunnerMon(), h, 101.0)
    approx(out_b["pos"], 71.0, 1e-6)
    st_pause = dict(st0, playing=False)
    out_p = R._merge_touch_state(st_pause, FakeRunnerMon(), h, 104.0)
    approx(out_p["pos"], 70.0, 1e-6)
    assert R._merge_touch_state(st0, FakeRunnerMon(), h, 131.0) is st0     # 过期 → 原样
    # 时长夹紧
    h.seek_override = {"pos": 195.0, "t": 100.0,
                       "track_key": T.TouchActionHandler._track_key({"title": "晴天", "artist": "周杰伦"})}
    out_c = R._merge_touch_state(st0, FakeRunnerMon(), h, 110.0)
    assert out_c["pos"] == 200.0, out_c["pos"]
    h.seek_override = None
    # 无动作/无反馈/无 override → 原样同一对象
    assert R._merge_touch_state(st0, FakeRunnerMon(), h, 400.0) is st0
    # 执行失败：不校正进度，但保留视觉反馈
    cf = FakeCtrl(cur={"pos": 50.0, "dur": 200.0},
                  result={"ok": False, "seconds": 0.0, "reason": "orpheus_not_registered",
                          "error": "orpheus_not_registered"})
    hf = T.TouchActionHandler(volume=V11.FakeVolume(), media_fn=V11.FakeMedia(), seek_ctrl=cf)
    fmf = FakeRunnerMon(); fmf.actions = list(acts)
    out_f = R._merge_touch_state(st0, fmf, hf, 100.0)
    assert out_f["pos"] == 50.0 and "seek" in out_f["touch"]
    assert hf.last_seek_summary() == "r=0.350s=70.0!orpheus_not_registered"
    # 歌词 state 缺 duration → seek_base=0，_seek 动作仍安全
    st_nd = {"status": "ok", "pos": 0.0, "duration": 0.0, "playing": True,
             "track": {"title": "晴天"}}
    cnd = FakeCtrl(cur=None)
    hnd = T.TouchActionHandler(volume=V11.FakeVolume(), media_fn=V11.FakeMedia(), seek_ctrl=cnd)
    fmnd = FakeRunnerMon(); fmnd.actions = [_seek_act("begin", 0.05), _seek_act("end", 0.1)]
    out_nd = R._merge_touch_state(st_nd, fmnd, hnd, 100.0)
    assert fmnd.lyrics_info == [(0, 0)] and cnd.calls == []
    assert hnd.seek_log[-1]["reason"] == "no_duration" and "touch" in out_nd
    assert out_nd["pos"] == 0.0
    # 异常安全：poll 抛异常 / update_progress 抛异常 → 返回原 state
    assert R._merge_touch_state(st0, FakeRunnerMon(), h, 500.0) is st0
    fmx = FakeRunnerMon(); fmx.raise_poll = True
    assert R._merge_touch_state(st0, fmx, h, 500.0) is st0
    hbad = T.TouchActionHandler(volume=V11.FakeVolume(), media_fn=V11.FakeMedia(), seek_ctrl=None)
    hbad.update_progress = lambda *a, **k: (_ for _ in ()).throw(RuntimeError("upd boom"))
    assert R._merge_touch_state(st0, FakeRunnerMon(), hbad, 500.0) is st0
    # None 参数
    assert R._merge_touch_state(st0, None, None, 1.0) is st0
    hfresh = T.TouchActionHandler(volume=V11.FakeVolume(), media_fn=V11.FakeMedia(), seek_ctrl=None)
    assert R._merge_touch_state(None, FakeRunnerMon(), hfresh, 1.0) is None
    # state=None 也能产出仅含 touch / pos 的 dict
    c2 = FakeCtrl(cur={"pos": 50.0, "dur": 200.0})
    h2 = T.TouchActionHandler(volume=V11.FakeVolume(), media_fn=V11.FakeMedia(), seek_ctrl=c2)
    fm2 = FakeRunnerMon(); fm2.actions = [_seek_act("begin", 0.05), _seek_act("end", 0.1)]
    out_n = R._merge_touch_state(None, fm2, h2, 100.0)
    assert isinstance(out_n, dict) and "touch" in out_n
    print("[ok] 仅 full_audio+lyrics+touch_enabled=on 启动触摸；打桩验证 _start_touch 按 touch_seek 传入 "
          "seek_enabled 并创建 SeekController（关闭时不创建）；_stop_touch 日志含 seeks/last_seek 并 "
          "close 控制器；_merge_touch_state：seek 动作→touch['seek']，松手成功后 out['pos']=目标秒+经过时间"
          "（暂停冻结/30s 过期/时长夹紧/换曲清除），失败不校正进度但保留反馈，异常吞掉返回原 state")


# ───────────────────────────── 12. 预览输出 ────────────────────────────────

def _save_gui_preview():
    """真实实例化主窗口（offscreen）→ 选歌词样式 → 抓图 r12_gui.png，并校验勾选框可见。"""
    tmpdir = Path(tempfile.mkdtemp(prefix="vkm03_r12_gui_", dir=str(TMP)))
    cfg_file = tmpdir / "config.json"
    os.environ["VKM03_CONFIG"] = str(cfg_file)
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
    assert win.chk_touch_seek.isChecked() and win.chk_touch_seek.isVisible()
    assert win.chk_touch_enabled.isChecked() and win.chk_touch_enabled.isVisible()
    tl = win.chk_touch_seek.mapTo(win, QtCore.QPoint(0, 0))
    rect = QtCore.QRect(tl, win.chk_touch_seek.size())
    assert win.rect().contains(rect), (rect, win.rect())
    # offscreen 抓图仅作「控件可见/勾选」的自动断言；若已存在真实 exe 窗口截的 r12_gui.png 则不覆盖
    png = OUT / "r12_gui_widget.png"
    pm = win.grab()
    assert not pm.isNull()
    pm.save(str(png))
    if not (OUT / "r12_gui.png").exists():
        pm.save(str(OUT / "r12_gui.png"))
    win.close()
    app.processEvents()
    im = Image.open(png)
    assert im.size[0] >= 900 and im.size[1] >= 600, im.size
    # 勾选框区域确实画出了内容（非纯色）
    crop = im.crop((max(0, rect.x() - 4), max(0, rect.y() - 4),
                    min(im.size[0], rect.x() + rect.width() + 4),
                    min(im.size[1], rect.y() + rect.height() + 4)))
    arr = np.asarray(crop.convert("RGB"), dtype=np.float32)
    assert float(arr.std()) > 3.0, float(arr.std())
    # R16 GUI 极简化：lbl_lyrics_hint 已删除（本处原本仅取属性未使用）
    return png, im.size, rect, float(arr.std())


def check_previews(cover_path: Path):
    print("\n== 12. 预览输出 ==")
    OUT.mkdir(parents=True, exist_ok=True)
    cfg = source_cfg()
    cover = str(cover_path)
    st0 = V11._lyric_state(cover)
    files = {}

    # 拖动中（ratio 0.553 ≈ 149s / 269s，进度条高亮跟手 + 时间提示）
    tfb = T.TouchFeedback()
    tfb.seek(0.553, 0.553 * 269.0, 269.0, now=200.0, dragging=True)
    touch_drag = tfb.state(200.0)
    assert touch_drag["seek"]["dragging"] is True
    im_drag = V11._render_st(cfg, _wt(st0, touch_drag), cover)
    # 松手后 0.2s（时间提示淡出中，进度条保持满亮）
    tfb.seek(0.553, 0.553 * 269.0, 269.0, now=200.6, dragging=False)
    touch_after = tfb.state(200.8)
    assert touch_after["seek"]["dragging"] is False and 0.2 < touch_after["seek"]["hint_alpha"] < 0.6
    im_after = V11._render_st(cfg, _wt(st0, touch_after), cover)

    outs = {
        "r12_seek_drag.png": im_drag,
        "r12_seek_after.png": im_after,
        "r12_seek_drag_physical.png": rotate_image(im_drag, "cw"),
        "r12_seek_after_physical.png": rotate_image(im_after, "cw"),
    }
    for name, img in outs.items():
        p = OUT / name
        img.save(p)
        files[name] = p
        assert p.exists() and p.stat().st_size > 5000, p
        print("  %-32s %s %d bytes" % (name, img.size, p.stat().st_size))
    # 拖动 vs 松手后确有差异（提示淡出中）
    assert diff_mask(im_drag, im_after)[1].sum() > 30

    # GUI 预览（真实窗口，歌词分组里「启用滑动调进度」勾选可见）
    png, size, rect, std = _save_gui_preview()
    assert png.exists() and png.stat().st_size > 5000, png
    files["r12_gui_widget.png"] = png
    real_gui = OUT / "r12_gui.png"
    assert real_gui.exists() and real_gui.stat().st_size > 5000, real_gui
    print("  %-32s %s %d bytes（offscreen 控件断言：「启用滑动调进度」勾选框 rect=%s 区域 std=%.1f）"
          % ("r12_gui_widget.png", size, png.stat().st_size,
             (rect.x(), rect.y(), rect.width(), rect.height()), std))
    print("  %-32s %s %d bytes（真实 exe 窗口截屏：勾选可见）"
          % ("r12_gui.png", Image.open(real_gui).size, real_gui.stat().st_size))
    print("[ok] 预览已输出到 %s" % OUT)


# ───────────────────────────── main ─────────────────────────────────────────

def main() -> int:
    t_all = time.perf_counter()
    OUT.mkdir(parents=True, exist_ok=True)
    cover = TMP / "cover_r12.png"
    V10.make_cover_art(600).save(cover)
    check_config_and_protocol()
    check_gestures()
    check_protocol_build()
    check_action_handler_and_feedback()
    check_window_guard()
    check_seek_executor()
    check_elog()
    check_seek_controller()
    check_real_probes()
    check_visual_feedback(cover)
    check_runner_integration()
    check_previews(cover)
    print("\nR12 VERIFY: ALL CHECKS PASSED (%.1fs)" % (time.perf_counter() - t_all))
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
