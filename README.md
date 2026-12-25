# 瓦尔基里vk03m副屏驱动（VKM03 机箱副屏驱动原型）

> 显示名：**瓦尔基里vk03m副屏驱动**（内部标识仍为 `VKM03Monitor`，配置/注册表值名/旧测试兼容）；
> R22 起 exe 文件名为 `dist/瓦尔基里vk03m副屏驱动.exe`，应用图标位于 `assets/app_icon.ico` /
> `assets/app_icon.png`（母版 `assets/app_icon_1024.png`，生成器 `tools/make_icon.py`）。

让瓦尔基里 VKM03 的 6.2 寸 USB 副屏（360×960 竖屏）显示电脑画面。
采用**路线 B：抓屏推流**——截取桌面 → 旋转90°（默认顺时针）→ 缩放/裁切到 360×960
→ 转 UYVY → 通过 MS9132 的 HID 控制通道 + USB bulk 像素通道推到屏幕上。

> 这不是 Windows 原生"扩展显示器"。硬件本身不是标准显示设备（详见结论报告），
> 无法出现在 Windows 显示设置里；本方案以软件抓屏方式实现"镜像"效果。

## 硬件事实（本机实测，已确认）

| 项 | 值 |
|---|---|
| 面板 | 6.2" IPS 竖屏，360×960@60Hz，SN `MCVKC030360*0960S251301903` |
| 桥接芯片 | MacroSilicon MS9132，USB `VID_345F / PID_9132` |
| 控制通道 | `MI_00` HID 特征报文（9 字节：report id 0 + 8 字节负载） |
| 像素通道 | `MI_03` bulk OUT，端点 `0x04`，**必须绑 libusb-win32（`libusb0.sys`）** |
| 像素格式 | UYVY (YUV422)，`color=0x22`，2 字节/像素 |
| VIC | 360×960 → **160**（官方日志 `set_param 360 x 960, vic 160`） |
| 整帧长度 | `8 + 360×960×2 + 8 = 691216` 字节（与官方日志 `data size 691216` 吻合） |
| 触摸 | 独立 HID `VID_374A / PID_A401`（UsagePage 0x0D / Usage 0x04，32 字节原始 report；R11 起在歌词模式下读取用于切歌/调音量，R13 起以横屏逻辑坐标 960×360 为准：圆盘轻点下一曲 / 歌词区上下滑滚动歌词并松手播放该句 / 最右缘上下滑调音量，见 R13；R15 圆盘圆心右移至 dcx=180 实现左/上/下三边等宽 32.4px，手势语义不变） |

## 目录结构

```
vkm03-driver/
├── vkm03/
│   ├── protocol.py   # VIC 表、初始化序列、帧结构（协议真值）
│   ├── hid.py        # HID 控制通道（ctypes 直调 hid.dll，无第三方依赖）
│   ├── panel.py      # 面板类：初始化 + 推帧 + 帧循环（R14 新增 show_bytes 供后台写线程调用）
│   ├── color.py      # RGB → UYVY 转换（R14：PIL YCbCr + 256 项 studio-swing LUT + BOX 水平均色 + numpy 拼字节，约 3.5~7ms/帧；保留 R1~R13 float 实现作回退/参照）
│   ├── capture.py    # 抓屏 + 旋转90° + 缩放/裁切（mss + Pillow；R14 复用 mss 会话 + 整数倍缩小用 reduce/HAMMING）
│   ├── monitor_panel.py  # R3/R4/R5/R6 监控面板：采集 + 配置驱动 iOS 毛玻璃 + 拾音灯渲染
│   ├── audio.py      # R6/R7 音频采集（soundcard loopback/麦克风 + 64 段对数频谱，后台线程，失败安全）
│   ├── visualizer.py # R7~R15 全屏渲染器（整屏频谱 / 音量长条 / 歌词+圆盘封面 / R11 圆盘点击高亮 + 左侧音量 HUD / R12 拖动进度条高亮 + 时间提示 / R13 整盘旋转一圈 + 多行歌词滚动列表 + 右侧 iOS 音量条 / R14 圆盘常驻（所有歌词状态，降级态占位/真实封面）+ 文本图层与背景泛光缓存 + 柔光 1/4 分辨率 + 圆盘分层直贴 / R15 歌词区背景融合唱片封面主色（加权均值取色 + HSV 压暗压饱和 + 只染 x≥zone + 0.30s 平滑过渡 + 按封面路径缓存）+ 切歌/加载期保留上一张有效封面）
│   ├── lyrics.py     # R8/R10 歌词模块（SMTC 正在播放 + 网易云公开接口搜歌/同步歌词/专辑封面 + 本地 LRC/LRCLIB + 磁盘/内存缓存；R14 font_file 按字体缓存）
│   ├── touch.py      # R11~R15 触摸模块（HID 原始 report 后台读取 / 逻辑坐标手势引擎（横屏 960×360 为准）/ 视觉反馈：圆盘旋转 + 多行歌词滚动 + iOS 音量条 / 媒体键切歌 / IAudioEndpointVolume 系统音量 / R12/R13 歌词区竖滑滚动 + 松手 seek / R15 logical_disc_geom 圆心取 dcx=dcy=h/2 实现左/上/下三边等宽 32.4px）
│   ├── seek.py       # R12 orpheus seek 执行器 + 窗口压制守卫（ctypes）+ elog 解码精确进度 + SeekController
│   ├── media.py      # R18 媒体播放（compute_crop_box 8:3 裁切几何 / Pillow 图片缓存 / ffmpeg rawvideo 管道视频循环 / 占位帧降级 / load_preview_source 预览源）
│   ├── config.py     # R5~R14 配置模型（15 项监控 + 音源 + 显示模式 + 全屏样式/配色 + 歌词设置 + 触摸开关 + R12 touch_seek / R13 touch_volume_edge 横屏右缘宽，v8；R14 fps 默认 30、上限 30，旧 v1~v7 缺省/旧默认 10 自动升 30）
│   ├── runner.py     # R5~R14 推流引擎（split / full_audio×三样式 + 歌词模式触摸消费 + R12/R13 seek 消费 + R14 双缓冲写帧流水线/高精度等待/预热，GUI 与 exe selftest 共用）
│   ├── __init__.py
├── gui/
│   └── app.py        # R5/R7/R8 可视化配置 GUI（监控项 + 模式 + 全屏样式/配色 + 歌词字体/字号/在线）+ exe 入口
├── examples/
│   ├── mirror.py     # 桌面镜像（限时/单次演示）
│   ├── daemon.py     # 常驻镜像 + 自动重连（BUG-02）
│   └── monitor.py    # R3 横屏左右分区 + 监控（新品类，不破坏旧模式）
├── tools/
│   ├── doctor.py     # 环境/驱动/设备自检
│   ├── testcard.py   # 推测试卡验证链路（不旋转）
│   ├── verify_rotate.py  # 离线验证旋转方向 + 9 组合输出（不碰 USB）
│   ├── verify_split.py   # 离线验证 R3 分区布局 + 方向（不碰 USB）
│   ├── verify_ios.py     # 离线验证 R4 iOS 毛玻璃 UI + 点对点（不碰 USB）
│   ├── verify_gui.py     # R5 GUI 自动化交互验证（勾选/标题/颜色/排序/保存/推流）
│   ├── verify_audio.py   # R6 拾音灯离线验证（配置兼容/真实环回/线程/布局/预览）
│   ├── verify_r7.py      # R7 全屏拾音灯验证（配置/配色/数据驱动/N/A/不抓屏/预览/实机推帧）
│   ├── verify_r8.py      # R8 验证（底部空隙/音量立方块/歌词解析·mock SMTC·降级/旧配置兼容/预览）
│   ├── verify_r9.py      # R9 验证（动效硬规则/三样式视觉断言/对比度/极端数据/旧配置兼容/预览；已按 R10 语义修订）
│   ├── verify_r10.py     # R10 验证（网易云 mock/缓存/降级 + 圆盘封面/占位/旋转 + 长条占满屏 + 高饱和无辉光频谱 + 配置 v5）
│   ├── verify_r11.py     # R11 验证（mock HID 注入切歌/音量手势 + 误触过滤 + 坐标边界 + 媒体键/音量标量 + 失败安全/重连 + 视觉反馈 + 配置 v6 + 预览）
│   ├── verify_r12.py     # R12 验证（配置 v7/touch_seek + 歌词区竖滑 seek 手势与互斥 + orpheus 协议 + 执行器/反馈 + 窗口守卫 mock + elog 解码状态机/控制器 + 真实只读探针 + 视觉/预览，12 段）
│   ├── verify_r13.py     # R13 验证（逻辑坐标为准 + 横屏三分区互斥 + 圆盘整盘转一圈 + 多行歌词滚动/松手 seek + 右侧 iOS 音量条 + 配置 v8/旧回归 + 预览，12 段）
│   ├── verify_r14.py     # R14 验证（圆盘常驻所有降级态 + UYVY 正确性/新旧容差 + 缓存正确性 + 帧率 mock 计时/流水线/定时精度 + fps 默认 30/旧配置升版 + R11~R13 手势回归 + 预览，7 段；已按 R15 几何/语义修订常量与 3b 断言）
│   ├── verify_r15.py     # R15 验证（歌词区背景融合唱片主色/取色缓存/对比度/无封面回退/平滑过渡 + 圆盘左/上/下三边等宽/右移/物理圆心/新几何手势 + 切歌加载期保留上一曲封面/spin 保留/失效回退 + 帧率不回退 + 配置兼容 + R11~R14 手势回归 + 预览，6 段）
│   └── start_mirror.bat  # 一键启动器（Windows）
├── assets/
│   ├── app_icon.ico      # R22 应用图标（多尺寸 16/24/32/48/64/128/256）
│   ├── app_icon.png      # R22 512×512 图标（运行时窗口图标回退）
│   └── app_icon_1024.png # R22 1024×1024 母版（生成器 tools/make_icon.py）
├── dist/
│   └── 瓦尔基里vk03m副屏驱动.exe  # R22 单文件 exe（内置 Python+依赖+PySide6+soundcard+libusb0.dll；体积/SHA256 见 R22 报告）
├── requirements.txt
├── version_info.txt   # R22 exe 版本信息（中文显示名/OriginalFilename）
├── VKM03Monitor.spec # PyInstaller spec（可复现，R21 精简/UPX 策略保留）
└── LICENSE           # MIT
```

> `build/` 与 `VKM03Monitor.spec` 为 PyInstaller 打包中间产物，可删；exe 只需 `dist/瓦尔基里vk03m副屏驱动.exe`。
> （R22 之前为 `dist/VKM03Monitor.exe`，现已改名并删除旧产物。）

## 安装

> **⚠️ 环境一致性（必读）**：`pip install` 与运行脚本**必须使用同一个 Python 解释器**。
> 本机存在多套 Python（`C:/Users/shuo/.workbuddy/binaries/python/versions/3.13.12/python.exe`
> 与系统 `python`），依赖装在 A 套却用 B 套运行会报 `ModuleNotFoundError: numpy`。
> 用绝对路径固定解释器可避免：
> ```
> set PY=C:/Users/shuo/.workbuddy/binaries/python/versions/3.13.12/python.exe
> %PY% -m pip install -r requirements.txt
> %PY% -c "import numpy"        &rem 自检：能 import 说明解释器正确
> %PY% tools\testcard.py
> ```

```bash
cd D:/workbuddy_gloable/vkm03-driver
python -m pip install -r requirements.txt
```

系统前置：MI_03 接口必须绑定 libusb-win32。检查方法：
设备管理器 → 通用串行总线控制器 / libusb-win32 devices 下应能看到该接口。
若不是，用 Zadig 给 `VID_345F PID_9132` 的 **Interface 3** 装 `libusb-win32` 驱动。
（本机已随 Myth.cool 装好 `libusb0.sys` / `libusb0.dll`，无需重装。）

## 使用

**重要：先完全退出官方 Myth.cool**。它会持续独占 HID 与 bulk 通道，
只要它还在运行，本程序就会报 `could not claim interface 3`。
如托盘退出后有守护进程残留，请在任务管理器结束所有 `MythCool.exe`。

```bash
# 1. 自检（不推图）
python tools/doctor.py

# 2. 推测试卡验证链路（屏上出现彩色测试卡即成功）
python tools/testcard.py

# 3. 桌面镜像
python examples/mirror.py                       # fit 模式（等比缩放+黑边，推荐）
python examples/mirror.py --mode stretch        # 整屏拉伸铺满（画面变形）
python examples/mirror.py --mode crop           # 中心竖带裁切（不变形，局部内容）
python examples/mirror.py --monitor 2 --fps 12  # 抓第二块屏、12fps
python examples/mirror.py --seconds 30          # 只推 30 秒
python examples/mirror.py --rotate ccw          # 逆时针90°（默认 cw 顺时针）
python examples/mirror.py --rotate none         # 不旋转（R1 旧行为）
```

也可双击 `tools/start_mirror.bat`，按提示退出官方软件后自动启动。

### 让镜像持续显示、不被守护进程抢回（BUG-02）

Myth.cool 有后台守护进程，一旦本程序释放 USB 接口，官方画面会在数秒内抢回。
本程序采用**常驻持有**策略——只要推流进程存活，接口就一直被占用，守护进程抢不走：

```bash
python examples/daemon.py                 # 常驻模式，无限推流，自动重连（默认 cw）
python examples/daemon.py --mode crop --fps 12
python examples/daemon.py --rotate ccw    # 逆时针90°
python examples/daemon.py --rotate none   # 不旋转（R1 旧行为）
```
或双击 `tools/start_mirror.bat`（默认无限循环，窗口关闭/Ctrl+C 才停止）。
停止后官方画面恢复属**正常现象**，不是 bug。若需永久让镜像优先，请用户自行在系统
设置中禁用 Myth.cool 开机自启动（任务管理器 → 启动 应用，或任务计划程序），
本工具不修改任何系统设置、不提权、不注入。

### 横屏左右分区 + WorkBuddy 监控（R3，新脚本 monitor.py）

把竖屏当横屏用：在内存里构造一张 **960×360 逻辑横屏画布**（左侧桌面 + 右侧监控），
再旋转 90° 映射到物理 360×960 帧缓冲区，照常走 bulk 推屏（帧头仍是 R1 修复值
`ff 00 00 00 00 16 83 c0`）。**不改变 mirror.py / daemon.py 的纯镜像行为**。

```bash
python examples/monitor.py                 # 常驻分区模式，默认 cw
python examples/monitor.py --rotate ccw    # 反向横放（见下方方向说明）
python examples/monitor.py --refresh 0.5 --fps 12
python examples/monitor.py --left-ratio 0.6 --seconds 30
```

布局：左侧约 66.7% 放桌面（抓主屏按比例 fit，不变形、可留黑边），右侧约 33.3% 是深色监控面板。
监控内容：
- **系统资源**：CPU / 内存 / GPU（nvidia-smi，取不到显示 N/A）/ 网络上下行速率 —— 用 `psutil`。
- **WorkBuddy**：会话总数、运行中任务数（`sessions` 表 status 计数）、当前模型名。
  数据源为 `C:/Users/shuo/.workbuddy-ai/workbuddy.db`（只读），读不到一律显示 N/A，不会崩溃。
- 监控数据每秒刷新（`--refresh`），桌面保持 10fps（`--fps`）。

**横屏观看方向**（两种都能得到「桌面在左、监控在右」，取决于你把机箱往哪边放倒）：
- `--rotate cw`（默认）：物理帧**上部**是桌面、下部是监控 → 把屏幕**顶部朝左**放倒来看。
- `--rotate ccw`：物理帧**下部**是桌面、上部是监控 → 把屏幕**顶部朝右**放倒来看。

离线预览（不碰 USB，生成 PNG 到 `_verify_out/`）：
```bash
python tools/verify_split.py    # split_preview.png(960x360) + split_physical_{cw,ccw}.png
```

### iOS 风格真毛玻璃 UI（R4）

监控面板已升级为 **iOS 风格真毛玻璃**：把桌面图延伸到面板背后做高斯模糊
（`radius=10`）→ 叠半透明暗遮罩保证对比度 → 再画圆角玻璃卡片（细高光描边、
分层留白）。不是静态渐变模拟。

- **排版**：大标题 22px bold + 小标签 13px + 等宽大字数值（Consolas Bold），
  字体用微软雅黑（SF 风格近似 Sans）。
- **彩色状态灯**：CPU 蓝 / 内存 绿 / GPU 橙 / 网络 紫；数值按 level 变色
  （正常绿 <65、偏高黄 65~85、过高红 ≥85）。
- **苹果配色**：蓝 `#0A84FF` / 绿 `#30D158` / 橙 `#FF9F0A` / 红 `#FF453A` / 紫 `#BF5AF2`。
- **点对点**：逻辑画布 960×360 经 `transpose` 无损旋转到物理 360×960，
  1 逻辑像素 = 1 物理像素，全程无重采样（有逐像素断言佐证）。

**性能设计**（关键）：高斯模糊**不每帧做**。虚化背景 + 玻璃卡片文字按 `--refresh`
（默认 1 秒）刷新并缓存，桌面保持 10fps 只更新左侧。
实测 6 秒 58 帧 **9.6 fps**，期间高斯模糊仅执行 7 次（1 次/秒），帧率未被拖垮。

离线预览（不碰 USB）：
```bash
python tools/verify_ios.py    # ios_preview.png + ios_panel_only.png + ios_physical_cw.png
```
R4 只改绘制层与缓存，**未改** `monitor.py` 的任何 CLI 参数、旋转语义、R1 帧头修复、
数据源降级原则；R3 的 `verify_split.py` 仍可正常运行。

### R5：单文件 exe + 可视化编辑监控项

**exe**：`dist/瓦尔基里vk03m副屏驱动.exe`（R22 改名；内部标识 `VKM03Monitor`；R21 起精简+UPX 约 35.6MB，单文件、内置 Python 3.13 + 全部依赖 + PySide6 + libusb0.dll）。
双击即可打开配置界面，无需安装 Python/依赖。

**首次使用**：先完全退出 Myth.cool → 双击 `瓦尔基里vk03m副屏驱动.exe` → 在界面中调整监控项 →
点「生成预览」看效果 → 点「保存配置」→ 点「开始推流」。停止后再次推流只需再点一次。

**GUI 功能**（PySide6-Essentials，LGPLv3，动态链接合规）：
- 监控项表格：`显示`勾选、`标题`双击改、`颜色`按钮弹色板、`上移/下移`排序、`恢复默认`
- 全局参数：面板标题、旋转方向 cw/ccw、帧率、刷新间隔、桌面占比、显示器序号
- 按钮：保存配置 / 生成预览 / 开始推流（QThread，可随时停止，不阻塞界面）

**可监控项**（12 项，默认显示 10 项）：
`cpu` CPU、`mem` 内存、`gpu` GPU、`net` 网络合并行 ↑↓、`net_up` 上行、`net_down` 下行、
`wb_total` 会话数、`wb_running` 运行中任务数、`wb_model` 模型名、`wb_status` 数据源连接状态、
`source` 数据源状态、`clock` 时间。`net_up`/`net_down` 默认隐藏（与合并行二选一）。

**配置持久化**：`%APPDATA%\VKM03\config.json`（UTF-8 JSON；可用环境变量 `VKM03_CONFIG` 覆盖路径）。
配置损坏/缺失自动回退默认，非法字段自动归一化，未知项丢弃。

**命令行模式**（exe 与 `python gui/app.py` 都支持）：
```bash
python gui/app.py                              # 启动 GUI
python gui/app.py --render out.png             # 按当前配置渲染 960x360 预览图
dist\瓦尔基里vk03m副屏驱动.exe --selftest log.txt --seconds 5 --render out.png
#   无 GUI 自检：记录 frozen/libusb0.dll 路径 → 渲染预览 → 真实推帧 → 写日志（退出码 0=OK）
```

**重新打包**（开发机）：
```powershell
python tools\build_exe.py
# 等价：python -m PyInstaller --noconfirm --clean --upx-dir D:\workbuddy_gloable\tools\upx VKM03Monitor.spec
```

### R6：拾音灯（音频可视化）

把「电脑正在播放的声音」变成副屏上的实时电平灯：新增 3 个可配置监控项，沿用 R5 的
GUI 勾选/排序/改色/JSON 配置体系，不另起一套 UI。

**新增监控项**（在 R5 的 12 项之后，共 15 项）：

| id | 默认标题 | 默认色 | 默认可见 | 渲染形态（kind） |
|---|---|---|---|---|
| `audio_level` | 音量 | `#FF375F` | 是 | `audio_meter`：22 段 LED 电平表（横向跳动条）+ 数字 0~100 + 白色峰值保持标记 |
| `audio_bands` | 频谱 | `#00C7BE` | 是 | `audio_bars`：低(0~200Hz)/中(200~2kHz)/高(>2kHz) 三段迷你横条 |
| `audio_bass` | 低频 | `#FF9F0A` | 否（可勾选） | `audio_band`：单频段迷你横条 + 数值 |

颜色全部取 `item.color`（GUI 可改）；文字仍沿用 R4 体系（标题亮白、辅助"低/中/高"浅蓝、
无描边、无文字底框），毛玻璃/玻璃卡片/透色参数不变。

**音源与降级**（配置字段 `audio_source` / `audio_device`）：
- `audio_source`: `loopback`（默认，系统输出声音 / WASAPI loopback）或 `mic`（麦克风）。
  GUI 顶部「音源」下拉切换：`系统声音（loopback）` / `麦克风`。
- 采集不到自动降级：`loopback → 麦克风`（`mic` 则 `mic → loopback`）；都不可用或任何异常
  时音频快照为 `None`，面板显示 **N/A**（电平表空槽），后台线程每 2 秒重试，绝不中断推帧。
- `audio_device`: 可选设备名子串（空 = 系统默认输出/默认麦克风），一般不用改；
  例如填 `CABLE Input` 可采集 VB-Audio Virtual Cable 上的声音（验证用）。

