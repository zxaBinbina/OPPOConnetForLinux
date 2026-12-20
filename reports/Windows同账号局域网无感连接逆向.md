# 官方 OPPO 互联 Windows：同账号局域网无感连接逆向

分析日期：2026-12-20。样本：**O+ Connect 17.100.15 / 261211201925 / domestic / x64**。

目标：研究官方 Windows 客户端如何无感连接同局域网、同账号的手机，为本项目后续实现 Linux 的设备连接及“手机远程控制电脑”接收端提供依据。**本轮只做静态逆向和文档整理，没有实现功能，也没有执行手机与 Windows 的真实连接测试。**

核心结论：原版的无感连接由 `devicespace.exe` 中的 **senseless 状态管理、账号摘要筛选、LanSdp 发现/探测和 SCP 连接**共同完成；Electron 主要负责登录、开关、临时暂停和连接状态显示。另外存在 **NSDP 云设备登记/列表 → 局域网探测**路径。发现层的同账号摘要与连接认证是两个不同阶段。

“远程控制电脑”的同账号入口另走 **OPPO 云设备注册/WebSocket → `oplus_remote_service.exe` → 向日葵 SDK**。两条路径都使用账号体系和电脑身份，但本轮没有发现足以证明“先完成无感连接，才能接受远控”的证据。无感连接不能替代远控接收端的 SDK 登录、媒体和输入协议。

配套材料：[机器可读证据索引](windows-seamless-connection-evidence.json)。已有的远控控制面、SDK 与 P2P 研究见 [Windows 远程控制接收端逆向记录](Windows远程控制接收端逆向.md)。

## 1. 证据范围与复核方法

本文采用以下标记：

- **确认**：原安装包中的代码、原生字节或明确调用现场可直接支持；不表示已经联调成功。
- **推断**：由模块、调用关系和状态日志得到的解释，仍有缺失环节。
- **未恢复**：目前不能据此实现兼容协议，需要继续逆向或动态验证。

使用本机 **Craft Anything CLI 0.7.0** 的字符串交叉引用和批量反编译；用 PE `.pdata` 函数边界、Capstone 反汇编、原始 Rust 字符串切片及 JavaScript 交叉核对。机器未检测到 Ghidra；Craft 的伪代码使用内置引擎，寄存器变量、标志位条件、Rust 异步状态机和间接跳转存在恢复限制。重要比较、端口、长度和退避常量以原始反汇编为依据。

从原安装包用 `7z x -so` 重新读取下列四个文件并核对 SHA-256，工作目录样本均一致；没有覆盖解包目录。`background.js` 也与 ASAR 原内容一致。七个相关主进程模块直接从原 bundle 提取；只获取 Webpack 模块表，不调用应用入口或业务函数。六个相关渲染源文件逐一与 **原 ASAR 内的 source map / sourcesContent** 比对一致。

| 样本 | SHA-256 |
| --- | --- |
| Windows 安装包 | `eeb7351f09fcc8f1199f36285da5352e17e632ec624194499111f45f1dc4c82e` |
| `resources/app.asar` | `d1d68d1068956aae81e4a973cf91577ef93a8deb8d9c71089d54f6308d27e18e` |
| `daemon/devicespace.exe` | `ffc6afcce147b9fe0e9aedb9566c10132a41b300347a2f30aa6ce7bda2fa3ef6` |
| `daemon/pantaChannelService.exe` | `745fcf849d1dbcc47f83c6b208956d0d3251a4dc3ea898a0e812556e4da1aaef` |
| `resources/neon-bridge/index.node` | `a8cf0a7d13739eb6ff7bc4c0ded016571fffb56522676de7b37a04eba5eb9c08` |

本文不使用项目现有 Linux 实现、合成设备或上游 macOS 分析来证明 Windows 协议。证据索引的 `S` 项来自原版渲染源，`M` 项来自原版主进程模块，`N` 项来自 Windows 原生文件。

## 2. 两种“同账号连接”的职责

原版中文文案 `ACCOUNT_CLEAR_LOCAL` 明确分别列出“跨屏互联自动连接”和“远程控制同账号连接”。Windows 自动连接说明支持：蓝牙靠近、同局域网、电脑连接手机热点。远控同账号说明则让手机进入系统“远程控制电脑”入口。证据：S01。

