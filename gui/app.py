"""VKM03 副屏监控 · 可视化配置 GUI + 单文件 exe 入口（R5~R26）。

GUI 方案：PySide6-Essentials（Qt for Python，LGPLv3，动态链接，合规不污染交付）。

R17 要点：
  - 顶部 4 个模式页签：分区监控 / 整屏频谱 / 音量拾音灯 / 歌词显示（独立切换）；
  - 各页只放对应配置项；通用项（旋转/帧率/音源/饱和度滑杆）放在页签下方一行共享；
  - 音量拾音灯合并为一个页：样式子选项 分格(volgrid) / 不分格(volume_cubes)；
  - 实时预览：后台 PreviewWorker（~10fps）用当前配置渲染 960x360 画布并实时刷新；
    任意配置修改立即刷新（不阻塞 UI）；保留「预览」按钮用于强制刷新并写 preview.png；
  - 修改配置后自动（重新）推流：350ms 防抖；旧 worker 停止并退出后再启动新 worker；
    程序化加载配置不触发；
  - 饱和度滑杆（默认 +15%，0~50%）作用于预览与推流（vkm03.color.apply_saturation）。

R18 要点：
  - 第 5 个页签「媒体播放」（view_mode="media"）：选择图片/视频 → 自动裁切 8:3 长条播放；
  - 右侧 CropPreviewWidget（固定 640×240）：源画面 + 8:3 裁切框（内亮外暗 + 白框 + 四角手柄），
    框内拖动移动 / 拖角等比缩放（锁定 8:3，不超出源图），几何真值来自 vkm03.media.compute_crop_box；
  - 副屏触摸左右滑动切换 6 个模式：StreamWorker.mode_swipe → _on_touch_mode_swipe 循环切页签；
  - 媒体页 PreviewWorker 不做 10fps 连续渲染（预览由 CropPreviewWidget 负责，选文件/拖框即刷新）。

R26 要点：
  - 第 6 个页签「大屏时钟」（view_mode="clock"）：纯本地系统时钟（时间 + 日期 + 星期），
    不联网、不拉天气、零新增依赖；配置 clock_24h / clock_show_seconds / clock_show_date /
    clock_style / clock_color；
  - 副屏触摸左右滑动切换 6 个模式；页签映射固定按名称判断媒体页（不再用 len(TAB_NAMES)-1）。

R30 要点：
  - 第 7 个页签「打字仪表盘」（view_mode="typing"）：实时显示键盘按键（vkm03.typing 渲染），
    仅本机内存统计、不记录不联网；R32 配置 typing_style
    （neon/rain/particle/ribbon/wave/glitch/blast）与 typing_palette
    （cyber/flame/aurora/candy/mono，独立于音频配色的预设主题配色）；
  - 副屏触摸左右滑动按 tab_bar.count() 循环切换全部页签（自动包含「打字仪表盘」）。

R34 要点：
  - 系统托盘（右下角）：点最小化（—）或关闭（X）都隐藏到托盘，后台继续推流；
    托盘图标左键单击/双击或右键「显示主窗口」恢复；仅右键「退出」才真正退出
    （完整 graceful_shutdown：停推流/释放面板/清 stream.lock）；
  - 托盘不可用时退回旧行为（关窗即完整收尾退出）；直接构造 MainWindow 的回归测试
    不调用 _setup_tray()，保持旧关闭语义。

命令行（便于自动化验证，exe 同样支持）：
  app.py                       正常启动 GUI
  app.py --selftest <log> [--seconds 4] [--render <png>]
                               无 GUI 自检：加载配置 → 渲染预览 → 实际推帧 → 写日志
  app.py --render <png> [--config <json>]
                               只按配置渲染一张预览图

MIT License.
"""

from __future__ import annotations

import argparse
import ctypes
import io
import json
import os
import sys
import threading
import time
import traceback
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))


# ────────────────────────── 无 GUI 自检 / 渲染 ──────────────────────────────

def _write_text(path: str, text: str) -> None:
    try:
        p = Path(path)
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text, encoding="utf-8")
    except Exception:
        pass


def run_selftest(log_path: str, seconds: float = 4.0,
                 render_path: str | None = None) -> int:
    """无 GUI 自检：记录环境 → 渲染预览 → 实际推帧 → 写日志。返回进程退出码。"""
    from vkm03.config import load_config, config_path
    from vkm03.protocol import frame_header, frame_size
    from vkm03.panel import _find_libusb0_dll, PanelError
    from vkm03.runner import stream, render_canvas_for_preview

    lines: list[str] = []

    def log(s: str) -> None:
        lines.append(str(s))
        try:
            print(s, flush=True)
        except Exception:
            pass

    cfg = load_config()
    frozen = bool(getattr(sys, "frozen", False))
    log("[selftest] frozen=%s executable=%s" % (frozen, sys.executable))
    log("[selftest] python=%s" % sys.version.split()[0])
    log("[selftest] meipass=%s" % getattr(sys, "_MEIPASS", None))
    log("[selftest] config=%s" % config_path())
    log("[selftest] config_version=%d saturation=%+.0f%%"
        % (cfg.get("version", 0), float(cfg.get("saturation", 0.15)) * 100.0))
    log("[selftest] title=%r rotate=%s fps=%g refresh=%g left_ratio=%.3f monitor=%d"
        % (cfg["title"], cfg["rotate"], cfg["fps"], cfg["refresh"],
           cfg["left_ratio"], cfg["monitor"]))
    log("[selftest] view_mode=%s audio_style=%s audio_palette=%s audio_color=%s audio_color2=%s audio_rainbow_flow=%s"
        % (cfg["view_mode"], cfg["audio_style"], cfg["audio_palette"],
           cfg["audio_color"], cfg["audio_color2"], cfg["audio_rainbow_flow"]))
    log("[selftest] lyrics: font=%s size=%d online=%s source=%s cover=%s"
        % (cfg["lyrics_font"], cfg["lyrics_size"], cfg["lyrics_online"],
           cfg.get("lyrics_source"), cfg.get("lyrics_cover")))
    log("[selftest] touch: enabled=%s edge=%dpx(right) scroll=%s rotate=%s "
        "(所有模式生效：左右滑切模式；歌词模式另含点圆盘/右缘音量/歌词区上下滑)"
        % (cfg.get("touch_enabled"), int(cfg.get("touch_volume_edge", 48)),
           cfg.get("touch_seek"), cfg["rotate"]))
    try:
        mode_names = "/".join(MainWindow.TAB_NAMES)
    except Exception:
        mode_names = "分区监控/整屏频谱/音量拾音灯/歌词显示/媒体播放/大屏时钟/打字仪表盘"
    log("[selftest] modes=%s（共 7 个模式）" % mode_names)
    log("[selftest] typing: style=%s palette=%s（键盘钩子仅 typing 模式启用）"
        % (cfg.get("typing_style", "neon"), cfg.get("typing_palette", "cyber")))
    log("[selftest] clock: 24h=%s show_seconds=%s show_date=%s style=%s font=%s color=%s"
        "（纯本地系统时钟，不联网）"
        % ("on" if cfg.get("clock_24h") else "off",
           "on" if cfg.get("clock_show_seconds") else "off",
           "on" if cfg.get("clock_show_date") else "off",
           cfg.get("clock_style", "classic"), cfg.get("clock_font", "auto"),
           cfg.get("clock_color", "#0A84FF")))
    log("[selftest] visible_items=%s"
        % ", ".join("%s:%s" % (i["id"], i["label"])
                    for i in cfg["items"] if i["visible"]))
    log("[selftest] frame_header=%s frame_len=%d"
        % (frame_header(360, 960).hex(" "), frame_size(360, 960)))
    try:
        dll = _find_libusb0_dll("libusb0")
    except Exception as exc:
        dll = "ERROR %s" % exc
    log("[selftest] libusb0.dll=%s" % dll)
    # R19 开机自启（只读状态，不写注册表）
    try:
        from vkm03 import autostart as autostart_mod
        log("[selftest] autostart: enabled=%s command=%r"
            % (autostart_mod.is_enabled(), autostart_mod.command_for()))
    except Exception as exc:
        log("[selftest] autostart ERROR %s: %s" % (type(exc).__name__, exc))

    # R6 拾音灯：冻结环境音频模块导入 / 设备探测 / 试采一次（失败只记日志不中断）
    try:
        from vkm03 import audio as audio_mod
        info = audio_mod.probe()
        log("[selftest] audio_module=%s soundcard=%s probe_ok=%s speakers=%d mics=%d error=%s"
            % (audio_mod.__file__, info.get("soundcard"), info.get("ok"),
               len(info.get("speakers") or []), len(info.get("microphones") or []),
               info.get("error")))
        log("[selftest] audio_default_speaker=%r default_mic=%r"
            % (info.get("default_speaker"), info.get("default_microphone")))
        t0 = time.perf_counter()
        snap = audio_mod.sample_once(cfg["audio_source"], seconds=0.3,
                                     device=cfg.get("audio_device") or None)
        log("[selftest] audio_sample %.0fms -> %s"
            % ((time.perf_counter() - t0) * 1000,
               "None(N/A)" if snap is None else
               "level=%.1f peak=%.1f bass=%.1f mid=%.1f high=%.1f source=%s device=%s"
               % (snap.get("level", 0), snap.get("peak", 0), snap.get("bass", 0),
                  snap.get("mid", 0), snap.get("high", 0),
                  snap.get("source"), snap.get("device"))))
    except Exception as exc:
        log("[selftest] audio_module ERROR %s: %s" % (type(exc).__name__, exc))

    # R8 歌词模块：字体探测 / 当前媒体探测（失败安全，只记日志不中断）
    try:
        from vkm03 import lyrics as lyr_mod
        fonts = lyr_mod.available_fonts()
        log("[selftest] lyrics_module=%s fonts=%s"
            % (lyr_mod.__file__, ", ".join("%s(%s)" % (f["key"], f["label"]) for f in fonts)))
        t0 = time.perf_counter()
        lyr_state = lyr_mod.probe_lyrics(cfg, online_timeout=2.5)
        log("[selftest] lyrics_probe %.0fms -> status=%s source=%s media_source=%s lines=%d "
            "pos=%.1f/%.1f track=%r/%r detail=%s"
            % ((time.perf_counter() - t0) * 1000, lyr_state.get("status"),
               lyr_state.get("source"), lyr_state.get("media_source", "-"),
               len(lyr_state.get("lines") or []),
               float(lyr_state.get("pos") or 0.0),
               float(lyr_state.get("duration") or 0.0),
               (lyr_state.get("track") or {}).get("title"),
               (lyr_state.get("track") or {}).get("artist"),
               lyr_state.get("detail")))
    except Exception as exc:
        log("[selftest] lyrics_module ERROR %s: %s" % (type(exc).__name__, exc))

    # R11 触摸模块：HID 探测 / 系统音量标量读取（失败安全，只记日志不中断）
    try:
        from vkm03 import touch as touch_mod
        probe = touch_mod.probe_touch()
        log("[selftest] touch_module=%s probe=%s"
            % (touch_mod.__file__, json.dumps(probe, ensure_ascii=False)))
        sv = touch_mod.SystemVolume()
        v = sv.get()
        log("[selftest] system_volume=%s scalar=%s error=%s"
            % ("N/A" if v is None else ("%.3f" % v), sv.scalar_ok, sv.last_error or "-"))
        sv.close()
    except Exception as exc:
        log("[selftest] touch_module ERROR %s: %s" % (type(exc).__name__, exc))

    # R18 媒体模块：探测媒体路径 / 源分辨率 / 裁切框 / ffmpeg（失败安全，只记日志不中断）
    try:
        from vkm03 import media as media_mod
        desc = media_mod.describe_media(cfg)
        log("[selftest] media_module=%s" % media_mod.__file__)
        log("[selftest] media: path=%r exists=%s kind=%s src=%dx%d duration=%.2fs "
            "crop_box=%s ffmpeg=%r ffprobe=%r error=%s"
            % (desc.get("path"), desc.get("exists"), desc.get("kind"),
               desc.get("width", 0), desc.get("height", 0),
               float(desc.get("duration") or 0.0), desc.get("crop_box"),
               desc.get("ffmpeg"), desc.get("ffprobe"), desc.get("error") or "-"))
    except Exception as exc:
        log("[selftest] media ERROR %s: %s" % (type(exc).__name__, exc))

    # R12 seek 进度读取（只读 elog 探针，失败安全）
    try:
        from vkm03 import seek as seek_mod
        pos = seek_mod.probe_position()
        proto = seek_mod.orpheus_registered()
        running = seek_mod.cloudmusic_running()
        log("[selftest] seek: orpheus_registered=%s netease_running=%s elog=%s"
            % (proto, running,
               "N/A" if not pos else "pos=%dms/%dms playing=%s title=%r"
               % (pos.get("pos_ms", 0), pos.get("dur_ms", 0), pos.get("playing"),
                  pos.get("title"))))
    except Exception as exc:
        log("[selftest] seek ERROR %s: %s" % (type(exc).__name__, exc))

    rc = 0
    try:
        # 预览渲染（不依赖设备）
        try:
            t0 = time.perf_counter()
            canvas = render_canvas_for_preview(cfg)
            ms = (time.perf_counter() - t0) * 1000
            if render_path:
                canvas.save(render_path)
            log("[selftest] preview render OK size=%s %.0fms%s"
                % (canvas.size, ms,
                   (" saved=%s" % render_path) if render_path else ""))
        except Exception as exc:
            log("[selftest] preview render ERROR %s: %s" % (type(exc).__name__, exc))

        res = stream(cfg, on_log=log, seconds=seconds)
        log("[selftest] stream_result=%s" % json.dumps(res, ensure_ascii=False))
        log("[selftest] RESULT=OK")
    except PanelError as exc:
        log("[selftest] RESULT=PANEL_ERROR %s" % exc)
        rc = 2
    except Exception as exc:
        log("[selftest] RESULT=ERROR %s: %s" % (type(exc).__name__, exc))
        log(traceback.format_exc())
        rc = 2
    finally:
        _write_text(log_path, "\n".join(lines) + "\n")
    return rc


def run_render_only(out_png: str, config_path_arg: str | None = None) -> int:
    from vkm03.config import load_config
    from vkm03.runner import render_canvas_for_preview
    cfg = load_config(config_path_arg)
    canvas = render_canvas_for_preview(cfg)
    Path(out_png).parent.mkdir(parents=True, exist_ok=True)
    canvas.save(out_png)
    return 0


# ─────────────────────────────── GUI ────────────────────────────────────────

try:
    from PySide6 import QtCore, QtGui, QtWidgets
except Exception:  # 无 GUI 库时 --selftest/--render 仍可用
    QtCore = QtGui = QtWidgets = None  # type: ignore

from vkm03 import autostart
from vkm03.config import (
    CLOCK_FONT_LABELS, CLOCK_STYLE_LABELS, ITEM_BY_ID, config_path,
    default_config, has_audio_items, load_config, normalize, normalize_color,
    save_config,
)
from vkm03.runner import StreamSession, render_canvas_for_preview, stream
from vkm03 import device_repair as device_repair_mod

# R30：打字仪表盘样式标签（来自 vkm03.typing；模块缺失/导入失败用内置默认标签）
_TYPING_STYLE_LABELS_FALLBACK = (
    ("neon", "霓虹按键"),
    ("rain", "字符雨"),
    ("particle", "粒子爆裂"),
    ("ribbon", "打字机纸带"),
    ("wave", "声波律动"),
    ("glitch", "故障艺术"),
    ("blast", "炸裂"),
)

# R32：打字仪表盘预设配色标签（来自 vkm03.config；导入失败用内置默认）
_TYPING_PALETTE_LABELS_FALLBACK = (
    ("cyber", "赛博青紫"),
    ("flame", "烈焰橙红"),
    ("aurora", "极光翠绿"),
    ("candy", "霓虹粉蓝"),
    ("mono", "极简白金"),
)


def _typing_style_labels():
    """R30/R32：样式下拉选项 (key, label)；优先 vkm03.typing.TYPING_STYLE_LABELS（7 种含 blast）。"""
    try:
        from vkm03.typing import TYPING_STYLE_LABELS as labels
        out = [(str(k), str(v)) for k, v in labels.items()]
        if out:
            return out
    except Exception:
        pass
    return list(_TYPING_STYLE_LABELS_FALLBACK)


def _typing_palette_labels():
    """R32：配色下拉选项 (key, label)；顺序以 config.TYPING_PALETTES 为准。"""
    try:
        from vkm03.config import TYPING_PALETTES, TYPING_PALETTE_LABELS as labels
        out = [(str(k), str(labels.get(k, k))) for k in TYPING_PALETTES]
        if out:
            return out
    except Exception:
        pass
    return list(_TYPING_PALETTE_LABELS_FALLBACK)

# R22：界面/系统显示名（内部标识仍为 VKM03Monitor / VKM03Monitor.spec / 配置字段不变）
APP_DISPLAY_NAME = "瓦尔基里vk03m副屏驱动"

# ────────────────────────── R23：关机安全收尾 ────────────────────────────────
WM_QUERYENDSESSION = 0x0011
WM_ENDSESSION = 0x0016


# R34：单实例二次启动 → 通知已运行实例把窗口从托盘恢复到前台
def _register_show_message() -> int:
    try:
        if sys.platform == "win32":
            user32 = ctypes.windll.user32
            user32.RegisterWindowMessageW.argtypes = [ctypes.c_wchar_p]
            user32.RegisterWindowMessageW.restype = ctypes.c_uint
            return int(user32.RegisterWindowMessageW("VKM03Monitor.ShowWindow"))
    except Exception:
        pass
    return 0


WM_VKM03_SHOW = _register_show_message()
SHUTDOWN_STALE_MSG = (
    "上次未正常退出（可能在推流中关机）。若副屏无反应，请拔插副屏 USB 线或彻底断电后重试。"
)


class _MSGW(ctypes.Structure):
    """Windows MSG 结构（64 位对齐：wParam=c_size_t / lParam=c_ssize_t）。"""
    _fields_ = [
        ("hwnd", ctypes.c_void_p),
        ("message", ctypes.c_uint),
        ("wParam", ctypes.c_size_t),
        ("lParam", ctypes.c_ssize_t),
        ("time", ctypes.c_ulong),
        ("pt_x", ctypes.c_long),
        ("pt_y", ctypes.c_long),
    ]


