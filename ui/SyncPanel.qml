import QtQuick
import QtQuick.Layouts
import "."

OPanel {
    id: panel
    objectName: "syncPanel"
    title: "内容同步"
    width: 524
    height: 426
    signal settings()
    signal showNewFiles()
    signal showHandoff()
    signal navigate(string value)
    Column {
        x: 16; width: parent.width - 32
        Repeater {
            model: [
                {label: "通知同步", info: "实时接收来自手机的通知", icon: "notifi_sync", route: "notifications"},
                {label: "新增文件提醒", info: "手机新增文件时，电脑将收到提醒", icon: "file_sync", route: "new"},
                {label: "剪贴板同步", info: "剪贴板复制的文字将在电脑和手机间自动同步", icon: "clipboard_sync", route: "clipboard"},
                {label: "应用与网络接力", info: "查看手机发来的应用、网页和热点", icon: "app_relay", route: "handoff"}
            ]
            delegate: OButton {
                id: row
                required property var modelData
                readonly property string feature: modelData.route
                readonly property bool localOn: feature === "handoff" ? backend.appRelay : feature === "new"
                    ? backend.fileReminders : feature === "clipboard" ? backend.clipboardOn : backend.notificationsOn
                readonly property bool canRequest: backend.phoneSync.available.includes(feature)
                readonly property bool waiting: backend.phoneSync.pending === feature
                readonly property bool unsupported: feature === "notifications" && backend.devices[0]?.switches?.interactive === false
                objectName: "sync-" + modelData.route
                reason: unsupported ? "当前设备不支持通知同步" : ""
                width: parent.width; height: 74
                quiet: true
                text: modelData.label
                hint: modelData.route === "handoff" ? "查看接力请求" : modelData.route === "new" ? "查看新增文件提醒" : modelData.route === "clipboard" ? "打开剪贴板" : "查看手机通知"
                contentItem: RowLayout {
                    opacity: row.enabled ? 1 : 0.4
                    spacing: 12
                    Image { Layout.leftMargin: 8; source: officialAssets + row.modelData.icon + ".svg"; sourceSize: Qt.size(52, 52); Layout.preferredWidth: 26; Layout.preferredHeight: 26 }
                    ColumnLayout {
                        spacing: 4
                        Layout.fillWidth: true
                        OText {
                            objectName: "phoneSwitch-" + row.modelData.route
                            readonly property var state: backend.devices[0]?.switches?.[row.modelData.route]
                            text: row.text + (row.unsupported ? " · 设备不支持" :
                                state === undefined ? "" : state ? " · 设备已开启" : " · 设备未开启")
                            font.weight: Font.Medium; font.pixelSize: 15
                        }
                        OText { text: row.modelData.info; color: Theme.muted; font.pixelSize: 12; Layout.fillWidth: true; wrapMode: Text.Wrap }
                    }
                    OText {
                        visible: !row.unsupported && row.localOn && !row.canRequest
                        text: row.modelData.route === "handoff" ? (backend.handoff.items.length
                               ? backend.handoff.items.length + " 条待处理" : backend.appRelay ? "电脑端已开启" : "电脑端未开启")
                               : row.modelData.route === "new" && backend.incomingFiles.items.length
                               ? backend.incomingFiles.items.length + " 条提醒"
                               : (row.modelData.route === "new" ? backend.fileReminders :
                               row.modelData.route === "clipboard" ? backend.clipboardOn : backend.notificationsOn)
                               ? "电脑端已开启" : "电脑端未开启"
                        font.pixelSize: 12; color: Theme.muted
                    }
                    OButton {
                        objectName: "enableSync-" + row.feature
                        visible: !row.unsupported && (!row.localOn || row.canRequest)
                        text: !row.localOn ? "开启电脑端" : row.waiting ? "等待设备确认" : "请求设备开启"
                        textColor: Theme.blue
                        font.pixelSize: 13
                        implicitWidth: 110
                        reason: row.localOn && backend.phoneSync.pending ? "请先在设备上确认" : ""
                        hint: row.localOn ? "在当前设备上显示开启确认" : "仅开启电脑端的" + row.text
                        onClicked: {
                            if (row.localOn) backend.phoneSync.request(row.feature)
                            else if (row.feature === "handoff") backend.setAppRelay(true)
                            else if (row.feature === "new") backend.setFileReminders(true)
                            else backend.setPreferences(backend.clipboardOn || row.feature === "clipboard",
                                backend.notificationsOn || row.feature === "notifications", backend.hideDetails)
                        }
                    }
                    Image { source: Qt.resolvedUrl(officialAssets + Theme.icon("arrow-right")); Layout.preferredWidth: 14; Layout.preferredHeight: 14; Layout.rightMargin: 8 }
                }
                onClicked: {
                    if (modelData.route === "handoff") panel.showHandoff()
                    else if (modelData.route !== "new") panel.navigate(modelData.route)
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
