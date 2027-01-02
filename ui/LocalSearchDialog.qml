import QtQuick
import QtQuick.Controls
import QtQuick.Dialogs
import QtQuick.Layouts
import "."

OPanel {
    id: panel
    property var result: null
    property string action: ""
    property string problem: ""
    readonly property var entry: result?.item || ({})
    readonly property bool details: action === "details"
    readonly property bool rename: action === "rename"
    readonly property bool move: action === "move"
    readonly property var labels: ({rename: "重命名", move: "移动到", trash: "移到回收站", details: "详细信息"})
    signal refresh()
    title: labels[action] || ""
    width: Math.min(parent.width - 24, 468)
    height: Math.min(parent.height - 24, 88 + body.implicitHeight)

    function prepare(operation, row) {
        result = row
        action = operation
        problem = ""
        filename.text = entry.name
        if (move) destination.open()
        else open()
    }

    function apply() {
        if (details) { close(); return }
        if (!commit.enabled) return
        problem = backend.search.changeLocal(result.rev, result.idx, action, filename.text, destination.selectedFolder)
        if (problem) return
        close()
        refresh()
    }

    onOpened: if (rename) {
        filename.forceActiveFocus()
        const dot = filename.text.lastIndexOf(".")
        filename.select(0, entry.is_dir || dot < 1 ? filename.length : dot)
    }
    Connections {
        target: backend.searchHistory
        function onAccountChanged() { destination.close(); panel.close() }
    }

    FolderDialog {
        id: destination
        title: "选择目标文件夹"
        onAccepted: panel.open()
    }
    ColumnLayout {
        id: body
        anchors.fill: parent
        anchors.leftMargin: 24; anchors.rightMargin: 24; anchors.bottomMargin: 22
        spacing: 12
        OText {
            Layout.fillWidth: true
            objectName: "localActionName"
            text: panel.entry.name || ""
            font.weight: Font.Medium
            wrapMode: Text.WrapAnywhere; maximumLineCount: 2
        }
        OText {
            Layout.fillWidth: true
            text: panel.entry.detail || ""
            color: Theme.muted; font.pixelSize: 13
            wrapMode: Text.WrapAnywhere; maximumLineCount: 3
        }
        OText {
            Layout.fillWidth: true
            objectName: "localInfo"
            visible: panel.details
            text: [panel.entry.kind, panel.entry.sizeLabel, panel.entry.modified].filter(Boolean).join("    ")
        }
        TextField {
            id: filename
            objectName: "localRename"
            visible: panel.rename
            Layout.fillWidth: true
            selectByMouse: true; maximumLength: 255
            onAccepted: panel.apply()
        }
        OText {
            Layout.fillWidth: true
            visible: panel.action === "trash" || panel.move
            text: panel.move ? "移动到 " + decodeURIComponent(destination.selectedFolder.toString().replace(/^file:\/\//, ""))
                : panel.entry.is_dir ? "此文件夹及其全部内容将移到电脑的回收站。" : "此文件将移到电脑的回收站。"
            wrapMode: Text.WrapAnywhere; maximumLineCount: 3
        }
        OText {
            Layout.fillWidth: true
            visible: !!panel.problem
            objectName: "localError"
            color: Theme.danger; font.pixelSize: 13
            text: panel.problem; wrapMode: Text.WrapAnywhere; maximumLineCount: 3
        }
        RowLayout {
            Layout.fillWidth: true
            Layout.topMargin: 6
            Item { Layout.fillWidth: true }
            OButton { visible: !panel.details; text: "取消"; onClicked: panel.close() }
            OButton {
                id: commit
                objectName: "localApply"
                text: panel.details ? "关闭" : panel.move ? "移动" : panel.title
                reason: panel.rename && (!filename.text.trim() || filename.text === panel.entry.name) ? "请输入新名称" : ""
                primary: panel.action !== "trash"
                textColor: primary ? "white" : Theme.danger
                onClicked: panel.apply()
            }
        }
    }
}
