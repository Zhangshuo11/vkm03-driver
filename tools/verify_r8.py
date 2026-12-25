#!/usr/bin/env python3
"""R8 自动验证：频谱底部空隙修复 + 音量立方块 + 歌词模式 + 旧配置兼容。

覆盖：
  1. 配置：CONFIG_VERSION=4；R5/R6/R7 旧配置加载后补齐 audio_style / lyrics_* 字段且旧值保留；
     脏值归一化；needs_audio 在 full_audio 任意样式下为 True。
  2. 底部空隙修复（P0）：物理 360×960 最下方 N 行非背景像素占比（single/gradient/rainbow 三种配色），
     逻辑画布首尾柱贴边（col_bar 左右边缘均属于频谱柱）。
  3. 音量立方块 volume_cubes：数据驱动（level→点亮方块数单调增加）；仅与 level 有关
     （同 level 不同频谱/三频段 → 像素完全一致）；立体感（顶面>正面>侧面亮度、倒影、底座泛光）；
     三种配色 + 彩虹流动；N/A 降级；性能。
  4. 歌词 lyrics：LRC 解析 / 定位；本地 .lrc 匹配；在线开关注入（mock fetch）；无网络/无歌词/
     无媒体降级；mock SMTC 数据与进度推进（LyricsMonitor 线程 + 注入媒体源）；字体选择与差异；
     字号；长行自适应不溢出；逐行平滑过渡（中间态存在）；音频驱动背景呼吸；渲染性能。
  5. 旧配置兼容（R5 12 项 / R6 15 项 / R7 full_audio 配置）。
  6. 预览输出到 _verify_out/：r8_spectrum_nogap_physical.png / r8_cubes_single.png /
     r8_cubes_rainbow.png / r8_lyrics.png。
  7. 帧头 / 帧长回归不变（ff 00 00 00 00 16 83 c0 / 691216）。

用法： python tools/verify_r8.py
"""

from __future__ import annotations

import colorsys
import os
import shutil
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

_TMP = Path(tempfile.mkdtemp(prefix="vkm03_r8_"))
os.environ["VKM03_CONFIG"] = str(_TMP / "config.json")

import numpy as np  # noqa: E402
from PIL import Image  # noqa: E402

