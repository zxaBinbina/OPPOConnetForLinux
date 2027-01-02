import QtQuick
import QtQuick.Layouts
import QtQuick.Controls
import "."

OPanel {
    id: panel
    objectName: "newFilesPanel"
    title: "新增文件提醒"
    width: Math.min(678, parent.width - 32)
    height: Math.min(524, parent.height - 32)
    readonly property var inbox: backend.incomingFiles
    signal settings()
    onClosed: verification.close()
    Connections {
        target: backend
        function onDeviceSwitched() { panel.close() }
        function onConnectionChanged() { if (!backend.connected) panel.close() }
    }
    Connections {
        target: panel.inbox
        function onChanged() {
            if (verification.visible && !panel.inbox.items.some(v => v.id === verification.incomingId &&
                    v.path === verification.incomingPath && v.name === verification.fileName))
                verification.close()
        }
    }
    ColumnLayout {
        anchors.fill: parent; anchors.leftMargin: 22; anchors.rightMargin: 20; anchors.bottomMargin: 18; spacing: 12
        OText {
            Layout.fillWidth: true; color: Theme.muted; font.pixelSize: 13
            text: "来自 " + backend.deviceName + "  ·  仅保留当前连接近 30 分钟的 12 条提醒"
        }
        ListView {
            id: list
            Layout.fillWidth: true; Layout.fillHeight: true; clip: true; spacing: 6
            model: panel.visible ? panel.inbox.items : []
            ScrollBar.vertical: ScrollBar {}
            OText {
                anchors.centerIn: parent; visible: !list.count; color: Theme.muted
                text: backend.fileReminders ? "暂无新增文件" : "新增文件提醒已关闭"
            }
            delegate: Rectangle {
                id: row
                required property var modelData
                required property int index
                readonly property bool ready: !!modelData.path && !modelData.pending
                width: list.width - 12; height: 76; radius: 12; color: Theme.panel
                RowLayout {
                    anchors.fill: parent; anchors.margins: 12; spacing: 8
                    Image {
                        Layout.preferredWidth: 44; Layout.preferredHeight: 44
                        source: row.modelData.thumbnail || (officialAssets + Theme.fileIcon(row.modelData))
                        sourceSize: Qt.size(96,96); fillMode: Image.PreserveAspectFit; cache: false; asynchronous: true
                    }
                    Column {
                        Layout.fillWidth: true; spacing: 5
                        OText { text: row.modelData.name; width: parent.width; font.weight: Font.Medium; elide: Text.ElideMiddle }
                        OText {
                            text: [row.modelData.when, row.modelData.size,
                                   row.modelData.pending ? "等待手机处理" : !row.ready ? "请在最近文件中查看" : ""]
                                .filter(v => !!v).join("  ·  ")
                            width: parent.width; font.pixelSize: 12; color: Theme.muted
                        }
                    }
                    OButton {
                        objectName: "newFileLocate-" + row.index; text: "所在目录"; quiet: true; visible: row.ready
                        reason: backend.managementReady ? "" : "请先授权文件管理"
                        hint: row.modelData.path
                        onClicked: if (panel.inbox.act(row.modelData.id, "locate")) panel.close()
                    }
                    OButton {
                        objectName: "newFilePreview-" + row.index; text: "预览"; quiet: true
                        visible: row.ready && row.modelData.preview &&
                            (backend.fileReady || backend.verifiedDownloadReady || (row.modelData.video && backend.phoneVideo.available))
                        onClicked: {
                            if (!backend.fileReady && !(row.modelData.video && backend.phoneVideo.available))
                                verification.verifyIncoming(row.modelData, "预览")
                            else if (panel.inbox.act(row.modelData.id, "preview")) panel.close()
                        }
                    }
                    OButton {
                        objectName: "newFileDownload-" + row.index; visible: row.ready
                        text: backend.fileReady ? "下载" : "验证并下载"
                        reason: backend.fileReady || backend.verifiedDownloadReady ? "" : "手机文件传输尚未就绪"
                        onClicked: backend.fileReady ? panel.inbox.act(row.modelData.id, "download")
                                                     : verification.verifyIncoming(row.modelData)
                    }
                }
            }
        }
        RowLayout {
            Layout.fillWidth: true
            OButton {
                objectName: "newFileClear"; text: "清空提醒"; quiet: true
                reason: list.count ? "" : "没有可清空的提醒"
                hint: "仅清除本机提醒，保留所有文件"; onClicked: panel.inbox.clear()
            }
            Item { Layout.fillWidth: true }
            OButton { text: "提醒设置"; onClicked: { panel.close(); panel.settings() } }
            OButton {
                objectName: "newFileRecent"; text: "全部最近文件"; primary: true
                reason: backend.managementReady ? "" : "请先授权文件管理"
                onClicked: { panel.close(); backend.openFiles() }
            }
        }
    }
    DownloadVerification { id: verification }
}
