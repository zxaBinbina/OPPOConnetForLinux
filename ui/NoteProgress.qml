import QtQuick
import QtQuick.Controls
import QtQuick.Layouts
import "."

Rectangle {
    id: panel
    readonly property var task: backend.noteSearch.downloads
    objectName: "noteProgress"
    visible: !!task.hint
    width: Math.min(492, parent.width - 40)
    height: 90; radius: 14
    color: Theme.card; border.color: Theme.line
    anchors { bottom: parent.bottom; right: parent.right; margins: 20 }
    MouseArea { anchors.fill: parent }
    RowLayout {
        anchors { fill: parent; margins: 14 }
        spacing: 6
        ColumnLayout {
            Layout.fillWidth: true
            OText { objectName: "noteProgressHint"; Layout.fillWidth: true; font.weight: Font.DemiBold; text: panel.task.hint }
            OText {
                Layout.fillWidth: true; font.pixelSize: 12; text: panel.task.detail
                elide: Text.ElideMiddle; color: Theme.muted
            }
            ProgressBar {
                visible: panel.task.busy
                Layout.fillWidth: true; implicitHeight: 4
                value: panel.task.progress; indeterminate: value < 0 || panel.task.progress < 0
            }
        }
        OButton {
            objectName: "stopNoteDownload"
            visible: panel.task.busy; enabled: !panel.task.stopping
            text: "取消"; onClicked: panel.task.cancel()
        }
        OButton {
            objectName: "retryNoteDownload"
            visible: panel.task.canRetry; text: "重试"; hint: "仅重试失败的附件"
            onClicked: panel.task.retry()
        }
        OButton {
            objectName: "locateNotes"
            visible: panel.task.canOpen; text: "打开目录"
            onClicked: panel.task.openFolder()
        }
        OButton {
            objectName: "dismissNoteDownload"
            visible: !panel.task.busy; artwork: Theme.icon("close-line"); quiet: true; hint: "关闭"
            onClicked: panel.task.dismiss()
        }
    }
    Timer {
        interval: 10000
        running: panel.visible && !panel.task.busy && !panel.task.canRetry
        onTriggered: panel.task.dismiss()
    }
}
