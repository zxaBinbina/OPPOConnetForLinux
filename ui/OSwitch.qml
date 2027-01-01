import QtQuick
import QtQuick.Controls
import "."

Switch {
    id: control
    implicitWidth: 38
    implicitHeight: 26
    padding: 0
    opacity: enabled ? 1 : 0.4
    indicator: Rectangle {
        anchors.centerIn: parent
        width: 36
        height: 20
        radius: 10
        color: control.checked ? "#0080ff" : Theme.dark ? "#616165" : "#c6c6c6"
        border.color: control.visualFocus ? Theme.blue : "transparent"
        Rectangle {
            x: control.checked ? 18 : 2
            y: 2
            width: 16
            height: 16
            radius: 8
            color: "white"
            Behavior on x { NumberAnimation { duration: 120 } }
        }
    }
}
