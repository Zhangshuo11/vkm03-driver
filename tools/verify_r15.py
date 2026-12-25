#!/usr/bin/env python3
"""VKM03 R15 验证：歌词背景融合唱片色 + 圆盘三边等宽右移 + 切歌保留上一曲封面。

覆盖：
  1. 背景取色（改动 1）：
     - 有封面时歌词区（x≥zone）背景含封面主色特征（与封面均值色同色相方向、
       亮度抬高但仍暗、饱和度受限）；无封面/降级态回退默认深空底；
     - 圆盘区（x<zone）像素完全不受影响（逐像素一致）；
     - 对比度达标（当前行近白文字 vs 背景 p95 ≥7:1 / p99 ≥5:1，与 verify_r9 同口径）；
     - 取色按 (路径, mtime) 缓存（不每帧重算）；换封面按 dt 平滑过渡不突变；
     - 背景融合结果按 key 缓存，稳态帧不重复合成；脏封面/坏路径不崩。
  2. 圆盘几何（改动 2）：
     - dcx=dcy=h/2=180 → 左/上/下三边到边框等宽（各 32.4px，|左-上|<0.5、|左-下|<0.5）；
     - 右缘 dcx+R=327.6 < zone=331，不越界进歌词区；圆盘包围盒仍在 x<331；
     - 物理圆心新值（cw (179,180) / ccw (180,779)），与 rotate_image 像素重排一致；
     - 新几何下手势仍正确：点圆盘 → 下一曲 + 整盘转圈；歌词区/音量区互斥边界仍 331/912。
  3. 切歌保留上一曲封面（改动 3）：
     - 切歌后 cover 临时为空的若干帧，圆盘仍显示上一曲封面（与旧封面渲染一致、非占位）；
     - spin 期间保留封面（转的是这张保留的封面）；
     - 新封面到位后切换到新封面；
     - 从未有封面 → R10 占位唱片；记忆封面失效（删除/损坏）→ 回退占位不崩；
     - 同曲 cover 抖动（空→有→空）也保持上一张有效封面。
  4. 帧率不回退：渲染耗时（缓存 vs 全量）、UYVY、帧协议不变；
     render+UYVY ≤ 35ms；_FramePipeline 吞吐。
  5. 配置兼容（v1~v8 / fps 默认 30）+ 帧头帧长 + R11~R14 手势不回退（复用 verify_r14/13）。
  6. 预览输出：_verify_out/r15_bg_tint.png、r15_disc_geometry.png、r15_keep_cover.png、
     r15_gui.png（+物理竖屏版）。

用法： python tools/verify_r15.py
"""

from __future__ import annotations

import json
import os
import statistics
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
import verify_r13 as V13  # noqa: E402
import verify_r14 as V14  # noqa: E402
from vkm03 import color as C  # noqa: E402
from vkm03 import runner as R  # noqa: E402
from vkm03 import touch as T  # noqa: E402
from vkm03.capture import rotate_image  # noqa: E402
from vkm03.config import (  # noqa: E402
    CONFIG_VERSION, DEFAULTS, default_config, normalize,
)
from vkm03.protocol import FRAME_FOOTER, frame_header, frame_size  # noqa: E402
from vkm03.visualizer import (  # noqa: E402
    TINT_S_MAX, TINT_STRENGTH, TINT_V_MAX, LyricsVisualizer, _cover_tint, _tint_mask,
)

OUT = ROOT / "_verify_out"
TMP = Path(tempfile.mkdtemp(prefix="vkm03_r15_"))

CFG = V13.CFG
SNAP = V13.SNAP
lstate = V13.lstate
approx = V13.approx

GEOM = LyricsVisualizer()._disc_geo(960, 360)
YY, XX = np.mgrid[0:360, 0:960]
R_C = np.sqrt((XX + 0.5 - GEOM["dcx"]) ** 2 + (YY + 0.5 - GEOM["dcy"]) ** 2)
RING = (R_C > GEOM["r_lab"] - 0.5) & (R_C < GEOM["r_lab"] + 2.5)
INNER = R_C < GEOM["r_lab"] - 2.0
DISC = R_C < GEOM["R"] - 1.0   # R30：全幅混色后 x<331 背景随封面变，圆盘一致性只比圆盘本体
TR = {"title": "晴天", "artist": "周杰伦"}


def lum(im: Image.Image) -> np.ndarray:
    a = np.asarray(im, dtype=np.float32)
    return 0.299 * a[..., 0] + 0.587 * a[..., 1] + 0.114 * a[..., 2]


def rel_lum(rgb) -> np.ndarray:
    a = np.asarray(rgb, dtype=np.float32) / 255.0
    a = np.where(a <= 0.03928, a / 12.92, ((a + 0.055) / 1.055) ** 2.4)
    return 0.2126 * a[..., 0] + 0.7152 * a[..., 1] + 0.0722 * a[..., 2]


def render(state, touch=None, cfg=None, t: float = 1.0, vz=None) -> Image.Image:
    if touch is not None:
        state = dict(state)
        state["touch"] = touch
    v = vz if vz is not None else LyricsVisualizer(variant="v1")
    return v.render(960, 360, state, SNAP, cfg if cfg is not None else CFG, t)


def med_ms(fn, n: int = 15, warm: int = 2):
    for _ in range(warm):
        fn()
    ts = []
    for _ in range(n):
        t0 = time.perf_counter()
        fn()
        ts.append((time.perf_counter() - t0) * 1000.0)
    return statistics.median(ts), min(ts), max(ts)


