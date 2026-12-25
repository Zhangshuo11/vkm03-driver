#!/usr/bin/env python3
"""VKM03 R22 验证：应用图标 + 改名「瓦尔基里vk03m副屏驱动」+ 自启路径迁移。

覆盖：
  1. autostart.migrate_stale()（临时 HKCU 键 Software\\VKM03R22Test\\Run / 值 VKM03R22Test）：
     旧路径不存在→迁移；已是新路径→不动；旧路径文件存在→不动；未启用→不写；
     非 frozen→不动；解析失败/异常安全；真实 HKCU Run 只读核对未被修改。
  2. 图标路径解析（非 frozen / frozen+_MEIPASS / 文件缺失 / ico 损坏回退 png）+ offscreen
     MainWindow 标题 == 瓦尔基里vk03m副屏驱动 且 windowIcon 非空。
  3. run_gui 调用点：源码顺序 + mock 顺序断言 autostart.migrate_stale() 恰好调用 1 次且早于
     MainWindow 创建。
  4. 新 exe 静态核对：大小/SHA256（35~37MB 量级）、版本信息（FileDescription/ProductName/
     OriginalFilename）、内嵌图标提取（导出 256px PNG 到 _verify_out/r22_exe_icon.png）、
     归档内 assets/app_icon.ico 与 assets/app_icon.png。
  5. 新 exe 功能：--render 出图 960×360；真机 selftest 3 组（spectrum/lyrics/media_image，6s）
     全部 RESULT=OK、帧头/帧长不变、errors=0。

用法： python tools/verify_r22.py
"""

from __future__ import annotations

import ctypes
import hashlib
import inspect
import os
import shutil
import subprocess
import sys
import tempfile
import time
import traceback
from contextlib import contextmanager
from ctypes import wintypes
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
OUT = ROOT / "_verify_out"
OUT.mkdir(parents=True, exist_ok=True)

# 离屏，避免真实窗口；配置指向临时副本，避免动用户配置
os.environ["QT_QPA_PLATFORM"] = "offscreen"
TMP_CFG_DIR = OUT / "r22_tmp"
TMP_CFG_DIR.mkdir(parents=True, exist_ok=True)
TMP_CFG = TMP_CFG_DIR / "config.json"
shutil.copyfile(OUT / "r17_cfg" / "split.json", TMP_CFG)
os.environ["VKM03_CONFIG"] = str(TMP_CFG)

# 自启测试务必用临时键，绝不写真实 HKCU Run
TEST_KEY = r"Software\VKM03R22Test\Run"
TEST_VALUE = "VKM03R22Test"
REAL_RUN_KEY = r"Software\Microsoft\Windows\CurrentVersion\Run"
REAL_VALUE = "VKM03Monitor"

DISPLAY_NAME = "瓦尔基里vk03m副屏驱动"
EXE_NAME = DISPLAY_NAME + ".exe"
EXE = ROOT / "dist" / EXE_NAME
OLD_EXE = ROOT / "dist" / "VKM03Monitor.exe"
EXPECTED_HEADER = "ff 00 00 00 00 16 83 c0"
EXPECTED_FRAME_LEN = 691216


@contextmanager
def patched(obj, name, value):
    old = getattr(obj, name)
    setattr(obj, name, value)
    try:
        yield
    finally:
        setattr(obj, name, old)


def _reg():
    import winreg
    return winreg


def _reg_get(subkey: str, name: str):
    winreg = _reg()
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, subkey, 0, winreg.KEY_QUERY_VALUE) as k:
            return winreg.QueryValueEx(k, name)[0]
    except Exception:
        return None


def _reg_set(subkey: str, name: str, value: str) -> None:
    winreg = _reg()
    with winreg.CreateKeyEx(winreg.HKEY_CURRENT_USER, subkey, 0,
                            winreg.KEY_SET_VALUE | winreg.KEY_QUERY_VALUE) as k:
        winreg.SetValueEx(k, name, 0, winreg.REG_SZ, value)


