import QtQuick
import QtQuick.Controls
import QtQuick.Layouts
import "."

Item {
    id: pane
    property bool sharing: false
    readonly property var limits: backend.screenRestrictions
    property int mode: backend.keyMouse.running ? 0 : backend.expandActive ? backend.expandMode
        : limits.mirror && !limits.keyboard && backend.keyMouse.available ? 0 : 2
    readonly property bool keys: pane.sharing && (mode === 0 || backend.keyMouse.running)
    readonly property string offline: backend.connected ? "" : "请先连接手机"
    readonly property bool active: sharing ? backend.expandActive || backend.keyMouse.running : backend.cast.mirror
    property bool gaming: backend.cast.game
    readonly property var share: backend.share
    readonly property var settingsForMode: mode === 1 ? share.options.extend : share.options.mirror
    readonly property string deviceType: pane.tablet ? "平板" : "手机"
    readonly property bool canPlace: pane.sharing && pane.mode === 1 && !pane.active && share.modern
    readonly property bool tablet: !!(backend.devices.length && backend.devices[0].tablet)
    readonly property string unsupported: sharing ? (keys ? limits.keyboard : mode === 1 ? limits.extend : limits.mirror)
        : (gaming ? limits.game : limits.phone)
    readonly property string blocked: offline || (backend.cast.pending ? "正在建立投屏窗口" :
        sharing && backend.castActive ? "请先结束手机投屏" :
        sharing && !keys && backend.transport === "usb" ? "请通过局域网连接后再协同" :
        !sharing && (backend.expandActive || backend.keyMouse.running) ? "请先结束屏幕协同" :
        keys && !backend.keyMouse.available ? "当前连接服务暂不支持键鼠共享" : unsupported)
    Connections {
        target: backend.keyMouse
        function onChanged() { if (backend.keyMouse.running) pane.mode = 0 }
    }
    Connections {
        target: backend
        function onScreenChanged() {
            if (backend.expandActive && backend.expandMode) pane.mode = backend.expandMode
        }
    }
    CastApps { id: appPicker }
    Connections {
        target: backend.cast
        function onChanged() {
            if (backend.cast.mirror) pane.gaming = backend.cast.game
        }
    }

    component Display: Rectangle {
        required property string wallpaper
        required property string name
        radius: 12; color: "black"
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
        ToolTip.text: name + (pane.canPlace ? " · 拖动移动设备调整布局" : "")
    }
    Row {
        visible: !pane.sharing
        spacing: 14
        OText { text: pane.gaming ? "电竞投屏" : "手机投屏"; height: 36; font.pixelSize: 24; font.weight: Font.DemiBold }
        OButton {
            objectName: "gameCast"
            text: pane.gaming ? "手机投屏" : "电竞投屏"
            quiet: true
            reason: backend.castActive || backend.cast.pending ? "请先结束当前投屏" :
                pane.gaming ? "" : backend.transport === "usb" && backend.peer === "127.0.0.1"
                    ? "电竞投屏需要手机原生投屏通道" : pane.limits.game
            onClicked: pane.gaming = !pane.gaming
        }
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
                text: pane.keys ? "键鼠共享" : pane.sharing ? "屏幕协同" : pane.gaming ? "投屏游戏画面" : "投屏手机画面"
                font.pixelSize: 24; font.weight: Font.DemiBold
            }
            OText {
                width: parent.width
                wrapMode: Text.Wrap; lineHeight: 1.45; color: Theme.muted
                font.pixelSize: pane.sharing ? 12 : 14
                objectName: "screenDescription"
                text: !pane.active && pane.unsupported ? pane.unsupported :
                    pane.keys ? backend.keyMouse.status : pane.sharing ? (pane.share.message ||
                    (pane.mode === 1 ? "将" + pane.deviceType + "用作扩展屏幕" + (pane.canPlace ? "，拖动设备调整相对位置。" : "。")
                     : "将电脑画面同步到" + pane.deviceType + "。") +
                    (pane.share.modern ? (pane.settingsForMode.control ? "允许反控" : "仅观看") +
                        (pane.settingsForMode.audio ? "，共享系统声音。" : "，仅电脑发声。") : "旧服务可能同时共享电脑声音。"))
                    : backend.transport === "usb" && backend.peer === "127.0.0.1" ?
                        "通过已授权的 USB 调试在手机临时运行 scrcpy 服务，接收画面和所选音频。"
                    : pane.gaming ? "使用手机的电竞投屏模式。请在手机上打开支持的游戏并确认投屏。"
                    : "在电脑上操作 " + backend.deviceName + " 的屏幕"
            }
            Row {
                spacing: 10
                OButton {
                    objectName: "beginScreen"
                    implicitWidth: 120
                    implicitHeight: 40
                    text: pane.keys ? pane.active ? "结束共享" : "开始共享" :
                        pane.sharing ? pane.active ? "结束协同" : "开始协同" : pane.active ? "结束投屏" : "开始投屏"
                    primary: !pane.active
                    reason: pane.active ? "" : pane.blocked
                    onClicked: {
                        if (pane.sharing) {
                            if (pane.active) backend.stopExpand()
                            else backend.startExpand(pane.mode)
                        } else if (pane.active) {
                            const mirror = backend.cast.windows.find(w => w.cid === 0)
                            if (mirror) backend.cast.stop(mirror.instance)
                        } else backend.cast.start("", pane.gaming)
                    }
                }
                OButton {
                    objectName: "screenSettings"; artwork: Theme.icon("sidebar_settings")
                    quiet: true; implicitHeight: 40; iconSize: 22
                    hint: pane.keys ? "键鼠穿越偏好" : pane.sharing ? "屏幕协同设置" : "手机投屏设置"
                    reason: pane.keys && pane.active ? "请先结束共享再调整设置" : ""
                    onClicked: pane.keys ? keyOptions.open() : pane.sharing ? shareOptions.open() : settings.open()
                }
            }
        }
        Item {
            Layout.fillWidth: true; Layout.fillHeight: true
            PhoneVisual {
                visible: !pane.sharing
                anchors.centerIn: parent
                tablet: pane.tablet
                width: tablet ? Math.min(parent.width * 0.85, parent.height * 1.1, 310)
                              : Math.min(parent.height * 0.4, 155)
                showClock: true
            }
            KeyMousePad {
                visible: pane.keys
                anchors.fill: parent
                anchors.topMargin: 10
                anchors.bottomMargin: 12
            }
            Item {
                id: layout
                visible: pane.sharing && !pane.keys
                anchors.centerIn: parent
                width: Math.min(parent.width, 430); height: parent.height - 8
                readonly property string edge: pane.mode === 1 ? pane.settingsForMode.side : "mirror"
                readonly property bool vertical: edge === "top" || edge === "bottom"
                readonly property bool portrait: pane.settingsForMode.portrait
                readonly property real unit: Math.min(width / (vertical ? 236 : 364),
                    height / (vertical ? portrait ? 288 : 230 : 172))
                readonly property real gap: 10 * unit
                readonly property real cx: width / 2
                readonly property real cy: height / 2
                Display {
                    id: desktop
                    objectName: "sharePc"
                    width: (layout.edge === "mirror" ? 266 : 224) * layout.unit
                    height: width * 0.57
                    x: layout.cx - width / 2 + (layout.vertical ? 0 : layout.edge === "mirror" ? -24 :
                        (mobile.width + layout.gap) / 2 * (layout.edge === "left" ? 1 : -1))
                    y: layout.cy - height / 2 + (layout.vertical ? (mobile.height + layout.gap) / 2 *
                        (layout.edge === "top" ? 1 : -1) : layout.edge === "mirror" ? -8 : 0)
                    wallpaper: "draggable_pc.png"
                    name: backend.computerName
                }
                Display {
                    id: mobile
                    objectName: "shareMobile"
                    width: (layout.portrait ? 86 : 126) * layout.unit
                    height: (layout.portrait ? 138 : 84) * layout.unit
                    x: (layout.edge === "mirror" ? desktop.x + desktop.width - width * 0.45 :
                        layout.vertical ? layout.cx - width / 2 : layout.edge === "left" ?
                        desktop.x - layout.gap - width : desktop.x + desktop.width + layout.gap) + gesture.dx
                    y: (layout.edge === "mirror" ? desktop.y + desktop.height - height + 18 :
                        !layout.vertical ? layout.cy - height / 2 : layout.edge === "top" ?
                        desktop.y - layout.gap - height : desktop.y + desktop.height + layout.gap) + gesture.dy
                    wallpaper: "draggable_fold.png"
                    name: backend.deviceName
                    Rectangle {
                        visible: pane.mode === 1 && pane.settingsForMode.primary
                        anchors.horizontalCenter: parent.horizontalCenter
                        y: 7; height: 20; width: 42; radius: 10; color: Theme.blue
                        OText { anchors.centerIn: parent; text: "主屏"; font.pixelSize: 11; color: "white" }
                    }
                    border.color: gesture.active ? Theme.blue : "transparent"
                    border.width: 3
                    HoverHandler { enabled: pane.canPlace; cursorShape: Qt.OpenHandCursor }
                    DragHandler {
                        id: gesture
                        enabled: pane.canPlace; target: null
                        cursorShape: Qt.ClosedHandCursor
                        property real dx: 0
                        property real dy: 0
                        onActiveTranslationChanged: {
                            if (active) { dx = activeTranslation.x; dy = activeTranslation.y }
                        }
                        onActiveChanged: if (!active) {
                            const deltaX = mobile.x + mobile.width / 2 - desktop.x - desktop.width / 2
                            const deltaY = mobile.y + mobile.height / 2 - desktop.y - desktop.height / 2
                            const moved = Math.abs(dx) + Math.abs(dy) > 10
                            dx = 0; dy = 0
                            if (enabled && moved) pane.share.position(Math.abs(deltaX) > Math.abs(deltaY) ?
                                deltaX > 0 ? "right" : "left" : deltaY > 0 ? "bottom" : "top")
                        }
                    }
                }
            }
        }
    }
    Rectangle {
        visible: !pane.sharing
        anchors.bottom: parent.bottom
        width: parent.width; height: 100
        radius: 16; color: Theme.card
        RowLayout {
            anchors.fill: parent; anchors.leftMargin: 22; anchors.rightMargin: 22
            spacing: 14
            ColumnLayout {
                Layout.fillWidth: true; spacing: 8
                OText {
                    Layout.fillWidth: true; font.weight: Font.Medium
                    text: backend.cast.audioHint || (backend.cast.pending ? "正在建立投屏窗口…" : backend.cast.windows.length ?
                        "投屏窗口 " + backend.cast.windows.length : pane.gaming ? "电竞模式" : "其他可投屏应用")
                    ToolTip.visible: audioHover.hovered && backend.cast.audioHint.length > 0
                    ToolTip.text: backend.cast.audioHint
                    HoverHandler { id: audioHover }
                }
                OText {
                    visible: !backend.cast.windows.length
                    Layout.fillWidth: true; color: Theme.muted; font.pixelSize: 13
                    text: pane.gaming ? "电竞投屏与普通投屏、屏幕协同互斥" : "选择手机应用，在电脑上单独打开"
                }
                ListView {
                    Layout.fillWidth: true; Layout.preferredHeight: 40
                    visible: count > 0
                    orientation: ListView.Horizontal; clip: true; spacing: 8
                    model: backend.cast.windows
                    ScrollBar.horizontal: ScrollBar {}
                    delegate: Row {
                        required property var modelData
                        spacing: 2
                        OButton {
                            text: modelData.name.length > 10 ? modelData.name.slice(0, 9) + "…" : modelData.name
                            objectName: "showCast-" + modelData.cid; hint: "显示 " + modelData.name
                            onClicked: backend.cast.show(modelData.instance)
                        }
                        OButton {
                            objectName: "stopCast-" + modelData.cid; artwork: Theme.icon("close-line")
                            quiet: true; hint: "结束 " + modelData.name
                            onClicked: backend.cast.stop(modelData.instance)
                        }
                    }
                }
            }
            OButton {
                objectName: "castAppPicker"; text: "投屏手机应用"; visible: !pane.gaming
                reason: pane.blocked; onClicked: appPicker.open()
            }
            OButton {
                text: "全部结束"; visible: backend.cast.windows.length > 1; quiet: true
                onClicked: backend.stopMirror()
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
                {name: "电脑屏幕扩展", info: pane.deviceType + "将显示电脑的扩展内容", image: "extend_screen"},
                {name: "电脑屏幕镜像", info: pane.deviceType + "将镜像电脑屏幕，实时显示相同内容", image: "mirror_screen"}
            ]
            delegate: OButton {
                id: modeButton
                required property var modelData
                required property int index
                objectName: "mode-" + index
                text: modelData.name
                reason: !index && !backend.keyMouse.available ? "请先连接设备并使用支持键鼠共享的服务" :
                    pane.active ? "请先结束当前协同再切换模式" :
                    [pane.limits.keyboard, pane.limits.extend, pane.limits.mirror][index]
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
                    opacity: modeButton.enabled || modeButton.active ? 1 : 0.4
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

    CastSettings { id: settings }
    KeyMouseSettings { id: keyOptions }
    ShareSettings { id: shareOptions; mode: pane.mode; tablet: pane.tablet }
}
