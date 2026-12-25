"""R18 媒体播放模式：图片 / 视频 自动裁切 8:3 → 960×360。

设计要点（不新增任何 pip 依赖，ffmpeg 作为可选系统依赖，缺失时友好降级占位帧）：
  - 裁切几何纯函数 `compute_crop_box(src_w, src_h, cx, cy, scale)`：
    在源画面内取最大 8:3 框（cover 语义），按 scale 缩放、按归一化 (cx, cy) 居中，
    夹紧在源图内；任何输入都得到 ~8:3 框 → 输出 960×360 永不变形。
  - 图片：Pillow 打开 → crop → resize(960,360,LANCZOS) → 按 path+mtime+crop 缓存
    （同一配置重复取帧返回同一对象，单帧开销≈0，不启动 ffmpeg）。
  - 视频：ffmpeg 子进程做解码 + crop + scale，输出 rawvideo rgb24 管道；Python 每次
    精确读 960*360*3 字节 → Image.frombytes。`-stream_loop -1` 循环；EOF/异常自动
    重启（重试间隔 ≥0.5s）；连续失败 3 次降级占位帧（不崩、不中断推流）。
    `close()` 保证 terminate → wait ≤1s → kill + wait，正常 stop 路径不残留 ffmpeg。
  - 占位帧（960×360）：未选择文件 / 文件不存在 / 需要 ffmpeg（未找到）/ 无法读取文件。
  - 预览源 `load_preview_source(cfg)`：完整源画面（最大边 ≤1280）供 GUI 栽切框叠加；
    视频按 path+mtime 缓存抽帧，拖拽裁切框期间绝不重新抽帧。

MIT License.
"""

from __future__ import annotations

import io
import json
import os
import shutil
import subprocess
import time
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont

from .config import normalize

OUT_W, OUT_H = 960, 360
FRAME_BYTES = OUT_W * OUT_H * 3

# 占位提示文案（与产品需求一致）
MSG_EMPTY = "媒体：未选择文件"
MSG_MISSING = "媒体：文件不存在"
MSG_NO_FFMPEG = "媒体：需要 ffmpeg（未找到）"
MSG_UNREADABLE = "媒体：无法读取文件"

IMG_EXTS = (".jpg", ".jpeg", ".png", ".webp", ".bmp", ".gif", ".tif", ".tiff")
VIDEO_EXTS = (".mp4", ".mkv", ".mov", ".avi", ".webm", ".m4v", ".ts", ".flv", ".wmv",
              ".mpg", ".mpeg", ".3gp", ".m2ts")

_FFMPEG_TIMEOUT = 8.0


# ───────────────────────────── 裁切几何（纯函数） ────────────────────────────

def _clamp01(v, default: float) -> float:
    try:
        x = float(v)
    except (TypeError, ValueError):
        return default
    if x != x or x in (float("inf"), float("-inf")):
        return default
    return max(0.0, min(1.0, x))


def compute_crop_box(src_w, src_h, cx, cy, scale) -> tuple[int, int, int, int]:
    """把归一化裁切参数换算成源图坐标的整数 8:3 裁切框 (x0, y0, w, h)。

    - 最大 8:3 框：src_w/src_h >= 8/3 时 max_h=src_h, max_w=src_h*8/3；
      否则 max_w=src_w, max_h=src_w*3/8。
    - w = round(max_w * scale)，h = round(w * 3 / 8)；w/h ≥ 1 且不超过源图。
    - 中心 (cx*src_w, cy*src_h)，x0/y0 夹紧到 [0, src_w-w] / [0, src_h-h]。
    - 任何输入（含脏值/NaN/越界）都得到落在源图内、比例 ~8:3 的框。
    """
    try:
        sw = int(round(float(src_w)))
    except (TypeError, ValueError):
        sw = 1
    try:
        sh = int(round(float(src_h)))
    except (TypeError, ValueError):
        sh = 1
    if sw < 1 or sw != sw:
        sw = 1
    if sh < 1 or sh != sh:
        sh = 1
    cx = _clamp01(cx, 0.5)
    cy = _clamp01(cy, 0.5)
    try:
        sc = float(scale)
    except (TypeError, ValueError):
        sc = 1.0
    if sc != sc:
        sc = 1.0
    sc = max(0.1, min(1.0, sc))

    if sw / float(sh) >= 8.0 / 3.0:
        max_h = float(sh)
        max_w = float(sh) * 8.0 / 3.0
    else:
        max_w = float(sw)
        max_h = float(sw) * 3.0 / 8.0

    w = int(round(max_w * sc))
    w = max(1, min(sw, w))
    h = int(round(w * 3.0 / 8.0))
    h = max(1, min(sh, h))
    # 保底：若因取整导致 h 超出或 w 超出（极小图），再夹一次保证 8:3 尽量精确
    if h > sh:
        h = sh
        w = max(1, min(sw, int(round(h * 8.0 / 3.0))))

    x0 = int(round(cx * sw - w / 2.0))
    y0 = int(round(cy * sh - h / 2.0))
    x0 = max(0, min(sw - w, x0))
    y0 = max(0, min(sh - h, y0))
    return int(x0), int(y0), int(w), int(h)


