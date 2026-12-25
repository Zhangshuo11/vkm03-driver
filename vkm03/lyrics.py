"""R8–R10 歌词模块：正在播放媒体抓取（SMTC）+ LRC 解析 + 本地/在线歌词匹配 + 进度定位。

设计要点（零新增 Python 依赖）：
  - SMTC（GlobalSystemMediaTransportControlsSessionManager）通过**系统自带的
    Windows PowerShell 5.1** 的 WinRT 投影读取（常驻子进程、每 0.5s 输出一行 JSON），
    避免引入 winsdk/winrt 等额外依赖与 exe 体积膨胀；PowerShell 不可用/报错时
    自动降级为读取常见播放器窗口标题。
  - 歌词匹配（R10 新优先级）：网易云公开接口（搜索 song id → song/lyric 取 LRC +
    搜索结果/ song/detail 取专辑封面 picUrl）→ 本地同名 .lrc → LRCLIB
    （免费无 key）→ 无歌词提示。`lyrics_online` 作为在线总开关同时控制
    网易云 + LRCLIB；`lyrics_source` = netease（默认）/ lrclib / local 可细分。
    结果（含封面图）写入本地缓存目录（%APPDATA%/VKM03/lyrics_cache），同曲二次秒开。
  - 网易云接口无需 cookie / 登录（实测 2026-12：cloudsearch/pc、song/lyric、
    song/detail 均匿名可用）；全程标准库 urllib，单次请求超时 ≤4.5s，失败静默降级。
  - 未找到歌词 / 无播放器 / SMTC 不可用 → 返回友好状态（no_lyrics / no_media），
    不抛异常、不阻塞推帧。
  - 进度定位：使用 SMTC timeline（lastUpdatedTime 外推）；SMTC 不可用时按 LRC
    时间轴自行走带（从匹配到该曲目起计时）。
  - 字体：只检测少量精选中文字体（微软雅黑 / 等线 / 思源黑体 / HarmonyOS Sans /
    霞鹜文楷 / 黑体 / 楷体），不列出系统全部字体。
  - R19 媒体源优先级：① 网易云（cloudmusic.elog 实时进度，只读）→ ② SMTC →
    ③ 窗口标题降级；网易云暂停仍优先（playing=False、pos 冻结不滚动），播完/无曲目
    回退 ②/③；推流/预览一律使用媒体真实进度（不再从 0 自走带），仅窗口降级且无
    进度时才按时间轴自走（已知暂停则不自走）。一次性探测网易云命中时不启动/等待
    SMTC PowerShell 桥（~500ms → ≤50ms）。

MIT License.
"""

from __future__ import annotations

import bisect
import ctypes
import hashlib
import io
import json
import os
import re
import subprocess
import sys
import tempfile
import threading
import time
import unicodedata
import urllib.parse
import urllib.request
from pathlib import Path

from . import seek as seek_mod

POLL_INTERVAL = 0.3          # 后台轮询间隔（秒；R29：暂停/恢复切换更及时，CPU 开销可忽略）
SMTC_POLL_MS = 500           # PowerShell 子进程输出间隔（毫秒）
SMTC_STALE = 3.0             # SMTC 数据超过该秒数视为过期
HTTP_TIMEOUT = 4.5           # 在线歌词请求超时上限（秒，单次请求 + 网易云整链预算）
PLAIN_LINE_SECONDS = 4.0     # 无时间轴纯文本歌词：每行停留秒数
USER_AGENT = "VKM03Monitor/0.4 (desktop lyrics display; local)"
LRCLIB_SEARCH = "https://lrclib.net/api/search"

# ── R10 网易云公开接口（2026-12 实测匿名可用，无需 cookie / 登录）──────────────
NETEASE_SEARCH = "https://music.163.com/api/cloudsearch/pc"   # ?s=&type=1&limit=&offset=
NETEASE_LYRIC = "https://music.163.com/api/song/lyric"        # ?id=&lv=1&kv=1&tv=-1
NETEASE_DETAIL = "https://music.163.com/api/song/detail"      # ?ids=[id]
NETEASE_UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
              "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36")
NETEASE_HEADERS = {
    "User-Agent": NETEASE_UA,
    "Referer": "https://music.163.com/",
    "Accept": "application/json, text/plain, */*",
}
COVER_MAX_BYTES = 6 * 1024 * 1024
LYRICS_SOURCES = ("netease", "lrclib", "local")
DEFAULT_LYRICS_SOURCE = "netease"

# ───────────────────────────── 精选字体 ──────────────────────────────────────

FONT_SPECS = [
    {"key": "yahei", "label": "微软雅黑",
     "files": ["msyh.ttc"], "bold": ["msyhbd.ttc"]},
    {"key": "yahei_light", "label": "微软雅黑 Light",
     "files": ["msyhl.ttc"], "bold": []},
    {"key": "deng", "label": "等线",
     "files": ["Deng.ttf"], "bold": ["Dengb.ttf"]},
    {"key": "noto", "label": "思源黑体 / Noto Sans SC",
     "files": ["NotoSansSC-VF.ttf", "Noto Sans SC (TrueType).otf",
               "Noto Sans SC Medium (TrueType).otf"],
     "bold": ["Noto Sans SC Bold (TrueType).otf"]},
    {"key": "sourcehan", "label": "思源黑体 Source Han Sans",
     "files": ["SourceHanSansSC-Regular.otf", "SourceHanSansSC-Normal.otf",
               "SourceHanSansCN-Regular.otf"],
     "bold": ["SourceHanSansSC-Bold.otf"]},
    {"key": "harmony", "label": "HarmonyOS Sans",
     "files": ["HarmonyOS_Sans_SC_Regular.ttf", "HarmonyOS_Sans_SC_Medium.ttf"],
     "bold": ["HarmonyOS_Sans_SC_Bold.ttf"]},
    {"key": "wenkai", "label": "霞鹜文楷 LXGW WenKai",
     "files": ["LXGWWenKai-Regular.ttf", "LXGWWenKaiLite-Regular.ttf"],
     "bold": ["LXGWWenKai-Bold.ttf"]},
    {"key": "simhei", "label": "黑体 SimHei",
     "files": ["simhei.ttf"], "bold": []},
    {"key": "kaiti", "label": "楷体 KaiTi",
     "files": ["simkai.ttf"], "bold": []},
    # R29：Malgun Gothic 作为可选主字体；同时用作 Hangul 缺字形回退字体
    {"key": "malgun", "label": "맑은 고딕 Malgun Gothic",
     "files": ["malgun.ttf", "malgunsl.ttf"],
     "bold": ["malgunbd.ttf", "malgun.ttf", "malgunsl.ttf"]},
]

# R29：Hangul 字符区间（韩文音节 / 字母 / 兼容字母 / 扩展 A / 扩展 B）
HANGUL_RANGES = (
    (0xAC00, 0xD7A3),   # Hangul Syllables
    (0x1100, 0x11FF),   # Hangul Jamo
    (0x3130, 0x318F),   # Hangul Compatibility Jamo
    (0xA960, 0xA97F),   # Hangul Jamo Extended-A
    (0xD7B0, 0xD7FF),   # Hangul Jamo Extended-B
)
# 回退候选：优先 Malgun Gothic，其次常见韩文字体；都没有则安全退回主字体
_HANGUL_FALLBACK_BOLD = [
    "malgunbd.ttf", "malgun.ttf", "malgunsl.ttf", "gulim.ttc",
    "batang.ttc", "NanumGothicBold.ttf", "NanumGothic.ttf",
]
_HANGUL_FALLBACK_REGULAR = [
    "malgun.ttf", "malgunsl.ttf", "malgunbd.ttf", "gulim.ttc",
    "batang.ttc", "NanumGothic.ttf", "NanumGothicBold.ttf",
]


def is_hangul(ch: str) -> bool:
    """判断单字符是否属于 Hangul 区间。"""
    if not ch:
        return False
    o = ord(ch[0])
    for a, b in HANGUL_RANGES:
        if a <= o <= b:
            return True
    return False


def has_hangul(text: str) -> bool:
    return bool(text) and any(is_hangul(ch) for ch in text)


class FontStack:
    """R29：按字符区间回退的字体栈（同一行中韩混排逐字选择实际字体）。

    中文/英文等仍用主字体，保持原有风格；Hangul 字符走 Malgun Gothic 回退字体。
    对调用方暴露 getlength()/getmetrics() 兼容 PIL 字体接口；绘制时用 font_for(ch)
    取实际字体。对象按 (主路径, 回退路径, 字号, 粗体) 缓存复用，可直接作缓存 key。
    """

    __slots__ = ("primary", "fallback", "primary_path", "fallback_path")

    def __init__(self, primary, fallback, primary_path: str | None = None,
                 fallback_path: str | None = None):
        self.primary = primary
        self.fallback = fallback
        self.primary_path = primary_path or ""
        self.fallback_path = fallback_path or ""

    @property
    def paths(self) -> tuple[str, str]:
        return (self.primary_path, self.fallback_path)

    def font_for(self, ch: str):
        if self.fallback is not None and ch and is_hangul(ch):
            return self.fallback
        return self.primary

    def getlength(self, text: str) -> float:
        if not text:
            return 0.0
        if self.fallback is None or not has_hangul(text):
            return float(self.primary.getlength(text))
        total = 0.0
        for ch in text:
            f = self.fallback if is_hangul(ch) else self.primary
            total += float(f.getlength(ch))
        return total

    def getmetrics(self):
        try:
            return self.primary.getmetrics()
        except Exception:
            return self.fallback.getmetrics()


def _font_dirs() -> list[Path]:
    dirs: list[Path] = []
    windir = os.environ.get("WINDIR") or os.environ.get("SystemRoot") or r"C:\Windows"
    dirs.append(Path(windir) / "Fonts")
    local = os.environ.get("LOCALAPPDATA")
    if local:
        dirs.append(Path(local) / "Microsoft" / "Windows" / "Fonts")
    return dirs


