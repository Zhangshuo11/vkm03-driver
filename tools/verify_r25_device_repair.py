#!/usr/bin/env python3
"""VKM03 R25 验证：掉线自愈（一键修复 + 失败自动重试）。

mock 验证，不真弹 UAC、不真重启设备、不碰真实注册表。
覆盖：
  1. 问题设备检测解析（命中 / 未命中 / PowerShell 超时或报错安全返回）；
  2. 父链选择（Prolific hub / 直接 ROOT_HUB30 / 父链缺失安全降级）；
  3. repair_device 状态机（UAC 同意 rc=0 + 3 次轮询恢复 / UAC 拒绝 / rc≠0 /
     轮询超时 / 无 hub）+ [DEVICE_REPAIR] 日志字段；
  4. GUI 掉线自愈：
     - 检测命中显示提示 + 「修复副屏」按钮，未命中保持失败文案且不显示；
     - 点击修复（ok）→ 自动开推；UAC 拒绝 → 提示不崩；失败提示；
     - 自动重试：每 2s、60s 封顶、STREAM_FAILED 限流不刷屏、设备恢复自动推流、
       手动停止/关窗立即取消、不并发双 worker；
  5. 源码约束：无 dev.reset()；不向面板发新 HID 命令。

用法： python tools/verify_r25_device_repair.py
"""

from __future__ import annotations

import ast
import json
import os
import sys
import threading
import time
import traceback
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
OUT = ROOT / "_verify_out"
OUT.mkdir(parents=True, exist_ok=True)
os.environ["QT_QPA_PLATFORM"] = "offscreen"
TMP_CFG_DIR = OUT / "r25_tmp"
TMP_CFG_DIR.mkdir(parents=True, exist_ok=True)
TMP_CFG = TMP_CFG_DIR / "config.json"
os.environ["VKM03_CONFIG"] = str(TMP_CFG)
os.environ["VKM03_AUTOSTART_KEY"] = r"Software\VKM03R25Test\Run"
os.environ["VKM03_AUTOSTART_VALUE"] = "VKM03R25Test"

from vkm03.config import default_config, save_config  # noqa: E402
from vkm03 import device_repair as D  # noqa: E402


def _cleanup_test_key():
    try:
        import winreg
        for sub in (r"Software\VKM03R25Test\Run", r"Software\VKM03R25Test"):
            try:
                if "\\Run" in sub:
                    with winreg.OpenKey(winreg.HKEY_CURRENT_USER, sub, 0,
                                        winreg.KEY_SET_VALUE) as k:
                        try:
                            winreg.DeleteValue(k, "VKM03R25Test")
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


class Proc:
    def __init__(self, rc=0, out="", err=""):
        self.returncode = rc
        self.stdout = out
        self.stderr = err


# ───────────────────────── 1. 检测解析 ──────────────────────────────────────
def check_detect():
    print("\n== 1. 问题设备检测（PowerShell 解析 / 超时 / 报错安全） ==")
    seen_timeouts = []

    def run_found(cmd, timeout=5.0):
        seen_timeouts.append(timeout)
        assert "Get-PnpDevice" in cmd and "VID_0000&PID_0005" in cmd
        return Proc(0, json.dumps([{
            "InstanceId": r"USB\VID_0000&PID_0005\9&1875A037&0&1",
            "Status": "Error", "Problem": 43}]))

    dev = D.detect_problem_device(run_fn=run_found)
    assert dev is not None, dev
    assert dev["instance_id"] == r"USB\VID_0000&PID_0005\9&1875A037&0&1", dev
    assert dev["status"] == "Error" and str(dev["problem"]) == "43", dev
    assert seen_timeouts and max(seen_timeouts) <= 5.0, seen_timeouts
    print("[ok] 命中：InstanceId=%s Status=%s Problem=%s；检测超时≤5s"
          % (dev["instance_id"], dev["status"], dev["problem"]))

    # 单对象 JSON（ConvertTo-Json 对单条输出 dict）
    dev1 = D.detect_problem_device(run_fn=lambda cmd, timeout=5.0: Proc(0, json.dumps({
        "InstanceId": r"USB\VID_0000&PID_0005\9&X", "Status": "Error", "Problem": 43})))
    assert dev1 and dev1["instance_id"].endswith("9&X")

    # 未命中：空 / null / 其它 VID
    assert D.detect_problem_device(run_fn=lambda cmd, timeout=5.0: Proc(0, "")) is None
    assert D.detect_problem_device(run_fn=lambda cmd, timeout=5.0: Proc(0, "null")) is None
    assert D.detect_problem_device(run_fn=lambda cmd, timeout=5.0: Proc(0, json.dumps([
        {"InstanceId": r"USB\VID_345F&PID_9132\5&ABC", "Status": "OK", "Problem": 0}]))) is None
    print("[ok] 未命中（空/null/其它 VID）：返回 None，不误报")

    # 超时 / 非 0 退出 / 异常 / 非法 JSON：安全返回 []
    def run_timeout(cmd, timeout=5.0):
        raise TimeoutError("mock timeout")

    assert D.detect_problem_devices(run_fn=run_timeout) == []
    assert D.detect_problem_devices(run_fn=lambda cmd, timeout=5.0: Proc(1, "", "boom")) == []
    assert D.detect_problem_devices(run_fn=lambda cmd, timeout=5.0: Proc(0, "{bad json")) == []
    print("[ok] PowerShell 超时 / 非 0 退出 / 非法 JSON：安全返回空，不抛异常")


