import QtQuick
import QtQuick.Controls
import "."

OPanel {
    id: panel
    objectName: "connectPanel"
    property bool usb: false
    width: 648
    height: 442
    onAboutToShow: {
        usb = false
        guide.paused = false
        guide.playing = true
    }

    Row {
        x: 26; y: -38
        spacing: 16
        Repeater {
            model: ["扫码连接", "USB 连接"]
            delegate: OButton {
                id: tab
                required property int index
                required property string modelData
                objectName: index ? "usbTab" : "qrTab"
                reason: index && !backend.hasPaired ? "Linux 版的 USB 连接需要先完成扫码配对" : ""
                text: modelData
                height: 30
                implicitWidth: implicitContentWidth
                quiet: true
                active: panel.usb === Boolean(index)
                font.pixelSize: 16
                font.weight: active ? Font.DemiBold : Font.Medium
                textColor: active ? Theme.ink : Theme.muted
                bottomPadding: 10
                background: Rectangle {
                    anchors.bottom: parent.bottom
                    height: 2
                    color: tab.active ? Theme.ink : "transparent"
                }
                onClicked: panel.usb = Boolean(index)
            }
        }
    }
    Item {
        x: 12; y: 42
        width: 324; height: 296
        visible: !panel.usb
        Rectangle {
            visible: backend.running && backend.qrUrl !== ""
            anchors.horizontalCenter: parent.horizontalCenter
            width: 182; height: 182
            color: "white"; radius: 8
            Image {
                objectName: "pairQr"
                anchors.fill: parent
                source: panel.visible && parent.visible ? backend.qrUrl : ""
                anchors.margins: 5
                cache: false
                smooth: false
                sourceSize: Qt.size(546,546)
                fillMode: Image.PreserveAspectFit
            }
            ToolTip.visible: qrHover.hovered
            ToolTip.text: backend.networkName
            HoverHandler { id: qrHover }
        }
        Column {
            visible: !backend.running || !backend.qrUrl
            width: parent.width - 24
            anchors.horizontalCenter: parent.horizontalCenter
            y: 34; spacing: 12
            OText {
                width: parent.width; wrapMode: Text.Wrap; horizontalAlignment: Text.AlignHCenter
                text: backend.running ? "正在生成二维码…" : backend.status; color: Theme.muted
            }
            OButton { anchors.horizontalCenter: parent.horizontalCenter; text: "重试"; onClicked: backend.restart() }
        }
        Column {
            y: 206; width: parent.width; spacing: 8
            OText {
                width: parent.width
                wrapMode: Text.Wrap
                text: "1. 将手机/平板与电脑连接同一网络，或电脑连接手机/平板热点。"
            }
            OText {
                width: parent.width
                wrapMode: Text.Wrap
                textFormat: Text.StyledText
                text: '2. 在手机/平板桌面下滑进入“全局搜索”，点击右上角 <img width="16" height="16" src="' +
                    officialAssets + Theme.icon("search_scan") + '"> 图标，扫描上方二维码。'
            }
        }
    }
    AnimatedImage {
        id: guide
        visible: !panel.usb
        source: panel.visible && visible ? officialAssets + "scan.webp" : ""
        x: 336; width: 300; height: 380
        fillMode: Image.PreserveAspectFit
        cache: false
        Image {
            visible: guide.paused || !guide.playing
            anchors.centerIn: parent
            width: 40; height: 40
            source: officialAssets + "play.png"
        }
        MouseArea {
            anchors.fill: parent
            cursorShape: Qt.PointingHandCursor
            onClicked: {
                if (!guide.playing) { guide.currentFrame = 0; guide.playing = true }
                else guide.paused = !guide.paused
            }
            ToolTip.visible: containsMouse
            hoverEnabled: true
            ToolTip.delay: 500
            ToolTip.text: !guide.playing ? "重新播放" : guide.paused ? "继续播放" : "暂停播放"
        }
    }
    Column {
        visible: panel.usb
        anchors.centerIn: parent
        spacing: 20
        Image {
            width: 352; height: 140; anchors.horizontalCenter: parent.horizontalCenter
            source: officialAssets + "cable_img.svg"
            fillMode: Image.PreserveAspectFit
        }
        Column {
            anchors.horizontalCenter: parent.horizontalCenter
            spacing: 8
            OText { text: "1. 使用 USB 线将手机/平板连接至电脑。" }
            OText { text: "2. 在手机/平板上确认连接。" }
            OText {
                text: "* USB 仅支持连接 ColorOS 16 / OxygenOS 16 / realme UI 7.0 及以上版本的手机/平板"
                color: Theme.muted; font.pixelSize: 11; topPadding: 8
            }
        }
        OButton {
            objectName: "usbConnect"
            anchors.horizontalCenter: parent.horizontalCenter; text: "发起连接"; primary: true
            reason: backend.running ? "" : "请先启动连接服务"
            onClicked: backend.connectUsb()
        }
    }
}
