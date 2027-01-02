# 非官方 OPPO 互联 Linux 版 — 移植研究

这是针对 O+ Connect 17.100.15 Windows 客户端的非官方移植项目。主路线使用 Rust 原生连接后端和中文 Qt 桌面界面。常规配对、同账号免确认连接、文件往返、剪贴板和通知已有实机验证。早期 Wine 实验保留供研究和回滚。

**2027-01-02**　当前版本已经接通本机与跨端搜索、手机应用投屏、键鼠共享、镜像与扩展、小布助手等入口。各项分别受手机授权、账号地区、桌面环境和服务开放情况影响。[移植与验收清单](reports/移植与验收清单.md) 区分了真机实测、隔离测试和仍需本人参与的环节。

2027-01-01 已用一加 Ace 5 至尊版实测文件操作、局域网文件夹往返、取消与重试、缩略图和 USB 手动确认。部分重连后手机没有下发完整的传输信息，文件管理和文件收发会分别显示可用状态。两台真机并发、真实 TUN 网卡、远控文件共享、文字剪贴板和认证界面唤醒仍需实机验证。详见 [文件管理、多设备与远控移植](reports/文件管理多设备与远控移植.md)。

截至 2026-12-31，Linux 远控接收端已通过官方服务器的 SDK UDP 注册。实机验证了 TLS 转发、直连切换、桌面画面、指针事件转发、手机主动断开及 KDE Portal 持久授权。回环 UDP 测试覆盖注册、合成画面与键盘输入，Windows 实录通过媒体和输入回放。持续键鼠操作及通道故障回退仍待实机验证。详见 [控制面逆向记录](reports/Windows远程控制接收端逆向.md)、[成功会话抓包分析](reports/Windows远控成功会话抓包分析.md) 和 [传统媒体封装与 SDK 帧补充](reports/Windows远控传统媒体封装与SDK帧补充.md)。

Windows 中文测试脚本按 ANSI / GBK 打包。软件英文显示名沿用用户指定的 `Official OPPO Connect For Linux`。早期云信令实现和 Windows 记录器的验证见 [远控移植续接进展](reports/远控移植续接进展.md)。

远控接收端支持键盘授权回执、Unicode 文本、KDE 快捷键、锁屏、显示器切换、画质、电脑声音、手机发文件至电脑和电源操作。新增项已离线验证，手机端到端联调待恢复。隐私屏需要另行安装并启用 [KWin 6.8 特效](native/kwin-privacy/README.md)。详见 [桌面菜单与键盘移植](reports/远控桌面菜单与键盘移植.md)。

桌面远控会向 KDE 请求保存屏幕共享和键鼠授权。首次连接时，请在电脑上选择要共享的屏幕并允许保存。后续连接会继续使用最近一次获得的 Portal 恢复令牌。若 KDE 撤销权限或原来共享的屏幕已不可用，KDE 会再次请求授权。

同账号免确认连接已在一加 Ace 5 至尊版、ColorOS 16 和欢太大陆账号上验证。已有配对、没有本地记录及 Wi-Fi 中断恢复均可自动连接。见 [实机验收](reports/同账号无感连接实现进展.md) 与 [TrustRing 研究记录](reports/TrustRing续接进展.md)。

原版功能盘点与早期研究见 [移植分析](reports/移植分析.md)。

当前按用户确定的优先级推进：设备连接、文件管理与传输编辑、剪贴板、通知、便签云同步和桌面集成为高优先级；远控及屏幕镜像扩展为中优先级；其余功能后置。

## Linux 原生实验版

```bash
./scripts/build-native.sh
./scripts/run-native.sh
./scripts/install-desktop.sh
```

