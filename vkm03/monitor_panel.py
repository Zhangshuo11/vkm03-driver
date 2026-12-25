"""监控面板：采集系统资源 + WorkBuddy 状态 + 拾音灯，绘制 960x360 逻辑横屏画布。

R4：iOS 风格真毛玻璃 UI —— 桌面图延伸到面板背后高斯模糊，叠半透明暗遮罩，
再在上面画圆角玻璃卡片（细高光描边、分层留白）、SF 风格层级文字、彩色状态灯。
性能：模糊背景（build_backdrop）与面板内容（draw_panel）分离：
      - 高斯模糊 + 玻璃卡片由上层按 --refresh 低频缓存；
      - 面板文字/图形内容很便宜（~6ms），R6 拾音灯可见时每帧重绘以让电平条实时跳动。
R6：配置驱动新增拾音灯渲染（LED 段式电平表 audio_meter / 三频段条 audio_bars /
    单频段条 audio_band），颜色取 item.color；音频数据取 m["audio"]，缺失显示 N/A。

设计原则：**任何数据源取不到都降级为 N/A，绝不抛异常中断推帧**。
系统资源用 psutil；GPU 优先 nvidia-smi；WorkBuddy 状态只读 SQLite
（C:/Users/shuo/.workbuddy-ai/workbuddy.db 的 sessions 表）；音频由 vkm03.audio
后台线程采集后注入 metrics["audio"]。

MIT License.
"""

from __future__ import annotations

import os
import sqlite3
import subprocess
import time

from PIL import Image, ImageDraw, ImageEnhance, ImageFilter, ImageFont

from .capture import fit_to_panel

DB_PATH = r"C:/Users/shuo/.workbuddy-ai/workbuddy.db"
LOGICAL_W, LOGICAL_H = 960, 360   # 逻辑横屏画布（旋转后映射到物理 360x960）
BLUR_RADIUS = 16                  # 高斯模糊半径（R4 增强：10→16，虚化更明显）
VEIL_ALPHA = 110                  # 暗遮罩 alpha（R4 增强：150→110，43% 让桌面色透出）
SAT_BOOST = 1.45                  # 虚化底加饱和，让透出的颜色更鲜活
BRIGHT_BOOST = 1.08               # 虚化底轻微提亮（不过曝，保文字对比）

FONT_UI = r"C:/Windows/Fonts/msyh.ttc"        # 微软雅黑（SF 风格近似 Sans）
FONT_UI_BOLD = r"C:/Windows/Fonts/msyhbd.ttc"
FONT_MONO = r"C:/Windows/Fonts/consolab.ttf"  # 等宽数字（Consolas Bold）
FONT_CANDIDATES = (FONT_UI, r"C:/Windows/Fonts/simhei.ttf", FONT_UI_BOLD)

# 苹果系统配色（#0A84FF 蓝 / #30D158 绿 / #FF9F0A 橙 / #FF453A 红 / #BF5AF2 紫）
IOS_BLUE = (10, 132, 255)
IOS_GREEN = (48, 209, 88)
IOS_ORANGE = (255, 159, 10)
IOS_RED = (255, 69, 58)
IOS_PURPLE = (191, 90, 242)
IOS_YELLOW = (255, 214, 10)
# R4 配色收敛（用户真机反馈"颜色太花"）：文字只用两种颜色，层级靠字号区分：
#   主文字/标题/数值：亮白 ；次级文字/标签/小节标题/底部状态：统一柔和浅蓝
IOS_TEXT = (245, 247, 250)      # 主文字/标题/数值：亮白
IOS_SECONDARY = (150, 200, 255) # 所有次级文字：统一浅蓝（单一冷色，不用彩虹色）
# 兼容旧名（全部指向这两色，不再有浅青/浅橙/浅紫）
IOS_LABEL = IOS_SECONDARY
IOS_TAG = IOS_SECONDARY
IOS_META = IOS_SECONDARY
IOS_MODEL = IOS_SECONDARY
IOS_DIM = IOS_SECONDARY

# 兼容旧代码引用的常量
BG = (16, 20, 28)
HEADER = (28, 36, 50)
CARD = (26, 33, 45)
LINE = (62, 78, 100)
TEXT = IOS_TEXT
DIM = IOS_DIM
ACCENT = IOS_BLUE
GREEN = IOS_GREEN
YELLOW = IOS_YELLOW
RED = IOS_RED

