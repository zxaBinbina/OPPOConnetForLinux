import QtQuick
import QtQuick.Controls
import QtQuick.Layouts
import QtQuick.Dialogs
import "."

Item {
    id: pane
    property bool searching: false
    property alias searchTerm: query.text
    property bool grid: true
    property bool typesOpen: true
    property bool sourcesOpen: false
    property bool editingPath: false
    property bool reverse: false
    readonly property var directory: backend.files
    property var selected: []
    property int startIndex: -1
    readonly property var entry: selected.length === 1 ? pane.directory[selected[0]] : null
    readonly property string offline: !backend.connected ? "请先连接手机" : !backend.fileReady ? "请在手机上允许文件访问" : ""
    readonly property var categories: [
        [2048, "最近文件", "2048"], [0, "全部文件", "sn"],
        [-1, "类型", "type"], [1, "图片", "1"], [4, "视频", "4"], [2, "音频", "2"],
        [3, "文档", "3"], [32, "压缩包", "32"], [16, "安装包", "16"],
        [-2, "来源", "source"], [512, "微信", "512"], [513, "QQ", "qq"], [64, "下载", "64"],
        [1004, "OPPO 互传", "1004"], [1005, "跨屏互联", "1005"],
        [2050, "随身工作台", "2050"], [256, "蓝牙", "256"],
        [1001, "最近删除", "delete"]
    ]
    readonly property var results: {
        let items = pane.directory
        const keyword = searching ? query.text.trim().toLowerCase() : ""
        const indices = []
        for (let i = 0; i < items.length; ++i) {
            if (!keyword || items[i].name.toLowerCase().includes(keyword)) indices.push(i)
        }
        return reverse ? indices.reverse() : indices
    }
    readonly property string categoryTitle: {
        let current = categories.find(c => c[0] === backend.fileCategory)
        return current ? current[1] : "全部文件"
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
    function openEntry(index) {
        if (index === undefined || !backend.fileReady) return
        if (searching && pane.directory[index].is_dir) query.clear()
        backend.openEntry(index)
    }
    function selectCategory(category) {
        if (category === -1) typesOpen = !typesOpen
        else if (category === -2) sourcesOpen = !sourcesOpen
        else {
            reverse = false
            editingPath = false
            query.clear()
            backend.selectCategory(category)
        }
    }
    function sortBy(key) {
        let order = Number(key)
        if (order === backend.fileSort) reverse = !reverse
        else { reverse = false; backend.sortFiles(order) }
    }
    Shortcut { sequence: "Ctrl+A"; enabled: view.activeFocus; onActivated: pane.selected = pane.results.slice() }
    Shortcut { sequence: "Ctrl+L"; enabled: !pane.searching && !pane.offline; onActivated: pane.editPath() }
    Shortcut { sequence: "F5"; enabled: backend.fileReady; onActivated: backend.refreshFiles() }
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
            placeholderText: "在当前已加载的文件中搜索名称"
            maximumLength: 200
            onAccepted: pane.submitted(text)
            selectByMouse: true
            Keys.onEscapePressed: pane.back()
            background: Rectangle { radius: 18; color: Theme.card; border.color: query.activeFocus ? Theme.blue : Theme.line }
            OButton {
                visible: query.text.length > 0
                artwork: Theme.icon("close-line"); iconSize: 14; implicitHeight: 26
                hint: "清空"; quiet: true
                anchors.right: parent.right; anchors.rightMargin: 5; anchors.verticalCenter: parent.verticalCenter
                onClicked: { query.clear(); query.forceActiveFocus() }
            }
        }
        OButton { text: "电脑本地"; reason: "Linux 版暂未接入本地文件索引"; quiet: true }
        OButton { text: "AI 搜索"; reason: "Linux 版暂未接入 AI 搜索服务"; quiet: true }
    }

    Item {
        id: side
        anchors.top: searchHeader.bottom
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
                        required property int index
                        readonly property int key: modelData[0]
                        readonly property bool group: key < 0
                        objectName: "category-" + key
                        visible: index < 3 || key === -2 || key === 1001 || (index < 9 ? pane.typesOpen : pane.sourcesOpen)
                        implicitHeight: 34
                        width: side.width - 18
                        text: modelData[1]; quiet: true
                        active: key === backend.fileCategory
                        reason: key === 1001 ? "Linux 版暂不支持管理最近删除的文件"
                            : key === 2050 ? "Linux 版暂未接入随身工作台" : group ? "" : pane.offline
                        contentItem: Row {
                            opacity: category.enabled ? 1 : 0.38
                            leftPadding: category.group || category.index < 2 || category.key === 1001 ? 9 : 17
                            spacing: 8
                            LineIcon {
                                readonly property bool bitmap: category.key === 513 || category.key === 1005
                                color: Theme.dark && (!pane.sourcesOpen || category.index < 10 || category.key === 1001)
                                       ? Theme.ink : "transparent"
                                source: officialAssets + "label_" + category.modelData[2] + (bitmap ? ".png" : ".svg")
                                width: 16; height: 16; sourceSize: Qt.size(32,32)
                                anchors.verticalCenter: parent.verticalCenter
                            }
                            OText {
                                anchors.verticalCenter: parent.verticalCenter
                                font.pixelSize: 13; font.weight: category.active ? Font.Medium : Font.Normal
                                text: category.text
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
        anchors.left: side.right
        anchors.right: parent.right
        anchors.top: searchHeader.bottom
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
                text: "导入文件 ﹀"
                objectName: "import"
                reason: pane.offline
                primary: true; font.pixelSize: 12; implicitHeight: 30
                onClicked: importMenu.open()
                OMenu {
                    id: importMenu
                    y: parent.height + 4; x: parent.width - width
                    entries: [{key:"file", label:"导入电脑文件"}, {key:"folder", label:"导入电脑文件夹"}]
                    onPicked: key => key === "file" ? upload.open() : folderUpload.open()
                }
            }
            Tool { artwork: "transfer_record.svg"; hint: "传输记录"; onClicked: transfers.open() }
            Tool {
                visible: !backend.fileCategory
                artwork: "menu_header_addfolder.svg"; hint: "新建文件夹"
                reason: "Linux 版暂不支持在手机上新建文件夹"
            }
            Tool {
                artwork: "menu_header_sort.svg"; hint: "排序"
                reason: pane.offline
                onClicked: sortMenu.open()
                OMenu {
                    id: sortMenu
                    y: parent.height + 4; x: parent.width - width
                    entries: [[9,"修改时间"],[0,"名称"],[7,"大小"],[2,"类型"]].map(pair => ({
                        key: String(pair[0]), active: backend.fileSort === pair[0],
                        label: pair[1] + (backend.fileSort !== pair[0] ? "" : pane.reverse ? "  ↑" : "  ↓")
                    }))
                    onPicked: key => pane.sortBy(key)
                }
            }
            Tool {
                objectName: "switchView"
                artwork: pane.grid ? "menu_header_list_view.svg" : "menu_header_view.svg"
                hint: pane.grid ? "列表视图" : "宫格视图"
                onClicked: pane.grid = !pane.grid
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
            OButton { objectName: "download"; text: "保存至电脑"; quiet: true; textColor: Theme.blue; reason: pane.downloadReason; onClicked: backend.downloadFiles(pane.selected) }
            OButton { text: "编辑并回写"; quiet: true; reason: pane.editReason; onClicked: backend.editFile(pane.selected[0]) }
            OButton { text: "打开下载副本"; quiet: true; reason: pane.editReason; onClicked: backend.openCopy(pane.selected[0]) }
            Tool { artwork: Theme.icon("close-line"); objectName: "clearSelection"; hint: "取消选择"; onClicked: pane.clearSelection() }
        }
        Rectangle { Layout.fillWidth: true; Layout.preferredHeight: 1; color: Theme.line }
        RowLayout {
            visible: backend.watchedEditLabel.length > 0
            Layout.fillWidth: true; Layout.leftMargin: 16; Layout.rightMargin: 12
            OText { Layout.fillWidth: true; text: backend.watchedEditLabel; font.pixelSize: 12; color: Theme.blue }
            OButton { text: "停止监听"; quiet: true; onClicked: backend.stopEditWatches() }
        }
        RowLayout {
            visible: !pane.grid && !pane.offline
            Layout.fillWidth: true; Layout.leftMargin: 24; Layout.rightMargin: 24
            Layout.preferredHeight: 36
            OText { text: "名称"; Layout.fillWidth: true; font.pixelSize: 12; color: Theme.muted }
            OText { text: "修改时间"; Layout.preferredWidth: 138; font.pixelSize: 12; color: Theme.muted }
            OText { text: "类型"; Layout.preferredWidth: 65; font.pixelSize: 12; color: Theme.muted }
            OText { text: "大小"; Layout.preferredWidth: 76; font.pixelSize: 12; color: Theme.muted }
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
                    x: pane.grid ? (cell.width - width) / 2 : 16
                    y: pane.grid ? 10 : 7
                    width: pane.grid ? 64 : 30; height: width
                    fillMode: Image.PreserveAspectFit
                    source: cell.file.typeLabel ? officialAssets + Theme.fileIcon(cell.file) : ""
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
                        text: cell.file.name || ""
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
                    ToolTip.visible: containsMouse && !contextMenu.visible && fileName.truncated
                    ToolTip.delay: 800
                    ToolTip.text: cell.file.name || ""
                    onClicked: event => {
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
                    text: pane.offline || (backend.loading ? "正在读取手机文件…" : pane.searching && query.text ? "无搜索结果" : backend.fileHint === "共 0 项" ? "暂无文件" : backend.fileHint)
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
                Layout.fillWidth: true; text: pane.offline ? "" : pane.searching && query.text ? "找到 " + pane.results.length + " 项" : backend.fileHint
                color: Theme.muted; font.pixelSize: 12
            }
            OButton { text: "上一页"; quiet: true; visible: backend.pageNumber > 1; enabled: !backend.loading; onClicked: backend.nextPage(-1) }
            OText { text: "第 " + backend.pageNumber + " 页"; font.pixelSize: 12; visible: backend.hasNextPage || backend.pageNumber > 1 }
            OButton { text: "下一页"; quiet: true; visible: backend.hasNextPage; enabled: !backend.loading; onClicked: backend.nextPage(1) }
            Tool { artwork: Theme.icon("panel-path-folder"); hint: "打开接收目录"; onClicked: backend.openDownloads() }
        }
    }
    readonly property string editReason: !entry || entry.is_dir ? "请选择单个文件" : offline
    readonly property string downloadReason: selected.some(i => pane.directory[i]?.bucket) ? "请进入相册选择要下载的文件" : offline
    OMenu {
        id: blankMenu
        entries: [
            {key:"refresh", label:"刷新"}, {key:"all", label:"全选", reason: pane.results.length ? "" : "暂无可选文件"},
            {key:"import", label:"导入电脑文件"}, {key:"folder", label:"导入电脑文件夹"},
            {key:"paste", label:"粘贴", reason:"请将电脑文件拖入文件管理页面发送"},
            {key:"new", label:"新建文件夹", reason:"Linux 版暂不支持在手机上新建文件夹"}
        ]
        onPicked: key => {
            if (key === "refresh") backend.refreshFiles()
            if (key === "all") pane.selected = pane.results.slice()
            if (key === "import") upload.open()
            if (key === "folder") folderUpload.open()
        }
    }
    OMenu {
        id: contextMenu
        objectName: "fileContextMenu"
        entries: [
            {key:"open", label:"打开", reason: !pane.entry ? "请选择单个项目" : ""},
            {key:"download", label:"保存至电脑", reason:pane.downloadReason},
            {key:"duplicate", label:"复制", reason:"Linux 版暂不支持直接复制手机文件，请使用“保存至电脑”"},
            {key:"edit", label:"编辑并回写", reason:pane.editReason},
            {key:"copy", label:"打开下载副本", reason:pane.editReason},
            {key:"rename", label:"重命名", reason:"Linux 版暂不支持重命名手机文件"},
            {key:"move", label:"移动", reason:"Linux 版暂不支持移动手机文件"},
            {key:"delete", label:"删除", reason:"Linux 版暂不支持删除手机文件"},
            {key:"details", label:"详细信息", reason: !pane.entry ? "请选择单个项目" : ""}
        ]
        onPicked: key => {
            if (key === "open") pane.openEntry(pane.selected[0])
            if (key === "download") backend.downloadFiles(pane.selected)
            if (key === "edit") backend.editFile(pane.selected[0])
            if (key === "copy") backend.openCopy(pane.selected[0])
            if (key === "details") details.open()
        }
    }
    OPanel {
        id: details
        title: "详细信息"
        width: 430; height: 262
        OText {
            x: 24; width: parent.width - 48; wrapMode: Text.WrapAnywhere; lineHeight: 1.35
            text: pane.entry ? [pane.entry.name, pane.entry.typeLabel, pane.entry.sizeLabel, pane.entry.modified, pane.entry.path].join("\n") : ""
        }
    }
    OPanel {
        id: transfers
        width: 480; height: 380
        title: "传输记录"
        ColumnLayout {
            anchors.fill: parent; anchors.margins: 18
            OText { text: "本次运行中已提交的传输请求"; color: Theme.muted; font.pixelSize: 13 }
            ListView {
                Layout.fillWidth: true; Layout.fillHeight: true
                clip: true; model: backend.transfers
                delegate: OText {
                    required property var modelData
                    width: ListView.view.width; height: 36
                    text: modelData.time + "     " + modelData.action + "     " + modelData.name
                }
                OText { anchors.centerIn: parent; text: "暂无传输记录"; visible: parent.count === 0; color: Theme.muted }
            }
            OButton { text: "打开接收目录"; onClicked: backend.openDownloads() }
        }
    }
    FileDialog { id: upload; title: "导入电脑文件"; fileMode: FileDialog.OpenFiles; onAccepted: backend.upload(selectedFiles) }
    FolderDialog { id: folderUpload; title: "导入电脑文件夹"; onAccepted: backend.upload([selectedFolder]) }
}
