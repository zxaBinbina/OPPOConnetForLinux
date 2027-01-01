import QtQuick
import QtQuick.Layouts
import QtQuick.Controls
import "."

OPanel {
    id: panel
    readonly property var agent: backend.assistant
    property var action: ({})
    property string tag: ""
    readonly property bool answer: ["ask_user", "read_webpage"].includes(action.kind)
    title: action.title || "确认操作"
    width: Math.min(parent.width - 32, 536); height: Math.min(parent.height - 36, answer ? 478 : 432)

    function show() {
        if (agent.stage !== "action") return
        action = agent.action; tag = agent.turn; response.clear()
        browser.close(); open()
    }
    Connections {
        target: panel.agent
        function onReview() { panel.show() }
        function onChanged() {
            if (panel.agent.stage !== "action") { browser.close(); panel.close() }
        }
    }
    ColumnLayout {
        anchors.fill: parent; anchors.leftMargin: 24; anchors.rightMargin: 24; anchors.bottomMargin: 22
        spacing: 12
        OText {
            Layout.fillWidth: true; visible: !!text
            text: panel.action.detail || ""; font.pixelSize: 13; color: Theme.muted; elide: Text.ElideMiddle
        }
        Rectangle {
            Layout.fillWidth: true; Layout.fillHeight: true
            radius: 12; color: Theme.panel
            ScrollView {
                anchors.fill: parent; anchors.margins: 8
                TextArea {
                    objectName: "assistantActionText"; text: panel.action.value || ""
                    textFormat: TextEdit.PlainText; wrapMode: TextEdit.Wrap; font.family: appFont
                    color: Theme.ink; readOnly: true; selectByMouse: true; background: null
                }
            }
        }
        OButton {
            visible: panel.action.kind === "read_webpage"
            objectName: "assistantOpenSource"; text: "打开独立浏览窗口"; onClicked: browser.open()
        }
        ScrollView {
            visible: panel.answer
            Layout.fillWidth: true; Layout.preferredHeight: 110
            TextArea {
                id: response; objectName: "assistantActionReply"; color: Theme.ink
                textFormat: TextEdit.PlainText; wrapMode: TextEdit.Wrap; font.family: appFont
                placeholderText: "输入或选取要提供给模型的文字"
                background: Rectangle { color: Theme.panel; radius: 12 }
            }
        }
        OText {
            Layout.fillWidth: true; font.pixelSize: 12; color: Theme.muted; wrapMode: Text.Wrap
            text: panel.action.kind === "find_downloads" ? "查找仅在电脑上进行，结果发给模型前需再次确认。"
                : panel.action.kind === "save_document" ? "只会新建文件。确认后会把保存结果反馈给当前模型。"
                : "仅把确认的内容提供给当前模型。拒绝时只反馈操作已拒绝。"
        }
        RowLayout {
            Layout.fillWidth: true
            OButton { text: "停止任务"; quiet: true; onClicked: panel.agent.stop() }
            Item { Layout.fillWidth: true }
            OButton { objectName: "assistantReject"; text: "拒绝"; onClicked: panel.agent.decide(panel.tag, false, "") }
            OButton {
                objectName: "assistantAllow"; primary: true
                text: panel.answer || panel.action.kind === "names" ? "确认发送" : "允许一次"
                reason: panel.answer && (!response.text.trim() || response.length > 16000) ? "请输入 1 至 16000 字" : ""
                onClicked: panel.agent.decide(panel.tag, true, response.text)
            }
        }
    }
    OPanel {
        id: browser
        title: "选取网页文字"
        width: parent.width - 32; height: parent.height - 32
        Loader {
            id: loader
            active: browser.visible
            anchors.fill: parent; anchors.leftMargin: 16; anchors.rightMargin: 16; anchors.bottomMargin: 16
            source: "AssistantBrowser.qml"
            onLoaded: item.sourceUrl = panel.action.value
        }
        Connections {
            target: loader.item
            function onSelected(value) { response.text = value; browser.close() }
        }
    }
}