BAR_TRACK = (58, 66, 82)          # 进度条/电平表空槽底色
AUDIO_SEGMENTS = 22               # 音量 LED 电平表段数
AUDIO_BAND_NAMES = ("低", "中", "高")
AUDIO_BAND_KEYS = ("bass", "mid", "high")


def _font(size: int, bold: bool = False, mono: bool = False) -> ImageFont.FreeTypeFont:
    """加载字体：mono 用等宽 Consolas，否则 UI Sans，失败逐级回退。"""
    if mono:
        for p in (FONT_MONO, r"C:/Windows/Fonts/consola.ttf"):
            try:
                return ImageFont.truetype(p, size)
            except Exception:
                continue
    order = (FONT_UI_BOLD, FONT_UI, r"C:/Windows/Fonts/simhei.ttf") if bold else FONT_CANDIDATES
    for path in order:
        try:
            return ImageFont.truetype(path, size)
        except Exception:
            continue
    return ImageFont.load_default()  # type: ignore[return-value]


def _fmt_rate(v: float | None) -> str:
    if v is None:
        return "N/A"
    if v < 1024:
        return "%.0f B/s" % v
    if v < 1024 * 1024:
        return "%.1f KB/s" % (v / 1024)
    return "%.2f MB/s" % (v / 1024 / 1024)


class MetricsCollector:
    """系统 + WorkBuddy + 音频指标采集器，全部失败安全。"""

    def __init__(self, db_path: str = DB_PATH, audio=None):
        self.db_path = db_path
        self.audio = audio          # R6：vkm03.audio.AudioMonitor（可选）
        self._psutil = None
        self._prev_net = None
        self._prev_t = 0.0
        self._gpu = "N/A"
        self._gpu_at = 0.0
        try:
            import psutil
            self._psutil = psutil
            psutil.cpu_percent(interval=None)  # 预热，避免首帧恒为 0
        except Exception:
            self._psutil = None

    def _audio_snapshot(self):
        """读取音频快照；未接音频或异常一律 None（面板显示 N/A）。"""
        if self.audio is None:
            return None
        try:
            snap = self.audio.snapshot()
            return dict(snap) if isinstance(snap, dict) else None
        except Exception:
            return None

    def collect(self) -> dict:
        m = {
            "cpu": None, "mem": None, "gpu": "N/A",
            "up": None, "down": None,
            "wb_total": None, "wb_running": None, "wb_model": "N/A",
            "psutil_ok": self._psutil is not None,
            "db_ok": False,
            "audio": self._audio_snapshot(),
            "ts": time.strftime("%H:%M:%S"),
        }
        if self._psutil is not None:
            try:
                m["cpu"] = round(self._psutil.cpu_percent(interval=None), 1)
            except Exception:
                pass
            try:
                m["mem"] = round(self._psutil.virtual_memory().percent, 1)
            except Exception:
                pass
            try:
                io = self._psutil.net_io_counters()
                now = time.monotonic()
                if self._prev_net is not None and now > self._prev_t:
                    dt = now - self._prev_t
                    m["up"] = max(0.0, (io.bytes_sent - self._prev_net.bytes_sent) / dt)
                    m["down"] = max(0.0, (io.bytes_recv - self._prev_net.bytes_recv) / dt)
                self._prev_net, self._prev_t = io, now
            except Exception:
                pass

        # GPU：nvidia-smi，2 秒缓存，失败保持 N/A
        now = time.monotonic()
        if now - self._gpu_at >= 2.0:
            self._gpu_at = now
            try:
                flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
                r = subprocess.run(
                    ["nvidia-smi", "--query-gpu=utilization.gpu",
                     "--format=csv,noheader,nounits"],
                    capture_output=True, text=True, timeout=1.5,
                    creationflags=flags)
                if r.returncode == 0 and r.stdout.strip():
                    self._gpu = int(float(r.stdout.strip().splitlines()[0].strip()))
            except Exception:
                pass
        m["gpu"] = self._gpu

        m["wb_total"], m["wb_running"], m["wb_model"], m["db_ok"] = self._read_workbuddy()
        return m

    def _read_workbuddy(self):
        """只读 sessions 表：总数 / 运行中(active+working) / 最近模型。"""
        try:
            if not os.path.exists(self.db_path):
                return None, None, "N/A", False
            con = sqlite3.connect("file:" + self.db_path + "?mode=ro",
                                  uri=True, timeout=1.0)
            cur = con.cursor()
            cur.execute(
                "SELECT status, COUNT(*) FROM sessions "
                "WHERE deleted_at IS NULL OR deleted_at=0 GROUP BY status")
            counts = dict(cur.fetchall())
            cur.execute(
                "SELECT model FROM sessions WHERE model IS NOT NULL AND model<>'' "
                "AND (deleted_at IS NULL OR deleted_at=0) "
                "ORDER BY updated_at DESC LIMIT 1")
            row = cur.fetchone()
            con.close()
            total = sum(counts.values())
            running = counts.get("active", 0) + counts.get("working", 0)
            model = (row[0] if row else "N/A") or "N/A"
            return total, running, model, True
        except Exception:
            return None, None, "N/A", False