def _find_font_file(names: list[str]) -> str | None:
    """在系统字体目录查找候选文件名（不区分大小写）。"""
    if not names:
        return None
    for d in _font_dirs():
        try:
            if not d.is_dir():
                continue
            existing = {p.name.lower(): p for p in d.iterdir() if p.is_file()}
        except Exception:
            continue
        for n in names:
            p = existing.get(n.lower())
            if p is not None:
                return str(p)
    return None


_FONTS_CACHE: list[dict] | None = None
_FONT_OBJ_CACHE: dict[tuple[str, int], object] = {}


def available_fonts(refresh: bool = False) -> list[dict]:
    """返回本机可用的精选字体列表 [{"key","label","path"}]（按优先级）。"""
    global _FONTS_CACHE
    if _FONTS_CACHE is not None and not refresh:
        return [dict(f) for f in _FONTS_CACHE]
    _FONT_FILE_CACHE.clear()
    _FALLBACK_FILE_CACHE.clear()
    _FB_FONT_OBJ_CACHE.clear()
    out: list[dict] = []
    for spec in FONT_SPECS:
        path = _find_font_file(spec["files"])
        if path:
            out.append({"key": spec["key"], "label": spec["label"], "path": path})
    _FONTS_CACHE = out
    return [dict(f) for f in out]


def resolve_font_spec(key: str | None) -> dict | None:
    """按配置 key 解析字体；auto/未知/不存在 → 回退到本机优先级最高的可用字体。"""
    fonts = available_fonts()
    if not fonts:
        return None
    if key and key != "auto":
        for f in fonts:
            if f["key"] == key:
                return f
    return fonts[0]


_FONT_FILE_CACHE: dict[tuple, "str | None"] = {}


def font_file(key: str | None, bold: bool = False) -> str | None:
    """返回字体文件路径（bold 时优先粗体文件，没有则用常规）。

    R14：结果按 (key, bold) 缓存——此前每次 get_font→font_file 都会在粗体时
    重扫系统字体目录（每帧数百次 stat，约 3ms/帧），缓存后 O(1)。
    """
    ck = (key, bool(bold))
    if ck in _FONT_FILE_CACHE:
        return _FONT_FILE_CACHE[ck]
    spec = resolve_font_spec(key)
    if spec is None:
        _FONT_FILE_CACHE[ck] = None
        return None
    path = spec["path"]
    if bold:
        meta = next((s for s in FONT_SPECS if s["key"] == spec["key"]), None)
        b = _find_font_file((meta or {}).get("bold") or [])
        if b:
            path = b
    _FONT_FILE_CACHE[ck] = path
    return path


def get_font(key: str | None, size: int, bold: bool = False):
    """缓存加载 PIL TrueType 字体；失败回退默认字体（绝不抛异常）。"""
    size = max(6, int(size))
    path = font_file(key, bold)
    ck = (path or "", size | (0x10000 if bold else 0))
    f = _FONT_OBJ_CACHE.get(ck)
    if f is not None:
        return f
    try:
        from PIL import ImageFont
        if path:
            f = ImageFont.truetype(path, size)
        else:
            f = ImageFont.load_default()
    except Exception:
        try:
            from PIL import ImageFont
            f = ImageFont.load_default()
        except Exception:
            f = None
    if f is not None:
        if len(_FONT_OBJ_CACHE) > 300:
            _FONT_OBJ_CACHE.clear()
        _FONT_OBJ_CACHE[ck] = f
    return f


# R29：Hangul 回退字体路径/对象/字体栈缓存
_FALLBACK_FILE_CACHE: dict[bool, "str | None"] = {}
_FB_FONT_OBJ_CACHE: dict[tuple, object] = {}
_STACK_CACHE: dict[tuple, FontStack] = {}


def fallback_font_file(bold: bool = False) -> str | None:
    """解析 Hangul 回退字体文件（Malgun Gothic 优先，找不到安全返回 None）。"""
    ck = bool(bold)
    if ck in _FALLBACK_FILE_CACHE:
        return _FALLBACK_FILE_CACHE[ck]
    names = _HANGUL_FALLBACK_BOLD if bold else _HANGUL_FALLBACK_REGULAR
    try:
        path = _find_font_file(names)
    except Exception:
        path = None
    _FALLBACK_FILE_CACHE[ck] = path
    return path


def _load_font_path(path: str | None, size: int):
    """按具体字体文件路径加载缓存字体对象；失败返回 None（调用方回退主字体）。"""
    if not path:
        return None
    size = max(6, int(size))
    ck = (str(path), size)
    f = _FB_FONT_OBJ_CACHE.get(ck)
    if f is not None:
        return f
    try:
        from PIL import ImageFont
        f = ImageFont.truetype(str(path), size)
    except Exception:
        f = None
    if f is not None:
        if len(_FB_FONT_OBJ_CACHE) > 300:
            _FB_FONT_OBJ_CACHE.clear()
        _FB_FONT_OBJ_CACHE[ck] = f
    return f


def get_font_for_text(key: str | None, size: int, bold: bool, text: str):
    """R29：为一段文本选字体。纯非 Hangul / 无需回退时返回原主字体（零回归）。

    含 Hangul 且能找到不同回退字体时返回 FontStack：中文仍用主字体，Hangul 用
    Malgun Gothic；找不到回退字体或主字体已是回退字体时安全返回主字体。
    """
    primary = get_font(key, size, bold)
    if primary is None:
        return None
    if not has_hangul(text):
        return primary
    fb_path = fallback_font_file(bold)
    if not fb_path:
        return primary
    p_path = font_file(key, bold)
    try:
        if p_path and os.path.normcase(str(p_path)) == os.path.normcase(str(fb_path)):
            return primary
    except Exception:
        pass
    fb = _load_font_path(fb_path, size)
    if fb is None or fb is primary:
        return primary
    ck = (str(p_path or ""), str(fb_path), max(6, int(size)), bool(bold))
    stack = _STACK_CACHE.get(ck)
    if stack is None:
        if len(_STACK_CACHE) > 256:
            _STACK_CACHE.clear()
        stack = FontStack(primary, fb, p_path, fb_path)
        _STACK_CACHE[ck] = stack
    return stack


# ───────────────────────────── LRC 解析 ──────────────────────────────────────

_TIME_TAG_RE = re.compile(r"\[(\d{1,3}):(\d{1,2})(?:[.:](\d{1,3}))?\]")
_OFFSET_RE = re.compile(r"\[offset:\s*([+-]?\d+)\s*\]", re.IGNORECASE)
_META_LINE_RE = re.compile(
    r"^\s*\[(ti|ar|al|by|re|ve|length|offset|tool|kana|au|al|lyricist|composer)\s*:",
    re.IGNORECASE)


def _frac_to_sec(frac: str | None) -> float:
    if not frac:
        return 0.0
    s = (frac + "000")[:3]
    try:
        return int(s) / 1000.0
    except ValueError:
        return 0.0


def parse_lrc(text: str) -> tuple[list[dict], bool]:
    """解析 LRC 文本，返回 (lines, synced)。

    lines: [{"t": 秒(float), "text": 文本}]，按时间升序；同一时间戳的多行
    （双语歌词常见）合并为一行（用 "  /  " 连接）。支持一行多个时间戳、
    [mm:ss.xx]/[mm:ss.xxx]/[mm:ss:xx]、[offset:±ms]。若没有任何时间戳，
    按纯文本处理：每行按 PLAIN_LINE_SECONDS 均匀排布，synced=False。
    """
    lines: list[dict] = []
    if not isinstance(text, str) or not text.strip():
        return lines, False
    text = text.lstrip("\ufeff").replace("\r\n", "\n").replace("\r", "\n")

    offset_ms = 0
    m = _OFFSET_RE.search(text)
    if m:
        try:
            offset_ms = int(m.group(1))
        except ValueError:
            offset_ms = 0

    timed: list[tuple[float, int, str]] = []
    plain: list[str] = []
    for raw in text.split("\n"):
        line = raw.strip()
        if not line:
            continue
        stamps = list(_TIME_TAG_RE.finditer(line))
        if stamps:
            rest = _TIME_TAG_RE.sub("", line).strip()
            if not rest:
                continue  # 只有时间戳的空行（间奏）跳过
            for k, sm in enumerate(stamps):
                mm = int(sm.group(1))
                ss = int(sm.group(2))
                t = mm * 60.0 + ss + _frac_to_sec(sm.group(3)) - offset_ms / 1000.0
                timed.append((round(max(0.0, t), 3), len(timed), rest))
        elif _META_LINE_RE.match(line):
            continue
        elif line.startswith("[") and line.endswith("]") and ":" in line:
            continue  # 其它未知元数据标签
        else:
            plain.append(line)

    if timed:
        timed.sort(key=lambda x: (x[0], x[1]))
        merged: list[dict] = []
        for t, _order, txt in timed:
            if merged and abs(merged[-1]["t"] - t) < 1e-6:
                if txt not in merged[-1]["text"].split("  /  "):
                    merged[-1]["text"] += "  /  " + txt
            else:
                merged.append({"t": float(t), "text": txt})
        return merged, True

    # 纯文本歌词：无时间轴，按固定节奏排布
    lines = [{"t": round(i * PLAIN_LINE_SECONDS, 3), "text": s}
             for i, s in enumerate(plain)]
    return lines, False


def index_at(lines: list[dict], pos: float) -> int:
    """按播放进度（秒）定位当前歌词行下标；早于第一行返回 -1。"""
    if not isinstance(lines, (list, tuple)) or not lines:
        return -1
    try:
        p = float(pos)
    except (TypeError, ValueError):
        return -1
    if p != p:
        return -1
    times = [float(x.get("t", 0.0)) for x in lines]
    return bisect.bisect_right(times, p) - 1


