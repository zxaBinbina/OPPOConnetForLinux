# 官方 OPPO 互联 Windows：远程控制电脑接收端逆向记录

分析日期：2026-12-20。样本：O+ Connect **17.100.15 / 261211201925 / domestic / x64**。

本次目标是解释官方 Windows 电脑作为**被控端、接收端**的工作方式，为本项目之后实现“官方手机客户端 → 非官方 Linux 电脑接收端”提供依据。本轮仅做静态逆向和文档整理。

**核心发现：官方接收端由 OPPO 的设备注册、WebSocket 信令和贝锐向日葵的被控端 SDK 共同组成。** 已恢复控制面的请求、参数、命令和状态回调；媒体、输入及完整传输握手仍在闭源 SDK 内，尚未恢复到可实现兼容接收端的程度。

后续本地静态分析已恢复部分媒体、输入和传输字段，详见 [媒体、输入与握手协议](Windows远控媒体输入与握手协议.md)。该补充包含流选择与回退证据、Windows VK → Linux 映射、本机 KDE 适配及 Windows 虚拟机验证计划；本文保留控制面阶段的研究范围。

配套产物：

- [机器可读接口与证据索引](windows-remote-receiver-evidence.json)：29 个接口记录、30 组代码摘录、原生地址、样本哈希及分析工具限制。
- [恢复的 P2P Protobuf 定义](protocols/oray-p2p-cmd.proto)：仅协议定义，没有客户端或服务端实现。

同账号、同局域网自动连接的补充研究见 [Windows 同账号局域网无感连接逆向](Windows同账号局域网无感连接逆向.md)。该功能定位于 `devicespace.exe` 的 senseless / LanSdp / SCP 链路，与本报告的云远控接收链路共享账号和本机身份；目前没有证据要求先完成普通设备的无感连接才能接受远控。

## 1. 证据范围与可信度

本文的“确认”表示在该版本的原始文件中找到直接证据，或用两种静态方法交叉核对；不表示真实远控已经联调成功。

| 层次 | 本轮结果 | 边界 |
| --- | --- | --- |
| OPPO 云端控制面 | 恢复 6 个 REST 接口、WebSocket 入口、注册参数及加密封装 | 云端实际响应、账号和区域限制未实测 |
| Windows 本机接口 | 恢复 22 个命名管道调用，含接收端服务和用户态助手 | 参数来自调用现场，未穷举服务端校验规则 |
| 原生远控接收端 | 确认向日葵 SDK、被控桌面 Agent、SDK Client 路径及关键函数地址 | SDK ABI 类型、回调结构和传输协议尚不完整 |
| 网络数据面 | 恢复 P2P 协商 Protobuf，定位打洞、转发和 SSL 相关线索 | 不能确定某次手机会话选用的通道及封包方式 |
| 画面与输入 | 定位桌面插件及 Windows 输入、采集 API 依赖 | 未恢复实际视频帧和输入事件的线上格式 |

Windows 文件中的 `app.asar`、桥接模块、远控服务、SDK、Agent、用户态助手和桌面/网络插件共 **9 个文件**，已重新从安装包以流方式读取并核对 SHA-256，均与工作目录中的样本一致。`background.js` 与原 ASAR 内容一致，恢复的主进程模块也逐一匹配原 bundle；关键渲染代码与 ASAR 内 source map 的 `sourcesContent` 一致。

| 样本 | SHA-256 |
| --- | --- |
| 原安装包 | `eeb7351f09fcc8f1199f36285da5352e17e632ec624194499111f45f1dc4c82e` |
| `resources/app.asar` | `d1d68d1068956aae81e4a973cf91577ef93a8deb8d9c71089d54f6308d27e18e` |
| `daemon/oplus_remote_service.exe` | `5690cf9c419db9e552113cd15f5be6cd1840c71889dcf11cbc09f986e3945fcf` |
| `daemon/slsdk.dll` | `3410e89f7d19f63a05ec7d34af8064e5bd6b2ab74110c6386d83778b125378ed` |

本轮使用 Craft Anything **0.7.0** 的导出符号、字符串交叉引用和内置反编译能力，并用 PE 解析、Capstone 和原始 JavaScript 复核。机器上未安装 Ghidra，Craft 的伪代码来自内置后备引擎，存在寄存器变量、近似条件和未结构化跳转；本文不把该伪代码当作已恢复的 C/Rust 源码。证据索引保留了各次分析的限制。

