# Windows 远控传统媒体封装与 SDK 帧补充

更新日期：2026-12-27。样本仍为官方 O+ Connect **17.100.15 / 261211201925 / x64**，SDK **3.0.0.33205**。

已完成一次用户确认画面、键鼠及中文输入正常的官方 Windows／手机会话录制。Linux 实现已按这份实录修正输入编号，恢复手机实际选择的 `01 0a`／H.264 私有头、图像尾部、帧结束、反馈、SDK 二十字节帧及可靠 peer 封装，并完成实录回放和原生字节对照。**官方手机到 Linux 的远控尚未打通：SDK 连接授权、业务绑定、协商与网络生命周期仍未完成，生产接收端保持 `ready=False`。**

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

控制端还将一个字节写到外层 `+5`。校正后的被控端 `01 19` handler 为 `0x18013b600`，它检查视频流有效后，向虚表 `+0x198` 转交正文及其长度。此前误配到的 `0x18013b8a0` 属于 `01 0a`，其中一秒节流不能用于推定 `01 19` 的反馈频率；反馈的自适应策略尚未完整恢复。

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

`slsdk.dll` 的登录路径将云 `oppo_session` 与 `:`、JSON 描述拼接后交给 `IAcceptorRaw::Login`。描述字段为 `protocol="1.0"`、`service_id="1000"`、`clients=-1`、`channels=-1`、`platform="windows"`、`version="2.0.0"`。实录逐字节确认 `ClientBootstrap` 的 JSON 使用按键排序、制表符缩进、冒号两侧空格及结尾换行：`json.dumps(descriptor, sort_keys=True, indent="\t", separators=(",", " : ")) + "\n"`。可传入 Linux 平台字段，该变体尚未在服务器验证。

主服务器注册构造 `0x180159dd0` 使用 `0x060001`、attribute `0x1040`。`ClientRegisterRequest` 恢复 IPv4 地址、服务器端口、本地 UDP 端口、UTF-8 license 的字节长度、NUL 和其后的不透明附加字段；实录中的 300 字节请求可完整复原。注册结果为 `0x060002 → 0x1801591c0`，实录结果码为零；`0x030020` 属于 P2P 命令。其他校正项包括 `0xF01000 → 0x180157f50` 转发提示、`0x030011 → 0x1801577a0` peer 连接请求。注册成功不代表控制者已获桌面授权。

## 6. 手机成功会话与输入编号校正

实录位于私有目录 `work/windows-remote-runtime/20261227/131843-239340/`，共 14,036 个有效缓冲区样本；`remote-buffers.bin` 的 SHA-256 为 `3ead7511cadedc105588072d77617a46a5b64333343b4e7b03987b380b11f94a`。用户确认手机看到了 Windows 画面，点击、拖动、输入均正常。记录含凭据、屏幕和输入内容，仅发布结构及验证统计。

旧静态分发表读取错了 16 字节：真实 32 字节项的 key 位于 `+0`、key 数量位于 `+8`、handler 位于 `+16`、this adjustment 位于 `+24`。旧读取方式把 handler 配到了下一条 key。隔离执行原初始化函数确认输入表 21 条、桌面表 30 条、音频表 7 条，SDK 表 5 条。

| 输入 | 正确类型 | 正文 |
| --- | --- | --- |
| 鼠标 | `03` | 八字节 `<BBBBhh>` |
| 键盘 | `04` | 四字节 `<BBH>` |
| 文本 | `1f` | `u32 code-unit count` 与 UTF-16LE |
| 指针模式 | `f2 4a` | 完整消息 `+16` 的 DWORD |
| 锁定键状态 | `f2 50` | 完整消息 `+16` 的 DWORD |
| Saddc／ORTC 选择 | `01 b4` | DWORD 模式值 |

实录的图像为 `01 0a` 子类型 3，二十字节 codec 头为 `<IHHIBBBBI>`：`+0` revision `0x01010000`，`+4/+6` 宽高，`+8` 32 位帧 ID，`+12` codec 3，`+13` keyframe，`+14` 编码模式，`+15` 不透明颜色标志，`+16` Annex-B 数据长度，`+20` 视频数据。实录宽高为 1920×1080，编码模式为 3，颜色标志为 1。`VpxH264AccessUnit` 与 `DesktopMediaSession` 默认使用此格式；旧 `01 09` 路径仍可显式选择。`01 0f` 的实际结束 marker 为 5。

## 7. SDK peer 封装、排序和控制包

