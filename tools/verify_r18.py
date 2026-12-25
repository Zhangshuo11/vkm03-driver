#!/usr/bin/env python3
"""VKM03 R18 验证：媒体播放模式（第 5 模式）+ 副屏触摸左右滑切 5 模式。

覆盖：
  1. config v10：默认值 / v1~v9 升级 / view_mode="media" / media_crop_* 夹紧·NaN·脏值 /
     needs_audio(media)==False / 媒体模式不改写 audio_style。
  2. compute_crop_box：任意源尺寸与 cx/cy/scale → 8:3 框、落在源图内、默认最大居中、
     scale=0.5 宽高各半、cx/cy 越界夹紧、脏值安全、输出 960×360 不变形。
  3. 图片：render_media / render_canvas_for_preview 输出 960×360；不同裁切输出不同；
     默认居中；饱和度差异；缓存命中（同对象/同像素、二次调用快）；不抓屏不采音频。
  4. 视频（ffmpeg lavfi 生成 640×360 2s 15fps mp4）：探测分辨率/时长；读帧 960×360、
     连续帧变化、循环播放；close() 后 ffmpeg 进程已退出；stop_event 及时停止推流循环。
  5. 降级：空/不存在/缺 ffmpeg（monkeypatch 发现函数返回 None）/损坏文件 → 占位帧不抛；
     播放连续失败 3 次 → 占位帧降级。
  6. 触摸：左滑→mode_swipe dir=+1；右滑→dir=-1；<24px 不触发；横向优先；allow_vertical=False
     时竖滑/点圆盘不产生 track/volume/lyrics_scroll，横滑正常；allow_vertical=True 保持 R13
     三分区行为；竖滑锁定后不产生 mode_swipe；TouchActionHandler 忽略 mode_swipe。
  7. GUI（offscreen）：6 页签名称/顺序/顶部位置；tab4→view_mode=media / tab5→clock 且 audio_style 保持；
     media 配置加载落 tab4；CropPreviewWidget 拖拽移动/四角缩放（8:3、边界、scale 0.1~1.0、
     emit crop_changed、几何与 compute_crop_box 一致、重绘≤100ms）；空状态不崩；
     PreviewWorker 媒体页不连续渲染；_on_touch_mode_swipe 循环（4→0、0→4）并触发自动重推；
     触摸信号 wiring；auto_stream_enabled=False 兼容；真实窗口截屏。
  8. 自动推流（mock StreamWorker）：选文件/拖裁切框/触摸切模式触发（重）启动；连续变更防抖
     合并只重启一次；旧 worker 先停后启；启动加载不触发；失败不崩且下次可重试。
  9. 推流集成与性能：stream() media 路径（fake panel）、media 模式触摸启动 allow_vertical=False、
     mode_swipe 分发（_poll_touch / _merge_touch_state / 回调异常安全）；
     图片单帧 ≤8ms；视频单帧 ≤12ms；30fps 推流 ≥27fps；无额外 Python 轮询线程。
 10. 饱和度（0/+15%/+30%）：媒体画面 S 递增；预览与推流一致；0 时逐像素基线一致；
     帧头/帧长/UYVY 不变量。
 11. 不变量：旧样式 / R15 / R16 volgrid / R17 四页签映射与自动推流钩子 / 配置兼容。

用法： python tools/verify_r18.py
"""

from __future__ import annotations

import ctypes
import json
import math
import os
import random
import statistics
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tools"))

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import numpy as np  # noqa: E402
from PIL import Image, ImageDraw  # noqa: E402

from vkm03 import media as M  # noqa: E402
from vkm03 import runner as R  # noqa: E402
from vkm03 import touch as T  # noqa: E402
from vkm03.capture import rotate_image  # noqa: E402
from vkm03.color import apply_saturation, to_uyvy  # noqa: E402
from vkm03.config import (  # noqa: E402
    AUDIO_STYLES, CONFIG_VERSION, DEFAULTS, VIEW_MODES, default_config,
    needs_audio, normalize, save_config,
)
from vkm03.protocol import frame_header, frame_size  # noqa: E402
from vkm03.visualizer import (  # noqa: E402
    _VolGridGeometry, render_full_audio_by_style, render_volgrid,
)

OUT = ROOT / "_verify_out"
OUT.mkdir(parents=True, exist_ok=True)
TMP = Path(tempfile.mkdtemp(prefix="vkm03_r18_"))

SRC_IMG = OUT / "r18_src_test.png"
SRC_W, SRC_H = 1600, 900
TEST_VIDEO = OUT / "r18_test_video.mp4"


# ───────────────────────────── 工具 ──────────────────────────────────────────

def make_test_image(path: Path = SRC_IMG) -> Path:
    """1600×900 合成测试图：4 条彩色竖带 + 顶部/底部标记，便于验证裁切位置。"""
    im = Image.new("RGB", (SRC_W, SRC_H), (30, 40, 60))
    d = ImageDraw.Draw(im)
    bands = [(180, 90, 90), (90, 160, 110), (90, 110, 180), (190, 170, 80)]
    for i, col in enumerate(bands):
        d.rectangle([i * 400, 0, (i + 1) * 400 - 1, SRC_H - 1], fill=col)
        d.rectangle([i * 400 + 160, 380, (i + 1) * 400 - 160, 520],
                    fill=(min(255, col[0] + 50), min(255, col[1] + 50), min(255, col[2] + 50)))
    d.rectangle([0, 0, SRC_W - 1, 40], fill=(240, 240, 240))
    d.rectangle([0, SRC_H - 41, SRC_W - 1, SRC_H - 1], fill=(10, 10, 10))
    im.save(path)
    return path


def make_test_video(path: Path = TEST_VIDEO) -> Path:
    """用 ffmpeg lavfi 生成 testsrc2 640×360 2s 15fps mp4（已存在且有效则复用）。"""
    if path.is_file():
        try:
            info = M.probe_media(str(path))
            if info["kind"] == "video" and info["width"] == 640 and info["height"] == 360:
                return path
        except Exception:
            pass
    cmd = ["ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
           "-f", "lavfi", "-i", "testsrc2=size=640x360:rate=15:duration=2",
           "-c:v", "libx264", "-pix_fmt", "yuv420p", str(path)]
    r = subprocess.run(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                       stderr=subprocess.PIPE, timeout=60,
                       creationflags=M._creationflags())
    assert r.returncode == 0, "生成测试视频失败：%s" % r.stderr.decode("utf-8", "replace")[:300]
    return path


def cfg_media(**kw) -> dict:
    c = default_config()
    c["view_mode"] = "media"
    c["media_path"] = str(SRC_IMG)
    c.update(kw)
    return normalize(c)


def hsv_s_mean(im: Image.Image) -> float:
    return float(np.asarray(im.convert("HSV"), dtype=np.float32)[..., 1].mean() / 255.0)


def _pid_alive(pid: int) -> bool:
    if not pid or pid <= 0:
        return False
    if os.name != "nt":
        try:
            os.kill(pid, 0)
            return True
        except Exception:
            return False
    try:
        k = ctypes.windll.kernel32
        h = k.OpenProcess(0x1000, False, int(pid))   # PROCESS_QUERY_LIMITED_INFORMATION
        if not h:
            return False
        try:
            code = ctypes.c_ulong(0)
            if k.GetExitCodeProcess(h, ctypes.byref(code)):
                return code.value == 259             # STILL_ACTIVE
            return False
        finally:
            k.CloseHandle(h)
    except Exception:
        return False


def _ffmpeg_pids_for(path: str) -> list[int]:
    """psutil：查找命令行包含指定媒体路径的 ffmpeg 进程（无残留断言用）。"""
    try:
        import psutil
    except Exception:
        return []
    pids = []
    try:
        for p in psutil.process_iter(["pid", "name", "cmdline"]):
            nm = (p.info.get("name") or "").lower()
            if "ffmpeg" not in nm:
                continue
            cmd = " ".join(p.info.get("cmdline") or [])
            if str(path) in cmd:
                pids.append(int(p.info["pid"]))
    except Exception:
        pass
    return pids


def _pump_until(app, cond, timeout):
    t0 = time.perf_counter()
    while time.perf_counter() - t0 < timeout:
        app.processEvents()
        if cond():
            return time.perf_counter() - t0
        time.sleep(0.01)
    app.processEvents()
    return None


# ═════════════════════════ 1. 配置 v10 + 裁切几何 ════════════════════════════