## 2. 官方接收端的组成

### 2.1 主要模块

| 模块 | 接收端职责 | 证据 |
| --- | --- | --- |
| Electron `background.js` | 注册电脑身份、处理账号/远控开关、保持云信令、把手机请求转成原生服务调用 | E03–E14 |
| `resources/neon-bridge/index.node` | 提供 `subscribeRc`、`subscribeRcUi` 等事件桥接，以及本地文件查询能力 | 原版调用、原生导出及既有导出清单 |
| `daemon/oplus_remote_service.exe` | Windows 远控服务，接收本机请求，管理桌面/文件会话和 SDK 生命周期 | 原生路由处理函数、SDK 符号引用 |
| `daemon/oplus_remote_ui.exe` | 用户态辅助进程；隐私屏等功能有独立管道 | E01、E03、E21 |
| `daemon/slsdk.dll` | **贝锐向日葵 SDK 3.0.0.33205**，提供被控端 Client 会话和数据能力 | PE 版本资源、导出、原服务 SDK 调用线索 |
| `daemon/SLDesktopAgent.exe` | SDK 被控端桌面 Agent | 版本资源明确写有“SDK被控端桌面Agent程序” |
| `daemon/plugins/sl-client-desktop.dll` 等 | 桌面业务及 Windows 平台依赖 | 导入 `SendInput`、`BitBlt`、`OpenInputDesktop` 等 |
| `daemon/plugins/sl-net-p2p.dll` | SDK 网络通道、打洞与转发相关实现 | P2P/SSL 字符串、交叉引用和 Protobuf 描述符 |

`slsdk.dll` 的 `CompanyName` 为“上海贝锐信息科技股份有限公司”，`FileDescription` 为“向日葵SDK”。这属于原始 PE 元数据的直接证据，而非根据 `SL` 前缀猜测厂商。

### 2.2 控制面与数据面

```mermaid
flowchart TD
    Phone["官方手机远控客户端"] --> Cloud["OPPO 云端注册与 WebSocket 信令"]
    Cloud --> Electron["电脑 Electron：解密、分发、会话状态"]
    Electron --> Pipe["本机管道 dsprcipc"]
    Pipe --> Service["oplus_remote_service.exe"]
    Service --> SDK["向日葵 SDK：被控端 Client 会话"]
    SDK --> Agent["SLDesktopAgent / 桌面插件"]
    Agent --> Desktop["Windows 桌面采集与输入"]
    SDK --- Net["SDK 网络插件：P2P / 转发线索"]
    Net -. "完整线上协议待恢复" .-> Phone
```

云 WebSocket 已定位到**连接、停止、查询和反馈**等消息处理代码。画面和输入通道需要继续分析 SDK，不能从 WebSocket 的业务命令直接推导视频流或键鼠事件格式。

Windows 服务名是 `OplusRemoteService`。生产代码在服务缺失时通过 `OplusConnectUtils.exe /repairRcService` 修复服务，并单独启动 `oplus_remote_ui.exe`；取消 UAC 会形成服务不可用状态。这解释了官方接收端为什么同时需要后台服务和用户桌面中的辅助进程。证据：E03。

## 3. 电脑如何准备接受手机连接

从主进程注册模块和远控初始化模块恢复出的流程如下。具体异步调用会随登录、网络恢复、开关变化而重试或重新注册。

1. 启动/检查远控服务，建立原生事件订阅，调用本机 `/init`，传入 `user_path`。
2. 获得 OPPO 区域服务地址，并获得电脑的 `deviceClientId` 和可显示的 `deviceIdCode`。
3. 注册电脑，提交设备身份、账号、密码派生值、版本和远控开关。
4. 获得 SDK 的 `loginAddr`、`session`、`regionName`，转为 `login_addr`、`oppo_session`、`region_name` 交给本机 `/accept_oppo_addr_session`。
5. 以注册返回的 `remoteDeviceId` 建立云 WebSocket，等待手机请求。
6. 收到手机命令后，电脑解密消息并调用 `/rc_and_rf_event`；随后根据 SDK 的登录和业务状态回调向手机反馈。

