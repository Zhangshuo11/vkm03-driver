"""R6 拾音灯：音频强度 / 三频能量采集（独立后台线程，失败安全）。

设计目标：
  - 采集「电脑正在播放的声音」（WASAPI loopback，默认）或麦克风；
  - 输出 0~100 的音量电平（RMS 映射 dB）、峰值保持、低/中/高三段频谱能量；
  - 任何异常吞掉并返回 None（面板显示 N/A），绝不中断推帧主循环；
  - 采集在独立 daemon 线程做（约 20ms 一块），主循环只读快照，零阻塞；
  - 采集不到时按配置顺序降级（loopback → 麦克风 / 麦克风 → loopback），
    设备稍后可用会自动重连（每 2 秒重试一次）。

依赖：soundcard（BSD-3-Clause，WASAPI/CoreAudio/PulseAudio 绑定，纯 cffi 无额外 DLL）
      numpy（BSD-3-Clause，FFT/能量计算）
      cffi（MIT，soundcard 的底层 FFI 依赖）

MIT License.
"""

from __future__ import annotations

import math
import sys
import threading
import time

import numpy as np

SAMPLE_RATE = 48000
BLOCK_FRAMES = 1024            # 约 21ms 一块
DB_FLOOR = -52.0               # 低于 -52 dBFS 视为静音（电平 0）
SMOOTH_ATTACK = 0.65           # 电平上升平滑（快起）
SMOOTH_RELEASE = 0.82          # 电平回落乘数/块（慢落，跳动条更像拾音灯）
BAND_ATTACK = 0.60
BAND_RELEASE = 0.84
PEAK_DECAY = 0.965             # 峰值保持每块衰减
RETRY_INTERVAL = 2.0           # 设备打开失败后的重试间隔（秒）
MOCK_INTERVAL = 0.05           # mock 模式刷新间隔

BAND_KEYS = ("bass", "mid", "high")
BAND_RANGES = ((0.0, 200.0), (200.0, 2000.0), (2000.0, 20000.0))  # 低 / 中 / 高 (Hz)
SOURCE_LABELS = {"loopback": "系统声音", "mic": "麦克风"}

# R7 全屏拾音灯：64 段对数频谱（每段 0~100，与 level 同一 dB 刻度）
SPECTRUM_BARS = 64
SPECTRUM_LO = 35.0             # 最低频段下界 (Hz)
SPECTRUM_HI = 16000.0          # 最高频段上界 (Hz)
SPECTRUM_TILT_DB_PER_OCT = 2.0 # 高频倾斜补偿（音乐频谱随频率自然衰减，视觉上拉平）
SPECTRUM_TILT_MAX_DB = 10.0
SPECTRUM_TILT_REF = 160.0      # 倾斜补偿基准频率 (Hz)
SPECTRUM_ATTACK = 0.62         # 频段上升平滑（快起）
SPECTRUM_RELEASE = 0.86        # 频段回落乘数/块（慢落，柱更稳）
FFT_MIN_N = 2048               # 零填充 FFT 点数（1024 帧补零到 2048，低频段更平滑）


def normalize_source(value) -> str:
    """把音源配置规范成 'loopback' | 'mic'（未知值回退 loopback）。"""
    return value if value in ("loopback", "mic") else "loopback"


def rms_to_level(rms: float) -> float:
    """RMS 振幅（0~1）→ 0~100 电平（20*log10，-52dB~0dB 线性映射）。"""
    try:
        r = float(rms)
    except (TypeError, ValueError):
        return 0.0
    if r <= 1e-5:
        return 0.0
    db = 20.0 * math.log10(r)
    lvl = (db - DB_FLOOR) / (0.0 - DB_FLOOR) * 100.0
    return max(0.0, min(100.0, lvl))


def _clamp100(v) -> float:
    try:
        f = float(v)
    except (TypeError, ValueError):
        return 0.0
    if f != f:  # NaN
        return 0.0
    return max(0.0, min(100.0, f))