# ───────────────────────────── 文本归一化 / 本地匹配 ─────────────────────────

def _norm_text(s: str) -> str:
    s = unicodedata.normalize("NFKC", str(s or "")).lower()
    out = []
    for ch in s:
        if ch.isalnum() or "\u4e00" <= ch <= "\u9fff":
            out.append(ch)
    return "".join(out)


def track_key(title: str, artist: str) -> str:
    return "%s|%s" % (_norm_text(title), _norm_text(artist))


def _home_dirs() -> dict[str, Path]:
    home = Path.home()
    return {
        "home": home,
        "music": home / "Music",
        "documents": home / "Documents",
        "downloads": home / "Downloads",
    }


def default_lrc_dirs(extra: list | None = None) -> list[Path]:
    """本地歌词扫描目录：exe 同目录、配置目录/lyrics、音乐/文档/下载（去重存在项）。"""
    cands: list[Path] = []
    try:
        if getattr(sys, "frozen", False):
            cands.append(Path(sys.executable).resolve().parent)
        else:
            cands.append(Path(__file__).resolve().parent.parent)
    except Exception:
        pass
    try:
        from .config import config_path
        cdir = config_path().parent
        cands.append(cdir)
        cands.append(cdir / "lyrics")
    except Exception:
        pass
    hd = _home_dirs()
    cands.extend([hd["music"], hd["documents"], hd["downloads"]])
    # 常见第三方音乐软件下载目录
    cands.append(hd["music"] / "CloudMusic" / "Lyrics")
    if extra:
        cands.extend(Path(p) for p in extra)
    out: list[Path] = []
    seen: set[str] = set()
    for p in cands:
        try:
            k = str(p.resolve()).lower()
        except Exception:
            k = str(p).lower()
        if k in seen:
            continue
        seen.add(k)
        try:
            if p.is_dir():
                out.append(p)
        except Exception:
            continue
    return out


_LOCAL_INDEX_LOCK = threading.Lock()
_LOCAL_INDEX: tuple[tuple, dict] | None = None


def _build_lrc_index(dirs: list[Path], max_files: int = 4000, max_depth: int = 3) -> dict:
    """扫描目录收集 .lrc 文件：{归一化文件名(去扩展名): Path}。"""
    idx: dict = {}
    count = 0
    for root in dirs:
        try:
            root = Path(root)
            if not root.is_dir():
                continue
            stack = [(root, 0)]
            while stack and count < max_files:
                d, depth = stack.pop()
                try:
                    entries = list(os.scandir(d))
                except Exception:
                    continue
                for e in entries:
                    try:
                        if e.is_file(follow_symlinks=False):
                            name = e.name
                            if name.lower().endswith(".lrc"):
                                stem = _norm_text(name[:-4])
                                if stem:
                                    idx.setdefault(stem, []).append(Path(e.path))
                                count += 1
                        elif e.is_dir(follow_symlinks=False) and depth < max_depth:
                            if e.name.startswith("."):
                                continue
                            stack.append((Path(e.path), depth + 1))
                    except Exception:
                        continue
        except Exception:
            continue
    return idx


def _get_lrc_index(dirs: list[Path]) -> dict:
    global _LOCAL_INDEX
    key = tuple(str(d) for d in dirs)
    with _LOCAL_INDEX_LOCK:
        if _LOCAL_INDEX is not None and _LOCAL_INDEX[0] == key:
            return _LOCAL_INDEX[1]
    idx = _build_lrc_index(dirs)
    with _LOCAL_INDEX_LOCK:
        _LOCAL_INDEX = (key, idx)
    return idx


def reset_local_index() -> None:
    """清空本地歌词索引缓存（测试用）。"""
    global _LOCAL_INDEX
    with _LOCAL_INDEX_LOCK:
        _LOCAL_INDEX = None


_BRACKET_RE = re.compile(r"[\(（\[【].*?[\)）\]】]")


def _strip_brackets(s: str) -> str:
    """去掉标题里的括号后缀（如 "(Live)" / "（伴奏）"），便于本地文件名匹配。"""
    return _BRACKET_RE.sub("", str(s or "")).strip()


def find_local_lrc(title: str, artist: str = "",
                   dirs: list | None = None) -> Path | None:
    """按标题/艺术家匹配本地同名 .lrc，返回最匹配的文件路径或 None。"""
    na = _norm_text(artist)
    nt_cands = []
    for t in (title, _strip_brackets(title)):
        n = _norm_text(t)
        if n and n not in nt_cands:
            nt_cands.append(n)
    if not nt_cands:
        return None
    scan_dirs = [Path(d) for d in dirs] if dirs is not None else default_lrc_dirs()
    idx = _get_lrc_index(scan_dirs)
    best: tuple[int, Path] | None = None
    for stem, paths in idx.items():
        score = 0
        for nt in nt_cands:
            sc = 0
            if stem == nt:
                sc = 100
            elif stem == nt + na or stem == na + nt:
                sc = 95
            elif stem.startswith(nt):
                sc = 82
            elif nt in stem:
                sc = 74 if (not na or na in stem) else 60
            elif len(stem) >= 2 and stem in nt:
                sc = 52 if (not na or na in stem) else 40
            score = max(score, sc)
        if score <= 0:
            continue
        for p in paths:
            if best is None or score > best[0]:
                best = (score, p)
    return best[1] if best else None


# ───────────────────────────── R10：HTTP / 缓存 / 网易云 / LRCLIB ──────────────

def cache_dir() -> Path:
    try:
        from .config import config_path
        d = config_path().parent / "lyrics_cache"
    except Exception:
        d = Path(tempfile.gettempdir()) / "VKM03" / "lyrics_cache"
    try:
        d.mkdir(parents=True, exist_ok=True)
    except Exception:
        pass
    return d


def _cache_file(title: str, artist: str) -> Path:
    h = hashlib.sha1(track_key(title, artist).encode("utf-8")).hexdigest()[:20]
    return cache_dir() / (h + ".json")


def cache_get(title: str, artist: str) -> dict | None:
    try:
        p = _cache_file(title, artist)
        if not p.is_file():
            return None
        data = json.loads(p.read_text(encoding="utf-8"))
        if isinstance(data, dict) and isinstance(data.get("lrc"), str) and data["lrc"].strip():
            return data
    except Exception:
        pass
    return None


def cache_put(title: str, artist: str, lrc: str, source: str = "lrclib",
              cover_url: str = "", cover: str = "", song_id: int = 0) -> None:
    """写歌词磁盘缓存（兼容 R8 旧条目：新增字段可选）。"""
    try:
        p = _cache_file(title, artist)
        payload = {"title": title, "artist": artist, "lrc": lrc,
                   "source": source, "ts": time.time()}
        if cover_url:
            payload["cover_url"] = str(cover_url)
        if cover:
            payload["cover"] = str(cover)
        if song_id:
            payload["song_id"] = int(song_id)
        tmp = p.with_name(p.name + ".tmp")
        tmp.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
        os.replace(tmp, p)
    except Exception:
        pass


def _http_get(url: str, timeout: float = HTTP_TIMEOUT, headers: dict | None = None,
              max_bytes: int = 2 * 1024 * 1024) -> bytes:
    """标准库 HTTP GET（测试可 monkeypatch 本函数；不重试、不抛给调用方的责任在调用方）。"""
    req = urllib.request.Request(url, headers=headers or {"User-Agent": USER_AGENT})
    with urllib.request.urlopen(req, timeout=max(0.2, float(timeout))) as resp:
        return resp.read(int(max_bytes))


def _http_json(url: str, timeout: float = HTTP_TIMEOUT, headers: dict | None = None):
    raw = _http_get(url, timeout=timeout, headers=headers, max_bytes=2 * 1024 * 1024)
    return json.loads(raw.decode("utf-8", "replace"))


def _https_url(u) -> str:
    """规范化图片/接口 URL：协议相对 //host → https:，http → https，其余原样。"""
    s = str(u or "").strip()
    if not s:
        return ""
    if s.startswith("//"):
        s = "https:" + s
    elif s.lower().startswith("http://"):
        s = "https://" + s[7:]
    return s


# ── 网易云音乐公开接口（R10）──────────────────────────────────────────────────

def _ne_songs_from(data) -> list:
    if not isinstance(data, dict):
        return []
    res = data.get("result")
    songs = res.get("songs") if isinstance(res, dict) else None
    if not isinstance(songs, list):
        return []
    return [s for s in songs if isinstance(s, dict) and s.get("id") is not None]


def _ne_song_artists(song: dict) -> list[str]:
    if not isinstance(song, dict):
        return []
    ar = song.get("ar") or song.get("artists") or []
    out: list[str] = []
    if isinstance(ar, list):
        for a in ar:
            if isinstance(a, dict):
                n = str(a.get("name") or "").strip()
                if n:
                    out.append(n)
    return out


def _ne_song_album(song: dict) -> dict:
    if not isinstance(song, dict):
        return {}
    for k in ("al", "album"):
        al = song.get(k)
        if isinstance(al, dict):
            return al
    return {}


def _ne_song_cover(song: dict) -> str:
    al = _ne_song_album(song)
    for k in ("picUrl", "pic_url", "blurPicUrl"):
        v = al.get(k)
        if isinstance(v, str) and v.strip():
            return _https_url(v)
    return ""


def _ne_song_duration(song: dict) -> float:
    if not isinstance(song, dict):
        return 0.0
    for k in ("dt", "duration"):
        v = song.get(k)
        if v is not None:
            try:
                f = float(v)
                return f / 1000.0 if f > 1000.0 else f
            except (TypeError, ValueError):
                pass
    return 0.0