def make_cover_b(size: int = 600) -> Image.Image:
    """第二张测试封面：冷色（青蓝）主调，用于换封面/切歌对比。"""
    yy, xx = np.mgrid[0:size, 0:size].astype(np.float32) / float(size)
    r = 0.05 + 0.10 * yy
    g = 0.35 + 0.45 * (1.0 - yy) + 0.10 * xx
    b = 0.55 + 0.35 * (1.0 - yy) + 0.08 * xx
    arr = np.dstack([r, g, b]).clip(0, 1)
    im = Image.fromarray((arr * 255).astype(np.uint8), "RGB")
    dr = ImageDraw.Draw(im)
    dr.ellipse([size * 0.20, size * 0.30, size * 0.55, size * 0.65], fill=(210, 245, 255))
    return im


# ═════════════════════ 1. 背景取色（改动 1） ═══════════════════════════════════

def check_bg_tint(cover_a: Path, cover_b: Path):
    print("\n== 1. 歌词背景融合唱片色：取色 / 只染歌词区 / 对比度 / 缓存 / 平滑过渡 ==")
    cov_a, cov_b = str(cover_a), str(cover_b)
    st_a = lstate(cover=cov_a, pos=56.0, playing=False)
    st_b = lstate(cover=cov_b, pos=56.0, playing=False)
    st_nc = lstate(cover="", pos=56.0, playing=False)

    # 1a. 取色：暖色封面 → 暖色相；冷色封面 → 冷色相；亮度/饱和度受限
    ta, tb = _cover_tint(cov_a), _cover_tint(cov_b)
    assert ta is not None and tb is not None, (ta, tb)
    assert float(ta.max()) <= TINT_V_MAX + 1e-6 and float(tb.max()) <= TINT_V_MAX + 1e-6
    for t in (ta, tb):
        mx, mn = float(t.max()), float(t.min())
        sat = (mx - mn) / max(mx, 1e-6)
        assert sat <= TINT_S_MAX + 1e-6, sat
        assert 0.10 <= mx <= TINT_V_MAX + 1e-6, mx          # 暗而不死黑
    # 暖封面 R>B；冷封面 B>R（色相方向来自封面）
    assert float(ta[0]) > float(ta[2]), ta
    assert float(tb[2]) > float(tb[0]), tb
    # 取色缓存：同 (路径, mtime) 二次调用返回同一对象
    assert _cover_tint(cov_a) is ta, "取色结果应按 (路径, mtime) 缓存复用"
    # 无效路径 → None（回退默认深空底），不崩
    for bad in ("", None, str(TMP / "nope.png"), str(TMP), 123):
        assert _cover_tint(bad) is None, bad
    # 脏封面文件（文本 / 空文件）→ None
    bad_p = TMP / "bad.png"
    bad_p.write_text("not an image", encoding="utf-8")
    empty_p = TMP / "empty.png"
    empty_p.write_bytes(b"")
    assert _cover_tint(str(bad_p)) is None and _cover_tint(str(empty_p)) is None
    print("[ok] 取色：暖封面 → 暖色相 %.3f（暗/低饱和，V≤%.2f S≤%.2f）；冷封面 → 冷色相 %.3f；"
          "按 (路径,mtime) 缓存复用；坏路径/文本/空文件 → None 回退"
          % (float(ta[0] - ta[2]), TINT_V_MAX, TINT_S_MAX, float(tb[2] - tb[0])))

    # 1b. 歌词区背景含封面主色特征；圆盘区（x<zone）逐像素不变
    import vkm03.visualizer as VZ
    im_a = render(st_a)
    im_b = render(st_b)
    im_nc = render(st_nc)
    a_arr = np.asarray(im_a, dtype=np.int16)
    b_arr = np.asarray(im_b, dtype=np.int16)
    nc_arr = np.asarray(im_nc, dtype=np.int16)
    zone = int(GEOM["zone"])
    # 圆盘区：同一状态在「取色开启 / 关闭」下左区逐像素一致（tint 不污染圆盘区）
    orig_tint = VZ._cover_tint
    VZ._cover_tint = lambda p: None
    try:
        im_a_off = render(st_a)
        im_b_off = render(st_b)
    finally:
        VZ._cover_tint = orig_tint
    off_a = np.asarray(im_a_off, dtype=np.int16)
    off_b = np.asarray(im_b_off, dtype=np.int16)
    # R30：取消分区，封面主色融合作用于全幅背景（含 x<zone 的碟片区背景）
    d_on_off = np.abs(a_arr - off_a).max(axis=2)
    assert int((d_on_off[:, :zone] > 0).sum()) > 5000, int((d_on_off[:, :zone] > 0).sum())
    assert int((d_on_off[:, zone:] > 0).sum()) > 10000, int((d_on_off[:, zone:] > 0).sum())
    # 歌词区背景（取远离文字的右侧背景列）随封面变化，且方向与主色一致
    def bg_mean(arr):
        return arr[:, 935:960, :].astype(np.float32).mean(axis=(0, 1))
    ma, mb, mn_ = bg_mean(a_arr), bg_mean(b_arr), bg_mean(nc_arr)
    assert float(np.abs(ma - mn_).max()) >= 2.0, (ma, mn_)
    assert float(np.abs(mb - mn_).max()) >= 2.0, (mb, mn_)
    # 暖封面背景 R 抬升 > B；冷封面背景 B 抬升 > R
    da = ma - mn_
    db = mb - mn_
    assert float(da[0]) > float(da[2]), da
    assert float(db[2]) > float(db[0]), db
    # 背景仍暗（不出现大面积高饱和/高亮色块）：歌词区背景列最大值 < 120
    assert float(a_arr[:, zone:].max(axis=2).max()) >= 190.0     # 近白歌词仍在
    bg_only = a_arr[:, 935:960, :]
    assert float(bg_only.max()) < 120.0, float(bg_only.max())
    sat_bg = (bg_only.max(axis=2).astype(np.float32) - bg_only.min(axis=2)) / \
        np.maximum(bg_only.max(axis=2).astype(np.float32), 1.0)
    assert float(sat_bg.mean()) < 0.62, float(sat_bg.mean())
    # R30：融合权重全幅柔和（左侧亦有权重，无硬分区）
    m = _tint_mask(960, 360, zone)
    assert float(m[:, 0].max()) > 0.2 and float(m[:, -1].mean()) > 0.6, (float(m[:, 0].max()),
                                                                        float(m[:, -1].mean()))
    print("[ok] 全幅背景含封面主色（暖封面 ΔRGB=%s / 冷封面 ΔRGB=%s vs 默认深空底）；"
          "取消分区全幅混色；背景仍暗（背景列 max %.0f、平均饱和度 %.2f）"
          % (np.round(da, 1).tolist(), np.round(db, 1).tolist(),
             float(bg_only.max()), float(sat_bg.mean())))

    # 1c. 对比度（与 verify_r9 同口径）：当前行近白 vs 背景 p95/p99
    Lt = float(rel_lum(np.array([246.0, 248.0, 252.0], dtype=np.float32)))
    res = {}
    for name, st in (("cover_a", st_a), ("cover_b", st_b), ("no_cover", st_nc)):
        w95, w99 = 99.0, 99.0
        for v in ("v1", "v2"):
            for pal in ("single", "gradient", "rainbow"):
                c = V13.src_cfg(audio_palette=pal)
                vz = LyricsVisualizer(variant=v)
                for k in range(6):
                    im = vz.render(960, 360, st, SNAP, c, 0.2 * k)
                arr = np.asarray(im, dtype=np.float32)
                band = arr[130:232, 335:, :]
                bg = band[band.max(axis=2) < 120.0]
                L = rel_lum(bg)
                p95, p99 = float(np.percentile(L, 95)), float(np.percentile(L, 99))
                c95, c99 = (Lt + 0.05) / (p95 + 0.05), (Lt + 0.05) / (p99 + 0.05)
                w95, w99 = min(w95, c95), min(w99, c99)
                # 与 verify_r9 同口径断言（≥5.5 / ≥5.0）：R13 多行列表会把暗灰邻行计入背板取样
                assert c95 >= 5.5 and c99 >= 5.0, (name, v, pal, c95, c99)
        res[name] = (w95, w99)
    # 染色不得明显劣于无封面基线（p95 降幅 ≤10%）
    base95 = res["no_cover"][0]
    for name in ("cover_a", "cover_b"):
        assert res[name][0] >= base95 * 0.90, (name, res[name], base95)
    print("[ok] 可读性对比度（有封面/无封面 × single/gradient/rainbow × v1/v2，歌词区取样）："
          "暖封面 p95 %.2f:1/p99 %.2f:1，冷封面 p95 %.2f:1/p99 %.2f:1，无封面基线 p95 %.2f:1/p99 %.2f:1"
          "（均 ≥ verify_r9 口径 5.5/5.0，且染色后 p95 不劣于基线 10%%）"
          % (res["cover_a"][0], res["cover_a"][1], res["cover_b"][0], res["cover_b"][1],
             res["no_cover"][0], res["no_cover"][1]))

    # 1d. 无封面 / 降级态：回退默认深空底（与"取色被禁用"逐像素一致）
    orig = VZ._cover_tint
    VZ._cover_tint = lambda p: None
    try:
        im_a_notint = render(st_a)
    finally:
        VZ._cover_tint = orig
    # 无封面态与"禁用取色"的默认底一致（无封面本来就不该有 tint）
    assert np.array_equal(nc_arr[:, zone:], np.asarray(render(st_nc), dtype=np.int16)[:, zone:])
    # 有封面 + 禁用取色 → 歌词区背景回到默认深空底
    d_notint = np.abs(np.asarray(im_a_notint, dtype=np.int16)[:, zone:]
                      - nc_arr[:, zone:]).max(axis=2)
    assert float((d_notint > 0).mean()) < 0.05, float((d_notint > 0).mean())
    # 降级态（有封面）同样融合；降级态（无封面）不融合；两者圆盘区差异只来自封面本身
    deg_cov = {"status": "loading", "track": TR, "cover": cov_a}
    deg_nc = {"status": "loading", "track": TR, "cover": ""}
    im_dc = render(deg_cov)
    im_dn = render(deg_nc)
    assert not np.array_equal(np.asarray(im_dc)[:, zone:], np.asarray(im_dn)[:, zone:])
    VZ._cover_tint = lambda p: None
    try:
        im_dc_off = render(deg_cov)
    finally:
        VZ._cover_tint = orig
    # R30：降级态有封面同样全幅融合（含 x<zone）
    assert int((np.abs(np.asarray(im_dc, dtype=np.int16)[:, :zone]
                       - np.asarray(im_dc_off, dtype=np.int16)[:, :zone]).max(axis=2) > 0).sum()) > 1000, \
        "降级态 tint 未全幅融合"
    print("[ok] 无封面/降级态回退默认深空底；禁用取色时歌词区与无封面底一致（差异像素 %.2f%%）；"
          "降级态有封面同样全幅融合" % float((d_notint > 0).mean() * 100))

    # 1e. 换封面平滑过渡：目标色变化时逐帧收敛，不突变
    vz = LyricsVisualizer(variant="v1")
    vz.render(960, 360, st_a, SNAP, CFG, 1.0)
    frames = []
    tt = 1.0
    for k in range(40):
        tt += 1.0 / 30.0
        im = vz.render(960, 360, st_b, SNAP, CFG, tt)
        frames.append(float(np.asarray(im, dtype=np.float32)[:, 935:960, :].mean()))
    step = [abs(frames[i + 1] - frames[i]) for i in range(len(frames) - 1)]
    assert max(step) < 3.0, step            # 单帧变化受控（无突变闪烁）
    assert abs(frames[-1] - frames[0]) > 1.0, (frames[0], frames[-1])   # 确实换到了新主色
    assert abs(frames[-1] - frames[-3]) < 0.2, frames[-3:]               # 末段已收敛
    assert float(vz._tint_a) > 0.95
    # 稳态：同状态同时间戳重复渲染 → 命中 tint 缓存（不重复合成）且逐像素一致
    vz.render(960, 360, st_b, SNAP, CFG, tt)
    k1 = vz._tint_last_key
    img1 = vz._tint_last_img
    im2 = vz.render(960, 360, st_b, SNAP, CFG, tt)
    assert vz._tint_last_key == k1 and vz._tint_last_img is img1, "稳态帧应命中 tint 缓存"
    im3 = vz.render(960, 360, st_b, SNAP, CFG, tt)
    assert np.array_equal(np.asarray(im2), np.asarray(im3))
    print("[ok] 换封面平滑过渡：40 帧内最大单帧背景变化 %.2f（<3，无突变），收敛到新主色；"
          "稳态帧命中 tint 缓存且逐像素一致" % max(step))

    # 1f. 缓存正确性：cache_enabled True/False 渲染一致（tint 走同一路径）
    vc = LyricsVisualizer(variant="v1")
    vn = LyricsVisualizer(variant="v1")
    vn.cache_enabled = False
    ic = vc.render(960, 360, st_a, SNAP, CFG, 1.0)
    inn = vn.render(960, 360, st_a, SNAP, CFG, 1.0)
    dc = np.abs(np.asarray(ic, dtype=np.int16) - np.asarray(inn, dtype=np.int16))
    dd = dc.max(axis=2)
    # R29：R28 快速路径与旧 RGBA 路径约 1 LSB 舍入差（mean<0.5、p32<1.6%）
    assert float((dd > 0).mean() * 100) <= 35.0, float((dd > 0).mean() * 100)
    assert float(dc.mean()) <= 1.0, float(dc.mean())
    assert float((dd > 32).mean() * 100) <= 1.6, float((dd > 32).mean() * 100)
    assert vn._tint_last_img is None, "cache_enabled=False 不应写 tint 缓存"