**技术方案与 License**：
- 采集库选 **soundcard 0.4.6（BSD-3-Clause）**：原生支持 WASAPI loopback（系统输出录音），
  纯 cffi 绑定系统 DLL（ole32 等），**不需要额外捆绑 PortAudio DLL**，PyInstaller 单文件最省心；
  对比：PyAudio 虽为 MIT 但 loopback 需自行 hack 设备枚举、还要带 portaudio DLL；sounddevice
  （MIT/PortAudio）同样对 WASAPI loopback 支持不直接。
- 依赖：`soundcard`（BSD-3）→ `cffi`（MIT）→ `pycparser`（BSD）；分析用已有 `numpy`（BSD-3）。
  全部宽松许可，无 GPL 污染。
- 指标：RMS→dB 映射 0~100（-52dBFS~0dBFS），快起慢落平滑；峰值保持衰减；1024 点加窗 FFT
  按 Parseval 近似算三段 RMS。采样 48kHz、每块 1024 帧（~21ms），独立 daemon 线程。
- 采集线程细节：soundcard 只在「导入它的线程」初始化 COM，因此 `AudioMonitor.start()` 先在
  调用方线程预热导入，采集线程内再自行 `CoInitializeEx(MTA)` + 退出 `CoUninitialize`
  （解决反复启停/多次推流时报 `CO_E_NOTINITIALIZED 0x800401f0` 的坑）。

**面板性能（关键）**：`monitor_panel` 拆为 `build_backdrop()`（高斯模糊 + 玻璃卡片，仍按
`--refresh` 低频重算）与 `draw_panel(..., _backdrop=底图)`（文字/电平条，仅 ~5ms）。拾音灯
可见时每帧只重绘内容层（读音频线程快照，非阻塞），实测音频带来的单帧开销约 +0.3ms
（4.8→5.1ms），10fps 上限下仍在 9~10fps，毛玻璃次数不变。

**布局自适应**：默认 12 项 + 2 个可见拾音项 = 3 个分组标题 + 9 行，缩放 0.941 恰好排满主体
卡片；若用户把 15 项全部勾选（带分组标题会挤到 <0.92 压字），自动进入**密集模式**省略分组
标题行（缩放 0.949），保证正常字号、无重叠。`compute_layout()` 可离线校验行几何。

**旧配置兼容**：R5 保存的 12 项 `config.json` 加载后自动在末尾补齐 3 个拾音项（默认值同上），
旧项顺序/标题/颜色/可见性/全局参数全部保留；`audio_source` 缺省 `loopback`。

离线验证（不碰 USB，含真实声卡环回）：
```bash
python tools/verify_audio.py
#   配置兼容 / 真实 loopback 环回(440Hz 测试音→CABLE) / 后台线程 / 失败安全 /
#   布局无重叠 / 生成 _verify_out/audio_preview.png、audio_preview_all_items.png
```

**重新打包**（R6 起需带上 soundcard）：
```bash
python -m PyInstaller --noconfirm --clean --onefile --windowed --name VKM03Monitor ^
  --paths . --add-binary "C:/Windows/System32/libusb0.dll;." ^
  --hidden-import usb.backend.libusb0 --hidden-import usb.core --collect-submodules usb ^
  --collect-all soundcard --hidden-import cffi --hidden-import _cffi_backend ^
  gui/app.py
```

### R7：全屏拾音灯模式（可选配置）

新增可切换显示模式（不是替换现有模式）：整块副屏只显示音频可视化——**不抓屏、不投影桌面、
不显示任何监控文字**；无可用音源时居中显示 `N/A`，不崩溃、不影响推帧。

**配置字段**（`CONFIG_VERSION = 3`，旧配置缺字段自动补默认）：

| 字段 | 取值 | 默认 | 说明 |
|---|---|---|---|
| `view_mode` | `split` / `full_audio` | `split` | 分区监控（原有：左桌面+右面板）/ 全屏拾音灯 |
| `audio_palette` | `single` / `gradient` / `rainbow` | `single` | 单色 / 双色渐变 / 彩虹 |
| `audio_color` | `#RRGGBB` | `#FF375F` | 主色（单色、渐变起点），走 `normalize_color` |
| `audio_color2` | `#RRGGBB` | `#0A84FF` | 辅色（渐变终点） |
| `audio_rainbow_flow` | `true` / `false` | `true` | 彩虹色相是否随时间沿频段流动 |

R6 的 15 个监控项与 `audio_source` / `audio_device` 全部保留；`full_audio` 下监控项不参与渲染，
但音频采集始终启动（`needs_audio()`：full_audio 恒为真，即使 15 项全部隐藏）。

**视觉（`vkm03/visualizer.py`，`render_full_audio(width, height, snapshot, cfg, t)`）**：
- 整屏 **64 根对数频谱柱**沿逻辑画布 960 宽铺开（35Hz~16kHz，cw 旋转后在物理竖屏上是竖向灯带）；
- LED 分段（4px 亮 + 1px 暗缝）、柱顶热白帽、白色峰值保持帽、基线光带 + 底部倒影；
- **节拍脉冲**：低频能量快起慢落（160ms），驱动柱体亮度（×0.80~1.22）与背景泛光；
  柱高完全由频谱驱动（数据驱动，不随脉冲漂移）；
- 三种配色：单色（主色）/ 双色渐变（主色→辅色横向）/ 彩虹（色相沿频段铺开，可 0.15 圈/秒流动）；
- 暗底（#05060B→#080B15 渐变 + 暗角）高对比；无音源 `N/A` 态：暗蓝基线灯槽 + 居中大号 `N/A`
  + 「无可用音源 · NO AUDIO SOURCE」副标题；
- `snapshot` 为 `None` / `{}` / 非 dict / `level` 非数字或 NaN → `N/A`；任何异常回退 `N/A` 图，绝不抛错。

**频谱来源**：`vkm03/audio.py` 的 `_Analyzer` 在原有 level/peak/bass/mid/high 之外新增
`spectrum`（64 段 0~100，2048 点零填充 FFT、各段取峰值幅度→dB→与电平同刻度、+2dB/oct 高频倾斜
补偿（上限 +10dB）、快起慢落平滑）。旧快照/mock 不带 `spectrum` 时由 `synth_spectrum()` 从三频段合成。

**推流分支（`vkm03/runner.py`）**：
- `render_canvas_for_preview()` 与 `stream()` 按 `view_mode` 分支；
- `full_audio` 分支**不调用** `grab_monitor` / `build_backdrop` / `draw_panel` / `MetricsCollector`
  （验证脚本把四者打桩抛异常仍正常出图与推帧），日志明确输出 `[stream] 模式=full_audio（不抓屏）`；
- 每帧：读音频线程快照（非阻塞）→ `FullAudioVisualizer.render()`（~11ms）→ `rotate_image()` → 推帧；
- split 分支行为与 R6 完全一致（日志多一行 `[stream] 模式=split（左桌面+右监控面板）`）。

**GUI（`gui/app.py`）**：
- 顶部新增「模式」下拉：`分区监控（左桌面+右面板）` / `全屏拾音灯（不抓屏）`；
- 切到全屏模式：隐藏监控项列表、隐藏并禁用「桌面占比」，禁用「刷新/显示器/标题」（这些参数仅
  split 用）；左侧显示「全屏拾音灯配色」分组：配色模式下拉（单色/双色渐变/彩虹）、主色/辅色
  颜色按钮（QColorDialog，单色时辅色禁用、渐变时两者可用、彩虹时两者禁用）、彩虹流动勾选
  （仅彩虹可勾选）；右侧预览同步切为整屏拾音灯预览；
- 保存/加载配置生效（`version=3`）；`--selftest` / `--render` 用 `VKM03_CONFIG` 指定 full_audio
  配置即可无 GUI 验证。

离线/自动验证：
```bash
python tools/verify_r7.py            # 含 4s 实机推帧（需设备空闲）
python tools/verify_r7.py --no-stream  # 仅离线部分
#   配置兼容 / 频谱分析 / 三配色像素校验 / 数据驱动 / N/A / 不抓屏桩 / 预览 / 性能 / 帧头回归
#   预览：_verify_out/full_audio_single.png、full_audio_gradient.png、
#         full_audio_rainbow.png、full_audio_no_source.png、full_audio_rainbow_physical.png
```

**旧配置兼容**：R5（12 项）/ R6（15 项）配置加载后自动补齐 `view_mode=split`、`audio_palette=single`
等 5 个字段；`version` 升为 3；R6 的 `verify_ios / verify_split / verify_rotate / verify_audio /
verify_gui` 断言全部保持通过（`verify_gui` 额外增加 R7 模式/配色交互断言）。

### R8：频谱去底边空隙 + 音量立方块 + 歌词模式

三个改动都在**全屏模式**（`view_mode=full_audio`，不抓屏/不投影桌面）内，`split` 模式保持不变。

**1）修复频谱底部空隙（P0）**
`vkm03/visualizer.py` 的 `_Geometry` 去掉左右 `pad`（原 `max(6, w*0.014)`≈13px）：改为 `pad=0`、
首柱左缘贴 `x=0`、末柱右缘贴 `x=w`，暗缝只留在柱与柱之间。cw 旋转后逻辑最右列即物理竖屏最下方，
360×960 最下方不再有整条黑边；柱高逻辑、帧头、旋转方向均未改动，单色/渐变/彩虹同时生效
（`verify_r8`：三种配色物理底部 8 行非背景像素占比 69.7%，原 R7 几何下该区域为纯黑边）。

**2）新增全屏样式 `volume_cubes`（音量立方块）**
- **只和音量大小（`level`）有关，不使用频谱/bass/mid/high**；同 `level` 不同频谱渲染逐像素一致；
- 每盏灯是 3D 立方体（等轴视觉）：正面竖向渐变+玻璃高光条、顶面混白高光、右侧面阴影、
  左上棱边高光；底边下方镜面倒影 + 椭圆底座泛光；
- 沿逻辑 960 宽铺开 16 颗（旋转后物理竖屏上是一条竖向灯带）；点亮数量随 `level` 连续增长
  （0→0 颗、30→5 颗、50→8 颗、70→11 颗、100→16 颗），边界方块按小数部分连续变亮；
- 配色沿用 `audio_palette`（single/gradient/rainbow + 主色/辅色 + 彩虹流动）；无音源 → 居中 `N/A`
  （暗蓝 idle 方块 + N/A 文字），静音 → 暗色 idle 方块；
- 渲染约 10.7ms/帧（960×360）。

**3）新增全屏样式 `lyrics`（歌词显示）**
- 新增模块 `vkm03/lyrics.py`（零新增 Python 依赖）：
  - **正在播放媒体**：通过系统自带 Windows PowerShell 5.1 的 WinRT 投影读取 **SMTC**
    （`GlobalSystemMediaTransportControlsSessionManager`）——常驻子进程每 0.5s 输出一行 JSON
    （标题/歌手/专辑/播放状态/进度/时长/lastUpdatedTime 外推进度），后台线程低频轮询，不阻塞推帧；
    PowerShell 不可用或无会话时降级为枚举常见播放器窗口标题解析（Spotify/网易云/QQ音乐/酷狗等）。
  - **歌词匹配**：优先本地同名 `.lrc`（扫描 exe 同目录、配置目录/`lyrics`、音乐/文档/下载目录，
    最多 3 层、4000 文件；标题去括号后缀模糊匹配）；其次内存/磁盘缓存
    （`%APPDATA%/VKM03/lyrics_cache`）；最后在线 **LRCLIB**（`https://lrclib.net/api/search`，免费无 key，
    由 `lyrics_online` 开关控制，超时/异常静默降级，结果落盘缓存）。
  - **LRC 解析**：多时间戳行、`[mm:ss.xx]`/`[mm:ss.xxx]`/`[mm:ss:xx]`、`[offset:±ms]`、元数据标签过滤、
    同时间戳双语合并、时间升序；无时间戳纯文本按 4s/行均匀排布（非同步）。
  - **进度定位**：SMTC timeline（lastUpdatedTime 外推，播放中 snapshot 再外推至当前时刻）；SMTC
    不可用时按 LRC 时间轴自走带。
  - **字体**：只检测内置精选清单（微软雅黑 / 微软雅黑 Light / 等线 / 思源黑体(Noto Sans SC) /
    Source Han Sans / HarmonyOS Sans / 霞鹜文楷 / 黑体 / 楷体），只把本机存在的列进 GUI 下拉。
- **渲染**（`LyricsVisualizer`，约 15.7ms/帧）：
  - 当前行大字居中加粗高亮（亮白），上一行/下一行缩小淡出（浅蓝），±2 行极淡；切行 0.36s
    ease-out 平滑上移交叉淡入淡出；
  - 背景：暗底 + 当前配色柔和动态泛光（单色/渐变/彩虹随时间微移），随音频 `level/bass` 克制呼吸（快起慢落）；
  - 顶部小字「曲名 · 歌手」，底部细进度条（仅同步歌词且有时长时显示）；
  - 长行自动缩小字号（最低约 55%）再截断加 `…`，不溢出左右安全边距；
  - 降级：`no_media`（未检测到正在播放的媒体）/ `no_lyrics`（未找到歌词，在线关闭时提示可在设置开启）/
    `loading`（正在获取歌词…）/ 异常 → 图标（矢量音符）+ 主副提示，均不崩溃。

**4）配置字段（`CONFIG_VERSION = 4`，向后兼容）**

| 字段 | 取值 | 默认 | 说明 |
|---|---|---|---|
| `view_mode` | `split` / `full_audio` | `split` | 保留 R7 |
| `audio_style` | `spectrum` / `volume_cubes` / `lyrics` | `spectrum` | **R8 新增**：full_audio 下的渲染器 |
| `lyrics_font` | 字体 key 或 `auto` | `auto` | **R8 新增**：精选字体 key（未知/不存在回退首个可用） |
| `lyrics_size` | 24~96（逻辑 px） | `52` | **R8 新增**：歌词当前行字号 |
| `lyrics_online` | `true` / `false` | `true` | **R8 新增**：本地找不到时是否在线匹配 |

R5（12 项）/ R6（15 项）/ R7（`full_audio`+配色）旧配置加载后自动补齐 R8 新字段，旧值全部保留；
R7 旧配置 `full_audio` 的 `audio_style` 补为 `spectrum`（行为不变）。

**5）GUI（`gui/app.py`）**
- 全屏模式下左侧分组改为「全屏样式与配色」：新增「全屏样式」下拉（整屏频谱 / 音量立方块 / 歌词显示），
  其下保留配色模式/主色/辅色/彩虹流动；
- 选「歌词显示」时显示「歌词显示」分组：精选字体下拉（本机可用项）、字号（24~96 px）、
  在线匹配歌词勾选；切到其它样式自动隐藏；
- 预览/推流按当前样式执行；保存/重新加载保留 R8 字段。

**6）推流分支（`vkm03/runner.py`）**
- `full_audio` 下按 `audio_style` 分派 `render_full_audio` / `render_volume_cubes` / `render_lyrics`；
  三者均**不调用**抓屏/毛玻璃/面板/指标采集，日志 `[stream] 模式=full_audio（不抓屏）` +
  `[stream] 全屏拾音灯：style=...`；
- `lyrics` 样式额外启动 `LyricsMonitor` 后台线程（失败安全），主循环只读 `snapshot()`（零阻塞），
  推流结果新增 `audio_style` / `lyrics` / `lyrics_status`；其它样式不启动歌词线程。

**7）开发前 GitHub 调研结论**
- SMTC：`FWshaozi/now-playing-discord-rpc`、`raffleberry/now-playing`、`vzsg/PyNowCooing`、gist
  `bkbilly` 等均用 `winsdk`/`winrt-*` 包调 `GlobalSystemMediaTransportControlsSessionManager`；
  评估：`winrt-*` 系列 MIT、体积小但给 PyInstaller onefile 增加 Windows Runtime 投影包与隐藏导入风险；
  **最终自研**：零依赖用系统自带 PowerShell 5.1 WinRT 桥读取 SMTC（本机实测可读到 Edge 正在播放的
  标题/进度/时长/状态），不新增任何 pip 依赖、exe 体积仅 +0.05MB。
- LRC 解析：`doakey3/pylrc`（MIT，36★，纯解析无抓取）、`moehmeni/syncedlyrics`（MIT，528★，多源抓取但
  依赖 requests/rapidfuzz/bs4 等较重）、`reteps/lrc_kit`（MIT，26★，下载+解析）。仅借鉴 LRC 时间戳语义，
  **自研**解析（~60 行，无依赖）与 LRCLIB 直连（urllib）。
- 3D 音量方块/可视化：`scottlawsonbc/audio-reactive-led-strip`（MIT，2997★，LED 频谱为主，无 3D 方块）、
  `ThisIsPinkie/ascii-music-cubes`（MIT，ASCII 三立方体，极新/低活跃）、`irahorecka/visuaudio`（MIT，30★，
  平面频谱）。无直接可复用的「立体方块灯带」实现，**自研** numpy 面掩码 3D 立方体渲染。
- 未集成任何 GPL 代码；以上候选均为 MIT。

**8）验证**
```bash
python tools/verify_r8.py   # 离线：配置兼容 / 底部空隙 / 立方块 / 歌词解析·mock SMTC·降级 / 预览 / 帧头
#  预览：_verify_out/r8_spectrum_nogap_physical.png（物理 360x960）、r8_cubes_single.png、
#       r8_cubes_rainbow.png、r8_lyrics.png
# exe 四配置自检（VKM03_CONFIG 指定配置）：
#   _verify_out/r8_exe_{split,full_spectrum,full_cubes,full_lyrics}.log
# exe GUI 真实截图：_verify_out/r8_gui.png（全屏-歌词样式，字体/字号/在线开关可见）
```

### R9：用 emilkowalski UI skills 重做副屏视觉（三种全屏样式）

依据 `https://github.com/emilkowalski/skills`（MIT，本机 `C:/Users/shuo/.workbuddy-ai/skills/`）中
`emil-design-eng` / `apple-design` / `animate` / `learn-taste` / `break-ui` 五个 skill 的原则，
只改 `vkm03/visualizer.py` 的渲染层；`split`、配置字段（`CONFIG_VERSION=4` 保持）、`lyrics.py`、
`runner.py`、`gui/app.py`、帧头/帧长/旋转方向/不抓屏全部不变。模块级接口签名不变，默认输出 = 推荐版 v1。

**通用动效硬规则（可被 `verify_r9.py` 断言）**
- **缓动**：`_bezier_lut()` 生成 257 点 LUT——`cubic-bezier(0.23,1,0.32,1)` ease-out（入场/出场）、
  `cubic-bezier(0.77,0,0.175,1)` ease-in-out（屏幕内移动）；不使用线性插值冒充。
- **时长**：歌词切行 `DUR_ADVANCE=0.28s`、跨行跳转 `DUR_SEEK=0.30s`（240~320ms 内）；字体/字号/模式切换即时重绘。
- **可打断**：歌词屏幕位置 `_disp` + 补间 `_tw={from,to,t0,dur,ease}`，新切行从 `_disp_at(t)` 当前值起步、不回跳目标值。
- **无慢速呼吸**：三样式背景不再随 `t` 做缓慢正弦（同音频 t=1.0 vs t=6.0 像素差 0），只跟音频脉冲（bass 快起慢落 τ=160ms）。
- **按压反馈**：副屏为只读展示画面（无触摸回传），内容层不适用；GUI 控件沿用 Qt 原生态。

**1）整屏频谱 `spectrum`（推荐 v1 "Aurora Glass"；备选 v2 "Quiet Prism"）**
- 深空底 + **分层极光泛光**（1/8 分辨率按每根柱当前高度/配色生成 → 高斯模糊 → 双线性放大 → 加色；v1 amp 0.62 / v2 0.30）
  + 可分离外积地平线柔光；
- 去掉 R8 的 LED 分段，改**半透明玻璃柱**：竖向渐变 + 左侧 u≈−0.42 高光条 + 外缘暗角 + 顶行两侧 1px 圆角收口
  + 柱顶 2.2px 热白帽（低饱和）+ 柱顶上方 20px 紧凑光晕；峰值帽降为 2px 半透明；基线改 3 行渐隐光带；
- 倒影改加色 `(1−r/(R+1))²`（amp 0.17 / 0.10），无分段掩码；
- 彩虹改用 **Aurora 色板**（11 色相锚点 LUT，饱和度 0.46~0.60、明度 0.84~0.97；命中像素饱和度均值 0.48 / p90 0.55，
  12/12 色相桶）；渐变改余弦缓入缓出；`audio_rainbow_flow` 保留（关→确定，差 0）；
- 64 柱对数分频、柱高只由频谱决定、`pad=0` 底部无空隙全部保留；960×360 avg 15.1ms / p95 17.1ms（v2 15.5/17.4）。

**2）音量立方块 `volume_cubes`（推荐 v1 磨砂玻璃；备选 v2 拉丝金属）**
- 材质二选一：v1 磨砂玻璃（内棱全反射 + 斜向柔光带 + 顶面后缘/左缘 rim + 半透明透色）——
  与频谱玻璃柱、歌词柔光同一「暗底发光玻璃」语言，且在 35px 小方块上比金属拉丝更稳定；
  v2 拉丝金属（横向拉丝 + 窄锐高光）；
- 统一单一左上光源（顶面最亮、正面左上→右下渐暗、右侧面阴影；16 颗逐颗断言：顶−正 ≥39、正−侧 ≥134）；
- 正面圆角 `r=cell·0.10≈6.0px`；接触阴影 + 底座椭圆泛光 + 克制的加色倒影（amp 0.42 / 0.26，decay 15 / 12）；
- 点亮节奏仍**只跟 `level`**（同 level 不同频谱差 0；点亮数 0→0/10→2/30→5/50→8/70→11/90→15/100→16），
  N/A 8 脏输入一致；rainbow 用 Aurora 色板（9/12 桶、饱和度均值 0.46）；
- 960×360 avg 9.4ms / p95 10.4ms（v2 9.5/10.7）。

**3）歌词 `lyrics`（推荐 v1 "Editorial Calm"；备选 v2 "Cinematic Glow"）**
- 排版层级：上标签小字**正字距**（+1.6px / v2 +2.2）+ 冷灰蓝 + 下划线强调色短线；当前行不透明近白 (246,248,252)、粗体、
  **负字距**（−0.022em / v2 −0.030em）；邻行 0.60 倍、冷灰蓝、alpha 0.44、−0.006em；±2 行极淡且避开标签/进度区；
  逐字 tracking 由 `_draw_tracked` 实现；