def _reg_delete_value(subkey: str, name: str) -> None:
    winreg = _reg()
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, subkey, 0, winreg.KEY_SET_VALUE) as k:
            winreg.DeleteValue(k, name)
    except Exception:
        pass


def _reg_delete_tree(path: str) -> None:
    winreg = _reg()
    try:
        winreg.DeleteKey(winreg.HKEY_CURRENT_USER, path)
    except Exception:
        pass


def _cleanup_test_key() -> None:
    _reg_delete_value(TEST_KEY, TEST_VALUE)
    _reg_delete_tree(TEST_KEY)
    _reg_delete_tree(r"Software\VKM03R22Test")


def _read_real_run() -> str | None:
    return _reg_get(REAL_RUN_KEY, REAL_VALUE)


@contextmanager
def frozen_exec(exe_path: str | None = None):
    old_exe = sys.executable
    had_frozen = hasattr(sys, "frozen")
    old_frozen = getattr(sys, "frozen", None)
    try:
        sys.frozen = True
        if exe_path is not None:
            sys.executable = exe_path
        yield
    finally:
        sys.executable = old_exe
        if had_frozen:
            sys.frozen = old_frozen
        else:
            try:
                del sys.frozen
            except Exception:
                pass


# ═════════════════════════ 1. migrate_stale ═════════════════════════════════

def check_migrate_stale():
    print("\n== 1. autostart.migrate_stale（临时键，真实 Run 只读核对）==")
    from vkm03 import autostart as AS

    real_before = _read_real_run()
    old_key = os.environ.get(AS.ENV_KEY)
    old_val = os.environ.get(AS.ENV_VALUE)
    os.environ[AS.ENV_KEY] = TEST_KEY
    os.environ[AS.ENV_VALUE] = TEST_VALUE
    _cleanup_test_key()
    try:
        new_exe = r"C:\Program Files\Valkyrie VK03M\瓦尔基里vk03m副屏驱动.exe"
        old_cmd = r'"C:\no_such_dir_r22\VKM03Monitor.exe" --autostart'

        # (a) frozen + 旧路径不存在 → 迁移，返回 True，值变为新 command_for
        with frozen_exec(new_exe):
            new_cmd = AS.command_for()
            assert new_cmd == '"C:\\Program Files\\Valkyrie VK03M\\瓦尔基里vk03m副屏驱动.exe" --autostart', new_cmd
            assert old_cmd != new_cmd
            _reg_set(TEST_KEY, TEST_VALUE, old_cmd)
            assert AS.is_enabled() is True
            assert AS.migrate_stale() is True
            assert _reg_get(TEST_KEY, TEST_VALUE) == new_cmd, _reg_get(TEST_KEY, TEST_VALUE)
            # (b) 已是新路径 → False 且值不变
            assert AS.migrate_stale() is False
            assert _reg_get(TEST_KEY, TEST_VALUE) == new_cmd
            # (c) 旧路径文件真实存在 → False 且值不变
            old_dir = TMP_CFG_DIR / "old_exe_placeholder"
            old_dir.mkdir(parents=True, exist_ok=True)
            placeholder = old_dir / "VKM03Monitor.exe"
            placeholder.write_bytes(b"MZ" + b"\x00" * 62)
            try:
                old_exists_cmd = '"%s" --autostart' % str(placeholder.resolve())
                _reg_set(TEST_KEY, TEST_VALUE, old_exists_cmd)
                assert AS.migrate_stale() is False
                assert _reg_get(TEST_KEY, TEST_VALUE) == old_exists_cmd
            finally:
                try:
                    placeholder.unlink()
                except Exception:
                    pass
            # (d) 未启用（无值）→ False 不写入
            _reg_delete_value(TEST_KEY, TEST_VALUE)
            assert AS.is_enabled() is False
            assert AS.migrate_stale() is False
            assert _reg_get(TEST_KEY, TEST_VALUE) is None
            # (e) 解析失败/异常安全
            for bad in ('"C:\\no_such_dir_r22\\VKM03Monitor.exe --autostart',
                        '"" --autostart'):
                _reg_set(TEST_KEY, TEST_VALUE, bad)
                assert AS.migrate_stale() is False, bad
                assert _reg_get(TEST_KEY, TEST_VALUE) == bad, bad
            # 非引号命令：取第一个空格前部分（旧路径不存在 → 迁移）
            _reg_set(TEST_KEY, TEST_VALUE,
                     r'C:\no_such_dir_r22\VKM03Monitor.exe --autostart')
            assert AS.migrate_stale() is True
            assert _reg_get(TEST_KEY, TEST_VALUE) == new_cmd
            # 异常吞掉返回 False 不抛
            def _boom():
                raise RuntimeError("read boom")
            with patched(AS, "_read_value", _boom):
                assert AS.migrate_stale() is False
            with patched(AS, "command_for", _boom):
                assert AS.migrate_stale() is False
            with patched(AS, "enable", lambda: (_ for _ in ()).throw(OSError("write boom"))):
                _reg_set(TEST_KEY, TEST_VALUE, old_cmd)
                assert AS.migrate_stale() is False

        # (f) 非 frozen → False 不改
        _reg_set(TEST_KEY, TEST_VALUE, old_cmd)
        assert AS.migrate_stale() is False
        assert _reg_get(TEST_KEY, TEST_VALUE) == old_cmd
        # (g) 环境变量覆盖仍生效 + VALUE_NAME 保持内部标识
        assert AS.VALUE_NAME == "VKM03Monitor"
        assert AS.run_key() == TEST_KEY and AS.value_name() == TEST_VALUE
        print("[ok] migrate_stale：旧路径不存在→True 迁移为当前 command_for；已是新路径/旧路径存在/"
              "未启用/非 frozen/解析失败/异常→False 不动；环境变量临时键有效")
    finally:
        _cleanup_test_key()
        if old_key is None:
            os.environ.pop(AS.ENV_KEY, None)
        else:
            os.environ[AS.ENV_KEY] = old_key
        if old_val is None:
            os.environ.pop(AS.ENV_VALUE, None)
        else:
            os.environ[AS.ENV_VALUE] = old_val
    real_after = _read_real_run()
    assert real_after == real_before, (real_before, real_after)
    print("[ok] 真实 HKCU Run\\VKM03Monitor 未被修改（只读前后一致）")