def _score_netease_song(song: dict, title: str, artist: str = "",
                        duration: float | None = None) -> float:
    """给搜索结果打分：标题/歌手匹配为主，时长接近、非伴奏/翻唱/Remix 加分。

    网易云搜索对热门歌常把翻唱排在前面（实测“晴天 周杰伦”前 30 条无原唱，
    第 68 条才是周杰伦原版），所以不能盲取第一条，必须按标题+歌手+时长打分。
    """
    if not isinstance(song, dict):
        return -1.0
    name = str(song.get("name") or "")
    nname = _norm_text(name)
    nname_s = _norm_text(_strip_brackets(name))
    nt = _norm_text(title)
    nt_s = _norm_text(_strip_brackets(title))
    if not nname or not nt:
        return -1.0
    score = 0.0
    if nname == nt:
        score += 4.0
    elif nname_s and nt_s and nname_s == nt_s:
        score += 3.2
    elif nt in nname or nname in nt or (nt_s and (nt_s in nname_s or nname_s in nt_s)):
        score += 1.5
    else:
        return -1.0
    ar_names = _ne_song_artists(song)
    na = _norm_text(artist)
    if na and ar_names:
        ar_norm = [_norm_text(x) for x in ar_names if _norm_text(x)]
        if any(na == x or na in x or x in na for x in ar_norm):
            score += 4.0
        elif na in _norm_text(" ".join(ar_names)):
            score += 3.0
        else:
            score -= 0.5
    low = name.lower()
    for kw, pen in (("伴奏", -2.5), ("remix", -1.5), ("cover", -1.8), ("翻", -1.2),
                    ("钢琴版", -1.0), ("纯音乐", -1.0), ("instrumental", -1.5),
                    ("karaoke", -1.8), ("女声版", -1.0), ("男声版", -1.0),
                    ("dj", -1.5), ("live", -0.2), ("现场", -0.4)):
        if kw in low or kw in name:
            score += pen
    dt = _ne_song_duration(song)
    if duration and duration > 0 and dt > 0:
        diff = abs(dt - float(duration))
        if diff <= 2.0:
            score += 2.5
        elif diff <= 6.0:
            score += 1.5
        elif diff <= 15.0:
            score += 0.5
        elif diff > 45.0:
            score -= 1.0
    return score


def _pick_netease_song(songs: list, title: str, artist: str = "",
                       duration: float | None = None) -> tuple[dict | None, float]:
    best = None
    best_sc = -1e9
    for s in songs:
        sc = _score_netease_song(s, title, artist, duration)
        if sc > best_sc:
            best, best_sc = s, sc
    return best, best_sc


def _search_netease_songs(query: str, limit: int, timeout: float) -> list:
    q = urllib.parse.urlencode({"s": query, "type": 1, "limit": int(limit), "offset": 0})
    data = _http_json(NETEASE_SEARCH + "?" + q, timeout=timeout, headers=NETEASE_HEADERS)
    return _ne_songs_from(data)


def _normalize_netease_song(song: dict) -> dict:
    return {
        "id": int(song.get("id") or 0),
        "name": str(song.get("name") or ""),
        "artists": _ne_song_artists(song),
        "album": str(_ne_song_album(song).get("name") or ""),
        "pic_url": _ne_song_cover(song),
        "duration": _ne_song_duration(song),
    }


def search_netease_song(title: str, artist: str = "", duration: float | None = None,
                        timeout: float = HTTP_TIMEOUT, deadline: float | None = None) -> dict | None:
    """搜索网易云歌曲（标题+歌手+时长打分选最优）；失败/超时静默返回 None。"""
    try:
        t = str(title or "").strip()
        if not t:
            return None
        a = str(artist or "").strip()
        deadline = (time.monotonic() + max(0.5, float(timeout))) if deadline is None else deadline
        queries = [("%s %s" % (t, a)).strip() if a else t]
        if a:
            queries.append(t)
        attempts = [(queries[0], 30), (queries[0], 100)]
        if len(queries) > 1:
            attempts.append((queries[1], 30))
        best, best_sc = None, -1e9
        for q, lim in attempts:
            rem = deadline - time.monotonic()
            if rem < 0.45:
                break
            try:
                songs = _search_netease_songs(q, lim, min(rem, float(timeout)))
            except Exception:
                continue
            s, sc = _pick_netease_song(songs, title, artist, duration)
            if s is not None and sc > best_sc:
                best, best_sc = s, sc
            if best_sc >= 6.5:
                break
        if best is None or best_sc < 3.0:
            return None
        return _normalize_netease_song(best)
    except Exception:
        return None


def _netease_lyric(song_id: int, timeout: float) -> tuple[str, bool]:
    """取网易云 LRC（同步歌词）。返回 (lrc, synced)；失败返回 ("", False)。"""
    try:
        q = urllib.parse.urlencode({"id": int(song_id), "lv": 1, "kv": 1, "tv": -1})
        d = _http_json(NETEASE_LYRIC + "?" + q, timeout=timeout, headers=NETEASE_HEADERS)
        if not isinstance(d, dict):
            return "", False
        if d.get("nolyric") or d.get("uncollected"):
            return "", False
        lrc = ((d.get("lrc") or {}).get("lyric") or "").strip()
        if not lrc:
            return "", False
        return lrc, bool(_TIME_TAG_RE.search(lrc))
    except Exception:
        return "", False


def _netease_detail_cover(song_id: int, timeout: float) -> str:
    """song/detail 兜底取专辑封面 picUrl。"""
    try:
        url = NETEASE_DETAIL + "?ids=" + urllib.parse.quote("[%d]" % int(song_id))
        d = _http_json(url, timeout=timeout, headers=NETEASE_HEADERS)
        songs = d.get("songs") if isinstance(d, dict) else None
        if isinstance(songs, list) and songs and isinstance(songs[0], dict):
            al = songs[0].get("album") or songs[0].get("al") or {}
            if isinstance(al, dict):
                return _https_url(al.get("picUrl") or al.get("pic_url") or "")
    except Exception:
        pass
    return ""


def fetch_netease(title: str, artist: str = "", duration: float | None = None,
                  timeout: float = HTTP_TIMEOUT, want_lrc: bool = True,
                  want_cover: bool = True) -> dict | None:
    """网易云一站式取歌词 + 封面 URL（无 cookie，整链预算 ≤ timeout 秒）。

    返回 {"lrc", "synced", "source":"netease", "cover_url", "song_id", "track",
    "artist", "album"}；搜索失败 / 接口异常 / 超时 → None（不抛异常）。
    """
    try:
        deadline = time.monotonic() + max(0.5, float(timeout))
        song = search_netease_song(title, artist, duration=duration,
                                   timeout=timeout, deadline=deadline)
        if not song:
            return None
        sid = int(song["id"])
        out = {"lrc": "", "synced": False, "source": "netease",
               "cover_url": song.get("pic_url") or "", "song_id": sid,
               "track": song.get("name") or "", "artist": "/".join(song.get("artists") or []),
               "album": song.get("album") or ""}
        if want_lrc:
            rem = deadline - time.monotonic()
            if rem >= 0.35:
                lrc, synced = _netease_lyric(sid, min(rem, float(timeout)))
                if lrc:
                    out["lrc"] = lrc
                    out["synced"] = synced
        if want_cover and not out["cover_url"]:
            rem = deadline - time.monotonic()
            if rem >= 0.35:
                out["cover_url"] = _netease_detail_cover(sid, min(rem, float(timeout)))
        if not out["lrc"] and not out["cover_url"]:
            return None
        return out
    except Exception:
        return None


def fetch_netease_cover(title: str, artist: str = "", duration: float | None = None,
                        timeout: float = HTTP_TIMEOUT) -> str:
    """只取专辑封面 URL（歌词来自本地/LRCLIB 时补封面用）；失败返回 ""。"""
    try:
        deadline = time.monotonic() + max(0.5, float(timeout))
        song = search_netease_song(title, artist, duration=duration,
                                   timeout=timeout, deadline=deadline)
        return (song.get("pic_url") or "") if song else ""
    except Exception:
        return ""


def download_cover(url: str, timeout: float = HTTP_TIMEOUT) -> str | None:
    """下载专辑封面到缓存目录（%APPDATA%/VKM03/lyrics_cache/cover_<hash>.<ext>）。

    已缓存直接返回路径；非图片 / 过小 / 超时 / 异常 → None（调用方画占位唱片）。
    """
    try:
        u = _https_url(str(url or "").strip())
        if not u.lower().startswith(("http://", "https://")):
            return None
        h = hashlib.sha1(u.encode("utf-8")).hexdigest()[:20]
        d = cache_dir()
        try:
            for p in d.glob("cover_%s.*" % h):
                if p.is_file() and p.suffix != ".tmp" and p.stat().st_size > 256:
                    return str(p)
        except Exception:
            pass
        hdr = dict(NETEASE_HEADERS)
        hdr["Accept"] = "image/*,*/*;q=0.8"
        raw = _http_get(u, timeout=timeout, headers=hdr, max_bytes=COVER_MAX_BYTES)
        if not raw or len(raw) < 128:
            return None
        from PIL import Image
        try:
            with Image.open(io.BytesIO(raw)) as im:
                im.load()
                fmt = (im.format or "").upper()
                iw, ih = im.size
        except Exception:
            return None
        if iw < 16 or ih < 16:
            return None
        ext = {"JPEG": "jpg", "JPG": "jpg", "PNG": "png", "WEBP": "webp",
               "BMP": "bmp", "GIF": "gif"}.get(fmt, "img")
        p = d / ("cover_%s.%s" % (h, ext))
        tmp = p.with_name(p.name + ".tmp")
        tmp.write_bytes(raw)
        os.replace(tmp, p)
        return str(p)
    except Exception:
        return None


