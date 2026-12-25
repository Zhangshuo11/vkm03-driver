"""VKM03 机箱副屏驱动原型（MS9132 / VID_345F PID_9132）。

MIT License. 让 USB 副屏显示电脑画面（抓屏推流，非 Windows 原生显示器）。
"""

from .panel import Vkm03Panel, PanelError
from .protocol import VID, PID, describe, frame_size

__all__ = ["Vkm03Panel", "PanelError", "VID", "PID", "describe", "frame_size"]
__version__ = "1.1"
