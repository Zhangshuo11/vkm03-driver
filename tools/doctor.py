#!/usr/bin/env python3
"""环境自检：驱动 / 设备 / 依赖 / HID / bulk 全查一遍，不推图。"""

from __future__ import annotations

import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from vkm03.protocol import describe, VID, PID
from vkm03 import Vkm03Panel, PanelError


def main():
    print("=== VKM03 副屏环境自检 ===")
    print(describe(360, 960))
    print("\n[1] Python 依赖")
    for mod in ("numpy", "PIL", "mss", "usb.core", "usb.backend.libusb0"):
        try:
            __import__(mod)
            print("  OK   %s" % mod)
        except Exception as e:
            print("  FAIL %s : %s" % (mod, e))

    print("\n[2] libusb-win32 驱动文件")
    import os
    for p in (r"C:\Windows\System32\libusb0.dll",
              r"C:\Windows\System32\drivers\libusb0.sys"):
        print("  %s %s" % ("OK  " if os.path.exists(p) else "FAIL", p))

    print("\n[3] Myth.cool 是否占用设备")
    import subprocess
    try:
        out = subprocess.run(["tasklist"], capture_output=True,
                             timeout=10).stdout.decode("gbk", "replace")
        n = out.lower().count("mythcool.exe")
        print("  %s MythCool.exe 进程数 = %d %s"
              % ("WARN" if n else "OK  ", n, "（请先退出）" if n else ""))
    except Exception as e:
        print("  跳过：%s" % e)

    print("\n[4] HID 控制通道 (MI_00)")
    try:
        from vkm03.hid import HidDevice
        h = HidDevice().open()
        print("  OK   %s" % h.path)
        h.close()
    except Exception as e:
        print("  FAIL %s" % e)

    print("\n[5] bulk 像素通道 (MI_03)")
    try:
        import usb.core
        from usb.backend import libusb0
        dev = usb.core.find(idVendor=VID, idProduct=PID, backend=libusb0.get_backend())
        if dev:
            print("  OK   bus=%s addr=%s" % (dev.bus, dev.address))
        else:
            print("  FAIL 找不到设备（Myth.cool 占用或未绑 libusb-win32）")
    except Exception as e:
        print("  FAIL %s" % e)

    print("\n[6] 全链路试连（HID 初始化 + bulk 打开，不推图）")
    try:
        p = Vkm03Panel(verbose=False)
        p.connect()
        print("  OK   链路就绪")
        p.close()
    except PanelError as e:
        print("  FAIL %s" % e)


if __name__ == "__main__":
    main()