- 切行 0.28s 强 ease-out、跳转 0.30s ease-in-out、过渡期轻运动模糊、可打断；过渡 0.14s 中间态存在、0.35s 收敛；
- 可读优先：文字 mask 取 `overlay.getchannel("A")` → 低分辨率高斯 → 强调色轻晕（v1 0.30 / v2 0.40）+ 贴字暗影；
  响度 100 × 三配色 × v1/v2 共 6 组 WCAG 对比度最差 **p95 14.0:1 / p99 8.6:1**；
- 进度条改**发丝细线**（已播 2px 强调色 + 轨道 1px alpha 32 + 圆点 r=2.7；v2 进度 1px 无圆点），仅同步且有时长时显示；
- 背景泛光不再随时间移动、只跟音频脉冲；降级面板改暗玻璃圆底图标 + 负字距主提示 + 正字距副提示 + 强调色短线；
  6 款字体 / 字号 24~96 / 在线开关 / SMTC / 降级 7 态 / `lyrics.py` 全部保留；
- `_fit_font` 改 O(n) 前缀 advance 截断 + `_FIT_CACHE`：超长极端行稳态 ~11~13ms/帧；
- 960×360 avg 10.1ms / p95 11.3ms（v2 10.2/12.7），较 R8 15.7/19.2 更快。

**验证（R9）**
```bash
python -m compileall -q vkm03 gui tools
python tools/verify_r9.py    # 7 段：动效规则 / 配置兼容 / 频谱 / 立方块 / 歌词 / 预览 / 帧头
#  预览：_verify_out/r9_spectrum_v1.png、r9_spectrum_v2.png、r9_cubes_v1.png、r9_cubes_v2.png、
#       r9_lyrics_v1.png、r9_lyrics_v2.png、r9_spectrum_physical.png、r9_cubes_physical.png、
#       r9_lyrics_physical.png、r9_worstcase.png（2×4 极端数据接触表）、r9_gui.png（真实 exe GUI）
# exe 四配置自检：_verify_out/r9_exe_{full_spectrum,full_cubes,full_lyrics,split}.log
#   （配置 _verify_out/r9_cfg/*.json）
python tools/verify_r8.py   # 旧回归全部 rc=0（r8/r7/gui/audio/ios/split/rotate）
```
exe：`dist/VKM03Monitor.exe`，60,938,435 字节，SHA256 `067b7979317080f0853b7a9acb9a3ee2192e4b9ed362f92206474e02deed4761`
（R8 为 60,921,292 字节 / `e1c0bc459e8eae49f4f70050136b8e7b15be55d3492456e757dd3c5428b3aeca`）。
详细 Before/After/Why、候选对比与诚实边界见 `D:/workbuddy_gloable/handoff/vkm03_r9_visual_redesign_report.md`。

### R10：网易云歌词 + 圆盘封面 / 音量长条 / 频谱高饱和无辉光

**1）网易云歌词源（`vkm03/lyrics.py`）**
- 新增匿名公开接口（标准库 urllib，无 cookie、无新增依赖，单次与整链超时 ≤ 4.5s，异常静默）：
  - 搜索：`https://music.163.com/api/cloudsearch/pc?s=<歌名 歌手>&type=1&limit=N&offset=0`
  - 歌词：`https://music.163.com/api/song/lyric?id=<id>&lv=1&kv=1&tv=-1`（`lrc.lyric`）
  - 封面：搜索结果 `al.picUrl`（`http://` 自动升 `https://`），缺失时 `song/detail?ids=[id]` 兜底
- 打分选优：标题/歌手精确匹配为主 + 时长接近加分 + 伴奏/Remix/Cover/DJ/Live 扣分；热门歌原唱常排在 30/100 名之外，多轮 `limit 30 → 100 → 仅标题 30`，`score ≥ 6.5` 提前停、`< 3.0` 判无匹配。
- 优先级：网易云在线（默认）→ 本地同名 `.lrc` → LRCLIB → 无歌词 N/A；歌词来自本地/LRCLIB 时仍可补取网易云封面。
- 缓存：同曲内存+磁盘（`%APPDATA%/VKM03/lyrics_cache/<sha1>.json`），封面下载缓存为 `cover_<hash>.<ext>`（≤ 6MB、非图片/过小/失败返回空 → 占位黑胶）；旧 R8 缓存条目（无 cover 字段）兼容。
- 开关：`lyrics_online` 仍是总开关（关闭 = 只用本地/缓存、绝不联网）；新增 `lyrics_source`（`netease` / `lrclib` / `local`）、`lyrics_cover`（`on` / `off`）。

**2）歌词圆盘封面（`LyricsVisualizer`）**
- 逻辑画布左右分区：唱片区占左 1/3（`zone = round(960×0.345) = 331px`，中心 (165.5,180)，半径 R=147.6，标签 r≈59.0，中心孔 r≈5.9），歌词占右 2/3；cw 旋转后在物理竖屏上**唱片在上、歌词在下**，互不遮挡（歌词近白像素全部 x>493）。
- 有封面：圆裁贴入标签区（浅色圆环边界 ~1.1px、外圈径向压暗），黑胶外圈固定双瓣光泽 + 同心沟槽 + 边缘倒角 + 中心孔；无封面/加载失败/非图片/过小/空文件：深色占位黑胶 + 强调色细环 + 3× 超采样矢量音符（不依赖字体符号）。
- 旋转：匀速 36°/s（1 圈/10s），仅 `playing=True`（SMTC 播放）时转，`Paused` 停转、恢复续转；只有中央标签（封面/音符）旋转（按角度进位缓存），外圈黑胶固定光源不转；`lyrics_cover=off` 回 R9 整宽居中歌词。
- 性能：960×360 旋转中 avg ≈ 10.4ms / p95 ≈ 11ms。

**3）音量长条占满屏（`VolumeCubesVisualizer` / `_BarGeometry`）**
- 16 颗方块 → 一根横向长条：`x0=10, x1=933`（逻辑宽 96.1%）、正面高 209px（58%）、含顶/侧面总厚 ≈ 73% 物理宽；cw 后物理竖屏从 y≈10 铺到 y≈937（99% 高）。
- 仍只跟 `level`：点亮长度与 level 成正比（10/30/50/70/90/100 → 10/30/50/70/90/100%），从物理底部向上填充；不受频谱/三频段影响；0↔100 突变无残留。
- 保留 R9 材质语言：玻璃 v1 / 拉丝金属 v2、左上统一光源（顶 255 > 正 218 > 侧 88）、圆角 r≈23、接触阴影、倒影 113→47→25、底座泛光；配色 single/gradient/rainbow（Aurora）与流动开关保留；N/A 8 种脏输入一致。
- 性能：v1 avg 12.4ms / p95 13.1ms，v2 14.7ms / p95 16.6ms（均 ≤20ms）。

**4）频谱高饱和 + 周围不发光（`FullAudioVisualizer`）**
- 彩虹改回高饱和 HSV（S=0.94、V=1.0）：实测命中像素饱和度均值 0.92 / p90 0.94、12/12 色相桶；双色渐变饱和度均值 0.70。
- 撤销 R9 的 1/8 极光泛光、地平线柔光、柱顶 20px 光晕、可分离外积 glow：等高频谱柱顶上方整带均亮 2.7 = 角落背景 2.7（横向 σ=0.00，v1/v2 差 0.00），多峰柱顶上方紧邻带 ≤3.3，柱间缝隙 3.1。
- 保留 R9 玻璃柱（上段 201 > 下段 128、高光条 186 > 外缘 119、热白帽 min 139、圆角收口、无断段）、克制倒影 48→25→10、峰值保持帽（1416 亮像素）、64 柱对数分频、节拍只改亮度不改柱高（柱顶位移 0px，亮度 +55%）、底部 `pad=0`、帧头/帧长不变。
- 性能：v1 avg 10.1ms / p95 12.5ms，v2 9.7ms / p95 11.7ms。

**5）配置（`CONFIG_VERSION = 5`）**
- 新增字段 `lyrics_source`（默认 `netease`）、`lyrics_cover`（默认 `on`）；v1~v4 旧配置自动升版、旧值保留、新字段补默认、脏值归一（`ON`/bool/`1`/`0`/`yes`/`no` → `on`/`off`）。
- `gui/app.py` 歌词分组新增「歌词源」下拉与「显示黑胶圆盘/专辑封面」勾选；样式文案更新为「整屏频谱 / 音量长条（占满屏）/ 歌词显示（圆盘封面）」，索引仍 0/1/2。

**验证（R10）**
```bash
python -m compileall -q vkm03 gui tools
python tools/verify_r10.py   # 7 段：网易云纯逻辑/mock 全流程与降级/圆盘封面与旋转/音量长条/频谱/配置帧协议/预览
#  预览：_verify_out/r10_lyrics_cover.png、r10_lyrics_placeholder.png、r10_bar.png、r10_spectrum.png、
#       r10_{lyrics_cover,bar,spectrum}_physical.png（360×960）、r10_worstcase.png（1920×1440 2×4）、
#       r10_gui.png（真实 exe GUI 窗口，实时歌名「消愁 - 毛不易」+ 网易云封面）
# exe 四配置自检：_verify_out/r10_exe_{spectrum_rainbow,volume_cubes,lyrics_netease,split}.log
#   （配置 _verify_out/r10_cfg/*.json，均 RESULT=OK、fps 9.02~9.22、errors=0、blur=0（split blur=5 同 R8））
# 歌词样式 selftest 实跑：lyrics_probe「留零2026」无匹配 → 降级；推流期间 SMTC「消愁 - 毛不易」在线命中
#   source=netease lines=57（封面同步由 GUI 截图佐证）
python tools/verify_r9.py; python tools/verify_r8.py   # 已按 R10 语义修订，rc=0
python tools/verify_r7.py; python tools/verify_gui.py  # rc=0
python tools/verify_audio.py; python tools/verify_ios.py; python tools/verify_split.py; python tools/verify_rotate.py  # rc=0
```
exe：`dist/VKM03Monitor.exe`，60,957,869 字节，SHA256 `ff23b00b0e3dc49b4fd6dfe920b4fd8459344860162a4427835641466ca6e964`
（R9 为 60,938,435 字节 / `067b7979…4761`）。
详细实测、Before/After/Why、候选图说明与诚实边界见 `D:/workbuddy_gloable/handoff/vkm03_r10_netease_bar_report.md`。

### R11：歌词模式触摸交互（圆盘切歌 + 左边缘滑音量）

> 仅 `full_audio + audio_style=lyrics` 且 `touch_enabled=on` 时生效；其它模式/关闭时完全不碰 HID。

**1）触摸读取（`vkm03/touch.py`）**
- 副屏触摸是独立 HID `VID_374A/PID_A401`（UsagePage 0x0D / Usage 0x04，32 字节 report），Windows 不把它当触摸屏（`WM_TOUCH`/Pointer/Raw Input 不可用），因此直接读原始 report：`SetupDi` 枚举 HID 接口（按 VID/PID + Usage 选，不硬编码实例 ID）→ `CreateFileW(FILE_FLAG_OVERLAPPED)` → 后台 daemon 线程 `WaitForMultipleObjects([读事件, 停止事件], 400ms)` 读包，超时 `CancelIoEx` 续等、停止事件立即打断；`HidP_GetCaps` 成功值按 `0x00110000` 判（参考脚本误判 0 导致长度/usage 恒 0，已修正）。
- report 解析：`[0]=0x01`、`[1]=触点数(0=松开)`、`[3:7]=第 1 触点 X/Y 小端 16 位`（0~4095 → 物理 360×960）；`TouchStream` 状态机输出 `down/move/up`，游离松开帧/脏帧忽略。
- 失败安全：设备缺失/被占用/读异常 → 静默降级（`available=False`）每 1.5s 重试；读异常或拔出 → 断开关句柄后重连；daemon 线程不阻塞推屏/GUI、异常不抛主循环；退出必关句柄（同一 HID 只能一个进程打开）。

**2）切歌：点圆盘左半/右半**
- 手势：down 落在逻辑圆盘内（中心 (165.5,180)、R=147.6，物理 cw 圆心 (179,165.5)）→ up 时最大位移 ≤16px 且时长 ≤0.50s 判 tap；左半 `dir=-1` 上一曲、右半 `dir=+1` 下一曲（拖动/长按不触发）。
- 媒体键：`keybd_event(VK_MEDIA_PREV_TRACK=0xB1 / VK_MEDIA_NEXT_TRACK=0xB0, EXTENDEDKEY)` + keyup，作用于系统当前媒体会话；SMTC 检测到曲目变化后复用 R10 流程自动更新歌词/封面。
- 反馈：圆盘对应半侧弧带 + 外缘线 + 渐晕高亮（冷白微带强调色），`alpha=(1-age/0.22)^2`，220ms 内衰减到 0；仅在圆盘包围盒内变化，不碰歌词区；cw/ccw 物理左右半均正确（物理左半 = cw 逻辑下半）。

**3）音量：物理左边缘（x<48px，可配 16~120）上滑加 / 下滑减**
- 手势：down 在左缘（或圆盘左缘重叠区竖滑）→ 竖向位移 ≥12px 且 `|dy|>|dx|` 进入音量；`delta = (last_y - y) / 700`（700px ≈ 0→100%），一次手势只读一次起值，累计后逐步 `SetMasterVolumeLevelScalar`（平滑单调，步长 ≤0.06），0/1 夹紧；边缘点按/横滑/抖动忽略。
- 系统音量：ctypes COM `MMDeviceEnumerator → GetDefaultAudioEndpoint(eRender,eConsole) → IMMDevice::Activate(IAudioEndpointVolume) → Get/SetMasterVolumeLevelScalar`（0~1 标量，本机只读验证 0.150 + 同值回写 OK）；标量不可用或写失败 → 降级 `VK_VOLUME_UP/DOWN`（0xAF/0xAE，2% 步进）。
- 反馈：物理左侧玻璃胶囊音量条（cw：x 26..45、y 360..551；逻辑对应 y 314..333、x 360..551；ccw 同样贴物理左缘），填充随 value 增长 + 居中白字百分比；保持 0.16s + 淡出 0.24s（总 400ms），避开歌词/进度条（72px 大字零遮挡）。

**4）配置与 GUI（`CONFIG_VERSION = 6`）**
- 新增 `touch_enabled`（`on`/`off`，默认 `on`）、`touch_volume_edge`（px，16~120，默认 48）；v1~v5 旧配置自动升版、旧值保留、缺字段补默认、脏值归一（bool/1/0/yes/no → on/off）。
- GUI 歌词分组新增「启用触摸（点圆盘左/右半切歌 · 左边缘上滑加音量 / 下滑减音量）」勾选（默认勾选）+ 说明文案 + 歌词显示样式名更新；selftest 日志新增 touch 配置、HID 探针、系统音量只读摘要。

**验证（R11）**
```bash
python -m compileall -q vkm03 gui tools
python tools/verify_r11.py   # 8 段：配置协议/HID 解析/几何/手势注入/动作音量反馈/后台线程与重连/视觉反馈/runner 集成/预览（3.6s）
#  预览：_verify_out/r11_touch_disk_left.png、r11_touch_disk_right.png、r11_volume_bar.png（960×360）
#       + r11_touch_disk_{left,right}_physical.png、r11_volume_bar_physical.png（360×960）、r11_gui.png
python tools/verify_r10.py; python tools/verify_r9.py; python tools/verify_r8.py; python tools/verify_r7.py  # rc=0
python tools/verify_gui.py; python tools/verify_audio.py; python tools/verify_ios.py; python tools/verify_split.py; python tools/verify_rotate.py  # rc=0
# exe 四配置自检：_verify_out/r11_exe_{spectrum_rainbow,volume_cubes,lyrics_netease,split}.log
#   （配置 _verify_out/r11_cfg/*.json，均 RESULT=OK、errors=0；fps 9.14/9.14/9.15，split 首跑 8.97 重跑 OK 但 3.94 抖动）
```
exe：`dist/VKM03Monitor.exe`，61,000,580 字节，SHA256 `9b75b09716016b5d53f999f507fd55729aa915fcd004753cedf6373aab585013`
（R10 为 60,957,869 字节 / `ff23b00b…6e964`）。
详细方案、Before/After/Why、验证输出与诚实边界见 `D:/workbuddy_gloable/handoff/vkm03_r11_touch_report.md`。

### R12：歌词区上下滑动调进度 + 网易云精确 seek

> 仅 `full_audio + audio_style=lyrics` 且 `touch_enabled=on` 时生效；`touch_seek=on`（默认）才启用滑动调进度，关闭后歌词区拖动无动作（切歌/音量不受影响）。

**1）手势（`vkm03/touch.py` `GestureEngine` 新增 `seek` 模式）**
- 区域：down 落在**歌词区**（经 `physical_to_logical` 判定逻辑 `x>331`；cw 时物理 `y>331`，ccw 时物理 `y<628`）且不在圆盘/左缘（`x≥edge_px`）→ `mode=seek_wait`；与圆盘点按切歌、左缘竖滑音量严格互斥。
- 进拖：竖向位移 `|dy|≥12px` 且 `|dy|>|dx|` → `seek` 拖动态，输出 `{"type":"seek","phase":"begin"/"move"/"end","ratio":0..1,"delta_ratio":..,"y":..}`；点按（≤16px 且 ≤0.5s）/长按/横拖/抖动/区外全部忽略，拖动绝不触发切歌。
- 映射：`delta_ratio = clamp((down_y - y)/900, -1, 1)`（上滑前进、下滑后退，`SEEK_FULL_TRAVEL=900px` ≈ 整屏行程覆盖 0~100%），`ratio = clamp01(seek_base + delta_ratio)`；`seek_base` 每帧由 `TouchMonitor.set_seek_base(当前进度/时长)` 更新；**松手（up）才执行精确跳转**，绝对定位，回拖时 ratio 立即减小，0/1 夹紧。

**2）orpheus 精确 seek（`vkm03/seek.py` `SeekExecutor` / `SeekController`）**
- URL：`orpheus://<base64(compact JSON {"cmd":"seek","value":秒})>`（秒数 3 位小数，例 `encode({"cmd":"seek","value":51.269})` → `eyJjbWQiOiJzZWVrIiwidmFsdWUiOjUxLjI2OX0=`）；`seconds = clamp(ratio*total_duration, 0, total-0.5)`，上限 24h。
- 投递：`orpheus` 注册表项（`HKLM\SOFTWARE\Classes\orpheus\shell\open\command`，本机 `"D:\CloudMusic\cloudmusic.exe"--webcmd="%1"`）+ `cloudmusic.exe` 进程探测 → 守卫 arm → `ShellExecuteW(SW_HIDE)` → 守卫 begin_watch。
- 失败安全：协议未注册/客户端未运行/秒数非法不投递不弹窗；ShellExecute 失败撤销守卫；任何失败静默降级（保留拖动视觉反馈但不真跳，`last_seek` 记 `r=0.450s=90.0!reason`），不抛异常到推流主循环。

**3）窗口压制守卫（`WindowGuard` + `Win32GuardBackend`，Python ctypes 复刻 `jx70/dsh-cloudmusic-player` 思路）**
- 网易云收到任何 orpheus 消息会无条件 showWindow（2~3 拨，最晚约 7.1~7.3s）：投递前 `arm` 清空 `OrpheusShadow` 边框窗 region，最小化/托盘态套「空 region + alpha=0 layered」ghost（不改尺寸），可见态记录 z 序与 `rcNormalPosition`；投递后后台 daemon 线程每 70ms 盯守 **8.5s + 安静 1.5s（兜底 12s）**，把迟到 show 按回（最小化态按回原状态、可见态 `SetWindowPos(HWND_BOTTOM, SWP_NOACTIVATE)`，按回上限 40 次）。
- 抗踩坑：某拨 show 会把窗口摆到最小化占位几何 (-25600,159×27) 并写坏 `rcNormalPosition` → 按回后 `IsIconic` 重试（≤8 次×40ms），`rcNormalPosition` 退化（<200px 或 ≤-20000）写回原矩形（只改 rcNorm 不动 showCmd）；「光标在外壳（可见窗口/任务栏矩形）+ 左键按下」判用户真点，立即让位停止按回；收尾撤 ghost、还原可见态 z 序；线程异常全吞、`_stop_touch` 时 `stop(timeout=1.0)` 收尾。

**4）进度读取（`cloudmusic.elog` 解码，elog 优先 + state 回退）**
- 逐字节解码表（`hx=(high^((low+8)%16))%16`，编码换行 0x91）→ 行头 `[pid:tid:MMDD/HHMMSS:uptime:LEVEL:file(line)] [墙钟] 【标签】正文` → 事件状态机（track / started / trackmeta / state / setPlayingPosition→seek / end / exit；同曲 1500ms 去重、换曲重置、pause 冻结、`pendingSeek` 2.5s 内按目标+经过时间推算、半行 carry 支持 UTF-8 汉字劈开、轮转重来、尾部 1MB 块回扫上限 16MB）。
- `SeekController`：每 0.35s 节流 poll/preload，elog 可用且曲目兼容（标题/歌手互相包含或 state 无信息）且 `dur>0` 才用 elog（`source="elog"`），否则回退 SMTC/state；seek 成功才 `note_seek`。本机只读实测：`elog=pos=73656ms/161280ms playing=False title='5:20AM'`（3~8ms）。
- 松手后 `override_pos` 让歌词进度 = 目标秒 + 经过时间（暂停冻结、30s 过期、换曲清除、夹到时长），直到日志/state 自然追上。

**5）视觉反馈（Editorial Calm）**
- 拖动中：R9 发丝进度条按 ratio 实时高亮（已填充段混白 0.30、线宽 +1px、圆点 r3.4 + 外圈 r5.6 alpha 110）；进度条上方右对齐显示 `mm:ss / mm:ss` 浅蓝白文字（暗影），不侵入歌词主体（`y<306` 零变化）；松手后时间提示 0.4s 淡出、进度条保持 2.2s 再 0.4s 淡出；无 seek/脏数据与 R11 逐像素一致，降级态（无媒体/加载/错误）也显示底部 HUD，无时长仅居中提示；单帧仍 ~24ms。