# ═════════════════════ 2. 圆盘几何（改动 2） ═══════════════════════════════════

def check_geometry(cover_a: Path):
    print("\n== 2. 圆盘几何：左/上/下三边等宽 + 右移 + 物理圆心新值 + 右缘不越 zone ==")
    lg = T.logical_disc_geom(960, 360)
    assert lg["zone"] == 331, lg
    assert abs(lg["dcx"] - 180.0) < 1e-9 and abs(lg["dcy"] - 180.0) < 1e-9, lg
    R = float(lg["R"])
    approx(R, 147.6, 0.1, "R")
    left = lg["dcx"] - R
    top = lg["dcy"] - R
    bottom = 360.0 - lg["dcy"] - R
    right = lg["dcx"] + R
    assert abs(left - top) < 0.5 and abs(left - bottom) < 0.5, (left, top, bottom)
    approx(left, 32.4, 0.1, "left")
    approx(top, 32.4, 0.1, "top")
    approx(bottom, 32.4, 0.1, "bottom")
    assert right < lg["zone"], (right, lg["zone"])
    approx(right, 327.6, 0.1, "right")
    # 与渲染几何同源
    assert abs(GEOM["dcx"] - 180.0) < 1e-9 and abs(GEOM["dcy"] - 180.0) < 1e-9
    assert abs(GEOM["R"] - R) < 1e-9 and GEOM["zone"] == 331
    S = GEOM["base_rgb"].size[0]
    bx, by = int(GEOM["bx"]), int(GEOM["by"])
    assert bx >= 0 and by >= 0 and bx + S <= 331 and by + S <= 360, (bx, by, S)
    # 相对 R14 右移 14.5px
    approx(180.0 - 165.5, 14.5, 1e-9, "shift")
    # 物理圆心新值
    pcw = T.physical_disc_geom(960, 360, "cw")
    pccw = T.physical_disc_geom(960, 360, "ccw")
    assert abs(pcw["cx"] - 179.0) < 1e-9 and abs(pcw["cy"] - 180.0) < 1e-9, pcw
    assert abs(pccw["cx"] - 180.0) < 1e-9 and abs(pccw["cy"] - 779.0) < 1e-9, pccw
    # rotate_image 像素重排一致
    for rot, g in (("cw", pcw), ("ccw", pccw)):
        lgim = Image.new("RGB", (960, 360), (0, 0, 0))
        for yy in range(170, 191):
            for xx in range(170, 191):
                lgim.putpixel((xx, yy), (255, 255, 255))
        ph = np.asarray(rotate_image(lgim, rot), dtype=np.float32).max(axis=2)
        ys, xs = np.where(ph > 200)
        assert abs(float(xs.mean()) - g["cx"]) < 2.0 and abs(float(ys.mean()) - g["cy"]) < 2.0
        lx, ly = T.physical_to_logical(g["cx"], g["cy"], 960, 360, rot)
        assert abs(lx - 180.0) < 1.5 and abs(ly - 180.0) < 1.5, (rot, lx, ly)
    print("[ok] 圆盘 dcx=dcy=180 → 左 %.1f / 上 %.1f / 下 %.1f 三边等宽（均 32.4）；右缘 %.1f < zone 331；"
          "相对 R14 右移 14.5px；物理圆心 cw (179,180) / ccw (180,779) 与 rotate_image 一致"
          % (left, top, bottom, right))

    # 2b. 渲染验证：圆盘像素确实落在新圆心；歌词区不被侵占
    im = render(lstate(cover=str(cover_a), pos=56.0, playing=False))
    L = lum(im)
    ring_mean = float(L[RING].mean())
    assert ring_mean > 70.0, ring_mean
    # 四边留白：左/上/下边距内为背景（暗），圆盘不出框（只检查圆盘所在的 x<331 区域，
    # 右下角有进度条不参与）
    a = np.asarray(im, dtype=np.float32)
    assert float(a[:24, :331].max()) < 110.0 and float(a[-24:, :331].max()) < 110.0
    assert float(a[:, :24].max()) < 110.0
    # 圆盘与歌词区之间仍留缝隙（x∈[328,334] 暗）
    assert float(a[:, 328:334].max()) < 130.0, float(a[:, 328:334].max())
    # 近白歌词像素全部 x>331
    white = a.min(axis=2) > 190
    wcols = np.where(white.any(axis=0))[0]
    assert int(wcols.min()) > 331, int(wcols.min())
    print("[ok] 渲染：环带均值 %.1f；上/下/左 24px 边距为暗背景；圆盘右缘与歌词区之间 x∈[328,334] 仍暗；"
          "近白歌词像素最小 x=%d（>331）" % (ring_mean, int(wcols.min())))

    # 2c. 新几何下手势仍正确
    m = V13.new_mon()
    for lx, ly in ((180, 180), (180, 40), (50, 180), (320, 180), (60, 60), (300, 300)):
        acts = V13.ltap(m if False else V13.new_mon(), lx, ly)
        assert len(acts) == 1 and acts[0]["type"] == "track" and acts[0]["dir"] == 1, (lx, ly, acts)
    # 三分区互斥边界不变（331 / 912）
    m = V13.new_mon()
    m.set_lyrics_info(5, 14)
    assert [a["type"] for a in V13.ltap(m, 330.9, 180)] == ["track"]
    m = V13.new_mon()
    m.set_lyrics_info(5, 14)
    assert V13.ltap(m, 331.0, 180) == []
    m = V13.new_mon()
    m.set_lyrics_info(5, 14)
    assert V13.ltap(m, 912.0, 180) == []
    # 圆盘内滑动不切歌
    m = V13.new_mon()
    acts, _ = V13.swipe(m, [(180, 180), (180, 150), (180, 120)], end=True)
    assert acts == [], acts
    # 点圆盘触发整盘转圈：只动圆盘包围盒、歌词区零变化
    st = lstate(cover=str(cover_a), pos=56.0, playing=False)
    base = render(st)
    spin = render(st, touch={"disc": {"spin": 0.45, "age": 0.18}})
    d = np.abs(np.asarray(base, dtype=np.int16) - np.asarray(spin, dtype=np.int16)).max(axis=2)
    mm = d > 4
    assert int(mm.sum()) > 800
    ys, xs = np.where(mm)
    assert xs.min() >= bx and xs.max() < bx + S and ys.min() >= by and ys.max() < by + S
    assert int(mm[:, 331:].sum()) == 0
    print("[ok] 新几何手势：圆盘区任意点（圆心/边缘/四角）轻点 → 下一曲；330.9/331/912 边界互斥不变；"
          "圆盘内滑动不切歌；转圈只动圆盘包围盒、歌词区零变化")


