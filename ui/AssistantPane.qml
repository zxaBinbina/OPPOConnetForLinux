import QtQuick
import QtQuick.Controls
import QtQuick.Layouts
import "."

Item {
    id: pane
    required property var preferences
    required property int sidebarWidth
    readonly property var chat: backend.assistantWeb
    readonly property var agent: backend.assistant
    property bool workspace: false
    property bool gateway: false
    signal openSettings()
    Component.onDestruction: if (chat) chat.close()
    Component.onCompleted: {
        gateway = backend.assistantGateway.connected
        workspace = !gateway && (agent.busy || !!agent.current || agent.attachments.length > 0)
    }
    Connections {
        target: pane.agent
        function onClosed() { pane.workspace = false }
    }
    function activate(lane) {
        if (agent.activate(lane)) workspace = true
    }

    Loader {
        anchors.fill: parent; anchors.margins: 16
        active: pane.gateway
        visible: active
        sourceComponent: AssistantGateway { onBack: pane.gateway = false }
    }
    Loader {
        anchors.fill: parent; anchors.margins: 16
        active: pane.workspace
        visible: active
        sourceComponent: AssistantWorkspace {
            onBack: pane.workspace = false
            onSettings: pane.openSettings()
        }
    }

    ColumnLayout {
        visible: !pane.workspace && !pane.gateway
        anchors.fill: parent; anchors.margins: 16; spacing: 10
        RowLayout {
            Layout.fillWidth: true
            OText { text: "小布助手"; font.pixelSize: 20; font.weight: Font.DemiBold }
            Item { Layout.fillWidth: true }
            OButton {
                objectName: "assistantGateway"; text: "本机网关"; quiet: true
                reason: backend.assistantGateway.available ? "" : "缺少 QtWebSockets 组件"
                onClicked: { pane.chat.close(); pane.gateway = true }
            }
            OButton {
                visible: pane.chat.active; hint: "重新加载"; artwork: Theme.icon("refresh"); quiet: true
                onClicked: web.item?.load()
            }
            OButton { visible: pane.chat.active; text: "关闭网页"; onClicked: pane.chat.close() }
            OButton { objectName: "assistantSettings"; hint: "小布助手设置"; quiet: true
                artwork: Theme.icon("sidebar_settings"); onClicked: pane.openSettings() }
        }
        Rectangle {
            visible: !pane.chat.active
            Layout.fillWidth: true; Layout.fillHeight: true
            radius: 20; color: Theme.card
            Column {
                width: Math.min(parent.width - 56, 468)
                anchors.centerIn: parent; spacing: 18
                Image {
                    source: officialAssets + "sidebar_little_cloth.png"
                    anchors.horizontalCenter: parent.horizontalCenter; width: 56; height: 56; mipmap: true
                }
                OText {
                    text: "你好，我是小布"; font.pixelSize: 26; font.weight: Font.DemiBold
                    width: parent.width; horizontalAlignment: Text.AlignHCenter
                }
                OText {
                    color: Theme.muted; width: parent.width; wrapMode: Text.Wrap; lineHeight: 1.45
                    horizontalAlignment: Text.AlignHCenter
                    text: backend.accountLoggedIn ? "使用当前 OPPO 账号打开官方聊天页，提问、写作或整理思路。服务范围由小布助手决定。"
                        : "登录 OPPO 账号后可打开小布助手的官方聊天页。"
                }
                Row {
                    anchors.horizontalCenter: parent.horizontalCenter; spacing: 12
                    OButton {
                        objectName: "assistantOpenWeb"
                        text: backend.accountLoggedIn ? "打开小布助手" : "登录 OPPO 账号"
                        primary: true; implicitHeight: 40
                        onClicked: pane.chat.start()
                    }
                    OButton {
                        objectName: "assistantNext"
                        text: "小布 Next"; implicitHeight: 40
                        onClicked: pane.activate("next")
                    }
                }
                Rectangle { width: parent.width; height: 1; color: Theme.line }
                RowLayout {
                    width: parent.width; spacing: 16
                    OText {
                        Layout.fillWidth: true; wrapMode: Text.Wrap; color: Theme.muted; font.pixelSize: 13
                        text: "使用自己的模型处理文档和图片，可直接连接本机服务。会话保存在这台电脑。"
                    }
                    OButton {
                        objectName: "assistantPersonal"; text: "个人模型"
                        onClicked: pane.activate("personal")
                    }
                }
            }
        }
        Loader {
            id: web
            Layout.fillWidth: true; Layout.fillHeight: true
            active: pane.chat.active && backend.accountLoggedIn
            visible: active
            source: "AssistantChat.qml"
            onLoaded: item.sidebar = Qt.binding(() => pane.sidebarWidth)
        }
    }
}