# ═════════════════════════ 2. 图标 + 窗口标题（offscreen）═════════════════════

def check_icon_and_window():
    print("\n== 2. 图标路径解析 + MainWindow（offscreen）==")
    import gui.app as A
    from PySide6 import QtGui, QtWidgets

    # QIcon/QPixmap 必须在 QApplication 创建后加载，否则 Qt 可能直接 abort
    app = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])

    ico = ROOT / "assets" / "app_icon.ico"
    png = ROOT / "assets" / "app_icon.png"
    assert ico.is_file() and png.is_file(), "assets 图标缺失"

    # 非 frozen → 项目 assets/app_icon.ico
    assert not getattr(sys, "frozen", False)
    assert A.app_icon_path() == str(ico), A.app_icon_path()

    # frozen + _MEIPASS（放一份 ico）→ _MEIPASS/assets/app_icon.ico
    tmpdir = Path(tempfile.mkdtemp(prefix="vkm03_r22_icon_"))
    had_frozen = hasattr(sys, "frozen")
    had_meipass = hasattr(sys, "_MEIPASS")
    old_frozen = getattr(sys, "frozen", None)
    old_meipass = getattr(sys, "_MEIPASS", None)
    try:
        (tmpdir / "assets").mkdir(parents=True, exist_ok=True)
        shutil.copyfile(ico, tmpdir / "assets" / "app_icon.ico")
        sys.frozen = True
        sys._MEIPASS = str(tmpdir)
        assert A.app_icon_path() == str(tmpdir / "assets" / "app_icon.ico"), A.app_icon_path()

        # 文件缺失 → None / 空 QIcon，不抛
        empty_dir = Path(tempfile.mkdtemp(prefix="vkm03_r22_empty_"))
        try:
            sys._MEIPASS = str(empty_dir)
            assert A.app_icon_path() is None
            ic_empty = A._app_icon()
            assert ic_empty is not None and ic_empty.isNull()
        finally:
            shutil.rmtree(empty_dir, ignore_errors=True)

        # ico 损坏 + png 可用 → 安全回退 png，不抛
        (tmpdir / "assets" / "app_icon.ico").write_bytes(b"not-a-valid-ico")
        shutil.copyfile(png, tmpdir / "assets" / "app_icon.png")
        sys._MEIPASS = str(tmpdir)
        ic_fallback = A._app_icon()
        assert ic_fallback is not None and not ic_fallback.isNull() and ic_fallback.availableSizes(), \
            "损坏 ico 未回退 png"
    finally:
        if had_frozen:
            sys.frozen = old_frozen
        else:
            try:
                del sys.frozen
            except Exception:
                pass
        if had_meipass:
            sys._MEIPASS = old_meipass
        else:
            try:
                del sys._MEIPASS
            except Exception:
                pass
        shutil.rmtree(tmpdir, ignore_errors=True)

    # offscreen MainWindow：标题 + 图标非空
    win = A.MainWindow()
    try:
        assert win.windowTitle() == DISPLAY_NAME, win.windowTitle()
        assert not win.windowIcon().isNull(), "MainWindow.windowIcon 为空"
        assert win.windowIcon().availableSizes(), "windowIcon 无可用尺寸"
        assert "瓦尔基里vk03m副屏驱动配置" in inspect.getsource(A.main)
        assert 'app.setApplicationName("VKM03Monitor")' in inspect.getsource(A.run_gui)
        print("[ok] MainWindow 标题 == %r；windowIcon 可用尺寸=%s；argparse 描述已改名；"
              "内部 applicationName 保持 VKM03Monitor"
              % (win.windowTitle(), [(s.width(), s.height()) for s in win.windowIcon().availableSizes()][:6]))
    finally:
        win.auto_stream_enabled = False
        win.close()
        win.deleteLater()
        app.processEvents()
    print("[ok] 图标路径：非 frozen→assets/app_icon.ico；frozen→_MEIPASS/assets/app_icon.ico；"
          "缺失/损坏安全返回空或回退 png")


