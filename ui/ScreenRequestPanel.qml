import QtQuick
import QtQuick.Controls
import QtQuick.Layouts
import "."

OPanel {
    id: panel
    readonly property var request: backend.screenRequest
    readonly property bool desktop: request.mode === "mirror" || request.mode === "extend"
    property string reviewing: ""
    title: "确认" + request.title
    width: Math.min(parent.width - 32, 482)
    height: 62 + details.implicitHeight + 24

    function review() {
        if (!request.token) return
        reviewing = request.token
        audio.checked = false
        control.checked = false
        open()
    }
    function answer(accept) {
        if (request.answer(reviewing, accept, accept && desktop && audio.checked,
                           accept && desktop && control.checked)) panel.close()
    }
    Connections {
        target: panel.request
        function onChanged() {
            if (panel.visible && panel.request.token !== panel.reviewing) panel.close()
        }
    }
    ColumnLayout {
        id: details
        anchors.top: parent.top
        anchors.left: parent.left; anchors.right: parent.right
        anchors.leftMargin: 26; anchors.rightMargin: 26
        spacing: 14
        RowLayout {
            Layout.fillWidth: true
            OText {
                objectName: "requestDevice"
                Layout.fillWidth: true
                text: backend.deviceName
                font.pixelSize: 16; font.weight: Font.DemiBold
            }
            OText { color: Theme.muted; text: panel.request.seconds + " 秒后失效" }
        }
        OText {
            Layout.fillWidth: true
            wrapMode: Text.Wrap; lineHeight: 1.45
            text: panel.request.mode === "keyboard" ? "使用电脑键鼠操作这台设备。可在控制区操作，或另行授权边缘穿越。按 F12 退出共享。"
                : panel.request.mode === "game" ? "在电脑上观看设备的游戏画面。电竞投屏期间无法从电脑操作设备，设备通知也会暂停显示。"
                : panel.request.mode === "phone" ? "在电脑上显示并操作这台设备的屏幕。投屏期间可能显示设备通知和其他私人内容。"
                : (panel.request.mode === "extend" ? "将设备用作电脑的扩展屏，不更改主屏。" : "将电脑画面共享到这台设备，桌面通知也可能出现在设备上。")
                    + "以下权限仅对本次协同有效。"
        }
        ColumnLayout {
            visible: panel.desktop
            Layout.fillWidth: true
            spacing: 10
            RowLayout {
                OText { Layout.fillWidth: true; text: "共享电脑系统声音" }
                OSwitch { id: audio; objectName: "requestAudio"; Accessible.name: "共享电脑系统声音" }
            }
            RowLayout {
                OText { Layout.fillWidth: true; text: "允许设备反控电脑" }
                OSwitch { id: control; objectName: "requestControl"; Accessible.name: "允许设备反控电脑" }
            }
        }
        OText {
            visible: !!text; text: panel.request.blocked
            wrapMode: Text.Wrap; Layout.fillWidth: true; color: Theme.muted
        }
        RowLayout {
            Layout.topMargin: 4
            Item { Layout.fillWidth: true }
            OButton { objectName: "requestDecline"; text: "拒绝"; onClicked: panel.answer(false) }
            OButton {
                objectName: "requestAccept"
                primary: true
                reason: panel.request.blocked
                text: "允许这一次"
                onClicked: panel.answer(true)
            }
        }
    }
}