# ───────────────────────────── ffmpeg / ffprobe 发现 ─────────────────────────

_TOOLS_CACHE: dict = {}


def clear_tool_cache() -> None:
    """清空 ffmpeg/ffprobe 发现缓存（测试或环境变化后调用）。"""
    _TOOLS_CACHE.clear()


def _exe_name(name: str) -> str:
    return name + (".exe" if os.name == "nt" else "")


def discover_tool(name: str):
    """发现 ffmpeg / ffprobe 可执行文件路径；找不到返回 None（不抛异常，结果缓存）。

    优先环境变量 VKM03_FFMPEG（可为目录或 ffmpeg 可执行文件路径；ffprobe 取同目录兄弟），
    否则 shutil.which(name)。
    """
    env = os.environ.get("VKM03_FFMPEG", "")
    key = (name, env)
    if key in _TOOLS_CACHE:
        return _TOOLS_CACHE[key]
    path = None
    try:
        ev = env.strip()
        if ev:
            p = Path(ev)
            if p.is_dir():
                for nm in (_exe_name(name), name):
                    cand = p / nm
                    if cand.is_file():
                        path = str(cand)
                        break
            elif p.is_file():
                stem = p.stem.lower()
                if stem == name:
                    path = str(p)
                elif name == "ffprobe" and stem.startswith("ffmpeg"):
                    # ffmpeg.exe → 同目录 ffprobe.exe
                    sib = p.with_name(_exe_name("ffprobe"))
                    if sib.is_file():
                        path = str(sib)
        if path is None:
            path = shutil.which(name)
    except Exception:
        path = None
    _TOOLS_CACHE[key] = path
    return path


def find_ffmpeg():
    return discover_tool("ffmpeg")


def find_ffprobe():
    return discover_tool("ffprobe")


def _creationflags() -> int:
    if os.name == "nt":
        return int(getattr(subprocess, "CREATE_NO_WINDOW", 0))
    return 0


# ───────────────────────────── 占位帧 ────────────────────────────────────────

_FONT_CACHE: dict = {}
_PLACEHOLDER_CACHE: dict = {}

_FONT_CANDIDATES = (
    r"C:\Windows\Fonts\msyh.ttc",
    r"C:\Windows\Fonts\msyhbd.ttc",
    r"C:\Windows\Fonts\simhei.ttf",
    r"C:\Windows\Fonts\simsun.ttc",
)


def _get_font(size: int):
    f = _FONT_CACHE.get(size)
    if f is not None:
        return f
    for p in _FONT_CANDIDATES:
        try:
            if os.path.isfile(p):
                f = ImageFont.truetype(p, size)
                break
        except Exception:
            f = None
    if f is None:
        try:
            f = ImageFont.load_default()
        except Exception:
            f = None
    _FONT_CACHE[size] = f
    return f