def make_snapshot(level=0.0, bass=0.0, mid=0.0, high=0.0, peak=None,
                  source="模拟", source_kind="mock", mock=True,
                  spectrum=None) -> dict:
    """构造一条音频快照（mock / 预览 / 测试用）。

    spectrum: 可选 64 段频谱（0~100）列表；不传时不带 spectrum 字段，
    渲染端会用 bass/mid/high 合成（见 synth_spectrum）。
    """
    lvl = _clamp100(level)
    snap = {
        "level": lvl,
        "peak": _clamp100(peak if peak is not None else lvl),
        "bass": _clamp100(bass),
        "mid": _clamp100(mid),
        "high": _clamp100(high),
        "source": str(source),
        "source_kind": str(source_kind),
        "mock": bool(mock),
        "ts": time.time(),
    }
    if spectrum is not None:
        try:
            snap["spectrum"] = [round(_clamp100(v), 1)
                                for v in list(spectrum)[:SPECTRUM_BARS]]
        except Exception:
            pass
    return snap


def synth_spectrum(snap: dict | None, n: int = SPECTRUM_BARS) -> list[float]:
    """没有真实频谱（旧快照 / mock / 仅三频段数据）时，合成一条平滑频谱（0~100）。

    用 low/mid/high 三个高斯包络叠加出频谱轮廓，再乘固定纹理让柱高低错落；
    完全由快照数值决定（确定性），因此不同快照渲染结果明显不同，便于自动验证。
    """
    n = max(2, int(n))
    x = np.linspace(0.0, 1.0, n, dtype=np.float32)
    if not isinstance(snap, dict):
        return [0.0] * n

    def _g(key: str) -> float:
        return _clamp100(snap.get(key, 0.0)) / 100.0

    lvl, bass, mid, high = _g("level"), _g("bass"), _g("mid"), _g("high")
    e_b = bass * np.exp(-((x - 0.10) / 0.15) ** 2)
    e_m = mid * np.exp(-((x - 0.50) / 0.20) ** 2)
    e_h = high * np.exp(-((x - 0.85) / 0.13) ** 2)
    env = np.maximum(np.maximum(e_b, e_m), e_h)
    env = env + 0.20 * lvl * (1.0 - x) ** 1.5     # 低频基座，避免高频段全空
    ripple = 0.72 + 0.28 * np.sin(x * 43.0 + 0.7) * np.sin(x * 17.0 + 2.1)
    out = np.clip(env * ripple * 95.0, 0.0, 100.0)
    out[out < 1.0] = 0.0
    return [round(float(v), 1) for v in out]


# ───────────────────────────── 频谱分析核心 ──────────────────────────────────