def _level_color(v) -> tuple[int, int, int]:
    """正常绿、偏高黄、过高红；取不到数据用 DIM。"""
    if v is None:
        return IOS_DIM
    try:
        f = float(v)
    except (TypeError, ValueError):
        return IOS_DIM
    if f >= 85:
        return IOS_RED
    if f >= 65:
        return IOS_YELLOW
    return IOS_GREEN


def _cover(img: Image.Image, width: int, height: int) -> Image.Image:
    """把桌面图裁切铺满到面板区域（cover，保持比例不变形）。"""
    sw, sh = img.size
    scale = max(width / sw, height / sh)
    nw, nh = max(width, int(sw * scale)), max(height, int(sh * scale))
    resized = img.resize((nw, nh), Image.BILINEAR)
    left = (nw - width) // 2
    top = (nh - height) // 2
    return resized.crop((left, top, left + width, top + height))


def _fmt_num(v) -> str:
    if v is None:
        return "N/A"
    return "%s%%" % v


def _ellipsis(d: ImageDraw.ImageDraw, txt: str, font, maxw: float) -> str:
    """按像素宽度截断文字并加省略号。"""
    txt = str(txt)
    if maxw <= 8:
        return ""
    if d.textlength(txt, font=font) <= maxw:
        return txt
    while txt and d.textlength(txt + "…", font=font) > maxw:
        txt = txt[:-1]
    return (txt + "…") if txt else "…"


def _audio_snap(m: dict) -> dict | None:
    """从 metrics 取音频快照；缺失/非法一律 None。"""
    snap = m.get("audio") if isinstance(m, dict) else None
    return snap if isinstance(snap, dict) else None


def _audio_value(snap: dict | None, key: str):
    if snap is None:
        return None
    try:
        v = float(snap.get(key))
    except (TypeError, ValueError):
        return None
    if v != v:  # NaN
        return None
    return max(0.0, min(100.0, v))


def _item_text(it: dict, m: dict) -> str:
    """把监控项映射为显示值文本。"""
    iid = it["id"]
    if iid == "wb_model":
        return str(m.get("wb_model") or "N/A")
    if iid == "wb_status":
        return "已连接" if m.get("db_ok") else "不可用"
    if iid == "source":
        return "CPU:%s DB:%s" % ("OK" if m.get("psutil_ok") else "N/A",
                                 "OK" if m.get("db_ok") else "N/A")
    if iid == "clock":
        return str(m.get("ts") or "")
    if iid in ("net_up", "net_down"):
        return _fmt_rate(m.get("up") if iid == "net_up" else m.get("down"))
    if iid == "audio_level":
        v = _audio_value(_audio_snap(m), "level")
        return "N/A" if v is None else "%d" % int(round(v))
    if iid == "audio_bass":
        v = _audio_value(_audio_snap(m), "bass")
        return "N/A" if v is None else "%d" % int(round(v))
    if iid == "audio_bands":
        snap = _audio_snap(m)
        if snap is None:
            return "N/A"
        vals = [_audio_value(snap, k) for k in AUDIO_BAND_KEYS]
        if any(v is None for v in vals):
            return "N/A"
        return " ".join("%d" % int(round(v)) for v in vals)  # type: ignore[arg-type]
    return str(_item_value(it, m))


