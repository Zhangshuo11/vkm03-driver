"""VKM03 R25：副屏掉线自愈辅助（问题设备检测 / 父级集线器定位 / 提权 pnputil 重启 / 恢复轮询）。

约束：
- 只用 Windows 自带 PowerShell + pnputil，不新增第三方依赖；
- 不向面板发送任何 HID 命令，不调用 dev.reset()；
- 所有外部调用都有超时/异常兜底，失败安全返回，不抛出到 UI；
- 所有函数支持注入 run_fn/elevate_fn/poll_fn/sleep_fn/clock_fn，便于 mock 验证。
"""

from __future__ import annotations

import base64
import json
import os
import subprocess
import sys
import tempfile
import time
from pathlib import Path

PROBLEM_VID_PID_PREFIX = "USB\\VID_0000&PID_0005"
REPAIR_LOG_TAG = "DEVICE_REPAIR"
REPAIR_POLL_TIMEOUT_S = 15.0
REPAIR_POLL_INTERVAL_S = 0.5
CREATE_NO_WINDOW = 0x08000000 if sys.platform == "win32" else 0


def _ps_quote(s: str) -> str:
    return "'" + str(s).replace("'", "''") + "'"


def _run_powershell(command: str, timeout: float = 5.0):
    """隐藏窗口运行 PowerShell，带超时；返回 CompletedProcess。"""
    args = ["powershell.exe", "-NoProfile", "-NonInteractive",
            "-ExecutionPolicy", "Bypass", "-Command", command]
    return subprocess.run(
        args, capture_output=True, text=True, encoding="utf-8", errors="replace",
        timeout=max(0.1, float(timeout)), creationflags=CREATE_NO_WINDOW)


def _call_ps(run_fn, command: str, timeout: float):
    fn = run_fn or _run_powershell
    try:
        return fn(command, timeout=timeout)
    except TypeError:
        return fn(command)


def _proc_stdout(proc) -> str:
    if proc is None:
        return ""
    if isinstance(proc, str):
        return proc
    out = getattr(proc, "stdout", "") or ""
    if isinstance(out, bytes):
        out = out.decode("utf-8", errors="replace")
    return str(out)


def _proc_rc(proc):
    if proc is None or isinstance(proc, str):
        return 0
    return getattr(proc, "returncode", 0)


def _proc_stderr(proc) -> str:
    if proc is None or isinstance(proc, str):
        return ""
    err = getattr(proc, "stderr", "") or ""
    if isinstance(err, bytes):
        err = err.decode("utf-8", errors="replace")
    return str(err)


def _ci_get(d: dict, *names):
    lower = {str(k).lower(): v for k, v in (d or {}).items()}
    for n in names:
        if n.lower() in lower:
            return lower[n.lower()]
    return None


def detect_command() -> str:
    return (
        "$ErrorActionPreference='SilentlyContinue';"
        "[Console]::OutputEncoding=[Text.Encoding]::UTF8;"
        "Get-PnpDevice -PresentOnly -ErrorAction SilentlyContinue | "
        "Where-Object { $_.InstanceId -like '%s*' } | "
        "Select-Object InstanceId,Status,Problem | ConvertTo-Json -Compress"
        % PROBLEM_VID_PID_PREFIX.replace("'", "''"))


def detect_problem_devices(run_fn=None, timeout: float = 5.0) -> list[dict]:
    """检测 USB\\VID_0000&PID_0005* 问题设备（PowerShell 隐藏子进程，超时/异常安全返回 []）。"""
    try:
        proc = _call_ps(run_fn, detect_command(), timeout)
        if _proc_rc(proc) not in (0, None):
            return []
        text = _proc_stdout(proc).strip().lstrip("\ufeff")
        if not text or text.lower() in ("null", "none"):
            return []
        try:
            data = json.loads(text)
        except Exception:
            # 个别环境可能输出多行 JSON；尝试逐行解析
            data = []
            for ln in text.splitlines():
                ln = ln.strip().rstrip(",")
                if not ln:
                    continue
                try:
                    data.append(json.loads(ln))
                except Exception:
                    pass
        if isinstance(data, dict):
            data = [data]
        if not isinstance(data, list):
            return []
        out = []
        prefix = PROBLEM_VID_PID_PREFIX.upper()
        for obj in data:
            if not isinstance(obj, dict):
                continue
            inst = _ci_get(obj, "InstanceId", "instance_id")
            if not inst:
                continue
            inst = str(inst).strip()
            if not inst.upper().startswith(prefix):
                continue
            out.append({
                "instance_id": inst,
                "status": str(_ci_get(obj, "Status", "status") or ""),
                "problem": _ci_get(obj, "Problem", "problem"),
                "raw": obj,
            })
        return out
    except Exception:
        return []