class _Analyzer:
    """把一块 PCM 样本换算为电平/峰值/三频能量（带攻击释放平滑）。"""

    def __init__(self, samplerate: int = SAMPLE_RATE):
        self.sr = int(samplerate)
        self._win_n = None
        self._win = None
        self._win_norm = 1.0
        self._nfft = FFT_MIN_N
        self._freqs = None
        self._masks = None
        self._spec_slices = None
        self._spec_tilt = None
        self.level = 0.0
        self.peak = 0.0
        self.bands = [0.0, 0.0, 0.0]
        self.spectrum = [0.0] * SPECTRUM_BARS

    def _ensure_window(self, n: int):
        if self._win_n == n:
            return
        self._win_n = n
        win = np.hanning(n).astype(np.float32)
        self._win = win
        self._win_norm = float(win.sum()) / 2.0
        nfft = max(FFT_MIN_N, 1 << (n - 1).bit_length())
        self._nfft = nfft
        self._freqs = np.fft.rfftfreq(nfft, 1.0 / self.sr)
        masks = []
        for lo, hi in BAND_RANGES:
            m = (self._freqs >= lo) & (self._freqs < hi)
            masks.append(m if bool(m.any()) else None)
        self._masks = masks
        # R7：64 段对数频段 → FFT bin 切片 + 每段高频倾斜补偿
        edges = np.geomspace(SPECTRUM_LO, SPECTRUM_HI, SPECTRUM_BARS + 1)
        bins = np.searchsorted(self._freqs, edges)
        n_bins = self._freqs.size
        slices = []
        fc = []
        for i in range(SPECTRUM_BARS):
            lo = min(int(bins[i]), n_bins - 1)
            hi = min(max(int(bins[i + 1]), lo + 1), n_bins)
            slices.append((lo, hi))
            fc.append(math.sqrt(float(edges[i]) * float(edges[i + 1])))
        self._spec_slices = slices
        tilt = SPECTRUM_TILT_DB_PER_OCT * np.log2(
            np.asarray(fc, dtype=np.float32) / SPECTRUM_TILT_REF)
        self._spec_tilt = np.clip(tilt, 0.0, SPECTRUM_TILT_MAX_DB).astype(np.float32)

    def process(self, data) -> dict:
        """data: shape (frames,) 或 (frames, channels)，float32/float64 的 -1~1。"""
        arr = np.asarray(data, dtype=np.float32)
        if arr.ndim > 1:
            arr = arr.mean(axis=1)
        if arr.size < 8:
            return self._snapshot(0.0, 0.0, [0.0, 0.0, 0.0], 0.0,
                                  [0.0] * SPECTRUM_BARS)
        arr = np.nan_to_num(arr, nan=0.0, posinf=0.0, neginf=0.0)
        # 去掉直流分量，避免某些声卡偏置抬高电平
        arr = arr - float(arr.mean())
        rms = float(np.sqrt(np.mean(arr * arr)))
        peak = float(np.max(np.abs(arr)))
        lvl_raw = rms_to_level(rms)
        peak_lvl = rms_to_level(peak)

        # 三频能量：加窗 FFT（补零到 2048 点），按 Parseval 近似各频段 RMS
        self._ensure_window(arr.size)
        spec = np.abs(np.fft.rfft(arr * self._win, n=self._nfft))
        bands_raw = []
        for mask in self._masks:
            if mask is None:
                bands_raw.append(0.0)
                continue
            e = float(np.sqrt(np.sum(spec[mask] ** 2))) / self._win_norm / math.sqrt(2.0)
            bands_raw.append(rms_to_level(e))

        # R7：64 段对数频谱（每段取峰值 bin 幅度 → dB → 0~100，加高频倾斜补偿，快起慢落平滑）
        for i, (lo, hi) in enumerate(self._spec_slices):
            seg = spec[lo:hi]
            amp = float(seg.max()) / self._win_norm if seg.size else 0.0
            if amp <= 1e-7:
                raw = 0.0
            else:
                db = 20.0 * math.log10(amp) + float(self._spec_tilt[i])
                raw = (db - DB_FLOOR) / (0.0 - DB_FLOOR) * 100.0
                raw = max(0.0, min(100.0, raw))
            if raw >= self.spectrum[i]:
                self.spectrum[i] += (raw - self.spectrum[i]) * SPECTRUM_ATTACK
            else:
                self.spectrum[i] = max(raw, self.spectrum[i] * SPECTRUM_RELEASE)

        # 平滑：快起慢落
        if lvl_raw >= self.level:
            self.level += (lvl_raw - self.level) * SMOOTH_ATTACK
        else:
            self.level = max(lvl_raw, self.level * SMOOTH_RELEASE)
        self.peak = max(peak_lvl, self.peak * PEAK_DECAY)
        for i in range(3):
            raw = bands_raw[i]
            if raw >= self.bands[i]:
                self.bands[i] += (raw - self.bands[i]) * BAND_ATTACK
            else:
                self.bands[i] = max(raw, self.bands[i] * BAND_RELEASE)
        return self._snapshot(rms, peak, bands_raw, max(self.level, peak_lvl),
                              [round(float(v), 1) for v in self.spectrum])

    def _snapshot(self, rms, peak, bands_raw, peak_hold, spectrum=None) -> dict:
        snap = {
            "level": round(_clamp100(self.level), 2),
            "peak": round(_clamp100(self.peak), 2),
            "bass": round(_clamp100(self.bands[0]), 2),
            "mid": round(_clamp100(self.bands[1]), 2),
            "high": round(_clamp100(self.bands[2]), 2),
            "rms": round(float(rms), 5),
            "peak_raw": round(float(peak), 5),
            "ts": time.time(),
            "ok": True,
            "mock": False,
        }
        if spectrum is not None:
            snap["spectrum"] = list(spectrum)
        return snap