| 项目 | 跨屏互联无感连接 | 远程控制电脑同账号连接 |
| --- | --- | --- |
| 主要原生服务 | `devicespace.exe`，另有 Panta 无线/蓝牙服务 | `oplus_remote_service.exe`、向日葵 SDK |
| 本机管道 | `\\.\pipe\dspipc` | `\\.\pipe\dsprcipc` |
| 本轮定位的发现方式 | LanSdp 组播、定向探测、历史设备、NSDP 云候选 | 远控云设备注册及 WebSocket 信令 |
| 同账号信息 | 登录状态、账号 hash/digest、会话内账号消息 | `userId`、`connectAccessToken`、`connectBrand` |
| 连接后的业务 | 跨端文件、剪贴板、通知等设备会话 | 电脑画面/输入、远程文件及组合会话 |
| 本轮恢复程度 | 发现报文与部分状态策略；认证仍缺关键步骤 | 补充账号关联，完整链路见已有接收端报告 |

因此，后续 Linux 设计应共享账号与本机身份管理，同时分别实现设备连接状态和远控接收会话状态。不能把 `is_same_account=true`、LanSdp 在线、SCP 建连或普通设备连接成功，作为“手机已能远控电脑”的完成条件。

## 3. 模块和总体流程

```mermaid
flowchart TD
    Login["官方账号 SDK：登录 / token / ssoId"] --> UI["Electron：账号同步、开关、连接界面"]
    UI --> DSP["dspipc → devicespace.exe"]
    DSP --> Gate["senseless：状态检查、暂停、黑名单、退避"]
    Gate --> LAN["LanSdp：SENSELESS / ACK、定向探测"]
    Gate --> Cloud["NSDP 云登记 / devices-list"]
    Cloud --> Probe["候选设备 → 局域网探测"]
    Probe --> Filter["设备身份与账号摘要筛选"]
    LAN --> Filter
    Filter --> SCP["SCP 连接：安全同步 / 认证 / 交互"]
    SCP --> Device["onConnected → 跨端业务"]
    Login --> RCCloud["远控云注册 / WebSocket"]
    DSP -. "本机 OAF 身份供远控注册使用" .-> RCCloud
    RCCloud --> RC["dsprcipc → 远控服务 → 向日葵 Client SDK"]
```

图中的发现和状态流程由静态证据支持；SCP 内部的同账号密钥取得、完整消息序列尚未恢复。图没有表示真实会话的网络时序。

`pantaChannelService.exe` 中找到 `isAccountLogin / accountType / senselessSwitch` 和带 `ssoid / domain` 的连接参数格式串，说明无线/蓝牙服务也接收账号与无感开关信息。本轮 LanSdp 报文实现定位于 `devicespace.exe`；Panta 的这些字符串只支持配置入口分析，不能证明具体蓝牙广播字段或 Wi-Fi Direct 握手。证据：N01、N13。

## 4. 账号和本机接口如何进入原服务

### 4.1 登录信息

主进程模块 **283** 的 `loginAndGerUserInfo` 调用：

```text
GET /login_and_get_user_info?scope=0&params=<UTF-8 JSON 的 Base64>
```

逻辑参数：

```json
{
  "access_token": "<官方账号 SDK 的 token>",
  "sso_id": "<官方账号身份>",
  "domain": "<由 brand 选择的账号服务域名>",
  "brand": "<账号品牌>",
  "access_domain": "<账号 SDK 返回的域名信息>"
}
```

默认账号域名为 `pcassistant-account-gl.oppo.com`；`brand === "OnePlus"` 时选择 `pcassistant-opacc-gl.oppo.com`，测试环境另有域名。它们是调用参数中的候选域名，**本轮没有验证实际远端连接**。调用方检查业务 `status === 0`，随后对 `data` 做两次 JSON 解析。退出调用 `/logout?scope=0&params=`。证据：M01。

服务重连时主进程模块 **221** 会重新获取账号 SDK 的当前用户，将 token、ssoId、brand 和 accessDomain 同步给 DSP；`account_status` 订阅触发账号续期。登录/退出还触发远控 `updateUserInfo`，重新登记远控身份。证据：M02、M05。

