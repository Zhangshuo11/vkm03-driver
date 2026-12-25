"""桌面抓屏：mss 抓主屏 -> 旋转90° -> 按模式缩放/裁切到 360x960（竖屏特化）。

处理链：grab_monitor() -> rotate_image() -> fit_to_panel()
先旋转再缩放，让 fit 的 scale 基于旋转后的源尺寸计算。

360x960 是极窄竖屏（9:24），完整桌面塞进去会严重变形。提供三种模式：
  stretch : 整屏拉伸铺满（"镜像"语义，变形）
  fit     : 等比缩放 + 上下黑边（不变形，推荐）
  crop    : 中心裁切一条 9:24 竖带再缩放（不变形，局部内容）

旋转（rotation）：none 不旋转（旧行为）/ cw 顺时针90°（默认）/ ccw 逆时针90°。
横屏桌面（如 1920x1080）旋转90°后变 1080x1920，fit 到竖屏的利用率大幅提升。
"""

from __future__ import annotations

from PIL import Image
import mss


_MSS = None


def _bgra_to_image_pil(size, raw) -> Image.Image:
    """旧实现：Pillow raw BGRX -> RGB（C 路径，R28 实测快于 numpy）。"""
    return Image.frombytes("RGB", size, raw, "raw", "BGRX")


def _bgra_to_image_numpy(size, raw) -> Image.Image:
    """R28 备选路径：BGRA 缓冲切片为 RGB（实测较慢，保留供对比/验证）。"""
    import numpy as np
    w, h = size
    arr = np.frombuffer(raw, dtype=np.uint8).reshape(h, w, 4)
    rgb = np.ascontiguousarray(arr[:, :, 2::-1])
    return Image.fromarray(rgb, "RGB")


def grab_monitor(index: int = 1) -> Image.Image:
    """抓第 index 块显示器（mss 从 1 开始）。返回 RGB PIL.Image。

    R14：复用同一个 mss 会话（此前每帧新建/销毁 mss 实例，30fps 下省 ~2~4ms/帧）；
    若会话异常则重建一次。
    """
    global _MSS
    for attempt in (0, 1):
        try:
            if _MSS is None:
                _MSS = mss.mss()
            sct = _MSS
            if index < 1 or index > len(sct.monitors) - 1:
                index = 1
            shot = sct.grab(sct.monitors[index])
            return _bgra_to_image_pil(shot.size, shot.bgra)
        except Exception:
            try:
                if _MSS is not None:
                    _MSS.close()
            except Exception:
                pass
            _MSS = None
            if attempt:
                raise


# Pillow 10+ 把旋转常量移到了 Image.Transpose 枚举，保留旧版常量做兼容回退。
try:
    _ROTATE_90 = Image.Transpose.ROTATE_90    # 逆时针 90°
    _ROTATE_270 = Image.Transpose.ROTATE_270  # 顺时针 90°
except AttributeError:  # Pillow < 9.1
    _ROTATE_90 = Image.ROTATE_90
    _ROTATE_270 = Image.ROTATE_270

ROTATIONS = ("none", "cw", "ccw")


def rotate_image(img: Image.Image, rotation: str = "cw") -> Image.Image:
    """把桌面图旋转 90°（宽高互换），须在 fit_to_panel 之前调用。

    rotation:
      none : 不旋转（保持旧行为，向后兼容）
      cw   : 顺时针 90°（默认；等价于 PIL ROTATE_270 / rotate(-90)）
      ccw  : 逆时针 90°（等价于 PIL ROTATE_90 / rotate(90)）

    用 transpose 做无损像素重排（不插值），宽高自动互换。
    未知值抛 ValueError，避免静默按不旋转处理。
    """
    r = (rotation or "none").lower()
    if r == "none":
        return img
    if r == "cw":
        return img.transpose(_ROTATE_270)
    if r == "ccw":
        return img.transpose(_ROTATE_90)
    raise ValueError("未知旋转方向 %r，应为 none/cw/ccw" % rotation)


def _fast_resize(img: Image.Image, width: int, height: int) -> Image.Image:
    """R14：等比缩小到 (width, height) 的高速高质路径。

    整数倍缩小（1920x1080→640x360 恰 3×、2560x1440→640x360 恰 4×）用
    Image.reduce(k)（C 实现面积平均）：1.3ms vs LANCZOS 19ms；非整数倍回退 HAMMING
    （8ms vs 19ms，缩小无振铃）。放大仍走 LANCZOS（不常用，保持质量）。
    """
    sw, sh = img.size
    if sw > width and sh > height:
        fx, fy = sw // width, sh // height
        if sw == width * fx and sh == height * fy and fx == fy and fx >= 2:
            return img.reduce(fx)
        return img.resize((width, height), Image.HAMMING)
    return img.resize((width, height), Image.LANCZOS)


def fit_to_panel(img: Image.Image, width: int, height: int,
                 mode: str = "fit") -> Image.Image:
    """把抓到的桌面图像变换成面板尺寸。"""
    sw, sh = img.size
    if mode == "stretch":
        return _fast_resize(img, width, height)
    if mode == "crop":
        # 从源图中心裁一条与目标同宽高比的竖带
        target_ratio = width / height
        crop_w = int(sh * target_ratio)
        if crop_w > sw:
            crop_w = sw
            crop_h = int(sw / target_ratio)
        else:
            crop_h = sh
        left = (sw - crop_w) // 2
        top = (sh - crop_h) // 2
        return _fast_resize(img.crop((left, top, left + crop_w, top + crop_h)),
                            width, height)
    # fit（默认）：等比缩放 + 黑边
    scale = min(width / sw, height / sh)
    nw, nh = int(sw * scale), int(sh * scale)
    resized = _fast_resize(img, nw, nh)
    canvas = Image.new("RGB", (width, height), (0, 0, 0))
    canvas.paste(resized, ((width - nw) // 2, (height - nh) // 2))
    return canvas