# ───────────────────────── 2. 父链选择 ──────────────────────────────────────
def check_parent_chain():
    print("\n== 2. 父链选择（Prolific hub / 直接 ROOT_HUB30 / 缺失降级） ==")
    inst = r"USB\VID_0000&PID_0005\9&1875A037&0&1"
    hub = r"USB\VID_067B&PID_2586\8&1dc14b6f&0&17"
    root = r"USB\ROOT_HUB30\7&32fcecfc&0&0"

    step_calls = {"n": 0}

    def run_chain(cmd, timeout=5.0):
        step_calls["n"] += 1
        if inst in cmd:
            return Proc(0, hub)
        if hub in cmd:
            return Proc(0, root)
        if root in cmd:
            return Proc(0, "")
        return Proc(0, "")

    chain = D.get_parent_chain(inst, run_fn=run_chain)
    assert chain == [hub, root], chain
    assert step_calls["n"] == 2, "逐层 mock 到 ROOT_HUB 应即停（2 次），实际 %d" % step_calls["n"]
    target, is_root, note = D.select_repair_target(chain)
    assert target == hub and is_root is False and "集线器" in note, (target, is_root, note)
    print("[ok] 父链 [Prolific hub → ROOT_HUB30] → 选非根 hub：%s（root=%s，逐层 mock 调用 2 次）"
          % (target, is_root))

    target2, is_root2, note2 = D.select_repair_target([root])
    assert target2 == root and is_root2 is True and "ROOT_HUB" in note2, (target2, is_root2, note2)
    print("[ok] 父级直接 ROOT_HUB30 → 选根集线器兜底：%s（root=%s，note=%s）"
          % (target2, is_root2, note2))

    # 父链缺失 / 异常 / 非 USB 父级：安全降级
    assert D.get_parent_chain(inst, run_fn=lambda cmd, timeout=5.0: Proc(0, "")) == []
    assert D.get_parent_chain(inst, run_fn=lambda cmd, timeout=5.0: Proc(1, "", "err")) == []

    def run_raise(cmd, timeout=5.0):
        raise RuntimeError("ps fail")

    assert D.get_parent_chain(inst, run_fn=run_raise) == []
    t3, r3, n3 = D.select_repair_target([])
    assert t3 is None and r3 is False and "未找到" in n3, (t3, r3, n3)
    assert D.select_repair_target(None)[0] is None
    assert D.select_repair_target([r"PCI\VEN_8086&DEV_1234"])[0] is None
    print("[ok] 父链缺失/异常/非 USB 父级：安全降级返回 None，不崩溃")

    # R25b：一次 PowerShell 取父链（批量输出解析 + 默认单调用路径）
    cmd = D.parent_chain_command(inst, max_depth=8)
    for tok in ("Get-PnpDevice -PresentOnly", "Get-PnpDeviceProperty",
                "DEVPKEY_Device_Parent", "ROOT_HUB", "USB\\*", inst):
        assert tok in cmd, (tok, cmd)
    assert D._parse_parent_chain_output(hub + "\n" + root + "\n") == [hub, root]
    assert D._parse_parent_chain_output(
        "\ufeff" + hub + "\n\nnull\n" + root + "\nPCI\\VEN_8086&DEV_1234\n") == [hub, root]
    assert D._parse_parent_chain_output(hub + "\n" + root, max_depth=1) == [hub]
    assert D._parse_parent_chain_output("PCI\\VEN_8086&DEV_1234\n") == []
    assert D._parse_parent_chain_output("") == []
    ps_calls = []
    orig_ps = D._run_powershell

    def fake_ps(command, timeout=5.0):
        ps_calls.append((command, timeout))
        return Proc(0, hub + "\n" + root + "\nPCI\\VEN_8086&DEV_1234\n")

    D._run_powershell = fake_ps
    try:
        batch_chain = D.get_parent_chain(inst)
    finally:
        D._run_powershell = orig_ps
    assert batch_chain == [hub, root], batch_chain
    assert len(ps_calls) == 1, "默认实现应仅 1 次 PowerShell，实际 %d" % len(ps_calls)
    assert ps_calls[0][1] <= 5.0, ps_calls[0][1]

    # 默认单调用失败安全：超时 / 非 0 退出
    def fake_ps_timeout(command, timeout=5.0):
        raise TimeoutError("mock timeout")

    D._run_powershell = fake_ps_timeout
    try:
        assert D.get_parent_chain(inst) == []
    finally:
        D._run_powershell = orig_ps
    D._run_powershell = lambda command, timeout=5.0: Proc(1, hub, "err")
    try:
        assert D.get_parent_chain(inst) == []
    finally:
        D._run_powershell = orig_ps
    print("[ok] R25b 单次 PowerShell 父链：1 次调用解析 [hub, ROOT_HUB]（遇非 USB 截断），"
          "超时/失败安全返回 []")


