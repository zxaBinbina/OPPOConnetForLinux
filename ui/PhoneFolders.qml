import QtQuick
import QtQuick.Layouts
import QtQuick.Controls
import "."

OPanel {
    id: panel
    readonly property var picker: backend.phoneFolders
    property bool moving: false
    property bool album: false
    property bool manual: false
    property int conflict: 3
    property string selection: ""
    width: Math.min(544, parent.width - 32)
    height: Math.min(518, parent.height - 32)
    title: moving ? "移动到手机文件夹" : "复制到手机文件夹"
    onClosed: picker.close()
    Component.onDestruction: if (backend) backend.phoneFolders.close()
    Connections {
        target: panel.picker
        function onInvalidated() { panel.close() }
    }
    function prepare(operation, indices, name) {
        album = operation.startsWith("album_")
        moving = operation === "move" || operation === "album_move"
        conflict = moving ? 1 : 3
        manual = false
        selection = indices.length === 1 ? name : "所选 " + indices.length + " 项"
        if (picker.begin(operation, indices, backend.fileRevision)) open()
    }
    function toggleManual() {
        manual = !manual
        if (manual) {
            pathField.text = picker.path
            pathField.forceActiveFocus()
            pathField.selectAll()
        } else picker.browse(pathField.text)
    }
    ColumnLayout {
        anchors.fill: parent
        anchors.leftMargin: 24; anchors.rightMargin: 24; anchors.bottomMargin: 18
        spacing: 10
        OText {
            text: backend.deviceName + "  ·  " + panel.selection + (panel.album ? "（整个所在文件夹）" : "")
            Layout.fillWidth: true; elide: Text.ElideMiddle; color: Theme.muted
        }
        RowLayout {
            Layout.fillWidth: true; spacing: 6
            OButton {
                visible: !panel.manual; objectName: "folderUp"
                text: "上一级"; quiet: true
                reason: panel.picker.canGoUp ? "" : "已在内部存储根目录"
                onClicked: panel.picker.up()
            }
            OText {
                visible: !panel.manual; objectName: "folderPath"
                Layout.fillWidth: true; elide: Text.ElideLeft
                text: panel.picker.path
            }
            TextField {
                id: pathField; objectName: "folderInput"
                Layout.fillWidth: true; visible: panel.manual
                selectByMouse: true; placeholderText: "输入完整手机路径"
                onAccepted: panel.toggleManual()
            }
            OButton {
                quiet: true; textColor: Theme.blue; objectName: "folderManual"
                text: panel.manual ? "浏览目录" : "输入路径"
                onClicked: panel.toggleManual()
            }
        }
        Rectangle {
            Layout.fillHeight: true; Layout.fillWidth: true
            border.color: Theme.line; color: Theme.card; radius: 10
            ListView {
                id: folders
                anchors.fill: parent; anchors.margins: 5
                visible: !panel.manual && !panel.picker.loading
                model: panel.picker.folders
                clip: true; boundsBehavior: Flickable.StopAtBounds
                ScrollBar.vertical: ScrollBar {}
                delegate: OButton {
                    id: entry
                    required property var modelData
                    required property int index
                    objectName: "destination-" + index
                    width: folders.width - 12; height: 38
                    quiet: true; text: modelData.name
                    contentItem: RowLayout {
                        spacing: 10
                        Image {
                            Layout.leftMargin: 10
                            Layout.preferredWidth: 24; Layout.preferredHeight: 24
                            source: officialAssets + "folder.png"
                            fillMode: Image.PreserveAspectFit; mipmap: true
                        }
                        OText { Layout.fillWidth: true; text: entry.text; elide: Text.ElideMiddle }
                        OText { Layout.rightMargin: 10; text: "›"; color: Theme.muted; font.pixelSize: 18 }
                    }
                    onClicked: panel.picker.browse(modelData.path)
                }
            }
            OText {
                anchors.centerIn: parent; width: parent.width - 36
                visible: panel.manual || panel.picker.loading || !folders.count
                horizontalAlignment: Text.AlignHCenter; color: Theme.muted; wrapMode: Text.Wrap
                text: panel.manual ? "确认后将直接使用输入的目录。按回车可先浏览内部存储目录。" :
                      panel.picker.loading ? "正在读取文件夹" :
                      panel.picker.valid ? "此目录没有可选的子文件夹" : "请重新读取目录或输入路径"
            }
        }
        RowLayout {
            visible: !panel.manual
            Layout.fillWidth: true
            OButton {
                objectName: "folderRefresh"; quiet: true; text: "刷新"
                onClicked: panel.picker.browse(panel.picker.path)
            }
            Item { Layout.fillWidth: true }
            OButton {
                objectName: "folderPrev"; quiet: true; text: "上一页"
                reason: panel.picker.page > 1 && !panel.picker.loading ? "" : "没有上一页"
                onClicked: panel.picker.turn(-1)
            }
            OText { text: "第 " + panel.picker.page + " 页"; color: Theme.muted }
            OButton {
                objectName: "folderNext"; quiet: true; text: "下一页"
                reason: panel.picker.hasNext && !panel.picker.loading ? "" : "没有下一页"
                onClicked: panel.picker.turn(1)
            }
        }
        OText {
            visible: !!text; Layout.fillWidth: true
            text: panel.picker.error; color: Theme.danger
            font.pixelSize: 12; wrapMode: Text.WrapAnywhere; maximumLineCount: 2
        }
        RowLayout {
            Layout.fillWidth: true
            OText { text: "同名时" }
            OButton {
                objectName: "keepBoth"; text: "保留两者"; active: panel.conflict === 1
                quiet: true; onClicked: panel.conflict = 1
            }
            OButton {
                objectName: "skipExisting"; text: "跳过"; active: panel.conflict === 3
                quiet: true; onClicked: panel.conflict = 3
            }
            Item { Layout.fillWidth: true }
            OButton { text: "取消"; onClicked: panel.close() }
            OButton {
                objectName: "useFolder"; primary: true; text: panel.album ? "下一步" : panel.moving ? "移动到此处" : "复制到此处"
                reason: (panel.manual ? pathField.text.trim().length > 0 : panel.picker.valid) ? "" : "请选择目标目录"
                onClicked: if (panel.picker.submit(panel.manual ? pathField.text : panel.picker.path,
                                                panel.conflict, panel.manual)) panel.close()
            }
        }
    }
}