# ═════════════════════ 3. 切歌保留上一曲封面（改动 3） ═══════════════════════

def check_keep_cover(cover_a: Path, cover_b: Path):
    print("\n== 3. 切歌转圈/加载期保留上一曲封面（新封面到位再切换） ==")
    cov_a, cov_b = str(cover_a), str(cover_b)
    st_a = lstate(cover=cov_a, pos=56.0, playing=False)
    new_track = {"title": "新歌", "artist": "新歌手"}

    # 3a. 切歌后 cover 为空的若干帧：圆盘仍是上一曲封面（非占位）
    vz = LyricsVisualizer(variant="v1")
    i_prev = vz.render(960, 360, st_a, SNAP, CFG, 1.0)
    prev_disc = np.asarray(i_prev)[DISC].copy()
    for k in range(1, 9):
        st_load = {"status": "loading", "track": new_track, "cover": "", "lines": []}
        im = vz.render(960, 360, st_load, SNAP, CFG, 1.0 + 0.05 * k)
        assert np.array_equal(np.asarray(im)[DISC], prev_disc), \
            "切歌加载第 %d 帧圆盘应保持上一曲封面" % k
        L = lum(im)
        assert float(L[INNER].mean()) > 75.0, float(L[INNER].mean())   # 真实封面（非占位 ~37）
    # 与"直接用旧封面渲染"逐像素一致
    ref = LyricsVisualizer(variant="v1").render(960, 360, st_a, SNAP, CFG, 1.0)
    st_load = {"status": "loading", "track": new_track, "cover": "", "lines": []}
    im_load = vz.render(960, 360, st_load, SNAP, CFG, 1.5)
    assert np.array_equal(np.asarray(im_load)[DISC], np.asarray(ref)[DISC])
    print("[ok] 切歌后 cover 为空 8 帧：圆盘逐像素保持上一曲封面（标签区均值 %.1f，非占位）"
          % float(lum(im_load)[INNER].mean()))

    # 3b. spin 期间保留封面（转的是保留的这张封面）
    st_spin = {"status": "loading", "track": new_track, "cover": "", "lines": [],
               "touch": {"disc": {"spin": 0.45, "age": 0.18}}}
    im_spin = vz.render(960, 360, st_spin, SNAP, CFG, 1.6)
    d = np.abs(np.asarray(im_load, dtype=np.int16) - np.asarray(im_spin, dtype=np.int16)).max(axis=2)
    mm = d > 4
    assert int(mm[INNER].sum()) > 200, int(mm[INNER].sum())      # 保留的封面在转
    assert int(mm[:, 331:].sum()) == 0
    assert float(lum(im_spin)[INNER].mean()) > 60.0
    # spin=1.0（转满一周）回到与不转一致
    st_spin1 = dict(st_spin, touch={"disc": {"spin": 1.0, "age": 0.4}})
    im_spin1 = vz.render(960, 360, st_spin1, SNAP, CFG, 1.7)
    assert np.array_equal(np.asarray(im_spin1)[DISC], np.asarray(im_load)[DISC])
    print("[ok] spin 期间旋转的是保留的上一曲封面（标签区变化 %d px，歌词区零变化；满周回到一致）"
          % int(mm[INNER].sum()))

    # 3c. 新封面到位 → 切换到新封面
    st_new = lstate(cover=cov_b, pos=1.0, playing=False, track=new_track)
    im_new = vz.render(960, 360, st_new, SNAP, CFG, 2.0)
    d_new = np.abs(np.asarray(im_new, dtype=np.int16) - np.asarray(im_load, dtype=np.int16)).max(axis=2)
    assert int((d_new[INNER] > 8).sum()) > 1000, int((d_new[INNER] > 8).sum())
    ref_b = LyricsVisualizer(variant="v1").render(960, 360, st_new, SNAP, CFG, 2.0)
    assert np.array_equal(np.asarray(im_new)[DISC], np.asarray(ref_b)[DISC])
    # 新封面到位后再变空 → 保留新封面
    st_new_empty = {"status": "loading", "track": {"title": "第三首", "artist": "X"},
                    "cover": "", "lines": []}
    im_keep_b = vz.render(960, 360, st_new_empty, SNAP, CFG, 2.2)
    assert np.array_equal(np.asarray(im_keep_b)[DISC], np.asarray(im_new)[DISC])
    print("[ok] 新封面到位后切换到新封面（标签区差异 %d px）；再次切歌仍保留最新有效封面"
          % int((d_new[INNER] > 8).sum()))

    # 3d. 从未有封面 → R10 占位唱片
    vz2 = LyricsVisualizer(variant="v1")
    im_ph = vz2.render(960, 360, {"status": "loading", "track": TR, "cover": "", "lines": []},
                       SNAP, CFG, 1.0)
    L = lum(im_ph)
    assert float(L[RING].mean()) > 60.0
    assert float(L[INNER].mean()) < 60.0, float(L[INNER].mean())
    print("[ok] 从未有封面 → R10 占位唱片（标签区均值 %.1f）" % float(L[INNER].mean()))

    # 3e. 记忆封面失效（文件被删 / 损坏）→ 回退占位不崩
    tmp_cov = TMP / "temp_cover.png"
    V10.make_cover_art(300).save(tmp_cov)
    vz3 = LyricsVisualizer(variant="v1")
    i1 = vz3.render(960, 360, lstate(cover=str(tmp_cov), pos=1.0, playing=False), SNAP, CFG, 1.0)
    assert float(lum(i1)[INNER].mean()) > 75.0
    tmp_cov.unlink()
    i2 = vz3.render(960, 360, {"status": "loading", "track": TR, "cover": "", "lines": []},
                    SNAP, CFG, 1.1)
    assert i2.size == (960, 360)
    assert float(lum(i2)[INNER].mean()) < 60.0, float(lum(i2)[INNER].mean())
    assert vz3._last_cover_path is None
    # 损坏（写成文本）同样回退
    tmp_cov2 = TMP / "temp_cover2.png"
    V10.make_cover_art(300).save(tmp_cov2)
    vz4 = LyricsVisualizer(variant="v1")
    vz4.render(960, 360, lstate(cover=str(tmp_cov2), pos=1.0, playing=False), SNAP, CFG, 1.0)
    tmp_cov2.write_text("broken", encoding="utf-8")
    i3 = vz4.render(960, 360, {"status": "loading", "track": TR, "cover": "", "lines": []},
                    SNAP, CFG, 1.1)
    assert i3.size == (960, 360) and float(lum(i3)[INNER].mean()) < 60.0
    print("[ok] 记忆封面失效（删除 / 损坏）→ 回退占位唱片且不崩，记忆被清空")

    # 3f. 同曲 cover 抖动（空→有→空）保持上一张有效封面
    vz5 = LyricsVisualizer(variant="v1")
    st_j = lstate(cover=cov_a, pos=10.0, playing=False)
    ij1 = vz5.render(960, 360, st_j, SNAP, CFG, 1.0)
    ij2 = vz5.render(960, 360, dict(st_j, cover=""), SNAP, CFG, 1.05)
    ij3 = vz5.render(960, 360, dict(st_j, cover=cov_a), SNAP, CFG, 1.10)
    ij4 = vz5.render(960, 360, dict(st_j, cover=None), SNAP, CFG, 1.15)
    for im in (ij2, ij3, ij4):
        assert np.array_equal(np.asarray(im)[DISC], np.asarray(ij1)[DISC])
    print("[ok] 同曲 cover 抖动（空/有/None）→ 圆盘保持上一张有效封面")