# ───────────────────────── 3. repair_device 状态机 ─────────────────────────
class FakeClock:
    def __init__(self):
        self.t = 100.0

    def now(self):
        return self.t

    def sleep(self, s):
        self.t += max(0.0, float(s))


def _chain_run(cmd, timeout=5.0):
    hub = r"USB\VID_067B&PID_2586\8&1dc14b6f&0&17"
    root = r"USB\ROOT_HUB30\7&32fcecfc&0&0"
    inst = r"USB\VID_0000&PID_0005\9&1875A037&0&1"
    if inst in cmd:
        return Proc(0, hub)
    if hub in cmd:
        return Proc(0, root)
    return Proc(0, "")


def check_repair_state_machine():
    print("\n== 3. repair_device 状态机 + [DEVICE_REPAIR] 日志字段 ==")
    inst = r"USB\VID_0000&PID_0005\9&1875A037&0&1"
    hub = r"USB\VID_067B&PID_2586\8&1dc14b6f&0&17"
    root = r"USB\ROOT_HUB30\7&32fcecfc&0&0"

    # 3a UAC 同意 + rc=0 + 轮询 3 次后设备出现 → 成功
    logs = []
    clk = FakeClock()
    polls = {"n": 0}

    def poll_3():
        polls["n"] += 1
        return polls["n"] >= 3

    def elev_ok(target, rc_file):
        assert target == hub and rc_file
        Path(rc_file).write_text("0", encoding="utf-8")
        return Proc(0, "", "")

    chain_calls = {"n": 0}

    def run_chain_count(cmd, timeout=5.0):
        chain_calls["n"] += 1
        return _chain_run(cmd, timeout)

    res = D.repair_device(inst, run_fn=run_chain_count, elevate_fn=elev_ok,
                          poll_fn=poll_3, sleep_fn=clk.sleep, clock_fn=clk.now,
                          timeout=15.0, interval=0.5,
                          log_fn=lambda tag, msg: logs.append((tag, msg)))
    assert chain_calls["n"] <= 2, "repair_device 父链调用次数应 ≤2，实际 %d" % chain_calls["n"]
    assert res["ok"] is True and res["recovered"] is True, res
    assert res["hub"] == hub and res["root"] is False and res["rc"] == 0, res
    assert res["polls"] == 3, res
    assert 900.0 <= res["elapsed_ms"] <= 1100.0, res
    assert len(logs) == 1 and logs[0][0] == "DEVICE_REPAIR", logs
    msg = logs[0][1]
    for token in ("detect_instance=" + inst, "hub=" + hub, "root=False",
                  "pnputil_rc=0", "recovered=True", "elapsed_ms=", "polls=3",
                  "result=ok"):
        assert token in msg, (token, msg)
    print("[ok] UAC 同意 rc=0 + 轮询 3 次恢复：ok=True hub=%s polls=3 elapsed=%.0fms"
          % (hub, res["elapsed_ms"]))
    print("     [DEVICE_REPAIR] %s" % msg)

    # 3b UAC 拒绝（取消）
    logs.clear()

    def elev_cancel(target, rc_file):
        raise PermissionError("The operation was canceled by the user")

    res = D.repair_device(inst, run_fn=_chain_run, elevate_fn=elev_cancel,
                          poll_fn=lambda: True, log_fn=lambda tag, msg: logs.append((tag, msg)))
    assert res["ok"] is False and res["cancelled"] is True and res["state"] == "cancelled", res
    assert logs and "result=cancelled" in logs[0][1] and "recovered=False" in logs[0][1], logs
    assert "pnputil_rc=None" in logs[0][1], logs
    print("[ok] UAC 拒绝：state=cancelled，不崩溃；日志 result=cancelled pnputil_rc=None")

    # 3c rc != 0
    logs.clear()

    def elev_rc5(target, rc_file):
        Path(rc_file).write_text("5", encoding="utf-8")
        return Proc(0, "", "")

    res = D.repair_device(inst, run_fn=_chain_run, elevate_fn=elev_rc5,
                          poll_fn=lambda: True, log_fn=lambda tag, msg: logs.append((tag, msg)))
    assert res["ok"] is False and res["rc"] == 5 and res["state"] == "failed", res
    assert logs and "pnputil_rc=5" in logs[0][1] and "result=pnputil_failed" in logs[0][1], logs
    print("[ok] pnputil rc=5：state=failed rc=5；日志 result=pnputil_failed")

    # 3d 轮询超时
    logs.clear()
    clk = FakeClock()
    res = D.repair_device(inst, run_fn=_chain_run, elevate_fn=elev_ok,
                          poll_fn=lambda: False, sleep_fn=clk.sleep, clock_fn=clk.now,
                          timeout=1.0, interval=0.5,
                          log_fn=lambda tag, msg: logs.append((tag, msg)))
    assert res["ok"] is False and res["state"] == "timeout" and res["recovered"] is False, res
    assert res["polls"] >= 3, res
    assert logs and "result=timeout" in logs[0][1] and "recovered=False" in logs[0][1], logs
    print("[ok] 轮询超时（timeout=1.0s）：state=timeout polls=%d，不崩溃；日志 result=timeout"
          % res["polls"])

    # 3e 无父链 / 无 hub
    logs.clear()
    res = D.repair_device(inst, run_fn=lambda cmd, timeout=5.0: Proc(0, ""),
                          elevate_fn=elev_ok, poll_fn=lambda: True,
                          log_fn=lambda tag, msg: logs.append((tag, msg)))
    assert res["ok"] is False and res["state"] == "no_hub", res
    assert logs and "hub=-" in logs[0][1] and "result=no_hub" in logs[0][1], logs
    print("[ok] 父链缺失：state=no_hub 安全降级；日志 hub=- result=no_hub")

    # 3f 直接 ROOT_HUB30 目标 + root=True 日志
    logs.clear()
    clk = FakeClock()
    res = D.repair_device(
        inst,
        run_fn=lambda cmd, timeout=5.0: Proc(0, root if inst in cmd else ""),
        elevate_fn=lambda target, rc_file: (Path(rc_file).write_text("0", encoding="utf-8")
                                            or Proc(0, "", "")),
        poll_fn=lambda: True, sleep_fn=clk.sleep, clock_fn=clk.now,
        log_fn=lambda tag, msg: logs.append((tag, msg)))
    assert res["ok"] is True and res["hub"] == root and res["root"] is True, res
    assert logs and ("hub=" + root) in logs[0][1] and "root=True" in logs[0][1], logs
    print("[ok] 父级直接 ROOT_HUB30：hub=%s root=True 写入日志" % root)

    # 3g R25b：repair_device 默认批量父链端到端 mock（1 次 PowerShell，日志字段不变）
    logs.clear()
    clk = FakeClock()
    ps_calls = []
    orig_ps = D._run_powershell

    def fake_ps(command, timeout=5.0):
        ps_calls.append((command, timeout))
        return Proc(0, hub + "\n" + root + "\n")

    D._run_powershell = fake_ps
    try:
        res = D.repair_device(
            inst, elevate_fn=elev_ok, poll_fn=lambda: True,
            sleep_fn=clk.sleep, clock_fn=clk.now,
            log_fn=lambda tag, msg: logs.append((tag, msg)))
    finally:
        D._run_powershell = orig_ps
    assert res["ok"] is True and res["hub"] == hub and res["root"] is False, res
    assert res["chain"] == [hub, root], res["chain"]
    assert len(ps_calls) == 1, "repair_device 默认父链应 1 次 PowerShell，实际 %d" % len(ps_calls)
    msg = logs[0][1]
    for token in ("detect_instance=" + inst, "hub=" + hub, "root=False",
                  "pnputil_rc=0", "recovered=True", "elapsed_ms=", "polls=1",
                  "result=ok"):
        assert token in msg, (token, msg)
    print("[ok] repair_device 默认批量父链：父链 PowerShell 调用 1 次，hub=%s，日志字段不变" % hub)