这里确认了账号信息进入原服务的入口，**没有恢复 access token → 本地 account hash → 发现 account digest → 会话认证 key 的完整派生链**。

### 4.2 控制接口

下表是 Windows **本机 HTTP over named pipe**，不是手机端的网络 REST API。自动连接相关调用大多发到 `dspipc`。证据：S02–S06、M01、M03。

| GET 路径 | scope | 观察到的逻辑参数 | 编码 / 意义 |
| --- | --- | --- | --- |
| `/init` | 1 | `{user_path}` | `btoa(JSON.stringify(...))`；通用连接初始化 |
| `/login_and_get_user_info` | 0 | 上述账号字段 | UTF-8 JSON → Base64 |
| `/logout` | 0 | 空 | 退出本机服务账号 |
| `/update_senseless_toggle_status` | 9 | `{senseless_toggle: 1或0}` | `btoa(JSON.stringify(...))`；用户开关 |
| `/enable_senseless_discovery` | 1 | `{enable: boolean}` | 同上；连接流程临时启停 |
| `/discovery_query` | 1 | `{is: number}` | 同上；界面触发的设备发现，`0` 用于关闭 |
| `/probe_devices` | 1 | `[{deviceId,deviceName,deviceType,ip}]` | `btoa(encodeURIComponent(JSON.stringify(...)))`；历史设备定向探测 |
| `/request_connection` | 1 | 调用方组织的连接参数 | JSON → Base64；用户主动连接入口 |
| `/stop_connection` | 1 | `{connect_type,device_id,add_blacklist,is_sticky}` | JSON → Base64；断开及黑名单策略 |

**用户开关和临时启停是两个接口。** 扫码/手动连接弹窗打开时，原 UI 调用 `enable_senseless_discovery(false)`；关闭时恢复 `true`。这避免无感连接与正在进行的手动流程竞争。它不能被简化成“扫码窗口打开就把用户的自动连接偏好永久关闭”。证据：S03。

渲染代码的列表搜索会随窗口显示/隐藏、网络恢复、初始化、连接弹窗和连接结果调整；无历史的“搜索同账号设备”动画约 10 秒结束，但这不是后台无感发现或 SCP 握手的超时规格。`discovery_query` 的界面计时也不能等同于后台 `periodic_senseless` 的调度周期。证据：S04、N01。

## 5. 局域网发现报文

### 5.1 组播和外层格式

**确认：Windows 原服务包含自己的 LanSdp，采用 HTTP 风格文本报文，不能直接当作普通 mDNS 查询。**

原文件中的组播地址为 **`239.255.255.250`**。`0x140905305` 所在 socket 打开路径在 `0x140905d27` 把 **`0x27a6 = 10150`** 放入端口参数，然后调用 `0x140900b85`。原服务另外包含 `0.0.0.0:10150` 监听字符串；地址解析、端口赋值与字符串互相印证。传输路径属于 LanSdp socket/组播层；是否还在目标会话中使用其他通道，需要抓包核对。证据：N02。

序列化分派函数 `0x1408ded09` 使用方法名切片；公共格式切片 `0x141018bc0` 恢复为：

```text
<METHOD> * HTTP/1.1\r\n
MAN: "sdp/1"\r\n
<method-specific headers>
\r\n
```

相关方法包含 `SENSELESS`、`SENSELESS-ACK`、`ANNOUNCE` 和 `GOODBYE`；同一分派器还有服务发现等其他方法。方法名与公共外层格式均直接来自原始字符串切片，CRLF 来自原字节。证据：N03。

### 5.2 SENSELESS / ACK 的字段

**两种消息的字段集合有差异。** `SENSELESS` 的字段格式化函数为 **`0x140898f60`**，组织九个字段；`SENSELESS-ACK` 使用 **`0x1408df8de`**，组织十个字段，多出末尾 `NSDATA`。分别用十段、十一段切片拼接，字段之间为 CRLF。下面的偏移相对各自的字段对象（payload），不包含外层枚举对象的 24 字节前缀。证据：N04。