def detect_problem_device(run_fn=None, timeout: float = 5.0):
    devs = detect_problem_devices(run_fn=run_fn, timeout=timeout)
    return devs[0] if devs else None


def parent_command(instance_id: str) -> str:
    return (
        "$ErrorActionPreference='SilentlyContinue';"
        "[Console]::OutputEncoding=[Text.Encoding]::UTF8;"
        "(Get-PnpDeviceProperty -InstanceId %s -KeyName 'DEVPKEY_Device_Parent' "
        "-ErrorAction SilentlyContinue).Data" % _ps_quote(instance_id))


def parent_chain_command(instance_id: str, max_depth: int = 8) -> str:
    """R25b：一次 PowerShell 调用内循环取父链，遇空/ROOT_HUB/非 USB 父级即停。

    优化点：先 Get-PnpDevice -PresentOnly 一次取回设备对象表，循环内用
    Get-PnpDeviceProperty -InputObject 查 DEVPKEY_Device_Parent（约 3~30ms/次）；
    直接 -InstanceId 每次会重新解析 Win32_PnPEntity（本机 ~2s/次，3 层 >6s）。
    对象表中找不到时回退 -InstanceId。
    """
    depth = max(1, int(max_depth))
    return (
        "$ErrorActionPreference='SilentlyContinue';"
        "[Console]::OutputEncoding=[Text.Encoding]::UTF8;"
        "$cur=%s;"
        "$all=@(Get-PnpDevice -PresentOnly -ErrorAction SilentlyContinue);"
        "$map=@{};"
        "foreach ($d in $all) { $map[([string]$d.InstanceId).ToUpper()]=$d };"
        "$seen=@{};"
        "for ($i=0; $i -lt %d; $i++) {"
        "$d=$map[$cur.ToUpper()];"
        "if ($null -ne $d) {"
        "$p=(Get-PnpDeviceProperty -InputObject $d -KeyName 'DEVPKEY_Device_Parent' "
        "-ErrorAction SilentlyContinue).Data"
        "} else {"
        "$p=(Get-PnpDeviceProperty -InstanceId $cur -KeyName 'DEVPKEY_Device_Parent' "
        "-ErrorAction SilentlyContinue).Data"
        "};"
        "if ([string]::IsNullOrWhiteSpace([string]$p)) { break };"
        "$p=([string]$p).Trim();"
        "if ($p -notlike 'USB\\*') { break };"
        "if ($seen.ContainsKey($p.ToUpper())) { break };"
        "$seen[$p.ToUpper()]=$true;"
        "Write-Output $p;"
        "if ($p -like 'USB\\ROOT_HUB*') { break };"
        "$cur=$p"
        "}" % (_ps_quote(instance_id), depth))


def _parse_parent_chain_output(text: str, max_depth: int = 8) -> list[str]:
    """解析一次 PowerShell 输出的父链（每行一个实例 ID，最近父级在前）。"""
    chain: list[str] = []
    seen = set()
    limit = max(1, int(max_depth))
    for ln in str(text or "").lstrip("\ufeff").splitlines():
        s = ln.strip().lstrip("\ufeff")
        if not s or s.lower() in ("null", "none"):
            continue
        up = s.upper()
        if not up.startswith("USB\\"):
            break       # 非 USB 父级（PCI\、ACPI\、HID\ 等）不纳入父链，立即停止
        if up in seen:
            break
        seen.add(up)
        chain.append(s)
        if len(chain) >= limit:
            break
        if "ROOT_HUB" in up:
            break       # ROOT_HUB 本身保留（选根集线器兜底），再往上不再查
    return chain


