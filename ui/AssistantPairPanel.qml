import QtQuick
import QtQuick.Controls
import QtQuick.Layouts
import "."

OPanel {
    id: panel
    readonly property var service: backend.assistantPair
    readonly property bool scanning: service.phase === "scan"
    title: "小布 Next · 手机配对"
    width: Math.min(486, parent.width - 32)
    height: Math.min(scanning ? 560 : service.paired ? 360 : 302, parent.height - 28)
    onAboutToShow: service.history()
    onAboutToHide: if (service) service.close()
    Component.onDestruction: if (service) service.close()
    Connections {
        target: backend.assistant
        function onClosed() { panel.close() }
        function onChanged() { if (!backend.assistant.allowed && panel.visible) panel.close() }
    }

    ColumnLayout {
        anchors.fill: parent
        anchors.leftMargin: 26; anchors.rightMargin: 26; anchors.bottomMargin: 22
        spacing: 12
        OText {
            visible: !panel.scanning; Layout.fillWidth: true
            text: "连接小布云后，使用手机上的小布 Next 扫码。二维码包含本机名称、设备标识和账号摘要，请勿分享。"
            color: Theme.ink; wrapMode: Text.Wrap; lineHeight: 1.35
        }
        OText {
            visible: !panel.scanning; Layout.fillWidth: true
            text: "本次只办理账号绑定。手机发来的任务不会在这台电脑上自动执行，关闭窗口会停止等待。"
            color: Theme.muted; wrapMode: Text.Wrap; font.pixelSize: 13; lineHeight: 1.3
        }
        RowLayout {
            visible: !!panel.service.paired && !panel.service.active
            Layout.fillWidth: true
            OText { Layout.fillWidth: true; text: "上次绑定的设备  " + panel.service.paired; font.weight: Font.Medium }
            OButton {
                objectName: "pairForget"; text: "移除记录"
                hint: "只移除本机的历史记录，云端解绑需在手机完成"
                quiet: true; onClicked: panel.service.forget()
            }
        }
        Item {
            visible: panel.scanning; Layout.fillWidth: true; Layout.fillHeight: true
            Rectangle {
                id: stage
                anchors.centerIn: parent; width: Math.floor(Math.min(parent.width, parent.height, 304))
                height: width; color: "white"; radius: 16
                Image {
                    objectName: "assistantPairCode"
                    anchors.centerIn: parent
                    readonly property int modules: Math.max(1, panel.service.modules)
                    width: Math.max(1, Math.floor(stage.width / modules)) * modules; height: width
                    source: panel.service.qr; smooth: false; cache: false; asynchronous: false
                }
            }
        }
        OText {
            objectName: "pairStatus"; Layout.fillWidth: true
            Layout.fillHeight: !panel.scanning; horizontalAlignment: Text.AlignHCenter
            text: panel.service.status; wrapMode: Text.Wrap; lineHeight: 1.25
            color: panel.service.phase === "error" ? Theme.danger : Theme.ink
        }
        OText {
            visible: panel.scanning; Layout.alignment: Qt.AlignHCenter; font.pixelSize: 13
            text: "仅供本人使用 · " + panel.service.remaining + " 秒后过期"; color: Theme.muted
        }
        RowLayout {
            Layout.alignment: Qt.AlignRight; spacing: 8
            OButton {
                objectName: "pairClose"; text: panel.service.active ? "停止等待" : "关闭"
                onClicked: panel.close()
            }
            OButton {
                objectName: "pairConnect"; primary: true; visible: !panel.service.active
                text: panel.service.phase === "expired" ? "刷新二维码" : panel.service.phase === "error" ? "重试"
                    : panel.service.paired ? "重新配对" : "连接并显示二维码"
                onClicked: panel.service.start()
            }
        }
    }
}
