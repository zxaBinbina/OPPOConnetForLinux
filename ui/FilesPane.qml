import QtQuick
import QtQuick.Controls
import QtQuick.Layouts
import QtQuick.Dialogs
import "."

Item {
    id: pane
    property bool searching: false
    property alias searchTerm: query.text
    property string scope: "phone"
    readonly property bool extendedSearch: searching && scope !== "phone"
    readonly property bool notesSearch: scope === "notes" || scope === "attachments"
    property string submittedTerm: ""
    function clearSearch() {
        submittedTerm = ""
        backend.search.clear()
        backend.noteSearch.clear()
    }
    function refine() {
        if (!submittedTerm || submittedTerm !== query.text.trim()) return
        if (notesSearch) backend.noteSearch.start(scope, submittedTerm, filters.period)
        else if (scope === "local") backend.search.local(submittedTerm, filters.kind, filters.period, filters.order)
    }
    function searchIn(target, term) {
        query.text = term
        scope = target
        clearSelection()
        clearSearch()
        submittedTerm = term.trim()
        if (submittedTerm) submitted(term)
        if (target === "phone") {
            backend.searchPhone(term)
        } else {
            backend.endSearch()
            if (notesSearch || target === "local") refine()
            else if (term.trim()) backend.search.ask(term)
            else backend.search.clear()
        }
        query.forceActiveFocus()
    }
    readonly property bool grid: backend.fileGrid
    property bool typesOpen: true
    property bool sourcesOpen: false
    property bool editingPath: false
    readonly property var directory: backend.files
    property var selected: []
    property int startIndex: -1
    readonly property var entry: selected.length === 1 ? pane.directory[selected[0]] : null
    readonly property string offline: !backend.connected ? "请先连接手机" : !backend.managementReady ? "请在手机上允许文件访问" : ""
    readonly property string transferReason: offline || (!backend.fileReady ? "手机文件传输服务尚未就绪" : "")
    readonly property string uploadReason: offline || (!backend.uploadReady ? "手机文件发送服务尚未就绪" : "")
    readonly property var metadata: backend.fileMetadata
    readonly property var categories: metadata.menu
    readonly property bool observing: visible && !searching && !!Window.window && Window.window.visible
        && Window.window.visibility !== Window.Minimized
    readonly property bool deferUpdates: selected.length > 0 || editingPath || phoneDialog.visible || pasteReview.visible ||
        destination.visible || editReview.visible || albumReview.visible || view.dragging || !view.atYBeginning
    function updateWatch() { if (backend) backend.fileWatch.view(observing, deferUpdates) }
    onObservingChanged: updateWatch()
    onDeferUpdatesChanged: updateWatch()
    Component.onCompleted: {
        metadata.setActive(!extendedSearch)
        updateWatch()
    }
    onExtendedSearchChanged: if (metadata) metadata.setActive(!extendedSearch)
    readonly property var results: {
        if (searching && scope === "phone")
            return backend.search.phoneIndices(backend.fileRevision, backend.searchWord ? "" : query.text,
                                               filters.kind, filters.period, filters.source, filters.order)
        let items = pane.directory
        const indices = []
        for (let i = 0; i < items.length; ++i) indices.push(i)
        return indices
    }
    readonly property string categoryTitle: {
        let current = categories.find(c => c.key === backend.fileCategory)
        return current ? current.label : backend.fileCategory ? "来源已变化" : "全部文件"
    }
    readonly property var breadcrumbs: {
        if (backend.albumName) return [{name: "图片"}, {name: backend.albumName}]
        if (backend.fileCategory !== 0) return [{name: categoryTitle}]
        const storage = "/storage/emulated/0"
        const local = backend.remotePath === storage || backend.remotePath.startsWith(storage + "/")
        const root = local ? storage : ""
        const parts = backend.remotePath.slice(root.length).split("/").filter(Boolean)
        const items = [{name: local ? "全部文件" : "/", path: root || "/"}]
        for (let i = 0; i < parts.length; i++)
            items.push({name: parts[i], path: root + "/" + parts.slice(0, i + 1).join("/")})
        return items
    }
    signal back()
    signal submitted(string term)
    signal connectDevice()
    onResultsChanged: { clearSelection(); view.positionViewAtBeginning() }

    function focusSearch() { query.forceActiveFocus(); query.selectAll() }
    function clearSelection() { selected = []; startIndex = -1 }
    function select(position, modifiers) {
        let id = results[position]
        if (modifiers & Qt.ShiftModifier && startIndex >= 0) {
            selected = results.slice(Math.min(position, startIndex), Math.max(position, startIndex) + 1)
        } else {
            startIndex = position
            if (modifiers & Qt.ControlModifier) {
                selected = selected.includes(id) ? selected.filter(item => item !== id) : selected.concat([id])
            } else selected = [id]
        }
    }
    function exportCopies(action) {
        if (pane.trash || pane.exportReason) return
        const result = backend.desktopFiles.selection(pane.Window.window, selected, backend.fileRevision, action)
        if (result === "verify" && pane.entry) verification.verifyFile(selected[0], entry.name, entry.is_dir)
    }
    function openEntry(index) {
        if (index === undefined || !backend.managementReady || !pane.directory[index]) return
        if (trash) { pane.selected = [index]; operate("restore"); return }
        const item = pane.directory[index]
        if (verifyDownload && !item.is_dir && !item.bucket && !backend.phoneVideo.playable(index, backend.fileRevision)) {
            verification.verifyFile(index, item.name, false, backend.canPreview(item.name) ? "预览" : "下载")
            return
        }
        const folder = searching && pane.directory[index].is_dir
        backend.openEntry(index)
        if (folder) backend.navigate("files")
    }
    function selectCategory(category) {
        if (category === -1) typesOpen = !typesOpen
        else if (category === -2) sourcesOpen = !sourcesOpen
        else {
            editingPath = false
            query.clear()
            backend.selectCategory(category)
            if (searching) backend.navigate("files")
        }
    }
    function sortArrow(order) {
        if (pane.searching || order !== backend.fileSort) return ""
        return (order === 0 || order === 2) !== backend.fileReverse ? "  ↑" : "  ↓"
    }
    component FileHeading: AbstractButton {
        required property int order
        objectName: "heading-" + order
        implicitHeight: 36
        enabled: !pane.searching && !pane.actionReason
        hoverEnabled: true
        Accessible.name: text + pane.sortArrow(order)
        contentItem: OText {
            text: parent.text + pane.sortArrow(parent.order)
            font.pixelSize: 12
            color: parent.hovered && parent.enabled || parent.visualFocus ? Theme.blue : Theme.muted
            verticalAlignment: Text.AlignVCenter
        }
        HoverHandler { cursorShape: parent.enabled ? Qt.PointingHandCursor : Qt.ArrowCursor }
        onClicked: backend.sortFiles(order)
    }
    Shortcut { sequence: "Ctrl+A"; enabled: view.activeFocus; onActivated: pane.selected = pane.results.slice() }
    Shortcut { sequence: "Ctrl+L"; enabled: !pane.searching && !pane.offline; onActivated: pane.editPath() }
    Shortcut { sequence: "F5"; enabled: backend.managementReady && !pane.extendedSearch; onActivated: backend.refreshFiles() }
    readonly property bool trash: backend.fileCategory === 1001 && !backend.searchWord
    readonly property string actionReason: pane.offline || (backend.fileBusy ? "正在等待手机完成操作" :
        backend.loading ? "正在读取手机文件" : "")
    readonly property string folderReason: actionReason || (backend.fileCategory || pane.searching ? "请先打开目标目录" : "")
    readonly property string selectionReason: actionReason || (!selected.length ? "请先选择文件" :
        selected.some(i => pane.directory[i]?.bucket) ? "请进入相册选择文件" : "")
    readonly property bool albums: selected.some(i => !!pane.directory[i]?.bucket)
    readonly property string albumReason: !albums ? "" : actionReason || (searching ? "请先退出搜索"
        : backend.albumFolders.reason(selected, backend.fileRevision))
    readonly property string exportReason: !albums ? selectionReason : actionReason ||
        (selected.every(i => !!pane.directory[i]?.albumRoot) ? "" : "请进入相册选择图片")
    readonly property bool actionKeys: view.activeFocus && !selectionReason && !phoneDialog.visible
    function operate(action) {
        if (albums && ["rename","delete","move","copy"].includes(action)) {
            if (albumReason) return
            if (action === "copy" || action === "move")
                destination.prepare("album_" + action, selected, pane.entry?.name || "")
            else backend.albumFolders.begin(action, selected, backend.fileRevision, "", 0)
        } else if (action === "duplicate" || action === "cut")
            backend.fileAction(action, selected, "", backend.fileRevision)
        else if (backend.multiDevice && (action === "move" || action === "copy"))
            destination.prepare(action, selected, pane.entry?.name || "")
        else phoneDialog.prepare(action, selected, pane.entry?.name || "")
    }
    Shortcut { sequence: "Ctrl+Shift+N"; enabled: !pane.folderReason && !phoneDialog.visible; onActivated: pane.operate("new") }
    Shortcut { sequence: "Ctrl+C"; enabled: pane.actionKeys && !pane.trash; onActivated: pane.operate("duplicate") }
    Shortcut { sequence: "Ctrl+Shift+C"; enabled: view.activeFocus && !pane.exportReason && !pane.trash && !phoneDialog.visible; onActivated: pane.exportCopies("copy") }
    Shortcut { sequence: "Ctrl+X"; enabled: pane.actionKeys && !pane.trash; onActivated: pane.operate("cut") }
    readonly property string pasteReason: folderReason || uploadReason
    function pasteFiles() {
        if (backend.clipboardLabel) operate("paste")
        else backend.phonePaste.prepare()
    }
    Shortcut {
        sequence: "Ctrl+V"
        enabled: view.activeFocus && !pane.folderReason && !phoneDialog.visible && !pasteReview.visible
        onActivated: pane.pasteFiles()
    }
    Shortcut {
        sequence: "Ctrl+Shift+V"
        enabled: view.activeFocus && !pane.pasteReason && !phoneDialog.visible && !pasteReview.visible
        onActivated: backend.phonePaste.prepare()
    }
    Shortcut { sequence: "F2"; enabled: pane.actionKeys && !!pane.entry && !pane.trash; onActivated: pane.operate("rename") }
    Shortcut { sequence: "Delete"; enabled: pane.actionKeys; onActivated: pane.operate(pane.trash ? "purge" : "delete") }
    PhoneFileDialog { id: phoneDialog }
    PhonePasteReview { id: pasteReview }
    onVisibleChanged: if (!visible && backend) backend.phonePaste.clear()
    AlbumFolderReview { id: albumReview }
    EditReview { id: editReview }
    PhoneFolders { id: destination }
    onSearchingChanged: if (!searching) {
        scope = "phone"
        filters.reset()
        clearSearch()
        backend.endSearch()
    }
    Component.onDestruction: if (backend) {
        backend.phonePaste.clear()
        backend.fileWatch.view(false, false)
        backend.fileMetadata.setActive(false)
        if (searching) {
            clearSearch()
            backend.endSearch()
        }
    }
    function editPath() {
        clearSelection()
        pathField.text = backend.remotePath
        editingPath = true
        pathField.forceActiveFocus()
        pathField.selectAll()
    }
    RowLayout {
        id: searchHeader
        visible: pane.searching
        height: visible ? 54 : 0
        x: 12; width: parent.width - 28; spacing: 8
        OButton { artwork: "arrowLeft.svg"; hint: "返回"; quiet: true; onClicked: pane.back() }
        TextField {
            id: query
            objectName: "query"
            Layout.fillWidth: true
            leftPadding: 14; rightPadding: 34
            placeholderText: pane.notesSearch ? "搜索云便签" : pane.scope === "local" ? "输入文件名" : pane.scope === "ai" ? "向手机提问，至少 4 个字" : "按回车搜索手机文件和相册"
            maximumLength: 200
            onAccepted: pane.searchIn(pane.scope, text)
            onTextEdited: if (pane.extendedSearch) pane.clearSearch()
            onTextChanged: if (backend.searchWord && text.trim() !== backend.searchWord) backend.endSearch()
            selectByMouse: true
            Keys.onEscapePressed: pane.back()
            background: Rectangle { radius: 18; color: Theme.card; border.color: query.activeFocus ? Theme.blue : Theme.line }
            OButton {
                visible: query.text.length > 0
                artwork: Theme.icon("close-line"); iconSize: 14; implicitHeight: 26
                hint: "清空"; quiet: true
                anchors.right: parent.right; anchors.rightMargin: 5; anchors.verticalCenter: parent.verticalCenter
                onClicked: { query.clear(); pane.clearSearch(); query.forceActiveFocus() }
            }
        }
        OButton { text: "搜索手机"; objectName: "searchPhone"; reason: pane.offline; primary: pane.scope === "phone"; onClicked: pane.searchIn("phone", query.text) }
        OButton { text: "电脑本地"; objectName: "searchLocal"; primary: pane.scope === "local"; onClicked: pane.searchIn("local", query.text) }
        OButton { text: "AI 搜索"; objectName: "searchAI"; reason: pane.offline; primary: pane.scope === "ai"; onClicked: pane.searchIn("ai", query.text) }
        OButton { text: "云便签"; objectName: "searchNotes"; primary: pane.notesSearch; onClicked: pane.searchIn("notes", query.text) }
    }
    SearchFilters {
        id: filters
        visible: pane.searching && pane.scope !== "ai"
        x: 16; width: parent.width - 32
        anchors.top: searchHeader.bottom
        height: visible ? 38 : 0
        scope: pane.scope
        wholePhone: pane.scope === "phone" && !!backend.searchWord
        onRefined: pane.refine()
    }
    Loader {
        anchors { top: filters.bottom; bottom: parent.bottom; left: parent.left; right: parent.right; margins: 14 }
        active: pane.extendedSearch && !pane.notesSearch
        sourceComponent: SearchResults {
            local: pane.scope === "local"
            onRun: pane.refine()
        }
    }

    Loader {
        anchors { top: filters.bottom; bottom: parent.bottom; left: parent.left; right: parent.right; margins: 14 }
        active: pane.searching && pane.notesSearch
        sourceComponent: NoteResults {
            attachments: pane.scope === "attachments"
            onSwitchMode: target => pane.searchIn(target, query.text)
        }
    }

    Item {
        id: side
        visible: !pane.extendedSearch
        anchors.top: filters.bottom
        anchors.bottom: parent.bottom
        width: 138
        Rectangle { anchors.right: parent.right; width: 1; height: parent.height; color: Theme.line }
        ScrollView {
            anchors.fill: parent
            anchors.margins: 8
            contentWidth: availableWidth
            clip: true
            Column {
                width: parent.width
                spacing: 3
                Repeater {
                    model: pane.categories
                    delegate: OButton {
                        id: category
                        required property var modelData
                        readonly property int key: modelData.key
                        readonly property bool group: key < 0
                        readonly property bool source: modelData.group === -2
                        readonly property bool counted: modelData.count >= 0
                        objectName: "category-" + key
                        visible: !modelData.group || (source ? pane.sourcesOpen : pane.typesOpen)
                        implicitHeight: 34
                        width: side.width - 18
                        text: modelData.label; quiet: true
                        hint: (modelData.package ? text + " · " + modelData.package : "")
                            + (counted ? (modelData.package ? " · " : "") + modelData.count + " 项" : "")
                        active: key === backend.fileCategory
                        reason: group ? "" : pane.offline
                        contentItem: Row {
                            opacity: category.enabled ? 1 : 0.38
                            leftPadding: category.modelData.group ? 14 : 8
                            spacing: 6
                            LineIcon {
                                readonly property bool bitmap: category.key === 513 || category.key === 1005
                                color: Theme.dark && (!category.source || category.modelData.icon === "source")
                                       ? Theme.ink : "transparent"
                                source: officialAssets + "label_" + category.modelData.icon + (bitmap ? ".png" : ".svg")
                                width: 16; height: 16; sourceSize: Qt.size(32,32)
                                anchors.verticalCenter: parent.verticalCenter
                            }
                            OText {
                                anchors.verticalCenter: parent.verticalCenter
                                width: parent.width - parent.leftPadding - 28 - (category.counted ? countLabel.width + 6 : 0)
                                font.pixelSize: 13; font.weight: category.active ? Font.Medium : Font.Normal
                                text: category.text
                            }
                            OText {
                                id: countLabel
                                objectName: "categoryCount-" + category.key
                                visible: category.counted
                                anchors.verticalCenter: parent.verticalCenter
                                color: Theme.muted; font.pixelSize: 11
                                text: category.modelData.count > 999 ? "999+" : String(category.modelData.count)
                            }
                        }
                        LineIcon {
                            visible: category.group
                            x: parent.width - 23
                            anchors.verticalCenter: parent.verticalCenter
                            source: officialAssets + "arrow_down.svg"; width: 14; height: 14
                            rotation: (category.key === -1 ? pane.typesOpen : pane.sourcesOpen) ? 180 : 0
                        }
                        onClicked: pane.selectCategory(key)
                    }
                }
            }
        }
    }

    component Tool: OButton {
        implicitHeight: 28
        iconSize: 16
        quiet: true
    }
    ColumnLayout {
        id: files
        visible: !pane.extendedSearch
        anchors.left: side.right
        anchors.right: parent.right
        anchors.top: filters.bottom
        anchors.bottom: parent.bottom
        spacing: 0
        RowLayout {
            visible: !pane.selected.length
            Layout.fillWidth: true
            Layout.preferredHeight: 52
            Layout.leftMargin: 10; Layout.rightMargin: 12
            spacing: 6
            Tool {
                artwork: "arrowLeft.svg"; hint: "上一级"
                objectName: "up"
                reason: pane.offline || (backend.albumName || (!backend.fileCategory && backend.remotePath !== "/storage/emulated/0") ? "" : "已在此分类的顶层")
                onClicked: backend.parentDirectory()
            }
            Tool {
                artwork: Theme.icon("refresh"); hint: "刷新"; reason: pane.offline
                onClicked: backend.refreshFiles()
            }
            OButton {
                objectName: "fileChanged"
                visible: backend.fileWatch.dirty && pane.deferUpdates
                text: "有变化，刷新"; quiet: true; textColor: Theme.blue
                reason: backend.loading || backend.fileBusy ? "请等待当前操作完成" : ""
                onClicked: backend.refreshFiles()
            }
            Flickable {
                id: pathView
                visible: !pane.editingPath
                Layout.fillWidth: true
                Layout.preferredHeight: 32
                contentWidth: crumbs.width
                contentHeight: height
                clip: true
                boundsBehavior: Flickable.StopAtBounds
                onContentWidthChanged: contentX = Math.max(contentWidth - width, 0)
                onWidthChanged: contentX = Math.max(contentWidth - width, 0)
                Row {
                    id: crumbs
                    spacing: 4
                    Repeater {
                        model: pane.breadcrumbs
                        delegate: Row {
                            id: part
                            required property int index
                            required property var modelData
                            readonly property bool last: index === pane.breadcrumbs.length - 1
                            spacing: 4
                            OText {
                                visible: part.index > 0; height: 32
                                color: Theme.muted; text: "/"
                            }
                            OText {
                                objectName: "crumb-" + part.index
                                width: Math.min(implicitWidth, Math.max(80, pathView.width))
                                text: part.modelData.name; height: 32
                                font.weight: part.last ? Font.Medium : Font.Normal
                                color: part.last ? Theme.ink : pathMouse.containsMouse ? Theme.blue : Theme.muted
                                ToolTip.visible: pathMouse.containsMouse
                                ToolTip.delay: 500
                                ToolTip.text: part.last ? text + "  ·  双击输入路径" : text
                                MouseArea {
                                    id: pathMouse
                                    anchors.fill: parent; hoverEnabled: true
                                    cursorShape: part.last ? Qt.IBeamCursor : Qt.PointingHandCursor
                                    onClicked: {
                                        if (part.last) return
                                        if (backend.albumName) backend.parentDirectory()
                                        else backend.goPath(part.modelData.path)
                                    }
                                    onDoubleClicked: if (part.last && !pane.offline) pane.editPath()
                                }
                            }
                        }
                    }
                }
            }
            TextField {
                id: pathField
                objectName: "pathField"
                visible: pane.editingPath
                Layout.fillWidth: true; selectByMouse: true
                onAccepted: { pane.editingPath = false; backend.goPath(text) }
                onActiveFocusChanged: if (!activeFocus) pane.editingPath = false
                Keys.onEscapePressed: pane.editingPath = false
            }
            OButton {
                visible: !pane.trash && !pane.searching
                text: "导入文件 ﹀"
                objectName: "import"
                reason: pane.uploadReason
                primary: true; font.pixelSize: 12; implicitHeight: 30
                onClicked: importMenu.open()
                OMenu {
                    id: importMenu
                    y: parent.height + 4; x: parent.width - width
                    entries: [{key:"file", label:"导入电脑文件"}, {key:"folder", label:"导入电脑文件夹"},
                              {key:"pasteLocal", label:"粘贴电脑文件", reason:pane.pasteReason}]
                    onPicked: key => key === "pasteLocal" ? backend.phonePaste.prepare() : pane.chooseUpload(key === "folder")
                }
            }
            OButton {
                visible: !!backend.clipboardLabel && !pane.folderReason
                text: "粘贴"; hint: backend.clipboardLabel; quiet: true; textColor: Theme.blue
                onClicked: pane.operate("paste")
            }
            Tool { objectName: "showTransfers"; artwork: "transfer_record.svg"; hint: "传输记录"; onClicked: transfers.open() }
            Tool {
                objectName: "newFolder"
                visible: !backend.fileCategory && !pane.searching
                artwork: "menu_header_addfolder.svg"; hint: "新建文件夹"
                reason: pane.folderReason
                onClicked: pane.operate("new")
            }
            Tool {
                objectName: "showFileSort"
                artwork: "menu_header_sort.svg"; hint: "排序"
                visible: !pane.searching
                reason: pane.actionReason
                onClicked: sortMenu.open()
                OMenu {
                    id: sortMenu
                    y: parent.height + 4; x: parent.width - width
                    entries: [[9,"修改时间"],[0,"名称"],[7,"大小"],[2,"类型"]].map(pair => ({
                        key: String(pair[0]), active: backend.fileSort === pair[0],
                        label: pair[1] + pane.sortArrow(pair[0])
                    }))
                    onPicked: key => backend.sortFiles(Number(key))
                }
            }
            Tool {
                objectName: "switchView"
                artwork: pane.grid ? "menu_header_list_view.svg" : "menu_header_view.svg"
                hint: pane.grid ? "列表视图" : "宫格视图"
                reason: pane.offline
                onClicked: backend.toggleFileView()
            }
            Tool {
                artwork: "more_menu_header.svg"; hint: "更多"
                onClicked: more.open()
                OMenu {
                    id: more
                    x: parent.width - width; y: parent.height + 4
                    entries: [{key:"path",label:"输入路径"},{key:"folder",label:"打开接收目录"},{key:"all",label:"全选"}]
                    onPicked: key => {
                        if (key === "folder") backend.openDownloads()
                        if (key === "path") pane.editPath()
                        if (key === "all") pane.selected = pane.results.slice()
                    }
                }
            }
        }
        RowLayout {
            Layout.preferredHeight: 52
            Layout.fillWidth: true; Layout.leftMargin: 12; Layout.rightMargin: 12
            visible: pane.selected.length > 0
            spacing: 6
            OText { text: "已选择 " + pane.selected.length + " 项"; font.pixelSize: 12; Layout.fillWidth: true }
            OButton { visible: !pane.trash; objectName: "download"; text: pane.downloadLabel; quiet: true; textColor: Theme.blue; reason: pane.downloadReason; onClicked: pane.saveSelection() }
            OButton { visible: !pane.trash && !pane.albums; objectName: "editSelection"; text: "编辑并回写"; quiet: true; reason: pane.editReason; onClicked: pane.editSelection() }
            OButton { visible: pane.albums; objectName: "moveAlbum"; text: "移动文件夹"; quiet: true; reason: pane.albumReason; onClicked: pane.operate("move") }
            OButton { visible: pane.trash; text: "恢复"; quiet: true; textColor: Theme.blue; reason: pane.selectionReason; onClicked: pane.operate("restore") }
            OButton {
                objectName: "deleteSelection"
                text: pane.trash ? "彻底删除" : pane.albums ? "删除文件夹" : "删除"
                quiet: true; textColor: Theme.danger; reason: pane.albums ? pane.albumReason : pane.selectionReason
                onClicked: pane.operate(pane.trash ? "purge" : "delete")
            }
            Tool { artwork: "transfer_record.svg"; hint: "传输记录"; onClicked: transfers.open() }
            Tool { artwork: Theme.icon("close-line"); objectName: "clearSelection"; hint: "取消选择"; onClicked: pane.clearSelection() }
        }
        Rectangle { Layout.fillWidth: true; Layout.preferredHeight: 1; color: Theme.line }
        RowLayout {
            visible: backend.watchedEditLabel.length > 0
            Layout.fillWidth: true; Layout.leftMargin: 16; Layout.rightMargin: 12
            OText { Layout.fillWidth: true; text: backend.watchedEditLabel; font.pixelSize: 12; color: Theme.blue }
            OButton {
                visible: backend.editChecks.issues.length > 0
                objectName: "editResolve"
                text: "核对版本"; quiet: true; textColor: Theme.blue
                onClicked: editReview.open()
            }
            OButton { text: "停止监听"; quiet: true; onClicked: backend.stopEditWatches() }
        }
        RowLayout {
            visible: !pane.grid && !pane.offline
            Layout.fillWidth: true; Layout.leftMargin: 24; Layout.rightMargin: 24
            Layout.preferredHeight: 36; Layout.maximumHeight: 36
            FileHeading { text: "名称"; order: 0; Layout.fillWidth: true }
            FileHeading { text: "修改时间"; order: 9; Layout.preferredWidth: 138 }
            FileHeading { text: "类型"; order: 2; Layout.preferredWidth: 65 }
            FileHeading { text: "大小"; order: 7; Layout.preferredWidth: 76 }
        }
        GridView {
            id: view
            objectName: "fileGrid"
            Layout.fillWidth: true; Layout.fillHeight: true
            Layout.margins: 8
            clip: true
            cellWidth: pane.grid ? width / Math.max(1, Math.floor(width / 106)) : width
            cellHeight: pane.grid ? 118 : 44
            model: pane.results
            onActiveFocusChanged: if (activeFocus && currentIndex < 0 && count) currentIndex = 0
            boundsBehavior: Flickable.StopAtBounds
            ScrollBar.vertical: ScrollBar {}
            keyNavigationEnabled: true
            TapHandler {
                acceptedButtons: Qt.LeftButton | Qt.RightButton
                onTapped: (event, button) => {
                    const p = event.position
                    if (view.indexAt(p.x + view.contentX, p.y + view.contentY) !== -1) return
                    view.forceActiveFocus()
                    pane.clearSelection()
                    if (button === Qt.RightButton && !pane.offline) {
                        const point = view.mapToItem(pane, p.x, p.y)
                        blankMenu.x = point.x; blankMenu.y = point.y
                        blankMenu.open()
                    }
                }
            }
            Keys.onEscapePressed: pane.clearSelection()
            Keys.onReturnPressed: pane.openEntry(pane.results[currentIndex])
            Keys.onSpacePressed: if (currentIndex >= 0) pane.select(currentIndex, Qt.ControlModifier)
            delegate: Item {
                id: cell
                required property int index
                required property int modelData
                readonly property var file: pane.directory[modelData] || {}
                objectName: "entry-" + modelData
                width: view.cellWidth; height: view.cellHeight
                Rectangle {
                    anchors.fill: parent; anchors.margins: 2
                    radius: 8
                    color: pane.selected.includes(cell.modelData) ? "#260080ff" : mouse.containsMouse ? Theme.hover : "transparent"
                    border.color: cell.GridView.isCurrentItem && view.visualFocus ? Theme.blue : "transparent"
                }
                Image {
                    id: image
                    objectName: "file-icon-" + cell.modelData
                    property string thumbnail: ""
                    readonly property string requestKey: backend.fileRevision + "/" + cell.modelData + "/" + backend.fileReady
                    function loadThumbnail() {
                        thumbnail = cell.file.path ? backend.fileThumbnail(cell.modelData, backend.fileRevision) : ""
                    }
                    onRequestKeyChanged: Qt.callLater(loadThumbnail)
                    Component.onCompleted: Qt.callLater(loadThumbnail)
                    Connections {
                        target: backend
                        function onThumbnailReady(index, revision, url) {
                            if (index === cell.modelData && revision === backend.fileRevision)
                                image.thumbnail = url
                        }
                    }
                    x: pane.grid ? (cell.width - width) / 2 : 16
                    y: pane.grid ? 10 : 7
                    width: pane.grid ? 64 : 30; height: width
                    fillMode: Image.PreserveAspectFit
                    source: thumbnail || (cell.file.typeLabel ? Qt.resolvedUrl(officialAssets + Theme.fileIcon(cell.file)) : "")
                    autoTransform: true
                    asynchronous: !!thumbnail
                    cache: !thumbnail
                    onStatusChanged: if (status === Image.Error && thumbnail) thumbnail = ""
                    sourceSize: Qt.size(width * 2, height * 2)
                }
                RowLayout {
                    x: pane.grid ? 6 : 54
                    y: pane.grid ? 76 : 0
                    width: cell.width - x - (pane.grid ? 6 : 16)
                    height: pane.grid ? 36 : cell.height
                    OText {
                        Layout.fillWidth: true
                        id: fileName
                        text: (cell.file.name || "") + (pane.grid && cell.file.bucket && cell.file.sizeLabel
                              ? " · " + cell.file.sizeLabel : "")
                        horizontalAlignment: pane.grid ? Text.AlignHCenter : Text.AlignLeft
                        wrapMode: pane.grid ? Text.WrapAnywhere : Text.NoWrap
                        maximumLineCount: pane.grid ? 2 : 1
                        font.pixelSize: 13
                    }
                    OText { visible: !pane.grid; Layout.preferredWidth: 138; font.pixelSize: 12; color: Theme.muted; text: cell.file.modified || "" }
                    OText { visible: !pane.grid; Layout.preferredWidth: 65; font.pixelSize: 12; color: Theme.muted; text: cell.file.typeLabel || "" }
                    OText { visible: !pane.grid; Layout.preferredWidth: 76; font.pixelSize: 12; color: Theme.muted; text: cell.file.sizeLabel || "" }
                }
                MouseArea {
                    id: mouse
                    anchors.fill: parent
                    hoverEnabled: true
                    acceptedButtons: Qt.LeftButton | Qt.RightButton
                    property point pressPosition
                    property int pressRevision: -1
                    property bool exporting: false
                    preventStealing: pressed && !pane.trash && (!cell.file.bucket || !!cell.file.albumRoot)
                    onPressed: event => {
                        exporting = false
                        pressPosition = Qt.point(event.x, event.y)
                        pressRevision = backend.fileRevision
                    }
                    onPositionChanged: event => {
                        if (exporting || !(event.buttons & Qt.LeftButton) || !pressed || pane.trash ||
                                pressRevision !== backend.fileRevision || (cell.file.bucket && !cell.file.albumRoot)) return
                        if (Math.abs(event.x - pressPosition.x) + Math.abs(event.y - pressPosition.y)
                                < Qt.styleHints.startDragDistance) return
                        exporting = true
                        if (!pane.selected.includes(cell.modelData)) pane.select(cell.index, Qt.NoModifier)
                        pane.exportCopies("drag")
                    }
                    onReleased: backend.desktopFiles.release()
                    onCanceled: backend.desktopFiles.release()
                    ToolTip.visible: containsMouse && !contextMenu.visible && fileName.truncated
                    ToolTip.delay: 800
                    ToolTip.text: cell.file.name || ""
                    onClicked: event => {
                        if (exporting) return
                        view.forceActiveFocus()
                        view.currentIndex = cell.index
                        if (event.button === Qt.LeftButton || !pane.selected.includes(cell.modelData))
                            pane.select(cell.index, event.modifiers)
                        if (event.button === Qt.RightButton) {
                            let point = cell.mapToItem(pane, event.x, event.y)
                            contextMenu.x = point.x
                            contextMenu.y = point.y
                            contextMenu.open()
                        }
                    }
                    onDoubleClicked: event => { if (event.button === Qt.LeftButton) pane.openEntry(cell.modelData) }
                }
            }
            Column {
                anchors.centerIn: parent
                visible: !view.count
                spacing: 14
                Image {
                    anchors.horizontalCenter: parent.horizontalCenter
                    width: 102; height: 100; fillMode: Image.PreserveAspectFit
                    source: officialAssets + (pane.searching ? "search_nodata.png" : "emptyState.png")
                }
                OText {
                    width: Math.min(420, view.width - 24); wrapMode: Text.Wrap; horizontalAlignment: Text.AlignHCenter
                    text: pane.offline || (pane.searching && filters.narrowed && pane.directory.length ? "没有符合筛选条件的结果" : backend.searchWord ? backend.fileHint : backend.loading ? "正在读取手机文件…" : pane.searching && query.text ? "无搜索结果" : backend.fileHint === "共 0 项" ? "暂无文件" : backend.fileHint)
                    color: Theme.muted
                }
                OButton {
                    visible: !backend.connected
                    anchors.horizontalCenter: parent.horizontalCenter
                    text: "添加新设备"; primary: true; onClicked: pane.connectDevice()
                }
            }
        }
        RowLayout {
            Layout.fillWidth: true; Layout.leftMargin: 18; Layout.rightMargin: 14; Layout.bottomMargin: 8
            OText {
                Layout.fillWidth: true; text: pane.offline ? "" : backend.fileBusy ? "正在等待手机完成操作…" :
                    pane.searching && query.text && !backend.searchWord ? "本页匹配 " + pane.results.length + " 项，按回车搜索手机" :
                    backend.searchWord && filters.narrowed ? backend.fileHint + "，当前显示 " + pane.results.length + " 项" : backend.fileHint
                elide: Text.ElideRight
                color: Theme.muted; font.pixelSize: 12
            }
            OText {
                objectName: "transferPendingHint"
                visible: backend.managementReady && !backend.fileReady
                text: backend.uploadReady ? "可发送，下载需验证" : "文件传输尚未就绪"
                color: Theme.muted; font.pixelSize: 12
            }
            OButton {
                visible: backend.managementReady && !backend.fileReady
                text: "重试"; quiet: true
                hint: "重新请求传输信息，已中断的任务不会自动重发"
                enabled: !fileRetry.running
                onClicked: { backend.retryFileService(); fileRetry.start() }
                Timer { id: fileRetry; interval: 10000 }
                Connections { target: backend; function onDeviceSwitched() { fileRetry.stop() } }
            }
            OButton { text: "上一页"; quiet: true; visible: backend.pageNumber > 1; enabled: !backend.loading; onClicked: backend.nextPage(-1) }
            OText {
                text: backend.filePages > 1 ? backend.pageNumber + " / " + backend.filePages : "第 " + backend.pageNumber + " 页"
                font.pixelSize: 12; visible: backend.hasNextPage || backend.pageNumber > 1
            }
            OButton { text: "下一页"; quiet: true; visible: backend.hasNextPage; enabled: !backend.loading; onClicked: backend.nextPage(1) }
            Tool { artwork: Theme.icon("panel-path-folder"); hint: "打开接收目录"; onClicked: backend.openDownloads() }
        }
    }
    readonly property string copyReason: !entry || entry.is_dir || entry.bucket ? "请选择单个文件"
        : !backend.canOpenFile(entry.name || "") ? "请下载后在接收目录查看此类型的文件" : ""
    readonly property string editReason: copyReason || actionReason || uploadReason || (verifyDownload ? "" : transferReason)
    function editSelection() {
        if (editReason || trash) return
        if (verifyDownload) verification.verifyFile(selected[0], entry.name, false, "编辑")
        else backend.editFile(selected[0])
    }
    readonly property bool verifyDownload: backend.verifiedDownloadReady && !backend.fileReady
    readonly property bool streamVideo: !!entry && !trash && backend.phoneVideo.available &&
        backend.phoneVideo.playable(selected[0], backend.fileRevision)
    readonly property string downloadLabel: albums ? "保存相册" : verifyDownload ? "验证并下载" : "保存至电脑"
    readonly property string downloadReason: albums ? exportReason ||
        (selected.some(i => pane.directory[i]?.photoCount > 10000) ? "相册超过一万项，请进入相册分批保存" :
        backend.albumDownloadReady ? "" : "保存相册需要完整的传输服务，可进入相册逐张保存")
        : !verifyDownload ? transferReason || actionReason : actionReason || (!entry ? "请只选择一项"
        : entry.is_dir && !backend.verifiedFolderReady ? "当前连接只支持验证并下载单个文件" : "")
    function saveSelection() {
        if (downloadReason || trash) return
        if (verifyDownload && !albums) verification.verifyFile(selected[0], entry.name, entry.is_dir)
        else backend.downloadFiles(selected)
    }
    OMenu {
        id: blankMenu
        entries: [
            {key:"refresh", label:"刷新"}, {key:"all", label:"全选", reason: pane.results.length ? "" : "暂无可选文件"},
            {key:"import", label:"导入电脑文件", reason:pane.trash ? "请先退出最近删除" : pane.uploadReason},
            {key:"folder", label:"导入电脑文件夹", reason:pane.trash ? "请先退出最近删除" : pane.uploadReason},
            {key:"paste", label:"粘贴手机文件", reason:pane.folderReason || (backend.clipboardLabel ? "" : "请先复制或剪切手机文件")},
            {key:"pasteLocal", label:"粘贴电脑文件", reason:pane.pasteReason},
            {key:"new", label:"新建文件夹", reason:pane.folderReason}
        ]
        onPicked: key => {
            if (key === "refresh") backend.refreshFiles()
            if (key === "all") pane.selected = pane.results.slice()
            if (key === "import" || key === "folder") pane.chooseUpload(key === "folder")
            if (key === "pasteLocal") backend.phonePaste.prepare()
            if (key === "new" || key === "paste") pane.operate(key)
        }
    }
    OMenu {
        id: contextMenu
        objectName: "fileContextMenu"
        entries: pane.trash ? [
            {key:"restore", label:"恢复", reason:pane.selectionReason},
            {key:"purge", label:"彻底删除", danger:true, reason:pane.selectionReason},
            {key:"details", label:"详细信息", reason: !pane.entry ? "请选择单个项目" : ""}
        ] : pane.albums ? [
            {key:"open", label:"打开相册", reason: !pane.entry ? "请选择单个相册" : ""},
            {key:"download", label:pane.downloadLabel, reason:pane.downloadReason},
            {key:"copyLocal", label:"复制电脑副本", reason:pane.exportReason},
            {key:"rename", label:"重命名文件夹…", reason:pane.albumReason || (!pane.entry ? "请选择单个相册" : "")},
            {key:"copyTo", label:"复制文件夹到…", reason:pane.albumReason},
            {key:"move", label:"移动文件夹到…", reason:pane.albumReason},
            {key:"delete", label:"删除文件夹…", danger:true, reason:pane.albumReason},
            {key:"details", label:"详细信息", reason: !pane.entry ? "请选择单个相册" : ""}
        ] : [
            {key:"open", label:pane.entry?.is_dir ? "打开" : pane.streamVideo ? "直接播放视频" : "预览或下载",
             reason: !pane.entry ? "请选择单个项目" : pane.entry.is_dir || pane.streamVideo ? "" : pane.downloadReason},
            {key:"download", label:pane.downloadLabel, reason:pane.downloadReason},
            {key:"duplicate", label:"复制", reason:pane.selectionReason},
            {key:"cut", label:"剪切", reason:pane.selectionReason},
            {key:"edit", label:"编辑并回写", reason:pane.editReason},
            {key:"copy", label:"打开下载副本", reason:pane.copyReason},
            {key:"copyLocal", label:"复制电脑副本", reason:pane.exportReason},
            {key:"rename", label:"重命名", reason:pane.selectionReason || (!pane.entry ? "请选择单个项目" : "")},
            ...(backend.multiDevice ? [{key:"copyTo", label:"复制到…", reason:pane.selectionReason}] : []),
            {key:"move", label:"移动到…", reason:pane.selectionReason},
            {key:"delete", label:"删除", danger:true, reason:pane.selectionReason},
            {key:"details", label:"详细信息", reason: !pane.entry ? "请选择单个项目" : ""}
        ]
        onPicked: key => {
            if (key === "open") pane.openEntry(pane.selected[0])
            if (key === "download") pane.saveSelection()
            if (key === "edit") pane.editSelection()
            if (key === "copy") backend.openCopy(pane.selected[0])
            if (key === "copyTo") pane.operate("copy")
            if (key === "copyLocal") pane.exportCopies("copy")
            if (key === "details" && pane.entry && pane.metadata.inspect(pane.selected[0], backend.fileRevision)) details.open()
            if (["duplicate","cut","move","rename","delete","restore","purge"].includes(key)) pane.operate(key)
        }
    }
    OPanel {
        id: details
        readonly property var info: pane.metadata.detail
        onInfoChanged: if (visible && !info.name) close()
        onClosed: pane.metadata.closeDetails()
        title: "详细信息"
        width: Math.min(parent.width - 32, 492); height: Math.min(parent.height - 32, 260 + Math.min(110, pathText.contentHeight))
        ColumnLayout {
            anchors.fill: parent
            anchors.leftMargin: 26; anchors.rightMargin: 26; anchors.bottomMargin: 20
            spacing: 12
            OText {
                Layout.fillWidth: true
                text: details.info.name || ""
                font.pixelSize: 16; font.weight: Font.DemiBold
                wrapMode: Text.WrapAnywhere; maximumLineCount: 2
            }
            OText {
                Layout.fillWidth: true
                objectName: "phoneFileFacts"
                text: [details.info.kind, details.info.size, details.info.children >= 0
                    ? "包含 " + details.info.children + " 项" : "", details.info.modified].filter(Boolean).join("  ·  ")
                wrapMode: Text.Wrap; color: Theme.muted
            }
            ScrollView {
                Layout.fillWidth: true; Layout.fillHeight: true
                clip: true; contentWidth: availableWidth
                TextArea {
                    id: pathText
                    readOnly: true; selectByMouse: true; wrapMode: TextEdit.WrapAnywhere
                    textFormat: TextEdit.PlainText; color: Theme.ink; padding: 10
                    text: details.info.path || "此项目不提供文件路径"
                    background: Rectangle { radius: 8; color: Theme.panel }
                }
            }
            OText {
                objectName: "phoneFileStatus"
                text: details.info.status || ""
                color: Theme.muted; font.pixelSize: 12
            }
        }
    }
    TransferPanel {
        id: transfers
        onVerificationRequested: task => verification.verifyTask(task)
    }
    DownloadVerification { id: verification }
    readonly property string importPath: !backend.fileCategory && !pane.searching ? backend.remotePath : ""
    function chooseUpload(folder) {
        if (backend.beginUpload(importPath)) {
            if (folder) folderUpload.open()
            else upload.open()
        }
    }
    FileDialog {
        id: upload
        title: "导入电脑文件"
        fileMode: FileDialog.OpenFiles
        onAccepted: backend.finishUpload(selectedFiles)
        onRejected: backend.finishUpload([])
    }
    FolderDialog {
        id: folderUpload
        title: "导入电脑文件夹"
        onAccepted: backend.finishUpload([selectedFolder])
        onRejected: backend.finishUpload([])
    }
}