def _get_parent_chain_stepwise(cur: str, run_fn, timeout: float,
                               max_depth: int) -> list[str]:
    """注入 run_fn 时保留逐层调用路径（兼容现有单层 mock 测试）。"""
    chain: list[str] = []
    seen = set()
    for _ in range(max_depth):
        try:
            proc = _call_ps(run_fn, parent_command(cur), timeout)
            if _proc_rc(proc) not in (0, None):
                break
            text = _proc_stdout(proc).strip().lstrip("\ufeff")
        except Exception:
            break
        parent = ""
        for ln in text.splitlines():
            s = ln.strip()
            if s and s.lower() not in ("null", "none"):
                parent = s
                break
        if not parent or parent in seen or parent == cur:
            break
        up = parent.upper()
        if not up.startswith("USB\\"):
            break       # 非 USB 父级不纳入父链，立即停止
        seen.add(parent)
        chain.append(parent)
        if "ROOT_HUB" in up:
            break       # ROOT_HUB 本身保留后停止，避免继续查询上层
        cur = parent
    return chain


def get_parent_chain(instance_id: str, run_fn=None, timeout: float = 5.0,
                     max_depth: int = 8) -> list[str]:
    r"""沿 DEVPKEY_Device_Parent 向上取父级实例 ID 列表（最近父级在前）；失败安全返回已取到的部分。

    R25b：默认实现只起 1 次 PowerShell，在 PS 内循环向上（最多 max_depth 层）；
    遇空/null、ROOT_HUB*（保留该层后停止）或非 USB 父级（PCI\、ACPI\ 等）即停。
    注入 run_fn 时仍走逐层调用，兼容单层 mock 测试。
    """
    cur = str(instance_id or "").strip()
    if not cur:
        return []
    if run_fn is not None:
        return _get_parent_chain_stepwise(cur, run_fn, timeout, max_depth)
    try:
        proc = _call_ps(_run_powershell,
                        parent_chain_command(cur, max_depth=max_depth), timeout)
        if _proc_rc(proc) not in (0, None):
            return []
        return _parse_parent_chain_output(_proc_stdout(proc), max_depth=max_depth)
    except Exception:
        return []


def select_repair_target(chain: list[str] | None):
    """从父链选择最近的 USB 集线器：优先非 ROOT_HUB 的 USB 父级，否则根集线器。

    返回 (target_instance_id|None, is_root_hub: bool, note: str)。
    """
    items = [str(x).strip() for x in (chain or []) if str(x).strip()]
    for p in items:
        up = p.upper()
        if up.startswith("USB\\") and "ROOT_HUB" not in up:
            return p, False, "选择最近的 USB 集线器父级"
    for p in items:
        up = p.upper()
        if up.startswith("USB\\") and "ROOT_HUB" in up:
            return p, True, "父级直接是 ROOT_HUB，使用根集线器兜底"
    return None, False, "父链中未找到 USB 集线器"


def _is_cancel_error(text: str) -> bool:
    low = (text or "").lower()
    return any(k in low for k in ("cancel", "denied", "uac", "取消", "拒绝"))


