import QtQuick
import QtQuick.Controls
import QtQuick.Layouts
import "."

OPanel {
    id: panel
    objectName: "handoffPanel"
    title: "应用与网络接力"
    width: Math.min(parent.width - 32, 590)
    height: Math.min(parent.height - 32, 460)
    readonly property var inbox: backend.handoff
    property string token: ""
    readonly property var entry: inbox.items.find(v => v.id === panel.token) || null

    onEntryChanged: if (!entry) { review.close(); appChooser.close() }
    onClosed: { review.close(); appChooser.close(); token = "" }
    Connections {
        target: backend
        function onDeviceSwitched() { panel.close() }
        function onConnectionChanged() { if (!backend.connected) panel.close() }
    }
    ColumnLayout {
        anchors.fill: parent
        anchors.leftMargin: 24; anchors.rightMargin: 24; anchors.bottomMargin: 18
        spacing: 12
        RowLayout {
            spacing: 16
            OText {
                Layout.fillWidth: true
                font.pixelSize: 13; color: Theme.muted; wrapMode: Text.Wrap
                text: "接收来自 " + backend.deviceName + " 的建议，每条保留 90 秒。\n切换设备、锁定电脑或开启电竞投屏后清空。"
            }
            OSwitch {
                objectName: "enableHandoff"; checked: backend.appRelay
                Accessible.name: "接收接力请求"
                onToggled: backend.setAppRelay(checked)
            }
        }
        ListView {
            id: list
            Layout.fillWidth: true; Layout.fillHeight: true
            clip: true; spacing: 8
            model: panel.visible ? panel.inbox.items : []
            ScrollBar.vertical: ScrollBar {}
            OText {
                visible: !list.count; anchors.centerIn: parent; width: parent.width - 20
                color: Theme.muted; wrapMode: Text.Wrap; horizontalAlignment: Text.AlignHCenter
                text: !backend.appRelay ? "开启后可查看接力请求，操作前会请你确认" :
                    !panel.inbox.available ? "当前连接服务或投屏模式不支持接力" :
                    "暂无请求，接力需要手机系统和应用支持"
            }
            delegate: Rectangle {
                id: row
                required property var modelData
                readonly property string kind: modelData.kind
                width: list.width - 10; height: 86
                radius: 12; color: Theme.panel
                RowLayout {
                    anchors.fill: parent; anchors.margins: 14; spacing: 6
                    ColumnLayout {
                        Layout.fillWidth: true; spacing: 5
                        OText {
                            Layout.fillWidth: true; font.weight: Font.Medium
                            text: row.modelData.title
                        }
                        OText {
                            Layout.fillWidth: true; color: Theme.muted; font.pixelSize: 12
                            text: row.kind === "wifi" ? "临时连接无线网络" :
                                (row.kind === "app" ? "应用投屏  ·  " : "网页  ·  ") + row.modelData.package
                        }
                    }
                    OButton {
                        text: "忽略"; quiet: true; objectName: "ignore-" + row.kind
                        onClicked: panel.inbox.act(row.modelData.id, "dismiss")
                    }
                    OButton {
                        text: row.kind === "app" ? "查看应用" : "查看请求"
                        primary: true; objectName: "inspect-" + row.kind
                        onClicked: {
                            const key = row.modelData.id
                            panel.token = key
                            if (row.kind === "app") {
                                if (panel.inbox.act(key, "choose")) appChooser.open()
                            } else if (panel.entry) review.open()
                        }
                    }
                }
            }
        }
        OText {
            Layout.fillWidth: true; color: Theme.muted; font.pixelSize: 12; wrapMode: Text.Wrap
            text: "仅在信任来源时继续。接力不会自动打开网页、启动应用或切换网络。"
        }
    }

    CastApps {
        id: appChooser
        suggestedApp: panel.entry ? panel.entry.package : ""
    }
    OPanel {
        id: review
        readonly property bool wifi: !!panel.entry && panel.entry.kind === "wifi"
        title: wifi ? "临时连接此网络？" : "用浏览器打开手机网页？"
        width: Math.min(512, parent.width - 32)
        height: Math.min(parent.height - 24, 104 + details.implicitHeight)
        ColumnLayout {
            id: details
            anchors.fill: parent; anchors.leftMargin: 26; anchors.rightMargin: 26; anchors.bottomMargin: 20
            spacing: 14
            OText {
                objectName: "handoffSite"
                Layout.fillWidth: true; font.pixelSize: 16; font.weight: Font.Medium
                wrapMode: Text.WrapAnywhere; elide: Text.ElideNone
                text: panel.entry ? panel.entry.title : ""
            }
            OText {
                Layout.fillWidth: true; color: Theme.muted; wrapMode: Text.Wrap
                text: review.wifi ?
                    "可能断开当前网络和手机连接，并消耗移动流量。仅匹配同名的 WPA2 或 WPA3 个人网络，无法区分冒用相同名称的热点。断开后将移除临时网络配置。" :
                    "上方显示目标网站，不含路径和参数。完整链接将交给系统选择的浏览器，网站可能重定向到其他页面。" +
                    (panel.entry && panel.entry.title.startsWith("http:") ? "\n此网站使用未加密的 HTTP。" : "")
            }
            RowLayout {
                Layout.alignment: Qt.AlignRight
                OButton { text: "取消"; onClicked: review.close() }
                OButton {
                    objectName: "handoffConfirm"; primary: true; enabled: !!panel.entry
                    text: review.wifi ? "仅连接本次" : "选择浏览器"
                    onClicked: {
                        panel.inbox.act(panel.token, review.wifi ? "join" : "open")
                        review.close()
                    }
                }
            }
        }
    }
}
