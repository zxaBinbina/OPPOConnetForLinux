import QtQuick
import QtQuick.Controls
import QtQuick.Layouts
import "."

Item {
    id: pane
    property bool sharing: false
    property int mode: backend.expandActive ? backend.expandMode : 2
    readonly property string offline: backend.connected ? "" : "请先连接手机"
    readonly property bool active: sharing ? backend.expandActive : backend.castActive

    component Display: Rectangle {
        required property string wallpaper
        required property string name
        radius: 12; color: "black"
        anchors.verticalCenter: parent.verticalCenter
        Image {
            anchors.fill: parent
            anchors.margins: 3
            source: officialAssets + parent.wallpaper
            mipmap: true
        }
        Rectangle {
            x: 3; y: parent.height - height - 3
            width: parent.width - 6; height: 26
            bottomLeftRadius: 8; bottomRightRadius: 8
            color: "#55000000"
            OText {
                anchors.fill: parent; leftPadding: 6; rightPadding: 6
                text: parent.parent.name; font.pixelSize: 12; color: "white"
                font.weight: Font.DemiBold; horizontalAlignment: Text.AlignHCenter
            }
        }
        HoverHandler { id: displayHover }
        ToolTip.visible: displayHover.hovered
        ToolTip.text: name + " · 请在系统显示设置中调整布局"
    }
    Row {
        visible: !pane.sharing
        spacing: 14
        OText { text: "手机投屏"; height: 36; font.pixelSize: 24; font.weight: Font.DemiBold }
        OButton { text: "电竞投屏"; quiet: true; reason: "Linux 版暂不支持电竞投屏模式" }
    }
    RowLayout {
        anchors.fill: parent
        anchors.leftMargin: 36; anchors.rightMargin: 28; anchors.topMargin: 36
        anchors.bottomMargin: pane.sharing ? modes.height + 16 : 116
        spacing: 24
        Column {
            Layout.preferredWidth: parent.width * 0.43
            spacing: 16
            OText {
                text: pane.sharing ? "屏幕协同" : "投屏手机画面"
                font.pixelSize: 24; font.weight: Font.DemiBold
            }
            OText {
                width: parent.width
                wrapMode: Text.Wrap; lineHeight: 1.45; color: Theme.muted
                font.pixelSize: pane.sharing ? 12 : 14
                text: pane.sharing ? "可将电脑屏幕镜像到手机，或将手机用作副屏。"
                    : "在电脑上操作 " + backend.deviceName + " 的屏幕"
            }
            Row {
                spacing: 10
                OButton {
                    objectName: "beginScreen"
                    implicitWidth: 120
                    implicitHeight: 40
                    text: pane.sharing ? pane.active ? "结束协同" : "开始协同" : pane.active ? "结束投屏" : "开始投屏"
                    primary: !pane.active
                    reason: pane.offline
                    onClicked: {
                        if (pane.sharing) {
                            if (pane.active) backend.stopExpand()
                            else backend.startExpand(pane.mode)
                        } else if (pane.active) backend.stopMirror()
                        else backend.startMirror()
                    }
                }
                OButton {
                    objectName: "screenSettings"; artwork: Theme.icon("sidebar_settings")
                    quiet: true; implicitHeight: 40; iconSize: 22
                    hint: pane.sharing ? "屏幕协同设置" : "手机投屏设置"
                    onClicked: pane.sharing ? shareOptions.open() : settings.open()
                }
                OButton {
                    visible: !pane.sharing && pane.active
                    text: "重新打开投屏窗口"; quiet: true
                    onClicked: backend.startMirror()
                }
            }
        }
        Item {
            Layout.fillWidth: true; Layout.fillHeight: true
            PhoneVisual {
                visible: !pane.sharing
                anchors.centerIn: parent
                width: Math.min(parent.height * 0.4, 155)
                showClock: true
            }
            Row {
                visible: pane.sharing
                anchors.centerIn: parent
                width: Math.min(parent.width, 430)
                height: width * 0.38
                spacing: 8
                Display {
                    width: (parent.width - 8) * 0.66
                    height: width * 0.57
                    wallpaper: "draggable_pc.png"
                    name: backend.computerName
                }
                Display {
                    width: (parent.width - 8) * 0.34
                    height: width * 0.94
                    wallpaper: "draggable_fold.png"
                    name: backend.deviceName
                }
            }
        }
    }
    Rectangle {
        visible: !pane.sharing
        anchors.bottom: parent.bottom
        width: parent.width; height: 100
        radius: 16; color: Theme.card
        Column {
            x: 24; y: 18; spacing: 10
            OText { text: "其他可投屏应用"; font.weight: Font.Medium }
            OButton {
                text: "投屏手机应用"
                reason: "Linux 版暂未接入手机应用列表，可使用“开始投屏”操作手机"
            }
        }
    }
    Row {
        id: modes
        visible: pane.sharing
        width: parent.width
        height: Window.height < 700 ? 188 : 200
        anchors.bottom: parent.bottom
        spacing: 8
        Repeater {
            model: [
                {name: "键鼠共享", info: "一套键鼠跨多设备使用，支持跨设备操控与内容拖拽", image: "share_input_device"},
                {name: "电脑屏幕扩展", info: "手机将显示电脑的扩展内容", image: "extend_screen"},
                {name: "电脑屏幕镜像", info: "手机将镜像电脑屏幕，实时显示相同内容", image: "mirror_screen"}
            ]
            delegate: OButton {
                id: modeButton
                required property var modelData
                required property int index
                objectName: "mode-" + index
                text: modelData.name
                reason: !index ? "Linux 版暂不支持独立键鼠共享" : pane.active ? "请先结束当前协同再切换模式" : ""
                width: (modes.width - 16) / 3
                height: modes.height
                active: pane.mode === index
                background: Rectangle {
                    radius: 20
                    color: Theme.card
                    border.width: 2
                    border.color: modeButton.active ? "#770080ff" : modeButton.hovered ? Theme.hover : "transparent"
                }
                contentItem: ColumnLayout {
                    opacity: modeButton.index ? 1 : 0.4
                    spacing: 6
                    RowLayout {
                        Layout.topMargin: 16; Layout.leftMargin: 16; Layout.rightMargin: 16
                        OText { text: modeButton.text; Layout.fillWidth: true; font.pixelSize: 15; font.weight: Font.Medium }
                        Rectangle {
                            Layout.preferredWidth: 16; Layout.preferredHeight: 16; radius: 8
                            color: "transparent"; border.width: modeButton.active ? 5 : 1
                            border.color: modeButton.active ? Theme.blue : Theme.muted
                        }
                    }
                    OText {
                        Layout.leftMargin: 16; Layout.rightMargin: 16; Layout.fillWidth: true
                        wrapMode: Text.Wrap; text: modeButton.modelData.info; font.pixelSize: 12; color: Theme.muted
                    }
                    Image {
                        Layout.fillWidth: true; Layout.fillHeight: true
                        Layout.preferredHeight: 96; Layout.preferredWidth: 150; Layout.margins: 12
                        fillMode: Image.PreserveAspectFit
                        source: officialAssets + modeButton.modelData.image + ".png"
                    }
                }
                onClicked: pane.mode = index
            }
        }
    }

    OPanel {
        id: settings
        width: 506; height: 412
        title: "手机投屏设置"
        Column {
            x: 24; width: parent.width - 48; spacing: 14
            Row {
                spacing: 8
                OButton { text: "设置"; active: true; quiet: true }
                OButton { text: "快捷键"; quiet: true; reason: "Linux 版暂不支持修改投屏快捷键" }
            }
            Row {
                spacing: 6
                OText { width: 88; height: 36; text: "画质" }
                Repeater {
                    model: ["自动", "流畅", "高清", "超清"]
                    OButton {
                        required property int index
                        required property string modelData
                        readonly property string quality: ["standard", "smooth", "hd", "uhd"][index]
                        text: modelData
                        primary: backend.qualityMode === quality
                        onClicked: backend.setQualityMode(quality)
                    }
                }
            }
            Row {
                spacing: 6
                OText { width: 88; height: 36; text: "声音输出" }
                Repeater {
                    model: ["电脑", "手机", "双端播放"]
                    OButton {
                        required property int index
                        required property string modelData
                        readonly property string mode: ["pc", "phone", "both"][index]
                        text: modelData
                        primary: backend.audioMode === mode
                        onClicked: backend.setAudioMode(mode)
                    }
                }
            }
            Row {
                spacing: 6
                OText { width: 88; height: 36; text: "目标帧率" }
                SpinBox { from: 15; to: 240; value: backend.frameRate; editable: true; onValueModified: backend.setFrameRate(value) }
                OText { text: "fps"; height: 36; color: Theme.muted }
            }
            OButton { text: "自动解锁手机"; reason: "Linux 版暂不支持自动解锁手机" }
            OButton { text: "硬件加速"; reason: "当前投屏窗口由系统选择解码方式，暂不支持手动切换" }
        }
    }
    OPanel {
        id: shareOptions
        title: "屏幕协同设置"
        width: 438; height: 240
        Column {
            x: 24; width: parent.width - 48; spacing: 20
            OText {
                width: parent.width; wrapMode: Text.Wrap; lineHeight: 1.35
                text: "开始协同后，请在系统共享对话框中选择要镜像的显示器，或选择虚拟输出以扩展桌面。"
            }
            OButton { text: "显示器布局与方向"; reason: "请在 Linux 桌面系统的显示设置中调整布局与方向" }
            OButton { text: "键鼠穿越偏好"; reason: "Linux 版暂不支持独立键鼠共享" }
        }
    }
}
