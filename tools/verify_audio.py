#!/usr/bin/env python3
"""离线验证 R6 拾音灯（音频可视化）：模块 / 线程 / 渲染 / 布局 / 向后兼容。

不碰 USB。覆盖：
  1. 配置：15 项（原 12 + audio_level/audio_bands/audio_bass）；默认 audio_source=loopback；
     旧 12 项配置（无 audio 字段）normalize 后自动补齐新项且旧项顺序/标题/颜色保留。
  2. 音频采集（真实声卡）：
     - 默认输出 loopback 试采一次（无声时预期 level≈0 的快照；失败 N/A 不崩溃）；
     - VB-Audio Virtual Cable 闭环：向 "CABLE Input" 播放 440Hz 测试音，
       从该设备的 loopback 录制 → 断言 mid 段能量高、电平在合理区间（真实链路证明）；
     - 麦克风试采一次（返回快照或 None，不抛异常）。
  3. 后台线程 AudioMonitor：mock 模式电平随时间变化；异常 mock → None；
     不存在的设备 → None + last_error，且 stop() 能干净退出；真实 cable + 测试音 → 非零电平。
  4. 失败安全：audio 为 None / 缺字段 / NaN / 越界 / 脏类型 时 draw_panel 不抛异常并显示 N/A。
  5. 渲染：mock 数据生成 _verify_out/audio_preview.png；断言语音色像素存在；
     布局 compute_layout：默认 & 15 项全开均不重叠、不越出主体卡片、行高合理。
  6. 帧头/帧长不变：ff 00 00 00 00 16 83 c0 / 691216 字节。

用法： python tools/verify_audio.py
"""

from __future__ import annotations

import math
import sys
import threading
import time
import warnings
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
warnings.filterwarnings("ignore")

from PIL import Image, ImageDraw  # noqa: E402

from vkm03 import audio as A  # noqa: E402
from vkm03.config import (  # noqa: E402
    ITEM_DEFS, default_config, has_audio_items, normalize, visible_items,
)
from vkm03.monitor_panel import (  # noqa: E402
    LOGICAL_H, LOGICAL_W, MetricsCollector, compute_layout, draw_panel,
)
from vkm03.protocol import frame_header, frame_size  # noqa: E402
from vkm03.runner import render_canvas_for_preview  # noqa: E402

OUT = ROOT / "_verify_out"
LEFT_W = int(LOGICAL_W * 0.667)
PANEL_W = LOGICAL_W - LEFT_W
CABLE_NAME = "CABLE Input"


def colorful_desktop() -> Image.Image:
    """与 verify_ios 一致的柔和伪桌面（真实截图存在时优先用真实截图）。"""
    shot = OUT / "source_1920x1080.png"
    if shot.exists():
        try:
            return Image.open(shot).convert("RGB")
        except Exception:
            pass
    img = Image.new("RGB", (1920, 1080), (100, 105, 120))
    d = ImageDraw.Draw(img)
    d.rectangle([0, 0, 700, 1080], fill=(70, 120, 180))
    d.rectangle([700, 0, 1300, 1080], fill=(140, 100, 170))
    d.rectangle([1300, 0, 1920, 1080], fill=(190, 140, 90))
    d.rectangle([120, 140, 620, 620], fill=(90, 150, 120))
    return img


def has_color_near(im: Image.Image, target, tol=12, box=None) -> bool:
    region = im.crop(box) if box else im
    for p in region.getdata():
        if all(abs(c - t) <= tol for c, t in zip(p[:3], target)):
            return True
    return False


