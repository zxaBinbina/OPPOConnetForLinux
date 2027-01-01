import QtQuick
import QtQuick.Controls
import QtQuick.Layouts
import "."

Item {
    id: pane
    property string page
    property int replyId: 0
    signal back()
    signal logout()
    ColumnLayout {
        anchors.fill: parent
        spacing: 16
        RowLayout {
            Layout.fillWidth: true
            OButton { artwork: "arrowLeft.svg"; hint: "返回设备管理"; quiet: true; onClicked: pane.back() }
            OText {
                text: ({notifications:"手机通知", clipboard:"剪贴板同步", logs:"运行日志", account:"OPPO 账号"})[pane.page] || ""
                font.pixelSize: 20; font.weight: Font.DemiBold; Layout.fillWidth: true
            }
            OSwitch {
                visible: pane.page === "notifications"
                checked: backend.notificationsOn
                Accessible.name: "通知同步"
                onToggled: backend.setPreferences(backend.clipboardOn, checked, backend.hideDetails)
            }
            OSwitch {
                visible: pane.page === "clipboard"
                checked: backend.clipboardOn
                Accessible.name: "剪贴板同步"
                onToggled: backend.setPreferences(checked, backend.notificationsOn, backend.hideDetails)
            }
        }
        ListView {
            visible: pane.page === "notifications"
            Layout.fillHeight: true; Layout.fillWidth: true
            clip: true
            spacing: 10
            model: backend.notifications
            delegate: Rectangle {
                required property var modelData
                width: ListView.view.width
                height: row.height + 32
                color: Theme.card; radius: 16
                Column {
                    id: row
                    x: 18; y: 16
                    width: parent.width - 36; spacing: 6
                    OText { text: modelData.app + (backend.hideDetails ? "" : "  ·  " + modelData.title); width: parent.width; font.weight: Font.Medium }
                    OText { visible: !backend.hideDetails; text: modelData.body; color: Theme.muted; width: parent.width; wrapMode: Text.Wrap }
                    Row {
                        OButton { text: "关闭"; quiet: true; onClicked: backend.dismiss(modelData.id) }
                        OButton { text: "回复"; quiet: true; onClicked: { pane.replyId = modelData.id; reply.open() } }
                    }
                }
            }
            OText { anchors.centerIn: parent; visible: !parent.count; text: "暂无手机通知"; color: Theme.muted }
        }
        OText { text: "复制后即可在手机上粘贴"; visible: pane.page === "clipboard"; color: Theme.muted }
        ScrollView {
            visible: pane.page === "clipboard"
            Layout.fillHeight: true; Layout.fillWidth: true
            TextArea {
                id: clipboardInput
                placeholderText: "输入要复制的文字"; wrapMode: TextArea.Wrap; padding: 20
                background: Rectangle { color: Theme.card; radius: 14 }
            }
        }
        OButton { text: "复制到剪贴板"; primary: true; visible: pane.page === "clipboard"; onClicked: backend.copy(clipboardInput.text) }
        ScrollView {
            visible: pane.page === "logs"
            Layout.fillHeight: true; Layout.fillWidth: true
            TextArea {
                readOnly: true; text: backend.logs; textFormat: TextEdit.PlainText
                wrapMode: TextArea.Wrap; font.family: "monospace"; font.pixelSize: 11
                background: Rectangle { radius: 12; color: Theme.card }
            }
        }
        Column {
            visible: pane.page === "account"
            Layout.fillHeight: true; spacing: 16
            OText { text: backend.accountLoggedIn ? backend.accountName : "尚未登录"; font.pixelSize: 18 }
            OText { text: backend.accountCountry ? "账号区域  " + backend.accountCountry : "使用 OPPO / 欢太账号登录"; color: Theme.muted }
            Row {
                spacing: 10
                OButton { text: backend.accountLoggedIn ? "切换账号" : "登录账号"; primary: true; onClicked: backend.openAccountLogin() }
                OButton { text: "打开云便签"; visible: backend.accountLoggedIn; onClicked: backend.openNotes() }
                OButton { text: "退出账号"; visible: backend.accountLoggedIn; onClicked: pane.logout() }
            }
        }
    }
    OPanel {
        id: reply
        title: "回复手机通知"
        width: 420; height: 192
        onOpened: { replyInput.clear(); replyInput.forceActiveFocus() }
        TextField { id: replyInput; x: 22; width: parent.width - 44; placeholderText: "输入回复内容" }
        Row {
            anchors.right: parent.right; anchors.bottom: parent.bottom; anchors.margins: 20; spacing: 10
            OButton { text: "取消"; onClicked: reply.close() }
            OButton { text: "回复"; primary: true; enabled: replyInput.text.trim() !== ""; onClicked: { backend.reply(pane.replyId, replyInput.text); reply.close() } }
        }
    }
}
