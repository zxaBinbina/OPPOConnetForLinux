import QtQuick
import QtQuick.Layouts
import QtQuick.Controls
import "."

OPanel {
    id: panel
    property var drop: backend.keyMouse.drop
    title: "接收来自 " + backend.deviceName + " 的文件"
    width: Math.min(parent.width - 32, 500)
    height: Math.min(parent.height - 24, 226 + Math.min(176, 40 * list.count))
    onClosed: if (drop.pending) drop.cancel()
    Connections {
        target: panel.drop
        function onOffered() {
            backend.showWindow()
            panel.open()
        }
        function onChanged() { if (!panel.drop.pending) panel.close() }
    }
    ColumnLayout {
        anchors.fill: parent
        anchors.leftMargin: 24; anchors.rightMargin: 24; anchors.bottomMargin: 20
        spacing: 10
        OText {
            text: "共 " + list.count + " 个文件，未确认将自动取消"
            Layout.fillWidth: true; color: Theme.muted
        }
        ListView {
            id: list
            Layout.fillWidth: true
            Layout.fillHeight: true
            clip: true
            model: panel.drop.files
            ScrollBar.vertical: ScrollBar {}
            delegate: RowLayout {
                required property var modelData
                width: list.width - 12
                height: 40
                spacing: 12
                OText {
                    Layout.fillWidth: true; text: modelData.name; elide: Text.ElideMiddle
                    ToolTip.visible: hover.hovered; ToolTip.text: modelData.name
                    HoverHandler { id: hover }
                }
                OText { text: modelData.size; color: Theme.muted; font.pixelSize: 12 }
            }
        }
        OText {
            Layout.fillWidth: true; text: "保存到 " + backend.downloadsPath
            color: Theme.muted; elide: Text.ElideMiddle; font.pixelSize: 12
        }
        RowLayout {
            Layout.fillWidth: true
            Item { Layout.fillWidth: true }
            OButton { objectName: "cancelPhoneDrop"; text: "取消"; onClicked: panel.drop.cancel() }
            OButton { objectName: "acceptPhoneDrop"; primary: true; text: "接收"; onClicked: panel.drop.accept() }
        }
    }
}