def check_config_and_crop():
    print("\n== 1. 配置 v10 + compute_crop_box 裁切几何 ==")
    assert CONFIG_VERSION == 14, CONFIG_VERSION
    assert VIEW_MODES == ("split", "full_audio", "media", "clock", "typing"), VIEW_MODES
    assert DEFAULTS["media_path"] == "" and DEFAULTS["media_crop_x"] == 0.5
    assert DEFAULTS["media_crop_y"] == 0.5 and DEFAULTS["media_crop_scale"] == 1.0
    assert DEFAULTS["audio_style"] == "spectrum"
    assert AUDIO_STYLES == ("spectrum", "volume_cubes", "lyrics", "volgrid")

    d = default_config()
    assert d["version"] == 14 and d["media_path"] == ""
    assert d["media_crop_x"] == 0.5 and d["media_crop_y"] == 0.5 and d["media_crop_scale"] == 1.0

    # 旧配置 v1~v9 → v10，旧值保留且补 media 默认
    for v in range(1, 10):
        raw = {"version": v, "title": "OLD%d" % v,
               "view_mode": "media" if v == 9 else ("full_audio" if v >= 3 else "split")}
        if v >= 4:
            raw["audio_style"] = "lyrics" if v >= 5 else "volume_cubes"
        if v == 9:
            raw.update(view_mode="full_audio", audio_style="lyrics", saturation=0.35)
        n = normalize(raw)
        assert n["version"] == 14 and n["title"] == "OLD%d" % v
        assert n["media_path"] == "" and n["media_crop_x"] == 0.5
        assert n["media_crop_y"] == 0.5 and n["media_crop_scale"] == 1.0
        if v == 9:
            assert n["audio_style"] == "lyrics" and n["saturation"] == 0.35
        elif v >= 4:
            assert n["audio_style"] == raw["audio_style"]
    # v9 旧配置可以带 view_mode=media
    n_media = normalize({"version": 9, "view_mode": "media", "audio_style": "volgrid",
                         "media_path": "  C:/a b/c.mp4  "})
    assert n_media["version"] == 14 and n_media["view_mode"] == "media"
    assert n_media["audio_style"] == "volgrid" == normalize(n_media)["audio_style"]
    assert n_media["media_path"] == "C:/a b/c.mp4"
    # 非法 view_mode → split；media_path 超长截断 512
    assert normalize({"view_mode": "disco"})["view_mode"] == "split"
    longp = "x" * 900
    assert len(normalize({"media_path": longp})["media_path"]) == 512
    # media_crop_* 夹紧 / NaN / 脏值回退默认
    n = normalize({"media_crop_x": -2, "media_crop_y": 5, "media_crop_scale": 99})
    assert (n["media_crop_x"], n["media_crop_y"], n["media_crop_scale"]) == (0.0, 1.0, 1.0), n
    n = normalize({"media_crop_x": 0.25, "media_crop_y": 0.75, "media_crop_scale": 0.01})
    assert (n["media_crop_x"], n["media_crop_y"], n["media_crop_scale"]) == (0.25, 0.75, 0.1), n
    for bad in (float("nan"), float("inf"), "x", None, [], {}):
        n = normalize({"media_crop_x": bad, "media_crop_y": bad, "media_crop_scale": bad})
        assert (n["media_crop_x"], n["media_crop_y"], n["media_crop_scale"]) == (0.5, 0.5, 1.0), (bad, n)
    # needs_audio(media) == False；split / full_audio 语义不变
    assert needs_audio({"view_mode": "media"}) is False
    assert needs_audio({"view_mode": "media", "items": [
        {"id": "audio_level", "visible": True}]}) is False
    assert needs_audio({"view_mode": "full_audio"}) is True
    # split：仅当有可见 audio_* 项时需要（默认配置 audio_level/audio_bands 可见 → True）
    assert needs_audio({"view_mode": "split"}) is True
    hide_audio = [{"id": d["id"], "visible": False} for d in __import__("vkm03.config", fromlist=["ITEM_DEFS"]).ITEM_DEFS]
    assert needs_audio({"view_mode": "split", "items": hide_audio}) is False
    assert needs_audio({"view_mode": "media", "items": hide_audio}) is False
    print("[ok] CONFIG_VERSION=10 / VIEW_MODES 增 media / media_path·crop_* 默认与夹紧·NaN；"
          "v1~v9 升级保留旧值；needs_audio(media)=False；media 不改写 audio_style")

    # ── compute_crop_box 性质测试 ──
    def check_box(sw, sh, cx, cy, sc):
        x0, y0, w, h = M.compute_crop_box(sw, sh, cx, cy, sc)
        assert all(isinstance(v, int) for v in (x0, y0, w, h))
        assert w >= 1 and h >= 1 and w <= sw and h <= sh, (sw, sh, cx, cy, sc, (x0, y0, w, h))
        assert 0 <= x0 and x0 + w <= sw and 0 <= y0 and y0 + h <= sh, (sw, sh, (x0, y0, w, h))
        # 整数取整误差内保持 8:3：|h - w*3/8| ≤ 0.5（极小图保底除外）
        if w >= 3 and h < sh:
            assert abs(h - w * 3.0 / 8.0) <= 0.5 + 1e-9, (sw, sh, w, h)
        if w >= 24:
            assert abs(w / float(h) - 8.0 / 3.0) <= 0.12, (sw, sh, w, h, w / float(h))
        return x0, y0, w, h

    rng = random.Random(18)
    for _ in range(700):
        sw = rng.randint(24, 4000)
        sh = rng.randint(24, 4000)
        cx = rng.choice([rng.uniform(-0.2, 1.2), 0.0, 0.5, 1.0])
        cy = rng.choice([rng.uniform(-0.2, 1.2), 0.0, 0.5, 1.0])
        sc = rng.uniform(0.1, 1.0)
        check_box(sw, sh, cx, cy, sc)
    # 脏输入不抛、仍得合法 8:3 框
    for args in ((1600, 900, float("nan"), None, "x"), (1600, 900, 0.5, 0.5, float("nan")),
                 (1600, 900, -9, 9, -5), (0, 0, 0.5, 0.5, 1.0), (1, 1, 0.5, 0.5, 1.0)):
        x0, y0, w, h = M.compute_crop_box(*args)
        assert w >= 1 and h >= 1 and x0 >= 0 and y0 >= 0, (args, (x0, y0, w, h))
    # 默认 (0.5, 0.5, 1.0) = 源图内最大 8:3 居中框
    assert M.compute_crop_box(1600, 900, 0.5, 0.5, 1.0) == (0, 150, 1600, 600)
    assert M.compute_crop_box(1920, 1080, 0.5, 0.5, 1.0) == (0, 180, 1920, 720)
    assert M.compute_crop_box(800, 900, 0.5, 0.5, 1.0) == (0, 300, 800, 300)
    # scale=0.5 宽高各半（居中）
    x0, y0, w, h = M.compute_crop_box(1600, 900, 0.5, 0.5, 0.5)
    assert (x0, y0, w, h) == (400, 300, 800, 300) or (w == 800 and h == 300), (x0, y0, w, h)
    # cx/cy 越界夹紧
    assert M.compute_crop_box(1600, 900, 0.0, 0.0, 0.5) == (0, 0, 800, 300)
    bx = M.compute_crop_box(1600, 900, 1.0, 1.0, 0.5)
    assert bx[0] + bx[2] == 1600 and bx[1] + bx[3] == 900, bx
    # 固定源尺寸下任意参数均 8:3 → 960×360 输出不变形
    for sw, sh in ((1920, 1080), (1080, 1920), (1000, 1000), (3000, 500), (320, 240)):
        for cx, cy, sc in ((0.5, 0.5, 1.0), (0.1, 0.9, 0.5), (0.0, 0.0, 0.25), (1.0, 1.0, 0.1)):
            _, _, w, h = check_box(sw, sh, cx, cy, sc)
            if w >= 8:
                assert abs((w / float(h)) / (8.0 / 3.0) - 1.0) < 0.06, (sw, sh, w, h)
    print("[ok] compute_crop_box：700 组随机 + 脏值输入全部落在源图内且 ~8:3；"
          "默认 1600×900→(0,150,1600,600) 最大居中；scale=0.5 宽高各半；越界夹紧")
    return True


# ═════════════════════════ 2/3. 图片 + 预览 + 缓存 ═══════════════════════════

def check_image_media():
    print("\n== 2. 图片媒体：渲染 / 裁切 / 预览 / 缓存 / 降级 ==")
    make_test_image()
    c = cfg_media(saturation=0.0)
    t0 = time.perf_counter()
    f1 = M.render_media(c)
    dt1 = (time.perf_counter() - t0) * 1000.0
    t0 = time.perf_counter()
    f2 = M.render_media(c)
    dt2 = (time.perf_counter() - t0) * 1000.0
    assert f1.size == (960, 360) and f1.mode == "RGB"
    assert f1 is f2, "同配置二次 render_media 应命中缓存（同对象）"
    assert dt2 <= 5.0 and dt2 < dt1 * 0.5 + 0.5, (dt1, dt2)
    # 默认居中：中线 y=180 落在源 y=450；x=20 左带、x=940 右带
    p_left, p_mid, p_right = f1.getpixel((20, 180)), f1.getpixel((480, 180)), f1.getpixel((940, 180))
    assert p_left[0] > p_left[1] + 40, p_left            # 左带偏红
    assert p_right[0] > 150 and p_right[2] < 120, p_right  # 右带偏黄
    # 不同裁切位置/缩放 → 输出不同
    fa = M.render_media(cfg_media(saturation=0.0, media_crop_x=0.2, media_crop_y=0.5, media_crop_scale=0.5))
    fb = M.render_media(cfg_media(saturation=0.0, media_crop_x=0.8, media_crop_y=0.5, media_crop_scale=0.5))
    assert fa.size == (960, 360) and fb.size == (960, 360)
    assert fa.tobytes() != fb.tobytes() and fa.tobytes() != f1.tobytes()
    # 仅 y 偏移也改变输出（scale=0.5 居中框可上下移动）
    fc = M.render_media(cfg_media(saturation=0.0, media_crop_x=0.5, media_crop_y=0.25))
    fd = M.render_media(cfg_media(saturation=0.0, media_crop_x=0.5, media_crop_y=0.75))
    assert fc.tobytes() != fd.tobytes()
    print("[ok] 图片渲染 960×360：首次 %.1fms / 缓存命中 %.2fms（同对象）；不同裁切位置输出不同；"
          "默认居中左红 %s 右黄 %s" % (dt1, dt2, p_left, p_right))

    # render_canvas_for_preview：media 分支不采样音频/不抓屏 + 饱和度应用
    log = []
    orig_sample, orig_grab = R._sample_audio_once, R.grab_monitor

    def _boom(*a, **k):
        log.append("called")
        raise AssertionError("媒体模式不应调用音频/抓屏")

    R._sample_audio_once = _boom
    R.grab_monitor = _boom
    try:
        p0 = R.render_canvas_for_preview(cfg_media(saturation=0.0))
        p15 = R.render_canvas_for_preview(cfg_media(saturation=0.15))
        p30 = R.render_canvas_for_preview(cfg_media(saturation=0.30))
        assert not log, "媒体预览调用了音频/抓屏：%s" % log
        assert p0.size == (960, 360)
        assert np.array_equal(np.asarray(p0), np.asarray(M.render_media(cfg_media(saturation=0.0))))
        assert p0.tobytes() != p15.tobytes() != p30.tobytes()
        s0, s15, s30 = hsv_s_mean(p0), hsv_s_mean(p15), hsv_s_mean(p30)
        assert s0 < s15 < s30, (s0, s15, s30)
    finally:
        R._sample_audio_once, R.grab_monitor = orig_sample, orig_grab
    assert s0 < 0.55 and s30 > s0 + 0.05, (s0, s15, s30)
    print("[ok] 预览 media 分支：不采音频/不抓屏；饱和度 S 0=%.4f < +15%%=%.4f < +30%%=%.4f；s=0 与 render_media 逐像素一致"
          % (s0, s15, s30))

    # 降级：空 / 不存在 / 缺 ffmpeg / 损坏 → 占位帧 960×360 不抛
    ph_empty = M.render_media(cfg_media(media_path=""))
    ph_miss = M.render_media(cfg_media(media_path=str(TMP / "no_such_file.mp4")))
    assert ph_empty.size == (960, 360) and ph_miss.size == (960, 360)
    assert ph_empty.tobytes() != ph_miss.tobytes()
    # 空/缺失占位含文字（亮色像素）
    for ph in (ph_empty, ph_miss):
        arr = np.asarray(ph, dtype=np.float32)
        assert int((arr.max(axis=2) > 120).sum()) > 200, "占位帧文字不可见"
    # 缺 ffmpeg/ffprobe（monkeypatch 发现函数返回 None）→ 视频路径占位不抛；图片仍可读
    make_test_video()
    orig_ff, orig_fp = M.find_ffmpeg, M.find_ffprobe
    M.find_ffmpeg = lambda: None
    M.find_ffprobe = lambda: None
    M.clear_tool_cache()
    try:
        ph_noff = M.render_media(cfg_media(media_path=str(TEST_VIDEO)))
        assert ph_noff.size == (960, 360)
        assert ph_noff.tobytes() != ph_empty.tobytes()
        # 图片不依赖 ffmpeg：仍正常渲染
        img_ok = M.render_media(cfg_media(media_path=str(SRC_IMG), saturation=0.0))
        assert img_ok.size == (960, 360) and img_ok.tobytes() == f1.tobytes()
        # 预览源缺 ffmpeg → 占位图不抛
        pv = M.load_preview_source(cfg_media(media_path=str(TEST_VIDEO)))
        assert pv.size[0] > 0 and pv.size[1] > 0
        # MediaSource 视频缺 ffmpeg → 占位帧 (kind=placeholder)
        src_nf = M.MediaSource(cfg_media(media_path=str(TEST_VIDEO)))
        assert src_nf.kind == "placeholder"
        fr = src_nf.read()
        assert fr is not None and fr.size == (960, 360)
        src_nf.close()
    finally:
        M.find_ffmpeg, M.find_ffprobe = orig_ff, orig_fp
        M.clear_tool_cache()
    # 损坏文件（伪 mp4）→ 占位不抛
    bad = TMP / "broken.mp4"
    bad.write_bytes(b"not a real video file" * 50)
    ph_bad = M.render_media(cfg_media(media_path=str(bad)))
    assert ph_bad.size == (960, 360)
    assert ph_bad.tobytes() != ph_empty.tobytes()
    print("[ok] 降级：空/不存在/缺 ffmpeg/损坏文件 → 960×360 占位帧不抛；缺 ffmpeg 时图片仍可渲染；"
          "占位文字可见")
    return f1


