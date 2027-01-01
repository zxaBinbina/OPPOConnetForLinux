import QtQuick
import QtQuick.Controls
import "."

Rectangle {
    id: bar
    required property bool collapsed
    required property bool profileOpen
    required property string page
    signal navigate(string value)
    signal toggle()
    signal settings()
    signal account()
    signal search()
    property bool folded: false
    onCollapsedChanged: folded = false
    width: collapsed ? 74 : 180
    color: Theme.sidebar
    clip: true

    component Nav: OButton {
        id: item
        property string route: ""
        property string imageName: ""
        property bool group: false
        objectName: "nav-" + route
        width: bar.collapsed ? 36 : 160
        height: bar.collapsed ? 36 : 32
        quiet: true
        active: bar.page === route
        hint: bar.collapsed || label.truncated ? text : ""
        onClicked: group ? bar.folded = !bar.folded : bar.navigate(route)
        contentItem: Item {
            opacity: item.enabled ? 1 : 0.42
            Image {
                visible: !item.group
                x: bar.collapsed ? 8 : 6
                width: 20
                height: 20
                anchors.verticalCenter: parent.verticalCenter
                source: visible ? officialAssets + "sidebar_" + item.imageName +
                    (Theme.dark && !["sticky_notes", "little_cloth"].includes(item.imageName) ? "_dark" : "") + ".png" : ""
                mipmap: true
            }
            Rectangle {
                visible: item.group
                x: 12
                anchors.verticalCenter: parent.verticalCenter
                width: 7; height: 7; radius: 4
                color: "#47bb4b"
            }
            OText {
                id: label
                visible: !bar.collapsed
                x: item.group ? 26 : 34
                width: item.group ? 105 : 120
                height: parent.height
                font.weight: Font.Medium
                font.pixelSize: 14
                text: item.text
            }
            LineIcon {
                visible: item.group
                source: officialAssets + "arrow_down.svg"
                x: 138; width: 14; height: 14
                anchors.verticalCenter: parent.verticalCenter
                rotation: bar.folded ? 0 : 180
                Behavior on rotation { NumberAnimation { duration: 170 } }
            }
        }
    }

    Row {
        x: bar.collapsed ? 27 : 16
        y: 14
        spacing: 6
        Image { width: 20; height: 20; source: officialAssets + "logo.png"; mipmap: true }
        OText {
            text: productName
            visible: !bar.collapsed
            height: 20
            width: 132
            font.pixelSize: 11
            fontSizeMode: Text.HorizontalFit
            minimumPixelSize: 10
        }
    }
    OButton {
        objectName: "openSearch"
        x: bar.collapsed ? 19 : 10
        y: bar.collapsed ? 60 : 64
        width: bar.collapsed ? 36 : 160
        height: bar.collapsed ? 36 : 28
        hint: bar.collapsed ? "搜索" : ""
        text: "搜索"
        background: Rectangle {
            radius: 6
            color: parent.hovered ? Theme.hover : bar.collapsed ? "transparent" : Theme.card
            border.color: parent.visualFocus ? Theme.blue : bar.collapsed ? "transparent" : Theme.line
        }
        contentItem: Row {
            leftPadding: 10
            spacing: 6
            LineIcon {
                anchors.verticalCenter: parent.verticalCenter
                source: officialAssets + "search.svg"
                width: bar.collapsed ? 16 : 12
                height: width
                sourceSize: Qt.size(32, 32)
                opacity: 0.75
            }
            OText { visible: !bar.collapsed; height: parent.height; text: "搜索"; font.pixelSize: 12; color: Theme.muted }
        }
        onClicked: bar.search()
    }
    Column {
        y: 108
        anchors.horizontalCenter: parent.horizontalCenter
        spacing: 4
        Nav { text: "设备管理"; route: "devices"; imageName: "device_manager" }
        Nav { text: backend.deviceName; route: "group"; group: true; visible: backend.connected && !bar.collapsed }
        Item {
            visible: backend.connected
            width: shortcuts.width
            enabled: !bar.folded
            height: bar.folded ? 0 : shortcuts.height
            clip: true
            Behavior on height { NumberAnimation { duration: 240; easing.type: Easing.InOutCubic } }
            Column {
                id: shortcuts
                spacing: 4
                Nav { text: "文件管理"; route: "files"; imageName: "file_management" }
                Nav { text: "手机投屏"; route: "mirror"; imageName: "screen_mirroring" }
                Nav { text: "屏幕协同"; route: "extend"; imageName: "screen_extension" }
            }
        }
        Item {
            width: bar.collapsed ? 36 : 160
            height: bar.collapsed ? 16 : 26
            Rectangle { anchors.centerIn: parent; width: parent.width - 6; height: 1; color: Theme.line }
        }
        Nav { text: "便签"; route: "notes"; imageName: "sticky_notes" }
        Nav { text: "小布助手"; route: "assistant"; imageName: "little_cloth"; reason: "Linux 版暂未接入小布助手服务" }
        Nav { text: "远程控制"; route: "remote"; imageName: "remote_control" }
    }

    component FooterButton: OButton {
        implicitHeight: 28
        iconSize: 20
        quiet: true
        y: bar.height - 40
    }
    FooterButton {
        id: profile
        objectName: "profile"
        x: bar.collapsed ? 23 : 12
        hint: bar.profileOpen ? "" : backend.accountLoggedIn ? backend.accountName : "登录 OPPO 账号"
        artwork: "ds-avatar.svg"
        contentItem: Item {
            Image {
                id: avatar
                anchors.centerIn: parent
                source: backend.accountLoggedIn ? backend.accountAvatar : ""
                width: 20; height: 20
                visible: status === Image.Ready
                fillMode: Image.PreserveAspectCrop
            }
            Image { visible: !avatar.visible; anchors.centerIn: parent; width: 20; height: 20; source: officialAssets + profile.artwork }
        }
        onClicked: backend.accountLoggedIn ? bar.account() : backend.openAccountLogin()
    }
    FooterButton {
        objectName: "settings"
        x: bar.collapsed ? 23 : 108
        y: bar.height - (bar.collapsed ? 76 : 40)
        artwork: Theme.icon("sidebar_settings")
        hint: "设置"
        onClicked: bar.settings()
    }
    FooterButton {
        objectName: "collapse"
        x: bar.collapsed ? 23 : 140
        y: bar.height - (bar.collapsed ? 112 : 40)
        artwork: Theme.icon("sidebar_expand_and_collapse")
        hint: bar.collapsed ? "展开侧栏" : "收起侧栏"
        onClicked: bar.toggle()
    }
}
