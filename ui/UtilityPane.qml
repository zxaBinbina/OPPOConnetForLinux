import QtQuick
import QtQuick.Controls
import QtQuick.Layouts
import "."

Item {
    id: pane
    property string page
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
        NotificationList {
            Layout.fillWidth: true; Layout.fillHeight: true
            visible: pane.page === "notifications"
        }
        RowLayout {
            Layout.fillWidth: true; visible: pane.page === "clipboard"
            OText {
                text: !backend.clipboardOn ? "剪贴板同步已关闭，仅复制到本机"
                    : backend.devices[0]?.switches?.clipboard === false ? "设备未开启同步，请在内容同步中请求开启"
                    : backend.richClipboard && backend.devices[0]?.switches?.html === false
                    ? "当前设备仅支持同步纯文字" : "电脑解锁时与当前设备同步复制的文字"
                wrapMode: Text.Wrap
                Layout.fillWidth: true; color: Theme.muted
            }
            OText { text: "保留文字格式" }
            OSwitch {
                checked: backend.richClipboard; enabled: backend.clipboardOn
                Accessible.name: "保留文字格式"; onClicked: backend.setRichClipboard(checked)
            }
        }
        ScrollView {
            visible: pane.page === "clipboard"
            Layout.fillHeight: true; Layout.fillWidth: true
            TextArea {
                id: clipboardInput
                textFormat: TextEdit.PlainText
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
}