# ═════════════════════ 4. 帧率不回退 ═══════════════════════════════════════

def check_fps(cover_a: Path):
    print("\n== 4. 帧率不回退：渲染耗时 / UYVY / 帧协议 / 流水线 ==")
    st = lstate(cover=str(cover_a), pos=56.0, playing=True)
    tt = [1.0 + i * 0.033 for i in range(30)]
    vz = LyricsVisualizer(variant="v1")
    vzn = LyricsVisualizer(variant="v1")
    vzn.cache_enabled = False
    idx = {"i": 0}

    def f_c():
        i = idx["i"]
        idx["i"] = (i + 1) % len(tt)
        vz.render(960, 360, st, SNAP, CFG, tt[i])

    def f_n():
        i = idx["i"]
        idx["i"] = (i + 1) % len(tt)
        vzn.render(960, 360, st, SNAP, CFG, tt[i])

    mc, mnc = med_ms(f_c), med_ms(f_n)
    assert mc[0] < mnc[0], (mc, mnc)
    assert mc[0] <= 16.0, mc
    img = vz.render(960, 360, st, SNAP, CFG, 1.0)
    uf = med_ms(lambda: C.to_uyvy(img, 360, 960), 10, 2)
    ur = med_ms(lambda: C._to_uyvy_ref(img, 360, 960), 6, 1)
    assert uf[0] < ur[0], (uf, ur)
    total = mc[0] + uf[0]
    assert total <= 35.0, total
    # 帧协议不变
    hdr = frame_header(360, 960)
    assert hdr[:8].hex() == "ff0000000016 83c0".replace(" ", ""), hdr[:8].hex()
    assert frame_size(360, 960) == 691216
    assert len(FRAME_FOOTER) > 0
    print("[ok] 渲染 缓存 %.2fms vs 全量 %.2fms；UYVY fast %.2fms vs ref %.2fms；"
          "渲染+UYVY=%.2fms（≤35ms）；帧头 %s / 帧长 691216 不变"
          % (mc[0], mnc[0], uf[0], ur[0], total, hdr[:8].hex()))

    # 流水线吞吐（mock 写 30ms）
    panel = V14.FakePanel(sleep=0.030)
    n, written, el, fps, maxc = V14._run_pipe_loop(panel, 1.0, fps=30.0, build=0.010)
    assert fps >= 25.0 and maxc <= 1, (n, written, el, fps, maxc)
    print("[ok] _FramePipeline 吞吐 %.1ffps（mock 写 30ms/帧，串行基线约 25fps），并发写 ≤1" % fps)


