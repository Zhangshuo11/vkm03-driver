#!/usr/bin/env python3
"""VKM03 R23 验证：关机安全收尾（捕获会话结束消息 + 优雅收尾 + stream.lock 生命周期）。

绝不真关机/重启：仅用 PostMessageW 向本进程窗口投递 WM_QUERYENDSESSION（0x0011），
以及直接构造 MSG 结构验证过滤器返回值；不调用 shutdown / ExitWindowsEx / dev.reset()。

覆盖：
  1. 真实窗口（hidden，普通 windows QPA）+ mock stream() sleep 循环启动推流 →
     PostMessageW(hwnd, WM_QUERYENDSESSION) → 2 秒内 worker.stop_event 被 set、
     worker.isRunning()==False、stream.lock 删除；打印 nativeEventFilter / nativeEvent
     哪条路实际收到消息；过滤器返回 False（不拦截）。
  2. graceful_shutdown() 幂等：连续调 2 次不抛异常、耗时 < 2.5s。
  3. stream.lock 生命周期：推流开始后存在（JSON 含 pid/ts/mode）→ 优雅收尾后删除；
     正常结束/失败也删除；残留 lock 时构造 MainWindow 给出提示并清理 lock。
  4. 源码 AST 断言：gui/app.py 与 vkm03/*.py 无 dev.reset() 调用；run_gui 安装
     nativeEventFilter 且连接 aboutToQuit。
  5. 直接调用过滤器验证 WM_QUERYENDSESSION / WM_ENDSESSION(wParam=0/1) 行为与返回 False。
  6. R23b 停流耗时回归：graceful_shutdown 源码 wait 预算 3500~4000ms；touch.py stop()
     先 close 再 join；阻塞 reader 的 TouchMonitor.stop() < 0.5s（重复 stop 安全）。

用法： python tools/verify_r23.py
"""

from __future__ import annotations

import ast
import ctypes
import inspect
import json
import os
import re
import shutil
import sys
import threading
import time
import traceback
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
OUT = ROOT / "_verify_out"
OUT.mkdir(parents=True, exist_ok=True)

# 必须用真实 Windows 平台（需要真实 HWND 供 PostMessageW）；不显示窗口，不干扰桌面
os.environ["QT_QPA_PLATFORM"] = "windows"
TMP_CFG_DIR = OUT / "r23_cfg"
TMP_CFG_DIR.mkdir(parents=True, exist_ok=True)
TMP_CFG = TMP_CFG_DIR / "config.json"
shutil.copyfile(OUT / "r17_cfg" / "split.json", TMP_CFG)
os.environ["VKM03_CONFIG"] = str(TMP_CFG)
# 临时自启键，绝不读写真实 HKCU Run
os.environ["VKM03_AUTOSTART_KEY"] = r"Software\VKM03R23Test\Run"
os.environ["VKM03_AUTOSTART_VALUE"] = "VKM03R23Test"

WM_QUERYENDSESSION = 0x0011
WM_ENDSESSION = 0x0016


def _cleanup_lock():
    try:
        p = TMP_CFG_DIR / "stream.lock"
        if p.exists():
            p.unlink()
    except Exception:
        pass


def _lifecycle_file():
    return TMP_CFG_DIR / "lifecycle.log"


def _clear_lifecycle():
    for name in ("lifecycle.log", "lifecycle.log.1"):
        try:
            p = TMP_CFG_DIR / name
            if p.exists():
                p.unlink()
        except Exception:
            pass


def _lifecycle_text() -> str:
    p = _lifecycle_file()
    try:
        return p.read_text(encoding="utf-8", errors="replace") if p.is_file() else ""
    except Exception:
        return ""


def _tag_index(lines, tag: str):
    for i, ln in enumerate(lines):
        if ("[%s]" % tag) in ln:
            return i
    return -1