证据：E04–E14。第 4 步已确认 OPPO 云响应进入原生服务的字段转换；`oppo_session` 在 SDK 登录内部的完整转换和授权含义仍需继续核对。

### 3.1 几种 ID 必须分别处理

| 字段 | 来源及用途 |
| --- | --- |
| `oafDeviceId` | DSP `/get_local_device` 的 `local_device_id`，用于跨设备身份信息 |
| `modelId` | 由 DSP `local_module_id` 映射到注册参数；原代码字段确实叫 `modelId` |
| `deviceClientId` | 云端 `generator-client-id` 返回的电脑身份，Windows 代码还写入注册表和本地存储 |
| `deviceIdCode` | 云端 `generator-code` 返回，供远控识别码显示；启动会话时成为本机参数 `device_id` |
| `remoteDeviceId` | 设备注册返回的云身份，用于 WebSocket、响应和设备命名 |
| 手机 `currentDevice.deviceId` | 手机请求中的设备标识，用于当前控制者和并发请求检查 |

本机接口中同名 `device_id` 的取值也有调用差异：启动/停止通常传电脑 `deviceIdCode`；删除历史记录的渲染代码传 `deviceClientId`。后续实现应按具体接口恢复，避免统一替换所有 ID。

### 3.2 允许远控及密码

电脑远控开关最终进入注册字段 `remoteControlSwitch: "y" / "n"`，密码连接开关为 `allowPasswordConnect: "y" / "n"`。因此，允许远控同时涉及云注册状态和本地服务状态。

注册密码派生式已确认：

```text
deviceIdPassword = SHA256(SHA256(password + deviceIdCode) + deviceIdSalt)
```

这里的 SHA-256 helper 输出十六进制字符串。云注册发送派生值；同账号路径还带有 `connectAccessToken`、`connectBrand` 等账号信息。连接授权如何在云端与 SDK 内再次校验，尚未恢复完整。文档不记录实际账号 token、密码或安装包中的密钥常量。证据：E06、E07、E09。

## 4. OPPO 云端接口与封装

生产构建初始地址是 `https://remotedesktop-api-gl.allawntech.com`。`region-info` 响应决定后续区域域名：代码使用 `accountRegisterDomain/accountServerRegion` 或 `serverDomain/serverRegion`，再构造 HTTPS 和 WSS 地址。不能把初始域名固定当作所有后续请求的域名。

| 方法 | 路径 | 作用及关键逻辑参数 |
| --- | --- | --- |
| POST | `/remote-desktop/pc/common/v1/region-info` | `accountRegisterLocation`；选择区域域名 |
| POST | `/remote-desktop/pc/device/v1/generator-client-id` | 获取 `deviceClientId` |
| POST | `/remote-desktop/pc/device/v1/generator-code` | `deviceIdCode`、`deviceClientId`；获取远控识别码 |
| POST | `/remote-desktop/pc/device/v1/register` | 注册被控电脑及远控/密码连接开关 |
| POST | `/remote-desktop/pc/device/v1/xrk-server-addr` | 获取 SDK 登录地址与 session |
| POST | `/remote-desktop/pc/device/v1/update-device-name` | 更新电脑名称和云身份关联 |
| WebSocket | `/ws-remote-desktop` | 手机请求进入电脑的云信令入口 |

注册逻辑参数包含：`remoteDeviceId`、`deviceIdSalt`、`deviceIdCode`、`deviceClientId`、`extraInfoData`、`deviceIdPassword`、`userId`、`deviceType`、`deviceName`、`region`、`remoteControlSwitch`、`allowPasswordConnect`、`version`。`extraInfoData` 包含 `oafDeviceId`、`modelId`、`capabilities`。

上表是**加密前的业务参数**。实际 REST 请求 body 使用 `key`、`iv`、`encryptContent`；请求头包含 `appKey`、`sign`、`timestamp`、`nonce`、`os`、`appVersion` 及账号/客户端附加字段。

已确认的密码学封装：

