import QtQuick
import QtQuick.Controls
import QtQuick.Dialogs
import QtQuick.Layouts
import "."

ColumnLayout {
    id: pane
    required property bool attachments
    signal switchMode(string target)
    readonly property var search: backend.noteSearch
    readonly property var transfers: search.downloads
    property var selected: []
    property bool allPages: false
    property int anchorIndex: -1
    readonly property var available: search.results.map((r, i) => r.downloadable ? i : -1).filter(i => i >= 0)
    readonly property bool canSave: selected.length > 0 && !search.busy && !transfers.busy
    spacing: 8

    function selectAll(value) {
        allPages = value
        selected = value ? available.slice() : []
        anchorIndex = selected.length ? selected[selected.length - 1] : -1
    }
    function select(index, shift, keep) {
        if (available.indexOf(index) < 0) return
        allPages = false
        if (shift && anchorIndex >= 0) {
            const start = Math.min(index, anchorIndex), end = Math.max(index, anchorIndex)
            let range = available.filter(i => i >= start && i <= end)
            selected = keep ? selected.filter(i => range.indexOf(i) < 0).concat(range) : range
        } else {
            selected = selected.indexOf(index) >= 0 ? selected.filter(i => i !== index) : selected.concat([index])
            anchorIndex = index
        }
    }
    Connections {
        target: pane.search
        function onChanged() {
            if (!pane.search.results.length) {
                pane.selectAll(false)
                results.positionViewAtBeginning()
                choose.close()
            } else if (pane.allPages) pane.selectAll(true)
        }
    }
    FolderDialog {
        id: choose
        title: "选择附件保存目录"
        property int revision: -1
        property var snapshot: []
        onAccepted: pane.search.save(revision, snapshot, selectedFolder)
        onRejected: snapshot = []
    }
    Shortcut {
        sequence: "Ctrl+A"; enabled: pane.attachments && results.activeFocus
        onActivated: pane.selectAll(true)
    }
    RowLayout {
        Layout.fillWidth: true
        OButton { text: "正文"; quiet: true; active: !pane.attachments; onClicked: pane.switchMode("notes") }
        OButton { text: "附件"; objectName: "noteAttachments"; quiet: true; active: pane.attachments; onClicked: pane.switchMode("attachments") }
        Item { Layout.fillWidth: true }
        BusyIndicator { running: pane.search.busy; visible: running; implicitHeight: 24; implicitWidth: 24 }
        OText {
            objectName: "noteSearchHint"
            Layout.maximumWidth: pane.width * 0.56
            color: Theme.muted; font.pixelSize: 13
            text: pane.search.hint || "搜索当前 OPPO 账号的云便签"
        }
        OButton { visible: pane.search.busy; text: "停止"; onClicked: pane.search.cancelPage() }
        OButton { visible: !backend.accountLoggedIn; text: "登录"; primary: true; onClicked: backend.openAccountLogin() }
    }
    RowLayout {
        visible: pane.attachments && pane.available.length > 0
        Layout.fillWidth: true
        CheckBox {
            objectName: "selectAllNotes"
            text: "全选"
            checkState: !pane.selected.length ? Qt.Unchecked :
                        pane.selected.length === pane.available.length ? Qt.Checked : Qt.PartiallyChecked
            onClicked: {
                results.forceActiveFocus()
                pane.selectAll(pane.selected.length !== pane.available.length)
            }
        }
        OText {
            Layout.fillWidth: true
            color: Theme.muted; font.pixelSize: 13
            text: "已选 " + pane.selected.length + " 项" + (pane.allPages && pane.search.more ? "，含后续加载的附件" : "")
        }
        OButton {
            objectName: "saveSelectedNotes"
            enabled: pane.canSave
            text: "保存到接收目录"; primary: true
            onClicked: pane.search.save(pane.search.revision, pane.selected, "")
        }
        OButton {
            objectName: "saveNotesAs"
            enabled: pane.canSave; text: "另存到…"
            onClicked: {
                choose.revision = pane.search.revision
                choose.snapshot = pane.selected.slice()
                choose.open()
            }
        }
    }
    ListView {
        id: results
        objectName: "noteRows"
        Layout.fillWidth: true; Layout.fillHeight: true
        clip: true; spacing: 6
        ScrollBar.vertical: ScrollBar {}
        model: pane.search.results.map((record, idx) => ({record, idx, rev: pane.search.revision}))
        delegate: Rectangle {
            id: row
            required property var modelData
            readonly property var entry: modelData.record
            readonly property bool chosen: pane.selected.indexOf(modelData.idx) >= 0
            function act(action) { pane.search.action(modelData.rev, modelData.idx, action) }
            width: results.width - 12; height: entry.meta ? 88 : 76
            color: chosen ? (Theme.dark ? "#193852" : "#e7f3ff") : Theme.card
            border.color: chosen ? Theme.blue : "transparent"; radius: 10
            MouseArea {
                anchors.fill: parent
                onClicked: event => {
                    results.forceActiveFocus()
                    if (row.entry.downloadable)
                        pane.select(row.modelData.idx, !!(event.modifiers & Qt.ShiftModifier),
                                    !!(event.modifiers & Qt.ControlModifier))
                }
                onDoubleClicked: row.act("open")
            }
            RowLayout {
                anchors.fill: parent; anchors.margins: 12
                spacing: 10
                CheckBox {
                    objectName: "selectNote-" + row.modelData.idx
                    visible: pane.attachments; enabled: row.entry.downloadable
                    checked: row.chosen
                    Accessible.name: row.entry.name
                    onClicked: {
                        results.forceActiveFocus()
                        pane.select(row.modelData.idx, false, true)
                    }
                }
                Image {
                    id: picture
                    objectName: "noteIcon-" + row.modelData.idx
                    property string thumb: ""
                    Layout.preferredWidth: 36; Layout.preferredHeight: 36
                    fillMode: Image.PreserveAspectFit
                    source: thumb || (officialAssets + (pane.attachments ? Theme.fileIcon(row.entry) : "sidebar_sticky_notes.png"))
                    cache: !thumb
                    function request() {
                        thumb = pane.attachments || !visible ? "" :
                                pane.search.thumbnails.want(row.modelData.rev, row.modelData.idx)
                    }
                    Component.onCompleted: request()
                    onVisibleChanged: if (row.modelData) request()
                    Connections {
                        target: pane.search.thumbnails
                        function onReady(revision, index, url) {
                            if (row.modelData.rev === revision && row.modelData.idx === index) picture.thumb = url
                        }
                    }
                }
                ColumnLayout {
                    Layout.fillWidth: true; spacing: 2
                    OText {
                        Layout.fillWidth: true; font.weight: Font.Medium
                        textFormat: Text.StyledText; text: row.entry.markedName
                    }
                    OText {
                        Layout.fillWidth: true; color: Theme.muted; font.pixelSize: 13
                        visible: !!row.entry.detail
                        textFormat: Text.StyledText
                        text: (pane.attachments ? "来自 " : "") + row.entry.markedDetail
                    }
                    OText {
                        Layout.fillWidth: true; color: Theme.muted; font.pixelSize: 12
                        visible: !!row.entry.meta; text: row.entry.meta
                    }
                }
                OButton {
                    objectName: "saveNote-" + row.modelData.idx
                    visible: row.entry.downloadable && pane.selected.length < 2
                    text: "下载"; quiet: true; enabled: !pane.transfers.busy
                    onClicked: row.act("download")
                }
                OButton {
                    text: "在便签中打开"; objectName: "openNote-" + row.modelData.idx
                    onClicked: row.act("open")
                }
            }
        }
        footer: OButton {
            objectName: "noteMore"
            visible: pane.search.more && !pane.search.busy
            height: visible ? 36 : 0
            text: "加载更多"; quiet: true; onClicked: pane.search.nextPage()
        }
    }
}
