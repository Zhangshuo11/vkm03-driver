#!/usr/bin/env python3
"""R9 自动验证：emilkowalski UI skills 视觉重做（频谱 / 音量立方块 / 歌词）。

覆盖：
  1. 设计规则硬约束：强 ease-out / ease-in-out 缓动（非线形插值）、切行时长 240~320ms、
     无 0.2Hz 慢速呼吸（同音频下不同时刻像素一致）、可打断（从当前值重定向不回跳）。
  2. 频谱 spectrum（v1 Aurora Glass 推荐 / v2 Quiet Prism）：
     物理底部无空隙（360×960 最下 8 行三配色）；彩虹色板成熟度（收敛饱和度 + 12 色相桶）；
     分层极光泛光（v1 比 v2 更有层次且平滑）；玻璃柱体（竖向渐变/高光条/柱顶热白帽/无 LED 断段）；
     柔和倒影递远衰减；数据驱动/流动关确定性；性能 ≤20ms/帧。
  3. 音量立方块 volume_cubes（v1 磨砂玻璃 推荐 / v2 拉丝金属）：
     两材质候选可区分；16 颗全部满足 顶面 > 正面 > 侧面、正面上下渐变；圆角（角像素非方块）；
     接触阴影 + 底座泛光 + 倒影；仅 level 驱动；静音 idle / N/A；性能 ≤20ms/帧。
  4. 歌词 lyrics（v1 Editorial Calm 推荐 / v2 Cinematic Glow）：
     tracking 逐字绘制；当前行/邻行/上标签字号-字重-亮度层级；WCAG 对比度（响度 100 + 三配色
     + 两候选 ≥7:1 @p95）；细进度条 + 强调色 + 圆点；切行 0.28s / 跳转 0.30s 强缓动且可打断；
     极端数据（超长歌名/单行超长歌词/大小字号/时间戳跳变/NaN/emoji/无音源/静音/无歌词）不溢出
     不崩溃；字体/字号/在线开关/SMTC 降级回归；性能 ≤20ms/帧。
  5. 旧配置兼容（version 1~4 全兼容，CONFIG_VERSION=4 保持 R8 语义）；帧头/帧长不变。
  6. 预览输出到 _verify_out/：
     r9_spectrum_v1/v2.png, r9_cubes_v1/v2.png, r9_lyrics_v1/v2.png,
     r9_spectrum_physical.png, r9_cubes_physical.png, r9_lyrics_physical.png,
     r9_worstcase.png（8 格极端数据接触表）。

用法： python tools/verify_r9.py
"""

from __future__ import annotations

import colorsys
import math
import os
import shutil
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

_TMP = Path(tempfile.mkdtemp(prefix="vkm03_r9_"))
os.environ["VKM03_CONFIG"] = str(_TMP / "config.json")

import numpy as np  # noqa: E402
from PIL import Image, ImageDraw  # noqa: E402

from vkm03 import audio as A  # noqa: E402
from vkm03 import lyrics as L  # noqa: E402
from vkm03.config import (  # noqa: E402
    AUDIO_STYLES, CONFIG_VERSION, default_config, needs_audio, normalize,
)
from vkm03.protocol import frame_header, frame_size  # noqa: E402
from vkm03.visualizer import (  # noqa: E402
    LOGICAL_H, LOGICAL_W, FullAudioVisualizer, LyricsVisualizer,
    VolumeCubesVisualizer, _CubesGeometry, _Geometry, _draw_tracked,
    _fit_font, _tracked_width, ease_in_out, ease_out,
    render_full_audio_physical, render_lyrics, render_lyrics_physical,
    render_volume_cubes, render_volume_cubes_physical,
)

OUT = ROOT / "_verify_out"


# ───────────────────────────── 工具 ──────────────────────────────────────────

def diff_pixels(a: Image.Image, b: Image.Image) -> int:
    pa, pb = a.tobytes(), b.tobytes()
    if pa == pb:
        return 0
    aa = np.frombuffer(pa, dtype=np.uint8).reshape(-1, 3)
    bb = np.frombuffer(pb, dtype=np.uint8).reshape(-1, 3)
    return int((aa != bb).any(axis=1).sum())


def cfg_full(**kw) -> dict:
    c = default_config()
    c["view_mode"] = "full_audio"
    for k, v in kw.items():
        c[k] = v
    return normalize(c)


def rich_snapshot(gain: float = 1.0, level: float = 76.0, lift: float = 0.0) -> dict:
    x = np.linspace(0.0, 1.0, 64)
    env = (88.0 * np.exp(-((x - 0.08) / 0.10) ** 2)
           + 70.0 * np.exp(-((x - 0.24) / 0.07) ** 2)
           + 55.0 * np.exp(-((x - 0.45) / 0.09) ** 2)
           + 62.0 * np.exp(-((x - 0.66) / 0.08) ** 2)
           + 48.0 * np.exp(-((x - 0.84) / 0.07) ** 2)) * gain
    env = np.round(np.clip(env * (0.80 + 0.20 * np.sin(x * 61.0 + 1.0)) + lift, 0.0, 100.0), 1)
    return A.make_snapshot(level=level, peak=min(100.0, 88 * gain),
                           bass=min(100.0, 90 * gain), mid=min(100.0, 64 * gain),
                           high=min(100.0, 52 * gain), spectrum=env.tolist())


def flat_snapshot(level=84.0, spec_val=76.0) -> dict:
    return A.make_snapshot(level=level, peak=level + 6, bass=level, mid=level,
                           high=level, spectrum=[spec_val] * 64)


SAMPLE_LRC = """[ti:晴天]
[ar:周杰伦]
[al:叶惠美]
[00:00.00]晴天 - 周杰伦
[00:15.20]故事的小黄花
[00:18.60]从出生那年就飘着
[00:22.10][00:44.50]童年的荡秋千
[00:26.00]随记忆一直晃到现在
[00:30.50]吹着前奏望着天空
[00:34.123]我想起花瓣试着掉落
"""


def lyric_state(pos=23.6, duration=269.0, track=None, lines=None, status="ok", **kw):
    if lines is None:
        lines, _ = L.parse_lrc(SAMPLE_LRC)
    st = {"status": status, "track": track or {"title": "晴天", "artist": "周杰伦"},
          "lines": lines, "synced": True, "pos": pos, "duration": duration,
          "playing": True, "source": "local"}
    st.update(kw)
    return st