def check_config():
    print("\n== 1. 配置 / 向后兼容 ==")
    ids = [d["id"] for d in ITEM_DEFS]
    assert len(ids) == 15, ids
    assert ids[-3:] == ["audio_level", "audio_bands", "audio_bass"], ids[-3:]
    assert ids[:12] == ["cpu", "mem", "gpu", "net", "net_up", "net_down",
                        "wb_total", "wb_running", "wb_model", "wb_status",
                        "source", "clock"], ids[:12]
    cfg = default_config()
    assert cfg["audio_source"] == "loopback" and cfg["audio_device"] == ""
    by_id = {it["id"]: it for it in cfg["items"]}
    assert by_id["audio_level"]["visible"] is True
    assert by_id["audio_level"]["color"] == "#FF375F"
    assert by_id["audio_bands"]["visible"] is True
    assert by_id["audio_bands"]["color"] == "#00C7BE"
    assert by_id["audio_bass"]["visible"] is False
    assert has_audio_items(cfg) is True
    print("[ok] 默认配置 15 项；audio_level/audio_bands 默认可见，audio_bass 默认隐藏")

    # 旧 12 项配置（R5 保存的 config.json，无 audio 字段）→ 自动补齐
    old = {
        "version": 1, "title": "MY PC", "rotate": "ccw", "fps": 12.0,
        "refresh": 0.5, "left_ratio": 0.6, "monitor": 2,
        "items": [
            {"id": "cpu", "label": "处理器", "color": "#FFD60A", "visible": True},
            {"id": "mem", "label": "内存", "color": "#30D158", "visible": False},
            {"id": "gpu", "label": "GPU", "color": "#FF9F0A", "visible": True},
            {"id": "net", "label": "网络", "color": "#BF5AF2", "visible": True},
            {"id": "net_up", "label": "上行", "color": "#0A84FF", "visible": False},
            {"id": "net_down", "label": "下行", "color": "#BF5AF2", "visible": False},
            {"id": "wb_total", "label": "会话", "color": "#F5F7FA", "visible": True},
            {"id": "wb_running", "label": "运行中", "color": "#F5F7FA", "visible": True},
            {"id": "wb_model", "label": "模型", "color": "#96C8FF", "visible": True},
            {"id": "wb_status", "label": "状态", "color": "#96C8FF", "visible": True},
            {"id": "source", "label": "数据源", "color": "#96C8FF", "visible": True},
            {"id": "clock", "label": "时间", "color": "#96C8FF", "visible": True},
        ],
    }
    n = normalize(old)
    nids = [it["id"] for it in n["items"]]
    assert len(nids) == 15 and nids[:12] == [it["id"] for it in old["items"]]
    assert n["items"][0]["label"] == "处理器" and n["items"][0]["color"] == "#FFD60A"
    assert n["items"][1]["visible"] is False
    assert n["title"] == "MY PC" and n["rotate"] == "ccw" and n["refresh"] == 0.5
    assert n["audio_source"] == "loopback" and n["audio_device"] == ""
    tail = {it["id"]: it for it in n["items"][12:]}
    assert tail["audio_level"]["visible"] is True and tail["audio_bands"]["visible"] is True
    assert tail["audio_bass"]["visible"] is False
    # 脏值
    n2 = normalize({"audio_source": "speaker", "audio_device": 123,
                    "items": [{"id": "audio_level", "label": "", "color": "bad"}]})
    assert n2["audio_source"] == "loopback" and n2["audio_device"] == "123"
    assert [it["id"] for it in n2["items"]][:1] == ["audio_level"]
    assert len(n2["items"]) == 15
    print("[ok] 旧 12 项配置自动补齐 3 个拾音项；旧顺序/标题/颜色/参数保留；脏值归一化")