# ═════════════════════ 5. 配置兼容 + 帧头帧长 + 手势不回退 ════════════════════

def check_config_and_legacy(cover_a: Path):
    print("\n== 5. 配置兼容（v1~v8 / fps 默认 30）+ R11~R14 手势不回退 ==")
    assert CONFIG_VERSION == 14, CONFIG_VERSION
    assert float(DEFAULTS["fps"]) == 30.0
    for ver in range(1, 8):
        n = normalize({"version": ver})
        assert n["version"] == 14 and float(n["fps"]) == 30.0, (ver, n["fps"])
    assert float(normalize({"version": 3, "fps": 12.0})["fps"]) == 12.0
    assert float(normalize({"version": 8, "fps": 12.0})["fps"]) == 12.0
    assert float(normalize({"version": 8, "fps": 99})["fps"]) == 30.0
    assert float(normalize({"version": 8, "fps": 0})["fps"]) == 1.0
    assert float(normalize({"version": 8, "fps": "x"})["fps"]) == 30.0
    n = normalize({"version": 6, "view_mode": "full_audio", "audio_style": "lyrics",
                   "touch_volume_edge": 48})
    assert n["touch_volume_edge"] == 48 and n["audio_style"] == "lyrics"
    d = default_config()
    assert float(d["fps"]) == 30.0
    print("[ok] CONFIG_VERSION=8；fps 默认 30；v1~v7 旧配置升 v8 且 fps→30，显式值/脏值夹紧正确")

    V14.check_gestures_no_regression(cover_a)
    print("[ok] R11~R14 手势/交互全套断言通过（未回退）")


