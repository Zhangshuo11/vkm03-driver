"""R30：打字仪表盘键盘按键采集（Windows WH_KEYBOARD_LL 低级键盘钩子）。

设计要点：
  - 后台 daemon 线程安装 WH_KEYBOARD_LL 钩子，线程内 GetMessageW 消息泵；
  - 所有 user32/kernel32 函数显式声明 argtypes/restype（64 位句柄安全：HHOOK/HKL/HWND
    一律用 c_void_p / 指针宽度整数，LRESULT 用 c_ssize_t）；
  - 钩子回调只做极轻量的内存状态更新（不阻塞、不写磁盘、不联网、不写日志），
    任何异常吞掉并照常 CallNextHookEx 返回其结果；
  - 只记录按键按下（KEYUP 忽略），忽略注入事件（LLKHF_INJECTED）——我们自己的媒体键
    SendInput 不会出现在仪表盘；忽略修饰键与中文输入法组合键（VK_PROCESSKEY）；
  - 失败安全：非 Windows / 钩子安装失败 / 任何异常 → start() 返回 False、不抛异常，
    snapshot() 返回空状态（available=False）。

snapshot() 契约（vkm03.typing 渲染模块按此消费）：
  {
    "available": bool,
    "keys": [{"ch": str, "vk": int, "t": float, "kind": str}, ...],  # 旧→新，最多 max_keys
    "count": int, "cpm": float, "wpm": float, "last_ch": str, "last_t": float | None,
    "burst": int, "started_t": float, "now": float,   # now = time.monotonic()
  }
  kind ∈ "char" | "space" | "enter" | "backspace" | "tab"

隐私：只在内存中保留最近 max_keys（默认 32）键，不写磁盘、不联网、不写日志。

MIT License.
"""

from __future__ import annotations

import ctypes
import sys
import threading
import time

IS_WINDOWS = sys.platform == "win32"

# ── Win32 常量 ──────────────────────────────────────────────────────────────
WH_KEYBOARD_LL = 13
HC_ACTION = 0
WM_KEYDOWN = 0x0100
WM_KEYUP = 0x0101
WM_SYSKEYDOWN = 0x0104
WM_SYSKEYUP = 0x0105
WM_QUIT = 0x0012
PM_NOREMOVE = 0x0000
LLKHF_INJECTED = 0x10
LLKHF_LOWER_IL_INJECTED = 0x02

VK_BACK = 0x08
VK_TAB = 0x09
VK_RETURN = 0x0D
VK_SHIFT = 0x10
VK_CONTROL = 0x11
VK_MENU = 0x12
VK_CAPITAL = 0x14
VK_SPACE = 0x20
VK_LWIN = 0x5B
VK_RWIN = 0x5C
VK_NUMLOCK = 0x90
VK_SCROLL = 0x91
VK_LSHIFT = 0xA0
VK_RSHIFT = 0xA1
VK_LCONTROL = 0xA2
VK_RCONTROL = 0xA3
VK_LMENU = 0xA4
VK_RMENU = 0xA5
VK_PROCESSKEY = 0xE5

# 修饰键 / 锁定键 / 输入法组合键：一律忽略不记录
_IGNORED_VKS = frozenset({
    VK_SHIFT, VK_CONTROL, VK_MENU, VK_CAPITAL, VK_LWIN, VK_RWIN,
    VK_NUMLOCK, VK_SCROLL, VK_LSHIFT, VK_RSHIFT, VK_LCONTROL,
    VK_RCONTROL, VK_LMENU, VK_RMENU, VK_PROCESSKEY,
    0x5D,  # VK_APPS
})

# 特殊键回退映射：vk → (kind, ch)
_SPECIAL_KEYS = {
    VK_SPACE: ("space", "␣"),
    VK_RETURN: ("enter", "↵"),
    VK_BACK: ("backspace", "⌫"),
    VK_TAB: ("tab", "⇥"),
}

BURST_GAP = 0.30        # 与上一键间隔 < 0.30s 视为连击（burst+1）
DEFAULT_MAX_KEYS = 32
DEFAULT_CPM_WINDOW = 5.0


# ── Win32 结构体（64 位对齐） ───────────────────────────────────────────────
class _KBDLLHOOKSTRUCT(ctypes.Structure):
    _fields_ = [
        ("vkCode", ctypes.c_uint32),
        ("scanCode", ctypes.c_uint32),
        ("flags", ctypes.c_uint32),
        ("time", ctypes.c_uint32),
        ("dwExtraInfo", ctypes.c_size_t),
    ]


