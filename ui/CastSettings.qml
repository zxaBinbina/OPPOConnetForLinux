import QtQuick
import QtQuick.Controls
import QtQuick.Layouts
import "."

OPanel {
    id: panel
    title: "手机投屏设置"
    width: 514
    height: 494
    property bool shortcuts: false
    property string editing: ""
    property string problem: ""
    readonly property var options: backend.cast.options
    readonly property bool usbBridge: backend.transport === "usb" && backend.peer === "127.0.0.1"
    function resetEdit() {
        editing = ""
        problem = ""
    }
    onClosed: resetEdit()
    onShortcutsChanged: resetEdit()
    Column {
        x: 26; width: parent.width - 52; spacing: 16
        Row {
            spacing: 8
            OButton {
                objectName: "castSettingsBasic"
                text: "设置"; active: !panel.shortcuts; quiet: true
                onClicked: panel.shortcuts = false
            }
            OButton {
                objectName: "castSettingsKeys"
                text: "快捷键"; active: panel.shortcuts; quiet: true
                onClicked: panel.shortcuts = true
            }
        }
        Column {
            width: parent.width; visible: !panel.shortcuts; spacing: 14
            Row {
                spacing: 6
                OText { width: 88; height: 36; text: "画质" }
                Repeater {
                    model: ["自动", "流畅", "高清", "超清"]
                    OButton {
                        required property int index
                        required property string modelData
                        readonly property string quality: ["standard", "smooth", "hd", "uhd"][index]
                        text: modelData
                        primary: backend.qualityMode === quality
                        onClicked: backend.setQualityMode(quality)
                    }
                }
            }
            Row {
                spacing: 6
                OText { width: 88; height: 36; text: "声音输出" }
                Repeater {
                    model: ["电脑", "手机", "双端播放"]
                    OButton {
                        required property int index
                        required property string modelData
                        readonly property string mode: ["pc", "phone", "both"][index]
                        text: modelData
                        primary: backend.audioMode === mode
                        onClicked: backend.setAudioMode(mode)
                    }
                }
            }
            Row {
                spacing: 6
                OText { width: 88; height: 36; text: "目标帧率" }
                SpinBox { from: 15; to: 240; value: backend.frameRate; editable: true; onValueModified: backend.setFrameRate(value) }
                OText { text: "fps"; height: 36; color: Theme.muted }
            }
            Rectangle { width: parent.width; height: 1; color: Theme.line }
            RowLayout {
                width: parent.width
                Column {
                    Layout.fillWidth: true; spacing: 5
                    OText { text: "硬件解码优先" }
                    OText { text: "解码器不可用时自动切换到软件解码"; color: Theme.muted; font.pixelSize: 12 }
                }
                OSwitch {
                    objectName: "castHardware"
                    checked: panel.options.hardware
                    onClicked: panel.options.setHardware(checked)
                }
            }
            RowLayout {
                width: parent.width
                Column {
                    Layout.fillWidth: true; spacing: 5
                    OText { text: "投屏时自动解锁手机" }
                    OText {
                        text: backend.cast.unlockPending ? "正在更新此设备的设置…" : backend.cast.unlockAvailable
                            ? "仅对当前同账号手机生效，是否允许解锁由手机决定" : "需要通过同账号认证连接手机"
                        color: Theme.muted; font.pixelSize: 12
                    }
                }
                OSwitch {
                    objectName: "castUnlock"
                    checked: backend.cast.autoUnlock
                    enabled: backend.cast.unlockAvailable && !backend.cast.unlockPending
                    onClicked: backend.cast.setAutoUnlock(checked)
                }
            }
            RowLayout {
                width: parent.width
                visible: !panel.usbBridge && backend.audioMode === "both"
                OText { Layout.fillWidth: true; text: "双端兼容模式（仅本次连接）" }
                OSwitch {
                    objectName: "castAdbBoth"
                    enabled: backend.connected && !backend.cast.pending
                    checked: backend.cast.adbBoth
                    onClicked: backend.cast.setAdbBoth(checked)
                }
            }
            OText {
                width: parent.width; wrapMode: Text.Wrap; lineHeight: 1.3
                font.pixelSize: 12; color: Theme.muted
                text: backend.cast.audioHint || (panel.usbBridge
                    ? "USB 投屏使用已授权的调试服务。画质和帧率在下次启动投屏时生效。"
                    : backend.audioMode === "both"
                    ? "若只有电脑有声音，可以启用兼容模式。它通过本机已配对的 ADB 连接临时运行 scrcpy 服务，接收手机允许采集的播放音频。"
                    : "实际帧率和音频输出取决于手机支持情况。")
            }
        }
        Column {
            visible: panel.shortcuts; width: parent.width; spacing: 9
            OText {
                text: "投屏窗口内生效。最小化后，可在互联主窗口按相同的键恢复。"
                font.pixelSize: 12; color: Theme.muted
            }
            Repeater {
                model: [
                    {name: "最小化或恢复投屏", key: "toggle"},
                    {name: "放大窗口", key: "zoomIn"},
                    {name: "缩小窗口", key: "zoomOut"},
                    {name: "截屏并保存到接收目录", key: "screenshot"},
                    {name: "返回手机主页", key: "home"}
                ]
                RowLayout {
                    required property var modelData
                    width: parent.width
                    OText { text: modelData.name; Layout.fillWidth: true }
                    OButton {
                        id: capture
                        property string actionName: modelData.key
                        readonly property bool editing: panel.editing === actionName
                        objectName: "castKey-" + actionName
                        text: editing ? "请按组合键…" : panel.options.keys[actionName]
                        active: editing
                        Layout.preferredWidth: 158
                        onClicked: {
                            forceActiveFocus()
                            panel.resetEdit()
                            panel.editing = actionName
                        }
                        onActiveFocusChanged: if (!activeFocus && editing) panel.resetEdit()
                        Keys.onShortcutOverride: event => { if (editing) event.accepted = true }
                        Keys.onPressed: event => {
                            if (!editing) return
                            event.accepted = true
                            if (event.isAutoRepeat || [Qt.Key_Alt, Qt.Key_Shift, Qt.Key_Control, Qt.Key_Meta].includes(event.key)) return
                            if (event.key === Qt.Key_Escape) {
                                panel.resetEdit()
                                return
                            }
                            panel.problem = panel.options.setKey(actionName, event.key, event.modifiers)
                            if (!panel.problem) panel.resetEdit()
                        }
                    }
                }
            }
            OText {
                objectName: "castKeyHint"
                width: parent.width
                text: panel.problem || "点击按键后，按 Alt 和主键，可加 Ctrl 或 Shift。Esc 取消。"
                font.pixelSize: 12
                color: panel.problem ? "#d86636" : Theme.muted
            }
            OButton {
                objectName: "castResetKeys"
                text: "恢复默认快捷键"
                onClicked: { panel.resetEdit(); panel.options.resetKeys() }
            }
        }
    }
}