# ═════════════════════════ 3. run_gui 调用点 ═════════════════════════════════

def check_run_gui_order():
    print("\n== 3. run_gui 调用点（migrate_stale 早于 MainWindow 且仅 1 次）==")
    import gui.app as A

    src = inspect.getsource(A.run_gui)
    assert src.count("autostart.migrate_stale()") == 1, src
    i_mig = src.index("autostart.migrate_stale()")
    i_win = src.index("MainWindow(")
    assert i_mig < i_win, "migrate_stale 必须在 MainWindow 创建前调用"
    assert 'app.setApplicationDisplayName(APP_DISPLAY_NAME)' in src
    assert "SetCurrentProcessExplicitAppUserModelID" in src

    order = []

    class FakeQApp:
        @classmethod
        def instance(cls):
            return None

        def __init__(self, *_a, **_k):
            order.append("app_init")

        def setApplicationName(self, _n):
            order.append("app_name")

        def setApplicationDisplayName(self, _n):
            order.append("app_display")

        def setWindowIcon(self, _i):
            order.append("app_icon")

        def exec(self):
            order.append("exec")
            return 0

    class FakeTimer:
        @staticmethod
        def singleShot(*_a, **_k):
            order.append("timer")

    class FakeWin:
        def __init__(self, autostart=False):
            order.append("MainWindow:%s" % bool(autostart))

        def show(self):
            order.append("show")

    orig_widgets, orig_core, orig_win = A.QtWidgets, A.QtCore, A.MainWindow
    orig_icon = A._app_icon
    import vkm03.audio as audio_mod
    try:
        A.QtWidgets = SimpleNamespace(QApplication=FakeQApp)
        A.QtCore = SimpleNamespace(QTimer=FakeTimer)
        A.MainWindow = FakeWin
        A._app_icon = lambda: None
        with patched(A.autostart, "migrate_stale",
                     lambda: order.append("migrate_stale") or False), \
                patched(audio_mod, "_prewarm",
                        lambda: order.append("prewarm")):
            rc = A.run_gui(autostart=False)
        assert rc == 0, rc
        assert order.count("migrate_stale") == 1, order
        i_m = order.index("migrate_stale")
        i_w = next(i for i, x in enumerate(order) if x.startswith("MainWindow"))
        assert i_m < i_w, order
        assert "show" in order and i_w < order.index("show")
        print("[ok] run_gui mock 调用顺序：%s" % " → ".join(order))
    finally:
        A.QtWidgets, A.QtCore, A.MainWindow = orig_widgets, orig_core, orig_win
        A._app_icon = orig_icon


