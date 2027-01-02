import QtQuick

DropArea {
    property string folder: ""
    signal submitted(bool ok)
    anchors.fill: parent
    enabled: backend.uploadReady && !backend.desktopFiles.dragging
    onEntered: drag => {
        drag.accepted = drag.hasUrls && !drag.formats.includes("application/x-oppo-connect-saved-copy") && Boolean(drag.supportedActions & Qt.CopyAction) && backend.beginDrop()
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
