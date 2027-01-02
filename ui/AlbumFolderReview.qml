import QtQuick
import QtQuick.Layouts
import QtQuick.Controls
import "."

OPanel {
    id: panel
    objectName: "albumFolderReview"
    readonly property var service: backend.albumFolders
    readonly property bool rename: service.operation === "rename"
    readonly property bool deleting: service.operation === "delete"
    readonly property string verb: ({"rename":"重命名", "move":"移动", "delete":"删除", "copy":"复制"})[service.operation] || ""
    title: verb + "相册所在文件夹"
    width: Math.min(548, parent.width - 28)
    height: Math.min(panel.service.rows.length > 1 ? 490 : panel.rename || panel.service.destination ? 438 : 386, parent.height - 24)
    onAboutToHide: service.reset()
    Connections {
        target: panel.service
        function onRequested() {
            confirm.checked = false
            renameField.clear()
            panel.open()
        }
        function onClosed() { if (panel.visible) panel.close() }
        function onChanged() {
            if (!panel.service.ready) confirm.checked = false
            if (panel.rename && panel.service.ready && !renameField.text)
                renameField.text = panel.service.rows[0].name
        }
    }
    ColumnLayout {
        anchors.fill: parent
        anchors.leftMargin: 24; anchors.rightMargin: 24; anchors.bottomMargin: 18
        spacing: 10
        OText {
            objectName: "albumFolderScope"
            text: "将" + panel.verb + "整个手机文件夹，包括其中的视频、文档、隐藏文件和子目录。"
                  + (panel.deleting ? "删除可能同步到云端及其他设备。" : "若只需操作图片，请进入相册选择。")
            color: panel.deleting ? Theme.danger : Theme.ink
            Layout.fillWidth: true; wrapMode: Text.Wrap
        }
        Rectangle {
            color: Theme.faint; radius: 12
            Layout.fillWidth: true; Layout.fillHeight: true
            ListView {
                id: view
                anchors.fill: parent; anchors.margins: 8
                clip: true; spacing: 4
                model: panel.service.rows
                header: OText {
                    width: view.width - 12
                    leftPadding: 8; topPadding: 4
                    text: backend.deviceName
                    color: Theme.muted; font.pixelSize: 12
                }
                boundsBehavior: Flickable.StopAtBounds
                ScrollBar.vertical: ScrollBar {}
                delegate: Column {
                    required property var modelData
                    width: view.width - 12; spacing: 3
                    leftPadding: 8; topPadding: 6; bottomPadding: 6
                    OText {
                        width: parent.width - 8
                        text: modelData.path
                        wrapMode: Text.WrapAnywhere
                    }
                    OText {
                        width: parent.width - 8; font.pixelSize: 12; color: Theme.muted
                        text: modelData.children + " 个可见项目  ·  " + modelData.modified
                    }
                }
            }
            OText {
                anchors.centerIn: parent
                visible: !view.count
                text: panel.service.loading ? "正在核对手机目录…" : "暂无可操作的文件夹"
                color: Theme.muted
            }
        }
        OText {
            color: Theme.muted; font.pixelSize: 12
            text: "目标目录  " + panel.service.destination + (panel.service.keepBoth ? "（同名保留两者）" : "（跳过同名项）")
            visible: !!panel.service.destination; Layout.fillWidth: true
            wrapMode: Text.WrapAnywhere; maximumLineCount: 2; elide: Text.ElideMiddle
        }
        TextField {
            id: renameField
            objectName: "albumNewName"
            visible: panel.rename
            enabled: panel.service.ready
            Layout.fillWidth: true; selectByMouse: true
            placeholderText: "输入文件夹名称"
            onTextChanged: confirm.checked = false
        }
        OText {
            Layout.fillWidth: true; visible: !!text
            color: Theme.danger; text: panel.service.error
            font.pixelSize: 12; wrapMode: Text.WrapAnywhere; maximumLineCount: 2
        }
        CheckBox {
            id: confirm
            objectName: "albumFolderConsent"
            enabled: panel.service.ready
            text: "我已核对上述 " + panel.service.rows.length + " 个文件夹及其操作范围"
            font.family: appFont
            palette.windowText: Theme.ink
        }
        RowLayout {
            Layout.alignment: Qt.AlignRight
            spacing: 10
            OButton { text: "取消"; quiet: true; onClicked: panel.close() }
            OButton {
                objectName: "submitAlbumFolder"
                primary: !panel.deleting
                textColor: panel.deleting ? Theme.danger : "white"
                text: panel.service.loading ? "核对中…" : panel.deleting ? "移至最近删除" : "确认" + panel.verb
                reason: !panel.service.ready ? "请先核对手机目录" : !confirm.checked ? "请确认整个文件夹的操作范围"
                      : panel.rename && !renameField.text.trim() ? "请输入新名称" : ""
                onClicked: panel.service.submit(renameField.text)
            }
        }
    }
}