def _pick_lrclib_item(items: list, duration: float | None = None) -> dict | None:
    if not isinstance(items, list) or not items:
        return None
    scored: list[tuple[float, dict]] = []
    for it in items:
        if not isinstance(it, dict):
            continue
        synced = it.get("syncedLyrics")
        plain = it.get("plainLyrics")
        if not (isinstance(synced, str) and synced.strip()) and not (
                isinstance(plain, str) and plain.strip()):
            continue
        score = 2.0 if (isinstance(synced, str) and synced.strip()) else 1.0
        try:
            if duration and duration > 0 and it.get("duration"):
                score += max(0.0, 1.0 - abs(float(it["duration"]) - float(duration)) / 15.0)
        except Exception:
            pass
        scored.append((score, it))
    if not scored:
        return None
    scored.sort(key=lambda x: -x[0])
    it = scored[0][1]
    s = it.get("syncedLyrics")
    if isinstance(s, str) and s.strip():
        return {"lrc": s, "source": "lrclib", "synced": True,
                "track": it.get("trackName"), "artist": it.get("artistName")}
    return {"lrc": it.get("plainLyrics") or "", "source": "lrclib", "synced": False,
            "track": it.get("trackName"), "artist": it.get("artistName")}


def fetch_online_lrc(title: str, artist: str = "", duration: float | None = None,
                     timeout: float = HTTP_TIMEOUT) -> dict | None:
    """LRCLIB 搜索（免费无 key）。失败/超时静默返回 None，绝不抛异常。"""
    if not title or not str(title).strip():
        return None
    queries: list[dict] = []
    if artist:
        queries.append({"track_name": title, "artist_name": artist})
    queries.append({"q": ("%s %s" % (title, artist or "")).strip()})
    for q in queries:
        try:
            url = LRCLIB_SEARCH + "?" + urllib.parse.urlencode(q)
            raw = _http_get(url, timeout=timeout, max_bytes=2 * 1024 * 1024,
                            headers={"User-Agent": USER_AGENT, "Accept": "application/json"})
            data = json.loads(raw.decode("utf-8", "replace"))
            picked = _pick_lrclib_item(data, duration)
            if picked and picked.get("lrc", "").strip():
                return picked
        except Exception:
            continue
    return None


# ───────────────────────────── 媒体信息（SMTC / 窗口标题） ────────────────────

_SMTC_PS = r"""
[Console]::OutputEncoding = New-Object System.Text.UTF8Encoding($false)
$ErrorActionPreference = 'Stop'
try {
  Add-Type -AssemblyName System.Runtime.WindowsRuntime
  $asTaskGeneric = ([System.WindowsRuntimeSystemExtensions].GetMethods() | Where-Object { $_.Name -eq 'AsTask' -and $_.GetParameters().Count -eq 1 -and $_.GetParameters()[0].ParameterType.Name -eq 'IAsyncOperation`1' })[0]
  function Await($WinRtTask, $ResultType) {
    $asTask = $asTaskGeneric.MakeGenericMethod($ResultType)
    $netTask = $asTask.Invoke($null, @($WinRtTask))
    $netTask.Wait(-1) | Out-Null
    $netTask.Result
  }
  [Windows.Media.Control.GlobalSystemMediaTransportControlsSessionManager,Windows.Media.Control,ContentType=WindowsRuntime] | Out-Null
  $mgr = $null
  while ($true) {
    $obj = $null
    try {
      if ($null -eq $mgr) {
        $mgr = Await ([Windows.Media.Control.GlobalSystemMediaTransportControlsSessionManager]::RequestAsync()) ([Windows.Media.Control.GlobalSystemMediaTransportControlsSessionManager])
      }
      $cur = $mgr.GetCurrentSession()
      if ($null -eq $cur) {
        $obj = @{ ok = $true; has = $false }
      } else {
        $props = Await ($cur.TryGetMediaPropertiesAsync()) ([Windows.Media.Control.GlobalSystemMediaTransportControlsSessionMediaProperties])
        $tl = $cur.GetTimelineProperties()
        $pb = $cur.GetPlaybackInfo()
        $obj = @{
          ok = $true; has = $true;
          app = [string]$cur.SourceAppUserModelId;
          title = [string]$props.Title;
          artist = [string]$props.Artist;
          album = [string]$props.AlbumTitle;
          status = [string]$pb.PlaybackStatus;
          pos = [double]$tl.Position.TotalSeconds;
          start = [double]$tl.StartTime.TotalSeconds;
          end = [double]$tl.EndTime.TotalSeconds;
          updated = [double]$tl.LastUpdatedTime.ToUnixTimeMilliseconds()
        }
      }
    } catch {
      $obj = @{ ok = $false; err = [string]$_.Exception.Message }
      $mgr = $null
    }
    Write-Output ($obj | ConvertTo-Json -Compress)
    [Console]::Out.Flush()
    Start-Sleep -Milliseconds __POLL_MS__
  }
} catch {
  $obj = @{ ok = $false; err = [string]$_.Exception.Message }
  Write-Output ($obj | ConvertTo-Json -Compress)
  [Console]::Out.Flush()
}
"""

_CREATE_NO_WINDOW = 0x08000000 if sys.platform == "win32" else 0


def _hidden_startupinfo():
    if sys.platform != "win32":
        return None
    try:
        si = subprocess.STARTUPINFO()
        si.dwFlags |= subprocess.STARTF_USESHOWWINDOW
        si.wShowWindow = 0  # SW_HIDE
        return si
    except Exception:
        return None


def _normalize_smtc(raw: dict, now_ms: float | None = None) -> dict | None:
    """把 PowerShell 输出的 JSON 转为统一媒体 dict；无媒体返回 None。"""
    if not isinstance(raw, dict) or not raw.get("ok") or not raw.get("has"):
        return None
    title = str(raw.get("title") or "").strip()
    if not title:
        return None
    artist = str(raw.get("artist") or "").strip()
    status = str(raw.get("status") or "")
    playing = status.lower() in ("playing", "4")
    try:
        start = float(raw.get("start") or 0.0)
        end = float(raw.get("end") or 0.0)
        pos = float(raw.get("pos") or 0.0)
        updated = float(raw.get("updated") or 0.0)
    except (TypeError, ValueError):
        start, end, pos, updated = 0.0, 0.0, 0.0, 0.0
    # lastUpdatedTime 外推：播放中实际进度 = Position + (now - LastUpdatedTime)
    if playing and updated > 0 and now_ms is not None:
        pos += max(0.0, min(5.0, (float(now_ms) - updated) / 1000.0))
    duration = max(0.0, end - start)
    if duration > 0:
        pos = max(0.0, min(duration, pos - start if pos >= start else pos))
    else:
        pos = max(0.0, pos)
    return {
        "title": title, "artist": artist,
        "album": str(raw.get("album") or "").strip(),
        "app": str(raw.get("app") or "").strip(),
        "playing": bool(playing),
        "pos": float(pos),
        "duration": float(duration),
        "source": "smtc",
        "status": status,
    }


class SmtcWorker:
    """常驻 PowerShell WinRT 桥：后台读 SMTC，每 0.5s 输出一行 JSON（零 Python 依赖）。"""

    def __init__(self):
        self._lock = threading.Lock()
        self._proc = None
        self._thread = None
        self._stop = threading.Event()
        self._raw: dict | None = None
        self._raw_mono: float = 0.0
        self._err: str | None = None
        self._script_path: str | None = None
        self._restart_at = 0.0

    def start(self) -> "SmtcWorker":
        if sys.platform != "win32":
            self._err = "SMTC 仅支持 Windows"
            return self
        self._stop.clear()
        self._thread = threading.Thread(target=self._run, name="vkm03-smtc",
                                        daemon=True)
        self._thread.start()
        return self

    def stop(self, timeout: float = 1.5) -> None:
        self._stop.set()
        self._kill_proc()
        th = self._thread
        if th is not None and th.is_alive():
            try:
                th.join(timeout)
            except Exception:
                pass
        self._thread = None
        try:
            if self._script_path and os.path.exists(self._script_path):
                os.remove(self._script_path)
        except Exception:
            pass
        self._script_path = None

    def _kill_proc(self):
        p = self._proc
        self._proc = None
        if p is not None:
            try:
                p.terminate()
            except Exception:
                pass
            try:
                p.wait(timeout=1.0)
            except Exception:
                try:
                    p.kill()
                except Exception:
                    pass

    def _spawn(self):
        script = _SMTC_PS.replace("__POLL_MS__", str(int(SMTC_POLL_MS)))
        fd, path = tempfile.mkstemp(prefix="vkm03_smtc_", suffix=".ps1")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                f.write(script)
        except Exception:
            try:
                os.close(fd)
            except Exception:
                pass
            raise
        self._script_path = path
        exe = os.path.join(os.environ.get("SystemRoot", r"C:\Windows"),
                           "System32", "WindowsPowerShell", "v1.0", "powershell.exe")
        cmd = [exe, "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass",
               "-File", path]
        proc = subprocess.Popen(
            cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            stdin=subprocess.DEVNULL, creationflags=_CREATE_NO_WINDOW,
            startupinfo=_hidden_startupinfo(), bufsize=0)
        self._proc = proc
        return proc

    def _run(self):
        while not self._stop.is_set():
            try:
                proc = self._spawn()
            except Exception as exc:
                self._err = "%s: %s" % (type(exc).__name__, exc)
                self._stop.wait(3.0)
                continue
            try:
                while not self._stop.is_set():
                    line = proc.stdout.readline()
                    if not line:
                        break
                    try:
                        obj = json.loads(line.decode("utf-8", "replace").strip())
                    except Exception:
                        continue
                    with self._lock:
                        self._raw = obj
                        self._raw_mono = time.monotonic()
                        if isinstance(obj, dict) and not obj.get("ok"):
                            self._err = str(obj.get("err") or "SMTC error")
                        elif isinstance(obj, dict) and obj.get("ok"):
                            self._err = None
            except Exception as exc:
                self._err = "%s: %s" % (type(exc).__name__, exc)
            finally:
                self._kill_proc()
            if not self._stop.is_set():
                self._stop.wait(2.0)

    def poll(self) -> dict | None:
        """读取最新 SMTC 媒体（带外推进度）；无数据/过期/出错返回 None。"""
        with self._lock:
            raw = dict(self._raw) if isinstance(self._raw, dict) else None
            age = time.monotonic() - self._raw_mono if raw is not None else 1e9
        if raw is None or age > SMTC_STALE:
            return None
        return _normalize_smtc(raw, now_ms=time.time() * 1000.0)

    def last_error(self) -> str | None:
        with self._lock:
            return self._err


