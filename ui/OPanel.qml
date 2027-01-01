import QtQuick
import QtQuick.Controls
import "."

Popup {
    id: panel
    property string title: ""
    property color surface: Theme.card
    modal: true
    focus: true
    parent: Overlay.overlay
    anchors.centerIn: parent
    padding: 0
    topPadding: 62
    width: 648
    height: 472
    closePolicy: Popup.CloseOnEscape
    Overlay.modal: Rectangle { color: Theme.dark ? "#66000000" : "#33000000" }
    background: Rectangle {
        color: panel.surface
        radius: 16
        border.color: Theme.line
        OText {
            x: 26
            y: 16
            width: parent.width - 84
            height: 32
            text: panel.title
            font.pixelSize: 20
            font.weight: Font.DemiBold
        }
        OButton {
            objectName: "closePanel"
            x: parent.width - 46
            y: 16
            implicitHeight: 30
            glass: true
            hint: "关闭"
            artwork: Theme.icon("close-line")
            iconSize: 15
            onClicked: panel.close()
        }
    }
    enter: Transition {
        NumberAnimation { property: "opacity"; from: 0; to: 1; duration: 115 }
        NumberAnimation { property: "scale"; from: 0.975; to: 1; duration: 145; easing.type: Easing.OutCubic }
    }
}