- 业务 JSON 用 AES-CBC / PKCS#7 加密。
- helper 用 `WordArray.random(16).toString()` 生成 32 个十六进制字符，再**按 UTF-8 字符串**作为 AES key；IV 同样按字符串解析，不能直接按 hex 字节解码替换。
- 远控封装中的 key 用 RSA-OAEP 包装。
- `sign` 使用 HMAC-SHA256；输入按对象插入顺序拼接各值，以 `&` 分隔。该 helper 还把 `secret` 字段值加入签名输入，不能自行改成按字段名排序的常规签名格式。
- REST helper 删除内部 `realkey` 后发送，并用留存的 key 解密成功响应。

证据：E05–E08。尚未通过云端请求验证签名、RSA 参数兼容性和响应解密；目前是可以进一步验证的静态算法记录。

## 5. 手机请求如何进入电脑

### 5.1 WebSocket 连接参数和消息

查询参数已定位：

```text
id, type, sign, appKey, timestamp, nonce, os, appVersion,
wsAc, wsKey, connectAccessToken, connectBrand, clientId
```

电脑 `type` 为 `pc`，`id` 对应注册后的 `remoteDeviceId`。代码计算 `wsAc = SHA256(cloudpassword + nonce)`，并生成会话 AES key 和 RSA 包装的 `wsKey`。

接收路径读取外层 `messageId`、`type`、`iv`、`encryptContent`，解密为业务对象；若内层 `body` 是字符串，则再解析 JSON。`FORWARD_DATA` 进入命令分发，`NOTIFY_DATA` 进入通知处理。

响应业务对象包括 `messageId`、`remoteDeviceId`、`clientCode`、`clientMsg`、`body`。普通响应经同一加密 helper 发出；该 helper 返回 `realkey/key/iv/encryptContent`，**WebSocket 调用现场未见 REST 路径中的 `realkey` 删除步骤**。实际发出的字段应在后续抓帧中核对，不应提前简化封装。证据：E09、E10。

### 5.2 命令与接收会话

| 手机内层 `command` 字符串 | 转为本机 `event_num` | 接收端动作 |
| --- | --- | --- |
| `9001` | 1 | 开始桌面远控 |
| `9002` | 2 | 开始远程文件业务 |
| `9003` | 3 | 停止桌面远控 |
| `9004` | 4 | 停止远程文件业务 |
| `9005` / `1001` | 5 | 开始桌面与文件组合会话 |
| `9006` / `1002` | 6 | 停止组合会话 |
| `1004` / `1006` | 6 | 取消待完成的组合连接 |
| `1005` | 4 | 取消待完成的文件连接 |
| `1020` | 独立接口 | `/restart_session_opt` 重启会话 |

`1003` 用于手机电量/名称信息。`4001`–`4004` 用于电脑目录列表、文件搜索、缩略图和预览，见第 8 节。证据：E11、E15。

**接收端必须考虑组合会话。** 如果手机通过 `1001` 发起连接，电脑收到的是 `event_num=5`；只恢复桌面 `event_num=1` 路径无法覆盖这个入口。当前没有抓取目标手机的实际命令，不能断定它一定使用哪种入口。

### 5.3 原版状态管理的约束

原版在下发 SDK 请求前检查设备码、当前控制者、重复 `messageId`、未完成的开始/停止请求及原服务 PID。它还通过 `/get_remote_control_active_state` 查询 daemon，修正 Electron 残留状态。

启动默认超时为 17 秒，本机请求允许多 1 秒。**SDK 登录成功回调和桌面业务成功回调是两个阶段**；代码在登录成功后保留请求上下文，继续等业务完成。后续接收端不能只凭 HTTP 成功或 SDK 登录成功就向手机宣告已经可控。

原始回调字符串保留了拼写，例如 `Sucessful` 和 `Unkown`。证据：E12–E14。

## 6. Windows 本机接收端接口

### 6.1 传输和编码

原版使用 Node `http.request({ socketPath, method, path })`，服务监听 Windows 命名管道：

| 管道 | 功能 |
| --- | --- |
| `\\.\pipe\dsprcipc` | 远控接收端服务 |
| `\\.\pipe\dsprcuiipc` | 用户态远控助手 |
| `\\.\pipe\dspipc` | 通用设备服务，提供注册前置身份 |
| `\\.\pipe\exipc` | 独立的屏幕协同功能 |

