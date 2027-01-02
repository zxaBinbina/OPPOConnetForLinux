import QtQuick
import QtQuick.Controls
import "."

Item {
    id: page
    signal navigate(string value)
    signal addDevice()
    signal searchNearby()
    signal sync()
    signal help()
    signal support()
    signal deviceAction(int index, string action, string name)
    readonly property bool history: backend.connected || backend.hasPaired
    readonly property bool wide: Window.width >= 1080
    readonly property bool multi: backend.devices.length > 1
    readonly property string busyReason: backend.connecting ? "正在连接设备，请稍候"
        : backend.connected && !backend.multiDevice ? "请更新连接服务后使用多设备功能" : ""

    WelcomePane {
        anchors.fill: parent
        visible: !page.history
        onConnectManually: page.addDevice()
        onSearchNearby: page.searchNearby()
        onHelp: page.help()
        onSupport: page.support()
    }
    Item {
        id: history
        visible: page.history
        width: Math.min(page.width - (page.wide ? 64 : 32), 1228)
        height: Math.min(page.height, 1016)
        anchors.horizontalCenter: parent.horizontalCenter
        OText {
            text: backend.accountLoggedIn ? "欢迎回来 " + backend.accountName : "开始你的自在互联体验吧"
            height: 60
            width: parent.width - 50
            font.pixelSize: page.wide ? 32 : 24
            font.weight: Font.DemiBold
        }
        OButton {
            anchors.right: parent.right
            artwork: Theme.icon("help")
            glass: true; hint: "连接帮助"
            onClicked: page.help()
        }
        Item {
            id: tools
            y: Window.height >= 900 ? 254 : Window.height >= 710 ? 160 : 140
            width: parent.width
            height: page.wide ? 58 : 38
            Column {
                anchors.verticalCenter: parent.verticalCenter
                spacing: 2
                Row {
                    spacing: 4
                    OText { text: "连接设备"; font.pixelSize: page.wide ? 16 : 14; font.weight: Font.DemiBold }
                    OButton {
                        objectName: "refreshDevices"
                        artwork: Theme.icon("refresh"); quiet: true; hint: "刷新"
                        iconSize: page.wide ? 18 : 14
                        implicitHeight: 20
                        onClicked: {
                            backend.refreshDevices()
                            if (backend.running) page.searchNearby()
                        }
                    }
                }
                OText {
                    text: backend.onlineCount > 1 ? "已连接 " + backend.onlineCount + " 台设备，内容同步和投屏使用当前设备"
                        : "在同一 WLAN 下，本机可自动连接相同账号的手机/平板"
                    font.pixelSize: page.wide ? 14 : 12
                    color: Theme.muted
                    ToolTip.visible: hover.hovered
                    ToolTip.text: backend.autoConnectHint
                    HoverHandler { id: hover }
                }
            }
            OButton {
                anchors.right: parent.right
                anchors.verticalCenter: parent.verticalCenter
                objectName: "addDevice"
                text: "添加新设备"
                reason: page.busyReason
                artwork: Theme.icon("adjunction")
                textColor: Theme.blue
                font.pixelSize: page.wide ? 16 : 14
                quiet: true
                onClicked: page.addDevice()
            }
        }
        ListView {
            id: list
            anchors.top: tools.bottom
            anchors.topMargin: 16
            anchors.bottom: parent.bottom
            anchors.bottomMargin: 16
            width: parent.width
            orientation: ListView.Horizontal
            boundsBehavior: Flickable.StopAtBounds
            clip: true
            spacing: 8
            model: backend.devices
            ScrollBar.horizontal: ScrollBar {}
            delegate: Rectangle {
                id: card
                required property var modelData
                required property int index
                readonly property bool online: modelData.connected
                readonly property bool selected: online && index === 0
                width: page.multi ? Math.floor((list.width - 8) / 2) : list.width
                height: list.height
                color: Theme.card
                radius: page.multi ? 20 : 16
                Item {
                    id: phoneArtwork
                    width: page.multi ? card.width : Math.min(500, card.width * 0.4)
                    height: page.multi ? (card.height - 98) * 0.67 : card.height
                    PhoneVisual {
                        anchors.centerIn: parent
                        anchors.verticalCenterOffset: page.multi ? 5 : -6
                        online: card.online
                        tablet: !!card.modelData.tablet
                        width: tablet ? Math.min(parent.width * 0.8, parent.height * 1.05, 300)
                            : Math.min((parent.height - 28) * 114 / 253, page.multi ? (page.wide ? 65 : 49)
                            : Window.width >= 1440 && Window.height >= 800 ? 169 : page.wide || Window.height >= 640 ? 114 : 86)
                    }
                }
                Column {
                    x: page.multi ? 20 : phoneArtwork.width + (page.wide ? 64 : 40)
                    width: card.width - x - (page.multi ? 20 : 64)
                    y: page.multi ? phoneArtwork.height + (card.height - phoneArtwork.height - 98 - height) / 2 :
                        (card.height - (card.online ? 98 : 0) - height) / 2
                    spacing: 8
                    OText {
                        width: parent.width
                        text: card.modelData.name
                        font.weight: Font.DemiBold
                        font.pixelSize: page.multi ? 18 : 28
                        horizontalAlignment: page.multi ? Text.AlignHCenter : Text.AlignLeft
                        ToolTip.visible: truncated && nameHover.hovered
                        ToolTip.text: text
                        HoverHandler { id: nameHover }
                    }
                    Rectangle {
                        x: page.multi ? (parent.width - width) / 2 : 0
                        width: tag.implicitWidth + 20
                        height: 22; radius: 4
                        color: card.online ? "#1a32b049" : Theme.faint
                        Rectangle {
                            x: 6; y: 9; width: 4; height: 4; radius: 2
                            color: card.online ? "#55ba3a" : "gray"
                        }
                        OText {
                            id: tag
                            x: 14; height: parent.height
                            objectName: "deviceStatus-" + card.index
                            text: (card.selected ? (backend.onlineCount > 1 ? "当前设备" : "已连接") +
                                (backend.transport === "usb" ? " · USB" : "") : card.online ? "已连接" : "最近连接")
                                + (card.online && card.modelData.level !== undefined ?
                                    " · " + (card.modelData.charging ? "充电中 " : "") + card.modelData.level + "%" : "")
                            font.pixelSize: 12
                            color: card.online ? "#32ac45" : Theme.ink
                        }
                    }
                    OButton {
                        visible: !card.online && !page.multi
                        objectName: "reconnect"
                        text: "发起连接"; primary: true; implicitWidth: 180
                        reason: page.busyReason || (backend.running ? "" : "请先启动连接服务")
                        onClicked: backend.connectDevice(card.index)
                    }
                }
                OButton {
                    anchors.bottom: parent.bottom
                    anchors.bottomMargin: 30
                    anchors.horizontalCenter: parent.horizontalCenter
                    objectName: "useDevice-" + card.index
                    visible: !card.selected && page.multi
                    text: card.online ? "切换到此设备" : "发起连接"; primary: true; implicitWidth: 180
                    reason: !backend.running ? "请先启动连接服务" : card.online
                        ? (backend.castActive || backend.expandActive || backend.keyMouse.running ? "请先结束投屏或屏幕协同" : "") : page.busyReason
                    onClicked: backend.connectDevice(card.index)
                }
                Row {
                    anchors.right: parent.right
                    anchors.rightMargin: 4
                    y: 4
                    OButton {
                        objectName: card.selected ? "disconnect" : "disconnect-" + card.index
                        visible: card.online
                        artwork: Theme.icon("device_disconnected"); hint: "断开连接"; quiet: true
                        onClicked: page.deviceAction(card.index, "disconnect", card.modelData.name)
                    }
                    OButton {
                        objectName: "moreDevice-" + card.index
                        artwork: Theme.icon("remove_connected_devices"); hint: "更多"; quiet: true
                        onClicked: menu.open()
                        OMenu {
                            id: menu
                            x: parent.width - width; y: parent.height
                            entries: (card.online ? [{key: "disconnect", label: "断开连接"}] : []).concat(
                                [{key: "delete", label: "删除设备", danger: true, reason: card.online ? "请先断开此设备"
                                    : !backend.multiDevice ? "请启动新版连接服务" : page.busyReason}])
                            onPicked: key => page.deviceAction(card.index, key === "delete" ? "forget" : key, card.modelData.name)
                        }
                    }
                }
                Row {
                    visible: card.selected
                    x: page.multi ? 12 : phoneArtwork.width + 16
                    width: card.width - x - 16
                    height: 98
                    anchors.bottom: parent.bottom
                    Repeater {
                        model: [{name: "文件管理", icon: "file_management", route: "files"},
                                {name: card.modelData.tablet ? "平板投屏" : "手机投屏", icon: "screen_mirroring", route: "mirror"},
                                {name: "屏幕协同", icon: "screen_collaboration", route: "extend"},
                                {name: "内容同步", icon: "content_synchronization", route: "sync"}]
                        delegate: AbstractButton {
                            id: shortcut
                            required property var modelData
                            objectName: "card-" + modelData.route
                            width: parent.width / 4; height: 82
                            text: modelData.name
                            hoverEnabled: true
                            HoverHandler { cursorShape: Qt.PointingHandCursor }
                            contentItem: Column {
                                topPadding: 16
                                spacing: 8
                                Rectangle {
                                    anchors.horizontalCenter: parent.horizontalCenter
                                    width: 44; height: 44; radius: 22
                                    color: shortcut.hovered || shortcut.visualFocus ? Theme.selected : Theme.faint
                                    Image {
                                        anchors.centerIn: parent
                                        width: page.wide ? 24 : 20; height: width
                                        source: Qt.resolvedUrl(officialAssets + Theme.icon(shortcut.modelData.icon))
                                        sourceSize: Qt.size(48, 48)
                                    }
                                }
                                OText {
                                    anchors.horizontalCenter: parent.horizontalCenter
                                    font.pixelSize: page.wide ? 12 : 11
                                    text: shortcut.text
                                    color: shortcut.hovered ? Theme.blue : Theme.ink
                                }
                            }
                            onClicked: modelData.route === "sync" ? page.sync() : page.navigate(modelData.route)
                        }
                    }
                }
            }
        }
    }
}
