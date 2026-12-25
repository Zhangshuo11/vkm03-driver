"""按配置推流引擎（R5/R6/R7）：GUI 与 exe selftest 共用。

两种显示模式（config["view_mode"]）：
  - split（默认）：抓主屏 → 左侧 fit 桌面 + 右侧毛玻璃监控面板 → 逻辑 960x360
    → rotate cw/ccw → 物理 360x960 → bulk 推帧。
  - full_audio（R7 全屏拾音灯）：整块副屏只显示音频可视化——**不抓屏、不毛玻璃、
    不画监控面板/文字**；直接由 vkm03.visualizer 渲染整屏频谱柱（支持单色/双色渐变/
    彩虹 + 彩虹流动），再 rotate → 物理 360x960 推帧；无音源时显示 N/A 不崩溃。

R6 拾音灯（split 模式）：配置里有可见的 audio_* 监控项时，启动 vkm03.audio.AudioMonitor
后台线程采集（loopback 系统声音优先，失败降级麦克风，都失败 N/A 不崩溃）。
面板拆成「毛玻璃底图（按 refresh 低频重算）+ 内容（每帧重绘，~6ms）」。

R7：full_audio 模式始终启动音频后台线程（不受监控项可见性影响）。
R8：full_audio 下按 config["audio_style"] 选择渲染器：
    spectrum（默认，R7 整屏频谱）/ volume_cubes（音量立方块，仅看 level）/
    lyrics（SMTC 正在播放 + 本地/在线歌词匹配 + 后台低频轮询，无歌词友好降级）。

MIT License.
"""

from __future__ import annotations

import threading
import time
import zlib

from .capture import grab_monitor, rotate_image
from .color import apply_saturation
from .config import has_audio_items, needs_audio, normalize
from . import media as media_mod
from . import clock as clock_mod
from . import keyboard as keyboard_mod
try:  # R30：打字仪表盘渲染模块（由 Trae 维护；暂时不存在/导入失败时用内部兜底 placeholder 帧）
    from . import typing as typing_mod
except Exception:
    typing_mod = None
from . import touch as touch_mod
from . import seek as seek_mod
from .monitor_panel import (
    LOGICAL_W, LOGICAL_H, MetricsCollector, build_backdrop, build_canvas,
    draw_panel,
)
from .visualizer import (
    FullAudioVisualizer, LyricsVisualizer, VolGridVisualizer,
    VolumeCubesVisualizer, render_full_audio, render_full_audio_by_style,
    render_lyrics, render_volume_cubes, render_volgrid,
)


def _noop(_msg: str) -> None:
    pass


def _fmt_audio(snap) -> str:
    if not isinstance(snap, dict):
        return "N/A（无可用音源）"
    return ("level=%d peak=%d bass=%d mid=%d high=%d source=%s device=%s"
            % (round(snap.get("level", 0)), round(snap.get("peak", 0)),
               round(snap.get("bass", 0)), round(snap.get("mid", 0)),
               round(snap.get("high", 0)), snap.get("source", "?"),
               snap.get("device", "?")))


def _sample_audio_once(cfg: dict):
    """同步采样一次真实音频（预览用）；任何异常返回 None（→ N/A）。"""
    try:
        from .audio import sample_once
        return sample_once(cfg["audio_source"], seconds=0.3,
                           device=cfg.get("audio_device") or None)
    except Exception:
        return None


def _typing_empty_snap() -> dict:
    """R30：打字仪表盘空状态快照（契约字段齐全）。"""
    try:
        return keyboard_mod.empty_typing_snapshot(False)
    except Exception:
        t = time.monotonic()
        return {"available": False, "keys": [], "count": 0, "cpm": 0.0, "wpm": 0.0,
                "last_ch": "", "last_t": None, "burst": 0, "started_t": t, "now": t}


def _typing_fallback_frame(w: int, h: int, cfg: dict | None = None):
    """R30：typing 渲染模块缺失/异常时的兜底帧（不依赖 vkm03.typing）。"""
    try:
        if typing_mod is not None:
            fn = getattr(typing_mod, "placeholder_frame", None)
            if callable(fn):
                try:
                    return fn(w, h)
                except Exception:
                    pass
    except Exception:
        pass
    from PIL import Image, ImageDraw
    img = Image.new("RGB", (int(w), int(h)), (9, 12, 24))
    try:
        d = ImageDraw.Draw(img)
        style = str((cfg or {}).get("typing_style") or "neon")
        d.text((24, 24), "TYPING DASHBOARD", fill=(120, 200, 255))
        d.text((24, 48), "renderer pending / fallback  style=%s" % style,
               fill=(150, 170, 200))
    except Exception:
        pass
    return img


def _render_typing_frame(w: int, h: int, snap, cfg, t: float):
    """R30：调用 typing_mod.render_typing；任何异常回退兜底帧。"""
    try:
        if typing_mod is not None:
            fn = getattr(typing_mod, "render_typing", None)
            if callable(fn):
                return fn(w, h, snap, cfg=cfg, t=t)
    except Exception:
        pass
    return _typing_fallback_frame(w, h, cfg)


def render_canvas_for_preview(cfg: dict, metrics: dict | None = None,
                              desktop=None, audio=None, t: float | None = None,
                              lyrics=None, typing_snap=None):
    """渲染一张 960x360 逻辑画布（离线预览 / GUI 预览用）。

    split 模式：desktop=None 时尝试抓主屏，抓不到用合成桌面兜底；audio=None 且配置
    有可见拾音项时同步采样一次真实音频（失败则 N/A）；可注入 metrics/desktop/audio。
    full_audio 模式（R7/R8）：**不抓屏、不采集系统指标、不调用 draw_panel**，按
    audio_style 渲染：spectrum 整屏频谱 / volume_cubes 音量立方块 / lyrics 歌词。
    audio 参数：dict 且非空 → 作为快照；{} 或其他空值 → N/A；省略（None）→ 同步
    采样一次真实音频（失败则 N/A）。t 为节拍/彩虹流动/歌词动画时间（秒）。
    lyrics 参数（仅 lyrics 样式）：显式传入歌词状态 dict；省略则同步探测一次当前
    媒体（SMTC → 窗口标题降级 → 本地/在线歌词；失败降级为空状态，不抛异常）。
    """
    cfg = normalize(cfg)

    if cfg["view_mode"] == "typing":
        # R30 打字仪表盘：不抓屏、不采音频、不采系统指标；snap 为空状态或预览注入
        snap = typing_snap if isinstance(typing_snap, dict) else _typing_empty_snap()
        tt = time.perf_counter() if t is None else t
        frame = _render_typing_frame(LOGICAL_W, LOGICAL_H, snap, cfg, tt)
        return _apply_sat(frame, cfg["saturation"])

    if cfg["view_mode"] == "clock":
        # R26 大屏时钟：纯本地系统时钟，不抓屏、不采集音频；统一 _apply_sat
        try:
            frame = clock_mod.render_clock(LOGICAL_W, LOGICAL_H, cfg=cfg)
        except Exception:
            frame = clock_mod.placeholder_frame(LOGICAL_W, LOGICAL_H)
        return _apply_sat(frame, cfg["saturation"])

    if cfg["view_mode"] == "media":
        # R18 媒体播放：不采样音频、不抓屏；render_media 不含饱和度，这里统一 _apply_sat
        try:
            frame = media_mod.render_media(cfg)
        except Exception:
            frame = media_mod.placeholder_frame(media_mod.MSG_UNREADABLE)
        return _apply_sat(frame, cfg["saturation"])

    if cfg["view_mode"] == "full_audio":
        style = cfg["audio_style"]
        if audio is None:
            snap = _sample_audio_once(cfg)
        elif isinstance(audio, dict) and audio:
            snap = audio
        else:
            snap = None
        tt = time.perf_counter() if t is None else t
        if style == "lyrics":
            if lyrics is None:
                try:
                    from .lyrics import probe_lyrics
                    lyr = probe_lyrics(cfg, online_timeout=3.0)
                except Exception:
                    lyr = None
            else:
                lyr = lyrics if isinstance(lyrics, dict) else {}
            return _apply_sat(render_lyrics(LOGICAL_W, LOGICAL_H, lyr, snap, cfg, tt),
                              cfg["saturation"])
        if style == "volume_cubes":
            return _apply_sat(render_volume_cubes(LOGICAL_W, LOGICAL_H, snap, cfg, tt),
                              cfg["saturation"])
        if style == "volgrid":
            return _apply_sat(render_volgrid(LOGICAL_W, LOGICAL_H, snap, cfg, tt),
                              cfg["saturation"])
        return _apply_sat(render_full_audio(LOGICAL_W, LOGICAL_H, snap, cfg, tt),
                          cfg["saturation"])

    # ── split：原有分区监控路径（与 R6 完全一致）────────────────────────────
    if metrics is None:
        collector = MetricsCollector()
        collector.collect()
        time.sleep(0.15)
        metrics = collector.collect()
    if audio is not None:
        metrics = {**metrics, "audio": audio}
    elif has_audio_items(cfg) and "audio" not in metrics:
        snap = _sample_audio_once(cfg)
        metrics = {**metrics, "audio": snap}
    if desktop is None:
        try:
            desktop = grab_monitor(cfg["monitor"])
        except Exception:
            desktop = _synthetic_desktop()
    left_w = int(LOGICAL_W * cfg["left_ratio"])
    left_w = max(1, min(LOGICAL_W - 1, left_w))
    panel_w = LOGICAL_W - left_w
    panel_bg = draw_panel(panel_w, LOGICAL_H, metrics,
                          desktop_bg=desktop, config=cfg)
    canvas = build_canvas(desktop, metrics,
                          left_ratio=cfg["left_ratio"], panel_bg=panel_bg)
    return _apply_sat(canvas, cfg["saturation"])


def _apply_sat(image, saturation):
    """R17：推流/预览统一的饱和度后处理（0 时原样返回，逐像素一致）。"""
    return apply_saturation(image, saturation)


def _synthetic_desktop():
    """抓屏失败时的合成桌面（渐变 + 色块），仅用于 split 预览兜底。"""
    from PIL import Image, ImageDraw
    img = Image.new("RGB", (1920, 1080), (96, 102, 118))
    d = ImageDraw.Draw(img)
    d.rectangle([0, 0, 680, 1080], fill=(70, 120, 180))
    d.rectangle([680, 0, 1260, 1080], fill=(140, 100, 170))
    d.rectangle([1260, 0, 1920, 1080], fill=(190, 140, 90))
    d.rectangle([140, 160, 600, 620], fill=(90, 150, 120))
    d.rectangle([760, 220, 1160, 740], fill=(160, 165, 175))
    d.text((180, 330), "DESKTOP", fill=(235, 238, 245))
    return img


