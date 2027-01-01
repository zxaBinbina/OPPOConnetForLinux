import QtQuick
import QtQuick.Controls
import QtQuick.Layouts
import "."

ColumnLayout {
    id: pane
    required property bool attachments
    signal switchMode(string target)
    readonly property var search: backend.noteSearch
    RowLayout {
        Layout.fillWidth: true
        OButton { text: "正文"; quiet: true; active: !pane.attachments; onClicked: pane.switchMode("notes") }
        OButton { text: "附件"; objectName: "noteAttachments"; quiet: true; active: pane.attachments; onClicked: pane.switchMode("attachments") }
        Item { Layout.fillWidth: true }
        BusyIndicator { running: pane.search.busy; visible: running; implicitHeight: 24; implicitWidth: 24 }
        OText {
            Layout.maximumWidth: pane.width * 0.5
            color: Theme.muted; font.pixelSize: 13
            text: pane.search.hint || "搜索当前 OPPO 账号的云便签"
        }
        OButton { visible: pane.search.busy; text: "停止"; onClicked: pane.search.clear() }
        OButton { visible: !backend.accountLoggedIn; text: "登录"; primary: true; onClicked: backend.openAccountLogin() }
    }
    ListView {
        id: results
        Layout.fillWidth: true; Layout.fillHeight: true
        clip: true; spacing: 6
        ScrollBar.vertical: ScrollBar {}
        model: pane.search.results.map((record, idx) => ({record, idx, rev: pane.search.revision}))
        delegate: Rectangle {
            id: row
            required property var modelData
            readonly property var entry: modelData.record
            function act(action) { pane.search.action(modelData.rev, modelData.idx, action) }
            width: results.width - 12; height: 80; color: Theme.card; radius: 10
            RowLayout {
                anchors.fill: parent; anchors.margins: 12
                spacing: 10
                Image {
                    Layout.preferredWidth: 32; Layout.preferredHeight: 32
                    source: officialAssets + (pane.attachments ? Theme.fileIcon(row.entry) : "sidebar_sticky_notes.png")
                }
                ColumnLayout {
                    Layout.fillWidth: true
                    OText { Layout.fillWidth: true; font.weight: Font.Medium; text: row.entry.name }
                    OText { Layout.fillWidth: true; color: Theme.muted; font.pixelSize: 13; text: row.entry.detail.replace(/\s+/g, " ") }
                }
                OButton {
                    visible: row.entry.downloadable; text: "下载"; quiet: true
                    enabled: !pane.search.busy
                    onClicked: row.act("download")
                }
                OButton { text: "在便签中打开"; objectName: "openNote-" + row.modelData.idx; onClicked: row.act("open") }
            }
        }
        footer: OButton {
            visible: pane.search.more && !pane.search.busy
            height: visible ? 36 : 0
            text: "加载更多"; quiet: true; onClicked: pane.search.nextPage()
        }
    }
}
