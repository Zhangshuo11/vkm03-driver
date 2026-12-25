"""VKM03 副屏面板：HID 初始化 + bulk 推帧 + 抓屏缩放（MIT 自研）。

一条 USB 线上的两段通道：
  MI_00 HID  -> 76 条初始化 + 帧间保活
  MI_03 bulk -> 8 字节头 + UYVY 像素 + 8 字节尾

依赖：pyusb + libusb0 backend（bulk）、Pillow + numpy（抓屏/转换）。
"""

from __future__ import annotations

import time

from .color import to_uyvy
from .hid import HidDevice
from .protocol import (
    COMMIT_CMD, COMMIT_EVERY, EP_OUT, FRAME_FOOTER, INTERFACE_BULK,
    PIXFMT_YUV422, POST_FRAME_SEQUENCE, build_init_sequence, describe,
    frame_header, frame_size, vic_for,
)


class PanelError(RuntimeError):
    pass


def _find_libusb0_dll(name: str = "libusb0"):
    """为 pyusb 的 libusb0 backend 定位 libusb0.dll（R5 冻结环境兼容）。

    查找顺序：
      1. PyInstaller 单文件解包目录 sys._MEIPASS（--add-binary 打进去的副本）
      2. exe 所在目录（onefolder 或用户手动放 dll）
      3. 工程根目录
      4. 系统目录 System32 / Sysnative / SysWOW64
      5. 回退 ctypes.util.find_library
    """
    import ctypes.util
    import os
    import sys

    cands: list[str] = []
    mei = getattr(sys, "_MEIPASS", None)
    if mei:
        cands.append(os.path.join(mei, "libusb0.dll"))
        cands.append(os.path.join(mei, "usb", "libusb0.dll"))
    if getattr(sys, "frozen", False):
        cands.append(os.path.join(os.path.dirname(sys.executable), "libusb0.dll"))
    here = os.path.dirname(os.path.abspath(__file__))
    cands.append(os.path.join(os.path.dirname(here), "libusb0.dll"))
    root = os.environ.get("SystemRoot", r"C:\\Windows")
    for sub in ("System32", "Sysnative", "SysWOW64"):
        cands.append(os.path.join(root, sub, "libusb0.dll"))
    for c in cands:
        try:
            if os.path.isfile(c):
                return c
        except Exception:
            continue
    return ctypes.util.find_library(name)


