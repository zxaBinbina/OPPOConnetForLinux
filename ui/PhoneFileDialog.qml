import QtQuick
import QtQuick.Controls
import QtQuick.Layouts
import "."

OPanel {
    id: popup
    width: 440
    height: 240
    property string action: ""
    property string name: ""
    property var indices: []
    property int revision: -1
    property string error: ""
    readonly property bool destructive: action === "delete" || action === "purge"
    readonly property bool inputRequired: ["rename", "new", "move"].includes(action)
    readonly property var titles: ({"rename":"重命名", "new":"新建文件夹", "move":"移动到",
        "delete":"移至最近删除", "purge":"彻底删除", "restore":"恢复文件", "paste":"粘贴到此处"})
    title: titles[action] || ""

    function prepare(operation, selection, fileName) {
        revision = backend.fileRevision
        error = ""
        action = operation
        indices = operation === "new" || operation === "paste" ? [] : selection.slice()
        name = indices.length === 1 ? "“" + fileName + "”" : "所选 " + indices.length + " 项"
        field.text = action === "rename" ? fileName : action === "move" ? backend.remotePath : ""
        open()
    }
    onOpened: {
        if (inputRequired) {
            field.forceActiveFocus()
            if (action === "rename" && field.text.lastIndexOf(".") > 0)
                field.select(0, field.text.lastIndexOf("."))
            else field.selectAll()
        }
    }
    function apply() {
        if (submit.enabled && backend.fileAction(action, indices, field.text, revision)) close()
    }
    Connections {
        target: backend
        function onToast(message) { if (popup.visible) popup.error = message }
        function onConnectionChanged() { if (!backend.managementReady) popup.close() }
    }
    ColumnLayout {
        anchors.fill: parent
        anchors.leftMargin: 24; anchors.rightMargin: 24; anchors.bottomMargin: 18
        spacing: 8
        OText {
            Layout.fillWidth: true; wrapMode: Text.WrapAnywhere; maximumLineCount: 3
            text: popup.action === "delete" ? "确定删除" + popup.name + "？此操作可能同步到云端及其他设备。"
                : popup.action === "purge" ? "确定彻底删除" + popup.name + "？删除后无法恢复。"
                : popup.action === "restore" ? "将" + popup.name + "恢复到原位置？"
                : popup.action === "move" ? "输入目标目录的完整路径，也可取消后使用剪切和粘贴。"
                : popup.action === "paste" ? backend.clipboardLabel + " 到 " + backend.remotePath
                : popup.action === "rename" ? "输入新名称" : "创建位置  " + backend.remotePath
        }
        TextField {
            id: field
            objectName: "operationInput"
            visible: popup.inputRequired
            Layout.fillWidth: true
            placeholderText: popup.action === "move" ? "/storage/emulated/0/Documents" : "名称"
            selectByMouse: true
            onAccepted: popup.apply()
        }
        OText {
            Layout.fillWidth: true; Layout.fillHeight: true
            text: popup.error; color: Theme.danger; font.pixelSize: 12
            wrapMode: Text.WrapAnywhere; maximumLineCount: 2
        }
        Row {
            Layout.alignment: Qt.AlignRight
            spacing: 12
            OButton { width: 104; text: "取消"; onClicked: popup.close() }
            OButton {
                id: submit
                objectName: "applyFileAction"
                width: 116; text: popup.title
                primary: !popup.destructive
                textColor: popup.destructive ? Theme.danger : "white"
                enabled: !backend.fileBusy && (!popup.inputRequired || field.text.trim() !== "")
                onClicked: popup.apply()
            }
        }
    }
}
