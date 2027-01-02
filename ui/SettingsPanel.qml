import QtQuick
import QtQuick.Controls
import QtQuick.Dialogs
import "."

OPanel {
    id: panel
    objectName: "settingsPanel"
    title: "设置"
    surface: Theme.panel
    required property var preferences
    property string tab: "general"
    signal navigate(string value)
    signal help()
    signal support()
    signal about()
    FeedbackPanel { id: feedback }
    FolderDialog {
        id: downloadPicker
        title: "选择接收目录"
        onAccepted: backend.setDownloads(selectedFolder)
    }
    FolderDialog {
        id: sharePicker
        title: "选择供远控设备浏览和下载的文件夹"
        onAccepted: backend.setRemoteShare(selectedFolder)
    }
    function resetScroll() {
        const flickable = scroll.contentItem as Flickable
        if (flickable) flickable.contentY = 0
    }
    onTabChanged: resetScroll()
    onAboutToShow: resetScroll()

    component Group: Column {
        width: parent.width
        spacing: 1
    }
    component Setting: Rectangle {
        id: setting
        required property string label
        property string info: ""
        property string reason: ""
        default property alias controls: buttons.data
        width: parent.width
        implicitHeight: Math.max(52, lines.implicitHeight + 24)
        topLeftRadius: y === 0 ? 16 : 0
        topRightRadius: topLeftRadius
        bottomLeftRadius: parent && parent.children[parent.children.length - 1] === this ? 16 : 0
        bottomRightRadius: bottomLeftRadius
        color: Theme.card
        enabled: reason === ""
        ToolTip.visible: hover.hovered && reason.length > 0
        ToolTip.text: reason
        ToolTip.delay: 400
        data: [
            HoverHandler { id: hover; cursorShape: setting.enabled ? Qt.ArrowCursor : Qt.ForbiddenCursor },
            Column {
                id: lines
                anchors.left: parent.left
                anchors.leftMargin: 16
                anchors.right: buttons.left
                anchors.rightMargin: 10
                anchors.verticalCenter: parent.verticalCenter
                opacity: setting.enabled ? 1 : 0.4
                spacing: 4
                OText {
                    text: setting.label
                    font.pixelSize: 15; font.weight: Font.Medium; width: parent.width
                    wrapMode: Text.Wrap
                }
                OText {
                    text: setting.info; visible: text !== ""
                    font.pixelSize: 13; color: Theme.muted; width: parent.width
                    wrapMode: Text.Wrap; elide: Text.ElideNone; lineHeight: 1.15
                }
            },
            Row {
                id: buttons
                anchors.right: parent.right
                anchors.rightMargin: 16
                anchors.verticalCenter: parent.verticalCenter
                spacing: 6
            }
        ]
    }
    component Link: OButton {
        textColor: Theme.blue
        font.pixelSize: 13
        quiet: true
        implicitWidth: implicitContentWidth + 10
        implicitHeight: 30
    }
    component Choice: OButton {
        id: choice
        required property var options
        required property int selected
        signal choose(int index)
        text: options[selected] + "  ﹀"
        implicitHeight: 32
        font.pixelSize: 13
        onClicked: menu.open()
        OMenu {
            id: menu
            y: parent.height + 4
            x: parent.width - width
            entries: choice.options.map((value, index) => ({key: String(index), label: value, active: index === choice.selected}))
            onPicked: key => choice.choose(Number(key))
        }
    }
    Column {
        x: 16; width: 150; spacing: 2
        Repeater {
            model: [{key: "general", label: "通用设置"}, {key: "connect", label: "跨屏互联"},
                    {key: "remote", label: "远程控制"}, {key: "assistant", label: "小布助手"}, {key: "help", label: "帮助与反馈"}]
            delegate: OButton {
                id: nav
                required property var modelData
                objectName: "settings-" + modelData.key
                width: parent.width
                height: 40
                text: modelData.label
                active: panel.tab === modelData.key
                background: Rectangle {
                    radius: 20
                    color: nav.active ? Theme.selected : nav.hovered || nav.visualFocus ? Theme.hover : "transparent"
                }
                contentItem: OText {
                    leftPadding: 14
                    text: nav.text
                    opacity: nav.enabled ? 1 : 0.4
                    font.weight: nav.active ? Font.Medium : Font.Normal
                }
                onClicked: panel.tab = modelData.key
            }
        }
    }
    ScrollView {
        id: scroll
        x: 186; width: parent.width - x - 6; height: parent.height - 12
        contentWidth: availableWidth
        clip: true
        Column {
            width: scroll.availableWidth - 10
            spacing: 10
            Group {
                visible: panel.tab === "general"
                Setting { label: "本机名称"; info: backend.computerName }
                Setting {
                    label: "开机自动启动"
                    reason: backend.autostartConflict ? "自启动目录已有同名外部条目" : ""
                    info: reason || "登录桌面后启动，有系统托盘时在后台运行"
                    OSwitch {
                        objectName: "autostartSwitch"
                        checked: backend.autostart
                        Accessible.name: "开机自动启动"
                        onToggled: backend.setAutostart(checked)
                    }
                }
                Setting {
                    label: "外观显示"
                    Choice {
                        objectName: "appearance"
                        options: ["跟随系统", "浅色模式", "深色模式"]
                        selected: panel.preferences.appearance
                        onChoose: index => panel.preferences.appearance = index
                    }
                }
                Setting {
                    label: "关闭主窗口时"
                    reason: !keepInTray ? "当前桌面或预览模式没有可用的系统托盘" : ""
                    Choice {
                        options: ["最小化到托盘", "直接退出"]
                        selected: keepInTray && panel.preferences.minimizeToTray ? 0 : 1
                        onChoose: index => panel.preferences.minimizeToTray = index === 0
                    }
                }
                Setting {
                    label: "连接提示音"
                    OSwitch {
                        objectName: "connectionSoundSwitch"
                        checked: panel.preferences.connectionSound
                        Accessible.name: "连接提示音"
                        onToggled: panel.preferences.connectionSound = checked
                    }
                }
            }
            Group {
                visible: panel.tab === "general"
                Setting {
                    label: "文件存储路径"
                    info: backend.downloadsPath
                    OButton {
                        artwork: Theme.icon("panel-path-folder"); quiet: true
                        hint: "打开文件夹"; onClicked: backend.openDownloads()
                    }
                    Link {
                        objectName: "changeDownloads"
                        text: "更改路径"
                        reason: backend.downloadsFixed ? "接收目录由 OPPO_DOWNLOAD_DIR 指定"
                            : backend.activeTransfers || backend.watchedEditCount || backend.remoteActive ||
                              backend.remoteBusy || backend.noteSearch.busy || backend.noteSearch.downloads.busy
                              ? "请先结束传输、回写、便签请求和远控会话" : ""
                        onClicked: {
                            downloadPicker.currentFolder = backend.downloadsUrl
                            downloadPicker.open()
                        }
                    }
                }
                Setting {
                    label: "客户端版本"
                    info: productVersion + (backend.support.status ? "\n" + backend.support.status : "　Linux 版")
                    Link {
                        text: backend.support.updateLink
                        visible: text !== ""
                        onClicked: backend.support.open("update")
                    }
                    Link {
                        objectName: "checkUpdates"
                        text: backend.support.checking ? "检查中…" : "检查更新"
                        enabled: !backend.support.checking
                        onClicked: backend.support.check()
                    }
                }
                Setting { label: "关于 OPPO 互联"; Link { text: "查看"; onClicked: panel.about() } }
                Setting {
                    label: "本地使用统计"
                    info: "仅在本机记录连接和传输次数。反馈时可选择附上，关闭后清空。"
                    OSwitch {
                        objectName: "localCounts"
                        checked: backend.support.countLocally
                        Accessible.name: "本地使用统计"
                        onToggled: backend.support.enableCounts(checked)
                    }
                }
                Setting {
                    label: "OPPO 用户体验改进计划"
                    info: "官方计划仅适用于官方客户端"
                    Link { text: "查看说明"; onClicked: backend.support.open("plan") }
                }
            }
            Group {
                visible: panel.tab === "connect"
                Setting {
                    label: "设备自动连接"; info: backend.autoConnectHint
                    OSwitch {
                        objectName: "autoConnect"; checked: backend.autoConnect
                        Accessible.name: "设备自动连接"
                        onToggled: backend.setAutoConnect(checked)
                    }
                }
            }
            OText {
                visible: panel.tab === "connect"; leftPadding: 10
                text: "内容同步（需两端设备同时开启才可生效）"; color: Theme.muted; font.pixelSize: 13
            }
            Group {
                visible: panel.tab === "connect"
                Setting {
                    label: "剪贴板同步"; info: "电脑解锁时与当前设备同步复制的文字。无法确认解锁状态时会暂停同步。"
                    OSwitch {
                        objectName: "clipboardSwitch"; checked: backend.clipboardOn
                        Accessible.name: "剪贴板同步"
                        onToggled: backend.setPreferences(checked, backend.notificationsOn, backend.hideDetails)
                    }
                }
                Setting {
                    label: "保留文字格式"; info: "同步粗体、列表和表格等基本格式。接收富文本需要 Wayland 支持。"
                    reason: backend.clipboardOn ? "" : "请先开启剪贴板同步"
                    OSwitch {
                        objectName: "richClipboardSwitch"; checked: backend.richClipboard
                        Accessible.name: "保留文字格式"
                        onToggled: backend.setRichClipboard(checked)
                    }
                }
                Setting {
                    label: "同步 PNG 图片（实验性）"
                    info: "双向同步不超过 4 MiB 的 PNG。部分设备只支持文字。手机截图提醒单独设置。"
                    reason: backend.clipboardOn ? "" : "请先开启剪贴板同步"
                    OSwitch {
                        objectName: "imageClipboardSwitch"; checked: backend.imageClipboard
                        Accessible.name: "同步 PNG 图片"
                        onToggled: backend.setImageClipboard(checked)
                    }
                }
                Setting {
                    label: "通知同步"; info: "实时接收来自手机的通知"
                    OSwitch {
                        objectName: "notificationsSwitch"; checked: backend.notificationsOn
                        Accessible.name: "通知同步"
                        onToggled: backend.setPreferences(backend.clipboardOn, checked, backend.hideDetails)
                    }
                }
                Setting {
                    label: "隐藏手机通知内容"; info: "在桌面弹出通知时，将不显示通知内容"
                    reason: backend.notificationsOn ? "" : "请先开启通知同步"
                    OSwitch {
                        objectName: "hideDetails"; checked: backend.hideDetails
                        Accessible.name: "隐藏手机通知内容"
                        onToggled: backend.setPreferences(backend.clipboardOn, backend.notificationsOn, checked)
                    }
                }
                Setting {
                    label: "电脑屏幕共享时隐藏通知"
                    info: "镜像、扩展或远控桌面期间关闭手机通知，结束后只显示新通知。"
                    reason: backend.notificationsOn ? "" : "请先开启通知同步"
                    OSwitch {
                        objectName: "hideDuringShare"; checked: backend.hideWhileSharing
                        Accessible.name: "电脑屏幕共享时隐藏通知"
                        onToggled: backend.setHideWhileSharing(checked)
                    }
                }
                Setting {
                    label: "新增文件提醒"
                    info: "收到当前设备的新文件消息时提醒。开启剪贴板同步后可同步手机截图。"
                    OSwitch {
                        objectName: "fileReminderSwitch"; checked: backend.fileReminders
                        Accessible.name: "新增文件提醒"
                        onToggled: backend.setFileReminders(checked)
                    }
                }
                Setting {
                    label: "应用与网络接力"
                    info: "接收当前设备发来的投屏、网页或热点建议。每次操作都需要确认。"
                    OSwitch {
                        objectName: "appRelaySwitch"; checked: backend.appRelay
                        Accessible.name: "应用与网络接力"
                        onToggled: backend.setAppRelay(checked)
                    }
                }
                Setting {
                    label: "拖拽至悬浮窗发送文件"
                    info: "当前设备可收发文件时显示，拖动悬浮窗可调整位置"
                    OSwitch {
                        objectName: "dropWindowSwitch"
                        checked: panel.preferences.dropWindow
                        Accessible.name: "拖拽至悬浮窗发送文件"
                        onToggled: panel.preferences.dropWindow = checked
                    }
                }
            }
            Group {
                visible: panel.tab === "remote"
                Setting {
                    label: "远控文件共享"
                    info: backend.remoteShare || "默认关闭。开启后，已授权设备可浏览和下载所选文件夹中的文件。"
                    reason: backend.remoteActive || backend.remoteBusy ? "请先结束当前远程连接" : ""
                    Link {
                        objectName: "chooseRemoteShare"
                        text: backend.remoteShare ? "更改" : "选择文件夹"
                        onClicked: sharePicker.open()
                    }
                    Link { visible: !!backend.remoteShare; text: "关闭"; onClicked: backend.setRemoteShare("") }
                }
                Setting {
                    label: "远控剪贴板"
                    info: "同步新复制的文字。图片和文件在远控页手动发送或复制。锁屏和只看模式下暂停。"
                    reason: backend.remoteActive || backend.remoteBusy ? "请先结束当前远程连接" : ""
                    OSwitch {
                        objectName: "remoteClipboardSwitch"
                        checked: backend.remoteClipboard
                        Accessible.name: "远控剪贴板"
                        onToggled: backend.setRemoteClipboard(checked)
                    }
                }
                Setting {
                    label: "唤起系统解锁界面"
                    info: "允许已授权设备请求唤醒锁屏。仍需通过 Linux 系统认证，不支持一键解锁。"
                    reason: backend.remoteActive || backend.remoteBusy ? "请先结束当前远程连接" : ""
                    OSwitch {
                        objectName: "remoteUnlockPromptSwitch"
                        checked: backend.remoteUnlockPrompt
                        Accessible.name: "唤起系统解锁界面"
                        onToggled: backend.setRemoteUnlockPrompt(checked)
                    }
                }
                Setting {
                    label: "允许远控隐私屏"
                    info: "需启用 KWin 6.8 的 OPPO 互联远控隐私屏特效。手机可遮挡本机桌面，按 Esc 恢复。"
                    reason: backend.remoteActive || backend.remoteBusy ? "请先结束当前远程连接" : ""
                    OSwitch {
                        objectName: "remotePrivacyScreenSwitch"
                        checked: backend.remotePrivacyScreen
                        Accessible.name: "允许远控隐私屏"
                        onToggled: backend.setRemotePrivacyScreen(checked)
                    }
                }
                Setting {
                    label: "结束后锁定电脑屏幕"
                    info: "仅在已授予桌面控制权的连接结束时锁屏。"
                    reason: backend.remoteActive || backend.remoteBusy ? "请先结束当前远程连接" : ""
                    OSwitch {
                        checked: backend.remoteLockAfterEnd
                        Accessible.name: "结束后锁定电脑屏幕"
                        onToggled: backend.setRemoteLockAfterEnd(checked)
                    }
                }
                Setting {
                    label: "不允许通过密码连接"
                    reason: backend.remoteActive || backend.remoteBusy ? "请先结束当前远程连接" : ""
                    OSwitch {
                        checked: !backend.remoteAllowPassword
                        Accessible.name: "不允许通过密码连接"
                        onToggled: backend.setRemoteAllowPassword(!checked)
                    }
                }
            }
            Group {
                visible: panel.tab === "assistant"
                Setting {
                    label: "小布助手悬浮球"; info: "点击打开助手，拖动可改变位置，右键可隐藏"
                    OSwitch {
                        objectName: "assistantBallSwitch"; checked: panel.preferences.assistantBall
                        onClicked: panel.preferences.assistantBall = checked
                    }
                }
                Setting {
                    label: "小布助手"; info: "主动打开后才会加载官方聊天页，使用当前 OPPO 账号"
                    Link { objectName: "settingsOpenAssistant"; text: "进入"; onClicked: panel.navigate("assistant") }
                }
            }
            Group {
                visible: panel.tab === "help"
                Setting { label: "连接帮助"; Link { text: "查看"; onClicked: panel.help() } }
                Setting { label: "支持的设备"; Link { text: "查看"; onClicked: panel.support() } }
                Setting {
                    label: "意见反馈"
                    info: "Linux 版问题可在项目页公开反馈"
                    Link { objectName: "feedback"; text: "我要反馈"; onClicked: feedback.open() }
                }
                Setting { label: "OPPO 互联官网"; Link { text: "打开"; onClicked: backend.support.open("support") } }
            }
            Group {
                visible: panel.tab === "help"
                Setting { label: "运行日志"; Link { text: "查看"; onClicked: panel.navigate("logs") } }
                Setting { label: "连接服务"; info: backend.status; Link { text: "重启连接服务"; onClicked: backend.restart() } }
            }
        }
    }
}