def _native_msg_fields(message):
    """解析 nativeEvent/nativeEventFilter 的 MSG 指针，返回 (message, wParam, hwnd) 或 None。"""
    try:
        if isinstance(message, int):
            ptr = message
        else:
            try:
                ptr = int(message)
            except Exception:
                ptr = int(message.__int__())
        if not ptr:
            return None
        msg = ctypes.cast(ctypes.c_void_p(ptr), ctypes.POINTER(_MSGW)).contents
        return int(msg.message), int(msg.wParam), int(msg.hwnd or 0)
    except Exception:
        return None


def _stream_lock_path() -> Path:
    """R23 运行标记：config_path().parent / stream.lock。"""
    return config_path().parent / "stream.lock"


def _write_stream_lock(cfg: dict | None = None) -> None:
    """推流启动时写运行标记（失败静默）。"""
    try:
        p = _stream_lock_path()
        p.parent.mkdir(parents=True, exist_ok=True)
        data = {
            "pid": os.getpid(),
            "ts": time.time(),
            "time": time.strftime("%Y-%m-%d %H:%M:%S"),
            "mode": (cfg or {}).get("view_mode", ""),
        }
        p.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    except Exception:
        pass


def _remove_stream_lock() -> None:
    """删除运行标记（失败静默）。"""
    try:
        p = _stream_lock_path()
        if p.exists():
            p.unlink()
    except Exception:
        pass


def _check_stale_stream_lock() -> bool:
    """启动检查：存在残留 stream.lock → 删除并返回 True（异常静默返回 False）。"""
    try:
        p = _stream_lock_path()
        if p.exists():
            try:
                p.unlink()
            except Exception:
                pass
            return True
    except Exception:
        pass
    return False


# ────────────────────────── R23c：持久化生命周期日志 ─────────────────────────
LIFECYCLE_LOG_NAME = "lifecycle.log"
LIFECYCLE_MAX_BYTES = 256 * 1024


def _lifecycle_log_path() -> Path:
    """lifecycle.log 路径：config_path().parent / lifecycle.log（受 VKM03_CONFIG 影响）。"""
    return config_path().parent / LIFECYCLE_LOG_NAME


def _fmt_lifecycle_ts(now: float | None = None) -> str:
    if now is None:
        now = time.time()
    lt = time.localtime(now)
    return time.strftime("%Y-%m-%d %H:%M:%S", lt) + ".%03d" % int((now - int(now)) * 1000)


def lifecycle_log(tag: str, msg: str = "") -> None:
    """R23c：追加一行生命周期日志（UTF-8，逐行 open/写/flush/close，失败静默）。

    格式：`YYYY-MM-DD HH:MM:SS.mmm [TAG] 内容`
    文件 > 256KB 时轮转为 lifecycle.log.1（覆盖旧 .1），最多保留 2 个文件。
    """
    try:
        p = _lifecycle_log_path()
        try:
            p.parent.mkdir(parents=True, exist_ok=True)
        except Exception:
            pass
        try:
            if p.exists() and p.stat().st_size > LIFECYCLE_MAX_BYTES:
                old = p.parent / (LIFECYCLE_LOG_NAME + ".1")
                try:
                    os.replace(str(p), str(old))
                except Exception:
                    try:
                        if old.exists():
                            old.unlink()
                        os.replace(str(p), str(old))
                    except Exception:
                        pass
        except Exception:
            pass
        text = str(msg).replace("\r", " ").replace("\n", "\\n")
        line = "%s [%s] %s\n" % (_fmt_lifecycle_ts(), tag, text)
        with open(p, "a", encoding="utf-8") as f:
            f.write(line)
            f.flush()
    except Exception:
        pass


def _log_exc(tag: str, exc: BaseException) -> None:
    """记录异常（str(exc) + traceback 最后一行），自身绝不抛异常。"""
    try:
        last_line = ""
        try:
            if exc.__traceback__ is not None:
                lines = traceback.format_exception(type(exc), exc, exc.__traceback__)
                for ln in reversed(lines):
                    parts = [x.strip() for x in str(ln).strip().splitlines() if x.strip()]
                    if parts:
                        last_line = parts[-1]
                        break
            else:
                last_line = "%s: %s" % (type(exc).__name__, exc)
        except Exception:
            last_line = ""
        lifecycle_log(tag, "error=%s: %s | last=%s" % (type(exc).__name__, exc, last_line[:300]))
    except Exception:
        pass


if QtCore is not None:
    class ShutdownEventFilter(QtCore.QAbstractNativeEventFilter):
        """R23：捕获 Windows 会话结束消息（WM_QUERYENDSESSION / WM_ENDSESSION），
        调用主窗口 graceful_shutdown()；始终返回 False（不拦截消息）。"""

        def __init__(self, win=None):
            try:
                super().__init__()
            except Exception:
                pass
            self._win = win
            self.events_seen = []

        def set_window(self, win):
            self._win = win

        def _handle_message(self, message, source: str):
            try:
                fields = _native_msg_fields(message)
                if fields is None:
                    return
                code, wparam, hwnd = fields
                if WM_VKM03_SHOW and code == WM_VKM03_SHOW:
                    # R34：二次启动单实例唤醒 → 已运行实例从托盘恢复主窗口
                    win = self._win
                    if win is not None and hasattr(win, "_restore_from_tray"):
                        win._restore_from_tray()
                    return
                if code == WM_QUERYENDSESSION:
                    self.events_seen.append(("WM_QUERYENDSESSION", source))
                    lifecycle_log("SESSION_MSG", "source=%s code=0x%04X(%d) wParam=%d hwnd=0x%X"
                                  % (source, code, code, wparam, hwnd))
                    self._trigger()
                elif code == WM_ENDSESSION:
                    self.events_seen.append(("WM_ENDSESSION", source))
                    lifecycle_log("SESSION_MSG", "source=%s code=0x%04X(%d) wParam=%d hwnd=0x%X"
                                  % (source, code, code, wparam, hwnd))
                    if wparam != 0:
                        self._trigger()
            except Exception as exc:
                _log_exc("FILTER_ERROR", exc)

        def _trigger(self):
            win = self._win
            if win is None:
                return
            try:
                if hasattr(win, "_shutdown_events_seen"):
                    win._shutdown_events_seen.append(("filter",))
                win.graceful_shutdown(keep_streaming=True)
            except Exception as exc:
                _log_exc("FILTER_ERROR", exc)

        def nativeEventFilter(self, eventType, message):
            try:
                if sys.platform != "win32":
                    return False
                self._handle_message(message, "nativeEventFilter")
            except Exception as exc:
                _log_exc("FILTER_ERROR", exc)
            return False
else:
    class ShutdownEventFilter:  # 无 Qt 环境占位（--selftest/--render 不实例化）
        def __init__(self, win=None):
            self._win = win
            self.events_seen = []

        def set_window(self, win):
            self._win = win

        def nativeEventFilter(self, eventType, message):
            return False


def app_icon_path() -> str | None:
    """R22 应用图标路径：非 frozen → 项目 assets；frozen → _MEIPASS/assets。

    先找 app_icon.ico，再回退 app_icon.png；不存在/异常返回 None，绝不抛异常。
    """
    try:
        if getattr(sys, "frozen", False):
            meipass = getattr(sys, "_MEIPASS", None)
            if not meipass:
                return None
            base = Path(str(meipass)) / "assets"
        else:
            base = Path(__file__).resolve().parent.parent / "assets"
        for name in ("app_icon.ico", "app_icon.png"):
            p = base / name
            if p.is_file():
                return str(p)
    except Exception:
        pass
    return None


def _app_icon():
    """R22 返回 QIcon（失败/无 Qt/文件缺失为空 QIcon 或 None，绝不抛异常）。"""
    if QtGui is None:
        return None
    empty = QtGui.QIcon()
    try:
        if getattr(sys, "frozen", False):
            meipass = getattr(sys, "_MEIPASS", None)
            if not meipass:
                return empty
            base = Path(str(meipass)) / "assets"
        else:
            base = Path(__file__).resolve().parent.parent / "assets"
        for name in ("app_icon.ico", "app_icon.png"):
            p = base / name
            if not p.is_file():
                continue
            ic = QtGui.QIcon(str(p))
            if not ic.isNull() and ic.availableSizes():
                return ic
    except Exception:
        pass
    return empty


class StreamWorker(QtCore.QThread):
    log = QtCore.Signal(str)
    done = QtCore.Signal(str)
    failed = QtCore.Signal(str)
    mode_swipe = QtCore.Signal(int)      # R18：副屏触摸左右滑切模式（dir=+1/-1）

    def __init__(self, cfg: dict, parent=None):
        super().__init__(parent)
        self.cfg = normalize(cfg)
        self.stop_event = threading.Event()
        # R24：同一推流会话内热切换（面板只连接一次）
        self._session = StreamSession(
            self.cfg,
            on_log=lambda s: self.log.emit(s),
            stop_event=self.stop_event,
            on_mode_swipe=self.mode_swipe.emit,
            on_mode_switch=self._on_mode_switch_lifecycle)

    def _on_mode_switch_lifecycle(self, msg: str) -> None:
        try:
            lifecycle_log("MODE_SWITCH", str(msg)[:300])
        except Exception:
            pass

    def update_cfg(self, cfg: dict) -> bool:
        """R24：运行中提交新配置（线程安全，立即唤醒推流循环热切换）。"""
        c = normalize(cfg)
        self.cfg = c
        return self._session.update_cfg(c)

    def run(self):
        try:
            # 保持通过模块级 stream 调用，兼容测试对 gui.app.stream 的 monkeypatch
            res = stream(self.cfg, on_log=lambda s: self.log.emit(s),
                         stop_event=self.stop_event,
                         on_mode_swipe=self.mode_swipe.emit,
                         session=self._session)
            self.done.emit("推流结束：%d 帧，%.1f fps，模糊 %d 次"
                           % (res["frames"], res["fps"], res["blur_count"]))
        except Exception as exc:
            self.failed.emit("%s: %s" % (type(exc).__name__, exc))


class PreviewWorker(QtCore.QThread):
    """R17 实时预览后台线程：~10fps 用最新 GUI 配置渲染 960x360 逻辑画布。

    - 不阻塞 UI：渲染/抓屏/指标/音频快照/歌词探测全部在本线程；
    - 配置变更：主线程 set_cfg(cfg) 立即唤醒渲染一帧（<0.5s 可见）；
    - 音频：持久 AudioMonitor（非阻塞 snapshot），不会每帧 sample_once(0.3s)；
    - split：复用缓存 desktop(~0.8s 刷新) + metrics(~1.0s 刷新)；
    - lyrics：低频 probe_lyrics 缓存，避免阻塞每帧。
    """
    frame_ready = QtCore.Signal(object, int)   # QImage, rev
    error = QtCore.Signal(str)

    def __init__(self, parent=None):
        super().__init__(parent)
        self._cv = threading.Condition()
        self._cfg = None
        self._stop = False
        self._wake = False
        self._rev = 0
        self.interval = 0.10          # 背景连续刷新 ~10fps
        self._last_render_t = 0.0
        self._audio_mon = None
        self._audio_key = None
        self._metrics = None
        self._metrics_t = 0.0
        self._desktop = None
        self._desktop_t = 0.0
        self._lyrics = None
        self._lyrics_t = 0.0
        # R30：打字仪表盘预览用键盘钩子（仅 typing 预览期间启用）
        self._typing_mon = None

    def _ensure_typing_mon(self):
        if self._typing_mon is None:
            try:
                from vkm03.keyboard import TypingMonitor
                mon = TypingMonitor()
                mon.start()
                self._typing_mon = mon
            except Exception:
                self._typing_mon = None
        return self._typing_mon

    def _stop_typing_mon(self):
        mon = self._typing_mon
        self._typing_mon = None
        if mon is not None:
            try:
                mon.stop()
            except Exception:
                pass

    # ---- 主线程接口 ----
    def set_cfg(self, cfg: dict) -> None:
        with self._cv:
            self._cfg = dict(cfg)
            self._wake = True
            self._cv.notify_all()

    def wake(self) -> None:
        with self._cv:
            self._wake = True
            self._cv.notify_all()

    def stop(self) -> None:
        with self._cv:
            self._stop = True
            self._wake = True
            self._cv.notify_all()

    # ---- 后台线程 ----
    def _stop_audio(self):
        mon = self._audio_mon
        self._audio_mon = None
        self._audio_key = None
        if mon is not None:
            try:
                mon.stop()
            except Exception:
                pass

    def _ensure_audio(self, cfg: dict):
        from vkm03.audio import AudioMonitor
        key = (cfg.get("audio_source") or "loopback", cfg.get("audio_device") or "")
        if self._audio_mon is not None and key == self._audio_key:
            return self._audio_mon
        self._stop_audio()
        try:
            mon = AudioMonitor(source=key[0], device=key[1] or None)
            mon.start()
            self._audio_mon = mon
            self._audio_key = key
            return mon
        except Exception:
            return None

    def _render_once(self, cfg: dict) -> None:
        now = time.perf_counter()
        mode = cfg.get("view_mode", "split")
        if mode == "media":
            # R18：媒体页不做 10fps 连续渲染（避免反复抽视频帧烧 CPU）；裁切预览由
            # CropPreviewWidget 负责（选文件/拖裁切框立即刷新）。
            self._stop_audio()
            self._stop_typing_mon()
            return None
        audio_arg = None
        lyrics_arg = None
        typing_arg = None
        metrics = None
        desktop = None
        if mode != "typing":
            self._stop_typing_mon()
        if mode == "clock":
            # R26：大屏时钟纯本地渲染，不抓屏、不采集音频/指标
            self._stop_audio()
        elif mode == "typing":
            # R30：打字仪表盘预览——不抓屏、不采集音频/指标；用本地键盘钩子快照实时预览
            self._stop_audio()
            mon = self._ensure_typing_mon()
            if mon is not None:
                try:
                    snap = mon.snapshot()
                    if isinstance(snap, dict):
                        typing_arg = snap
                except Exception:
                    typing_arg = None
        elif mode == "full_audio":
            mon = self._ensure_audio(cfg)
            snap = mon.snapshot() if mon is not None else None
            audio_arg = snap if isinstance(snap, dict) else {}
            if cfg.get("audio_style") == "lyrics":
                if (self._lyrics is None or (now - self._lyrics_t) >= 1.5):
                    try:
                        from vkm03.lyrics import probe_lyrics
                        st = probe_lyrics(cfg, online_timeout=0.8)
                        if isinstance(st, dict):
                            self._lyrics = st
                    except Exception:
                        pass
                    self._lyrics_t = time.perf_counter()
                lyrics_arg = self._lyrics if isinstance(self._lyrics, dict) else {"status": "loading"}
        else:
            if has_audio_items(cfg):
                mon = self._ensure_audio(cfg)
                snap = mon.snapshot() if mon is not None else None
                audio_arg = snap if isinstance(snap, dict) else {}
            else:
                self._stop_audio()
                audio_arg = None
            if self._desktop is None or (now - self._desktop_t) >= 0.8:
                try:
                    from vkm03.capture import grab_monitor
                    self._desktop = grab_monitor(cfg["monitor"])
                except Exception:
                    pass
                self._desktop_t = time.perf_counter()
            if self._metrics is None or (now - self._metrics_t) >= 1.0:
                try:
                    from vkm03.monitor_panel import MetricsCollector
                    self._metrics = MetricsCollector().collect()
                except Exception:
                    self._metrics = self._metrics or {}
                self._metrics_t = time.perf_counter()
            metrics = self._metrics
            desktop = self._desktop

        canvas = render_canvas_for_preview(
            cfg, metrics=metrics, desktop=desktop, audio=audio_arg,
            t=time.perf_counter(), lyrics=lyrics_arg, typing_snap=typing_arg)
        rgb = canvas if getattr(canvas, "mode", None) == "RGB" else canvas.convert("RGB")
        w, h = rgb.size
        qimg = QtGui.QImage(rgb.tobytes(), w, h, w * 3,
                            QtGui.QImage.Format_RGB888).copy()
        self._rev += 1
        self.frame_ready.emit(qimg, self._rev)

    def run(self):
        try:
            while True:
                with self._cv:
                    if self._stop:
                        break
                    if not self._wake:
                        self._cv.wait(self.interval)
                    self._wake = False
                    cfg = dict(self._cfg) if self._cfg else None
                if cfg is None:
                    continue
                if cfg.get("view_mode") == "media":
                    # R18 媒体模式：不做 10fps 连续渲染（预览由 CropPreviewWidget 负责）
                    self._stop_audio()
                    self._stop_typing_mon()
                    with self._cv:
                        if not self._stop:
                            self._cv.wait(0.20)
                    continue
                now = time.perf_counter()
                if now - self._last_render_t < 0.04:
                    # 防止配置抖动时 >25fps 刷屏渲染
                    with self._cv:
                        self._cv.wait(0.04)
                    continue
                self._last_render_t = now
                try:
                    self._render_once(cfg)
                except Exception as exc:
                    self.error.emit("%s: %s" % (type(exc).__name__, exc))
                    with self._cv:
                        self._cv.wait(0.25)
        finally:
            self._stop_audio()
            self._stop_typing_mon()


def _pil_to_qimage(img):
    """PIL RGB → QImage（深拷贝，避免底层 bytes 被回收）。"""
    rgb = img if getattr(img, "mode", None) == "RGB" else img.convert("RGB")
    w, h = rgb.size
    return QtGui.QImage(rgb.tobytes(), w, h, w * 3,
                        QtGui.QImage.Format_RGB888).copy()