def placeholder_frame(text: str) -> Image.Image:
    """深色底 + 居中提示文字的 960×360 占位帧（按文案缓存）。"""
    text = str(text or MSG_UNREADABLE)
    hit = _PLACEHOLDER_CACHE.get(text)
    if hit is not None:
        return hit
    img = Image.new("RGB", (OUT_W, OUT_H), (16, 20, 28))
    try:
        d = ImageDraw.Draw(img)
        # 轻微边框提示（无 3D/阴影）
        d.rectangle([0, 0, OUT_W - 1, OUT_H - 1], outline=(44, 58, 78), width=2)
        font = _get_font(34)
        if font is not None:
            try:
                d.text((OUT_W // 2, OUT_H // 2), text, font=font,
                       fill=(156, 182, 214), anchor="mm")
            except Exception:
                bb = d.textbbox((0, 0), text, font=font)
                tw, th = bb[2] - bb[0], bb[3] - bb[1]
                d.text(((OUT_W - tw) // 2, (OUT_H - th) // 2), text, font=font,
                       fill=(156, 182, 214))
        else:
            d.text((OUT_W // 2 - 80, OUT_H // 2), "MEDIA N/A", fill=(156, 182, 214))
    except Exception:
        pass
    _PLACEHOLDER_CACHE[text] = img
    return img


# ───────────────────────────── 类型探测 ──────────────────────────────────────

def _pillow_probe(path: str):
    try:
        with Image.open(path) as im:
            try:
                im.seek(0)
            except Exception:
                pass
            w, h = im.size
            if int(w) > 0 and int(h) > 0:
                return int(w), int(h)
    except Exception:
        pass
    return None


def probe_media(path) -> dict:
    """探测媒体文件类型与信息。

    返回 dict：{"kind": "empty"|"missing"|"no_tool"|"error"|"image"|"video",
                "width", "height", "duration", "codec", "error", "path"}
    先尝试 Pillow（图片），失败再用 ffprobe 探测视频。
    """
    p = str(path or "").strip()
    out = {"kind": "empty", "width": 0, "height": 0, "duration": 0.0,
           "codec": "", "error": "", "path": p}
    if not p:
        return out
    try:
        if not os.path.isfile(p):
            out["kind"] = "missing"
            return out
    except Exception:
        out["kind"] = "missing"
        return out
    sz = _pillow_probe(p)
    if sz is not None:
        out.update({"kind": "image", "width": sz[0], "height": sz[1], "codec": "image"})
        return out
    # 视频：需要 ffmpeg + ffprobe
    ff = find_ffmpeg()
    fp = find_ffprobe()
    if not ff or not fp:
        out["kind"] = "no_tool"
        out["error"] = "ffmpeg/ffprobe not found"
        return out
    try:
        cmd = [fp, "-v", "error", "-select_streams", "v:0",
               "-show_entries", "stream=width,height,codec_name,duration:format=duration",
               "-of", "json", p]
        r = subprocess.run(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                           stderr=subprocess.PIPE, timeout=_FFMPEG_TIMEOUT,
                           creationflags=_creationflags())
        if r.returncode != 0:
            out["kind"] = "error"
            out["error"] = (r.stderr or b"").decode("utf-8", "replace")[:200]
            return out
        data = json.loads((r.stdout or b"{}").decode("utf-8", "replace"))
        streams = data.get("streams") or []
        if not streams:
            out["kind"] = "error"
            out["error"] = "no video stream"
            return out
        st = streams[0]
        w = int(st.get("width") or 0)
        h = int(st.get("height") or 0)
        if w <= 0 or h <= 0:
            out["kind"] = "error"
            out["error"] = "invalid video size"
            return out
        dur = st.get("duration")
        if dur in (None, "", "N/A"):
            dur = (data.get("format") or {}).get("duration")
        try:
            duration = float(dur)
        except (TypeError, ValueError):
            duration = 0.0
        if duration != duration or duration < 0:
            duration = 0.0
        out.update({"kind": "video", "width": w, "height": h,
                    "duration": duration, "codec": str(st.get("codec_name") or ""),
                    "error": ""})
        return out
    except Exception as exc:
        out["kind"] = "error"
        out["error"] = "%s: %s" % (type(exc).__name__, exc)
        return out


# ───────────────────────────── 图片渲染与缓存 ────────────────────────────────

_IMG_CACHE: dict = {}
_IMG_ORDER: list = []


def _image_cache_key(path: str, cx, cy, scale):
    try:
        st = os.stat(path)
        mtime, size = int(st.st_mtime_ns), int(st.st_size)
    except Exception:
        mtime, size = 0, 0
    return (os.path.abspath(path), mtime, size,
            round(float(cx), 4), round(float(cy), 4), round(float(scale), 4))


def render_image(path, cx, cy, scale) -> Image.Image:
    """图片 → 裁切 8:3 → 960×360 RGB；同配置重复调用返回缓存对象（同一对象）。"""
    key = _image_cache_key(path, cx, cy, scale)
    hit = _IMG_CACHE.get(key)
    if hit is not None:
        return hit
    with Image.open(path) as im:
        try:
            im.seek(0)
        except Exception:
            pass
        rgb = im.convert("RGB")
        sw, sh = rgb.size
        x0, y0, w, h = compute_crop_box(sw, sh, cx, cy, scale)
        frame = rgb.crop((x0, y0, x0 + w, y0 + h)).resize((OUT_W, OUT_H), Image.LANCZOS)
        if frame is not rgb:
            try:
                rgb.close()
            except Exception:
                pass
    _IMG_CACHE[key] = frame
    _IMG_ORDER.append(key)
    while len(_IMG_ORDER) > 6:
        old = _IMG_ORDER.pop(0)
        _IMG_CACHE.pop(old, None)
    return frame


# ───────────────────────────── 视频解码（MediaPlayer） ───────────────────────

def _read_exact(stream, n: int):
    """从管道精确读 n 字节；EOF/不足返回 None。"""
    try:
        buf = bytearray()
        while len(buf) < n:
            chunk = stream.read(n - len(buf))
            if not chunk:
                break
            buf.extend(chunk)
        if len(buf) == n:
            return bytes(buf)
    except Exception:
        return None
    return None


class MediaPlayer:
    """视频帧播放器：单个 ffmpeg 子进程输出 rawvideo rgb24 960×360 管道。

    参数：源路径、裁切框 (x0,y0,w,h)（源图坐标）、输出 fps（1~30）。
    `read_frame()` 阻塞读一帧；EOF/异常返回 None（由上层决定重启/降级）。
    `close()` 幂等：terminate → wait ≤1s → kill + wait。
    """

    def __init__(self, path: str, crop_box, fps: float = 30.0):
        self.path = str(path)
        self.crop_box = tuple(int(v) for v in crop_box)
        try:
            f = float(fps)
        except (TypeError, ValueError):
            f = 30.0
        if f != f or f <= 0:
            f = 30.0
        self.fps = max(1.0, min(30.0, f))
        self.proc = None
        self.starts = 0

    def build_command(self, ffmpeg: str) -> list[str]:
        x0, y0, w, h = self.crop_box
        fps_s = ("%.3f" % self.fps).rstrip("0").rstrip(".") or "30"
        # -noautorotate：输出保持编码尺寸（与 ffprobe 的 width/height 一致），避免带旋转元数据
        # 的视频被 ffmpeg 自动旋转后与裁切框坐标系不一致导致变形。
        return [
            ffmpeg, "-hide_banner", "-loglevel", "error", "-nostdin",
            "-noautorotate", "-stream_loop", "-1", "-i", self.path, "-an",
            "-vf", "crop=%d:%d:%d:%d,scale=%d:%d:flags=bilinear"
                   % (w, h, x0, y0, OUT_W, OUT_H),
            "-r", fps_s, "-f", "rawvideo", "-pix_fmt", "rgb24", "pipe:1",
        ]

    def start(self) -> bool:
        self.close()
        ff = find_ffmpeg()
        if not ff:
            return False
        try:
            self.proc = subprocess.Popen(
                self.build_command(ff),
                stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                bufsize=FRAME_BYTES,
                creationflags=_creationflags())
            self.starts += 1
            return True
        except Exception:
            self.proc = None
            return False

    def alive(self) -> bool:
        return self.proc is not None and self.proc.poll() is None

    def read_frame(self):
        p = self.proc
        if p is None or p.stdout is None:
            return None
        data = _read_exact(p.stdout, FRAME_BYTES)
        if data is None:
            return None
        try:
            return Image.frombytes("RGB", (OUT_W, OUT_H), data)
        except Exception:
            return None

    def close(self) -> None:
        p = self.proc
        self.proc = None
        if p is None:
            return
        try:
            if p.stdout is not None:
                p.stdout.close()
        except Exception:
            pass
        try:
            if p.poll() is None:
                p.terminate()
                try:
                    p.wait(timeout=1.0)
                except Exception:
                    try:
                        p.kill()
                    except Exception:
                        pass
                    try:
                        p.wait(timeout=1.0)
                    except Exception:
                        pass
        except Exception:
            pass
        # 二次确认回收（幂等）
        try:
            if p.poll() is None:
                p.kill()
                p.wait(timeout=1.0)
        except Exception:
            pass


# ───────────────────────────── MediaSource（推流期帧源） ─────────────────────

class MediaSource:
    """推流期媒体帧源：图片（缓存）/ 视频（ffmpeg 管道 + 自动重启 + 降级占位）。

    - `read(stop_event=None)` → PIL 960×360 RGB；永不抛异常（失败→占位帧/None）。
    - `close()`：停止并回收 ffmpeg 子进程（幂等）。
    """

    def __init__(self, cfg, fps: float | None = None, on_log=None):
        c = normalize(cfg)
        self.cfg = c
        self.fps = float(fps if fps is not None else c["fps"])
        self.path = c["media_path"]
        self.cx = c["media_crop_x"]
        self.cy = c["media_crop_y"]
        self.scale = c["media_crop_scale"]
        self._on_log = on_log if callable(on_log) else (lambda _s: None)
        self._logged: set = set()
        self._closed = False
        self._degraded = False
        self._fail_count = 0
        self._player: MediaPlayer | None = None
        self.kind = "placeholder"
        self.placeholder_text = MSG_EMPTY
        self.src_w = 0
        self.src_h = 0
        self.duration = 0.0
        self.crop_box = (0, 0, 1, 1)
        self.restarts = 0
        self.info = probe_media(self.path)
        self._setup()

    def _log_once(self, msg: str) -> None:
        if msg in self._logged:
            return
        self._logged.add(msg)
        try:
            self._on_log(msg)
        except Exception:
            pass

    def _set_placeholder(self, text: str) -> None:
        self.kind = "placeholder"
        self.placeholder_text = text
        self._log_once("[media] 降级占位帧：%s（path=%r）" % (text, self.path))

    def _setup(self) -> None:
        info = self.info
        k = info["kind"]
        if k == "empty":
            self._set_placeholder(MSG_EMPTY)
        elif k == "missing":
            self._set_placeholder(MSG_MISSING)
        elif k == "no_tool":
            self._set_placeholder(MSG_NO_FFMPEG)
        elif k == "error":
            self._set_placeholder(MSG_UNREADABLE)
        elif k == "image":
            self.kind = "image"
            self.src_w, self.src_h = info["width"], info["height"]
            self.crop_box = compute_crop_box(self.src_w, self.src_h,
                                             self.cx, self.cy, self.scale)
        elif k == "video":
            self.kind = "video"
            self.src_w, self.src_h = info["width"], info["height"]
            self.duration = float(info["duration"] or 0.0)
            self.crop_box = compute_crop_box(self.src_w, self.src_h,
                                             self.cx, self.cy, self.scale)
        else:
            self._set_placeholder(MSG_UNREADABLE)

    def _placeholder(self) -> Image.Image:
        return placeholder_frame(self.placeholder_text)

    def _ensure_player(self):
        if self._player is not None:
            return self._player
        p = MediaPlayer(self.path, self.crop_box, fps=self.fps)
        if not p.start():
            return None
        self._player = p
        self.restarts += 1
        return p

    def _close_player(self) -> None:
        p = self._player
        self._player = None
        if p is not None:
            try:
                p.close()
            except Exception:
                pass

    def _degrade(self, text: str) -> None:
        self._degraded = True
        self._close_player()
        self._set_placeholder(text)

    def _sleep_retry(self, stop_event, seconds: float = 0.5, poll_fn=None) -> bool:
        """可被 stop_event / close 打断的等待；返回 False 表示已要求停止。
        R24b：等待期间按 50ms 节拍调用 poll_fn（触摸横滑等动作不被重试等待拖延）。"""
        end = time.perf_counter() + seconds
        while time.perf_counter() < end:
            if self._closed or (stop_event is not None and stop_event.is_set()):
                return False
            if callable(poll_fn):
                try:
                    poll_fn()
                except Exception:
                    pass
            time.sleep(0.05)
        return True

    def read(self, stop_event=None, poll_fn=None):
        """取一帧 960×360 RGB；stop/close 时返回 None；失败降级占位帧不抛异常。
        R24b：可选 poll_fn 在可能阻塞/重试等待期间被调用（消费触摸横滑等动作）。"""
        def _poll():
            if callable(poll_fn):
                try:
                    poll_fn()
                except Exception:
                    pass

        if self._closed:
            return None
        if stop_event is not None and stop_event.is_set():
            return None
        if self.kind == "image":
            try:
                return render_image(self.path, self.cx, self.cy, self.scale)
            except Exception as exc:
                self._degrade(MSG_UNREADABLE)
                self._log_once("[media] 图片读取失败：%s: %s" % (type(exc).__name__, exc))
                return self._placeholder()
        if self.kind != "video":
            return self._placeholder()
        if self._degraded:
            return self._placeholder()

        for _attempt in range(3):
            if self._closed:
                return None
            if stop_event is not None and stop_event.is_set():
                return None
            _poll()
            player = self._ensure_player()
            if player is not None:
                frame = player.read_frame()
                _poll()
                if frame is not None:
                    self._fail_count = 0
                    return frame
                # EOF / 解码异常 / 进程退出
                self._close_player()
            self._fail_count += 1
            if self._fail_count >= 3:
                self._degrade(MSG_UNREADABLE)
                return self._placeholder()
            if not self._sleep_retry(stop_event, 0.5, poll_fn=poll_fn):
                return None
        self._degrade(MSG_UNREADABLE)
        return self._placeholder()

    def close(self) -> None:
        self._closed = True
        self._close_player()


# ───────────────────────────── 预览源 / 单帧渲染 ─────────────────────────────

_PREVIEW_CACHE: dict = {}


def _preview_key(path: str, kind: str):
    try:
        st = os.stat(path)
        return (os.path.abspath(path), int(st.st_mtime_ns), int(st.st_size), kind)
    except Exception:
        return (str(path), 0, 0, kind)


def _open_preview_image(path: str) -> Image.Image:
    with Image.open(path) as im:
        try:
            im.seek(0)
        except Exception:
            pass
        rgb = im.convert("RGB")
    w, h = rgb.size
    mx = max(w, h)
    if mx > 1280:
        r = 1280.0 / float(mx)
        nw = max(1, int(round(w * r)))
        nh = max(1, int(round(h * r)))
        rgb = rgb.resize((nw, nh), Image.LANCZOS)
    return rgb


def _extract_video_preview(path: str, info: dict):
    """用 ffmpeg 抽一帧 PNG（最大边 ≤1280）作为裁切预览源；失败返回 None。"""
    ff = find_ffmpeg()
    if not ff:
        return None
    sw = int(info.get("width") or 0)
    sh = int(info.get("height") or 0)
    if sw <= 0 or sh <= 0:
        return None
    mx = max(sw, sh)
    if mx > 1280:
        r = 1280.0 / float(mx)
        pw = max(2, int(round(sw * r / 2.0)) * 2)
        ph = max(2, int(round(sh * r / 2.0)) * 2)
    else:
        pw, ph = sw, sh
    vf = "scale=%d:%d" % (pw, ph)
    dur = float(info.get("duration") or 0.0)
    times = []
    if dur > 0:
        times.append(min(1.0, max(0.0, dur * 0.25)))
    times.append(0.0)
    for t in times:
        try:
            cmd = [ff, "-hide_banner", "-loglevel", "error", "-nostdin",
                   "-noautorotate", "-ss", "%.3f" % t, "-i", path, "-frames:v", "1", "-an",
                   "-vf", vf, "-f", "image2pipe", "-vcodec", "png", "pipe:1"]
            r = subprocess.run(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                               stderr=subprocess.DEVNULL, timeout=_FFMPEG_TIMEOUT,
                               creationflags=_creationflags())
            out = r.stdout or b""
            if r.returncode == 0 and out:
                with Image.open(io.BytesIO(out)) as im:
                    return im.convert("RGB")
        except Exception:
            continue
    return None


def load_preview_source(cfg) -> Image.Image:
    """返回完整源画面（PIL RGB，最大边 ≤1280）供 GUI 裁切框叠加显示。

    - 图片：直接打开（超大图缩到最大边 ≤1280）；
    - 视频：ffmpeg 抽一帧，按 path+mtime 缓存（拖拽裁切框期间绝不重抽）；
    - 空/缺失/缺 ffmpeg/失败：返回占位图（不抛异常）。
    """
    try:
        c = normalize(cfg)
    except Exception:
        return placeholder_frame(MSG_UNREADABLE)
    path = c["media_path"]
    info = probe_media(path)
    k = info["kind"]
    if k == "empty":
        return placeholder_frame(MSG_EMPTY)
    if k == "missing":
        return placeholder_frame(MSG_MISSING)
    if k == "no_tool":
        return placeholder_frame(MSG_NO_FFMPEG)
    if k == "error":
        return placeholder_frame(MSG_UNREADABLE)
    key = _preview_key(path, k)
    hit = _PREVIEW_CACHE.get(key)
    if hit is not None:
        return hit
    try:
        if k == "image":
            img = _open_preview_image(path)
        else:
            img = _extract_video_preview(path, info)
        if img is None:
            img = placeholder_frame(MSG_UNREADABLE)
    except Exception:
        img = placeholder_frame(MSG_UNREADABLE)
    if len(_PREVIEW_CACHE) > 4:
        _PREVIEW_CACHE.clear()
    _PREVIEW_CACHE[key] = img
    return img


def _extract_raw_video_frame(ff: str, path: str, t: float, crop_box) -> bytes | None:
    x0, y0, w, h = crop_box
    try:
        cmd = [ff, "-hide_banner", "-loglevel", "error", "-nostdin",
               "-noautorotate", "-ss", "%.3f" % t, "-i", path, "-frames:v", "1", "-an",
               "-vf", "crop=%d:%d:%d:%d,scale=%d:%d:flags=bilinear"
                      % (w, h, x0, y0, OUT_W, OUT_H),
               "-f", "rawvideo", "-pix_fmt", "rgb24", "pipe:1"]
        r = subprocess.run(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                           stderr=subprocess.DEVNULL, timeout=_FFMPEG_TIMEOUT,
                           creationflags=_creationflags())
        out = r.stdout or b""
        if r.returncode == 0 and len(out) == FRAME_BYTES:
            return out
    except Exception:
        pass
    return None


def render_media(cfg) -> Image.Image:
    """按配置渲染媒体模式 960×360 RGB（不含饱和度，由 runner 统一 _apply_sat）。

    返回对象只读使用（调用方不做原地修改）：图片命中缓存时重复调用返回同一对象。
    """
    try:
        c = normalize(cfg)
    except Exception:
        return placeholder_frame(MSG_UNREADABLE)
    path = c["media_path"]
    info = probe_media(path)
    k = info["kind"]
    if k == "empty":
        return placeholder_frame(MSG_EMPTY)
    if k == "missing":
        return placeholder_frame(MSG_MISSING)
    if k == "no_tool":
        return placeholder_frame(MSG_NO_FFMPEG)
    if k == "error":
        return placeholder_frame(MSG_UNREADABLE)
    if k == "image":
        try:
            return render_image(path, c["media_crop_x"], c["media_crop_y"],
                                c["media_crop_scale"])
        except Exception:
            return placeholder_frame(MSG_UNREADABLE)
    # video
    ff = find_ffmpeg()
    if not ff:
        return placeholder_frame(MSG_NO_FFMPEG)
    box = compute_crop_box(info["width"], info["height"],
                           c["media_crop_x"], c["media_crop_y"], c["media_crop_scale"])
    dur = float(info.get("duration") or 0.0)
    t = min(1.0, max(0.0, dur * 0.25)) if dur > 0 else 0.0
    data = _extract_raw_video_frame(ff, path, t, box)
    if data is None and t > 0:
        data = _extract_raw_video_frame(ff, path, 0.0, box)
    if data is None:
        return placeholder_frame(MSG_UNREADABLE)
    try:
        return Image.frombytes("RGB", (OUT_W, OUT_H), data)
    except Exception:
        return placeholder_frame(MSG_UNREADABLE)


def describe_media(cfg) -> dict:
    """媒体配置探测摘要（推流/selftest 日志用；不启动播放进程）。"""
    try:
        c = normalize(cfg)
    except Exception:
        return {"path": "", "exists": False, "kind": "error", "width": 0, "height": 0,
                "duration": 0.0, "codec": "", "ffmpeg": "", "ffprobe": "",
                "crop_box": (0, 0, 0, 0), "error": "bad cfg"}
    path = c["media_path"]
    info = probe_media(path)
    out = {
        "path": path,
        "exists": bool(path and os.path.isfile(path)),
        "kind": info["kind"],
        "width": info["width"],
        "height": info["height"],
        "duration": info["duration"],
        "codec": info["codec"],
        "ffmpeg": find_ffmpeg() or "",
        "ffprobe": find_ffprobe() or "",
        "crop_box": (0, 0, 0, 0),
        "error": info["error"],
    }
    if info["kind"] in ("image", "video") and info["width"] > 0:
        out["crop_box"] = compute_crop_box(info["width"], info["height"],
                                           c["media_crop_x"], c["media_crop_y"],
                                           c["media_crop_scale"])
    return out