def _item_value(it: dict, m: dict):
    iid = it["id"]
    if iid in ("cpu", "mem", "gpu"):
        return m.get(iid)
    if iid == "net_up":
        return m.get("up")
    if iid == "net_down":
        return m.get("down")
    if iid == "wb_total":
        return m.get("wb_total")
    if iid == "wb_running":
        return m.get("wb_running")
    if iid == "audio_level":
        return _audio_value(_audio_snap(m), "level")
    if iid == "audio_bass":
        return _audio_value(_audio_snap(m), "bass")
    return None


def _layout_boxes(width: int, height: int, cfg: dict):
    """面板三区卡片几何与可见项（backdrop 与内容绘制共用）。"""
    from .config import visible_items
    pad = 8
    body_items = visible_items(cfg, "body")
    footer_items = visible_items(cfg, "footer")
    header_box = [pad, 8, width - pad, 42]
    body_top = 46
    if footer_items:
        foot_box = [pad, height - 42, width - pad, height - 8]
        body_bottom = height - 48
    else:
        foot_box = None
        body_bottom = height - 8
    body_box = [pad, body_top, width - pad, body_bottom]
    return {
        "pad": pad, "header_box": header_box, "body_box": body_box,
        "foot_box": foot_box, "body_top": body_top,
        "body_bottom": body_bottom, "body_items": body_items,
        "footer_items": footer_items,
    }


def build_backdrop(width: int, height: int,
                   desktop_bg: Image.Image | None = None,
                   config: dict | None = None) -> Image.Image:
    """构建面板底图：桌面虚化 + 半透明暗遮罩 + 深色半透明玻璃卡片（无文字）。

    R6 起与内容绘制分离：底图含高斯模糊，按 --refresh 低频重算缓存；
    每帧只需在底图副本上重画文字/电平条（draw_panel(..., _backdrop=底图)）。
    """
    from .config import normalize, default_config
    cfg = normalize(config) if config is not None else default_config()

    # 1) 虚化底：桌面铺满面板区 -> 高斯模糊 -> 加饱和/提亮 -> 半透明暗遮罩
    # R4 增强参数（veil 110 / 饱和 1.45 / 提亮 1.08 / blur 16）保持不变。
    if desktop_bg is not None:
        try:
            base = _cover(desktop_bg.convert("RGB"), width, height)
            base = base.filter(ImageFilter.GaussianBlur(radius=BLUR_RADIUS))
            base = ImageEnhance.Color(base).enhance(SAT_BOOST)
            base = ImageEnhance.Brightness(base).enhance(BRIGHT_BOOST)
        except Exception:
            base = Image.new("RGB", (width, height), BG)
    else:
        base = Image.new("RGB", (width, height), (18, 24, 40))
    veil = Image.new("RGBA", (width, height), (8, 12, 22, VEIL_ALPHA))
    img = Image.alpha_composite(base.convert("RGBA"), veil).convert("RGB")

    # 2) 玻璃卡片层：整块深色半透明玻璃 (8,12,22,110) + 白色高光描边
    geo = _layout_boxes(width, height, cfg)
    glass = Image.new("RGBA", (width, height), (0, 0, 0, 0))
    gd = ImageDraw.Draw(glass)

    def card(box, fill_alpha=110, outline_alpha=128):
        if box[2] <= box[0] or box[3] <= box[1]:
            return
        gd.rounded_rectangle(box, radius=14,
                             fill=(8, 12, 22, fill_alpha),
                             outline=(255, 255, 255, outline_alpha), width=1)

    card(geo["header_box"])
    if geo["body_items"]:
        card(geo["body_box"])
    if geo["foot_box"] is not None:
        card(geo["foot_box"])
    return Image.alpha_composite(img.convert("RGBA"), glass).convert("RGB")


# 监控行期望高度（缩放前）；section 分组标题固定高度不参与缩放
DESIRED_HEIGHTS = {"gauge": 25, "rate": 19, "rate_up": 18, "rate_down": 18,
                   "text": 18, "count_pair": 38, "count_single": 26,
                   "section": 18, "audio_meter": 33, "audio_bars": 20,
                   "audio_band": 19}


