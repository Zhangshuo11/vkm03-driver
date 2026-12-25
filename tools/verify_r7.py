#!/usr/bin/env python3
"""R7 全屏拾音灯离线/自动验证（不依赖 GUI，除推帧步骤需设备空闲）。

覆盖：
  1. 配置：CONFIG_VERSION=4（R8 升级）；R5 12 项 / R6 15 项旧配置自动补齐 R7 字段
     （view_mode=split / audio_palette=single / 颜色 / 彩虹流动）；脏值归一化；
     needs_audio 在 full_audio 下即使监控项全隐藏也为 True。
  2. 频谱分析（纯 numpy 输入，不碰声卡）：64 段 spectrum 长度/范围/440Hz 峰值位置；
     静音 vs 440Hz 明显不同。
  3. 三种配色渲染：single / gradient / rainbow 均成功、尺寸 960x360、颜色特征正确
     （单色主色、渐变左主色右辅色、彩虹多色相）；彩虹流动开关生效（开→随时间变化，
     关→不同 t 完全一致）。
  4. 数据驱动：不同 mock 快照 → 差异像素 > 阈值；峰值帽/节拍脉冲存在。
  5. 无音源：snapshot=None / {} / 脏值 → N/A 渲染不崩溃、居中 N/A 文字、无彩色柱；
     直接调用与 render_canvas_for_preview(audio={}) 均走 N/A。
  6. full_audio 不抓屏：把 runner.grab_monitor / build_backdrop / draw_panel /
     MetricsCollector 全部替换为抛异常 → render_canvas_for_preview 仍成功（无抓屏/无面板）。
  7. 预览输出：_verify_out/full_audio_single.png / gradient / rainbow / no_source
     （另存物理 360x960 cw 版本 full_audio_rainbow_physical.png）。
  8. 实机推帧（full_audio，无抓屏桩）：stream() 成功，日志含
     `[stream] 模式=full_audio（不抓屏）`，blur_count=0，帧头 ff 00 00 00 00 16 83 c0，
     帧长 691216，fps ≥ 8，零报错。
  9. 性能：visualizer 单帧渲染耗时统计。
 10. 帧头/帧长回归不变。

用法： python tools/verify_r7.py
"""

from __future__ import annotations

import colorsys
import math
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import numpy as np  # noqa: E402
from PIL import Image  # noqa: E402

from vkm03 import audio as A  # noqa: E402
from vkm03.config import (  # noqa: E402
    CONFIG_VERSION, default_config, has_audio_items, needs_audio, normalize,
)
from vkm03.protocol import frame_header, frame_size  # noqa: E402
import vkm03.runner as R  # noqa: E402
from vkm03.visualizer import (  # noqa: E402
    FullAudioVisualizer, LOGICAL_H, LOGICAL_W, render_full_audio,
    render_full_audio_physical,
)

OUT = ROOT / "_verify_out"


# ───────────────────────────── mock 数据 ─────────────────────────────────────

def rich_spectrum(n: int = 64, gain: float = 1.0) -> np.ndarray:
    """多峰 + 纹理的 64 段频谱（模拟真实音乐频谱形态，0~100）。"""
    x = np.linspace(0.0, 1.0, n)
    env = (88.0 * np.exp(-((x - 0.08) / 0.10) ** 2)
           + 70.0 * np.exp(-((x - 0.24) / 0.07) ** 2)
           + 55.0 * np.exp(-((x - 0.45) / 0.09) ** 2)
           + 62.0 * np.exp(-((x - 0.66) / 0.08) ** 2)
           + 48.0 * np.exp(-((x - 0.84) / 0.07) ** 2))
    env = env * (0.80 + 0.20 * np.sin(x * 61.0 + 1.0)) * gain
    return np.round(np.clip(env, 0.0, 100.0), 1)