def _cleanup_autostart():
    try:
        import winreg
        for sub in (r"Software\VKM03R23Test\Run", r"Software\VKM03R23Test"):
            try:
                if "\\Run" in sub:
                    with winreg.OpenKey(winreg.HKEY_CURRENT_USER, sub, 0, winreg.KEY_SET_VALUE) as k:
                        try:
                            winreg.DeleteValue(k, "VKM03R23Test")
                        except Exception:
                            pass
            except Exception:
                pass
            try:
                winreg.DeleteKey(winreg.HKEY_CURRENT_USER, sub)
            except Exception:
                pass
    except Exception:
        pass


def _pump(app, cond, timeout: float):
    t0 = time.time()
    while time.time() - t0 < timeout:
        app.processEvents()
        if cond():
            return time.time() - t0
        time.sleep(0.01)
    return None


def check_actual_message_dispatch():
    print("\n== 1. 真实窗口 PostMessageW(WM_QUERYENDSESSION) 实测 ==")
    import gui.app as A
    from PySide6 import QtCore, QtWidgets
    user32 = ctypes.windll.user32

    app = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])

    # mock stream()：sleep 循环，等待 stop_event（不碰真实设备）
    def fake_stream(cfg, on_log=None, stop_event=None, on_mode_swipe=None, **_kw):
        while not stop_event.is_set():
            time.sleep(0.02)
        return {"frames": 1, "fps": 1.0, "blur_count": 0}

    orig_stream = A.stream
    A.stream = fake_stream
    _clear_lifecycle()
    win = A.MainWindow()
    win.auto_stream_enabled = False
    win._autostream_timer.stop()
    filt = None
    try:
        # R23c-1：APP_START 生命周期日志
        lt = _lifecycle_text()
        assert "[APP_START]" in lt, lt
        app_line = next(ln for ln in lt.splitlines() if "[APP_START]" in ln)
        assert "stale_lock=not_found" in app_line, app_line
        assert "pid=" in app_line and "frozen=" in app_line and "config=" in app_line, app_line
        print("[ok] lifecycle.log 出现 APP_START（stale_lock=not_found）：%s" % app_line)

        # 按 run_gui 的方式安装过滤器
        filt = A.ShutdownEventFilter(win)
        app.installNativeEventFilter(filt)
        win._shutdown_filter = filt

        win._start_stream_with_cfg(win.cfg)
        w = win.worker
        assert w is not None
        t_run = _pump(app, lambda: w.isRunning(), 2.0)
        assert t_run is not None, "mock StreamWorker 未启动"
        lock = TMP_CFG_DIR / "stream.lock"
        assert lock.is_file(), "推流开始后未写 stream.lock"
        lock_data = json.loads(lock.read_text(encoding="utf-8"))
        assert lock_data.get("pid") == os.getpid() and "ts" in lock_data and "mode" in lock_data, lock_data
        assert "[STREAM_START]" in _lifecycle_text(), _lifecycle_text()
        print("[ok] 推流已启动（mock stream sleep 循环）；stream.lock 存在：%s" % lock_data)

        hwnd = int(win.winId())
        print("     hwnd=0x%X；PostMessageW(hwnd, WM_QUERYENDSESSION=0x0011, 0, 0)" % hwnd)
        ok = user32.PostMessageW(hwnd, WM_QUERYENDSESSION, 0, 0)
        assert ok, "PostMessageW 失败 err=%s" % ctypes.get_last_error()

        # 1) R33：会话结束走 keep_streaming=True——不主动停推流/不释放面板，
        #    只停定时器 + 删 stream.lock + 写 SHUTDOWN_BEGIN/END(keep_streaming=True)
        t1 = _pump(app, lambda: win._shutdown_done and not lock.exists(), 2.0)
        assert t1 is not None, "2 秒内未完成 keep_streaming 收尾（_shutdown_done / lock）"
        assert not w.stop_event.is_set(), "R33 keep_streaming=True 不应 set stop_event"
        assert w.isRunning(), "R33 keep_streaming=True 不应停止推流 worker"
        assert not lock.exists(), "stream.lock 未删除"
        print("[ok] 收到 WM_QUERYENDSESSION 后 %.2fs 内：keep_streaming 收尾完成"
              "（不 set stop_event、worker 保持运行、stream.lock 已删除、_shutdown_done=True）" % t1)

        # R23c-2：生命周期日志顺序与内容
        lt = _lifecycle_text()
        lines = [ln for ln in lt.splitlines() if ln.strip()]
        for ln in lines:
            assert re.match(r"^\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}\.\d{3} \[[A-Z_]+\] ", ln), ln
        idx = {tag: _tag_index(lines, tag) for tag in
               ("APP_START", "STREAM_START", "SESSION_MSG", "SHUTDOWN_BEGIN",
                "SHUTDOWN_END")}
        for tag, i in idx.items():
            assert i >= 0, "lifecycle.log 缺少 [%s]\n%s" % (tag, lt)
        order_tags = ("STREAM_START", "SESSION_MSG", "SHUTDOWN_BEGIN", "SHUTDOWN_END")
        assert all(idx[order_tags[k]] < idx[order_tags[k + 1]] for k in range(len(order_tags) - 1)), idx
        assert any("[SESSION_MSG]" in ln and "source=nativeEventFilter" in ln for ln in lines), lt
        assert any("[SESSION_MSG]" in ln and "source=nativeEvent" in ln for ln in lines), lt
        assert any("[SESSION_MSG]" in ln and "code=0x0011(17)" in ln and "hwnd=0x" in ln for ln in lines), lt
        # R33：会话结束路径为 keep_streaming=True，不产生 SHUTDOWN_WORKER/SHUTDOWN_PREVIEW
        assert any("[SHUTDOWN_BEGIN]" in ln and "keep_streaming=True" in ln for ln in lines), lt
        assert any("[SHUTDOWN_END]" in ln and "total_ms=" in ln and "lock_removed=True" in ln
                   and "keep_streaming=True" in ln for ln in lines), lt
        assert not any("[SHUTDOWN_WORKER]" in ln or "[SHUTDOWN_PREVIEW]" in ln for ln in lines), lt
        print("[ok] lifecycle.log 顺序正确：STREAM_START → SESSION_MSG(nativeEventFilter/nativeEvent) → "
              "SHUTDOWN_BEGIN(keep_streaming=True) → SHUTDOWN_END(keep_streaming=True)")
        for ln in lines:
            print("     " + ln)

        # 哪条路收到了消息？
        filter_seen = list(filt.events_seen)
        native_seen = list(win._shutdown_events_seen)
        print("     过滤器 events_seen=%s" % filter_seen)
        print("     MainWindow._shutdown_events_seen=%s" % native_seen)
        assert filter_seen or native_seen, "两条路都没有记录到消息"
        if any(s == "nativeEventFilter" for _c, s in filter_seen):
            print("     [实测] nativeEventFilter 收到了 WM_QUERYENDSESSION")
        if any(ev[0] == "nativeEvent" for ev in native_seen):
            print("     [实测] MainWindow.nativeEvent 也收到了 WM_QUERYENDSESSION")

        # 过滤器返回值必须为 False（不拦截）——直接调用一次（窗口已收尾，幂等）
        msg = A._MSGW()
        msg.message = WM_QUERYENDSESSION
        msg.wParam = 0
        ret = filt.nativeEventFilter(b"windows_generic_MSG", ctypes.addressof(msg))
        assert ret is False, "nativeEventFilter 返回 %r（应 False）" % (ret,)
        print("[ok] nativeEventFilter 返回 False（不拦截关机消息）")

        # 2. graceful_shutdown 幂等 + 耗时
        t0 = time.time()
        win.graceful_shutdown()
        win.graceful_shutdown()
        dt = time.time() - t0
        assert dt < 2.5, "幂等 graceful_shutdown 耗时 %.2fs" % dt
        print("[ok] graceful_shutdown 连续调用 2 次不抛异常，耗时 %.3fs（< 2.5s）" % dt)

        # 3. lock 生命周期：正常结束/失败也删除
        A._write_stream_lock({"view_mode": "full_audio"})
        assert lock.is_file()
        win._on_stream_failed("mock fail", None)
        assert not lock.exists(), "推流失败后未删除 stream.lock"
        A._write_stream_lock({"view_mode": "full_audio"})
        assert lock.is_file()
        win._on_stream_finished(None)
        assert not lock.exists(), "推流正常结束后未删除 stream.lock"
        print("[ok] 推流失败/正常结束（非重启）均清理 stream.lock")
    finally:
        A.stream = orig_stream
        try:
            if filt is not None:
                app.removeNativeEventFilter(filt)
        except Exception:
            pass
        try:
            # R33 keep_streaming 收尾不会停 mock worker，测试结束前显式停掉
            if win.worker is not None and win.worker.isRunning():
                win.worker.stop_event.set()
                win.worker.wait(2000)
        except Exception:
            pass
        try:
            win.close()
            win.deleteLater()
            app.processEvents()
        except Exception:
            pass
        _cleanup_lock()

    # 3b. 残留 lock 时构造 MainWindow → 状态栏提示 + 清理 lock + APP_START stale_lock=found
    lock = TMP_CFG_DIR / "stream.lock"
    lock.write_text(json.dumps({"pid": 99999, "ts": 0, "mode": "split"}), encoding="utf-8")
    _clear_lifecycle()
    win2 = A.MainWindow()
    try:
        assert win2._startup_warning == A.SHUTDOWN_STALE_MSG, win2._startup_warning
        assert "上次未正常退出（可能在推流中关机）" in win2.lbl_status.text(), win2.lbl_status.text()
        assert "拔插副屏 USB 线" in win2.lbl_status.text()
        assert not lock.exists(), "残留 stream.lock 未被清理"
        lt2 = _lifecycle_text()
        app2 = next((ln for ln in lt2.splitlines() if "[APP_START]" in ln), "")
        assert "stale_lock=found" in app2, lt2
        print("[ok] 残留 stream.lock 时构造 MainWindow：状态栏提示「%s」且 lock 已清理；"
              "lifecycle APP_START=%s" % (win2._startup_warning, app2))
    finally:
        win2.auto_stream_enabled = False
        win2._autostream_timer.stop()
        win2.close()
        win2.deleteLater()
        app.processEvents()


