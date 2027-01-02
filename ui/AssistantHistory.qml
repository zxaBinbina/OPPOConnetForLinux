import QtQuick
import QtQuick.Layouts
import QtQuick.Controls
import "."

OPanel {
    id: panel
    readonly property var agent: backend.assistant
    title: "历史会话"
    width: Math.min(574, parent.width - 24); height: Math.min(parent.height - 24, 536)
    onAboutToShow: { search.clear(); panel.agent.filter("") }
    Connections { target: panel.agent; function onClosed() { change.close(); panel.close() } }
    ColumnLayout {
        anchors.fill: parent; anchors.leftMargin: 22; anchors.rightMargin: 18; anchors.bottomMargin: 20
        spacing: 12
        TextField {
            id: search; objectName: "assistantFindHistory"
            Layout.fillWidth: true; Layout.preferredHeight: 40
            placeholderText: "搜索会话标题和消息"; color: Theme.ink; placeholderTextColor: Theme.muted
            leftPadding: 12; rightPadding: 12; maximumLength: 128
            onTextEdited: panel.agent.filter(text)
            background: Rectangle { radius: 12; color: Theme.panel; border.color: search.activeFocus ? Theme.blue : Theme.line }
        }
        ListView {
            id: list
            Layout.fillWidth: true; Layout.fillHeight: true
            model: panel.visible ? panel.agent.history : []; clip: true; spacing: 4
            ScrollBar.vertical: ScrollBar {}
            OText {
                anchors.centerIn: parent; visible: !list.count; color: Theme.muted
                text: search.text ? "没有找到匹配的会话" : "暂无会话记录"
            }
            delegate: Rectangle {
                required property var modelData
                required property int index
                width: list.width - 10; height: 62; radius: 12
                color: modelData.id === panel.agent.current ? Theme.selected : hover.hovered ? Theme.hover : "transparent"
                HoverHandler { id: hover }
                RowLayout {
                    anchors.fill: parent; anchors.margins: 6
                    OButton {
                        objectName: "assistantHistoryRow-" + index
                        implicitWidth: 132; Layout.fillWidth: true; Layout.fillHeight: true; quiet: true
                        contentItem: Column {
                            spacing: 4; leftPadding: 8; topPadding: 4
                            OText { width: parent.width - 8; text: modelData.title; font.weight: Font.Medium }
                            OText {
                                width: parent.width - 8; color: Theme.muted; font.pixelSize: 12
                                text: Qt.formatDateTime(new Date(modelData.updated), "MM-dd hh:mm") + "  ·  " + modelData.model
                            }
                        }
                        onClicked: { panel.agent.open(modelData.id); panel.close() }
                    }
                    OButton {
                        objectName: "assistantPin-" + index
                        text: modelData.pinned ? "取消置顶" : "置顶"; quiet: true; active: modelData.pinned
                        onClicked: panel.agent.pin(modelData.id)
                    }
                    OButton { objectName: "assistantRename-" + index; text: "改名"; quiet: true; onClicked: change.show(modelData, false) }
                    OButton { objectName: "assistantDelete-" + index; text: "删除"; textColor: Theme.danger; quiet: true; onClicked: change.show(modelData, true) }
                }
            }
        }
        OText {
            text: panel.agent.persistent ? "会话保存在本机，删除后无法恢复。附件仅记录文件名。"
                : "账号信息不完整，此次会话和模型不会保存在磁盘。"
            Layout.fillWidth: true; wrapMode: Text.Wrap; font.pixelSize: 12; color: Theme.muted
        }
    }
    OPanel {
        id: change
        property string key: ""
        property bool removing: false
        title: removing ? "删除此会话？" : "修改会话标题"
        width: Math.min(394, parent.width - 32); height: 204
        function show(row, deleting) {
            key = row.id; removing = deleting; field.text = row.title; open()
        }
        TextField {
            id: field; objectName: "assistantHistoryTitle"
            x: 22; width: parent.width - 44; height: 44; maximumLength: 80
            readOnly: change.removing; color: Theme.ink; leftPadding: 10
            background: Rectangle { radius: 12; color: Theme.panel }
        }
        Row {
            anchors.bottom: parent.bottom; anchors.right: parent.right; anchors.margins: 20; spacing: 8
            OButton { text: "取消"; onClicked: change.close() }
            OButton {
                objectName: "assistantApplyHistory"; text: change.removing ? "删除" : "保存"
                reason: field.text.trim() ? "" : "请输入标题"
                primary: !change.removing; textColor: change.removing ? Theme.danger : "white"
                onClicked: {
                    if (change.removing) panel.agent.delete(change.key)
                    else panel.agent.rename(change.key, field.text)
                    change.close()
                }
            }
        }
    }
}
