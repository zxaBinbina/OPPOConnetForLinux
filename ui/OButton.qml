import QtQuick
import QtQuick.Controls
import "."

Button {
    id: control
    property bool primary: false
    property bool quiet: false
    property bool active: false
    property string artwork: ""
    property int iconSize: 18
    property string hint: ""
    property string reason: ""
    property color textColor: primary ? "white" : Theme.ink
    property bool glass: false
    readonly property bool iconOnly: text === "" && artwork !== ""
    implicitHeight: 36
    implicitWidth: iconOnly ? implicitHeight : Math.max(60, implicitContentWidth + 32)
    font.family: appFont
    font.pixelSize: 14
    font.weight: primary ? Font.DemiBold : Font.Medium
    padding: 0
    hoverEnabled: true
    enabled: !reason
    Accessible.name: text || hint
    Accessible.description: reason || hint
    HoverHandler {
        id: pointer
        cursorShape: control.enabled ? Qt.PointingHandCursor : Qt.ForbiddenCursor
    }
    ToolTip.text: reason || hint
    ToolTip.visible: (pointer.hovered || visualFocus) && ToolTip.text.length > 0
    ToolTip.delay: 420
    // Qt's software renderer cannot use a shader-based drop shadow.
    Repeater {
        model: control.primary && control.enabled && !control.down && !Theme.dark ? 5 : 0
        Rectangle {
            required property int index
            anchors.fill: parent
            anchors.margins: -index
            anchors.topMargin: 2 - index
            anchors.bottomMargin: -2 - index
            radius: height / 2
            color: "#04000000"
            z: -2
        }
    }
    background: Rectangle {
        radius: control.primary || control.glass ? height / 2 : 8
        border.color: control.visualFocus ? Theme.blue : control.glass ? Theme.line : "transparent"
        color: control.primary ? (control.down ? "#006de0" : control.hovered ? "#2493ff" : "#0080ff")
             : control.active || control.down ? Theme.selected : control.hovered ? Theme.hover
             : control.glass ? Theme.card : control.quiet ? "transparent" : Theme.faint
        opacity: control.enabled ? 1 : 0.38
        Behavior on color { ColorAnimation { duration: 90 } }
        Rectangle {
            visible: control.primary
            anchors.fill: parent
            radius: parent.radius
            border.color: "#26ffffff"
            gradient: Gradient {
                GradientStop { position: 0; color: "#1affffff" }
                GradientStop { position: 0.65; color: "#00ffffff" }
                GradientStop { position: 1; color: "#24ffffff" }
            }
        }
    }
    contentItem: Item {
        implicitWidth: row.implicitWidth
        implicitHeight: row.implicitHeight
        opacity: control.enabled ? 1 : 0.4
        Row {
            id: row
            anchors.centerIn: parent
            spacing: 7
            LineIcon {
                color: Theme.dark && !control.artwork.startsWith("ds-") ? Theme.ink : "transparent"
                visible: control.artwork.length > 0
                source: visible ? officialAssets + control.artwork : ""
                width: control.iconSize
                height: width
                anchors.verticalCenter: parent.verticalCenter
            }
            OText {
                visible: text.length > 0
                text: control.text
                font: control.font
                color: control.textColor
                anchors.verticalCenter: parent.verticalCenter
            }
        }
    }
}