连接后端是 Linux ELF 程序，界面使用 PySide6 / Qt，不通过 Wine。后端来自 MIT 开源项目 [RuriMeiko/oplus-connect-linux](https://github.com/RuriMeiko/oplus-connect-linux)，固定到 `4114491019c040ac26dd5c3af23160ae68055a10`，保留在 `native/oplus-connectd` 中并附许可证和来源记录。

需要系统 Rust / Cargo、PySide6、GStreamer 运行库、wl-clipboard 和 KDE 通知服务。USB 连接需要 adb 和手机上的 USB 调试授权。远控声音使用 PyGObject、GStreamer Opus/RTP 插件与 PipeWire 的 PulseAudio 兼容监听源。构建脚本会按需准备项目内的 GStreamer 开发文件与 Python 依赖（cryptography、websockets、Pillow）。Cargo 依赖使用仓库中的锁文件。

键鼠自动穿越需要桌面的 InputCapture Portal 和 `libei.so.1`。USB 投屏的可选服务可运行 `python3 tools/prepare_cast_server.py` 下载，或加 `--from-file 路径` 导入已有的 scrcpy-server-v5.2。脚本验证下载内容，不操作手机。小布 Next 配对二维码需要 `libqrencode.so.4`。云便签检索还需本机解包得到的 `work/asar/background.js` 中的公钥配置。

### 界面与操作

Qt Quick 界面参照 OPPO 互联 Windows 国内版 17.100.15。窗口和菜单保留非官方 Linux 版标识。原生客户端从 [ui/assets](ui/assets/NOTICE.md) 加载字体、图标和引导动画，构建和启动该界面无需解包 Windows 安装程序。

| 入口 | 操作 |
| --- | --- |
| 设备管理 | 可扫码、从离线设备卡片重连，或从“添加新设备”选择 USB 或“附近设备”。附近设备可搜索同一局域网中的手机和平板，连接时在手机上确认。支持多台局域网设备和一台 USB 设备同时在线。可切换当前设备、单独断开或删除离线记录。投屏期间先结束投屏再切换。 |
| USB 连接 | 若同一部手机已无线在线，先断开该设备。接线并授权 USB 调试后，在 USB 页选择设备，点“发起连接”，在手机上确认。即使登录同一账号，USB 仍需手机确认。无线调试设备不会出现在 USB 列表。 |
| 已连接设备 | 设备卡片按上报情况显示电量与充电状态。单击侧栏设备名展开文件管理、手机投屏和屏幕协同。在“内容同步”中可分别开启电脑端功能、请求设备开启对应开关，仍需在手机上确认。 |
| 文件管理 | 按类型、来源应用、目录或回收站浏览。文件页会合并手机变动通知，待选择或操作结束后刷新。支持详情、缩略图、预览、多选、上传、下载、编辑回写、新建目录、重命名、复制、移动、删除和恢复。常用快捷键有 Ctrl+A、Ctrl+L、F5、Ctrl+Shift+N、F2、Ctrl+C/X/V 和 Delete。手机端能力与权限会影响可用操作。 |
| 搜索 | 单击侧栏搜索框，或在文件管理按 Ctrl+F。输入时筛选当前页，按回车向手机检索文件和相册。还可选择本机文件名、手机 AI 或云便签正文与附件。搜索记录默认仅本次运行，可关闭或按账号保留最近十条。 |
| 传输记录 | 拖放本地文件或目录到设备页、文件页即可发送。查看每台设备的进度和确认结果，取消、重试或定位已下载文件。结束记录保存在本机，可手动清除。中断的任务需手动重试。 |
| 手机投屏 | 选择整屏、指定应用、多窗口或电竞模式，配置画质、声音、帧率、解码与快捷键。电竞模式需要手机支持，禁用电脑输入与同步通知。普通局域网投屏可将手机文件拖出主画面，确认下载后从传输记录拖出本地副本。 |
| 屏幕协同 | 选择键鼠共享、扩展或镜像。键鼠可在控制区内操作或申请本次边缘穿越授权，按 F12 退出控制。KDE 下可调整虚拟屏位置、方向和主屏。手机主动发起的投屏或协同均需在电脑端逐次确认。 |
| 小布助手 | 可打开官方网页、管理个人模型与本地会话，连接已启动的本机网关。Next 绑定需要账号资格及手机扫码确认。 |
| 便签、远程控制与账号 | 侧栏打开云便签或远控接收页。在设置的远控页可选择只读共享文件夹，开启远控文字剪贴板或唤起系统解锁界面。三项均默认关闭，解锁仍需 Linux 系统认证。单击左下角头像管理账号。 |
| 设置与托盘 | 设置中可切换外观、调整通知同步、新增文件提醒和剪贴板同步、设置远控偏好，或在帮助与反馈中查看日志。支持托盘的桌面上，单击图标打开小窗，查看最近三项文件、发送文件或启动投屏。右键菜单可打开主窗口、接收目录或退出。 |

手机相关功能按当前设备和授权情况启用。上传前会重新核对目标设备。投屏、键鼠、浏览器工具、云端模型和远控分别有各自的授权入口。

“内容同步”默认开启“电脑屏幕共享时隐藏通知”。通过本程序镜像、扩展电脑屏幕或远控桌面时，客户端会关闭同步的手机通知与回复框，结束后只展示新通知。普通手机投屏和仅远程传文件不触发此开关。其他软件的共享、桌面通知和系统历史记录不在保护范围内。

文件页按设备和分类记住宫格或列表视图。点击列标题或使用排序菜单可切换排序方向。手机返回完整分页信息时，倒序从最后一页开始。图片页每次进入默认按修改时间排列。完整传输服务就绪时，可以选择一个或多个相册，点“保存相册”将图片保存到电脑。合并显示的截图相册会保留两个来源，普通视频和其他文件不会随相册下载。

相册右键菜单中的重命名、复制、移动和删除文件夹会影响整个手机目录，包括视频、文档、隐藏文件和子目录。提交前核对完整路径、可见项目数和修改时间，删除会移至最近删除。合并的截图相册请从“全部文件”分别管理。只想处理照片时，请进入相册选择图片。

用“编辑并回写”打开文件后，默认应用每次保存都会触发同步。新版客户端先核对手机原件的大小和修改时间。发现冲突或无法核对时会暂停，点文件页的“核对版本”即可另存手机副本、停止此项回写或重新核对。确需覆盖时先选择“使用电脑版本”，再次确认。手机接口的修改时间只精确到秒，仍需避免两端同时编辑同一文件。

剪贴板可同步文字，富文本需要双方支持。通用 PNG 图片同步默认关闭，当前手机版本未确认支持接收。桌面锁定、锁屏状态未知或手机明确关闭同步时，会暂停同步。解锁后从下一次复制开始。

### 手机文件连接排查

- Android 17 上请检查手机的“跨端文件管理”开关和互传应用的“本地网络”权限。实测一加互传缺少本地网络权限时，收发和缩略图会超时。客户端不会自动修改手机权限。
- 手机没有返回完整传输信息时，可点“重试”请求初始化。已获授权的文件管理仍可用。新版后端可在重新核对传输权限和文管能力后独立上传。可见项目的缩略图会尝试由手机文管分批返回。普通批量下载仍需完整传输服务就绪。
- 选择一个普通文件或文件夹，点“验证并下载”并确认，客户端只为这项任务通过已授权 ADB 核对服务证书。局域网模式通过无线调试核验，文件内容经局域网传输。USB 模式使用已授权有线连接。验证失败会停止，普通重试不会沿用这次许可。预览、编辑、新增文件提醒及单文件拖出也可单独确认。编辑保存会回写手机原件，请留意监听状态。
- “未能验证手机传输证书”可在传输记录中选择“验证并重试”。若手机服务不可用、设备不匹配或授权失效，请先恢复对应连接。投屏中的授权与文件验证分开。

默认配对数据和界面偏好位于 `work/native-config`，外观和关闭窗口行为保存在其中的 `ui.ini`。IPC 位于用户运行目录下按项目区分的私有目录。接收文件保存至系统下载目录中的 `O+Connect` 子目录。具体实机结果见 [当前进展](reports/当前进展.md)。

### 验证

完成一次原生构建并准备好 Python、Node.js 和 ffmpeg 后，可运行离线回归。脚本使用临时配置、回环模拟设备和 Qt 离屏测试，包含 Rust、Python 和 Node 测试。需要交互授权的 Portal 测试默认跳过。

```bash
./scripts/test-native-offline.sh
```

另可运行 `./scripts/test-clipboard-isolated.sh`，通过独立的 KWin 和 D-Bus 会话测试 Wayland 剪贴板，不会改写日常桌面剪贴板。

构建后可用 `python3 -B scripts/test-share-notices.py` 检查共享前的通知关闭和授权失败后的状态释放。测试使用临时配置，不连接真实桌面。

单独运行原生界面测试或启动检查时可用下列命令。启动检查会运行本地连接后端，请先退出当前客户端。

```bash
python3 -m unittest discover -s tests -p 'test_native*.py' -v
./scripts/run-native.sh --smoke-test --screenshot logs/native-smoke.png
```

本轮测试结果与待验项目见 [移植与验收清单](reports/移植与验收清单.md)。如已解包原版网关且系统支持 Bubblewrap，可另行运行 `./scripts/test-gateway-isolated.sh` 做隔离互操作测试。早期路线记录见 [原生实现](reports/原生实现.md)。

桌面安装脚本将原生入口和 Dolphin 的“通过 OPPO 互联发送到手机”菜单写入当前用户目录；`./scripts/uninstall-desktop.sh` 可移除这些入口。菜单发送需要原生客户端已连接手机。`python3 tools/probe_native.py` 使用合成设备检查 OAF 认证与断开状态，不代表真实手机配对。

## 准备与分析

```bash
python3 tools/inspect_package.py prepare
python3 tools/inspect_package.py analyze
python3 tools/inspect_package.py doctor
node tools/extract_main.cjs
```

需要 Python 3、7-Zip 和 binutils。`prepare` 会覆盖 `work/windows` 和 `work/asar` 的解包内容，请将后续修改保存在其他目录。原安装包不修改。

产物：`work/windows` 是解出的 Windows 文件，`work/asar` 是 Electron 资源，`work/sources` 是包内 source map 中可恢复的应用代码。`reports/inventory.json` 记录版本、安装包哈希和原生程序依赖；`reports/zh-CN-strings.tsv` 是中文功能文案。

## 原版 Wine 实验

在 Linux 桌面终端中运行：

```bash
./scripts/run-wine.sh --probe
./scripts/run-wine.sh
```

这是启动原 Windows 主程序的实验入口，不是 Linux 原生移植版。手机发现、连接、投屏及服务启动尚待验证。脚本使用项目专用 Wine prefix，日志位于 `logs/`，不操作现有默认 Wine prefix。停止该 prefix 的 Wine 进程：

```bash
./scripts/run-wine.sh --stop
```

如遇 `wineserver: bind: Operation not permitted`，需先解决执行环境禁止本地套接字的问题；该结果不能证明软件不兼容 Wine。

## Linux 适配层与桌面探测

`src/bridge-client.cjs` / `rpc-worker.cjs` 使用标准输入输出跨 Linux 与 Wine 转发原生接口和事件；`dsp-client.cjs` 实现原有 DSP 管道协议；`linux-desktop.cjs` 使用 `wl-clipboard` 与 `notify-send` 接入 Linux 剪贴板和通知。这些是适配基础，尚未整合成可用的完整客户端。

本地协议测试：

```bash
npm test
```

实际桌面探测已确认 Windows Node 能通过 Wine 加载原 `index.node`，共 122 个导出接口。连接服务也能启动，但会拒绝普通 `node.exe` 调用者，因此后续诊断使用未修改的原版 Electron 可执行文件以及独立诊断应用；原安装包和主程序均不修改。

构建必要的兼容文件和诊断环境：

```bash
python3 tools/build_compat.py
python3 tools/build_probe_runtime.py
./scripts/probe-backend.sh
```

`build_compat.py` 需要 MinGW x86_64 GCC；生成的 API-set DLL 将 `MiniDumpWriteDump` 转发至 Wine 的 `dbghelp`，不以空实现替代。诊断脚本临时启动连接服务并在结束后停止本次测试进程，结果保存到 `logs/host-backend.json`。助手执行沙箱不能完成该运行验证时，应在 KDE 桌面终端执行。

## 当前实验客户端

```bash
python3 tools/build_compat.py
python3 tools/build_gui_runtime.py
./scripts/run-client.sh
```

`build_compat.py` 也会复制系统提供的 Windows `iconv.dll`，补齐当前 Fedora Wine Mono 的依赖。GUI 构建在独立的 `work/gui-runtime` 中，保留原主程序签名，修复 DSP 初始化成功返回值以及早期日志初始化竞态。

目前已在真实桌面环境确认原界面能保持显示，“手动连接”可打开连接窗口。Windows Toast/Mono 曾造成主线程阻塞，最新构建将这些通知 API 接入 Linux 父进程的 `notify-send` / KDE D-Bus 服务，并通过文件通道通信。当前 18 项适配测试通过。服务已收到目标一加手机的连接请求，但客户端随后发生 Mono 原生崩溃，配对及数据同步尚未完成。

后续主路线已切换为 Linux 原生后端和 Qt 界面。Wine 构建供研究使用。详细状态见 [当前进展](reports/当前进展.md)。

旧版窗口仍卡住时，使用 `./scripts/run-client.sh --restart`。该选项只重启项目专用 Wine prefix。普通启动通过文件锁避免重复启动器退出时误停现有客户端。

桌面入口构建与安装：

```bash
python3 tools/build_desktop_entry.py --compat
./scripts/install-desktop.sh --compat
```

桌面入口生成器只写项目 `dist` 目录；安装脚本需在用户桌面环境执行，将入口写入当前用户的应用目录。

Windows 安装包、完整解包目录和还原的客户端源代码仅用于本地研究，不纳入本仓库。原生界面使用的部分素材单独存放在 `ui/assets/`。

## 许可证

本项目自有代码采用 [MITNC-1.1（MIT + No Capture）](LICENSE)，版权归 `zxabinbina`（2026）所有。许可证原文取自 [the-shop/mitnc 的 1.1 版本](https://github.com/the-shop/mitnc/blob/8dea197056e82416279401cd7223d6ff8ad0f198/LICENSE)。

**官方素材除外。** `ui/assets/` 中的官方图标、插画、字体、操作演示及其转换或打包副本不适用项目许可证，权利归各自权利人所有。本项目不授予这些素材的再分发许可。详见[素材来源及授权范围](ui/assets/NOTICE.md)。

第三方代码保留原许可证；原生后端上游的 MIT 声明和来源分别见 [native/oplus-connectd/LICENSE](native/oplus-connectd/LICENSE) 与 [UPSTREAM.md](native/oplus-connectd/UPSTREAM.md)。