def compute_layout(width: int, height: int, config: dict | None = None) -> dict:
    """计算面板主体行布局（几何、类型、y0/y1、缩放比），绘制与离线校验共用。

    规则：分组标题固定 18px 不缩放；监控行在可用高度内等比缩放（内容少时
    最多舒展到 1.18）。R6 密集模式：带分组标题会挤到缩放 < 0.92（字压行）时，
    自动省略分组标题行，保证最多 15 项全开时仍以正常字号、无重叠排下。
    """
    from .config import normalize, default_config
    cfg = normalize(config) if config is not None else default_config()
    geo = _layout_boxes(width, height, cfg)
    body_items = geo["body_items"]
    body_top, body_bottom = geo["body_top"], geo["body_bottom"]
    D = DESIRED_HEIGHTS

    def _pack(include_sections: bool) -> list[dict]:
        rows: list[dict] = []
        last_section = None
        i = 0
        while i < len(body_items):
            it = body_items[i]
            sec = it["section"]
            if include_sections and sec and sec != last_section:
                rows.append({"type": "section", "text": sec, "h": D["section"]})
                last_section = sec
            if it["kind"] == "count":
                nxt = body_items[i + 1] if i + 1 < len(body_items) else None
                if (nxt is not None and nxt["kind"] == "count"
                        and nxt["section"] == sec):
                    rows.append({"type": "count_pair", "items": [it, nxt],
                                 "h": D["count_pair"]})
                    i += 2
                    continue
                rows.append({"type": "count_single", "items": [it],
                             "h": D["count_single"]})
                i += 1
                continue
            rows.append({"type": it["kind"], "items": [it],
                         "h": D.get(it["kind"], 24)})
            i += 1
        return rows

    usable = max(1.0, (body_bottom - body_top - 4))
    rows = _pack(True)
    total_sec = sum(r["h"] for r in rows if r["type"] == "section")
    total_items = sum(r["h"] for r in rows if r["type"] != "section")
    scale = min(1.18, max(1.0, usable - total_sec) / total_items) if total_items > 0 else 1.0
    if scale < 0.92 and total_sec > 0:
        rows = _pack(False)
        total_items = sum(r["h"] for r in rows if r["type"] != "section")
        scale = min(1.18, usable / total_items) if total_items > 0 else 1.0

    y = float(body_top + 3)
    out: list[dict] = []
    for r in rows:
        hr = r["h"] if r["type"] == "section" else r["h"] * scale
        out.append({**r, "y0": y, "y1": y + hr, "h": hr})
        y += hr
    return {"geo": geo, "rows": out, "scale": scale,
            "body_top": body_top, "body_bottom": body_bottom,
            "usable": usable}