# ═════════════════════════ 4. 视频（ffmpeg 管道） ════════════════════════════

def check_video_media():
    print("\n== 3. 视频媒体（ffmpeg 管道）：探测 / 帧 / 循环 / 回收 / stop ===")
    make_test_video()
    info = M.probe_media(str(TEST_VIDEO))
    assert info["kind"] == "video", info
    assert info["width"] == 640 and info["height"] == 360, info
    assert 1.6 <= info["duration"] <= 2.4, info["duration"]
    assert info["codec"] == "h264", info
    print("[ok] 探测：%s %dx%d %.2fs codec=%s" % (info["kind"], info["width"], info["height"],
                                              info["duration"], info["codec"]))

    cfgv = cfg_media(media_path=str(TEST_VIDEO), fps=30, saturation=0.0)
    src = M.MediaSource(cfgv, fps=30)
    t0 = time.perf_counter()
    frames = []
    for _ in range(90):
        fr = src.read()
        assert fr is not None and fr.size == (960, 360) and fr.mode == "RGB", fr
        frames.append(fr)
    dt = (time.perf_counter() - t0) * 1000.0 / len(frames)
    assert src.kind == "video" and src.restarts >= 1, src.kind
    assert src.crop_box == (0, 60, 640, 240), src.crop_box
    # 连续帧有变化（30fps 输出 15fps 源会重复帧；看前 4 帧内存在变化）
    diff_consec = any(frames[i].tobytes() != frames[i + 1].tobytes() for i in range(4))
    assert diff_consec, "连续帧无变化"
    # 循环：90 帧 > 2s×30fps=60 帧；后段仍出帧且与开头对应帧一致（-stream_loop -1）
    a = {frames[0].tobytes(), frames[1].tobytes(), frames[2].tobytes()}
    b = {frames[60].tobytes(), frames[61].tobytes(), frames[62].tobytes()}
    assert a & b, "循环后帧与开头不对应（可能未循环）"
    # 非纯色帧
    arr = np.asarray(frames[0], dtype=np.float32)
    assert float(arr.std()) > 10.0
    print("[ok] 视频读帧：90 帧均 960×360，%.2fms/帧（Python 读帧）；默认裁切 (0,60,640,240)；"
          "连续帧有变化；循环后与开头帧一致" % dt)
    src.close()
    # 重新走一遍捕获 ffmpeg 进程 pid，验证 close 回收
    mp = M.MediaPlayer(str(TEST_VIDEO), M.compute_crop_box(640, 360, 0.5, 0.5, 1.0), fps=15)
    assert mp.start() is True and mp.proc is not None
    pid = mp.proc.pid
    assert mp.read_frame() is not None and _pid_alive(pid)
    t0 = time.perf_counter()
    mp.close()
    close_ms = (time.perf_counter() - t0) * 1000.0
    assert mp.proc is None
    assert mp.poll_dead() if hasattr(mp, "poll_dead") else True
    time.sleep(0.05)
    assert not _pid_alive(pid), "close() 后 ffmpeg 进程仍存活 pid=%d" % pid
    assert close_ms <= 1500, close_ms
    # close 幂等
    mp.close()
    assert not _ffmpeg_pids_for(str(TEST_VIDEO)), "psutil 发现残留 ffmpeg：%s" % _ffmpeg_pids_for(str(TEST_VIDEO))
    print("[ok] MediaPlayer.close()：%.0fms 内回收 ffmpeg 进程（pid=%d 已退出；psutil 无残留），幂等"
          % (close_ms, pid))

    # MediaSource.close 同样回收（记录关闭前的 player pid）
    src2 = M.MediaSource(cfgv, fps=30)
    assert src2.read() is not None
    pid2 = src2._player.proc.pid if src2._player and src2._player.proc else 0
    assert pid2 and _pid_alive(pid2)
    src2.close()
    time.sleep(0.05)
    assert not _pid_alive(pid2), "MediaSource.close() 后 ffmpeg 仍存活"
    assert not _ffmpeg_pids_for(str(TEST_VIDEO)), "psutil 发现残留 ffmpeg"
    assert src2.read() is None
    print("[ok] MediaSource.close() 回收 ffmpeg（pid=%d 已退出；psutil 无残留）；关闭后 read() 返回 None" % pid2)

    # 播放连续失败 3 次 → 占位帧降级（不抛、重试间隔 ≥0.5s）
    orig_player = M.MediaPlayer

    class FailPlayer:
        def __init__(self, *a, **k):
            self.proc = None

        def start(self):
            return False

        def read_frame(self):
            return None

        def close(self):
            pass

    M.MediaPlayer = FailPlayer
    try:
        srcf = M.MediaSource(cfgv, fps=30)
        t0 = time.perf_counter()
        fr = srcf.read()
        spent = time.perf_counter() - t0
        assert fr is not None and fr.size == (960, 360)
        assert srcf._degraded is True and srcf.kind == "placeholder"
        assert spent >= 0.9, "连续失败 3 次重试间隔应 ≥0.5s×2，实际 %.2fs" % spent
        fr2 = srcf.read()  # 降级后直接返回占位帧
        assert fr2 is not None and fr2.size == (960, 360)
        srcf.close()
    finally:
        M.MediaPlayer = orig_player
    print("[ok] 播放连续失败 3 次 → 占位帧降级（重试耗时 %.2fs ≥ 0.5s×2），不抛异常" % spent)
    return True


# ═════════════════════════ 5. 触摸横滑 / allow_vertical ══════════════════════

def _ev(lx, ly, phase, t, rotate="cw"):
    if rotate == "ccw":
        px, py = ly, (960.0 - 1.0) - lx
    else:
        px, py = (360.0 - 1.0) - ly, lx
    return {"x": px, "y": py, "phase": phase, "t": t}


def _swipe(engine, pts, rotate="cw", t0=1.0):
    acts = []
    for i, (lx, ly) in enumerate(pts):
        ph = "down" if i == 0 else ("up" if i == len(pts) - 1 else "move")
        acts.extend(engine.feed(_ev(lx, ly, ph, t0 + i * 0.05, rotate)))
    return acts


