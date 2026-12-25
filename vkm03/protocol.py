"""VKM03 副屏协议常量与命令序列（自研，MIT）。

真值来源：本机官方日志 %APPDATA%\\WinUsbDisplay\\winusbdisplay *.log（UTF-16LE），
交叉核对 docs/PROTOCOL.md 与开源社区实现。所有数值均为实测确认。

设备：MacroSilicon MS9132 桥接，VID_345F / PID_9132 复合设备：
  MI_00 = HID 控制通道（feature report，9 字节：1 字节 report id + 8 字节负载）
  MI_03 = 像素通道（bulk OUT，端点 0x04，必须绑 libusb-win32 / libusb0.sys）

注意：MS9132 不可调用 dev.reset()——固件会挂死成 VID_0000&PID_0005，
只能 pnputil /restart-device 重启父集线器才能恢复。
"""

from __future__ import annotations

VID = 0x345F
PID = 0x9132
INTERFACE_HID = 0     # MI_00
INTERFACE_BULK = 3    # MI_03
EP_OUT = 0x04

# 帧结构：8 字节头 + 像素(UYVY 2BPP) + 8 字节尾
FRAME_HEADER_LEN = 8
FRAME_FOOTER_LEN = 8
FRAME_FOOTER = bytes([0xFF, 0xC0, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00])

PIXFMT_YUV422 = 0x22  # UYVY，2 字节/像素（本机实测 color=0x22）
PIXFMT_RGB888 = 0x11  # RGB888，本机错误值，会花屏

COMMIT_EVERY = 30     # 每 30 帧补一条保活（官方约 38 帧一次）

# VIC 表：来自官方 MSDisplayAddon 日志的 MSDevice Config 静态表
# 本机 360x960 在日志中确认为 vic=160
VIC_TABLE = {
    143: dict(size=(480, 480), htotal=600, vtotal=490, pixclk=1764,
              hoff=100, voff=8, hsync=50, vsync=4),
    147: dict(size=(240, 320), htotal=452, vtotal=568, pixclk=1540,
              hoff=190, voff=260, hsync=5, vsync=20),
    148: dict(size=(320, 240), htotal=568, vtotal=452, pixclk=1540,
              hoff=206, voff=190, hsync=20, vsync=5),
    156: dict(size=(240, 240), htotal=640, vtotal=352, pixclk=1350,
              hoff=190, voff=51, hsync=10, vsync=10),
    159: dict(size=(480, 272), htotal=600, vtotal=375, pixclk=1350,
              hoff=100, voff=90, hsync=50, vsync=5),
    160: dict(size=(360, 960), htotal=544, vtotal=996, pixclk=3263,
              hoff=102, voff=33, hsync=40, vsync=10),
}


def vic_for(width: int, height: int) -> int | None:
    for vic, spec in VIC_TABLE.items():
        if spec["size"] == (width, height):
            return vic
    return None


def frame_header(width: int, height: int, x: int = 0, y: int = 0) -> bytes:
    """8 字节帧头 —— MS9132 真正的 packed 12-bit 格式（BUG-01 修复）。

    权威来源：rhgndf/ms912x (Linux DRM 驱动) ms91xx.h:
        struct ms91xx_frame_update_header {
            __be16 marker;      // FF 00
            u8 position[3];     // x:y，各 12-bit 大端打包
            u8 dimensions[3];   // width:height，各 12-bit 大端打包
        } __packed;
    ms91xx_transfer.c:
        position   = (x << 12) | y;
        dimensions = ((width & 0xfff) << 12) | (height & 0xfff);
        put_unaligned_be24(position, header->position);
        put_unaligned_be24(dimensions, header->dimensions);

    360x960 全屏刷新 -> FF 00 00 00 00 16 83 C0
      dimensions = (360<<12)|960 = 0x1683C0

    R1 修复说明：旧实现用 "width/16 + height(BE16)" 的错误布局，只在宽高
    都是 16 的倍数时凑巧正确（240x240 -> 0f 00 f0；320x240 -> 14 00 f0）。
    360 不是 16 的倍数（360=0x168，低 4 位=8），正确打包时该 0x8 进位到
    height 字节高位：真实值 16 83 C0，旧值 16 03 C0，第 6 字节差 0x80。
    固件按错误 dimensions 解析 -> 行宽/高度解释错乱 -> 整屏雪花点。
    这正是 hogancv 仓库在 240x240 验证通过、却无法覆盖 360x960 的隐藏坑。
    """
    position = ((x & 0xFFF) << 12) | (y & 0xFFF)
    dimensions = ((width & 0xFFF) << 12) | (height & 0xFFF)
    return (
        b"\xff\x00"
        + position.to_bytes(3, "big")
        + dimensions.to_bytes(3, "big")
    )


def frame_size(width: int, height: int) -> int:
    """整帧字节数。360x960 -> 8 + 360*960*2 + 8 = 691216（与官方日志吻合）。"""
    return FRAME_HEADER_LEN + width * height * 2 + FRAME_FOOTER_LEN


def pack_cmd(*heads) -> bytes:
    """把一条命令补零成 8 字节负载。"""
    out = bytearray(8)
    out[: min(len(heads), 8)] = bytes(heads[:8])
    return bytes(out)