class CropPreviewWidget(QtWidgets.QWidget):
    """R18 媒体裁切预览控件（固定 640×240）：源画面 letterbox + 8:3 裁切框拖拽/缩放。

    - 框内正常亮度、框外压暗；白色描边 + 四角手柄；框内即最终 960×360 输出内容；
    - 框内拖动 = 移动裁切框（cx/cy 夹紧不出源图）；
      拖四角手柄 = 以对角为锚点等比缩放（锁定 8:3，scale 0.1~1.0，不超出源图）；
    - 裁切几何真值一律来自 vkm03.media.compute_crop_box（与推流输出一致，永不变形）；
    - 拖拽过程中实时重绘并立即 emit crop_changed(cx, cy, scale)；
    - 空状态 / 缺失 / 缺 ffmpeg：显示占位图不崩（无手柄）。
    """
    crop_changed = QtCore.Signal(float, float, float)
    MIN_SCALE = 0.1
    HANDLE = 10.0

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setFixedSize(640, 240)
        self.setAttribute(QtCore.Qt.WA_OpaquePaintEvent, True)
        self._path = ""
        self._src_key = None
        self._source = None
        self._src_pix = None
        self._src_w = 0
        self._src_h = 0
        self._has_source = False
        self._fit = 1.0
        self._ox = self._oy = 0.0
        self._dw = self._dh = 0.0
        self._cx, self._cy, self._scale = 0.5, 0.5, 1.0
        self._drag = None
        self._press_xy = None
        self._press_params = None
        self._press_box = None

    # ---- 公共接口 ----
    def set_source(self, path, crop=None):
        """设置源文件并刷新预览（同文件同 mtime 不重复加载/抽帧）；crop=(cx,cy,scale)。"""
        path = str(path or "")
        key = (path, 0, 0)
        try:
            if path and os.path.isfile(path):
                st = os.stat(path)
                key = (os.path.abspath(path), int(st.st_mtime_ns), int(st.st_size))
        except Exception:
            key = (path, 0, 0)
        if key == self._src_key and self._src_pix is not None:
            if crop is not None:
                self.set_crop(*crop)
            return
        self._path = path
        self._src_key = key
        self._source = None
        self._src_pix = None
        self._src_w = 0
        self._src_h = 0
        self._has_source = False
        try:
            from vkm03 import media as media_mod
            info = media_mod.probe_media(path)
            kind = info.get("kind") or "error"
            src = media_mod.load_preview_source({"media_path": path})
            if src is not None:
                self._source = src
                self._src_w, self._src_h = int(src.size[0]), int(src.size[1])
                self._src_pix = QtGui.QPixmap.fromImage(_pil_to_qimage(src))
                self._has_source = kind in ("image", "video")
        except Exception:
            self._src_pix = None
            self._has_source = False
        self._update_transform()
        if crop is not None:
            self.set_crop(*crop)
        else:
            self._cx, self._cy, self._scale = 0.5, 0.5, 1.0
        self.update()

    def set_crop(self, cx, cy, scale):
        try:
            x, y, s = float(cx), float(cy), float(scale)
        except (TypeError, ValueError):
            return
        if x != x or y != y or s != s:
            return
        self._cx = max(0.0, min(1.0, x))
        self._cy = max(0.0, min(1.0, y))
        self._scale = max(self.MIN_SCALE, min(1.0, s))
        self.update()

    def crop(self):
        return (round(self._cx, 4), round(self._cy, 4), round(self._scale, 4))

    # ---- 几何 ----
    def _update_transform(self):
        if self._src_w <= 0 or self._src_h <= 0:
            self._fit = 1.0
            self._ox = self._oy = 0.0
            self._dw = self._dh = 0.0
            return
        W, H = float(self.width()), float(self.height())
        f = min(W / float(self._src_w), H / float(self._src_h))
        self._fit = f
        self._dw = self._src_w * f
        self._dh = self._src_h * f
        self._ox = (W - self._dw) / 2.0
        self._oy = (H - self._dh) / 2.0

    def _crop_box_src(self):
        if not self._has_source or self._src_w <= 0 or self._src_h <= 0:
            return (0, 0, 1, 1)
        from vkm03 import media as media_mod
        return media_mod.compute_crop_box(self._src_w, self._src_h,
                                          self._cx, self._cy, self._scale)

    def _box_to_widget(self, box):
        x0, y0, w, h = box
        f = self._fit
        return (self._ox + x0 * f, self._oy + y0 * f, w * f, h * f)

    def _hit_test(self, mx, my):
        if not self._has_source:
            return None, None
        rx, ry, rw, rh = self._box_to_widget(self._crop_box_src())
        H = self.HANDLE
        for name, (hx, hy) in (("tl", (rx, ry)), ("tr", (rx + rw, ry)),
                               ("bl", (rx, ry + rh)), ("br", (rx + rw, ry + rh))):
            if abs(mx - hx) <= H and abs(my - hy) <= H:
                return "corner", name
        if rx <= mx <= rx + rw and ry <= my <= ry + rh:
            return "move", None
        return None, None

    def _apply_crop(self, cx, cy, scale):
        try:
            x = max(0.0, min(1.0, float(cx)))
            y = max(0.0, min(1.0, float(cy)))
            s = max(self.MIN_SCALE, min(1.0, float(scale)))
        except (TypeError, ValueError):
            return
        if (abs(x - self._cx) < 1e-6 and abs(y - self._cy) < 1e-6
                and abs(s - self._scale) < 1e-6):
            return
        self._cx, self._cy, self._scale = x, y, s
        self.update()
        try:
            self.crop_changed.emit(round(x, 4), round(y, 4), round(s, 4))
        except Exception:
            pass

    def _drag_move(self, mx, my):
        cx0, cy0, sc = self._press_params
        dx = (mx - self._press_xy[0]) / max(1e-6, self._fit)
        dy = (my - self._press_xy[1]) / max(1e-6, self._fit)
        sw, sh = float(self._src_w), float(self._src_h)
        x0, y0, w, h = self._press_box
        nx0 = max(0.0, min(sw - w, x0 + dx))
        ny0 = max(0.0, min(sh - h, y0 + dy))
        self._apply_crop((nx0 + w / 2.0) / sw, (ny0 + h / 2.0) / sh, sc)

    def _drag_resize(self, mx, my, corner):
        cx0, cy0, sc0 = self._press_params
        sw, sh = float(self._src_w), float(self._src_h)
        x0, y0, w0, h0 = self._press_box
        sx = max(0.0, min(sw, (mx - self._ox) / max(1e-6, self._fit)))
        sy = max(0.0, min(sh, (my - self._oy) / max(1e-6, self._fit)))
        ax = float(x0 + w0) if corner in ("tl", "bl") else float(x0)
        ay = float(y0 + h0) if corner in ("tl", "tr") else float(y0)
        avail_w = ax if corner in ("tl", "bl") else sw - ax
        avail_h = ay if corner in ("tl", "tr") else sh - ay
        if avail_w <= 0.5 or avail_h <= 0.5:
            return
        max_box_w = min(sw, sh * 8.0 / 3.0)
        req_w = max(abs(ax - sx), abs(ay - sy) * 8.0 / 3.0)
        lim_w = min(avail_w, avail_h * 8.0 / 3.0, max_box_w)
        w_target = max(1.0, min(req_w, lim_w))
        sc = max(self.MIN_SCALE, min(1.0, w_target / max_box_w))
        w = max(1, min(int(sw), int(round(max_box_w * sc))))
        h = max(1, min(int(sh), int(round(w * 3.0 / 8.0))))
        nx0 = (ax - w) if corner in ("tl", "bl") else ax
        ny0 = (ay - h) if corner in ("tl", "tr") else ay
        nx0 = max(0.0, min(sw - w, nx0))
        ny0 = max(0.0, min(sh - h, ny0))
        self._apply_crop((nx0 + w / 2.0) / sw, (ny0 + h / 2.0) / sh, sc)

    # ---- 事件 ----
    def paintEvent(self, event):
        p = QtGui.QPainter(self)
        try:
            p.fillRect(self.rect(), QtGui.QColor("#14181f"))
            if self._src_pix is not None and self._dw > 0 and self._dh > 0:
                p.setRenderHint(QtGui.QPainter.SmoothPixmapTransform, True)
                p.drawPixmap(QtCore.QRectF(self._ox, self._oy, self._dw, self._dh),
                             self._src_pix, QtCore.QRectF(self._src_pix.rect()))
            if self._has_source:
                rx, ry, rw, rh = self._box_to_widget(self._crop_box_src())
                W, H = float(self.width()), float(self.height())
                dim = QtGui.QColor(0, 0, 0, 150)
                ix0, iy0 = max(0.0, rx), max(0.0, ry)
                ix1, iy1 = min(W, rx + rw), min(H, ry + rh)
                p.fillRect(QtCore.QRectF(0, 0, W, max(0.0, iy0)), dim)
                p.fillRect(QtCore.QRectF(0, iy1, W, max(0.0, H - iy1)), dim)
                p.fillRect(QtCore.QRectF(0, iy0, max(0.0, ix0), max(0.0, iy1 - iy0)), dim)
                p.fillRect(QtCore.QRectF(ix1, iy0, max(0.0, W - ix1),
                                         max(0.0, iy1 - iy0)), dim)
                pen = QtGui.QPen(QtGui.QColor(255, 255, 255, 235))
                pen.setWidth(2)
                p.setPen(pen)
                p.setBrush(QtCore.Qt.NoBrush)
                p.drawRect(QtCore.QRectF(rx, ry, rw, rh))
                hs = 8.0
                p.setPen(QtGui.QPen(QtGui.QColor(20, 26, 36)))
                p.setBrush(QtGui.QBrush(QtGui.QColor(255, 255, 255)))
                for hx, hy in ((rx, ry), (rx + rw, ry),
                               (rx, ry + rh), (rx + rw, ry + rh)):
                    p.drawRect(QtCore.QRectF(hx - hs / 2, hy - hs / 2, hs, hs))
        finally:
            p.end()

    def mousePressEvent(self, event):
        if event.button() != QtCore.Qt.LeftButton:
            return
        mx, my = float(event.position().x()), float(event.position().y())
        kind, name = self._hit_test(mx, my)
        if kind is None:
            return
        self._drag = name if kind == "corner" else "move"
        self._press_xy = (mx, my)
        self._press_params = (self._cx, self._cy, self._scale)
        self._press_box = self._crop_box_src()
        event.accept()

    def mouseMoveEvent(self, event):
        if self._drag is None or self._press_xy is None:
            return
        mx, my = float(event.position().x()), float(event.position().y())
        if self._drag == "move":
            self._drag_move(mx, my)
        else:
            self._drag_resize(mx, my, self._drag)
        event.accept()

    def mouseReleaseEvent(self, event):
        self._drag = None
        self._press_xy = None
        self._press_params = None
        self._press_box = None
        event.accept()