def run_elevated_pnputil(target_id: str, rc_file: str | None = None,
                         elevate_fn=None, timeout: float = 60.0) -> dict:
    """提权执行 pnputil /restart-device <target>；内层把退出码写 rc_file 供判断。

    返回 dict: ok, rc, state(ok/cancelled/failed/timeout), error, target。
    """
    target = str(target_id or "").strip()
    if not target:
        return {"ok": False, "rc": None, "state": "failed", "error": "空集线器实例 ID", "target": ""}
    rc_path = Path(rc_file) if rc_file else None
    if rc_path is not None:
        try:
            rc_path.unlink(missing_ok=True)
        except Exception:
            pass
    proc = None
    try:
        if elevate_fn is not None:
            proc = elevate_fn(target, str(rc_path) if rc_path else "")
        else:
            if rc_path is None:
                fd, name = tempfile.mkstemp(prefix="vkm03_repair_", suffix=".rc")
                os.close(fd)
                rc_path = Path(name)
            inner = (
                "$ErrorActionPreference='Continue';"
                "& pnputil.exe /restart-device %s;"
                "$code=$LASTEXITCODE;"
                "try { [System.IO.File]::WriteAllText(%s, [string]$code) } catch {};"
                "exit $code" % (_ps_quote(target), _ps_quote(str(rc_path)))
            )
            encoded = base64.b64encode(inner.encode("utf-16le")).decode("ascii")
            outer = (
                "$ErrorActionPreference='Stop';"
                "Start-Process -FilePath 'powershell.exe' -Verb RunAs -WindowStyle Hidden "
                "-ArgumentList @('-NoProfile','-NonInteractive','-ExecutionPolicy','Bypass',"
                "'-EncodedCommand', %s) -Wait" % _ps_quote(encoded)
            )
            proc = _call_ps(_run_powershell, outer, timeout)
    except subprocess.TimeoutExpired:
        _cleanup_rc(rc_path)
        return {"ok": False, "rc": None, "state": "timeout",
                "error": "提权执行超时", "target": target}
    except Exception as exc:
        msg = "%s: %s" % (type(exc).__name__, exc)
        _cleanup_rc(rc_path)
        return {"ok": False, "rc": None,
                "state": "cancelled" if _is_cancel_error(msg) else "failed",
                "error": msg, "target": target}

    rc = None
    if rc_path is not None:
        try:
            if rc_path.is_file():
                txt = rc_path.read_text(encoding="utf-8", errors="replace").strip()
                if txt.lstrip("+-").isdigit():
                    rc = int(txt)
        except Exception:
            rc = None
        _cleanup_rc(rc_path)

    outer_rc = _proc_rc(proc)
    err = _proc_stderr(proc).strip()
    if rc is not None:
        if rc == 0:
            return {"ok": True, "rc": 0, "state": "ok", "error": "", "target": target}
        return {"ok": False, "rc": rc, "state": "failed",
                "error": "pnputil rc=%d%s" % (rc, ("；" + err[:200]) if err else ""),
                "target": target}
    if outer_rc not in (0, None):
        return {"ok": False, "rc": None,
                "state": "cancelled" if _is_cancel_error(err) else "failed",
                "error": err[:300] or "提权执行失败（outer_rc=%s）" % outer_rc,
                "target": target}
    if _is_cancel_error(err):
        return {"ok": False, "rc": None, "state": "cancelled",
                "error": err[:300], "target": target}
    return {"ok": False, "rc": None, "state": "failed",
            "error": "未取得 pnputil 退出码（UAC 可能被取消）" + (("；" + err[:200]) if err else ""),
            "target": target}


def _cleanup_rc(rc_path):
    if rc_path is None:
        return
    try:
        Path(rc_path).unlink(missing_ok=True)
    except Exception:
        pass


def probe_hid_ready() -> bool:
    """设备恢复判定：出现 VID_345F&PID_9132 HID 接口且可 open。"""
    try:
        from .hid import HidDevice, iter_hid_paths
        paths = list(iter_hid_paths() or [])
        if not any("vid_345f&pid_9132" in str(p).lower() for p in paths):
            return False
        dev = HidDevice()
        try:
            dev.open()
            return True
        finally:
            try:
                dev.close()
            except Exception:
                pass
    except Exception:
        return False


def wait_for_device_recovery(poll_fn, timeout: float = REPAIR_POLL_TIMEOUT_S,
                             interval: float = REPAIR_POLL_INTERVAL_S,
                             sleep_fn=None, clock_fn=None):
    """轮询等待设备恢复；返回 (ok, elapsed_ms, attempts)。"""
    clock = clock_fn or time.monotonic
    sleep = sleep_fn or time.sleep
    t0 = clock()
    attempts = 0
    ok = False
    while True:
        attempts += 1
        try:
            ok = bool(poll_fn())
        except Exception:
            ok = False
        if ok:
            break
        elapsed = clock() - t0
        if elapsed >= timeout:
            break
        sleep(min(interval, max(0.0, timeout - elapsed)))
    elapsed_ms = max(0.0, (clock() - t0) * 1000.0)
    return ok, elapsed_ms, attempts