def build_init_sequence(width: int, height: int, vic: int | None = None,
                        mode: int = PIXFMT_YUV422):
    """冷启动初始化序列，返回 [(payload8, 是否需要读回), ...]。

    76 条命令分四段：传输模式/屏闸 -> 面板寄存器+gamma -> 几何/使能 -> 收尾。
    缺任何一段都会黑屏或错位。360x960 的几何由 A6 01/A6 02 两条携带。
    """
    seq: list[tuple[bytes, bool]] = []

    def cmd(need_read: bool, *heads):
        seq.append((pack_cmd(*heads), need_read))

    # 1. 传输模式 / 屏闸
    cmd(False, 0xA6, 0x03, 0x03)
    cmd(True, 0xB5, 0xC5, 0x58)
    cmd(False, 0xB6, 0xDE, 0xEE, 0x01)
    cmd(False, 0xA6, 0x07, 0x01, 0x02)
    cmd(True, 0xB5, 0xC4, 0x54)
    cmd(False, 0xA6, 0x05, 0x00)
    cmd(True, 0xB5, 0xC5, 0x55)
    cmd(True, 0xB5, 0xF0, 0x04)
    cmd(False, 0xB6, 0xF0, 0x04, 0x6D)     # addr 0xf004 <- 0x6D

    # 2. 面板控制器寄存器 + gamma（缺这段永远黑）
    for addr in (0xE0, 0xE8, 0xF0, 0xF8):
        cmd(True, 0xF5, 0x00, 0x1F, addr)
    cmd(True, 0xB5, 0xC4, 0x24)
    cmd(True, 0xB5, 0xC6, 0x50)
    cmd(True, 0xB5, 0xC3, 0x0F)
    cmd(True, 0xB5, 0xFF, 0x00)
    cmd(True, 0xB5, 0xF0, 0x00)
    cmd(True, 0xB5, 0x00, 0x31)
    cmd(True, 0xB5, 0x00, 0x30)
    cmd(True, 0xB5, 0x00, 0x32)
    cmd(True, 0xB5, 0x00, 0x32)
    for value in range(0x00, 0x7D, 0x04):   # gamma 斜坡
        cmd(True, 0xB5, 0xC0, value)
    for addr in (0xE0, 0xE8, 0xF0, 0xF8):
        cmd(True, 0xF5, 0x00, 0x1F, addr)
    cmd(True, 0xB5, 0x00, 0x32)

    # 3. 几何 / 使能
    cmd(False, 0xA6, 0x05, 0x00)
    cmd(True, 0xB5, 0xC5, 0x55)
    cmd(True, 0xB5, 0xF5, 0x07)
    cmd(False, 0xB6, 0xF5, 0x07, 0x02)     # addr 0xf507 <- 0x02（mem freeze）
    cmd(False, 0xA6, 0x04, 0x00)
    cmd(True, 0xB5, 0xC5, 0x55)
    cmd(True, 0xB5, 0x00, 0x32)
    cmd(False, 0xA6, 0x03, 0x03)
    cmd(True, 0xB5, 0xC5, 0x58)

    # A6 01: 像素格式 + 尺寸（360x960 YUV422 -> A6 01 01 68 03 C0 22 00）
    seq.append((bytes([0xA6, 0x01,
                       (width >> 8) & 0xFF, width & 0xFF,
                       (height >> 8) & 0xFF, height & 0xFF,
                       mode, 0x00]), False))
    cmd(True, 0xB5, 0xC5, 0x55)

    # A6 02: VIC（360x960 vic=160 -> A6 02 A0 00 01 68 03 C0）
    if vic is None:
        vic = vic_for(width, height)
    if vic is None:
        raise ValueError("%dx%d 不在 VIC 表" % (width, height))
    seq.append((bytes([0xA6, 0x02, vic, 0x00,
                       (width >> 8) & 0xFF, width & 0xFF,
                       (height >> 8) & 0xFF, height & 0xFF]), True))

    # 4. 收尾：解除 mem freeze，打开视频输出
    cmd(False, 0xA6, 0x04, 0x01, 0x00)
    cmd(True, 0xB5, 0xC5, 0x55)
    cmd(False, 0xB6, 0xF2, 0x4E, 0x00)
    cmd(True, 0xB5, 0x00, 0x32)
    cmd(True, 0xB5, 0xF2, 0x42, 0x00)
    return seq


# 首帧后必须补的一组命令，否则面板停在 mem freeze
POST_FRAME_SEQUENCE = (
    (pack_cmd(0xB5, 0xF5, 0x07), True),
    (pack_cmd(0xB6, 0xF5, 0x07, 0x00), False),
    (pack_cmd(0xA6, 0x05, 0x01, 0x00), False),
    (pack_cmd(0xB5, 0xC5, 0x55), True),
)

COMMIT_CMD = pack_cmd(0xB5, 0x00, 0x32)


def describe(width: int, height: int) -> str:
    vic = vic_for(width, height)
    return ("%dx%d  VIC=%s  fmt=0x%02X  帧长=%d 字节  帧头=%s"
            % (width, height, vic, PIXFMT_YUV422,
               frame_size(width, height), frame_header(width, height).hex(" ")))
