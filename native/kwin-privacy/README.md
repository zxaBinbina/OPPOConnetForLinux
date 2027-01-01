# KWin 6.8 远控隐私屏

这是可选的本机显示特效。它保留已授权的屏幕共享，在本机各显示器上绘制深色背景、远控提示和退出方法。按 **Esc** 可恢复显示，**不会结束远控**。如需切断远控，请在客户端结束连接。物理键鼠仍可用，鼠标指针可能可见。其他已获授权的截图和录屏程序也可能看到真实桌面。

## 构建与启用

插件与 KWin 的二进制接口绑定。目前只针对 KDE Plasma Wayland 的 KWin 6.8、OpenGL 合成和显示器共享。需安装与正在运行的 KWin 一致的开发包、C++23 编译器、Qt 6、KDE Frameworks 6、CMake、Ninja 和 Python GObject。Fedora 上的主开发包名为 `kwin-devel`。升级 KWin 后需重新构建。主客户端和普通远控不依赖此插件。

在仓库根目录执行以下命令编译并将文件打包到暂存区。

```bash
cmake -S native/kwin-privacy -B work/kwin-privacy -G Ninja -DCMAKE_BUILD_TYPE=Release -DCMAKE_INSTALL_PREFIX=/usr
cmake --build work/kwin-privacy
DESTDIR="$PWD/work/kwin-stage" cmake --install work/kwin-privacy
```

确认 `qtpaths6 --plugin-dir` 和暂存路径一致后，可以由系统管理员安装到该目录下的 `kwin/effects/plugins/oppo_remote_privacy.so`。Fedora x86_64 的标准路径是 `/usr/lib64/qt6/plugins/kwin/effects/plugins/`。在 KDE 系统设置的“桌面特效”里启用“OPPO 互联远控隐私屏”，再在客户端“设置 → 远程控制”中打开“允许远控隐私屏”。两处默认都关闭。移除前先结束远控、关闭两个开关，再卸载插件文件。

## 运行条件

- 仅在已授权的远控桌面、控制模式和已确认解锁的状态下响应开启请求。Android 的 `f2 0c` 和 DataTrans 的 `privacyMode` 共用同一状态。未安装或未启用插件时返回关闭。
- 插件在当前用户的 KWin 会话总线上提供接口。接口绑定发起请求的 D-Bus 连接。插件本身不验证 OPPO 账号，同一桌面会话内的本地应用属于信任范围。它只在观察到真实 ScreenCast 绘制后才遮挡本机。每个已启用显示器均提交并呈现遮挡帧后，才向手机报告开启。
- 锁屏、切换为只看、用户按 Esc、远端关闭、连接结束都会释放遮挡。若控制进程失去响应，KWin 的四秒计时器会恢复显示。遮挡期间不修改系统显示配置、亮度、DPMS 或认证状态。
- 本机验证使用隔离的 KWin 6.8.4 虚拟输出、临时 D-Bus、独立 PipeWire 和红色测试窗口，覆盖一个和两个显示器。已验证本机遮挡图、共享流继续更新、无共享时不确认、其他连接无法续期、断开及超时恢复。实际显示器、物理 Esc、休眠唤醒和手机按钮还需人工复测。