def check_real_audio():
    print("\n== 2. 真实声卡采集 ==")
    info = A.probe()
    print("[probe] soundcard=%s ok=%s speakers=%d mics=%d default_speaker=%r default_mic=%r err=%s"
          % (info["soundcard"], info["ok"], len(info["speakers"]),
             len(info["microphones"]), info["default_speaker"],
             info["default_microphone"], info["error"]))
    assert info["ok"], info["error"]

    # 2a) 默认输出 loopback 试采（当前无声 → level 0 的快照）
    t0 = time.perf_counter()
    snap_def = A.sample_once("loopback", seconds=0.3)
    print("[loopback-default] %.0fms -> %s" % ((time.perf_counter() - t0) * 1000, snap_def))
    if snap_def is not None:
        assert 0.0 <= snap_def["level"] <= 100.0
        assert snap_def["source_kind"] == "loopback"
        assert "device" in snap_def and snap_def["device"]
    else:
        print("[warn] 默认输出 loopback 采样返回 None（将显示 N/A）；继续用虚拟声卡验证真实链路")

    # 2b) 麦克风试采（是否可用取决于硬件，不强制非 None）
    snap_mic = A.sample_once("mic", seconds=0.25)
    print("[mic] -> %s" % (None if snap_mic is None else
                           {k: snap_mic.get(k) for k in ("level", "source", "device")}))

    # 2c) VB-Audio Virtual Cable 闭环：播 440Hz 测试音 → loopback 采回
    speakers = [s.name for s in A._import_soundcard().all_speakers()]
    cable = next((s for s in speakers if CABLE_NAME in s), None)
    if cable is None:
        print("[skip] 未发现 VB-Audio Virtual Cable，跳过真实环回测试")
        return
    sc = A._import_soundcard()
    import numpy as np
    spk = next(s for s in sc.all_speakers() if CABLE_NAME in s.name)
    sr = 48000
    dur = 1.6
    tt = np.linspace(0, dur, int(sr * dur), endpoint=False)
    tone = (0.35 * np.sin(2 * math.pi * 440.0 * tt)).astype(np.float32)

    def play():
        try:
            with spk.player(samplerate=sr, channels=1) as p:
                p.play(tone)
        except Exception as exc:  # pragma: no cover
            print("[warn] 播放测试音失败：%s" % exc)

    th = threading.Thread(target=play, daemon=True)
    th.start()
    time.sleep(0.15)
    t0 = time.perf_counter()
    snap = A.sample_once("loopback", seconds=0.45, device=CABLE_NAME)
    ms = (time.perf_counter() - t0) * 1000
    th.join(timeout=3.0)
    print("[cable-loopback tone] %.0fms -> %s" % (ms, snap))
    assert snap is not None, "虚拟声卡 loopback 采样失败"
    assert snap["source_kind"] == "loopback"
    assert CABLE_NAME.lower() in snap["device"].lower()
    assert 35.0 <= snap["level"] <= 100.0, "440Hz 测试音电平异常：%s" % snap["level"]
    assert snap["mid"] > 40.0 and snap["mid"] > snap["bass"] + 20.0, (
        "440Hz 应落在中频段：bass=%s mid=%s high=%s"
        % (snap["bass"], snap["mid"], snap["high"]))
    assert snap["mid"] > snap["high"] + 20.0, snap
    print("[ok] 真实 loopback 环回：level=%.1f peak=%.1f bass=%.1f mid=%.1f high=%.1f（440Hz 落在中频段）"
          % (snap["level"], snap["peak"], snap["bass"], snap["mid"], snap["high"]))

    # 2d) AudioMonitor 后台线程（真实设备 + 测试音）
    th2 = threading.Thread(target=play, daemon=True)
    th2.start()
    time.sleep(0.1)
    mon = A.AudioMonitor(source="loopback", device=CABLE_NAME).start()
    time.sleep(0.9)
    snap_t = mon.snapshot()
    err = mon.last_error()
    act = mon.active_source()
    mon.stop(timeout=1.5)
    th2.join(timeout=3.0)
    print("[thread cable] snapshot=%s active=%s err=%s"
          % (None if snap_t is None else
             {k: round(snap_t[k], 1) for k in ("level", "peak", "bass", "mid", "high")},
             act, err))
    assert snap_t is not None and snap_t["level"] > 30.0, snap_t
    assert snap_t["source_kind"] == "loopback" and act["source"] == "loopback"
    print("[ok] AudioMonitor 后台线程真实采集 OK（level=%.1f，source=%s）"
          % (snap_t["level"], snap_t["source"]))