# ═════════════════════════ 4. 新 exe 静态核对 ═════════════════════════════════

def _file_version_strings(path: Path) -> dict:
    version = ctypes.WinDLL("version", use_last_error=True)
    version.GetFileVersionInfoSizeW.argtypes = [wintypes.LPCWSTR,
                                                ctypes.POINTER(wintypes.DWORD)]
    version.GetFileVersionInfoSizeW.restype = wintypes.DWORD
    dummy = wintypes.DWORD(0)
    size = version.GetFileVersionInfoSizeW(str(path), ctypes.byref(dummy))
    assert size > 0, "GetFileVersionInfoSizeW 失败 err=%s" % ctypes.get_last_error()
    buf = ctypes.create_string_buffer(size)
    version.GetFileVersionInfoW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD,
                                            wintypes.DWORD, ctypes.c_void_p]
    version.GetFileVersionInfoW.restype = wintypes.BOOL
    assert version.GetFileVersionInfoW(str(path), 0, size, buf), "GetFileVersionInfoW 失败"
    version.VerQueryValueW.argtypes = [ctypes.c_void_p, wintypes.LPCWSTR,
                                       ctypes.POINTER(ctypes.c_void_p),
                                       ctypes.POINTER(wintypes.UINT)]
    version.VerQueryValueW.restype = wintypes.BOOL
    base = ctypes.cast(buf, ctypes.c_void_p)

    def query(sub: str):
        ptr = ctypes.c_void_p()
        ln = wintypes.UINT()
        if not version.VerQueryValueW(base, sub, ctypes.byref(ptr), ctypes.byref(ln)):
            return None
        if not ptr.value or not ln.value:
            return None
        return ctypes.wstring_at(ptr.value, ln.value).rstrip("\x00")

    keys = ["CompanyName", "FileDescription", "FileVersion", "InternalName",
            "LegalCopyright", "OriginalFilename", "ProductName", "ProductVersion"]
    out = {}
    prefixes = ["080404b0"]
    # 从 VarFileInfo\Translation 补充实际语言代码
    raw_ptr = ctypes.c_void_p()
    raw_len = wintypes.UINT()
    if version.VerQueryValueW(base, "\\VarFileInfo\\Translation",
                              ctypes.byref(raw_ptr), ctypes.byref(raw_len)) and raw_ptr.value and raw_len.value >= 4:
        raw = ctypes.string_at(raw_ptr.value, raw_len.value)
        for off in range(0, len(raw) - 3, 4):
            lang = int.from_bytes(raw[off:off + 2], "little")
            cp = int.from_bytes(raw[off + 2:off + 4], "little")
            tag = "%04x%04x" % (lang, cp)
            if tag not in prefixes:
                prefixes.append(tag)
    for k in keys:
        val = None
        for tag in prefixes:
            val = query("\\StringFileInfo\\%s\\%s" % (tag, k))
            if val:
                break
        out[k] = val
    return out