| 顺序 | 字段 | SENSELESS 偏移 | ACK 偏移 | formatter VA | 当前解释 |
| --- | --- | --- | --- | --- | --- |
| 1 | `NS` | `+0x00` | `+0x00` | `0x1408b4f26` | 命名空间，本轮生成现场为 `scp.device` |
| 2 | `DSP` | `+0x64` | `+0x7c` | `0x1408be50c` | 发现/探测端口；具体绑定和方向还需核对 |
| 3 | `CSP` | `+0x66` | `+0x7e` | `0x1408be187` | 连接服务端口；生成现场对应 SCP port |
| 4 | `DMS` | `+0x60` | `+0x78` | `0x1408be344` | 整数字段；业务语义未完整恢复 |
| 5 | `PDID` | `+0x68` | `+0x80` | `0x1408b5197` | 协议设备身份 |
| 6 | `AD` | `+0x18` | `+0x18` | `0x1408b4e56` | 账号摘要文本 |
| 7 | `DT` | `+0x6e` | `+0x86` | `0x1408ba55e` | 设备类型 |
| 8 | `DN` | `+0x30` | `+0x30` | `0x1408b4ebe` | 设备名称 |
| 9 | `VIRTUAL_IP` | `+0x48` | `+0x48` | `0x140923a81` | 虚拟网络地址相关信息 |
| 10 | `NSDATA` | 无 | `+0x60` | `0x140923a19` | ACK 的命名空间扩展数据 |

`0x14041ab3a` 的 `generate_senseless_data` 现场构造 ASCII **`scp.device`**，经 `0x1408a8ea7` 格式化三字节摘要，再调用 `0x1408da5b8` 创建对象。该调用把 **`0x27a8 = 10152`** 放入 `r9d`，构造函数把 `r9w` 保存到外层对象 `+0x7e`，也就是 SENSELESS payload 的 `+0x66`。构造函数的枚举 tag 为 `0x8000000000000003`，分派表索引 3 对应 SENSELESS。因此这一生成路径中的 **`CSP=10152`** 有调用、枚举分派与字段偏移的直接对应。`DSP` 来自另一个本地字段，不应据此硬编码为 10151。证据：N05。

结构示意如下；尖括号是说明占位符，不是已抓获的完整报文：

```text
SENSELESS * HTTP/1.1\r\n
MAN: "sdp/1"\r\n
NS: scp.device\r\n
DSP: <发现端口>\r\n
CSP: 10152\r\n
DMS: <整数>\r\n
PDID: <协议设备身份>\r\n
AD: <6位十六进制账号摘要>\r\n
DT: <设备类型>\r\n
DN: <设备名>\r\n
VIRTUAL_IP: <扩展值>\r\n
\r\n
```

`SENSELESS-ACK` 在上述九字段后还会序列化 `NSDATA`。本轮没有验证手机接受哪些空字段、字符编码、扩展值、UDP 源端口、报文尺寸和发送间隔；上例不是可直接使用的兼容实现规格。包内另有 `SWH / DLT / RID` 等字段线索，不应假定所有方法和版本都有同一字段集合。

### 5.3 账号摘要的过滤作用

`AccountDigest::from_hex` 定位到 **`0x1408a8959`**：

- `0x1408a8986` 比较输入长度与 `6`。
- 每两字符解析成一字节，循环在产出 `3` 字节后结束，见 `0x1408a8a45`。
- 错误路径引用 `Invalid hex length=`、`Invalid hex number=` 和 `AccountDigest::from_hex failed.`。
- `0x1408a8ea7` 对三个字节分别使用 hex formatter；本轮只将它记录为三字节摘要的格式化，不推定其上游 hash 算法。

原服务的 `0x14090fe5b` 是较大的 LanSdp 接收状态机。在 **`0x140913892–0x1409138bd`**，它先比较字符串长度，再调用比较函数；不相等的路径引用 Rust 字符串切片 **`0x14101e818`**，内容为 `Discard sdp/senseless different account_digest=`。同一模块还有丢弃自身 `protocol_device_id`、不支持的 `ns` 等分支。证据：N06、N07。