class Vkm03Panel:
    """VKM03 机箱副屏（MS9132，VID 345F / PID 9132）。

    width/height 默认 360x960（本机实测 VIC 160）。
    """

    def __init__(self, width: int = 360, height: int = 960,
                 vic: int | None = None, mode: int = PIXFMT_YUV422,
                 verbose: bool = True):
        self.width, self.height = width, height
        self.verbose = verbose
        self.mode = mode
        self.vic = vic if vic is not None else vic_for(width, height)
        if self.vic is None:
            raise PanelError("%dx%d 不在 VIC 表，请显式指定 vic" % (width, height))
        self.header = frame_header(width, height)
        self.frame_len = frame_size(width, height)
        self.hid: HidDevice | None = None
        self.dev = None
        self.frame_index = 0
        self._first_frame_done = False
        self._last_image = None

    # ── 连接 ────────────────────────────────────────────────────────────────
    def connect(self) -> "Vkm03Panel":
        if self.verbose:
            print("[cfg] " + describe(self.width, self.height))
        self.open_hid()
        self.run_init()
        self.open_bulk()
        return self

    def open_hid(self) -> "Vkm03Panel":
        self.hid = HidDevice().open()
        if self.verbose:
            print("[hid] %s feature_report=%d" % (self.hid.path, self.hid.feature_len))
        return self

    def run_init(self) -> int:
        seq = build_init_sequence(self.width, self.height, vic=self.vic, mode=self.mode)
        errors = 0
        for payload, need_read in seq:
            try:
                self.hid.set_feature(payload)
                if need_read:
                    try:
                        self.hid.get_feature()
                    except OSError:
                        pass
            except OSError as exc:
                errors += 1
                if self.verbose and errors <= 3:
                    print("[hid] 命令 %s 失败: %s" % (payload[:3].hex(" "), exc))
        if self.verbose:
            print("[hid] 初始化完成：%d 条，失败 %d" % (len(seq), errors))
        return errors

    def open_bulk(self) -> "Vkm03Panel":
        try:
            import usb.core
            from usb.backend import libusb0
        except ImportError:
            raise PanelError("未安装 pyusb：pip install pyusb")
        # R5：显式定位 libusb0.dll —— PyInstaller 单文件模式下默认查找可能失效。
        backend = libusb0.get_backend(find_library=_find_libusb0_dll)
        if backend is None:
            raise PanelError("libusb0 backend 不可用：确认 C:\\Windows\\System32\\libusb0.dll 存在")
        self.dev = usb.core.find(idVendor=0x345F, idProduct=0x9132, backend=backend)
        if self.dev is None:
            raise PanelError(
                "找不到 bulk 设备（MI_03）。常见原因：\n"
                "  1) Myth.cool 还开着，占着设备 —— 请先退出官方软件\n"
                "  2) MI_03 没绑 libusb-win32 —— 设备管理器应为 libusb-win32 devices")
        for fn, arg in (("set_configuration", None), ("clear_halt", EP_OUT)):
            try:
                getattr(self.dev, fn)(arg) if arg is not None else getattr(self.dev, fn)()
            except Exception:
                pass
        try:
            self.dev.set_interface_altsetting(interface=INTERFACE_BULK, alternate_setting=0)
        except Exception:
            pass
        if self.verbose:
            print("[usb] bulk 就绪 addr=%s ep=0x%02X" % (self.dev.address, EP_OUT))
        return self

    def close(self):
        """释放句柄。绝不调用 dev.reset()——会导致 MS9132 固件挂死。"""
        if self.dev is not None:
            try:
                self.dev.finalize()
            except Exception:
                pass
            self.dev = None
        if self.hid is not None:
            self.hid.close()
            self.hid = None

    # ── 帧 ──────────────────────────────────────────────────────────────────
    def build_frame(self, image, saturation: float = 0.0) -> bytes:
        return self.header + to_uyvy(image, self.width, self.height,
                                    saturation=saturation) + FRAME_FOOTER

    def write_frame(self, frame: bytes, timeout: int = 3000) -> int:
        written = self.dev.write(EP_OUT, frame, timeout)
        if written != len(frame):
            raise IOError("短写 %d/%d 字节" % (written, len(frame)))
        return written

    def _post_frame(self):
        for payload, need_read in POST_FRAME_SEQUENCE:
            try:
                self.hid.set_feature(payload)
                if need_read:
                    self.hid.get_feature()
            except OSError:
                pass

    def _commit(self):
        try:
            self.hid.set_feature(COMMIT_CMD)
            self.hid.get_feature()
        except OSError:
            pass

    def show_bytes(self, frame: bytes, timeout: int = 3000) -> float:
        """R14：写一帧已构建好的整帧字节（供流水线后台线程调用），返回耗时（秒）。

        首帧补 post-frame 序列、每 COMMIT_EVERY 帧 commit（与 show 完全一致）；
        本方法只应由串行写线程调用（frame_index/_first_frame_done 非线程安全）。
        """
        t0 = time.perf_counter()
        self.write_frame(frame, timeout=timeout)
        if not self._first_frame_done:
            self._post_frame()
            self._first_frame_done = True
        elif self.frame_index % COMMIT_EVERY == 0:
            self._commit()
        self.frame_index += 1
        return time.perf_counter() - t0

    def show(self, image, timeout: int = 3000) -> float:
        """推一帧，返回耗时（秒）。首帧自动补 post-frame 序列。"""
        self._last_image = image
        return self.show_bytes(self.build_frame(image), timeout=timeout)

    def stream(self, frames, fps: float = 10.0, seconds: float | None = None):
        """连续推帧。frames 可为列表（循环）或生成器（惰性）。"""
        from collections.abc import Sequence
        if isinstance(frames, Sequence) and not isinstance(frames, (str, bytes)):
            seq = list(frames)
            if not seq:
                raise PanelError("没有可推的帧")
            def gen():
                i = 0
                while True:
                    yield seq[i % len(seq)]
                    i += 1
            iterator = gen()
        else:
            iterator = iter(frames)
        interval = 1.0 / max(fps, 0.1)
        deadline = None if seconds is None else time.perf_counter() + seconds
        pushed = 0
        try:
            for image in iterator:
                if deadline and time.perf_counter() >= deadline:
                    break
                t0 = time.perf_counter()
                self.show(image)
                pushed += 1
                rest = interval - (time.perf_counter() - t0)
                if rest > 0:
                    time.sleep(rest)
        finally:
            if self.verbose:
                print("[usb] 已推 %d 帧" % pushed)
        return pushed

    # ── 上下文管理 ────────────────────────────────────────────────────────────
    def __enter__(self):
        return self.connect()

    def __exit__(self, exc_type, exc, tb):
        self.close()
        return False