本机 HTTP 的 2xx 仅表示请求传输成功，返回 JSON 内的 `status/data/msg` 还需要按业务解释。`scope=5` 常用于远控，接收路径设置等调用使用 `scope=1`。

以下编码来自原版调用现场：

| 标记 | 构造方式 |
| --- | --- |
| U | `btoa(encodeURIComponent(JSON.stringify(obj)))` |
| B | `btoa(JSON.stringify(obj))`，用于已构造成 ASCII 的参数 |
| F | `Buffer.from(JSON.stringify(obj), 'utf8').toString('base64')` |
| 空 | 没有业务参数或 `params=` |

这三种编码不能统一替换。尤其是中文路径、设备名和嵌套 `data_string`。下面列出主要接口；机器索引包含完整的 22 个本机调用记录。证据：E01、E02。

### 6.2 核心接受会话接口

| GET 路径 | scope / 编码 | 参数及含义 |
| --- | --- | --- |
| `/ping` | 无 / 空 | 服务存活探测 |
| `/init` | 5 / B | `{user_path}` |
| `/accept_oppo_addr_session` | 5 / U | `{login_addr, oppo_session, region_name}` |
| `/rc_and_rf_event` | 5 / U | 开始/停止会话，字段见下方 |
| `/restart_session_opt` | 5 / U | `{device_id, message_id, should_lock_screen}` |
| `/get_remote_control_active_state` | 5 / 空 | 调用方读取 `data.is_active`，`data` 可能是 JSON 字符串 |
| `/data_trans_session` | 5 / F 或原版 B 路径 | `{data_string: "嵌套 JSON 字符串"}`，发送会话内业务消息 |
| `/clear_state`、`/silent_clear_state` | 5 / U | `{device_id, message_id}`，清理会话状态 |

组合开始请求的**逻辑参数示意**：

```json
{
  "event_num": 5,
  "device_id": "<电脑 deviceIdCode>",
  "device_name": "<encodeURIComponent(手机设备名)>",
  "heytap_account": "",
  "mode_id": "",
  "connect_method": "deviceIDPassword",
  "message_id": "<手机请求的 messageId>"
}
```

`device_name` 在 JSON 序列化之前就被 URI 编码，随后整个 JSON 再进行 U 编码。`connect_method` 优先来自手机请求，缺省为 `deviceIDPassword`。停止路径通常只需 `event_num/device_id/message_id`；电脑 UI 主动断开还存在省略设备字段、使用空 `message_id` 的调用。完整字段必填规则尚未穷举。

### 6.3 `/rc_and_rf_event` 的原生证据

在 `oplus_remote_service.exe` 中，已将 JavaScript 请求连接到实际路由处理函数：

| 项目 | 地址（该样本首选 VA） |
| --- | --- |
| `/rc_and_rf_event` 的 16 字节常量 | `0x1403b7100` |
| 路由比较指令 | `0x1402616f6` |
| 匹配分支 | `0x140261707 → 0x140261a60` |
| 路由闭包 vtable | `0x14047fcb8`，文件偏移 `0x47e4b8` |
| vtable 的处理函数指针 | 第 24 字节处指向 `0x14024417c` |
| 处理函数范围 | `0x14024417c` 至 `0x14024837e` |

该处理函数引用 `event_num`、`device_id`、`device_name`、`heytap_account`、`mode_id`、`connect_method`、`message_id`，与主进程请求一致。字段地址及引用指令保存在 `binary_route_proof.parameter_field_references` 中。

这已经超过单纯的字符串命中：路由比较、成功分支、vtable 及处理函数指针均经过原始字节和反汇编核对。其内部 Rust 类型、所有错误分支和线程调度仍未完全还原。

### 6.4 事件订阅与完成判断

`index.node` 的 `subscribeRc(eventName, callback)` 订阅原服务事件，回调传入 JSON 字符串。原版会忽略订阅就绪标记 `[remote_control] message`。