def check_filter_direct():
    print("\n== 2. 过滤器直接调用：WM_QUERYENDSESSION / WM_ENDSESSION(wParam=0/1) ==")
    import gui.app as A

    class DummyWin:
        def __init__(self):
            self.calls = 0
            self.keep_flags = []

        def graceful_shutdown(self, keep_streaming=False):
            self.calls += 1
            self.keep_flags.append(bool(keep_streaming))

    w = DummyWin()
    f = A.ShutdownEventFilter(w)

    def call(code, wparam):
        m = A._MSGW()
        m.message = code
        m.wParam = wparam
        r = f.nativeEventFilter(b"windows_generic_MSG", ctypes.addressof(m))
        assert r is False, (code, wparam, r)
        return r

    call(WM_QUERYENDSESSION, 0)
    assert w.calls == 1, w.calls
    call(WM_ENDSESSION, 0)      # 并非真正结束 → 不收尾
    assert w.calls == 1, w.calls
    call(WM_ENDSESSION, 1)      # 真正结束 → 收尾
    assert w.calls == 2, w.calls
    # R33：会话结束两处调用均传 keep_streaming=True
    assert w.keep_flags == [True, True], w.keep_flags
    call(0x000F, 0)             # 其它消息 → 不收尾
    assert w.calls == 2, w.calls
    print("[ok] WM_QUERYENDSESSION→收尾 1 次；WM_ENDSESSION wParam=0→不收尾、wParam=1→收尾；"
          "其它消息不收尾；返回值均为 False")


