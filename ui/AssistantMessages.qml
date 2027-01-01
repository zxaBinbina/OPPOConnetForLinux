import QtQuick
import QtQuick.Controls
import QtQuick.Layouts
import "."

Item {
    id: page
    readonly property var agent: backend.assistant
    readonly property var rows: agent.messages
    property bool follow: true

    function end() {
        if (page.follow && list.count) list.positionViewAtEnd()
    }
    Connections {
        target: page.agent
        function onDraftReset() { page.follow = true }
        function onTranscriptChanged() { Qt.callLater(page.end) }
    }
    Component.onCompleted: Qt.callLater(page.end)
    ListView {
        id: list
        objectName: "assistantTranscript"
        anchors.fill: parent; clip: true
        spacing: 10
        model: page.rows.length
        onMovementStarted: page.follow = false
        onMovementEnded: page.follow = atYEnd
        onContentHeightChanged: if (page.follow) Qt.callLater(page.end)
        ScrollBar.vertical: ScrollBar {
            onPressedChanged: page.follow = !pressed && list.atYEnd
        }
        delegate: Column {
            id: message
            required property int index
            readonly property var row: page.rows[index] || ({})
            readonly property bool user: row.role === "user"
            readonly property bool reply: row.role === "assistant"
            width: list.width - 12
            spacing: 4
            Rectangle {
                color: message.user ? (Theme.dark ? "#163450" : "#e3f1ff") : "transparent"
                anchors.right: message.user ? parent.right : undefined
                width: message.user ? Math.min(parent.width * 0.86, Math.max(72, body.implicitWidth + 28,
                    files.implicitWidth + 28)) : parent.width
                height: content.height + (message.user ? 20 : 6)
                radius: 13
                Column {
                    id: content
                    anchors.verticalCenter: parent.verticalCenter
                    x: message.user ? 14 : 0; width: parent.width - 2 * x; spacing: 4
                    OText {
                        id: files
                        visible: !!text; width: parent.width; color: Theme.blue; font.pixelSize: 12
                        text: (message.row.files || []).join("  ·  ")
                    }
                    TextEdit {
                        id: body
                        objectName: "assistantMessage-" + message.index
                        width: parent.width; wrapMode: TextEdit.Wrap
                        textFormat: TextEdit.PlainText; readOnly: true; selectByMouse: true
                        font.family: appFont; font.pixelSize: message.user || message.reply ? 15 : 13
                        color: message.user || message.reply ? Theme.ink : Theme.muted
                        selectedTextColor: "white"; selectionColor: Theme.blue
                        text: message.row.text || (message.row.partial ? (page.agent.busy ? "…" : "回复中断") : "")
                    }
                }
            }
            Row {
                visible: message.reply && !!message.row.text && !(message.row.partial && page.agent.busy)
                spacing: 2
                OButton {
                    objectName: "assistantCopy-" + message.index; text: "复制"
                    implicitHeight: 28; quiet: true; font.pixelSize: 12; textColor: Theme.muted
                    onClicked: page.agent.messageAction(message.index, "copy")
                }
                OButton {
                    objectName: "assistantExport-" + message.index; text: "另存到接收目录"
                    implicitHeight: 28; quiet: true; font.pixelSize: 12; textColor: Theme.muted
                    onClicked: page.agent.messageAction(message.index, "save")
                }
                OText {
                    height: 28; text: "回复中断"; font.pixelSize: 12
                    visible: !!message.row.partial; color: Theme.muted
                }
            }
        }
    }
    OButton {
        anchors.bottom: parent.bottom; anchors.horizontalCenter: parent.horizontalCenter
        visible: !page.follow && !list.atYEnd && !list.moving
        text: "回到最新"; glass: true; onClicked: { page.follow = true; page.end() }
    }
}
