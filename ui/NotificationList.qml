import QtQuick
import QtQuick.Layouts
import QtQuick.Controls
import "."

ListView {
    id: list
    objectName: "notificationList"
    model: visible ? backend.notifications : []
    clip: true; spacing: 10
    ScrollBar.vertical: ScrollBar {}
    onVisibleChanged: if (!visible) confirm.close()

    OText {
        anchors.centerIn: parent; visible: !list.count; color: Theme.muted
        text: !backend.connected ? "连接设备后可查看通知" :
              !backend.notificationsOn ? "已关闭通知同步" :
              backend.noticesPaused ? "共享电脑屏幕时已隐藏手机通知" : "暂无手机通知"
    }

    delegate: Rectangle {
        id: card
        required property int index
        required property var modelData
        readonly property var entry: modelData
        readonly property bool common: entry.kind === "common"
        readonly property bool call: entry.kind === "call"
        width: list.width - 9; height: row.implicitHeight + 28
        color: Theme.card; radius: 16
        Column {
            id: row
            x: 18; y: 14; width: parent.width - 36; spacing: 8
            RowLayout {
                width: parent.width; spacing: 10
                OText {
                    Layout.fillWidth: true
                    text: card.entry.app + (card.entry.title ? "  ·  " + card.entry.title : "")
                    font.weight: Font.DemiBold; font.pixelSize: 15
                }
                OText {
                    visible: card.entry.acted; font.pixelSize: 12
                    color: Theme.muted; text: "已提交操作"
                }
                OButton {
                    objectName: "noticeClose-" + card.index
                    visible: !!card.entry.token
                    artwork: Theme.icon("close-line"); implicitHeight: 26; quiet: true; iconSize: 14
                    hint: "仅在电脑上关闭"; onClicked: backend.notificationAction(card.entry.token, "close", "")
                }
            }
            OText {
                text: card.entry.hidden ? "通知内容已隐藏" : card.entry.body
                color: Theme.muted; width: parent.width; wrapMode: Text.Wrap; lineHeight: 1.35
            }
            Flow {
                width: parent.width; spacing: 6
                visible: !!card.entry.token && !card.entry.acted
                OButton {
                    objectName: "noticeCopy-" + card.index
                    visible: card.entry.copy; text: "复制验证码"; primary: true
                    onClicked: backend.notificationAction(card.entry.token, "copy", "")
                }
                OButton {
                    objectName: "noticeSms-" + card.index
                    visible: card.entry.templates.length > 0; text: "短信回复"
                    onClicked: confirm.show(card.entry, "sms")
                }
                OButton {
                    objectName: "noticeDecline-" + card.index
                    visible: card.entry.decline; text: "挂断"; textColor: Theme.danger
                    onClicked: confirm.show(card.entry, "decline")
                }
                OButton {
                    objectName: "noticeReply-" + card.index
                    visible: card.entry.reply; text: "回复"; primary: true
                    onClicked: confirm.show(card.entry, "reply")
                }
                Repeater {
                    model: card.entry.buttons
                    OButton {
                        required property int index
                        required property var modelData
                        objectName: "noticeAction-" + card.index + "-" + index
                        text: modelData.label.length > 16 ? modelData.label.slice(0, 15) + "…" : modelData.label
                        hint: modelData.label
                        onClicked: confirm.show(card.entry, "button", modelData)
                    }
                }
                OButton {
                    objectName: "noticeOpen-" + card.index
                    visible: card.entry.open; text: "在手机上打开"; quiet: true
                    onClicked: backend.notificationAction(card.entry.token, "open", "")
                }
                OButton {
                    objectName: "noticeDismiss-" + card.index
                    visible: card.entry.dismiss; text: "同步关闭"; quiet: true
                    hint: "同时清除手机上的通知"
                    onClicked: backend.notificationAction(card.entry.token, "dismiss", "")
                }
            }
        }
    }
    OPanel {
        id: confirm
        property var entry: ({})
        property string operation: ""
        property var button: ({})
        readonly property bool sms: operation === "sms"
        readonly property bool reply: operation === "reply"
        readonly property bool decline: operation === "decline"
        property int chosen: -1
        function show(item, op, option) {
            entry = item; operation = op; button = option || {}
            chosen = -1; message.clear(); open()
        }
        function send() {
            const value = sms ? String(chosen) : reply ? message.text : button.id || ""
            backend.notificationAction(entry.token, operation, value)
            close()
        }
        onOpened: if (reply) message.forceActiveFocus()
        onClosed: { entry = ({}); message.clear(); chosen = -1 }
        Connections {
            target: backend
            function onNotificationsChanged() {
                if (confirm.visible && !backend.notifications.some(n =>
                        n.token === confirm.entry.token && !n.hidden && !n.acted)) confirm.close()
            }
            function onConnectionChanged() { if (!backend.connected) confirm.close() }
        }
        title: sms ? "选择短信回复" : reply ? "回复手机通知" : decline ? "挂断来电？" : "确认手机操作"
        width: Math.min(476, parent.width - 32)
        height: sms ? Math.min(parent.height - 36, Math.max(322, Math.min(510, choices.contentHeight + 210)))
                    : reply ? 246 : 228
        ColumnLayout {
            anchors.fill: parent; anchors.leftMargin: 22; anchors.rightMargin: 22; anchors.bottomMargin: 20
            spacing: 10
            OText {
                Layout.fillWidth: true; wrapMode: Text.Wrap; maximumLineCount: 2
                text: [confirm.entry.app, confirm.entry.title].filter(v => !!v).join("  ·  ")
                font.weight: Font.Medium
            }
            OText {
                Layout.fillWidth: true; wrapMode: Text.Wrap; color: Theme.muted
                text: confirm.sms ? "将通过手机发送所选短信，可能产生短信费用。"
                      : confirm.decline ? "电脑会请求手机结束当前来电。"
                      : confirm.reply ? "将通过手机上的应用发送。"
                      : "将在手机上执行「" + (confirm.button.label || "") + "」"
            }
            ListView {
                id: choices
                Layout.fillHeight: true; Layout.fillWidth: true; visible: confirm.sms; clip: true; spacing: 6
                model: confirm.entry.templates || []
                ScrollBar.vertical: ScrollBar {}
                delegate: Rectangle {
                    id: option
                    required property int index
                    required property string modelData
                    width: choices.width - 8; height: Math.max(48, optionText.implicitHeight + 20)
                    radius: 10; color: Theme.panel
                    border.color: confirm.chosen === index ? Theme.blue : "transparent"
                    OText {
                        id: optionText; x: 12; width: parent.width - 24; anchors.verticalCenter: parent.verticalCenter
                        wrapMode: Text.Wrap; text: option.modelData
                    }
                    OButton {
                        objectName: "noticeTemplate-" + option.index
                        hint: option.modelData; anchors.fill: parent; quiet: true
                        onClicked: confirm.chosen = option.index
                    }
                }
            }
            TextField {
                id: message; objectName: "noticeReplyInput"
                visible: confirm.reply; Layout.fillWidth: true; Layout.preferredHeight: 42
                leftPadding: 10; rightPadding: 10; color: Theme.ink; placeholderText: "输入回复内容"
                font.family: appFont; maximumLength: 1000
                background: Rectangle { radius: 10; color: Theme.panel; border.color: message.activeFocus ? Theme.blue : Theme.line }
            }
            Item { Layout.fillHeight: true; visible: !confirm.sms }
            RowLayout {
                Layout.fillWidth: true
                Item { Layout.fillWidth: true }
                OButton { text: "取消"; onClicked: confirm.close() }
                OButton {
                    objectName: "noticeConfirm"
                    text: confirm.sms ? "发送短信" : confirm.reply ? "发送" : confirm.decline ? "挂断" : "确认"
                    primary: !confirm.decline; textColor: confirm.decline ? Theme.danger : "white"
                    reason: confirm.sms && confirm.chosen < 0 ? "请选择手机提供的短信模板" :
                            confirm.reply && !message.text.trim() ? "请输入回复内容" : ""
                    onClicked: confirm.send()
                }
            }
        }
    }
}