def _emit_repair_log(log_fn, fields: dict) -> str:
    parts = []
    for k in ("detect_instance", "hub", "root", "pnputil_rc", "recovered",
              "elapsed_ms", "polls", "result", "note"):
        if k in fields:
            v = fields[k]
            if k == "elapsed_ms":
                try:
                    v = "%.1f" % float(v)
                except Exception:
                    v = str(v)
            parts.append("%s=%s" % (k, v))
    msg = " ".join(parts)
    if callable(log_fn):
        try:
            log_fn(REPAIR_LOG_TAG, msg)
        except Exception:
            pass
    return msg


def repair_device(instance_id: str, *, run_fn=None, elevate_fn=None, poll_fn=None,
                  timeout: float = REPAIR_POLL_TIMEOUT_S,
                  interval: float = REPAIR_POLL_INTERVAL_S,
                  sleep_fn=None, clock_fn=None, log_fn=None,
                  parent_timeout: float = 5.0) -> dict:
    """一键修复状态机：父链→选 hub→提权 pnputil→轮询恢复→写 [DEVICE_REPAIR] 日志。"""
    inst = str(instance_id or "").strip()
    t_start = (clock_fn or time.monotonic)()
    chain = get_parent_chain(inst, run_fn=run_fn, timeout=parent_timeout) if inst else []
    target, is_root, note = select_repair_target(chain)
    base = {"detect_instance": inst, "hub": target or "-", "root": bool(is_root),
            "chain": chain, "note": note}
    if not target:
        fields = dict(base, pnputil_rc="None", recovered=False, elapsed_ms=0.0,
                      polls=0, result="no_hub")
        msg = _emit_repair_log(log_fn, fields)
        return dict(base, ok=False, rc=None, state="no_hub", recovered=False,
                    elapsed_ms=0.0, polls=0, error="未找到可重启的 USB 集线器", log=msg)

    fd, rc_name = tempfile.mkstemp(prefix="vkm03_repair_", suffix=".rc")
    os.close(fd)
    rc_file = Path(rc_name)
    try:
        rc_file.unlink(missing_ok=True)
    except Exception:
        pass
    try:
        elev = run_elevated_pnputil(target, str(rc_file), elevate_fn=elevate_fn)
    finally:
        _cleanup_rc(rc_file)
    if not elev.get("ok"):
        elapsed_ms = max(0.0, ((clock_fn or time.monotonic)() - t_start) * 1000.0)
        state = elev.get("state") or "failed"
        result = "cancelled" if state == "cancelled" else (
            "timeout" if state == "timeout" else "pnputil_failed")
        fields = dict(base, pnputil_rc=elev.get("rc"), recovered=False,
                      elapsed_ms=elapsed_ms, polls=0, result=result,
                      note=(note + "；" + str(elev.get("error") or ""))[:300])
        msg = _emit_repair_log(log_fn, fields)
        return dict(base, ok=False, rc=elev.get("rc"), state=state,
                    cancelled=(state == "cancelled"), recovered=False,
                    elapsed_ms=elapsed_ms, polls=0,
                    error=elev.get("error") or "提权执行失败", log=msg)

    poll = poll_fn or probe_hid_ready
    ok, elapsed_ms, attempts = wait_for_device_recovery(
        poll, timeout=timeout, interval=interval,
        sleep_fn=sleep_fn, clock_fn=clock_fn)
    result = "ok" if ok else "timeout"
    fields = dict(base, pnputil_rc=elev.get("rc"), recovered=bool(ok),
                  elapsed_ms=elapsed_ms, polls=attempts, result=result)
    msg = _emit_repair_log(log_fn, fields)
    return dict(base, ok=bool(ok), rc=elev.get("rc"), state="ok" if ok else "timeout",
                cancelled=False, recovered=bool(ok), elapsed_ms=elapsed_ms,
                polls=attempts,
                error="" if ok else "等待副屏恢复超时（%.0fs）" % timeout, log=msg)