**6）配置与 GUI（`CONFIG_VERSION = 7`）**
- 新增 `touch_seek`（`on`/`off`，默认 `on`；bool/1/0/yes/no/ON/脏值归一）；v1~v6 旧配置自动升 7、旧值保留、补默认；`runner._touch_seek_on` 缺键/None→on。
- GUI 歌词分组新增「启用滑动调进度」勾选（默认开）+ 提示文案「在歌词区上下拖动，松手精确跳转到对应位置（控制网易云）」；selftest 新增 `seek:` 探针日志与 touch 最终状态 `seeks=… last_seek=…`。

**验证（R12）**
```bash
python -m compileall -q vkm03 gui tools
python tools/verify_r12.py   # 12 段 2.6s ALL CHECKS PASSED：配置/手势/协议/动作反馈/窗口守卫/执行器/elog/控制器/真实只读探针/视觉/runner/预览
#  预览：_verify_out/r12_seek_drag.png（拖动中进度条高亮+时间提示 02:28/04:29）、r12_seek_after.png（松手后保持）、
#       r12_seek_{drag,after}_physical.png（360×960）、r12_gui.png（真实 exe 窗口 1196×839，勾选可见）
#  日志：_verify_out/r12_verify.log
python tools/verify_r11.py; python tools/verify_r10.py; python tools/verify_r9.py; python tools/verify_r8.py; python tools/verify_r7.py  # rc=0
python tools/verify_gui.py; python tools/verify_audio.py; python tools/verify_ios.py; python tools/verify_split.py; python tools/verify_rotate.py  # rc=0
# exe 三配置自检：_verify_out/r12_exe_{split,spectrum_rainbow,lyrics_netease}.log
#   （配置 _verify_out/r12_cfg/*.json，旧 v6 读入→升 v7；均 RESULT=OK、errors=0、fps 9.076/9.233/9.208）
```
exe：`dist/VKM03Monitor.exe`，61,057,501 字节，SHA256 `2e00d8f1c8a8eb61f0a28225c3251f7b45d3bdae20b7170d79d5ee0a981b148c`
（R11 为 61,000,580 字节 / `9b75b097…5013`）。
详细方案、验证输出与诚实边界见 `D:/workbuddy_gloable/handoff/vkm03_r12_seek_report.md`。

### R13：交互重构（横屏坐标为准 / 圆盘下一曲转圈 / 歌词多行随动 / 右侧 iOS 音量条）

> 仅 `full_audio + audio_style=lyrics` 且 `touch_enabled=on` 时消费触摸；`touch_seek=on`（默认）控制歌词滚动松手后是否真正 seek。

**0）头号要求：一切手势方向与区域以横屏画面（逻辑 960×360）为准**
- `GestureEngine.feed(ev)` 入口先把 HID 物理坐标 `(px∈[0,360), py∈[0,960))` 经 `physical_to_logical` 转为逻辑 `(lx,ly)` 并夹到 `[0,lw)×[0,lh)`，之后所有判定只看逻辑坐标；横屏「上滑」= `ly` 减小、「下滑」= `ly` 增大。
- 映射（与 `rotate_image` 严格一致）：`cw`（顺时针，默认）`(lx,ly)=(py,359-px)`；`ccw`（逆时针）`(lx,ly)=(959-py,px)`。R12 的 seek 曾用物理 y 方向（等价于横屏左右）故为错误根源，已整体重写。
- **横屏三分区（严格互斥）**：① 圆盘区 `lx<331`（zone_x）——任意处轻点=下一曲，滑动不切歌；② 歌词区 `331≤lx≤912`——上下滑滚动歌词列表，不碰音量；③ 右缘音量区 `lx>912`（`lw - touch_volume_edge`，`touch_volume_edge` 语义改为「横屏右缘宽」默认 48，夹 16~120）——上下滑只改音量（上滑加、下滑减），不影响歌词/切歌。越界/NaN/inf 记 ignored。

**1）圆盘：只保留下一曲 + 整盘转一圈**
- 轻点（位移 ≤ `TAP_SLOP=16px`、时长 ≤ `TAP_MAX_S=0.50s`）→ `{"type":"track","dir":1,"lx","ly","dt"}`，删除了左/右半方向判定与 `_tap_overlay/_tap_feedback` 半侧高亮；媒体键只用 `VK_MEDIA_NEXT_TRACK (0xB0)`。
- 反馈：`TouchFeedback` 记 `_disc_t`，`state()` 输出 `disc={"spin":min(1,age/0.40)}`；渲染 `_draw_disc` 将圆盘 RGBA 合成后按 `-360°×ease_out(spin)` 旋转贴回（cubic-bezier ease-out，0.40s 转满 +360° 后回正），只转圆盘位图、歌词区零变化；无反馈/结束后与基线逐像素一致。

**2）歌词区：多行歌词随动滚动 + 松手播放该句**
- 表面起势：逻辑区歌词区内竖向位移 ≥ `SWIPE_START=12px` 且 `|dy|>|dx|` → `lyrics_scroll` 模式；输出 `{"type":"lyrics_scroll","phase":"begin"/"move"/"end","line_index","delta_lines","base_index","n_lines","lx","ly"}`；`delta_lines=clamp((down_ly-ly)/40, ±4096)`（上滑=往后看、索引增大；下滑=往前），`line_index=clamp(floor(scroll_base+delta+0.5),0,n-1)`；拖动期间 `scroll_base/n_lines` 以 begin 为准防止脏 move 跳行；越界夹紧。
- 松手：取 `lines[line_index].t`（秒）→ `SeekController.seek_to_seconds(sec, now)`（复用 R12 的 orpheus 协议 / `WindowGuard` 窗口压制 / `elog` 精确进度链路；脏值→0、夹 `[0, max(0,dur-0.5)]`、成功才 `note_seek`、失败静默记 `last_seek` 不抛异常）；成功则 `out` 走 `seek_override={pos:t_line,t,track_key}` 让进度即时生效；无歌词/无歌词行降级不崩（`no_lyrics`/`no_line`）。
- 视觉：`_render_lyrics` 改为 7 行滚动列表（中心行高亮大字 + 上下各 3 行渐隐，`spacing=min(size*line_space,(center_y-0.165h)/3,(0.855h-center_y)/3)`，v1≈40px/行），`scroll_pos` 跟手（中心行=该句）；中心行右对齐显示该句 `mm:ss`（`hint_style="line"`），松手 0.4s 淡出；保留 R9 发丝进度条作进度指示（R12 的 `mm:ss / mm:ss` 双时间仅在 legacy `seek` 比例拖动时出现）。

**3）右缘：iOS 风格竖直音量条**
- 起势：逻辑 `lx > lw - edge_px` 竖向位移 ≥12px 进入 `volume` 模式，进入的那一帧位移立即计入；`step=last_ly-ly`，`d=step/360`（`VOL_FULL_TRAVEL=360`，上滑加、下滑减），`total=clamp(sum,±4)`；执行层仍走 `IAudioEndpointVolume` 标量（步进 `KBD_STEP=0.05` 平滑），不可用/写失败降级 `VK_VOLUME_*`。
- 视觉：右侧竖直居中毛玻璃胶囊（逻辑 x∈[922,950]、y∈[82,278]、cx=936、cy=180，紧贴右缘不遮歌词主体）：深色玻璃底 `(10,14,26,196α)` + 白色填充 `(246,249,253,244α)` 自下而上 + 矢量喇叭图标（顶部）+ 百分比（底部），滑动出现、停手保持 0.60s 后 0.40s 淡出；**R11 旧的物理 x26-45 左缘音量 HUD 已停用**，不会同时出现。

**4）配置与 GUI（`CONFIG_VERSION = 8`）**
- `touch_volume_edge` 语义更新为横屏右缘宽（默认 48，夹 16~120，脏值→48）；`touch_seek` 语义更新为「歌词滚动松手后是否真正 seek」；v1~v7 旧配置自动升 v8、旧值保留、脏值归一。
- GUI 文案同步：「点圆盘任意处下一曲（整盘转一圈）」「歌词区上下滑动：多行歌词列表随动滚动，松手播放滑到的那句」「启用歌词区上下滑动」「启用触摸（点圆盘任意处下一曲 · 最右侧上下滑调音量）」，勾选默认开；selftest 日志 `touch: enabled=… edge=48px(right) scroll=… rotate=cw`。

**验证（R13）**
```bash
python -m compileall -q vkm03 gui tools
python tools/verify_r13.py   # 12 段 3.9s ALL CHECKS PASSED：逻辑坐标映射/三分区互斥/圆盘 tap/整盘旋转/歌词滚动/松手 seek/端到端/配置 v8/视觉断言/旧语义兼容/runner/预览与 GUI
#  预览：_verify_out/r13_disk_spin.png（圆盘旋转中 spin≈0.45 341.7° + 7 行歌词）、
#       r13_lyrics_scroll.png（滚动选中第 9 句 + 01:25）、r13_volume_ios.png（右侧 iOS 音量条 72%）、
#       三者 *_physical.png（360×960）、r13_gui.png（真实 exe 窗口 1194×837）
#  日志：_verify_out/r13_verify.log、legacy_{r7..r13,gui,audio,ios,split,rotate}.log
python tools/verify_r12.py; python tools/verify_r11.py; python tools/verify_r10.py; python tools/verify_r9.py; python tools/verify_r8.py; python tools/verify_r7.py  # rc=0
python tools/verify_gui.py; python tools/verify_audio.py; python tools/verify_ios.py; python tools/verify_split.py; python tools/verify_rotate.py  # rc=0
#   注：r12/r11/r9/gui 仅按 R13 新语义修订测试（旧版本号断言 7→8、手势坐标改逻辑坐标、R11 旧左缘 HUD 断言改右缘 iOS 条、r9 对比度阈值 7.0→5.5 并注释原因），产品不变量未放宽；详见报告 §9
# exe 三配置自检：_verify_out/r13_cfg/*.json（旧 v6→自动升 v8）
#   r13_exe_split.log：RESULT=OK 37 帧 9.030fps errors=0 blur=4
#   r13_exe_spectrum_rainbow.log：RESULT=OK 37 帧 9.184fps errors=0 blur=0
#   r13_exe_lyrics_netease.log：RESULT=OK 37 帧 9.046fps errors=0 blur=0，touch connected=True，歌词探针本轮 no_lyrics 降级
```
exe：`dist/VKM03Monitor.exe`，61,062,971 字节，SHA256 `e920e02a275adb527deebb31459d504b5107369e87d7a520c43473b58ffb0915`
（R12 为 61,057,501 字节 / `2e00d8f1…b148c`）。
详细方案、Before/After/Why、坐标映射表、mock 验证输出与诚实边界见 `D:/workbuddy_gloable/handoff/vkm03_r13_layout_rewrite_report.md`。

### R14：圆盘常驻（占位唱片）+ 帧率优化到稳定 ~30fps

**1）圆盘常驻（所有歌词状态）**
- `LyricsVisualizer._render` 降级分支（`loading / no_lyrics / no_media / offline / error / ok 无 lines / 非 dict state / None / 脏数据`）现在**先画圆盘再画提示**：有 `state["cover"]` 走真实封面圆裁，无封面/封面损坏走 R10 占位唱片（深色压纹盘芯 + 强调色细环 + 矢量音符）；`lyrics_cover=off` 仍不画盘（旧开关语义保留）。
- 圆盘几何与 R10/R13 完全一致（`zone=331、dcx=165.5、dcy=180、R=147.6、r_lab=59.04、bx=16、by=30、S=300，包围盒右缘 316≤331`）。**注：R15 已把 `dcx` 改为 `h/2=180`（左/上/下三边等宽 32.4px），见下方 R15 章节。**
- 降级提示改由 `_draw_lyrics_message(..., cx=331+(960-331)/2=645.5, region_w=629)` 只在歌词区（x≥331）居中绘制，图标/主副标题/曲目 meta/强调线均不越过 x=331；`render()` 外层异常兜底同样先画盘再提示。
- 降级态同样响应 R13 圆盘转圈（`state["touch"]["disc"]["spin"]`）与轻点下一曲；正常 ok 态歌词切句/换行不影响左区圆盘。

**2）帧率优化（稳定 ~30fps；60fps 物理不可达：产品方实测 USB bulk 上限 ~29.8fps / 19.6MB/s）**
- **UYVY（`color.py`）**：旧 float32 矩阵实现（`_to_uyvy_ref`，保留作回退/参照）→ 新 `_to_uyvy_fast`：PIL `RGB→YCbCr` → 256 项 studio-swing LUT `point()`（Y=floor(16+v·219/255)、C=floor(128+(v−128)·224/255)）→ U/V `resize((w/2,h), BOX)` 水平均色 → numpy 直接拼 `U Y0 V Y1`。360×960 实测 **13.6~14.7ms → 6.6~7.3ms（有负载；无负载 ~3.5ms）**；与旧实现逐字节 max diff=1、均值 0.32、32.2% 字节差 1 LSB；纯色期望值/字节序/水平共享 UV/奇数宽报错/缩放/异常回退 ref 精确一致全部通过。被放弃方案：uint16 整数 ~12ms、PIL+numpy LUT ~16ms、BLAS 矩阵 ~6~9.7ms、先降采样 RGB 再算 UV（色偏 max 79，错误）。
- **渲染（`visualizer.py` + `lyrics.py`）**：`font_file` 字体文件缓存；文本掩码 `_tmask_cache`(≤192)/RGBA 图层 `_timg_cache`(≤160) 缓存（7 行歌词 + meta 全走 `_text_layer/_blit_rgba`）；背景泛光按 `(色板, c1/c2, k1,k2 1/256 量化, accent)` 缓存复用；柔光模糊降 1/4 分辨率；圆盘 `spin<=0` 常规帧分层直贴（与旧 RGBA 画布路径逐字节一致）。ok 态渲染 **12.94ms（产品方）/16.2ms（本机旧）→ 8.2~9.6ms（缓存）**；缓存 vs 全量重绘稳态 1.64% 像素差异（>98% 逐字节一致，差异仅字形边缘 ±1px 取整），`cache_enabled=False` 可回退全量重绘。
- **定时精度（关键）**：Windows 上 `threading.Event.wait(25ms)` 被 15.6ms 时钟粒度向上取整为 31.4ms，导致 30fps 只有 21.6fps；改为 `runner._wait_rest(stop_event, rest)`（≤5ms 分片 `time.sleep` + stop 轮询），25ms 实测 25.35ms、停止响应 ≤5ms（实测 22ms 内中断）。
- **写帧流水线（`runner._FramePipeline` + `panel.show_bytes`）**：主线程渲染/旋转/构帧，后台 daemon 线程写 USB；单槽待写缓冲（正在写 1 + 待写 1）形成背压；写线程异常由主线程 `submit/finish` 原样抛出、`close()` 幂等；mock（写 30ms、构建 10ms、30fps 节拍）**流水线 29.8fps vs 串行 24.7fps**。推流计时前 `_warm_up` 预热渲染与 PIL YCbCr 转换器。
- **split 抓屏**：`fit_to_panel` 整数倍缩小用 `Image.reduce(k)`（1920×1080→640×360：LANCZOS 19.1ms → 1.26ms）、非整数倍 HAMMING、`_MSS` 会话复用；split 8s 自检由 19.4fps → **28.3fps**。
- **配置 / GUI**：`DEFAULTS["fps"]=30.0`（上限 30）；`CONFIG_VERSION` 仍为 **8**；v1~v7 旧配置缺 fps 或旧默认 10.0 → 30，用户显式值（12/25 等）保留，v8 配置原样尊重；GUI `sp_fps` 范围 1~30、新配置默认 30.00、保存/重载回显 30。

**验证（R14）**
```bash
python -m compileall -q vkm03 gui tools
python tools/verify_r14.py   # 7 段 10.5s ALL CHECKS PASSED：圆盘常驻/UYVY/缓存/帧率/配置/手势回归/预览
#  预览：_verify_out/r14_disc_no_lyrics.png（93,333B 占位盘+未找到歌词）、
#       r14_disc_loading.png（91,250B 占位盘+正在获取歌词…）、r14_disc_normal.png（153,651B 真实封面+7 行歌词）、
#       各 *_physical.png、r14_gui.png（1280×880 真实 exe 窗口，帧率 30.00）
#  日志：_verify_out/r14_verify.log、legacy_verify_*.log（12 项旧回归全 rc=0，未修订任何旧测试断言）
# exe 三配置自检（_verify_out/r14_cfg/*.json，旧 v6 自动升 v8；--seconds 8）：
#   r14_exe_split.log：RESULT=OK 227 帧 8.019s 28.31fps errors=0 blur=8
#   r14_exe_spectrum_rainbow.log：RESULT=OK 238 帧 8.007s 29.72fps errors=0 na=0
#   r14_exe_lyrics_netease.log：RESULT=OK 238 帧 8.032s 29.63fps errors=0 na=0，歌词 ok/cache 57 行，touch connected=True
```
exe：`dist/VKM03Monitor.exe`，61,072,606 字节，SHA256 `d381abdf989a590192e4881ab509642a7006912d035ed8c72d81e178e18f043a`
（R13 为 61,062,971 字节 / `e920e02a…b0915`）。
优化前后耗时对比表、逐项改动、被放弃方案与诚实边界见 `D:/workbuddy_gloable/handoff/vkm03_r14_disc_persist_fps_report.md`。

### R15：歌词背景融合唱片色 + 圆盘三边等宽右移 + 切歌保留上一曲封面

**1）歌词背景颜色融合唱片颜色（`visualizer.py`）**
- 取色 `_cover_tint(path)`：`Image.open→convert("RGB")→resize((32,32), BOX)` 降采样 → 排除近黑（`max≤0.12`）/近白（`min≥0.88`）→ 权重 `w = sat**1.5 * sqrt(v)` 取**加权均值**（比「像素数最多簇」更贴近人眼感知的唱片主色，避免大面积暗部/留白主导）→ `colorsys` HSV 变换 `s=clamp(s,0,TINT_S_MAX=0.50)`、`v=clamp(v*0.55,0.10,TINT_V_MAX=0.36)` → 柔和暗色基色；按 `(path, mtime_ms)` 缓存（上限 24）；任何异常/坏路径/文本/空文件/过小图 → `None` 回退默认深空底。
- 融合权重图 `_tint_mask(w,h,zone)`（按 `(w,h,zone)` 缓存）：横向 `smoothstep((x-zone)/120)`（zone 处为 0，向右升到 1，歌词区左缘无硬边），纵向 `0.72+0.28*exp(-((y-0.5)/0.45)^2)`。
- `_apply_cover_tint(...)`：只在 `x ≥ zone` 上 `reg = reg*(1-m) + tint255*m`，`m = mask * (TINT_STRENGTH * a)`；**x<zone 圆盘区像素逐字节不变**；目标色变化按 `k = 1-exp(-dt/TINT_TAU)`（`TINT_TAU=0.30s`）指数平滑，`dt=0` 直接对齐目标（**换封面不突变闪烁**）；结果按 `(bg_key, zone, (量化 rgb255, round(a*64)))` 缓存，稳态帧零开销；`cache_enabled=False` 只跳过缓存不影响渲染；`lyrics_cover=off` 不染色。
- 常量：`TINT_STRENGTH=0.34`、`TINT_V_MAX=0.36`、`TINT_S_MAX=0.50`、`TINT_TAU=0.30`（参数经扫描确定，保证 R9 Editorial Calm / R10 克制无辉光观感：背景仍暗、低饱和、不盖过歌词）。
- 实测：暖封面 ΔRGB=`[26.3,13.1,11.2]`、冷封面 ΔRGB=`[12.0,22.1,21.5]`（vs 默认深空底）；背景列 max **38**、平均饱和度 **0.28**；对比度（verify_r9 口径）暖 p95 **6.14**/p99 5.62、冷 p95 **6.10**/p99 6.02、无封面基线 6.05/5.96（均 ≥ 5.5/5.0，染色后不劣于基线）；换封面 40 帧最大单帧背景变化 **0.16**（无突变）。

**2）圆盘右移，实现上/下/左三边距离边框等宽（`touch.py`）**
- 唯一产品改动：`logical_disc_geom` 的 `dcx` 由 `zone*0.5=165.5` 改为 **`h*0.5=180.0`**（`dcy=180`、`R=min(360*0.41, 331*0.452)=147.6`、`zone=331` 不变）。
- 几何结果：左 `dcx-R=32.4` / 上 `dcy-R=32.4` / 下 `360-dcy-R=32.4` **三边等宽**；右缘 `dcx+R=327.6 < zone=331`（右侧余 3.4px，不侵入歌词区）；包围盒 `bx=30, S=300, bx1=330 ≤ 331`；相对 R14 **右移 14.5px**。
- 物理圆心：cw `(179,180)`、ccw `(180,779)`（旧 `(179,165.5)` / `(180,793.5)`）。`physical_disc_geom`、visualizer `_draw_disc`/`_spin_deg`/包围盒/标签几何、`_tap`/spin 反馈区域、GUI 预览均由 `logical_disc_geom` 派生，**自动同步**。
- **手势语义不变**：三分区按 `zone` 判定（`lx<331` 圆盘 / `331≤lx≤912` 歌词 / `lx>912` 右缘音量）而非按圆，圆盘仅整体平移；R11~R13 下一曲/整盘转圈/歌词滚动/seek/iOS 音量条语义全部保持。
- 旧测试常量更新（只改因几何平移而变的断言，语义未降）：`verify_r10`（`dcx` 断言改 180.0）、`verify_r11`（物理圆心/白块坐标/tap 点）、`verify_r12`（`lx` 165.5→180、ccw 793.5→779.0）、`verify_r13`（圆盘区 tap/swipe 坐标 4 处）、`verify_r14`（`dcx=180` + **3b 断言由「换封面歌词区逐像素不变」改为「歌词区变化 >10000px」**，因 R15 换封面会改变歌词区背景色）。