def check_thread_mock_and_failures():
    print("\n== 3. 后台线程 / 失败安全 ==")
    # 3a) mock 变化
    def wave(t):
        lvl = 50.0 + 45.0 * math.sin(t * 6.0)
        return {"level": lvl, "peak": min(100.0, lvl + 8), "bass": 80 - (lvl % 41),
                "mid": 40 + (lvl % 37), "high": 20 + (lvl % 23)}

    mon = A.AudioMonitor(mock=wave).start()
    seen = []
    t0 = time.monotonic()
    while time.monotonic() - t0 < 0.8:
        s = mon.snapshot()
        if s is not None:
            seen.append(s["level"])
        time.sleep(0.04)
    mon.stop()
    assert len(seen) >= 5 and (max(seen) - min(seen)) > 10.0, seen
    print("[ok] mock 后台线程：%d 次快照，level 范围 %.1f~%.1f（电平在跳动）"
          % (len(seen), min(seen), max(seen)))

    # 3b) mock 抛异常 → None
    def bad(_t):
        raise RuntimeError("boom")
    mon_bad = A.AudioMonitor(mock=bad).start()
    time.sleep(0.2)
    assert mon_bad.snapshot() is None
    assert "boom" in (mon_bad.last_error() or "")
    mon_bad.stop()
    print("[ok] mock 异常 → snapshot=None / last_error=%r" % mon_bad.last_error())

    # 3c) 不存在的设备 → 降级后 N/A，线程可干净停止
    mon_dev = A.AudioMonitor(source="loopback",
                             device="__no_such_device_VKM03__").start()
    time.sleep(1.2)
    snap = mon_dev.snapshot()
    err = mon_dev.last_error()
    t0 = time.perf_counter()
    mon_dev.stop(timeout=2.0)
    dt = (time.perf_counter() - t0) * 1000
    print("[device-missing] snapshot=%s last_error=%r stop=%.0fms" % (snap, err, dt))
    assert snap is None and err, (snap, err)
    assert dt < 2500
    print("[ok] 无可用设备 → N/A 不崩溃，线程可干净退出")

    # 3d) 脏指标渲染不抛异常
    base = MetricsCollector()
    m = base.collect()
    for bad_audio in (None, {}, "garbage", 123, {"level": float("nan"), "bass": "x"},
                      {"level": 999, "peak": -5, "bass": None, "mid": [], "high": 1e9}):
        mm = dict(m)
        mm["audio"] = bad_audio
        img = draw_panel(PANEL_W, LOGICAL_H, mm, desktop_bg=None,
                         config=default_config())
        assert img.size == (PANEL_W, LOGICAL_H)
    print("[ok] 脏/缺失 audio 指标渲染 6 种情况均不抛异常（N/A 降级）")


