import QtQuick
import QtQuick.Controls
import QtQuick.Layouts
import "."

OPanel {
    id: verification
    function verifyFile(index, name, folder) {
        incomingId = ""
        verification.task = ""
        verification.fileIndex = index
        verification.revision = backend.fileRevision
        verification.fileName = name
        verification.isFolder = folder
        verification.open()
    }
    function verifyTask(row) {
        incomingId = ""
        fileIndex = -1
        task = row.id
        fileName = row.name
        isFolder = !!row.is_dir
        open()
    }
    function verifyIncoming(row) {
        incomingId = row.id
        fileName = row.name
        fileIndex = -1
        task = ""
        isFolder = false
        open()
    }
    property string incomingId: ""
    property string task: ""
    property int fileIndex: -1
    property int revision: -1
    property string fileName: ""
    property bool isFolder: false
    readonly property bool newDownload: fileIndex >= 0 || !!incomingId
    title: newDownload ? (isFolder ? "验证并下载文件夹" : "验证并下载文件") : "验证手机传输证书"
    Connections {
        target: backend
        function onDeviceSwitched() { verification.close() }
    }
    width: 454
    height: content.implicitHeight + 84
    ColumnLayout {
        id: content
        anchors.fill: parent
        anchors.leftMargin: 24
        anchors.rightMargin: 24
        anchors.bottomMargin: 22
        spacing: 18
        OText {
            objectName: "verifiedName"
            Layout.fillWidth: true
            font.weight: Font.Medium
            elide: Text.ElideMiddle
            text: verification.fileName
        }
        OText {
            Layout.fillWidth: true
            wrapMode: Text.Wrap
            lineHeight: 1.25
            objectName: "verifiedDescription"
            text: (backend.fileReady ? "" : "手机尚未返回完整的传输信息。")
                + (backend.transport === "usb"
                    ? "允许后，互联将通过已授权的 USB 调试（ADB）核对手机证书，再通过有线连接下载"
                    : "允许后，互联将通过已配对的无线调试（ADB）核对手机证书，再通过局域网下载")
                + (verification.isFolder ? "此文件夹及其全部子项。" : "这一个文件。")
                + "仅限本次任务，验证失败会停止下载。"
        }
        RowLayout {
            Layout.fillWidth: true
            spacing: 8
            OButton { text: "取消"; onClicked: verification.close() }
            Item { Layout.fillWidth: true }
            OButton {
                objectName: "plainRetry"
                visible: !verification.newDownload && backend.fileReady
                text: "普通重试"
                onClicked: { verification.close(); backend.transferAction(verification.task, "retry") }
            }
            OButton {
                objectName: "verifyAndRetry"
                text: verification.newDownload ? "允许并下载" : "允许并重试"
                primary: true
                onClicked: {
                    verification.close()
                    if (verification.incomingId)
                        backend.incomingFiles.act(verification.incomingId, "verified")
                    else if (verification.newDownload)
                        backend.downloadVerified(verification.fileIndex, verification.revision)
                    else backend.transferAction(verification.task, "verify")
                }
            }
        }
    }
}