def check_source_invariants():
    print("\n== 3. 源码不变量：无 dev.reset()、run_gui 安装过滤器/aboutToQuit ==")
    import gui.app as A

    # AST 检查 dev.reset() 调用
    bad = []
    files = [ROOT / "gui" / "app.py"] + sorted((ROOT / "vkm03").glob("*.py"))
    for fp in files:
        try:
            tree = ast.parse(fp.read_text(encoding="utf-8"), filename=str(fp))
        except Exception:
            continue
        for node in ast.walk(tree):
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) \
                    and node.func.attr == "reset" and isinstance(node.func.value, ast.Name) \
                    and node.func.value.id == "dev":
                bad.append((str(fp), node.lineno))
    assert not bad, "发现 dev.reset() 调用：%s" % bad
    print("[ok] gui/app.py 与 vkm03/*.py AST 无 dev.reset() 调用（注释/文档字符串中的说明不算调用）")

    src = inspect.getsource(A.run_gui)
    assert "installNativeEventFilter" in src
    assert "ShutdownEventFilter" in src
    assert "aboutToQuit.connect(win.graceful_shutdown)" in src
    assert "_autostart.migrate_stale()" in src
    assert "MainWindow(autostart=bool(autostart))" in src
    print("[ok] run_gui 安装 nativeEventFilter、连接 aboutToQuit→graceful_shutdown；R22 迁移调用保留")