# ───────────────────────── 4. GUI 掉线自愈 ──────────────────────────────────
def _lifecycle_text():
    p = TMP_CFG_DIR / "lifecycle.log"
    return p.read_text(encoding="utf-8", errors="replace") if p.is_file() else ""


def _clear_lifecycle():
    for n in ("lifecycle.log", "lifecycle.log.1"):
        p = TMP_CFG_DIR / n
        try:
            if p.exists():
                p.unlink()
        except Exception:
            pass


def _pump(app, cond, timeout):
    t0 = time.perf_counter()
    while time.perf_counter() - t0 < timeout:
        app.processEvents()
        if cond():
            return time.perf_counter() - t0
        time.sleep(0.01)
    return None


def check_gui_selfheal():
    print("\n== 4. GUI 掉线自愈（检测提示 / 一键修复 / 自动重试 / 限流 / 取消） ==")
    save_config(default_config(), TMP_CFG)
    _clear_lifecycle()
    import gui.app as A
    from PySide6 import QtCore, QtWidgets
    app = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])

    class MockWorker(QtCore.QObject):
        log = QtCore.Signal(str)
        done = QtCore.Signal(str)
        failed = QtCore.Signal(str)
        mode_swipe = QtCore.Signal(int)
        finished = QtCore.Signal()
        starts = []
        device_ready = False
        pending_connect = False

        def __init__(self, cfg, parent=None):
            super().__init__(parent)
            self.cfg = dict(cfg)
            self.stop_event = threading.Event()
            self.running = False
            self.updates = []
            MockWorker.starts.append(self)

        def start(self):
            self.running = True
            if MockWorker.pending_connect:
                return      # 模拟连接中：保持运行但暂不成功/失败
            QtCore.QTimer.singleShot(10, self._behavior)

        def _behavior(self):
            if not self.running:
                return
            if MockWorker.device_ready:
                self.log.emit("[stream] 已接管副屏，开始推流（帧头 mock）")
            else:
                self.running = False
                self.failed.emit("RuntimeError: 找不到 HID 接口 (VID=345F PID=9132)。"
                                 "检查设备是否插好、以及 MI_00 是否被占用（官方 Myth.cool 开着会抢）。")
                self.finished.emit()

        def isRunning(self):
            return self.running

        def update_cfg(self, cfg):
            self.cfg = dict(cfg)
            self.updates.append(self.cfg)
            return True

        def wait(self, timeout=None):
            self.running = False
            return True

    orig_worker = A.StreamWorker
    orig_detect = A.device_repair_mod.detect_problem_device
    orig_repair = A.device_repair_mod.repair_device
    A.StreamWorker = MockWorker
    win = None
    try:
        # 4a 检测命中 UI：显示提示与「修复副屏」按钮
        detected = {"instance_id": r"USB\VID_0000&PID_0005\9&1875A037&0&1",
                    "status": "Error", "problem": 43}
        detect_calls = {"n": 0}

        def fake_detect():
            detect_calls["n"] += 1
            return dict(detected)

        A.device_repair_mod.detect_problem_device = fake_detect
        MockWorker.starts.clear()
        MockWorker.device_ready = False
        MockWorker.pending_connect = False
        win = A.MainWindow()
        win._preview_started = True
        win.show()
        app.processEvents()
        assert win.btn_repair.isVisible() is False, "初始不应显示修复按钮"
        win._start_stream_with_cfg(win.cfg)
        assert _pump(app, lambda: win.btn_repair.isVisible(), 1.5) is not None, \
            "检测命中后未显示「修复副屏」按钮"
        assert win.lbl_status.text() == win.DEVICE_DOWN_MSG, win.lbl_status.text()
        assert win._retry_active and win._retry_timer.isActive()
        assert win.btn_stream.text() == "停止", win.btn_stream.text()
        assert win._detected_problem_device and \
            win._detected_problem_device["instance_id"] == detected["instance_id"]
        print("[ok] 检测命中：按钮可见、状态栏「%s」、进入等待恢复（timer 激活，按钮=停止）"
              % win.lbl_status.text())

        # 4b 未命中：不显示按钮，保持原有失败文案
        win.close()
        app.processEvents()
        none_calls = {"n": 0}

        def fake_detect_none():
            none_calls["n"] += 1
            return None

        A.device_repair_mod.detect_problem_device = fake_detect_none
        MockWorker.starts.clear()
        win = A.MainWindow()
        win._preview_started = True
        win.show()
        app.processEvents()
        win._start_stream_with_cfg(win.cfg)
        assert _pump(app, lambda: win._retry_active and none_calls["n"] >= 1, 1.5) is not None
        assert _pump(app, lambda: "推流失败" in win.lbl_status.text(), 1.0) is not None, \
            win.lbl_status.text()
        assert win.btn_repair.isVisible() is False
        assert win._detected_problem_device is None
        print("[ok] 检测未命中：不显示修复按钮，状态栏保持失败文案「%s」"
              % win.lbl_status.text()[:60])

        # 4c 自动重试限流 + 每 2s + 60s 封顶 + 手动停止/关窗取消
        _clear_lifecycle()
        assert win._retry_timer.interval() == 2000
        t0 = time.perf_counter()
        # 等真实 2s 定时器触发第一次重试（MockWorker 仍失败）
        assert _pump(app, lambda: win._retry_count >= 1, 2.8) is not None, \
            "2s 后未触发第 1 次重试"
        retry_dt = time.perf_counter() - t0
        assert 1.5 <= retry_dt <= 2.8, retry_dt
        assert _pump(app, lambda: not win._retry_attempt_in_progress
                     and win.worker is None, 1.0) is not None
        assert len(MockWorker.starts) == 2, len(MockWorker.starts)   # 初次 + 1 次重试
        # 连续再失败 3 次：STREAM_FAILED 不刷屏（仅首次 1 条）
        for _ in range(3):
            w = win.worker
            win._on_stream_failed(
                "RuntimeError: 找不到 HID 接口 (VID=345F PID=9132)。", w)
            app.processEvents()
        txt = _lifecycle_text()
        n_fail = txt.count("[STREAM_FAILED]")
        assert n_fail == 1, "重试期间 STREAM_FAILED 应限流为 1 条，实际 %d\n%s" % (n_fail, txt)
        print("[ok] 自动重试：interval=2000ms，首次重试实测 %.2fs；同错误连续失败 STREAM_FAILED 仅 1 条（限流）"
              % retry_dt)

        # 60s 封顶（模拟已过 60s）
        win._retry_started_at = time.perf_counter() - 61.0
        n_before = len(MockWorker.starts)
        win._on_retry_timeout()
        app.processEvents()
        assert not win._retry_active and not win._retry_timer.isActive()
        assert len(MockWorker.starts) == n_before, "超时后不应再起新 worker"
        assert "超时" in win.lbl_status.text() and win.btn_stream.text() == "推流", \
            win.lbl_status.text()
        print("[ok] 60s 封顶：超时后停止重试、不再起 worker，状态「%s」" % win.lbl_status.text())

        # 手动停止：等待恢复中点击「停止」立即取消重试
        win.close()
        app.processEvents()
        MockWorker.starts.clear()
        win = A.MainWindow()
        win._preview_started = True
        win.show()
        app.processEvents()
        win._start_stream_with_cfg(win.cfg)
        assert _pump(app, lambda: win._retry_active, 1.0) is not None
        assert win.btn_stream.text() == "停止"
        win.toggle_stream()
        app.processEvents()
        assert not win._retry_active and not win._retry_timer.isActive()
        assert win.btn_stream.text() == "推流" and win.btn_stream.isEnabled()
        assert "已停止" in win.lbl_status.text(), win.lbl_status.text()
        # 手动再点推流：立即重试并清零
        n_before = len(MockWorker.starts)
        win.toggle_stream()
        app.processEvents()
        assert len(MockWorker.starts) == n_before + 1, "手动点推流未立即启动"
        assert win._retry_count == 0 and not win._retry_active
        print("[ok] 手动停止：立即取消重试定时器、按钮回「推流」；再次手动点推流立即重试并清零")

        # 4d 设备恢复自动推流 + STREAM_START + 不并发双 worker
        win.close()
        app.processEvents()
        _clear_lifecycle()
        MockWorker.starts.clear()
        MockWorker.device_ready = False
        MockWorker.pending_connect = False
        win = A.MainWindow()
        win._preview_started = True
        win.show()
        app.processEvents()
        win._start_stream_with_cfg(win.cfg)
        assert _pump(app, lambda: win._retry_active and win.worker is None, 1.0) is not None
        # 模拟重试尝试中（连接中保持运行）：并发调用 _on_retry_timeout/_restart_stream_with 不应起第二个 worker
        MockWorker.pending_connect = True
        win._on_retry_timeout()
        app.processEvents()
        running_workers = [w for w in MockWorker.starts if w.isRunning()]
        assert len(running_workers) == 1, [id(w) for w in running_workers]
        n_starts = len(MockWorker.starts)
        win._on_retry_timeout()
        win._restart_stream_with(win.cfg)
        win._autostream_fire()
        app.processEvents()
        assert len(MockWorker.starts) == n_starts, "已有重试 worker 时并发起了第二个 worker"
        assert len([w for w in MockWorker.starts if w.isRunning()]) == 1
        # 设备恢复：让当前重试 worker 成功接管
        MockWorker.pending_connect = False
        MockWorker.device_ready = True
        win.worker.log.emit("[stream] 已接管副屏，开始推流（帧头 mock）")
        app.processEvents()
        assert not win._retry_active and not win._retry_timer.isActive(), "恢复后未清理重试状态"
        assert win._last_stream_error == "" and win.btn_stream.text() == "停止"
        assert "[STREAM_START]" in _lifecycle_text(), _lifecycle_text()
        assert win.worker is not None and win.worker.isRunning()
        print("[ok] 设备恢复：自动写 STREAM_START、清重试状态、继续推流；并发点击/配置变更未起第二个 worker")

        # 4e 一键修复：ok → 自动开推；UAC 取消 → 提示不崩
        win.close()
        app.processEvents()
        _clear_lifecycle()
        MockWorker.starts.clear()
        MockWorker.device_ready = False
        MockWorker.pending_connect = False
        A.device_repair_mod.detect_problem_device = fake_detect
        repair_result = {"box": {"ok": True, "state": "ok", "cancelled": False,
                                 "hub": r"USB\VID_067B&PID_2586\8&1dc14b6f&0&17",
                                 "rc": 0, "elapsed_ms": 1000.0, "polls": 3}}
        repair_calls = []

        def fake_repair(inst, log_fn=None, **kw):
            repair_calls.append(inst)
            return dict(repair_result["box"])

        A.device_repair_mod.repair_device = fake_repair
        win = A.MainWindow()
        win._preview_started = True
        win.show()
        app.processEvents()
        win._start_stream_with_cfg(win.cfg)
        assert _pump(app, lambda: win.btn_repair.isVisible(), 1.5) is not None
        MockWorker.device_ready = True
        win.repair_device_clicked()
        assert _pump(app, lambda: len(repair_calls) == 1, 1.0) is not None
        # 修复成功返回后会自动开推
        assert _pump(app, lambda: win.worker is not None and win.worker.isRunning()
                     and not win._retry_active, 2.0) is not None, \
            (win.lbl_status.text(), win._retry_active, win.worker)
        assert win.btn_repair.isVisible() is False
        assert "[STREAM_START]" in _lifecycle_text()
        print("[ok] 点击「修复副屏」成功：后台执行修复 → 自动开推（STREAM_START），按钮隐藏")

        # UAC 取消
        win.close()
        app.processEvents()
        MockWorker.starts.clear()
        MockWorker.device_ready = False
        repair_result["box"] = {"ok": False, "state": "cancelled", "cancelled": True,
                                "error": "The operation was canceled by the user"}
        win = A.MainWindow()
        win._preview_started = True
        win.show()
        app.processEvents()
        win._start_stream_with_cfg(win.cfg)
        assert _pump(app, lambda: win.btn_repair.isVisible(), 1.5) is not None
        win.repair_device_clicked()
        assert _pump(app, lambda: win.lbl_status.text() == win.REPAIR_CANCELLED_MSG, 1.5) is not None, \
            win.lbl_status.text()
        assert win.btn_repair.isVisible() and win.btn_repair.isEnabled()
        assert win._retry_timer.isActive(), "修复取消后应继续自动重试"
        print("[ok] UAC 取消：状态「%s」，按钮恢复可用、自动重试继续，不崩溃"
              % win.lbl_status.text())

        # 4f 关窗立即停重试且 graceful_shutdown 不被拖慢
        win._repair_in_progress = False
        t0 = time.perf_counter()
        win.graceful_shutdown()
        shut_ms = (time.perf_counter() - t0) * 1000.0
        assert not win._retry_timer.isActive() and not win._retry_active
        assert shut_ms <= 1000.0, "关窗收尾耗时 %.1fms > 1s" % shut_ms
        assert "[SHUTDOWN_END]" in _lifecycle_text()
        print("[ok] 关窗/关机：立即停掉重试定时器，graceful_shutdown %.1fms（不拖慢 R23c 收尾）" % shut_ms)
    finally:
        A.StreamWorker = orig_worker
        A.device_repair_mod.detect_problem_device = orig_detect
        A.device_repair_mod.repair_device = orig_repair
        try:
            if win is not None:
                win.auto_stream_enabled = False
                win._autostream_timer.stop()
                win._retry_timer.stop()
                win.close()
                win.deleteLater()
                app.processEvents()
        except Exception:
            pass