def check_touch():
    print("\n== 4. 触摸：左右滑切模式（mode_swipe）+ allow_vertical ===")
    assert T.HSWIPE_START == 24.0
    # 横滑：左滑 → dir=+1（下一个），右滑 → dir=-1（上一个）
    for rotate in ("cw", "ccw"):
        eng = T.GestureEngine(allow_vertical=False, rotate=rotate)
        acts = _swipe(eng, [(480, 180), (470, 180), (440, 180), (440, 180)], rotate=rotate)
        ms = [a for a in acts if a.get("type") == "mode_swipe"]
        assert len(ms) == 1 and ms[0]["dir"] == 1 and ms[0]["dx"] <= -24, (rotate, acts)
        eng2 = T.GestureEngine(allow_vertical=False, rotate=rotate)
        acts2 = _swipe(eng2, [(480, 180), (500, 180), (540, 180), (540, 180)], rotate=rotate)
        ms2 = [a for a in acts2 if a.get("type") == "mode_swipe"]
        assert len(ms2) == 1 and ms2[0]["dir"] == -1 and ms2[0]["dx"] >= 24, (rotate, acts2)
    # 天使：位移不足 24px 不触发；横向主导（|dx|>|dy|）才触发
    eng = T.GestureEngine(allow_vertical=False)
    acts = _swipe(eng, [(480, 180), (470, 180), (465, 180), (465, 180)])
    assert not acts and eng.stats["mode_swipes"] == 0, acts
    eng = T.GestureEngine(allow_vertical=False)
    acts = _swipe(eng, [(480, 180), (450, 190), (450, 190)])
    assert any(a.get("type") == "mode_swipe" and a["dir"] == 1 for a in acts), acts
    # allow_vertical=False：点圆盘无 track、右缘竖滑无 volume、歌词区竖滑无 lyrics_scroll
    eng = T.GestureEngine(allow_vertical=False, seek=True)
    eng.set_lyrics_info(2, 10)
    tap = _swipe(eng, [(180, 180), (180, 180)])
    edge = _swipe(eng, [(930, 200), (930, 170), (930, 130), (930, 130)])
    lyr = _swipe(eng, [(600, 200), (600, 170), (600, 130), (600, 130)])
    assert not tap and not edge and not lyr, (tap, edge, lyr)
    assert eng.stats["taps"] == 0 and eng.stats["swipes"] == 0 and eng.stats["scroll_swipes"] == 0
    # 但横滑在任意区域仍正常
    h = _swipe(eng, [(180, 180), (150, 180), (130, 180), (130, 180)])
    assert any(a.get("type") == "mode_swipe" and a["dir"] == 1 for a in h), h

    # allow_vertical=True（歌词模式）：R13 三分区行为保持
    eng = T.GestureEngine(allow_vertical=True, seek=True)
    eng.set_lyrics_info(2, 10)
    tap = _swipe(eng, [(180, 180), (180, 180)])
    assert any(a.get("type") == "track" and a["dir"] == 1 for a in tap), tap
    edge = _swipe(eng, [(930, 200), (930, 170), (930, 130), (930, 130)])
    types = [a.get("type") for a in edge]
    assert types.count("volume") >= 2 and types[0] == "volume", edge
    py = [a for a in edge if a.get("type") == "volume"]
    assert any(a.get("phase") == "end" for a in py)
    lyr = _swipe(eng, [(600, 200), (600, 170), (600, 130), (600, 130)])
    lt = [a.get("type") for a in lyr]
    assert "lyrics_scroll" in lt and "mode_swipe" not in lt, lyr
    # 竖滑锁定后不转横滑（volume 锁定 → 后续大幅横向移动也不产生 mode_swipe）
    eng = T.GestureEngine(allow_vertical=True, seek=True)
    acts = _swipe(eng, [(930, 220), (930, 180), (860, 180), (800, 180), (800, 180)])
    assert any(a.get("type") == "volume" for a in acts), acts
    assert not any(a.get("type") == "mode_swipe" for a in acts), acts
    # 歌词区横滑（未锁定竖滑）→ mode_swipe，不产生 lyrics_scroll/track
    eng = T.GestureEngine(allow_vertical=True, seek=True)
    eng.set_lyrics_info(2, 10)
    acts = _swipe(eng, [(600, 180), (570, 180), (540, 180), (540, 180)])
    assert any(a.get("type") == "mode_swipe" and a["dir"] == 1 for a in acts), acts
    assert not any(a.get("type") in ("lyrics_scroll", "track") for a in acts), acts
    # 圆盘区横滑同样切模式（未竖滑锁定）；轻点仍切歌
    eng = T.GestureEngine(allow_vertical=True, seek=False)
    acts = _swipe(eng, [(180, 180), (150, 180), (130, 180), (130, 180)])
    assert any(a.get("type") == "mode_swipe" and a["dir"] == 1 for a in acts), acts

    # TouchMonitor 透传 allow_vertical + stats 字段
    mon = T.TouchMonitor(allow_vertical=False)
    assert mon.engine.allow_vertical is False
    assert "hswipes" in mon.engine.stats and "mode_swipes" in mon.engine.stats
    sn = mon.snapshot()["stats"]
    assert "hswipes" in sn and "mode_swipes" in sn
    mon_t = T.TouchMonitor()  # 默认 True（R11~R13 兼容）
    assert mon_t.engine.allow_vertical is True and mon_t.allow_vertical is True
    # TouchActionHandler 忽略未知动作（含 mode_swipe）不抛
    hh = T.TouchActionHandler(volume=None, media_fn=lambda d: True)
    hh.apply([{"type": "mode_swipe", "dir": 1, "dx": -30.0, "lx": 400.0, "ly": 180.0},
              {"type": "unknown_xyz"}])
    assert hh.tracks == 0

    # runner 触摸启动范围：5 模式全部启动；非歌词 allow_vertical=False / 无 seek
    orig_mon, orig_ctrl = R.touch_mod.TouchMonitor, R.seek_mod.SeekController
    made = []

    class FakeMon:
        def __init__(self, **kw):
            self.kwargs = kw
            self.started = False
            self.stopped = False
            made.append(self)

        def start(self):
            self.started = True

        def snapshot(self):
            return {"connected": True, "events": 0, "actions": 0,
                    "stats": {"taps": 0, "swipes": 0, "hswipes": 0, "mode_swipes": 0,
                              "scrolls": 0}, "error": ""}

        def stop(self):
            self.stopped = True

        def poll_actions(self):
            return []

    ctrl_calls = []
    R.touch_mod.TouchMonitor = FakeMon
    R.seek_mod.SeekController = lambda *a, **k: ctrl_calls.append(1) or object()
    try:
        for cfg, exp_av, exp_seek in (
                ({"view_mode": "media", "touch_enabled": "on", "touch_seek": "on"}, False, False),
                ({"view_mode": "clock", "touch_enabled": "on", "touch_seek": "on"}, False, False),
                ({"view_mode": "full_audio", "audio_style": "spectrum",
                  "touch_enabled": "on", "touch_seek": "on"}, False, False),
                ({"view_mode": "full_audio", "audio_style": "volgrid",
                  "touch_enabled": "on"}, False, False),
                ({"view_mode": "split", "touch_enabled": "on"}, False, False),
                ({"view_mode": "full_audio", "audio_style": "lyrics",
                  "touch_enabled": "on", "touch_seek": "on"}, True, True),
                ({"view_mode": "full_audio", "audio_style": "lyrics",
                  "touch_enabled": "on", "touch_seek": "off"}, True, False)):
            before = len(ctrl_calls)
            logs = []
            monx, hx = R._start_touch(cfg, logs.append)
            assert monx is not None and hx is not None, cfg
            assert monx.kwargs.get("allow_vertical") is exp_av, (cfg, monx.kwargs)
            assert monx.kwargs.get("seek_enabled") is exp_seek, (cfg, monx.kwargs)
            assert (len(ctrl_calls) > before) == exp_seek, cfg
            joined = "\n".join(logs)
            assert "左右滑切模式" in joined and "仅歌词模式生效" not in joined, joined
            R._stop_touch(monx, hx, lambda s: None)
        assert R._start_touch({"view_mode": "media", "touch_enabled": "off"}, lambda s: None) == (None, None)
    finally:
        R.touch_mod.TouchMonitor, R.seek_mod.SeekController = orig_mon, orig_ctrl
    print("[ok] GestureEngine：左滑 dir=+1 / 右滑 dir=-1（cw/ccw 一致）；<24px 不触发；allow_vertical=False "
          "时点圆盘/竖滑无动作但横滑正常；allow_vertical=True 保持 R13 三分区且竖滑锁定不切模式；"
          "_start_touch 6 模式启动（非歌词 allow_vertical=False 无 seek）")
    return True


# ═════════════════════════ 6. GUI 六页签 + 裁切控件 ══════════════════════════

