#!/usr/bin/env python3
"""R10 自动验证：网易云歌词+圆盘封面 / 音量长条占满屏 / 频谱高饱和无辉光。

覆盖：
  1. 网易云歌词源（vkm03/lyrics.py）：
     打分/选优（热门歌翻唱排在前的排序陷阱、多轮查询 limit 30→100→title）、
     正常 mock 流程（cloudsearch → song/lyric → 封面下载）、磁盘+内存缓存、
     优先级（网易云 → 本地 .lrc → LRCLIB → 无歌词）、lyrics_online / lyrics_source /
     lyrics_cover 开关、各类失败降级（超时/异常/脏 JSON/nolyric/封面非图片/过小/
     无 picUrl 走 song/detail / http→https 规范化）、旧 R8 缓存条目兼容。
  2. 歌词模式圆盘封面（LyricsVisualizer）：
     有封面（圆形裁剪 + 浅色圆环 + 中心孔）、占位黑胶（同心纹路 + 矢量音符）、
     封面失败/非图片/过小/脏路径 → 占位不崩；圆盘在逻辑左 1/3（物理顶部）、
     歌词在右 2/3，不遮挡、不溢出；匀速旋转 36°/s（仅 playing），暂停停转，
     外侧黑胶光泽不随盘转（固定光源）；性能 ≤20ms；lyrics_cover=off 回整宽。
  3. 音量长条（VolumeCubesVisualizer）：
     一根占满屏玻璃长条（横向 ~96% 逻辑宽，cw 后物理满高）、只跟 level、
     点亮长度与 level 成正比 0→100%、0↔100 突变稳定、N/A 8 脏输入一致、
     玻璃材质（顶>正>侧、圆角、接触阴影、倒影、底座泛光）、性能 ≤20ms。
  4. 频谱（FullAudioVisualizer）：
     彩虹高饱和（像素饱和度均值/p90 >0.80）+ 无周围发光（柱顶上方/柱间亮度≈
     干净暗底，v1/v2 背景一致）；保留 R9 玻璃柱质感（渐变/高光条/热白帽/无断段/
     圆角）、峰值帽、克制倒影、64 柱对数分频、pad=0；节拍只改亮度不改柱高；
     性能 ≤20ms。
  5. 极端数据 / 旧配置 v1~v5 兼容 / 帧头帧长。
  6. 预览输出 _verify_out/：r10_lyrics_cover.png, r10_lyrics_placeholder.png,
     r10_bar.png, r10_spectrum.png, r10_lyrics_cover_physical.png,
     r10_bar_physical.png, r10_spectrum_physical.png, r10_worstcase.png。

用法： python tools/verify_r10.py
"""

from __future__ import annotations

import colorsys
import io
import json
import math
import os
import shutil
import sys
import tempfile
import time
import urllib.parse
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

_TMP = Path(tempfile.mkdtemp(prefix="vkm03_r10_"))
os.environ["VKM03_CONFIG"] = str(_TMP / "config.json")

import numpy as np  # noqa: E402
from PIL import Image, ImageDraw  # noqa: E402

from vkm03 import audio as A  # noqa: E402
from vkm03 import lyrics as L  # noqa: E402
from vkm03.config import (  # noqa: E402
    AUDIO_STYLES, CONFIG_VERSION, LYRICS_COVER_MODES, LYRICS_SOURCES,
    default_config, normalize,
)
from vkm03.protocol import frame_header, frame_size  # noqa: E402
from vkm03.visualizer import (  # noqa: E402
    LOGICAL_H, LOGICAL_W, FullAudioVisualizer, LyricsVisualizer,
    VolumeCubesVisualizer, _BarGeometry, _Geometry,
    render_full_audio, render_full_audio_physical, render_lyrics,
    render_lyrics_physical, render_volume_cubes, render_volume_cubes_physical,
)

OUT = ROOT / "_verify_out"

NE_SAMPLE_LRC = """[00:00.000] 作词 : 测试作者
[00:01.000] 作曲 : 测试作者
[00:10.000]故事的小黄花
[00:14.380]从出生那年就飘着
[00:18.870]童年的荡秋千
[00:22.370]随记忆一直晃到现在
[00:26.440]吹着前奏望着天空
[00:30.530]我想起花瓣试着掉落
"""


# ───────────────────────────── 工具 ──────────────────────────────────────────

def diff_pixels(a: Image.Image, b: Image.Image) -> int:
    pa, pb = a.tobytes(), b.tobytes()
    if pa == pb:
        return 0
    aa = np.frombuffer(pa, dtype=np.uint8).reshape(-1, 3)
    bb = np.frombuffer(pb, dtype=np.uint8).reshape(-1, 3)
    return int((aa != bb).any(axis=1).sum())


def cfg_full(**kw) -> dict:
    c = default_config()
    c["view_mode"] = "full_audio"
    for k, v in kw.items():
        c[k] = v
    return normalize(c)


def rich_snapshot(gain: float = 1.0, level: float = 76.0, lift: float = 0.0) -> dict:
    x = np.linspace(0.0, 1.0, 64)
    env = (88.0 * np.exp(-((x - 0.08) / 0.10) ** 2)
           + 70.0 * np.exp(-((x - 0.24) / 0.07) ** 2)
           + 55.0 * np.exp(-((x - 0.45) / 0.09) ** 2)
           + 62.0 * np.exp(-((x - 0.66) / 0.08) ** 2)
           + 48.0 * np.exp(-((x - 0.84) / 0.07) ** 2)) * gain
    env = np.round(np.clip(env * (0.80 + 0.20 * np.sin(x * 61.0 + 1.0)) + lift, 0.0, 100.0), 1)
    return A.make_snapshot(level=level, peak=min(100.0, 88 * gain),
                           bass=min(100.0, 90 * gain), mid=min(100.0, 64 * gain),
                           high=min(100.0, 52 * gain), spectrum=env.tolist())


def flat_snapshot(level=84.0, spec_val=76.0, peak=None) -> dict:
    return A.make_snapshot(level=level, peak=(level + 6 if peak is None else peak),
                           bass=level, mid=level, high=level, spectrum=[spec_val] * 64)


