"""R19 开机自启动（仅当前用户 HKCU\\...\\Run；标准库 winreg；失败安全绝不抛异常）。

设计：
  - 只写 HKEY_CURRENT_USER\\Software\\Microsoft\\Windows\\CurrentVersion\\Run（不弹 UAC），
    绝不写 HKLM、绝不改动其它启动项（只管理本程序的单个值 VKM03Monitor）。
  - 注册表是唯一真值（不新增配置字段，CONFIG_VERSION 保持 10）。
  - 注册命令始终带 --autostart：登录后自启时窗口显示后自动开始推流一次。
  - 冻结 exe：`"<exe 绝对路径>" --autostart`；
    源码运行：`"<python.exe 绝对路径>" "<gui/app.py 绝对路径>" --autostart`。
  - 测试用环境变量覆盖（只影响本模块读写目标键/值名）：
      VKM03_AUTOSTART_KEY   —— HKCU 下的完整子键路径（默认 Software\\...\\Run）
      VKM03_AUTOSTART_VALUE —— 值名（默认 VKM03Monitor）
  - R22：exe 改名后由 migrate_stale() 在打包 exe 启动时自动把旧路径命令迁移到当前路径。

MIT License.
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

RUN_KEY = r"Software\Microsoft\Windows\CurrentVersion\Run"
VALUE_NAME = "VKM03Monitor"
ENV_KEY = "VKM03_AUTOSTART_KEY"
ENV_VALUE = "VKM03_AUTOSTART_VALUE"


def _winreg():
    """返回 winreg 模块；非 Windows / 导入失败返回 None。"""
    if os.name != "nt":
        return None
    try:
        import winreg
    except Exception:
        return None
    return winreg


def run_key() -> str:
    """HKCU 下的目标子键路径（环境变量可覆盖，用于测试临时子键）。"""
    v = os.environ.get(ENV_KEY)
    return str(v).strip() if v and str(v).strip() else RUN_KEY


def value_name() -> str:
    """目标值名（环境变量可覆盖）。"""
    v = os.environ.get(ENV_VALUE)
    return str(v).strip() if v and str(v).strip() else VALUE_NAME


def command_for() -> str:
    """注册表启动命令（始终带 --autostart；路径均用双引号包裹以兼容空格）。"""
    exe = os.path.abspath(sys.executable or "python.exe")
    if getattr(sys, "frozen", False):
        return '"%s" --autostart' % exe
    app_py = os.path.abspath(str(Path(__file__).resolve().parent.parent / "gui" / "app.py"))
    return '"%s" "%s" --autostart' % (exe, app_py)


def _read_value() -> tuple[bool, str | None]:
    """读目标值：返回 (存在且非空, 原始值)；任何失败返回 (False, None)。"""
    reg = _winreg()
    if reg is None:
        return False, None
    try:
        with reg.OpenKey(reg.HKEY_CURRENT_USER, run_key(), 0, reg.KEY_QUERY_VALUE) as k:
            val, _typ = reg.QueryValueEx(k, value_name())
    except FileNotFoundError:
        return False, None
    except Exception:
        return False, None
    s = val if isinstance(val, str) else ("" if val is None else str(val))
    return bool(s.strip()), s


def is_enabled() -> bool:
    """HKCU 目标键下存在非空值即 True；键/值不存在或读取失败 False。"""
    try:
        found, _val = _read_value()
        return bool(found)
    except Exception:
        return False


def enable() -> tuple[bool, str]:
    """写入开机自启（REG_SZ = command_for()）；幂等；失败返回 (False, 原因)。"""
    cmd = command_for()
    reg = _winreg()
    if reg is None:
        return False, "仅支持 Windows（当前平台无 HKCU Run）"
    try:
        with reg.CreateKeyEx(reg.HKEY_CURRENT_USER, run_key(), 0,
                             reg.KEY_SET_VALUE | reg.KEY_QUERY_VALUE) as k:
            reg.SetValueEx(k, value_name(), 0, reg.REG_SZ, cmd)
    except Exception as exc:
        return False, "写入注册表失败：%s: %s" % (type(exc).__name__, exc)
    return True, "已开启（HKCU\\%s\\%s）" % (run_key(), value_name())


def disable() -> tuple[bool, str]:
    """删除开机自启值（值/键本来不存在也算成功）；失败返回 (False, 原因)。"""
    reg = _winreg()
    if reg is None:
        return False, "仅支持 Windows（当前平台无 HKCU Run）"
    try:
        with reg.OpenKey(reg.HKEY_CURRENT_USER, run_key(), 0, reg.KEY_SET_VALUE) as k:
            reg.DeleteValue(k, value_name())
    except FileNotFoundError:
        return True, "已关闭（未注册）"
    except Exception as exc:
        return False, "删除注册表值失败：%s: %s" % (type(exc).__name__, exc)
    return True, "已关闭"


def _exe_from_command(cmd: str) -> str | None:
    """从注册表启动命令解析可执行文件路径；解析失败返回 None。

    规则：以双引号开头取下一对引号内路径；否则取到第一个空格前的部分。
    """
    try:
        s = (cmd or "").strip()
        if not s:
            return None
        if s.startswith('"'):
            end = s.find('"', 1)
            if end <= 1:
                return None
            path = s[1:end].strip()
            return path or None
        path = s.split()[0].strip()
        return path or None
    except Exception:
        return None


def migrate_stale() -> bool:
    """R22：exe 改名/移动后迁移过期的开机自启注册表命令。

    仅当全部满足时才改写（返回 True）；否则不动并返回 False：
      a) 当前为冻结 exe（sys.frozen 为真）；
      b) 目标值已存在且非空（已开启）；
      c) 已注册命令 != command_for()；
      d) 已注册命令解析出的可执行文件路径不存在（解析失败保守不改）。
    任何异常吞掉并返回 False。
    """
    try:
        if not getattr(sys, "frozen", False):
            return False
        found, raw = _read_value()
        if not found or not raw:
            return False
        cmd = command_for()
        if raw == cmd:
            return False
        old_exe = _exe_from_command(raw)
        if not old_exe:
            return False
        if os.path.exists(old_exe):
            return False
        ok, _msg = enable()
        return bool(ok)
    except Exception:
        return False


def status() -> dict:
    """当前自启状态快照（失败安全）。"""
    cmd = command_for()
    try:
        found, raw = _read_value()
    except Exception:
        found, raw = False, None
    registered = raw if isinstance(raw, str) else ("" if raw is None else str(raw))
    return {"enabled": bool(found), "command": cmd, "registered": registered,
            "matches": bool(registered) and registered == cmd,
            "key": run_key(), "value": value_name()}