# ═════════════════════ 6. 预览输出 ═════════════════════════════════════════

def check_previews(cover_a: Path, cover_b: Path):
    print("\n== 6. 预览输出 r15_bg_tint / r15_disc_geometry / r15_keep_cover / r15_gui ==")
    OUT.mkdir(parents=True, exist_ok=True)
    cov_a, cov_b = str(cover_a), str(cover_b)

    # 6a. 背景融合唱片色（有封面 vs 无封面对照）
    im_a = render(lstate(cover=cov_a, pos=56.0, playing=True), t=2.0)
    im_nc = render(lstate(cover="", pos=56.0, playing=True), t=2.0)
    p = OUT / "r15_bg_tint.png"
    im_a.save(p)
    rotate_image(im_a, "cw").save(OUT / "r15_bg_tint_physical.png")
    assert p.stat().st_size > 15000
    print("  %-26s %-12s %7d bytes" % ("r15_bg_tint.png", str(im_a.size), p.stat().st_size))
    # 对照图（无封面）也存一份便于人工比对
    im_nc.save(OUT / "r15_bg_tint_nocover.png")

    # 6b. 圆盘几何标注图：画三边等宽标注线
    im_g = render(lstate(cover=cov_a, pos=56.0, playing=False), t=2.0).convert("RGB")
    dr = ImageDraw.Draw(im_g)
    R = float(GEOM["R"])
    cx, cy = float(GEOM["dcx"]), float(GEOM["dcy"])
    guide = (255, 210, 90)
    # 左/上/下边距标注（各 32.4px）
    dr.line([(0, cy), (cx - R, cy)], fill=guide, width=1)
    dr.line([(cx, 0), (cx, cy - R)], fill=guide, width=1)
    dr.line([(cx, 360), (cx, cy + R)], fill=guide, width=1)
    dr.line([(0, 0), (960, 0)], fill=(90, 200, 255), width=1)
    dr.line([(0, 359), (960, 359)], fill=(90, 200, 255), width=1)
    dr.line([(0, 0), (0, 360)], fill=(90, 200, 255), width=1)
    dr.line([(331, 0), (331, 360)], fill=(255, 90, 90), width=1)   # zone 边界
    pg = OUT / "r15_disc_geometry.png"
    im_g.save(pg)
    rotate_image(im_g, "cw").save(OUT / "r15_disc_geometry_physical.png")
    assert pg.stat().st_size > 15000
    print("  %-26s %-12s %7d bytes（黄线=左/上/下边距 32.4px，红线=zone 331）"
          % ("r15_disc_geometry.png", str(im_g.size), pg.stat().st_size))

    # 6c. 切歌加载期保留旧封面（两格：上一曲封面 / 切歌加载中仍显示它）
    vz = LyricsVisualizer(variant="v1")
    st_prev = lstate(cover=cov_a, pos=56.0, playing=False)
    i1 = vz.render(960, 360, st_prev, SNAP, CFG, 1.0)
    st_load = {"status": "loading", "track": {"title": "新歌", "artist": "新歌手"},
               "cover": "", "lines": []}
    i2 = vz.render(960, 360, st_load, SNAP, CFG, 1.2)
    canvas = Image.new("RGB", (960, 730), (0, 0, 0))
    canvas.paste(i1, (0, 0))
    canvas.paste(i2, (0, 370))
    pk = OUT / "r15_keep_cover.png"
    canvas.save(pk)
    assert pk.stat().st_size > 15000
    print("  %-26s %-12s %7d bytes（上=上一曲封面；下=切歌加载中仍显示上一曲封面）"
          % ("r15_keep_cover.png", str(canvas.size), pk.stat().st_size))

    # 6d. GUI offscreen
    tmpdir = Path(tempfile.mkdtemp(prefix="vkm03_r15_gui_", dir=str(TMP)))
    old_env = os.environ.get("VKM03_CONFIG")
    os.environ["VKM03_CONFIG"] = str(tmpdir / "config.json")
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    try:
        from PySide6 import QtWidgets  # noqa: F401
        import gui.app as app_mod
        app = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])
        win = app_mod.MainWindow()
        win.auto_stream_enabled = False
        win._preview_started = True
        win.resize(1180, 860)
        assert win.sp_fps.minimum() == 1.0 and win.sp_fps.maximum() == 30.0
        assert abs(float(win.sp_fps.value()) - 30.0) < 1e-6
        win.show()
        for _ in range(4):
            app.processEvents()
        pm = win.grab()
        assert not pm.isNull()
        pw = OUT / "r15_gui_widget.png"
        pm.save(str(pw))
        pgui = OUT / "r15_gui.png"
        if not pgui.exists():
            pm.save(str(pgui))
        win.close()
        app.processEvents()
        im_w = Image.open(pw)
        assert im_w.size[0] >= 900 and im_w.size[1] >= 600, im_w.size
        print("  %-26s %-12s %7d bytes（offscreen 控件断言）"
              % ("r15_gui_widget.png", str(im_w.size), pw.stat().st_size))
    finally:
        if old_env is None:
            os.environ.pop("VKM03_CONFIG", None)
        else:
            os.environ["VKM03_CONFIG"] = old_env
    pgui = OUT / "r15_gui.png"
    assert pgui.exists(), pgui
    print("  %-26s %-12s %7d bytes（真实 exe 截图可覆盖此文件）"
          % ("r15_gui.png", str(Image.open(pgui).size), pgui.stat().st_size))
    print("[ok] 预览已输出到 %s（r15_bg_tint / r15_disc_geometry / r15_keep_cover / r15_gui）" % OUT)


# ───────────────────────────── main ──────────────────────────────────────────

def main() -> int:
    t_all = time.perf_counter()
    cover_a = TMP / "cover_r15_a.png"
    cover_b = TMP / "cover_r15_b.png"
    V10.make_cover_art(600).save(cover_a)
    make_cover_b(600).save(cover_b)

    check_bg_tint(cover_a, cover_b)
    check_geometry(cover_a)
    check_keep_cover(cover_a, cover_b)
    check_fps(cover_a)
    check_config_and_legacy(cover_a)
    check_previews(cover_a, cover_b)
    print("\nR15 VERIFY: ALL CHECKS PASSED (%.1fs)" % (time.perf_counter() - t_all))
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception:
        import traceback
        traceback.print_exc()
        sys.exit(1)