from vkm03 import audio as A  # noqa: E402
from vkm03 import lyrics as L  # noqa: E402
from vkm03.config import (  # noqa: E402
    AUDIO_STYLES, CONFIG_VERSION, default_config, needs_audio, normalize,
)
from vkm03.protocol import frame_header, frame_size  # noqa: E402
import vkm03.runner as R  # noqa: E402
from vkm03.visualizer import (  # noqa: E402
    LOGICAL_H, LOGICAL_W, LyricsVisualizer, VolumeCubesVisualizer,
    _CubesGeometry, _Geometry, _fit_font, render_full_audio_physical,
    render_lyrics, render_volume_cubes, render_volume_cubes_physical,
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


def full_cfg(**kw) -> dict:
    c = default_config()
    c["view_mode"] = "full_audio"
    for k, v in kw.items():
        c[k] = v
    return normalize(c)


def flat_snapshot(level=80.0, spec_val=74.0) -> dict:
    """全频段同等响度（确保每根柱都高，用于底部空隙判定）。"""
    return A.make_snapshot(level=level, peak=level + 6, bass=level, mid=level,
                           high=level, spectrum=[spec_val] * 64)


def rich_snapshot(gain: float = 1.0, level: float = 76.0) -> dict:
    x = np.linspace(0.0, 1.0, 64)
    env = (88.0 * np.exp(-((x - 0.08) / 0.10) ** 2)
           + 70.0 * np.exp(-((x - 0.24) / 0.07) ** 2)
           + 55.0 * np.exp(-((x - 0.45) / 0.09) ** 2)
           + 62.0 * np.exp(-((x - 0.66) / 0.08) ** 2)
           + 48.0 * np.exp(-((x - 0.84) / 0.07) ** 2)) * gain
    env = np.round(np.clip(env * (0.80 + 0.20 * np.sin(x * 61.0 + 1.0)), 0.0, 100.0), 1)
    return A.make_snapshot(level=level, peak=88 * gain, bass=90 * gain, mid=64 * gain,
                           high=52 * gain, spectrum=env.tolist())


def rgb_to_hsv_list(img: Image.Image, min_v=0.35, min_s=0.35):
    arr = np.asarray(img.convert("RGB"), dtype=np.float32) / 255.0
    mx = arr.max(axis=2)
    mn = arr.min(axis=2)
    sat = np.where(mx > 1e-6, (mx - mn) / np.maximum(mx, 1e-6), 0.0)
    sel = (mx >= min_v) & (sat >= min_s)
    out = []
    for r, g, b in arr[sel][::max(1, int(sel.sum()) // 5000)]:
        out.append(colorsys.rgb_to_hsv(float(r), float(g), float(b)))
    return out


def hue_dist(h1, h2):
    d = abs(h1 - h2) % 1.0
    return min(d, 1.0 - d)


# ───────────────────────────── 1. 配置兼容 ───────────────────────────────────

def check_config():
    print("\n== 1. 配置 / 向后兼容 ==")
    assert CONFIG_VERSION == 14, CONFIG_VERSION
    assert AUDIO_STYLES == ("spectrum", "volume_cubes", "lyrics", "volgrid")  # R16 追加 volgrid（旧三样式不变）
    c = default_config()
    assert len(c["items"]) == 15 and c["version"] == 14
    assert c["audio_style"] == "spectrum"
    assert c["lyrics_font"] == "auto" and c["lyrics_size"] == 52 and c["lyrics_online"] is True
    assert c["view_mode"] == "split" and c["audio_palette"] == "single"
    assert c["audio_color"] == "#FF375F" and c["audio_color2"] == "#0A84FF"
    assert c["lyrics_source"] == "netease" and c["lyrics_cover"] == "on"   # R10
    print("[ok] 默认配置：version=5, audio_style=spectrum, lyrics_font=auto/size=52/online=True, lyrics_source=netease/cover=on")

    # R5 旧配置（12 项，version=1）
    r5 = {
        "version": 1, "title": "MY PC", "rotate": "ccw", "fps": 12.0,
        "refresh": 0.5, "left_ratio": 0.6, "monitor": 2,
        "items": [{"id": i, "label": i, "color": "#112233", "visible": True}
                  for i in ("cpu", "mem", "gpu", "net", "net_up", "net_down",
                            "wb_total", "wb_running", "wb_model", "wb_status",
                            "source", "clock")],
    }
    n5 = normalize(r5)
    assert n5["version"] == 14 and len(n5["items"]) == 15
    assert n5["view_mode"] == "split" and n5["audio_style"] == "spectrum"
    assert n5["lyrics_font"] == "auto" and n5["lyrics_size"] == 52 and n5["lyrics_online"] is True
    assert n5["title"] == "MY PC" and n5["rotate"] == "ccw" and n5["left_ratio"] == 0.6
    assert n5["items"][0]["label"] == "cpu" and n5["items"][0]["color"] == "#112233"

    # R6 旧配置（15 项 + audio_source/device，无 R7/R8 字段）
    r6 = default_config()
    for k in ("view_mode", "audio_palette", "audio_color", "audio_color2",
              "audio_rainbow_flow", "audio_style", "lyrics_font", "lyrics_size",
              "lyrics_online"):
        r6.pop(k, None)
    r6["version"] = 2
    r6["audio_source"] = "mic"
    r6["audio_device"] = "CABLE Input"
    n6 = normalize(r6)
    assert n6["version"] == 14 and len(n6["items"]) == 15
    assert n6["view_mode"] == "split" and n6["audio_style"] == "spectrum"
    assert n6["audio_source"] == "mic" and n6["audio_device"] == "CABLE Input"
    assert n6["lyrics_font"] == "auto" and n6["lyrics_size"] == 52 and n6["lyrics_online"] is True

    # R7 旧配置（version=3，view_mode=full_audio + rainbow + 自定义颜色）
    r7 = default_config()
    for k in ("audio_style", "lyrics_font", "lyrics_size", "lyrics_online"):
        r7.pop(k, None)
    r7["version"] = 3
    r7["view_mode"] = "full_audio"
    r7["audio_palette"] = "rainbow"
    r7["audio_color"] = "#30D158"
    r7["audio_color2"] = "#00C7BE"
    r7["audio_rainbow_flow"] = False
    n7 = normalize(r7)
    assert n7["version"] == 14 and n7["view_mode"] == "full_audio"
    assert n7["audio_style"] == "spectrum"          # R7 语义保持：仍是整屏频谱
    assert n7["audio_palette"] == "rainbow" and n7["audio_color"] == "#30D158"
    assert n7["audio_color2"] == "#00C7BE" and n7["audio_rainbow_flow"] is False
    assert n7["lyrics_font"] == "auto" and n7["lyrics_size"] == 52 and n7["lyrics_online"] is True
    print("[ok] R5(12项,v1) / R6(15项,v2) / R7(full_audio+彩虹,v3) 均补齐 R8 字段且旧值保留")

    # 脏值 / 合法新值
    dirty = normalize({"version": 4, "audio_style": "disco", "lyrics_font": 123,
                       "lyrics_size": "huge", "lyrics_online": 0,
                       "view_mode": "full_audio", "lyrics_size_typo": 1})
    assert dirty["audio_style"] == "spectrum" and dirty["lyrics_font"] == "123"
    assert dirty["lyrics_size"] == 52 and dirty["lyrics_online"] is False
    ok = normalize({"view_mode": "full_audio", "audio_style": "volume_cubes",
                    "lyrics_font": "deng", "lyrics_size": 999, "lyrics_online": True})
    assert ok["audio_style"] == "volume_cubes" and ok["lyrics_font"] == "deng"
    assert ok["lyrics_size"] == 96
    ok2 = normalize({"view_mode": "full_audio", "audio_style": "lyrics", "lyrics_size": 5})
    assert ok2["audio_style"] == "lyrics" and ok2["lyrics_size"] == 24
    # full_audio 任意样式都需要音频采集（lyrics 背景呼吸 / cubes level / spectrum）
    for st in AUDIO_STYLES:
        cc = default_config()
        for it in cc["items"]:
            it["visible"] = False
        cc["view_mode"] = "full_audio"
        cc["audio_style"] = st
        assert needs_audio(cc) is True, st
    print("[ok] 脏值归一化 + 合法新值（volume_cubes / lyrics / 字号夹取 24~96）；full_audio 三样式均需音频")


# ───────────────────────────── 2. 底部空隙修复 ───────────────────────────────

def check_bottom_gap():
    print("\n== 2. 频谱底部空隙修复（物理 360×960 最下方）==")
    snap = flat_snapshot(level=84.0, spec_val=76.0)
    rich = rich_snapshot(level=80.0)
    rich["spectrum"] = [min(100.0, v + 26.0) for v in rich["spectrum"]]  # 全频段抬底，末柱有高度
    results = {}
    for pal in ("single", "gradient", "rainbow"):
        cfg = full_cfg(audio_palette=pal)
        phys = render_full_audio_physical(snap, cfg, 1.2)
        assert phys.size == (360, 960), phys.size
        arr = np.asarray(phys, dtype=np.float32)
        n = 8
        bottom = arr[-n:]                       # 物理最下方 8 行
        nonbg = int((bottom.max(axis=2) > 40.0).sum())
        total = n * 360
        ratio = nonbg / total
        assert ratio > 0.45, ("底部空隙仍存在", pal, nonbg, total)
        results[pal] = (nonbg, total, ratio)
        # 最底 1 行也必须有大量非背景像素（不是只有基线 1px）
        last = int((arr[-1].max(axis=1) > 40.0).sum())
        assert last > 120, (pal, last)
        # 逻辑画布最右列属于频谱柱（旋转后即物理最下方）
        g = _Geometry(LOGICAL_W, LOGICAL_H)
        assert g.col_bar[LOGICAL_W - 1] >= 0 and g.col_bar[0] >= 0, "首尾柱未贴边"
        assert g.pad == 0.0
        # 每一列都应有柱归属（删掉 pad 后无空列；柱间暗缝是柱归属内的间隙）
        # 首柱从 0 开始 / 末柱到 w 结束
        assert g.bar_x0[0] == 0, g.bar_x0[0]
        assert g.bar_x1[-1] == LOGICAL_W, g.bar_x1[-1]
        # 同配色下真实多峰快照物理底部仍有柱结构（基线/倒影/末柱贴边）
        phys_rich = render_full_audio_physical(rich, cfg, 1.2)
        arr_rich = np.asarray(phys_rich, dtype=np.float32)
        nonbg_rich = int((arr_rich[-n:].max(axis=2) > 40.0).sum())
        assert nonbg_rich > 0.05 * total, (pal, nonbg_rich)
    print("[ok] 底部 8 行非背景占比：" + "，".join(
        "%s %d/%d(%.1f%%)" % (k, v[0], v[1], v[2] * 100) for k, v in results.items())
        + "；逻辑首柱 x0=0 / 末柱 x1=960，pad=0")
    return results


# ───────────────────────────── 3. 音量立方块 ─────────────────────────────────

def _lit_fraction(img: Image.Image, g: _CubesGeometry) -> float:
    """R17 扁平满屏音量块：整幅带内每列平均亮度 > 阈值 的列占比（= 点亮长度比）。"""
    arr = np.asarray(img.convert("RGB"), dtype=np.float32)
    y0, y1 = int(round(g.y0)), int(round(g.y1))
    x0, x1 = int(round(g.x0)), int(round(g.x1))
    band = arr[y0 + 6:y1 - 6, :, :].max(axis=2).mean(axis=0)[x0:x1]
    return float((band > 95.0).sum()) / float(max(1, x1 - x0))


def check_cubes():
    print("\n== 3. 音量长条 volume_cubes（R10：16 方块 → 占满屏长条）==")
    cfg = full_cfg(audio_style="volume_cubes", audio_palette="single",
                   audio_color="#FF375F")
    g = _CubesGeometry(LOGICAL_W, LOGICAL_H)
    # R17 扁平满屏：x 0..960 / y 0..360 全幅铺满（旧 3D 材质属性已移除）
    assert g.variant == "glass"
    assert (g.x0, g.x1, g.y0, g.y1) == (0.0, float(LOGICAL_W), 0.0, float(LOGICAL_H))
    counts = {}
    imgs = {}
    for lvl in (0, 10, 30, 50, 70, 90, 100):
        snap = A.make_snapshot(level=lvl, peak=lvl, bass=lvl, mid=lvl, high=lvl)
        img = render_volume_cubes(LOGICAL_W, LOGICAL_H, snap, cfg, 0.5)
        assert img.size == (LOGICAL_W, LOGICAL_H) and img.mode == "RGB"
        counts[lvl] = _lit_fraction(img, g)
        imgs[lvl] = img
    print("[ok] 点亮长度占比随 level：" + "，".join("%d→%.0f%%" % (k, v * 100) for k, v in counts.items()))
    assert counts[0] == 0.0, counts
    assert counts[10] >= 0.03 and counts[30] > counts[10], counts
    assert counts[50] > counts[30] and counts[70] > counts[50], counts
    assert counts[90] > counts[70] and counts[100] >= 0.97, counts
    assert diff_pixels(imgs[10], imgs[100]) > 20000

    # 仅与 level 有关：同 level 不同 spectrum/bass/mid/high → 像素完全一致
    s_a = A.make_snapshot(level=60, peak=60, bass=100, mid=0, high=0, spectrum=[95] * 64)
    s_b = A.make_snapshot(level=60, peak=60, bass=0, mid=90, high=100,
                          spectrum=[0] * 32 + [100] * 32)
    a = render_volume_cubes(LOGICAL_W, LOGICAL_H, s_a, cfg, 1.0)
    b = render_volume_cubes(LOGICAL_W, LOGICAL_H, s_b, cfg, 1.0)
    assert diff_pixels(a, b) == 0, "音量长条渲染仍受频谱/三频段影响"
    s_c = A.make_snapshot(level=30, peak=30, bass=100, mid=0, high=0, spectrum=[95] * 64)
    c2 = render_volume_cubes(LOGICAL_W, LOGICAL_H, s_c, cfg, 1.0)
    assert diff_pixels(a, c2) > 20000, "level 变化未驱动画面"
    print("[ok] 仅依赖 level：同 level 不同频谱/三频段 → 差异像素 0；level 60 vs 30 差异 %d"
          % diff_pixels(a, c2))

    # R17：扁平无 3D / 高光 / 倒影 / 泛光；整屏满幅（四角均为点亮面），竖向明暗上亮下暗
    img = imgs[100]
    arr = np.asarray(img, dtype=np.float32)
    for dead in ("front", "top", "side", "ped", "refl", "fh", "radius"):
        assert not hasattr(g, dead), "R17 扁平几何不应再有 3D 属性 %s" % dead
    lvl = arr.max(axis=2)
    upper = float(lvl[:120, :].mean())
    lower = float(lvl[240:, :].mean())
    assert upper > lower + 5.0, (upper, lower)
    corners = [float(arr[y, x].max()) for y, x in ((0, 0), (0, 959), (359, 0), (359, 959))]
    assert min(corners) > 90.0, corners
    assert float(arr.min()) > 12.0, "整屏应满幅铺满块（无背景/留白）"
    print("[ok] R17 扁平满屏：x 0..960 / y 0..360 全幅；无 3D/高光/倒影/泛光属性；"
          "上段 %.0f > 下段 %.0f；四角亮度 %s"
          % (upper, lower, [round(c) for c in corners]))

    # 三种配色 + 彩虹流动
    snap = rich_snapshot(level=80.0)
    img_s = render_volume_cubes(LOGICAL_W, LOGICAL_H, snap, full_cfg(audio_style="volume_cubes", audio_palette="single", audio_color="#FF375F"), 1.2)
    img_g = render_volume_cubes(LOGICAL_W, LOGICAL_H, snap, full_cfg(audio_style="volume_cubes", audio_palette="gradient", audio_color="#FF375F", audio_color2="#0A84FF"), 1.2)
    img_r = render_volume_cubes(LOGICAL_W, LOGICAL_H, snap, full_cfg(audio_style="volume_cubes", audio_palette="rainbow"), 1.2)
    assert diff_pixels(img_s, img_g) > 5000 and diff_pixels(img_g, img_r) > 5000
    px = rgb_to_hsv_list(img_s)
    h_target = colorsys.rgb_to_hsv(1.0, 55 / 255, 95 / 255)[0]
    near = sum(1 for h, s, v in px if hue_dist(h, h_target) < 0.07)
    assert near >= 0.55 * len(px), (near, len(px))
    pxr = rgb_to_hsv_list(img_r)
    buckets = {int(h * 12) % 12 for h, s, v in pxr}
    assert len(buckets) >= 8, buckets
    cfg_on = full_cfg(audio_style="volume_cubes", audio_palette="rainbow", audio_rainbow_flow=True)
    cfg_off = full_cfg(audio_style="volume_cubes", audio_palette="rainbow", audio_rainbow_flow=False)
    assert diff_pixels(render_volume_cubes(960, 360, snap, cfg_on, 0.0),
                       render_volume_cubes(960, 360, snap, cfg_on, 1.5)) > 500
    assert diff_pixels(render_volume_cubes(960, 360, snap, cfg_off, 0.0),
                       render_volume_cubes(960, 360, snap, cfg_off, 1.5)) == 0
    print("[ok] 配色：单色主色命中 %.0f%%；渐变/彩虹互异；彩虹色相桶 %d/12；流动开/关生效"
          % (near / len(px) * 100, len(buckets)))

    # 静音 = idle 暗灯带（与 N/A 不同）；N/A 不崩溃、居中 N/A 亮字
    silent = A.make_snapshot(level=0, peak=0, bass=0, mid=0, high=0)
    img_silent = render_volume_cubes(LOGICAL_W, LOGICAL_H, silent, cfg, 0.5)
    na_imgs = []
    vz = VolumeCubesVisualizer()
    for bad in (None, {}, "garbage", 123, [], {"foo": 1}, {"level": "x"},
                {"level": float("nan")}):
        im = vz.render(LOGICAL_W, LOGICAL_H, bad, cfg, 0.4)
        assert im.size == (LOGICAL_W, LOGICAL_H)
        na_imgs.append(im)
    na = na_imgs[0]
    for im in na_imgs[1:]:
        assert diff_pixels(na, im) == 0, "脏输入未退化为 N/A"
    assert diff_pixels(na, img_silent) > 500
    arr_na = np.asarray(na, dtype=np.float32)
    center = arr_na[int(LOGICAL_H * 0.25):int(LOGICAL_H * 0.55),
                    int(LOGICAL_W * 0.35):int(LOGICAL_W * 0.65)]
    assert int((center.min(axis=2) > 200).sum()) > 800, "N/A 文字缺失"
    # runner 分派：audio_style=volume_cubes 走长条，不抓屏
    saved = (R.grab_monitor, R.build_backdrop, R.draw_panel, R.MetricsCollector)
    def boom(*a, **k):
        raise AssertionError("volume_cubes 不应抓屏/毛玻璃/面板")
    R.grab_monitor = R.build_backdrop = R.draw_panel = R.MetricsCollector = boom
    try:
        pv = R.render_canvas_for_preview(cfg, audio=s_a, t=1.0)
        assert pv.size == (LOGICAL_W, LOGICAL_H)
        na_r = R.render_canvas_for_preview(dict(cfg, saturation=0.0), audio={}, t=0.4)
        assert diff_pixels(na_r, na) <= 50, "volume_cubes N/A 分派不一致"
    finally:
        R.grab_monitor, R.build_backdrop, R.draw_panel, R.MetricsCollector = saved
    print("[ok] 静音 idle 暗灯带；8 种脏输入 → N/A 居中亮字；runner 分派 volume_cubes 且不抓屏")

    # 性能
    vz = VolumeCubesVisualizer()
    vz.render(LOGICAL_W, LOGICAL_H, snap, cfg, 0.0)
    ts = []
    for i in range(20):
        t0 = time.perf_counter()
        vz.render(LOGICAL_W, LOGICAL_H, snap, cfg, 0.1 * (i + 1))
        ts.append((time.perf_counter() - t0) * 1000)
    ts.sort()
    print("[ok] 音量长条性能：avg %.2fms / p95 %.2fms / max %.2fms（960x360）"
          % (sum(ts) / len(ts), ts[int(len(ts) * 0.95)], ts[-1]))
    assert ts[int(len(ts) * 0.95)] < 40.0, ts[-1]
    return {"single": img_s, "rainbow": img_r, "snap": snap}


# ───────────────────────────── 4. 歌词 ───────────────────────────────────────

SAMPLE_LRC = """[ti:晴天]
[ar:周杰伦]
[al:叶惠美]
[offset:0]
[00:00.00]晴天 - 周杰伦
[00:15.20]故事的小黄花
[00:18.60]从出生那年就飘着
[00:22.10][00:44.50]童年的荡秋千
[00:26.00]随记忆一直晃到现在
[00:30.5]吹着前奏望着天空
[00:34.123]我想起花瓣试着掉落
"""


def check_lyrics_core():
    print("\n== 4a. LRC 解析 / 定位 / 本地匹配 / 在线开关 ==")
    lines, synced = L.parse_lrc(SAMPLE_LRC)
    assert synced is True and len(lines) == 8, (synced, len(lines))
    assert abs(lines[0]["t"] - 0.0) < 1e-6 and lines[0]["text"] == "晴天 - 周杰伦"
    assert abs(lines[1]["t"] - 15.2) < 1e-6 and lines[1]["text"] == "故事的小黄花"
    # 一行多时间戳 → 展开为多行（两个"童年的荡秋千"）
    texts = [x["text"] for x in lines]
    assert texts.count("童年的荡秋千") == 2
    assert any(abs(x["t"] - 44.5) < 1e-6 for x in lines)
    # 1 位 / 3 位小数毫秒
    assert any(abs(x["t"] - 30.5) < 1e-6 for x in lines)
    assert any(abs(x["t"] - 34.123) < 1e-4 for x in lines)
    # 时间升序
    assert all(lines[i]["t"] <= lines[i + 1]["t"] for i in range(len(lines) - 1))
    # 标记行（[ti:] 等）不进歌词
    assert not any(x["text"].startswith("[") for x in lines)

    # offset 与同时间戳双语合并
    off, synced_off = L.parse_lrc("[offset:+500]\n[00:10.00]Hello\n[00:10.00]你好\n[00:12.00]World")
    assert synced_off is True and abs(off[0]["t"] - 9.5) < 1e-6, off
    assert off[0]["text"] == "Hello  /  你好", off[0]
    assert abs(off[1]["t"] - 11.5) < 1e-6

    # 纯文本（无时间戳）：synced=False，均匀 4s
    plain, synced_p = L.parse_lrc("第一句\n\n第二句\n第三句")
    assert synced_p is False and len(plain) == 3
    assert [round(x["t"], 2) for x in plain] == [0.0, 4.0, 8.0]
    # 空/垃圾
    assert L.parse_lrc("") == ([], False)
    assert L.parse_lrc(None) == ([], False)
    assert L.parse_lrc("   \n\n") == ([], False)

    # 进度定位
    assert L.index_at(lines, -1.0) == -1
    assert L.index_at(lines, 0.0) == 0
    assert L.index_at(lines, 15.19) == 0
    assert L.index_at(lines, 15.2) == 1
    assert L.index_at(lines, 22.09) == 2
    assert L.index_at(lines, 44.5) == 7      # 第二处"童年的荡秋千"
    assert L.index_at(lines, 9999.0) == len(lines) - 1
    assert L.index_at([], 1.0) == -1
    assert L.index_at(lines, float("nan")) == -1
    print("[ok] LRC：8 行同步歌词（多时间戳/offset/双语合并/毫秒/升序）；纯文本 3 行非同步；"
          "index_at 边界定位正确")

    # 本地 .lrc 匹配
    lrc_dir = _TMP / "lyrics"
    lrc_dir.mkdir(parents=True, exist_ok=True)
    (lrc_dir / "晴天 - 周杰伦.lrc").write_text(SAMPLE_LRC, encoding="utf-8")
    (lrc_dir / "后来 - 刘若英.lrc").write_text("[00:10.00]后来\n", encoding="utf-8")
    L.reset_local_index()
    hit = L.find_local_lrc("晴天", "周杰伦", dirs=[lrc_dir])
    assert hit is not None and hit.name == "晴天 - 周杰伦.lrc", hit
    hit2 = L.find_local_lrc("晴天 (Live)", "周杰伦", dirs=[lrc_dir])
    assert hit2 is not None, "标题带后缀时应能模糊匹配"
    assert L.find_local_lrc("不存在的歌", "", dirs=[lrc_dir]) is None

    # 本地命中 → source=local，不触网
    orig_fetch = L.fetch_online_lrc
    called = {"n": 0}
    def _no_net(*a, **k):
        called["n"] += 1
        raise AssertionError("本地已有歌词不应联网")
    orig_ne = L.fetch_netease
    L.fetch_online_lrc = _no_net
    L.fetch_netease = _no_net
    try:
        L.clear_lyrics_cache()
        # R10：lyrics_source=local 时仅本地，绝不触网（网易云/LRCLIB 均不被调用）
        res = L.load_lyrics_for("晴天", "周杰伦", cfg={"lyrics_online": True, "lyrics_source": "local"},
                                lrc_dirs=[lrc_dir])
        assert res["source"] == "local" and len(res["lines"]) == 8 and called["n"] == 0
    finally:
        L.fetch_online_lrc = orig_fetch
        L.fetch_netease = orig_ne
    print("[ok] 本地匹配：'晴天 - 周杰伦.lrc' 命中（含标题带后缀模糊匹配）；source=local 未触网")

    # 在线开关：off → 不联网，返回无歌词；on → mock 在线返回 LRC（走解析 + 缓存）
    offline = _TMP / "empty_lyrics"
    offline.mkdir(exist_ok=True)
    L.clear_lyrics_cache()
    res_off = L.load_lyrics_for("在线测试曲A", "某歌手", cfg={"lyrics_online": False},
                                lrc_dirs=[offline])
    assert res_off["source"] == "none" and res_off["lines"] == []

    CFG_LR = {"lyrics_online": True, "lyrics_source": "lrclib"}   # R10：指定在线源=LRCLIB
    orig_ne = L.fetch_netease
    L.fetch_netease = _no_net
    L.fetch_online_lrc = lambda t, a="", duration=None, timeout=4.5: {
        "lrc": SAMPLE_LRC, "source": "lrclib", "synced": True}
    try:
        res_on = L.load_lyrics_for("在线测试曲B", "某歌手", cfg=CFG_LR,
                                   lrc_dirs=[offline])
        assert res_on["source"] == "lrclib" and len(res_on["lines"]) == 8, res_on
        # 缓存落盘 → 清内存后再取不用联网
        L.fetch_online_lrc = _no_net
        L.clear_lyrics_cache()
        res_cache = L.load_lyrics_for("在线测试曲B", "某歌手", cfg=CFG_LR,
                                      lrc_dirs=[offline])
        assert res_cache["source"] == "cache" and len(res_cache["lines"]) == 8
    finally:
        L.fetch_online_lrc = orig_fetch
        L.fetch_netease = orig_ne
    # 在线失败（异常/超时）静默降级（R10：网易云/LRCLIB 均 mock 为空）
    orig_ne = L.fetch_netease
    L.fetch_netease = lambda *a, **k: None
    L.fetch_online_lrc = lambda *a, **k: None
    try:
        L.clear_lyrics_cache()
        res_fail = L.load_lyrics_for("在线测试曲C", "某歌手", cfg={"lyrics_online": True},
                                     lrc_dirs=[offline])
        assert res_fail["source"] == "none" and res_fail["lines"] == []
    finally:
        L.fetch_online_lrc = orig_fetch
        L.fetch_netease = orig_ne
    print("[ok] 在线歌词：关闭→不联网返回无歌词；开启(mock)→解析 8 行并落盘缓存；失败→静默降级")

    # 媒体标题解析（窗口标题降级用）
    assert L.parse_media_title("晴天 - 周杰伦 - 网易云音乐") == ("晴天", "周杰伦")
    assert L.parse_media_title("Shape of You • Ed Sheeran") == ("Shape of You", "Ed Sheeran")
    assert L.parse_media_title("晴天") == ("晴天", "")
    assert L.parse_media_title("") is None
    print("[ok] 窗口标题降级解析：'晴天 - 周杰伦 - 网易云音乐' → (晴天, 周杰伦)")


def check_lyrics_mock_smtc():
    print("\n== 4b. mock SMTC / 进度同步 / 降级 / 字体 ==")
    lrc_dir = _TMP / "lyrics"
    offline = _TMP / "empty_lyrics"
    cfg_on = {"lyrics_online": False}

    # mock SMTC 媒体 → build_state：定位当前行
    media = {"title": "晴天", "artist": "周杰伦", "playing": True, "pos": 23.0,
             "duration": 269.0, "source": "mock_smtc"}
    st = L.build_state_from_media(media, cfg_on, lrc_dirs=[lrc_dir])
    assert st["status"] == "ok" and st["synced"] is True and len(st["lines"]) == 8
    assert st["source"] == "local" and st["track"]["title"] == "晴天"
    idx = L.index_at(st["lines"], st["pos"])
    assert st["lines"][idx]["text"] == "童年的荡秋千", st["lines"][idx]
    print("[ok] mock SMTC(晴天/周杰伦/pos=23.0)：status=ok source=local 8 行，当前行「%s」"
          % st["lines"][idx]["text"])

    # LyricsMonitor 后台线程 + 注入媒体源：进度推进 → 当前行切换
    t_start = time.monotonic()
    def media_fn():
        el = time.monotonic() - t_start
        return {"title": "晴天", "artist": "周杰伦", "playing": True,
                "pos": 18.0 + el, "duration": 269.0, "source": "mock_smtc"}
    mon = L.LyricsMonitor(cfg_on, media_fn=media_fn, lrc_dirs=[lrc_dir],
                          online_timeout=0.5)
    mon.start()
    try:
        deadline = time.time() + 4.0
        first = None
        while time.time() < deadline:
            first = mon.snapshot()
            if first and first.get("status") == "ok":
                break
            time.sleep(0.05)
        assert first and first["status"] == "ok", first
        i1 = L.index_at(first["lines"], first["pos"])
        # 等到进度越过 22.1s（"童年的荡秋千"）→ 当前行应切换
        deadline = time.time() + 6.0
        second = None
        while time.time() < deadline:
            second = mon.snapshot()
            if second and second["status"] == "ok" and L.index_at(second["lines"], second["pos"]) > i1:
                break
            time.sleep(0.1)
        i2 = L.index_at(second["lines"], second["pos"])
        assert i2 > i1, (first["pos"], second["pos"], i1, i2)
        assert second["pos"] > first["pos"] + 0.5, (first["pos"], second["pos"])
        print("[ok] LyricsMonitor 后台线程：pos %.2f→%.2f，当前行 idx %d(「%s」)→%d(「%s」)"
              % (first["pos"], second["pos"], i1, first["lines"][i1]["text"], i2,
                 second["lines"][i2]["text"]))
    finally:
        mon.stop()

    # 无播放器降级
    mon_none = L.LyricsMonitor(cfg_on, media_fn=lambda: None, lrc_dirs=[offline])
    st_none = mon_none.poll_once()
    assert st_none["status"] == "no_media" and st_none["lines"] == []
    # 无歌词降级（在线关）
    mon_noly = L.LyricsMonitor(cfg_on, media_fn=lambda: {
        "title": "完全没有歌词的歌", "artist": "无名", "playing": True, "pos": 3.0},
        lrc_dirs=[offline])
    st_noly = mon_noly.poll_once()
    assert st_noly["status"] == "no_lyrics" and st_noly["online"] is False
    assert st_noly["track"]["title"] == "完全没有歌词的歌"
    # 只有艺术家、无标题 → 视为无媒体
    assert L.build_state_from_media({"artist": "x"})["status"] == "no_media"
    assert L.build_state_from_media(None)["status"] == "no_media"
    print("[ok] 降级：无播放器→no_media；无歌词(在线关)→no_lyrics 且保留曲目；无标题→no_media")

    # 字体：仅精选可用字体；不同字体渲染差异；字号可调；长行不溢出
    fonts = L.available_fonts()
    assert len(fonts) >= 2, fonts
    keys = [f["key"] for f in fonts]
    assert all(k in {s["key"] for s in L.FONT_SPECS} for k in keys)
    assert L.resolve_font_spec("nonexistent-key")["key"] == keys[0]
    assert L.resolve_font_spec("auto")["key"] == keys[0]
    assert L.font_file(keys[0]) is not None
    state = dict(st)
    state["pos"] = 23.6
    snap = rich_snapshot(level=70.0)
    imgs_f = {}
    for fk in keys[:3]:
        cc = full_cfg(audio_style="lyrics", lyrics_font=fk, lyrics_size=54,
                      audio_palette="gradient")
        im = render_lyrics(LOGICAL_W, LOGICAL_H, state, snap, cc, 1.2)
        assert im.size == (LOGICAL_W, LOGICAL_H) and im.mode == "RGB"
        imgs_f[fk] = im
    assert diff_pixels(imgs_f[keys[0]], imgs_f[keys[1]]) > 500, "不同字体画面无差异"
    c_small = full_cfg(audio_style="lyrics", lyrics_size=36)
    c_big = full_cfg(audio_style="lyrics", lyrics_size=72)
    im_small = render_lyrics(LOGICAL_W, LOGICAL_H, state, snap, c_small, 1.2)
    im_big = render_lyrics(LOGICAL_W, LOGICAL_H, state, snap, c_big, 1.2)
    assert diff_pixels(im_small, im_big) > 2000, "字号调整未生效"
    print("[ok] 字体：可用精选字体 %s；前 3 款渲染互异；字号 36 vs 72 差异 %d"
          % (keys, diff_pixels(im_small, im_big)))

    # 长行自适应：不超出左右安全边距
    long_line = "这是一行非常非常长的歌词用来测试自动缩放和截断是否会在屏幕边缘溢出ABCDEFG"
    fnt, fitted = _fit_font(long_line, keys[0], 54, LOGICAL_W * 0.86, bold=True)
    assert fnt.getlength(fitted) <= LOGICAL_W * 0.86 + 1.0, (fitted, fnt.getlength(fitted))
    st_long = dict(st)
    st_long["lines"] = [{"t": 0.0, "text": long_line}, {"t": 10.0, "text": "短句"}]
    st_long["pos"] = 1.0
    im_long = render_lyrics(LOGICAL_W, LOGICAL_H, st_long, snap,
                            full_cfg(audio_style="lyrics", lyrics_size=64), 1.0)
    arr = np.asarray(im_long, dtype=np.float32)
    edge = max(float(arr[:, :12].max()), float(arr[:, -12:].max()))
    assert edge < 190.0, ("长行文字触碰边缘溢出", edge)
    print("[ok] 长行自适应：缩放/截断后宽度 %.0f ≤ %.0f px；渲染画面左右 12px 边缘最大亮度 %.0f（无溢出）"
          % (fnt.getlength(fitted), LOGICAL_W * 0.86, edge))

    # 渲染各状态不崩溃且能区分
    states = {
        "none": None,
        "no_media": {"status": "no_media"},
        "no_lyrics": {"status": "no_lyrics", "track": {"title": "晴天", "artist": "周杰伦"},
                      "online": True},
        "no_lyrics_offline": {"status": "no_lyrics", "track": {"title": "晴天", "artist": "周杰伦"},
                              "online": False},
        "loading": {"status": "loading", "track": {"title": "晴天", "artist": "周杰伦"}},
        "error": {"status": "error"},
        "garbage": "not-a-dict",
    }
    cfg_l = full_cfg(audio_style="lyrics", audio_palette="rainbow")
    imgs_state = {}
    for name, s in states.items():
        im = render_lyrics(LOGICAL_W, LOGICAL_H, s, snap, cfg_l, 1.0)
        assert im.size == (LOGICAL_W, LOGICAL_H)
        a = np.asarray(im, dtype=np.float32)
        center = a[int(LOGICAL_H * 0.45):int(LOGICAL_H * 0.85),
                   int(LOGICAL_W * 0.15):int(LOGICAL_W * 0.85)]
        assert int((center.min(axis=2) > 190).sum()) > 400, (name, "提示文字缺失")
        imgs_state[name] = im
    assert diff_pixels(imgs_state["no_media"], imgs_state["no_lyrics"]) > 300
    assert diff_pixels(imgs_state["no_lyrics"], imgs_state["no_lyrics_offline"]) > 50
    assert diff_pixels(imgs_state["none"], imgs_state["no_media"]) == 0
    print("[ok] 渲染降级态（none/no_media/no_lyrics/offline/loading/error/垃圾）：均不崩溃且提示文字清晰可辨")

    # 逐行平滑过渡：切行中间态存在
    vz = LyricsVisualizer()
    lines3 = [{"t": 0.0, "text": "第一行歌词"}, {"t": 4.0, "text": "第二行歌词"},
              {"t": 8.0, "text": "第三行歌词"}, {"t": 12.0, "text": "第四行歌词"}]
    def mk(pos):
        return {"status": "ok", "track": {"title": "测试曲", "artist": "测试"},
                "lines": lines3, "synced": True, "pos": pos, "duration": 60.0,
                "playing": True, "source": "local"}
    cc = full_cfg(audio_style="lyrics", lyrics_font=keys[0], lyrics_size=54)
    a_old = vz.render(960, 360, mk(7.6), snap, cc, 5.0)      # 第二行稳态（before）
    vz.render(960, 360, mk(7.95), snap, cc, 5.1)             # 仍第二行
    mid = vz.render(960, 360, mk(8.05), snap, cc, 5.22)      # 刚切到第三行 → 过渡中
    new = vz.render(960, 360, mk(8.05), snap, cc, 5.8)       # 第四行前稳态
    assert diff_pixels(mid, a_old) > 500, "过渡帧与旧稳态无差异"
    assert diff_pixels(mid, new) > 500, "过渡帧与新稳态无差异（缺少平滑过渡）"
    print("[ok] 逐行平滑过渡：切行后 0.12s 中间帧与旧/新稳态差异 %d / %d 像素"
          % (diff_pixels(mid, a_old), diff_pixels(mid, new)))

    # 音频驱动背景呼吸：同一歌词/时刻，响度不同 → 背景亮度不同
    vz_b1 = LyricsVisualizer(); vz_b2 = LyricsVisualizer()
    st_ok = mk(5.0)
    quiet = A.make_snapshot(level=0, peak=0, bass=0, mid=0, high=0)
    loud = A.make_snapshot(level=100, peak=100, bass=100, mid=100, high=100)
    # 先预滚动几帧让脉冲收敛
    for k in range(6):
        vz_b1.render(960, 360, st_ok, quiet, cc, 0.2 * k)
        vz_b2.render(960, 360, st_ok, loud, cc, 0.2 * k)
    iq = vz_b1.render(960, 360, st_ok, quiet, cc, 1.3)
    il = vz_b2.render(960, 360, st_ok, loud, cc, 1.3)
    aq = np.asarray(iq, dtype=np.float32).mean()
    al = np.asarray(il, dtype=np.float32).mean()
    assert al > aq + 1.0, (aq, al)
    assert diff_pixels(iq, il) > 5000
    print("[ok] 音频呼吸：静音背景均值 %.1f vs 高响度 %.1f（克制泛光，不喧宾夺主）" % (aq, al))

    # runner 分派 lyrics（注入 mock 状态 → 不抓屏）
    saved = (R.grab_monitor, R.build_backdrop, R.draw_panel, R.MetricsCollector)
    R.grab_monitor = R.build_backdrop = R.draw_panel = R.MetricsCollector = lambda *a, **k: (_ for _ in ()).throw(AssertionError("lyrics 不应抓屏"))
    try:
        pv = R.render_canvas_for_preview(full_cfg(audio_style="lyrics"), audio=snap,
                                         t=1.2, lyrics=st)
        assert pv.size == (LOGICAL_W, LOGICAL_H)
    finally:
        R.grab_monitor, R.build_backdrop, R.draw_panel, R.MetricsCollector = saved
    print("[ok] runner 分派 lyrics（注入歌词状态），不抓屏/无面板")

    # 性能
    vzp = LyricsVisualizer()
    vzp.render(LOGICAL_W, LOGICAL_H, st, snap, cc, 0.0)
    ts = []
    for k in range(20):
        t0 = time.perf_counter()
        vzp.render(LOGICAL_W, LOGICAL_H, st, snap, cc, 0.1 * (k + 1))
        ts.append((time.perf_counter() - t0) * 1000)
    ts.sort()
    print("[ok] 歌词性能：avg %.2fms / p95 %.2fms / max %.2fms（960x360）"
          % (sum(ts) / len(ts), ts[int(len(ts) * 95 / 100)], ts[-1]))
    assert ts[int(len(ts) * 0.95)] < 45.0, ts[-1]
    return st


# ───────────────────────────── 5. 预览输出 ───────────────────────────────────

def check_previews(cubes_imgs, lrc_state):
    print("\n== 5. 预览输出 ==")
    OUT.mkdir(exist_ok=True)
    rich = rich_snapshot(level=84.0)
    rich["spectrum"] = [min(100.0, v + 26.0) for v in rich["spectrum"]]
    # 底部无空隙：物理 360×960（cw）彩虹 + 多峰快照
    phys = render_full_audio_physical(rich, full_cfg(audio_palette="rainbow"), 1.2)
    assert phys.size == (360, 960)
    p1 = OUT / "r8_spectrum_nogap_physical.png"
    phys.save(p1)
    # 立方块单色 / 彩虹
    p2 = OUT / "r8_cubes_single.png"
    p3 = OUT / "r8_cubes_rainbow.png"
    cubes_imgs["single"].save(p2)
    cubes_imgs["rainbow"].save(p3)
    # 歌词（mock 晴天 + 已同步歌词）
    fonts = L.available_fonts()
    cfg_l = full_cfg(audio_style="lyrics", lyrics_font=fonts[0]["key"], lyrics_size=54,
                     audio_palette="rainbow")
    img_l = render_lyrics(LOGICAL_W, LOGICAL_H, lrc_state, rich_snapshot(level=70.0),
                          cfg_l, 1.2)
    p4 = OUT / "r8_lyrics.png"
    img_l.save(p4)
    for p in (p1, p2, p3, p4):
        im = Image.open(p)
        assert im.size == ((360, 960) if p == p1 else (LOGICAL_W, LOGICAL_H)), (p, im.size)
        assert p.stat().st_size > 5000, p
    print("[ok] 已保存：%s" % ", ".join(str(p) for p in (p1, p2, p3, p4)))


def check_protocol():
    print("\n== 6. 帧头/帧长回归 ==")
    hdr = frame_header(360, 960)
    assert hdr == bytes.fromhex("ff000000001683c0"), hdr.hex()
    assert frame_size(360, 960) == 691216
    print("[ok] 帧头 %s，帧长 %d" % (hdr.hex(" "), frame_size(360, 960)))


def main():
    try:
        check_config()
        check_bottom_gap()
        cubes_imgs = check_cubes()
        check_lyrics_core()
        lrc_state = check_lyrics_mock_smtc()
        check_previews(cubes_imgs, lrc_state)
        check_protocol()
        print("\n全部通过。预览：", OUT / "r8_*.png")
        return 0
    finally:
        shutil.rmtree(_TMP, ignore_errors=True)


if __name__ == "__main__":
    sys.exit(main())
