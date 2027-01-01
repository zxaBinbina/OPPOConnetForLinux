import QtQuick
import QtQuick.Controls
import QtQuick.Layouts
import "."

OPanel {
    id: verification
    function verifyFile(index, name) {
        verification.task = ""
        verification.fileIndex = index
        verification.revision = backend.fileRevision
        verification.fileName = name
        verification.open()
    }
    function verifyTask(id) {
        fileIndex = -1
        task = id
        fileName = ""
        open()
    }
    property string task: ""
    property int fileIndex: -1
    property int revision: -1
    property string fileName: ""
    readonly property bool singleFile: fileIndex >= 0
    title: singleFile ? "验证并下载文件" : "验证手机传输证书"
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
            visible: verification.singleFile
            Layout.fillWidth: true
            font.weight: Font.Medium
            elide: Text.ElideMiddle
            text: verification.fileName
        }
        OText {
            Layout.fillWidth: true
            wrapMode: Text.Wrap
            lineHeight: 1.25
            text: verification.singleFile
                  ? "手机尚未返回完整的传输信息。允许后，互联会通过已配对的无线调试（ADB）核对手机证书，再通过局域网下载这一个文件。验证失败会停止下载。"
                  : "请在手机上开启无线调试，并确认这台电脑已配对。允许后，互联会通过 ADB 核对当前手机的传输证书，再通过局域网重试下载。只对本次连接有效。"
        }
        RowLayout {
            Layout.fillWidth: true
            spacing: 8
            OButton { text: "取消"; onClicked: verification.close() }
            Item { Layout.fillWidth: true }
            OButton {
                objectName: "plainRetry"
                visible: !verification.singleFile && backend.fileReady
                text: "普通重试"
                onClicked: { verification.close(); backend.transferAction(verification.task, "retry") }
            }
            OButton {
                objectName: "verifyAndRetry"
                text: verification.singleFile ? "允许并下载" : "允许并重试"
                primary: true
                onClicked: {
                    verification.close()
                    if (verification.singleFile)
                        backend.downloadVerified(verification.fileIndex, verification.revision)
                    else backend.transferAction(verification.task, "verify")
                }
            }
        }
    }
}