def draw_panel(width: int, height: int, m: dict,
               desktop_bg: Image.Image | None = None,
               config: dict | None = None,
               _backdrop: Image.Image | None = None) -> Image.Image:
    """绘制右侧 iOS 风格监控面板（真毛玻璃 + 配置驱动 + R6 拾音灯）。

    desktop_bg: 桌面图，做高斯模糊后作为玻璃卡片背后的虚化底。
                None 时退回纯色暗背景（兼容旧调用，如 verify_split.py）。
    config    : R5/R6 监控项配置（见 vkm03.config）。None 时使用默认配置
                （系统资源 / WorkBuddy / 拾音灯 / 底部状态），旧调用无需改动。
    _backdrop : 内部参数：上层缓存的面板底图（build_backdrop 产物），传入则
                跳过高斯模糊直接在其副本上画内容（R6 实时拾音灯每帧重绘用）。
    """
    from .config import normalize, visible_items, hex_to_rgb, default_config
    cfg = normalize(config) if config is not None else default_config()
    geo = _layout_boxes(width, height, cfg)
    pad = geo["pad"]
    body_top, body_bottom = geo["body_top"], geo["body_bottom"]
    foot_box = geo["foot_box"]
    body_items = geo["body_items"]
    footer_items = geo["footer_items"]

    if _backdrop is not None:
        img = _backdrop.copy()
    else:
        img = build_backdrop(width, height, desktop_bg, cfg)
    d = ImageDraw.Draw(img)

    def text(xy, txt, font, fill):
        """无描边、无文字底框，直接画在深色半透明玻璃卡片上（R4 最终形态）。"""
        d.text(xy, txt, font=font, fill=fill, stroke_width=0)

    f_title = _font(22, bold=True)
    f_h = _font(14, bold=True)
    f_label = _font(13)
    f_value = _font(19, bold=True, mono=True)
    f_count = _font(21, bold=True, mono=True)
    f_small = _font(13)
    f_micro = _font(11)

    # ── 顶部标题栏 ──────────────────────────────────────────────────────────
    text((pad + 10, 13), cfg["title"], font=f_title, fill=IOS_TEXT)
    d.ellipse([width - pad - 62, 21, width - pad - 54, 29], fill=IOS_GREEN)
    text((width - pad - 48, 19), "LIVE", font=f_micro, fill=IOS_GREEN)

    def dot(x, y, color, r=4):
        d.ellipse([x - r, y - r, x + r, y + r], fill=color)

    # ── 主体布局：compute_layout 统一计算（绘制与离线校验共用同一份几何）──
    layout = compute_layout(width, height, cfg)
    for r in layout["rows"]:
        typ = r["type"]
        hr = r["h"]
        y = r["y0"]
        if typ == "section":
            text((pad + 10, y + 0.5), r["text"], font=f_h, fill=IOS_LABEL)
        elif typ == "gauge":
            it = r["items"][0]
            col = hex_to_rgb(it["color"])
            val = _item_value(it, m)
            cy = y + min(12.0, hr * 0.40)
            dot(pad + 18, cy, col)
            text((pad + 30, y + 0.0), it["label"], font=f_label,
                 fill=IOS_TEXT)
            txt = _fmt_num(val)
            c = _level_color(val)
            tw = d.textlength(txt, font=f_value)
            text((width - pad - 12 - tw, y - 2), txt, font=f_value, fill=c)
            # 进度条（行高较紧时贴近行底，避免压到数值）
            x0, x1 = pad + 12, width - pad - 12
            bar_y = y + max(0.0, hr - (7 if hr >= 28 else 5))
            d.rounded_rectangle([x0, bar_y, x1, bar_y + 5], radius=2,
                                fill=BAR_TRACK)
            if val is not None:
                try:
                    wbar = int((x1 - x0) * max(0.0, min(100.0, float(val))) / 100.0)
                except (TypeError, ValueError):
                    wbar = 0
                if wbar > 2:
                    d.rounded_rectangle([x0, bar_y, x0 + wbar, bar_y + 5],
                                        radius=2, fill=c)
        elif typ == "rate":
            it = r["items"][0]
            col = hex_to_rgb(it["color"])
            cy = y + hr / 2
            dot(pad + 18, cy, col)
            ty = y + max(0.0, (hr - 16) / 2)
            text((pad + 30, ty), it["label"], font=f_label, fill=IOS_TEXT)
            up_txt = "↑%s" % _fmt_rate(m.get("up"))
            down_txt = "↓%s" % _fmt_rate(m.get("down"))
            tw_up = d.textlength(up_txt, font=f_small)
            tw_down = d.textlength(down_txt, font=f_small)
            x_down = width - pad - 12 - tw_down
            x_up = x_down - 8 - tw_up
            text((x_up, ty), up_txt, font=f_small, fill=IOS_TEXT)
            text((x_down, ty), down_txt, font=f_small, fill=IOS_TEXT)
        elif typ in ("rate_up", "rate_down"):
            it = r["items"][0]
            col = hex_to_rgb(it["color"])
            cy = y + hr / 2
            dot(pad + 18, cy, col)
            ty = y + max(0.0, (hr - 16) / 2)
            text((pad + 30, ty), it["label"], font=f_label, fill=IOS_TEXT)
            txt = _fmt_rate(m.get("up") if typ == "rate_up" else m.get("down"))
            tw = d.textlength(txt, font=f_small)
            text((width - pad - 12 - tw, ty), txt, font=f_small, fill=col)
        elif typ == "count_pair":
            its = r["items"]
            cols = [pad + 12, pad + 150]
            v_y = y + max(0.0, (hr - 35.0) / 2.0)
            l_y = v_y + 18.0
            for k, it in enumerate(its[:2]):
                val = _item_value(it, m)
                vtxt = "N/A" if val is None else str(val)
                col = hex_to_rgb(it["color"])
                text((cols[k], v_y), vtxt, font=f_count, fill=col)
                text((cols[k], l_y), it["label"],
                     font=f_label, fill=IOS_TAG)
        elif typ == "count_single":
            it = r["items"][0]
            val = _item_value(it, m)
            vtxt = "N/A" if val is None else str(val)
            col = hex_to_rgb(it["color"])
            ty = y + max(0.0, (hr - 16) / 2)
            text((pad + 12, ty + 1), it["label"], font=f_label, fill=IOS_TAG)
            tw = d.textlength(vtxt, font=f_count)
            text((width - pad - 12 - tw, y - 3), vtxt, font=f_count, fill=col)
        elif typ == "text":
            it = r["items"][0]
            col = hex_to_rgb(it["color"])
            ty = y + max(0.0, (hr - 16) / 2)
            text((pad + 12, ty), it["label"], font=f_label, fill=IOS_TAG)
            label_w = d.textlength(it["label"], font=f_label)
            maxw = width - pad - 12 - (pad + 12 + label_w + 10)
            vtxt = _ellipsis(d, _item_text(it, m), f_small, maxw)
            tw = d.textlength(vtxt, font=f_small)
            text((width - pad - 12 - tw, ty), vtxt, font=f_small, fill=col)
        elif typ == "audio_meter":
            it = r["items"][0]
            _draw_audio_meter(d, it, m, width, pad, y, hr,
                              f_label, f_value, dot, text)
        elif typ == "audio_bars":
            it = r["items"][0]
            _draw_audio_bars(d, it, m, width, pad, y, hr,
                             f_label, f_micro, dot, text)
        elif typ == "audio_band":
            it = r["items"][0]
            _draw_audio_band(d, it, m, width, pad, y, hr,
                             f_label, f_small, dot, text)

    # ── 底部状态条：可见 footer 项横向排列（左起），超出宽度则截断 ──────────
    if footer_items:
        fy = foot_box[1] + (foot_box[3] - foot_box[1] - 14) / 2
        fx = pad + 10
        max_x = width - pad - 10
        for it in footer_items:
            col = hex_to_rgb(it["color"])
            label = it["label"]
            val = _item_text(it, m)
            lw = d.textlength(label, font=f_micro)
            remaining = max_x - fx - lw - 5
            if remaining < 10:
                break
            val = _ellipsis(d, val, f_micro, remaining)
            text((fx, fy), label, font=f_micro, fill=IOS_META)
            text((fx + lw + 4, fy), val, font=f_micro, fill=col)
            fx += lw + 4 + d.textlength(val, font=f_micro) + 14
    return img