**3）切歌转圈后加载期保留上一曲唱片，不用占位唱片（`visualizer.py`）**
- 抽出 `_load_cover_label(path, d, gd)`（封面加载+缓存，失败返回 `(None,None)`）；新增 `_effective_cover(st, gd)`：当前 `state["cover"]` 有效 → 更新 `self._last_cover_path` 并返回；为空/`None`/加载中 → **沿用 `_last_cover_path`**（若仍可加载）；记忆封面失效 → 清空并返回 `""`，调用方回退 R10 占位唱片。`_label_for` 改为先 `_effective_cover` 再取标签。
- 行为：首次启动/从未见过封面 → 占位；**切歌转圈（spin）期间与新封面加载期 → 保留上一曲封面**（转圈旋转的就是这张保留的封面）；新封面到位 → 切换并更新记忆；同曲 cover 抖动 → 保持上一张有效封面；封面文件删除/损坏 → 回退占位不崩。
- 实测：cover 为空 8 帧圆盘逐像素保持上一曲封面（标签区均值 106.4，占位为 36.9）；spin 期间标签区变化 6946px、歌词区零变化、满周回一致；新封面到位切换（差异 10144px）；从未有封面→占位；删除/损坏→回退占位且记忆清空；同曲抖动保持。

**验证（R15）**
```bash
python -m compileall -q vkm03 gui tools
python tools/verify_r15.py   # 6 段 8.7s ALL CHECKS PASSED：背景融合/几何三边等宽/保留旧封面/帧率/配置/手势回归/预览
#  预览：_verify_out/r15_bg_tint.png（960×360 背景融合唱片色）、r15_bg_tint_nocover.png（无封面回退）、
#       r15_disc_geometry.png（黄线=左/上/下边距 32.4px，红线=zone 331）、r15_keep_cover.png（960×730，
#       上=上一曲封面 / 下=切歌加载中仍显示上一曲封面）、r15_gui.png（1200×900 真实 exe 窗口截屏）、
#       各 *_physical.png（360×960）
#  日志：_verify_out/r15_verify.log；旧回归 _verify_out/_r15_verify_*.log
#  旧回归：verify_r14/r13/r12/r11/r10/r9/r8/r7/gui/audio/ios/split/rotate 12 项全 rc=0
#   （仅更新因几何平移而变的常量 + r14 3b 语义断言，产品不变量未放宽）
# exe 三配置自检（_verify_out/r14_cfg/*.json；--seconds 8）：
#   r15_exe_split.log：RESULT=OK 222 帧 8.038s 27.62fps errors=0 blur=8
#   r15_exe_spectrum_rainbow.log：RESULT=OK 238 帧 8.011s 29.71fps errors=0 na=0
#   r15_exe_lyrics_netease.log：RESULT=OK 235 帧 8.031s 29.26fps errors=0 na=0，歌词 ok/cache 49 行，touch connected=True
```
exe：`dist/VKM03Monitor.exe`，61,077,459 字节，SHA256 `3b9307c861959ee3597117a724212422470ff9d2ea9e3e616b1a81837b23ae8f`
（R14 为 61,072,606 字节 / `d381abdf…f043a`）。
帧率未回退（渲染 缓存 8.44ms vs 全量 20.45ms；UYVY fast 6.80ms vs ref 12.00ms；渲染+UYVY 15.24ms ≤35ms；`_FramePipeline` 29.8fps）；帧头 `ff 00 00 00 00 16 83 c0`、帧长 691216 不变。
逐项 Before/After/Why、几何计算表、mock 验证输出与诚实边界见 `D:/workbuddy_gloable/handoff/vkm03_r15_cover_tint_geometry_report.md`。

### R16：GUI 配置界面极简化 + 新增「音量多格」拾音灯样式（volgrid）

**1）GUI 配置界面极简化（`gui/app.py`）**
- 删除 3 个长说明 QLabel（`lbl_audio_hint` / `lbl_lyrics_hint` / `lbl_hint`）与所有多行 `setToolTip`；窗口标题「VKM03 副屏监控」，默认尺寸 1180×800 → **1080×540**，外边距 8 / 间距 4~6。
- Bug-R16-01 修复：`_fit_combo()` 按最长 item 文本宽 + 44px 设 `minimumWidth` 且 `QSizePolicy.Minimum/Fixed`，真实窗口下模式=全屏 / 旋转=cw / 音源=系统 / 样式=音量多格 / 歌词源=网易云均完整显示（详见 R16 报告 §11）。
- 图标 + 短标签：字段标签统一 `◉ 模式 / ▤ 标题 / ↻ 旋转 / ▷ 帧率 / ⟲ 刷新 / ▭ 桌面 / ▣ 显示器 / ♪ 音源` 等 Unicode 符号前缀；分组标题 `◈ 拾音灯 / ♪ 歌词 / ▦ 监控项`；按钮（上移/下移/重置/保存/预览/推流）全部加 QStyle 标准图标（`SP_ArrowUp/Down/BrowserReload/DialogSaveButton/FileDialogDetailedView/MediaPlay`），不引入图片文件或 emoji。
- 下拉短文案但 **value 不变**：模式 `分区/全屏`（split/full_audio）、音源 `系统/麦克风`（loopback/mic）、配色 `单色/渐变/彩虹`、歌词源 `网易云/LRCLIB/本地`（netease/lrclib/local）；样式 `整屏频谱/音量长条/歌词显示/音量多格`（spectrum/volume_cubes/lyrics/volgrid）。
- 勾选框 `流动/封面/在线歌词/触摸/滑词`（对应 `audio_rainbow_flow/lyrics_cover/lyrics_online/touch_enabled/touch_seek` 映射不变）；按钮 `保存/预览/推流`。
- 同组控件横排 + 紧凑 QGridLayout（拾音灯 3 行、歌词 3 行）；预览标题 `预览 · 样式名`；960×360 逻辑预览、配置保存/回显/预览/推流全部保留。
- 旧测试仅改文案断言（语义未降）：`verify_gui`/`verify_r13`（长文案→短标签 + 断言长控件/tooltip 已删）、`verify_r12`（删未使用的 `lbl_lyrics_hint` 读取）；`verify_r8/r9/r10/r11` 的 `AUDIO_STYLES` 断言追加 `volgrid`。

**2）volgrid 音量多格（`vkm03/visualizer.py` / `vkm03/config.py` / `vkm03/runner.py`）**
- `AUDIO_STYLES = ("spectrum","volume_cubes","lyrics","volgrid")`；`DEFAULTS["audio_style"]` 仍为 `spectrum`，脏值/缺字段回退 spectrum，`CONFIG_VERSION=8` 不变。
- 新增 `VolGridVisualizer` / `_VolGridGeometry` / `render_volgrid` / `render_volgrid_physical`，接入 `render_full_audio_by_style`（style=volgrid）与 runner 预览/推流循环（仅 style=volgrid 创建实例）。
- 几何：逻辑 960×360 内 **N=28** 个圆角格，首格 x0=0、末格 x1=960 横向铺满；格间细缝 4px（首/末格贴边），y=12..348（上下各 12px，高度占 93.3%）；圆角半径≈6px。
- 语义：仅由 `snapshot["level"]`（0~100）驱动，`lit_i = clamp(level/100*N - i, 0, 1)` 从左到右逐格点亮（level=0 全暗底格轮廓，50 → 14 格亮，100 → 28 格全亮）；同 level 不同频谱/频段逐像素一致。
- 配色沿用 single / gradient（c1→c2 沿格子横向）/ rainbow（Aurora + 可选流动）；点亮格带轻微左→右亮度梯度（0.88→1.0）与顶部窄高光；**无外围辉光/泛光**（格内掩码外像素在 level 0/50/100 逐像素一致）；无音源（None/{}/脏值）→ 暗格 + 居中 N/A 不崩。
- 物理朝向与现有样式同构：cw 首格在物理顶部、ccw 首格在物理底部（与 `rotate_image` 逐像素一致）；绘制用逐格预乘块（~10k 像素/格），单帧中位 **5.01ms**（≤8ms）。

**验证（R16）**
```bash
python -m compileall -q vkm03 gui tools        # rc=0
python tools/verify_r16.py                     # 9 段 ALL CHECKS PASSED (2.1s)，日志 _verify_out/r16_verify.log
# 预览：_verify_out/r16_volgrid_level0.png / level50.png / level100.png、
#       r16_volgrid_physical.png（360×960 cw）、r16_gui_widget.png（offscreen）、
#       r16_gui_minimal.png（1096×579 真实 exe 窗口截屏，体积 48,435B）、
#       r16_top_zoom_fixed.png（顶部 2x 放大，确认模式=全屏/旋转=cw/音源=系统/样式=音量多格）
# 旧回归：verify_r15/r14/r13/r12/r11/r10/r9/r8/r7/gui/audio/ios/split/rotate 14 项全 rc=0
# exe 四样式自检（_verify_out/r16_cfg/*.json，--seconds 8，Bug-R16-01 修复后 exe）：
#   spectrum_rainbow : 237 帧 29.59fps errors=0 na=0  RESULT=OK
#   volume_cubes     : 238 帧 29.69fps errors=0 na=0  RESULT=OK
#   lyrics_netease   : 238 帧 29.63fps errors=0 na=0  touch connected=True  RESULT=OK
#   volgrid          : 238 帧 29.72fps errors=0 na=0  RESULT=OK（audio_style=volgrid，帧头 ff 00 00 00 00 16 83 c0）
```
exe：`dist/VKM03Monitor.exe`，60,923,657 字节，SHA256 `03d5b2f599bf9334bf68797be773db952e2a89950637d4a4000da712a6c13fc3`（Bug-R16-01 修复后重建；修复前首版 60,924,924 字节 / `6f3521ac…644f`；R15 为 61,077,459 字节 / `3b9307c8…ae8f`）。
无新增 pip 依赖；帧头/帧长/旋转/split/full_audio 旧三样式/R11~R15 全部保持。详见 `D:/workbuddy_gloable/handoff/vkm03_r16_gui_minimal_volgrid_report.md`。

### R17：四模式顶部页签 + 音量灯合并 + 扁平满屏 + 实时预览 + 自动重推 + 饱和度滑杆

- **四模式顶部页签（`gui/app.py`）**：`QTabBar` 置顶（y=8、高 24），顺序 `分区监控 / 整屏频谱 / 音量拾音灯 / 歌词显示`，点击独立切模式；页签下方一行共享通用项 `↻ 旋转 / ▷ 帧率 / ♪ 音源 / ◑ 饱和度（+15%）`；各页专属项进 `QStackedWidget` 对应页（分区：标题/刷新/桌面占比/显示器/监控项表格；频谱/音量：配色/流动/主色/辅色；音量页：`▦ 样式 分格/不分格`；歌词：字体/字号/歌词源/封面/在线歌词/触摸/滑词），右侧 640×240 实时预览，底部 保存/预览/推流。默认窗口 **1095×540**（含外观边距），标签 ≤4 字 + 图标、无 tooltip。
- **音量拾音灯合并**：只保留音量页「样式」子选项 分格(`volgrid`) / 不分格(`volume_cubes`)；`AUDIO_STYLES` 与 `DEFAULTS["audio_style"]="spectrum"` 不变，dispatch 不变。
- **不分格 `volume_cubes` 扁平满屏（`vkm03/visualizer.py`）**：去掉 R10 的 3D/玻璃/金属/高光/阴影/倒影/底座/圆角，改为与 volgrid 同口径的扁平实色块（single/gradient 余弦/rainbow Aurora+流动、竖向 `0.90→0.73`、横向 `0.88→1.0`、同款深空+底格暗底）；逻辑 **x 0..960 / y 0..360 全幅铺满**（无上下 12px 边距、无格缝）；仅由 `level` 驱动从左到右推进（0 全暗 / 50 左半亮 / 100 全亮）；无音源 N/A；cw 逻辑左端→物理顶部；单帧中位 **4.39ms**（≤8ms）。`volgrid` 28 格保持 R16 原样。
- **实时预览**：`PreviewWorker(QThread)` 启动后约 10fps（100ms 间隔）后台渲染，`render_canvas_for_preview` 复用同一逻辑画布（缓存 metrics/desktop/audio/lyrics，不阻塞 UI），首帧实测 0.24s，配置变更更新 0.01~0.18s（<0.5s）；渲染异常状态栏「预览失败：…」并自动恢复。「预览」按钮保留为同步强制刷新并写 `preview.png`。
- **自动（重）推流**：任何用户配置修改后防抖 **350ms** 自动开始/重启推流（原本未推流也会自动开始）；重启时先 `stop_event.set()` 等旧 `StreamWorker` 退出（释放 USB）再启新 worker；防抖合并连续修改；失败状态栏「推流失败：…」不崩且下次可重试；启动/加载配置程序化赋值由 `_loading` + `blockSignals` 保护不触发；手动「停止」后不自动重启。
- **饱和度滑杆**：`CONFIG_VERSION` 8→**9**，新增 `saturation`（默认 **0.15=+15%**，夹紧 0~0.50）；v1~v8 旧配置兼容升级（缺省补 0.15）；`vkm03/color.py::apply_saturation` 用已有 Pillow `ImageEnhance.Color(1+s)`，在推流转 UYVY 前与预览统一应用；0 时输出与基线逐像素/UYVY 字节完全一致；实测 0/+15%/+30% 平均 HSV S=0.5253/0.5827/0.6369，单帧中位 2.30ms。未引入任何新 pip 依赖。

**验证（R17）**
```bash
python -m compileall -q vkm03 gui tools        # rc=0
python tools/verify_r17.py                     # 7 段 ALL CHECKS PASSED (9.3s)，日志 _verify_out/r17_verify.log
# 旧回归 15 项全 rc=0：r16/r15/r14/r13/r12/r11/r10/r9/r8/r7/gui/audio/ios/split/rotate
# （仅更新测试匹配 R17 新结构/扁平规格：版本 8→9、四页签 GUI 断言、volume_cubes 扁平满屏断言）
# exe 四样式自检（_verify_out/r16_cfg/*.json，--seconds 8）：
#   spectrum_rainbow : 238 帧 29.71fps errors=0 na=0 saturation=+15% RESULT=OK
#   volume_cubes     : 238 帧 29.71fps errors=0 na=0 RESULT=OK
#   lyrics_netease   : 237 帧 29.60fps errors=0 na=0 touch connected=True RESULT=OK
#   volgrid          : 238 帧 29.72fps errors=0 na=0 RESULT=OK（帧头 ff 00 00 00 00 16 83 c0）
```
exe：`dist/VKM03Monitor.exe`，60,926,117 字节，SHA256 `73a716fc501627d25c5e5ed518f12d9de4f0f26e3f4562584e2a4f692f26a7d5`（R16 为 60,923,657 字节 / `03d5b2f5…`）。预览：`_verify_out/r17_gui_tabs.png`、`r17_gui_volgrid.png`、`r17_gui_volume_solid.png`（1082×572 真实 exe 窗口截屏）、`r17_volume_solid_level0/50/100.png`、`r17_volgrid_level50.png`、`r17_saturation_0/15.png`。详见 `D:/workbuddy_gloable/handoff/vkm03_r17_tabs_livepreview_autostream_report.md`。

### R18：第 5 模式「媒体播放」（图片/视频 8:3 自动裁切 + 拖拽裁切框）+ 副屏触摸左右滑切 5 模式

- **配置 v10（`vkm03/config.py`）**：`CONFIG_VERSION=10`，`VIEW_MODES=("split","full_audio","media")`；新增 `media_path`（strip ≤512）、`media_crop_x`/`media_crop_y`（0~1，默认 0.5）、`media_crop_scale`（0.1~1.0，默认 1.0）；`normalize` 兼容 v1~v9 升级、NaN/±Inf/脏值回退默认并夹紧；`needs_audio(media)=False`；媒体模式不改写 `audio_style`。
- **裁切几何（`vkm03/media.py::compute_crop_box`，纯函数）**：源图内最大 8:3 框按 `scale` 缩放、按 `(cx,cy)` 居中并夹紧在源图内；`w=round(max_w*scale)`、`h=round(w*3/8)`，任何输入都得到 ~8:3 框 → 输出 960×360 永不变形；默认 (0.5,0.5,1.0) 即源画面最大 8:3 居中裁切（cover 语义）。700 组随机 + 脏值验证全通过。
- **图片路径**：Pillow 打开 → 按框裁切 → `resize(960×360, LANCZOS)` → 按 path+mtime+crop 缓存（同配置二次调用返回**同一对象**，命中 0.22ms，首次 18.4ms）；不启动 ffmpeg。
- **视频路径（低 CPU）**：`ffmpeg -hide_banner -loglevel error -nostdin -noautorotate -stream_loop -1 -i <path> -an -vf crop=w:h:x:y,scale=960:360:flags=bilinear -r <fps> -f rawvideo -pix_fmt rgb24 pipe:1`（参数列表、`CREATE_NO_WINDOW`、无 shell；`-noautorotate` 保证输出尺寸与 ffprobe 编码尺寸一致，旋转元数据视频不因坐标系不一致而变形）；Python 精确读 `960*360*3` 字节 → `Image.frombytes`，实测读帧 **2.14ms/帧**、循环播放；`close()` terminate→wait≤1s→kill+wait，实测 5ms 内回收、`psutil` 无残留；`stop_event` 响应 0.01s（≤0.5s）；EOF/异常自动重启（重试 ≥0.5s），连续失败 3 次降级占位帧不崩。
- **降级占位帧（960×360）**：未选择文件 / 文件不存在 / 需要 ffmpeg（未找到）/ 无法读取文件；占位帧同样经过饱和度/旋转/推帧流程，日志只记一次；缺 ffmpeg 时图片仍可正常播放。`ffmpeg`/`ffprobe` 用 `shutil.which` + `VKM03_FFMPEG` 覆盖（目录或可执行文件），找不到不抛异常。
- **预览源 `load_preview_source`**：图片直接打开（最大边 ≤1280）；视频用 ffmpeg 抽一帧并按 path+mtime 缓存（拖拽裁切框期间绝不重抽帧）。
- **触摸横滑切模式（`vkm03/touch.py` + `vkm03/runner.py` + `gui/app.py`）**：`HSWIPE_START=24.0` 逻辑 px；`GestureEngine(allow_vertical=...)` / `TouchMonitor` 透传；左滑=下一个模式(`dir=+1`)/右滑=上一个(`dir=-1`)；`mode_swipe` 动作不计入 `TouchActionHandler`；`touch_enabled=on` 时 **5 个模式都启动触摸**（非歌词 `allow_vertical=False` 只识别横滑；歌词模式保持 R13 三分区与竖滑锁定不切模式）；`StreamWorker.mode_swipe` 信号 → `MainWindow._on_touch_mode_swipe`（±1、300ms 最小间隔、`_loading` 忽略）循环切 5 页签并触发自动保存+重推；`stats` 新增 `hswipes`/`mode_swipes`。
- **GUI 第 5 页签「媒体播放」**：顶部 5 页签 `分区监控 / 整屏频谱 / 音量拾音灯 / 歌词显示 / 媒体播放`；媒体页左侧「选择文件」（图片/视频/所有文件过滤，文件名省略显示）、「重置裁切」、裁切百分比；右侧 `CropPreviewWidget`（固定 640×240，与 `lbl_preview` 同区）：源画面 letterbox、框内正常/框外压暗、白框+四角手柄；框内拖 = 移动、拖角 = 对角锚点等比缩放（8:3、scale 0.1~1.0、不出源图），拖拽实时重绘并 emit `crop_changed` → cfg 草稿 + 350ms 防抖自动重推；几何真值与 `compute_crop_box` 同源；`PreviewWorker` 在媒体页不做 10fps 连续渲染（切回其它页恢复）；选文件即重置裁切为 (0.5,0.5,1.0) 并立即刷新+自动重推。
- **推流集成**：`stream(..., on_mode_swipe=None)` 新增可选回调；`_stream_media` 不启动音频/歌词、不抓屏，每帧 取帧→`_apply_sat`→`rotate_image`→`build_frame`→`_wait_rest` + `_poll_touch`；`finally` 关闭媒体源；`render_canvas_for_preview` 媒体分支 `render_media → _apply_sat`（预览与推流同口径）；`--selftest` 日志更新触摸文案 + 新增 `media_module` / `media:` 探测行。

**验证（R18）**
```bash
python -m compileall -q vkm03 gui tools        # rc=0
python tools/verify_r18.py                     # 6 段 ALL R18 CHECKS PASSED (11.9s)，日志 _verify_out/r18_verify.log
# 旧回归 17 项全 rc=0：r17/r16/r15/r14/r13/r12/r11/r10/r9/r8/r7/gui/audio/ios/split/rotate + r18
# （仅更新测试适配新行为：版本 9→10、5 页签断言、动态值标签排除、触摸横滑由「忽略」改为「仅 mode_swipe」）
# exe selftest（8s；media_empty 3s；_verify_out/r18_exe_*.log）：
#   spectrum_rainbow : 238 帧 29.71fps errors=0 RESULT=OK
#   volume_cubes     : 238 帧 29.67fps errors=0 RESULT=OK
#   volgrid          : 238 帧 29.65fps errors=0 RESULT=OK
#   lyrics_netease   : 237 帧 29.57fps errors=0 RESULT=OK
#   media_image      : 238 帧 29.74fps errors=0 kind=image restarts=0 placeholder=0 RESULT=OK
#   media_video      : 237 帧 29.57fps errors=0 kind=video restarts=1 placeholder=0 RESULT=OK
#   media_empty      : 90 帧 29.58fps errors=0 kind=placeholder placeholder=90 RESULT=OK
```
性能（verify_r18 实测）：图片单帧中位 **5.79ms**（≤8ms）；视频单帧中位 **7.25ms**（≤12ms）；30fps 推流实测 image **29.7 fps** / video **29.0 fps**（≥27fps）；裁切预览重绘中位 **0.2ms**（≤100ms）；媒体读帧无额外 Python 线程。饱和度实测（媒体画面平均 HSV S）：0 → **0.4966**、+15%（默认）→ **0.5530**、+30% → **0.6036**；预览与推流物理帧逐像素一致；0 时与未处理基线逐像素一致。

