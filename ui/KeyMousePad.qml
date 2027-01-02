import QtQuick
import QtQuick.Layouts
import "."

Rectangle {
    id: pad
    readonly property var link: backend.keyMouse
    readonly property var outbound: link.outbound
    readonly property bool canPlace: outbound.supported && link.ready
    readonly property bool placing: ["ready", "entering", "steering"].includes(outbound.phase)
    readonly property bool staged: outbound.phase.length > 0
    readonly property bool selected: link.inWindow
    objectName: "keyMousePad"
    radius: 18
    color: selected || target.containsDrag ? Theme.selected : Theme.card
    border.width: selected || target.containsDrag ? 2 : 1
    border.color: selected || target.containsDrag ? Theme.blue : Theme.line

    function leave() {
        if (staged) outbound.cancel()
        link.leaveWindow()
    }
    onVisibleChanged: if (!visible) leave()
    onActiveFocusChanged: if (!activeFocus) leave()
    Component.onDestruction: leave()
    Connections {
        target: pad.Window.window
        function onActiveChanged() { if (!pad.Window.window.active) pad.leave() }
    }
    Connections {
        target: pad.outbound
        function onChanged() { if (pad.staged && pad.visible) pad.forceActiveFocus() }
    }
    Keys.onShortcutOverride: event => { event.accepted = pad.selected || pad.staged }
    Keys.onPressed: event => {
        if (pad.staged) {
            event.accepted = true
            if (event.key === Qt.Key_Escape || event.key === Qt.Key_F12) pad.outbound.cancel()
            return
        }
        if (!pad.selected) return
        event.accepted = true
        if (!event.isAutoRepeat) link.key(event.key, event.nativeScanCode, true)
    }
    Keys.onReleased: event => {
        if (!pad.selected) return
        event.accepted = true
        if (!event.isAutoRepeat) link.key(event.key, event.nativeScanCode, false)
    }

    ColumnLayout {
        visible: !pad.staged
        anchors.centerIn: parent
        width: parent.width - 32
        spacing: 12
        LineIcon {
            Layout.alignment: Qt.AlignHCenter
            Layout.preferredWidth: 46
            Layout.preferredHeight: 46
            source: officialAssets + "union.svg"
            color: pad.selected ? Theme.blue : Theme.muted
        }
        OText {
            Layout.fillWidth: true; horizontalAlignment: Text.AlignHCenter
            font.pixelSize: 16; font.weight: Font.Medium
            text: target.containsDrag ? (pad.canPlace ? "松开选择发送方式" : "松开发送到手机") : pad.selected ? "正在控制 " + backend.deviceName
                : pad.link.focused ? "键鼠已穿越至手机" : pad.link.ready ? "点击接管键鼠" : "键鼠控制区"
        }
        OText {
            Layout.fillWidth: true; horizontalAlignment: Text.AlignHCenter
            wrapMode: Text.Wrap; color: Theme.muted; font.pixelSize: 12
            text: pad.link.focused ? "按 F12 返回电脑" :
                pad.canPlace ? "拖入文件，可发送到接收目录或投放到应用" :
                backend.uploadReady ? "也可以拖入电脑文件发送至手机" : "文件传输就绪后可拖入文件"
        }
    }

    MouseArea {
        id: pointer
        anchors.fill: parent
        objectName: "keyMouseInput"
        acceptedButtons: Qt.LeftButton | Qt.RightButton | Qt.MiddleButton
        enabled: pad.link.ready && !pad.staged && (!pad.link.focused || pad.selected)
        cursorShape: pad.selected ? Qt.CrossCursor : Qt.PointingHandCursor
        hoverEnabled: true
        property point last
        onPressed: mouse => {
            last = Qt.point(mouse.x, mouse.y)
            if (!pad.selected) {
                pad.forceActiveFocus()
                if (pad.activeFocus && mouse.button === Qt.LeftButton) pad.link.takeControl()
            } else pad.link.button(mouse.button, true)
        }
        onPositionChanged: mouse => {
            if (pad.selected) pad.link.move(mouse.x - last.x, mouse.y - last.y)
            last = Qt.point(mouse.x, mouse.y)
        }
        onReleased: mouse => pad.link.button(mouse.button, false)
        onWheel: wheel => {
            if (pad.selected) pad.link.wheel(wheel.angleDelta.x, wheel.angleDelta.y)
            wheel.accepted = pad.selected
        }
        onCanceled: if (pad.selected) pad.link.leaveWindow()
        onExited: if (pad.selected) pad.link.leaveWindow()
    }
    FileDropArea {
        id: target
        objectName: "kmsDrop"
        enabled: backend.uploadReady && !pad.link.focused && !pad.staged && !backend.desktopFiles.dragging
        receive: urls => pad.canPlace ? pad.outbound.stage(urls) : backend.finishDrop(urls, "")
    }

    ColumnLayout {
        visible: pad.staged
        anchors.centerIn: parent
        width: parent.width - 28
        spacing: 10
        OText {
            Layout.fillWidth: true; horizontalAlignment: Text.AlignHCenter
            text: pad.outbound.label; elide: Text.ElideMiddle
            font.weight: Font.Medium
        }
        OText {
            objectName: "outboundHint"
            Layout.fillWidth: true; horizontalAlignment: Text.AlignHCenter
            font.pixelSize: 12; color: Theme.muted; wrapMode: Text.Wrap
            text: pad.outbound.phase === "review" ? (pad.outbound.canPlace
                ? "选择发送到 " + backend.deviceName + " 的方式" : "此选择只能发送到手机接收目录")
                : pad.outbound.phase === "sending" ? "正在连接手机应用…"
                : pad.outbound.phase === "ready" ? "按住此区域拖动，观察手机上的光标，松开投放。按 F12 取消"
                : pad.outbound.phase === "releasing" ? "正在投放…"
                : "松开投放到当前应用，按 F12 取消"
        }
        RowLayout {
            visible: pad.outbound.phase === "review"
            Layout.alignment: Qt.AlignHCenter
            spacing: 4
            OButton {
                objectName: "kmsInbox"; text: "接收目录"; font.pixelSize: 12
                focusPolicy: Qt.NoFocus
                onClicked: pad.outbound.choose(false)
            }
            OButton {
                objectName: "kmsApp"; text: "投放到应用"; primary: true; font.pixelSize: 12
                reason: pad.outbound.canPlace ? "" : "最多投放 16 个不重名的普通文件，总计小于 2 GiB"
                focusPolicy: Qt.NoFocus
                onClicked: pad.outbound.choose(true)
            }
        }
        OButton {
            Layout.alignment: Qt.AlignHCenter
            objectName: "cancelKmsApp"; text: "取消"; quiet: true; font.pixelSize: 12
            focusPolicy: Qt.NoFocus
            visible: !pad.placing && pad.outbound.phase !== "releasing"
            onClicked: pad.outbound.cancel()
        }
    }
    MouseArea {
        objectName: "kmsPlace"
        anchors.fill: parent
        enabled: pad.placing; visible: enabled
        acceptedButtons: Qt.LeftButton | Qt.RightButton
        cursorShape: Qt.CrossCursor
        preventStealing: true
        onPressed: mouse => {
            if (mouse.button === Qt.LeftButton) pad.outbound.press(mouse.x / width, mouse.y / height)
            else pad.outbound.cancel()
        }
        onPositionChanged: mouse => { if (pressed) pad.outbound.move(mouse.x / width, mouse.y / height) }
        onReleased: mouse => pad.outbound.release(mouse.x / width, mouse.y / height)
        onCanceled: pad.outbound.cancel()
    }
}