# ── 窗口标题降级（SMTC 不可用/无会话时）──────────────────────────────────────

_PLAYER_EXES = {
    "spotify.exe": "Spotify",
    "cloudmusic.exe": "网易云音乐",
    "qqmusic.exe": "QQ音乐",
    "kugou.exe": "酷狗音乐",
    "kwmusic.exe": "酷我音乐",
    "applemusic.exe": "Apple Music",
    "music.ui.exe": "Apple Music",
    "foobar2000.exe": "foobar2000",
    "lx-music-desktop.exe": "洛雪音乐",
    "musicplayer2.exe": "MusicPlayer2",
    "qianqianmusic.exe": "千千音乐",
}

_TITLE_SUFFIXES = (
    " - 网易云音乐", " - QQ音乐", " - 酷狗音乐", " - 酷我音乐", " - Spotify",
    " - Apple Music", " - foobar2000", " - 洛雪音乐", " - MusicPlayer2",
    "- 网易云音乐", "- QQ音乐", " - NetEase Cloud Music",
)


def parse_media_title(raw_title: str) -> tuple[str, str] | None:
    """从播放器窗口标题解析 (title, artist)；解析不出返回 None。"""
    s = str(raw_title or "").strip()
    if not s:
        return None
    for suf in _TITLE_SUFFIXES:
        if s.lower().endswith(suf.lower()):
            s = s[: -len(suf)].strip()
    if not s:
        return None
    for sep in (" - ", " – ", " — ", " • ", " | "):
        if sep in s:
            parts = [p.strip() for p in s.split(sep) if p.strip()]
            if len(parts) >= 2:
                return parts[0], parts[1]
    return s, ""


def _window_title_media() -> dict | None:
    """ctypes 枚举可见窗口 → 匹配常见播放器进程 → 解析标题（失败安全返回 None）。"""
    if sys.platform != "win32":
        return None
    try:
        from ctypes import wintypes
        user32 = ctypes.windll.user32
        kernel32 = ctypes.windll.kernel32
        # 先声明签名，避免 64 位句柄被截断
        EnumWindowsProc = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND,
                                             wintypes.LPARAM)
        user32.EnumWindows.argtypes = [EnumWindowsProc, wintypes.LPARAM]
        user32.EnumWindows.restype = wintypes.BOOL
        user32.IsWindowVisible.argtypes = [wintypes.HWND]
        user32.IsWindowVisible.restype = wintypes.BOOL
        user32.GetWindowTextLengthW.argtypes = [wintypes.HWND]
        user32.GetWindowTextLengthW.restype = ctypes.c_int
        user32.GetWindowTextW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
        user32.GetWindowTextW.restype = ctypes.c_int
        user32.GetWindowThreadProcessId.argtypes = [wintypes.HWND,
                                                    ctypes.POINTER(wintypes.DWORD)]
        user32.GetWindowThreadProcessId.restype = wintypes.DWORD
        kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        kernel32.OpenProcess.restype = wintypes.HANDLE
        kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
        kernel32.CloseHandle.restype = wintypes.BOOL
        kernel32.QueryFullProcessImageNameW.argtypes = [
            wintypes.HANDLE, wintypes.DWORD, wintypes.LPWSTR,
            ctypes.POINTER(wintypes.DWORD)]
        kernel32.QueryFullProcessImageNameW.restype = wintypes.BOOL

        found: list[tuple[str, str]] = []

        def _cb(hwnd, _lparam):
            try:
                if not user32.IsWindowVisible(hwnd):
                    return True
                n = user32.GetWindowTextLengthW(hwnd)
                if n <= 0 or n > 400:
                    return True
                buf = ctypes.create_unicode_buffer(n + 2)
                user32.GetWindowTextW(hwnd, buf, n + 2)
                title = buf.value.strip()
                if not title:
                    return True
                pid = wintypes.DWORD(0)
                user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
                if not pid.value:
                    return True
                h = kernel32.OpenProcess(0x1000, False, pid.value)  # LIMITED_INFORMATION
                if not h:
                    return True
                try:
                    cbuf = ctypes.create_unicode_buffer(520)
                    size = wintypes.DWORD(520)
                    if kernel32.QueryFullProcessImageNameW(h, 0, cbuf, ctypes.byref(size)):
                        exe = os.path.basename(cbuf.value).lower()
                        if exe in _PLAYER_EXES:
                            found.append((_PLAYER_EXES[exe], title))
                finally:
                    kernel32.CloseHandle(h)
            except Exception:
                pass
            return True

        user32.EnumWindows(EnumWindowsProc(_cb), 0)
        for app, title in found:
            parsed = parse_media_title(title)
            if parsed and parsed[0]:
                t, a = parsed
                return {"title": t, "artist": a, "album": "", "app": app,
                        "playing": True, "pos": None, "duration": 0.0,
                        "source": "window", "status": "window"}
    except Exception:
        return None
    return None


# ───────────────────────────── 状态构建 / 监视线程 ───────────────────────────

_LRC_MEM_CACHE: dict[str, dict] = {}
_LRC_LOCK = threading.Lock()


def _looks_like_garbage_title(title: str, artist: str) -> bool:
    """明显不是歌曲的标题（浏览器视频等）仍会尝试匹配本地/在线，不作硬过滤。"""
    return False


def _cover_enabled(cfg: dict | None) -> bool:
    """配置 lyrics_cover（"on"/"off"，兼容 bool/1/0）→ 是否启用唱片封面。"""
    v = (cfg if isinstance(cfg, dict) else {}).get("lyrics_cover", "on")
    if isinstance(v, bool):
        return v
    return str(v).strip().lower() not in ("off", "0", "false", "no", "none", "disabled")


def _source_pref(cfg: dict | None) -> str:
    """配置 lyrics_source（netease 默认 / lrclib / local），脏值回退 netease。"""
    v = (cfg if isinstance(cfg, dict) else {}).get("lyrics_source")
    s = str(v).strip().lower() if v is not None else ""
    return s if s in LYRICS_SOURCES else DEFAULT_LYRICS_SOURCE


def load_lyrics_for(title: str, artist: str = "", cfg: dict | None = None,
                    duration: float | None = None, online_timeout: float = HTTP_TIMEOUT,
                    lrc_dirs: list | None = None) -> dict:
    """按标题/艺术家取歌词 + 封面（R10 优先级）。

    优先级：内存/磁盘缓存（同曲秒开）→ 网易云在线（lyrics_source=netease，默认）
    → 本地同名 .lrc → LRCLIB（在线）→ 无歌词。
    `lyrics_online=False` 关闭全部在线源（网易云 + LRCLIB，仅本地/缓存不使用）；
    `lyrics_source` 可细分：netease（默认）/ lrclib（本地→LRCLIB，封面仍可取自网易云）
    / local（仅本地，绝不联网）。

    返回 {"lines", "synced", "source": "netease"|"lrclib"|"local"|"cache"|"none",
          "origin": 实际来源, "cover": 封面缓存路径或 "", "cover_url", "song_id"}。
    """
    c = cfg if isinstance(cfg, dict) else {}
    online = bool(c.get("lyrics_online", True))
    pref = _source_pref(c)
    want_cover = _cover_enabled(c)
    if not online:
        pref = "local"          # 总开关关闭：等同仅本地（不触网、不读在线缓存）
    mkey = "%s|%s|%s" % (track_key(title, artist), pref, "c" if want_cover else "n")
    with _LRC_LOCK:
        hit = _LRC_MEM_CACHE.get(mkey)
    if hit is not None:
        out = {"lines": [dict(x) for x in hit["lines"]], "synced": hit["synced"],
               "source": hit["source"], "origin": hit.get("origin", hit["source"]),
               "cover": hit.get("cover", ""), "cover_url": hit.get("cover_url", ""),
               "song_id": hit.get("song_id", 0)}
        return out

    lrc_text: str | None = None
    origin = "none"
    source_label: str | None = None
    cover_path = ""
    cover_url = ""
    song_id = 0

    # 0) 磁盘缓存（仅在线允许时；同曲二次秒开；旧 R8 条目缺封面字段也兼容）
    cached = cache_get(title, artist) if online else None
    if cached is not None and pref in ("netease", "lrclib"):
        cs = str(cached.get("source") or "")
        ok_src = ((cs == "lrclib" and pref in ("netease", "lrclib"))
                  or (cs == "netease" and pref == "netease"))
        if ok_src:
            lrc_text = cached.get("lrc")
            origin = cs or "lrclib"
            source_label = "cache"
            cover_url = str(cached.get("cover_url") or "")
            try:
                song_id = int(cached.get("song_id") or 0)
            except (TypeError, ValueError):
                song_id = 0
            cp = str(cached.get("cover") or "")
            if want_cover and cp and os.path.isfile(cp):
                cover_path = cp

    if lrc_text is None:
        ne_tried = False
        # 1) 网易云在线（默认最高优先级；整链超时预算 ≤ online_timeout）
        if pref == "netease" and online:
            ne_tried = True
            ne = fetch_netease(title, artist, duration=duration, timeout=online_timeout,
                               want_lrc=True, want_cover=want_cover)
            if isinstance(ne, dict):
                cover_url = str(ne.get("cover_url") or "")
                try:
                    song_id = int(ne.get("song_id") or 0)
                except (TypeError, ValueError):
                    song_id = 0
                if want_cover and cover_url:
                    cp = download_cover(cover_url, timeout=online_timeout)
                    if cp:
                        cover_path = cp
                if ne.get("lrc"):
                    lrc_text = str(ne["lrc"])
                    origin = "netease"
        # 2) 本地同名 .lrc
        if lrc_text is None:
            local = find_local_lrc(title, artist, dirs=lrc_dirs)
            if local is not None:
                try:
                    lrc_text = Path(local).read_text(encoding="utf-8-sig", errors="replace")
                    origin = "local"
                except Exception:
                    lrc_text = None
        # 3) LRCLIB（在线）
        if lrc_text is None and online and pref in ("netease", "lrclib"):
            fetched = fetch_online_lrc(title, artist, duration=duration,
                                       timeout=online_timeout)
            if isinstance(fetched, dict) and fetched.get("lrc"):
                lrc_text = str(fetched["lrc"])
                origin = "lrclib"
        # 3b) 封面补充：歌词来自本地/LRCLIB 且网易云还没查过 → 在线补取封面
        if (want_cover and lrc_text and not cover_path and not cover_url
                and online and not ne_tried and pref in ("netease", "lrclib")):
            try:
                cu = fetch_netease_cover(title, artist, duration=duration,
                                         timeout=online_timeout)
                if cu:
                    cover_url = cu
                    cp = download_cover(cu, timeout=online_timeout)
                    if cp:
                        cover_path = cp
            except Exception:
                pass
        if lrc_text:
            cache_put(title, artist, lrc_text, origin, cover_url=cover_url,
                      cover=cover_path, song_id=song_id)

    lines: list[dict] = []
    synced = False
    if lrc_text:
        lines, synced = parse_lrc(lrc_text)
    res = {
        "lines": lines, "synced": synced,
        "source": (source_label or origin) if lines else "none",
        "origin": origin if lines else "none",
        "cover": cover_path if want_cover else "",
        "cover_url": cover_url if want_cover else "",
        "song_id": song_id,
    }
    with _LRC_LOCK:
        if len(_LRC_MEM_CACHE) > 64:
            _LRC_MEM_CACHE.clear()
        _LRC_MEM_CACHE[mkey] = {"lines": [dict(x) for x in lines],
                                "synced": synced, "source": res["source"],
                                "origin": res["origin"], "cover": res["cover"],
                                "cover_url": res["cover_url"], "song_id": res["song_id"]}
    return res