def _wait_rest(stop_event: threading.Event, rest: float,
               wake_event: threading.Event | None = None) -> None:
    """R14：精确等待 rest 秒，期间可被 stop_event 中断；R24 可被配置更新事件唤醒。"""
    if rest <= 0:
        return
    end = time.perf_counter() + rest
    while not stop_event.is_set():
        if wake_event is not None and wake_event.is_set():
            return
        left = end - time.perf_counter()
        if left <= 0:
            return
        time.sleep(left if left < 0.005 else 0.005)


def _warm_up(render_fn=None):
    """R14：预热渲染/转换代码路径（字体、几何、掩码缓存、PIL YCbCr 转换），不计入推流计时。"""
    try:
        if render_fn is not None:
            render_fn()
    except Exception:
        pass
    try:
        from PIL import Image
        from .color import to_uyvy
        to_uyvy(Image.new("RGB", (360, 960), (0, 0, 0)), 360, 960)
    except Exception:
        pass


class _FramePipeline:
    """R14：主线程渲染/旋转/UYVY 构帧，后台线程 USB bulk 写帧（双缓冲流水线）。

    USB bulk 纯写一帧约 33~35ms（实测上限 ~29.8fps），而渲染+旋转+UYVY 约 12ms：
    串行只能 ~20fps，流水线后主线程在写线程写第 N 帧时构建第 N+1 帧，帧周期≈写耗时。
    - `submit(frame)`：帧槽只有 1 个（正在写 1 帧 + 待写 1 帧），槽满则阻塞（背压）；
    - 写线程异常：记录后在主线程下一次 `submit` / `finish` 原样抛出（与原先同步
      show 抛错的失败语义一致，推流循环不需要感知线程）；
    - `finish()` 等最后一帧写完并抛错；`close()` 只收尾线程（幂等、不抛，供 finally）。
    """

    def __init__(self, panel):
        self.panel = panel
        self._cv = threading.Condition()
        self._pending: bytes | None = None
        self._busy = False
        self._stop = False
        self._err: BaseException | None = None
        self.written = 0
        self._thread = threading.Thread(target=self._run, name="vkm03-usb-writer",
                                        daemon=True)
        self._thread.start()

    def _run(self) -> None:
        while True:
            with self._cv:
                while self._pending is None and not self._stop:
                    self._cv.wait()
                if self._pending is None:
                    return
                frame = self._pending
                self._pending = None
                self._busy = True
            try:
                self.panel.show_bytes(frame)
            except BaseException as exc:      # noqa: BLE001 - 交给主线程原样抛出
                with self._cv:
                    self._busy = False
                    self._err = exc
                    self._stop = True
                    self._cv.notify_all()
                return
            with self._cv:
                self._busy = False
                self.written += 1
                self._cv.notify_all()

    def submit(self, frame: bytes) -> None:
        with self._cv:
            while self._pending is not None and self._err is None and not self._stop:
                self._cv.wait()
            if self._err is not None:
                raise self._err
            if self._stop:
                raise RuntimeError("USB 写线程已停止")
            self._pending = frame
            self._cv.notify_all()

    def finish(self) -> None:
        """等最后一帧写完；写线程若出错在此原样抛出。"""
        with self._cv:
            while (self._pending is not None or self._busy) and self._err is None:
                self._cv.wait()
            self._stop = True
            self._cv.notify_all()
            err = self._err
        if self._thread.is_alive():
            self._thread.join(timeout=5.0)
        if err is not None:
            raise err

    def close(self) -> None:
        try:
            with self._cv:
                self._stop = True
                self._cv.notify_all()
            if self._thread.is_alive():
                self._thread.join(timeout=5.0)
        except Exception:
            pass


def _start_audio(cfg: dict, on_log):
    """按需启动后台音频采集线程（失败安全，返回 AudioMonitor 或 None）。"""
    audio_mon = None
    if needs_audio(cfg):
        try:
            from .audio import AudioMonitor
            audio_mon = AudioMonitor(source=cfg["audio_source"],
                                     device=cfg.get("audio_device") or None)
            audio_mon.start()
            on_log("[stream] 拾音灯：后台采集已启动（source=%s device=%s）"
                   % (cfg["audio_source"], cfg.get("audio_device") or "默认设备"))
        except Exception as exc:
            audio_mon = None
            on_log("[stream] 拾音灯初始化失败（降级 N/A）：%s: %s"
                   % (type(exc).__name__, exc))
    return audio_mon


def _stop_audio(audio_mon, on_log) -> None:
    if audio_mon is None:
        return
    try:
        snap = audio_mon.snapshot()
        if snap is None:
            on_log("[stream] 拾音灯最终状态：%s（%s）"
                   % (_fmt_audio(None), audio_mon.last_error() or "未知原因"))
        else:
            on_log("[stream] 拾音灯最终状态：%s" % _fmt_audio(snap))
    except Exception:
        pass
    try:
        audio_mon.stop()
    except Exception:
        pass


def _stream_split(cfg: dict, on_log, stop_event: threading.Event,
                  seconds: float | None, audio_mon, touch_mon=None,
                  on_mode_swipe=None) -> dict:
    """split 模式主循环：左桌面 + 右毛玻璃监控面板（R6 行为不变；R18 每帧 poll 触摸横滑）。"""
    from . import Vkm03Panel

    collector = MetricsCollector(audio=audio_mon)
    metrics = collector.collect()
    left_ratio = cfg["left_ratio"]
    left_w = int(LOGICAL_W * left_ratio)
    left_w = max(1, min(LOGICAL_W - 1, left_w))
    panel_w = LOGICAL_W - left_w
    interval = 1.0 / max(cfg["fps"], 0.1)
    refresh = max(cfg["refresh"], 0.1)
    rotate = cfg["rotate"]
    audio_live = audio_mon is not None

    pushed = 0
    blur_count = 0
    errors = 0
    header_hex = ""
    t_start = time.perf_counter()
    with Vkm03Panel(width=360, height=960, verbose=False) as panel:
        header_hex = panel.header.hex(" ")
        on_log("[stream] 已接管副屏，开始推流（帧头 %s）" % header_hex)
        desktop = grab_monitor(cfg["monitor"])
        # 毛玻璃底图按 refresh 低频重算；面板内容很便宜，拾音灯可见时每帧重绘
        backdrop = build_backdrop(panel_w, LOGICAL_H, desktop, cfg)
        blur_count += 1
        panel_cache = draw_panel(panel_w, LOGICAL_H, metrics, config=cfg,
                                 _backdrop=backdrop)
        next_refresh = time.perf_counter() + refresh
        _warm_up(lambda: build_canvas(desktop, metrics, left_ratio=left_ratio,
                                      panel_bg=panel_cache))
        # 计时从首帧缓存就绪后开始（排除设备连接/初始化/预热耗时，与 monitor.py 口径一致）
        t_start = time.perf_counter()
        deadline = (t_start + seconds) if seconds else None
        pipeline = _FramePipeline(panel)
        try:
            while not stop_event.is_set():
                if deadline and time.perf_counter() >= deadline:
                    break
                t0 = time.perf_counter()
                desktop = grab_monitor(cfg["monitor"])
                if audio_live:
                    # 只读音频线程快照（非阻塞），让电平条每帧都跳动
                    metrics["audio"] = audio_mon.snapshot()
                if time.perf_counter() >= next_refresh:
                    metrics = collector.collect()
                    backdrop = build_backdrop(panel_w, LOGICAL_H, desktop, cfg)
                    blur_count += 1
                    panel_cache = draw_panel(panel_w, LOGICAL_H, metrics,
                                             config=cfg, _backdrop=backdrop)
                    next_refresh = time.perf_counter() + refresh
                elif audio_live:
                    panel_cache = draw_panel(panel_w, LOGICAL_H, metrics,
                                             config=cfg, _backdrop=backdrop)
                logical = build_canvas(desktop, metrics, left_ratio=left_ratio,
                                       panel_bg=panel_cache)
                logical = _apply_sat(logical, cfg.get("saturation", 0.15))
                physical = rotate_image(logical, rotate)
                pipeline.submit(panel.build_frame(physical))
                _poll_touch(touch_mon, on_mode_swipe)
                rest = interval - (time.perf_counter() - t0)
                if rest > 0:
                    _wait_rest(stop_event, rest)
            pipeline.finish()
            pushed = pipeline.written
        finally:
            pipeline.close()
        on_log("[stream] 停止：共推 %d 帧，模糊 %d 次" % (pushed, blur_count))

    elapsed = time.perf_counter() - t_start
    fps_avg = pushed / elapsed if elapsed > 0 else 0.0
    return {"mode": "split", "frames": pushed, "seconds": elapsed, "fps": fps_avg,
            "blur_count": blur_count, "errors": errors, "header": header_hex,
            "audio": _fmt_audio(audio_mon.snapshot() if audio_mon is not None else None)}


def _fmt_lyrics(state) -> str:
    if not isinstance(state, dict):
        return "N/A"
    tr = state.get("track") or {}
    return ("status=%s source=%s media_source=%s lines=%d pos=%.1f/%0.1f track=%r - %r"
            % (state.get("status"), state.get("source"),
               state.get("media_source", "-"),
               len(state.get("lines") or []), float(state.get("pos") or 0),
               float(state.get("duration") or 0), tr.get("title", ""),
               tr.get("artist", "")))


def _start_lyrics(cfg: dict, on_log):
    """R8 歌词后台线程（仅 lyrics 样式启动；失败安全，返回 LyricsMonitor 或 None）。"""
    try:
        from .lyrics import LyricsMonitor
        mon = LyricsMonitor(cfg)
        mon.start()
        on_log("[stream] 歌词：后台轮询已启动（媒体源优先级：网易云(elog) → SMTC → 窗口标题；"
               "本地 .lrc / 在线歌词=%s）"
               % ("on" if cfg["lyrics_online"] else "off"))
        return mon
    except Exception as exc:
        on_log("[stream] 歌词初始化失败（降级为提示画面）：%s: %s"
               % (type(exc).__name__, exc))
        return None


def _stop_lyrics(mon, on_log) -> None:
    if mon is None:
        return
    try:
        on_log("[stream] 歌词最终状态：%s" % _fmt_lyrics(mon.snapshot()))
    except Exception:
        pass
    try:
        mon.stop()
    except Exception:
        pass


def _should_start_touch(cfg: dict) -> bool:
    """R26/R30：touch_enabled=on 时 7 个模式（split/full_audio/media/clock/typing）都启动触摸。

    非歌词模式只识别横向滑动（切模式），歌词模式另含 R13 点圆盘/右缘音量/歌词区上下滑。
    """
    c = normalize(cfg)
    return c.get("touch_enabled", "on") == "on"


def _is_lyrics_cfg(cfg: dict) -> bool:
    c = normalize(cfg)
    return c["view_mode"] == "full_audio" and c["audio_style"] == "lyrics"


def _touch_seek_on(cfg: dict) -> bool:
    """R12/R13：歌词区上下滑动开关（touch_seek，默认 on；脏值→on）。R13 语义=滚动歌词并播放该句。"""
    v = (cfg if isinstance(cfg, dict) else {}).get("touch_seek", "on")
    if v is None:
        return True
    if isinstance(v, bool):
        return v
    return str(v).strip().lower() not in ("off", "0", "false", "no", "none", "disabled")


