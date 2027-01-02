import QtQuick
import QtQuick.Layouts
import "."

OPanel {
    id: panel
    objectName: "editReview"
    title: confirm ? "确认覆盖手机原件" : "核对编辑版本"
    width: Math.min(550, parent.width - 32)
    height: Math.min(422, parent.height - 24)
    readonly property var checks: backend.editChecks
    readonly property var rows: checks.issues
    property int index: 0
    readonly property var entry: rows[index] || ({})
    property string confirmId: ""
    property string downloadId: ""
    readonly property bool confirm: !!confirmId && confirmId === entry.id
    property string hint: ""
    Timer { id: arm; interval: 650 }
    onConfirmChanged: if (confirm) arm.restart(); else arm.stop()
    onOpened: { index = 0; confirmId = ""; hint = "" }
    onClosed: { confirmId = ""; downloadId = ""; validation.close() }
    onRowsChanged: {
        confirmId = ""
        downloadId = ""
        validation.close()
        if (!rows.length) close()
        else if (index >= rows.length) index = 0
    }
    function proceed(action) {
        const id = panel.entry.id
        if (!id || (action === "replace" && (confirmId !== id || arm.running))) return
        confirmId = ""
        hint = ""
        if (!checks.resolve(id, action)) hint = "请检查设备连接，等待其他传输结束后再试。"
        else if (action === "download" || action === "verify") hint = "已加入下载队列，不会覆盖电脑上的编辑副本。"
    }
    DownloadVerification {
        id: validation
        onExternalConfirmed: {
            if (panel.visible && panel.downloadId === panel.entry.id) panel.proceed("verify")
            panel.downloadId = ""
        }
    }
    ColumnLayout {
        anchors.fill: parent
        anchors.leftMargin: 24; anchors.rightMargin: 24; anchors.bottomMargin: 18
        spacing: 10
        RowLayout {
            Layout.fillWidth: true
            Image {
                source: panel.entry.name ? Qt.resolvedUrl(officialAssets + Theme.fileIcon(panel.entry)) : ""
                Layout.preferredWidth: 36; Layout.preferredHeight: 36; fillMode: Image.PreserveAspectFit
            }
            OText {
                text: panel.entry.name || ""; Layout.fillWidth: true; font.pixelSize: 16
                font.weight: Font.Medium; elide: Text.ElideMiddle
            }
            OButton {
                visible: panel.rows.length > 1 && !panel.confirm
                text: (panel.index + 1) + " / " + panel.rows.length + "  下一项"
                quiet: true; textColor: Theme.blue
                onClicked: { panel.index = (panel.index + 1) % panel.rows.length; panel.hint = "" }
            }
        }
        OText {
            Layout.fillWidth: true; wrapMode: Text.WordWrap
            text: panel.confirm ? "将用电脑上的编辑副本替换手机原件。手机上的修改可能丢失。" : panel.entry.reason || ""
            color: panel.confirm ? Theme.danger : Theme.ink
        }
        Rectangle {
            color: Theme.faint; radius: 12
            Layout.fillWidth: true; Layout.preferredHeight: 132
            Column {
                anchors.fill: parent; anchors.margins: 14; spacing: 6
                OText { text: backend.deviceName + (panel.entry.phoneDate ? "  ·  " + panel.entry.phoneDate + "  ·  " + panel.entry.phoneSize : ""); color: Theme.muted; width: parent.width; elide: Text.ElideMiddle; font.pixelSize: 12 }
                OText { text: panel.entry.remote || ""; width: parent.width; elide: Text.ElideMiddle }
                OText { text: "本机副本" + (panel.entry.localDate ? "  ·  " + panel.entry.localDate + "  ·  " + panel.entry.localSize : ""); color: Theme.muted; width: parent.width; elide: Text.ElideMiddle; font.pixelSize: 12; topPadding: 6 }
                OText { text: panel.entry.local || ""; width: parent.width; elide: Text.ElideMiddle }
            }
        }
        RowLayout {
            Layout.fillWidth: true
            visible: !panel.confirm
            OButton {
                objectName: "editKeepPhone"; quiet: true; textColor: Theme.blue
                text: !backend.fileReady && backend.verifiedDownloadReady ? "验证并另存手机副本" : "另存手机副本"
                reason: backend.fileReady || backend.verifiedDownloadReady ? "" : "请先恢复文件传输服务"
                onClicked: {
                    if (backend.fileReady) panel.proceed("download")
                    else {
                        panel.downloadId = panel.entry.id
                        validation.verifyResult(panel.entry.name, "下载", 0, -1)
                    }
                }
            }
            OText { Layout.fillWidth: true; font.pixelSize: 12; color: Theme.muted; wrapMode: Text.WordWrap; text: panel.hint || "保留两份，便于比较修改。" }
        }
        Item { Layout.fillHeight: true }
        RowLayout {
            Layout.alignment: Qt.AlignRight; spacing: 10
            OButton {
                objectName: "editKeepLocal"
                text: panel.confirm ? "取消" : "停止此项回写"; quiet: true
                onClicked: panel.confirm ? panel.confirmId = "" : panel.proceed("keep")
            }
            OButton {
                objectName: "editCheck"
                text: "重新核对"; visible: !panel.confirm; primary: !panel.entry.canReplace
                onClicked: panel.proceed("check")
            }
            OButton {
                objectName: "editReplace"
                visible: !!panel.entry.canReplace
                text: panel.confirm ? "确认覆盖" : "使用电脑版本"
                textColor: Theme.danger
                reason: arm.running ? "请先核对要替换的文件" :
                    backend.fileBusy || backend.activeTransfers ? "请等待文件操作和传输结束" : ""
                onClicked: {
                    if (panel.confirm) panel.proceed("replace")
                    else panel.confirmId = panel.entry.id
                }
            }
        }
    }
}