def clear_lyrics_cache() -> None:
    """清空内存/磁盘歌词缓存与本地索引（测试用）。"""
    with _LRC_LOCK:
        _LRC_MEM_CACHE.clear()
    reset_local_index()


def normalize_media(media) -> dict | None:
    """把任意（mock/SMTC/窗口）媒体 dict 规范化成统一结构；无效返回 None。"""
    if not isinstance(media, dict):
        return None
    title = str(media.get("title") or "").strip()
    if not title:
        return None
    artist = str(media.get("artist") or "").strip()
    if "playing" in media:
        playing = bool(media.get("playing"))
    else:
        playing = str(media.get("status") or "Playing").lower() in ("playing", "4")
    pos = media.get("pos")
    try:
        pos = float(pos) if pos is not None else None
    except (TypeError, ValueError):
        pos = None
    try:
        duration = float(media.get("duration") or 0.0)
    except (TypeError, ValueError):
        duration = 0.0
    return {"title": title, "artist": artist,
            "album": str(media.get("album") or "").strip(),
            "app": str(media.get("app") or "").strip(),
            "playing": playing, "pos": pos, "duration": duration,
            "source": str(media.get("source") or "smtc"),
            "status": str(media.get("status") or ""),
            "song_id": str(media.get("song_id") or "")}


def make_state(status: str, **kw) -> dict:
    st = {"status": status, "track": {"title": "", "artist": "", "album": "", "app": ""},
          "lines": [], "synced": False, "pos": 0.0, "duration": 0.0,
          "playing": False, "source": "none", "online": False, "detail": "",
          # R10：网易云封面 / 来源细分
          "origin": "none", "cover": "", "cover_url": "", "song_id": 0}
    st.update(kw)
    return st


def build_state_from_media(media, cfg: dict | None = None, pos_override: float | None = None,
                           online_timeout: float = HTTP_TIMEOUT,
                           lrc_dirs: list | None = None) -> dict:
    """由一条媒体信息构建歌词渲染状态（同步；供预览/测试/后台线程使用）。"""
    m = normalize_media(media)
    if m is None:
        return make_state("no_media")
    c = cfg if isinstance(cfg, dict) else {}
    res = load_lyrics_for(m["title"], m["artist"], cfg=c, duration=m["duration"] or None,
                          online_timeout=online_timeout, lrc_dirs=lrc_dirs)
    track = {"title": m["title"], "artist": m["artist"], "album": m["album"],
             "app": m["app"]}
    pos = m["pos"] if m["pos"] is not None else 0.0
    if pos_override is not None:
        try:
            pos = float(pos_override)
        except (TypeError, ValueError):
            pass
    extra = {"origin": res.get("origin", "none"), "cover": res.get("cover", "") or "",
             "cover_url": res.get("cover_url", "") or "",
             "song_id": res.get("song_id", 0) or 0,
             "lyrics_source": _source_pref(c)}
    if res["lines"]:
        st = make_state("ok", track=track, lines=res["lines"], synced=res["synced"],
                        pos=max(0.0, float(pos)), duration=max(0.0, m["duration"]),
                        playing=m["playing"], source=res["source"],
                        online=bool(c.get("lyrics_online", True)), **extra)
    else:
        st = make_state("no_lyrics", track=track, pos=max(0.0, float(pos)),
                        duration=max(0.0, m["duration"]), playing=m["playing"],
                        source="none", online=bool(c.get("lyrics_online", True)),
                        detail="online_disabled" if not bool(c.get("lyrics_online", True)) else "",
                        **extra)
    st["media_source"] = m["source"]
    return st


# ── R19 网易云 elog 媒体源（优先级 ①：只读 cloudmusic.elog，绝不控制播放器）──────

def _netease_media_from_probe(probe, ended: bool = False) -> dict | None:
    """elog 进度 dict → 统一媒体 dict；不可用 / 已播完 / 无标题返回 None。

    暂停（playing=False 但曲目未播完）仍返回媒体（source="netease"、status="paused"），
    由上层冻结歌词进度；ended=True 或 title 为空则不占用优先级（回退 SMTC/窗口）。
    """
    if not isinstance(probe, dict) or ended:
        return None
    if not probe.get("available") or bool(probe.get("ended")):
        return None
    title = str(probe.get("title") or "").strip()
    if not title:
        return None
    playing = bool(probe.get("playing"))
    try:
        pos = float(probe.get("pos_ms") or 0.0) / 1000.0
    except (TypeError, ValueError):
        pos = 0.0
    try:
        dur = float(probe.get("dur_ms") or 0.0) / 1000.0
    except (TypeError, ValueError):
        dur = 0.0
    return {"title": title,
            "artist": str(probe.get("artist") or "").strip(),
            "album": "", "app": "网易云音乐",
            "playing": playing, "pos": max(0.0, pos),
            "duration": max(0.0, dur), "source": "netease",
            "status": "playing" if playing else "paused",
            "song_id": str(probe.get("song_id") or "")}


def _netease_probe_to_media(probe) -> dict | None:
    """一次性探测结果（probe_position 无 ended 字段）→ 统一媒体 dict。

    播完停住：playing=False 且 pos 已到曲尾（≥ dur-50ms）；暂停在曲中 pos<dur 仍命中。
    """
    if not isinstance(probe, dict):
        return None
    playing = bool(probe.get("playing"))
    try:
        pos_ms = float(probe.get("pos_ms") or 0.0)
        dur_ms = float(probe.get("dur_ms") or 0.0)
    except (TypeError, ValueError):
        pos_ms, dur_ms = 0.0, 0.0
    ended = (not playing) and dur_ms > 0 and pos_ms >= dur_ms - 50.0
    return _netease_media_from_probe(probe, ended=ended)


def probe_netease_once() -> dict | None:
    """一次性轻量探测网易云（仅当 cloudmusic.exe 在跑；≤10ms 级；失败安全）。"""
    try:
        if not seek_mod.cloudmusic_running():
            return None
        return _netease_probe_to_media(seek_mod.probe_position())
    except Exception:
        return None


