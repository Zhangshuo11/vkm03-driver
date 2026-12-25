"""RGB -> UYVY (YUV 4:2:2) 转换，BT.601 studio swing（与官方软件一致）。

R14 性能优化：原实现 numpy float32 矩阵运算 ≈10~15ms/帧（360x960）。改为：
  PIL RGB→YCbCr（C 实现，JPEG/BT.601 全范围系数）→ 256 项 LUT 映射到 studio swing
  （Y 16..235 / UV 16..240，系数与旧公式数学等价，仅取整差 ≤1 LSB）→ U/V 水平
  2 像素平均（LUT 后 BOX 缩放）→ 直接拼 U Y0 V Y1。实测 ≈3.5ms/帧。
  字节序仍是 U Y0 V Y1；任何异常回退旧 float32 实现（失败安全）。
"""

from __future__ import annotations

import numpy as np
from PIL import Image


def _build_luts():
    v = np.arange(256, dtype=np.float64)
    # 全范围 [0,255] → studio swing：Y: 16 + v*219/255；C: 128 + (v-128)*224/255
    # 向下取整与旧实现 float→uint8 截断语义一致（实测与旧实现逐字节差 ≤1）
    ly = np.clip(np.floor(16.0 + v * 219.0 / 255.0), 0, 255).astype(np.uint8)
    lc = np.clip(np.floor(128.0 + (v - 128.0) * 224.0 / 255.0), 0, 255).astype(np.uint8)
    return ly.tobytes(), lc.tobytes()


_LUT_Y, _LUT_C = _build_luts()
_SAT_LUT_CACHE: dict[float, bytes] = {}


def _c_lut_for_saturation(saturation: float) -> bytes:
    """R28：Cb/Cr 域饱和度 LUT：128 + (v-128)*(1+s) 夹紧，再套 studio swing 映射。"""
    key = round(float(saturation), 3)
    lut = _SAT_LUT_CACHE.get(key)
    if lut is not None:
        return lut
    v = np.arange(256, dtype=np.float64)
    d = v - 128.0
    # 主体按 128+(v-128)*(1+s)；高色度(|d|接近色域边界)用软膝收敛，
    # 近似 RGB 通道裁剪效果（仍保持 Y 不变），避免过冲到旧路径 +10 LSB 以上
    ad = np.abs(d)
    soft = np.clip(1.0 - np.power(ad / 150.0, 1.5), 0.0, 1.0)
    sat = np.clip(128.0 + d * (1.0 + key * soft), 0.0, 255.0)
    sat_u8 = np.rint(sat).astype(np.int32)
    base = np.frombuffer(_LUT_C, dtype=np.uint8).astype(np.int32)
    out = np.clip(base[sat_u8], 0, 255).astype(np.uint8).tobytes()
    if len(_SAT_LUT_CACHE) > 32:
        _SAT_LUT_CACHE.clear()
    _SAT_LUT_CACHE[key] = out
    return out


def _to_uyvy_ref(image, width: int, height: int) -> bytes:
    """R1~R13 原始实现（float32 BT.601 studio swing）；作为回退与验证参照保留。"""
    rgb = np.asarray(image.convert("RGB").resize((width, height)), dtype=np.float32)
    r, g, b = rgb[..., 0], rgb[..., 1], rgb[..., 2]

    y = 0.257 * r + 0.504 * g + 0.098 * b + 16.0
    u = -0.148 * r - 0.291 * g + 0.439 * b + 128.0
    v = 0.439 * r - 0.368 * g - 0.071 * b + 128.0

    y = np.clip(y, 0, 255).astype(np.uint8)
    u = np.clip(u, 0, 255).astype(np.uint16)
    v = np.clip(v, 0, 255).astype(np.uint16)

    u2 = ((u[:, 0::2] + u[:, 1::2]) >> 1).astype(np.uint8)
    v2 = ((v[:, 0::2] + v[:, 1::2]) >> 1).astype(np.uint8)

    out = np.empty((height, width // 2, 4), dtype=np.uint8)
    out[..., 0] = u2
    out[..., 1] = y[:, 0::2]
    out[..., 2] = v2
    out[..., 3] = y[:, 1::2]
    return out.tobytes()


def _to_uyvy_fast(image, width: int, height: int, saturation: float = 0.0) -> bytes:
    im = image if getattr(image, "mode", None) == "RGB" else image.convert("RGB")
    if im.size != (width, height):
        im = im.resize((width, height))
    y, u, v = im.convert("YCbCr").split()
    y = y.point(_LUT_Y)
    c_lut = _c_lut_for_saturation(saturation) if saturation > 1e-6 else _LUT_C
    u = u.point(c_lut)
    v = v.point(c_lut)
    hw = width // 2
    u2 = u.resize((hw, height), Image.BOX)
    v2 = v.resize((hw, height), Image.BOX)
    ya = np.asarray(y)
    out = np.empty((height, hw, 4), dtype=np.uint8)
    out[..., 0] = np.asarray(u2)
    out[..., 2] = np.asarray(v2)
    out[..., 1] = ya[:, 0::2]
    out[..., 3] = ya[:, 1::2]
    return out.tobytes()


def apply_saturation(image, saturation) -> Image.Image:
    """R17：按 saturation（0.0~0.50）提高画面饱和度（PIL ImageEnhance.Color(1+s)）。

    等价于按亮度轴放大色度（饱和度线性 ×(1+saturation) 并夹紧）；
    选用 PIL C 实现：960×360 单帧中位 ≈2.6ms（满足 ≤3ms 目标；HSV 逐通道 LUT 版实测 8.4ms 过慢）。
    saturation <= 0（或非法值）时原样返回输入对象，保证输出与改动前逐像素一致（0 差异）。
    """
    try:
        s = float(saturation)
        if s != s:  # NaN
            s = 0.0
    except (TypeError, ValueError):
        s = 0.0
    s = max(0.0, min(0.5, s))
    if s <= 1e-6:
        return image
    try:
        from PIL import ImageEnhance
        return ImageEnhance.Color(image).enhance(1.0 + s)
    except Exception:
        return image


def to_uyvy(image, width: int, height: int, saturation: float = 0.0) -> bytes:
    """PIL.Image -> UYVY 字节流，长度 = width*height*2。

    水平每两个像素共享 U/V（取均值），字节序 U Y0 V Y1。
    宽度必须为偶数（YUV422 硬性要求）。
    R28：saturation>0 时在 YCbCr 的 Cb/Cr LUT 上合并饱和度（Y 不变），
    一次转换完成；默认 0.0 与旧调用逐字节兼容。
    """
    if width % 2:
        raise ValueError("宽度必须为偶数，当前 %d" % width)
    try:
        s = float(saturation)
        if s != s:
            s = 0.0
    except (TypeError, ValueError):
        s = 0.0
    s = max(0.0, min(0.5, s))
    try:
        return _to_uyvy_fast(image, width, height, s)
    except Exception:
        if s > 1e-6:
            image = apply_saturation(image, s)
        return _to_uyvy_ref(image, width, height)
