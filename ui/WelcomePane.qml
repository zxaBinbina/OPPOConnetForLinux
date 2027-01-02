import QtQuick
import QtQuick.Controls
import "."

Item {
    id: page
    property bool notes: false
    readonly property bool searching: !notes && backend.accountLoggedIn
    readonly property bool large: Window.width >= 1080
    readonly property bool tall: Window.height >= 800
    signal connectManually()
    signal searchNearby()
    signal help()
    signal support()

    Column {
        id: hero
        width: Math.min(parent.width - 48, 580)
        anchors.horizontalCenter: parent.horizontalCenter
        y: Math.max(0, (actions.y - height) / 2 + (page.tall ? 32 : 12))
        Image {
            width: page.notes ? 262 : page.tall ? 329 : 220
            height: page.notes ? 232 : width * 0.807
            anchors.horizontalCenter: parent.horizontalCenter
            source: officialAssets + (page.notes ? "notemain_icon.png" :
                page.searching ? "devices-connected.png" : "devices.png")
            fillMode: Image.PreserveAspectFit
            mipmap: true
            visible: !searchingAnimation.visible
        }
        AnimatedImage {
            id: searchingAnimation
            visible: page.searching && searchTimer.running
            source: visible ? officialAssets + "searchanimation.webp" : ""
            width: page.tall ? 329 : 220; height: width * 0.807
            fillMode: Image.PreserveAspectFit
            anchors.horizontalCenter: parent.horizontalCenter
        }
        Item { width: 1; height: page.notes ? 8 : 40 }
        Row {
            anchors.horizontalCenter: parent.horizontalCenter
            spacing: 5
            OText {
                text: page.notes ? "便签" : !page.searching ? "跨屏互联" :
                    searchTimer.running ? "正在搜索我的设备…" : "暂未搜索到我的设备"
                font.pixelSize: page.large ? 32 : 24
                font.weight: Font.DemiBold
                height: page.large ? 54 : 46
            }
            OButton {
                visible: page.searching && !searchTimer.running
                anchors.verticalCenter: parent.verticalCenter
                artwork: Theme.icon("refresh")
                quiet: true; hint: "刷新"
                onClicked: { backend.refreshDevices(); searchTimer.restart(); page.searchNearby() }
            }
        }
        OText {
            width: parent.width
            horizontalAlignment: Text.AlignHCenter
            wrapMode: Text.Wrap
            elide: Text.ElideNone
            lineHeight: 1.35
            text: page.notes ? "确认手机/平板端“便签”应用中云同步已开启，登录同一账号，即可查看和管理“便签”数据"
                : page.searching ? "在同一 WLAN 下，本机可自动连接相同账号的手机/平板"
                : "电脑登录手机/平板相同账号，即可自动连接，以查看和管理跨端文件"
            color: Theme.muted
            font.pixelSize: page.large ? 16 : 14
        }
    }
    Timer { id: searchTimer; interval: 3600; running: page.visible && page.searching && backend.running }
    Column {
        id: actions
        anchors.horizontalCenter: parent.horizontalCenter
        anchors.bottom: parent.bottom
        anchors.bottomMargin: page.tall ? 44 : 24
        spacing: 16
        OButton {
            objectName: "welcomePrimary"
            text: page.notes ? "登录账号" : page.searching ? "＋ 添加新设备" : "登录账号，自动连接"
            implicitWidth: Math.max(174, implicitContentWidth + 48)
            implicitHeight: 40
            primary: true
            hint: page.searching ? "" : backend.autoConnectHint
            onClicked: page.searching ? page.searchNearby() : backend.openAccountLogin()
        }
        OButton {
            objectName: "welcomeManual"
            visible: !page.notes && !page.searching
            width: parent.width
            text: "暂不登录，手动连接"
            textColor: Theme.muted
            implicitHeight: 40
            quiet: true
            onClicked: page.connectManually()
        }
        Row {
            visible: page.searching
            anchors.horizontalCenter: parent.horizontalCenter
            OButton { text: "连接帮助"; quiet: true; textColor: Theme.muted; onClicked: page.help() }
            OButton { text: "支持的设备"; quiet: true; textColor: Theme.muted; onClicked: page.support() }
        }
    }
}