def _hicon_to_png(hicon: int, out_png: Path):
    from PIL import Image
    user32 = ctypes.WinDLL("user32", use_last_error=True)
    gdi32 = ctypes.WinDLL("gdi32", use_last_error=True)

    class ICONINFO(ctypes.Structure):
        _fields_ = [("fIcon", wintypes.BOOL), ("xHotspot", wintypes.DWORD),
                    ("yHotspot", wintypes.DWORD), ("hbmMask", ctypes.c_void_p),
                    ("hbmColor", ctypes.c_void_p)]

    class BITMAP(ctypes.Structure):
        _fields_ = [("bmType", wintypes.LONG), ("bmWidth", wintypes.LONG),
                    ("bmHeight", wintypes.LONG), ("bmWidthBytes", wintypes.LONG),
                    ("bmPlanes", wintypes.WORD), ("bmBitsPixel", wintypes.WORD),
                    ("bmBits", ctypes.c_void_p)]

    class BITMAPINFOHEADER(ctypes.Structure):
        _fields_ = [("biSize", wintypes.DWORD), ("biWidth", wintypes.LONG),
                    ("biHeight", wintypes.LONG), ("biPlanes", wintypes.WORD),
                    ("biBitCount", wintypes.WORD), ("biCompression", wintypes.DWORD),
                    ("biSizeImage", wintypes.DWORD),
                    ("biXPelsPerMeter", wintypes.LONG),
                    ("biYPelsPerMeter", wintypes.LONG),
                    ("biClrUsed", wintypes.DWORD),
                    ("biClrImportant", wintypes.DWORD)]

    user32.GetIconInfo.argtypes = [ctypes.c_void_p, ctypes.POINTER(ICONINFO)]
    user32.GetIconInfo.restype = wintypes.BOOL
    user32.GetDC.argtypes = [ctypes.c_void_p]
    user32.GetDC.restype = ctypes.c_void_p
    user32.ReleaseDC.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
    gdi32.GetObjectW.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_void_p]
    gdi32.GetObjectW.restype = ctypes.c_int
    gdi32.GetDIBits.argtypes = [ctypes.c_void_p, ctypes.c_void_p, wintypes.UINT,
                                wintypes.UINT, ctypes.c_void_p, ctypes.c_void_p,
                                wintypes.UINT]
    gdi32.GetDIBits.restype = ctypes.c_int
    gdi32.DeleteObject.argtypes = [ctypes.c_void_p]
    user32.DestroyIcon.argtypes = [ctypes.c_void_p]

    ii = ICONINFO()
    assert user32.GetIconInfo(hicon, ctypes.byref(ii)), "GetIconInfo 失败"
    hdc = user32.GetDC(None)
    try:
        bm = BITMAP()
        assert gdi32.GetObjectW(ii.hbmColor, ctypes.sizeof(BITMAP), ctypes.byref(bm)) > 0
        w, h = int(bm.bmWidth), int(bm.bmHeight)
        assert w > 0 and h > 0, (w, h)
        bi = BITMAPINFOHEADER()
        bi.biSize = ctypes.sizeof(BITMAPINFOHEADER)
        bi.biWidth = w
        bi.biHeight = -h  # top-down
        bi.biPlanes = 1
        bi.biBitCount = 32
        bi.biCompression = 0  # BI_RGB
        buf = ctypes.create_string_buffer(w * h * 4)
        lines = gdi32.GetDIBits(hdc, ii.hbmColor, 0, h, buf, ctypes.byref(bi), 0)
        assert lines == h, "GetDIBits lines=%s" % lines
        img = Image.frombuffer("RGBA", (w, h), buf.raw, "raw", "BGRA", 0, 1)
        out_png.parent.mkdir(parents=True, exist_ok=True)
        img.save(str(out_png), "PNG")
        return img.size
    finally:
        if hdc:
            user32.ReleaseDC(None, hdc)
        if ii.hbmColor:
            gdi32.DeleteObject(ii.hbmColor)
        if ii.hbmMask:
            gdi32.DeleteObject(ii.hbmMask)
        try:
            user32.DestroyIcon(hicon)
        except Exception:
            pass


