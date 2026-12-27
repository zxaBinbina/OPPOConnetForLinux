# Windows 远控传统媒体封装与 SDK 帧补充

更新日期：2026-12-27。样本仍为官方 O+ Connect **17.100.15 / 261211201925 / x64**，SDK **3.0.0.33205**。

本轮继续静态逆向，恢复了传统 `01 09` H.264 私有头、压缩图像的四字节尾部、帧结束和反馈格式，以及 SDK 的二十字节帧头和客户端服务描述。新增 Linux 媒体会话循环，完成真实编码、协议传输模拟、解码及反馈验证。**官方手机到 Linux 的远控尚未打通：SDK 登录授权、被控业务通道绑定和协商仍未完成，生产接收端保持 `ready=False`。**

前序资料：[控制面](Windows远程控制接收端逆向.md)、[媒体/输入/握手](Windows远控媒体输入与握手协议.md)、[成功会话抓包](Windows远控成功会话抓包分析.md)。本轮机器证据见 [windows-remote-media-protocol-evidence.json](windows-remote-media-protocol-evidence.json)。

## 1. 证据与方法

使用 Craft Anything 0.7.0 定位字符串、引用和类，使用 Ghidra 12.2 与 Capstone 复核函数及字段。原生地址均为首选基址 `0x180000000` 下的 VA。C++ 多继承的虚表和部分 `.pdata` 展开片段需要分别核对；控制端解码函数来自 **`sl-control-desktop.dll`**，不能拿相同地址的 `sl-client-desktop.dll` 函数替代。

对纯构造逻辑使用 Unicorn 2.1.4 隔离模拟。模拟器只允许指定指令范围，内存分配、缓冲区访问和复制使用本地回调；没有启动官方 Windows 进程、调用 Windows 桌面 API 或打开 Portal。四字节尾部与三个不透明头字节在测试分配器中初始化为零，**不表示已确认官方所有分配器的初始化规则**。

| 文件 | SHA-256 | 本轮关键入口 |
| --- | --- | --- |
| `sl-client-desktop.dll` | `9721425624bf8e1fb6c5a13a7ae331f0de6719adc1a24c1ef23999fcb4bcbd88` | `0x18013c7b0` 压缩图像，`0x18013ce80` 帧结束 |
| `sl-codec.dll` | `94237590e1134d75943b454c3249667b60e42390b4ede1455dc950c5371801d5` | `0x1803dd1d0` OpenH264Encoder，字段写入 `0x1803dd5ad–0x1803dd608` |
| `sl-control-desktop.dll` | `a9e03b6de6c9bc0988b041376b19f8287344469825d1b76108214d57160e4982` | `0x180181420` 解码，`0x180186000` 反馈 |
| `sl-net-p2p.dll` | `127719afccfa30dd55075dd5af0ead38f3a5b101f998cc5fc9cbe80608ce42e2` | `0x180151230` SDK 头构造，`0x18015b6c0` 追加正文 |
| `slsdk.dll` | `3410e89f7d19f63a05ec7d34af8064e5bd6b2ab74110c6386d83778b125378ed` | `0x18032b010` 登录，`0x18045d190` 服务描述 |

反编译产物保留在 `work/remote-static-research/`，不加入代码提交。仓库内仅包含自有协议实现、验证工具和证据摘要。

## 2. 压缩图像消息的四字节尾部

`DesktopMonitorServer` 的 `0x18013c7b0` 从 codec 缓冲区复制 `N` 字节，分配 `N + 28` 字节。图像正文包含八字节矩形，压缩数据从完整消息 `+24` 开始；内层长度没有计算最后四字节。

| 完整消息偏移 | 内容 |
| --- | --- |
| `+0` | `u32 LE = N + 20`，外层总长减八 |
| `+4` | 组 `01`，后跟三个不透明字节 |
| `+8` | `u32 LE = N + 8`，矩形及 codec 数据长度 |
| `+12` | codec 类型，后跟三个不透明字节 |
| `+16/+18/+20/+22` | `u16 LE` 的 left/top/right/bottom |
| `+24` | `N` 字节 codec 数据 |
| `+24+N` | 四字节不透明尾部，未在此构造函数中写入 |