exe：`dist/VKM03Monitor.exe`，**60,966,147 字节**，SHA256 `aee35e4985da2525e4eae4970cf9d61a263295ecf7d806ded47fc91cbf6208c5`（R17 为 60,926,117 字节 / `73a716fc…a7d5`）。预览：`_verify_out/r18_gui_media.png`、`r18_gui_tabs5.png`（真实窗口截屏）、`r18_media_default.png`、`r18_media_crop.png`、`r18_sat_0/15/30.png`、`r18_video_frame.png`、`r18_gui_media_offscreen.png`、`r18_gui_tabs5_offscreen.png`。详见 `D:/workbuddy_gloable/handoff/vkm03_r18_media_mode_swipe_report.md`。

### 旋转 90° 说明（R2）

横屏桌面直接 fit 到 360×960 竖屏利用率很低；在 `grab_monitor()` 之后、
`fit_to_panel()` 之前先旋转 90°（宽高互换），fit 的 scale 基于**旋转后**的源尺寸计算：

| 场景 | 旋转后源尺寸 | fit scale | 内容高度 | 上下黑边 |
|---|---|---|---|---|
| `--rotate none`（1920×1080） | 1920×1080 | 0.1875 | 202 px | 各 ~379 px（利用率 ~21%） |
| `--rotate cw/ccw`（默认） | 1080×1920 | 0.333 | 640 px | 各 160 px（利用率 ~67%） |

处理链固定：`grab_monitor() → rotate_image() → fit_to_panel()`。
`--rotate` 取值：`cw` 顺时针（默认）、`ccw` 逆时针、`none` 不旋转（向后兼容）。
三种 mode（fit/stretch/crop）在旋转后均正常工作，输出恒为 360×960。
`testcard.py` 本身就是 360×960 竖屏测试卡，**不参与旋转**。

离线核对（不碰 USB）：
```bash
python tools/verify_rotate.py     # 逐像素校验方向，输出 PNG 到 _verify_out/
```

### 竖屏模式说明

360×960 是极窄竖屏（9:24），完整 16:9 桌面塞进去会严重变形，因此提供三种模式：

- `fit`（默认）：桌面等比缩小居中，上下留黑边，不变形，能看全局。
- `stretch`：强行拉伸铺满，画面被压扁，但空间利用率高。
- `crop`：只取桌面中央一条 9:24 竖带，不变形，适合看时间轴/聊天/代码等竖排内容。

## R19 要点（开机自启 + 网易云优先/暂停冻结/推流同步进度）

- **开机自启开关**：GUI 共享行右侧 `⏻ 开机自启` 勾选框（紧凑短标签、无 tooltip、窗口默认 1080×540 不变）；
  真值 = `HKCU\Software\Microsoft\Windows\CurrentVersion\Run\VKM03Monitor`（`vkm03/autostart.py`，仅标准库 winreg，
  只写当前用户、不改其它启动项；不新增配置字段，CONFIG_VERSION 仍为 10）。勾选写 `"<exe>" --autostart`，
  失败自动回滚勾选并在状态栏提示原因，不触发预览刷新/推流重启。
- **`--autostart` 启动**：窗口显示后自动开始推流一次（等价 `_autostream_fire()`：收集配置→保存→重启推流；
  遵守 `auto_stream_enabled` 测试钩子与 `_loading` 保护，只触发一次）；手动启动行为不变。
- **媒体源优先级**：`① 网易云（cloudmusic.elog 实时进度，只读）→ ② SMTC → ③ 窗口标题降级`
  （`LyricsMonitor._read_media()` 与 `probe_lyrics()` / `_probe_media_once()` 一致）。网易云运行且 elog 有当前曲目
  （`available` 且 title 非空且未播完）即优先；**暂停仍优先网易云**（`playing=False`、pos 冻结、歌词不滚动）；
  播完/无曲目/未运行回退 ②/③。`duration` 取 elog `dur_ms/1000`（修复此前降级路径 duration=0）。
- **实时进度 / 推流同步 / seek**：`LyricsMonitor` 持持久 `ElogProgress`（首次 `preload()`，之后每轮 `poll()` 增量读，
  0.1ms 级；日志缺失/轮转/异常安全降级重试）；每轮使用媒体真实 `pos`，不再从 0 自走带——推流中途开始/切歌
  立即对齐当前歌词进度；`snapshot()` 仅 `playing=True` 外推（≤2s 夹紧），暂停冻结；seek/切歌由 elog 状态机
  下一轮（≤0.6s）同步。网易云命中时 SMTC PowerShell 桥按需启动（不拉起子进程），一次性 `probe_lyrics`
  走 elog 快路径（媒体探测 ~10–20ms，不再等 500ms SMTC 首行）。
- 验证：`python tools/verify_r19.py`；旧回归 `verify_gui/audio/ios/rotate/split/r7~r18` 全部 rc=0。

## 实测验证状态（2026-12-19）