# ───────────────────────── R6 拾音灯渲染（配置驱动）────────────────────────────

def _draw_audio_meter(d, it, m, width, pad, y, hr, f_label, f_value, dot, text):
    """音量：LED 段式电平表（横向跳动条）+ 数字读数 + 白色峰值保持标记。"""
    from .config import hex_to_rgb
    col = hex_to_rgb(it["color"])
    snap = _audio_snap(m)
    lvl = _audio_value(snap, "level")
    peak = _audio_value(snap, "peak")
    off = max(0.0, (hr - 30.0) / 2.0)
    cy = y + off + 8.0
    dot(pad + 18, cy, col)
    text((pad + 30, y + off), it["label"], font=f_label, fill=IOS_TEXT)
    if lvl is None:
        num_txt, num_col = "N/A", IOS_SECONDARY
    else:
        num_txt, num_col = "%d" % int(round(lvl)), col
    tw = d.textlength(num_txt, font=f_value)
    text((width - pad - 12 - tw, y + off - 2), num_txt, font=f_value,
         fill=num_col)
    # 段式电平表
    nseg = AUDIO_SEGMENTS
    x0, x1 = pad + 12.0, width - pad - 12.0
    my0 = y + hr - 11.0
    my1 = my0 + 10.0
    gap = 2.0
    seg_w = (x1 - x0 - gap * (nseg - 1)) / nseg
    lit = 0 if lvl is None else int(round(lvl / 100.0 * nseg))
    lit = max(0, min(nseg, lit))
    for k in range(nseg):
        sx0 = x0 + k * (seg_w + gap)
        d.rounded_rectangle([sx0, my0, sx0 + seg_w, my1], radius=1.5,
                            fill=col if k < lit else BAR_TRACK)
    # 峰值保持标记
    if peak is not None and peak > 0.5:
        px = x0 + (x1 - x0) * (peak / 100.0)
        px = max(x0, min(x1 - 2.0, px))
        d.rectangle([px, my0, px + 2.0, my1], fill=(255, 255, 255))