def _extract_exe_icon(exe_path: Path, out_png: Path) -> tuple[int, tuple[int, int] | None]:
    shell32 = ctypes.WinDLL("shell32", use_last_error=True)
    user32 = ctypes.WinDLL("user32", use_last_error=True)
    shell32.ExtractIconExW.argtypes = [wintypes.LPCWSTR, ctypes.c_int,
                                       ctypes.c_void_p, ctypes.c_void_p, wintypes.UINT]
    shell32.ExtractIconExW.restype = wintypes.UINT
    count = int(shell32.ExtractIconExW(str(exe_path), -1, None, None, 0))
    if count <= 0:
        return count, None
    hicon = None
    try:
        if hasattr(shell32, "SHDefExtractIconW"):
            sh = shell32.SHDefExtractIconW
            sh.argtypes = [wintypes.LPCWSTR, ctypes.c_int, wintypes.UINT,
                           ctypes.POINTER(ctypes.c_void_p),
                           ctypes.POINTER(ctypes.c_void_p), wintypes.UINT]
            sh.restype = ctypes.c_long
            hl = ctypes.c_void_p()
            hs = ctypes.c_void_p()
            size = 256 | (256 << 16)
            hr = sh(str(exe_path), 0, 0, ctypes.byref(hl), ctypes.byref(hs), size)
            if hr == 0 and hl.value:
                hicon = hl.value
            if hs.value:
                try:
                    user32.DestroyIcon(hs)
                except Exception:
                    pass
        if hicon is None:
            hl = ctypes.c_void_p()
            n = int(shell32.ExtractIconExW(str(exe_path), 0, ctypes.byref(hl), None, 1))
            if n > 0 and hl.value:
                hicon = hl.value
        if hicon is None:
            return count, None
        size_wh = _hicon_to_png(hicon, out_png)
        hicon = None  # 已在 _hicon_to_png 内 DestroyIcon
        return count, size_wh
    finally:
        if hicon:
            try:
                user32.DestroyIcon(hicon)
            except Exception:
                pass


def check_exe_static():
    print("\n== 4. 新 exe 静态核对（大小/版本/图标/归档）==")
    assert EXE.is_file(), "未找到新 exe：%s（请先 python tools/build_exe.py）" % EXE
    assert not OLD_EXE.exists(), "旧产物 dist/VKM03Monitor.exe 应已删除"
    data = EXE.read_bytes()
    size = len(data)
    sha = hashlib.sha256(data).hexdigest()
    print("[ok] exe=%s" % EXE)
    print("     size=%d (%.2f MB) sha256=%s" % (size, size / 1e6, sha))
    assert 30_000_000 <= size <= 42_000_000, "体积超出 R21 同量级：%d" % size

    vi = _file_version_strings(EXE)
    print("     版本信息: %s" % vi)
    assert vi.get("FileDescription") == DISPLAY_NAME, vi
    assert vi.get("ProductName") == DISPLAY_NAME, vi
    assert vi.get("OriginalFilename") == EXE_NAME, vi
    assert vi.get("InternalName") == DISPLAY_NAME, vi
    assert vi.get("FileVersion") == "1.1", vi
    assert vi.get("ProductVersion") == "1.1", vi
    print("[ok] 版本信息：FileDescription/ProductName/OriginalFilename 均为新名称")

    icon_png = OUT / "r22_exe_icon.png"
    count, wh = _extract_exe_icon(EXE, icon_png)
    assert count > 0, "ExtractIconExW 未提取到图标"
    assert icon_png.is_file() and icon_png.stat().st_size > 1000, "未导出 exe 图标 PNG"
    from PIL import Image
    with Image.open(icon_png) as im:
        assert im.size[0] > 0 and im.size[1] > 0
        print("[ok] 内嵌图标：ExtractIconExW 数量=%d；导出 %s 尺寸=%s 字节=%d"
              % (count, icon_png.name, im.size, icon_png.stat().st_size))
    if wh is not None:
        assert max(wh) >= 32, wh

    from PyInstaller.archive.readers import CArchiveReader
    arc = CArchiveReader(str(EXE))
    names = {str(n).replace("/", "\\").lower() for n in arc.toc}
    for need in ("assets\\app_icon.ico", "assets\\app_icon.png"):
        assert need in names, "归档缺少 %s" % need
    print("[ok] 归档含 assets\\app_icon.ico 与 assets\\app_icon.png；归档条目数=%d" % len(names))


