import QtQuick
import QtQuick.Layouts
import "."

OPanel {
    id: panel
    objectName: "syncPanel"
    title: "内容同步"
    width: 452
    height: 352
    signal settings()
    signal showNewFiles()
    signal navigate(string value)
    Column {
        x: 16; width: parent.width - 32
        Repeater {
            model: [
                {label: "通知同步", info: "实时接收来自手机的通知", icon: "notifi_sync", route: "notifications"},
                {label: "新增文件提醒", info: "手机新增文件时，电脑将收到提醒", icon: "file_sync", route: "new"},
                {label: "剪贴板同步", info: "剪贴板复制的文字将在电脑和手机间自动同步", icon: "clipboard_sync", route: "clipboard"}
            ]
            delegate: OButton {
                id: row
                required property var modelData
                objectName: "sync-" + modelData.route
                width: parent.width; height: 74
                quiet: true
                text: modelData.label
                hint: modelData.route === "new" ? "查看新增文件提醒" : modelData.route === "clipboard" ? "打开剪贴板" : "查看手机通知"
                contentItem: RowLayout {
                    opacity: row.enabled ? 1 : 0.4
                    spacing: 12
                    Image { Layout.leftMargin: 8; source: officialAssets + row.modelData.icon + ".svg"; sourceSize: Qt.size(52, 52); Layout.preferredWidth: 26; Layout.preferredHeight: 26 }
                    ColumnLayout {
                        spacing: 4
                        Layout.fillWidth: true
                        OText { text: row.text; font.weight: Font.Medium; font.pixelSize: 16 }
                        OText { text: row.modelData.info; color: Theme.muted; font.pixelSize: 12; Layout.fillWidth: true; wrapMode: Text.Wrap }
                    }
                    OText {
                        text: row.modelData.route === "new" && backend.incomingFiles.items.length
                               ? backend.incomingFiles.items.length + " 条提醒"
                               : (row.modelData.route === "new" ? backend.fileReminders :
                               row.modelData.route === "clipboard" ? backend.clipboardOn : backend.notificationsOn)
                               ? "已开启" : "电脑端未开启"
                        font.pixelSize: 12; color: Theme.muted
                    }
                    Image { source: Qt.resolvedUrl(officialAssets + Theme.icon("arrow-right")); Layout.preferredWidth: 14; Layout.preferredHeight: 14; Layout.rightMargin: 8 }
                }
                onClicked: {
                    if (modelData.route !== "new") panel.navigate(modelData.route)
                    else if (backend.incomingFiles.items.length) panel.showNewFiles()
                    else panel.settings()
                }
            }
        }
        OButton {
            objectName: "syncSettings"
            text: "前往设置管理内容同步"
            textColor: Theme.blue; quiet: true
            anchors.horizontalCenter: parent.horizontalCenter
            onClicked: panel.settings()
        }
    }
}