def _draw_audio_bars(d, it, m, width, pad, y, hr, f_label, f_micro, dot, text):
    """频谱：低/中/高三段迷你电平条横向一排，颜色取 item.color。"""
    from .config import hex_to_rgb
    col = hex_to_rgb(it["color"])
    snap = _audio_snap(m)
    ty = y + max(0.0, (hr - 16) / 2.0)
    cy = y + hr / 2.0
    dot(pad + 18, cy, col)
    text((pad + 30, ty), it["label"], font=f_label, fill=IOS_TEXT)
    label_w = d.textlength(it["label"], font=f_label)
    gx0 = pad + 30 + label_w + 10
    gx1 = width - pad - 12
    n = 3
    group_gap = 6.0
    gw = (gx1 - gx0 - group_gap * (n - 1)) / n
    if gw < 24:
        return
    for k in range(n):
        gx = gx0 + k * (gw + group_gap)
        text((gx, cy - 6), AUDIO_BAND_NAMES[k], font=f_micro, fill=IOS_SECONDARY)
        cw = d.textlength(AUDIO_BAND_NAMES[k], font=f_micro)
        bx0 = gx + cw + 3
        bx1 = gx + gw
        if bx1 - bx0 < 8:
            continue
        by0, by1 = cy - 3.0, cy + 3.0
        d.rounded_rectangle([bx0, by0, bx1, by1], radius=2, fill=BAR_TRACK)
        val = _audio_value(snap, AUDIO_BAND_KEYS[k])
        if val is not None and val > 0.5:
            bw = (bx1 - bx0) * val / 100.0
            if bw >= 2:
                d.rounded_rectangle([bx0, by0, bx0 + max(2.0, bw), by1],
                                    radius=2, fill=col)


def _draw_audio_band(d, it, m, width, pad, y, hr, f_label, f_small, dot, text):
    """单频段项（默认 audio_bass 低频）：圆点 + 标题 + 迷你横条 + 数值。"""
    from .config import hex_to_rgb
    col = hex_to_rgb(it["color"])
    snap = _audio_snap(m)
    key = it["id"][len("audio_"):] if it["id"].startswith("audio_") else "bass"
    if key not in AUDIO_BAND_KEYS:
        key = "bass"
    val = _audio_value(snap, key)
    off = max(0.0, (hr - 18.0) / 2.0)
    cy = y + hr / 2.0
    dot(pad + 18, cy, col)
    text((pad + 30, y + off), it["label"], font=f_label, fill=IOS_TEXT)
    lw = d.textlength(it["label"], font=f_label)
    txt = "N/A" if val is None else "%d" % int(round(val))
    num_col = IOS_SECONDARY if val is None else col
    tw = d.textlength(txt, font=f_small)
    text((width - pad - 12 - tw, y + off), txt, font=f_small, fill=num_col)
    bx0 = pad + 30 + lw + 8
    bx1 = width - pad - 12 - tw - 8
    by = cy - 3.0
    if bx1 - bx0 >= 10:
        d.rounded_rectangle([bx0, by, bx1, by + 6], radius=2, fill=BAR_TRACK)
        if val is not None and val > 0.5:
            bw = (bx1 - bx0) * val / 100.0
            if bw >= 2:
                d.rounded_rectangle([bx0, by, bx0 + max(2.0, bw), by + 6],
                                    radius=2, fill=col)


def build_canvas(desktop: Image.Image, metrics: dict,
                 width: int = LOGICAL_W, height: int = LOGICAL_H,
                 left_ratio: float = 0.667,
                 panel_bg: Image.Image | None = None) -> Image.Image:
    """构造 960x360 逻辑横屏画布：左侧桌面(fit) + 右侧毛玻璃监控面板。

    panel_bg: 上层缓存的面板图（含毛玻璃与文字）。传入则直接贴、避免每帧重算
              模糊；None 时内部用桌面图现算（兼容旧调用）。
    """
    left_w = int(width * left_ratio)
    canvas = Image.new("RGB", (width, height), (0, 0, 0))
    desktop_part = fit_to_panel(desktop, left_w, height, "fit")
    canvas.paste(desktop_part, (0, 0))
    if panel_bg is None:
        panel_bg = draw_panel(width - left_w, height, metrics, desktop_bg=desktop)
    canvas.paste(panel_bg, (left_w, 0))
    return canvas