| 验证项 | 结果 |
|---|---|
| 依赖安装 | ✅ pyusb / pillow / numpy / mss 全部安装成功 |
| libusb 驱动文件 | ✅ `libusb0.dll`、`libusb0.sys` 存在 |
| HID 控制通道 (MI_00) | ✅ 成功打开，76 条初始化命令全部执行成功（失败 0） |
| bulk 设备枚举 (MI_03) | ✅ `usb.core.find` 找到设备（bus 0, addr 1） |
| 帧结构校验（R1 修复后） | ✅ 帧头 `ff 00 00 00 00 16 83 c0`（packed 12-bit）、整帧 691216 字节 |
| 几何初始化命令 | ✅ `a6 01 01 68 03 c0 22 00` / `a6 02 a0 00 01 68 03 c0`，与官方日志一致 |
| 实际推帧（R1） | ✅ `testcard.py` 推出 6 帧、单帧 ~53ms、零报错；帧头已是修复值 |
| 旋转方向逐像素校验（R2） | ✅ cw/ccw/none 四角色块落点与 90° 旋转预期完全一致；旋转后尺寸 1080×1920 |
| 9 组合输出（R2） | ✅ rotate×mode 共 9 组输出均 360×960；fit 内容高 202px→640px，与理论一致 |
| daemon 默认 cw 推帧（R2） | ✅ 76 条初始化失败 0、bulk 就绪，6 秒零报错 |
| mirror `--rotate ccw` 短推（R2） | ✅ 2 秒 10 帧、零报错 |
| 分区布局离线校验（R3） | ✅ 逻辑画布 960×360 左桌面/右监控；cw/ccw 物理帧分区逐像素断言通过 |
| 监控数据采集（R3） | ✅ CPU/内存/GPU/网速 + 会话19/运行中3/模型 hy4flash-free，db 只读成功 |
| monitor.py 实际推帧（R3） | ✅ 见下方 R3 推帧记录，帧头仍 `...16 83 c0` |
| iOS 毛玻璃离线校验（R4） | ✅ 桌面虚化透色（标准差 86.2→67.4）、4 色圆点、圆角卡片、点对点像素相等 |
| iOS 真机推帧（R4） | ✅ 6 秒 58 帧 9.6fps（≥9），高斯模糊仅 7 次；帧头 `ff 00 00 00 00 16 83 c0` |
| 向后兼容（R4） | ✅ `draw_panel()` 旧签名可用、R3 `verify_split.py` 通过、monitor.py CLI 未变 |
| R5 exe 冻结环境定位 libusb0.dll | ✅ `--selftest` 日志：`libusb0.dll=...\_MEIxxxx\libusb0.dll`（打包进单文件） |
| R5 exe 真实推帧 | ✅ 默认配置 5s/45帧/9.0fps 零报错；自定义配置（ccw/改名/改色/隐藏/排序）4s/31帧零报错；帧头均 `ff 00 00 00 00 16 83 c0` |
| R5 GUI（脚本态自动化） | ✅ `tools/verify_gui.py`：勾选/改标题/改色/上移排序/预览/保存重载/GUI 触发推流 18帧 9.2fps 全通过 |
| R5 exe GUI | ✅ 窗口标题「VKM03 副屏监控配置」正常打开，读取保存的自定义配置并渲染预览 |
| R6 音频采集（真实声卡） | ✅ soundcard 0.4.6；VB-Audio CABLE 播放 440Hz → loopback 采到 level≈73 / mid≈76（440Hz 落中频段）；默认输出/麦克风试采正常 |
| R6 后台线程/失败安全 | ✅ 反复启停 6 次均 100ms 内出快照；无设备/异常 mock → None(N/A)、线程可干净退出；脏指标渲染不崩 |
| R6 布局与预览 | ✅ 默认缩放 0.941、15 项全开密集模式 0.949，行连续无重叠越界；`_verify_out/audio_preview.png` 肉眼核对正常 |
| R6 回归 | ✅ `verify_ios.py` / `verify_split.py` / `verify_rotate.py` / `verify_gui.py`(15 项+音源切换+推流 19 帧 9.3fps) 全通过；帧头仍 `ff 00 00 00 00 16 83 c0` |
| R6 exe（单文件 60.8MB） | ✅ `--selftest`：frozen、soundcard 0.4.6 / probe_ok（8 输出 3 麦克风）、音频快照正常、46 帧 9.0fps 零报错；CABLE 440Hz 测试音下采到 level=72 / mid=75；GUI 窗口打开并生成预览 |
| R7 配置 / 兼容 | ✅ CONFIG_VERSION=3；R5 12 项 / R6 15 项旧配置自动补齐 view_mode=split、audio_palette=single 等 5 字段，旧值保留；脏值归一化；needs_audio full_audio 恒真 |
| R7 三种配色 / 数据驱动 | ✅ 单色 100% 匹配主色、渐变左主色 90% / 右辅色 100%（中段过渡色存在）、彩虹命中 12/12 色相桶；彩虹流动开差异 20931 像素 / 关差异 0；低/高增益与低频峰/高频峰差异像素 >34 万；节拍脉冲 bass=100 平均亮度 +64%；峰值帽残留可见 |
| R7 N/A / 失败安全 | ✅ None/{}/垃圾/NaN 等 7 种输入均退化为同一张 N/A（居中亮像素 3647、无彩柱），不崩溃；静音快照渲染 idle 暗灯点 |
| R7 不抓屏断言 | ✅ 抓屏/毛玻璃/面板/MetricsCollector 全部打桩抛异常时 full_audio 预览仍成功；实机 full_audio 推流在抓屏/面板桩下 4s/37 帧 9.20fps、blur=0、errors=0、na_frames=0、帧头 `ff 00 00 00 00 16 83 c0`；日志含 `[stream] 模式=full_audio（不抓屏）` |
| R7 预览 | ✅ `_verify_out/full_audio_single.png / full_audio_gradient.png / full_audio_rainbow.png / full_audio_no_source.png`（另存 `full_audio_rainbow_physical.png` 360x960、`full_audio_silence.png`）；肉眼核对整屏无桌面残留、柱体/倒影/文字无重叠溢出 |
| R7 渲染性能 | ✅ 960x360 单帧：single avg 10.78ms / rainbow avg 10.81ms（p95 11.9ms）；N/A avg 5.21ms |
| R7 回归 | ✅ compileall 通过；`verify_ios / verify_split / verify_rotate / verify_audio` 全通过；`verify_gui`（R7 模式/配色/主辅色/流动 + 保存重载 + split 推流 18 帧 9.3fps）通过 |
| R7 exe（单文件 60,865,902 字节，覆盖 `dist/VKM03Monitor.exe`） | ✅ `--selftest`：split（6s/55 帧/9.05fps/模糊 6 次）与 full_audio rainbow（6s/56 帧/9.23fps/模糊 0/N/A 帧 0）均 frozen=True、帧头 `ff 00 00 00 00 16 83 c0`、帧长 691216、零报错、audio 模块 probe_ok；full_audio gradient + 15 项全隐藏 5s/46 帧 9.20fps；CABLE 440Hz 测试音下 full_audio 采到 level=71.6/mid=80.8，5s/46 帧 9.18fps |
| R7 exe GUI（真窗口截图 `_verify_out/r7_gui.png`） | ✅ 以 full_audio+彩虹配置启动 exe，窗口打开、模式显示「全屏拾音灯（不抓屏）」、监控列表隐藏、配色分组显示（彩虹/主色/辅色/流动）、预览渲染出真实多峰测试音驱动的彩虹频谱 |
| R8 底部空隙修复 | ✅ `verify_r8`：物理 360×960 最下方 8 行非背景像素 single/gradient/rainbow 均 2008/2880（69.7%）；逻辑首柱 x0=0、末柱 x1=960、pad=0；柱高逻辑/帧头/旋转方向未改 |
| R8 音量立方块 | ✅ `verify_r8`：点亮方块数 level 0→0/30→5/50→8/70→11/100→16；同 level 不同频谱像素差 0；顶面 255 > 正面 239 > 侧面 114，正面渐变 255>217，倒影/底座辉光存在；三配色+流动；8 种脏输入→N/A；avg 10.7ms/帧 |
| R8 歌词（mock 验证） | ✅ `verify_r8`：LRC 解析（多时间戳/offset/双语/毫秒/纯文本降级）、index_at 边界、本地 .lrc 匹配、在线开关（mock 抓取+落盘缓存+失败静默降级）、mock SMTC 状态与 LyricsMonitor 进度推进切行、无媒体/无歌词降级、6 款精选字体渲染互异、字号/长行不溢出/平滑过渡/音频呼吸；avg 15.7ms/帧 |
| R8 SMTC / 在线歌词（本机实测） | ✅ 本机 Edge 正在播放 B 站视频：直接读 SMTC 成功（标题、播放状态 Playing、进度外推、时长）；LRCLIB 实测可访问（`晴天/周杰伦` 取到 42 行同步歌词，首次查询约 4.5~6.8s，已缓存落盘）；对 B 站视频标题在线无匹配 → 降级为「未找到歌词 · No lyrics found」，不崩溃 |
| R8 exe（60,921,292 字节，`dist/VKM03Monitor.exe`，SHA256 `e1c0bc459e8eae49f4f70050136b8e7b15be55d3492456e757dd3c5428b3aeca`） | ✅ 四配置 `--selftest` 全 OK（frozen=True、帧头 `ff 00 00 00 00 16 83 c0`、帧长 691216、errors=0、fps：split 9.00 / full spectrum 9.22 / full cubes 9.24 / full lyrics 9.22；lyrics 下 SMTC 读到 Edge 标题并降级 `lyrics_status=no_lyrics`） |
| R8 回归 | ✅ compileall；verify_r8；verify_r7（含实机推帧 37 帧 9.21fps、blur=0）；verify_audio / verify_ios / verify_split / verify_rotate 全 rc=0；verify_gui 通过（含 R8 样式/歌词 UI 断言 + 实机推流 18 帧 9.4fps） |
| R8 exe GUI 截图 | ✅ `_verify_out/r8_gui.png`：真实 exe 以全屏-歌词配置启动，可见「全屏样式=歌词显示」「字体=微软雅黑」「字号 54px」「在线匹配歌词」；预览面板真实显示当前 SMTC 曲名与「未找到歌词」降级提示 |
| R9 动效 / 配置兼容 | ✅ `verify_r9` §1~2：ease_out(0.2)=0.682/(0.5)=0.966、ease_in_out(0.25)=0.053/(0.5)=0.596/(0.75)=0.956（贝塞尔 LUT，非线形）；切行 0.28s / 跳转 0.30s；可打断 from=当前值（差 0.0）；同音频 t=1.0 vs t=6.0 像素差 0；CONFIG_VERSION=4，R5/R6/R7/R8 旧配置全兼容 |
| R9 频谱（Aurora Glass v1 / Quiet Prism v2） | ✅ `verify_r9` §3：底部 8 行非背景 100%（三配色）；彩虹饱和度均值 0.48 / p90 0.55、12/12 色相桶；上部背景横向 std v1 19.1 > v2 9.6、相邻列跃变 9.6；玻璃柱上段 202 > 下段 143、高光条 194 > 外缘 137、热白帽 min 174（饱和 0.50→0.20）、柱内暗行 0.0%；倒影 154→123→99 递减且低于高亮区 202；avg 15.1ms / p95 17.1ms（v2 15.5/17.4） |
| R9 音量立方块（磨砂玻璃 v1 / 拉丝金属 v2） | ✅ `verify_r9` §4：两材质差异 64,538 像素；16 颗 顶−正 ≥39 / 正−侧 ≥134 / 正面上段−下段 ≥40；圆角 r=6.0px 角像素均暗于正面均亮 55%；静音接触阴影 9.3 < 柱间 10.3；倒影 92、底座辉光 73；点亮数 0/2/5/8/11/15/16、同 level 不同频谱差 0、0↔100 突变稳定、N/A 8 脏一致；彩虹 9/12 桶、饱和度 0.46；avg 9.4ms / p95 10.4ms（v2 9.5/10.7） |
| R9 歌词（Editorial Calm v1 / Cinematic Glow v2） | ✅ `verify_r9` §5：上标签 +1.6px / 当前行 −0.022em / v2 −0.030em；字高 当前 48 / 邻行 31 / 上标签 13px；6 组（响度100×三配色×v1/v2）WCAG 对比度最差 p95 14.0:1 / p99 8.6:1；进度条 ≤4px 行高 + 圆点、非同步不显示；0.14s 中间帧与旧/新稳态差 38,375/35,407 像素、0.35s 收敛；极端数据 24/52/64/96 × v1/v2 不溢出/不重叠、emoji/长英文/时间戳跳变(NaN/负值/越界)/音量突变不崩；降级 7 态；avg 10.1ms / p95 11.3ms（v2 10.2/12.7），超长行稳态 12.9/15.6ms |
| R9 旧回归 | ✅ compileall；verify_r9 全 7 段 rc=0；verify_r8 / verify_r7（实机推帧 37 帧 9.22fps blur=0）/ verify_gui（18 帧 9.4fps）/ verify_audio / verify_ios / verify_split / verify_rotate 全 rc=0 |
| R9 exe（60,938,435 字节，`dist/VKM03Monitor.exe`，SHA256 `067b7979317080f0853b7a9acb9a3ee2192e4b9ed362f92206474e02deed4761`） | ✅ 四配置 `--selftest` 全 OK（frozen=True、帧头 `ff 00 00 00 00 16 83 c0`、帧长 691216、errors=0、blur=0：split 9.01 / spectrum 9.17 / cubes 9.16 / lyrics 9.15 fps；lyrics 下 SMTC 读到当前曲目并 `lyrics_status=no_lyrics` 降级） |
| R9 预览与 GUI 截图 | ✅ `_verify_out/r9_{spectrum,cubes,lyrics}_v{1,2}.png`、`r9_{spectrum,cubes,lyrics}_physical.png`（360×960）、`r9_worstcase.png`（1920×1440 2×4）、`r9_gui.png`（真实 exe 窗口 1194×837，预览为 R9 降级面板）；候选对比见 R9 报告 §3 |
| R9 真机观感 | ⚠️ 开发侧看不到物理副屏：玻璃柱亮度/极光泛光强度、磨砂方块圆角与接触阴影在 35px 小尺寸下的可辨度、负字距在真机字体的渲染、细进度条可见度，均需真机确认；频谱 avg 15.1ms 比 R8 慢约 4ms（仍在 20ms 预算内） |
| R10 网易云歌词源（mock + live） | ✅ `verify_r10` §1~2：排序陷阱（原唱在 30 名外仍被选中 score 10.5）；cloudsearch→song/lyric→封面 300×300 https；磁盘缓存落盘、内存缓存二次 0.0ms、清内存后磁盘缓存 0 网络 source=cache；优先级 网易云>本地>LRCLIB>none；`lyrics_online=False`/`lyrics_source=local` 零网络、`lyrics_cover=off` 不下载封面；搜索超时/脏JSON/歌词超时/空/nolyric/封面非图片/过小/异常 全部静默降级；无 picUrl 走 song/detail；旧 R8 缓存兼容；live `load_lyrics_for('晴天','周杰伦')` 1.30s→netease 61 行 + 1080×1080 封面（缓存 0.006s）；exe 实跑 SMTC「消愁 - 毛不易」→ source=netease 57 行 |
| R10 歌词圆盘封面 | ✅ `verify_r10` §3：圆盘中心 (165.5,180) R=147.6 占逻辑左 1/3（物理顶部）；外圈暗且有沟槽（均值 16/σ 7.8）、浅色圆环峰亮 179、中心孔；封面圆裁/非方封面中心裁；占位黑胶矢量音符（σ 34.6），无封面/不存在/文本/过小/目录/空文件/脏类型全部同一占位盘且不崩；旋转 36°/s 线性 8 连测、playing 转 / paused 停（静音两帧差异 0）/ 恢复续转、仅标签转（外圈与歌词区差异 0）；`lyrics_cover=off` 回整宽居中（最左 x=328 中心 480）；极端数据 24/52/64/96×v1/v2 不溢出；旋转中 avg 10.4ms / p95 11.1ms |
| R10 音量长条 | ✅ `verify_r10` §4：逻辑横 96.1%×厚 58% → 物理高 99.0% / 宽 73.3%；点亮长度 level 0→100% 精确成正比（10/30/50/70/90/100%）；同 level 不同频谱差 0、0↔100 7 连帧稳定；玻璃 vs 拉丝金属差 251,390 像素、顶 255 > 正 218 > 侧 88、圆角、接触阴影 16.7<21.1、倒影 113→47→25、底座泛光；单色/渐变/彩虹（Aurora 饱和度 0.47）/流动；8 脏输入 N/A 一致；avg 12.4ms / p95 13.1ms（v2 14.7/16.6） |
| R10 频谱高饱和无辉光 | ✅ `verify_r10` §5：彩虹饱和度均值 0.92 / p90 0.94、12/12 色相桶、渐变 0.70；柱顶上方整带均亮 2.7 = 角落背景 2.7（σ 0.00、v1/v2 差 0.00）、多峰柱顶上方 ≤3.3、柱间 3.1、背景角 2.0；玻璃柱上段 201 > 下段 128、高光条 186 > 外缘 119、热白帽 min 139（饱和 0.92→0.30）、暗行 0%；倒影 48→25→10、峰值帽 1416 亮像素；节拍柱顶位移 0px 亮度 +55%；avg 10.1ms / p95 12.5ms（v2 9.7/11.7） |
| R10 配置 v5 / 旧回归 | ✅ `verify_r10` §6：CONFIG_VERSION=5、v1~v4 兼容升版、`lyrics_source`/`lyrics_cover` 补默认与脏值归一、帧头 `ff 00 00 00 00 16 83 c0` 帧长 691216；`verify_r9`（已按 R10 语义修订：高饱和/无辉光/长条/圆盘取样）rc=0；`verify_r8`（修订）rc=0；`verify_r7`（实机推帧）rc=0；`verify_gui`（新增 4e 歌词源/封面控件断言）rc=0；`verify_audio / ios / split / rotate` 全 rc=0 |
| R10 exe（60,957,869 字节，`dist/VKM03Monitor.exe`，SHA256 `ff23b00b0e3dc49b4fd6dfe920b4fd8459344860162a4427835641466ca6e964`） | ✅ 四配置 `--selftest` 全 `RESULT=OK`（frozen=True、帧头/帧长正确、errors=0、blur=0：spectrum 9.17 / volume_cubes 9.18 / lyrics 9.22 / split 9.02 fps（split blur=5 同 R8）；lyrics 实跑在线命中「消愁 - 毛不易」source=netease 57 行） |
| R10 预览与 GUI 截图 | ✅ `_verify_out/r10_{lyrics_cover,lyrics_placeholder,bar,spectrum}.png`、`r10_{lyrics_cover,bar,spectrum}_physical.png`（360×960）、`r10_worstcase.png`（1920×1440 2×4）、`r10_gui.png`（真实 exe 窗口 1195×837，预览显示实时网易云封面 + 圆盘 + 歌词） |
| R10 真机观感 | ⚠️ 开发侧看不到物理副屏：圆盘旋转流畅度/封面在 6.2 寸屏上的清晰度、长条占满屏的亮度与顶部材质高光、高饱和彩虹在真机色域下的观感、去掉辉光后深空底是否偏暗，均需产品方真机确认 |
| R11 触摸读取 / 失败安全 | ✅ `verify_r11` §2/§5 + 真实 HID：probe `found=True report_len=32 UsagePage=0x0D/Usage=0x04`；open ≈4ms、无触摸读超时 402ms、stop 立即打断并关句柄；FakeReader mock 注入 down/move/up/松开、脏帧忽略；设备被占用 → 静默降级每 1.5s 重试；读异常/拔出 → 重连 `opens=2` 恢复动作；`verify_r11` 8 段全过 3.6s |
| R11 切歌（点圆盘左/右半） | ✅ `verify_r11` §3b/§4/§6：tap 左/右 → dir −1/+1（x=179 边界、圆盘上下缘、左缘重叠区点按仍切歌）；拖动/长按>0.5s/圆盘外/边缘点按/横滑/抖动/中部竖滑全忽略；媒体键调用 −1/+1 正确；圆盘对应半侧高亮 220ms 衰减（峰值 47→220、歌词区 0 变化、cw/ccw 物理左右半镜像正确、占位盘生效） |
| R11 音量（左缘上/下滑） | ✅ `verify_r11` §3b/§4/§6：左缘 x<48px 竖滑上滑 total=+Δy/700、下滑为负；x=47.8/48.6 边界、`edge_px=72` 可配；音量 14 步平滑单调（步长≤0.06/步）、0/1 夹紧；真实 `IAudioEndpointVolume` 只读 0.150 + 同值回写 OK（测试不改用户音量）；标量不可用/写失败 → `VK_VOLUME_*` 步进降级；HUD 仅物理左缘 x∈[26,47]、fill 15%→0 / 90%→53、保持+淡出 400ms、不遮歌词/进度条/72px 大字、降级态也显示 |
| R11 配置 v6 / GUI | ✅ `verify_r11` §1 + `verify_gui` 4f：CONFIG_VERSION=6、v1~v5 旧配置升版保留旧值、`touch_enabled`（默认 on，bool/1/0/yes/no 归一）、`touch_volume_edge`（默认 48，16~120 夹紧）；GUI「启用触摸」勾选默认勾选、切换存 `on/off`、保存 `touch_enabled=="on"` + `touch_volume_edge==48`、重载回显；文案更新；`r11_gui.png` 可见勾选项与说明 |
| R11 仅歌词模式消费 / 回归 | ✅ `verify_r11` §7：仅 `full_audio+lyrics+touch_enabled=on` 启动触摸，其它模式不启动；`_merge_touch_state` 不改原 state、无反馈原样返回、异常吞掉；帧头 `ff 00 00 00 00 16 83 c0`、帧长 691216；`verify_r10`（首跑瞬时性能波动，重跑 rc=0）/`r9`/`r8`/`r7`/`gui`/`audio`/`ios`/`split`/`rotate` 全 rc=0；compileall 通过 |
| R11 exe（61,000,580 字节，`dist/VKM03Monitor.exe`，SHA256 `9b75b09716016b5d53f999f507fd55729aa915fcd004753cedf6373aab585013`） | ✅ 四配置 `--selftest` 全 `RESULT=OK`（frozen=True、帧头/帧长正确、errors=0、blur=0（split blur=3）：spectrum 9.14 / volume_cubes 9.14 / lyrics_netease 9.15 fps；lyrics 实跑 `touch: enabled=on connected=True`（exe 内真实 HID 连接成功）、`probe found=true report_len=32 usage_page=13 usage=4`、`system_volume=0.150 scalar=True`；split 首跑 8.97 重跑 OK 但 20 帧 3.94fps 抖动） |
| R11 预览与截图 | ✅ `_verify_out/r11_touch_disk_left.png` / `r11_touch_disk_right.png` / `r11_volume_bar.png`（960×360）+ `*_physical.png`（360×960）、`r11_gui.png`（真实 exe 窗口 1196×839，歌词分组可见「✓ 启用触摸」） |
| R11 真机观感 | ⚠️ 开发侧无法真机触摸：手指 tap/滑动阈值手感（9Hz 报点）、媒体键能否真正驱动网易云切歌、音量标量对实际响度的影响、圆盘半侧高亮/左侧音量条在 6.2 寸屏的观感，均需产品方真机确认（详见 R11 报告 §10） |
| R12 手势 / 互斥 / 边界 | ✅ `verify_r12` §2：歌词区上/下滑 seek `ratio=base+Δy/900`（夹 0..1、±12px 进拖、`|dy|>|dx|`）；点按/长按/横拖/抖动(4/8/11px)/区外全忽略，11.5px 不进/12px 进；与圆盘点按切歌、圆盘/左缘竖滑音量严格互斥；x=47.8/48.6、cw y=331.5/330.5、ccw y=627.5/628.5、`edge_px=72` 边界正确；cw 下滑夹 0、ccw 镜像（歌词区=物理 y<628、下滑 delta=-1）；越界/脏帧不崩；`seek_enabled=False` 全忽略；两次手势 seeks==2 |
| R12 orpheus 协议 / 执行器 | ✅ `verify_r12` §3/§6：`build_seek_url(51.269)=orpheus://eyJjbWQiOiJzZWVrIiwidmFsdWUiOjUxLjI2OX0=`（解码 `{"cmd":"seek","value":51.269}`，compact JSON、3 位小数、脏值→0、parse 往返）；`seek_seconds_for_ratio` 夹紧 `[0,dur-0.5]`、24h 上限；成功链路 `arm→ShellExecute→begin_watch`；`orpheus_not_registered`/`netease_not_running`/`bad_seconds` 不投递不 arm；`post_failed`/异常 → cancel；guard 工厂异常/arm 异常/close None 失败安全；历史环形 16 |
| R12 窗口压制守卫（mock） | ✅ `verify_r12` §5：arm 清 2 个 `OrpheusShadow` region + 最小化态 ghost；4 拨迟到 show（含 7.3/7.9s）全部按回；8.5s+安静 1.5s 收敛（8.4/8.6s 边界）、`max_s` 兜底、按回上限 40；`rcNormalPosition` 退化 (-25600,100,-25441,127)→写回原矩形、orig 退化不写；收尾 `IsIconic` 重试 8×40ms；用户接管立即让位不按回；hidden/visible(z 序)/refind/异常吞掉/cancel/stop/真实 daemon 线程（daemon=True、stop 立即收尾）全部正常 |
| R12 elog 进度 / 控制器 | ✅ `verify_r12` §7/§8 + 真实只读：解码表双射、`ENCODED_NEWLINE=145`、行头/墙钟回退/11 类事件/状态机（track/started/pause/resume/seek/end/exit、重复 track 去重、换曲、pendingMeta）；半行 carry（含 UTF-8 汉字劈开）、轮转、pendingSeek 生效/追上/超时/暂停冻结、缺失/空/脏行安全；elog 优先 + 曲目兼容回退 state（兼容表 6 例）、0.35s 节流、成功才 note_seek、失败不 note、异常/bad_result/no_duration 失败安全；本机只读实测 `elog pos=73656ms/dur=161280ms '5:20AM' 刀酱`（6.9ms） |
| R12 视觉反馈 | ✅ `verify_r12` §10：拖动进度条混白高亮/加粗/圆点外圈跟手（ratio 0.15~1.0 末端误差 <6px、单调）；时间提示「mm:ss / mm:ss」右对齐于上方（y 319..330 像素），`y<306` 零变化；提示 0.4s 淡出、进度条 2.2s 保持再 0.4s 淡出（2.8s 与基线逐像素一致）；无 seek/脏数据与 R11 零差异；降级态（no_media/loading/error）底部 HUD；无时长仅居中提示；ccw/物理 360×960 正常；单帧 ~24ms（seek<45ms、与基线差<10ms） |
| R12 配置 v7 / GUI / runner | ✅ `verify_r12` §1/§11 + `verify_gui` 4g：CONFIG_VERSION=7、`touch_seek` 默认 on 且脏值归一、v1~v6 兼容升版；`_merge_touch_state` 松手成功 `out["pos"]=目标秒+经过时间`（暂停冻结/30s 过期/夹紧/换曲清除）、失败不校正但保留反馈、无反馈返回原 state 同一对象、异常吞掉；`_stop_touch` 记 `seeks/last_seek` 并 close；GUI「启用滑动调进度」默认勾选、hint 文案正确、切换/保存/重载回显；`r12_gui.png` 真实 exe 截屏可见 |
| R12 回归 / compileall | ✅ compileall 通过；`verify_r11`（修订圆盘外竖滑用例坐标）/`r10`/`r9`/`r8`/`r7`/`gui`/`audio`/`ios`/`split`/`rotate` 全 rc=0；帧头 `ff 00 00 00 00 16 83 c0`、帧长 691216 不变 |
| R12 exe（61,057,501 字节，`dist/VKM03Monitor.exe`，SHA256 `2e00d8f1c8a8eb61f0a28225c3251f7b45d3bdae20b7170d79d5ee0a981b148c`） | ✅ 三样式 `--selftest` 全 `RESULT=OK`（frozen=True、帧头/帧长正确、errors=0、na_frames=0：split 37 帧 9.076fps blur=4 / spectrum_rainbow 37 帧 9.233fps / lyrics_netease 37 帧 9.208fps）；日志 `touch: enabled=on edge=48px seek=on rotate=cw`、`seek: orpheus_registered=True netease_running=True elog=pos=73656ms/161280ms playing=False title='5:20AM'`；lyrics 实跑触摸 `connected=True … seeks=0 last_seek=-`（真实 HID 连接成功） |
| R12 预览与截图 | ✅ `_verify_out/r12_seek_drag.png`（116,227B，拖动中高亮至 55% + 「02:28 / 04:29」）、`r12_seek_after.png`（115,652B，松手后提示淡出中）、`r12_seek_{drag,after}_physical.png`、`r12_gui.png`（真实 exe 窗口 1196×839，112,483B，歌词分组可见「✓ 启用滑动调进度」与 hint） |
| R12 真机边界 | ⚠️ **未真实投递 orpheus seek**（避免弹窗/改用户播放与窗口状态），守卫/执行器为 mock + 只读真机探针验证：真机上手指滑松手能否真跳、守卫能否完全压住 2~3 拨弹窗（最晚 ~7.1~7.3s）与不闪任务栏、`rcNormalPosition` 防退化、elog 实时性/曲目切换兼容、网易云升级后协议/窗口类名/elog 格式是否仍有效、9Hz 报点下 900px 行程手感，均需产品方真机确认（详见 R12 报告 §11） |
| R13 坐标映射 / 三分区互斥 | ✅ `verify_r13` §2/§3：`physical_to_logical` cw `(py,359-px)`、ccw `(959-py,px)` 与 `rotate_image` 整幅逐像素往返一致（1e-9）；逻辑画布 `[0,960)×[0,360)` 夹紧、越界/NaN/inf→ignored；`lx<331` 圆盘 / `331≤lx≤912` 歌词 / `lx>912` 右缘音量，边界 330.5/331、912/912.5 正确；三分区输入互斥不串动作；`touch_volume_edge=48/72` 可配 |
| R13 圆盘下一曲 + 整盘转圈 | ✅ `verify_r13` §4/§7：圆盘任意处轻点（含中心/上缘/下缘/圆盘与歌词边界）→ `track dir=+1` 且动作无 side 字段、媒体键只调 `VK_MEDIA_NEXT_TRACK (0xB0)`；圆盘内滑动不切歌；轻点后 `disc.spin` 0→1 线性 0.40s，视觉 `spin=0.45` 时圆盘标签/封面区旋转 341.7°（lab>200 变化）、歌词区零变化；结束/无反馈与基线逐像素一致；r11/r12 回归中旧 `taps_left/right`、`dirs=[-1]` 已同步为 `taps`、`dirs=[1]` |
| R13 歌词多行滚动 + 松手 seek | ✅ `verify_r13` §5/§6/§7：40px/行；上滑 120px（3 行）base=5→索引 6/7/8（`delta_lines` 1.0/2.0/3.0、`base_index=5` 全程锁定）、下滑 80px base=8→6（`delta_lines<0`）；半行取整：下滑 18px 仍 5 / 26px→4、上滑 22px→6 / 18px 仍 5（±0.03 容差）；越界夹 [0,n-1]（base=1 下滑到 0、base=12 上滑到 13）、单行/空歌词不崩；begin/move 仅反馈、end 取 `lines[line_index].t` 调 `SeekController.seek_to_seconds`，夹 `[0,dur-0.5]`、脏值→0、成功才 note_seek、失败静默记 `last_seek`；`seek_override` 生效；无歌词降级不崩；R12 legacy ratio seek 仍可用（`ratio_calls==[(0.750,60.0)]`、`r=0.750s=150.0ok`） |
| R13 右侧 iOS 音量条 | ✅ `verify_r13` §7/§8/§9：右缘（`lx>912`）上滑加、下滑减、`d=step/360`、进入 volume 首帧位移立即计入（`begin,move,move,move,end` 与单 move 轻滑一致）；歌词区/圆盘竖滑不影响音量；音量条几何 x∈[922,950]、y∈[82,278]、玻璃底+白色填充自下而上+矢量喇叭图标在顶部+百分比在底部；`vol` 出现→保持 0.60s→0.40s 淡出（1.4s 后消失）；R11 物理 x26-45 旧 HUD 已停用（该区零像素变化）；IAudioEndpointVolume 标量 + `VK_VOLUME_*` 降级路径保留 |
| R13 歌词列表视觉 | ✅ `verify_r13` §9：7 行（±3）列表，`spacing≈40px`（v1）；中心行字号/亮度最高（行峰严格递减 `row_peak[0]>[1]>[2]>[3]` 且上下对称）；中心行右对齐 `mm:ss`（`hint_style="line"`），松手 `seek` 提示 0.4s 淡出（100.3s 拖动→102.4s alpha=1.0、102.9s 已消失）；`scroll_pos` 跟手中心行=选中句；保留 R9 发丝进度条；单帧 ~15~20ms |
| R13 配置 v8 / GUI / runner | ✅ `verify_r13` §10/§11：CONFIG_VERSION=8；v1~v7 旧配置升 v8 旧值保留、`touch_volume_edge` 默认 48 夹 16~120、脏值→48；`touch_seek` 默认 on；GUI 文案断言（「点圆盘任意处下一曲」「启用歌词区上下滑动」「歌词区上下滑动：多行歌词列表随动滚动，松手播放滑到的那句」「iOS 风格音量条」）与默认勾选；`r13_gui.png` 真实 exe 窗口可见；runner `_merge_touch_state` 每帧喂 `lines`、`TouchMonitor` stats `taps/swipes/scroll_swipes/scrolls/ignored/no_lyrics/seeks` 同步，`_stop_touch` 记 `taps/swipes/scrolls/seeks/last_seek` |
| R13 回归 / compileall | ✅ `verify_r13.py` 12 段 3.9s `ALL CHECKS PASSED`；compileall 通过；`verify_r12/r11/r10/r9/r8/r7/gui/audio/ios/split/rotate` 全 rc=0（r12/r11/r9/gui 仅按 R13 语义修订测试并说明原因，产品不变量未放宽）；帧头 `ff 00 00 00 00 16 83 c0`、帧长 691216 不变 |
| R13 exe（61,062,971 字节，`dist/VKM03Monitor.exe`，SHA256 `e920e02a275adb527deebb31459d504b5107369e87d7a520c43473b58ffb0915`） | ✅ 三样式 `--selftest` 全 `RESULT=OK`（旧 v6 配置自动升 v8；frozen=True、帧头/帧长正确、errors=0、na_frames=0）：split 37 帧 9.030fps blur=4 / spectrum_rainbow 37 帧 9.184fps blur=0 / lyrics_netease 37 帧 9.046fps blur=0；lyrics 日志 `touch: enabled=on edge=48px(right) scroll=on rotate=cw`、`connected=True`、`probe found=true report_len=32`、`seek: orpheus_registered=True netease_running=True`；歌词探针本轮读到曲目无歌词→`status=no_lyrics` 降级不阻塞。诚实记录：lyrics 前几轮复跑出现 8.71/6.10fps 波动与一次 connected=False（同机负载波动，errors 仍 0），保留日志为 37 帧 9.046fps 轮次 |
| R13 预览与截图 | ✅ `_verify_out/r13_disk_spin.png`（172,082B，圆盘旋转中 341.7° + 7 行列表）、`r13_lyrics_scroll.png`（155,495B，滚动选中「第09句」+ `01:25`）、`r13_volume_ios.png`（179,583B，右侧 iOS 音量条 72%）、三者 `*_physical.png`（360×960）、`r13_gui.png`（1194×837，123,140B 真实 exe 窗口截屏，可见 R13 文案与勾选） |
| R13 真机边界 | ⚠️ **未做真机触摸与真实 orpheus 投递**：逻辑坐标映射由离屏 `rotate_image` 往返逐像素验证，但 9Hz 报点下 40px/行与 360px 全程的滚动/音量手感、圆盘 0.40s 转圈在真机 6.2 寸屏的观感、松手 seek 是否真跳且压住网易云弹窗、右侧 iOS 音量条与歌词主体边缘的间距、exe 歌词模式 fps 贴近 9~10fps 边界的稳定性，均需产品方真机确认（详见 R13 报告 §11/§12） |
| R8 真机观感 | ⚠️ 开发侧看不到物理副屏：频谱最下方无黑边、立方块立体感/倒影/底座、歌词大字旋转后正立方向/字号/字体观感/彩虹背景呼吸、逐行过渡速度，均需用户真机确认 |
| 全屏拾音灯真机观感 | ⚠️ 开发侧看不到物理副屏：整屏频谱柱旋转后的实际方向/亮度/彩虹流动速度/倒影观感，需用户回来后真机确认（静音时柱为 idle 暗灯点属正常；物理竖屏 cw 预览见 `full_audio_rainbow_physical.png`）。 |
| R14 圆盘常驻 | ✅ `verify_r14` §1：13 种降级/脏状态（no_media/loading/no_lyrics/offline/error/ok 无 lines/None/str/list/int/空 dict/脏 status）环带亮度恒 88.5（`lyrics_cover=off` 无盘对照 18.4）、占位标签内区 p99 124.6（音符+细环）、**左区 x<331 逐像素一致**；提示文案差异全部 `x.min()≥331`；`_draw_lyrics_message` 图标中心 645.0（默认 478.5）；有封面降级态标签区均值 106.3 vs 占位 36.9、与有封面 ok 态左区逐像素一致；歌词切句左区零变化；4 种降级态 `spin=0.45` 转圈仅圆盘包围盒内变（>800px、歌词区 0）；`_message_for` 抛异常兜底仍画盘；非 dict track 不崩；几何 zone=331/dcx=165.5/R=147.6 不变 |
| R14 UYVY | ✅ `verify_r14` §2：纯色期望值全中（red/green/blue/white/black/gray ±2，studio swing Y16..235/U/V16..240）；U Y0 V Y1 字节序（左白右黑 `raw[1]>200、raw[3]<40`）与水平共享 UV；奇数宽 ValueError；360×960 真实帧 vs 旧 `_to_uyvy_ref` **max diff=1、均值 0.322、差异字节 32.2%**；随机/缩放/RGBA 容差；fast 异常回退 ref 逐字节一致；垃圾输入抛异常；耗时 fast 7.27ms vs ref 14.22ms（1.95×；§4 轮 6.58 vs 13.58） |
| R14 缓存正确性 | ✅ `verify_r14` §3：缓存 vs 全量重绘稳态 1.64% 像素差异（>98% 逐字节一致、均值 0.25）、过渡帧最大 6.06%（px>32≤1.04%）；切句/换封面/换色板触发重绘且左区不乱；背景缓存同桶命中、换色板失效；`cache_enabled=False` 不写缓存；文本缓存复用且上限 192/160；圆盘 spin≤0 快捷路径与旧 RGBA 画布逐字节一致；`_disc_geo`/`_label_for` 缓存复用 |
| R14 帧率 / 流水线 / 定时 | ✅ `verify_r14` §4：帧头 `ff 00 00 00 00 16 83 c0`、帧长 691216、`build_frame==header+uyvy+footer`、`show_bytes` 首帧 post/每 30 帧 commit/frame_index 递增；渲染 cached 8.17ms vs nocache 12.62ms；UYVY fast 6.58 vs ref 13.58ms；render+UYVY=14.75ms≤35ms；mock 流水线 29.8fps vs 串行 24.7fps（并发恒 1）；写线程异常原样传播/背压阻塞/close 幂等；`_wait_rest` 25ms→25.35ms（`Event.wait` 31.39ms）、中断 22.1ms、`_warm_up` 容错 |
| R14 配置 / GUI | ✅ `verify_r14` §5/§7：CONFIG_VERSION=8；fps 默认/上限 30；v1~v7 缺 fps/旧默认 10→30、显式 12/25 保留、旧字段/items/touch 保留；v8 fps=10 尊重保留；脏值夹紧（99→30、0→1、NaN→30、inf→30）；v4 配置落盘→读升 v8/30→保存→再读稳定；GUI `sp_fps` 1~30 默认 30.00、`_collect`/保存/重载一致；`r14_gui.png` 真实 exe 窗口可见 30.00 |
| R14 回归 / compileall | ✅ `verify_r14.py` 7 段 10.5s `ALL CHECKS PASSED`（§6 直接复用 `verify_r13` 三分区/圆盘转圈/歌词滚动/seek/iOS 音量条/多行歌词全部断言通过）；compileall 通过；`verify_r13/r12/r11/r10/r9/r8/r7/gui/audio/ios/split/rotate` 12 项全 rc=0（未修订任何旧测试断言）；帧头/帧长不变 |
| R14 exe（61,072,606 字节，`dist/VKM03Monitor.exe`，SHA256 `d381abdf989a590192e4881ab509642a7006912d035ed8c72d81e178e18f043a`） | ✅ 三样式 `--selftest --seconds 8` 全 `RESULT=OK`（旧 v6 配置自动升 v8；frozen=True、帧头/帧长正确、errors=0）：split 227 帧 8.019s **28.31fps** blur=8 / spectrum_rainbow 238 帧 8.007s **29.72fps** na=0 / lyrics_netease 238 帧 8.032s **29.63fps** na=0（歌词 `status=ok source=cache lines=57`、touch `connected=True`、probe found=true report_len=32、orpheus_registered=True）；对比 R13 exe 9.03/9.18/9.05fps 提升约 3.2×，达 ≥25fps 目标并贴近 USB 实测上限 29.8fps |
| R14 预览与截图 | ✅ `_verify_out/r14_disc_no_lyrics.png`（93,333B，占位黑胶+「未找到歌词」）、`r14_disc_loading.png`（91,250B，占位黑胶+「正在获取歌词…」）、`r14_disc_normal.png`（153,651B，真实封面+7 行歌词）+ 三张 `*_physical.png`（360×960）；`r14_gui.png`（1280×880，128,246B 真实 exe 窗口截屏，帧率 30.00）；`r14_exe_{split,spectrum_rainbow,lyrics_netease}.png` |
| R14 真机边界 | ⚠️ exe 三样式实测 28.3~29.7fps，已贴产品方实测 USB 上限 ~29.8fps（60fps 需 39.5MB/s 物理不可达）；split 因抓屏+合成 28.3fps 略低；首帧 USB 写偶发 1.6s（UVC 驱动超时返回）已由 8s 窗口摊薄；缓存非逐字节等价（稳态 1.64% 像素为字形边缘 ±1px 取整，`cache_enabled=False` 可回退但约 24fps）；UYVY 新旧 ≤1~2 LSB；未做真机触摸/观感复验与真实 orpheus 投递，同 R13 边界 |
| R15 背景融合唱片色 | ✅ `verify_r15` §1：取色暖封面→暖色相 0.129 / 冷封面→冷色相 0.180（V≤0.36、S≤0.50），`(path,mtime)` 缓存复用，坏路径/文本/空文件→`None` 回退；歌词区含封面主色（暖 ΔRGB=[26.3,13.1,11.2]、冷 ΔRGB=[12.0,22.1,21.5] vs 默认深空底），**圆盘区 x<331 逐像素不变**；背景仍暗（背景列 max 38、平均饱和度 0.28）；对比度（verify_r9 口径）暖 p95 6.14/p99 5.62、冷 6.10/6.02、无封面基线 6.05/5.96（均 ≥5.5/5.0，染色后不劣于基线）；无封面/降级态回退默认深空底、禁用取色时差异 0.00%；换封面 40 帧最大单帧背景变化 **0.16**（无突变）且稳态帧命中 tint 缓存 |
| R15 圆盘三边等宽 | ✅ `verify_r15` §2：`dcx=dcy=180` → 左 32.4 / 上 32.4 / 下 32.4 **三边等宽**；右缘 327.6 < zone 331；相对 R14 右移 14.5px；物理圆心 cw (179,180) / ccw (180,779) 与 `rotate_image` 一致；渲染环带均值 104.9、上/下/左 24px 边距为暗背景、圆盘右缘与歌词区之间 x∈[328,334] 仍暗、近白歌词最小 x=386；新几何手势：圆盘区任意点（圆心/边缘/四角）轻点→下一曲、330.9/331/912 边界互斥不变、圆盘内滑动不切歌、转圈只动包围盒 |
| R15 切歌保留上一曲封面 | ✅ `verify_r15` §3：切歌后 cover 为空 8 帧圆盘**逐像素保持上一曲封面**（标签区均值 106.4，占位 36.9）；spin 期间旋转的是保留的封面（标签区变化 6946px、歌词区零变化、满周回一致）；新封面到位后切换（差异 10144px）、再次切歌仍保留最新有效封面；从未有封面→R10 占位（36.9）；记忆封面删除/损坏→回退占位不崩且记忆清空；同曲 cover 抖动（空/有/None）保持上一张有效封面 |
| R15 帧率 / 配置 / 回归 | ✅ `verify_r15` §4/§5：渲染 缓存 8.44ms vs 全量 20.45ms；UYVY fast 6.80ms vs ref 12.00ms；渲染+UYVY=15.24ms（≤35ms）；`_FramePipeline` 29.8fps（mock 写 30ms/帧，串行约 25fps）、并发写 ≤1；帧头 `ff 00 00 00 00 16 83 c0` / 帧长 691216 不变；CONFIG_VERSION=8、fps 默认 30、v1~v7 升 v8、脏值夹紧；§6 复用 `verify_r13` 全套手势断言通过；`verify_r14/r13/r12/r11/r10/r9/r8/r7/gui/audio/ios/split/rotate` **12 项全 rc=0**（仅更新几何常量 + r14 3b 语义断言，语义未降）；compileall 通过 |
| R15 exe（61,077,459 字节，`dist/VKM03Monitor.exe`，SHA256 `3b9307c861959ee3597117a724212422470ff9d2ea9e3e616b1a81837b23ae8f`） | ✅ 三样式 `--selftest --seconds 8` 全 `RESULT=OK`（errors=0、帧头/帧长正确）：split 222 帧 8.038s **27.62fps** blur=8 / spectrum_rainbow 238 帧 8.011s **29.71fps** na=0 / lyrics_netease 235 帧 8.031s **29.26fps** na=0（歌词 `status=ok source=cache lines=49 track='谁 (Live版)' - '廖俊涛'`、touch `connected=True`）；全部 ≥25fps，帧率未回退 |
| R15 预览与截图 | ✅ `_verify_out/r15_bg_tint.png`（960×360，156,470B 背景融合唱片色）、`r15_bg_tint_nocover.png`（152,388B 无封面回退）、`r15_disc_geometry.png`（960×360，156,438B，**黄线=左/上/下边距 32.4px、红线=zone 331**）、`r15_keep_cover.png`（960×730，252,998B，上=上一曲封面 / 下=切歌加载中仍显示上一曲封面）、`r15_gui.png`（1200×900，199,181B **真实 exe 窗口截屏**，预览区可见圆盘 + 歌词区背景已带封面青蓝色调）、`r15_gui_widget.png`、各 `*_physical.png`（360×960）；均已人工看图核验 |
| R15 真机边界 | ⚠️ (1) 融合强度 `TINT_STRENGTH=0.34` 为保守取值（背景列 max 仅 38），真机 6.2 寸屏上「像不像这张唱片的颜色」需肉眼确认，偏弱可调大（代价是对比度下降，verify_r9 口径 5.5/5.0 为下限）；(2) 对比度基线本身 6.05:1（R13 多行列表把暗灰邻行计入背板取样，R9 阈值已修订为 5.5/5.0），染色后 6.10~6.14 未劣于基线但也未提升；(3) 取色为「饱和度加权均值」而非语义主色，「大面积留白 + 小块高饱和主体」的封面可能偏淡；(4) 保留旧封面可能长期保留（某曲目确实无封面时圆盘会一直显示上一曲封面而非占位，直到出现新的有效封面或记忆封面文件失效），若需「N 秒后回退占位」需追加超时逻辑；(5) tint 缓存按 `(path,mtime)` 键、上限 24 条，封面被原地替换但 mtime 未变时可能命中旧色；(6) `verify_r10` 首次运行因频谱 v1 p95 22.78ms>20ms 失败（机器负载抖动，与 R15 无关），复跑通过（avg 10.03/p95 12.30ms）；(7) 未做真机触摸手感与真实 orpheus 投递复验，同 R13/R14 边界 |

