import QtQuick
import QtQuick.Controls
import QtQuick.Dialogs
import QtQuick.Layouts
import "."

ColumnLayout {
    id: pane
    required property bool local
    signal run()
    readonly property var search: backend.search
    spacing: 10
    LocalSearchDialog {
        id: localDialog
        onRefresh: pane.run()
    }
    DownloadVerification {
        id: verification
        onExternalConfirmed: (revision, index) => pane.search.act(revision, index, "verified")
    }

    FolderDialog {
        id: choose
        title: "选择搜索范围"
        onAccepted: { pane.search.choose(selectedFolder); pane.run() }
    }
    RowLayout {
        Layout.fillWidth: true
        visible: pane.local
        OText { text: "范围"; color: Theme.muted }
        OText { text: pane.search.folder; Layout.fillWidth: true; elide: Text.ElideMiddle }
        OButton { text: "选择目录"; quiet: true; onClicked: choose.open() }
        OButton {
            visible: pane.search.folder !== "常用文件夹"
            text: "恢复默认"; quiet: true
            onClicked: { pane.search.choose(""); pane.run() }
        }
    }
    RowLayout {
        Layout.fillWidth: true
        BusyIndicator { running: pane.search.busy; visible: running; implicitHeight: 22; implicitWidth: 22 }
        OText {
            Layout.fillWidth: true
            objectName: "searchStatus"
            text: pane.search.hint || (pane.local ? "按回车搜索文件名，跳过隐藏项和符号链接" : "输入问题，搜索手机上的图片、文档和便签")
            color: Theme.muted; font.pixelSize: 13
        }
        OButton { visible: pane.search.busy; text: "停止"; quiet: true; onClicked: pane.search.clear() }
        OButton {
            visible: !!pane.search.answer
            text: "复制回答"; quiet: true; onClicked: backend.copy(pane.search.answer)
        }
    }

    ScrollView {
        Layout.fillWidth: true
        Layout.preferredHeight: Math.min(190, answer.implicitHeight + 8)
        visible: pane.search.answer.length > 0
        contentWidth: availableWidth
        clip: true
        TextArea {
            id: answer
            objectName: "phoneAnswer"
            readOnly: true; selectByMouse: true
            text: pane.search.answer; textFormat: TextEdit.PlainText
            wrapMode: TextEdit.Wrap
            color: Theme.ink; padding: 14
            background: Rectangle { color: Theme.card; radius: 10 }
        }
    }
    ListView {
        id: results
        objectName: "extendedResults"
        Layout.fillWidth: true; Layout.fillHeight: true
        clip: true; spacing: 4
        ScrollBar.vertical: ScrollBar {}
        model: {
            const rows = pane.search.results
            const rev = pane.search.revision
            return rows.map((item, idx) => ({item, idx, rev}))
        }
        delegate: Rectangle {
            id: row
            required property var modelData
            readonly property var entry: modelData.item
            function act(action) { pane.search.act(modelData.rev, modelData.idx, action) }
            width: results.width - 10; height: 64; radius: 9; color: Theme.card
            RowLayout {
                anchors.fill: parent; anchors.margins: 10
                spacing: 8
                Image {
                    source: officialAssets + Theme.fileIcon(row.entry)
                    Layout.preferredWidth: 36; Layout.preferredHeight: 36; fillMode: Image.PreserveAspectFit
                }
                ColumnLayout {
                    Layout.fillWidth: true
                    OText { Layout.fillWidth: true; text: row.entry.name }
                    OText {
                        Layout.fillWidth: true; font.pixelSize: 12; color: Theme.muted; elide: Text.ElideMiddle
                        text: (pane.local ? row.entry.modified : row.entry.kind) + "   " + row.entry.detail
                    }
                }
                OButton { visible: !!row.entry.path; quiet: true; text: "所在目录"; onClicked: row.act("locate") }
                OButton {
                    visible: pane.local; quiet: true
                    text: "发送"; reason: !backend.uploadReady ? "手机文件传输尚未就绪" : ""
                    onClicked: row.act("send")
                }
                OButton {
                    visible: pane.local
                    objectName: "localMore-" + row.modelData.idx
                    artwork: "more_menu_header.svg"; hint: "更多操作"; quiet: true
                    onClicked: localActions.open()
                    OMenu {
                        id: localActions
                        x: parent.width - width
                        y: parent.height + 4
                        entries: [
                            {key:"choose", label:"打开方式", reason:row.entry.is_dir ? "请选择文件" : ""},
                            {key:"copy", label:"复制"},
                            {key:"rename", label:"重命名"},
                            {key:"move", label:"移动到…"},
                            {key:"details", label:"详细信息"},
                            {key:"trash", label:"移到回收站", danger:true}
                        ]
                        onPicked: key => {
                            if (key === "choose" || key === "copy") row.act(key)
                            else localDialog.prepare(key, row.modelData)
                        }
                    }
                }
                OButton {
                    objectName: "searchResult-" + row.modelData.idx
                    readonly property bool verify: !pane.local && !!row.entry.path && !backend.fileReady && backend.verifiedDownloadReady
                    text: pane.local ? "打开" : verify ? "验证并下载" : row.entry.path ? "下载" : "复制"
                    reason: !verify && !pane.local && row.entry.path && !backend.fileReady ? "手机文件传输尚未就绪" : ""
                    onClicked: {
                        if (verify) verification.verifyResult(row.entry.name, "下载", row.modelData.rev, row.modelData.idx)
                        else row.act(pane.local ? "open" : row.entry.path ? "download" : "copy")
                    }
                }
            }
        }
        OText {
            visible: !results.count && !pane.search.busy && !pane.search.answer
            text: pane.search.results.length ? "没有匹配此类型的文件" : "暂无结果"
            anchors.centerIn: parent; color: Theme.muted
        }
    }
}