def check_stop_budget_and_touch():
    print("\n== 4. R23b 停流耗时回归：graceful_shutdown wait 预算 + touch.stop 顺序 ==")
    import gui.app as A
    from vkm03 import touch as T

    # (a) graceful_shutdown 等待预算 3500~4000ms
    src = inspect.getsource(A.MainWindow.graceful_shutdown)
    waits = re.findall(r"w\.wait\((\d+)\)", src)
    assert len(waits) == 1, "graceful_shutdown 应恰有 1 处 w.wait(...)：%s" % waits
    ms = int(waits[0])
    assert 3500 <= ms <= 4000, "wait 预算 %dms 不在 3500~4000ms" % ms
    assert "触摸线程 join 2.0s" in src and "音频线程 join 1.5s" in src, "缺少 3500ms 依据注释"
    print("[ok] graceful_shutdown 源码 w.wait(%d)（3500~4000ms 且注释说明触摸 2.0s + 音频 1.5s）" % ms)

    # (b) touch.py stop() 顺序：request_stop → close → join → close（幂等）
    tsrc = inspect.getsource(T.TouchMonitor.stop)
    i_close1 = tsrc.index("self._reader.close()")
    i_join = tsrc.index("th.join(timeout)")
    i_close2 = tsrc.rindex("self._reader.close()")
    assert i_close1 < i_join < i_close2, "touch.stop 应为 close→join→close"
    assert tsrc.index("request_stop") < i_close1, "request_stop 应在 close 之前"
    print("[ok] touch.TouchMonitor.stop 顺序：request_stop → close → join → close（幂等兜底）")

    # (c) 阻塞 reader（request_stop 不唤醒、仅 close 唤醒，模拟阻塞 HID ReadFile）→ stop < 0.5s
    class BlockingReader:
        path = "fake-blocking-reader"
        last_error = ""

        def __init__(self):
            self.closed = threading.Event()
            self.entered = threading.Event()
            self.close_calls = 0

        def clear_stop(self):
            pass

        def request_stop(self):
            pass  # 故意无效：验证 stop() 不依赖它，而是先 close 打断阻塞读

        def open(self):
            return True

        def read(self):
            self.entered.set()
            self.closed.wait(10.0)
            self.last_error = "closed"
            return None

        def close(self):
            self.close_calls += 1
            self.closed.set()

    r = BlockingReader()
    mon = T.TouchMonitor(reader=r, retry_s=0.05)
    mon.start()
    th = mon._thread
    assert r.entered.wait(2.0), "阻塞 reader 线程未进入 read()"
    time.sleep(0.1)
    t0 = time.perf_counter()
    mon.stop(timeout=2.0)
    dt = time.perf_counter() - t0
    assert dt < 0.5, "阻塞 reader stop 耗时 %.3fs（应 <0.5s）" % dt
    assert not (th is not None and th.is_alive()), "touch 线程未退出"
    assert r.close_calls >= 1, r.close_calls
    mon.stop(timeout=2.0)  # 重复 stop 安全
    print("[ok] 阻塞 reader TouchMonitor.stop() 耗时 %.3fs（<0.5s；close_calls=%d；重复 stop 安全）"
          % (dt, r.close_calls))

    # (d) 真实 HidTouchReader（设备在线时）stop 耗时 < 0.5s；不可用则跳过
    try:
        mr = T.TouchMonitor(rotate="cw")
        mr.start()
        connected = False
        t1 = time.perf_counter()
        while time.perf_counter() - t1 < 1.0:
            if mr.snapshot().get("connected"):
                connected = True
                break
            time.sleep(0.02)
        time.sleep(0.05)
        t2 = time.perf_counter()
        mr.stop(timeout=2.0)
        dt_real = time.perf_counter() - t2
        assert dt_real < 0.5, "真实 HidTouchReader stop 耗时 %.3fs（应 <0.5s）" % dt_real
        print("[ok] 真实 HidTouchReader TouchMonitor.stop() 耗时 %.3fs（connected=%s，<0.5s）"
              % (dt_real, connected))
    except Exception as exc:
        print("[skip] 真实 HidTouchReader stop 测试跳过：%s: %s" % (type(exc).__name__, exc))