原实现要求两层长度相差严格等于八，因而会拒绝上述真实构造结果。现在 `DesktopMessage.trailer` 保留尾部；仅对 `01 02/08/09/0a/0b` 的图像消息接受四字节差值，其他消息继续执行严格长度检查。标准无尾部图像也可读取。`DesktopStream` 按外层长度消费整个消息，避免把尾部当作下一条输入消息的头。

## 3. 传统 `01 09` H.264 私有头

下面二十字节位于 **codec 数据内部**，完整消息起点为 `+24`。这属于 OpenH264Encoder 的传统 H.264 路径，不等同于 `01 0a` 的 VPX/统一编码容器。

| codec 偏移 | 类型 | 内容 |
| --- | --- | --- |
| `+0` | u32 LE | `0x7fff` 标记 |
| `+4/+8` | u32 LE | 宽度、高度 |
| `+12` | u32 LE | 原编码器显示参数，保持不透明 |
| `+16` | u16 LE | 帧 ID，来自递增计数的低十六位 |
| `+18` | u8 | 关键帧标记，原版比较编码帧类型是否为 1 |
| `+19` | u8 | 不透明编码器字节，此字段写入片段未赋值 |
| `+20` | 字节数组 | Annex-B H.264 数据 |

原控制端从图像 `+24` 创建长度为内层长度减八的 codec 视图；H.264 分支从该视图 `+20` 查找 SPS，读取 `+16` 帧 ID 和 `+19` 字节。独立模拟已逐字节核对头部字段写入及帧计数递增。

`remote_media_protocol.H264AccessUnit` 提供有界编解码；`ImageFrame` 封装矩形和尾部。Linux 发送使用已恢复的传统 H.264 结构，显示参数与编码器字节默认零并可显式传入；这两个参数及初始流选择仍需真实手机协商验证。

## 4. 帧结束与反馈

`0x18013ce80` 拷贝 `0x180369d00` 的十六字节模板：`01 0f`，外层长度八、内层长度零。传入的一字节 marker 写到完整头 `+14`，因此它是头标志，不是正文。`frame_end(marker)` 保留这个位置，媒体循环当前使用零 marker。

控制端 `0x180186000` 构造总长四十字节的 `01 19` 反馈，正文二十四字节：

| 正文偏移 | 类型 | 解释与边界 |
| --- | --- | --- |
| `+0` | u32 LE | 控制端计数字段，保留 |
| `+4` | u32 LE | 控制端参数字段，保留 |
| `+8` | u32 LE | 解码调用前后 tick 差值 |
| `+12` | u32 LE | 构造常量 `0x180003`，独立语义未恢复 |
| `+16` | u32 LE | 本次 codec 帧 ID |
| `+20` | u32 LE | 构造器置零，解析仍保留 |

控制端还将一个字节写到外层 `+5`。被控端注册 `01 19` 的 handler 为 `0x18013b8a0`，它按秒节流向当前视频流转交正文；反馈的自适应策略尚未完整恢复。

`DesktopMediaSession` 在明确的 SDK 授权之后启动现有 `NativeDesktopCapture`，发送 IMAGE_INFO、H.264 图像和帧结束，处理键鼠与帧反馈。它用有界的待反馈窗口保护发送端资源；未知/重复帧 ID 不释放窗口，反馈超时、采集格式错误或发送失败均关闭采集并释放输入。**此窗口与超时是 Linux 实现策略，不宣称复制了官方调参算法。** 生产 `ReceiverSession` 尚未接入该循环，仍等待 SDK adapter。

## 5. SDK 二十字节帧头与服务描述

`sl-net-p2p.dll` 的 `0x180151230` 构造 SDK 帧，`0x18015b6c0` 追加数据并更新总长。本轮验证其小端分支：

