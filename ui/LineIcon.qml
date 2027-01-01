import QtQuick
import QtQuick.Controls.impl
import "."

// Tint the single-colour artwork on the software renderer as well as on the GPU.
IconImage {
    color: Theme.dark ? Theme.ink : "transparent"
    fillMode: Image.PreserveAspectFit
    sourceSize: Qt.size(width * 2, height * 2)
}
