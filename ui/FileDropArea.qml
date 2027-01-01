import QtQuick

DropArea {
    property string folder: ""
    signal submitted(bool ok)
    anchors.fill: parent
    enabled: backend.fileReady
    onEntered: drag => {
        drag.accepted = drag.hasUrls && Boolean(drag.supportedActions & Qt.CopyAction) && backend.beginDrop()
        if (drag.accepted) drag.accept(Qt.CopyAction)
    }
    onDropped: drop => {
        const ok = drop.hasUrls && (drop.supportedActions & Qt.CopyAction) && backend.finishDrop(drop.urls, folder)
        if (ok)
            drop.accept(Qt.CopyAction)
        else
            drop.accepted = false
        submitted(Boolean(ok))
    }
}