class MainWindow(QtWidgets.QMainWindow):
    TAB_NAMES = ("分区监控", "整屏频谱", "音量拾音灯", "歌词显示", "媒体播放", "大屏时钟", "打字仪表盘")
    AUTOSTREAM_DEBOUNCE_MS = 350
    RETRY_INTERVAL_MS = 2000
    RETRY_MAX_SECONDS = 60.0
    DEVICE_DOWN_MSG = "副屏固件掉线（常见于关机/重启后），点「修复副屏」自动恢复，无需拔线"
    REPAIR_CANCELLED_MSG = "已取消（需要管理员权限才能自动修复），也可拔插副屏 USB 线"
    device_detect_done = QtCore.Signal(object)
    device_repair_done = QtCore.Signal(object)

    def __init__(self, autostart: bool = False):
        super().__init__()
        self.setWindowTitle(APP_DISPLAY_NAME)
        try:
            _ic = _app_icon()
            if _ic is not None and not _ic.isNull():
                self.setWindowIcon(_ic)
        except Exception:
            pass
        self.resize(1080, 540)
        self.cfg = load_config()
        # R19 开机自启启动（--autostart）：窗口显示后自动推流一次（只触发一次）
        self._autostart_launch = bool(autostart)
        self._autostart_stream_done = False
        self.worker: QtCore.QThread | None = None
        self._preview_pixmap: QtGui.QPixmap | None = None
        self._preview_qimage = None
        self._preview_worker: PreviewWorker | None = None
        self._preview_started = False
        self._preview_rev = 0
        self._preview_updated_at = 0.0
        self._loading = True
        # R17 自动（重）推流状态
        self.auto_stream_enabled = True          # 测试钩子：旧 GUI 回归可关闭避免占设备；产品默认 True
        self._pending_stream_cfg = None
        self._stop_requested = False
        self._stream_starts = 0
        self._stream_stops_requested = 0
        self._autostream_fires = 0
        self._last_stream_error = ""
        self._last_mode_swipe_t = 0.0
        # R23：关机/退出优雅收尾状态 + 上次异常退出提示
        self._shutdown_done = False
        self._shutdown_events_seen = []
        self._startup_warning = ""
        # R34：系统托盘（最小化/关闭隐藏到右下角继续后台推流；仅托盘「退出」真正退出）
        # 注意：仅 run_gui 调用 _setup_tray() 后才启用；直接构造 MainWindow 的回归测试保持旧关闭语义
        self._tray_enabled = False
        self._tray_icon = None
        self._tray_menu = None
        self._tray_show_action = None
        self._tray_exit_action = None
        self._tray_exit_requested = False
        self._tray_hint_shown = False
        self._autostream_timer = QtCore.QTimer(self)
        self._autostream_timer.setSingleShot(True)
        self._autostream_timer.setInterval(self.AUTOSTREAM_DEBOUNCE_MS)
        self._autostream_timer.timeout.connect(self._autostream_fire)
        self._split_style = "spectrum"
        self._clock_color = "#0A84FF"
        # R25：掉线自愈（自动重试 + 一键修复副屏）
        self._retry_timer = QtCore.QTimer(self)
        self._retry_timer.setSingleShot(True)
        self._retry_timer.setInterval(self.RETRY_INTERVAL_MS)
        self._retry_timer.timeout.connect(self._on_retry_timeout)
        self._retry_active = False
        self._retry_count = 0
        self._retry_started_at = 0.0
        self._retry_cfg = None
        self._retry_error_key = ""
        self._retry_last_log_ts = 0.0
        self._retry_attempt_in_progress = False
        self._retry_worker_needs_start_log = False
        self._stream_wanted = False
        self._detected_problem_device = None
        self._detect_inflight = False
        self._detect_token = 0
        self._last_detect_ts = 0.0
        self._repair_in_progress = False
        self._repair_token = 0
        self.device_detect_done.connect(self._on_device_detect_done)
        self.device_repair_done.connect(self._on_device_repair_done)

        self.setStyleSheet(
            "QGroupBox{font-size:12px;margin-top:6px;padding-top:2px;}"
            "QGroupBox::title{subcontrol-origin:margin;left:4px;padding:0 3px;}"
            "QLabel{font-size:12px;}QCheckBox{font-size:12px;spacing:4px;}"
            "QPushButton{padding:2px 8px;}"
            "QComboBox,QSpinBox,QDoubleSpinBox{padding:1px 4px;min-height:22px;}"
            "QSlider::groove:horizontal{height:4px;background:#2c3a4e;border-radius:2px;}"
            "QSlider::handle:horizontal{width:12px;margin:-5px 0;border-radius:6px;"
            "background:#8fc4ff;}")

        central = QtWidgets.QWidget(self)
        self.setCentralWidget(central)
        root = QtWidgets.QVBoxLayout(central)
        root.setContentsMargins(8, 8, 8, 8)
        root.setSpacing(6)

        # ── 最上方：4 个模式页签 ────────────────────────────────────────
        self.tab_bar = QtWidgets.QTabBar()
        self.tab_bar.setExpanding(True)
        self.tab_bar.setDrawBase(False)
        self.tab_bar.setUsesScrollButtons(False)
        self.tab_bar.setStyleSheet(
            "QTabBar{background:transparent;}"
            "QTabBar::tab{background:#1b2433;color:#9fb6d4;padding:5px 16px;"
            "margin-right:2px;border:1px solid #2c3a4e;border-bottom:none;"
            "border-top-left-radius:6px;border-top-right-radius:6px;font-size:13px;}"
            "QTabBar::tab:selected{background:#2a3b55;color:#ffffff;font-weight:bold;}")
        for _name in self.TAB_NAMES:
            self.tab_bar.addTab(_name)
        self.tab_bar.currentChanged.connect(self._on_tab_changed)
        root.addWidget(self.tab_bar)

        # ── 页签下方：共享通用项（旋转 / 帧率 / 音源 / 饱和度滑杆）────────
        common = QtWidgets.QHBoxLayout()
        common.setContentsMargins(0, 0, 0, 0)
        common.setSpacing(4)
        self.lbl_rotate = QtWidgets.QLabel("↻ 旋转")
        common.addWidget(self.lbl_rotate)
        self.cb_rotate = QtWidgets.QComboBox()
        self.cb_rotate.addItems(["cw", "ccw"])
        self._fit_combo(self.cb_rotate)
        self.cb_rotate.currentIndexChanged.connect(self._on_user_change)
        common.addWidget(self.cb_rotate)
        self.lbl_fps = QtWidgets.QLabel("▷ 帧率")
        common.addWidget(self.lbl_fps)
        self.sp_fps = QtWidgets.QDoubleSpinBox()
        self.sp_fps.setRange(1.0, 30.0)
        self.sp_fps.setSingleStep(0.5)
        self.sp_fps.valueChanged.connect(self._on_user_change)
        common.addWidget(self.sp_fps)
        # R28：画面静止自动降帧（变化时保持用户设定 fps；静止时降到 idle_fps）
        self.chk_auto_idle = QtWidgets.QCheckBox("静止自动降帧")
        self.chk_auto_idle.setChecked(True)
        self.chk_auto_idle.setToolTip("画面内容不变时自动降低推帧频率，画面变化立即恢复设定帧率")
        self.chk_auto_idle.toggled.connect(self._on_auto_idle_toggled)
        common.addWidget(self.chk_auto_idle)
        self.sp_idle_fps = QtWidgets.QSpinBox()
        self.sp_idle_fps.setRange(1, 15)
        self.sp_idle_fps.setSingleStep(1)
        self.sp_idle_fps.setValue(5)
        self.sp_idle_fps.setToolTip("静止状态推帧/检查频率（1~15）")
        self.sp_idle_fps.valueChanged.connect(self._on_user_change)
        common.addWidget(self.sp_idle_fps)
        self.lbl_audio = QtWidgets.QLabel("♪ 音源")
        common.addWidget(self.lbl_audio)
        self.cb_audio = QtWidgets.QComboBox()
        self.cb_audio.addItem("系统", "loopback")
        self.cb_audio.addItem("麦克风", "mic")
        self._fit_combo(self.cb_audio)
        self.cb_audio.currentIndexChanged.connect(self._on_user_change)
        common.addWidget(self.cb_audio)
        self.lbl_sat = QtWidgets.QLabel("◑ 饱和度")
        common.addWidget(self.lbl_sat)
        self.sl_saturation = QtWidgets.QSlider(QtCore.Qt.Horizontal)
        self.sl_saturation.setRange(0, 50)
        self.sl_saturation.setSingleStep(1)
        self.sl_saturation.setPageStep(5)
        self.sl_saturation.setMinimumWidth(120)
        self.sl_saturation.setMaximumWidth(200)
        self.sl_saturation.valueChanged.connect(self._on_saturation_changed)
        common.addWidget(self.sl_saturation)
        self.lbl_sat_val = QtWidgets.QLabel("+15%")
        self.lbl_sat_val.setMinimumWidth(42)
        common.addWidget(self.lbl_sat_val)
        common.addStretch(1)
        # R19 开机自启开关（紧凑短标签；真值=HKCU Run 注册表，不新增配置字段；R16 无 tooltip 规范）
        self.chk_autostart = QtWidgets.QCheckBox("⏻ 开机自启")
        self.chk_autostart.toggled.connect(self._on_autostart_toggled)
        common.addWidget(self.chk_autostart)
        root.addLayout(common)

        # ── 主体：左配置页 + 右实时预览 ────────────────────────────────
        body = QtWidgets.QHBoxLayout()
        body.setContentsMargins(0, 0, 0, 0)
        body.setSpacing(8)
        left = QtWidgets.QVBoxLayout()
        left.setContentsMargins(0, 0, 0, 0)
        left.setSpacing(4)

        # 配色面板（整屏频谱 / 音量拾音灯 两页共用，单实例真值来源）
        self.color_panel = QtWidgets.QWidget()
        cp = QtWidgets.QGridLayout(self.color_panel)
        cp.setContentsMargins(0, 0, 0, 0)
        cp.setSpacing(4)
        cp.addWidget(QtWidgets.QLabel("◐ 配色"), 0, 0)
        self.cb_palette = QtWidgets.QComboBox()
        for _txt, _val in (("单色", "single"), ("渐变", "gradient"), ("彩虹", "rainbow")):
            self.cb_palette.addItem(_txt, _val)
        self._fit_combo(self.cb_palette)
        self.cb_palette.currentIndexChanged.connect(self._on_palette_changed)
        cp.addWidget(self.cb_palette, 0, 1)
        self.chk_flow = QtWidgets.QCheckBox("流动")
        self.chk_flow.setChecked(True)
        self.chk_flow.toggled.connect(self._on_user_change)
        cp.addWidget(self.chk_flow, 0, 2)
        cp.addWidget(QtWidgets.QLabel("● 主色"), 1, 0)
        self.btn_color1 = QtWidgets.QPushButton("#FF375F")
        self.btn_color1.setMinimumHeight(26)
        self.btn_color1.clicked.connect(lambda: self._pick_audio_color(1))
        cp.addWidget(self.btn_color1, 1, 1)
        cp.addWidget(QtWidgets.QLabel("○ 辅色"), 1, 2)
        self.btn_color2 = QtWidgets.QPushButton("#0A84FF")
        self.btn_color2.setMinimumHeight(26)
        self.btn_color2.clicked.connect(lambda: self._pick_audio_color(2))
        cp.addWidget(self.btn_color2, 1, 3)
        cp.setColumnStretch(1, 1)
        left.addWidget(self.color_panel)

        self.page_stack = QtWidgets.QStackedWidget()
        self.page_split = QtWidgets.QWidget()
        ps = QtWidgets.QVBoxLayout(self.page_split)
        ps.setContentsMargins(0, 0, 0, 0)
        ps.setSpacing(4)
        row_a = QtWidgets.QHBoxLayout()
        row_a.setSpacing(4)
        self.lbl_title = QtWidgets.QLabel("▤ 标题")
        row_a.addWidget(self.lbl_title)
        self.ed_title = QtWidgets.QLineEdit()
        self.ed_title.setMaxLength(24)
        self.ed_title.setFixedWidth(110)
        self.ed_title.textChanged.connect(self._on_user_change)
        row_a.addWidget(self.ed_title)
        self.lbl_refresh = QtWidgets.QLabel("⟲ 刷新")
        row_a.addWidget(self.lbl_refresh)
        self.sp_refresh = QtWidgets.QDoubleSpinBox()
        self.sp_refresh.setRange(0.2, 10.0)
        self.sp_refresh.setSingleStep(0.1)
        self.sp_refresh.valueChanged.connect(self._on_user_change)
        row_a.addWidget(self.sp_refresh)
        row_a.addStretch(1)
        ps.addLayout(row_a)
        row_a2 = QtWidgets.QHBoxLayout()
        row_a2.setSpacing(4)
        self.lbl_left = QtWidgets.QLabel("▭ 桌面")
        row_a2.addWidget(self.lbl_left)
        self.sp_left = QtWidgets.QDoubleSpinBox()
        self.sp_left.setRange(0.3, 0.9)
        self.sp_left.setSingleStep(0.01)
        self.sp_left.setDecimals(3)
        self.sp_left.valueChanged.connect(self._on_user_change)
        row_a2.addWidget(self.sp_left)
        self.lbl_monitor = QtWidgets.QLabel("▣ 显示器")
        row_a2.addWidget(self.lbl_monitor)
        self.sp_monitor = QtWidgets.QSpinBox()
        self.sp_monitor.setRange(1, 16)
        self.sp_monitor.valueChanged.connect(self._on_user_change)
        row_a2.addWidget(self.sp_monitor)
        row_a2.addStretch(1)
        ps.addLayout(row_a2)

        self.panel_items = QtWidgets.QGroupBox("▦ 监控项")
        pi_lay = QtWidgets.QVBoxLayout(self.panel_items)
        pi_lay.setContentsMargins(8, 14, 8, 8)
        pi_lay.setSpacing(4)
        self.table = QtWidgets.QTableWidget(0, 4)
        self.table.setHorizontalHeaderLabels(["显示", "标题", "颜色", "监控项"])
        self.table.horizontalHeader().setStretchLastSection(True)
        self.table.setColumnWidth(0, 44)
        self.table.setColumnWidth(1, 110)
        self.table.setColumnWidth(2, 60)
        self.table.verticalHeader().setVisible(False)
        self.table.setSelectionBehavior(QtWidgets.QAbstractItemView.SelectRows)
        self.table.setSelectionMode(QtWidgets.QAbstractItemView.SingleSelection)
        self.table.itemChanged.connect(self._on_item_changed)
        pi_lay.addWidget(self.table, 1)

        row_btns = QtWidgets.QHBoxLayout()
        row_btns.setSpacing(4)
        self.btn_up = QtWidgets.QPushButton("上移")
        self.btn_down = QtWidgets.QPushButton("下移")
        self.btn_reset = QtWidgets.QPushButton("重置")
        self._set_btn_icon(self.btn_up, QtWidgets.QStyle.SP_ArrowUp)
        self._set_btn_icon(self.btn_down, QtWidgets.QStyle.SP_ArrowDown)
        self._set_btn_icon(self.btn_reset, QtWidgets.QStyle.SP_BrowserReload)
        self.btn_up.clicked.connect(lambda: self._move_row(-1))
        self.btn_down.clicked.connect(lambda: self._move_row(1))
        self.btn_reset.clicked.connect(self._reset_default)
        row_btns.addWidget(self.btn_up)
        row_btns.addWidget(self.btn_down)
        row_btns.addWidget(self.btn_reset)
        row_btns.addStretch(1)
        pi_lay.addLayout(row_btns)
        ps.addWidget(self.panel_items, 1)
        self.page_stack.addWidget(self.page_split)

        # 整屏频谱页（配色面板在页签下方共享区显示）
        self.page_spectrum = QtWidgets.QWidget()
        sps = QtWidgets.QVBoxLayout(self.page_spectrum)
        sps.setContentsMargins(0, 0, 0, 0)
        sps.addStretch(1)
        self.page_stack.addWidget(self.page_spectrum)

        # 音量拾音灯页：样式子选项 分格/不分格
        self.page_volume = QtWidgets.QWidget()
        pv = QtWidgets.QHBoxLayout(self.page_volume)
        pv.setContentsMargins(0, 0, 0, 0)
        pv.setSpacing(4)
        self.lbl_volume_style = QtWidgets.QLabel("▦ 样式")
        pv.addWidget(self.lbl_volume_style)
        self.cb_volume_style = QtWidgets.QComboBox()
        self.cb_volume_style.addItem("分格", "volgrid")
        self.cb_volume_style.addItem("不分格", "volume_cubes")
        self._fit_combo(self.cb_volume_style)
        self.cb_volume_style.currentIndexChanged.connect(self._on_volume_style_changed)
        pv.addWidget(self.cb_volume_style)
        pv.addStretch(1)
        self.page_stack.addWidget(self.page_volume)

        # 歌词显示页
        self.page_lyrics = QtWidgets.QWidget()
        gl = QtWidgets.QGridLayout(self.page_lyrics)
        gl.setContentsMargins(0, 0, 0, 0)
        gl.setSpacing(4)
        gl.addWidget(QtWidgets.QLabel("▥ 字体"), 0, 0)
        self.cb_lyrics_font = QtWidgets.QComboBox()
        self._fill_lyrics_fonts()
        self._fit_combo(self.cb_lyrics_font, cap=200)
        self.cb_lyrics_font.currentIndexChanged.connect(self._on_user_change)
        gl.addWidget(self.cb_lyrics_font, 0, 1, 1, 2)
        gl.addWidget(QtWidgets.QLabel("⇕ 字号"), 0, 3)
        self.sp_lyrics_size = QtWidgets.QSpinBox()
        self.sp_lyrics_size.setRange(24, 96)
        self.sp_lyrics_size.setSingleStep(2)
        self.sp_lyrics_size.setSuffix(" px")
        self.sp_lyrics_size.valueChanged.connect(self._on_user_change)
        gl.addWidget(self.sp_lyrics_size, 0, 4)
        gl.addWidget(QtWidgets.QLabel("⇄ 歌词源"), 1, 0)
        self.cb_lyrics_source = QtWidgets.QComboBox()
        self.cb_lyrics_source.addItem("网易云", "netease")
        self.cb_lyrics_source.addItem("LRCLIB", "lrclib")
        self.cb_lyrics_source.addItem("本地", "local")
        self._fit_combo(self.cb_lyrics_source)
        self.cb_lyrics_source.currentIndexChanged.connect(self._on_user_change)
        gl.addWidget(self.cb_lyrics_source, 1, 1, 1, 2)
        self.chk_lyrics_cover = QtWidgets.QCheckBox("封面")
        self.chk_lyrics_cover.setChecked(True)
        self.chk_lyrics_cover.toggled.connect(self._on_user_change)
        gl.addWidget(self.chk_lyrics_cover, 1, 3, 1, 2)
        self.chk_lyrics_online = QtWidgets.QCheckBox("在线歌词")
        self.chk_lyrics_online.setChecked(True)
        self.chk_lyrics_online.toggled.connect(self._on_user_change)
        gl.addWidget(self.chk_lyrics_online, 2, 0, 1, 2)
        self.chk_touch_enabled = QtWidgets.QCheckBox("触摸")
        self.chk_touch_enabled.setChecked(True)
        self.chk_touch_enabled.toggled.connect(self._on_user_change)
        gl.addWidget(self.chk_touch_enabled, 2, 2)
        self.chk_touch_seek = QtWidgets.QCheckBox("滑词")
        self.chk_touch_seek.setChecked(True)
        self.chk_touch_seek.toggled.connect(self._on_user_change)
        gl.addWidget(self.chk_touch_seek, 2, 3, 1, 2)
        self.page_stack.addWidget(self.page_lyrics)

        # 媒体播放页（R18）：选择文件 / 重置裁切；右侧为 CropPreviewWidget 裁切预览
        self.page_media = QtWidgets.QWidget()
        pm = QtWidgets.QVBoxLayout(self.page_media)
        pm.setContentsMargins(0, 0, 0, 0)
        pm.setSpacing(4)
        mrow1 = QtWidgets.QHBoxLayout()
        mrow1.setSpacing(4)
        self.lbl_media_file = QtWidgets.QLabel("▤ 文件")
        mrow1.addWidget(self.lbl_media_file)
        self.btn_media_pick = QtWidgets.QPushButton("选择文件")
        self._set_btn_icon(self.btn_media_pick, QtWidgets.QStyle.SP_DirOpenIcon)
        self.btn_media_pick.clicked.connect(self._pick_media_file)
        mrow1.addWidget(self.btn_media_pick)
        self.lbl_media_path = QtWidgets.QLabel("未选择")
        self.lbl_media_path.setMinimumWidth(180)
        self.lbl_media_path.setStyleSheet("color:#9fb6d4;")
        mrow1.addWidget(self.lbl_media_path, 1)
        pm.addLayout(mrow1)
        mrow2 = QtWidgets.QHBoxLayout()
        mrow2.setSpacing(4)
        self.btn_media_reset = QtWidgets.QPushButton("重置裁切")
        self._set_btn_icon(self.btn_media_reset, QtWidgets.QStyle.SP_BrowserReload)
        self.btn_media_reset.clicked.connect(self._reset_media_crop)
        mrow2.addWidget(self.btn_media_reset)
        self.lbl_media_crop = QtWidgets.QLabel("◱ 50% · 50% · 100%")
        self.lbl_media_crop.setStyleSheet("color:#9fb6d4;")
        mrow2.addWidget(self.lbl_media_crop)
        mrow2.addStretch(1)
        pm.addLayout(mrow2)
        pm.addStretch(1)
        self.page_stack.addWidget(self.page_media)

        # 大屏时钟页（R27）：两行布局（样式/字体一行，勾选一行，时间颜色一行，不挤爆窗口）
        self.page_clock = QtWidgets.QWidget()
        pc = QtWidgets.QGridLayout(self.page_clock)
        pc.setContentsMargins(0, 0, 0, 0)
        pc.setSpacing(4)
        pc.addWidget(QtWidgets.QLabel("样式"), 0, 0)
        self.cb_clock_style = QtWidgets.QComboBox()
        for key, label in CLOCK_STYLE_LABELS:
            self.cb_clock_style.addItem(label, key)
        self.cb_clock_style.currentIndexChanged.connect(self._on_user_change)
        pc.addWidget(self.cb_clock_style, 0, 1)
        pc.addWidget(QtWidgets.QLabel("字体"), 0, 2)
        self.cb_clock_font = QtWidgets.QComboBox()
        for key, label in CLOCK_FONT_LABELS:
            self.cb_clock_font.addItem(label, key)
        self.cb_clock_font.currentIndexChanged.connect(self._on_user_change)
        pc.addWidget(self.cb_clock_font, 0, 3)
        row_checks = QtWidgets.QHBoxLayout()
        row_checks.setSpacing(8)
        self.chk_clock_24h = QtWidgets.QCheckBox("24 小时制")
        self.chk_clock_24h.setChecked(True)
        self.chk_clock_24h.toggled.connect(self._on_user_change)
        row_checks.addWidget(self.chk_clock_24h)
        self.chk_clock_show_seconds = QtWidgets.QCheckBox("显示秒")
        self.chk_clock_show_seconds.setChecked(True)
        self.chk_clock_show_seconds.toggled.connect(self._on_user_change)
        row_checks.addWidget(self.chk_clock_show_seconds)
        self.chk_clock_show_date = QtWidgets.QCheckBox("显示日期")
        self.chk_clock_show_date.setChecked(False)   # R27：默认不显示日期
        self.chk_clock_show_date.toggled.connect(self._on_user_change)
        row_checks.addWidget(self.chk_clock_show_date)
        row_checks.addStretch(1)
        pc.addLayout(row_checks, 1, 0, 1, 4)
        pc.addWidget(QtWidgets.QLabel("◐ 时间颜色"), 2, 0)
        self.btn_clock_color = QtWidgets.QPushButton("#0A84FF")
        self.btn_clock_color.setMinimumHeight(26)
        self.btn_clock_color.setMinimumWidth(96)
        self.btn_clock_color.clicked.connect(self._pick_clock_color)
        pc.addWidget(self.btn_clock_color, 2, 1)
        pc.setColumnStretch(3, 1)
        self.page_stack.addWidget(self.page_clock)

        # 打字仪表盘页（R30/R32）：样式下拉 + 配色下拉（预设主题）+ 隐私/使用说明
        self.page_typing = QtWidgets.QWidget()
        pt = QtWidgets.QGridLayout(self.page_typing)
        pt.setContentsMargins(0, 0, 0, 0)
        pt.setSpacing(4)
        pt.addWidget(QtWidgets.QLabel("样式"), 0, 0)
        self.cb_typing_style = QtWidgets.QComboBox()
        for key, label in _typing_style_labels():
            self.cb_typing_style.addItem(label, key)
        self.cb_typing_style.currentIndexChanged.connect(self._on_typing_style_changed)
        pt.addWidget(self.cb_typing_style, 0, 1)
        self._fit_combo(self.cb_typing_style)
        pt.addWidget(QtWidgets.QLabel("配色"), 1, 0)
        self.cb_typing_palette = QtWidgets.QComboBox()
        for key, label in _typing_palette_labels():
            self.cb_typing_palette.addItem(label, key)
        self.cb_typing_palette.currentIndexChanged.connect(
            self._on_typing_palette_changed)
        pt.addWidget(self.cb_typing_palette, 1, 1)
        self._fit_combo(self.cb_typing_palette)
        pt.setColumnStretch(1, 1)
        lbl_typing_note = QtWidgets.QLabel(
            "实时显示键盘按键，仅本机内存统计，不记录不联网；中文输入法组合键不显示")
        lbl_typing_note.setStyleSheet("color:#9fb6d4;")
        lbl_typing_note.setWordWrap(True)
        pt.addWidget(lbl_typing_note, 2, 0, 1, 2)
        self.page_stack.addWidget(self.page_typing)

        # 兼容旧属性别名（不在新结构中的旧标志）
        self.grp_lyrics = self.page_lyrics
        self.grp_audio = None
        self.cb_style = None
        self.cb_mode = None

        left.addWidget(self.page_stack, 1)
        body.addLayout(left, 3)

        right = QtWidgets.QVBoxLayout()
        right.setContentsMargins(0, 0, 0, 0)
        right.setSpacing(4)
        self.lbl_preview_title = QtWidgets.QLabel("预览")
        right.addWidget(self.lbl_preview_title)
        self.lbl_preview = QtWidgets.QLabel("预览")
        self.lbl_preview.setFixedSize(640, 240)
        self.lbl_preview.setAlignment(QtCore.Qt.AlignCenter)
        self.lbl_preview.setStyleSheet(
            "background:#14181f;color:#96c8ff;border:1px solid #2c3a4e;"
            "border-radius:8px;")
        right.addWidget(self.lbl_preview)
        self.crop_widget = CropPreviewWidget()
        self.crop_widget.crop_changed.connect(self._on_crop_changed)
        self.crop_widget.setVisible(False)
        right.addWidget(self.crop_widget)
        right.addStretch(1)
        body.addLayout(right, 2)
        root.addLayout(body, 1)

        # ── 底部：操作按钮 + 状态 ─────────────────────────────────────
        bottom = QtWidgets.QHBoxLayout()
        bottom.setSpacing(6)
        self.btn_save = QtWidgets.QPushButton("保存")
        self.btn_preview = QtWidgets.QPushButton("预览")
        self.btn_repair = QtWidgets.QPushButton("修复副屏")
        self.btn_repair.setMinimumWidth(90)
        self.btn_repair.setVisible(False)
        self.btn_stream = QtWidgets.QPushButton("推流")
        self.btn_stream.setMinimumWidth(90)
        self._set_btn_icon(self.btn_save, QtWidgets.QStyle.SP_DialogSaveButton)
        self._set_btn_icon(self.btn_preview,
                           QtWidgets.QStyle.SP_FileDialogDetailedView)
        self._set_btn_icon(self.btn_repair, QtWidgets.QStyle.SP_BrowserReload)
        self._set_btn_icon(self.btn_stream, QtWidgets.QStyle.SP_MediaPlay)
        self.btn_save.clicked.connect(self.save_current)
        self.btn_preview.clicked.connect(self.generate_preview)
        self.btn_repair.clicked.connect(self.repair_device_clicked)
        self.btn_stream.clicked.connect(self.toggle_stream)
        bottom.addWidget(self.btn_save)
        bottom.addWidget(self.btn_preview)
        bottom.addStretch(1)
        bottom.addWidget(self.btn_repair)
        bottom.addWidget(self.btn_stream)
        root.addLayout(bottom)

        self.lbl_status = QtWidgets.QLabel("就绪")
        self.lbl_status.setStyleSheet("color:#96c8ff;")
        self.lbl_status.setWordWrap(True)
        root.addWidget(self.lbl_status)

        self._load_into_widgets()
        # R23：上次异常退出（崩溃/硬关机/关机时正在推流）→ 状态栏提示并清理残留标记
        stale_found = False
        try:
            stale_found = _check_stale_stream_lock()
            if stale_found:
                self._startup_warning = SHUTDOWN_STALE_MSG
                self._status(SHUTDOWN_STALE_MSG)
        except Exception as exc:
            _log_exc("SHUTDOWN_ERROR", exc)
        # R23c：APP_START 生命周期日志（含 stale_lock=found/not_found）
        try:
            frozen = bool(getattr(sys, "frozen", False))
            exe_mtime = "-"
            exe_size = "-"
            if frozen:
                try:
                    st = os.stat(sys.executable)
                    exe_mtime = "%.3f" % st.st_mtime
                    exe_size = str(st.st_size)
                except Exception:
                    pass
            lifecycle_log(
                "APP_START",
                "pid=%d frozen=%s exe=%s exe_mtime=%s exe_size=%s config=%s stale_lock=%s"
                % (os.getpid(), frozen, sys.executable, exe_mtime, exe_size,
                   str(config_path()), "found" if stale_found else "not_found"))
        except Exception as exc:
            _log_exc("SHUTDOWN_ERROR", exc)

    # ---- 小工具 ----
    def _set_btn_icon(self, btn, sp):
        try:
            btn.setIcon(self.style().standardIcon(sp))
            btn.setIconSize(QtCore.QSize(13, 13))
        except Exception:
            pass

    def _fit_combo(self, cb, cap=None):
        """按最长 item 文本计算下拉框最小宽度，防止真实窗口布局把它压成单字（R16 Bug-01）。"""
        try:
            cb.setSizeAdjustPolicy(QtWidgets.QComboBox.AdjustToContents)
            fm = cb.fontMetrics()
            tw = max([fm.horizontalAdvance(cb.itemText(i)) for i in range(cb.count())] or [0])
            w = max(64, tw + 44)
            if cap is not None:
                w = min(w, int(cap))
            cb.setMinimumWidth(int(w))
            cb.setSizePolicy(QtWidgets.QSizePolicy.Minimum, QtWidgets.QSizePolicy.Fixed)
        except Exception:
            pass

    # ---- 页签 / 模式映射 ----
    def _volume_style_value(self) -> str:
        v = self.cb_volume_style.currentData()
        return v if v in ("volgrid", "volume_cubes") else (
            "volume_cubes" if self.cb_volume_style.currentIndex() == 1 else "volgrid")

    def _is_media_index(self, idx: int) -> bool:
        """R26：显式按页签名判断媒体页（避免新增第 6 页后 len(TAB_NAMES)-1 错位）。"""
        return 0 <= int(idx) < len(self.TAB_NAMES) and self.TAB_NAMES[int(idx)] == "媒体播放"

    def _on_tab_changed(self, idx: int = -1):
        self._apply_tab_ui()
        i = self.tab_bar.currentIndex()
        if 0 <= i < len(self.TAB_NAMES):
            self._status("模式：%s" % self.TAB_NAMES[i])
        if not self._loading:
            # R24：页签/触摸切模式是离散操作，立即生效（不再等 350ms 防抖）
            self._on_discrete_change()

    def _apply_tab_ui(self):
        i = max(0, min(len(self.TAB_NAMES) - 1, self.tab_bar.currentIndex()))
        try:
            self.page_stack.setCurrentIndex(i)
        except Exception:
            pass
        # 记住最近一次非媒体模式对应的 audio_style（媒体页不改写 audio_style）
        try:
            if i == 1:
                self._split_style = "spectrum"
            elif i == 2:
                self._split_style = self._volume_style_value()
            elif i == 3:
                self._split_style = "lyrics"
        except Exception:
            pass
        is_media = self._is_media_index(i)
        self.color_panel.setVisible(i in (1, 2))
        try:
            self.lbl_preview.setVisible(not is_media)
            self.crop_widget.setVisible(is_media)
        except Exception:
            pass
        self.lbl_preview_title.setText("裁切预览" if is_media else "预览")
        if is_media:
            self._sync_crop_source()

    def _on_auto_idle_toggled(self, checked: bool):
        try:
            self.sp_idle_fps.setEnabled(bool(checked))
        except Exception:
            pass
        self._on_user_change()

    # ---- 配置 <-> 控件 ----
    def _load_into_widgets(self):
        self._loading = True
        try:
            c = normalize(self.cfg)
            self.cfg = c
            self.ed_title.setText(c["title"])
            self.cb_rotate.setCurrentText(str(c.get("rotate", "cw")))
            self.sp_fps.setValue(float(c["fps"]))
            # R28：静止自动降帧回显（blockSignals 防抖）
            self.chk_auto_idle.blockSignals(True)
            self.sp_idle_fps.blockSignals(True)
            try:
                auto_idle = bool(c.get("auto_idle", True))
                self.chk_auto_idle.setChecked(auto_idle)
                self.sp_idle_fps.setValue(
                    max(1, min(15, int(round(float(c.get("idle_fps", 5.0)))))))
                self.sp_idle_fps.setEnabled(auto_idle)
            finally:
                self.chk_auto_idle.blockSignals(False)
                self.sp_idle_fps.blockSignals(False)
            self.sp_refresh.setValue(float(c["refresh"]))
            self.sp_left.setValue(float(c["left_ratio"]))
            self.sp_monitor.setValue(int(c["monitor"]))
            self.cb_audio.setCurrentIndex(1 if c.get("audio_source") == "mic" else 0)
            sat_pct = int(round(float(c.get("saturation", 0.15)) * 100.0))
            sat_pct = max(0, min(50, sat_pct))
            self.sl_saturation.setValue(sat_pct)
            self.lbl_sat_val.setText("%+d%%" % sat_pct)
            pal_idx = {"single": 0, "gradient": 1, "rainbow": 2}.get(
                c.get("audio_palette"), 0)
            self.cb_palette.blockSignals(True)
            self.cb_palette.setCurrentIndex(pal_idx)
            self.cb_palette.blockSignals(False)
            self._audio_color = normalize_color(c.get("audio_color"), "#FF375F")
            self._audio_color2 = normalize_color(c.get("audio_color2"), "#0A84FF")
            self._style_color_btn(self.btn_color1, self._audio_color)
            self._style_color_btn(self.btn_color2, self._audio_color2)
            self.chk_flow.setChecked(bool(c.get("audio_rainbow_flow", True)))
            self._update_palette_widgets()
            fkey = c.get("lyrics_font") or "auto"
            fi = self.cb_lyrics_font.findData(fkey)
            self.cb_lyrics_font.setCurrentIndex(fi if fi >= 0 else 0)
            try:
                self.sp_lyrics_size.setValue(int(c.get("lyrics_size", 52)))
            except (TypeError, ValueError):
                self.sp_lyrics_size.setValue(52)
            self.chk_lyrics_online.setChecked(bool(c.get("lyrics_online", True)))
            src = str(c.get("lyrics_source") or "netease")
            si = self.cb_lyrics_source.findData(src)
            self.cb_lyrics_source.setCurrentIndex(si if si >= 0 else 0)
            self.chk_lyrics_cover.setChecked(str(c.get("lyrics_cover", "on")).lower() != "off")
            self.chk_touch_enabled.setChecked(str(c.get("touch_enabled", "on")).lower() != "off")
            self.chk_touch_seek.setChecked(str(c.get("touch_seek", "on")).lower() != "off")
            # R27 大屏时钟配置回显（blockSignals 防止加载时触发保存/重推）
            clock_widgets = (self.cb_clock_style, self.cb_clock_font,
                             self.chk_clock_24h, self.chk_clock_show_seconds,
                             self.chk_clock_show_date)
            for wdg in clock_widgets:
                wdg.blockSignals(True)
            try:
                si = self.cb_clock_style.findData(str(c.get("clock_style") or "classic"))
                self.cb_clock_style.setCurrentIndex(si if si >= 0 else 0)
                fi = self.cb_clock_font.findData(str(c.get("clock_font") or "auto"))
                self.cb_clock_font.setCurrentIndex(fi if fi >= 0 else 0)
                self.chk_clock_24h.setChecked(bool(c.get("clock_24h", True)))
                self.chk_clock_show_seconds.setChecked(
                    bool(c.get("clock_show_seconds", True)))
                self.chk_clock_show_date.setChecked(
                    bool(c.get("clock_show_date", False)))
            finally:
                for wdg in clock_widgets:
                    wdg.blockSignals(False)
            self._clock_color = normalize_color(c.get("clock_color"), "#0A84FF")
            self._style_color_btn(self.btn_clock_color, self._clock_color)
            # R30/R32 打字仪表盘样式/配色回显（blockSignals 防止加载时触发保存/重推）
            try:
                self.cb_typing_style.blockSignals(True)
                ti = self.cb_typing_style.findData(str(c.get("typing_style") or "neon"))
                self.cb_typing_style.setCurrentIndex(ti if ti >= 0 else 0)
            finally:
                self.cb_typing_style.blockSignals(False)
            try:
                self.cb_typing_palette.blockSignals(True)
                pi = self.cb_typing_palette.findData(str(c.get("typing_palette") or "cyber"))
                self.cb_typing_palette.setCurrentIndex(pi if pi >= 0 else 0)
            finally:
                self.cb_typing_palette.blockSignals(False)
            # R19：开机自启勾选状态以注册表为唯一真值（blockSignals 避免触发写回）
            self.chk_autostart.blockSignals(True)
            try:
                self.chk_autostart.setChecked(bool(autostart.is_enabled()))
            except Exception:
                self.chk_autostart.setChecked(False)
            finally:
                self.chk_autostart.blockSignals(False)
            self._fill_table()
            # 配置 → 页签 / 音量样式子选项映射（R26：6 页；media=4，clock=5）
            style = c.get("audio_style")
            if style not in ("spectrum", "volume_cubes", "lyrics", "volgrid"):
                style = "spectrum"
            self._split_style = style
            if c.get("view_mode") == "typing":
                tab = 6
            elif c.get("view_mode") == "clock":
                tab = 5
            elif c.get("view_mode") == "media":
                tab = 4
            elif c.get("view_mode") == "split":
                tab = 0
            elif style == "spectrum":
                tab = 1
            elif style == "lyrics":
                tab = 3
            else:
                tab = 2
            vs = style if style in ("volgrid", "volume_cubes") else "volgrid"
            vi = self.cb_volume_style.findData(vs)
            self.cb_volume_style.blockSignals(True)
            self.cb_volume_style.setCurrentIndex(vi if vi >= 0 else 0)
            self.cb_volume_style.blockSignals(False)
            self.tab_bar.blockSignals(True)
            self.tab_bar.setCurrentIndex(tab)
            self.tab_bar.blockSignals(False)
            self._update_media_labels()
            self._apply_tab_ui()
        finally:
            self._loading = False

    def _collect(self) -> dict:
        c = normalize(self.cfg)
        c["title"] = self.ed_title.text().strip() or "WorkBuddy"
        c["rotate"] = self.cb_rotate.currentText()
        c["fps"] = float(self.sp_fps.value())
        c["auto_idle"] = bool(self.chk_auto_idle.isChecked())
        c["idle_fps"] = float(self.sp_idle_fps.value())
        c["refresh"] = float(self.sp_refresh.value())
        c["left_ratio"] = float(self.sp_left.value())
        c["monitor"] = int(self.sp_monitor.value())
        c["audio_source"] = self.cb_audio.currentData() or (
            "mic" if self.cb_audio.currentIndex() == 1 else "loopback")
        c["audio_palette"] = ("single", "gradient", "rainbow")[
            max(0, min(2, self.cb_palette.currentIndex()))]
        c["audio_color"] = normalize_color(self._audio_color, "#FF375F")
        c["audio_color2"] = normalize_color(self._audio_color2, "#0A84FF")
        c["audio_rainbow_flow"] = bool(self.chk_flow.isChecked())
        c["saturation"] = round(max(0, min(50, int(self.sl_saturation.value()))) / 100.0, 3)
        # R17/R18 页签 → view_mode / audio_style（唯一真值来源：当前页签 + 音量页样式子选项）
        tab = max(0, min(len(self.TAB_NAMES) - 1, self.tab_bar.currentIndex()))
        if tab == 0:
            c["view_mode"] = "split"
            st = self._split_style if self._split_style in (
                "spectrum", "volume_cubes", "lyrics", "volgrid") else "spectrum"
            c["audio_style"] = st
        elif tab == 1:
            c["view_mode"] = "full_audio"
            c["audio_style"] = "spectrum"
        elif tab == 2:
            c["view_mode"] = "full_audio"
            c["audio_style"] = self._volume_style_value()
        elif tab == 3:
            c["view_mode"] = "full_audio"
            c["audio_style"] = "lyrics"
        elif tab == 4:
            # R18 媒体播放：不改写 audio_style（保留进入媒体页前/加载配置时的原值）
            c["view_mode"] = "media"
            st = self._split_style if self._split_style in (
                "spectrum", "volume_cubes", "lyrics", "volgrid") else "spectrum"
            c["audio_style"] = st
        elif tab == 5:
            # R26 大屏时钟：不改写 audio_style（保留进入时钟页前的原值）
            c["view_mode"] = "clock"
            st = self._split_style if self._split_style in (
                "spectrum", "volume_cubes", "lyrics", "volgrid") else "spectrum"
            c["audio_style"] = st
        elif tab == 6:
            # R30 打字仪表盘：不改写 audio_style（保留进入打字页前的原值）
            c["view_mode"] = "typing"
            st = self._split_style if self._split_style in (
                "spectrum", "volume_cubes", "lyrics", "volgrid") else "spectrum"
            c["audio_style"] = st
            # 样式/配色下拉立即生效（当前值）
            try:
                c["typing_style"] = str(self.cb_typing_style.currentData() or "neon")
            except Exception:
                pass
            try:
                c["typing_palette"] = str(self.cb_typing_palette.currentData() or "cyber")
            except Exception:
                pass
        else:
            c["view_mode"] = "media"
        # 媒体裁切草稿（与 CropPreviewWidget 实时同步到 self.cfg）
        try:
            c["media_path"] = str(self.cfg.get("media_path") or "")
            c["media_crop_x"] = float(self.cfg.get("media_crop_x", 0.5))
            c["media_crop_y"] = float(self.cfg.get("media_crop_y", 0.5))
            c["media_crop_scale"] = float(self.cfg.get("media_crop_scale", 1.0))
        except Exception:
            pass
        fkey = self.cb_lyrics_font.currentData()
        c["lyrics_font"] = str(fkey or "auto")
        c["lyrics_size"] = int(self.sp_lyrics_size.value())
        c["lyrics_online"] = bool(self.chk_lyrics_online.isChecked())
        c["lyrics_source"] = str(self.cb_lyrics_source.currentData() or "netease")
        c["lyrics_cover"] = "on" if self.chk_lyrics_cover.isChecked() else "off"
        c["touch_enabled"] = "on" if self.chk_touch_enabled.isChecked() else "off"
        c["touch_seek"] = "on" if self.chk_touch_seek.isChecked() else "off"
        # R27 大屏时钟配置（样式/字体/开关/颜色）
        c["clock_24h"] = bool(self.chk_clock_24h.isChecked())
        c["clock_show_seconds"] = bool(self.chk_clock_show_seconds.isChecked())
        c["clock_show_date"] = bool(self.chk_clock_show_date.isChecked())
        c["clock_style"] = str(self.cb_clock_style.currentData() or "classic")
        c["clock_font"] = str(self.cb_clock_font.currentData() or "auto")
        c["clock_color"] = normalize_color(self._clock_color, "#0A84FF")
        return normalize(c)

    def _fill_lyrics_fonts(self):
        self.cb_lyrics_font.clear()
        fonts = []
        try:
            from vkm03.lyrics import available_fonts
            fonts = available_fonts()
        except Exception:
            fonts = []
        if fonts:
            for f in fonts:
                self.cb_lyrics_font.addItem(f["label"], f["key"])
        else:
            self.cb_lyrics_font.addItem("默认字体", "auto")

    def _update_palette_widgets(self):
        pal = ("single", "gradient", "rainbow")[
            max(0, min(2, self.cb_palette.currentIndex()))]
        self.btn_color1.setEnabled(pal in ("single", "gradient"))
        self.btn_color2.setEnabled(pal == "gradient")
        self.chk_flow.setEnabled(pal == "rainbow")

    def _on_palette_changed(self, *_args):
        self._update_palette_widgets()
        self._on_user_change()

    def _on_volume_style_changed(self, *_args):
        if self._loading:
            return
        self._split_style = self._volume_style_value()
        try:
            self.setFocus()
        except Exception:
            pass
        self._status("音量样式：%s" % ("分格" if self._volume_style_value() == "volgrid" else "不分格"))
        self._on_user_change()

    # ---- R18 媒体播放页 ----
    def _sync_crop_source(self):
        """把当前媒体配置同步给裁切预览控件（同文件同 mtime 不重抽帧）。"""
        try:
            c = self.cfg or {}
            path = str(c.get("media_path") or "")
            crop = (float(c.get("media_crop_x", 0.5)),
                    float(c.get("media_crop_y", 0.5)),
                    float(c.get("media_crop_scale", 1.0)))
            self.crop_widget.set_source(path, crop)
            self._update_media_labels()
        except Exception:
            pass

    def _update_media_labels(self):
        try:
            path = str(self.cfg.get("media_path") or "")
            if not path:
                self.lbl_media_path.setText("未选择")
                self.lbl_media_path.setToolTip("")
            else:
                name = os.path.basename(path) or path
                fm = self.lbl_media_path.fontMetrics()
                self.lbl_media_path.setText(fm.elidedText(name, QtCore.Qt.ElideMiddle, 240))
                self.lbl_media_path.setToolTip(path)
            cx = float(self.cfg.get("media_crop_x", 0.5))
            cy = float(self.cfg.get("media_crop_y", 0.5))
            sc = float(self.cfg.get("media_crop_scale", 1.0))
            self.lbl_media_crop.setText("◱ %d%% · %d%% · %d%%"
                                        % (round(cx * 100), round(cy * 100), round(sc * 100)))
        except Exception:
            pass

    def _pick_media_file(self):
        from PySide6.QtWidgets import QFileDialog
        cur = str(self.cfg.get("media_path") or "")
        start = os.path.dirname(cur) if cur and os.path.isdir(os.path.dirname(cur)) else str(Path.home())
        filt = ("媒体文件 (*.jpg *.jpeg *.png *.webp *.bmp *.gif *.mp4 *.mkv *.mov *.avi "
                "*.webm *.m4v *.ts *.flv *.wmv);;"
                "图片 (*.jpg *.jpeg *.png *.webp *.bmp *.gif);;"
                "视频 (*.mp4 *.mkv *.mov *.avi *.webm *.m4v *.ts *.flv *.wmv);;"
                "所有文件 (*)")
        try:
            path, _sel = QFileDialog.getOpenFileName(self, "选择媒体文件", start, filt)
        except Exception:
            path = ""
        if path:
            self.set_media_file(path)

    def set_media_file(self, path: str):
        """设置媒体文件：更新路径、裁切重置默认 (0.5,0.5,1.0)、立即刷新预览并触发自动重推。"""
        path = str(path or "").strip()
        if not path:
            return
        self.cfg["media_path"] = path
        self.cfg["media_crop_x"] = 0.5
        self.cfg["media_crop_y"] = 0.5
        self.cfg["media_crop_scale"] = 1.0
        try:
            self.crop_widget.set_source(path, (0.5, 0.5, 1.0))
        except Exception:
            pass
        self._update_media_labels()
        self._status("媒体：%s" % os.path.basename(path))
        self._on_user_change()

    def _reset_media_crop(self):
        try:
            self.cfg["media_crop_x"] = 0.5
            self.cfg["media_crop_y"] = 0.5
            self.cfg["media_crop_scale"] = 1.0
            self.crop_widget.set_crop(0.5, 0.5, 1.0)
        except Exception:
            pass
        self._update_media_labels()
        self._status("裁切已重置")
        self._on_user_change()

    def _on_crop_changed(self, cx: float, cy: float, scale: float):
        """裁切框拖拽/缩放回调：更新 cfg 草稿 + 触发防抖自动重推（预览已由控件实时重绘）。"""
        if getattr(self, "_loading", False):
            return
        try:
            self.cfg["media_crop_x"] = round(float(cx), 4)
            self.cfg["media_crop_y"] = round(float(cy), 4)
            self.cfg["media_crop_scale"] = round(float(scale), 4)
        except (TypeError, ValueError):
            return
        self._update_media_labels()
        self._on_user_change()

    def _on_saturation_changed(self, value: int):
        self.lbl_sat_val.setText("%+d%%" % int(value))
        self._on_user_change()

    @classmethod
    def _style_color_btn(cls, btn, hex_color: str):
        btn.setText(hex_color)
        btn.setStyleSheet(
            "background:%s;color:%s;border:1px solid #ffffff55;"
            "border-radius:5px;font-size:11px;"
            % (hex_color, "#0b1220" if cls._is_light(hex_color) else "#ffffff"))

    def _pick_audio_color(self, which: int):
        from PySide6.QtWidgets import QColorDialog
        cur_hex = self._audio_color if which == 1 else self._audio_color2
        color = QColorDialog.getColor(
            QtGui.QColor(cur_hex), self, "主色" if which == 1 else "辅色")
        if color.isValid():
            val = color.name().upper()
            if which == 1:
                self._audio_color = val
                self._style_color_btn(self.btn_color1, val)
                self._status("主色 %s" % val)
            else:
                self._audio_color2 = val
                self._style_color_btn(self.btn_color2, val)
                self._status("辅色 %s" % val)
            self._on_user_change()

    def _pick_clock_color(self):
        from PySide6.QtWidgets import QColorDialog
        color = QColorDialog.getColor(QtGui.QColor(self._clock_color), self, "时间颜色")
        if color.isValid():
            self._clock_color = color.name().upper()
            self._style_color_btn(self.btn_clock_color, self._clock_color)
            self._status("时间颜色 %s" % self._clock_color)
            self._on_user_change()

    def _fill_table(self):
        self.table.blockSignals(True)
        items = self.cfg["items"]
        self.table.setRowCount(len(items))
        for r, it in enumerate(items):
            d = ITEM_BY_ID.get(it["id"], {})
            chk = QtWidgets.QTableWidgetItem("")
            chk.setFlags(QtCore.Qt.ItemIsUserCheckable
                         | QtCore.Qt.ItemIsEnabled
                         | QtCore.Qt.ItemIsSelectable)
            chk.setCheckState(QtCore.Qt.Checked if it["visible"]
                              else QtCore.Qt.Unchecked)
            self.table.setItem(r, 0, chk)
            lbl = QtWidgets.QTableWidgetItem(it["label"])
            self.table.setItem(r, 1, lbl)
            btn = QtWidgets.QPushButton(it["color"])
            btn.setFixedHeight(24)
            btn.setStyleSheet(
                "background:%s;color:%s;border:1px solid #ffffff55;"
                "border-radius:5px;font-size:11px;"
                % (it["color"],
                   "#0b1220" if self._is_light(it["color"]) else "#ffffff"))
            btn.clicked.connect(lambda _=False, rid=it["id"]: self._pick_color(rid))
            self.table.setCellWidget(r, 2, btn)
            info = QtWidgets.QTableWidgetItem(
                "%s · %s · %s" % (it["id"], d.get("kind", "?"),
                                  d.get("section") or d.get("zone", "")))
            info.setFlags(QtCore.Qt.ItemIsEnabled | QtCore.Qt.ItemIsSelectable)
            info.setForeground(QtGui.QBrush(QtGui.QColor("#7f9cc0")))
            self.table.setItem(r, 3, info)
        self.table.blockSignals(False)

    @staticmethod
    def _is_light(hex_color: str) -> bool:
        try:
            r, g, b = (int(hex_color[i:i + 2], 16) for i in (1, 3, 5))
            return (r * 299 + g * 587 + b * 114) / 1000 > 150
        except Exception:
            return False

    def _on_item_changed(self, item):
        r, c = item.row(), item.column()
        if r < 0 or r >= len(self.cfg["items"]):
            return
        it = self.cfg["items"][r]
        if c == 0:
            it["visible"] = (item.checkState() == QtCore.Qt.Checked)
        elif c == 1:
            txt = item.text().strip()
            d = ITEM_BY_ID.get(it["id"], {})
            it["label"] = (txt or d.get("label", it["id"]))[:16]
            self.table.blockSignals(True)
            item.setText(it["label"])
            self.table.blockSignals(False)
        self._status("已改：%s" % it["label"])
        self._on_user_change()

    def _pick_color(self, item_id: str):
        from PySide6.QtWidgets import QColorDialog
        idx = next((i for i, x in enumerate(self.cfg["items"])
                    if x["id"] == item_id), None)
        if idx is None:
            return
        cur = QtGui.QColor(self.cfg["items"][idx]["color"])
        color = QColorDialog.getColor(cur, self, "选择颜色")
        if color.isValid():
            self.cfg["items"][idx]["color"] = color.name().upper()
            self._fill_table()
            self._status("颜色 %s" % self.cfg["items"][idx]["color"])
            self._on_user_change()

    def _move_row(self, delta: int):
        r = self.table.currentRow()
        items = self.cfg["items"]
        if r < 0 or not (0 <= r + delta < len(items)):
            return
        items[r], items[r + delta] = items[r + delta], items[r]
        self.cfg = self._collect()
        self._fill_table()
        self.table.selectRow(r + delta)
        self._on_user_change()

    def _reset_default(self):
        self._loading = True
        try:
            self.cfg = default_config()
            self._load_into_widgets()
        finally:
            self._loading = False
        self._status("已恢复默认")
        self._on_user_change()

    # ---- R17 配置变更 → 实时预览 + 自动（重）推流 ----
    def _current_draft_cfg(self):
        try:
            return self._collect()
        except Exception:
            return None

    def _refresh_preview_now(self):
        """把最新配置推给实时预览线程（立即唤醒渲染，不阻塞 UI）。"""
        w = self._preview_worker
        if w is None:
            return
        cfg = self._current_draft_cfg()
        if cfg is not None:
            try:
                w.set_cfg(cfg)
            except Exception:
                pass

    def _on_typing_style_changed(self, *_args):
        """R30：打字仪表盘样式切换立即写回草稿并生效（_on_user_change 即时刷新预览/推流）。"""
        if getattr(self, "_loading", False):
            return
        try:
            self.cfg["typing_style"] = str(self.cb_typing_style.currentData() or "neon")
        except Exception:
            pass
        self._on_user_change()

    def _on_typing_palette_changed(self, *_args):
        """R32：打字仪表盘配色切换立即写回草稿并生效（与样式切换同一模式）。"""
        if getattr(self, "_loading", False):
            return
        try:
            self.cfg["typing_palette"] = str(
                self.cb_typing_palette.currentData() or "cyber")
        except Exception:
            pass
        self._on_user_change()

    def _on_user_change(self, *_args):
        """任意用户配置修改：刷新预览 + 防抖自动（重）推流。加载/程序赋值不触发。"""
        if getattr(self, "_loading", False):
            return
        if not self._preview_started and self.isVisible():
            self._preview_started = True
            self._start_preview()
        try:
            on_media = self._is_media_index(self.tab_bar.currentIndex())
        except Exception:
            on_media = False
        if not on_media:
            self._refresh_preview_now()
        if getattr(self, "auto_stream_enabled", True):
            try:
                self._autostream_timer.start(self.AUTOSTREAM_DEBOUNCE_MS)
            except Exception:
                pass

    def _on_discrete_change(self):
        """R24：离散操作（页签点击/触摸横滑）立即刷新预览并触发推流（热切换），不走防抖。

        推流进行中：立即热更新（≤30ms 开始切换）；未推流时沿用原有 350ms 启动防抖。
        """
        if getattr(self, "_loading", False):
            return
        w = getattr(self, "worker", None)
        try:
            running = bool(w is not None and w.isRunning())
        except Exception:
            running = False
        if not running:
            self._on_user_change()
            return
        if not self._preview_started and self.isVisible():
            self._preview_started = True
            try:
                self._start_preview()
            except Exception:
                pass
        try:
            on_media = self._is_media_index(self.tab_bar.currentIndex())
        except Exception:
            on_media = False
        if not on_media:
            self._refresh_preview_now()
        if getattr(self, "auto_stream_enabled", True):
            try:
                self._autostream_timer.stop()
            except Exception:
                pass
            self._autostream_fire()

    def _autostream_fire(self):
        if getattr(self, "_loading", False) or not getattr(self, "auto_stream_enabled", True):
            return
        try:
            cfg = self._collect()
        except Exception as exc:
            self._status("配置无效：%s" % exc)
            return
        self.cfg = cfg
        try:
            save_config(cfg)
        except Exception:
            pass
        self._autostream_fires += 1
        self._restart_stream_with(cfg)

    # ---- R19 开机自启 ----
    def _on_autostart_toggled(self, checked: bool):
        """勾选切换 → 写/删 HKCU Run；失败回滚勾选并提示；不刷新预览/不重启推流。"""
        if getattr(self, "_loading", False):
            return
        try:
            ok, msg = autostart.enable() if checked else autostart.disable()
        except Exception as exc:
            ok, msg = False, "%s: %s" % (type(exc).__name__, exc)
        if not ok:
            self.chk_autostart.blockSignals(True)
            self.chk_autostart.setChecked(not bool(checked))
            self.chk_autostart.blockSignals(False)
            self._status("开机自启设置失败：%s" % msg)
            return
        self._status("开机自启：%s" % ("已开启" if checked else "已关闭"))

    def _autostart_fire_once(self):
        """--autostart 启动：窗口显示后自动推流一次（遵守测试钩子与 _loading 保护）。"""
        if getattr(self, "_loading", False):
            return
        if not getattr(self, "auto_stream_enabled", True):
            return
        self._autostream_fire()

    def _restart_stream_with(self, cfg: dict):
        """R24：worker 在跑时优先热更新配置；仅停止/失败/不支持的 worker 才走旧重启。
        R25：等待副屏恢复（重试定时器/重试中）时只更新待用配置，不并发起第二个 worker。"""
        w = self.worker
        try:
            running = bool(w is not None and w.isRunning())
        except Exception:
            running = False
        if self._retry_active and not running:
            self._retry_cfg = dict(cfg)
            self._pending_stream_cfg = None
            if (self._stream_wanted and not self._shutdown_done
                    and not self._repair_in_progress and not self._retry_timer.isActive()):
                self._retry_timer.start(self.RETRY_INTERVAL_MS)
            return
        self._pending_stream_cfg = cfg
        if running:
            if not self._stop_requested:
                upd = getattr(w, "update_cfg", None)
                if callable(upd):
                    try:
                        ok = upd(cfg)
                        if ok is not False:
                            self._pending_stream_cfg = None
                            if self._retry_active:
                                self._retry_cfg = dict(cfg)
                            try:
                                _write_stream_lock(cfg)
                            except Exception:
                                pass
                            return
                    except Exception:
                        pass
                self._stop_requested = True
                self._stream_stops_requested += 1
                try:
                    w.stop_event.set()
                except Exception:
                    pass
            self._status("重启推流…")
            return
        pending = self._pending_stream_cfg
        self._pending_stream_cfg = None
        if pending is None:
            return
        self._stop_requested = False
        self._start_stream_with_cfg(pending)

    def _start_stream_with_cfg(self, cfg: dict, retry_attempt: bool = False):
        self._stream_wanted = True
        if retry_attempt:
            self._retry_worker_needs_start_log = True
        try:
            w = StreamWorker(cfg, self)
        except Exception as exc:
            self.worker = None
            self._on_stream_failed("%s: %s" % (type(exc).__name__, exc), None)
            return
        w.log.connect(lambda s, ww=w: self._on_stream_log(s, ww))
        w.done.connect(lambda s, ww=w: self._on_stream_done(s, ww))
        w.failed.connect(lambda s, ww=w: self._on_stream_failed(s, ww))
        try:
            w.mode_swipe.connect(self._on_touch_mode_swipe)
        except Exception:
            pass
        w.finished.connect(lambda ww=w: self._on_stream_finished(ww))
        self.worker = w
        self._stream_starts += 1
        self._retry_attempt_in_progress = bool(retry_attempt)
        self.btn_stream.setText("停止")
        self.btn_stream.setEnabled(True)
        if not retry_attempt:
            self._status("推流中…")
        # R23：推流真正启动时写运行标记（stream.lock）
        _write_stream_lock(cfg)
        try:
            w.start()
        except Exception as exc:
            self.worker = None
            _remove_stream_lock()
            self._on_stream_failed("%s: %s" % (type(exc).__name__, exc), None)
            return
        if not retry_attempt:
            try:
                lifecycle_log(
                    "STREAM_START",
                    "view_mode=%s audio_style=%s"
                    % (cfg.get("view_mode", cfg.get("mode", "")), cfg.get("audio_style", "")))
            except Exception as exc:
                _log_exc("SHUTDOWN_ERROR", exc)

    # ---- R18 触摸左右滑动切模式联动 ----
    def _on_touch_mode_swipe(self, direction):
        """副屏触摸横滑回调（dir=±1）：按 tab_bar.count() 循环切换全部页签（R30 起 7 个，自动包含「打字仪表盘」）；忽略非法值/加载中/过快重复。"""
        try:
            d = int(direction)
        except (TypeError, ValueError):
            return
        if d not in (-1, 1):
            return
        if getattr(self, "_loading", False):
            return
        now = time.perf_counter()
        if now - getattr(self, "_last_mode_swipe_t", 0.0) < 0.3:
            return
        self._last_mode_swipe_t = now
        try:
            count = self.tab_bar.count()
        except Exception:
            return
        if count <= 0:
            return
        cur = self.tab_bar.currentIndex()
        new = (cur + d) % count
        if new == cur:
            return
        try:
            self.tab_bar.setCurrentIndex(new)
        except Exception:
            return
        name = self.TAB_NAMES[new] if 0 <= new < len(self.TAB_NAMES) else str(new)
        self._status("触摸切模式：%s" % name)

    # ---- 预览线程 ----
    def showEvent(self, event):
        super().showEvent(event)
        if not self._preview_started:
            self._preview_started = True
            self._start_preview()
        if getattr(self, "_autostart_launch", False) and not getattr(
                self, "_autostart_stream_done", False):
            self._autostart_stream_done = True
            QtCore.QTimer.singleShot(0, self._autostart_fire_once)

    def _start_preview(self):
        try:
            w = PreviewWorker(self)
            w.frame_ready.connect(self._on_preview_frame)
            w.error.connect(self._on_preview_error)
            self._preview_worker = w
            cfg = self._current_draft_cfg()
            if cfg is not None:
                w.set_cfg(cfg)
            w.start()
        except Exception as exc:
            self._preview_worker = None
            self._status("预览启动失败：%s: %s" % (type(exc).__name__, exc))

    def _on_preview_frame(self, qimg, rev: int):
        try:
            self._preview_rev = int(rev)
            self._preview_qimage = qimg
            self._preview_updated_at = time.perf_counter()
            pix = QtGui.QPixmap.fromImage(qimg)
            self._preview_pixmap = pix
            self.lbl_preview.setPixmap(
                pix.scaled(self.lbl_preview.size(), QtCore.Qt.KeepAspectRatio,
                           QtCore.Qt.SmoothTransformation))
        except Exception:
            pass

    def _on_preview_error(self, msg: str):
        self._status("预览失败：%s" % msg)

    # ---- 操作 ----
    def _status(self, msg: str):
        self.lbl_status.setText(msg)

    def save_current(self):
        try:
            self.cfg = self._collect()
            save_config(self.cfg)
            self._fill_table()
            self._status("已保存")
        except Exception as exc:
            self._status("保存失败：%s" % exc)

    def generate_preview(self):
        """强制刷新一次（同步）并写 preview.png；实时预览由 PreviewWorker 持续刷新。"""
        try:
            self.cfg = self._collect()
            self._status("渲染中…")
            QtWidgets.QApplication.processEvents()
            canvas = render_canvas_for_preview(self.cfg)
            out = config_path().parent / "preview.png"
            try:
                out.parent.mkdir(parents=True, exist_ok=True)
                canvas.save(out)
            except Exception:
                out = None
            pix = QtGui.QPixmap()
            pix.loadFromData(self._canvas_to_png_bytes(canvas))
            self._preview_pixmap = pix
            self.lbl_preview.setPixmap(
                pix.scaled(self.lbl_preview.size(), QtCore.Qt.KeepAspectRatio,
                           QtCore.Qt.SmoothTransformation))
            self._refresh_preview_now()
            self._status("预览已生成")
        except Exception as exc:
            self._status("预览失败：%s: %s" % (type(exc).__name__, exc))

    @staticmethod
    def _canvas_to_png_bytes(img) -> bytes:
        buf = io.BytesIO()
        img.save(buf, format="PNG")
        return buf.getvalue()

    def toggle_stream(self):
        if self.worker is not None and self.worker.isRunning():
            self._pending_stream_cfg = None
            self._stop_requested = True
            self._stream_stops_requested += 1
            self._stop_retry(reset=True)
            self._stream_wanted = False
            self._detect_token += 1
            try:
                self.worker.stop_event.set()
            except Exception:
                pass
            self.btn_stream.setEnabled(False)
            self._status("停止中…")
            return
        if self._retry_active:
            # R25：等待副屏恢复中（按钮显示“停止”），手动停止立即取消重试
            self._pending_stream_cfg = None
            self._stop_requested = False
            self._stop_retry(reset=True)
            self._stream_wanted = False
            self._detect_token += 1
            self.btn_stream.setText("推流")
            self.btn_stream.setEnabled(True)
            self._status("已停止（已取消等待副屏恢复）")
            return
        try:
            self.cfg = self._collect()
        except Exception as exc:
            self._status("配置无效：%s" % exc)
            return
        self._pending_stream_cfg = None
        self._stop_requested = False
        self._stop_retry(reset=True)
        self._stream_wanted = True
        self._start_stream_with_cfg(self.cfg)

    def _on_stream_log(self, s: str, w=None):
        if w is not None and w is not self.worker:
            return
        s = str(s)
        if "已接管副屏，开始推流" in s:
            self._mark_stream_connected()
        if s.startswith("[touch]") or (s.startswith("[stream]") and "触摸" in s):
            lifecycle_log("TOUCH_LOG", s[:400])
        self._status(s)

    def _on_stream_done(self, s: str, w=None):
        if w is not None and w is not self.worker:
            return
        self._status(s)
        lifecycle_log("STREAM_END", str(s)[:300])

    # ---- R25：掉线自愈（失败自动重试 + 一键修复副屏） ----
    @staticmethod
    def _is_device_missing_error(s: str) -> bool:
        low = str(s or "").lower()
        return ("找不到 hid" in low or "找不到hid" in low
                or "找不到 bulk" in low or "找不到bulk" in low)

    def _log_stream_failed_throttled(self, s: str, force: bool = False):
        now = time.perf_counter()
        key = str(s)[:200]
        if force or not self._retry_active:
            should = True
        elif key != self._retry_error_key:
            should = True
        else:
            should = (now - self._retry_last_log_ts) >= 30.0
        if should:
            try:
                lifecycle_log("STREAM_FAILED", str(s)[:500])
            except Exception as exc:
                _log_exc("SHUTDOWN_ERROR", exc)
            self._retry_last_log_ts = now
            if self._retry_active:
                self._retry_error_key = key

    def _handle_device_failure(self, s: str):
        now = time.perf_counter()
        if not self._retry_active:
            self._retry_active = True
            self._retry_count = 0
            self._retry_started_at = now
            self._retry_error_key = str(s)[:200]
            self._retry_last_log_ts = 0.0
            try:
                self._retry_cfg = dict(getattr(self.worker, "cfg", None)
                                       or self._retry_cfg or self.cfg)
            except Exception:
                self._retry_cfg = self._retry_cfg or self.cfg
            self._log_stream_failed_throttled(s, force=True)
        else:
            self._log_stream_failed_throttled(s)
        try:
            if isinstance(getattr(self.worker, "cfg", None), dict):
                self._retry_cfg = dict(self.worker.cfg)
        except Exception:
            pass
        self._retry_attempt_in_progress = False
        self._retry_worker_needs_start_log = False
        if self._detected_problem_device is not None:
            self._status(self.DEVICE_DOWN_MSG)
        else:
            self._status("等待副屏恢复（第 %d 次重试）…" % self._retry_count)
        if self._stream_wanted and not self._shutdown_done and not self._stop_requested:
            if not self._retry_timer.isActive():
                self._retry_timer.start(self.RETRY_INTERVAL_MS)
            if self._retry_count == 0 or (now - self._last_detect_ts) >= 5.0:
                self._start_device_detect_async()

    def _start_device_detect_async(self):
        if self._detect_inflight or self._shutdown_done:
            return
        self._detect_inflight = True
        self._detect_token += 1
        token = self._detect_token
        self._last_detect_ts = time.perf_counter()

        def _job():
            dev = None
            try:
                dev = device_repair_mod.detect_problem_device()
            except Exception:
                dev = None
            try:
                self.device_detect_done.emit({"token": token, "device": dev})
            except Exception:
                pass

        try:
            threading.Thread(target=_job, name="vkm03-device-detect",
                             daemon=True).start()
        except Exception:
            self._detect_inflight = False

    def _on_device_detect_done(self, payload):
        if not isinstance(payload, dict):
            return
        if payload.get("token") != self._detect_token:
            return
        self._detect_inflight = False
        if self._shutdown_done:
            return
        dev = payload.get("device")
        if dev:
            self._detected_problem_device = dev
            self.btn_repair.setVisible(True)
            self.btn_repair.setEnabled(not self._repair_in_progress)
            self._status(self.DEVICE_DOWN_MSG)
        else:
            self._detected_problem_device = None
            self.btn_repair.setVisible(False)
            if self._last_stream_error and not self._retry_attempt_in_progress:
                self._status("推流失败：%s" % self._last_stream_error)

    def repair_device_clicked(self):
        if self._repair_in_progress:
            return
        dev = self._detected_problem_device
        if not dev:
            return
        inst = str(dev.get("instance_id") or "").strip()
        if not inst:
            return
        self._repair_in_progress = True
        self._repair_token += 1
        token = self._repair_token
        try:
            self._retry_timer.stop()
        except Exception:
            pass
        self.btn_repair.setEnabled(False)
        try:
            if self.worker is not None and self.worker.isRunning():
                self.worker.stop_event.set()
        except Exception:
            pass
        self._status("正在修复副屏（需要管理员权限）…")

        def _job():
            try:
                res = device_repair_mod.repair_device(inst, log_fn=lifecycle_log)
            except Exception as exc:
                res = {"ok": False, "state": "error", "cancelled": False,
                       "error": "%s: %s" % (type(exc).__name__, exc),
                       "detect_instance": inst}
            try:
                self.device_repair_done.emit({"token": token, "result": res})
            except Exception:
                pass

        try:
            threading.Thread(target=_job, name="vkm03-device-repair",
                             daemon=True).start()
        except Exception as exc:
            self._repair_in_progress = False
            self.btn_repair.setEnabled(True)
            self._status("修复失败：%s（也可拔插副屏 USB 线）" % exc)

    def _on_device_repair_done(self, payload):
        if not isinstance(payload, dict):
            return
        if payload.get("token") != self._repair_token:
            return
        self._repair_in_progress = False
        if self._shutdown_done:
            return
        res = payload.get("result") or {}
        if res.get("ok"):
            self._detected_problem_device = None
            self.btn_repair.setVisible(False)
            self._detect_token += 1
            self._stop_retry(reset=True)
            self._status("副屏已恢复，正在重新推流…")
            if self._stream_wanted and not self._stop_requested:
                self._pending_stream_cfg = None
                self._stop_requested = False
                try:
                    self.cfg = self._collect()
                except Exception:
                    pass
                w = self.worker
                running = False
                try:
                    running = bool(w is not None and w.isRunning())
                except Exception:
                    running = False
                if running:
                    self._pending_stream_cfg = dict(self.cfg)
                    try:
                        w.stop_event.set()
                    except Exception:
                        pass
                else:
                    self._start_stream_with_cfg(self.cfg)
            else:
                self.btn_stream.setText("推流")
                self.btn_stream.setEnabled(True)
        else:
            self.btn_repair.setVisible(True)
            self.btn_repair.setEnabled(True)
            state = str(res.get("state") or "")
            cancelled = bool(res.get("cancelled")) or state == "cancelled"
            if cancelled:
                self._status(self.REPAIR_CANCELLED_MSG)
            else:
                err = res.get("error") or state or "未知错误"
                self._status("修复失败：%s（也可拔插副屏 USB 线）" % err)
            if (self._retry_active and self._stream_wanted
                    and not self._shutdown_done and not self._retry_timer.isActive()):
                self._retry_timer.start(self.RETRY_INTERVAL_MS)

    def _mark_stream_connected(self):
        was_retry = self._retry_worker_needs_start_log
        cfg = None
        try:
            cfg = getattr(self.worker, "cfg", None) or self._retry_cfg or self.cfg
        except Exception:
            cfg = self.cfg
        self._retry_worker_needs_start_log = False
        self._retry_attempt_in_progress = False
        self._stream_wanted = True
        self._last_stream_error = ""
        self._detect_token += 1
        self._stop_retry(reset=True)
        self.btn_repair.setVisible(False)
        self._detected_problem_device = None
        if was_retry and isinstance(cfg, dict):
            try:
                lifecycle_log(
                    "STREAM_START",
                    "view_mode=%s audio_style=%s"
                    % (cfg.get("view_mode", cfg.get("mode", "")),
                       cfg.get("audio_style", "")))
            except Exception as exc:
                _log_exc("SHUTDOWN_ERROR", exc)

    def _stop_retry(self, reset: bool = False, hide_repair: bool = False):
        try:
            self._retry_timer.stop()
        except Exception:
            pass
        self._retry_active = False
        self._retry_attempt_in_progress = False
        self._retry_worker_needs_start_log = False
        if reset:
            self._retry_count = 0
            self._retry_started_at = 0.0
            self._retry_cfg = None
            self._retry_error_key = ""
            self._retry_last_log_ts = 0.0
        if hide_repair:
            self.btn_repair.setVisible(False)
            self._detected_problem_device = None

    def _on_retry_timeout(self):
        if (self._shutdown_done or not self._stream_wanted
                or self._stop_requested or not self._retry_active):
            self._stop_retry(reset=True)
            if not self._shutdown_done:
                self.btn_stream.setText("推流")
                self.btn_stream.setEnabled(True)
            return
        if self._repair_in_progress:
            return
        w = self.worker
        running = False
        try:
            running = bool(w is not None and w.isRunning())
        except Exception:
            running = False
        if running:
            # 已有 worker 在跑：绝不并发起第二个
            if self._retry_active and not self._shutdown_done:
                self._retry_timer.start(self.RETRY_INTERVAL_MS)
            return
        now = time.perf_counter()
        if self._retry_started_at <= 0.0:
            self._retry_started_at = now
        if now - self._retry_started_at >= self.RETRY_MAX_SECONDS:
            self._stop_retry(reset=True)
            self._status("等待副屏恢复超时（已重试 %.0f 秒），可点「推流」重试或拔插副屏 USB 线"
                         % self.RETRY_MAX_SECONDS)
            self.btn_stream.setText("推流")
            self.btn_stream.setEnabled(True)
            return
        self._retry_count += 1
        cfg = self._retry_cfg or self.cfg
        self._status("等待副屏恢复（第 %d 次重试）…" % self._retry_count)
        self._stop_requested = False
        self._retry_attempt_in_progress = True
        self._retry_worker_needs_start_log = True
        self._start_stream_with_cfg(cfg, retry_attempt=True)
        if (self._retry_active and not self._shutdown_done
                and not self._retry_timer.isActive()):
            self._retry_timer.start(self.RETRY_INTERVAL_MS)

    def _on_stream_failed(self, s: str, w=None):
        if w is not None and w is not self.worker:
            return
        s = str(s)
        self._last_stream_error = s
        # R23：推流失败不是异常退出，清理运行标记
        _remove_stream_lock()
        if self._shutdown_done:
            return
        if self._repair_in_progress and self._is_device_missing_error(s):
            self._retry_attempt_in_progress = False
            self._retry_worker_needs_start_log = False
            return
        if self._is_device_missing_error(s) and not self._stop_requested:
            self._handle_device_failure(s)
            return
        self._status("推流失败：%s" % s)
        self._log_stream_failed_throttled(s)

    def _on_stream_finished(self, w=None):
        if w is not None and w is not self.worker:
            return
        self.worker = None
        self._stop_requested = False
        pending = self._pending_stream_cfg
        self._pending_stream_cfg = None
        if self._retry_active:
            if pending is not None:
                self._retry_cfg = pending
            if not self._shutdown_done:
                if (self._stream_wanted and not self._repair_in_progress
                        and not self._retry_timer.isActive()):
                    self._retry_timer.start(self.RETRY_INTERVAL_MS)
                self.btn_stream.setText("停止")
                self.btn_stream.setEnabled(True)
            return
        if pending is not None and getattr(self, "auto_stream_enabled", True):
            self._start_stream_with_cfg(pending)
            return
        # R23：正常结束（非重启）清理运行标记
        _remove_stream_lock()
        self.btn_stream.setText("推流")
        self.btn_stream.setEnabled(True)

    def _stop_preview(self):
        w = self._preview_worker
        self._preview_worker = None
        if w is not None:
            try:
                w.stop()
                w.wait(2500)
            except Exception:
                pass

    def nativeEvent(self, eventType, message):
        """R23：第二条路——窗口级 nativeEvent 同样捕获会话结束消息（幂等，不吞消息）。"""
        try:
            if sys.platform == "win32":
                fields = _native_msg_fields(message)
                if fields is not None:
                    code, wparam, hwnd = fields
                    if code in (WM_QUERYENDSESSION, WM_ENDSESSION):
                        lifecycle_log(
                            "SESSION_MSG",
                            "source=nativeEvent code=0x%04X(%d) wParam=%d hwnd=0x%X"
                            % (code, code, wparam, hwnd))
                    if code == WM_QUERYENDSESSION or (code == WM_ENDSESSION and wparam != 0):
                        self._shutdown_events_seen.append(("nativeEvent", code))
                        self.graceful_shutdown(keep_streaming=True)
        except Exception as exc:
            _log_exc("FILTER_ERROR", exc)
        try:
            return super().nativeEvent(eventType, message)
        except Exception as exc:
            _log_exc("FILTER_ERROR", exc)
            return False, 0

    def graceful_shutdown(self, keep_streaming: bool = False):
        """R23/R23b/R23c：关机/退出统一优雅收尾（幂等、不弹窗、总耗时 < 4 秒）。

        R33 对照实验：keep_streaming=True 时（仅系统关机/重启会话结束消息触发）
        保持推流 worker 与面板连接不被主动停止/释放，让固件掉电时处于「持续收帧」
        活跃态（与官方 Myth.Cool 一致）；只停定时器并清 stream.lock。用户主动关窗
        仍传默认值 False，走完整释放以免占用下次启动的设备。

        - 停自动推流定时器并清 pending，防止收尾中又被自动重推拉起；
        - 若推流 worker 在跑：stop_event.set() 后最多等 3500ms，让 runner finally /
          pipeline.finish() / panel.close() 走完；超时不强杀线程直接继续；
          3500ms 预算依据：worker 退出最坏 = 触摸线程 join 2.0s + 音频线程 join 1.5s
          （R23b 已将 touch stop 改为先 close 再 join，正常 <0.5s；总上限仍 <4s，
          低于 Windows 5s 无响应阈值，避免 wait 超时后 QThread 仍运行导致 Qt abort）；
        - 停预览线程、删除 stream.lock；
        - R23c：全过程写 lifecycle.log（SHUTDOWN_BEGIN/WORKER/PREVIEW/END、SHUTDOWN_ERROR）。
        """
        if getattr(self, "_shutdown_done", False):
            return
        self._shutdown_done = True
        t_total0 = time.perf_counter()
        w = getattr(self, "worker", None)
        worker_running = False
        try:
            worker_running = bool(w is not None and w.isRunning())
        except Exception as exc:
            _log_exc("SHUTDOWN_ERROR", exc)
        stream_desc = "-"
        try:
            cfg = getattr(w, "cfg", None)
            if isinstance(cfg, dict):
                stream_desc = "view_mode=%s audio_style=%s" % (
                    cfg.get("view_mode", cfg.get("mode", "")), cfg.get("audio_style", ""))
        except Exception as exc:
            _log_exc("SHUTDOWN_ERROR", exc)
        lifecycle_log("SHUTDOWN_BEGIN",
                      "worker_running=%s streaming=%s keep_streaming=%s"
                      % (worker_running, stream_desc, keep_streaming))
        if keep_streaming:
            # R33 对照：系统关机/重启不主动停推流/不释放面板，保持固件活跃到断电
            try:
                self._autostream_timer.stop()
                self._retry_timer.stop()
                self._stream_wanted = False
                self._retry_active = False
                self._retry_attempt_in_progress = False
                self._retry_worker_needs_start_log = False
                self._repair_in_progress = False
                self._detect_token += 1
                self._repair_token += 1
                self._pending_stream_cfg = None
            except Exception as exc:
                _log_exc("SHUTDOWN_ERROR", exc)
            try:
                _remove_stream_lock()
                lock_removed = not _stream_lock_path().exists()
            except Exception as exc:
                _log_exc("SHUTDOWN_ERROR", exc)
                lock_removed = False
            try:
                if self._tray_icon is not None:
                    self._tray_icon.hide()
            except Exception:
                pass
            lifecycle_log("SHUTDOWN_END",
                          "total_ms=%.1f lock_removed=%s keep_streaming=True"
                          % ((time.perf_counter() - t_total0) * 1000.0, lock_removed))
            return
        try:
            self._autostream_timer.stop()
        except Exception as exc:
            _log_exc("SHUTDOWN_ERROR", exc)
        # R25：立刻停掉自动重试/修复状态，不等待后台检测/修复线程，不拖慢 SHUTDOWN_END
        try:
            self._retry_timer.stop()
        except Exception as exc:
            _log_exc("SHUTDOWN_ERROR", exc)
        try:
            self._stream_wanted = False
            self._retry_active = False
            self._retry_attempt_in_progress = False
            self._retry_worker_needs_start_log = False
            self._repair_in_progress = False
            self._detect_token += 1
            self._repair_token += 1
        except Exception as exc:
            _log_exc("SHUTDOWN_ERROR", exc)
        try:
            self._pending_stream_cfg = None
        except Exception as exc:
            _log_exc("SHUTDOWN_ERROR", exc)
        if w is not None:
            t_before = time.time()
            tb = time.perf_counter()
            try:
                if w.isRunning():
                    w.stop_event.set()
                    wait_ret = w.wait(3500)
                    elapsed_ms = (time.perf_counter() - tb) * 1000.0
                    t_after = time.time()
                    try:
                        still = bool(w.isRunning())
                    except Exception:
                        still = None
                    lifecycle_log(
                        "SHUTDOWN_WORKER",
                        "before=%s after=%s elapsed_ms=%.1f wait_ret=%s still_running=%s"
                        % (_fmt_lifecycle_ts(t_before), _fmt_lifecycle_ts(t_after),
                           elapsed_ms, wait_ret, still))
                else:
                    lifecycle_log("SHUTDOWN_WORKER",
                                  "worker_not_running=True elapsed_ms=0.0 wait_ret=None still_running=False")
            except Exception as exc:
                _log_exc("SHUTDOWN_ERROR", exc)
                lifecycle_log("SHUTDOWN_WORKER",
                              "error=%s elapsed_ms=%.1f"
                              % (str(exc)[:200], (time.perf_counter() - tb) * 1000.0))
        else:
            lifecycle_log("SHUTDOWN_WORKER",
                          "worker=None elapsed_ms=0.0 wait_ret=None still_running=False")
        tp = time.perf_counter()
        try:
            self._stop_preview()
            lifecycle_log("SHUTDOWN_PREVIEW",
                          "elapsed_ms=%.1f" % ((time.perf_counter() - tp) * 1000.0))
        except Exception as exc:
            _log_exc("SHUTDOWN_ERROR", exc)
            lifecycle_log("SHUTDOWN_PREVIEW",
                          "error=%s elapsed_ms=%.1f"
                          % (str(exc)[:200], (time.perf_counter() - tp) * 1000.0))
        try:
            _remove_stream_lock()
            lock_removed = not _stream_lock_path().exists()
        except Exception as exc:
            _log_exc("SHUTDOWN_ERROR", exc)
            lock_removed = False
        try:
            if self._tray_icon is not None:
                self._tray_icon.hide()
        except Exception:
            pass
        lifecycle_log("SHUTDOWN_END",
                      "total_ms=%.1f lock_removed=%s"
                      % ((time.perf_counter() - t_total0) * 1000.0, lock_removed))

    # ---- R34：系统托盘（右下角图标，最小化/关闭隐藏，后台继续推流）----
    def _setup_tray(self) -> bool:
        """创建托盘图标 + 右键菜单（显示主窗口 / 退出）。仅 run_gui 调用；失败返回 False。"""
        if self._tray_icon is not None:
            self._tray_enabled = True
            return True
        try:
            if QtWidgets is None or not QtWidgets.QSystemTrayIcon.isSystemTrayAvailable():
                lifecycle_log("TRAY_INIT", "ok=False reason=unavailable")
                return False
            tray = QtWidgets.QSystemTrayIcon(self)
            ic = _app_icon()
            if ic is None or ic.isNull():
                ic = self.windowIcon()
            tray.setIcon(ic)
            tray.setToolTip(APP_DISPLAY_NAME)
            menu = QtWidgets.QMenu(self)
            act_show = menu.addAction("显示主窗口")
            act_show.triggered.connect(self._restore_from_tray)
            menu.addSeparator()
            act_exit = menu.addAction("退出")
            act_exit.triggered.connect(self._quit_from_tray)
            tray.setContextMenu(menu)
            tray.activated.connect(self._on_tray_activated)
            tray.show()
            self._tray_icon = tray
            self._tray_menu = menu
            self._tray_show_action = act_show
            self._tray_exit_action = act_exit
            self._tray_enabled = True
            lifecycle_log("TRAY_INIT", "ok=True")
            return True
        except Exception as exc:
            _log_exc("TRAY_ERROR", exc)
            self._tray_icon = None
            self._tray_enabled = False
            return False

    def _on_tray_activated(self, reason):
        """托盘图标左键单击 / 双击 → 恢复主窗口。"""
        try:
            rc = getattr(QtWidgets.QSystemTrayIcon, "ActivationReason",
                         QtWidgets.QSystemTrayIcon)
            if reason in (rc.Trigger, rc.DoubleClick):
                self._restore_from_tray()
        except Exception as exc:
            _log_exc("TRAY_ERROR", exc)

    def _hide_to_tray(self, source: str) -> bool:
        """隐藏主窗口到托盘（后台推流/预览/定时器不受影响）。返回是否已隐藏。"""
        if not self._tray_enabled or self._tray_icon is None:
            return False
        try:
            if self.isMinimized():
                self.setWindowState(self.windowState() & ~QtCore.Qt.WindowMinimized)
        except Exception:
            pass
        try:
            streaming = bool(self.worker is not None and self.worker.isRunning())
        except Exception:
            streaming = False
        lifecycle_log("TRAY_HIDE", "source=%s streaming=%s" % (source, streaming))
        try:
            self.hide()
        except Exception as exc:
            _log_exc("TRAY_ERROR", exc)
            return False
        if not self._tray_hint_shown:
            self._tray_hint_shown = True
            try:
                mi_cls = getattr(QtWidgets.QSystemTrayIcon, "MessageIcon", None)
                icon_kind = (mi_cls.Information if mi_cls is not None
                             else QtWidgets.QSystemTrayIcon.Information)
                self._tray_icon.showMessage(
                    APP_DISPLAY_NAME,
                    "已最小化到右下角托盘，仍在后台推流；右键托盘图标可显示主窗口或退出。",
                    icon_kind, 2500)
            except Exception:
                pass
        return True

    def _restore_from_tray(self, *_args):
        """从托盘恢复并激活主窗口（托盘菜单/双击图标/二次启动单实例唤醒）。"""
        try:
            lifecycle_log("TRAY_RESTORE", "visible=%s minimized=%s"
                          % (bool(self.isVisible()), bool(self.isMinimized())))
            if self.isMinimized():
                self.setWindowState(self.windowState() & ~QtCore.Qt.WindowMinimized)
                self.showNormal()
            else:
                self.show()
            self.raise_()
            self.activateWindow()
        except Exception as exc:
            _log_exc("TRAY_ERROR", exc)

    def _quit_from_tray(self, *_args):
        """托盘「退出」：唯一真正退出入口（完整 graceful_shutdown：停推流/释放面板/清 lock）。"""
        lifecycle_log("TRAY_EXIT", "pid=%d" % os.getpid())
        self._tray_exit_requested = True
        try:
            if self._tray_icon is not None:
                self._tray_icon.hide()
        except Exception:
            pass
        try:
            self.close()
        except Exception as exc:
            _log_exc("SHUTDOWN_ERROR", exc)
        try:
            app = QtWidgets.QApplication.instance()
            if app is not None:
                app.quit()
        except Exception:
            pass

    def changeEvent(self, event):
        # R34：点最小化（—）→ 隐藏到右下角托盘（后台推流继续）
        try:
            if (event is not None
                    and event.type() == QtCore.QEvent.WindowStateChange
                    and self._tray_enabled
                    and not self._tray_exit_requested
                    and not self._shutdown_done
                    and self.isMinimized()):
                QtCore.QTimer.singleShot(0, lambda: self._hide_to_tray("minimize"))
        except Exception as exc:
            _log_exc("TRAY_ERROR", exc)
        try:
            super().changeEvent(event)
        except Exception:
            pass

    def closeEvent(self, event):
        # R34：关闭窗口（X）→ 默认隐藏到托盘继续后台推流；仅托盘「退出」/关机/会话结束才真正退出
        if (self._tray_enabled and not self._tray_exit_requested
                and not getattr(self, "_shutdown_done", False)):
            if self._hide_to_tray("close"):
                try:
                    event.ignore()
                except Exception:
                    pass
                return
        # R23：正常关窗口复用统一优雅收尾（与关机通知/ aboutToQuit 同一实现）
        lifecycle_log("CLOSE_EVENT", "shutdown_done=%s" % bool(getattr(self, "_shutdown_done", False)))
        try:
            self.graceful_shutdown()
        except Exception as exc:
            _log_exc("SHUTDOWN_ERROR", exc)
        try:
            event.accept()
        except Exception:
            pass