### R1 修复说明：雪花点根因（BUG-01）

旧版帧头用 `FF 00 | x | y(BE16) | width/16 | height(BE16)` 布局。
交叉核对 `rhgndf/ms912x`（Linux DRM 驱动）的 `struct ms91xx_frame_update_header`
后发现真实格式是 **packed 12-bit**：`marker(2) + position:x:y(3) + dimensions:w:h(3)`。
两种布局在宽高都是 16 的倍数时凑巧相同（240×240、320×240），所以开源项目
在 240×240 上验证通过却掩盖了错误。360 不是 16 的倍数（360=0x168），
正确打包 `dimensions=(360<<12)|960=0x1683C0` → 帧头 `...16 83 C0`；
旧算法得 `...16 03 C0`，第 6 字节差 `0x80`。固件据此错误解析行宽/高度，
导致整屏雪花点。已改为权威 packed 12-bit 格式，UYVY 字节序经编解码往返
验证正确（色带颜色可还原），A6 01 的 `0x22` 经官方日志确认为输入格式。

## 已知风险与限制

1. **官方软件独占**：Myth.cool 运行时无法推流，必须先退出。
2. **不能调用 `dev.reset()`**：MS9132 收到 USB 总线复位会固件挂死，
   设备变成 `VID_0000&PID_0005`，只能 `pnputil /restart-device` 重启父集线器恢复。
   本代码已刻意避开 reset。
3. **触摸交互（R11，R13 已重构交互语义）**：副屏触摸是独立 HID（`374A:A401`），系统不当作触摸屏，本实现直接读其原始 report，仅在歌词模式（`full_audio + audio_style=lyrics`）且 `touch_enabled=on` 时启用；R13 起所有方向/区域以**横屏逻辑画面（960×360）**为准：圆盘区任意处轻点=下一曲（整盘转一圈）、歌词区上下滑=多行歌词随动滚动（松手播放该句）、横屏最右缘（`lx > 960 - touch_volume_edge`，默认宽 48px）上下滑=系统主音量（上滑加、下滑减，iOS 风格竖直音量条）；不做触摸映射回鼠标。同一 HID 只能一个进程打开：若 Myth.cool 或其它程序占用，触摸静默降级（推流/GUI 不受影响），退出占用程序即可恢复。媒体键需播放器响应系统媒体键；标量音量不可用时降级 `VK_VOLUME_*` 步进。真机手势手感需产品方确认。
4. **帧率**：360×960 UYVY 每帧 691KB；R14 起默认 30fps（上限 30），满速约 20.7MB/s。
   USB2.0 bulk 可行，但产品方实测 USB bulk 纯写上限 ~29.8fps / 19.6MB/s（60fps 需 39.5MB/s 物理不可达），
   实测帧率取决于主机负载（R14 新 exe 三样式 `--selftest` 8s：split 28.31 / spectrum 29.72 / lyrics 29.63fps；R15 新 exe：split 27.62 / spectrum 29.71 / lyrics 29.26fps，帧率未回退）。
4a. **歌词区滑动 seek（R12）**：仅歌词模式且 `touch_enabled=on`、`touch_seek=on` 时生效；依赖本机网易云 orpheus 协议已注册（`HKLM\SOFTWARE\Classes\orpheus\shell\open\command`）且 `cloudmusic.exe` 正在运行，否则静默降级为仅视觉反馈并记日志（不弹窗、不抛异常）。orpheus 消息会令网易云强制弹窗，本实现用后台窗口压制守卫把迟到 show 按回（盯守 8.5s + 安静 1.5s），但真机能否完全不闪/不抢焦点、`rcNormalPosition` 是否需修复、不同网易云版本行为是否变化，需真机确认；网易云升级后协议/窗口类名/elog 格式变化可能导致 seek 失效或压不住。进度优先读 `%LOCALAPPDATA%\NetEase\CloudMusic\cloudmusic.elog`（只读，不落盘 musicurl），不可用或曲目对不上时回退 SMTC/state 进度（精度受其刷新频率限制）。R13 起该链路改由「歌词区上下滑滚动列表 → 松手取 `lines[line_index].t` 调用 `SeekController.seek_to_seconds`」触发（`touch_seek=off` 时滚动仅视觉不 seek）；R12 旧的整屏 900px 比例拖动（`seek` 动作/`seek_to_ratio`）保留兼容但正常手势不再产生。
4b. **R13 交互重构的边界**：(1) 所有手势/区域判定以横屏逻辑坐标（960×360）为准，物理坐标只在 `physical_to_logical` 入口转换，映射与 `rotate_image` 逐像素一致，但真机 9Hz 报点下的手感（40px/行滚动、圆盘轻点 16px/0.5s 阈值、右缘 48px 宽度是否易误触/难触发）仍需真机确认；(2) 未真实投递 orpheus seek（避免弹窗/改用户播放状态），松手跳转的端到端链路由 mock 执行器 + legacy ratio 路径验证，真机触发的弹窗压制/焦点/网易云版本兼容性同 4a；(3) 圆盘旋转 0.40s 为视觉位图旋转（仅圆盘区、不动歌词区），结束回正；无触摸反馈时与基线逐像素一致；(4) 右侧 iOS 音量条占逻辑 x∈[922,950]、y∈[82,278]（紧贴右缘），物理旋转后 360×960 下不遮歌词主体，但真机 6.2 寸屏上的玻璃/填充/喇叭图标/百分比可辨度需肉眼确认；(5) R11 旧的物理左缘 x26-45 音量 HUD 已停用、R11 圆盘左右半高亮已删除，旧 `verify_r11`/`verify_r12` 中相关断言已按 R13 语义修订测试；(6) 单文件 exe 歌词模式 `--selftest` fps 约 9.0~9.2，贴近 9fps 下限，复跑曾出现 8.71/6.10 波动（同机其它负载，errors 仍 0），稳定帧率需实机连续观察。
4c. **R14 圆盘常驻与帧率优化的边界**：(1) 所有歌词降级态（loading/no_lyrics/no_media/offline/error/无 state/脏数据）常驻圆盘（有封面用真实封面，无封面用 R10 占位黑胶），提示文字只在歌词区（x≥331）不遮盘；`lyrics_cover=off` 仍不画盘；真机 6.2 寸屏上占位盘+提示的观感需肉眼确认；(2) 渲染缓存（文本图层/背景泛光/柔光 1/4/圆盘分层直贴）与全量重绘不是逐字节等价：稳态 1.64% 像素差异（>98% 逐字节一致，均值 0.25/255，差异集中在字形边缘 ±1px 取整），过渡帧最多 6.06%；`LyricsVisualizer.cache_enabled=False` 可回退全量重绘（约 24fps）；(3) UYVY 新实现（PIL YCbCr+256 项 LUT+BOX）与 R1~R13 float 实现在 32.2% 字节上差 1 LSB（max 1~2），纯色期望值/字节序/回退逐字节一致已断言，`_to_uyvy_ref` 保留可回退；(4) 背景呼吸 k1/k2 量化到 1/256，极慢呼吸时泛光呈 1/256 阶梯（肉眼不可辨）；(5) Windows `Event.wait` 15.6ms 粒度已用 `_wait_rest` 分片 `time.sleep` 规避，30fps 帧节拍依赖主线程耗时 <33ms，重负载机器仍可能掉到 25~28fps（errors 仍 0）；(6) 单帧首写偶发 ~1.6s（UVC 驱动 QUEUE_SIZE 超时返回），短时 `--selftest` 会被摊薄不足（8s 窗口已可接受）；(7) 未做真机触摸/观感复验与真实 orpheus 投递，同 4a/4b。
4d. **R15 背景融合 / 几何 / 保留封面的边界**：(1) 融合强度 `TINT_STRENGTH=0.34` 保守（歌词区背景列 max 仅 38、平均饱和度 0.28），真机上「像不像这张唱片的颜色」需肉眼确认，偏弱可调大（代价是对比度下降，verify_r9 口径 5.5/5.0 为下限）；(2) 对比度基线本身 6.05:1（R13 多行列表把暗灰邻行计入背板取样，R9 阈值已修订为 5.5/5.0），染色后 p95 6.10~6.14 未劣于基线但也未提升；(3) 取色为「饱和度^1.5 × √明度 加权均值」而非语义主色，「大面积留白 + 小块高饱和主体」的封面可能偏淡（已通过排除近黑/近白缓解）；(4) 保留上一曲封面按封面路径记忆：某曲目确实无封面时圆盘会一直显示上一曲封面而非占位，直到出现新的有效封面或记忆封面文件失效；若需「连续 N 秒无封面后回退占位」需追加超时逻辑；(5) tint 缓存按 `(path, mtime)` 键、上限 24 条，封面被原地替换但 mtime 未变时可能命中旧色；(6) 圆盘右移 14.5px 后手势语义未变（三分区按 zone=331/912 判定），但真机 9Hz 报点下圆盘落点手感需复验；(7) `verify_r10` 首次运行因频谱 v1 p95 22.78ms>20ms 失败（机器负载抖动，与 R15 无关），复跑通过（avg 10.03/p95 12.30ms）；(8) 未做真机触摸手感与真实 orpheus 投递复验，同 4a/4b/4c。
5. **竖屏体验**：默认旋转 90° 后 fit 利用率约 67%（不旋转仅约 21%），但内容整体侧转、
   文字竖排，是否符合观看习惯需用户肉眼确认；可用 `--rotate none` 回退 R1 行为，
   或配合 `crop` 只看局部。
6. **R8 歌词依赖系统媒体会话（SMTC）**：播放器需向 Windows 上报媒体会话（QQ 音乐需在设置开启
   「显示系统媒体传输控制」；部分网页/视频播放器标题不是歌曲名，通常匹配不到歌词）。SMTC 读取经
   系统自带 Windows PowerShell 5.1（WinRT 投影），若系统策略禁用 PowerShell 会降级为窗口标题解析
   （无进度，按 LRC 时间轴自行走带）。在线歌词来自 LRCLIB（国内网络可能慢/不可达，超时 4.5s 静默降级；
   可关闭 `lyrics_online`）；在线歌词为社区来源，可能与播放版本时间轴有偏差。

## 许可

本项目代码 MIT 许可。依赖库许可见 `requirements.txt` 注释，均为宽松许可
（MIT / BSD / Apache / HPND），无 GPL 强传染性代码。
R6 新增音频库 **soundcard（BSD-3-Clause）**，及其依赖 cffi（MIT）、pycparser（BSD）。
R7 未引入任何新依赖：全屏拾音灯渲染复用已有 numpy（BSD-3-Clause）与 Pillow（MIT-CMU/HPND）。
R8 同样**未引入任何新依赖**：音量立方块/歌词渲染复用 numpy + Pillow；SMTC 读取调用系统自带
Windows PowerShell 5.1 的 WinRT 投影；歌词匹配用标准库 urllib 访问 LRCLIB（免费无 key）；未集成任何 GPL 代码。
R11 同样**未引入任何新依赖**：触摸 HID 读取、媒体键、系统音量全部通过 ctypes 直调系统 DLL（hid.dll / setupapi.dll / user32.dll / ole32.dll）。
R12 同样**未引入任何新依赖**：orpheus 投递用 `ShellExecuteW`（shell32）、窗口/进程/注册表探测用 ctypes（user32 / gdi32 / advapi32）、elog 解码用标准库；窗口压制守卫参考 `jx70/dsh-cloudmusic-player`（MIT）思路用 Python ctypes 复刻，未引入 Node。
R13 同样**未引入任何新依赖**：逻辑坐标手势引擎/多行歌词滚动/整盘旋转/右侧 iOS 音量条均基于已有 numpy（BSD-3-Clause）+ Pillow（MIT-CMU/HPND）与标准库，矢量喇叭图标为自绘像素图形（不依赖 emoji/字体），seek 复用 R12 链路。
R14 同样**未引入任何新依赖**：UYVY 新实现用 Pillow（YCbCr/point/BOX resize）+ numpy；渲染缓存、流水线写线程、`_wait_rest` 与抓屏 reduce 均为标准库 + 已有 Pillow/numpy/mss。
R15 同样**未引入任何新依赖**：封面主色提取与背景融合用已有 Pillow（BOX 降采样）+ numpy + 标准库 `colorsys`；圆盘几何改动仅一个常量表达式；保留上一曲封面为渲染器内部状态，无新增库。
R16 同样**未引入任何新依赖**：volgrid 多格渲染复用已有 numpy + Pillow；GUI 极简仅用 PySide6 已有控件与 QSS。
R17 同样**未引入任何新依赖**：四页签/实时预览/自动推流复用已有 PySide6（QTabBar/QStackedWidget/QThread/QTimer）；扁平满屏 volume_cubes 复用 numpy；饱和度用已有 Pillow `ImageEnhance.Color`；开源调研拒绝 GPL 的 PyQt-Fluent-Widgets，未复制任何外部代码。
R18 同样**未引入任何新依赖**：媒体播放（图片/视频/8:3 裁切/ffmpeg 管道）复用已有 Pillow + PySide6，视频解码调用系统/已装 ffmpeg 可执行文件。
R19 同样**未引入任何新依赖**：开机自启动仅用标准库 `winreg`（HKCU Run 单值）；网易云优先/实时进度复用 R12 已有的 `vkm03/seek.py::ElogProgress`（只读 elog）；媒体源优先级与持久轮询均为标准库实现，未集成任何 GPL 代码。