`sl-net-p2p.dll` 的 `MPStream` 构造函数 `0x1800889c0` 与接收函数 `0x180088120` 确认十二字节 peer 头 `<IBBHI>`：总长度、一个不透明字节、命令、填充长度、序号；填充在头后，正文在填充后。可靠 KCP 字节流在完整 peer 包前另加四字节包长；独立的非 KCP 指针包没有这四字节。`SdkPeerPacket` 保留填充；`SdkPeerStream` 处理跨 KCP 分段的完整封装。

| 命令 | 已确认行为 |
| --- | --- |
| 0 | 业务数据；非零序号生成命令 2 确认，序号零立即交付 |
| 1 | 四字节传输计数公告；不视为登录成功或授权结果 |
| 2 | 确认 header `+8` 的业务序号；不视为桌面帧反馈 |
| 3 | 保活请求；原接收函数只将 command 改成 4，保留其余字节 |
| 4 | 保活回复；不进入 SDK 业务解析 |

实录保活正文分别有 8 和 16 字节。`SdkPeerReceiver` 实现接收排序、重复包确认和有界的乱序缓存；连接建立时的接收计数必须由外部网络 owner 提供。离线回放根据第一条可用业务序号设置初值，因为录制没有包含全部先前登录业务；这不是生产自动绑定或鉴权策略。超过缓存限额或发送失败时，`DesktopSdkSession` 关闭采集并释放持有的输入。

SDK 二十字节头首字段由原生流对象 `+0x1e8` 复制，构造初始化为零，实录也始终为零。其业务语义尚未完整恢复，不能把它作为桌面通道 ID 或认证依据。`DesktopSdkSession.stream_id` 仅记录外部已绑定的流，发送头首字段保持默认零，不根据收到的首字段改变绑定。

可靠回放覆盖六条流、1112 个排序后的 peer 业务包及其确认、666 个保活回复、323 帧视频封装和 58 个可靠输入包；另外 1330 个独立指针包逐字节匹配桌面分发钩子。重建流中的前三帧 ID 为 0、1、2，均由 GStreamer libav 解码成功。重传、TCP／UDP 迁移、peer 身份校验和插件绑定的网络 owner 仍需恢复。

## 8. 本轮验证

```bash
python3 -m unittest discover -s tests -p 'test_remote*.py' -v
python3 -m unittest discover -s tests -p 'test_windows_remote_trace.py' -v
python3 tools/verify_remote_media_profile.py
python3 tools/probe_remote_media_stream.py
python3 tools/probe_windows_remote_agent.py
python3 tools/probe_windows_remote_replay.py work/windows-remote-runtime/20261227/131843-239340/remote-buffers.bin
python3 src/remote_worker.py --check
```

原生指令对照通过 **21 组**，覆盖传统 H.264 头、两类图像封装、帧结束 marker、SDK 头与业务正文、四张完整分发表和五种 peer 构造。工具按四个构造／分发表 DLL 的 SHA-256 拒绝其他版本，并限制模拟执行的指令范围。

项目 Python 全量回归 **147 项通过**。记录器使用 Frida 17.32.3 在合成 ELF 中取得十二个有效样本及一个仅保留字段名／长度的 SDK 描述事件，忽略十五次非法调用；新增 Windows 入口已在这次实录取得登录、SDK 分发、桌面视频和输入样本。

媒体探针使用 `videotestsrc → x264enc` 产生三个不同画面的 H.264 帧，通过内存中的 Oray／ChaCha／KCP 字节流模拟丢包和乱序，再由 GStreamer libav 解码；**3 帧全部解码，3 个帧反馈全部返回，peer 确认和一次保活回复均完成**。首阶段发送 25 个模拟传输包、丢弃 5 个后仍完成交付。此探针没有使用物理网络、Portal 或官方手机。

旧 `20261225/remote-buffers.bin` 仅有三个 `queryLockStatusResult` JSON，共 765 字节；最新协议校正使用 12 月 27 日的成功录制。`remote_worker.py --check` 仍报告 `receiver_ready=false`，验证过程没有申请 Linux Portal 或向实际桌面注入输入。

给 Windows 的中文 Python、PowerShell 和说明继续按 **ANSI／GBK（CP936）** 打包；Linux 项目源码与 Markdown 使用 UTF-8。

## 9. 后续门槛

1. 恢复并验证 SDK 服务器登录、peer/session 授权与桌面插件 channel 绑定，才能把媒体循环接入云接收 worker。
2. 继续恢复 codec／显示协商及反馈调参；本机手机选择的封装、结束 marker 和反馈格式已有成功实录验证，其他 codec 和 ORTC 信令继续独立恢复。
3. 在用户主动完成 Portal 授权后，验证实际桌面采集、逻辑坐标、键鼠操作与撤销后的释放，再做官方手机端到端连接。
