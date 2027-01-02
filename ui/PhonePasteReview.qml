import QtQuick
import QtQuick.Controls
import QtQuick.Layouts
import "."

OPanel {
    id: panel
    readonly property var paste: backend.phonePaste
    title: "粘贴电脑文件到 " + backend.deviceName
    width: Math.min(parent.width - 32, 540)
    height: Math.min(parent.height - 32, 255 + Math.min(240, files.count * 56))
    onClosed: paste.clear()
    Connections {
        target: panel.paste
        function onReview() { panel.open() }
        function onChanged() { if (!panel.paste.active) panel.close() }
    }
    ColumnLayout {
        anchors.fill: parent
        anchors.leftMargin: 24; anchors.rightMargin: 24; anchors.bottomMargin: 20
        spacing: 10
        OText {
            Layout.fillWidth: true
            objectName: "pasteDestination"
            text: panel.paste.target
            elide: Text.ElideMiddle
            font.weight: Font.DemiBold
        }
        OText {
            Layout.fillWidth: true; wrapMode: Text.Wrap
            text: "将复制 " + files.count + " 项到此目录，保留电脑原件。文件夹会包含内部文件和子目录。"
            color: Theme.muted; font.pixelSize: 13
        }
        ListView {
            id: files
            Layout.fillWidth: true; Layout.fillHeight: true
            clip: true; model: panel.paste.entries
            ScrollBar.vertical: ScrollBar {}
            delegate: RowLayout {
                required property var modelData
                width: files.width - 14; height: 56
                ColumnLayout {
                    Layout.fillWidth: true; spacing: 2
                    OText { Layout.fillWidth: true; text: modelData.name; elide: Text.ElideMiddle }
                    OText {
                        Layout.fillWidth: true; text: modelData.path; elide: Text.ElideMiddle
                        font.pixelSize: 12; color: Theme.muted
                        HoverHandler { id: hover }
                        ToolTip.visible: hover.hovered; ToolTip.text: modelData.path
                    }
                }
                OText { text: modelData.detail; color: Theme.muted; font.pixelSize: 13 }
            }
        }
        RowLayout {
            Layout.fillWidth: true
            Item { Layout.fillWidth: true }
            OButton { text: "取消"; onClicked: panel.close() }
            OButton {
                objectName: "sendPhonePaste"
                text: "确认粘贴"; primary: true
                enabled: panel.paste.active
                onClicked: panel.paste.send()
            }
        }
    }
}