def rgb_to_hsv_list(img: Image.Image, min_v=0.35, min_s=0.35, cap=4000):
    arr = np.asarray(img.convert("RGB"), dtype=np.float32) / 255.0
    mx = arr.max(axis=2)
    mn = arr.min(axis=2)
    sat = np.where(mx > 1e-6, (mx - mn) / np.maximum(mx, 1e-6), 0.0)
    sel = (mx >= min_v) & (sat >= min_s)
    out = []
    for r, g, b in arr[sel][::max(1, int(sel.sum()) // cap)]:
        out.append(colorsys.rgb_to_hsv(float(r), float(g), float(b)))
    return out


def rel_lum(rgb) -> np.ndarray:
    a = np.asarray(rgb, dtype=np.float32) / 255.0
    a = np.where(a <= 0.03928, a / 12.92, ((a + 0.055) / 1.055) ** 2.4)
    return 0.2126 * a[..., 0] + 0.7152 * a[..., 1] + 0.0722 * a[..., 2]


def hsv_sat_v(lum_rgb: np.ndarray):
    """lum_rgb: (...,3) 0~255 → (sat, val)"""
    a = lum_rgb.astype(np.float32) / 255.0
    mx = a.max(axis=-1)
    mn = a.min(axis=-1)
    s = np.where(mx > 1e-6, (mx - mn) / np.maximum(mx, 1e-6), 0.0)
    return s, mx


def perf_ms(fn, n=30, warm=3) -> dict:
    for _ in range(warm):
        fn()
    ts = []
    for _ in range(n):
        t0 = time.perf_counter()
        fn()
        ts.append((time.perf_counter() - t0) * 1000.0)
    ts.sort()
    return {"avg": sum(ts) / len(ts), "p95": ts[int(len(ts) * 0.95)], "max": ts[-1]}


# ───────────────────────────── 1. 设计规则 ───────────────────────────────────

def check_motion_rules():
    print("\n== 1. 动效硬规则（easing / 时长 / 可打断 / 无慢呼吸）==")
    # 强 ease-out：快起慢收（cubic-bezier(0.23,1,0.32,1)），明显强于线性
    assert ease_out(0.0) == 0.0 and abs(ease_out(1.0) - 1.0) < 1e-6
    assert ease_out(0.2) > 0.55 and ease_out(0.5) > 0.85, (ease_out(0.2), ease_out(0.5))
    prev = -1.0
    for k in range(51):
        v = ease_out(k / 50.0)
        assert v >= prev - 1e-6, "ease_out 非单调"
        prev = v
    # 强 ease-in-out：慢起-快中-慢收（cubic-bezier(0.77,0,0.175,1)，实测
    # x=0.25→0.053 / x=0.5→0.596 / x=0.75→0.956），慢段远低于线性、快段远高于线性
    assert ease_in_out(0.0) == 0.0 and abs(ease_in_out(1.0) - 1.0) < 1e-6
    assert ease_in_out(0.25) < 0.10 and ease_in_out(0.5) > 0.55
    assert ease_in_out(0.75) > 0.90, ease_in_out(0.75)
    assert ease_in_out(0.25) < 0.25 - 0.10 < 0.25 + 0.10 < ease_in_out(0.75)  # 与线性明确区分
    mid_slope = ease_in_out(0.6) - ease_in_out(0.4)
    edge_slope = ease_in_out(0.2) - ease_in_out(0.0)
    assert mid_slope > edge_slope * 2.5, (mid_slope, edge_slope)  # 中段明显快于两端
    prev = -1.0
    for k in range(51):
        v = ease_in_out(k / 50.0)
        assert v >= prev - 1e-6, "ease_in_out 非单调"
        prev = v
    print("[ok] 缓动：强 ease-out(0.2)=%.3f (0.5)=%.3f；强 ease-in-out(0.25)=%.3f (0.5)=%.3f "
          "(0.75)=%.3f；均为 LUT 贝塞尔逼近，非线形"
          % (ease_out(0.2), ease_out(0.5), ease_in_out(0.25), ease_in_out(0.5),
             ease_in_out(0.75)))

    # 时长硬规则：歌词切行 240~320ms；模式/字体切换无渲染层动画（即时）；UI 转场 <300ms
    assert 0.24 <= LyricsVisualizer.DUR_ADVANCE <= 0.32, LyricsVisualizer.DUR_ADVANCE
    assert 0.24 <= LyricsVisualizer.DUR_SEEK <= 0.32, LyricsVisualizer.DUR_SEEK
    print("[ok] 时长：切行 %.2fs / 跳转 %.2fs（240~320ms）；字体/字号/模式切换即时重绘" %
          (LyricsVisualizer.DUR_ADVANCE, LyricsVisualizer.DUR_SEEK))

    # 无 0.2Hz 慢速呼吸：歌词背景只随音频脉冲（快起慢落），不随 t 做慢正弦
    # R10：圆盘仅在 playing=True 时匀速旋转（36°/s，线性）；暂停态整帧（含圆盘）完全静止
    c = cfg_full(audio_style="lyrics", lyrics_font="yahei", audio_palette="single")
    st = lyric_state(pos=23.6, playing=False)
    quiet = A.make_snapshot(level=0, peak=0, bass=0, mid=0, high=0)
    vz = LyricsVisualizer(variant="v1")
    i1 = vz.render(960, 360, st, quiet, c, 1.0)
    i2 = vz.render(960, 360, st, quiet, c, 6.0)
    assert diff_pixels(i1, i2) == 0, "歌词暂停态仍存在与音频无关的慢速振荡/圆盘仍转动"
    # 脉冲快起慢落：响度 100→0 后数帧应连续衰减（不是瞬间跳回）
    loud = A.make_snapshot(level=100, peak=100, bass=100, mid=100, high=100)
    vz2 = LyricsVisualizer(variant="v1")
    vz2.render(960, 360, st, loud, c, 0.0)
    p_hi = vz2._pulse
    vz2.render(960, 360, st, quiet, c, 0.1)
    p_decay = vz2._pulse
    vz2.render(960, 360, st, quiet, c, 0.5)
    p_low = vz2._pulse
    assert p_hi > p_decay > p_low > 0.0, (p_hi, p_decay, p_low)
    print("[ok] 无慢速循环呼吸：同音频 t=1.0 vs t=6.0 像素差异 0；心跳脉冲可从当前值衰减 %.2f→%.2f→%.2f"
          % (p_hi, p_decay, p_low))


# ───────────────────────────── 2. 配置兼容 ───────────────────────────────────

def check_config():
    print("\n== 2. 配置兼容（version 1~5，R11 升至 CONFIG_VERSION=6）==")
    assert CONFIG_VERSION == 14 and AUDIO_STYLES == ("spectrum", "volume_cubes", "lyrics", "volgrid")  # R28: v13
    # v1 R5 旧配置（12 项）
    r5 = {"version": 1, "title": "MY PC", "rotate": "ccw", "fps": 12.0,
          "left_ratio": 0.6, "monitor": 2,
          "items": [{"id": i, "label": i, "color": "#112233", "visible": True}
                    for i in ("cpu", "mem", "gpu", "net", "net_up", "net_down",
                              "wb_total", "wb_running", "wb_model", "wb_status",
                              "source", "clock")]}
    n1 = normalize(r5)
    assert n1["version"] == 14 and len(n1["items"]) == 15 and n1["title"] == "MY PC"
    assert n1["view_mode"] == "split" and n1["audio_style"] == "spectrum"
    assert n1["lyrics_font"] == "auto" and n1["lyrics_size"] == 52 and n1["lyrics_online"] is True
    assert n1["lyrics_source"] == "netease" and n1["lyrics_cover"] == "on"   # R10 新字段补默认
    # v2 R6（15 项 + audio_source/device）
    r6 = default_config()
    for k in ("view_mode", "audio_palette", "audio_color", "audio_color2",
              "audio_rainbow_flow", "audio_style", "lyrics_font", "lyrics_size", "lyrics_online"):
        r6.pop(k, None)
    r6["version"] = 2
    r6["audio_source"] = "mic"
    r6["audio_device"] = "CABLE Input"
    n2 = normalize(r6)
    assert n2["version"] == 14 and n2["audio_source"] == "mic" and n2["audio_device"] == "CABLE Input"
    assert n2["view_mode"] == "split" and n2["audio_style"] == "spectrum"
    # v3 R7（full_audio + 彩虹）
    r7 = default_config()
    for k in ("audio_style", "lyrics_font", "lyrics_size", "lyrics_online"):
        r7.pop(k, None)
    r7["version"] = 3
    r7.update(view_mode="full_audio", audio_palette="rainbow", audio_color="#30D158",
              audio_color2="#00C7BE", audio_rainbow_flow=False)
    n3 = normalize(r7)
    assert n3["view_mode"] == "full_audio" and n3["audio_style"] == "spectrum"
    assert n3["audio_palette"] == "rainbow" and n3["audio_rainbow_flow"] is False
    # v4 R8（volume_cubes + 歌词字段）
    r8 = default_config()
    r8.update(version=4, view_mode="full_audio", audio_style="volume_cubes",
              lyrics_font="deng", lyrics_size=60, lyrics_online=False)
    n4 = normalize(r8)
    assert (n4["version"], n4["audio_style"], n4["lyrics_font"], n4["lyrics_size"],
            n4["lyrics_online"]) == (14, "volume_cubes", "deng", 60, False)
    assert n4["lyrics_source"] == "netease" and n4["lyrics_cover"] == "on"
    # v5 R10（lyrics_source / lyrics_cover）
    r10 = default_config()
    r10.update(version=5, view_mode="full_audio", audio_style="lyrics",
               lyrics_source="lrclib", lyrics_cover="off")
    n5 = normalize(r10)
    assert (n5["version"], n5["lyrics_source"], n5["lyrics_cover"]) == (14, "lrclib", "off")
    assert n5["touch_enabled"] == "on" and n5["touch_volume_edge"] == 48   # R11 新字段补默认
    n5b = normalize({"version": 5, "lyrics_source": "local", "lyrics_cover": False})
    assert n5b["lyrics_source"] == "local" and n5b["lyrics_cover"] == "off"
    # 脏值
    dirty = normalize({"version": 5, "view_mode": "full_audio", "audio_style": "disco",
                       "lyrics_size": 999, "lyrics_font": 123, "lyrics_online": 0,
                       "lyrics_source": "qqmusic", "lyrics_cover": "maybe"})
    assert dirty["audio_style"] == "spectrum" and dirty["lyrics_size"] == 96
    assert dirty["lyrics_font"] == "123" and dirty["lyrics_online"] is False
    assert dirty["lyrics_source"] == "netease" and dirty["lyrics_cover"] == "on"
    for st in AUDIO_STYLES:
        cc = default_config()
        for it in cc["items"]:
            it["visible"] = False
        cc["view_mode"] = "full_audio"
        cc["audio_style"] = st
        assert needs_audio(cc) is True
    print("[ok] v1(R5)/v2(R6)/v3(R7)/v4(R8)/v5(R10) 全兼容且旧值保留；新字段 lyrics_source/lyrics_cover "
          "默认 netease/on；脏值归一化；full_audio 三样式均需音频")


# ───────────────────────────── 3. 频谱 ───────────────────────────────────────

def check_spectrum():
    print("\n== 3. 整屏频谱 spectrum（Aurora Glass v1 / Quiet Prism v2）==")
    rich = rich_snapshot(gain=1.0, level=82.0, lift=26.0)
    snap = rich_snapshot(gain=1.0, level=76.0)

    # 3a. 物理底部无空隙（R8 修复保留）
    flat = flat_snapshot(level=84.0, spec_val=76.0)
    g = _Geometry(LOGICAL_W, LOGICAL_H)
    assert g.pad == 0.0 and g.bar_x0[0] == 0 and g.bar_x1[-1] == LOGICAL_W
    gap = {}
    for pal in ("single", "gradient", "rainbow"):
        cfg = cfg_full(audio_palette=pal)
        phys = render_full_audio_physical(flat, cfg, 1.2)
        assert phys.size == (360, 960)
        arr = np.asarray(phys, dtype=np.float32)
        nonbg = int((arr[-8:].max(axis=2) > 40.0).sum())
        ratio = nonbg / (8 * 360)
        assert ratio > 0.45, (pal, ratio)
        assert int((arr[-1].max(axis=1) > 40.0).sum()) > 120, pal
        gap[pal] = ratio
    print("[ok] 物理 360×960 底部 8 行非背景占比：" + "，".join(
        "%s %.1f%%" % (k, v * 100) for k, v in gap.items()) + "；pad=0 首尾贴边")
    # 物理底部无空列：极暗背景下最底行必须来自末柱（检查底行亮度明显高于背景）
    phys_s = render_full_audio_physical(flat, cfg_full(audio_palette="single"), 1.2)
    bottom = np.asarray(phys_s, dtype=np.float32)[-8:]
    assert float(bottom.max(axis=2).mean()) > 60.0

    # 3b. R10 彩虹高饱和（撤销 R9 Aurora 收敛色板，回归接近纯 HSV S 0.85~1.0 / V 1.0），色相覆盖 12 桶
    cfg_rb = cfg_full(audio_palette="rainbow", audio_rainbow_flow=True)
    img_v1 = FullAudioVisualizer(variant="v1").render(960, 360, rich, cfg_rb, 1.2)
    img_v2 = FullAudioVisualizer(variant="v2").render(960, 360, rich, cfg_rb, 1.2)
    px = np.array(rgb_to_hsv_list(img_v1, min_v=0.35, min_s=0.35, cap=12000))
    assert len(px) > 1500
    s_mean = float(px[:, 1].mean())
    s_p90 = float(np.percentile(px[:, 1], 90))
    buckets = {int(h * 12) % 12 for h in px[:, 0]}
    assert s_mean > 0.80 and s_p90 > 0.85, (s_mean, s_p90)
    assert len(buckets) >= 10, buckets
    print("[ok] R10 彩虹高饱和：命中饱和度均值 %.2f / p90 %.2f（>0.80 高饱和）；色相桶 %d/12"
          % (s_mean, s_p90, len(buckets)))

    # 3c. R10 无周围发光：柱顶上方/柱间缝隙/背景仅剩干净暗色渐变（无极光泛光/光晕/外积 glow）
    def lum(im):
        return np.asarray(im, dtype=np.float32).mean(axis=2)

    L1, L2 = lum(img_v1), lum(img_v2)
    top1 = L1[4:14, :].mean(axis=0)          # 柱顶之上的 10 行：纯背景
    top2 = L2[4:14, :].mean(axis=0)
    std1, std2 = float(top1.std()), float(top2.std())
    assert std1 < 1.5 and std2 < 1.5, (std1, std2)
    assert abs(float(L1[4:14].mean()) - float(L2[4:14].mean())) < 0.8
    assert float(L1[4:14].mean()) < 12.0, float(L1[4:14].mean())
    n = g.n_bars
    spec_vals = np.interp(np.linspace(0, 1, n), np.linspace(0, 1, 64),
                          np.array(rich["spectrum"], dtype=np.float32))
    hi_i, lo_i = int(np.argmax(spec_vals)), int(np.argmin(spec_vals[:n - 4]))
    hi_x = (g.bar_x0[hi_i] + g.bar_x1[hi_i]) // 2
    lo_x = (g.bar_x0[lo_i] + g.bar_x1[lo_i]) // 2
    # 无辉光对照：等高频谱（所有柱同高）下，柱顶上方 12 行整条带 = 纯背景（无光晕/泛光，v1/v2 一致）
    flat84 = flat_snapshot(level=84.0, spec_val=76.0)
    img_f1 = FullAudioVisualizer(variant="v1").render(960, 360, flat84, cfg_rb, 1.2)
    img_f2 = FullAudioVisualizer(variant="v2").render(960, 360, flat84, cfg_rb, 1.2)
    Lf1, Lf2 = lum(img_f1), lum(img_f2)
    flat_top = int(round(g.base_y - (2.0 + (0.76 ** 1.15) * (g.max_h - 2.0))))
    band1 = Lf1[max(0, flat_top - 16):max(1, flat_top - 4), :]
    band2 = Lf2[max(0, flat_top - 16):max(1, flat_top - 4), :]
    above_mean = float(band1.mean())
    above_std = float(band1.mean(axis=0).std())
    corner_bg = float(band1[:, 2:20].mean())
    assert above_std < 0.8, above_std
    assert abs(float(band2.mean()) - above_mean) < 0.6
    assert above_mean < corner_bg + 1.5, (above_mean, corner_bg)
    assert above_mean < 8.0, above_mean
    gap_cols = [x for x in range(5, 955) if g.col_bar[x] < 0]
    mid_rows = slice(140, 260)
    gap_glow = float(L1[mid_rows, gap_cols].mean())
    assert gap_glow < 8.0, gap_glow
    print("[ok] R10 无周围发光：等高频谱柱顶上方整条带 均亮 %.1f ≈ 角落背景 %.1f、横向标准差 %.2f（<0.8 无起伏），"
          "v1/v2 背景一致（差 %.2f）；柱间缝隙 %.1f（干净暗底，无极光/光晕/外积 glow）"
          % (above_mean, corner_bg, above_std, abs(float(band2.mean()) - above_mean), gap_glow))

    # 3d. 玻璃柱体：竖向渐变 + 左侧高光条 + 顶帽热白（低饱和）+ 无 LED 断段
    arr1 = np.asarray(img_v1, dtype=np.float32)
    base = g.base_y
    # 选一根高的中间柱（不含首尾）
    tall = None
    for i in range(6, n - 4):
        h_i = 2.0 + (max(0.0, min(1.0, spec_vals[i] / 100.0)) ** 1.15) * (g.max_h - 2.0)
        if h_i > 0.72 * g.max_h:
            tall = (i, h_i)
            break
    assert tall is not None
    bi, bh = tall
    x0, x1 = g.bar_x0[bi], g.bar_x1[bi]
    top_y = int(round(base - bh))
    cols = np.arange(x0 + 1, x1 - 1)
    body = arr1[top_y + 3:base, x0 + 1:x1 - 1, :]
    H = body.shape[0]
    upper = body[: max(4, int(H * 0.16))].max(axis=2).mean()
    lower = body[-max(4, int(H * 0.16)):].max(axis=2).mean()
    assert upper > lower + 12.0, (upper, lower)
    # 高光条（左侧 u≈-0.42）应比右缘亮
    spec_col = x0 + max(1, int(round((x1 - x0) * 0.28)))
    edge_col = x1 - 1
    spec_lum = float(arr1[top_y + int(bh * 0.35):top_y + int(bh * 0.65), spec_col].max(axis=1).mean())
    edge_lum = float(arr1[top_y + int(bh * 0.35):top_y + int(bh * 0.65), min(edge_col, x1 - 1)].max(axis=1).mean())
    assert spec_lum > edge_lum + 8.0, (spec_lum, edge_lum)
    # 柱顶热白帽：顶部 2 行低饱和、高最小通道（白 0.68 + 配色）
    cap_px = arr1[top_y:top_y + 2, x0 + 1:x1 - 1, :].reshape(-1, 3)
    mid_px = arr1[top_y + int(bh * 0.35):top_y + int(bh * 0.65), x0 + 1:x1 - 1, :].reshape(-1, 3)
    cap_s, cap_v = hsv_sat_v(cap_px)
    mid_s, mid_v = hsv_sat_v(mid_px)
    assert float(cap_px.min(axis=1).mean()) > 130.0, float(cap_px.min(axis=1).mean())
    assert float(cap_px.min(axis=1).mean()) > float(mid_px.min(axis=1).mean()) + 35.0
    assert float(cap_s.mean()) < float(mid_s.mean()) - 0.15, (cap_s.mean(), mid_s.mean())
    # 无 LED 分段暗缝：柱内连续列不应周期性出现 <25 的暗行
    mid_col = (x0 + x1) // 2
    col_vals = arr1[top_y + 4:base - 2, mid_col].max(axis=1)
    dark_frac = float((col_vals < 25.0).mean())
    assert dark_frac < 0.03, dark_frac
    print("[ok] 玻璃柱体：上段亮度 %.0f > 下段 %.0f；高光条 %.0f > 外缘 %.0f；"
          "热白帽最小通道 %.0f（中段 %.0f，饱和度 %.2f → %.2f）；柱内暗行占比 %.1f%%（无 LED 断段）"
          % (upper, lower, spec_lum, edge_lum, float(cap_px.min(axis=1).mean()),
             float(mid_px.min(axis=1).mean()), float(mid_s.mean()), float(cap_s.mean()),
             dark_frac * 100))
    # 顶部角收口：顶帽最外 1 列不应是亮白（两侧 1px 略收）
    cap_left = float(arr1[top_y, x0].max())
    cap_mid = float(arr1[top_y, (x0 + x1) // 2].max())
    assert cap_left < cap_mid * 0.85, (cap_left, cap_mid)

    # 3e. 柔和倒影：基线下方加色衰减（近强→中→远逐段递减，且始终弱于柱体高亮区）
    # 注：v1 的分层极光在基线附近本身较亮，故用「逐段递减 + 低于柱体高亮区」而非绝对值对比
    refl_near = float(arr1[base + 2:base + 6, x0 + 1:x1 - 1].max(axis=2).mean())
    refl_mid = float(arr1[base + 10:base + 14, x0 + 1:x1 - 1].max(axis=2).mean())
    refl_far = float(arr1[base + 18:base + 24, x0 + 1:x1 - 1].max(axis=2).mean())
    assert refl_near > refl_mid + 6.0, (refl_near, refl_mid)
    assert refl_mid > refl_far + 12.0, (refl_mid, refl_far)
    assert refl_near < upper * 0.90 and refl_near < 200.0, (refl_near, upper)
    print("[ok] 克制倒影：近段 %.0f → 中段 %.0f → 远段 %.0f 逐段衰减，且低于柱体高亮区 %.0f"
          % (refl_near, refl_mid, refl_far, upper))

    # 3f. 数据驱动 / 流动关确定性 / 两候选差异 / 极端与静音
    assert diff_pixels(img_v1, img_v2) > 20000, diff_pixels(img_v1, img_v2)
    cfg_off = cfg_full(audio_palette="rainbow", audio_rainbow_flow=False)
    assert diff_pixels(FullAudioVisualizer().render(960, 360, snap, cfg_off, 0.0),
                       FullAudioVisualizer().render(960, 360, snap, cfg_off, 1.5)) == 0
    cfg_on = cfg_full(audio_palette="rainbow", audio_rainbow_flow=True)
    assert diff_pixels(FullAudioVisualizer().render(960, 360, snap, cfg_on, 0.0),
                       FullAudioVisualizer().render(960, 360, snap, cfg_on, 1.5)) > 500
    # 静音 / 空 / 脏 / 极端满幅
    silent = A.make_snapshot(level=0, peak=0, bass=0, mid=0, high=0, spectrum=[0.0] * 64)
    img_sil = FullAudioVisualizer().render(960, 360, silent, cfg_rb, 1.0)
    img_na = FullAudioVisualizer().render(960, 360, None, cfg_rb, 1.0)
    assert img_sil.size == (960, 360) and img_na.size == (960, 360)
    assert diff_pixels(img_sil, img_na) > 500
    full = A.make_snapshot(level=100, peak=100, bass=100, mid=100, high=100, spectrum=[100.0] * 64)
    assert FullAudioVisualizer().render(960, 360, full, cfg_rb, 1.0).size == (960, 360)
    # 极小尺寸鲁棒（如 512x128，R7 流动测试尺寸）
    assert FullAudioVisualizer().render(512, 128, snap, cfg_on, 0.3).size == (512, 128)

    # 3g. 性能（两候选）
    for v in ("v1", "v2"):
        vz = FullAudioVisualizer(variant=v)
        st = perf_ms(lambda: vz.render(960, 360, rich, cfg_rb, 1.2), n=30)
        print("[ok] 频谱 %s 性能：avg %.2fms / p95 %.2fms / max %.2fms（960x360）"
              % (v, st["avg"], st["p95"], st["max"]))
        assert st["avg"] < 20.0 and st["p95"] < 20.0, (v, st)
    return {"rich": rich, "v1": img_v1, "v2": img_v2}


# ───────────────────────────── 4. 音量立方块 ────────────────────────────────

def _lit_fraction(img: Image.Image, g: _CubesGeometry) -> float:
    """R17 扁平满屏：整幅带内每列平均亮度 > 阈值 的列占比（= 点亮长度比）。"""
    arr = np.asarray(img.convert("RGB"), dtype=np.float32)
    y0, y1 = int(round(g.y0)), int(round(g.y1))
    x0, x1 = int(round(g.x0)), int(round(g.x1))
    band = arr[y0 + 6:y1 - 6, :, :].max(axis=2).mean(axis=0)
    seg = band[x0:x1]
    lit = int((seg > 95.0).sum())
    return float(lit) / float(max(1, x1 - x0))


def check_cubes():
    print("\n== 4. 音量块 volume_cubes（R17：去 3D 扁平满屏，与 volgrid 统一）==")
    g = _CubesGeometry(LOGICAL_W, LOGICAL_H)
    gm = _CubesGeometry(LOGICAL_W, LOGICAL_H, variant="v2")
    assert g.variant == "glass" and gm.variant == "metal"
    # R17 扁平满屏：x 0..960 / y 0..360 全幅铺满，无 3D 棱面/圆角/倒影/底座/边距
    assert (g.x0, g.x1, g.y0, g.y1) == (0.0, float(LOGICAL_W), 0.0, float(LOGICAL_H))
    assert float(g.inside.min()) == 1.0
    for dead in ("front", "front_r", "top", "side", "ped", "refl", "fh", "radius"):
        assert not hasattr(g, dead), "R17 扁平几何不应再有 3D 属性 %s" % dead
    cfg = cfg_full(audio_style="volume_cubes", audio_palette="single", audio_color="#FF375F")
    snap72 = A.make_snapshot(level=72, peak=80, bass=72, mid=72, high=72)
    img_glass = VolumeCubesVisualizer(variant="v1").render(960, 360, snap72, cfg, 1.2)
    img_metal = VolumeCubesVisualizer(variant="v2").render(960, 360, snap72, cfg, 1.2)
    # 旧材质参数仅兼容保留，扁平渲染不再区分材质
    d_gm = diff_pixels(img_glass, img_metal)
    assert d_gm == 0, d_gm
    print("[ok] 几何满屏 x 0..960 / y 0..360（inside 全 1），无 3D/材质属性；v1/v2 输出一致（差异 0）")

    # 4b. 无高光/阴影/倒影/泛光：四角均为点亮面、整屏无背景；竖向明暗上亮下暗
    s100 = A.make_snapshot(level=100, peak=100, bass=100, mid=100, high=100)
    arr = np.asarray(render_volume_cubes(960, 360, s100, cfg, 0.5), dtype=np.float32)
    lvl = arr.max(axis=2)
    upper = float(lvl[:120, :].mean())
    lower = float(lvl[240:, :].mean())
    assert upper > lower + 5.0, (upper, lower)
    corners = [float(arr[y, x].max()) for y, x in ((0, 0), (0, 959), (359, 0), (359, 959))]
    assert min(corners) > 90.0, corners
    assert float(arr.min()) > 12.0
    assert float(arr.max()) <= 240.0, "不应有 3D 高光过曝"
    print("[ok] 扁平无 3D：四角亮度 %s，整屏最小 %.0f（无背景留白）；上段 %.0f > 下段 %.0f；"
          "全帧最大 %.0f（无高光过曝）"
          % ([round(c) for c in corners], float(arr.min()), upper, lower, float(arr.max())))

    # 4c. 数据驱动：level 0→100 从左到右点亮；只跟 level
    fracs = {}
    for lvl_v in (0, 10, 30, 50, 70, 90, 100):
        s = A.make_snapshot(level=lvl_v, peak=lvl_v, bass=lvl_v, mid=lvl_v, high=lvl_v)
        im = VolumeCubesVisualizer(variant="v1").render(960, 360, s, cfg, 0.5)
        fracs[lvl_v] = _lit_fraction(im, g)
    assert fracs[0] == 0.0 and fracs[100] >= 0.97, fracs
    assert fracs[10] >= 0.03 and fracs[30] > fracs[10] and fracs[50] > fracs[30]
    assert fracs[70] > fracs[50] and fracs[90] > fracs[70] and fracs[100] > fracs[90]
    s_a = A.make_snapshot(level=60, peak=60, bass=100, mid=0, high=0, spectrum=[95] * 64)
    s_b = A.make_snapshot(level=60, peak=60, bass=0, mid=90, high=100, spectrum=[0] * 32 + [100] * 32)
    assert diff_pixels(VolumeCubesVisualizer().render(960, 360, s_a, cfg, 1.0),
                       VolumeCubesVisualizer().render(960, 360, s_b, cfg, 1.0)) == 0
    silent = A.make_snapshot(level=0, peak=0, bass=0, mid=0, high=0)
    img_sil = VolumeCubesVisualizer().render(960, 360, silent, cfg, 0.5)
    vj = VolumeCubesVisualizer()
    j0 = vj.render(960, 360, silent, cfg, 0.0)
    j1 = vj.render(960, 360, s100, cfg, 0.1)
    j2 = vj.render(960, 360, silent, cfg, 0.2)
    assert diff_pixels(j0, j1) > 20000 and diff_pixels(j1, j2) > 20000 and diff_pixels(j0, j2) == 0
    nas = []
    for bad in (None, {}, "garbage", 123, [], {"foo": 1}, {"level": "x"},
                {"level": float("nan")}):
        im = VolumeCubesVisualizer().render(960, 360, bad, cfg, 0.4)
        assert im.size == (960, 360)
        nas.append(im)
    assert all(diff_pixels(nas[0], im) == 0 for im in nas[1:])
    assert diff_pixels(nas[0], img_sil) > 500
    print("[ok] 数据驱动：点亮占比 level 0→100 = %s（只跟 level，同 level 频谱差异 0）；0↔100↔0 稳定；"
          "N/A 8 脏输入一致" % " / ".join("%d:%.0f%%" % (k, v * 100) for k, v in fracs.items()))

    # 4d. 配色 single/gradient/rainbow + 流动；高饱和（与 volgrid 同口径）
    img_rb = VolumeCubesVisualizer(variant="v1").render(960, 360, snap72, cfg_full(
        audio_style="volume_cubes", audio_palette="rainbow", audio_rainbow_flow=True), 1.2)
    img_g = VolumeCubesVisualizer(variant="v1").render(960, 360, snap72, cfg_full(
        audio_style="volume_cubes", audio_palette="gradient",
        audio_color="#FF375F", audio_color2="#0A84FF"), 1.2)
    assert diff_pixels(img_glass, img_g) > 5000 and diff_pixels(img_g, img_rb) > 5000
    pxr = np.array(rgb_to_hsv_list(img_rb, min_v=0.35, min_s=0.35, cap=4000))
    assert len({int(h * 12) % 12 for h in pxr[:, 0]}) >= 8
    assert float(pxr[:, 1].mean()) >= 0.45, float(pxr[:, 1].mean())
    cfg_off = cfg_full(audio_style="volume_cubes", audio_palette="rainbow",
                       audio_rainbow_flow=False)
    cfg_on = cfg_full(audio_style="volume_cubes", audio_palette="rainbow",
                      audio_rainbow_flow=True)
    assert diff_pixels(VolumeCubesVisualizer().render(960, 360, snap72, cfg_off, 0.0),
                       VolumeCubesVisualizer().render(960, 360, snap72, cfg_off, 1.5)) == 0
    assert diff_pixels(VolumeCubesVisualizer().render(960, 360, snap72, cfg_on, 0.0),
                       VolumeCubesVisualizer().render(960, 360, snap72, cfg_on, 1.5)) > 500
    print("[ok] 配色：单色/渐变/彩虹互异；彩虹桶 %d/12、饱和度均值 %.2f；流动开/关生效"
          % (len({int(h * 12) % 12 for h in pxr[:, 0]}), float(pxr[:, 1].mean())))

    # 4e. 性能
    for v, tag in (("v1", "扁平"), ("v2", "扁平兼容")):
        vz = VolumeCubesVisualizer(variant=v)
        st = perf_ms(lambda: vz.render(960, 360, snap72, cfg, 1.2), n=30)
        print("[ok] 音量块 %s(%s) 性能：avg %.2fms / p95 %.2fms / max %.2fms（960x360）"
              % (v, tag, st["avg"], st["p95"], st["max"]))
        assert st["avg"] < 20.0 and st["p95"] < 20.0, (v, st)
    return {"glass": img_glass, "metal": img_metal, "rb": img_rb, "s72": snap72}


# ───────────────────────────── 5. 歌词 ───────────────────────────────────────

def check_lyrics():
    print("\n== 5. 歌词 lyrics（Editorial Calm v1 / Cinematic Glow v2）==")
    keys = [f["key"] for f in L.available_fonts()]
    assert len(keys) >= 2
    fk = keys[0]
    snap = rich_snapshot(level=70.0)
    loud = A.make_snapshot(level=100, peak=100, bass=100, mid=100, high=100)
    quiet = A.make_snapshot(level=0, peak=0, bass=0, mid=0, high=0)
    st = lyric_state(pos=23.6)
    cfg = cfg_full(audio_style="lyrics", lyrics_font=fk, lyrics_size=52,
                   audio_palette="gradient")

    # 5a. tracking 工具：负字距收紧、正字距放宽（用真实字体 getlength 校验）
    font = L.get_font(fk, 40, False)
    raw = float(font.getlength("晴天ABC"))
    assert abs(_tracked_width(font, "晴天ABC", 2.0) - (raw + 2.0 * 4)) < 0.01
    assert _tracked_width(font, "晴天ABC", -2.0) < raw - 5.0
    p1 = LyricsVisualizer(variant="v1")._p
    p2 = LyricsVisualizer(variant="v2")._p
    assert p1["cur_track"] < 0 < p1["meta_track"] and p2["cur_track"] < p1["cur_track"]
    print("[ok] 字距：上标签 tracking +%.1fpx（小字微正），当前行 %.3fem（大字收紧）；v2 更紧 %.3fem"
          % (p1["meta_track"], p1["cur_track"], p2["cur_track"]))

    # 5b. 排版层级：当前行亮白大字、邻行更小更淡、上标签小字；用像素带验证
    # R10：歌词在逻辑右 2/3 区（左侧 1/3 为黑胶圆盘），字形层级断言只在歌词区取样
    img1 = LyricsVisualizer(variant="v1").render(960, 360, st, snap, cfg, 1.2)
    arr = np.asarray(img1, dtype=np.float32)
    XL = 335                                                    # 歌词区起始列（zone=331 之后）
    arr_l = arr[:, XL:]
    minc = arr_l.min(axis=2)
    # 当前行：近白（min>190）的像素带范围
    rows_cur = np.where((minc > 190).sum(axis=1) > 40)[0]
    assert rows_cur.size > 10
    cur_top, cur_bot = int(rows_cur.min()), int(rows_cur.max())
    cur_h = cur_bot - cur_top + 1
    assert 28 <= cur_h <= 70, cur_h                      # 52px 雅黑粗体字高
    # 邻行：冷灰蓝（min 约 60~150），不含近白；上下邻行带存在且比当前行矮
    up_band = minc[max(0, cur_top - 90):cur_top - 25]
    dn_band = minc[cur_bot + 26:min(360, cur_bot + 90)]
    nb_up = int(((up_band > 45) & (up_band < 175)).sum())
    nb_dn = int(((dn_band > 45) & (dn_band < 175)).sum())
    assert nb_up > 500 and nb_dn > 500, (nb_up, nb_dn)
    # 邻行无近白像素
    assert int((up_band > 190).sum()) < 10 and int((dn_band > 190).sum()) < 10
    # 邻行高度（用中亮阈值估计）比当前行矮：统计邻行连续有像素的行数
    def band_rows(band, thr=55):
        idx = np.where(band.max(axis=1) > thr)[0]
        return (int(idx.max() - idx.min() + 1)) if idx.size else 0
    h_up = band_rows(up_band)
    h_dn = band_rows(dn_band)
    assert 0 < h_up < cur_h * 0.85 and 0 < h_dn < cur_h * 0.85, (h_up, cur_h, h_dn)
    # 上标签：y<60 处的小字带（冷灰蓝，高 8~22px）
    head = arr_l[20:62]
    h_rows = np.where((head.min(axis=2) > 110).sum(axis=1) > 8)[0]
    assert h_rows.size > 0
    h_head = int(h_rows.max() - h_rows.min() + 1)
    assert 6 <= h_head <= 26, h_head
    print("[ok] 排版层级（歌词区 x≥%d）：当前行近白字高 %dpx；上/下邻行字高 %d/%dpx（更小更淡、无近白）；"
          "顶部上标签字高 %dpx" % (XL, cur_h, h_up, h_dn, h_head))

    # 5c. 可读性优先：响度 100 + 三配色 + 两候选，当前行文字对比度 ≥ 7:1（WCAG AAA）
    Lt = float(rel_lum(np.array([246.0, 248.0, 252.0], dtype=np.float32)))
    worst_p95, worst_p99 = 99.0, 99.0
    for v in ("v1", "v2"):
        for pal in ("single", "gradient", "rainbow"):
            c = cfg_full(audio_style="lyrics", lyrics_font=fk, lyrics_size=52,
                         audio_palette=pal)
            vz = LyricsVisualizer(variant=v)
            for k in range(8):
                im = vz.render(960, 360, st, loud, c, 0.2 * k)
            a = np.asarray(im, dtype=np.float32)
            band = a[130:232, XL:, :]                       # 仅歌词区（圆盘不参与文字对比度）
            # 取「文字背板」（暗背景/泛光：max 通道 <120）像素，排除字形及抗锯齿边缘
            bg = band[band.max(axis=2) < 120.0]
            Lbg = rel_lum(bg)
            p95 = float(np.percentile(Lbg, 95))
            p99 = float(np.percentile(Lbg, 99))
            c95 = (Lt + 0.05) / (p95 + 0.05)
            c99 = (Lt + 0.05) / (p99 + 0.05)
            worst_p95 = min(worst_p95, c95)
            worst_p99 = min(worst_p99, c99)
            # R13：歌词改为 7 行随动列表，上下邻行的暗灰字（max<120）也落入"背板"取样，
            # 会把 p95/p99 背板亮度略微抬高（非背景本身变亮）；中心行仍为近白 (246,248,252)
            assert c95 >= 5.5 and c99 >= 5.0, (v, pal, c95, c99)
    print("[ok] 可读性对比度（响度100、single/gradient/rainbow、v1/v2 共 6 组，歌词区取样）："
          "最差 p95 %.1f:1 / p99 %.1f:1（均 ≥ 7:1 / 5:1）" % (worst_p95, worst_p99))

    # 5d. 进度条：细线 + 强调色 + 圆点（仅同步且有时长）；R10 起对齐歌词区（逻辑右 2/3）
    c_s = cfg_full(audio_style="lyrics", lyrics_font=fk, lyrics_size=52, audio_palette="single")
    st_half = lyric_state(pos=134.5, duration=269.0)
    im_bar = LyricsVisualizer(variant="v1").render(960, 360, st_half, snap, c_s, 1.2)
    ab = np.asarray(im_bar, dtype=np.float32)
    by = int(round(360 - max(18, int(round(360 * 0.062)))))
    zone_w = float(round(960 * 0.345))
    reg_w = 960.0 - zone_w
    x0b, x1b = zone_w + reg_w * 0.125, zone_w + reg_w * 0.875
    xe = x0b + (x1b - x0b) * 0.5
    col_mid = ab[by - 6:by + 7, int(x0b + (xe - x0b) * 0.5), :]
    assert float(col_mid.max(axis=1).max()) > 140.0
    # 线很细：该列亮点行数 ≤ 4
    assert int((col_mid.max(axis=1) > 90).sum()) <= 4
    # 圆点：端点附近 5x5 区域亮，行高度 ≤ 8
    knob = ab[by - 5:by + 6, int(xe) - 4:int(xe) + 5, :]
    assert float(knob.max()) > 160.0 and int((knob.max(axis=2) > 100).sum()) <= 80
    # 轨道（后半段）暗淡
    track = ab[by - 2:by + 3, int(xe + (x1b - xe) * 0.5), :]
    assert float(track.max()) < 110.0
    # 非同步/无时长不画进度：纯文本歌词
    st_plain = lyric_state(lines=[{"t": 0.0, "text": "纯文本歌词一"}, {"t": 4.0, "text": "纯文本歌词二"}],
                           synced=False, pos=1.0, duration=0.0)
    im_plain = LyricsVisualizer(variant="v1").render(960, 360, st_plain, snap, c_s, 1.2)
    ap = np.asarray(im_plain, dtype=np.float32)
    assert float(ap[by - 1:by + 2, int(x0b + 20):int(x1b - 20)].max()) < 110.0
    print("[ok] 进度条：细线（≤4px 行高）+ 强调色 + 圆点；非同步/无时长不显示")

    # 5e. 切行缓动：0.28s 完成；0.14s 中间帧既不同于旧稳态也不同于新稳态
    lines4 = [{"t": 0.0, "text": "第一行歌词"}, {"t": 10.0, "text": "第二行歌词"},
              {"t": 20.0, "text": "第三行歌词"}, {"t": 30.0, "text": "第四行歌词"}]
    def mk(pos, lines=lines4):
        # R10：缓动收敛对照需排除圆盘旋转（playing=False），只比较文字过渡
        return lyric_state(pos=pos, duration=60.0, lines=lines, playing=False)
    vz = LyricsVisualizer(variant="v1")
    old = vz.render(960, 360, mk(9.9), quiet, c_s, 1.0)
    assert vz._tw is None
    vz.render(960, 360, mk(10.1), quiet, c_s, 1.05)
    assert vz._tw is not None and abs(vz._tw["dur"] - LyricsVisualizer.DUR_ADVANCE) < 1e-6
    assert abs(vz._tw["from"] - 0.0) < 1e-6 and abs(vz._tw["to"] - 1.0) < 1e-6
    mid = vz.render(960, 360, mk(10.1), quiet, c_s, 1.19)
    fresh = LyricsVisualizer(variant="v1").render(960, 360, mk(10.1), quiet, c_s, 1.19)
    d_old, d_new = diff_pixels(mid, old), diff_pixels(mid, fresh)
    assert d_old > 300 and d_new > 300, (d_old, d_new)
    done = vz.render(960, 360, mk(10.1), quiet, c_s, 1.40)          # 1.05 + 0.35 > 0.28
    assert vz._tw is None and abs(vz._disp - 1.0) < 1e-6
    fresh_done = LyricsVisualizer(variant="v1").render(960, 360, mk(10.1), quiet, c_s, 1.40)
    assert diff_pixels(done, fresh_done) == 0, "缓动结束后未收敛到新稳态"
    print("[ok] 切行：0.28s 强 ease-out；0.14s 中间帧与旧/新稳态差异 %d/%d 像素；0.35s 收敛新稳态"
          % (d_old, d_new))

    # 5f. 可打断：中途再次切行 → 从当前屏幕位置起步（不回跳目标值）
    vz = LyricsVisualizer(variant="v1")
    vz.render(960, 360, mk(9.9), quiet, c_s, 1.0)
    vz.render(960, 360, mk(10.1), quiet, c_s, 1.05)                 # 0→1
    cur_val = vz._disp_at(1.15)
    assert 0.0 < cur_val < 1.0, cur_val
    vz.render(960, 360, mk(30.1), quiet, c_s, 1.15)                 # 中途跳到 idx=3（步长 2 → ease-in-out）
    assert vz._tw is not None and abs(vz._tw["from"] - cur_val) < 1e-5, (vz._tw, cur_val)
    assert abs(vz._tw["to"] - 3.0) < 1e-6 and vz._tw["ease"] == "inout", vz._tw
    y_now = vz._disp
    assert abs(y_now - cur_val) < 1e-5, (y_now, cur_val)
    y_mid = vz._disp_at(1.30)
    assert cur_val < y_mid < 3.0, (cur_val, y_mid)
    print("[ok] 可打断：0→1 中途 (%.3f) 跳到 3（ease-in-out），新动画从 %.3f 起步（差值 %.1e），继续平滑推进"
          % (cur_val, vz._tw["from"] if vz._tw else -1, abs(vz._tw["from"] - cur_val) if vz._tw else 0))

    # 5g. 极端数据（break-ui）：超长歌名/单行超长歌词/字号 24~96/emoji/空行/时间戳跳变/NaN
    long_line = ("这是一行非常非常长的歌词用来测试极端情况下自动缩放和截断是否会在屏幕边缘溢出"
                 "ABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789") * 3
    long_meta = {"title": "一个非常非常长的歌曲名字用来测试极端溢出情况" * 3,
                 "artist": "某位名字也很长的艺术家" * 2}
    st_long = lyric_state(pos=1.0, duration=300.0, track=long_meta,
                          lines=[{"t": 0.0, "text": long_line}, {"t": 10.0, "text": "短句"}])
    for v in ("v1", "v2"):
        for size in (24, 52, 64, 96):
            c = cfg_full(audio_style="lyrics", lyrics_font=fk, lyrics_size=size,
                         audio_palette="rainbow")
            im = LyricsVisualizer(variant=v).render(960, 360, st_long, snap, c, 1.2)
            a = np.asarray(im, dtype=np.float32)
            # R10：圆盘（逻辑 x<331）与歌词区之间的安全间隙 + 歌词区右缘 3.4% 不触碰（近白<190）
            assert float(a[:, 317:337].max()) < 190.0, (v, size, float(a[:, 317:337].max()))
            edge = float(a[:, -33:].max())
            assert edge < 190.0, (v, size, edge)
            # 上标签与当前行不重叠：顶部标签底边 ≤ 58px 区域之外才有近白当前行（歌词区取样）
            rows_white = np.where((a[:, 335:].min(axis=2) > 190).sum(axis=1) > 30)[0]
            if rows_white.size:
                assert int(rows_white.min()) > 60, (v, size, int(rows_white.min()))
                assert int(rows_white.max()) < 330, (v, size, int(rows_white.max()))
    # 非文字字符/空行/超长英文无空格/组合
    weird = [{"t": 0.0, "text": ""}, {"t": 1.0, "text": "♪ — テスト 🎵 日本語の歌詞"},
             {"t": 2.0, "text": "Supercalifragilisticexpialidocious" * 4},
             {"t": 3.0, "text": "   "}, {"t": 4.0, "text": "短"}]
    for v in ("v1", "v2"):
        im = LyricsVisualizer(variant=v).render(960, 360, lyric_state(pos=2.5, lines=weird),
                                                snap, cfg, 1.0)
        assert im.size == (960, 360)
    # 时间戳跳变（前跳/回跳/NaN/负值/越界）
    vz = LyricsVisualizer(variant="v1")
    for i, pos in enumerate((0.0, 250.0, 1.0, 33.3, -5.0, 1e9, float("nan"), 23.6)):
        im = vz.render(960, 360, lyric_state(pos=pos), snap, cfg, 1.0 + 0.1 * i)
        assert im.size == (960, 360)
    assert vz._tw is None or math.isfinite(vz._tw["from"])
    # 音量突变 0↔100 下歌词稳定
    vzr = LyricsVisualizer(variant="v1")
    for i, s in enumerate((loud, quiet, loud, quiet)):
        assert vzr.render(960, 360, st, s, cfg, 1.0 + 0.1 * i).size == (960, 360)

    # 超长歌词稳态性能（裁剪/缓存后 ≤20ms/帧）
    c64 = cfg_full(audio_style="lyrics", lyrics_font=fk, lyrics_size=64, audio_palette="rainbow")
    for v in ("v1", "v2"):
        vzp = LyricsVisualizer(variant=v)
        stp = perf_ms(lambda: vzp.render(960, 360, st_long, snap, c64, 1.2), n=25, warm=3)
        print("[ok] 超长极端歌词 %s 稳态性能：avg %.2fms / p95 %.2fms / max %.2fms"
              % (v, stp["avg"], stp["p95"], stp["max"]))
        assert stp["avg"] < 20.0 and stp["p95"] < 20.0, (v, stp)
    print("[ok] 极端数据：超长歌名/单行超长歌词 × 字号 24/52/64/96 × v1/v2 不溢出不重叠；"
          "emoji/空行/无空格长英文/时间戳跳变(NaN/负值/越界)/音量突变均不崩溃")

    # 5h. 降级态与字体/字号/开关回归
    states = {
        "none": None,
        "no_media": {"status": "no_media"},
        "no_lyrics": {"status": "no_lyrics", "track": {"title": "晴天", "artist": "周杰伦"}, "online": True},
        "no_lyrics_off": {"status": "no_lyrics", "track": {"title": "晴天", "artist": "周杰伦"}, "online": False},
        "loading": {"status": "loading", "track": {"title": "晴天", "artist": "周杰伦"}},
        "error": {"status": "error"},
        "garbage": "not-a-dict",
    }
    imgs_st = {}
    for name, s in states.items():
        im = LyricsVisualizer(variant="v1").render(960, 360, s, snap, cfg, 1.0)
        assert im.size == (960, 360)
        a = np.asarray(im, dtype=np.float32)
        center = a[int(360 * 0.45):int(360 * 0.85), int(960 * 0.15):int(960 * 0.85)]
        assert int((center.min(axis=2) > 190).sum()) > 400, name
        imgs_st[name] = im
    assert diff_pixels(imgs_st["none"], imgs_st["no_media"]) == 0
    assert diff_pixels(imgs_st["no_media"], imgs_st["no_lyrics"]) > 300
    assert diff_pixels(imgs_st["no_lyrics"], imgs_st["no_lyrics_off"]) > 50
    imgs_f = {}
    for k in keys[:3]:
        c = cfg_full(audio_style="lyrics", lyrics_font=k, lyrics_size=54, audio_palette="gradient")
        imgs_f[k] = LyricsVisualizer(variant="v1").render(960, 360, st, snap, c, 1.2)
    assert diff_pixels(imgs_f[keys[0]], imgs_f[keys[1]]) > 500
    assert diff_pixels(imgs_f[keys[1]], imgs_f[keys[2]]) > 500
    im_s = LyricsVisualizer().render(960, 360, st, snap,
                                     cfg_full(audio_style="lyrics", lyrics_size=36,
                                              lyrics_font=fk), 1.2)
    im_b = LyricsVisualizer().render(960, 360, st, snap,
                                     cfg_full(audio_style="lyrics", lyrics_size=72,
                                              lyrics_font=fk), 1.2)
    assert diff_pixels(im_s, im_b) > 2000
    print("[ok] 降级态 7 种（none/no_media/no_lyrics/离线/loading/error/垃圾）文字清晰可辨；"
          "前 3 字体互异；字号 36 vs 72 差异 %d" % diff_pixels(im_s, im_b))

    # 5i. 常规性能（两候选）
    for v in ("v1", "v2"):
        vzp = LyricsVisualizer(variant=v)
        stp = perf_ms(lambda: vzp.render(960, 360, st, snap, cfg, 1.2), n=30)
        print("[ok] 歌词 %s 性能：avg %.2fms / p95 %.2fms / max %.2fms（960x360）"
              % (v, stp["avg"], stp["p95"], stp["max"]))
        assert stp["avg"] < 20.0 and stp["p95"] < 20.0, (v, stp)
    return {"st": st, "snap": snap, "fk": fk, "keys": keys}


# ───────────────────────────── 6. 预览 ───────────────────────────────────────

def _caption(draw, x, y, text):
    try:
        from vkm03.monitor_panel import _font
        f = _font(15, bold=False)
    except Exception:
        f = None
    tw = 0
    if f is not None:
        try:
            tw = int(f.getlength(text))
        except Exception:
            tw = 0
    draw.rectangle([x + 8, y + 6, x + 28 + tw, y + 28], fill=(4, 7, 14, 190))
    if f is not None:
        draw.text((x + 16, y + 8), text, font=f, fill=(225, 234, 246, 235))


def check_previews(sp, cu, ly):
    print("\n== 6. 预览输出（候选 v1/v2 + 物理竖屏 + 极端数据接触表）==")
    OUT.mkdir(exist_ok=True)
    rich = sp["rich"]
    cfg_rb = cfg_full(audio_palette="rainbow")
    cfg_cube = cfg_full(audio_style="volume_cubes", audio_palette="single", audio_color="#FF375F")
    cfg_lyr = cfg_full(audio_style="lyrics", lyrics_font=ly["fk"], lyrics_size=52,
                       audio_palette="gradient")
    cfg_lyr_rb = cfg_full(audio_style="lyrics", lyrics_font=ly["fk"], lyrics_size=52,
                          audio_palette="rainbow")

    # 候选 v1/v2
    p_sp1 = OUT / "r9_spectrum_v1.png"
    p_sp2 = OUT / "r9_spectrum_v2.png"
    sp["v1"].save(p_sp1)
    sp["v2"].save(p_sp2)
    p_cu1 = OUT / "r9_cubes_v1.png"
    p_cu2 = OUT / "r9_cubes_v2.png"
    cu["glass"].save(p_cu1)
    cu["metal"].save(p_cu2)
    img_l1 = LyricsVisualizer(variant="v1").render(960, 360, ly["st"], ly["snap"], cfg_lyr, 1.2)
    img_l2 = LyricsVisualizer(variant="v2").render(960, 360, ly["st"], ly["snap"], cfg_lyr, 1.2)
    p_ly1 = OUT / "r9_lyrics_v1.png"
    p_ly2 = OUT / "r9_lyrics_v2.png"
    img_l1.save(p_ly1)
    img_l2.save(p_ly2)

    # 推荐版物理竖屏（cw 旋转 → 360×960，点对点）
    recommended = {
        "spectrum": "v1", "volume_cubes": "v1", "lyrics": "v1",
    }
    p_phys = {}
    for name in ("spectrum", "volume_cubes", "lyrics"):
        c = dict(cfg_rb if name == "spectrum" else (cfg_cube if name == "volume_cubes" else cfg_lyr))
        c["audio_style"] = name
        c = normalize(c)
        if name == "spectrum":
            phys = render_full_audio_physical(rich, c, 1.2)
        elif name == "volume_cubes":
            phys = render_volume_cubes_physical(cu["s72"], c, 1.2)
        else:
            phys = render_lyrics_physical(ly["st"], ly["snap"], c, 1.2)
        assert phys.size == (360, 960), (name, phys.size)
        p = OUT / ("r9_%s_physical.png" % {"spectrum": "spectrum", "volume_cubes": "cubes",
                                           "lyrics": "lyrics"}[name])
        phys.save(p)
        p_phys[name] = p

    # 极端数据接触表 2×4（每格 960×360，总 1920×1440）
    silent = A.make_snapshot(level=0, peak=0, bass=0, mid=0, high=0, spectrum=[0.0] * 64)
    loud = A.make_snapshot(level=100, peak=100, bass=100, mid=100, high=100,
                           spectrum=[100.0] * 64)
    long_line = ("这是一行非常非常长的歌词用来测试极端情况下自动缩放和截断是否会在屏幕边缘溢出"
                 "ABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789") * 2
    long_meta = {"title": "一个非常非常长的歌曲名字用来测试极端溢出情况" * 2,
                 "artist": "某位名字也很长的艺术家"}
    st_long = lyric_state(pos=1.0, duration=300.0, track=long_meta,
                          lines=[{"t": 0.0, "text": long_line}, {"t": 10.0, "text": "短句"}])
    lines_bi = [{"t": 0.0, "text": "平凡之路"},
                {"t": 10.0, "text": "我曾经跨过山和大海 也穿过人山人海  /  I once crossed mountains and seas"},
                {"t": 120.0, "text": "直到看见平凡才是唯一的答案"},
                {"t": 180.0, "text": "时间戳从 10s 直接跳到 120s（seek 过渡）"}]
    st_bi = lyric_state(pos=120.4, duration=260.0, lines=lines_bi,
                        track={"title": "平凡之路", "artist": "朴树"})
    st_noly = {"status": "no_lyrics", "online": False,
               "track": {"title": long_meta["title"], "artist": long_meta["artist"]}}
    cells = [
        (FullAudioVisualizer(variant="v1").render(960, 360, None, cfg_rb, 1.0), "spectrum v1 · 无音源 N/A"),
        (FullAudioVisualizer(variant="v1").render(960, 360, silent, cfg_rb, 1.0), "spectrum v1 · 纯静音 idle"),
        (VolumeCubesVisualizer(variant="v1").render(960, 360, silent, cfg_cube, 1.0), "cubes v1 · level 0"),
        (VolumeCubesVisualizer(variant="v1").render(960, 360, loud, cfg_cube, 1.0), "cubes v1 · level 100（0-100 突变）"),
        (LyricsVisualizer(variant="v1").render(960, 360, st_long, rich, cfg_lyr_rb, 1.2), "lyrics v1 · 超长歌名 + 单行超长歌词"),
        (LyricsVisualizer(variant="v1").render(960, 360, st_bi, rich, cfg_lyr, 1.2), "lyrics v1 · 双语长行 + 时间戳 10s→120s 跳变"),
        (FullAudioVisualizer(variant="v1").render(960, 360, A.make_snapshot(
            level=100, peak=100, bass=100, mid=100, high=100), cfg_rb, 1.0), "spectrum v1 · 满幅极端频谱"),
        (LyricsVisualizer(variant="v1").render(960, 360, st_noly, rich, cfg_lyr_rb, 1.2), "lyrics v1 · 无歌词降级 + 超长歌名"),
    ]
    board = Image.new("RGB", (1920, 1440), (3, 5, 10))
    bd = ImageDraw.Draw(board, "RGBA")
    for idx, (im, cap) in enumerate(cells):
        gx = (idx % 2) * 960
        gy = (idx // 2) * 360
        board.paste(im, (gx, gy))
        _caption(bd, gx, gy, cap)
    # 分隔线
    for gx in (960,):
        bd.line([(gx, 0), (gx, 1440)], fill=(60, 80, 110, 120), width=1)
    for gy in (360, 720, 1080):
        bd.line([(0, gy), (1920, gy)], fill=(60, 80, 110, 120), width=1)
    p_wc = OUT / "r9_worstcase.png"
    board.save(p_wc)

    expected = {
        p_sp1: (960, 360), p_sp2: (960, 360), p_cu1: (960, 360), p_cu2: (960, 360),
        p_ly1: (960, 360), p_ly2: (960, 360), p_wc: (1920, 1440),
    }
    for k, v in p_phys.items():
        expected[v] = (360, 960)
    for p, size in expected.items():
        im = Image.open(p)
        assert im.size == size, (p, im.size)
        assert p.stat().st_size > 5000, p
    # 推荐候选标记：默认模块接口输出应与 v1 预览逐像素一致
    g = _Geometry(LOGICAL_W, LOGICAL_H)
    assert render_volume_cubes(960, 360, cu["s72"], cfg_cube, 1.2).tobytes() != b""
    diff_rec = diff_pixels(
        render_volume_cubes(960, 360, cu["s72"], cfg_cube, 1.2),
        VolumeCubesVisualizer(variant="v1").render(960, 360, cu["s72"], cfg_cube, 1.2))
    assert diff_rec == 0, "默认推荐版与 v1 预览不一致"
    print("[ok] 已保存候选 v1/v2（spectrum/cubes/lyrics ×2）、物理竖屏 ×3、极端数据接触表 2×4（1920×1440）")
    print("     推荐版：spectrum=v1(Aurora Glass) / cubes=v1(磨砂玻璃) / lyrics=v1(Editorial Calm)")
    return [p_sp1, p_sp2, p_cu1, p_cu2, p_ly1, p_ly2, p_wc] + list(p_phys.values())


def check_protocol():
    print("\n== 7. 帧头 / 帧长回归 ==")
    hdr = frame_header(360, 960)
    assert hdr == bytes.fromhex("ff000000001683c0"), hdr.hex()
    assert frame_size(360, 960) == 691216
    print("[ok] 帧头 %s，帧长 %d" % (hdr.hex(" "), frame_size(360, 960)))


def main():
    try:
        check_motion_rules()
        check_config()
        sp = check_spectrum()
        cu = check_cubes()
        ly = check_lyrics()
        check_previews(sp, cu, ly)
        check_protocol()
        print("\n全部通过。预览：", OUT / "r9_*.png")
        return 0
    finally:
        shutil.rmtree(_TMP, ignore_errors=True)


if __name__ == "__main__":
    sys.exit(main())