def _start_touch(cfg: dict, on_log):
    """R11~R18 触摸后台（失败安全：设备缺失/被占用 → 降级为不响应触摸，推流不受影响）。"""
    if not _should_start_touch(cfg):
        return None, None
    try:
        edge = int(cfg.get("touch_volume_edge", touch_mod.EDGE_WIDTH_DEFAULT))
        is_lyrics = _is_lyrics_cfg(cfg)
        seek_on = bool(is_lyrics and _touch_seek_on(cfg))
        # R18：非歌词模式 allow_vertical=False（只识别横滑切模式）；歌词模式保持 R13 三分区
        mon = touch_mod.TouchMonitor(rotate=cfg.get("rotate", "cw"), edge_px=edge,
                                     seek_enabled=seek_on, allow_vertical=is_lyrics)
        mon.start()
        ctrl = None
        if seek_on:
            try:
                ctrl = seek_mod.SeekController()
                try:
                    ctrl.executor.on_log = on_log
                except Exception:
                    pass
            except Exception as exc:
                ctrl = None
                on_log("[touch] SeekController 初始化失败：%s: %s"
                       % (type(exc).__name__, exc))
        handler = touch_mod.TouchActionHandler(seek_ctrl=ctrl, seek_enabled=seek_on)
        try:
            handler.on_event = on_log
        except Exception:
            pass
        on_log("[stream] 触摸：后台已启动（所有模式生效：左右滑切模式；歌词模式另含"
               "点圆盘任意处=下一曲、最右缘 %dpx 上下滑=系统音量（iOS 音量条）、"
               "歌词区上下滑=滚动歌词并播放该句%s、歌词区双击=暂停/播放；"
               "设备 VID_%04X&PID_%04X）"
               % (edge, "（orpheus 精确跳转）" if seek_on else "（已关闭）",
                  touch_mod.TOUCH_VID, touch_mod.TOUCH_PID))
        return mon, handler
    except Exception as exc:
        on_log("[stream] 触摸初始化失败（降级为不响应触摸）：%s: %s"
               % (type(exc).__name__, exc))
        return None, None


def _dispatch_mode_swipe(act, on_mode_swipe) -> None:
    """R18：把 mode_swipe 动作回调给上层（dir=±1）；回调异常吞掉不影响推流。"""
    if not callable(on_mode_swipe):
        return
    try:
        d = int(act.get("dir", 0))
    except (TypeError, ValueError, AttributeError):
        return
    if d not in (-1, 1):
        return
    try:
        on_mode_swipe(d)
    except Exception:
        pass


def _poll_touch(touch_mon, on_mode_swipe=None) -> bool:
    """R18/R28：poll 触摸动作：仅分发 mode_swipe，其余动作丢弃；返回是否分发动作。"""
    if touch_mon is None:
        return False
    try:
        acts = touch_mon.poll_actions()
    except Exception:
        return False
    hit = False
    for act in acts or []:
        if isinstance(act, dict) and act.get("type") == "mode_swipe":
            _dispatch_mode_swipe(act, on_mode_swipe)
            hit = True
    return hit


def _frame_fingerprint(image):
    """R28b/R29：逻辑画布全分辨率内容指纹（原始 RGB 字节 64-bit 哈希；≤1.0ms）。

    任何单像素变化（含 1px 细线平移、暗像素 +1）都会改变原始字节，64-bit 字节哈希
    可检出（碰撞概率 2^-64）；不再使用 4×4 面积平均缩略（会抹平同一块内的 1px 变化）。
    R29 将 crc32 换成内置 bytes hash：全分辨率 tobytes 仍保留，实测从 ~1.0ms 降到 ~0.75ms。
    """
    try:
        return hash(image.tobytes())
    except Exception:
        return None


def _panel_build_frame(panel, physical, saturation: float = 0.0) -> bytes:
    """R28：真实面板把饱和度合并进 to_uyvy；旧假面板无 saturation 参数时回退旧路径。"""
    fn = panel.build_frame
    try:
        import inspect
        params = inspect.signature(fn).parameters
        if "saturation" in params or any(
                p.kind == p.VAR_KEYWORD for p in params.values()):
            return fn(physical, saturation=saturation)
    except Exception:
        pass
    if saturation and float(saturation) > 1e-6:
        physical = apply_saturation(physical, saturation)
    return fn(physical)


def _stop_touch(touch_mon, touch_handler, on_log) -> None:
    if touch_mon is not None:
        try:
            s = touch_mon.snapshot()
            st = s.get("stats") or {}
            seeks_n = 0
            last_seek = "-"
            try:
                if touch_handler is not None:
                    seeks_n = int(getattr(touch_handler, "seeks", 0) or 0)
                    fn = getattr(touch_handler, "last_seek_summary", None)
                    if callable(fn):
                        last_seek = fn()
            except Exception:
                pass
            on_log("[stream] 触摸最终状态：connected=%s events=%d actions=%d "
                   "taps=%d swipes=%d hswipes=%d mode_swipes=%d play_pauses=%d "
                   "scrolls=%d seeks=%d last_seek=%s error=%s"
                   % (s.get("connected"), s.get("events", 0), s.get("actions", 0),
                      st.get("taps", 0), st.get("swipes", 0), st.get("hswipes", 0),
                      st.get("mode_swipes", 0), st.get("play_pauses", 0),
                      st.get("scrolls", 0), seeks_n, last_seek, s.get("error") or "-"))
        except Exception:
            pass
        try:
            touch_mon.stop()
        except Exception:
            pass
    if touch_handler is not None:
        try:
            touch_handler.close()
        except Exception:
            pass


def _merge_touch_state(st, touch_mon, handler, now: float, on_mode_swipe=None):
    """R11~R13：消费触摸动作（切歌/音量/歌词滚动 seek）→ 反馈并入歌词 state（不修改原 dict）。

    - 每帧先喂入当前歌词进度/时长/曲目/歌词行给 handler（滚动目标行时间戳），并把
      当前播放行索引与歌词行数喂给 monitor.engine（滚动起始行 base_index 与夹紧）；
    - 歌词滚动松手成功后若有进度锚点（handler.override_pos），把 out["pos"] 校正到
      目标行时间戳 + 经过时间，让歌词/进度条立刻对齐到新位置；
    - R18：同一轮 poll 中 mode_swipe 动作回调 on_mode_swipe(dir)，不交给 handler；
    - 失败安全：poll/apply 任何异常都吞掉并返回原 state，绝不影响推帧主循环。
    """
    if touch_mon is None:
        return st
    if handler is None:
        _poll_touch(touch_mon, on_mode_swipe)
        return st
    try:
        stt = st if isinstance(st, dict) else None
        try:
            pos = float(stt.get("pos") or 0.0) if stt else 0.0
        except (TypeError, ValueError):
            pos = 0.0
        try:
            dur = float(stt.get("duration") or 0.0) if stt else 0.0
        except (TypeError, ValueError):
            dur = 0.0
        track = stt.get("track") if stt else None
        lines = stt.get("lines") if stt else None
        if not isinstance(lines, list):
            lines = None
        upd = getattr(handler, "update_progress", None)
        if callable(upd):
            playing_state = None
            if stt is not None and "playing" in stt:
                playing_state = bool(stt.get("playing"))
            try:
                upd(pos, dur, track, now, lines=lines, playing=playing_state)
            except TypeError:
                try:
                    upd(pos, dur, track, now, lines=lines)
                except TypeError:
                    upd(pos, dur, track, now)
        sli = getattr(touch_mon, "set_lyrics_info", None)
        if callable(sli):
            idx0, n0 = 0, 0
            if lines:
                n0 = len(lines)
                try:
                    from .lyrics import index_at
                    idx0 = int(index_at(lines, pos))
                except Exception:
                    idx0 = 0
            sli(idx0, n0)
        acts = touch_mon.poll_actions()
        if acts:
            keep = []
            for act in acts:
                if isinstance(act, dict) and act.get("type") == "mode_swipe":
                    _dispatch_mode_swipe(act, on_mode_swipe)
                else:
                    keep.append(act)
            if keep:
                handler.apply(keep, now=now)
        fb = handler.feedback.state(now)
    except Exception:
        return st
    ov = None
    try:
        fn = getattr(handler, "override_pos", None)
        if callable(fn):
            playing = bool(stt.get("playing", True)) if stt else True
            ov = fn(now, playing)
    except Exception:
        ov = None
    if not fb and ov is None:
        return st
    out = dict(st) if isinstance(st, dict) else {}
    if ov is not None:
        try:
            d = float((st or {}).get("duration") or 0.0) if isinstance(st, dict) else 0.0
        except (TypeError, ValueError):
            d = 0.0
        p = max(0.0, float(ov))
        if d > 0:
            p = min(p, d)
        out["pos"] = p
    if fb:
        out["touch"] = fb
    return out