class _MSG(ctypes.Structure):
    _fields_ = [
        ("hwnd", ctypes.c_void_p),
        ("message", ctypes.c_uint32),
        ("wParam", ctypes.c_size_t),
        ("lParam", ctypes.c_ssize_t),
        ("time", ctypes.c_uint32),
        ("pt_x", ctypes.c_long),
        ("pt_y", ctypes.c_long),
        ("lPrivate", ctypes.c_uint32),
    ]


_HOOKPROC = ctypes.WINFUNCTYPE(ctypes.c_ssize_t, ctypes.c_int,
                               ctypes.c_size_t, ctypes.c_ssize_t) if IS_WINDOWS else None

_api = None


class _WinApi:
    """集中持有 user32/kernel32 函数并声明 argtypes/restype（64 位句柄安全）。"""

    def __init__(self):
        from ctypes import (POINTER, c_int, c_uint, c_uint32, c_ubyte, c_short,
                            c_size_t, c_ssize_t, c_void_p, c_wchar, c_wchar_p)
        user32 = ctypes.WinDLL("user32", use_last_error=True)
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

        # HHOOK SetWindowsHookExW(int idHook, HOOKPROC lpfn, HINSTANCE hmod, DWORD tid)
        user32.SetWindowsHookExW.argtypes = [c_int, c_void_p, c_void_p, c_uint32]
        user32.SetWindowsHookExW.restype = c_void_p
        # LRESULT CallNextHookEx(HHOOK hhk, int nCode, WPARAM wParam, LPARAM lParam)
        user32.CallNextHookEx.argtypes = [c_void_p, c_int, c_size_t, c_ssize_t]
        user32.CallNextHookEx.restype = c_ssize_t
        # BOOL UnhookWindowsHookEx(HHOOK hhk)
        user32.UnhookWindowsHookEx.argtypes = [c_void_p]
        user32.UnhookWindowsHookEx.restype = c_int
        # HMODULE GetModuleHandleW(LPCWSTR lpModuleName)
        kernel32.GetModuleHandleW.argtypes = [c_wchar_p]
        kernel32.GetModuleHandleW.restype = c_void_p
        # BOOL GetMessageW(LPMSG lpMsg, HWND hWnd, UINT wMsgFilterMin, UINT wMsgFilterMax)
        user32.GetMessageW.argtypes = [c_void_p, c_void_p, c_uint32, c_uint32]
        user32.GetMessageW.restype = c_int
        # BOOL PeekMessageW(LPMSG, HWND, UINT, UINT, UINT)
        user32.PeekMessageW.argtypes = [c_void_p, c_void_p, c_uint32, c_uint32, c_uint32]
        user32.PeekMessageW.restype = c_int
        # BOOL TranslateMessage(const MSG *)
        user32.TranslateMessage.argtypes = [c_void_p]
        user32.TranslateMessage.restype = c_int
        # LRESULT DispatchMessageW(const MSG *)
        user32.DispatchMessageW.argtypes = [c_void_p]
        user32.DispatchMessageW.restype = c_ssize_t
        # BOOL PostThreadMessageW(DWORD idThread, UINT Msg, WPARAM wParam, LPARAM lParam)
        user32.PostThreadMessageW.argtypes = [c_uint32, c_uint32, c_size_t, c_ssize_t]
        user32.PostThreadMessageW.restype = c_int
        # DWORD GetCurrentThreadId(void)
        kernel32.GetCurrentThreadId.argtypes = []
        kernel32.GetCurrentThreadId.restype = c_uint32
        # BOOL GetKeyboardState(PBYTE lpKeyState)
        user32.GetKeyboardState.argtypes = [POINTER(c_ubyte)]
        user32.GetKeyboardState.restype = c_int
        # HKL GetKeyboardLayout(DWORD idThread)
        user32.GetKeyboardLayout.argtypes = [c_uint32]
        user32.GetKeyboardLayout.restype = c_void_p
        # int ToUnicodeEx(UINT wVirtKey, UINT wScanCode, const BYTE *lpKeyState,
        #                 LPWSTR pwszBuff, int cchBuff, UINT wFlags, HKL dwhkl)
        user32.ToUnicodeEx.argtypes = [c_uint, c_uint, POINTER(c_ubyte),
                                       POINTER(c_wchar), c_int, c_uint, c_void_p]
        user32.ToUnicodeEx.restype = c_int
        # SHORT GetAsyncKeyState(int vKey)
        user32.GetAsyncKeyState.argtypes = [c_int]
        user32.GetAsyncKeyState.restype = c_short
        # SHORT GetKeyState(int vKey)（线程输入队列状态；CapsLock toggle 用 0x0001）
        user32.GetKeyState.argtypes = [c_int]
        user32.GetKeyState.restype = c_short

        self.user32 = user32
        self.kernel32 = kernel32