**这证明 AD 用于同账号候选筛选，不证明 AD 足以认证账号。** 三字节摘要只有有限取值，不能代替 token、密钥或安全握手。它也不能仅由“存在历史配对记录”推出。

## 6. 云候选、历史设备和定向探测

`devicespace.exe` 明确包含以下两个 NSDP 路径。它们与已有远控报告中的 `/pc/device/v1/register` 不同：

| 路径 | 本轮原生定位 | 当前能确认的用途 |
| --- | --- | --- |
| `/remote-desktop/pc/nsdp/v1/register` | `0x1403ffc5f`、`0x1404b2d6d` 的调用路径 | 原生云设备登记，附近代码有 `connectBrand` 参数处理 |
| `/remote-desktop/pc/nsdp/v1/devices-list` | `0x1402b458b`、`0x1404435d7` 等路径 | 云候选设备获取 |

原生日志与模块字符串还包括：

```text
Multicast
CloudAndProbeInLan
HistoryAndProbeInLan
HistroyJointCloudAndProbeInLan
HistroyJointCloud
CloudPush
```

拼写 `Histroy` 来自原版。`discovery_cloud` 路径具有“取设备列表 → probe_senseless → Online/Offline → check_preconditions_for_connect → start senseless connection”的日志；探测要求设置 `account_digest`。定向 LanSdp 还会检查预期 `ProtocolDeviceId`、`senseless-ack` 的 `ns` 和超时。证据：N08、N09。

因此可以**确认存在云候选与局域网探测组合**，并推断它用于补充组播发现、历史重连和云推送触发。还不能仅从这些日志确定默认策略、各策略优先级、完整云请求字段/加密、生产域名或当前手机的实际选择。

Electron 的 `/probe_devices` 提交历史列表中的设备 ID、名称、类型及 IP；它没有在该调用中提交 AD，账号信息由原服务管理。原服务同时存在默认网络、USB tunnel、adaptive、扩展网络等 LanSdp provider。**本轮研究出的组播路径不是所有传输方式的完整规格。**

## 7. 自动连接为什么会启动、暂停或停止

原版后台 `senseless` 有 observer 和 precondition 模块，并不是 UI 每次发现一个设备就立即调用普通连接接口。以下检查已由原生函数、日志切片和分支交叉定位。证据：N10。

| 检查/策略 | 直接原生证据 |
| --- | --- |
| 本机屏幕状态 | `0x14054ea82`，`check_screen_status false.` |
| 账号状态 | `0x14054ec92`，`check_account_status false. current status:` |
| 用户无感开关 | `0x14054ebe7`，`check_senseless_toggle_status false.` |
| 网络状态 | `0x14054eb2f`，`check_network_status false.` |
| 连接数量/类型限制 | `0x14054eec9`、`0x14054f52c`，本机及手机/平板分类限制 |
| 临时允许无感 | `0x14054f36d`，`check_enable_senseless false.` |
| 同账号、设备黑名单 | `0x14054f52c`，`check_same_account` / `check_senseless_blacklist` |
| UI 进程仍在运行 | `0x14054f2c2`，`check_ui_process_status: ui process exit, false.` |
| 本机正在连接/USB 连接 | `0x14055024b`，`check_local_connecting_flag` |

Observer 消息包括账号登录/退出、网络开/关、蓝牙开/关、屏幕解锁、开关变化、设备连接/断开、UI 进程启动/停止和 enable/disable。另有 `DELAYE_ENABLE`、`active_pair_changed: delay_enable`，以及主动连接抢占无感连接的日志。它们支持原版对并发手动连接做协调；本轮未完整恢复延后启用时长和所有优先级规则。

### 7.1 手动断开黑名单

原 UI 主动断开调用 `/stop_connection`，默认 `add_blacklist=1`、`is_sticky=0`；文案明确提示“断开后，今天内将不会自动连接”。原服务包含 `manual_disconnect`、`blacklist.txt`、`senseless::blacklist::policy` 和按设备黑名单检查。证据：S05、N10。

因此临时断开后自动重连受抑制是原版产品行为。**“今天内”已确认是文案契约，具体跨日、时区、账号切换及 sticky 永久项的原生过期算法尚未恢复。** 不宜把它直接解释成固定 24 小时。