def _stream_full_audio(cfg: dict, on_log, stop_event: threading.Event,
                       seconds: float | None, audio_mon, lyrics_mon=None,
                       touch_mon=None, touch_handler=None,
                       on_mode_swipe=None) -> dict:
    """R7/R8/R11 full_audio 模式主循环：不抓屏 / 不毛玻璃 / 不画监控面板。

    每帧：读音频线程快照（非阻塞）→ 按 audio_style 渲染 960x360 → rotate → 推帧。
    lyrics 样式下歌词由后台线程低频轮询，主循环只读 snapshot（零阻塞）；
    触摸动作由后台线程入队，主循环每帧 poll（非阻塞），切歌/音量+反馈在此消费。
    """
    from . import Vkm03Panel

    style = cfg["audio_style"]
    interval = 1.0 / max(cfg["fps"], 0.1)
    rotate = cfg["rotate"]
    vz = FullAudioVisualizer()
    vz_cubes = VolumeCubesVisualizer() if style == "volume_cubes" else None
    vz_grid = VolGridVisualizer() if style == "volgrid" else None
    vz_lyrics = LyricsVisualizer() if style == "lyrics" else None
    pushed = 0
    na_frames = 0
    errors = 0
    header_hex = ""
    lyr_status = ""
    t_start = time.perf_counter()
    with Vkm03Panel(width=360, height=960, verbose=False) as panel:
        header_hex = panel.header.hex(" ")
        on_log("[stream] 已接管副屏，开始推流（帧头 %s）" % header_hex)

        def _warm_render():
            if style == "lyrics":
                vz_lyrics.render(LOGICAL_W, LOGICAL_H, None, None, cfg, 0.0)
            elif style == "volume_cubes":
                vz_cubes.render(LOGICAL_W, LOGICAL_H, None, cfg, 0.0)
            elif style == "volgrid":
                vz_grid.render(LOGICAL_W, LOGICAL_H, None, cfg, 0.0)
            else:
                vz.render(LOGICAL_W, LOGICAL_H, None, cfg, 0.0)

        _warm_up(_warm_render)
        t_start = time.perf_counter()
        deadline = (t_start + seconds) if seconds else None
        pipeline = _FramePipeline(panel)
        try:
            while not stop_event.is_set():
                if deadline and time.perf_counter() >= deadline:
                    break
                t0 = time.perf_counter()
                snap = audio_mon.snapshot() if audio_mon is not None else None
                if not isinstance(snap, dict) or "level" not in snap:
                    na_frames += 1
                tt = t0 - t_start
                if style == "lyrics":
                    st = lyrics_mon.snapshot() if lyrics_mon is not None else None
                    st = _merge_touch_state(st, touch_mon, touch_handler, t0,
                                            on_mode_swipe=on_mode_swipe)
                    lyr_status = (st or {}).get("status") or "no_media"
                    logical = vz_lyrics.render(LOGICAL_W, LOGICAL_H, st, snap, cfg, tt)
                elif style == "volume_cubes":
                    logical = vz_cubes.render(LOGICAL_W, LOGICAL_H, snap, cfg, tt)
                    _poll_touch(touch_mon, on_mode_swipe)
                elif style == "volgrid":
                    logical = vz_grid.render(LOGICAL_W, LOGICAL_H, snap, cfg, tt)
                    _poll_touch(touch_mon, on_mode_swipe)
                else:
                    logical = vz.render(LOGICAL_W, LOGICAL_H, snap, cfg, tt)
                    _poll_touch(touch_mon, on_mode_swipe)
                logical = _apply_sat(logical, cfg.get("saturation", 0.15))
                physical = rotate_image(logical, rotate)
                pipeline.submit(panel.build_frame(physical))
                rest = interval - (time.perf_counter() - t0)
                if rest > 0:
                    _wait_rest(stop_event, rest)
            pipeline.finish()
            pushed = pipeline.written
        finally:
            pipeline.close()
        on_log("[stream] 停止：共推 %d 帧（全屏样式=%s：无抓屏、无模糊，N/A 帧 %d）"
               % (pushed, style, na_frames))

    elapsed = time.perf_counter() - t_start
    fps_avg = pushed / elapsed if elapsed > 0 else 0.0
    res = {"mode": "full_audio", "audio_style": style, "frames": pushed,
           "seconds": elapsed, "fps": fps_avg, "blur_count": 0, "errors": errors,
           "na_frames": na_frames, "header": header_hex,
           "audio": _fmt_audio(audio_mon.snapshot() if audio_mon is not None else None)}
    if style == "lyrics":
        res["lyrics"] = _fmt_lyrics(lyrics_mon.snapshot() if lyrics_mon is not None else None)
        res["lyrics_status"] = lyr_status or "no_media"
        if touch_mon is not None:
            try:
                ts = touch_mon.snapshot()
                stt = ts.get("stats") or {}
                seeks_n = 0
                last_seek = "-"
                try:
                    if touch_handler is not None:
                        seeks_n = int(getattr(touch_handler, "seeks", 0) or 0)
                        fn = getattr(touch_handler, "last_seek_summary", None)
                        if callable(fn):
                            last_seek = fn()
                except Exception:
                    pass
                res["touch"] = ("enabled=on connected=%s events=%d actions=%d taps=%d "
                                "swipes=%d hswipes=%d mode_swipes=%d play_pauses=%d "
                                "scrolls=%d seeks=%d last_seek=%s"
                                % (ts.get("connected"), ts.get("events", 0),
                                   ts.get("actions", 0), stt.get("taps", 0),
                                   stt.get("swipes", 0), stt.get("hswipes", 0),
                                   stt.get("mode_swipes", 0), stt.get("play_pauses", 0),
                                   stt.get("scrolls", 0), seeks_n, last_seek))
            except Exception:
                res["touch"] = "enabled=on status=unknown"
    return res


def _stream_media(cfg: dict, on_log, stop_event: threading.Event,
                  seconds: float | None, touch_mon=None,
                  on_mode_swipe=None) -> dict:
    """R18 媒体播放主循环：图片缓存帧 / 视频 ffmpeg 管道 → 饱和度 → 旋转 → 推帧。

    不启动音频/歌词；每帧 poll 触摸动作（仅横滑切模式回调）；finally 关闭媒体源（回收 ffmpeg）。
    """
    from . import Vkm03Panel

    interval = 1.0 / max(cfg["fps"], 0.1)
    rotate = cfg["rotate"]
    src = media_mod.MediaSource(cfg, fps=cfg["fps"], on_log=on_log)
    pushed = 0
    placeholder_frames = 0
    errors = 0
    header_hex = ""
    t_start = time.perf_counter()
    try:
        with Vkm03Panel(width=360, height=960, verbose=False) as panel:
            header_hex = panel.header.hex(" ")
            on_log("[stream] 已接管副屏，开始推流（帧头 %s）" % header_hex)
            _warm_up(None)
            # 计时从设备接管/预热后开始
            t_start = time.perf_counter()
            deadline = (t_start + seconds) if seconds else None
            pipeline = _FramePipeline(panel)
            try:
                while not stop_event.is_set():
                    if deadline and time.perf_counter() >= deadline:
                        break
                    t0 = time.perf_counter()
                    logical = src.read(stop_event)
                    if logical is None:
                        if stop_event.is_set():
                            break
                        logical = media_mod.placeholder_frame(media_mod.MSG_UNREADABLE)
                        placeholder_frames += 1
                    if src.kind == "placeholder":
                        placeholder_frames += 1
                    logical = _apply_sat(logical, cfg.get("saturation", 0.15))
                    physical = rotate_image(logical, rotate)
                    pipeline.submit(panel.build_frame(physical))
                    _poll_touch(touch_mon, on_mode_swipe)
                    rest = interval - (time.perf_counter() - t0)
                    if rest > 0:
                        _wait_rest(stop_event, rest)
                pipeline.finish()
                pushed = pipeline.written
            finally:
                pipeline.close()
            on_log("[stream] 停止：共推 %d 帧（媒体模式 kind=%s 占位帧 %d）"
                   % (pushed, src.kind, placeholder_frames))
    finally:
        try:
            src.close()
        except Exception:
            pass

    elapsed = time.perf_counter() - t_start
    fps_avg = pushed / elapsed if elapsed > 0 else 0.0
    res = {"mode": "media", "frames": pushed, "seconds": elapsed, "fps": fps_avg,
           "blur_count": 0, "errors": errors, "header": header_hex,
           "media_kind": src.kind, "placeholder_frames": placeholder_frames,
           "media_path": cfg.get("media_path", ""),
           "media_restarts": int(getattr(src, "restarts", 0)),
           "audio": "N/A（媒体模式不采集音频）"}
    if touch_mon is not None:
        try:
            ts = touch_mon.snapshot()
            stt = ts.get("stats") or {}
            res["touch"] = ("enabled=on connected=%s events=%d actions=%d "
                            "hswipes=%d mode_swipes=%d"
                            % (ts.get("connected"), ts.get("events", 0),
                               ts.get("actions", 0), stt.get("hswipes", 0),
                               stt.get("mode_swipes", 0)))
        except Exception:
            res["touch"] = "enabled=on status=unknown"
    return res


def _mode_key(cfg: dict) -> str:
    """R24：日志/统计用的模式标识（split / media / full_audio/<style>）。"""
    if cfg.get("view_mode") == "full_audio":
        return "full_audio/%s" % cfg.get("audio_style", "spectrum")
    return str(cfg.get("view_mode", "split"))


