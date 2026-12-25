# -*- mode: python ; coding: utf-8 -*-
# R21 打包瘦身：剔除未使用 Qt 组件/翻译/插件 + 排除构建期/未用纯 Python 包 + UPX 压缩可压二进制。
# 业务代码零改动；详见 handoff/vkm03_r21_exe_slim_report.md。
# R22：应用图标（assets）+ 版本信息（version_info.txt）+ exe 文件名改为 瓦尔基里vk03m副屏驱动.exe。
from pathlib import Path

from PyInstaller.utils.hooks import collect_submodules
from PyInstaller.utils.hooks import collect_all

ROOT = Path(SPECPATH)

datas = []
binaries = [('C:/Windows/System32/libusb0.dll', '.')]
hiddenimports = ['usb.backend.libusb0', 'usb.core', 'cffi', '_cffi_backend']
hiddenimports += collect_submodules('usb')
tmp_ret = collect_all('soundcard')
datas += tmp_ret[0]; binaries += tmp_ret[1]; hiddenimports += tmp_ret[2]
# R22：运行时窗口图标资源（归档内 assets/app_icon.ico、assets/app_icon.png）
datas += [
    (str(ROOT / 'assets' / 'app_icon.ico'), 'assets'),
    (str(ROOT / 'assets' / 'app_icon.png'), 'assets'),
]

# ── R21：纯 Python 层未用/构建期包（sqlite3/email/ssl/cffi/pycparser/usb/mss/psutil/numpy/PIL 保留）──
EXCLUDES = [
    'setuptools', 'pkg_resources', 'packaging', 'PyInstaller', 'win32ctypes',
    'altgraph', '_pyrepl', 'unittest', 'lib2to3', 'pip', 'wheel',
    'tkinter', 'PIL.ImageTk', 'numpy.testing', 'numpy.tests', 'numpy.f2py',
    'numpy.distutils',
    'PySide6.QtNetwork', 'PySide6.QtSvg', 'PySide6.QtOpenGL',
    'PySide6.QtOpenGLWidgets', 'PySide6.QtPrintSupport', 'PySide6.QtSql',
    'PySide6.QtXml', 'PySide6.QtQml', 'PySide6.QtQuick',
    'PySide6.QtQuickWidgets', 'PySide6.QtDBus', 'PySide6.QtTest',
    'PySide6.QtConcurrent',
]

a = Analysis(
    ['gui/app.py'],
    pathex=['.'],
    binaries=binaries,
    datas=datas,
    hiddenimports=hiddenimports,
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=EXCLUDES,
    noarchive=False,
    optimize=0,
)

# ── R21：剔除未使用的 Qt 运行时组件/翻译/插件（保留 qwindows + styles + QtCore/QtGui/QtWidgets）──
_DROP_PREFIXES = (
    'pyside6\\translations\\',
    'pyside6\\plugins\\imageformats\\',
    'pyside6\\plugins\\iconengines\\',
    'pyside6\\plugins\\generic\\',
    'pyside6\\plugins\\networkinformation\\',
    'pyside6\\plugins\\tls\\',
)
_DROP_EXACT = {
    'pyside6\\opengl32sw.dll',              # 光栅 QWidget 不需要 OpenGL 软回退（~20.6MB raw）
    'pyside6\\plugins\\platforms\\qdirect2d.dll',
    'pyside6\\qt6network.dll', 'pyside6\\qtnetwork.pyd',
    'pyside6\\qt6svg.dll', 'pyside6\\qtsvg.pyd', 'pyside6\\qt6opengl.dll',
    'shiboken6\\qtsvg.pyd', 'shiboken6\\qtnetwork.pyd',
}


def _keep_entry(entry):
    name = str(entry[0]).replace('/', '\\').lower()
    if name in _DROP_EXACT:
        return False
    return not name.startswith(_DROP_PREFIXES)


a.binaries = [e for e in a.binaries if _keep_entry(e)]
a.datas = [e for e in a.datas if _keep_entry(e)]

pyz = PYZ(a.pure)

# ── R21：UPX（--lzma）由 PyInstaller 自动执行；GUARD_CF 的 Qt DLL 与 VC 运行库显式跳过（不要 --force）──
UPX_EXCLUDE = [
    'Qt6Core.dll', 'Qt6Gui.dll', 'Qt6Widgets.dll', 'qwindows.dll',
    'qdirect2d.dll', 'qminimal.dll', 'qoffscreen.dll',
    'MSVCP140.dll', 'MSVCP140_1.dll', 'MSVCP140_2.dll',
    'VCRUNTIME140.dll', 'VCRUNTIME140_1.dll',
    'msvcp140.dll', 'msvcp140_1.dll', 'msvcp140_2.dll',
    'vcruntime140.dll', 'vcruntime140_1.dll',
]

exe = EXE(
    pyz,
    a.scripts,
    a.binaries,
    a.datas,
    [],
    name='瓦尔基里vk03m副屏驱动',
    icon=str(ROOT / 'assets' / 'app_icon.ico'),
    version=str(ROOT / 'version_info.txt'),
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=True,
    upx_exclude=UPX_EXCLUDE,
    runtime_tmpdir=None,
    console=False,
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
)