### 7.2 连接失败退避

`0x1407dc08f` 按设备记录失败次数和下一次允许时间。对 **`0x1407dc369–0x1407dc3b9`** 的原始指令核对得到：

```text
n = 更新之前的失败次数
delay = min(5 × 2^n, 3600) 秒
next_allow_time = 当前秒值 + delay
失败次数 += 1
```

`5` 来自 `lea rcx,[rdx+rdx*4]`，`3600` 来自 `0xe10`，`cmp / cmovb` 取较小值。初始计数为 0 的路径对应 **5、10、20、40……秒，上限 1 小时**。日志也明确以 seconds 计时。`0x1407dc66e` 清空该记录，并引用“因网络断开重置全部设备退避”的日志。证据：N11。

这是当前样本的静态计算路径，不是实测重连频率。极端计数溢出、成功连接是否清除及其他触发方式仍需完整状态机复核。

## 8. 从发现到已连接：认证仍缺哪些部分

原服务的连接层包含 `Hello / Sync / SyncSecure / Ukey2Init / Ukey2Finished / OobkeyBuild / OobkeyProcess / OobkeyFinished`，以及 `ConnectAuto / ConnectActive`、`ksc_alias` 等符号和字符串。`0x140530ef3` 的 SCP client 路径直接引用 `[scp_client] oobkey build`。另有 `create_connection_options` 的 `is_server / scp_key_types / is_inner_senseless` 参数日志。证据：N12。

连接服务日志还显示：无感连接进入 `on_sync_finish` 后会处理并发冲突；`on_interact_result` 有“senseless connection, accept connection”路径。**推断**：通过账号条件和安全同步的无感流程，会自动完成本来可能需要用户确认的交互。没有足够证据把该流程还原成确定的线上包序列，也不能断言所有同账号连接都采用同一种 OOB key。

会话内还存在 `account_state_notify_msg_type / account_match_msg_type`、`AccountPayload`、`ACCOUNT_MATCH`、`ACCOUNT_STATE_NOTIFY` 和“peer same account!”等处理。`0x14078436c` 引用 **`onPeerAccountStateChanged`**，桥接模块 **8/50** 订阅该事件并更新设备 `is_same_account`。因此同账号标记会在会话期间继续变化，不只是发现时的一次判断。退出账号的渲染代码也清除全部设备的同账号标记。证据：M04、S06、N12。

要恢复真正兼容的自动连接，至少仍需补齐：

1. 官方账号 token 的有效性验证、账号 hash 的来源及三字节 AD 的派生规则。
2. 同账号认证材料如何取得、保存、更新，并进入 OOB/UKey2/SCP key 类型选择。
3. `ConnectAuto` 对应的 SCP 报文顺序、消息编号、编码、加密与密钥确认。
4. 无感交互的接受条件、重复连接及冲突规则。
5. 账号状态通知消息的完整 payload、认证和状态变化处理。

本轮没有通过修改原程序、伪造摘要或跳过校验来宣称成功连接。

## 9. 为 Linux 远控电脑接收端提供的具体依据

### 9.1 已确认的账号关联

原版主进程模块 **64** 的远控登记逻辑从当前官方账号用户中取：

```text
ssoId       → userId
token.value → connectAccessToken
brand       → connectBrand
country     → 区域选择
```

账号附加字段进入云请求头/参数与 WebSocket；电脑登记中的 `extraInfoData` 包含 DSP 提供的 **`oafDeviceId` 和 `modelId`**。这说明账号管理与本机设备身份确实可以作为后续 Linux 接收端的公共基础。**AD、OAF device ID、remoteDeviceId、deviceClientId、远控识别码是不同层次的值，应分别保存。** 证据：M05。

远控开始消息中的 `body.connectMethod` 被模块 **90** 原样转交本机 `/rc_and_rf_event` 的 `connect_method`；缺省为 `deviceIDPassword`。该调用现场的 `heytap_account` 仍是空字符串。不能因为字段名里有 `heytap`，就自行把 ssoId 填进去替代云端授权；本轮也未确认官方手机同账号模式实际发送的 `connectMethod` 字符串。证据：M06。

