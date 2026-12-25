#!/usr/bin/env python3
"""VKM03 R21 瘦身不变量回归（R22 补建独立脚本；R21 当时以临时脚本+报告验收）。

断言：
  1. VKM03Monitor.spec 保留 R21 精简/UPX 策略：excludes、Qt 过滤前缀/精确项、
     upx=True、upx_exclude、optimize=0、console=False。
  2. dist exe（R22 起为 瓦尔基里vk03m副屏驱动.exe）体积 ≤45MB，归档中不再包含被剔除的
     Qt 组件（opengl32sw/translations/imageformats/iconengines/generic/networkinformation/
     tls/qdirect2d/Qt6Network/QtNetwork.pyd/Qt6Svg），且保留关键运行组件
     （qwindows/styles/QtCore+Gui+Widgets、sqlite3、libcrypto/libssl、PIL AVIF/WebP、
     numpy openblas/_multiarray_umath、libusb0.dll）。
  3. UPX 生效：openblas / PIL _avif / python313.dll 的归档压缩后长度显著低于未 UPX 基线。

用法： python tools/verify_r21.py
"""

from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
OUT = ROOT / "_verify_out"
OUT.mkdir(parents=True, exist_ok=True)


def _find_exe() -> Path:
    for name in ("瓦尔基里vk03m副屏驱动.exe", "VKM03Monitor.exe"):
        p = ROOT / "dist" / name
        if p.is_file():
            return p
    raise AssertionError("dist 下未找到 exe")


def main() -> int:
    print("\n== R21 瘦身不变量回归 ==")
    spec = (ROOT / "VKM03Monitor.spec").read_text(encoding="utf-8")
    for token in ("setuptools", "PyInstaller", "packaging", "win32ctypes", "altgraph",
                  "_pyrepl", "unittest", "numpy.testing", "numpy.f2py",
                  "_DROP_PREFIXES", "_DROP_EXACT", "opengl32sw.dll",
                  "translations\\\\", "imageformats\\\\", "qdirect2d.dll",
                  "qt6network.dll", "qt6svg.dll", "upx=True", "upx_exclude=UPX_EXCLUDE",
                  "optimize=0", "console=False"):
        assert token in spec, "spec 缺少 R21 关键配置：%s" % token
    print("[ok] spec：excludes / Qt 过滤 / upx=True+upx_exclude / optimize=0 / console=False 保留")

    exe = _find_exe()
    size = exe.stat().st_size
    assert 30_000_000 <= size <= 45_000_000, "exe 体积超出 R21 目标：%d" % size
    from PyInstaller.archive.readers import CArchiveReader
    arc = CArchiveReader(str(exe))
    toc = {str(k).replace("/", "\\").lower(): v for k, v in arc.toc.items()}

    # 被剔除项不得出现
    bad_prefixes = ("pyside6\\translations\\", "pyside6\\plugins\\imageformats\\",
                    "pyside6\\plugins\\iconengines\\", "pyside6\\plugins\\generic\\",
                    "pyside6\\plugins\\networkinformation\\", "pyside6\\plugins\\tls\\")
    for name in toc:
        assert not name.startswith(bad_prefixes), "已剔除前缀仍存在：%s" % name
    for exact in ("pyside6\\opengl32sw.dll", "pyside6\\plugins\\platforms\\qdirect2d.dll",
                  "pyside6\\qt6network.dll", "pyside6\\qtnetwork.pyd",
                  "pyside6\\qt6svg.dll", "pyside6\\qtsvg.pyd"):
        assert exact not in toc, "已剔除项仍存在：%s" % exact
    print("[ok] %s（%d B）未包含 R21 剔除的 Qt 组件" % (exe.name, size))

    # 关键组件必须存在
    must_sub = ("pyside6\\plugins\\platforms\\qwindows.dll",
                "pyside6\\plugins\\styles\\qmodernwindowsstyle.dll",
                "pyside6\\qt6core.dll", "pyside6\\qt6gui.dll", "pyside6\\qt6widgets.dll",
                "pyside6\\qtcore.pyd", "pyside6\\qtgui.pyd", "pyside6\\qtwidgets.pyd",
                "sqlite3.dll", "_sqlite3.pyd", "_ssl.pyd", "libssl-3-x64.dll",
                "libcrypto-3-x64.dll", "libusb0.dll",
                "pil\\_avif.cp313-win_amd64.pyd", "pil\\_webp.cp313-win_amd64.pyd",
                "pil\\_imaging.cp313-win_amd64.pyd",
                "numpy\\_core\\_multiarray_umath.cp313-win_amd64.pyd")
    for sub in must_sub:
        assert any(k.endswith(sub) for k in toc), "缺少必需组件：%s" % sub
    assert any("libscipy_openblas64_" in k for k in toc), "缺少 numpy openblas"
    print("[ok] 关键组件保留：qwindows/styles、Qt 三模块、sqlite3、ssl/libcrypto、"
          "PIL AVIF/WebP、numpy openblas、libusb0.dll 等")

    # UPX 生效：归档条目长度（压缩后）显著小于未 UPX 基线
    def clen(suffix: str) -> int:
        for k, v in toc.items():
            if k.endswith(suffix):
                return int(v[1])
        raise AssertionError(suffix)

    openblas_len = next(int(v[1]) for k, v in toc.items() if "libscipy_openblas64_" in k)
    avif_len = clen("pil\\_avif.cp313-win_amd64.pyd")
    py_len = clen("python313.dll")
    assert openblas_len < 5_000_000, "openblas 似未 UPX：%d" % openblas_len
    assert avif_len < 3_000_000, "PIL _avif 似未 UPX：%d" % avif_len
    assert py_len < 2_200_000, "python313.dll 似未 UPX：%d" % py_len
    print("[ok] UPX 生效：openblas=%d B / _avif=%d B / python313.dll=%d B（均低于未 UPX 基线）"
          % (openblas_len, avif_len, py_len))
    print("\nALL R21 CHECKS PASSED")
    return 0


if __name__ == "__main__":
    sys.exit(main())