_SINGLE_INSTANCE_MUTEX_NAME = "Local\\VKM03Monitor_SingleInstance"


def _acquire_single_instance():
    """R24 P2：Windows 命名 Mutex 单实例保护。返回 (handle, already_running)。"""
    if sys.platform != "win32":
        return None, False
    try:
        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        k32.CreateMutexW.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_wchar_p]
        k32.CreateMutexW.restype = ctypes.c_void_p
        handle = k32.CreateMutexW(None, 0, _SINGLE_INSTANCE_MUTEX_NAME)
        err = ctypes.get_last_error()
        if not handle:
            return None, False
        if err == 183:      # ERROR_ALREADY_EXISTS
            try:
                k32.CloseHandle.argtypes = [ctypes.c_void_p]
                k32.CloseHandle(ctypes.c_void_p(handle))
            except Exception:
                pass
            return None, True
        return handle, False
    except Exception:
        return None, False


def _release_single_instance(handle) -> None:
    if not handle or sys.platform != "win32":
        return
    try:
        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        k32.CloseHandle.argtypes = [ctypes.c_void_p]
        k32.CloseHandle(ctypes.c_void_p(handle))
    except Exception:
        pass


def _activate_existing_window() -> bool:
    """把已运行实例的主窗口恢复/激活到前台（失败静默）。"""
    if sys.platform != "win32":
        return False
    try:
        user32 = ctypes.windll.user32
        hwnd = 0
        deadline = time.time() + 1.5
        while time.time() < deadline:
            hwnd = user32.FindWindowW(None, APP_DISPLAY_NAME)
            if hwnd:
                break
            time.sleep(0.1)
        if not hwnd:
            found = []
            try:
                WNDENUMPROC = ctypes.WINFUNCTYPE(ctypes.c_bool, ctypes.c_void_p,
                                                 ctypes.c_void_p)

                def _cb(h, _l):
                    try:
                        n = user32.GetWindowTextLengthW(h)
                        if n > 0:
                            buf = ctypes.create_unicode_buffer(n + 1)
                            user32.GetWindowTextW(h, buf, n + 1)
                            if APP_DISPLAY_NAME in buf.value:
                                found.append(h)
                                return False
                    except Exception:
                        pass
                    return True

                user32.EnumWindows(WNDENUMPROC(_cb), 0)
            except Exception:
                pass
            hwnd = found[0] if found else 0
        if not hwnd:
            return False
        try:
            # R34：先发自定义消息让已运行实例走 Qt 侧 _restore_from_tray（隐藏到托盘时可靠）
            if WM_VKM03_SHOW:
                user32.PostMessageW.argtypes = [ctypes.c_void_p, ctypes.c_uint,
                                                ctypes.c_void_p, ctypes.c_void_p]
                user32.PostMessageW(hwnd, WM_VKM03_SHOW, 0, 0)
        except Exception:
            pass
        try:
            user32.ShowWindow(hwnd, 5)      # SW_SHOW（托盘隐藏态恢复；旧实例兜底）
        except Exception:
            pass
        try:
            user32.ShowWindow(hwnd, 9)      # SW_RESTORE
        except Exception:
            pass
        try:
            user32.BringWindowToTop(hwnd)
        except Exception:
            pass
        try:
            user32.SetForegroundWindow(hwnd)
        except Exception:
            pass
        return True
    except Exception:
        return False