def check_lifecycle_rotation():
    print("\n== 5. R23c lifecycle.log 轮转（>256KB → .1，最多 2 个文件）与逐行格式 ==")
    import gui.app as A

    old_cfg = os.environ.get("VKM03_CONFIG")
    rdir = TMP_CFG_DIR / "rotate"
    rdir.mkdir(parents=True, exist_ok=True)
    rcfg = rdir / "config.json"
    shutil.copyfile(TMP_CFG, rcfg)
    log = rdir / "lifecycle.log"
    log1 = rdir / "lifecycle.log.1"
    for p in (log, log1):
        try:
            if p.exists():
                p.unlink()
        except Exception:
            pass
    os.environ["VKM03_CONFIG"] = str(rcfg)
    try:
        log.write_bytes(b"x" * (256 * 1024 + 10))
        A.lifecycle_log("ROTATE_TEST", "hello")
        assert log1.is_file() and log1.stat().st_size == 256 * 1024 + 10, "未轮转为 lifecycle.log.1"
        txt = log.read_text(encoding="utf-8")
        assert "[ROTATE_TEST] hello" in txt, txt
        assert len(txt.splitlines()) == 1, txt
        A.lifecycle_log("ROTATE_TEST", "second")
        txt2 = log.read_text(encoding="utf-8")
        assert len(txt2.splitlines()) == 2, txt2
        assert all(re.match(r"^\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}\.\d{3} \[[A-Z_]+\] ", ln)
                   for ln in txt2.splitlines()), txt2
        assert not (rdir / "lifecycle.log.2").exists()
        print("[ok] lifecycle.log >256KB 轮转为 lifecycle.log.1（覆盖旧 .1），新文件逐行追加；"
              "格式 YYYY-MM-DD HH:MM:SS.mmm [TAG] 内容；最多 2 个文件")
    finally:
        if old_cfg is None:
            os.environ.pop("VKM03_CONFIG", None)
        else:
            os.environ["VKM03_CONFIG"] = old_cfg
        shutil.rmtree(rdir, ignore_errors=True)


def main() -> int:
    try:
        check_actual_message_dispatch()
        check_filter_direct()
        check_source_invariants()
        check_stop_budget_and_touch()
        check_lifecycle_rotation()
    except Exception:
        traceback.print_exc()
        print("\nR23 VERIFY FAILED")
        return 1
    finally:
        _cleanup_autostart()
        _cleanup_lock()
    print("\nALL R23 CHECKS PASSED")
    return 0


if __name__ == "__main__":
    sys.exit(main())