# ═════════════════════════ 5. 新 exe 功能（render + selftest 3 组）═══════════

def _exe_env(cfg: Path) -> dict:
    env = dict(os.environ)
    env["VKM03_CONFIG"] = str(cfg)
    env["VKM03_AUTOSTART_KEY"] = TEST_KEY
    env["VKM03_AUTOSTART_VALUE"] = TEST_VALUE
    env["PYTHONIOENCODING"] = "utf-8"
    return env


def check_exe_functional():
    print("\n== 5. 新 exe 功能（--render + 真机 selftest 3 组 6s）==")
    real_before = _read_real_run()
    # --render
    cfg_spec = OUT / "r16_cfg" / "spectrum_rainbow.json"
    cfg_lyrics = OUT / "r16_cfg" / "lyrics_netease.json"
    cfg_media = OUT / "r18_cfg" / "media_image.json"
    for p in (cfg_spec, cfg_lyrics, cfg_media):
        assert p.is_file(), p
    render_png = OUT / "r22_render.png"
    try:
        render_png.unlink()
    except Exception:
        pass
    r = subprocess.run([str(EXE), "--render", str(render_png), "--config", str(cfg_spec)],
                       env=_exe_env(cfg_spec), timeout=90)
    assert r.returncode == 0, "render rc=%s" % r.returncode
    assert render_png.is_file() and render_png.stat().st_size > 1000
    from PIL import Image
    with Image.open(render_png) as im:
        assert im.size == (960, 360), im.size
    print("[ok] --render rc=0 → %s 960×360 %d 字节"
          % (render_png.name, render_png.stat().st_size))

    groups = [
        ("spectrum_rainbow", cfg_spec, '"audio_style": "spectrum"'),
        ("lyrics_netease", cfg_lyrics, '"audio_style": "lyrics"'),
        ("media_image", cfg_media, '"mode": "media"'),
    ]
    for name, cfg, marker in groups:
        log = OUT / ("r22_exe_%s.log" % name)
        try:
            log.unlink()
        except Exception:
            pass
        t0 = time.time()
        r = subprocess.run([str(EXE), "--selftest", str(log), "--seconds", "6"],
                           env=_exe_env(cfg), timeout=120)
        dt = time.time() - t0
        assert r.returncode == 0, "%s rc=%s" % (name, r.returncode)
        txt = log.read_text(encoding="utf-8", errors="replace")
        assert "RESULT=OK" in txt, "%s 无 RESULT=OK\n%s" % (name, txt[-1500:])
        assert "frame_header=%s frame_len=%d" % (EXPECTED_HEADER, EXPECTED_FRAME_LEN) in txt, name
        assert '"header": "%s"' % EXPECTED_HEADER in txt, name
        assert '"errors": 0' in txt, name
        assert marker in txt, "%s 缺少 %s" % (name, marker)
        assert "[selftest] autostart:" in txt, name
        assert "play_pauses=0" in txt, name
        print("[ok] selftest %-16s rc=0 %.1fs RESULT=OK header/frame_len 正确 errors=0（%s）"
              % (name, dt, marker))
    real_after = _read_real_run()
    assert real_after == real_before, (real_before, real_after)
    print("[ok] 功能测试期间真实 HKCU Run\\VKM03Monitor 未被修改（只读前后一致）")


def main() -> int:
    try:
        check_migrate_stale()
        check_icon_and_window()
        check_run_gui_order()
        check_exe_static()
        check_exe_functional()
    except Exception:
        traceback.print_exc()
        print("\nR22 VERIFY FAILED")
        return 1
    print("\nALL R22 CHECKS PASSED")
    return 0


if __name__ == "__main__":
    sys.exit(main())
