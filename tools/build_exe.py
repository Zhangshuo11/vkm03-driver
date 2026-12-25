#!/usr/bin/env python3
"""VKM03 R21/R22 可复现打包脚本：带 UPX 重新构建 dist/瓦尔基里vk03m副屏驱动.exe。

- 优先从 D:/workbuddy_gloable/tools/upx/upx.exe（或环境变量 UPX_DIR / PATH 中的 upx）接入 UPX；
  找不到 UPX 时降级为仅 spec 精简（会提示）。
- 调用：python tools/build_exe.py
"""

from __future__ import annotations

import hashlib
import os
import shutil
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DEFAULT_UPX_DIR = Path(r"D:\workbuddy_gloable\tools\upx")
EXE_NAME = "瓦尔基里vk03m副屏驱动.exe"


def find_upx_dir() -> Path | None:
    cand = os.environ.get("UPX_DIR")
    dirs = []
    if cand:
        dirs.append(Path(cand))
    dirs.append(DEFAULT_UPX_DIR)
    w = shutil.which("upx")
    if w:
        dirs.append(Path(w).resolve().parent)
    for d in dirs:
        if (d / "upx.exe").is_file() or (d / "upx").is_file():
            return d
    return None


def main() -> int:
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass
    upx_dir = find_upx_dir()
    env = dict(os.environ)
    # 不用 --clean：本环境对批量删除 >50 文件有安全拦截，且清理 bincache 非必需
    cmd = [sys.executable, "-m", "PyInstaller", "--noconfirm"]
    if upx_dir is not None:
        env["PATH"] = str(upx_dir) + os.pathsep + env.get("PATH", "")
        cmd += ["--upx-dir", str(upx_dir)]
        print("[build] UPX: %s" % (upx_dir / "upx.exe"))
    else:
        print("[build] 警告：未找到 UPX，将仅使用 spec 精简（体积削减较小）")
    cmd.append(str(ROOT / "VKM03Monitor.spec"))
    print("[build] " + " ".join(cmd))
    rc = subprocess.call(cmd, cwd=str(ROOT), env=env)
    if rc != 0:
        print("[build] PyInstaller 失败 rc=%d" % rc)
        return rc
    exe = ROOT / "dist" / EXE_NAME
    data = exe.read_bytes()
    sha = hashlib.sha256(data).hexdigest()
    print("[build] exe=%s size=%d sha256=%s" % (exe, len(data), sha))
    return 0


if __name__ == "__main__":
    sys.exit(main())