def _ensure_api():
    """惰性初始化 Win32 API 声明；非 Windows/失败返回 None（失败安全）。"""
    global _api
    if _api is not None:
        return _api
    if not IS_WINDOWS:
        return None
    try:
        _api = _WinApi()
    except Exception:
        _api = None
    return _api


def empty_typing_snapshot(available: bool = False, now: float | None = None,
                          max_keys: int = DEFAULT_MAX_KEYS) -> dict:
    """空状态快照（契约字段齐全；失败/未启动时返回）。"""
    t = float(now) if now is not None else float(time.monotonic())
    return {
        "available": bool(available),
        "keys": [],
        "count": 0,
        "cpm": 0.0,
        "wpm": 0.0,
        "last_ch": "",
        "last_t": None,
        "burst": 0,
        "started_t": t,
        "now": t,
    }


class TypingMonitor:
    """键盘按键采集器（Windows 低级键盘钩子；失败安全，非 Windows 不抛异常）。"""

    def __init__(self, max_keys: int = 32, cpm_window: float = 5.0):
        try:
            self.max_keys = max(1, int(max_keys))
        except (TypeError, ValueError):
            self.max_keys = DEFAULT_MAX_KEYS
        try:
            self.cpm_window = max(0.5, float(cpm_window))
        except (TypeError, ValueError):
            self.cpm_window = DEFAULT_CPM_WINDOW

        self._lock = threading.RLock()        # 状态锁（回调/快照共用，临界区极短）
        self._life_lock = threading.Lock()    # 线程生命周期锁

        self._available = False
        self._keys: list[dict] = []
        self._count = 0
        self._times: list[float] = []         # 仅保留最近 cpm_window 秒内的按键时间戳
        self._last_ch = ""
        self._last_t: float | None = None
        self._burst = 0
        self._started_t = time.monotonic()

        self._thread: threading.Thread | None = None
        self._thread_id = 0
        self._hook_handle = 0
        self._hook_cb = None                  # 保持 ctypes 回调强引用，防 GC
        self._start_evt: threading.Event | None = None
        self._start_ok = False
        self._stop_evt = threading.Event()
        self._last_error = ""

    # ── 公共接口 ─────────────────────────────────────────────────────────
    def start(self) -> bool:
        """启动后台 daemon 线程并安装 WH_KEYBOARD_LL 钩子；失败返回 False（不抛异常）。"""
        try:
            if not IS_WINDOWS:
                return False
            api = _ensure_api()
            if api is None:
                return False
            with self._life_lock:
                if self._available and self._thread is not None and self._thread.is_alive():
                    return True
                if self._thread is not None and self._thread.is_alive():
                    # 上一次线程尚未收尾：不重复安装钩子
                    return False
                self._stop_evt = threading.Event()
                self._start_evt = threading.Event()
                self._start_ok = False
                self._hook_cb = _HOOKPROC(self._hook_proc)
                th = threading.Thread(target=self._thread_main, name="vkm03-typing-hook",
                                      daemon=True)
                self._thread = th
                th.start()
                ev = self._start_evt
            ev.wait(2.5)
            ok = bool(self._start_ok and self._available)
            if not ok:
                self.stop()
            return ok
        except Exception as exc:
            self._last_error = "%s: %s" % (type(exc).__name__, exc)
            try:
                self.stop()
            except Exception:
                pass
            return False

    def stop(self) -> None:
        """停止钩子：PostThreadMessageW(WM_QUIT) + UnhookWindowsHookEx + join（幂等、不崩）。"""
        try:
            self._stop_evt.set()
            with self._life_lock:
                th = self._thread
                tid = int(self._thread_id or 0)
                h = int(self._hook_handle or 0)
                self._hook_handle = 0
            api = _api
            if api is not None and IS_WINDOWS:
                if tid:
                    try:
                        api.user32.PostThreadMessageW(ctypes.c_uint32(tid), WM_QUIT, 0, 0)
                    except Exception:
                        pass
                if h:
                    try:
                        api.user32.UnhookWindowsHookEx(ctypes.c_void_p(h))
                    except Exception:
                        pass
            if th is not None and th is not threading.current_thread() and th.is_alive():
                try:
                    th.join(timeout=1.5)
                except Exception:
                    pass
            with self._lock:
                self._available = False
            with self._life_lock:
                if self._thread is th:
                    self._thread = None
                self._thread_id = 0
        except Exception:
            pass

    def snapshot(self) -> dict:
        """线程安全返回当前状态（拷贝）；轻量，每帧可调用。"""
        now = time.monotonic()
        try:
            with self._lock:
                win = now - self.cpm_window
                recent = 0
                for ts in self._times:
                    if ts >= win:
                        recent += 1
                span = now - self._started_t
                denom = min(max(span, 0.001), self.cpm_window)
                cpm = (float(recent) / denom * 60.0) if self._available else 0.0
                wpm = round(cpm / 5.0, 1)
                return {
                    "available": bool(self._available),
                    "keys": [dict(k) for k in self._keys],
                    "count": int(self._count),
                    "cpm": round(float(cpm), 1),
                    "wpm": float(wpm),
                    "last_ch": str(self._last_ch),
                    "last_t": (float(self._last_t) if self._last_t is not None else None),
                    "burst": int(self._burst),
                    "started_t": float(self._started_t),
                    "now": float(now),
                }
        except Exception:
            return empty_typing_snapshot(False, now, self.max_keys)

    # ── 后台线程：安装钩子 + 消息泵 ───────────────────────────────────────
    def _thread_main(self) -> None:
        api = _api
        hook = 0
        try:
            if api is None:
                return
            self._thread_id = int(api.kernel32.GetCurrentThreadId())
            # 先建立线程消息队列（PeekMessage 触发），保证 PostThreadMessageW 可靠送达
            msg = _MSG()
            api.user32.PeekMessageW(ctypes.byref(msg), None, 0, 0, PM_NOREMOVE)
            hmod = api.kernel32.GetModuleHandleW(None)
            hook = api.user32.SetWindowsHookExW(
                WH_KEYBOARD_LL, ctypes.cast(self._hook_cb, ctypes.c_void_p),
                ctypes.c_void_p(hmod) if hmod else None, 0)
            if not hook:
                self._last_error = "SetWindowsHookExW failed err=%d" % ctypes.get_last_error()
                self._start_ok = False
                try:
                    self._start_evt.set()
                except Exception:
                    pass
                return
            hook = int(hook)
            with self._life_lock:
                self._hook_handle = hook
            # 新会话：重置统计
            with self._lock:
                self._keys = []
                self._count = 0
                self._times = []
                self._last_ch = ""
                self._last_t = None
                self._burst = 0
                self._started_t = time.monotonic()
                self._available = True
            self._start_ok = True
            try:
                self._start_evt.set()
            except Exception:
                pass
            # 消息泵：直到 WM_QUIT / 停止请求 / GetMessage 返回 0 或 -1
            try:
                while not self._stop_evt.is_set():
                    r = api.user32.GetMessageW(ctypes.byref(msg), None, 0, 0)
                    if r == 0 or r == -1:
                        break
                    try:
                        api.user32.TranslateMessage(ctypes.byref(msg))
                        api.user32.DispatchMessageW(ctypes.byref(msg))
                    except Exception:
                        pass
            finally:
                with self._lock:
                    self._available = False
        except Exception as exc:
            self._last_error = "%s: %s" % (type(exc).__name__, exc)
        finally:
            with self._lock:
                self._available = False
            with self._life_lock:
                h = int(self._hook_handle or 0)
                self._hook_handle = 0
            if h and api is not None:
                try:
                    api.user32.UnhookWindowsHookEx(ctypes.c_void_p(h))
                except Exception:
                    pass
            try:
                if self._start_evt is not None:
                    self._start_evt.set()
            except Exception:
                pass

    # ── 钩子回调（钩子线程内执行：只更新内存，不阻塞、不抛异常） ──────────
    def _hook_proc(self, nCode, wParam, lParam):
        try:
            if nCode == HC_ACTION and wParam in (WM_KEYDOWN, WM_SYSKEYDOWN) and lParam:
                kb = ctypes.cast(ctypes.c_void_p(lParam),
                                 ctypes.POINTER(_KBDLLHOOKSTRUCT)).contents
                flags = int(kb.flags)
                if not (flags & (LLKHF_INJECTED | LLKHF_LOWER_IL_INJECTED)):
                    self._record_key(int(kb.vkCode), int(kb.scanCode), flags)
        except Exception:
            pass
        try:
            api = _api
            if api is not None and IS_WINDOWS:
                return api.user32.CallNextHookEx(None, nCode, wParam, lParam)
        except Exception:
            pass
        return 0

    def _map_char(self, vk: int, scan: int) -> str:
        """ToUnicodeEx 得到可打印字符（处理 Shift / CapsLock）；失败返回空串。"""
        api = _api
        if api is None:
            return ""
        try:
            state = (ctypes.c_ubyte * 256)()
            if not api.user32.GetKeyboardState(state):
                return ""
            # 低级钩子回调发生在系统分发按键之前：线程键盘状态（GetKeyboardState）可能滞后一拍，
            # 因此对易变位做显式覆盖（置 1 且清 0），但不能用 `|=` 只增不减，否则关闭后的第一键
            # 会残留旧位导致大小写/符号错乱。
            # 两个 API 的位语义不同，切勿混用：
            #   - Shift 是否按下：GetAsyncKeyState(...) & 0x8000（最高位 = 当前按下）；
            #   - CapsLock 开关（toggle）：GetKeyState(VK_CAPITAL) & 0x0001（最低位 = 锁定状态）。
            #   - GetAsyncKeyState 的最低 0x0001 是「自上次调用以来按下过」的瞬时标志，读取后清零，
            #     不是 CapsLock 锁定状态，不能用于判断大小写。
            sh_l = 0x80 if (api.user32.GetAsyncKeyState(VK_LSHIFT) & 0x8000) else 0
            sh_r = 0x80 if (api.user32.GetAsyncKeyState(VK_RSHIFT) & 0x8000) else 0
            # ToUnicodeEx 判定 Shift 只看 state[VK_SHIFT]，故 VK_SHIFT 取任意左右 Shift 按下的并集
            sh_any = 0x80 if (api.user32.GetAsyncKeyState(VK_SHIFT) & 0x8000) else (sh_l | sh_r)
            state[VK_SHIFT] = (state[VK_SHIFT] & 0x7F) | sh_any
            state[VK_LSHIFT] = (state[VK_LSHIFT] & 0x7F) | sh_l
            state[VK_RSHIFT] = (state[VK_RSHIFT] & 0x7F) | sh_r
            state[VK_CAPITAL] = (state[VK_CAPITAL] & 0xFE) | (
                0x01 if (api.user32.GetKeyState(VK_CAPITAL) & 0x0001) else 0)
            buf = ctypes.create_unicode_buffer(8)
            hkl = api.user32.GetKeyboardLayout(0)
            n = api.user32.ToUnicodeEx(int(vk), int(scan), state, buf, 8, 0, hkl)
            if n > 0:
                return buf[:n]
            return ""
        except Exception:
            return ""

    def _record_key(self, vk: int, scan: int, flags: int) -> None:
        """记录一条按键（钩子线程回调入口）。"""
        if vk in _IGNORED_VKS:
            return
        now = time.monotonic()
        if vk in _SPECIAL_KEYS:
            kind, ch = _SPECIAL_KEYS[vk]
        else:
            mapped = self._map_char(vk, scan)
            if not mapped:
                return
            ch = mapped[0]
            if (not ch) or (not ch.isprintable()) or ch in ("\r", "\n", "\t"):
                return
            kind = "char"
        with self._lock:
            if not self._available:
                return
            self._keys.append({"ch": ch, "vk": int(vk), "t": float(now), "kind": kind})
            if len(self._keys) > self.max_keys:
                del self._keys[: len(self._keys) - self.max_keys]
            self._count += 1
            if self._last_t is not None and (now - self._last_t) < BURST_GAP:
                self._burst += 1
            else:
                self._burst = 1
            self._last_ch = ch
            self._last_t = float(now)
            self._times.append(float(now))
            cut = now - self.cpm_window
            if self._times and self._times[0] < cut:
                # 只保留窗口内时间戳（顺带防内存增长）
                i = 0
                n = len(self._times)
                while i < n and self._times[i] < cut:
                    i += 1
                if i:
                    del self._times[:i]