import QtQuick
import QtQuick.Controls
import QtQuick.Layouts
import "."

Item {
    id: pane
    required property var preferences
    required property int sidebarWidth
    readonly property var chat: backend.assistantWeb
    signal openSettings()
    Component.onDestruction: if (chat) chat.close()

    ColumnLayout {
        anchors.fill: parent; anchors.margins: 16; spacing: 10
        RowLayout {
            Layout.fillWidth: true
            OText { text: "小布助手"; font.pixelSize: 20; font.weight: Font.DemiBold }
            Item { Layout.fillWidth: true }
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
                width: Math.min(parent.width - 56, 426)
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
                OButton {
                    objectName: "assistantOpenWeb"
                    anchors.horizontalCenter: parent.horizontalCenter
                    text: backend.accountLoggedIn ? "打开小布助手" : "登录 OPPO 账号"
                    primary: true; implicitHeight: 40
                    onClicked: pane.chat.start()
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