class StreamSession:
    """R24 单一推流会话：Vkm03Panel 只连接一次，配置在运行中热切换。

    - update_cfg(cfg)：线程安全提交最新配置（立即唤醒等待中的主循环）；
    - 运行循环每帧检测待处理配置：原地切换 view_mode/audio_style/配色/饱和度/旋转/
      fps/标题等，面板不关闭不重连；
    - 音频/歌词/触摸监视器按需创建后全程复用，不随模式切换重建；
    - 离开 media 时关闭 MediaSource（回收 ffmpeg/文件句柄），面板保持打开；
    - split 的桌面抓取/指标/毛玻璃缓存懒加载，离开时保留缓存以便快速回切。
    """

    def __init__(self, cfg: dict, on_log=_noop, stop_event: threading.Event | None = None,
                 seconds: float | None = None, on_mode_swipe=None,
                 on_mode_switch=None):
        self.cfg = normalize(cfg)
        self.on_log = on_log if callable(on_log) else _noop
        self.stop_event = stop_event or threading.Event()
        self.seconds = seconds
        self.on_mode_swipe = on_mode_swipe
        self.on_mode_switch = on_mode_switch
        self._cfg_lock = threading.Lock()
        self._pending_cfg = None
        self._pending_cfg_t = 0.0
        self._cfg_event = threading.Event()

        self._audio_mon = None
        self._audio_key = None
        self._lyrics_mon = None
        self._touch_mon = None
        self._touch_handler = None
        self._touch_attempted = False
        self._touch_active = False
        # R30：打字仪表盘（键盘钩子采集；仅 typing 模式启用，离开即释放）
        self._typing_mon = None
        self._typing_logged = False

        self._vz_spectrum = None
        self._vz_cubes = None
        self._vz_grid = None
        self._vz_lyrics = None
        self._vz_lock = threading.Lock()

        self._media_src = None
        self._media_key = None
        self._last_media_kind = "placeholder"
        self._media_restarts = 0

        self._split_collector = None
        self._split_desktop = None
        self._split_backdrop = None
        self._split_panel_cache = None
        self._split_metrics = None
        self._split_next_refresh = 0.0
        self._split_ready = False
        self._split_layout_key = None
        self._split_cfg_key = None
        self._split_use_cached_desktop_once = False
        self._split_async_lock = threading.Lock()
        self._split_async_metrics = None
        self._split_async_running = False

        self._frames = 0
        self._idle_frames = 0
        self._idle_enter_count = 0
        self._blur_count = 0
        self._errors = 0
        self._na_frames = 0
        self._placeholder_frames = 0
        self._lyr_status = ""
        self._switch_count = 0
        self._switches: list[dict] = []
        self._pending_switch = None
        self._current_mode_key = _mode_key(self.cfg)
        self._final_mode_key = self._current_mode_key
        self._header_hex = ""
        self._t_start = None
        self._finished = False

    # ---- 线程安全配置入口 ----
    def update_cfg(self, cfg: dict) -> bool:
        if self._finished:
            return False
        try:
            c = normalize(cfg)
        except Exception:
            return False
        with self._cfg_lock:
            if self._finished:
                return False
            self._pending_cfg = c
            self._pending_cfg_t = time.perf_counter()
            self._cfg_event.set()
        return True

    def _drain_pending(self):
        with self._cfg_lock:
            c = self._pending_cfg
            t = self._pending_cfg_t
            self._pending_cfg = None
            self._cfg_event.clear()
        return c, t

    def snapshot(self) -> dict:
        return {
            "mode_key": self._current_mode_key,
            "view_mode": self.cfg.get("view_mode"),
            "audio_style": self.cfg.get("audio_style"),
            "frames": self._frames,
            "switch_count": self._switch_count,
            "switches": list(self._switches),
            "touch_allow_vertical": getattr(self._touch_mon, "allow_vertical", None),
            "touch_seek_enabled": getattr(self._touch_mon, "seek_enabled", None),
            "panel_connected": self._header_hex != "",
        }

    # ---- 监视器/资源管理 ----
    def _ensure_audio(self, cfg: dict) -> None:
        if not needs_audio(cfg):
            return
        key = (cfg.get("audio_source") or "loopback", cfg.get("audio_device") or "")
        if self._audio_mon is not None and key == self._audio_key:
            return
        if self._audio_mon is not None:
            _stop_audio(self._audio_mon, self.on_log)
            self._audio_mon = None
        self._audio_mon = _start_audio(cfg, self.on_log)
        self._audio_key = key
        if self._split_collector is not None:
            try:
                self._split_collector.audio = self._audio_mon
            except Exception:
                pass

    def _ensure_lyrics(self, cfg: dict) -> None:
        if self._lyrics_mon is None:
            self._lyrics_mon = _start_lyrics(cfg, self.on_log)
        else:
            fn = getattr(self._lyrics_mon, "update_cfg", None)
            try:
                if callable(fn):
                    fn(cfg)
                else:
                    self._lyrics_mon.cfg = dict(cfg)
            except Exception:
                pass

    def _ensure_typing(self, cfg: dict) -> None:
        """R30：启动键盘钩子（失败安全，不阻断推流；on_log 只记一行状态）。"""
        if self._typing_mon is None:
            try:
                self._typing_mon = keyboard_mod.TypingMonitor(max_keys=32, cpm_window=5.0)
            except Exception as exc:
                if not self._typing_logged:
                    self._typing_logged = True
                    self.on_log("[stream] 键盘钩子启动失败（降级：无按键数据）：%s: %s"
                                % (type(exc).__name__, exc))
                return
        ok = False
        try:
            ok = bool(self._typing_mon.start())
        except Exception:
            ok = False
        if not self._typing_logged:
            self._typing_logged = True
            if ok:
                self.on_log("[stream] 键盘钩子已启动（打字仪表盘：仅本机内存统计，"
                            "最近 32 键，不写磁盘、不联网）")
            else:
                self.on_log("[stream] 键盘钩子启动失败（降级：无按键数据，"
                            "打字仪表盘仍正常渲染）")

    def _stop_typing(self) -> None:
        """R30：释放键盘钩子（幂等、失败安全）。"""
        mon = self._typing_mon
        if mon is not None:
            try:
                mon.stop()
            except Exception:
                pass

    def _ensure_touch(self, cfg: dict) -> None:
        enabled = _should_start_touch(cfg)
        self._touch_active = bool(enabled)
        if enabled and self._touch_mon is None and self._touch_handler is None \
                and not self._touch_attempted:
            self._touch_attempted = True
            self._touch_mon, self._touch_handler = _start_touch(cfg, self.on_log)
        if self._touch_mon is not None:
            self._configure_touch(cfg)

    def _configure_touch(self, cfg: dict) -> None:
        is_lyrics = _is_lyrics_cfg(cfg)
        seek_on = bool(is_lyrics and _touch_seek_on(cfg))
        edge = int(cfg.get("touch_volume_edge", touch_mod.EDGE_WIDTH_DEFAULT))
        rotate = cfg.get("rotate", "cw")
        mon = self._touch_mon
        if mon is not None:
            fn = getattr(mon, "configure", None)
            if callable(fn):
                try:
                    fn(allow_vertical=is_lyrics, seek_enabled=seek_on,
                       edge_px=edge, rotate=rotate)
                except Exception:
                    pass
            else:
                try:
                    mon.allow_vertical = is_lyrics
                    mon.seek_enabled = seek_on
                    eng = getattr(mon, "engine", None)
                    if eng is not None:
                        eng.allow_vertical = is_lyrics
                        eng.seek_enabled = seek_on
                except Exception:
                    pass
        handler = self._touch_handler
        if handler is not None:
            try:
                handler.seek_enabled = seek_on
            except Exception:
                pass
            if seek_on and getattr(handler, "seek_ctrl", None) is None:
                try:
                    ctrl_new = seek_mod.SeekController()
                    try:
                        ctrl_new.executor.on_log = self.on_log
                    except Exception:
                        pass
                    handler.seek_ctrl = ctrl_new
                except Exception:
                    handler.seek_ctrl = None

    def _ensure_visualizer(self, style: str):
        # 热路径无锁快速返回（避免后台预热歌词时阻塞当前风格每帧渲染）
        if style == "lyrics" and self._vz_lyrics is not None:
            return self._vz_lyrics
        if style == "volume_cubes" and self._vz_cubes is not None:
            return self._vz_cubes
        if style == "volgrid" and self._vz_grid is not None:
            return self._vz_grid
        if style == "spectrum" and self._vz_spectrum is not None:
            return self._vz_spectrum
        with self._vz_lock:
            if style == "lyrics":
                if self._vz_lyrics is None:
                    self._vz_lyrics = LyricsVisualizer()
                    _warm_up(lambda: self._vz_lyrics.render(LOGICAL_W, LOGICAL_H, None,
                                                            None, self.cfg, 0.0))
                return self._vz_lyrics
            if style == "volume_cubes":
                if self._vz_cubes is None:
                    self._vz_cubes = VolumeCubesVisualizer()
                    _warm_up(lambda: self._vz_cubes.render(LOGICAL_W, LOGICAL_H, None,
                                                           self.cfg, 0.0))
                return self._vz_cubes
            if style == "volgrid":
                if self._vz_grid is None:
                    self._vz_grid = VolGridVisualizer()
                    _warm_up(lambda: self._vz_grid.render(LOGICAL_W, LOGICAL_H, None,
                                                          self.cfg, 0.0))
                return self._vz_grid
            if self._vz_spectrum is None:
                self._vz_spectrum = FullAudioVisualizer()
                _warm_up(lambda: self._vz_spectrum.render(LOGICAL_W, LOGICAL_H, None,
                                                          self.cfg, 0.0))
            return self._vz_spectrum

    def _prewarm_lyrics_async(self) -> None:
        """R24：后台预热歌词渲染器（首次切到歌词时不再现初始化字体/缓存）。"""
        try:
            if not self.stop_event.is_set():
                self._ensure_visualizer("lyrics")
        except Exception:
            pass

    def _media_cfg_key(self, cfg: dict):
        return (str(cfg.get("media_path") or ""),
                float(cfg.get("media_crop_x", 0.5)),
                float(cfg.get("media_crop_y", 0.5)),
                float(cfg.get("media_crop_scale", 1.0)),
                float(cfg.get("fps", 30.0)))

    def _log_media_setup(self, cfg: dict) -> None:
        self.on_log("[stream] 模式=media（媒体播放：不采集音频、不抓屏）")
        try:
            desc = media_mod.describe_media(cfg)
            self.on_log("[stream] 媒体设置：path=%r exists=%s kind=%s src=%dx%d duration=%.2fs "
                        "crop_box=%s ffmpeg=%r ffprobe=%r"
                        % (desc.get("path"), desc.get("exists"), desc.get("kind"),
                           desc.get("width", 0), desc.get("height", 0),
                           float(desc.get("duration") or 0.0), desc.get("crop_box"),
                           desc.get("ffmpeg"), desc.get("ffprobe")))
        except Exception as exc:
            self.on_log("[stream] 媒体探测失败（降级占位帧）：%s: %s"
                        % (type(exc).__name__, exc))

    def _prepare_media(self, cfg: dict) -> None:
        key = self._media_cfg_key(cfg)
        if self._media_src is not None and self._media_key == key:
            return
        self._close_media()
        try:
            self._media_src = media_mod.MediaSource(cfg, fps=cfg["fps"], on_log=self.on_log)
            self._media_key = key
        except Exception:
            self._media_src = None
            self._media_key = None

    def _close_media(self) -> None:
        src = self._media_src
        if src is not None:
            try:
                self._last_media_kind = getattr(src, "kind", "placeholder")
                self._media_restarts = int(getattr(src, "restarts", 0))
            except Exception:
                pass
            try:
                src.close()
            except Exception:
                pass
        self._media_src = None
        self._media_key = None

    @staticmethod
    def _split_widths(cfg: dict):
        left_w = int(LOGICAL_W * cfg["left_ratio"])
        left_w = max(1, min(LOGICAL_W - 1, left_w))
        return left_w, LOGICAL_W - left_w

    @staticmethod
    def _calc_split_layout_key(cfg: dict):
        try:
            items = tuple((i.get("id"), bool(i.get("visible")), i.get("label", ""))
                          for i in cfg.get("items") or [])
        except Exception:
            items = ()
        return (float(cfg.get("left_ratio", 0.667)), int(cfg.get("monitor", 1)),
                str(cfg.get("title", "")), items)

    @staticmethod
    def _calc_split_panel_key(cfg: dict):
        return (str(cfg.get("title", "")), float(cfg.get("left_ratio", 0.667)),
                tuple((i.get("id"), bool(i.get("visible")), i.get("label", ""))
                      for i in cfg.get("items") or []))

    def _rebuild_split_backdrop(self, cfg: dict, desktop=None, metrics=None,
                                collect_metrics: bool = False) -> None:
        if self._split_collector is None:
            self._split_collector = MetricsCollector(audio=self._audio_mon)
        if desktop is None:
            desktop = self._split_desktop
        if desktop is None:
            try:
                desktop = grab_monitor(cfg["monitor"])
            except Exception:
                desktop = _synthetic_desktop()
        self._split_desktop = desktop
        if metrics is not None:
            self._split_metrics = metrics
        elif collect_metrics or self._split_metrics is None:
            try:
                self._split_metrics = self._split_collector.collect()
            except Exception:
                self._split_metrics = {}
        left_w, panel_w = self._split_widths(cfg)
        try:
            self._split_backdrop = build_backdrop(panel_w, LOGICAL_H, desktop, cfg)
            self._blur_count += 1
            self._split_panel_cache = draw_panel(panel_w, LOGICAL_H, self._split_metrics,
                                                 config=cfg, _backdrop=self._split_backdrop)
        except Exception:
            pass
        self._split_layout_key = self._calc_split_layout_key(cfg)
        self._split_cfg_key = self._calc_split_panel_key(cfg)

    def _prepare_split_initial(self, cfg: dict) -> None:
        if self._split_collector is None:
            self._split_collector = MetricsCollector(audio=self._audio_mon)
        try:
            metrics = self._split_collector.collect()
        except Exception:
            metrics = {}
        try:
            desktop = grab_monitor(cfg["monitor"])
        except Exception:
            desktop = _synthetic_desktop()
        self._split_desktop = desktop
        self._split_metrics = metrics
        self._rebuild_split_backdrop(cfg, desktop=desktop, metrics=metrics)
        left_w, panel_w = self._split_widths(cfg)
        _warm_up(lambda: build_canvas(desktop, metrics, left_ratio=cfg["left_ratio"],
                                      panel_bg=self._split_panel_cache))
        self._split_ready = True
        self._split_use_cached_desktop_once = False
        self._split_next_refresh = time.perf_counter() + max(float(cfg["refresh"]), 0.1)

    def _split_minimal_metrics(self) -> dict:
        """R24：首次热切到 split 时首帧用的轻量指标（完整采集放到下一次 refresh，避免首帧延迟）。"""
        snap = None
        if self._audio_mon is not None:
            try:
                snap = self._audio_mon.snapshot()
            except Exception:
                snap = None
        return {"cpu": None, "mem": None, "gpu": "N/A", "up": None, "down": None,
                "wb_total": None, "wb_running": None, "wb_model": "N/A",
                "psutil_ok": False, "db_ok": False, "audio": snap,
                "ts": time.strftime("%H:%M:%S")}

    def _start_split_async_collect(self, collector) -> None:
        """R24：后台预热一次指标采集（首次 collect 的 nvidia-smi/psutil 初始化较慢），
        避免在热切换后的帧循环里阻塞造成几百 ms 冻帧。"""
        with self._split_async_lock:
            if self._split_async_running:
                return
            self._split_async_running = True

        def _job():
            m = None
            try:
                m = collector.collect()
            except Exception:
                m = None
            with self._split_async_lock:
                if m is not None:
                    self._split_async_metrics = m
                self._split_async_running = False

        try:
            threading.Thread(target=_job, name="vkm03-metrics-warm", daemon=True).start()
        except Exception:
            with self._split_async_lock:
                self._split_async_running = False

    def _prepare_split_enter(self, cfg: dict, now: float) -> None:
        if not self._split_ready:
            # 首次进入 split：同步只做抓屏 + 底图 + 轻量面板，首帧尽快出图；
            # 完整指标采集放后台线程预热，完成后在 refresh 帧应用，避免卡主循环。
            if self._split_collector is None:
                self._split_collector = MetricsCollector(audio=self._audio_mon)
            try:
                desktop = grab_monitor(cfg["monitor"])
            except Exception:
                desktop = _synthetic_desktop()
            self._split_desktop = desktop
            self._split_metrics = self._split_minimal_metrics()
            self._rebuild_split_backdrop(cfg, desktop=desktop, metrics=self._split_metrics)
            self._split_ready = True
            self._split_use_cached_desktop_once = True
            self._start_split_async_collect(self._split_collector)
            self._split_next_refresh = now + 0.04
            return
        if self._split_collector is not None:
            try:
                self._split_collector.audio = self._audio_mon
            except Exception:
                pass
        layout_key = self._calc_split_layout_key(cfg)
        if layout_key != self._split_layout_key:
            # 布局/比例/显示器变化：用缓存的桌面立即重建底图（不抓屏），保证首帧正确
            self._rebuild_split_backdrop(cfg, desktop=self._split_desktop)
        else:
            left_w, panel_w = self._split_widths(cfg)
            try:
                self._split_panel_cache = draw_panel(panel_w, LOGICAL_H, self._split_metrics,
                                                     config=cfg,
                                                     _backdrop=self._split_backdrop)
            except Exception:
                pass
            self._split_cfg_key = self._calc_split_panel_key(cfg)
        # 首帧用缓存桌面（不抓屏）快速出图；~120ms 后后台刷新桌面/毛玻璃
        self._split_use_cached_desktop_once = True
        self._split_next_refresh = now + min(max(float(cfg["refresh"]), 0.1), 0.12)

    # ---- 初始设置与日志（保持旧 stream 文案兼容） ----
    def _log_setup(self, cfg: dict) -> None:
        self.on_log("[stream] 配置：title=%r rotate=%s fps=%g refresh=%g left_ratio=%.3f monitor=%d audio_source=%s saturation=%+.0f%%"
                    % (cfg["title"], cfg["rotate"], cfg["fps"], cfg["refresh"],
                       cfg["left_ratio"], cfg["monitor"], cfg["audio_source"],
                       cfg["saturation"] * 100.0))
        mode = cfg["view_mode"]
        if mode == "media":
            self._log_media_setup(cfg)
        elif mode == "clock":
            self.on_log("[stream] 模式=clock（纯本地时钟，不联网）")
            self.on_log("[stream] 时钟设置：24h=%s show_seconds=%s show_date=%s style=%s color=%s"
                        % ("on" if cfg.get("clock_24h") else "off",
                           "on" if cfg.get("clock_show_seconds") else "off",
                           "on" if cfg.get("clock_show_date") else "off",
                           cfg.get("clock_style", "classic"),
                           cfg.get("clock_color", "#0A84FF")))
        elif mode == "typing":
            # R30 打字仪表盘：键盘钩子采集，不抓屏、不采集音频
            hook_state = "待启动（typing 模式启用）"
            try:
                if self._typing_mon is not None:
                    hook_state = ("on" if self._typing_mon.snapshot().get("available")
                                  else "off")
            except Exception:
                hook_state = "unknown"
            self.on_log("[stream] 模式=typing（打字仪表盘：键盘钩子采集，不抓屏、不采集音频）")
            self.on_log("[stream] 打字设置：style=%s 键盘钩子=%s"
                        % (cfg.get("typing_style", "neon"), hook_state))
        elif mode == "full_audio":
            self.on_log("[stream] 模式=full_audio（不抓屏）")
            self.on_log("[stream] 全屏拾音灯：style=%s palette=%s color=%s color2=%s rainbow_flow=%s"
                        % (cfg["audio_style"], cfg["audio_palette"], cfg["audio_color"],
                           cfg["audio_color2"],
                           "on" if cfg["audio_rainbow_flow"] else "off"))
            if cfg["audio_style"] == "lyrics":
                self.on_log("[stream] 歌词设置：font=%s size=%d online=%s source=%s cover=%s"
                            % (cfg["lyrics_font"], cfg["lyrics_size"],
                               "on" if cfg["lyrics_online"] else "off",
                               cfg.get("lyrics_source"), cfg.get("lyrics_cover")))
                self.on_log("[stream] 歌词媒体源优先级：网易云(elog 实时进度) → SMTC → 窗口标题"
                            "（暂停冻结；推流开始/切歌同步真实进度）")
        else:
            self.on_log("[stream] 模式=split（左桌面+右监控面板）")
            self.on_log("[stream] 可见监控项：%s"
                        % ", ".join("%s(%s)" % (i["label"], i["id"])
                                    for i in cfg["items"] if i["visible"]))
        self.on_log("[stream] 触摸设置：enabled=%s edge=%dpx(横屏右缘) scroll=%s rotate=%s"
                    "（所有模式：左右滑切模式；歌词模式另含点圆盘/右缘音量/歌词区上下滑；逻辑坐标判定）"
                    % (cfg.get("touch_enabled"), int(cfg.get("touch_volume_edge", 48)),
                       cfg.get("touch_seek"), cfg["rotate"]))

    def _prepare_initial(self, cfg: dict) -> None:
        mode = cfg["view_mode"]
        if mode == "clock":
            # R26：纯本地时钟只准备触摸（横滑切模式），不启动 audio/lyrics/media/visualizer
            self._ensure_touch(cfg)
        elif mode == "typing":
            # R30：打字仪表盘只启动触摸（横滑切模式）+ 键盘钩子，不启动 audio/lyrics/media/visualizer
            self._ensure_touch(cfg)
            self._ensure_typing(cfg)
        elif mode == "media":
            self._ensure_touch(cfg)
            self._prepare_media(cfg)
        elif mode == "full_audio":
            self._ensure_audio(cfg)
            if cfg["audio_style"] == "lyrics":
                self._ensure_lyrics(cfg)
            self._ensure_touch(cfg)
            self._ensure_visualizer(cfg["audio_style"])
        else:
            self._ensure_audio(cfg)
            self._ensure_touch(cfg)
            self._prepare_split_initial(cfg)

    # ---- 热切换应用 ----
    def _apply_cfg(self, new_cfg: dict, t_update: float) -> bool:
        old_cfg = self.cfg
        if new_cfg == old_cfg:
            return False
        old_key = self._current_mode_key
        new_key = _mode_key(new_cfg)
        old_mode = old_cfg.get("view_mode")
        new_mode = new_cfg.get("view_mode")
        self.cfg = new_cfg
        t_apply = time.perf_counter()

        # 离开 media 立即回收解码器/文件句柄；media 配置变化则重建
        if new_mode != "media":
            if self._media_src is not None:
                self._close_media()
        else:
            if self._media_src is not None and self._media_key != self._media_cfg_key(new_cfg):
                self._close_media()
            if old_mode != "media":
                self._log_media_setup(new_cfg)

        # R30：离开 typing 模式立即释放键盘钩子
        if old_mode == "typing" and new_mode != "typing":
            self._stop_typing()

        # 目标模式按需准备资源
        if new_mode == "clock":
            # R26：进入 clock 只 ensure_touch；离开 clock 无资源需回收
            self._ensure_touch(new_cfg)
        elif new_mode == "typing":
            # R30：进入 typing 只 ensure_touch + 启动键盘钩子；不启动 audio/lyrics/visualizer/media
            self._ensure_touch(new_cfg)
            self._ensure_typing(new_cfg)
        elif new_mode == "media":
            self._ensure_touch(new_cfg)
            self._prepare_media(new_cfg)
        elif new_mode == "full_audio":
            self._ensure_audio(new_cfg)
            if new_cfg["audio_style"] == "lyrics":
                self._ensure_lyrics(new_cfg)
            self._ensure_touch(new_cfg)
            self._ensure_visualizer(new_cfg["audio_style"])
        else:
            self._ensure_audio(new_cfg)
            self._ensure_touch(new_cfg)
            self._prepare_split_enter(new_cfg, t_apply)

        if self._lyrics_mon is not None:
            fn = getattr(self._lyrics_mon, "update_cfg", None)
            try:
                if callable(fn):
                    fn(new_cfg)
                else:
                    self._lyrics_mon.cfg = dict(new_cfg)
            except Exception:
                pass

        self._current_mode_key = new_key
        if new_key != old_key:
            self._pending_switch = {"from": old_key, "to": new_key,
                                    "t0": float(t_update or t_apply)}
            self.on_log("[stream] 热切换：%s → %s" % (old_key, new_key))
        return True

    # ---- 每帧渲染 ----
    def _render_split(self, t0: float, cfg: dict):
        if self._split_collector is None:
            self._prepare_split_initial(cfg)
        collector = self._split_collector
        if self._split_use_cached_desktop_once and self._split_desktop is not None:
            desktop = self._split_desktop
            self._split_use_cached_desktop_once = False
        else:
            try:
                desktop = grab_monitor(cfg["monitor"])
            except Exception:
                desktop = self._split_desktop or _synthetic_desktop()
            self._split_desktop = desktop
        if self._split_metrics is None:
            try:
                self._split_metrics = collector.collect()
            except Exception:
                self._split_metrics = {}
        audio_live = self._audio_mon is not None
        if audio_live:
            try:
                self._split_metrics["audio"] = self._audio_mon.snapshot()
            except Exception:
                pass
        left_w, panel_w = self._split_widths(cfg)
        now = time.perf_counter()
        layout_key = self._calc_split_layout_key(cfg)
        panel_key = self._calc_split_panel_key(cfg)
        if layout_key != self._split_layout_key:
            self._rebuild_split_backdrop(cfg, desktop=desktop)
            self._split_next_refresh = now + max(float(cfg["refresh"]), 0.1)
        elif now >= self._split_next_refresh:
            # 优先使用后台预热结果，避免首次 collect 的初始化耗时卡住帧循环
            new_metrics = None
            async_running = False
            with self._split_async_lock:
                if self._split_async_metrics is not None:
                    new_metrics = self._split_async_metrics
                    self._split_async_metrics = None
                async_running = self._split_async_running
            if new_metrics is not None:
                self._split_metrics = new_metrics
                try:
                    self._split_backdrop = build_backdrop(panel_w, LOGICAL_H, desktop, cfg)
                    self._blur_count += 1
                    self._split_panel_cache = draw_panel(panel_w, LOGICAL_H,
                                                         self._split_metrics, config=cfg,
                                                         _backdrop=self._split_backdrop)
                except Exception:
                    pass
                self._split_next_refresh = now + max(float(cfg["refresh"]), 0.1)
                self._split_cfg_key = panel_key
            elif async_running:
                # 后台采集尚未完成：短暂延后 refresh，先继续以轻量指标推帧
                self._split_next_refresh = now + 0.04
            else:
                try:
                    self._split_metrics = collector.collect()
                except Exception:
                    pass
                try:
                    self._split_backdrop = build_backdrop(panel_w, LOGICAL_H, desktop, cfg)
                    self._blur_count += 1
                    self._split_panel_cache = draw_panel(panel_w, LOGICAL_H,
                                                         self._split_metrics, config=cfg,
                                                         _backdrop=self._split_backdrop)
                except Exception:
                    pass
                self._split_next_refresh = now + max(float(cfg["refresh"]), 0.1)
                self._split_cfg_key = panel_key
        elif audio_live or panel_key != self._split_cfg_key:
            try:
                self._split_panel_cache = draw_panel(panel_w, LOGICAL_H, self._split_metrics,
                                                     config=cfg,
                                                     _backdrop=self._split_backdrop)
            except Exception:
                pass
            self._split_cfg_key = panel_key
        logical = build_canvas(desktop, self._split_metrics, left_ratio=cfg["left_ratio"],
                               panel_bg=self._split_panel_cache)
        # R24b：split 模式也必须每帧消费触摸动作（横滑切模式），与 full_audio/media 一致
        if self._touch_active:
            _poll_touch(self._touch_mon, self.on_mode_swipe)
        return logical

    def _render_full_audio(self, t0: float, cfg: dict):
        style = cfg["audio_style"]
        snap = None
        if self._audio_mon is not None:
            try:
                snap = self._audio_mon.snapshot()
            except Exception:
                snap = None
        if not isinstance(snap, dict) or "level" not in snap:
            self._na_frames += 1
        tt = t0 - self._t_start
        if style == "lyrics":
            st = None
            if self._lyrics_mon is not None:
                try:
                    st = self._lyrics_mon.snapshot()
                except Exception:
                    st = None
            if self._touch_active:
                st = _merge_touch_state(st, self._touch_mon, self._touch_handler, t0,
                                        on_mode_swipe=self.on_mode_swipe)
            self._lyr_status = (st or {}).get("status") or "no_media"
            vz = self._ensure_visualizer("lyrics")
            return vz.render(LOGICAL_W, LOGICAL_H, st, snap, cfg, tt)
        vz = self._ensure_visualizer(style)
        if style == "volume_cubes":
            logical = vz.render(LOGICAL_W, LOGICAL_H, snap, cfg, tt)
        elif style == "volgrid":
            logical = vz.render(LOGICAL_W, LOGICAL_H, snap, cfg, tt)
        else:
            logical = vz.render(LOGICAL_W, LOGICAL_H, snap, cfg, tt)
        if self._touch_active:
            _poll_touch(self._touch_mon, self.on_mode_swipe)
        return logical

    def _render_clock(self, t0: float, cfg: dict):
        """R26：大屏时钟每帧渲染（纯本地时间）；末尾必须消费触摸动作（防 R24b 重演）。"""
        try:
            logical = clock_mod.render_clock(LOGICAL_W, LOGICAL_H, cfg=cfg)
        except Exception:
            logical = clock_mod.placeholder_frame(LOGICAL_W, LOGICAL_H)
        if self._touch_active:
            _poll_touch(self._touch_mon, self.on_mode_swipe)
        return logical

    def _render_typing(self, t0: float, cfg: dict):
        """R30：打字仪表盘每帧渲染（键盘钩子快照 → typing_mod.render_typing）；末尾消费触摸动作。"""
        snap = None
        try:
            if self._typing_mon is not None:
                snap = self._typing_mon.snapshot()
        except Exception:
            snap = None
        if not isinstance(snap, dict):
            snap = _typing_empty_snap()
        try:
            t = t0 - self._t_start if self._t_start else 0.0
        except Exception:
            t = 0.0
        logical = _render_typing_frame(LOGICAL_W, LOGICAL_H, snap, cfg, t)
        if self._touch_active:
            _poll_touch(self._touch_mon, self.on_mode_swipe)
        return logical

    def _render_media(self, t0: float, cfg: dict):
        if self._media_src is None:
            self._prepare_media(cfg)
        src = self._media_src
        poll_fn = None
        # R24b：read 之前先消费一次已入队的触摸动作，避免视频读帧/重试等待期间横滑被拖延
        if self._touch_active:
            _poll_touch(self._touch_mon, self.on_mode_swipe)

            def _media_poll():
                if self._touch_active:
                    _poll_touch(self._touch_mon, self.on_mode_swipe)

            poll_fn = _media_poll
        logical = None
        if src is not None:
            try:
                logical = src.read(self.stop_event, poll_fn=poll_fn)
            except TypeError:
                # 兼容测试里只接受 stop_event 的假 MediaSource
                logical = src.read(self.stop_event)
        if logical is None:
            if self.stop_event.is_set():
                return None
            logical = media_mod.placeholder_frame(media_mod.MSG_UNREADABLE)
            self._placeholder_frames += 1
        if src is not None and getattr(src, "kind", "") == "placeholder":
            self._placeholder_frames += 1
        if self._touch_active:
            _poll_touch(self._touch_mon, self.on_mode_swipe)
        return logical

    def _render_logical(self, t0: float):
        """R28：渲染逻辑画布（saturation/rotate 之前，供内容指纹与整帧复用）。"""
        cfg = self.cfg
        mode = cfg["view_mode"]
        if mode == "split":
            return self._render_split(t0, cfg)
        if mode == "clock":
            return self._render_clock(t0, cfg)
        if mode == "typing":
            return self._render_typing(t0, cfg)
        if mode == "media":
            return self._render_media(t0, cfg)
        if mode == "full_audio":
            return self._render_full_audio(t0, cfg)
        return self._render_split(t0, cfg)

    def _render_frame(self, t0: float):
        """兼容入口：逻辑画布 → rotate（饱和度和 YUV 在构帧阶段合并）。"""
        logical = self._render_logical(t0)
        if logical is None:
            return None
        return rotate_image(logical, self.cfg["rotate"])

    def _poll_touch_now(self) -> bool:
        """R28b：idle 等待期间的触摸轮询入口；返回是否有动作需立即唤醒。

        仅歌词模式使用 has_pending_actions() 窥探（不消费队列，动作留给下一帧
        _merge_touch_state）；非歌词模式直接 _poll_touch 消费队列，只对
        mode_swipe 返回 True，tap 等其他动作丢弃且不误唤醒。
        """
        if not self._touch_active or self._touch_mon is None:
            return False
        if _is_lyrics_cfg(self.cfg):
            fn = getattr(self._touch_mon, "has_pending_actions", None)
            if callable(fn):
                try:
                    if fn():
                        return True
                except Exception:
                    return False
                return False
        return bool(_poll_touch(self._touch_mon, self.on_mode_swipe))

    def _wait_idle(self, stop_event: threading.Event, rest: float) -> bool:
        """R28：idle 节拍等待；≤20ms 分段，每段轮询触摸并响应 stop/_cfg_event。

        返回 True 表示被配置更新或触摸动作唤醒（应立即恢复 active 全速）。
        """
        if rest <= 0:
            return False
        end = time.perf_counter() + rest
        while not stop_event.is_set():
            if self._cfg_event.is_set():
                return True
            if self._poll_touch_now():
                return True
            left = end - time.perf_counter()
            if left <= 0:
                return False
            time.sleep(left if left < 0.02 else 0.02)
        return False

    # ---- 收尾与结果 ----
    def _cleanup_resources(self) -> None:
        self._close_media()
        try:
            self._stop_typing()
        except Exception:
            pass
        try:
            _stop_touch(self._touch_mon, self._touch_handler, self.on_log)
        except Exception:
            pass
        try:
            _stop_lyrics(self._lyrics_mon, self.on_log)
        except Exception:
            pass
        try:
            _stop_audio(self._audio_mon, self.on_log)
        except Exception:
            pass

    def _log_stop(self, pushed: int, cfg: dict) -> None:
        mode = cfg["view_mode"]
        if mode == "media":
            self.on_log("[stream] 停止：共推 %d 帧（媒体模式 kind=%s 占位帧 %d）"
                        % (pushed, self._last_media_kind, self._placeholder_frames))
        elif mode == "clock":
            self.on_log("[stream] 停止：共推 %d 帧（时钟模式：纯本地时间，不抓屏、不采集音频）"
                        % pushed)
        elif mode == "typing":
            self.on_log("[stream] 停止：共推 %d 帧（打字仪表盘：不抓屏、不采集音频）"
                        % pushed)
        elif mode == "full_audio":
            self.on_log("[stream] 停止：共推 %d 帧（全屏样式=%s：无抓屏、无模糊，N/A 帧 %d）"
                        % (pushed, cfg["audio_style"], self._na_frames))
        else:
            self.on_log("[stream] 停止：共推 %d 帧，模糊 %d 次"
                        % (pushed, self._blur_count))

    def _build_result(self, pushed: int, elapsed: float, cfg: dict) -> dict:
        mode = cfg["view_mode"]
        fps_avg = pushed / elapsed if elapsed > 0 else 0.0
        snap = None
        if self._audio_mon is not None:
            try:
                snap = self._audio_mon.snapshot()
            except Exception:
                snap = None
        if mode == "media":
            audio_desc = ("N/A（媒体模式不采集音频）" if self._audio_mon is None
                          else _fmt_audio(snap))
        elif mode == "clock":
            audio_desc = ("N/A（时钟模式不采集音频）" if self._audio_mon is None
                          else _fmt_audio(snap))
        elif mode == "typing":
            audio_desc = ("N/A（打字仪表盘不采集音频）" if self._audio_mon is None
                          else _fmt_audio(snap))
        else:
            audio_desc = _fmt_audio(snap)
        res = {"mode": mode, "audio_style": cfg["audio_style"], "frames": pushed,
               "seconds": elapsed, "fps": fps_avg, "blur_count": self._blur_count,
               "errors": self._errors, "header": self._header_hex, "audio": audio_desc,
               "mode_key": self._current_mode_key,
               "idle_frames": self._idle_frames,
               "idle_enter_count": self._idle_enter_count,
               "auto_idle": bool(cfg.get("auto_idle", True)),
               "idle_fps": float(cfg.get("idle_fps", 5.0)),
               "switch_count": self._switch_count, "switches": list(self._switches)}
        if mode == "full_audio":
            res["na_frames"] = self._na_frames
            if cfg["audio_style"] == "lyrics":
                st = None
                if self._lyrics_mon is not None:
                    try:
                        st = self._lyrics_mon.snapshot()
                    except Exception:
                        st = None
                res["lyrics"] = _fmt_lyrics(st)
                res["lyrics_status"] = self._lyr_status or "no_media"
                if self._touch_mon is not None:
                    try:
                        ts = self._touch_mon.snapshot()
                        stt = ts.get("stats") or {}
                        seeks_n = 0
                        last_seek = "-"
                        try:
                            if self._touch_handler is not None:
                                seeks_n = int(getattr(self._touch_handler, "seeks", 0) or 0)
                                fn = getattr(self._touch_handler, "last_seek_summary", None)
                                if callable(fn):
                                    last_seek = fn()
                        except Exception:
                            pass
                        res["touch"] = ("enabled=on connected=%s events=%d actions=%d taps=%d "
                                        "swipes=%d hswipes=%d mode_swipes=%d play_pauses=%d "
                                        "scrolls=%d seeks=%d last_seek=%s"
                                        % (ts.get("connected"), ts.get("events", 0),
                                           ts.get("actions", 0), stt.get("taps", 0),
                                           stt.get("swipes", 0), stt.get("hswipes", 0),
                                           stt.get("mode_swipes", 0), stt.get("play_pauses", 0),
                                           stt.get("scrolls", 0), seeks_n, last_seek))
                    except Exception:
                        res["touch"] = "enabled=on status=unknown"
        elif mode == "media":
            res["media_kind"] = self._last_media_kind
            res["placeholder_frames"] = self._placeholder_frames
            res["media_path"] = cfg.get("media_path", "")
            res["media_restarts"] = int(self._media_restarts)
            if self._touch_mon is not None:
                try:
                    ts = self._touch_mon.snapshot()
                    stt = ts.get("stats") or {}
                    res["touch"] = ("enabled=on connected=%s events=%d actions=%d "
                                    "hswipes=%d mode_swipes=%d"
                                    % (ts.get("connected"), ts.get("events", 0),
                                       ts.get("actions", 0), stt.get("hswipes", 0),
                                       stt.get("mode_swipes", 0)))
                except Exception:
                    res["touch"] = "enabled=on status=unknown"
        if mode == "typing":
            res["typing_style"] = cfg.get("typing_style", "neon")
            try:
                ts = self._typing_mon.snapshot() if self._typing_mon is not None else None
            except Exception:
                ts = None
            if isinstance(ts, dict):
                res["typing"] = ("available=%s count=%d cpm=%.1f wpm=%.1f burst=%d"
                                 % (ts.get("available"), ts.get("count", 0),
                                    float(ts.get("cpm", 0.0)), float(ts.get("wpm", 0.0)),
                                    ts.get("burst", 0)))
        return res

    def run(self) -> dict:
        # 启动前若已有更新，直接采用最新配置
        pending, _t = self._drain_pending()
        if pending is not None:
            self.cfg = pending
            self._current_mode_key = _mode_key(pending)
            self._final_mode_key = self._current_mode_key
        cfg = self.cfg
        self._log_setup(cfg)
        self._header_hex = ""
        pushed = 0
        self._t_start = time.perf_counter()
        try:
            # R24：后台预热歌词渲染器（与真实设备 connect 并行，首次切歌词不再等字体初始化）
            # R26：clock 初始模式不预热任何视觉资源（纯本地时钟，省资源）
            # R30：typing 初始模式同样不预热歌词视觉资源
            if cfg.get("view_mode") not in ("clock", "typing") and (
                    cfg.get("view_mode") != "full_audio"
                    or cfg.get("audio_style") != "lyrics"):
                threading.Thread(target=self._prewarm_lyrics_async,
                                 name="vkm03-lyrics-warm", daemon=True).start()
            with _panel_cls()(width=360, height=960, verbose=False) as panel:
                self._header_hex = panel.header.hex(" ")
                self.on_log("[stream] 已接管副屏，开始推流（帧头 %s）" % self._header_hex)
                self._prepare_initial(cfg)
                # 计时从首帧缓存/预热就绪后开始（与旧 _stream_* 口径一致）
                self._t_start = time.perf_counter()
                deadline = (self._t_start + self.seconds) if self.seconds else None
                pipeline = _FramePipeline(panel)
                idle_state = "active"
                last_fp = None
                cached_bytes = None
                static_streak = 0
                hold_until = 0.0
                try:
                    while not self.stop_event.is_set():
                        if deadline and time.perf_counter() >= deadline:
                            break
                        p, t_upd = self._drain_pending()
                        if p is not None:
                            try:
                                self._apply_cfg(p, t_upd)
                            except Exception as exc:
                                self.on_log("[stream] 热切换失败（保持旧配置）：%s: %s"
                                            % (type(exc).__name__, exc))
                            # 配置变更：失效指纹/整帧缓存，立即回到 active 完整管线
                            last_fp = None
                            cached_bytes = None
                            static_streak = 0
                            idle_state = "active"
                            # 用户切样式/模式/配置后先保持 1s 全速，避免立即又降帧
                            hold_until = time.perf_counter() + 1.0
                        auto_idle = bool(self.cfg.get("auto_idle", True))
                        t0 = time.perf_counter()
                        logical = self._render_logical(t0)
                        if logical is None:
                            break
                        if auto_idle:
                            fp = _frame_fingerprint(logical)
                            now = time.perf_counter()
                            changed = (fp is None or last_fp is None
                                       or fp != last_fp or cached_bytes is None)
                            if changed:
                                physical = rotate_image(logical, self.cfg["rotate"])
                                frame_bytes = _panel_build_frame(
                                    panel, physical, self.cfg.get("saturation", 0.15))
                                cached_bytes = frame_bytes
                                last_fp = fp
                                static_streak = 0
                                idle_state = "active"
                            else:
                                static_streak += 1
                                self._idle_frames += 1
                                if (idle_state != "idle" and static_streak >= 2
                                        and now >= hold_until):
                                    idle_state = "idle"
                                    self._idle_enter_count += 1
                                frame_bytes = cached_bytes
                            pipeline.submit(frame_bytes)
                        else:
                            # auto_idle=False：与 R27 一致，每帧完整管线、不降帧
                            physical = rotate_image(logical, self.cfg["rotate"])
                            pipeline.submit(_panel_build_frame(
                                panel, physical, self.cfg.get("saturation", 0.15)))
                        self._frames += 1
                        ps = self._pending_switch
                        if ps is not None:
                            elapsed_ms = max(0.0, (time.perf_counter() - ps["t0"]) * 1000.0)
                            msg = ("from=%s to=%s elapsed_ms=%.1f"
                                   % (ps["from"], ps["to"], elapsed_ms))
                            self._switch_count += 1
                            self._switches.append({
                                "from": ps["from"], "to": ps["to"],
                                "elapsed_ms": round(elapsed_ms, 1),
                                "t": time.time()})
                            self._pending_switch = None
                            try:
                                if callable(self.on_mode_switch):
                                    self.on_mode_switch(msg)
                            except Exception:
                                pass
                            self.on_log("[stream] 热切换完成：%s" % msg)
                        in_idle = bool(auto_idle and idle_state == "idle")
                        if in_idle:
                            interval = 1.0 / max(float(self.cfg["idle_fps"]), 0.1)
                        else:
                            interval = 1.0 / max(float(self.cfg["fps"]), 0.1)
                        rest = interval - (time.perf_counter() - t0)
                        if rest > 0:
                            if in_idle:
                                if deadline:
                                    rest = min(rest, max(0.0, deadline - time.perf_counter()))
                                if rest > 0:
                                    woke = self._wait_idle(self.stop_event, rest)
                                    if woke:
                                        idle_state = "active"
                                        static_streak = 0
                                        hold_until = time.perf_counter() + 1.2
                            else:
                                _wait_rest(self.stop_event, rest, self._cfg_event)
                    pipeline.finish()
                    pushed = pipeline.written
                finally:
                    pipeline.close()
                self._final_mode_key = _mode_key(self.cfg)
                self._log_stop(pushed, self.cfg)
                self.on_log("[stream] 静止降帧：idle_frames=%d idle_enter=%d "
                            "auto_idle=%s idle_fps=%g"
                            % (self._idle_frames, self._idle_enter_count,
                               "on" if self.cfg.get("auto_idle", True) else "off",
                               float(self.cfg.get("idle_fps", 5.0))))
        finally:
            self._cleanup_resources()
            self._finished = True
        elapsed = time.perf_counter() - self._t_start if self._t_start else 0.0
        return self._build_result(pushed, elapsed, self.cfg)


def _panel_cls():
    """延迟读取 Vkm03Panel（便于测试 monkeypatch vkm03.Vkm03Panel）。"""
    from . import Vkm03Panel
    return Vkm03Panel


def stream(cfg: dict, on_log=_noop, stop_event: threading.Event | None = None,
           seconds: float | None = None, on_mode_swipe=None,
           on_mode_switch=None, session: StreamSession | None = None) -> dict:
    """按配置推流到副屏，返回统计 dict。设备错误抛 PanelError。

    R18 新增可选关键字 on_mode_swipe(dir)：副屏触摸左右滑切模式回调（dir=+1/-1）。
    R24：默认走单一 StreamSession（面板只连接一次）；可通过传入 session 或调用
    StreamSession.update_cfg(cfg) 在运行中热切换模式/配置，旧调用方式完全兼容。
    """
    if session is None:
        session = StreamSession(cfg, on_log=on_log, stop_event=stop_event,
                                seconds=seconds, on_mode_swipe=on_mode_swipe,
                                on_mode_switch=on_mode_switch)
    return session.run()