# ───────────────────────── 5. 源码约束 ──────────────────────────────────────
def check_source():
    print("\n== 5. 源码约束 ==")
    bad = []
    files = [ROOT / "gui" / "app.py", ROOT / "vkm03" / "device_repair.py"] + \
        sorted((ROOT / "vkm03").glob("*.py"))
    seen = set()
    for fp in files:
        if fp in seen:
            continue
        seen.add(fp)
        try:
            tree = ast.parse(fp.read_text(encoding="utf-8"), filename=str(fp))
        except Exception:
            continue
        for node in ast.walk(tree):
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) \
                    and node.func.attr == "reset" and isinstance(node.func.value, ast.Name) \
                    and node.func.value.id == "dev":
                bad.append((str(fp), node.lineno))
    assert not bad, "发现 dev.reset()：%s" % bad
    # device_repair 只用 PowerShell/pnputil，不 import protocol/panel/hid.set_feature
    src = (ROOT / "vkm03" / "device_repair.py").read_text(encoding="utf-8")
    assert "set_feature" not in src and "protocol" not in src
    assert "pnputil.exe /restart-device" in src
    assert "Start-Process" in src and "-Verb RunAs" in src and "-WindowStyle Hidden" in src
    print("[ok] 无 dev.reset()；device_repair 仅用 PowerShell/pnputil，不向面板发 HID 命令")


def main() -> int:
    try:
        check_detect()
        check_parent_chain()
        check_repair_state_machine()
        check_gui_selfheal()
        check_source()
    except Exception:
        traceback.print_exc()
        print("\nR25 VERIFY FAILED")
        return 1
    finally:
        _cleanup_test_key()
        try:
            for p in (TMP_CFG_DIR / "stream.lock",):
                if p.exists():
                    p.unlink()
        except Exception:
            pass
    print("\nALL R25 CHECKS PASSED")
    return 0


if __name__ == "__main__":
    sys.exit(main())
