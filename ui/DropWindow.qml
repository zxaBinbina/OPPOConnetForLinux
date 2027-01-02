import QtQuick
import QtQuick.Layouts
import "."

Window {
    id: floating
    objectName: "dropWindow"
    required property var preferences
    transientParent: null
    visible: preferences.dropWindow && backend.uploadReady
    flags: Qt.Tool | Qt.FramelessWindowHint | Qt.WindowStaysOnTopHint | Qt.WindowDoesNotAcceptFocus
    title: "发送到 " + backend.deviceName
    width: 244
    height: 72
    color: "transparent"
    property string message: ""
    onClosing: event => {
        event.accepted = false
        preferences.dropWindow = false
    }
    onVisibleChanged: message = ""
    Connections {
        target: backend
        function onDeviceSwitched() { floating.message = "" }
    }
    Timer { id: clearMessage; interval: 3200; onTriggered: floating.message = "" }
    Rectangle {
        anchors.fill: parent
        radius: 18
        color: target.containsDrag ? Theme.card : Theme.panel
        border.width: target.containsDrag ? 2 : 1
        border.color: target.containsDrag ? Theme.blue : Theme.line
        MouseArea {
            anchors.fill: parent
            cursorShape: Qt.SizeAllCursor
            onPressed: floating.startSystemMove()
        }
        RowLayout {
            anchors.fill: parent
            anchors.leftMargin: 14
            anchors.rightMargin: 9
            spacing: 10
            Image {
                Layout.preferredWidth: 34; Layout.preferredHeight: 34
                source: officialAssets + "sidebar_file_management.png"
                mipmap: true
            }
            ColumnLayout {
                Layout.fillWidth: true
                spacing: 4
                OText { Layout.fillWidth: true; text: backend.deviceName; font.weight: Font.DemiBold }
                OText {
                    Layout.fillWidth: true
                    font.pixelSize: 12
                    text: target.containsDrag ? "松开发送" : floating.message || "拖入文件或文件夹"
                    color: target.containsDrag ? Theme.blue : Theme.muted
                }
            }
            OButton {
                objectName: "closeDropWindow"
                hint: "关闭发送悬浮窗"; artwork: Theme.icon("close-line"); quiet: true
                implicitHeight: 30
                onClicked: floating.preferences.dropWindow = false
            }
        }
        FileDropArea {
            id: target
            objectName: "floatingTarget"
            onSubmitted: ok => {
                floating.message = ok ? "已提交发送请求" : "发送失败，请重新拖入"
                clearMessage.restart()
            }
        }
    }
}
