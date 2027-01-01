import QtQuick
import QtQuick.Controls
import "."

Popup {
    id: menu
    property var entries: []
    signal picked(string key)
    focus: true
    padding: 5
    width: 160
    margins: 8
    background: Rectangle { color: Theme.card; radius: 12; border.color: Theme.line }
    contentItem: Column {
        Repeater {
            model: menu.entries
            delegate: OButton {
                required property var modelData
                objectName: "menu-" + modelData.key
                width: menu.availableWidth
                implicitHeight: 32
                quiet: true
                text: modelData.label
                reason: modelData.reason || ""
                active: modelData.active || false
                textColor: modelData.danger ? Theme.danger : Theme.ink
                contentItem: OText {
                    leftPadding: 12
                    text: parent.text
                    color: parent.textColor
                    opacity: parent.enabled ? 1 : 0.38
                    font.pixelSize: 13
                }
                onClicked: { menu.close(); menu.picked(modelData.key) }
            }
        }
    }
}