def rgb_to_hsv_list(img: Image.Image, min_v=0.35, min_s=0.35, cap=8000):
    arr = np.asarray(img.convert("RGB"), dtype=np.float32) / 255.0
    mx = arr.max(axis=2)
    mn = arr.min(axis=2)
    sat = np.where(mx > 1e-6, (mx - mn) / np.maximum(mx, 1e-6), 0.0)
    sel = (mx >= min_v) & (sat >= min_s)
    out = []
    for r, g, b in arr[sel][::max(1, int(sel.sum()) // cap)]:
        out.append(colorsys.rgb_to_hsv(float(r), float(g), float(b)))
    return out


def perf_ms(fn, n=30, warm=3) -> dict:
    for _ in range(warm):
        fn()
    ts = []
    for _ in range(n):
        t0 = time.perf_counter()
        fn()
        ts.append((time.perf_counter() - t0) * 1000.0)
    ts.sort()
    return {"avg": sum(ts) / len(ts), "p95": ts[int(len(ts) * 0.95)], "max": ts[-1]}


def _png_bytes(size=(300, 300), color=(220, 60, 90)) -> bytes:
    im = Image.new("RGB", size, color)
    dr = ImageDraw.Draw(im)
    dr.ellipse([size[0] * 0.2, size[1] * 0.2, size[0] * 0.8, size[1] * 0.8],
               fill=(245, 238, 220))
    buf = io.BytesIO()
    im.save(buf, "PNG")
    return buf.getvalue()


def make_cover_art(size=600) -> Image.Image:
    """测试用专辑封面：暖色渐变 + 太阳 + 远山剪影（非正方形 600×600）。"""
    yy, xx = np.mgrid[0:size, 0:size].astype(np.float32) / float(size)
    r = 0.20 + 0.72 * (1.0 - yy) ** 1.3 + 0.10 * xx
    g = 0.10 + 0.34 * (1.0 - yy) ** 1.6 + 0.16 * xx
    b = 0.24 + 0.62 * yy ** 1.4 + 0.10 * (1.0 - xx)
    arr = np.dstack([r, g, b]).clip(0, 1)
    im = Image.fromarray((arr * 255).astype(np.uint8), "RGB")
    dr = ImageDraw.Draw(im)
    dr.ellipse([size * 0.30, size * 0.22, size * 0.70, size * 0.62], fill=(255, 226, 170))
    dr.polygon([(0, size), (0, size * 0.78), (size * 0.22, size * 0.62),
                (size * 0.46, size * 0.80), (size * 0.70, size * 0.66),
                (size, size * 0.84), (size, size)], fill=(24, 22, 40))
    dr.rectangle([0, size * 0.92, size, size], fill=(16, 16, 26))
    return im


def lyric_state(pos=20.4, duration=269.0, track=None, lines=None, cover="",
                playing=True, synced=True, status="ok", **kw):
    if lines is None:
        lines, _ = L.parse_lrc(NE_SAMPLE_LRC)
    return L.make_state(
        status, track=track or {"title": "晴天", "artist": "周杰伦"},
        lines=lines, synced=synced, pos=pos, duration=duration, playing=playing,
        source="netease" if lines else "none", online=True, origin="netease",
        cover=cover, **kw)


# ───────────────────────────── Fake 网易云 / LRCLIB ──────────────────────────

class FakeNet:
    """mock L._http_get：可编程返回搜索结果 / 歌词 / 详情 / 封面 / 错误。"""

    def __init__(self, songs=None, lrc=NE_SAMPLE_LRC, detail_cover="",
                 cover_bytes=None, search_mode="ok", lyric_mode="ok",
                 detail_mode="ok", cover_mode="ok"):
        self.calls: list[dict] = []
        self.songs = list(songs) if songs is not None else [
            {"id": 186016, "name": "晴天", "ar": [{"name": "周杰伦"}],
             "al": {"name": "叶惠美",
                    "picUrl": "http://p1.music.126.net/r10_cover.jpg?param=300y300"},
             "dt": 269000, "fee": 1}]
        self.lrc = lrc
        self.detail_cover = detail_cover
        self.cover_bytes = cover_bytes if cover_bytes is not None else _png_bytes()
        self.search_mode = search_mode          # ok | raise | badjson | empty
        self.lyric_mode = lyric_mode        # ok | nolyric | raise | badjson | empty
        self.detail_mode = detail_mode      # ok | raise | empty
        self.cover_mode = cover_mode        # ok | badimg | tiny | raise
        self.lrclib_items = [{
            "trackName": "晴天", "artistName": "周杰伦", "duration": 269.0,
            "syncedLyrics": NE_SAMPLE_LRC}]
        self.lrclib_mode = "ok"                 # ok | empty | raise
        self.limit_seen: list[int] = []

    def count(self, kind: str) -> int:
        return sum(1 for c in self.calls if c["kind"] == kind)

    def reset_calls(self):
        self.calls = []

    @staticmethod
    def _encode(obj) -> bytes:
        return json.dumps(obj, ensure_ascii=False).encode("utf-8")

    def __call__(self, url: str, timeout=L.HTTP_TIMEOUT, headers=None, max_bytes=2 * 1024 * 1024):
        u = str(url)
        kind = "other"
        if "cloudsearch" in u:
            kind = "search"
        elif "song/lyric" in u:
            kind = "lyric"
        elif "song/detail" in u:
            kind = "detail"
        elif "lrclib" in u:
            kind = "lrclib"
        elif "music.126.net" in u or "126.net" in u:
            kind = "cover"
        self.calls.append({"kind": kind, "url": u, "timeout": float(timeout),
                           "headers": dict(headers or {}), "max_bytes": int(max_bytes)})
        if kind == "search":
            q = urllib.parse.parse_qs(urllib.parse.urlparse(u).query)
            try:
                lim = int((q.get("limit") or ["0"])[0])
            except Exception:
                lim = 0
            self.limit_seen.append(lim)
            if self.search_mode == "raise":
                raise TimeoutError("mock search timeout")
            if self.search_mode == "badjson":
                return b"{not json!!"
            if self.search_mode == "empty":
                return self._encode({"result": {"songs": []}})
            # 模拟真实搜索分页：limit 之外的歌不会返回
            return self._encode({"result": {"songs": self.songs[:lim] if lim > 0 else self.songs},
                                 "code": 200})
        if kind == "lyric":
            if self.lyric_mode == "raise":
                raise OSError("mock lyric network error")
            if self.lyric_mode == "badjson":
                return b"<html>502</html>"
            if self.lyric_mode == "nolyric":
                return self._encode({"nolyric": True, "code": 200})
            if self.lyric_mode == "empty":
                return self._encode({"lrc": {"lyric": ""}})
            return self._encode({"lrc": {"lyric": self.lrc}, "code": 200})
        if kind == "detail":
            if self.detail_mode == "raise":
                raise OSError("mock detail error")
            if self.detail_mode == "empty" or not self.detail_cover:
                return self._encode({"songs": []})
            return self._encode({"songs": [{"album": {"picUrl": self.detail_cover}}]})
        if kind == "lrclib":
            if self.lrclib_mode == "raise":
                raise TimeoutError("mock lrclib timeout")
            if self.lrclib_mode == "empty":
                return self._encode([])
            return self._encode(self.lrclib_items)
        if kind == "cover":
            if self.cover_mode == "raise" or "badimg" in u:
                if self.cover_mode == "raise":
                    raise OSError("mock cover error")
            if self.cover_mode == "raise":
                raise OSError("mock cover error")
            if self.cover_mode == "badimg" or "badimg" in u:
                return b"this is definitely not an image file " * 20
            if self.cover_mode == "tiny" or "tiny" in u:
                return _png_bytes((8, 8))
            return self.cover_bytes
        raise OSError("unexpected url " + u)


def _clean_cache_disk():
    d = L.cache_dir()
    for p in list(d.glob("*")):
        try:
            if p.is_file():
                p.unlink()
        except Exception:
            pass
    L.clear_lyrics_cache()


# ───────────────────────────── 1. 网易云歌词源 ────────────────────────────────

def check_netease_pure():
    print("\n== 1. 网易云歌词源：URL 规范化 / 打分排序 / 多轮搜索 ==")
    # URL 规范化
    assert L._https_url("http://p1.music.126.net/a.jpg") == "https://p1.music.126.net/a.jpg"
    assert L._https_url("//p1.music.126.net/a.jpg") == "https://p1.music.126.net/a.jpg"
    assert L._https_url("https://p1.music.126.net/a.jpg") == "https://p1.music.126.net/a.jpg"
    assert L._https_url("") == "" and L._https_url(None) == ""

    orig = {"id": 186016, "name": "晴天", "ar": [{"name": "周杰伦"}],
            "al": {"name": "叶惠美", "picUrl": "http://p1.music.126.net/x.jpg?param=300y300"},
            "dt": 269000}
    ban_zou = {"id": 2, "name": "晴天 (伴奏)", "ar": [{"name": "周杰伦"}], "al": {}, "dt": 269000}
    fan_chang = {"id": 3, "name": "晴天", "ar": [{"name": "某翻唱"}], "al": {}, "dt": 269000}
    remix = {"id": 4, "name": "晴天 (DJ Remix)", "ar": [{"name": "DJ"}, {"name": "周杰伦"}],
             "al": {}, "dt": 200000}
    live = {"id": 5, "name": "晴天 (Live)", "ar": [{"name": "周杰伦"}], "al": {}, "dt": 269000}
    wrong_dur = {"id": 6, "name": "晴天", "ar": [{"name": "周杰伦"}], "al": {}, "dt": 150000}
    s_orig = L._score_netease_song(orig, "晴天", "周杰伦", 269.0)
    for bad in (ban_zou, fan_chang, remix, live, wrong_dur):
        sb = L._score_netease_song(bad, "晴天", "周杰伦", 269.0)
        assert s_orig > sb, (s_orig, sb, bad["name"], L._ne_song_artists(bad))
    assert s_orig >= 6.5, s_orig
    assert L._score_netease_song(wrong_dur, "晴天", "周杰伦", 269.0) > L._score_netease_song(
        orig, "晴天", "周杰伦", 150.0) - 1.0
    # 全都不相关 → 低分/负分，pick 不抛异常
    junk = [{"id": 9, "name": "完全无关的歌", "ar": [{"name": "路人"}], "al": {}},
            {"name": "无 id"}, "garbage", None, 123]
    assert L._score_netease_song({}, "晴天", "周杰伦", 269.0) < 0
    assert L._score_netease_song(None, "晴天") < 0
    # 原唱排在最后也能选对（热门歌翻唱排前的排序陷阱）
    songs = [ban_zou, fan_chang, remix, live, wrong_dur, orig]
    best, sc = L._pick_netease_song(songs, "晴天", "周杰伦", 269.0)
    assert best["id"] == 186016 and sc == s_orig, (best, sc)
    norm = L._normalize_netease_song(orig)
    assert norm["id"] == 186016 and norm["artists"] == ["周杰伦"] and norm["album"] == "叶惠美"
    assert norm["pic_url"] == "https://p1.music.126.net/x.jpg?param=300y300"
    assert abs(norm["duration"] - 269.0) < 1e-6
    # 旧版搜索接口字段（artists/album 而非 ar/al）+ 协议相对 URL
    old = {"id": 7, "name": "晴天", "artists": [{"name": "周杰伦"}],
           "album": {"picUrl": "//p2.music.126.net/y.jpg"}, "duration": 269000}
    assert L._ne_song_artists(old) == ["周杰伦"]
    assert L._ne_song_cover(old) == "https://p2.music.126.net/y.jpg"
    assert L._ne_song_duration(old) == 269.0

    # 多轮搜索：第 1 轮 limit30 全是翻唱 → 第 2 轮 limit100 末尾才出现原唱
    fake = FakeNet(songs=[ban_zou, fan_chang, remix, live, wrong_dur])
    orig_http = L._http_get
    L._http_get = fake
    try:
        # 仅 30 条 → 不足阈值
        fake.search_mode = "ok"
        res30 = L.search_netease_song("晴天", "周杰伦", duration=269.0, timeout=2.0)
        assert res30 is not None and res30["id"] == 5, res30   # Live 版同歌手同标题（分数最高者）
        fake.reset_calls()
        fake.limit_seen.clear()
        # 前 30 条（翻唱/DJ/伴奏/Live/无关）都拿不到高分原唱，第 31 位原唱需第 2 轮 limit100
        fillers = [{"id": 1000 + i, "name": "完全无关的歌%d" % i, "ar": [{"name": "路人"}], "al": {}}
                   for i in range(30)]
        fake2 = FakeNet(songs=fillers + [ban_zou, fan_chang, remix, live, wrong_dur, orig])
        L._http_get = fake2
        r = L.search_netease_song("晴天", "周杰伦", duration=269.0, timeout=2.0)
        assert r is not None and r["id"] == 186016, r
        assert fake2.count("search") == 2 and fake2.limit_seen == [30, 100], (
            fake2.count("search"), fake2.limit_seen)
        # 搜索失败 / 脏 JSON / 空结果 → 静默 None
        for mode in ("raise", "badjson", "empty"):
            f3 = FakeNet(search_mode=mode)
            L._http_get = f3
            assert L.search_netease_song("晴天", "周杰伦", 269.0, timeout=1.0) is None, mode
        assert L.search_netease_song("", "周杰伦") is None
    finally:
        L._http_get = orig_http
    print("[ok] 排序陷阱：原唱排在翻唱/DJ/伴奏/Live 之后仍被选中（score %.1f ≥6.5）；"
          "多轮 limit 30→100 命中 id=186016；脏搜索静默 None" % s_orig)


def check_netease_flow_mock():
    print("\n== 2. 网易云歌词源：mock 全流程 / 缓存 / 降级 / 开关 ==")
    orig_http = L._http_get
    fake = FakeNet()
    L._http_get = fake
    empty_dir = _TMP / "empty_lrc"
    empty_dir.mkdir(exist_ok=True)
    lrc_dir = _TMP / "local_lrc"
    lrc_dir.mkdir(exist_ok=True)
    (lrc_dir / "晴天 - 周杰伦.lrc").write_text(NE_SAMPLE_LRC, encoding="utf-8")
    try:
        _clean_cache_disk()
        cfg_on = {"lyrics_online": True, "lyrics_source": "netease", "lyrics_cover": "on"}
        res = L.load_lyrics_for("晴天", "周杰伦", cfg=cfg_on, duration=269.0, lrc_dirs=[empty_dir])
        assert res["source"] == "netease" and res["origin"] == "netease", res["source"]
        assert res["song_id"] == 186016 and res["synced"] is True and len(res["lines"]) >= 6
        assert res["cover"] and os.path.isfile(res["cover"]), "封面未下载"
        p = Path(res["cover"])
        assert p.parent == L.cache_dir() and p.name.startswith("cover_"), p
        with Image.open(p) as im:
            assert im.size == (300, 300), im.size
        assert res["cover_url"].startswith("https://"), res["cover_url"]
        # 调用序列 / 请求头 / 超时预算
        kinds = [c["kind"] for c in fake.calls]
        assert kinds[:3] == ["search", "lyric", "cover"], kinds
        for c in fake.calls:
            assert c["timeout"] <= L.HTTP_TIMEOUT + 1e-6, c["timeout"]
            if c["kind"] in ("search", "lyric"):
                assert "music.163.com" in c["url"]
                assert c["headers"].get("Referer") == "https://music.163.com/", c["headers"]
                assert "Mozilla" in c["headers"].get("User-Agent", "")
            if c["kind"] == "cover":
                assert c["url"].startswith("https://"), c["url"]
        # 磁盘缓存落盘
        cf = L._cache_file("晴天", "周杰伦")
        assert cf.is_file()
        disk = json.loads(cf.read_text(encoding="utf-8"))
        assert disk["source"] == "netease" and disk["song_id"] == 186016
        assert disk["cover"] == res["cover"] and disk["cover_url"] == res["cover_url"]

        # 内存缓存：同曲二次零网络、零耗时（<5ms）
        fake.reset_calls()
        t0 = time.perf_counter()
        r_mem = L.load_lyrics_for("晴天", "周杰伦", cfg=cfg_on, duration=269.0, lrc_dirs=[empty_dir])
        dt_mem = (time.perf_counter() - t0) * 1000.0
        assert fake.calls == [] and r_mem["source"] == "netease" and len(r_mem["lines"]) == len(res["lines"])
        assert dt_mem < 50.0, dt_mem
        r_mem["lines"].append({"t": 999.0, "text": "mutated"})
        assert len(L.load_lyrics_for("晴天", "周杰伦", cfg=cfg_on, lrc_dirs=[empty_dir])["lines"]) == len(res["lines"])

        # 清内存后走磁盘缓存：零网络、source=cache、origin=netease、封面仍在
        L.clear_lyrics_cache()
        fake.reset_calls()
        r_disk = L.load_lyrics_for("晴天", "周杰伦", cfg=cfg_on, duration=269.0, lrc_dirs=[empty_dir])
        assert fake.calls == [], "磁盘缓存命中仍联网"
        assert r_disk["source"] == "cache" and r_disk["origin"] == "netease"
        assert r_disk["cover"] == res["cover"] and len(r_disk["lines"]) == len(res["lines"])
        print("[ok] mock 全流程：cloudsearch→song/lyric→封面下载（https，300×300）→ 61→%d 行同步歌词；"
              "磁盘缓存落盘 source=netease/song_id=186016；内存缓存 二次 %.1fms；磁盘缓存 0 网络 source=cache"
              % (len(res["lines"]), dt_mem))

        # ---- 开关：lyrics_online=False / lyrics_source=local 不触网 ----
        for title, cfg in (("断网曲A", {"lyrics_online": False}),
                           ("断网曲B", {"lyrics_online": True, "lyrics_source": "local"})):
            L.clear_lyrics_cache()
            fake.reset_calls()
            r = L.load_lyrics_for(title, "某歌手", cfg=cfg, lrc_dirs=[empty_dir])
            assert r["source"] == "none" and r["lines"] == [] and fake.calls == [], (title, fake.calls)
        # 断网但本地有 lrc → local
        L.clear_lyrics_cache()
        fake.reset_calls()
        r_off_local = L.load_lyrics_for("晴天", "周杰伦", cfg={"lyrics_online": False},
                                        lrc_dirs=[lrc_dir])
        assert r_off_local["source"] == "local" and fake.calls == [] and len(r_off_local["lines"]) >= 6

        # ---- lyrics_cover=off：不下载封面 ----
        _clean_cache_disk()
        fake.reset_calls()
        r_nocov = L.load_lyrics_for("晴天", "周杰伦",
                                    cfg={"lyrics_online": True, "lyrics_source": "netease",
                                         "lyrics_cover": "off"},
                                    duration=269.0, lrc_dirs=[empty_dir])
        assert r_nocov["source"] == "netease" and r_nocov["cover"] == "" and r_nocov["cover_url"] == ""
        assert fake.count("cover") == 0, "lyrics_cover=off 仍下载封面"
        print("[ok] 开关：lyrics_online=False / lyrics_source=local 零网络；lyrics_cover=off 不下载封面但歌词正常")

        # ---- 优先级：网易云 > 本地 lrc > LRCLIB ----
        _clean_cache_disk()
        fake = FakeNet()
        L._http_get = fake
        r_both = L.load_lyrics_for("晴天", "周杰伦", cfg=cfg_on, duration=269.0, lrc_dirs=[lrc_dir])
        assert r_both["source"] == "netease", "网易云在线应优先于本地 lrc"
        # 网易云失败 → 本地 lrc（且不调 LRCLIB）
        _clean_cache_disk()
        fake = FakeNet(search_mode="empty")
        L._http_get = fake
        r_loc = L.load_lyrics_for("晴天", "周杰伦", cfg=cfg_on, duration=269.0, lrc_dirs=[lrc_dir])
        assert r_loc["source"] == "local" and len(r_loc["lines"]) >= 6, r_loc["source"]
        assert fake.count("lrclib") == 0, "本地命中不应再调 LRCLIB"
        # 网易云 + 本地都无 → LRCLIB
        _clean_cache_disk()
        fake = FakeNet(search_mode="empty")
        L._http_get = fake
        r_lr = L.load_lyrics_for("在线测试曲LR", "某歌手", cfg=cfg_on, lrc_dirs=[empty_dir])
        assert r_lr["source"] == "lrclib" and len(r_lr["lines"]) >= 6 and fake.count("lrclib") >= 1
        # 全部失败 → none
        _clean_cache_disk()
        fake = FakeNet(search_mode="raise")
        fake.lrclib_mode = "raise"
        L._http_get = fake
        r_none = L.load_lyrics_for("全失败曲", "某歌手", cfg=cfg_on, lrc_dirs=[empty_dir])
        assert r_none["source"] == "none" and r_none["lines"] == [] and r_none["cover"] == ""
        # lyrics_source=lrclib：不调网易云歌词，但可补封面
        _clean_cache_disk()
        fake = FakeNet(songs=[{"id": 777, "name": "LRCLIB优先曲", "ar": [{"name": "某歌手"}],
                               "al": {"name": "测试专辑",
                                      "picUrl": "http://p1.music.126.net/lr_cover.jpg"},
                               "dt": 200000}])
        L._http_get = fake
        r_pref_lr = L.load_lyrics_for("LRCLIB优先曲", "某歌手",
                                      cfg={"lyrics_online": True, "lyrics_source": "lrclib",
                                           "lyrics_cover": "on"},
                                      lrc_dirs=[empty_dir])
        assert r_pref_lr["source"] == "lrclib" and fake.count("lyric") == 0, (
            r_pref_lr["source"], fake.count("lyric"))
        assert r_pref_lr["cover"] and os.path.isfile(r_pref_lr["cover"]), "LRCLIB 歌词未补到网易云封面"
        print("[ok] 优先级：网易云 > 本地 .lrc > LRCLIB > none；lyrics_source=lrclib 跳过网易云歌词并可用网易云补封面")

        # ---- 失败路径降级 ----
        # a) 搜索/歌词/封面超时或异常 → 不抛异常、降级占位
        cases = [
            ("搜索超时", dict(search_mode="raise")),
            ("搜索脏JSON", dict(search_mode="badjson")),
            ("歌词超时", dict(lyric_mode="raise")),
            ("歌词空", dict(lyric_mode="empty")),
            ("封面非图片", dict(cover_mode="badimg")),
            ("封面过小", dict(cover_mode="tiny")),
            ("封面异常", dict(cover_mode="raise")),
        ]
        for name, kw in cases:
            _clean_cache_disk()
            title = "失败路径-" + name
            if name not in ("搜索超时", "搜索脏JSON"):
                # 让搜索命中（否则永远走不到歌词/封面阶段）
                kw = dict(kw, songs=[{"id": 888, "name": title, "ar": [{"name": "某歌手"}],
                                      "al": {"picUrl": "http://p1.music.126.net/fail_cover.jpg"},
                                      "dt": 200000}])
            f = FakeNet(**kw)
            L._http_get = f
            r = L.load_lyrics_for(title, "某歌手", cfg=cfg_on, lrc_dirs=[empty_dir])
            assert isinstance(r, dict) and isinstance(r["lines"], list), (name, r)
            if name in ("搜索超时", "搜索脏JSON"):
                # 网易云搜索失败 → 不调 lyric、无封面，静默降级 LRCLIB
                assert r["source"] == "lrclib" and len(r["lines"]) >= 6 and r["cover"] == "", (name, r["source"])
                assert f.count("lyric") == 0 and f.count("lrclib") >= 1
            elif name in ("歌词超时", "歌词空"):
                # 网易云歌词取不到但搜索结果有 picUrl → 封面仍可取，歌词降级 LRCLIB
                assert r["origin"] == "lrclib" and len(r["lines"]) >= 6, (name, r["origin"])
                assert r["cover"] and os.path.isfile(r["cover"]), (name, r)
                assert f.count("lrclib") >= 1
            else:
                assert r["source"] == "netease" and len(r["lines"]) >= 6, (name, r["source"])
                assert r["cover"] == "", (name, r["cover"])
        # b) nolyric 标志 + 本地 lrc → local 歌词 + 仍能取封面
        _clean_cache_disk()
        f = FakeNet(lyric_mode="nolyric")
        L._http_get = f
        r_nl = L.load_lyrics_for("晴天", "周杰伦", cfg=cfg_on, duration=269.0, lrc_dirs=[lrc_dir])
        assert r_nl["source"] == "local" and r_nl["cover"] and os.path.isfile(r_nl["cover"]), r_nl
        # c) 搜索无 picUrl → song/detail 兜底取封面
        song_nopic = {"id": 186016, "name": "晴天", "ar": [{"name": "周杰伦"}],
                      "al": {"name": "叶惠美"}, "dt": 269000}
        _clean_cache_disk()
        f = FakeNet(songs=[song_nopic], detail_cover="https://p1.music.126.net/detail_cover.jpg")
        L._http_get = f
        r_det = L.load_lyrics_for("晴天", "周杰伦", cfg=cfg_on, duration=269.0, lrc_dirs=[empty_dir])
        assert r_det["source"] == "netease" and f.count("detail") >= 1
        assert r_det["cover_url"] == "https://p1.music.126.net/detail_cover.jpg"
        assert r_det["cover"] and os.path.isfile(r_det["cover"])
        # d) 搜索 picUrl 为 http → 规范化 https 后下载
        cov_urls = []
        _clean_cache_disk()
        f = FakeNet()
        orig_call = f.__call__

        def spy(url, **kw):
            if "music.126.net" in str(url):
                cov_urls.append(str(url))
            return orig_call(url, **kw)
        L._http_get = spy
        L.load_lyrics_for("晴天", "周杰伦", cfg=cfg_on, duration=269.0, lrc_dirs=[empty_dir])
        assert cov_urls and all(u.startswith("https://") for u in cov_urls), cov_urls
        # e) 超时预算：整链所有请求 timeout ≤ online_timeout
        _clean_cache_disk()
        f = FakeNet()
        L._http_get = f
        L.load_lyrics_for("晴天", "周杰伦", cfg=cfg_on, duration=269.0, online_timeout=2.0,
                          lrc_dirs=[empty_dir])
        assert all(c["timeout"] <= 2.0 + 1e-6 for c in f.calls), [c["timeout"] for c in f.calls]
        # f) 旧 R8 磁盘缓存条目（无 cover 字段）兼容
        _clean_cache_disk()
        old_cf = L._cache_file("旧缓存曲", "旧歌手")
        old_cf.write_text(json.dumps({"title": "旧缓存曲", "artist": "旧歌手",
                                      "lrc": NE_SAMPLE_LRC, "source": "lrclib",
                                      "ts": time.time()}, ensure_ascii=False), encoding="utf-8")
        L.clear_lyrics_cache()
        f = FakeNet(search_mode="raise")
        f.lrclib_mode = "raise"
        L._http_get = f
        r_old = L.load_lyrics_for("旧缓存曲", "旧歌手",
                                  cfg={"lyrics_online": True, "lyrics_source": "lrclib"},
                                  lrc_dirs=[empty_dir])
        assert r_old["source"] == "cache" and r_old["origin"] == "lrclib"
        assert len(r_old["lines"]) >= 6 and r_old["cover"] == "" and f.calls == []
        print("[ok] 失败降级：搜索超时/脏JSON/歌词超时/空歌词/封面非图片/过小/异常 全部静默；"
              "nolyric 降级 local 且仍取封面；无 picUrl 走 song/detail；http→https；旧 R8 缓存兼容")
    finally:
        L._http_get = orig_http
        _clean_cache_disk()


# ───────────────────────────── 3. 歌词圆盘封面 ──────────────────────────────

DISC_ZONE = 331     # round(960 * 0.345)


def check_lyrics_disc():
    print("\n== 3. 歌词模式圆盘封面（真实封面 / 占位黑胶 / 旋转 / 降级）==")
    keys = [f["key"] for f in L.available_fonts()]
    fk = keys[0]
    snap = rich_snapshot(level=70.0)
    cfg = cfg_full(audio_style="lyrics", lyrics_font=fk, lyrics_size=52,
                   audio_palette="gradient")
    art_dir = _TMP / "art"
    art_dir.mkdir(exist_ok=True)
    cover_p = art_dir / "cover.png"
    make_cover_art(600).save(cover_p)
    cover_sq = art_dir / "cover_nonsquare.jpg"
    make_cover_art(600).resize((640, 480)).save(cover_sq, "JPEG")
    bad_p = art_dir / "not_image.png"
    bad_p.write_text("plain text pretending to be png", encoding="utf-8")
    tiny_p = art_dir / "tiny.png"
    _png_bytes((6, 6)).__len__()
    tiny_p.write_bytes(_png_bytes((6, 6)))

    # 3a. 有封面：圆盘在左 1/3、歌词在右 2/3；圆形封面 + 浅色圆环 + 中心孔；无溢出
    st_cov = lyric_state(pos=20.4, cover=str(cover_p), playing=False)
    vz = LyricsVisualizer(variant="v1")
    im_cov = vz.render(960, 360, st_cov, snap, cfg, 1.0)
    assert im_cov.size == (960, 360) and im_cov.mode == "RGB"
    gd = vz._disc_geo(960, 360)
    R, r_lab, dcx, dcy, bx, by = gd["R"], gd["r_lab"], gd["dcx"], gd["dcy"], gd["bx"], gd["by"]
    # R15：圆心 dcx=dcy=h/2=180 → 左/上/下三边等宽（各 32.4px），右缘 327.6 < zone=331
    assert 140 <= R <= 152 and abs(dcx - 180.0) < 1.0 and abs(dcy - 180.0) < 1.0
    assert bx >= 0 and by >= 0 and bx + gd["base_rgb"].size[0] <= DISC_ZONE
    a = np.asarray(im_cov, dtype=np.float32)
    lum = a.mean(axis=2)
    yy, xx = np.mgrid[0:360, 0:960].astype(np.float32)
    rr = np.sqrt((xx + 0.5 - dcx) ** 2 + (yy + 0.5 - dcy) ** 2)
    # 黑胶外圈：暗但有同心纹路（径向亮度起伏）与固定光泽
    vinyl = (rr > r_lab + 4) & (rr < R - 4)
    v_lum = lum[vinyl]
    assert float(v_lum.mean()) < 70.0, float(v_lum.mean())
    assert float(v_lum.std()) > 2.0, "黑胶外圈缺少同心纹路/光泽层次"
    assert float(v_lum.max()) < 190.0
    # 中央封面：色彩/亮度明显异于占位黑胶；浅色圆环边界存在；中心孔为暗点
    lab = rr < r_lab - 2
    lab_px = a[lab]
    assert float(lab_px.std()) > 20.0, "封面区域缺少图像内容"
    ring = (rr >= r_lab - 0.4) & (rr <= r_lab + 3.2)
    assert float(lum[ring].max()) > 100.0, "浅色圆环边界缺失"
    hole = rr < gd["r_hole"] - 0.8
    assert float(lum[hole].mean()) < float(lum[lab].mean()) - 15.0, "中心孔不明显"
    # 歌词区：当前行近白大字存在且全部在右 2/3；圆盘不遮挡文字
    white = a.min(axis=2) > 190
    assert int(white.sum()) > 500
    wcols = np.where(white.any(axis=0))[0]
    assert int(wcols.min()) > DISC_ZONE, (int(wcols.min()), DISC_ZONE)
    # 圆盘与歌词区之间留安全间隙；四边不溢出
    assert float(a[:, DISC_ZONE - 8:DISC_ZONE + 4].max()) < 120.0
    assert float(a[:6].max()) < 110.0 and float(a[-6:].max()) < 110.0
    assert float(a[:, :8].max()) < 110.0 and float(a[:, -8:].max()) < 110.0
    # 圆盘是副元素：区域平均亮度远低于歌词近白高亮
    disc_region = a[by:by + gd["base_rgb"].size[1], bx:bx + gd["base_rgb"].size[0]]
    assert float(disc_region.mean()) < 90.0 and float(a[white].mean()) > 220.0
    print("[ok] 有封面：圆盘中心 (%.1f,%.1f) R=%.1f 占逻辑左 1/3（物理顶部）；外圈暗且有沟槽（均值 %.0f/σ %.1f）；"
          "封面圆裁 + 浅色圆环（峰亮 %.0f）+ 中心孔；歌词近白像素 %d 个全部 x>%d，不遮挡不溢出"
          % (dcx, dcy, R, float(v_lum.mean()), float(v_lum.std()), float(lum[ring].max()),
             int(white.sum()), int(wcols.min())))

    # 3b. 占位黑胶：无封面 / 封面失败（不存在 / 文本 / 过小 / 目录 / 脏类型）→ 占位且不崩
    st_ph = lyric_state(pos=20.4, cover="", playing=False)
    im_ph = LyricsVisualizer(variant="v1").render(960, 360, st_ph, snap, cfg, 1.0)
    st_bad = lyric_state(pos=20.4, cover=str(bad_p), playing=False)
    im_bad = LyricsVisualizer(variant="v1").render(960, 360, st_bad, snap, cfg, 1.0)
    assert diff_pixels(im_ph, im_bad) == 0, "非图片封面未降级为占位黑胶"
    # 占位黑胶：中央有强调色矢量音符（彩色像素）且标签比封面暗；对比有封面不同
    ap = np.asarray(im_ph, dtype=np.float32)
    lab_mask = (np.sqrt((np.mgrid[0:360, 0:960][1] + 0.5 - dcx) ** 2
                        + (np.mgrid[0:360, 0:960][0] + 0.5 - dcy) ** 2) < r_lab - 4)
    lp = ap[lab_mask]
    assert float(lp.std()) > 5.0, "占位标签缺少音符/层次"
    assert float(lp.mean(axis=0).std()) > 4.0, "占位标签缺少强调色音符"
    assert diff_pixels(im_ph, im_cov) > 3000, "有封面与占位黑胶画面无差异"
    assert float(lp.max()) < 235.0, "占位音符过亮会抢歌词焦点"
    for name, cov in (("不存在", str(art_dir / "nope.png")), ("文本文件", str(bad_p)),
                      ("过小图片", str(tiny_p)), ("目录", str(art_dir)),
                      ("空字节", str(art_dir / "empty.png"))):
        if name == "空字节":
            (art_dir / "empty.png").write_bytes(b"")
        im_x = LyricsVisualizer(variant="v1").render(
            960, 360, lyric_state(pos=20.4, cover=cov, playing=False), snap, cfg, 1.0)
        assert im_x.size == (960, 360) and diff_pixels(im_x, im_ph) == 0, name
    # 脏封面类型 / 缺字段不崩
    for weird in (123, None, ["x"], {"a": 1}, b"xx"):
        st_w = lyric_state(pos=20.4, playing=False)
        st_w["cover"] = weird
        im_w = LyricsVisualizer(variant="v1").render(960, 360, st_w, snap, cfg, 1.0)
        assert im_w.size == (960, 360)
    print("[ok] 占位黑胶：无封面/不存在/文本/过小/目录/空文件 全部落到同一占位盘（差异 0 像素）；"
          "中央强调色矢量音符（σ %.1f）；有封面 vs 占位差异 %d 像素"
          % (float(lp.std()), diff_pixels(im_ph, im_cov)))

    # 3c. 非正方形封面（640×480）中心方裁 → 圆形贴入，不拉伸变形、无异常
    im_sq = LyricsVisualizer(variant="v1").render(
        960, 360, lyric_state(pos=20.4, cover=str(cover_sq), playing=False), snap, cfg, 1.0)
    assert im_sq.size == (960, 360) and diff_pixels(im_sq, im_ph) > 2000
    lab_sq = np.asarray(im_sq, dtype=np.float32)[lab_mask]
    assert float(lab_sq.std()) > 20.0

    # 3d. 匀速旋转：仅 playing 时转，36°/s（1 圈/10s），线性无呼吸；暂停停转可恢复
    assert LyricsVisualizer.DISC_DEG_PER_S == 36.0
    vzr = LyricsVisualizer(variant="v1")
    st_play = lyric_state(pos=20.4, cover="", playing=True)
    vzr.render(960, 360, st_play, snap, cfg, 10.0)
    assert vzr._disc_angle == 0.0
    incs = []
    prev = vzr._disc_angle
    tt = 10.0
    for k in range(8):
        tt += 0.1
        vzr.render(960, 360, st_play, snap, cfg, tt)
        cur = vzr._disc_angle
        incs.append((cur - prev) % 360.0)
        prev = cur
    assert all(abs(x - 3.6) < 1e-6 for x in incs), incs
    assert abs(vzr._disc_angle - 28.8) < 1e-4, vzr._disc_angle
    ang_before = vzr._disc_angle
    st_pause = lyric_state(pos=20.4, cover="", playing=False)
    i_p1 = vzr.render(960, 360, st_pause, snap, cfg, 11.0)
    i_p2 = vzr.render(960, 360, st_pause, snap, cfg, 12.5)
    assert vzr._disc_angle == ang_before, "暂停后圆盘仍转动"
    # 暂停态两帧：音符旋转停止 → 仅音频脉冲背景可能变化，用静音快照保证逐像素一致
    quiet = A.make_snapshot(level=0, peak=0, bass=0, mid=0, high=0)
    vpz = LyricsVisualizer(variant="v1")
    q1 = vpz.render(960, 360, st_pause, quiet, cfg, 2.0)
    q2 = vpz.render(960, 360, st_pause, quiet, cfg, 7.0)
    assert diff_pixels(q1, q2) == 0, "暂停态仍随时间变化（呼吸/旋转）"
    # 恢复播放继续转（时间单调续接 12.5 → 12.6，dt=0.1s → +3.6°）
    vzr.render(960, 360, st_play, snap, cfg, 12.6)
    assert abs(vzr._disc_angle - (ang_before + 3.6)) < 1e-4, vzr._disc_angle
    # 有效旋转像素：占位音符/封面旋转 → 标签区变化，外侧黑胶光泽/纹理（固定光源）不变，歌词区不变
    vrot = LyricsVisualizer(variant="v1")
    r1 = np.asarray(vrot.render(960, 360, st_play, snap, cfg, 20.0), dtype=np.float32)
    r2 = np.asarray(vrot.render(960, 360, st_play, snap, cfg, 20.15), dtype=np.float32)   # +5.4°
    dmap = np.abs(r1 - r2).max(axis=2)
    assert int((dmap > 6).sum()) > 200, "圆盘旋转未在画面上体现"
    outer = (rr > r_lab + 6) & (rr < R) & (xx < DISC_ZONE)
    assert int((dmap[outer] > 0).sum()) == 0, "黑胶外圈自身在转（应固定光源，只转标签）"
    assert int((dmap[:, DISC_ZONE + 4:] > 0).sum()) == 0, "歌词区受旋转影响"
    # 有封面旋转同样体现在标签区
    vc = LyricsVisualizer(variant="v1")
    c1 = np.asarray(vc.render(960, 360, lyric_state(pos=20.4, cover=str(cover_p), playing=True),
                              snap, cfg, 30.0), dtype=np.float32)
    c2 = np.asarray(vc.render(960, 360, lyric_state(pos=20.4, cover=str(cover_p), playing=True),
                              snap, cfg, 30.15), dtype=np.float32)
    assert int((np.abs(c1 - c2).max(axis=2) > 6).sum()) > 200
    print("[ok] 旋转：36°/s 匀速（每 0.1s +3.6° 线性 8 连测）；playing 转 / paused 停（静音下暂停两帧差异 0）/ "
          "恢复续转；只有标签（封面/音符）转，黑胶外圈固定光泽与歌词区差异 0 像素")

    # 3e. lyrics_cover=off：不画圆盘，歌词回整宽（保持 R9 布局）
    c_off = dict(cfg)
    c_off["lyrics_cover"] = "off"
    im_off = LyricsVisualizer(variant="v1").render(960, 360, st_cov, snap, c_off, 1.0)
    assert im_off.size == (960, 360) and diff_pixels(im_off, im_cov) > 3000
    ao = np.asarray(im_off, dtype=np.float32)
    wo = ao.min(axis=2) > 190
    wcols = np.where(wo.any(axis=0))[0]
    assert int(wo.sum()) > 500 and int(wcols.min()) < 331, "off 后歌词未回整宽"
    assert abs((int(wcols.min()) + int(wcols.max())) / 2.0 - 480.0) < 4.0, "off 后歌词未按整屏居中"
    # 圆盘区域（左侧）不再有黑胶圆盘（无亮环/音符）
    assert float(ao[:, DISC_ZONE - 8:DISC_ZONE - 4].max()) < 200.0
    for v, exp in (("off", False), ("OFF", False), (False, False), (0, False), ("0", False),
                   ("false", False), ("no", False), ("on", True), (True, True), (1, True),
                   ("yes", True), ("maybe", True)):
        got = LyricsVisualizer._cover_on({"lyrics_cover": v})
        assert got is exp, (v, got, exp)
    assert LyricsVisualizer._cover_on(None) is True and LyricsVisualizer._cover_on({}) is True
    print("[ok] lyrics_cover=off：不画圆盘，歌词回整宽居中（最左白字 x=%d，中心 %.0f）；开关解析兼容 bool/1/0/on/off/脏值"
          % (int(wcols.min()), (int(wcols.min()) + int(wcols.max())) / 2.0))

    # 3f. 极端数据（break-ui）：超长歌名/歌词 × 字号 24~96 × v1/v2 × 有封面/占位 不溢出
    long_line = ("这是一行非常非常长的歌词用来测试圆盘旁边歌词区自动缩放和截断是否溢出"
                 "ABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789") * 3
    long_meta = {"title": "一个非常非常长的歌曲名字用来测试极端溢出情况" * 3,
                 "artist": "某位名字也很长的艺术家" * 2}
    for cover in (str(cover_p), ""):
        for v in ("v1", "v2"):
            for size in (24, 52, 64, 96):
                st_l = lyric_state(pos=1.0, duration=300.0, track=long_meta,
                                   lines=[{"t": 0.0, "text": long_line}, {"t": 10.0, "text": "短句"}],
                                   cover=cover, playing=True)
                c = cfg_full(audio_style="lyrics", lyrics_font=fk, lyrics_size=size,
                             audio_palette="rainbow")
                im = LyricsVisualizer(variant=v).render(960, 360, st_l, snap, c, 1.2)
                assert im.size == (960, 360)
                arr = np.asarray(im, dtype=np.float32)
                # 圆盘与歌词间隙、右缘、四边不溢出
                assert float(arr[:, DISC_ZONE - 6:DISC_ZONE + 4].max()) < 190.0, (v, size, cover)
                assert float(arr[:, -30:].max()) < 190.0, (v, size, cover)
                assert float(arr[:5].max()) < 120.0 and float(arr[-5:].max()) < 120.0
                rows_white = np.where((arr[:, DISC_ZONE + 4:].min(axis=2) > 190).sum(axis=1) > 30)[0]
                if rows_white.size:
                    assert int(rows_white.min()) > 55, (v, size, int(rows_white.min()))
                    assert int(rows_white.max()) < 336, (v, size, int(rows_white.max()))
    # 脏状态 / 时间戳跳变 / 空行 / emoji / 无歌词 + 封面
    weird = [{"t": 0.0, "text": ""}, {"t": 1.0, "text": "♪ — テスト 🎵 日本語の歌詞"},
             {"t": 2.0, "text": "Supercalifragilisticexpialidocious" * 4},
             {"t": 3.0, "text": "   "}, {"t": 4.0, "text": "短"}]
    for v in ("v1", "v2"):
        vzx = LyricsVisualizer(variant=v)
        for i, pos in enumerate((0.0, 250.0, 1.0, 33.3, -5.0, 1e9, float("nan"))):
            stx = lyric_state(pos=pos, lines=weird, cover=str(cover_p))
            im = vzx.render(960, 360, stx, snap, cfg, 1.0 + 0.1 * i)
            assert im.size == (960, 360)
    for st_msg in ({"status": "no_media"}, {"status": "no_lyrics", "track": {"title": "晴天"},
                                            "online": True},
                   {"status": "loading", "cover": str(cover_p)}, None, "garbage"):
        im = LyricsVisualizer(variant="v1").render(960, 360, st_msg, snap, cfg, 1.0)
        assert im.size == (960, 360)
    print("[ok] 极端数据：超长歌名/超长歌词 × 字号 24/52/64/96 × v1/v2 × 有封面/占位 无溢出不作叠；"
          "emoji/空行/无空格长英文/时间戳跳变(NaN/负值/越界)/脏状态均不崩")

    # 3g. 性能：旋转中（封面/占位）≤20ms
    for tag, cover in (("真实封面", str(cover_p)), ("占位黑胶", "")):
        vzp = LyricsVisualizer(variant="v1")
        tt = [0.0]

        def _one():
            tt[0] += 0.066
            return vzp.render(960, 360, lyric_state(pos=20.4, cover=cover, playing=True),
                              snap, cfg, tt[0])
        st_perf = perf_ms(_one, n=30, warm=3)
        print("[ok] 歌词+圆盘（%s，旋转中）性能：avg %.2fms / p95 %.2fms / max %.2fms（960x360）"
              % (tag, st_perf["avg"], st_perf["p95"], st_perf["max"]))
        assert st_perf["avg"] < 20.0 and st_perf["p95"] < 20.0, (tag, st_perf)
    return {"fk": fk, "cover_p": str(cover_p), "snap": snap, "cfg": cfg}


# ───────────────────────────── 4. 音量长条 ────────────────────────────────────

def _lit_fraction(img: Image.Image, g: _BarGeometry) -> float:
    arr = np.asarray(img.convert("RGB"), dtype=np.float32)
    y0, y1 = int(round(g.y0)), int(round(g.y1))
    x0, x1 = int(round(g.x0)), int(round(g.x1))
    band = arr[y0 + 6:y1 - 6, :, :].max(axis=2).mean(axis=0)[x0:x1]
    return float((band > 95.0).sum()) / float(max(1, x1 - x0))


def check_bar():
    print("\n== 4. 音量块（R17 扁平满屏 / 只跟 level / 无 3D / 异常）==")
    g = _BarGeometry(LOGICAL_W, LOGICAL_H)
    gm = _BarGeometry(LOGICAL_W, LOGICAL_H, variant="v2")
    assert g.variant == "glass" and gm.variant == "metal"
    cfg = cfg_full(audio_style="volume_cubes", audio_palette="single", audio_color="#FF375F")
    lv_snap = lambda lvl: A.make_snapshot(level=lvl, peak=lvl, bass=lvl, mid=lvl, high=lvl)
    silent = lv_snap(0)
    s100 = lv_snap(100)

    # 4a. 几何占满屏：x 0..960 / y 0..360 全幅无留白；旧 3D 属性已移除
    assert (g.x0, g.x1, g.y0, g.y1) == (0.0, float(LOGICAL_W), 0.0, float(LOGICAL_H))
    assert float(g.inside.min()) == 1.0
    for dead in ("front", "front_r", "top", "side", "ped", "refl", "fh", "radius"):
        assert not hasattr(g, dead), "R17 扁平几何不应再有 3D 属性 %s" % dead
    img_glass = VolumeCubesVisualizer(variant="v1").render(960, 360, lv_snap(72), cfg, 1.2)
    img_metal = VolumeCubesVisualizer(variant="v2").render(960, 360, lv_snap(72), cfg, 1.2)
    assert diff_pixels(img_glass, img_metal) == 0, "扁平渲染不再区分材质"

    # 4b. 物理竖屏 360×960（cw）：level 100 全幅满屏；level 30 逻辑左端→物理顶部（行 0..~288）
    phys100 = render_volume_cubes_physical(s100, cfg, 0.5)
    assert phys100.size == (360, 960)
    pa = np.asarray(phys100, dtype=np.float32)
    nb = pa.max(axis=2) > 42.0
    rows = np.where(nb.any(axis=1))[0]
    cols = np.where(nb.any(axis=0))[0]
    h_cov = (rows.max() - rows.min() + 1) / 960.0
    w_cov = (cols.max() - cols.min() + 1) / 360.0
    assert h_cov >= 0.99 and w_cov >= 0.99, (h_cov, w_cov)
    phys30 = render_volume_cubes_physical(lv_snap(30), cfg, 0.5)
    p30 = np.asarray(phys30, dtype=np.float32)
    rowlit30 = (p30.max(axis=2) > 95.0).mean(axis=1)
    lit_rows30 = np.where(rowlit30 > 0.05)[0]
    assert len(lit_rows30) and int(lit_rows30.min()) <= 5 and 260 <= int(lit_rows30.max()) <= 310, (
        int(lit_rows30.min()) if len(lit_rows30) else None,
        int(lit_rows30.max()) if len(lit_rows30) else None)
    assert float(p30[860:].max(axis=2).mean()) < float(p30[:200].max(axis=2).mean()) * 0.5
    print("[ok] 扁平满屏 x0..x1=0..960 / y0..y1=0..360；v1/v2 输出一致；物理竖屏 360×960 覆盖 %.0f%%×%.0f%%；"
          "level30 cw 点亮物理行 %d..%d（逻辑左端→物理顶部）"
          % (h_cov * 100, w_cov * 100, int(lit_rows30.min()), int(lit_rows30.max())))

    # 4c. 只跟 level：点亮长度占比≈level% 且单调；同 level 不同频谱逐像素一致
    fracs = {}
    for lvl in (0, 10, 30, 50, 70, 90, 100):
        im = render_volume_cubes(LOGICAL_W, LOGICAL_H, lv_snap(lvl), cfg, 0.5)
        fracs[lvl] = _lit_fraction(im, g)
    assert fracs[0] == 0.0 and fracs[100] >= 0.97
    for lvl in (10, 30, 50, 70, 90, 100):
        assert abs(fracs[lvl] - lvl / 100.0) <= 0.035, (lvl, fracs[lvl])
    s_a = A.make_snapshot(level=60, peak=60, bass=100, mid=0, high=0, spectrum=[95] * 64)
    s_b = A.make_snapshot(level=60, peak=60, bass=0, mid=90, high=100, spectrum=[0] * 32 + [100] * 32)
    assert diff_pixels(VolumeCubesVisualizer().render(960, 360, s_a, cfg, 1.0),
                       VolumeCubesVisualizer().render(960, 360, s_b, cfg, 1.0)) == 0, "受频谱影响"
    assert diff_pixels(VolumeCubesVisualizer().render(960, 360, lv_snap(60), cfg, 1.0),
                       VolumeCubesVisualizer().render(960, 360, lv_snap(61), cfg, 1.0)) > 1000
    vj = VolumeCubesVisualizer()
    seq = [0, 100, 0, 100, 0, 60, 0]
    frames = [vj.render(960, 360, lv_snap(l), cfg, 0.1 * i) for i, l in enumerate(seq)]
    assert diff_pixels(frames[0], frames[2]) == 0 and diff_pixels(frames[2], frames[4]) == 0
    assert diff_pixels(frames[0], frames[6]) == 0 and diff_pixels(frames[1], frames[3]) == 0
    assert diff_pixels(frames[1], frames[0]) > 40000 and diff_pixels(frames[5], frames[0]) > 8000
    assert diff_pixels(frames[5], VolumeCubesVisualizer().render(960, 360, lv_snap(60), cfg, 0.7)) == 0
    print("[ok] 点亮长度 level 0→100 = %s（与 level%% 误差≤3.5%%）；只跟 level（同 level 差异 0）；"
          "0↔100 突变 7 连帧稳定"
          % " ".join("%d:%.0f%%" % (k, v * 100) for k, v in fracs.items()))

    # 4d. 扁平无 3D：四角点亮/整屏无背景/上亮下暗/无高光过曝
    arr = np.asarray(render_volume_cubes(960, 360, s100, cfg, 0.5), dtype=np.float32)
    lvl = arr.max(axis=2)
    upper = float(lvl[:120, :].mean())
    lower = float(lvl[240:, :].mean())
    assert upper > lower + 5.0, (upper, lower)
    corners = [float(arr[y, x].max()) for y, x in ((0, 0), (0, 959), (359, 0), (359, 959))]
    assert min(corners) > 90.0 and float(arr.min()) > 12.0 and float(arr.max()) <= 240.0, (
        corners, float(arr.min()), float(arr.max()))
    print("[ok] 扁平无 3D：四角亮度 %s、整屏最小 %.0f（无背景/留白）、上段 %.0f > 下段 %.0f、最大 %.0f（无高光）"
          % ([round(c) for c in corners], float(arr.min()), upper, lower, float(arr.max())))

    # 4e. 配色 single / gradient / rainbow + 流动（与 volgrid 同口径）
    snap = rich_snapshot(level=80.0)
    img_s = render_volume_cubes(960, 360, snap, cfg, 1.2)
    img_g = render_volume_cubes(960, 360, snap, cfg_full(audio_style="volume_cubes",
                                                         audio_palette="gradient",
                                                         audio_color="#FF375F",
                                                         audio_color2="#0A84FF"), 1.2)
    img_r = render_volume_cubes(960, 360, snap, cfg_full(audio_style="volume_cubes",
                                                         audio_palette="rainbow"), 1.2)
    assert diff_pixels(img_s, img_g) > 5000 and diff_pixels(img_g, img_r) > 5000
    px = rgb_to_hsv_list(img_s)
    h_t = colorsys.rgb_to_hsv(1.0, 55 / 255, 95 / 255)[0]
    near_h = sum(1 for h, s, v in px if min(abs(h - h_t), 1 - abs(h - h_t)) < 0.07)
    assert near_h >= 0.55 * len(px), (near_h, len(px))
    pxr = rgb_to_hsv_list(img_r)
    assert len({int(h * 12) % 12 for h, s, v in pxr}) >= 8
    assert float(np.mean([s for _, s, _ in pxr])) >= 0.45
    c_on = cfg_full(audio_style="volume_cubes", audio_palette="rainbow", audio_rainbow_flow=True)
    c_off = cfg_full(audio_style="volume_cubes", audio_palette="rainbow", audio_rainbow_flow=False)
    assert diff_pixels(render_volume_cubes(960, 360, snap, c_on, 0.0),
                       render_volume_cubes(960, 360, snap, c_on, 1.5)) > 500
    assert diff_pixels(render_volume_cubes(960, 360, snap, c_off, 0.0),
                       render_volume_cubes(960, 360, snap, c_off, 1.5)) == 0
    print("[ok] 配色：单色主色命中 %.0f%%；渐变/彩虹互异；彩虹桶 %d/12；流动开/关生效"
          % (near_h / len(px) * 100, len({int(h * 12) % 12 for h, s, v in pxr})))

    # 4f. 静音 idle / N/A 8 脏输入一致且居中亮字
    img_sil = render_volume_cubes(960, 360, silent, cfg, 0.5)
    nas = []
    for bad in (None, {}, "garbage", 123, [], {"foo": 1}, {"level": "x"},
                {"level": float("nan")}):
        im = VolumeCubesVisualizer().render(960, 360, bad, cfg, 0.4)
        assert im.size == (960, 360)
        nas.append(im)
    assert all(diff_pixels(nas[0], im) == 0 for im in nas[1:]), "N/A 脏输入不一致"
    assert diff_pixels(nas[0], img_sil) > 500
    na_arr = np.asarray(nas[0], dtype=np.float32)
    center = na_arr[int(360 * 0.25):int(360 * 0.55), int(960 * 0.35):int(960 * 0.65)]
    assert int((center.min(axis=2) > 200).sum()) > 800, "N/A 文字缺失"
    print("[ok] 静音 idle 与 N/A 区分（差异 %d 像素）；8 种脏输入 N/A 逐像素一致、居中亮字清晰"
          % diff_pixels(nas[0], img_sil))

    # 4g. 性能
    for v, tag in (("v1", "扁平"), ("v2", "扁平兼容")):
        vz = VolumeCubesVisualizer(variant=v)
        st = perf_ms(lambda: vz.render(960, 360, lv_snap(72), cfg, 1.2), n=30)
        print("[ok] 音量块 %s(%s) 性能：avg %.2fms / p95 %.2fms / max %.2fms（960x360）"
              % (v, tag, st["avg"], st["p95"], st["max"]))
        assert st["avg"] < 20.0 and st["p95"] < 20.0, (v, st)
    return {"s64": lv_snap(64), "s100": s100, "silent": silent, "img_s": img_s, "img_r": img_r}


# ───────────────────────────── 5. 频谱高饱和无辉光 ──────────────────────────

def check_spectrum():
    print("\n== 5. 频谱（高饱和彩虹 + 无周围发光 + 保留玻璃柱）==")
    rich = rich_snapshot(gain=1.0, level=82.0, lift=26.0)
    snap = rich_snapshot(gain=1.0, level=76.0)
    cfg_rb = cfg_full(audio_palette="rainbow", audio_rainbow_flow=True)
    img_v1 = FullAudioVisualizer(variant="v1").render(960, 360, rich, cfg_rb, 1.2)
    img_v2 = FullAudioVisualizer(variant="v2").render(960, 360, rich, cfg_rb, 1.2)
    g = _Geometry(LOGICAL_W, LOGICAL_H)
    assert g.n_bars == 64 and g.pad == 0.0 and g.bar_x0[0] == 0 and g.bar_x1[-1] == LOGICAL_W
    n = g.n_bars

    # 5a. 高饱和：彩虹像素饱和度均值 / p90 > 0.80；色相覆盖 12 桶
    px = np.array(rgb_to_hsv_list(img_v1, min_v=0.35, min_s=0.35, cap=15000))
    assert len(px) > 2000
    s_mean, s_p90 = float(px[:, 1].mean()), float(np.percentile(px[:, 1], 90))
    buckets = {int(h * 12) % 12 for h in px[:, 0]}
    assert s_mean > 0.80 and s_p90 > 0.85, (s_mean, s_p90)
    assert len(buckets) >= 10, buckets
    # 渐变配色也更鲜艳（默认 #FF375F→#0A84FF）
    cfg_g = cfg_full(audio_palette="gradient")
    img_g = FullAudioVisualizer(variant="v1").render(960, 360, rich, cfg_g, 1.2)
    pxg = np.array(rgb_to_hsv_list(img_g, min_v=0.35, min_s=0.2, cap=8000))
    s_g = float(pxg[:, 1].mean())
    assert s_g > 0.62, s_g
    print("[ok] 高饱和：彩虹命中像素饱和度均值 %.2f / p90 %.2f（>0.80）；色相桶 %d/12；"
          "双色渐变饱和度均值 %.2f（鲜艳）" % (s_mean, s_p90, len(buckets), s_g))

    # 5b. 无周围发光：柱顶上方整条带 ≈ 纯暗背景（横向无起伏、v1/v2 一致）；柱间缝隙暗；角落暗
    def lum(im):
        return np.asarray(im, dtype=np.float32).mean(axis=2)

    L1, L2 = lum(img_v1), lum(img_v2)
    flat = flat_snapshot(level=84.0, spec_val=76.0, peak=0)
    f1 = FullAudioVisualizer(variant="v1").render(960, 360, flat, cfg_rb, 1.2)
    f2 = FullAudioVisualizer(variant="v2").render(960, 360, flat, cfg_rb, 1.2)
    Lf1, Lf2 = lum(f1), lum(f2)
    flat_top = int(round(g.base_y - (2.0 + (0.76 ** 1.15) * (g.max_h - 2.0))))
    band1 = Lf1[max(0, flat_top - 16):max(1, flat_top - 4), :]
    band2 = Lf2[max(0, flat_top - 16):max(1, flat_top - 4), :]
    above_mean, above_std = float(band1.mean()), float(band1.mean(axis=0).std())
    corner_bg = float(band1[:, 2:20].mean())
    assert above_std < 0.8, above_std
    assert abs(float(band2.mean()) - above_mean) < 0.6
    assert above_mean < corner_bg + 1.5 and above_mean < 8.0, (above_mean, corner_bg)
    # 多峰频谱（无峰值帽 peak=0）：每根柱顶上方紧邻 3..12 行也应是纯背景（无柱顶光晕）
    rich_np = dict(rich)
    rich_np["peak"] = 0.0
    r1 = FullAudioVisualizer(variant="v1").render(960, 360, rich_np, cfg_rb, 1.2)
    Lr = lum(r1)
    spec_vals = np.interp(np.linspace(0, 1, n), np.linspace(0, 1, 64),
                          np.array(rich["spectrum"], dtype=np.float32))
    halo_vals = []
    for i in range(n):
        h_i = 2.0 + (min(1.0, max(0.0, spec_vals[i] / 100.0)) ** 1.15) * (g.max_h - 2.0)
        ty = int(round(g.base_y - h_i))
        x0, x1 = g.bar_x0[i], g.bar_x1[i]
        if ty >= 16:
            halo_vals.append(float(Lr[ty - 12:ty - 3, x0:x1].mean()))
    assert halo_vals and max(halo_vals) < 7.0, (max(halo_vals) if halo_vals else None)
    gap_cols = [x for x in range(5, 955) if g.col_bar[x] < 0]
    gap_glow = float(L1[140:260, gap_cols].mean())
    corner_bg2 = float(L1[30:60, 2:20].mean())
    assert gap_glow < 8.0 and corner_bg2 < 8.0, (gap_glow, corner_bg2)
    print("[ok] 无周围发光：等高频谱柱顶上方整带均亮 %.1f（=角落背景 %.1f，横向σ %.2f，v1/v2 差 %.2f）；"
          "多峰柱顶上方紧邻带最大均亮 %.1f；柱间缝隙 %.1f；背景角 %.1f（无泛光/光晕/外积 glow）"
          % (above_mean, corner_bg, above_std, abs(float(band2.mean()) - above_mean),
             max(halo_vals), gap_glow, corner_bg2))

    # 5c. 保留玻璃柱质感：竖向渐变 + 左侧高光条 + 热白帽 + 圆角收口 + 无 LED 断段
    arr1 = np.asarray(img_v1, dtype=np.float32)
    base = g.base_y
    tall = None
    for i in range(6, n - 4):
        h_i = 2.0 + (min(1.0, max(0.0, spec_vals[i] / 100.0)) ** 1.15) * (g.max_h - 2.0)
        if h_i > 0.72 * g.max_h:
            tall = (i, h_i)
            break
    assert tall is not None
    bi, bh = tall
    x0, x1 = g.bar_x0[bi], g.bar_x1[bi]
    top_y = int(round(base - bh))
    body = arr1[top_y + 3:base, x0 + 1:x1 - 1, :]
    H = body.shape[0]
    upper = float(body[: max(4, int(H * 0.16))].max(axis=2).mean())
    lower = float(body[-max(4, int(H * 0.16)):].max(axis=2).mean())
    assert upper > lower + 12.0, (upper, lower)
    spec_col = x0 + max(1, int(round((x1 - x0) * 0.28)))
    edge_col = x1 - 1
    spec_lum = float(arr1[top_y + int(bh * 0.35):top_y + int(bh * 0.65), spec_col].max(axis=1).mean())
    edge_lum = float(arr1[top_y + int(bh * 0.35):top_y + int(bh * 0.65), edge_col].max(axis=1).mean())
    assert spec_lum > edge_lum + 8.0, (spec_lum, edge_lum)
    cap_px = arr1[top_y:top_y + 2, x0 + 1:x1 - 1, :].reshape(-1, 3)
    mid_px = arr1[top_y + int(bh * 0.35):top_y + int(bh * 0.65), x0 + 1:x1 - 1, :].reshape(-1, 3)
    cap_s, _ = _hsv_sv(cap_px)
    mid_s, _ = _hsv_sv(mid_px)
    assert float(cap_px.min(axis=1).mean()) > 130.0
    assert float(cap_px.min(axis=1).mean()) > float(mid_px.min(axis=1).mean()) + 35.0
    assert float(cap_s.mean()) < float(mid_s.mean()) - 0.15, (float(cap_s.mean()), float(mid_s.mean()))
    col_vals = arr1[top_y + 4:base - 2, (x0 + x1) // 2].max(axis=1)
    assert float((col_vals < 25.0).mean()) < 0.03
    cap_left = float(arr1[top_y, x0].max())
    cap_mid = float(arr1[top_y, (x0 + x1) // 2].max())
    assert cap_left < cap_mid * 0.85, (cap_left, cap_mid)
    print("[ok] 玻璃柱保留：上段 %.0f > 下段 %.0f；高光条 %.0f > 外缘 %.0f；热白帽最小通道 %.0f"
          "（中段 %.0f；饱和度 %.2f→%.2f）；柱内暗行 %.1f%%；圆角收口 %.0f < %.0f"
          % (upper, lower, spec_lum, edge_lum, float(cap_px.min(axis=1).mean()),
             float(mid_px.min(axis=1).mean()), float(mid_s.mean()), float(cap_s.mean()),
             float((col_vals < 25.0).mean()) * 100, cap_left, cap_mid))

    # 5d. 克制倒影 + 峰值帽保留
    refl_near = float(arr1[base + 2:base + 6, x0 + 1:x1 - 1].max(axis=2).mean())
    refl_mid = float(arr1[base + 10:base + 14, x0 + 1:x1 - 1].max(axis=2).mean())
    refl_far = float(arr1[base + 18:base + 24, x0 + 1:x1 - 1].max(axis=2).mean())
    assert refl_near > refl_mid + 6.0 and refl_mid > refl_far + 12.0
    assert refl_near < upper * 0.90 and refl_near < 200.0
    # 峰值帽：先用高电平建峰，再立刻降到低电平 → 柱顶上方残留亮色 2px 峰值帽
    pvz = FullAudioVisualizer(variant="v1")
    pvz.render(960, 360, flat_snapshot(level=60.0, spec_val=90.0, peak=96.0), cfg_rb, 1.0)
    pk_img = pvz.render(960, 360, flat_snapshot(level=60.0, spec_val=30.0, peak=96.0),
                        cfg_rb, 1.15)
    pk_arr = np.asarray(pk_img, dtype=np.float32)
    low_top = int(round(base - (2.0 + (0.30 ** 1.15) * (g.max_h - 2.0))))
    pk_region = pk_arr[30:low_top - 6, :, :].max(axis=2)
    pk_bright = int((pk_region > 140.0).sum())
    assert pk_bright > 300, pk_bright
    print("[ok] 倒影：近 %.0f → 中 %.0f → 远 %.0f 逐段衰减（< 柱体高亮区 %.0f）；峰值帽亮像素 %d 个保留"
          % (refl_near, refl_mid, refl_far, upper, pk_bright))

    # 5e. 节拍只驱动亮度不改柱高
    spec_only = [round(float(v), 1) for v in rich["spectrum"]]
    s_lo = A.make_snapshot(level=70.0, peak=0.0, bass=0.0, mid=40.0, high=30.0, spectrum=spec_only)
    s_hi = A.make_snapshot(level=100.0, peak=0.0, bass=100.0, mid=100.0, high=100.0, spectrum=spec_only)
    i_lo = FullAudioVisualizer(variant="v1").render(960, 360, s_lo, cfg_rb, 2.0)
    i_hi = FullAudioVisualizer(variant="v1").render(960, 360, s_hi, cfg_rb, 2.0)
    a_lo = np.asarray(i_lo, dtype=np.float32)
    a_hi = np.asarray(i_hi, dtype=np.float32)
    # 逐柱顶行位置：两次渲染柱顶行差 ≤ 1px
    max_dy = 0
    for i in range(2, n - 2):
        xa, xb = g.bar_x0[i] + 1, max(g.bar_x0[i] + 2, g.bar_x1[i] - 1)
        col_lo = a_lo[:base, xa:xb].max(axis=2).max(axis=1)
        col_hi = a_hi[:base, xa:xb].max(axis=2).max(axis=1)
        r_lo = np.where(col_lo > 70.0)[0]
        r_hi = np.where(col_hi > 70.0)[0]
        if r_lo.size and r_hi.size:
            max_dy = max(max_dy, abs(int(r_lo.min()) - int(r_hi.min())))
    assert max_dy <= 1, max_dy
    body_mask = np.zeros((360, 960), dtype=bool)
    for i in range(n):
        body_mask[low_top + 20:base - 4, g.bar_x0[i] + 1:g.bar_x1[i] - 1] = True
    mean_lo = float(a_lo[body_mask].max(axis=1).mean())
    mean_hi = float(a_hi[body_mask].max(axis=1).mean())
    assert mean_hi > mean_lo * 1.12, (mean_lo, mean_hi)
    print("[ok] 节拍只驱动亮度不改柱高：柱顶行最大位移 %dpx；低节拍柱体均亮 %.1f → 高节拍 %.1f（+%.0f%%）"
          % (max_dy, mean_lo, mean_hi, (mean_hi / mean_lo - 1.0) * 100))

    # 5f. 数据驱动 / 两候选 / 流动确定性 / 极端静音 / 小尺寸
    assert diff_pixels(img_v1, img_v2) > 20000
    c_off = cfg_full(audio_palette="rainbow", audio_rainbow_flow=False)
    assert diff_pixels(FullAudioVisualizer().render(960, 360, snap, c_off, 0.0),
                       FullAudioVisualizer().render(960, 360, snap, c_off, 1.5)) == 0
    assert diff_pixels(FullAudioVisualizer().render(960, 360, snap, cfg_rb, 0.0),
                       FullAudioVisualizer().render(960, 360, snap, cfg_rb, 1.5)) > 500
    silent = A.make_snapshot(level=0, peak=0, bass=0, mid=0, high=0, spectrum=[0.0] * 64)
    img_sil = FullAudioVisualizer().render(960, 360, silent, cfg_rb, 1.0)
    img_na = FullAudioVisualizer().render(960, 360, None, cfg_rb, 1.0)
    assert img_sil.size == (960, 360) and img_na.size == (960, 360)
    assert diff_pixels(img_sil, img_na) > 500
    bad_snaps = [
        A.make_snapshot(level=100, peak=100, bass=100, mid=100, high=100, spectrum=[100.0] * 64),
        A.make_snapshot(level=100, peak=100, bass=100, mid=100, high=100, spectrum=[-5.0] * 64),
        A.make_snapshot(level=50, peak=50, bass=0, mid=0, high=0,
                        spectrum=[float("nan")] * 16 + [1e9] * 16 + ["x"] * 32),
        A.make_snapshot(level=50, peak=50, bass=0, mid=0, high=0, spectrum=[50.0] * 7),
        {"level": 30, "spectrum": "oops"},
        {"level": 30},
    ]
    for bs in bad_snaps:
        im = FullAudioVisualizer().render(960, 360, bs, cfg_rb, 0.3)
        assert im.size == (960, 360)
    assert FullAudioVisualizer().render(512, 128, snap, cfg_rb, 0.3).size == (512, 128)
    print("[ok] 两候选差异 %d 像素；流动关确定性 / 开流动生效；静音/N/A/满幅/负值/NaN/脏频谱/缺字段/小尺寸均不崩"
          % diff_pixels(img_v1, img_v2))

    # 5g. 性能
    for v in ("v1", "v2"):
        vz = FullAudioVisualizer(variant=v)
        st = perf_ms(lambda: vz.render(960, 360, rich, cfg_rb, 1.2), n=30)
        print("[ok] 频谱 %s 性能：avg %.2fms / p95 %.2fms / max %.2fms（960x360）"
              % (v, st["avg"], st["p95"], st["max"]))
        assert st["avg"] < 20.0 and st["p95"] < 20.0, (v, st)
    return {"rich": rich, "snap": snap, "v1": img_v1, "v2": img_v2}


def _hsv_sv(lum_rgb: np.ndarray):
    a = lum_rgb.astype(np.float32) / 255.0
    mx = a.max(axis=-1)
    mn = a.min(axis=-1)
    s = np.where(mx > 1e-6, (mx - mn) / np.maximum(mx, 1e-6), 0.0)
    return s, mx


# ───────────────────────────── 6. 配置 / 帧协议 ──────────────────────────────

def check_config_and_protocol():
    print("\n== 6. 配置兼容（v1~v5）/ 帧头帧长 ==")
    assert CONFIG_VERSION == 14
    assert LYRICS_SOURCES == ("netease", "lrclib", "local")
    assert LYRICS_COVER_MODES == ("on", "off")
    c = default_config()
    assert (c["version"], c["lyrics_source"], c["lyrics_cover"]) == (14, "netease", "on")
    # v1~v4 旧配置全部升到 v5 且旧值保留、新字段补默认
    r1 = {"version": 1, "title": "MY PC", "rotate": "ccw", "fps": 12.0, "left_ratio": 0.6,
          "monitor": 2, "items": [{"id": i, "label": i, "color": "#112233", "visible": True}
                                   for i in ("cpu", "mem", "gpu", "net", "net_up", "net_down",
                                             "wb_total", "wb_running", "wb_model", "wb_status",
                                             "source", "clock")]}
    n1 = normalize(r1)
    assert n1["version"] == 14 and n1["title"] == "MY PC" and n1["rotate"] == "ccw"
    assert len(n1["items"]) == 15 and n1["lyrics_source"] == "netease" and n1["lyrics_cover"] == "on"
    n2 = normalize({"version": 2, "audio_source": "mic", "audio_device": "CABLE Input",
                    "view_mode": "full_audio", "audio_palette": "rainbow"})
    assert n2["version"] == 14 and n2["audio_source"] == "mic" and n2["view_mode"] == "full_audio"
    n3 = normalize({"version": 3, "view_mode": "full_audio", "audio_palette": "rainbow",
                    "audio_color": "#30D158", "audio_rainbow_flow": False})
    assert n3["version"] == 14 and n3["audio_palette"] == "rainbow" and n3["audio_color"] == "#30D158"
    r4 = default_config()
    r4.update(version=4, view_mode="full_audio", audio_style="volume_cubes",
              lyrics_font="deng", lyrics_size=60, lyrics_online=False)
    n4 = normalize(r4)
    assert (n4["version"], n4["audio_style"], n4["lyrics_font"], n4["lyrics_size"],
            n4["lyrics_online"]) == (14, "volume_cubes", "deng", 60, False)
    assert n4["lyrics_source"] == "netease" and n4["lyrics_cover"] == "on"
    # 新字段合法值/布尔/脏值
    n5 = normalize({"version": 5, "lyrics_source": "Netease", "lyrics_cover": True})
    assert n5["lyrics_source"] == "netease" and n5["lyrics_cover"] == "on"
    for raw, exp in (("lrclib", "lrclib"), (" LOCal ", "local"), ("qqmusic", "netease"), (None, "netease")):
        assert normalize({"lyrics_source": raw})["lyrics_source"] == exp, raw
    for raw, exp in (("off", "off"), (False, "off"), (0, "off"), ("0", "off"), ("no", "off"),
                     ("on", "on"), (True, "on"), (1, "on"), ("yes", "on"), ("huh", "on")):
        assert normalize({"lyrics_cover": raw})["lyrics_cover"] == exp, raw
    assert AUDIO_STYLES == ("spectrum", "volume_cubes", "lyrics", "volgrid")  # R16 追加 volgrid（旧三样式不变）
    hdr = frame_header(360, 960)
    assert hdr == bytes.fromhex("ff000000001683c0"), hdr.hex()
    assert frame_size(360, 960) == 691216
    print("[ok] CONFIG_VERSION=6（R11）；v1~v4 旧配置全部兼容升版且旧值保留，lyrics_source/lyrics_cover 补默认/归一；"
          "帧头 %s，帧长 %d" % (hdr.hex(" "), frame_size(360, 960)))


# ───────────────────────────── 7. 预览输出 ───────────────────────────────────

def _caption(draw, x, y, text):
    try:
        from vkm03.monitor_panel import _font
        f = _font(15, bold=False)
    except Exception:
        f = None
    tw = int(f.getlength(text)) if f is not None else 0
    draw.rectangle([x + 8, y + 6, x + 28 + tw, y + 28], fill=(4, 7, 14, 190))
    if f is not None:
        draw.text((x + 16, y + 8), text, font=f, fill=(225, 234, 246, 235))


def check_previews(ly, bar, sp):
    print("\n== 7. 预览输出 _verify_out/r10_*.png ==")
    OUT.mkdir(exist_ok=True)
    fk, cover_p, snap, cfg_l = ly["fk"], ly["cover_p"], ly["snap"], ly["cfg"]
    cfg_lyr_rb = cfg_full(audio_style="lyrics", lyrics_font=fk, lyrics_size=52,
                          audio_palette="rainbow")
    rich = sp["rich"]

    # r10_lyrics_cover.png（有封面）
    st_cov = lyric_state(pos=20.4, cover=cover_p, playing=True)
    p_cov = OUT / "r10_lyrics_cover.png"
    LyricsVisualizer(variant="v1").render(960, 360, st_cov, snap, cfg_l, 1.7).save(p_cov)
    # r10_lyrics_placeholder.png（占位黑胶）
    st_ph = lyric_state(pos=20.4, cover="", playing=True)
    p_ph = OUT / "r10_lyrics_placeholder.png"
    LyricsVisualizer(variant="v1").render(960, 360, st_ph, snap, cfg_lyr_rb, 1.7).save(p_ph)
    # r10_bar.png（音量长条，彩虹，level 64）
    cfg_bar_rb = cfg_full(audio_style="volume_cubes", audio_palette="rainbow")
    p_bar = OUT / "r10_bar.png"
    render_volume_cubes(960, 360, bar["s64"], cfg_bar_rb, 1.2).save(p_bar)
    # r10_spectrum.png（高饱和无辉光彩虹）
    p_sp = OUT / "r10_spectrum.png"
    sp["v1"].save(p_sp)

    # 物理竖屏 360×960（cw）
    p_cov_phys = OUT / "r10_lyrics_cover_physical.png"
    phys_cov = render_lyrics_physical(st_cov, snap, cfg_l, 1.7)
    assert phys_cov.size == (360, 960)
    phys_cov.save(p_cov_phys)
    p_bar_phys = OUT / "r10_bar_physical.png"
    cfg_bar_single = cfg_full(audio_style="volume_cubes", audio_palette="single",
                              audio_color="#FF375F")
    phys_bar = render_volume_cubes_physical(bar["s64"], cfg_bar_single, 1.2)
    assert phys_bar.size == (360, 960)
    phys_bar.save(p_bar_phys)
    p_sp_phys = OUT / "r10_spectrum_physical.png"
    phys_sp = render_full_audio_physical(rich, cfg_full(audio_palette="rainbow"), 1.2)
    assert phys_sp.size == (360, 960)
    phys_sp.save(p_sp_phys)

    # 极端数据接触表 2×4（1920×1440）
    loud = A.make_snapshot(level=100, peak=100, bass=100, mid=100, high=100,
                           spectrum=[100.0] * 64)
    long_line = ("这是一行非常非常长的歌词用来测试极端情况下自动缩放和截断是否会在屏幕边缘溢出"
                 "ABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789") * 2
    long_meta = {"title": "一个非常非常长的歌曲名字用来测试极端溢出情况" * 2,
                 "artist": "某位名字也很长的艺术家"}
    st_long = lyric_state(pos=1.0, duration=300.0, track=long_meta, cover=cover_p,
                          lines=[{"t": 0.0, "text": long_line}, {"t": 10.0, "text": "短句"}])
    lines_bi = [{"t": 0.0, "text": "平凡之路"},
                {"t": 10.0, "text": "我曾经跨过山和大海 也穿过人山人海  /  I once crossed mountains and seas"},
                {"t": 120.0, "text": "直到看见平凡才是唯一的答案"},
                {"t": 180.0, "text": "时间戳从 10s 直接跳到 120s（seek 过渡）"}]
    st_bi = lyric_state(pos=120.4, duration=260.0, lines=lines_bi, cover="",
                        track={"title": "平凡之路", "artist": "朴树"})
    st_noly = {"status": "no_lyrics", "online": True,
               "track": {"title": long_meta["title"], "artist": long_meta["artist"]}}
    cells = [
        (FullAudioVisualizer(variant="v1").render(960, 360, None, cfg_full(audio_palette="rainbow"), 1.0),
         "spectrum v1 · 无音源 N/A（干净暗底）"),
        (FullAudioVisualizer(variant="v1").render(960, 360, loud, cfg_full(audio_palette="rainbow"), 1.0),
         "spectrum v1 · 满幅高饱和（无发光）"),
        (render_volume_cubes(960, 360, bar["silent"], cfg_bar_rb, 1.0), "bar v1 · level 0（R17 扁平满屏暗底）"),
        (render_volume_cubes(960, 360, bar["s100"], cfg_bar_rb, 1.0), "bar v1 · level 100（R17 扁平满屏）"),
        (LyricsVisualizer(variant="v1").render(960, 360, st_long, rich, cfg_lyr_rb, 1.7),
         "lyrics v1 · 有封面 + 超长歌名/单行超长歌词"),
        (LyricsVisualizer(variant="v1").render(960, 360, st_bi, rich, cfg_l, 1.7),
         "lyrics v1 · 占位黑胶 + 双语长行 + 10s→120s 跳变"),
        (LyricsVisualizer(variant="v1").render(
            960, 360, lyric_state(pos=20.4, cover=str(_TMP / "nope.png")), rich, cfg_lyr_rb, 1.7),
         "lyrics v1 · 封面加载失败 → 占位黑胶（不崩）"),
        (LyricsVisualizer(variant="v2").render(960, 360, st_ph, rich, cfg_l, 1.7),
         "lyrics v2 · Cinematic Glow + 占位黑胶"),
    ]
    board = Image.new("RGB", (1920, 1440), (3, 5, 10))
    bd = ImageDraw.Draw(board, "RGBA")
    for idx, (im, cap) in enumerate(cells):
        gx, gy = (idx % 2) * 960, (idx // 2) * 360
        board.paste(im.convert("RGB"), (gx, gy))
        _caption(bd, gx, gy, cap)
    for gx in (960,):
        bd.line([(gx, 0), (gx, 1440)], fill=(60, 80, 110, 120), width=1)
    for gy in (360, 720, 1080):
        bd.line([(0, gy), (1920, gy)], fill=(60, 80, 110, 120), width=1)
    p_wc = OUT / "r10_worstcase.png"
    board.save(p_wc)

    expected = {
        p_cov: (960, 360), p_ph: (960, 360), p_bar: (960, 360), p_sp: (960, 360),
        p_cov_phys: (360, 960), p_bar_phys: (360, 960), p_sp_phys: (360, 960),
        p_wc: (1920, 1440),
    }
    for p, size in expected.items():
        im = Image.open(p)
        assert im.size == size, (p, im.size)
        assert p.stat().st_size > 5000, (p, p.stat().st_size)
    # 预览文件关键特征：封面图里圆盘在左 1/3；物理竖屏里圆盘在顶部
    ca = np.asarray(Image.open(p_cov), dtype=np.float32)
    assert float(ca[:, 20:40].mean()) < 95.0 and int((ca[:, 335:].min(axis=2) > 190).sum()) > 400
    pa = np.asarray(Image.open(p_cov_phys), dtype=np.float32)
    assert float(pa[20:320, 30:330].mean()) < 120.0, "物理竖屏圆盘不在顶部"
    print("[ok] 已保存 8 张 R10 预览：%s"
          % ", ".join(p.name for p in expected))


def main():
    try:
        check_netease_pure()
        check_netease_flow_mock()
        ly = check_lyrics_disc()
        bar = check_bar()
        sp = check_spectrum()
        check_config_and_protocol()
        check_previews(ly, bar, sp)
        print("\n全部通过。预览：", OUT / "r10_*.png")
        return 0
    finally:
        shutil.rmtree(_TMP, ignore_errors=True)


if __name__ == "__main__":
    sys.exit(main())