def run_gui(autostart: bool = False) -> int:
    if QtWidgets is None:
        print("未安装 PySide6，无法启动 GUI（可改用 --selftest/--render）",
              file=sys.stderr)
        return 3
    # R24 P2：单实例保护（仅 GUI 模式；--selftest/--render 不经过这里）
    single_handle = None
    try:
        single_handle, already_running = _acquire_single_instance()
    except Exception:
        single_handle, already_running = None, False
    if already_running:
        try:
            _activate_existing_window()
        except Exception:
            pass
        return 0
    # R22：Windows 任务栏分组/图标使用独立 AppUserModelID（失败静默）
    try:
        if sys.platform == "win32":
            import ctypes
            ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID(
                "Valkyrie.VK03M.Monitor")
    except Exception:
        pass
    app = QtWidgets.QApplication.instance() or QtWidgets.QApplication(sys.argv)
    # R23：安装 Windows 会话结束消息过滤器（WM_QUERYENDSESSION / WM_ENDSESSION）
    shutdown_filter = None
    try:
        shutdown_filter = ShutdownEventFilter()
        app.installNativeEventFilter(shutdown_filter)
    except Exception:
        shutdown_filter = None
    app.setApplicationName("VKM03Monitor")
    try:
        app.setApplicationDisplayName(APP_DISPLAY_NAME)
    except Exception:
        pass
    try:
        _ic = _app_icon()
        if _ic is not None and not _ic.isNull():
            app.setWindowIcon(_ic)
    except Exception:
        pass
    # R22：exe 改名后自动迁移过期自启路径（必须在 MainWindow 读取注册表前执行；失败静默）
    # 注意 run_gui 的参数名 autostart 是本函数局部变量，需用别名引用模块。
    try:
        from vkm03 import autostart as _autostart
        _autostart.migrate_stale()
    except Exception:
        pass
    try:
        from vkm03.audio import _prewarm as _audio_prewarm
        _audio_prewarm()
    except Exception:
        pass
    win = MainWindow(autostart=bool(autostart))
    # R23：把主窗口交给过滤器；aboutToQuit 作为正常退出的兜底（幂等）
    try:
        if shutdown_filter is not None:
            shutdown_filter.set_window(win)
            win._shutdown_filter = shutdown_filter
    except Exception:
        pass
    try:
        app.aboutToQuit.connect(lambda: lifecycle_log("ABOUT_TO_QUIT", "pid=%d" % os.getpid()))
    except Exception:
        pass
    try:
        app.aboutToQuit.connect(win.graceful_shutdown)
    except Exception:
        pass
    # R34：系统托盘——最小化/关闭隐藏到右下角继续后台推流，仅托盘「退出」真正退出
    # （托盘不可用时保持旧行为：关窗即完整收尾退出）
    try:
        if win._setup_tray():
            try:
                app.setQuitOnLastWindowClosed(False)
            except Exception:
                pass
    except Exception as exc:
        _log_exc("TRAY_ERROR", exc)
    win.show()
    # R17：预览为启动后自动实时刷新（showEvent 启动 PreviewWorker）；此处仅在 600ms 后写一次
    # preview.png 作为磁盘快照（不阻塞启动）。
    QtCore.QTimer.singleShot(600, lambda: _save_startup_preview(win))
    rc = app.exec()
    lifecycle_log("APP_EXIT", "rc=%s" % rc)
    _release_single_instance(single_handle)
    return rc


