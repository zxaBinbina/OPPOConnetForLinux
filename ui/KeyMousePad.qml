import QtQuick
import QtQuick.Layouts
import "."

Rectangle {
    id: pad
    readonly property var link: backend.keyMouse
    readonly property bool selected: link.inWindow
    objectName: "keyMousePad"
    radius: 18
    color: selected || target.containsDrag ? Theme.selected : Theme.card
    border.width: selected || target.containsDrag ? 2 : 1
    border.color: selected || target.containsDrag ? Theme.blue : Theme.line

    function leave() { link.leaveWindow() }
    onVisibleChanged: if (!visible) leave()
    onActiveFocusChanged: if (!activeFocus) leave()
    Component.onDestruction: leave()
    Connections {
        target: pad.Window.window
        function onActiveChanged() { if (!pad.Window.window.active) pad.leave() }
    }
    Keys.onShortcutOverride: event => { event.accepted = pad.selected }
    Keys.onPressed: event => {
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
            text: target.containsDrag ? "松开发送到手机" : pad.selected ? "正在控制 " + backend.deviceName
                : pad.link.focused ? "键鼠已穿越至手机" : pad.link.ready ? "点击接管键鼠" : "键鼠控制区"
        }
        OText {
            Layout.fillWidth: true; horizontalAlignment: Text.AlignHCenter
            wrapMode: Text.Wrap; color: Theme.muted; font.pixelSize: 12
            text: pad.link.focused ? "按 F12 返回电脑" :
                backend.uploadReady ? "也可以拖入电脑文件发送至手机" : "文件传输就绪后可拖入文件"
        }
    }

    MouseArea {
        id: pointer
        anchors.fill: parent
        objectName: "keyMouseInput"
        acceptedButtons: Qt.LeftButton | Qt.RightButton | Qt.MiddleButton
        enabled: pad.link.ready && (!pad.link.focused || pad.selected)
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
        onCanceled: pad.leave()
        onExited: pad.leave()
    }
    FileDropArea {
        id: target
        enabled: backend.uploadReady && !pad.link.focused
    }
}