def check_layout_and_render():
    print("\n== 4. 布局 / 预览渲染 ==")
    # 布局：默认配置
    cfg = default_config()
    lay = compute_layout(PANEL_W, LOGICAL_H, cfg)
    rows = lay["rows"]
    types = [r["type"] for r in rows]
    assert types.count("audio_meter") == 1 and types.count("audio_bars") == 1
    assert lay["scale"] >= 0.92, lay["scale"]
    prev = None
    for r in rows:
        assert r["y1"] > r["y0"] + 15.0, r
        if prev is not None:
            assert abs(r["y0"] - prev) < 1e-6, ("行间出现空隙/重叠", prev, r["y0"])
        prev = r["y1"]
    assert rows[0]["y0"] >= lay["body_top"] + 2
    assert rows[-1]["y1"] <= lay["body_bottom"] + 0.01, (rows[-1]["y1"], lay["body_bottom"])
    print("[ok] 默认布局：%d 行，scale=%.3f，总高 %.1f / 可用 %.1f，无重叠越界"
          % (len(rows), lay["scale"], rows[-1]["y1"] - rows[0]["y0"], lay["usable"]))

    # 布局：15 项全开（密集模式自动去分组标题）
    cfg_all = default_config()
    for it in cfg_all["items"]:
        it["visible"] = True
    lay2 = compute_layout(PANEL_W, LOGICAL_H, cfg_all)
    rows2 = lay2["rows"]
    assert lay2["scale"] >= 0.9, lay2["scale"]
    assert min(r["h"] for r in rows2 if r["type"] != "section") >= 16.5
    prev = None
    for r in rows2:
        if prev is not None:
            assert abs(r["y0"] - prev) < 1e-6
        prev = r["y1"]
    assert rows2[-1]["y1"] <= lay2["body_bottom"] + 0.01
    assert any(r["type"] == "audio_band" for r in rows2)
    print("[ok] 15 项全开布局：%d 行，scale=%.3f，最小行高 %.1f，无重叠越界"
          % (len(rows2), lay2["scale"],
             min(r["h"] for r in rows2 if r["type"] != "section")))

    # 预览：mock 音频数据（level=72 peak=84 bass=86 mid=54 high=33）
    collector = MetricsCollector()
    collector.collect()
    time.sleep(0.15)
    metrics = collector.collect()
    snap = A.make_snapshot(level=72, peak=84, bass=86, mid=54, high=33)
    desktop = colorful_desktop()
    OUT.mkdir(exist_ok=True)
    canvas = render_canvas_for_preview(cfg, metrics=metrics, desktop=desktop, audio=snap)
    assert canvas.size == (LOGICAL_W, LOGICAL_H), canvas.size
    out_png = OUT / "audio_preview.png"
    canvas.save(out_png)
    panel = canvas.crop((LEFT_W, 0, LOGICAL_W, LOGICAL_H))
    assert has_color_near(panel, (255, 55, 95)), "缺少音量电平表主色 #FF375F"
    assert has_color_near(panel, (0, 199, 190)), "缺少频谱条主色 #00C7BE"
    assert has_color_near(panel, (255, 255, 255)), "缺少峰值保持白色标记"
    # 非空槽颜色存在（22 段里未点亮部分）
    n_pink = sum(1 for p in panel.getdata()
                 if abs(p[0] - 255) <= 8 and abs(p[1] - 55) <= 10 and abs(p[2] - 95) <= 10)
    # N/A 渲染与有声渲染必须不同（证明确实由数据驱动）
    m_na = dict(metrics)
    m_na["audio"] = None
    panel_na = draw_panel(PANEL_W, LOGICAL_H, m_na, desktop_bg=desktop, config=cfg)
    panel_on = draw_panel(PANEL_W, LOGICAL_H, {**metrics, "audio": snap},
                          desktop_bg=desktop, config=cfg)
    diff = sum(1 for a, b in zip(panel_na.getdata(), panel_on.getdata()) if a != b)
    assert diff > 300, diff
    panel_na.save(OUT / "audio_preview_na_panel.png")
    print("[ok] 渲染 %s；电平表主色像素 %d，有声/无声面板差异像素 %d（数据驱动）"
          % (out_png, n_pink, diff))

    # 15 项全开渲染也保存一张（肉眼核对密集模式无重叠）
    canvas2 = render_canvas_for_preview(cfg_all, metrics=metrics, desktop=desktop, audio=snap)
    canvas2.save(OUT / "audio_preview_all_items.png")
    print("[ok] 另存全 15 项预览 %s" % (OUT / "audio_preview_all_items.png"))


def check_protocol_unchanged():
    print("\n== 5. 帧头/帧长回归 ==")
    hdr = frame_header(360, 960)
    assert hdr == bytes.fromhex("ff000000001683c0"), hdr.hex()
    assert frame_size(360, 960) == 691216
    print("[ok] 帧头 %s，帧长 %d（与 R1 修复值一致）" % (hdr.hex(" "), frame_size(360, 960)))


def main():
    check_config()
    check_real_audio()
    check_thread_mock_and_failures()
    check_layout_and_render()
    check_protocol_unchanged()
    print("\n全部通过。预览：", OUT / "audio_preview.png")


if __name__ == "__main__":
    main()
