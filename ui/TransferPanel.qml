import QtQuick
import QtQuick.Controls
import QtQuick.Layouts
import "."

OPanel {
    id: panel
    width: 560; height: Math.min(488, parent.height - 50)
    title: "传输记录"
    signal verificationRequested(var task)
    ColumnLayout {
        anchors.fill: parent; anchors.leftMargin: 24; anchors.rightMargin: 24; anchors.bottomMargin: 18
        spacing: 10
        RowLayout {
            OText {
                Layout.fillWidth: true; color: Theme.muted; font.pixelSize: 13
                text: backend.activeTransfers ? "进行中 " + backend.activeTransfers + " 项" : "共 " + backend.transfers.length + " 项"
            }
            OButton {
                objectName: "clearTransfers"; text: "清除已结束记录"; quiet: true
                font.pixelSize: 12; implicitHeight: 28
                enabled: backend.transfers.length > backend.activeTransfers
                onClicked: backend.transferAction("", "clear")
            }
        }
        ListView {
            id: history
            Layout.fillWidth: true; Layout.fillHeight: true
            clip: true; model: backend.transfers
            ScrollBar.vertical: ScrollBar {}
            delegate: RowLayout {
                id: row
                required property var modelData
                required property int index
                width: history.width - 12; height: 74; spacing: 12
                Image { source: Qt.resolvedUrl(officialAssets + Theme.fileIcon(row.modelData)); Layout.preferredWidth: 34; Layout.preferredHeight: 34; fillMode: Image.PreserveAspectFit }
                ColumnLayout {
                    Layout.fillWidth: true; spacing: 4
                    OText { Layout.fillWidth: true; text: row.modelData.name; font.weight: Font.Medium; elide: Text.ElideMiddle }
                    OText {
                        Layout.fillWidth: true; font.pixelSize: 12
                        text: row.modelData.time + "  ·  " + row.modelData.label + "  ·  " + row.modelData.action + "  ·  " + row.modelData.status
                        color: row.modelData.state === "done" ? Theme.blue : row.modelData.retry ? Theme.danger : Theme.muted
                    }
                    Rectangle {
                        Layout.fillWidth: true; Layout.preferredHeight: 4; radius: 2; color: Theme.faint
                        visible: row.modelData.cancel && row.modelData.progress >= 0
                        Rectangle { width: parent.width * Math.max(0, row.modelData.progress); height: 4; radius: 2; color: Theme.blue }
                    }
                }
                OButton {
                    objectName: "transferButton-" + row.index
                    readonly property bool verify: row.modelData.state === "unverified"
                        || (row.modelData.action === "下载" && backend.verifiedDownloadReady
                            && (!row.modelData.is_dir || backend.verifiedFolderReady))
                    visible: row.modelData.cancel || row.modelData.retry
                    text: row.modelData.cancel ? "取消" : verify ? "验证并重试" : "重试"
                    quiet: true; textColor: Theme.blue
                    onClicked: {
                        if (!row.modelData.cancel && verify) panel.verificationRequested(row.modelData)
                        else backend.transferAction(row.modelData.id, row.modelData.cancel ? "cancel" : "retry")
                    }
                }
                OButton {
                    objectName: "locateTransfer-" + row.index
                    visible: !!row.modelData.saved && row.modelData.state === "done"
                    text: "定位"; quiet: true; textColor: Theme.blue
                    onClicked: backend.transferAction(row.modelData.id, "locate")
                }
            }
            OText { anchors.centerIn: parent; text: "暂无传输记录"; color: Theme.muted; visible: !parent.count }
        }
        OButton { Layout.alignment: Qt.AlignRight; text: "打开接收目录"; onClicked: backend.openDownloads() }
    }
}