# ───────────────────────────── 设备/线程采集 ─────────────────────────────────

def _thread_com_init() -> bool:
    """在当前线程显式初始化 COM（MTA）。

    soundcard 只在「导入它的线程」里调用 CoInitializeEx（模块级单例），
    而本模块把采集放在独立后台线程；首次导入恰好发生在采集线程时，该线程
    退出后 COM 套间销毁，之后重建的采集线程会报 CO_E_NOTINITIALIZED
    (0x800401f0)。因此在每个采集线程入口自己 CoInitializeEx，返回是否
    需要配对 CoUninitialize。
    """
    try:
        import ctypes
        ole32 = ctypes.windll.ole32
        ole32.CoInitializeEx.argtypes = [ctypes.c_void_p, ctypes.c_uint32]
        ole32.CoInitializeEx.restype = ctypes.c_long
        hr = ole32.CoInitializeEx(None, 0x0)  # COINIT_MULTITHREADED
        return hr in (0, 1)                   # S_OK / S_FALSE
    except Exception:
        return False


def _thread_com_uninit() -> None:
    try:
        import ctypes
        ctypes.windll.ole32.CoUninitialize()
    except Exception:
        pass


_PREWARMED = False


def _prewarm() -> bool:
    """在「调用方线程」预先导入 soundcard。

    为什么必须在调用方（通常是主线程 / 长生命周期线程）导入：soundcard 在
    模块导入时做一次模块级 CoInitializeEx，且会把 S_FALSE 当错误。若让首次
    导入发生在采集线程里，采集线程退出后 COM 套间销毁，后续新采集线程就
    会 CO_E_NOTINITIALIZED；所以这里先在调用方完成导入，采集线程里再自己
    CoInitializeEx(MTA)（见 _thread_com_init）。
    """
    global _PREWARMED
    if _PREWARMED:
        return True
    if sys.platform != "win32":
        _PREWARMED = True
        return True
    try:
        _import_soundcard()
        _PREWARMED = True
    except Exception:
        _PREWARMED = False
    return _PREWARMED


def _import_soundcard():
    """延迟导入 soundcard（导入较慢且仅采集线程需要）。"""
    import warnings
    import soundcard as sc

    warnings.filterwarnings("ignore", module="soundcard")
    return sc


def probe() -> dict:
    """探测本机音频设备（失败安全，永不抛异常）。"""
    info = {"ok": False, "soundcard": None, "speakers": [], "microphones": [],
            "default_speaker": None, "default_microphone": None, "error": None}
    try:
        import importlib.metadata as md
        try:
            info["soundcard"] = md.version("soundcard")
        except Exception:
            info["soundcard"] = "unknown"
        if not _prewarm():
            raise RuntimeError("soundcard 导入失败")
        sc = _import_soundcard()
        info["speakers"] = [s.name for s in sc.all_speakers()]
        info["microphones"] = [m.name for m in sc.all_microphones(include_loopback=False)]
        try:
            sp = sc.default_speaker()
            info["default_speaker"] = sp.name if sp is not None else None
        except Exception:
            pass
        try:
            mic = sc.default_microphone()
            info["default_microphone"] = mic.name if mic is not None else None
        except Exception:
            pass
        info["ok"] = True
    except Exception as exc:
        info["error"] = "%s: %s" % (type(exc).__name__, exc)
    return info