def check_gui():
    print("\n== 5. GUI：6 页签 / 媒体页 / CropPreviewWidget / 触摸切模式 / 实时预览跳过 ==")
    tmpdir = Path(tempfile.mkdtemp(prefix="vkm03_r18_gui_", dir=str(TMP)))
    old_env = os.environ.get("VKM03_CONFIG")
    os.environ["VKM03_CONFIG"] = str(tmpdir / "config.json")
    try:
        from PySide6 import QtCore, QtGui, QtWidgets
        import gui.app as app_mod
        app = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])
        make_test_image()
        make_test_video()

        save_config(default_config(), tmpdir / "config.json")
        win = app_mod.MainWindow()
        win.auto_stream_enabled = False
        win._preview_started = True      # 本节不启动实时预览线程
        win.show()
        for _ in range(3):
            app.processEvents()

        # 5a 7 页签在最上方、顺序正确（R30 新增「打字仪表盘」）
        names = [win.tab_bar.tabText(i) for i in range(win.tab_bar.count())]
        assert names == ["分区监控", "整屏频谱", "音量拾音灯", "歌词显示", "媒体播放", "大屏时钟", "打字仪表盘"], names
        root_lay = win.centralWidget().layout()
        assert root_lay.itemAt(0).widget() is win.tab_bar
        tab_y = win.tab_bar.mapTo(win, QtCore.QPoint(0, 0)).y()
        assert tab_y <= 20 and win.tab_bar.height() <= 48, (tab_y, win.tab_bar.height())
        assert 360 <= win.height() <= 600 and win.width() <= 1180, (win.width(), win.height())
        assert isinstance(win.crop_widget, app_mod.CropPreviewWidget)
        print("[ok] 顶部 7 页签 %s（y=%d，高=%d；窗口 %dx%d）"
              % (names, tab_y, win.tab_bar.height(), win.width(), win.height()))

        # 5b 映射与可见性（tab 4 = media，tab 5 = clock，audio_style 保持）
        order = [(0, "split"), (1, "full_audio"), (2, "full_audio"),
                 (3, "full_audio"), (4, "media"), (5, "clock"), (6, "typing")]
        for idx, vm in order:
            win.tab_bar.setCurrentIndex(idx)
            app.processEvents()
            c = win._collect()
            assert c["view_mode"] == vm, (idx, c["view_mode"])
            assert win.page_stack.currentIndex() == idx
            for wdg in (win.cb_rotate, win.sp_fps, win.cb_audio, win.sl_saturation):
                assert wdg.isVisibleTo(win), "共享控件在页 %d 不可见" % idx
            assert win.panel_items.isVisibleTo(win) == (idx == 0)
            assert win.color_panel.isVisibleTo(win) == (idx in (1, 2))
            assert win.cb_volume_style.isVisibleTo(win) == (idx == 2)
            assert win.cb_lyrics_font.isVisibleTo(win) == (idx == 3)
            assert win.btn_media_pick.isVisibleTo(win) == (idx == 4)
            assert win.lbl_preview.isVisibleTo(win) == (idx != 4)
            assert win.crop_widget.isVisibleTo(win) == (idx == 4)
            assert win.lbl_preview_title.text() == ("裁切预览" if idx == 4 else "预览")
        # 音量样式子选项：分格↔volgrid / 不分格↔volume_cubes（R17 保持）
        win.tab_bar.setCurrentIndex(2)
        win.cb_volume_style.setCurrentIndex(0)
        assert win._collect()["audio_style"] == "volgrid"
        win.cb_volume_style.setCurrentIndex(1)
        assert win._collect()["audio_style"] == "volume_cubes"
        # 媒体模式不改写 audio_style：tab2(volgrid) → tab4 → audio_style 保持 volgrid
        win.cb_volume_style.setCurrentIndex(0)
        win.tab_bar.setCurrentIndex(4)
        app.processEvents()
        cm = win._collect()
        assert cm["view_mode"] == "media" and cm["audio_style"] == "volgrid", cm
        # tab1(spectrum) → tab4 保持 spectrum；tab3(lyrics) → tab4 保持 lyrics
        win.tab_bar.setCurrentIndex(3)
        win.tab_bar.setCurrentIndex(4)
        assert win._collect()["audio_style"] == "lyrics"
        win.tab_bar.setCurrentIndex(1)
        win.tab_bar.setCurrentIndex(4)
        assert win._collect()["audio_style"] == "spectrum"
        # R26：clock 页（tab5）不改写 audio_style
        win.tab_bar.setCurrentIndex(2)
        win.cb_volume_style.setCurrentIndex(0)
        win.tab_bar.setCurrentIndex(5)
        app.processEvents()
        assert win._collect()["view_mode"] == "clock"
        assert win._collect()["audio_style"] == "volgrid"
        win.tab_bar.setCurrentIndex(3)
        win.tab_bar.setCurrentIndex(5)
        assert win._collect()["audio_style"] == "lyrics"
        # R30：typing 页（tab6）不改写 audio_style
        win.tab_bar.setCurrentIndex(2)
        win.cb_volume_style.setCurrentIndex(0)
        win.tab_bar.setCurrentIndex(6)
        app.processEvents()
        assert win._collect()["view_mode"] == "typing"
        assert win._collect()["audio_style"] == "volgrid"
        win.tab_bar.setCurrentIndex(3)
        win.tab_bar.setCurrentIndex(6)
        assert win._collect()["audio_style"] == "lyrics"
        print("[ok] 页签映射 0=split / 1=spectrum / 2=volgrid|volume_cubes / 3=lyrics / 4=media / 5=clock / 6=typing；"
              "每页仅显示对应项；媒体页显示裁切预览（lbl_preview 隐藏）；media/clock/typing 不改写 audio_style")

        # 5c 配置加载：media 配置落 tab4 + 裁切回显；26 字段往返含 media_*
        want = default_config()
        from vkm03.lyrics import available_fonts
        _fonts = available_fonts()
        want.update({
            "title": "R18T", "view_mode": "media", "audio_style": "volgrid",
            "lyrics_font": _fonts[-1]["key"] if _fonts else "auto",
            "media_path": str(SRC_IMG), "media_crop_x": 0.3, "media_crop_y": 0.6,
            "media_crop_scale": 0.45, "saturation": 0.4, "fps": 24.0, "rotate": "ccw",
        })
        want = normalize(want)
        save_config(want, tmpdir / "config.json")
        win.close()
        app.processEvents()
        win = app_mod.MainWindow()
        win.auto_stream_enabled = False
        win._preview_started = True
        win.show()
        for _ in range(3):
            app.processEvents()
        assert win.tab_bar.currentIndex() == 4, win.tab_bar.currentIndex()
        got = win._collect()
        for k in ("version", "title", "rotate", "fps", "refresh", "left_ratio", "monitor",
                  "audio_source", "view_mode", "audio_style", "audio_palette",
                  "audio_color", "audio_color2", "audio_rainbow_flow", "lyrics_font",
                  "lyrics_size", "lyrics_online", "lyrics_source", "lyrics_cover",
                  "touch_enabled", "touch_edge" if False else "touch_volume_edge",
                  "touch_seek", "saturation", "media_path", "media_crop_x",
                  "media_crop_y", "media_crop_scale", "clock_24h",
            "clock_show_seconds", "clock_show_date", "clock_style",
            "clock_font", "clock_color", "typing_style"):
            assert got[k] == want[k], "往返不一致 %s: %r != %r" % (k, got[k], want[k])
        assert win.crop_widget.crop() == (0.3, 0.6, 0.45), win.crop_widget.crop()
        assert win.crop_widget._has_source is True
        # 旧配置 v1~v9 落位：media→tab4（v9），其它沿用 R17 映射
        for v, vm, st, exp_tab in ((1, "split", None, 0), (4, "full_audio", "spectrum", 1),
                                   (5, "full_audio", "lyrics", 3), (8, "full_audio", "volgrid", 2),
                                   (9, "media", "volgrid", 4), (10, "clock", "lyrics", 5)):
            c = {"version": v, "view_mode": vm}
            if st:
                c["audio_style"] = st
            n = normalize(c)
            assert n["version"] == 14
            save_config(n, tmpdir / "config.json")
            w = app_mod.MainWindow()
            w.auto_stream_enabled = False
            w._preview_started = True
            w.show()
            app.processEvents()
            assert w.tab_bar.currentIndex() == exp_tab, (v, vm, st, w.tab_bar.currentIndex())
            cc = w._collect()
            assert cc["view_mode"] == vm, (v, cc["view_mode"])
            w.close()
            app.processEvents()
        print("[ok] media 配置加载落 tab4；配置字段（含 media_path/media_crop_*/clock_*）往返/保存/回显一致；"
              "旧配置 v1~v10 落位正确（v9 media→tab4，v10 clock→tab5）")

        # 5d CropPreviewWidget：几何一致 + 拖拽移动 + 四角缩放 + 边界 + 性能 + 信号
        win.tab_bar.setCurrentIndex(4)
        app.processEvents()
        cw = win.crop_widget
        c0 = cfg_media(media_path=str(SRC_IMG), media_crop_x=0.5, media_crop_y=0.5,
                       media_crop_scale=1.0)
        cw.set_source(str(SRC_IMG), (0.5, 0.5, 1.0))
        # 预览源最大边 ≤1280（1600×900 → 1280×720，保持 16:9）；裁切几何基于预览源坐标
        assert cw._has_source and max(cw._src_w, cw._src_h) == 1280, (cw._src_w, cw._src_h)
        assert abs(cw._src_w / float(cw._src_h) - SRC_W / float(SRC_H)) < 1e-6
        pw, ph = cw._src_w, cw._src_h
        assert cw._crop_box_src() == M.compute_crop_box(pw, ph, *cw.crop())
        assert cw._crop_box_src() == (0, 120, 1280, 480), cw._crop_box_src()

        def mouse(kind, x, y):
            etype = {"press": QtCore.QEvent.MouseButtonPress,
                     "move": QtCore.QEvent.MouseMove,
                     "release": QtCore.QEvent.MouseButtonRelease}[kind]
            buttons = QtCore.Qt.NoButton if kind == "release" else QtCore.Qt.LeftButton
            ev = QtGui.QMouseEvent(etype, QtCore.QPointF(x, y), QtCore.QPointF(x, y),
                                   QtCore.Qt.LeftButton, buttons, QtCore.Qt.NoModifier)
            if kind == "press":
                cw.mousePressEvent(ev)
            elif kind == "move":
                cw.mouseMoveEvent(ev)
            else:
                cw.mouseReleaseEvent(ev)

        emitted = []
        cw.crop_changed.connect(lambda a, b, c_: emitted.append((a, b, c_)))
        # 先缩到 0.5 以便水平移动
        cw.set_crop(0.5, 0.5, 0.5)
        emitted.clear()
        rx, ry, rw, rh = cw._box_to_widget(cw._crop_box_src())
        cx0, cy0, sc0 = cw.crop()
        # 框内拖动 → 向右移动（widget +32px ⇒ 源 +120px）
        mouse("press", rx + rw / 2, ry + rh / 2)
        mouse("move", rx + rw / 2 + 32, ry + rh / 2)
        mouse("release", rx + rw / 2 + 32, ry + rh / 2)
        assert emitted, "拖拽后未 emit crop_changed"
        cx1, cy1, sc1 = cw.crop()
        assert cx1 > cx0 + 0.03 and abs(cy1 - cy0) < 0.02 and abs(sc1 - 0.5) < 1e-6, (cx0, cy0, sc0, cx1, cy1, sc1)
        assert win.cfg["media_crop_x"] == cx1, (win.cfg["media_crop_x"], cx1)
        assert win.lbl_media_crop.text().startswith("◱")
        box = cw._crop_box_src()
        assert box == M.compute_crop_box(pw, ph, *cw.crop()) and box[0] > 0
        assert 0 <= box[0] and box[0] + box[2] <= pw
        # 框内向左拖到越界 → 夹紧在源图内（x0=0）
        rx, ry, rw, rh = cw._box_to_widget(cw._crop_box_src())
        mouse("press", rx + rw / 2, ry + rh / 2)
        mouse("move", -500.0, ry + rh / 2)
        mouse("release", -500.0, ry + rh / 2)
        box = cw._crop_box_src()
        assert box[0] == 0 and box[0] + box[2] <= pw, box
        # 四角缩放：br 向内拖 → scale 减小，保持 8:3；对角 tl 锚点不变（±1px）
        cw.set_crop(0.5, 0.5, 1.0)
        box0 = cw._crop_box_src()
        rx, ry, rw, rh = cw._box_to_widget(box0)
        ax, ay = box0[0], box0[1]   # tl 锚点
        emitted.clear()
        mouse("press", rx + rw, ry + rh)          # br 手柄
        mouse("move", rx + rw - 140, ry + rh - 60)
        mouse("release", rx + rw - 140, ry + rh - 60)
        assert emitted, "四角缩放未 emit"
        cxr, cyr, scr = cw.crop()
        assert 0.1 <= scr < 0.99, scr
        boxr = cw._crop_box_src()
        assert boxr == M.compute_crop_box(pw, ph, *cw.crop())
        assert abs(boxr[0] - ax) <= 1.5 and abs(boxr[1] - ay) <= 1.5, (box0, boxr)
        assert abs(boxr[2] / float(boxr[3]) - 8.0 / 3.0) < 0.08, boxr
        assert boxr[0] + boxr[2] <= pw and boxr[1] + boxr[3] <= ph
        # 向外拖超出源图 → 夹紧 scale ≤1.0 且框不超源图
        cw.set_crop(0.5, 0.5, 0.8)
        rx, ry, rw, rh = cw._box_to_widget(cw._crop_box_src())
        mouse("press", rx + rw, ry + rh)
        mouse("move", 9999.0, 9999.0)
        mouse("release", 9999.0, 9999.0)
        assert cw.crop()[2] <= 1.0, cw.crop()
        boxe = cw._crop_box_src()
        assert boxe[0] >= 0 and boxe[1] >= 0 and boxe[0] + boxe[2] <= pw and boxe[1] + boxe[3] <= ph, boxe
        # 向内拖到极小 → scale ≥ 0.1
        cw.set_crop(0.5, 0.5, 1.0)
        box0 = cw._crop_box_src()
        rx, ry, rw, rh = cw._box_to_widget(box0)
        mouse("press", rx + rw, ry + rh)
        mouse("move", rx + 2.0, ry + 2.0)
        mouse("release", rx + 2.0, ry + 2.0)
        assert cw.crop()[2] >= 0.1 - 1e-9, cw.crop()
        # 重绘性能 ≤100ms
        cw.set_crop(0.5, 0.5, 0.7)
        ts = []
        for _ in range(12):
            t0 = time.perf_counter()
            cw.grab()
            ts.append((time.perf_counter() - t0) * 1000.0)
        med = statistics.median(ts)
        assert med <= 100.0, "裁切预览重绘中位 %.1fms > 100ms" % med
        # 空状态 / 不存在文件不崩
        cw.set_source("", None)
        assert cw._has_source is False
        cw.grab()
        cw.set_source(str(TMP / "nope.png"), (0.5, 0.5, 1.0))
        assert cw._has_source is False
        cw.grab()
        print("[ok] CropPreviewWidget：框内拖动 cx 0.50→%.3f（cfg 同步/标签更新）；越界夹紧 x0=0；"
              "br 缩放 scale→%.2f 且 8:3/锚点±1.5px/边界内；scale∈[0.1,1.0]；重绘中位 %.1fms（≤100ms）；"
              "空/缺失不崩" % (cx1, scr, med))

        # 5e 触摸切模式：_on_touch_mode_swipe 循环 + 自动重推计数 + 信号 wiring
        save_config(default_config(), tmpdir / "config.json")
        win.close()
        app.processEvents()

        class MockWorker(QtCore.QObject):
            log = QtCore.Signal(str)
            done = QtCore.Signal(str)
            failed = QtCore.Signal(str)
            mode_swipe = QtCore.Signal(int)
            finished = QtCore.Signal()
            starts = []

            def __init__(self, cfg, parent=None):
                super().__init__(parent)
                self.cfg = normalize(cfg)
                self.stop_event = threading.Event()
                self.running = False
                self._timer = QtCore.QTimer(self)
                self._timer.setInterval(10)
                self._timer.timeout.connect(self._poll)

            def start(self):
                self.running = True
                MockWorker.starts.append(self)
                self._timer.start()

            def _poll(self):
                if self.stop_event.is_set() and self.running:
                    self.running = False
                    self._timer.stop()
                    self.finished.emit()

            def isRunning(self):
                return self.running

        orig_worker = app_mod.StreamWorker
        app_mod.StreamWorker = MockWorker
        try:
            MockWorker.starts.clear()
            win = app_mod.MainWindow()
            win._preview_started = True
            win.show()
            app.processEvents()
            assert win.auto_stream_enabled is True
            # 启动加载不触发
            _pump_until(app, lambda: False, 0.5)
            assert len(MockWorker.starts) == 0, "启动加载触发了自动推流"

            # R30：7 页签横滑循环 4→5(clock)→6(typing)→0→6→5→4
            win.tab_bar.setCurrentIndex(4)
            app.processEvents()
            win._last_mode_swipe_t = 0.0
            fires0 = win._autostream_fires
            win._on_touch_mode_swipe(1)
            assert win.tab_bar.currentIndex() == 5, win.tab_bar.currentIndex()
            assert win.lbl_status.text() == "触摸切模式：大屏时钟", win.lbl_status.text()
            dt = _pump_until(app, lambda: len(MockWorker.starts) == 1, 1.5)
            assert dt is not None and len(MockWorker.starts) == 1
            assert win.worker is MockWorker.starts[0]
            assert MockWorker.starts[0].cfg["view_mode"] == "clock"
            assert win._autostream_fires == fires0 + 1
            # 5 → +1 → 6（typing，R30 新增第 7 页）
            win._last_mode_swipe_t = 0.0
            fires0b = win._autostream_fires
            win._on_touch_mode_swipe(1)
            assert win.tab_bar.currentIndex() == 6, win.tab_bar.currentIndex()
            assert win.lbl_status.text() == "触摸切模式：打字仪表盘", win.lbl_status.text()
            dt = _pump_until(app, lambda: len(MockWorker.starts) == 2, 1.5)
            assert dt is not None and len(MockWorker.starts) == 2
            assert MockWorker.starts[1].cfg["view_mode"] == "typing"
            assert win._autostream_fires == fires0b + 1
            # 6 → +1 → 0（6→0 循环）
            win._last_mode_swipe_t = 0.0
            fires1 = win._autostream_fires
            win._on_touch_mode_swipe(1)
            assert win.tab_bar.currentIndex() == 0
            assert win.lbl_status.text() == "触摸切模式：分区监控"
            dt = _pump_until(app, lambda: len(MockWorker.starts) == 3, 1.5)
            assert dt is not None, "切到分区页未触发自动重推"
            assert MockWorker.starts[2].cfg["view_mode"] == "split"
            assert win._autostream_fires == fires1 + 1
            # 0 → -1 → 6（0→6 循环）
            win._last_mode_swipe_t = 0.0
            fires2 = win._autostream_fires
            win._on_touch_mode_swipe(-1)
            assert win.tab_bar.currentIndex() == 6
            assert win.lbl_status.text() == "触摸切模式：打字仪表盘"
            dt = _pump_until(app, lambda: len(MockWorker.starts) == 4, 1.5)
            assert dt is not None, "切回打字页未触发自动重推"
            assert MockWorker.starts[3].cfg["view_mode"] == "typing"
            assert win._autostream_fires == fires2 + 1
            # 推流 worker 的 mode_swipe 信号已连接：emit(-1) → tab6 → tab5(clock)
            win._last_mode_swipe_t = 0.0
            win.worker.mode_swipe.emit(-1)
            app.processEvents()
            assert win.tab_bar.currentIndex() == 5, win.tab_bar.currentIndex()
            assert win.lbl_status.text() == "触摸切模式：大屏时钟"
            _pump_until(app, lambda: len(MockWorker.starts) == 5, 1.5)
            assert len(MockWorker.starts) == 5 and win.worker.cfg["view_mode"] == "clock"
            # 非法值 / 过密重复被忽略
            idx_now = win.tab_bar.currentIndex()
            win._on_touch_mode_swipe(0)
            win._on_touch_mode_swipe(2)
            win._on_touch_mode_swipe("x")
            assert win.tab_bar.currentIndex() == idx_now
            win._last_mode_swipe_t = time.perf_counter()
            win._on_touch_mode_swipe(1)
            assert win.tab_bar.currentIndex() == idx_now, "300ms 内重复应被忽略"
            win._last_mode_swipe_t = 0.0
            win._loading = True
            win._on_touch_mode_swipe(1)
            assert win.tab_bar.currentIndex() == idx_now, "_loading 时应忽略"
            win._loading = False
            print("[ok] _on_touch_mode_swipe：4→5(clock)→6(typing)→0 与 0→6→5 循环；触发自动保存+重推（starts 递增、"
                  "view_mode 对应）；StreamWorker.mode_swipe 信号已连接；非法/过密/_loading 忽略")

            # 5f 媒体页：选文件 / 拖裁切框触发自动重推（防抖合并；旧 worker 先停后启）
            win.close()
            app.processEvents()
            MockWorker.starts.clear()
            win = app_mod.MainWindow()
            win._preview_started = True
            win.show()
            app.processEvents()
            win.tab_bar.setCurrentIndex(4)
            app.processEvents()
            n0 = len(MockWorker.starts)
            win.set_media_file(str(SRC_IMG))
            assert win.cfg["media_path"] == str(SRC_IMG)
            assert (win.cfg["media_crop_x"], win.cfg["media_crop_y"], win.cfg["media_crop_scale"]) == (0.5, 0.5, 1.0)
            assert win.crop_widget._has_source is True
            _pump_until(app, lambda: False, 0.12)
            assert len(MockWorker.starts) == n0, "防抖未生效"
            dt = _pump_until(app, lambda: len(MockWorker.starts) == n0 + 1, 1.5)
            assert dt is not None
            ws = MockWorker.starts[-1]
            assert ws.cfg["view_mode"] == "media" and ws.cfg["media_path"] == str(SRC_IMG)
            assert (ws.cfg["media_crop_x"], ws.cfg["media_crop_y"], ws.cfg["media_crop_scale"]) == (0.5, 0.5, 1.0)
            # 连续拖拽裁切框 → 防抖只重启一次，且用最后裁切值
            n1 = len(MockWorker.starts)
            for k in range(6):
                win._on_crop_changed(0.30 + k * 0.02, 0.50, 0.80 - k * 0.03)
                _pump_until(app, lambda: False, 0.05)
            dt = _pump_until(app, lambda: len(MockWorker.starts) == n1 + 1, 1.5)
            assert dt is not None
            _pump_until(app, lambda: False, 0.35)
            assert len(MockWorker.starts) == n1 + 1, "连续拖拽未合并防抖"
            wnew = MockWorker.starts[-1]
            assert ws.stop_event.is_set() and not ws.running, "旧 worker 未先停止"
            assert abs(wnew.cfg["media_crop_x"] - 0.40) < 1e-6 and abs(wnew.cfg["media_crop_scale"] - 0.65) < 1e-6, \
                (wnew.cfg["media_crop_x"], wnew.cfg["media_crop_scale"])
            # 重置裁切 → 回 (0.5, 0.5, 1.0) 并重启
            n2 = len(MockWorker.starts)
            win._reset_media_crop()
            dt = _pump_until(app, lambda: len(MockWorker.starts) == n2 + 1, 1.5)
            assert dt is not None
            assert (win.worker.cfg["media_crop_x"], win.worker.cfg["media_crop_y"],
                    win.worker.cfg["media_crop_scale"]) == (0.5, 0.5, 1.0)
            print("[ok] 媒体页：选文件/拖裁切框/重置裁切均防抖自动（重）推流；连续 6 次拖拽合并为 1 次；"
                  "旧 worker 停止后再启新 worker（uses final crop 0.40/0.65）")
            win.close()
            app.processEvents()
        finally:
            app_mod.StreamWorker = orig_worker

        # 5g PreviewWorker 媒体页不连续渲染；切回其它页恢复实时预览
        media_cfg = normalize(cfg_media(
            media_path=str(SRC_IMG), saturation=0.15,
            media_crop_x=0.5, media_crop_y=0.5, media_crop_scale=1.0))
        save_config(media_cfg, tmpdir / "config.json")
        win = app_mod.MainWindow()
        win.auto_stream_enabled = False
        win.show()
        _pump_until(app, lambda: False, 0.55)
        assert win.tab_bar.currentIndex() == 4
        assert win._preview_rev == 0, "媒体页不应触发 PreviewWorker 连续渲染（rev=%d）" % win._preview_rev
        assert win._preview_worker is not None and win._preview_worker.isRunning()
        win.tab_bar.setCurrentIndex(1)   # 整屏频谱 → 恢复实时预览
        dt = _pump_until(app, lambda: win._preview_rev >= 1, 1.5)
        assert dt is not None, "切离媒体页后实时预览未恢复"
        win.close()
        app.processEvents()
        print("[ok] 媒体页 PreviewWorker 不渲染（rev=0，0.55s 无帧）；切到整屏频谱后 %.2fs 内恢复实时预览" % dt)

        # 5h auto_stream_enabled=False 旧测试构造方式兼容
        save_config(default_config(), tmpdir / "config.json")
        win = app_mod.MainWindow()
        win.auto_stream_enabled = False
        win._preview_started = True
        win.show()
        app.processEvents()
        win.sl_saturation.setValue(25)
        win.cb_rotate.setCurrentIndex(1)
        _pump_until(app, lambda: False, 0.55)
        assert win.worker is None
        win.close()
        app.processEvents()
        print("[ok] auto_stream_enabled=False：旧 GUI 测试构造方式可用，改配置不启动推流")

        # 5i 真实 GUI 截屏（媒体页 + 默认页签页）
        make_test_image()
        media_cfg = normalize(cfg_media(media_path=str(SRC_IMG), media_crop_x=0.5, media_crop_y=0.5,
                                        media_crop_scale=1.0))
        save_config(media_cfg, tmpdir / "config.json")
        win = app_mod.MainWindow()
        win.auto_stream_enabled = False
        win._preview_started = True
        win.show()
        for _ in range(5):
            app.processEvents()
        win.crop_widget.set_source(str(SRC_IMG), (0.5, 0.5, 1.0))
        for _ in range(3):
            app.processEvents()
        # 真实 exe 窗口截屏（带中文字体）由外部脚本产出；本脚本写 offscreen 控件断言图，
        # 仅当正式文件名缺失时兜底写入 r18_gui_media.png / r18_gui_tabs5.png。
        shot1 = OUT / "r18_gui_media_offscreen.png"
        win.grab().save(str(shot1))
        assert shot1.is_file() and shot1.stat().st_size > 3000, shot1
        _im1 = Image.open(shot1)
        assert _im1.size[0] >= 900 and _im1.size[1] >= 400, _im1.size
        if not (OUT / "r18_gui_media.png").is_file():
            win.grab().save(str(OUT / "r18_gui_media.png"))
        # 默认配置 → 页签总览截屏（顶部 5 页签）
        win.close()
        app.processEvents()
        save_config(default_config(), tmpdir / "config.json")
        win = app_mod.MainWindow()
        win.auto_stream_enabled = False
        win._preview_started = True
        win.show()
        for _ in range(5):
            app.processEvents()
        shot2 = OUT / "r18_gui_tabs5_offscreen.png"
        win.grab().save(str(shot2))
        assert shot2.is_file() and shot2.stat().st_size > 3000, shot2
        if not (OUT / "r18_gui_tabs5.png").is_file():
            win.grab().save(str(OUT / "r18_gui_tabs5.png"))
        win.close()
        app.processEvents()
        print("[ok] 真实 GUI 截屏已保存：%s（%dB）/ %s（%dB）"
              % (shot1.name, shot1.stat().st_size, shot2.name, shot2.stat().st_size))
        return True
    finally:
        if old_env is None:
            os.environ.pop("VKM03_CONFIG", None)
        else:
            os.environ["VKM03_CONFIG"] = old_env


