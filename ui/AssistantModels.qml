import QtQuick
import QtQuick.Layouts
import QtQuick.Controls
import "."

OPanel {
    id: panel
    readonly property var agent: backend.assistant
    readonly property bool personal: agent.lane === "personal"
    property bool editing: false
    property string key: ""
    title: editing ? (key ? "修改模型" : "添加自定义模型") : "选择模型"
    width: Math.min(508, parent.width - 24)
    height: Math.min(parent.height - 24, editing ? 494 : 440)
    onAboutToShow: {
        if (personal && !agent.models.length) edit({})
        else editing = false
    }
    onClosed: { secret.clear(); editing = false }
    Connections {
        target: panel.agent
        function onClosed() { panel.close() }
    }
    function edit(item) {
        key = item.key || ""
        label.text = item.name || ""
        endpoint.text = item.base || ""
        modelId.text = item.model || ""
        secret.clear()
        editing = true
    }

    component Field: TextField {
        id: field
        Layout.fillWidth: true; Layout.preferredHeight: 40
        leftPadding: 12; rightPadding: 12
        font.family: appFont; color: Theme.ink
        placeholderTextColor: Theme.muted; maximumLength: 1024
        background: Rectangle { radius: 10; color: Theme.panel; border.color: field.activeFocus ? Theme.blue : Theme.line }
    }
    ColumnLayout {
        visible: !panel.editing
        anchors.fill: parent; anchors.margins: 24; anchors.topMargin: 0
        spacing: 14
        OText {
            Layout.fillWidth: true; font.pixelSize: 13; color: Theme.muted; wrapMode: Text.Wrap
            text: panel.personal ? "选择其他模型将开始新对话，旧记录可在历史中找到。" : "使用当前已获资格的 OPPO 账号。模型可用性以服务返回为准。"
        }
        ListView {
            id: models
            Layout.fillWidth: true; Layout.fillHeight: true
            model: panel.agent.models; clip: true; spacing: 6
            ScrollBar.vertical: ScrollBar {}
            delegate: Rectangle {
                required property var modelData
                required property int index
                width: models.width - 6; height: 72; radius: 12
                color: Theme.panel
                border.color: modelData.key === panel.agent.selected ? Theme.blue : "transparent"
                RowLayout {
                    anchors.fill: parent; anchors.margins: 8; spacing: 6
                    Column {
                        Layout.fillWidth: true; spacing: 4
                        OText { width: parent.width; text: modelData.name; font.weight: Font.Medium }
                        OText {
                            width: parent.width; font.pixelSize: 12; color: Theme.muted
                            text: panel.personal ? modelData.base + (modelData.hasKey ? " · 有密钥" : " · 无密钥") : modelData.model
                            elide: Text.ElideMiddle
                        }
                    }
                    OButton {
                        objectName: "assistantEditModel-" + index; visible: panel.personal; text: "编辑"; quiet: true
                        onClicked: panel.edit(modelData)
                    }
                    OButton {
                        text: modelData.key === panel.agent.selected ? "已选" : "选择"
                        objectName: "assistantSelectModel-" + index
                        onClicked: if (panel.agent.select(modelData.key)) panel.close()
                    }
                }
            }
        }
        OButton {
            Layout.alignment: Qt.AlignRight; text: "添加模型"; visible: panel.personal
            objectName: "assistantAddModel"; primary: true; onClicked: panel.edit({})
        }
    }
    ColumnLayout {
        visible: panel.editing
        anchors.fill: parent; anchors.leftMargin: 24; anchors.rightMargin: 24; anchors.bottomMargin: 22
        spacing: 9
        OText { text: "显示名称"; font.weight: Font.Medium }
        Field { id: label; objectName: "assistantModelName"; placeholderText: "选填，默认为模型 ID"; maximumLength: 56 }
        OText { text: "兼容 OpenAI Chat Completions 的接口"; font.weight: Font.Medium }
        Field {
            id: endpoint; objectName: "assistantBase"; placeholderText: "http://127.0.0.1:11434/v1"
            readOnly: !!panel.key
        }
        OText { text: "模型 ID"; font.weight: Font.Medium }
        Field {
            id: modelId; objectName: "assistantModelId"; placeholderText: "服务提供的模型名称"; maximumLength: 128
            readOnly: !!panel.key
        }
        OText { text: "API 密钥"; font.weight: Font.Medium }
        Field {
            id: secret; objectName: "assistantSecret"; echoMode: TextInput.Password
            inputMethodHints: Qt.ImhHiddenText | Qt.ImhNoPredictiveText
            placeholderText: panel.key ? "留空将清除当前密钥" : "本机服务可留空"; maximumLength: 8192
        }
        OText {
            Layout.fillWidth: true; font.pixelSize: 12; color: Theme.muted; wrapMode: Text.Wrap
            text: "仅支持 HTTPS 或本机 HTTP 地址。密钥只保留到退出客户端或切换账号。更换模型或地址时请添加新配置。"
        }
        RowLayout {
            Layout.fillWidth: true
            OButton {
                text: "移除模型"; visible: !!panel.key; textColor: Theme.danger; quiet: true
                onClicked: remove.open()
            }
            Item { Layout.fillWidth: true }
            OButton { text: "取消"; onClicked: panel.close() }
            OButton {
                objectName: "assistantSaveModel"; text: "保存"; primary: true
                reason: !modelId.text.trim() || !endpoint.text.trim() ? "请填写模型 ID 和接口地址" : ""
                onClicked: if (panel.agent.configure(panel.key, label.text, endpoint.text, modelId.text, secret.text)) panel.close()
            }
        }
    }
    OPanel {
        id: remove; title: "移除该模型？"; width: 380; height: 168
        OText { x: 24; text: "会话记录将保留，密钥会从本次运行中移除。" }
        Row {
            anchors.bottom: parent.bottom; anchors.right: parent.right; anchors.margins: 20; spacing: 8
            OButton { text: "取消"; onClicked: remove.close() }
            OButton { text: "移除"; textColor: Theme.danger; onClicked: { panel.agent.removeModel(panel.key); remove.close(); panel.close() } }
        }
    }
}