class LyricsMonitor:
    """后台歌词线程：低频轮询媒体 + 匹配歌词 + 推算进度；snapshot() 零阻塞。

    R19：媒体源优先级 ① 网易云(elog 持久 ElogProgress 增量读取) → ② SMTC(按需启动)
    → ③ 窗口标题降级；媒体真实 pos 直接驱动进度（暂停冻结、推流/切歌进度同步）。
    """

    def __init__(self, cfg: dict | None = None, media_fn=None,
                 lrc_dirs: list | None = None,
                 online_timeout: float = HTTP_TIMEOUT):
        self.cfg = dict(cfg) if isinstance(cfg, dict) else {}
        self._media_fn = media_fn
        self._lrc_dirs = lrc_dirs
        self._online_timeout = online_timeout
        self._lock = threading.Lock()
        self._state: dict | None = None
        self._error: str | None = None
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._bridge: SmtcWorker | None = None
        self._elog = None            # R19 持久 ElogProgress（首次 preload，之后增量 poll）
        self._cur_key: str | None = None
        self._self_t0: float | None = None
        self._self_pos: float = 0.0

    def start(self) -> "LyricsMonitor":
        if self._thread is not None and self._thread.is_alive():
            return self
        self._stop.clear()
        # R19：SMTC 桥按需启动（网易云 elog 命中时不拉起 PowerShell 子进程，省 CPU）
        self._thread = threading.Thread(target=self._run, name="vkm03-lyrics",
                                        daemon=True)
        self._thread.start()
        return self

    def update_cfg(self, cfg: dict) -> None:
        """R24：热切换时更新歌词配置（字体/字号/在线开关等），不重建轮询线程。"""
        if isinstance(cfg, dict):
            self.cfg = dict(cfg)

    def stop(self, timeout: float = 2.0) -> None:
        self._stop.set()
        if self._bridge is not None:
            try:
                self._bridge.stop()
            except Exception:
                pass
            self._bridge = None
        self._elog = None
        th = self._thread
        if th is not None and th.is_alive():
            try:
                th.join(timeout)
            except Exception:
                pass
        self._thread = None

    def snapshot(self) -> dict | None:
        """返回最新歌词状态副本（进度按当前时刻外推）；未就绪返回 None。"""
        with self._lock:
            st = self._state
            if st is None:
                return None
            out = dict(st)
            out["track"] = dict(st.get("track") or {})
            out["lines"] = list(st.get("lines") or [])
            ts = st.get("_pos_ts")
        if out.get("status") == "ok" and out.get("playing") and ts:
            try:
                elapsed = max(0.0, min(2.0, time.time() - float(ts)))
                dur = float(out.get("duration") or 0.0)
                p = float(out.get("pos", 0.0)) + elapsed
                out["pos"] = min(dur, p) if dur > 0 else p
            except Exception:
                pass
        out.pop("_pos_ts", None)
        return out

    def last_error(self) -> str | None:
        with self._lock:
            return self._error

    def _read_netease_elog(self) -> dict | None:
        """持久 ElogProgress 读取网易云当前曲目/进度（只读；失败安全；每轮 0.1ms 级）。"""
        try:
            if not seek_mod.cloudmusic_running():
                self._elog = None
                return None
            elog = self._elog
            if elog is None:
                elog = seek_mod.ElogProgress()
                if not elog.preload():
                    return None          # 日志缺失：不保留实例，下轮重新 preload 重试
                self._elog = elog
            else:
                try:
                    elog.poll()
                except Exception:
                    self._elog = None
                    return None
                if getattr(elog, "reason", "") in ("log-missing", "log-read-failed"):
                    self._elog = None
                    return None
            return _netease_media_from_probe(
                elog.probe(), ended=bool(getattr(elog, "ended", False)))
        except Exception:
            self._elog = None
            return None

    def _read_media(self) -> dict | None:
        if self._media_fn is not None:
            try:
                return normalize_media(self._media_fn())
            except Exception as exc:
                with self._lock:
                    self._error = "%s: %s" % (type(exc).__name__, exc)
                return None
        # ① 网易云（elog 实时进度；暂停仍优先；播完/无曲目回退 ②/③）
        m = self._read_netease_elog()
        if m is not None:
            return normalize_media(m)
        # ② SMTC（按需启动 PowerShell 桥；网易云命中时不拉起）
        if sys.platform == "win32":
            if self._bridge is None:
                try:
                    self._bridge = SmtcWorker().start()
                except Exception:
                    self._bridge = None
            if self._bridge is not None:
                m = self._bridge.poll()
                if m is not None:
                    return m
        # ③ 窗口标题降级
        return _window_title_media()

    @staticmethod
    def _display_pos_at(st: dict, at: float) -> float:
        """R29：某状态在时刻 at 的已显示进度（播放中按 _pos_ts 外推 ≤2s）。"""
        try:
            pos = max(0.0, float(st.get("pos") or 0.0))
        except (TypeError, ValueError):
            pos = 0.0
        try:
            dur = float(st.get("duration") or 0.0)
        except (TypeError, ValueError):
            dur = 0.0
        if bool(st.get("playing")):
            try:
                ts = float(st.get("_pos_ts") or 0.0)
                if ts > 0.0:
                    pos += max(0.0, min(2.0, float(at) - ts))
            except (TypeError, ValueError):
                pass
            if dur > 0.0:
                pos = min(dur, pos)
        return pos

    def poll_once(self, now: float | None = None) -> dict | None:
        """执行一次轮询并更新内部状态，返回状态副本（测试可直接调用）。"""
        t_poll_wall = time.time()
        now = t_poll_wall if now is None else float(now)
        media = self._read_media()
        t_sample_wall = time.time()
        # R29：_pos_ts 取实际采样到 pos 的时刻（_read_media 返回时），而不是 poll 开始时刻；
        # 若传入 now（测试/旧调用），则按 now 基准加上真实读取耗时，保持确定性同时不提前外推。
        sample_ts = (t_sample_wall if now is None
                     else float(now) + max(0.0, t_sample_wall - t_poll_wall))
        if media is None:
            self._cur_key = None
            self._self_t0 = None
            st = make_state("no_media",
                            detail=(self._bridge.last_error() if self._bridge else "") or "")
            with self._lock:
                self._state = st
                self._error = st["detail"] or self._error
            return self.snapshot()
        key = track_key(media["title"], media["artist"])
        prev = None
        prev_key = self._cur_key
        if key == prev_key:
            with self._lock:
                if isinstance(self._state, dict):
                    prev = dict(self._state)
        if key != self._cur_key:
            self._cur_key = key
            self._self_t0 = sample_ts
            self._self_pos = 0.0
            # 新曲目：先发布「加载中」状态，避免在线匹配期间界面停留在上一首/提示
            track = {"title": media["title"], "artist": media["artist"],
                     "album": media.get("album", ""), "app": media.get("app", "")}
            with self._lock:
                self._state = make_state("loading", track=track,
                                         playing=media["playing"],
                                         duration=media.get("duration") or 0.0,
                                         online=bool(self.cfg.get("lyrics_online", True)))
        pos = media.get("pos")
        if pos is None:
            # 无进度信息（仅窗口标题降级）：按 LRC 时间轴自行走带；已知暂停则冻结不自走
            if self._self_t0 is None:
                self._self_t0 = sample_ts
            if media.get("playing"):
                self._self_pos = max(0.0, sample_ts - self._self_t0)
                pos = self._self_pos
            else:
                pos = max(0.0, self._self_pos)
        else:
            # R19：使用媒体真实进度（网易云 elog / SMTC），不从 0 自走带
            try:
                pos = max(0.0, float(pos))
            except (TypeError, ValueError):
                pos = 0.0
            # R29：同一曲目暂停/恢复进度连续，避免暂停到达时回跳（触发歌词切行乱跳）
            if prev is not None and prev.get("status") == "ok":
                try:
                    prev_disp = self._display_pos_at(prev, sample_ts)
                    tol = max(float(POLL_INTERVAL), 0.75)
                    now_playing = bool(media.get("playing"))
                    prev_playing = bool(prev.get("playing"))
                    if not now_playing:
                        # 暂停中（含刚暂停/持续暂停）：elog 暂停点比已显示进度略小
                        # （≤1 轮询周期容差）时取较大值锚定，绝不回退
                        diff = prev_disp - pos
                        if 0.0 < diff <= tol:
                            pos = max(pos, prev_disp)
                    elif not prev_playing:
                        # 暂停 → 恢复：从冻结位置连续前进，不前跳
                        if abs(pos - prev_disp) <= tol:
                            pos = prev_disp
                    try:
                        dur = float(media.get("duration") or prev.get("duration") or 0.0)
                    except (TypeError, ValueError):
                        dur = 0.0
                    if dur > 0.0:
                        pos = min(dur, max(0.0, pos))
                    else:
                        pos = max(0.0, pos)
                except Exception:
                    pass
            self._self_t0 = sample_ts - pos
            self._self_pos = pos
        st = build_state_from_media(media, self.cfg, pos_override=pos,
                                    online_timeout=self._online_timeout,
                                    lrc_dirs=self._lrc_dirs)
        st["_pos_ts"] = sample_ts
        with self._lock:
            self._state = st
            self._error = None
        return self.snapshot()

    def _run(self):
        while not self._stop.is_set():
            try:
                self.poll_once()
            except Exception as exc:
                with self._lock:
                    self._error = "%s: %s" % (type(exc).__name__, exc)
            self._stop.wait(POLL_INTERVAL)


def probe_lyrics(cfg: dict | None = None, online_timeout: float = 3.0,
                 lrc_dirs: list | None = None, media=None) -> dict:
    """同步探测一次当前媒体并返回歌词状态（预览 / --render / exe 自检用）。

    media 可显式传入（mock 测试）；否则按 R19 统一优先级探测：
    ① 网易云 elog 快路径 → ② SMTC → ③ 窗口标题降级（与 LyricsMonitor 一致）。
    全过程失败安全，绝不抛异常。
    """
    try:
        m = normalize_media(media) if media is not None else None
        if media is None:
            m = _probe_media_once()
        if m is None:
            return make_state("no_media", detail="smtc_unavailable_or_idle")
        return build_state_from_media(m, cfg, online_timeout=online_timeout,
                                      lrc_dirs=lrc_dirs)
    except Exception as exc:
        return make_state("no_media", detail="%s: %s" % (type(exc).__name__, exc))


def _probe_media_once() -> dict | None:
    """同步读一次媒体（R19 优先级：① 网易云 elog 快路径 → ② SMTC → ③ 窗口标题）。

    网易云运行且 elog 有当前曲目 → 立即返回（≤50ms，不启动/不等待 SMTC PowerShell 桥）；
    未命中才启动 SMTC 桥等首行（最多 ~4.5s），失败/无会话降级窗口标题。
    """
    m = probe_netease_once()
    if m is not None:
        return normalize_media(m)
    if sys.platform == "win32":
        worker = SmtcWorker().start()
        try:
            deadline = time.time() + 4.5
            while time.time() < deadline:
                m = worker.poll()
                if m is not None:
                    return m
                if worker._raw is not None:
                    break  # 已收到（无媒体的）SMTC 响应
                time.sleep(0.08)
        finally:
            try:
                worker.stop()
            except Exception:
                pass
    return _window_title_media()