| 偏移 | 大小 | 内容 |
| --- | --- | --- |
| `+0` | 4 | 保留字段，构造为零 |
| `+4` | 2 | 调用方 attribute |
| `+6` | 2 | 保留字段，构造为零 |
| `+8` | 4 | 含二十字节头的总长度 |
| `+12` | 4 | 低二十四位消息 ID，高八位为两个四位标志 |
| `+16` | 4 | 保留字段，构造为零 |
| `+20` | 可变 | 正文 |

`SdkMessage`、`SdkStream` 保留全部不透明字段并处理分段/粘包。这个头**没有 magic、控制者 ID 或授权证明**，不能代替 SDK 会话绑定，也不能和 Oray UDP 或桌面的八字节头混用。记录分析器新增 SDK 类型和媒体格式统计；自动识别使用零前缀与长度限制，仅作为候选识别，也支持显式 `framing=sdk20`。

`slsdk.dll` 的登录路径将云 `oppo_session` 与 `:`、JSON 描述拼接后交给 `IAcceptorRaw::Login`。恢复的描述字段为 `protocol="1.0"`、`service_id="1000"`、`clients=-1`、`channels=-1`、`platform="windows"`、`version="2.0.0"`。`ClientBootstrap` 保留不透明 session 并构造这些字段，JSON 使用标准紧凑序列化；尚未拿真实登录包验证序列化字节和服务端响应。可传入 Linux 平台字段，但未宣告该变体经过服务器验证。

同时定位到主服务器注册构造 `0x180159dd0` 使用 `0x060001`，接收表包含 `0x060002` 和 `0x030020`。登录阶段、peer 授权和桌面业务 channel 的完整生命周期仍需继续恢复。

## 6. 本轮验证

```bash
python3 -m unittest discover -s tests -p 'test_remote*.py' -v
python3 -m unittest discover -s tests -p 'test_windows_remote_trace.py' -v
python3 tools/verify_remote_media_profile.py
python3 tools/probe_remote_media_stream.py
python3 tools/probe_windows_remote_agent.py
python3 src/remote_worker.py --check
```

原生指令对照通过 **9 组**：两个 H.264 头、两个图像封装、三个帧结束 marker、两个 SDK 帧头。工具按三个 DLL 的 SHA-256 拒绝其他版本，并限制模拟执行的指令范围。

项目 Python 全量回归 **115 项通过**。新版记录器使用真实 Frida 17.32.3 在合成 ELF 中取得十二个有效样本及一个仅保留字段名/长度的 SDK 描述事件，非法指针/长度和媒体预算回归通过；尚待实际 Windows 入口复测。

媒体探针使用 `videotestsrc → x264enc` 产生三个不同画面的真实 H.264 帧，通过内存中的 Oray/ChaCha/KCP 通道模拟丢包和乱序，再由 GStreamer libav 解码；**3 帧全部解码，3 个反馈全部返回**。本次发送 23 个模拟传输包，丢弃 5 个后仍完成交付。此探针不是物理网络、Portal 或官方手机测试。

旧 `20261225/remote-buffers.bin` 重新分析仍为 765 字节、三个 `queryLockStatusResult` JSON，没有 SDK 登录、视频或输入样本。ADB 当前没有连接设备。没有重启桌面客户端或连接后端，也没有申请真实桌面输入授权。

用户已确认本机 Windows 虚拟机可用并在线协助。已更新三分钟记录包，增加 `IAcceptorRaw::Login` 的脱敏服务描述事件和 `CMainSvrClient` 二十字节接收分发记录；给 Windows 的中文 Python、PowerShell 和说明按 **ANSI / GBK** 打包。记录包可经本机虚拟机网段下载，完成后自动将结果 ZIP 回传到 `work/windows-remote-runtime/20261227/`，真实会话结果待补充。

## 7. 后续门槛

1. 恢复并验证 SDK 服务器登录、peer/session 授权与桌面插件 channel 绑定，才能把媒体循环接入云接收 worker。
2. 用包含真实桌面收发的官方成功会话核对 codec 协商、显示参数、帧结束 marker 与反馈策略；其他 codec 和 ORTC 信令继续独立恢复。
3. 在用户主动完成 Portal 授权后，验证实际桌面采集、逻辑坐标、键鼠操作与撤销后的释放，再做官方手机端到端连接。