### 9.2 后续实现应遵循的边界

| 后续工作 | 本轮提供的依据 | 还必须验证 |
| --- | --- | --- |
| 共享账号管理 | DSP 登录入口、服务重连同步、退出与续期、远控账号映射 | 官方服务接受的账号凭据与区域条件 |
| 局域网无感设备连接 | LanSdp 格式、AD 筛选、CSP、开关/暂停/退避 | AD 派生、同账号安全握手、手机所需扩展字段 |
| 远控接收端云登记 | ssoId/token/brand、OAF 身份关系 | 注册、session bootstrap 与合法账号条件的实际响应 |
| 手机开始远控 | WebSocket、`connectMethod` 转发、本机 `event_num` | 同账号请求的真实命令和参数、SDK 登录/业务完成回调 |
| 电脑画面与输入 | 仍应接已有报告定位的向日葵 Client/Agent 路径 | SDK 网络、首帧、音频、键鼠消息；Linux 桌面采集/输入对接 |

**本轮没有证据要求 Linux 接收端先实现跨屏互联自动连接才可继续研究远控云接收。** 两条路径可分别验证；远控是否支持纯局域网模式、是否存在另一条本地入口以及是否优先选用局域网数据通道，不能由无感发现报文推导。

项目当前 `native/oplus-connectd/src/discovery.rs` 的发现事件将 `is_same_account` 赋为 `a.paired`。这个项目字段表示本地配对记录，不能作为“官方同账号认证已恢复”的证据。本轮未修改该代码或其他功能代码。

## 10. 后续验证计划与复现入口

建议在官方 Windows 原程序和本人的手机间按以下场景采集；**本轮未执行**：

| 场景 | 要记录的关键差异 |
| --- | --- |
| 同账号、同 WLAN、此前未配对 | 初次无感连接是否直接成功；认证材料与握手消息 |
| 同账号、已有历史，关闭/恢复电脑联网 | 组播、云候选、定向探测与退避重置的实际顺序 |
| 不同账号、同 WLAN | 是否发现但不自动连接；AD 与认证层的拒绝位置 |
| 同账号，关闭蓝牙，仅保留局域网 | 确认此手机版本能否独立通过 LanSdp 完成无感连接 |
| 手动断开、跨日、开关切换、打开扫码窗口 | 黑名单过期及用户开关与临时 enable 的区别 |
| 局域网可用、互联网不可用 | 发现、缓存认证与云候选分别能完成到哪一步 |
| 同账号手机进入“远程控制电脑”，普通设备会话未连接 | 远控登记可见性、开始命令、connectMethod 与 SDK 通道 |

采集时关联客户端日志、`dspipc / dsprcipc` 调用、UDP 10150 组播和 SCP 连接，记录时间、方向、类型、长度及脱敏结构。对远控则关联注册 → WebSocket 开始命令 → SDK 登录 → 业务完成 → 首帧 → 单次输入 → 停止。不要只用“UI 显示同账号”或 TCP 建立作为成功判据；实际 token、密钥和账号值不进入报告。

静态复核示例：

```bash
craft-anything-cli --version
craft-anything-cli --deep native-strings-find \
  "$PWD/work/windows/daemon/devicespace.exe" \
  --mode regex --pattern 'senseless|account_digest|LanSdp|nsdp/v1'
craft-anything-cli --deep native-functions-decompile \
  "$PWD/work/windows/daemon/devicespace.exe" \
  --addresses '["0x1408a8959","0x1408df8de","0x1407dc08f"]'
objdump -d -Mintel --start-address=0x140913892 \
  --stop-address=0x140913955 work/windows/daemon/devicespace.exe
objdump -d -Mintel --start-address=0x1407dc369 \
  --stop-address=0x1407dc3bc work/windows/daemon/devicespace.exe
```

本轮中间结果位于忽略提交的 `work/seamless-reverse/`；可提交的证据 JSON 保留样本哈希、原始代码摘录、函数地址、关键反汇编和字符串切片。当前结论足以指导下一轮验证和模块划分，**尚不足以直接实现兼容官方手机的无感认证或完整 Linux 远控接收端**。