class AudioMonitor:
    """后台音频采集线程：主循环只调用 snapshot() 取最新值（绝不阻塞/不抛异常）。"""

    def __init__(self, source: str = "loopback", device: str | None = None,
                 samplerate: int = SAMPLE_RATE, block_frames: int = BLOCK_FRAMES,
                 mock=None):
        self.source = normalize_source(source)
        self.device = (device or "").strip() or None
        self.samplerate = int(samplerate)
        self.block_frames = int(block_frames)
        self._mock = mock
        self._lock = threading.Lock()
        self._snap: dict | None = None
        self._error: str | None = None
        self._active_source: str | None = None
        self._active_device: str | None = None
        self._stop = threading.Event()
        self._first = threading.Event()
        self._thread: threading.Thread | None = None

    # ---- 生命周期 ----
    def start(self) -> "AudioMonitor":
        if self._thread is not None and self._thread.is_alive():
            return self
        self._stop.clear()
        self._first.clear()
        if self._mock is None and sys.platform == "win32":
            # 先在调用方线程导入 soundcard（见 _prewarm 说明）
            try:
                _prewarm()
            except Exception:
                pass
        name = "vkm03-audio" if self._mock is None else "vkm03-audio-mock"
        self._thread = threading.Thread(target=self._run, name=name, daemon=True)
        self._thread.start()
        return self

    def stop(self, timeout: float = 1.5) -> None:
        self._stop.set()
        th = self._thread
        if th is not None and th.is_alive():
            try:
                th.join(timeout)
            except Exception:
                pass
        self._thread = None

    def __enter__(self):
        return self.start()

    def __exit__(self, *exc):
        self.stop()
        return False

    # ---- 读取 ----
    def snapshot(self) -> dict | None:
        """返回最新音频快照的副本；采集不可用时返回 None（面板显示 N/A）。"""
        with self._lock:
            return dict(self._snap) if self._snap is not None else None

    def last_error(self) -> str | None:
        with self._lock:
            return self._error

    def active_source(self) -> dict:
        with self._lock:
            return {"source": self._active_source, "device": self._active_device}

    def _set_snapshot(self, snap: dict | None):
        with self._lock:
            self._snap = snap
        if snap is not None:
            self._first.set()

    def _set_error(self, msg: str | None, clear_snap: bool = True):
        with self._lock:
            self._error = msg
            if clear_snap:
                self._snap = None

    # ---- 线程主函数 ----
    def _run(self):
        if self._mock is not None:
            self._run_mock()
            return
        global _PREWARMED
        if not _PREWARMED:
            # 调用方没能预热（例如导入 soundcard 时对方线程 COM 已是 MTA 导致
            # soundcard 把 S_FALSE 当错误）：退化为在本线程首次导入，让
            # soundcard 自己完成本线程 COM 初始化；成功后置位，之后靠下面
            # 的显式 CoInitializeEx 支持反复启停。
            try:
                _import_soundcard()
                _PREWARMED = True
            except Exception:
                pass
        com_inited = _thread_com_init() if _PREWARMED else False
        try:
            self._run_real()
        finally:
            if com_inited:
                _thread_com_uninit()

    def _run_real(self):
        while not self._stop.is_set():
            analyzer = _Analyzer(self.samplerate)
            try:
                sc = _import_soundcard()
                last_exc = None
                opened = False
                for kind in self._fallback_order():
                    try:
                        mic, dev_name = self._open_device(sc, kind)
                        self._record_loop(sc, mic, kind, dev_name, analyzer)
                        opened = True
                        break
                    except Exception as exc:  # 该音源失败 → 降级下一个
                        last_exc = exc
                        if self._stop.is_set():
                            break
                        continue
                if not opened and not self._stop.is_set():
                    self._set_error("%s: %s" % (
                        type(last_exc).__name__ if last_exc else "AudioError",
                        last_exc if last_exc else "没有可用音频设备"))
                    self._mark_idle()
                    self._stop.wait(RETRY_INTERVAL)
            except Exception as exc:
                self._set_error("%s: %s" % (type(exc).__name__, exc))
                self._mark_idle()
                self._stop.wait(RETRY_INTERVAL)

    def _mark_idle(self):
        with self._lock:
            self._active_source = None
            self._active_device = None

    def _fallback_order(self) -> list[str]:
        if self.source == "mic":
            return ["mic", "loopback"]
        return ["loopback", "mic"]

    def _open_device(self, sc, kind: str):
        """按 kind 打开设备，返回 (microphone_obj, 设备名)。失败抛异常。"""
        if kind == "loopback":
            spk = None
            if self.device:
                for s in sc.all_speakers():
                    if self.device.lower() in s.name.lower() or self.device == str(s.id):
                        spk = s
                        break
            if spk is None and not self.device:
                spk = sc.default_speaker()
            if spk is None:
                raise RuntimeError("找不到输出设备：%s" % (self.device or "默认"))
            mic = sc.get_microphone(id=str(spk.id), include_loopback=True)
            return mic, spk.name
        # mic
        mic = None
        if self.device:
            for m in sc.all_microphones(include_loopback=False):
                if self.device.lower() in m.name.lower() or self.device == str(m.id):
                    mic = m
                    break
        if mic is None and not self.device:
            mic = sc.default_microphone()
        if mic is None:
            raise RuntimeError("找不到麦克风：%s" % (self.device or "默认"))
        return mic, mic.name

    def _record_loop(self, sc, mic, kind: str, dev_name: str, analyzer: _Analyzer):
        """打开录音器循环取块；异常向上抛给降级逻辑。"""
        channels = 2
        rec = None
        for ch in (2, 1):
            try:
                rec = mic.recorder(samplerate=self.samplerate, channels=ch,
                                   blocksize=self.block_frames)
                channels = ch
                break
            except Exception:
                rec = None
        if rec is None:
            raise RuntimeError("无法打开录音器：%s" % dev_name)
        label = SOURCE_LABELS.get(kind, kind)
        with rec as r:
            with self._lock:
                self._active_source = kind
                self._active_device = dev_name
                self._error = None
            while not self._stop.is_set():
                data = r.record(numframes=self.block_frames)
                snap = analyzer.process(data)
                snap["source"] = label
                snap["source_kind"] = kind
                snap["device"] = dev_name
                self._set_snapshot(snap)

    # ---- mock 模式（离线验证渲染链路，不碰声卡）----
    def _run_mock(self):
        t0 = time.monotonic()
        fn = self._mock
        while not self._stop.is_set():
            try:
                if callable(fn):
                    v = fn(time.monotonic() - t0)
                else:
                    v = fn
                if isinstance(v, dict):
                    snap = make_snapshot(
                        level=v.get("level", 0.0), bass=v.get("bass", 0.0),
                        mid=v.get("mid", 0.0), high=v.get("high", 0.0),
                        peak=v.get("peak"), source=v.get("source", "模拟"),
                        source_kind=v.get("source_kind", "mock"), mock=True,
                        spectrum=v.get("spectrum"))
                elif v is None:
                    snap = None
                else:
                    lvl = _clamp100(v)
                    snap = make_snapshot(level=lvl, bass=lvl, mid=lvl, high=lvl)
            except Exception as exc:
                snap = None
                with self._lock:
                    self._error = "%s: %s" % (type(exc).__name__, exc)
            self._set_snapshot(snap)
            self._stop.wait(MOCK_INTERVAL)


def sample_once(source: str = "loopback", seconds: float = 0.35,
                device: str | None = None) -> dict | None:
    """同步采样一小段并返回一条快照（离线验证 / 预览用）；失败返回 None，不抛异常。"""
    mon = AudioMonitor(source=source, device=device)
    try:
        mon.start()
        # 新线程需导入 soundcard + 打开设备，给足首帧时间；之后再多采一会儿让平滑稳定
        if not mon._first.wait(timeout=max(0.8, seconds + 0.8)):
            return None
        time.sleep(max(0.0, min(seconds, 1.0)))
        snap = mon.snapshot()
        if snap is not None:
            snap["last_error"] = mon.last_error()
        return snap
    except Exception:
        return None
    finally:
        try:
            mon.stop(timeout=1.0)
        except Exception:
            pass


if __name__ == "__main__":  # pragma: no cover - 手工自检
    import json
    print("probe:", json.dumps(probe(), ensure_ascii=False, indent=2))
    print("loopback:", json.dumps(sample_once("loopback", 0.4), ensure_ascii=False))
    print("mic:", json.dumps(sample_once("mic", 0.4), ensure_ascii=False))