| 订阅名 | 回调 `event` | 部分成功/失败字符串 |
| --- | --- | --- |
| `remote_control_callback` | `OnRCLogInStateChange`、`OnRCStateChange` | `RC_LogIn_Sucessful`、`RC_Start_Sucessful`、`RC_Stop_Sucessful` |
| `remote_file_callback` | `OnRFLogInStateChange`、`OnRFStateChange` | `RF_LogIn_Sucessful`、`RF_Start_Sucessful`、`RF_Stop_Sucessful` |
| `remote_control_and_remote_file_callback` | `OnRCAndRFLogInStateChange`、`OnRCAndRFStateChange` | `RCAndRF_LogIn_Sucessful`、`RCAndRF_Start_Sucessful`、`RCAndRF_Stop_Sucessful` |
| `file_transfer_callback` | 文件传输进度对象 | `sendType`、`fileName`、`filePath`、`fid`、`progress` 等 |
| `data_transfer_callback` | 会话内业务消息 | 外层 `send_string` 再解析为内部 JSON |

已定位登录失败、通道满、通道失败、版本不支持、平台不支持及开始/停止超时的分支，例如 `RC_LogIn_Error_Failed`、`RC_Start_Error_Channel_Full`、`RC_Start_Error_Version`、`RC_Start_Error_Platform`。部分本机业务返回 `status=-101/-102`，原版还结合原服务 PID 变化处理，不能统一当作 HTTP 错误。证据：E13、E14、E28。

## 7. 向日葵 SDK：接受端的关键边界

### 7.1 受控电脑走 SDK 的 Client 路径

SDK 同时导出 `SLClient*` 和 `SLRemote*`。本次作为接收端的直接证据是：原服务存在 `SLCreateClientEx`、`SLClientLoginWithLicense`、`SLCreateClientSession` 和 Client 回调路径；被控桌面 Agent 则直接导入 Client/Agent API。

| 接口 | SDK 导出 RVA | 证据与用途 |
| --- | --- | --- |
| `SLInitialize` | `0x4a6550` | 原服务动态解析；Agent 直接导入 |
| `SLCreateClientEx` | `0x4ac8d0` | 原服务动态解析；Agent 直接导入；建立被控 Client |
| `SLClientLoginWithLicense` | `0x4abc50` | 原服务动态解析，定位到接受端登录路径 |
| `SLCreateClientSession` | `0x4ac9a0` | 原服务包含创建桌面会话的调用线索 |
| `SLClientRunDesktopAgent` | `0x4abe90` | `SLDesktopAgent.exe` 直接导入 |
| `SLClientSessionRecvData` | `0x4ac260` | 原服务的会话数据接收路径 |
| `SLClientSessionSendData` | `0x4ac310` | 原服务的会话数据发送路径 |
| `SLClientSendFile` | `0x4ac140` | 原服务的文件发送路径 |

SDK ImageBase 为 `0x180000000`。SDK 的 **126 个 `SL` 前缀导出**已在 Craft Anything 与独立 PE 解析之间完整比对，名称、序号和 RVA 全部一致。导出表中的控制方 `SLRemoteMouseMove` 等 API 可作为 SDK 能力线索，但本报告的 Linux 目标对应被控 Client 路径。

继续逆向时可直接从以下 Windows 服务函数进入：

| 原服务 VA | 当前定位 |
| --- | --- |
| `0x14022bd2f` | `slsdk.dll` 加载路径 |
| `0x14022b05f` | `SLInitialize` 动态解析 |
| `0x1401cd40b` | `SLCreateClientEx` 动态解析 |
| `0x1401f8103` | `SLClientLoginWithLicense` 动态解析 |
| `0x1401d0a96` | `SLCreateClientSession` 相关路径 |
| `0x1401987e2` | Client 登录回调和 RC/RF 状态分派 |
| `0x140195b23` | 会话数据接收 |
| `0x1402062c9` | 会话数据发送 |

前三个 SDK 初始化/创建/登录路径还核对到了 `GetProcAddress`。上述地址是定位入口，**不构成已确认的函数原型**；句柄类型、结构体布局、回调约定和会话选项需要进一步还原。

### 7.2 画面采集和输入执行

被控桌面 Agent 版本同为 `3.0.0.33205`，直接导入 `SLInitialize`、`SLCreateClientEx`、`SLClientRunDesktopAgent`、`SLClientRunDragServer`、`SLDestroyClient` 等。

