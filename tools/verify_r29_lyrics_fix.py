#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""R29 验证：歌词页三处缺陷修复。

1) 韩文/缺字形回退：非 tofu、中韩混排逐字符主/回退字体、韩文 meta/降级态、无 malgun 安全降级；
2) 背景隔离：配色泛光 + 封面主色融合只作用于歌词区 x≥zone，碟片区背景逐字节不变；
3) 双击暂停稳定化：轻点抖动不滚动不 seek、同句滚动不 seek、暂停/恢复进度连续、
   _pos_ts 按实际采样时刻、poll 间隔 ≤0.3s、小幅回跳不触发切行动画、
   SendInput/回退、防抖、确认/重试/备选、失败安全。

不联网、不发送真实媒体键、不操作真实网易云。
"""
import ctypes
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
from PIL import Image, ImageDraw, ImageFont  # noqa: E402

import verify_r13 as V13  # noqa: E402
from vkm03 import config as CFG  # noqa: E402
from vkm03 import lyrics as L  # noqa: E402
from vkm03 import touch as T  # noqa: E402
from vkm03 import visualizer as V  # noqa: E402
from vkm03.config import default_config, normalize  # noqa: E402

OUT = ROOT / "_verify_out"
TMP = Path(tempfile.mkdtemp(prefix="vkm03_r29_"))
W, H = 960, 360


def diff_stats(a: np.ndarray, b: np.ndarray):
    d = np.abs(a.astype(np.int16) - b.astype(np.int16))
    if d.ndim == 3:
        dm = d.max(axis=2)
    else:
        dm = d
    return float(d.mean()), int(dm.max()), float((dm > 0).mean() * 100.0)


def mask_of(text: str, font_key: str = "yahei", size: int = 48,
            bold: bool = False, max_w: int = 900):
    f, t = V._fit_font(text, font_key, size, max_w, bold=bold, tracking=0.0)
    assert f is not None, (text, font_key)
    im = Image.new("L", (900, 180), 0)
    d = ImageDraw.Draw(im)
    V._draw_tracked(d, 20, 130, t, f, 255, 0.0)
    return np.asarray(im).copy(), f, t


def render_lyrics(st, cfg=None, variant="v1", t=1.0):
    vz = V.LyricsVisualizer(variant=variant)
    c = cfg if cfg is not None else V13.src_cfg(lyrics_font="yahei", lyrics_cover="off")
    return vz.render(W, H, st, V13.SNAP, c, t)


# ═════════════════════════════ 1. 韩文字体回退 ═══════════════════════════════
def check_korean_font_fallback():
    print("\n== 1. 韩文字体回退（Malgun Gothic / 中韩混排 / meta / 降级态 / 无 malgun） ==")
    keys = [f["key"] for f in L.available_fonts(refresh=True)]
    assert "malgun" in keys, keys
    spec = [f for f in L.FONT_SPECS if f["key"] == "malgun"][0]
    assert "Malgun" in spec["label"] and spec["files"][0] == "malgun.ttf"
    fb_r, fb_b = L.fallback_font_file(False), L.fallback_font_file(True)
    assert fb_r and os.path.basename(fb_r).lower().startswith("malgun"), fb_r
    assert fb_b and os.path.basename(fb_b).lower().startswith("malgun"), fb_b
    print("[ok] FONT_SPECS/available_fonts 含 malgun；回退字体 regular=%s bold=%s"
          % (os.path.basename(fb_r), os.path.basename(fb_b)))

    # yahei 主字体下韩文走 Malgun（非 tofu：'사' 与 '랑' 像素不同）
    msa, fsa, tsa = mask_of("사")
    mrang, fr, tr = mask_of("랑")
    mhe, fhe, _ = mask_of("해")
    assert isinstance(fsa, L.FontStack), type(fsa)
    assert fsa.paths[1].lower().endswith(("malgun.ttf", "malgunbd.ttf", "malgunsl.ttf")), fsa.paths
    assert int((msa > 0).sum()) > 50 and int((mrang > 0).sum()) > 50
    assert not np.array_equal(msa, mrang), "사/랑 仍渲染为同一豆腐块"
    assert not np.array_equal(msa, mhe) and not np.array_equal(mrang, mhe)
    # 主字体 YaHei 对 Hangul 确实是 tofu（若本机雅黑缺字，验证回退前的问题存在）
    yahei_primary = L.get_font("yahei", 48, False)
    im1 = Image.new("L", (100, 100), 0)
    im2 = Image.new("L", (100, 100), 0)
    ImageDraw.Draw(im1).text((10, 70), "사", font=yahei_primary, fill=255, anchor="ls")
    ImageDraw.Draw(im2).text((10, 70), "랑", font=yahei_primary, fill=255, anchor="ls")
    tofu = np.array_equal(np.asarray(im1), np.asarray(im2))
    print("[ok] yahei 渲染 '사'/'랑'/'해' 互不相同（主字体本身 tofu=%s -> 回退生效）" % tofu)

    # 中韩混排：FontStack 逐字符选择；中文段仍用主字体（与纯中文单字逐像素一致）
    mixed = "我爱사랑해요音乐"
    _, fm, tm = mask_of(mixed, size=44, bold=True)
    assert isinstance(fm, L.FontStack) and tm == mixed, (type(fm), repr(tm), repr(mixed),
                                                          getattr(fm, "paths", None))
    assert V._char_font(fm, "我") is fm.primary and V._char_font(fm, "音") is fm.primary
    assert V._char_font(fm, "사") is fm.fallback and V._char_font(fm, "요") is fm.fallback
    fz, tz = V._fit_font("我爱音乐", "yahei", 44, 900, bold=True, tracking=0.0)
    assert fz is fm.primary, "纯中文仍应使用主 PIL 字体（零回归）"
    for ch in ("我", "爱", "音", "乐"):
        ms1, _, _ = mask_of(ch, size=44, bold=False)
        # 用同一 primary 直接造 mask 与 FontStack 路径比较（_char_font 选择主字体）
        im_a = Image.new("L", (900, 180), 0)
        im_b = Image.new("L", (900, 180), 0)
        da, db = ImageDraw.Draw(im_a), ImageDraw.Draw(im_b)
        pf = fm.primary if fm.primary is not None else fz
        da.text((20, 130), ch, font=pf, fill=255, anchor="ls")
        db.text((20, 130), ch, font=V._char_font(fm, ch), fill=255, anchor="ls")
        assert np.array_equal(np.asarray(im_a), np.asarray(im_b)), ch
    assert fm.getlength("사") > 5.0 and fm.getlength("我") > 5.0
    print("[ok] 中韩混排 '%s'：中文逐字用主字体（与纯中文单字逐像素一致），韩文逐字用 Malgun"
          % mixed)

    # 韩文长句缩放/截断（按各 run advance 之和正确计算，省略号结尾不超宽）
    long_ko = "사랑해요 한국어 테스트 " * 12
    fl, tl = V._fit_font(long_ko, "yahei", 40, 360, bold=True, tracking=1.0)
    assert tl.endswith("…") and len(tl) < len(long_ko), tl[:30]
    width = fl.getlength(tl) + 1.0 * max(0, len(tl) - 1)
    assert width <= 360 + 2.0 * 40, (width, tl[-10:])
    print("[ok] 韩文长句截断 t='%s…'(len=%d) width=%.1f <= max_w+容差"
          % (tl[:12], len(tl), width))

    # 韩文 meta（曲名·歌手）+ 多行歌词整帧；保存预览 PNG
    lines = [{"t": 0.0, "text": "사랑해요"}, {"t": 8.0, "text": "한국어 테스트 가사"},
             {"t": 16.0, "text": "中文和韩文混排 사랑해요 音乐"}]
    st = V13.lstate(cover="", pos=9.2, lines=lines,
                    track={"title": "사랑 노래", "artist": "가수"}, playing=False)
    cfg = V13.src_cfg(lyrics_font="yahei", lyrics_cover="off")
    img = render_lyrics(st, cfg, t=1.0)
    img.save(OUT / "r29_korean.png")
    meta_f, _ = V._fit_font("测试歌曲 · 歌手", "yahei", 16, 600, bold=False, tracking=1.6)
    ko_meta_f, _ = V._fit_font("사랑 노래 · 가수", "yahei", 16, 600, bold=False, tracking=1.6)
    assert isinstance(ko_meta_f, L.FontStack) and ko_meta_f.paths[1] == fb_r
    assert not isinstance(meta_f, L.FontStack)
    assert np.asarray(img).std() > 10.0
    print("[ok] 韩文歌词/韩文曲名歌手整帧渲染 OK -> _verify_out/r29_korean.png（meta 也走回退）")

    # 降级态 _draw_lyrics_message：韩文主/副标题走回退，不崩
    base = Image.new("RGB", (W, H), (14, 12, 26))
    deg = V._draw_lyrics_message(base, W, H, "사랑해요", "한국어 테스트",
                                 track={"title": "사랑 노래", "artist": "가수"},
                                 font_key="yahei", variant="v1", cx=645.5, region_w=629.0)
    assert isinstance(deg, Image.Image) and deg.size == (W, H)
    assert np.asarray(deg).std() > 2.0
    ft, _ = V._fit_font("사랑해요", "yahei", 36, 500, bold=True, tracking=0.0)
    fs, _ = V._fit_font("한국어 테스트", "yahei", 17, 500, bold=False, tracking=1.0)
    assert isinstance(ft, L.FontStack) and isinstance(fs, L.FontStack)
    print("[ok] 降级态 _draw_lyrics_message 韩文主/副标题走回退并正常渲染")

    # 模拟无 malgun 的字体目录：安全降级回主字体，不崩
    orig_find = L._find_font_file
    orig_dirs = L._font_dirs
    try:
        def _no_hangul_font(names):
            if any(str(n).lower().startswith(("malgun", "gulim", "batang", "nanum"))
                   for n in names):
                return None
            return orig_find(names)
        L._find_font_file = _no_hangul_font
        L._FALLBACK_FILE_CACHE.clear()
        L._FB_FONT_OBJ_CACHE.clear()
        L._STACK_CACHE.clear()
        V._FIT_CACHE.clear()
        assert L.fallback_font_file(False) is None and L.fallback_font_file(True) is None
        fn, tn = V._fit_font("사랑해요", "yahei", 37, 700, bold=False, tracking=0.0)
        assert fn is not None and not isinstance(fn, L.FontStack)
        im_n = Image.new("L", (500, 120), 0)
        V._draw_tracked(ImageDraw.Draw(im_n), 10, 80, tn, fn, 255, 0.0)
        assert int((np.asarray(im_n) > 0).sum()) > 0
        print("[ok] 无 malgun/gulim/batang/Nanum 时安全降级回主字体（不崩，渲染成功）")
    finally:
        L._find_font_file = orig_find
        L._font_dirs = orig_dirs
        L._FALLBACK_FILE_CACHE.clear()
        L._FB_FONT_OBJ_CACHE.clear()
        L._STACK_CACHE.clear()
        L._FONT_FILE_CACHE.clear()
        L._FONT_OBJ_CACHE.clear()
        V._FIT_CACHE.clear()
        L.available_fonts(refresh=True)

    # malgun 作为可选主字体也能正常选到
    fmg, tmg = V._fit_font("사랑해요", "malgun", 40, 600, bold=True, tracking=0.0)
    assert fmg is not None and not isinstance(fmg, L.FontStack)
    print("[ok] lyrics_font=malgun 可直接作为主字体选用（无需回退栈）")


# ═════════════════════════════ 2. 背景（R30 取消分区，全幅混色） ══════════════
def check_background_isolation():
    print("\n== 2. 歌词页背景全幅混色（R30 取消 R29 分区，x<zone 碟片区亦随配色/封面变化） ==")
    geom = T.logical_disc_geom(W, H)
    zone = int(geom["zone"])
    dcx, dcy, rr = float(geom["dcx"]), float(geom["dcy"]), float(geom["R"])
    assert zone == 331 and abs((dcx + rr) - 327.6) < 1e-6, (dcx, rr)
    # 圆盘外 + x<331 的左侧背景掩膜（避开圆盘抗锯齿边缘）
    yy, xx = np.mgrid[0:H, 0:W]
    left_bg = (xx < zone) & (((xx - dcx) ** 2 + (yy - dcy) ** 2) > (rr + 3.0) ** 2)
    assert int(left_bg.sum()) > 40000

    cov_a = TMP / "cover_warm.png"
    cov_b = TMP / "cover_cool.png"
    Image.new("RGB", (240, 240), (205, 55, 35)).save(cov_a)
    Image.new("RGB", (240, 240), (35, 95, 200)).save(cov_b)

    palettes = [
        dict(audio_palette="gradient", audio_color="#5500FF", audio_color2="#AA0000"),
        dict(audio_palette="gradient", audio_color="#00AA88", audio_color2="#0044FF"),
        dict(audio_palette="gradient"),      # 默认配色
        dict(audio_palette="solid", audio_color="#FF3366"),
    ]
    covers = ["", str(cov_a), str(cov_b)]
    imgs = {}
    for pi, pkw in enumerate(palettes):
        for ci, cov in enumerate(covers):
            cfg = V13.src_cfg(lyrics_font="yahei", lyrics_cover="on", **pkw)
            st = V13.lstate(cover=cov, pos=56.0, playing=False)
            imgs[(pi, ci)] = np.asarray(render_lyrics(st, cfg, t=1.0))

    base = imgs[(0, 0)]
    for key, arr in imgs.items():
        if key == (0, 0):
            continue
        dl = np.abs(arr[left_bg].astype(np.int16) - base[left_bg].astype(np.int16))
        assert int((dl.max(axis=1) > 2).sum()) > 500, ("碟片区背景未按配色/封面混色", key, int(dl.max()))
    print("[ok] 4 组配色 × 3 种封面(%d 组合)：碟片区(x<331 且圆盘外) 随配色/封面混色（R30 全幅）"
          % len(imgs))

    # 歌词区随配色与封面变化
    right = (xx >= zone)
    _, mx_pal, pct_pal = diff_stats(imgs[(1, 0)][right], imgs[(0, 0)][right])
    assert pct_pal > 30.0 and mx_pal > 5, (pct_pal, mx_pal)
    _, mx_cov, pct_cov = diff_stats(imgs[(0, 1)][right], imgs[(0, 0)][right])
    assert pct_cov > 5.0 and mx_cov > 5, (pct_cov, mx_cov)
    _, mx_ab, pct_ab = diff_stats(imgs[(0, 1)][right], imgs[(0, 2)][right])
    assert pct_ab > 5.0 and mx_ab > 5, (pct_ab, mx_ab)
    print("[ok] 歌词区(x≥331)随配色变化 %.1f%% 像素 / 随封面变化 %.1f%% / 冷暖封面差 %.1f%%"
          % (pct_pal, pct_cov, pct_ab))

    # 无分区硬边：zone 边界列均值跳变很小，全幅平滑混色
    col_base = base.mean(axis=(0, 2))
    col_pal = imgs[(1, 0)].mean(axis=(0, 2))
    dcol = col_pal - col_base
    assert abs(dcol[zone] - dcol[zone - 1]) <= 2.0, (dcol[zone - 1], dcol[zone])
    # 全幅混色：碟片区（x<zone）也随配色变化，但泛光权重比歌词区弱，故阈值放低到 >0.2
    assert float(dcol[zone]) > 0.5 and float(dcol[zone - 100]) > 0.2, (dcol[zone - 100], dcol[zone])
    print("[ok] 无分区硬边：x=%d 列均值差 %.3f（边界跳变 %.3f），x=%d 处 %.2f（全幅混色）"
          % (zone, dcol[zone], abs(dcol[zone] - dcol[zone - 1]), zone - 100, dcol[zone - 100]))

    # 圆盘几何不回归（与 R15 同源）：左/上/下三边等宽 32.4，右缘 dcx+R=327.6 < zone 331
    R = float(geom["R"])
    left = geom["dcx"] - R
    top = geom["dcy"] - R
    bottom = H - geom["dcy"] - R
    right = geom["dcx"] + R
    assert abs(left - top) < 0.5 and abs(left - bottom) < 0.5, (left, top, bottom)
    assert abs(left - 32.4) < 0.1 and abs(right - 327.6) < 0.1 and right < geom["zone"], (left, right)
    contrast = None
    # 以当前行亮白文字 vs 歌词区背景带计算 WCAG 对比度分位
    cur_rgb = np.array([246.0, 248.0, 252.0])

    def _lin(c):
        c = c / 255.0
        return np.where(c <= 0.04045, c / 12.92, ((c + 0.055) / 1.055) ** 2.4)

    def _lum(rgb):
        return 0.2126 * _lin(rgb[..., 0]) + 0.7152 * _lin(rgb[..., 1]) + 0.0722 * _lin(rgb[..., 2])
    lf = float(_lum(cur_rgb[None, None, :])[0, 0])
    vals = []
    for key in ((0, 0), (1, 0), (0, 1), (0, 2)):
        arr = imgs[key]
        # 与 verify_r9 同源：仅歌词区，取「文字背板」暗像素（max 通道<120）排除白字与抗锯齿边缘
        band = arr[40:260, zone + 8:W - 8].reshape(-1, 3).astype(np.float32)
        bg = band[band.max(axis=1) < 120.0]
        assert bg.shape[0] > 2000, (key, bg.shape)
        lb = _lum(bg)
        vals.append((float(np.percentile(lb, 95)), float(np.percentile(lb, 99))))
    bg95 = max(v[0] for v in vals)
    bg99 = max(v[1] for v in vals)
    c95 = (lf + 0.05) / (bg95 + 0.05)
    c99 = (lf + 0.05) / (bg99 + 0.05)
    contrast = (c95, c99)
    assert c95 >= 5.5 and c99 >= 5.0, contrast
    print("[ok] 圆盘几何 zone=%d / 右缘%.1f<331 不回归；歌词区对比度 p95=%.2f(≥5.5) p99=%.2f(≥5.0)"
          % (zone, 327.6, c95, c99))


# ═════════════════════════════ 3.1 轻点/滚动不误判 ════════════════════════
def check_touch_scroll_fix():
    print("\n== 3.1 轻点抖动/双击与同句滚动不 seek ==")
    import verify_r13 as R13
    assert T.SWIPE_START <= T.TAP_SLOP, (T.SWIPE_START, T.TAP_SLOP)

    # 单次点击：竖向抖动 12~15px（仍在 TAP_SLOP=16 内）不进入 lyrics_scroll
    for dy in (12.0, 14.0, 15.0):
        mon = R13.new_mon(lines_n=14, base=5)
        acts = []
        t = 10.0
        acts += R13.feed(mon, [(R13.lrep(600, 180), t)])
        acts += R13.feed(mon, [(R13.lrep(600, 180 - dy), t + 0.04)])
        acts += R13.feed(mon, [(R13.REL, t + 0.08)])
        assert not any(a["type"] == "lyrics_scroll" for a in acts), (dy, acts)
        assert mon.engine._tap_prev_t is not None, (dy, mon.stats)
        assert mon.stats["play_pauses"] == 0
    # 两次带 14px 竖向抖动轻点（间隔 0.2s）→ 仍正常配对成 media_toggle 一次
    mon = R13.new_mon(lines_n=14, base=5)
    acts = []
    for i, t0 in enumerate((10.0, 10.2)):
        acts += R13.feed(mon, [(R13.lrep(602, 180), t0),
                               (R13.lrep(600, 166), t0 + 0.04),
                               (R13.REL, t0 + 0.08)])
    mt = [a for a in acts if a["type"] == "media_toggle"]
    assert len(mt) == 1 and not any(a["type"] == "lyrics_scroll" for a in acts), acts
    assert mon.stats["play_pauses"] == 1
    print("[ok] 轻点 12/14/15px 竖向抖动不滚动；两次 14px 抖动轻点成功配对 1 次 media_toggle")

    # 18px（>16）进入滚动 begin（阈值语义保持）
    mon = R13.new_mon(lines_n=14, base=5)
    acts, _ = R13.swipe(mon, [(600, 180), (600, 162)])
    assert any(a["type"] == "lyrics_scroll" and a["phase"] == "begin" for a in acts), acts
    print("[ok] 18px(>16) 正常进入 lyrics_scroll（regression）")

    # 同句滚动 end（idx==base, |delta|<0.5）不发起 seek、不写 seek_override，只结束拖动
    ctrl = R13.FakeScrollCtrl(cur={"pos": 50.0, "dur": R13.DUR})
    h = R13._handler_scroll(ctrl)
    h.apply([R13._sact("begin", 0.3)], now=100.1)
    assert ctrl.calls == [] and h.seeks == 0
    h.apply([R13._sact("end", 0.3)], now=100.2)
    assert ctrl.calls == [], ctrl.calls
    assert h.seeks == 0 and h.seek_log == [] and h.seek_override is None
    assert h.scroll_skips == 1 and h.last_scroll_skip == "same_line"
    fb = h.feedback.state(100.2)["seek"]
    assert fb["dragging"] is False and fb["scroll_pos"] is None
    # 跨过半行 delta=0.6 → 真正换行 seek 一次
    ctrl2 = R13.FakeScrollCtrl(cur={"pos": 50.0, "dur": R13.DUR})
    h2 = R13._handler_scroll(ctrl2)
    h2.apply([R13._sact("begin", 0.6), R13._sact("end", 0.6)], now=101.0)
    assert len(ctrl2.calls) == 1 and h2.seeks == 1 and h2.seek_override is not None
    print("[ok] 同句 delta=0.3 滚动不 seek/不写 override（skip=same_line），delta=0.6 正常 seek 1 次")


# ═════════════════════════════ 3.2 暂停/恢复进度连续 ═══════════════════════
class _FakeMediaMon(L.LyricsMonitor):
    pass


def _make_progress_mon():
    cfg = default_config()
    cfg["lyrics_online"] = False
    mon = L.LyricsMonitor(cfg)
    cur = {"media": None, "build_sleep": 0.0}

    def _read():
        media = cur["media"]
        if callable(media):
            return media()
        return dict(media) if media is not None else None
    mon._read_media = _read
    return mon, cur


def _fake_build(media, cfg, pos_override=None, **kw):
    return L.make_state("ok", track={"title": media["title"], "artist": media["artist"]},
                        lines=[{"t": 0.0, "text": "第一句"}, {"t": 10.0, "text": "第二句"}],
                        synced=True, pos=float(pos_override or 0.0),
                        duration=float(media.get("duration") or 120.0),
                        playing=bool(media.get("playing")), source="test", online=False)


def check_progress_continuity():
    print("\n== 3.2 暂停/恢复进度连续 + _pos_ts 采样时刻 + 轮询加速 + 切行阈值 ==")
    assert L.POLL_INTERVAL <= 0.3, L.POLL_INTERVAL
    orig_build = L.build_state_from_media
    L.build_state_from_media = _fake_build
    try:
        mon, cur = _make_progress_mon()
        base = {"title": "测试歌曲", "artist": "歌手", "album": "", "app": "cloudmusic",
                "duration": 120.0, "cover": ""}
        # 播放中 pos=10.0；然后把上轮 _pos_ts 拨到 0.5s 前模拟已外推 0.5s（显示 10.5）
        cur["media"] = dict(base, pos=10.0, playing=True)
        mon.poll_once()
        with mon._lock:
            mon._state["_pos_ts"] = time.time() - 0.5
        prev_disp = 10.5
        # 暂停事件到达：elog 暂停点 10.2 略小于显示进度 10.5（差 0.3 ≤ 容差）→ 锚定 10.5 不回退
        cur["media"] = dict(base, pos=10.2, playing=False)
        mon.poll_once()
        st = mon._state
        assert not st["playing"] and st["pos"] >= prev_disp - 0.03, st["pos"]
        anchored = st["pos"]
        # 持续暂停：下一轮 elog 仍 10.2，不得回退到 10.2
        cur["media"] = dict(base, pos=10.2, playing=False)
        mon.poll_once()
        st = mon._state
        assert st["pos"] >= anchored - 0.02, (st["pos"], anchored)
        snap_paused = mon.snapshot()
        assert abs(snap_paused["pos"] - st["pos"]) < 1e-6, "暂停 snapshot 不应外推"
        # 恢复播放：elog 10.3 与冻结 10.5 差 0.2 → 从冻结位置连续前进，不前跳/回跳
        cur["media"] = dict(base, pos=10.3, playing=True)
        mon.poll_once()
        st = mon._state
        assert st["playing"] and abs(st["pos"] - anchored) <= 0.25, (st["pos"], anchored)
        snap = mon.snapshot()
        assert anchored - 0.01 <= snap["pos"] <= anchored + 0.15, (snap["pos"], anchored)
        # 大幅回退/seek（>0.75s）仍允许跳转
        cur["media"] = dict(base, pos=4.0, playing=False)
        mon.poll_once()
        assert abs(mon._state["pos"] - 4.0) < 0.05, mon._state["pos"]
        print("[ok] 暂停 10.5/elog 10.2 → 锚定 %.2f 不回退；持续暂停不回退；恢复从 %.2f 连续；"
              "大幅 seek 4.0 正常" % (anchored, snap["pos"]))

        # _pos_ts 取实际采样到 pos 的时刻（_read_media 之后），而非 poll 开始时刻
        mon2, cur2 = _make_progress_mon()

        def _slow_read():
            time.sleep(0.08)
            return dict(base, pos=10.0, playing=True)
        cur2["media"] = _slow_read
        orig_b = L.build_state_from_media

        def _slow_build(media, cfg, pos_override=None, **kw):
            time.sleep(0.12)
            return orig_b(media, cfg, pos_override=pos_override, **kw)
        L.build_state_from_media = _slow_build
        t0 = time.time()
        snap2 = mon2.poll_once()
        t1 = time.time()
        stamp = None
        with mon2._lock:
            stamp = mon2._state.get("_pos_ts")
        assert stamp is not None
        # 采样发生在 ~t0+0.08，build 结束在 ~t0+0.20；_pos_ts 不能是 poll 开始 t0
        assert stamp >= t0 + 0.05, (stamp - t0)
        assert stamp <= t1 - 0.05, (t1 - stamp)
        # snapshot pos 外推仅约 build 耗时 0.12s；绝不超过 poll 总耗时对应的 0.2s
        advanced = float(snap2["pos"]) - 10.0
        assert 0.05 <= advanced <= 0.19, advanced
        print("[ok] _pos_ts 采样时刻=%.3fs（read=0.08/build=0.12，总耗时=%.3fs），"
              "snapshot 外推 %.3fs 无过冲" % (stamp - t0, t1 - t0, advanced))
        L.build_state_from_media = orig_b

        # 轮询频率/CPU：0.3s 间隔下每轮开销实测；投影单核占比
        mon3, cur3 = _make_progress_mon()
        cur3["media"] = dict(base, pos=10.0, playing=True)
        for _ in range(10):
            mon3.poll_once()
        ts = []
        for _ in range(200):
            t = time.perf_counter()
            mon3.poll_once()
            ts.append((time.perf_counter() - t) * 1000.0)
        med = sorted(ts)[100]
        proj = med * (1.0 / L.POLL_INTERVAL) / 10.0  # ms/s -> % of one core
        assert med < 3.0 and proj < 1.0, (med, proj)
        print("[ok] POLL_INTERVAL=%.2fs（原 0.6s）；poll_once 假媒体 median=%.3fms，"
              "投影单核开销≈%.3f%%" % (L.POLL_INTERVAL, med, proj))
    finally:
        L.build_state_from_media = orig_build


def check_lyrics_transition_suppression():
    print("\n== 3.2b 小幅回跳不触发歌词切行动画 ==")
    lines = [{"t": 0.0, "text": "第零句"}, {"t": 10.0, "text": "第一句"},
             {"t": 20.0, "text": "第二句"}, {"t": 30.0, "text": "第三句"}]
    cfg = V13.src_cfg(lyrics_font="yahei", lyrics_cover="off")
    vz = V.LyricsVisualizer(variant="v1")
    st = V13.lstate(cover="", pos=10.2, lines=lines, playing=True)
    vz.render(W, H, st, V13.SNAP, cfg, 1.0)
    assert vz._idx == 1
    # 小幅回跳 0.4s 跨到上一行：保持当前行，不触发 _tw / seek 动画
    st2 = dict(st, pos=9.8)
    vz.render(W, H, st2, V13.SNAP, cfg, 1.05)
    assert vz._idx == 1 and vz._tw is None, (vz._idx, vz._tw)
    # 大幅回退 5.5s：正常触发 seek 动画（inout）
    st3 = dict(st, pos=4.5)
    vz.render(W, H, st3, V13.SNAP, cfg, 1.10)
    assert vz._idx == 0 and vz._tw is not None and vz._tw["ease"] == "inout", vz._tw
    # 正常前进跨行仍触发 advance 动画
    vz2 = V.LyricsVisualizer(variant="v1")
    vz2.render(W, H, st, V13.SNAP, cfg, 1.0)
    vz2.render(W, H, dict(st, pos=20.2), V13.SNAP, cfg, 1.05)
    assert vz2._idx == 2 and vz2._tw is not None and vz2._tw["ease"] == "out", vz2._tw
    print("[ok] 回跳 0.4s 跨行：保持 idx=1/_tw=None；回退 5.5s：idx=0/inout；前进跨行：advance")


# ═════════════════════════════ 3.3 媒体键可靠 ═══════════════════════════════
class _FakeUser32:
    def __init__(self, send_result=2, has_send=True, raise_send=False, raise_key=False,
                 has_post=False, post_ret=True):
        self.send_result = send_result
        self.has_send = has_send
        self.raise_send = raise_send
        self.raise_key = raise_key
        self.has_post = has_post
        self.post_ret = post_ret
        self.send_calls = []
        self.map_calls = []
        self.key_calls = []
        self.post_calls = []
        if has_send:
            self.SendInput = self._send_input
        if has_post:
            self.PostMessageW = self._post

    def MapVirtualKeyW(self, vk, typ):
        self.map_calls.append((int(vk), int(typ)))
        return 0xE21

    def _send_input(self, n, p_input, cb):
        if self.raise_send:
            raise RuntimeError("sendinput boom")
        arr = ctypes.cast(p_input, ctypes.POINTER(T.INPUT))
        seq = []
        for i in range(int(n)):
            seq.append((int(arr[i].type), int(arr[i].ki.wVk), int(arr[i].ki.wScan),
                        int(arr[i].ki.dwFlags)))
        self.send_calls.append((int(n), int(cb), seq))
        return self.send_result

    def keybd_event(self, vk, scan, flags, extra):
        if self.raise_key:
            raise RuntimeError("key boom")
        self.key_calls.append((int(vk), int(scan), int(flags), int(extra)))

    def _post(self, hwnd, msg, wp, lp):
        self.post_calls.append((int(hwnd), int(msg), int(wp), int(lp)))
        return self.post_ret


def check_sendinput_and_fallback():
    print("\n== 3.3 媒体键 SendInput / 回退 / WM_APPCOMMAND 备选 ==")
    orig_load = T._load_win
    orig_enum = T._enum_cloudmusic_windows
    try:
        u = _FakeUser32(send_result=2)
        T._load_win = lambda: {"user32": u}
        assert T.send_play_pause_key() is True
        assert u.map_calls == [(T.VK_MEDIA_PLAY_PAUSE, T.MAPVK_VK_TO_VSC)], u.map_calls
        assert len(u.send_calls) == 1 and u.key_calls == []
        n, cb, seq = u.send_calls[0]
        assert n == 2 and cb == ctypes.sizeof(T.INPUT) and cb == 40, (n, cb)
        assert seq == [(1, 0xB3, 0xE21, 1), (1, 0xB3, 0xE21, 3)], seq
        print("[ok] SendInput 序列：2×INPUT(%dB) VK=0xB3 scan=0xE21 flags=[EXTENDED,EXTENDED|KEYUP]"
              % cb)

        # SendInput 返回 0/异常 → 回退 keybd_event
        for kw in (dict(send_result=0), dict(raise_send=True), dict(has_send=False)):
            u2 = _FakeUser32(**kw)
            T._load_win = lambda u2=u2: {"user32": u2}
            assert T.send_play_pause_key() is True, kw
            assert [(c[0], c[2]) for c in u2.key_calls] == [(0xB3, 1), (0xB3, 3)], (kw, u2.key_calls)
        print("[ok] SendInput 返回 0 / 异常 / 不可用 → 回退 keybd_event（按下+抬起）")

        # 失败安全：_load_win 失败、全部发送异常 → False
        T._load_win = lambda: None
        assert T.send_play_pause_key() is False
        u3 = _FakeUser32(raise_send=True, raise_key=True)
        T._load_win = lambda: {"user32": u3}
        assert T.send_play_pause_key() is False
        print("[ok] _load_win 失败 / SendInput+keybd 全异常 → 安全返回 False")

        # WM_APPCOMMAND 备选：仅投递到网易云窗口
        up = _FakeUser32(has_post=True, post_ret=True)
        T._load_win = lambda: {"user32": up}
        T._enum_cloudmusic_windows = lambda: [12345]
        assert T.send_play_pause_fallback() is True
        assert up.post_calls == [(12345, 0x0319, 0, 14 << 16)], up.post_calls
        T._enum_cloudmusic_windows = lambda: []
        assert T.send_play_pause_fallback() is False
        T._enum_cloudmusic_windows = lambda: [12345]
        up.post_ret = False
        assert T.send_play_pause_fallback() is False
        print("[ok] 备选：PostMessageW(hwnd, WM_APPCOMMAND=0x0319, 0, APPCOMMAND_MEDIA_PLAY_PAUSE<<16)；"
              "无窗口/投递失败返回 False")
    finally:
        T._load_win = orig_load
        T._enum_cloudmusic_windows = orig_enum


class _PlayState:
    def __init__(self, playing=True):
        self.playing = playing

    def toggle(self, fail=False, raise_exc=False):
        if raise_exc:
            raise RuntimeError("toggle boom")
        if fail:
            return False
        self.playing = not self.playing
        return True


def check_media_toggle_confirm():
    print("\n== 3.3 媒体键防抖 / 效果确认 / 重试 / 失败安全（fake toggle/state） ==")
    vol = V13.FakeVolume(0.5)
    media = V13.FakeMedia()

    # 防抖：300ms 内重复 media_toggle 只执行一次并记 ignored
    ps = _PlayState(True)
    calls = []

    def toggle_deb():
        calls.append(1)
        return ps.toggle()
    h = T.TouchActionHandler(volume=vol, media_fn=media, toggle_fn=toggle_deb,
                             state_fn=lambda: ps.playing, confirm_timeout=0.12,
                             confirm_poll=0.01)
    h.apply([{"type": "media_toggle"}], now=1.00)
    h.apply([{"type": "media_toggle"}], now=1.10)
    assert len(calls) == 1 and h.play_pauses == 1 and h.ignored_toggles == 1
    assert h.play_pause_log[-1]["ignored"] is True and h.play_pause_log[-1]["reason"] == "debounce"
    h.wait_play_pause_confirm()
    assert h.play_pause_log[0]["confirmed"] is True and h.play_pause_log[0]["attempts"] == 1
    assert h.play_pause_log[0]["reason"] == "state_changed"
    h.apply([{"type": "media_toggle"}], now=1.31)
    assert len(calls) == 2, "超过 300ms 应再次执行"
    h.wait_play_pause_confirm()
    print("[ok] 防抖：1.00s/1.10s 两次仅执行 1 次 + ignored；1.31s 可再次执行；确认 state_changed")

    # 第二次才生效 → 自动重试一次（attempts=2, retry_confirmed）
    ps2 = _PlayState(True)
    c2 = []

    def toggle_second():
        c2.append(1)
        if len(c2) >= 2:
            ps2.playing = not ps2.playing
        return True
    h2 = T.TouchActionHandler(volume=vol, media_fn=media, toggle_fn=toggle_second,
                              state_fn=lambda: ps2.playing, confirm_timeout=0.10,
                              confirm_poll=0.01)
    h2.apply([{"type": "media_toggle"}], now=2.0)
    h2.wait_play_pause_confirm(timeout=2.0)
    e2 = h2.play_pause_log[-1]
    assert len(c2) == 2 and e2["attempts"] == 2 and e2["confirmed"] is True, (len(c2), e2)
    assert e2["reason"] == "retry_confirmed" and e2["ok"] is True and e2["done"] is True
    print("[ok] 首次未确认 → 重试一次成功：attempts=2 confirmed=True reason=retry_confirmed")

    # 首选不生效 → 备选 fallback_fn 生效（WM_APPCOMMAND 路径，测试用 fake）
    ps3 = _PlayState(True)
    fb_calls = []

    def toggle_noop():
        return True

    def fallback_toggle():
        fb_calls.append(1)
        ps3.playing = not ps3.playing
        return True
    h3 = T.TouchActionHandler(volume=vol, media_fn=media, toggle_fn=toggle_noop,
                              state_fn=lambda: ps3.playing, fallback_fn=fallback_toggle,
                              confirm_timeout=0.10, confirm_poll=0.01)
    h3.apply([{"type": "media_toggle"}], now=3.0)
    h3.wait_play_pause_confirm(timeout=2.0)
    e3 = h3.play_pause_log[-1]
    assert len(fb_calls) == 1 and e3["fallback_used"] is True and e3["attempts"] == 2
    assert e3["confirmed"] is True and e3["reason"] == "fallback_confirmed", e3
    print("[ok] 首选媒体键未生效 → 备选 fallback 生效：fallback_used=True confirmed=True")

    # 两次都失败：confirmed=False attempts=2，不乐观改界面，记录原因/错误
    ps4 = _PlayState(True)
    h4 = T.TouchActionHandler(volume=vol, media_fn=media, toggle_fn=lambda: True,
                              state_fn=lambda: ps4.playing, confirm_timeout=0.08,
                              confirm_poll=0.01)
    h4.apply([{"type": "media_toggle"}], now=4.0)
    h4.wait_play_pause_confirm(timeout=2.0)
    e4 = h4.play_pause_log[-1]
    assert e4["confirmed"] is False and e4["attempts"] == 2 and e4["reason"] == "not_switched", e4
    assert ps4.playing is True, "不得乐观修改播放状态"
    assert "play_pause_unconfirmed" in (h4.last_error or "")
    # toggle 抛异常 + 无状态源：不崩，ok=False；不真实发送
    h5 = T.TouchActionHandler(volume=vol, media_fn=media,
                              toggle_fn=lambda: (_ for _ in ()).throw(RuntimeError("boom")))
    h5.apply([{"type": "media_toggle"}], now=5.0)
    e5 = h5.play_pause_log[-1]
    assert e5["ok"] is False and e5["reason"] == "send_failed" and e5["attempts"] == 1
    assert h5.play_pauses == 1
    print("[ok] 两次都未切换：confirmed=False attempts=2 reason=not_switched，状态保持真实不变；"
          "异常/无状态源安全")

    # 无状态来源（旧调用）：只记发送结果不盲重试，旧字段 ok/t 兼容
    h6 = T.TouchActionHandler(volume=vol, media_fn=media, toggle_fn=lambda: True)
    h6.apply([{"type": "media_toggle"}], now=6.0)
    e6 = h6.play_pause_log[-1]
    assert e6["ok"] is True and e6["t"] == 6.0 and e6["reason"] == "no_state"
    assert e6["confirmed"] is False and e6["attempts"] == 1 and e6["done"] is True
    print("[ok] 无真实状态源：log ok/t 兼容、confirmed=False reason=no_state，不盲重试")


# ═════════════════════════════ 主入口 ═══════════════════════════════════════
def main():
    t0 = time.perf_counter()
    check_korean_font_fallback()
    check_background_isolation()
    check_touch_scroll_fix()
    check_progress_continuity()
    check_lyrics_transition_suppression()
    check_sendinput_and_fallback()
    check_media_toggle_confirm()
    print("\nALL R29 CHECKS PASSED (%.1fs)" % (time.perf_counter() - t0))


if __name__ == "__main__":
    main()
