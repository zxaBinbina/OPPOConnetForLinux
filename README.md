# OPPO Connect for Linux — 移植研究

这是针对目录中 O+ Connect 17.100.15 Windows 安装包的分析和兼容性实验，目前尚未实现可用的 Linux 版本。

完整功能清单、依赖与验证结果见 [移植分析](reports/移植分析.md)。

## 准备与分析

```bash
python3 tools/inspect_package.py prepare
python3 tools/inspect_package.py analyze
python3 tools/inspect_package.py doctor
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

安装包和解包产物仅用于本地研究，不纳入本仓库的代码提交。