桌面插件的导入表定位到 `SendInput`、`GetCursorPos`、`SetCursorPos`、`OpenInputDesktop`、`BitBlt`；Client 桌面插件还导入 `CreateProcessAsUserW` 及 WTS 会话 API。这些证据把 Windows 接收端的输入注入、桌面采集和用户会话依赖定位到了 SDK/插件层。

本轮尚未确认手机实际会话的编码器选择、帧格式、音频格式、坐标/按键编码和锁屏桌面处理。Linux 接收端的 PipeWire 采集、编码及桌面输入接口必须接到对应的 SDK 业务协议之后，才能被官方手机客户端使用。

### 7.3 已恢复的 P2P 协议定义

`sl-net-p2p.dll` 在文件偏移 **`0x3ed720`** 保存了长度 **246 字节**的 `FileDescriptorProto`：原文件名 `p2p_cmd.proto`，package 为 `oray_p2p_cmd`，syntax 为 `proto3`。描述符已由 Protobuf 解析并核对原始字节。

| message / field | 编号 | 类型 |
| --- | --- | --- |
| `p2p_cmd_punch.transid` | 1 | string |
| `p2p_cmd_punch.ips` | 2 | repeated string |
| `p2p_cmd_punch.ports` | 3 | repeated int32 |
| `p2p_cmd_punch.seed` | 4 | string |
| `p2p_cmd_punch.stunkey` | 5 | string |
| `p2p_cmd_punch.request_time` | 6 | string |
| `p2p_cmd_punch.reply_time` | 7 | string |
| `p2p_cmd_pkg.punch` | 1 | `p2p_cmd_punch`，位于 oneof `identity` |

插件还包含 `udp_forward_handshake`、P2P hole punch、forward stream、`SunloginSSLAuthHandler` 等线索。**这些支持定位网络实现，但还不能给出完整连接协议**：外层封包、业务类型编号、认证、加密、UDP/TCP 回退和媒体复用仍待恢复；也未证明目标手机实际使用这份 P2P 消息。

## 8. 接收端的关联业务

### 8.1 手机访问电脑文件

这部分在 Electron 层也有明确实现：

| 手机命令 | 请求字段 | 电脑调用 |
| --- | --- | --- |
| `4001` | `dirPath` | `searchRemoteFiles` / `searchWindowsDrives`，处理目录列表 |
| `4002` | `keyWord/pageNum/pageSize` | `searchFilesByName` |
| `4003` | `thumbnailPath/width/height` | `searchThumbnails` |
| `4004` | `thumbnailPath/width/height` | `searchBigthumbnails` |

`HOME_DIR`、`DEFAULT_SAVE_PATH`、`RECENT_USE_DIR` 是特殊目录标识。Windows 的 `HOME_DIR` 响应包含 `THIS_PC / /THIS_PC`。这些是**手机访问被控电脑文件**的路径，不应与 Linux 客户端访问手机文件的 OShare 实现混淆。证据：E15。

远控文件发送调用 `/send_file?scope=5`，`filepath` 指向主进程写出的 `willSend.txt`。文件内容是 `encodeURIComponent(path)` 后用逗号连接的路径列表，不是直接把实际文件内容或普通路径数组塞入该参数。接收目录使用 `/set_file_path`、`/set_download_save_path`。证据：E16–E18、E25。

手机 → 电脑的文件确认使用 `/data_trans_session`，内层可见 `dateTransEvent="3002"`、`dateTransType="fileNeg"`、`isSend=1000` 及 `taskId`；取消还要通知 `dateTransEvent="2001" / action="cancelSend"`。传输 API 返回与任务完成事件也应分别判断。证据：E18、E19。

### 8.2 隐私屏、锁屏和防休眠

| 本机 GET 接口 | 参数/用途 |
| --- | --- |
| `/set_privacy_screen?scope=5` | B 编码 `{status: boolean}` |
| `/set_privacy_screen_user?scope=5` | 用户态助手管道，B 编码 `{status}` |
| `/lock_screen?scope=5` | 远控结束后的本地锁屏 |
| `/prevent_sleep_event?scope=5` | U 编码 `{prevent_flag}` |
| `/query_lock_status?scope=5` | U 编码 `{includeNoPassword}`，读取锁屏状态 |
| `/unlock_screen?scope=5` | U 编码 `{username,password}`，原版等待最长 50 秒 |

