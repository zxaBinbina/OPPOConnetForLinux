# TrustRing 与 OOB 标识续接

日期：2026-12-26。续接提交 `8c42509`，优先推进同账号免确认连接。

**密钥查询已实测走通，本机登记和完整免确认连接仍未完成。**

## 实现

- 新增原生 `trustring.rs`。登记请求按字段名排序生成原版 `key=value` 签名材料，使用 P-256 / SHA-256 DER 签名、Base64 SPKI 公钥、字符串设备类型 `"0"` 和 `0_<PDID>` 电脑标识。私钥按完整账号命名空间保存，文件权限 `0600`，不覆盖并发创建的身份，校验所属账号、设备和文件类型。
- 证书升级响应使用整数业务 `code=200`，与 TrustRing 接口的布尔 `success` 分开处理。证书校验有效期和原版嵌入的 OPlus Service CA E1 签名链；公开证书及回归样本的来源见 `native/oplus-connectd/certs/README.md`。
- 密钥查询使用新 P-256 临时公钥和 32 字节随机盐，通过 ECDH、HKDF-SHA256（空 info）派生 32 字节密钥。真实 `data` 是包含 `cipher / iv` 的 JSON 字符串，AES-256-GCM 使用 12 字节 IV 和 16 字节标签。原版适配器还接受直接签名的明文 data，两个分支均必须通过列表签名校验。
- 列表签名覆盖原版序列化的 `list`、当前账号派生的 `ownerId` 和版本；owner 输入为 `Base64(SHA-256(ssoId))`，来自本机账号而不是响应字段。实际公钥是 124 字节的 Base64 SPKI，另支持恢复的 SEC1 格式，检查曲线、格式和重复 keyId。
- 后台 worker 等待会话绑定的 NDSF 授权，按原版顺序在登记失败后仍查询。账号退出、切换、续期和失效后丢弃旧结果，失败使用退避。状态区分 `trust_ring_keys_synced` 和 `trust_ring_validated`；本机必须出现在已签名列表中且公钥一致，才能认定登记完成。
- OOB Hello 的 32 字节 id 已恢复为 `SHA-256(UTF-8 ssoId || 原始 32 字节 salt)`，生产 `oobkey::derive_account_id` 已实现。这与发现的 24 位 AD 不同；标识匹配仍不能替代设备密钥证明。

## 实测与验证

生产 Rust 模块的隔离实测完成了证书链验证、响应解密、服务签名验证和 P-256 公钥解析，取得 **1 个同账号手机公钥**。本机公钥登记返回 HTTP 200、业务 `success=false / code=500`，服务消息为 `server internal error`。当前没有官方登记成功的运行态对照，不能断言错误来自服务端，也不能声称 Linux 登记成功。

直接复用生产 OOB / SCP 模块的离线 harness 在两次官方会话的双向 Hello 中 **4/4 标识匹配**，10 个 OOB 明文消息仍全部解码成功，版本协商均为 512。Finished 与后续密文没有被当作认证成功的证据。

完整原生 Rust 测试 **102 项通过、1 项 Portal 交互测试忽略**；Python 原生客户端 **17 项通过**。新增 TrustRing 11 项回归覆盖登记签名、SPKI / SEC1、证书链、响应加密、签名绑定、私钥持久化和会话状态失效；OOB 标识新增 2 项回归。

日志：`logs/trustring-native-full-tests.log`、`logs/trustring-native-python-tests.log`、`logs/trustring-native-live-result.log`、`logs/oobkey-account-id-probe.log`。真实账号会话文件在隔离实测前后相同；真实后端没有重启，Windows 虚拟机保持关机。

## 剩余

继续定位登记请求与官方成功路径的差异，并完成 OOB 证明、最终 Finished 和 SCP 会话加密。`account::auth_ready()`、`peer_authenticated()` 与传输就绪门禁仍关闭。当前还不具备手机免确认连接验收条件。

新 release 构建已原子更新至 `dist/native/oplus-connectd`，两份许可证保留；SHA-256 为 `3342cfdbda9ebc4487f5f22189ab1a8ed278d6f6a89474f12bf75c1fb8e96aff`。构建日志为 `logs/trustring-native-release.log`，运行中的后端未重启。