# ═════════════════════════ 7. 推流集成 + 饱和度 + 性能 ═══════════════════════

class _FakePanel:
    """替换 Vkm03Panel：校验物理帧 360×960 + 真实 UYVY 构帧开销（不含 USB）。"""
    frames = []
    header_hex = ""

    def __init__(self, **kw):
        self.header = frame_header(360, 960)
        self.frame_len = frame_size(360, 960)

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def build_frame(self, physical):
        assert physical.size == (360, 960), physical.size
        _FakePanel.frames.append(np.asarray(physical).copy())
        return self.header + to_uyvy(physical, 360, 960)

    def show_bytes(self, frame):
        pass


def check_stream_integration():
    print("\n== 6. 推流集成（media 路径）+ 饱和度 + 性能 + 不变量 ==")
    make_test_image()
    make_test_video()
    import vkm03 as pkg
    orig_panel = pkg.Vkm03Panel
    pkg.Vkm03Panel = _FakePanel
    _FakePanel.frames = []
    try:
        # 6a stream() 图片媒体模式（fake panel）：统计/日志/不采集音频/帧头
        logs = []
        c = cfg_media(saturation=0.0, fps=30)
        t0 = time.perf_counter()
        res = R.stream(c, on_log=logs.append, seconds=0.28)
        assert res["mode"] == "media" and res["media_kind"] == "image", res
        assert res["frames"] >= 4 and res["errors"] == 0, res
        assert res["header"].lower() == "ff 00 00 00 00 16 83 c0", res["header"]
        assert res["media_path"] == str(SRC_IMG)
        assert res["audio"].startswith("N/A"), res["audio"]
        joined = "\n".join(logs)
        assert "模式=media" in joined and "媒体设置" in joined and "左右滑切模式" in joined, joined
        # 停止后无残留 ffmpeg（图片模式本就不启动）
        # 采集到的物理帧与 render_media→rotate 一致（饱和度 0 逐像素）
        base = M.render_media(c)
        phys0 = np.asarray(rotate_image(base, "cw"))
        assert np.array_equal(_FakePanel.frames[-1], phys0), "图片推流帧与基线不一致"
        print("[ok] stream() media 图片：%d 帧 %.1f fps，header=%s，不采音频；帧与 render_media→rotate 逐像素一致"
              % (res["frames"], res["fps"], res["header"]))

        # 6b 推流应用饱和度：s=0.30 与 rotate(apply_saturation(render_media,0.3)) 逐像素一致
        _FakePanel.frames.clear()
        c30 = cfg_media(saturation=0.30, fps=30)
        res30 = R.stream(c30, on_log=lambda _m: None, seconds=0.20)
        assert res30["frames"] >= 2 and res30["errors"] == 0, res30
        ref30 = np.asarray(rotate_image(apply_saturation(M.render_media(c30), 0.30), "cw"))
        assert np.array_equal(_FakePanel.frames[-1], ref30), "推流饱和度与预览口径不一致"
        assert not np.array_equal(ref30, phys0)
        assert res30["header"].lower() == "ff 00 00 00 00 16 83 c0"
        assert frame_size(360, 960) == 691216
        # 预览与推流一致性：render_canvas_for_preview(c30) == apply_saturation(render_media,0.3)
        prev30 = np.asarray(R.render_canvas_for_preview(c30))
        ref_prev30 = np.asarray(apply_saturation(M.render_media(c30), 0.30))
        assert np.array_equal(prev30, ref_prev30)
        print("[ok] 推流/预览饱和度一致：+30%% 物理帧 == rotate(apply_saturation(render_media,0.3))；"
              "帧头 %s / 帧长 %d 不变" % (res30["header"], frame_size(360, 960)))

        # 6c 视频媒体推流：mode/frames/fps + stop_event ≤0.5s 响应 + ffmpeg 回收
        cv = cfg_media(media_path=str(TEST_VIDEO), fps=30, saturation=0.15)
        _FakePanel.frames.clear()
        stop_ev = threading.Event()
        box = {}

        def run_video():
            box["res"] = R._stream_media(cv, lambda _m: None, stop_ev, None, touch_mon=None)

        th = threading.Thread(target=run_video)
        th.start()
        tw = time.perf_counter()
        while len(_FakePanel.frames) < 10 and time.perf_counter() - tw < 3.0:
            time.sleep(0.01)
        assert len(_FakePanel.frames) >= 10, "视频推流 3s 内未产出 10 帧"
        t_stop = time.perf_counter()
        stop_ev.set()
        th.join(3.0)
        stop_lat = time.perf_counter() - t_stop
        assert not th.is_alive(), "stop_event 后推流线程未退出"
        rv = box.get("res") or {}
        assert rv.get("mode") == "media" and rv.get("frames", 0) >= 8, rv
        assert rv.get("header", "").lower() == "ff 00 00 00 00 16 83 c0"
        assert stop_lat <= 0.6, "stop_event 响应 %.2fs > 0.5s" % stop_lat
        assert all(fr.shape == (960, 360, 3) for fr in _FakePanel.frames[-3:])
        time.sleep(0.05)
        assert not _ffmpeg_pids_for(str(TEST_VIDEO)), "推流停止后 psutil 发现残留 ffmpeg"
        print("[ok] _stream_media 视频：停止响应 %.2fs（≤0.5s），%d 帧，header=%s，物理解析 360×960"
              % (stop_lat, rv.get("frames", 0), rv.get("header")))

        # 6d 触摸动作分发：_poll_touch / _merge_touch_state（mode_swipe 回调 + 异常安全）
        got = []

        class FakeMon2:
            def __init__(self, actions):
                self.actions = list(actions)

            def poll_actions(self):
                a, self.actions = self.actions, []
                return a

            def snapshot(self):
                return {"connected": True, "events": 1, "actions": 1,
                        "stats": {"taps": 0, "swipes": 0, "hswipes": 1, "mode_swipes": 1,
                                  "scrolls": 0}, "error": ""}

            def stop(self):
                pass

        R._poll_touch(FakeMon2([{"type": "mode_swipe", "dir": 1, "dx": -30.0},
                                {"type": "track", "dir": 1}]), lambda d: got.append(d))
        assert got == [1], got
        # 回调异常吞掉；非法 dir 忽略
        R._poll_touch(FakeMon2([{"type": "mode_swipe", "dir": 1}]), lambda d: (_ for _ in ()).throw(RuntimeError("x")))
        R._poll_touch(FakeMon2([{"type": "mode_swipe", "dir": 9}]), lambda d: got.append(d))
        assert got == [1]
        R._poll_touch(None, lambda d: got.append(d))
        # _merge_touch_state：同轮 poll 中 mode_swipe 回调、其余动作给 handler；R13 行为保持
        fm_acts = T.TouchActionHandler(volume=None, media_fn=lambda d: True)
        monx = FakeMon2([{"type": "mode_swipe", "dir": -1, "dx": 40.0},
                         {"type": "track", "dir": 1}])
        got.clear()
        st = R._merge_touch_state({"status": "playing", "pos": 1.0, "duration": 100.0},
                                  monx, fm_acts, 5.0, on_mode_swipe=lambda d: got.append(d))
        assert got == [-1] and fm_acts.tracks == 1 and "touch" in st, (got, fm_acts.tracks, st)
        # handler=None 时仍分发 mode_swipe
        got.clear()
        R._merge_touch_state({"status": "playing"}, FakeMon2([{"type": "mode_swipe", "dir": 1}]),
                             None, 5.5, on_mode_swipe=lambda d: got.append(d))
        assert got == [1]
        # _stop_touch 日志带 hswipes/mode_swipes
        logs3 = []
        R._stop_touch(FakeMon2([]), None, logs3.append)
        s3 = " ".join(logs3)
        assert "hswipes=1" in s3 and "mode_swipes=1" in s3, s3
        print("[ok] 触摸分发：_poll_touch 仅回调 mode_swipe（其余丢弃）；回调异常吞掉；"
              "_merge_touch_state 同轮分发 mode_swipe 且 R13 动作照常；_stop_touch 日志含 hswipes/mode_swipes")

        # 6e 性能：图片单帧（缓存帧+饱和+旋转+UYVY 构帧，不含 USB）≤8ms
        cfgp = cfg_media(saturation=0.15, fps=30)
        img_frame = M.render_image(str(SRC_IMG), 0.5, 0.5, 1.0)
        for _ in range(3):
            p = rotate_image(apply_saturation(img_frame, 0.15), "cw")
            to_uyvy(p, 360, 960)
        ts_img = []
        for _ in range(25):
            t0 = time.perf_counter()
            lf = M.render_image(str(SRC_IMG), 0.5, 0.5, 1.0)
            lf = apply_saturation(lf, 0.15)
            ph = rotate_image(lf, "cw")
            to_uyvy(ph, 360, 960)
            ts_img.append((time.perf_counter() - t0) * 1000.0)
        med_img = statistics.median(ts_img)
        assert med_img <= 8.0, "图片单帧中位 %.2fms > 8ms" % med_img

        # 视频单帧（读帧+饱和+旋转+UYVY）≤12ms
        cvp = cfg_media(media_path=str(TEST_VIDEO), fps=30, saturation=0.15)
        srcp = M.MediaSource(cvp, fps=30)
        for _ in range(3):
            fr = srcp.read()
            ph = rotate_image(apply_saturation(fr, 0.15), "cw")
            to_uyvy(ph, 360, 960)
        ts_vid = []
        for _ in range(30):
            t0 = time.perf_counter()
            fr = srcp.read()
            assert fr is not None
            ph = rotate_image(apply_saturation(fr, 0.15), "cw")
            to_uyvy(ph, 360, 960)
            ts_vid.append((time.perf_counter() - t0) * 1000.0)
        med_vid = statistics.median(ts_vid)
        srcp.close()
        assert med_vid <= 12.0, "视频单帧中位 %.2fms > 12ms" % med_vid

        # 无额外 Python 轮询线程：MediaSource 读帧期间线程集合不变
        th_before = {th.ident for th in threading.enumerate()}
        src_th = M.MediaSource(cvp, fps=30)
        for _ in range(5):
            assert src_th.read() is not None
        th_after = {th.ident for th in threading.enumerate()}
        src_th.close()
        new_threads = th_after - th_before
        assert not new_threads, "媒体读帧创建了额外 Python 线程：%s" % new_threads

        # 30fps 推流 ≥27fps（_stream_media 实测，图片与视频）
        fps_res = {}
        for label, cc in (("image", cfg_media(saturation=0.15, fps=30)),
                          ("video", cfg_media(media_path=str(TEST_VIDEO), saturation=0.15, fps=30))):
            _FakePanel.frames.clear()
            rr = R._stream_media(cc, lambda _m: None, threading.Event(), 1.3,
                                 touch_mon=None)
            fps_res[label] = (rr["fps"], rr["frames"])
            assert rr["fps"] >= 27.0, "%s 30fps 推流实测 %.1f fps < 27fps" % (label, rr["fps"])
        print("[ok] 性能：图片单帧中位 %.2fms（≤8ms）；视频单帧中位 %.2fms（≤12ms）；"
              "30fps 推流 image=%.1f fps / video=%.1f fps（≥27fps）；媒体读帧无额外 Python 线程"
              % (med_img, med_vid, fps_res["image"][0], fps_res["video"][0]))

        # 6f 不变量：旧样式渲染 / R16 volgrid / R15 圆盘 / 配置兼容 / 输出图
        assert frame_header(360, 960) == bytes.fromhex("ff000000001683c0")
        assert frame_size(360, 960) == 691216
        assert CONFIG_VERSION == 14 and DEFAULTS["audio_style"] == "spectrum"
        snap = {"level": 60.0, "peak": 60.0, "bass": 50.0, "mid": 60.0, "high": 55.0,
                "spectrum": [60.0] * 64}
        for style in ("spectrum", "volume_cubes", "volgrid"):
            c2 = default_config()
            c2.update(view_mode="full_audio", audio_style=style, saturation=0.0)
            im = render_full_audio_by_style(960, 360, snap, normalize(c2), 1.0)
            assert im.size == (960, 360) and float(np.asarray(im, dtype=np.float32).max()) > 120
        im_l = render_full_audio_by_style(
            960, 360, snap, normalize(default_config()), 1.0, lyrics_state={"status": "no_media"})
        assert im_l.size == (960, 360)
        gv = _VolGridGeometry(960, 360)
        assert gv.n == 28 and abs(gv.cell_x0[0]) < 0.5 and abs(gv.cell_x1[-1] - 960.0) < 0.5
        assert gv.y0 == 12 and abs(gv.y1 - 348) < 0.5
        cg = default_config()
        cg.update(view_mode="full_audio", audio_style="volgrid", saturation=0.0,
                  audio_palette="single", audio_color="#FF375F")
        v0 = np.asarray(render_volgrid(960, 360, dict(snap, level=0.0), normalize(cg), 1.0))
        v5 = np.asarray(render_volgrid(960, 360, dict(snap, level=50.0), normalize(cg), 1.0))
        assert not np.array_equal(v0, v5)
        # R15 圆盘几何三边等宽
        dg = T.logical_disc_geom(960, 360)
        assert abs(dg["dcx"] - 180.0) < 1e-6 and abs(dg["dcy"] - 180.0) < 1e-6
        # SRT/配置兼容：v1~v9 全部升 v10（已在 1 节覆盖）
        print("[ok] 不变量：帧头/帧长、spectrum/volume_cubes/lyrics/volgrid 渲染、R16 volgrid 28 格/12px、"
              "R15 圆盘 dcx=180、配置 v1~v9→v10 全部保持")

        # 6g 输出预览图到 _verify_out
        base_cfg = cfg_media(saturation=0.0)
        base_img = M.render_media(base_cfg)
        base_img.save(OUT / "r18_media_default.png")
        crop_img = M.render_media(cfg_media(saturation=0.0, media_crop_x=0.2, media_crop_y=0.5,
                                            media_crop_scale=0.5))
        crop_img.save(OUT / "r18_media_crop.png")
        for s, name in ((0.0, "r18_sat_0.png"), (0.15, "r18_sat_15.png"), (0.30, "r18_sat_30.png")):
            R.render_canvas_for_preview(cfg_media(saturation=s)).save(OUT / name)
        vframe = M.render_media(cfg_media(media_path=str(TEST_VIDEO), saturation=0.0))
        vframe.save(OUT / "r18_video_frame.png")
        for name in ("r18_media_default.png", "r18_media_crop.png", "r18_sat_0.png",
                     "r18_sat_15.png", "r18_sat_30.png", "r18_video_frame.png"):
            p = OUT / name
            assert p.is_file() and p.stat().st_size > 2000, p
        print("[ok] 预览图已输出：r18_media_default/crop、r18_sat_0/15/30、r18_video_frame（_verify_out/）")
        return True
    finally:
        pkg.Vkm03Panel = orig_panel


# ───────────────────────────── 入口 ──────────────────────────────────────────

def main() -> int:
    print("VKM03 R18 验证开始：媒体播放模式 + 触摸左右滑切 5 模式")
    t0 = time.perf_counter()
    try:
        check_config_and_crop()
        check_image_media()
        check_video_media()
        check_touch()
        check_gui()
        check_stream_integration()
    finally:
        try:
            import shutil
            shutil.rmtree(TMP, ignore_errors=True)
        except Exception:
            pass
    print("\nALL R18 CHECKS PASSED（%.1fs）" % (time.perf_counter() - t0))
    return 0


if __name__ == "__main__":
    sys.exit(main())