def _save_startup_preview(win) -> None:
    try:
        if win._preview_qimage is not None:
            img = win._preview_qimage
            out = config_path().parent / "preview.png"
            out.parent.mkdir(parents=True, exist_ok=True)
            img.save(str(out), "PNG")
    except Exception:
        pass


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="瓦尔基里vk03m副屏驱动配置")
    ap.add_argument("--selftest", metavar="LOG", default=None,
                    help="无 GUI 自检：渲染预览 + 实际推帧 + 写日志")
    ap.add_argument("--seconds", type=float, default=4.0,
                    help="--selftest 的推流时长（默认 4 秒）")
    ap.add_argument("--render", metavar="PNG", default=None,
                    help="按配置渲染 960x360 预览 PNG（配合 --selftest 时也渲染）")
    ap.add_argument("--config", metavar="JSON", default=None,
                    help="--render 时指定配置文件（默认读 %APPDATA%%/VKM03/config.json）")
    ap.add_argument("--autostart", action="store_true",
                    help="开机自启启动：窗口显示后自动开始推流一次（由 HKCU Run 注册命令传入）")
    args, _unknown = ap.parse_known_args(argv)

    if args.selftest:
        return run_selftest(args.selftest, args.seconds, args.render)
    if args.render:
        return run_render_only(args.render, args.config)
    return run_gui(autostart=bool(args.autostart))


if __name__ == "__main__":
    sys.exit(main())
