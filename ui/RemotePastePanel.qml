import QtQuick
import QtQuick.Controls
import QtQuick.Layouts
import "."

OPanel {
    id: panel
    readonly property var paste: backend.remotePaste
    title: "发送至 " + backend.remotePeer
    width: Math.min(parent.width - 32, 536)
    height: Math.min(parent.height - 32, 214 + Math.min(220, files.count * 42) + (thumbnail.visible ? 172 : 0))
    onClosed: paste.clear()
    Connections {
        target: panel.paste
        function onReview() { panel.open() }
        function onChanged() { if (!panel.paste.reviewing) panel.close() }
    }
    ColumnLayout {
        anchors.fill: parent
        anchors.leftMargin: 24; anchors.rightMargin: 24; anchors.bottomMargin: 20
        spacing: 12
        OText {
            Layout.fillWidth: true; color: Theme.muted; wrapMode: Text.Wrap
            text: "将剪贴板中的 " + files.count + " 项作为文件发送，手机确认后开始传输。"
        }
        Image {
            id: thumbnail; visible: source != ""
            Layout.preferredHeight: 160; Layout.fillWidth: true
            source: panel.paste.preview
            fillMode: Image.PreserveAspectFit
            cache: false
        }
        ListView {
            id: files
            Layout.fillWidth: true
            Layout.fillHeight: true
            clip: true; model: panel.paste.entries
            ScrollBar.vertical: ScrollBar {}
            delegate: RowLayout {
                required property var modelData
                width: files.width - 12; height: 42
                OText {
                    Layout.fillWidth: true; text: modelData.name; elide: Text.ElideMiddle
                    HoverHandler { id: hover }
                    ToolTip.visible: hover.hovered; ToolTip.text: modelData.name
                }
                OText { text: modelData.detail; color: Theme.muted; font.pixelSize: 13 }
            }
        }
        RowLayout {
            Layout.fillWidth: true
            Item { Layout.fillWidth: true }
            OButton { text: "取消"; onClicked: panel.close() }
            OButton { text: "发送"; objectName: "confirmRemotePaste"; primary: true; onClicked: panel.paste.send() }
        }
    }
}
