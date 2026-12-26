# TrustRing 与 OOB 验证

更新：2026-12-27，适配 Heytap/CN 与 OOB 512。

**TrustRing 本机登记、设备公钥查询、服务签名验证和完整 OOB 连接已通过生产后端实机验证。** 当前 release 已加载，手机及文件通道已连接；验收记录见 [同账号无感连接](同账号无感连接实现进展.md)。

登记业务 500 的原因是漏掉官方公共请求头 `deviceId`、`cipherInfo`。官方 `devicespace.exe` 的 `0x140a91ed5` 加入这两个头；补齐后，同一持久化身份的生产 Rust `provision()` 登记及拉环成功，验证了一个同账号手机公钥。

| 标识位置 | 编码 |
| --- | --- |
| 登记正文及 `deviceId` 请求头 | 裸 12 字节 PDID |
| 服务登记签名的 `keyId` | `0_<PDID>` |
| PC 的 OOB `keyId` | `0_<PDID>` |

登记使用 P-256 / SHA-256 DER 签名、Base64 SPKI 公钥、字符串设备类型 `0`。登记服务签名覆盖 `keyId`、`ownerId`、`pk`、`version`；`ownerId = Base64(SHA-256(ssoId))`。证书必须通过内置 OPlus Service CA E1 签名链及有效期校验，列表必须通过当前账号绑定的服务签名校验。

OIPC 使用新 P-256 ECDH 临时公钥及 32 字节盐、HKDF-SHA256 空 info、AES-256-GCM 解密真实 keyList 的 JSON 字符串封装。云登记的公钥为 91 字节 SPKI（Base64 124 字节）；OOB 的长期及临时公钥采用无 SEC1 `0x04` 前缀的 64 字节点（Base64 88 字节）。手机在核验登记签名时把长期公钥重建为 SPKI。

手机 NDSF 代码及真实握手确认了以下规则：

- Hello 标识是 `SHA-256(UTF-8 ssoId || 原始 32 字节 salt)`；24 位发现摘要只筛选候选。
- 设备签名输入是 `Base64(tpk) || Base64(senderSalt) || Base64(peerSalt)`。签名为 P-256 / SHA-256 ASN.1 DER。
- 握手 HKDF 的 salt 为两端盐的 Base64 文本 `client || server`，info 为 `server || client`；HKDF 输入的 ECDH 共享秘密与输出密钥均为 32 字节。
- 时间证明的 nonce 是 `SHA-256(Base64(clientSalt) || Base64(serverSalt))[:12]`。明文为大端 u64：服务端证明增加 3,600,000 ms，客户端 Finished 增加 7,200,000 ms。
- ServerHello 的 `ets` 可以省略、为空或为 null；没有可用缓存时进入完整签名交换。Finished 的 12 字节正文作为 SCP IV 已通过加密 SYNC_SECURE 实测验证。
- OOB 发送 `interact hello`，Sync 的 key type 为 2；手机自动接受。Windows 记录中的客户端后续密文使用隐式加密标志，生产发送端及接收端均支持。

出站与入站均使用签名验证过的 TrustRing 公钥。手机主动发起的版本列表为 `[256,512]`，服务端选择支持的 512，不降级到 UKEY2。协议输入有长度、类型和状态限制；错误及诊断只保留固定标签、字段类型和长度。

身份及缓存按完整账号范围保存，文件权限 0600，拒绝符号链接并采用原子更新。未知公钥会请求刷新可信列表；账号退出或会话改变后，旧自动认证记录不再有效，已建立的同账号 OAF 连接关闭。缓存只在加密 SYNC_SECURE 验证后提交，已连接只在实际 OAF KSC 证明完成后发布。

本轮 Rust **113 项通过、1 项 Portal 交互测试忽略**，Python 原生客户端 **17 项通过**。真实验证覆盖完整交换、缓存重连、无本地历史记录、Wi-Fi 恢复、断开抑制与账号会话恢复。手机主动发起的入站路径有协议回归，未单独作实机发起验收。

release SHA-256：`c8e8629d27fd3ff026e82498730c460915416032449c57c4e4c56ee124af8b81`。公开结构化结果见 [证据索引](windows-seamless-implementation-evidence.json)；未公开真实账号令牌、私钥、会话密钥与签名材料。