一键解锁先查询电脑是否锁屏，再请求本地凭据解锁。它是电脑系统登录功能，需要与远控连接密码分别处理。Linux 是否能提供兼容的锁屏、用户授权和无人值守会话能力，需单独验证；当前接口记录不意味着这些 Windows 机制可以直接照搬。证据：E20–E23。

## 9. 对非官方 Linux 接收端的直接指导

| 必须补齐的部分 | 已有逆向依据 | 下一步要解决的问题 |
| --- | --- | --- |
| 电脑云身份及允许连接 | 区域路由、注册字段、ID、密码派生、REST 封装 | 用合法账号/设备条件验证实际注册与服务响应 |
| 手机请求进入电脑 | WSS 参数、消息解密、命令映射 | 核对真实手机帧、加密封装及账号/密码两条连接路径 |
| 被控会话生命周期 | `event_num`、Client 路径、登录/业务回调、重连与清理 | SDK ABI、会话类型、回调结构及错误规则 |
| SDK 网络兼容 | SDK 厂商/版本、Client API、P2P schema | 先核对兼容 Linux 被控 SDK 的可获得性、版本和授权；若需协议重做，继续恢复其握手和业务传输 |
| 电脑画面送到手机 | Agent/桌面插件定位 | 媒体协议、编码配置、显示器与音频信息格式 |
| 手机输入作用于电脑 | Windows 输入插件依赖定位 | 输入包格式，以及 Linux Wayland/X11 下的执行和授权机制 |
| 组合会话文件业务 | 手机 `1001`、文件命令与协商消息 | 核对目标手机是否要求 RC+RF 两种业务都成功 |

**目前可以开始设计和验证控制面，但数据面还不足以实现一个兼容官方手机的完整 Linux 接收端。** 优先级最高的剩余研究是 SDK Client 登录/建会话、实际通道握手、首帧格式和输入事件格式。

项目现有 `Oplus_ExpandCast` 屏幕协同走独立 `exipc` 路径；KRdp 提供 RDP 会话。它们可以作为桌面能力研究参考，但其可用状态不能证明上述 OPPO 云信令与向日葵接收端已经复现。本轮未改这些实现。证据：E26、E27。

建议下一轮在官方 Windows 原程序与手机之间记录一次完整受控会话，按顺序关联：注册返回 → SDK bootstrap → 手机开始命令 → Client 登录回调 → 桌面业务成功 → 首帧 → 单次鼠标/按键输入 → 停止。抓取时保留时间、方向、长度、类型和脱敏后的结构，原始凭据留在本地。该验证计划尚未执行。

## 10. 复核与复现入口

原有解包工具是 `tools/inspect_package.py`。在新工作目录使用其 `prepare/analyze`；`prepare` 会覆盖解包产物，不应在有未保留研究修改的目录直接重跑。

主进程证据来自 Webpack 模块表：读取原 `background.js`，将唯一启动表达式 `n(n.s=952)` 替换为导出模块表，然后在隔离 VM 中获取函数文本，**不调用应用入口或业务模块**。模块号及原 bundle 字节位置保存在证据 JSON 的 `original_module_provenance` 中；格式化结果位于 `work/private-reverse/main/`。

可复核的静态命令示例：

```bash
craft-anything-cli --version
craft-anything-cli --deep native-offered-symbols-list \
  --path "$PWD/work/windows/daemon/slsdk.dll" --contains SL --limit 200
craft-anything-cli --deep native-strings-find \
  "$PWD/work/windows/daemon/oplus_remote_service.exe" \
  --mode regex --pattern 'rc_and_rf_event|dsprcipc|SLCreateClientEx|SLClientLoginWithLicense'
objdump -d -Mintel --start-address=0x1402616f2 --stop-address=0x140261749 \
  work/windows/daemon/oplus_remote_service.exe
objdump -d -Mintel --start-address=0x140261a60 --stop-address=0x140261a6c \
  work/windows/daemon/oplus_remote_service.exe
```

`work/private-reverse/` 保存本地分析中间结果，不纳入提交；报告和证据 JSON 保留可复核的摘录及哈希。此次未运行真实手机到 Windows 的远控会话，因此协议兼容性和远控可用性仍未实测。