def rich_snapshot(gain: float = 1.0) -> dict:
    spec = rich_spectrum(gain=gain)
    return A.make_snapshot(level=76 * gain, peak=88 * gain, bass=90 * gain,
                           mid=64 * gain, high=52 * gain,
                           spectrum=spec.tolist())


def full_cfg(palette: str = "single", **kw) -> dict:
    c = default_config()
    c["view_mode"] = "full_audio"
    c["audio_palette"] = palette
    for k, v in kw.items():
        c[k] = v
    return normalize(c)


def diff_pixels(a: Image.Image, b: Image.Image) -> int:
    pa, pb = a.tobytes(), b.tobytes()
    # 每个像素 3 字节，任一通道不同即算差异像素
    n = 0
    step = 3
    mv_a = memoryview(pa)
    mv_b = memoryview(pb)
    for i in range(0, len(pa), step):
        if mv_a[i:i + 3] != mv_b[i:i + 3]:
            n += 1
    return n


def rgb_to_hsv_arr(img: Image.Image, min_v: float = 0.35, min_s: float = 0.35):
    """返回满足饱和度/亮度阈值的像素的 (hue 0~1, sat, val) 列表。"""
    arr = np.asarray(img.convert("RGB"), dtype=np.float32) / 255.0
    mx = arr.max(axis=2)
    mn = arr.min(axis=2)
    sat = np.where(mx > 1e-6, (mx - mn) / np.maximum(mx, 1e-6), 0.0)
    sel = (mx >= min_v) & (sat >= min_s)
    vals = arr[sel]
    out = []
    for r, g, b in vals[::max(1, len(vals) // 4000)]:
        h, s, v = colorsys.rgb_to_hsv(float(r), float(g), float(b))
        out.append((h, s, v))
    return out


def hue_dist(h1: float, h2: float) -> float:
    d = abs(h1 - h2) % 1.0
    return min(d, 1.0 - d)


# ───────────────────────────── 1. 配置 ───────────────────────────────────────

def check_config():
    print("\n== 1. 配置 / 向后兼容 ==")
    assert CONFIG_VERSION == 14, CONFIG_VERSION  # R30 版本
    c = default_config()
    assert len(c["items"]) == 15, len(c["items"])
    assert c["view_mode"] == "split"
    assert c["audio_palette"] == "single"
    assert c["audio_color"] == "#FF375F" and c["audio_color2"] == "#0A84FF"
    assert c["audio_rainbow_flow"] is True
    assert c["audio_source"] == "loopback" and c["audio_device"] == ""
    assert needs_audio(c) is True and has_audio_items(c) is True
    print("[ok] 默认配置：version=4, view_mode=split, palette=single, 颜色/流动默认值, 15 项保留")

    # R5 旧配置（12 项，无 R6/R7 字段）
    old_r5 = {
        "version": 1, "title": "MY PC", "rotate": "ccw", "fps": 12.0,
        "refresh": 0.5, "left_ratio": 0.6, "monitor": 2,
        "items": [{"id": i, "label": i, "color": "#112233", "visible": True}
                  for i in ("cpu", "mem", "gpu", "net", "net_up", "net_down",
                            "wb_total", "wb_running", "wb_model", "wb_status",
                            "source", "clock")],
    }
    n5 = normalize(old_r5)
    assert n5["version"] == 14 and len(n5["items"]) == 15
    assert n5["view_mode"] == "split" and n5["audio_palette"] == "single"
    assert n5["audio_color"] == "#FF375F" and n5["audio_color2"] == "#0A84FF"
    assert n5["audio_rainbow_flow"] is True
    assert n5["title"] == "MY PC" and n5["rotate"] == "ccw" and n5["left_ratio"] == 0.6
    assert n5["items"][0]["label"] == "cpu" and n5["items"][0]["color"] == "#112233"
    print("[ok] R5 旧配置（12 项）自动补齐 3 个拾音项 + 5 个 R7 字段，旧值保留")

    # R6 旧配置（15 项 + audio_source/audio_device，无 R7 字段）
    r6 = default_config()
    for k in ("view_mode", "audio_palette", "audio_color", "audio_color2",
              "audio_rainbow_flow"):
        r6.pop(k, None)
    r6["audio_source"] = "mic"
    r6["audio_device"] = "CABLE Input"
    r6["items"][0]["label"] = "处理器"
    r6["version"] = 2
    n6 = normalize(r6)
    assert n6["view_mode"] == "split" and n6["audio_palette"] == "single"
    assert n6["audio_source"] == "mic" and n6["audio_device"] == "CABLE Input"
    assert n6["items"][0]["label"] == "处理器" and len(n6["items"]) == 15
    print("[ok] R6 旧配置（15 项）自动补齐 R7 字段；audio_source/audio_device/标题保留")

    # 脏值
    dirty = normalize({
        "view_mode": "fullscreen", "audio_palette": "neon",
        "audio_color": "not-a-color-xyz", "audio_color2": "zzzz",
        "audio_rainbow_flow": 0, "items": "oops",
    })
    assert dirty["view_mode"] == "split"
    assert dirty["audio_palette"] == "single"
    assert dirty["audio_color"] == "#FF375F" and dirty["audio_color2"] == "#0A84FF"
    assert dirty["audio_rainbow_flow"] is False
    assert len(dirty["items"]) == 15
    ok = normalize({"view_mode": "full_audio", "audio_palette": "rainbow",
                    "audio_color": "f0a", "audio_color2": "#00c7be",
                    "audio_rainbow_flow": True})
    assert ok["view_mode"] == "full_audio" and ok["audio_palette"] == "rainbow"
    assert ok["audio_color"] == "#FF00AA" and ok["audio_color2"] == "#00C7BE"
    print("[ok] 脏值归一化 + 合法 R7 值（full_audio/rainbow/#RGB 简写）正确")

    # full_audio 时即使监控项全部隐藏也必须采集音频
    c_all_hidden = default_config()
    for it in c_all_hidden["items"]:
        it["visible"] = False
    assert has_audio_items(c_all_hidden) is False
    assert needs_audio(c_all_hidden) is False
    c_all_hidden["view_mode"] = "full_audio"
    assert needs_audio(c_all_hidden) is True
    print("[ok] needs_audio：split 看可见拾音项；full_audio 恒为 True")


# ───────────────────────────── 2. 频谱分析 ───────────────────────────────────

def check_spectrum_analyzer():
    print("\n== 2. 频谱分析（_Analyzer 纯 numpy 输入）==")
    sr = A.SAMPLE_RATE
    n = A.BLOCK_FRAMES
    tt = np.arange(n, dtype=np.float32) / sr

    an_silent = A._Analyzer(sr)
    snap_s = None
    for _ in range(4):
        snap_s = an_silent.process(np.zeros(n, dtype=np.float32))
    assert "spectrum" in snap_s, snap_s.keys()
    assert len(snap_s["spectrum"]) == A.SPECTRUM_BARS == 64
    assert max(snap_s["spectrum"]) < 1.0, max(snap_s["spectrum"])

    an_tone = A._Analyzer(sr)
    snap_t = None
    for _ in range(12):
        x = (0.4 * np.sin(2 * math.pi * 440.0 * tt)).astype(np.float32)
        snap_t = an_tone.process(x)
    spec = snap_t["spectrum"]
    assert len(spec) == 64 and all(0.0 <= v <= 100.0 for v in spec)
    peak_idx = int(np.argmax(spec))
    # 440Hz 在 35~16000Hz 对数轴上的位置 ≈ 0.41 → 约第 26 段
    assert 15 <= peak_idx <= 38, ("440Hz 峰值段异常", peak_idx, spec)
    assert max(spec) > 45.0, max(spec)
    # 高频段（> 5kHz，后 1/4）应明显低于峰值段
    assert max(spec[48:]) < max(spec) - 10.0, (max(spec[48:]), max(spec))
    assert diff_pixels_spec(spec, snap_s["spectrum"]) is True
    print("[ok] spectrum 64 段；静音 max=%.1f；440Hz 峰值段 idx=%d val=%.1f（中频区），"
          "高频段 max=%.1f；level=%.1f mid=%.1f"
          % (max(snap_s["spectrum"]), peak_idx, max(spec), max(spec[48:]),
             snap_t["level"], snap_t["mid"]))

    # mock 快照无 spectrum → synth_spectrum 产出 64 段且由三频段驱动
    s_mock = A.make_snapshot(level=72, peak=84, bass=86, mid=54, high=33)
    assert "spectrum" not in s_mock
    syn = A.synth_spectrum(s_mock, 64)
    assert len(syn) == 64 and max(syn) > 20.0 and min(syn) >= 0.0
    syn2 = A.synth_spectrum(A.make_snapshot(level=10, bass=5, mid=30, high=20), 64)
    assert syn != syn2
    assert int(np.argmax(syn[:40])) < 28, "低频/中频应有峰"
    print("[ok] synth_spectrum：无 spectrum 的 mock 快照合成 64 段（max=%.1f，随三频段变化）"
          % max(syn))


def diff_pixels_spec(a, b) -> bool:
    return any(abs(x - y) > 1.0 for x, y in zip(a, b))


# ───────────────────────────── 3/4/5. 渲染 ───────────────────────────────────

def check_palettes():
    print("\n== 3. 三种配色渲染 ==")
    OUT.mkdir(exist_ok=True)
    snap = rich_snapshot()
    imgs = {}

    # 3a) single
    cfg = full_cfg("single", audio_color="#FF375F")
    viz = FullAudioVisualizer()
    img_s = viz.render(LOGICAL_W, LOGICAL_H, snap, cfg, 1.2)
    assert img_s.size == (LOGICAL_W, LOGICAL_H) and img_s.mode == "RGB"
    imgs["single"] = img_s
    px = rgb_to_hsv_arr(img_s)
    assert len(px) > 500, len(px)
    h_target = colorsys.rgb_to_hsv(1.0, 55 / 255, 95 / 255)[0]
    near = sum(1 for h, s, v in px if hue_dist(h, h_target) < 0.06)
    assert near >= 0.6 * len(px), (near, len(px))
    # 换主色 → 主色跟随
    cfg_g = full_cfg("single", audio_color="#30D158")
    img_g = viz.render(LOGICAL_W, LOGICAL_H, snap, cfg_g, 1.2)
    hg = colorsys.rgb_to_hsv(48 / 255, 209 / 255, 88 / 255)[0]
    pxg = rgb_to_hsv_arr(img_g)
    assert sum(1 for h, s, v in pxg if hue_dist(h, hg) < 0.06) >= 0.6 * len(pxg)
    print("[ok] 单色：±0.06 色相内像素 %d/%d 匹配 #FF375F；自定义主色 #30D158 生效"
          % (near, len(px)))

    # 3b) gradient
    cfg = full_cfg("gradient", audio_color="#FF375F", audio_color2="#0A84FF")
    viz = FullAudioVisualizer()
    img_gr = viz.render(LOGICAL_W, LOGICAL_H, snap, cfg, 1.2)
    imgs["gradient"] = img_gr
    left = rgb_to_hsv_arr(img_gr.crop((0, 0, 320, LOGICAL_H)))
    right = rgb_to_hsv_arr(img_gr.crop((640, 0, 960, LOGICAL_H)))
    h1 = colorsys.rgb_to_hsv(1.0, 55 / 255, 95 / 255)[0]
    h2 = colorsys.rgb_to_hsv(10 / 255, 132 / 255, 1.0)[0]
    left_ok = sum(1 for h, s, v in left if hue_dist(h, h1) < 0.07) / max(1, len(left))
    right_ok = sum(1 for h, s, v in right if hue_dist(h, h2) < 0.07) / max(1, len(right))
    assert left_ok > 0.5 and right_ok > 0.5, (left_ok, right_ok)
    # 中间过渡色（紫）存在
    mid = rgb_to_hsv_arr(img_gr.crop((420, 0, 540, LOGICAL_H)))
    mid_purple = sum(1 for h, s, v in mid if hue_dist(h, 0.82) < 0.12)
    assert mid_purple > 0.3 * len(mid), mid_purple
    print("[ok] 双色渐变：左区 #FF375F 匹配 %.0f%%、右区 #0A84FF 匹配 %.0f%%，中段过渡色存在"
          % (left_ok * 100, right_ok * 100))

    # 3c) rainbow + flow
    cfg = full_cfg("rainbow", audio_rainbow_flow=True)
    viz = FullAudioVisualizer()
    img_rb = viz.render(LOGICAL_W, LOGICAL_H, snap, cfg, 1.2)
    imgs["rainbow"] = img_rb
    px = rgb_to_hsv_arr(img_rb)
    buckets = {int(h * 12) % 12 for h, s, v in px}
    assert len(buckets) >= 8, buckets
    # 流动开：不同时间渲染不同（色相流动）；关闭：不同时间完全一致
    viz_on = FullAudioVisualizer()
    a_on = viz_on.render(64 * 8, 128, snap, cfg, 0.0)
    viz_on2 = FullAudioVisualizer()
    b_on = viz_on2.render(64 * 8, 128, snap, cfg, 1.5)
    assert diff_pixels(a_on, b_on) > 200, "彩虹流动未生效"
    cfg_off = full_cfg("rainbow", audio_rainbow_flow=False)
    viz_off1 = FullAudioVisualizer()
    a_off = viz_off1.render(64 * 8, 128, snap, cfg_off, 0.0)
    viz_off2 = FullAudioVisualizer()
    b_off = viz_off2.render(64 * 8, 128, snap, cfg_off, 1.5)
    assert diff_pixels(a_off, b_off) == 0, "关闭彩虹流动后仍随时间变化"
    print("[ok] 彩虹：12 个色相桶中命中 %d 个；流动开差异像素 %d，流动关差异 0"
          % (len(buckets), diff_pixels(a_on, b_on)))

    # 3d) 三种配色互不相同
    assert diff_pixels(img_s, img_gr) > 5000
    assert diff_pixels(img_gr, img_rb) > 5000
    assert diff_pixels(img_s, img_rb) > 5000
    return snap, imgs


def check_data_driven(snap):
    print("\n== 4. 数据驱动 / 节拍 / 峰值 ==")
    cfg = full_cfg("rainbow")
    snap_low = rich_snapshot(gain=0.30)
    snap_hi = rich_snapshot(gain=1.0)
    # 不同形态快照：高频有峰 vs 低频有峰
    x = np.linspace(0, 1, 64)
    spec_a = np.clip(95 * np.exp(-((x - 0.10) / 0.08) ** 2), 0, 100)
    spec_b = np.clip(95 * np.exp(-((x - 0.80) / 0.08) ** 2), 0, 100)
    snap_a = A.make_snapshot(level=80, peak=90, bass=95, mid=10, high=10,
                             spectrum=spec_a.tolist())
    snap_b = A.make_snapshot(level=80, peak=90, bass=10, mid=10, high=95,
                             spectrum=spec_b.tolist())

    def render_one(s, t=0.5):
        return FullAudioVisualizer().render(LOGICAL_W, LOGICAL_H, s, cfg, t)

    img_low, img_hi = render_one(snap_low), render_one(snap_hi)
    d1 = diff_pixels(img_low, img_hi)
    assert d1 > 20000, d1
    img_a, img_b = render_one(snap_a), render_one(snap_b)
    d2 = diff_pixels(img_a, img_b)
    assert d2 > 20000, d2
    # 柱高随数据变化：比较高频区 / 低频区的亮像素数
    def bright_cols(img, x0, x1):
        arr = np.asarray(img.crop((x0, 0, x1, 180)), dtype=np.float32)
        return int((arr.max(axis=2) > 90).sum())
    a_left, a_right = bright_cols(img_a, 20, 380), bright_cols(img_a, 580, 940)
    b_left, b_right = bright_cols(img_b, 20, 380), bright_cols(img_b, 580, 940)
    assert a_left > a_right * 3 and b_right > b_left * 3, (
        (a_left, a_right), (b_left, b_right))

    # 节拍脉冲：同一频谱，高 bass 比低 bass 更亮（背景泛光/柱体 boost）
    s_pulse_lo = A.make_snapshot(level=80, peak=80, bass=0, mid=0, high=0,
                                 spectrum=spec_a.tolist())
    s_pulse_hi = A.make_snapshot(level=80, peak=80, bass=100, mid=0, high=0,
                                 spectrum=spec_a.tolist())
    img_plo = render_one(s_pulse_lo)
    img_phi = render_one(s_pulse_hi)
    mean_lo = float(np.asarray(img_plo, dtype=np.float32).mean())
    mean_hi = float(np.asarray(img_phi, dtype=np.float32).mean())
    assert mean_hi > mean_lo * 1.15, (mean_lo, mean_hi)
    print("[ok] 数据驱动：低/高增益差异像素 %d；低频峰 vs 高频峰差异像素 %d"
          "（亮列 l/r: A=%d/%d, B=%d/%d）" % (d1, d2, a_left, a_right, b_left, b_right))
    print("[ok] 节拍脉冲：bass=100 平均亮度 %.2f vs bass=0 %.2f（+%.0f%%）"
          % (mean_hi, mean_lo, (mean_hi / mean_lo - 1) * 100))

    # 峰值保持：高柱之后回落到低值 → 白色峰值帽残留（像素差）
    vz = FullAudioVisualizer()
    cfg2 = full_cfg("single", audio_color="#FF375F")
    vz.render(LOGICAL_W, LOGICAL_H, snap_hi, cfg2, 1.0)
    img_after = vz.render(LOGICAL_W, LOGICAL_H, snap_low, cfg2, 1.05)
    img_fresh = FullAudioVisualizer().render(LOGICAL_W, LOGICAL_H, snap_low, cfg2, 1.05)
    dp = diff_pixels(img_after, img_fresh)
    assert dp > 500, dp
    print("[ok] 峰值保持：高→低回落帧与全新渲染差异像素 %d（峰值帽残留）" % dp)
    return img_low, img_hi


def check_no_source():
    print("\n== 5. 无音源 N/A 渲染 ==")
    cfg = full_cfg("rainbow")
    viz = FullAudioVisualizer()
    imgs = []
    for bad in (None, {}, "garbage", 123, [], {"foo": 1},
                {"level": "x"}, {"level": float("nan")}):
        img = viz.render(LOGICAL_W, LOGICAL_H, bad, cfg, 0.4)
        assert img.size == (LOGICAL_W, LOGICAL_H)
        imgs.append(img)
    na = imgs[0]
    arr = np.asarray(na, dtype=np.float32)
    # 居中区域有明亮白色 N/A 文字
    center = arr[int(LOGICAL_H * 0.25):int(LOGICAL_H * 0.55),
                 int(LOGICAL_W * 0.35):int(LOGICAL_W * 0.65)]
    bright = int((center.min(axis=2) > 200).sum())
    assert bright > 800, bright
    # 无彩色柱：全图高亮高饱和像素极少（暗蓝基线/副标题不算）
    px = rgb_to_hsv_arr(na, min_v=0.50, min_s=0.50)
    assert len(px) < 60, len(px)
    # 所有空/脏输入都退化为 N/A（逐像素与 None 相同）
    for img in imgs[1:]:
        assert diff_pixels(na, img) == 0, "脏输入未退化为 N/A"
    # 走 runner：audio={} → N/A；且不抓屏
    cfg_nsat = dict(cfg, saturation=0.0)
    img_runner = R.render_canvas_for_preview(cfg_nsat, audio={}, t=0.4)
    assert diff_pixels(na, img_runner) == 0, "runner audio={} 未走 N/A"
    # 静音快照（全 0）不是 N/A，而是 idle 暗灯点（与 N/A 不同）
    silent = A.make_snapshot(level=0, peak=0, bass=0, mid=0, high=0,
                             spectrum=[0.0] * 64)
    img_silent = FullAudioVisualizer().render(LOGICAL_W, LOGICAL_H, silent, cfg, 0.4)
    assert diff_pixels(na, img_silent) > 500
    img_silent.save(OUT / "full_audio_silence.png")
    print("[ok] N/A：7 种空/脏输入均不崩溃；居中 N/A 亮像素 %d，饱和像素 %d（无彩柱）；"
          "静音快照渲染为 idle 暗灯点（与 N/A 差异明显）" % (bright, len(px)))
    return na


def check_no_grab(snap):
    print("\n== 6. full_audio 禁止抓屏 / 毛玻璃 / 面板 ==")
    calls = []

    def boom(*a, **k):
        calls.append("called")
        raise AssertionError("full_audio 不应调用抓屏/毛玻璃/面板/系统指标采集")

    saved = (R.grab_monitor, R.build_backdrop, R.draw_panel, R.MetricsCollector)
    R.grab_monitor = boom
    R.build_backdrop = boom
    R.draw_panel = boom
    R.MetricsCollector = boom
    try:
        cfg = full_cfg("rainbow")
        img = R.render_canvas_for_preview(cfg, audio=snap, t=1.2)
        assert img.size == (LOGICAL_W, LOGICAL_H)
        img2 = R.render_canvas_for_preview(cfg, audio={}, t=1.2)
        assert img2.size == (LOGICAL_W, LOGICAL_H)
        # split 路径确实会调用 grab_monitor（对照）
        cfg_split = default_config()
        try:
            R.render_canvas_for_preview(cfg_split, audio=snap, t=1.2)
            raise RuntimeError("对照失败：split 应触发抓屏桩")
        except AssertionError:
            pass
    finally:
        R.grab_monitor, R.build_backdrop, R.draw_panel, R.MetricsCollector = saved
    assert len(calls) == 1, calls  # 只有最后的 split 对照触发 1 次抓屏桩
    print("[ok] 抓屏/毛玻璃/面板/MetricsCollector 全部打桩抛异常时 full_audio 预览仍成功；"
          "仅 split 对照组触发 1 次抓屏桩")


def check_previews(snap, imgs, na):
    print("\n== 7. 预览输出 ==")
    paths = {}
    for name in ("single", "gradient", "rainbow"):
        p = OUT / ("full_audio_%s.png" % name)
        imgs[name].save(p)
        paths[name] = p
    p_na = OUT / "full_audio_no_source.png"
    na.save(p_na)
    paths["no_source"] = p_na

    # 彩虹物理竖屏（cw 旋转后 360x960），预览真机方向
    cfg_rb = full_cfg("rainbow")
    phys = render_full_audio_physical(snap, cfg_rb, 1.2)
    assert phys.size == (360, 960), phys.size
    p_phys = OUT / "full_audio_rainbow_physical.png"
    phys.save(p_phys)
    # 物理图旋转回逻辑应还原（无损）
    back = phys.transpose(Image.Transpose.ROTATE_90)
    assert diff_pixels(back, imgs["rainbow"]) == 0, "rotate cw 可逆性失败"
    # 单色 / 渐变 / N/A 尺寸
    for k, p in paths.items():
        im = Image.open(p)
        assert im.size == (LOGICAL_W, LOGICAL_H), (k, im.size)
    print("[ok] 已保存：%s" % ", ".join(str(p) for p in list(paths.values()) + [p_phys]))


def check_stream_full_audio(snap):
    print("\n== 8. 实机推帧 full_audio（不抓屏桩 + 真实设备）==")
    logs = []
    saved = (R.grab_monitor, R.build_backdrop, R.draw_panel)

    def _forbid(*a, **k):
        raise AssertionError("full_audio 推流调用了抓屏/毛玻璃/面板")

    R.grab_monitor = R.build_backdrop = R.draw_panel = _forbid
    cfg = full_cfg("rainbow", fps=10.0, rotate="cw")
    try:
        res = R.stream(cfg, on_log=logs.append, seconds=4.0)
    finally:
        R.grab_monitor, R.build_backdrop, R.draw_panel = saved
    text = "\n".join(logs)
    assert "[stream] 模式=full_audio（不抓屏）" in text, text
    assert "可见监控项" not in text, text
    assert res["mode"] == "full_audio", res
    assert res["blur_count"] == 0 and res["errors"] == 0, res
    assert res["header"].replace(" ", "") == "ff000000001683c0", res["header"]
    assert res["frames"] >= 20, res["frames"]
    assert res["fps"] >= 8.0, res["fps"]
    assert res["na_frames"] == 0, res["na_frames"]  # 本机有声卡 → 有快照
    print("[ok] 4s 推流：frames=%d fps=%.2f blur=0 errors=0 na_frames=0 header=%s"
          % (res["frames"], res["fps"], res["header"]))
    print("     日志节选：")
    for line in logs:
        if any(k in line for k in ("模式=", "全屏拾音灯：", "拾音灯：", "停止：", "最终状态")):
            print("       " + line)
    return res


def check_perf(snap):
    print("\n== 9. 渲染性能 ==")
    cfg_s = full_cfg("single")
    for tag, c in (("single", cfg_s), ("rainbow", full_cfg("rainbow"))):
        vz = FullAudioVisualizer()
        vz.render(LOGICAL_W, LOGICAL_H, snap, c, 0.0)
        ts = []
        for i in range(30):
            t0 = time.perf_counter()
            vz.render(LOGICAL_W, LOGICAL_H, snap, c, 0.1 * (i + 1))
            ts.append((time.perf_counter() - t0) * 1000)
        ts.sort()
        print("[ok] %s：avg %.2fms / p95 %.2fms / max %.2fms（960x360）"
              % (tag, sum(ts) / len(ts), ts[int(len(ts) * 0.95)], ts[-1]))
        assert ts[int(len(ts) * 0.95)] < 40.0, ts[-1]
    vz = FullAudioVisualizer()
    vz.render(LOGICAL_W, LOGICAL_H, None, cfg_s, 0.0)
    ts = []
    for i in range(20):
        t0 = time.perf_counter()
        vz.render(LOGICAL_W, LOGICAL_H, None, cfg_s, 0.1 * (i + 1))
        ts.append((time.perf_counter() - t0) * 1000)
    print("[ok] N/A：avg %.2fms / max %.2fms" % (sum(ts) / len(ts), max(ts)))


def check_protocol():
    print("\n== 10. 帧头/帧长回归 ==")
    hdr = frame_header(360, 960)
    assert hdr == bytes.fromhex("ff000000001683c0"), hdr.hex()
    assert frame_size(360, 960) == 691216
    print("[ok] 帧头 %s，帧长 %d" % (hdr.hex(" "), frame_size(360, 960)))


def main():
    OUT.mkdir(exist_ok=True)
    check_config()
    check_spectrum_analyzer()
    snap, imgs = check_palettes()
    check_data_driven(snap)
    na = check_no_source()
    check_no_grab(snap)
    check_previews(snap, imgs, na)
    check_perf(snap)
    if "--no-stream" not in sys.argv:
        check_stream_full_audio(snap)
    check_protocol()
    print("\n全部通过。预览：", OUT / "full_audio_*.png")
    return 0


if __name__ == "__main__":
    sys.exit(main())
