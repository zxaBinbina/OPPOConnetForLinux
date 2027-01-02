import QtQuick
import QtQuick.Controls
import QtQuick.Layouts
import QtCore
import "."

ApplicationWindow {
    id: window
    width: 960
    height: 688
    minimumWidth: 880
    minimumHeight: 620
    visible: !startHidden
    title: productName
    color: Theme.surface
    flags: Qt.Window | Qt.FramelessWindowHint
    font.family: appFont
    font.pixelSize: 14
    palette.window: Theme.card
    palette.text: Theme.ink
    palette.windowText: Theme.ink
    palette.buttonText: Theme.ink
    palette.button: Theme.panel
    palette.base: Theme.card
    palette.highlight: Theme.blue
    palette.placeholderText: Theme.muted
    property string section: "devices"
    property bool collapsed: false
    property string requestedDialog: ""
    property bool wasConnected: false
    Component.onCompleted: wasConnected = backend.connected
    property string previousSection: "devices"
    readonly property string page: section === "settings" ? previousSection : section
    readonly property bool maximized: visibility === Window.Maximized
    property string toastMessage: ""
    Settings {
        id: uiPreferences
        location: backend.uiSettingsUrl
        property int appearance: 1
        property bool minimizeToTray: true
        property bool connectionSound: false
        property bool dropWindow: false
        property bool assistantBall: false
    }
    Binding { target: Theme; property: "mode"; value: uiPreferences.appearance }
    onClosing: close => {
        if (keepInTray && uiPreferences.minimizeToTray) {
            close.accepted = false
            window.hide()
        } else if (backend.connected || backend.remoteActive) {
            close.accepted = false
            quitPanel.open()
        }
    }
    onRequestedDialogChanged: {
        if (requestedDialog === "connect") connectPanel.open()
        else connectPanel.close()
        if (requestedDialog === "account") login.open()
        else login.close()
    }
    onSectionChanged: {
        if (section === "settings") settings.open()
        else {
            if (settings.visible) settings.close()
            previousSection = section
        }
    }
    function setSection(value) {
        if (value === "files") backend.openFiles()
        else if (value === "logs") backend.showLogs()
        else if (value === "account") accountPanel.open()
        else section = value
    }
    function openSettings(tab) {
        settings.tab = tab
        section = "settings"
    }
    function showInfo(title, body) {
        information.title = title
        information.message = body
        information.open()
    }
    function help() {
        showInfo("连接帮助", "1. 请将手机或平板和电脑连接到同一 WLAN，或让电脑连接手机热点。\n\n2. 在电脑上选择“添加新设备”或“暂不登录，手动连接”。\n\n3. 进入手机全局搜索，点右上角的扫一扫，扫描电脑上的二维码并确认连接。\n\n"
            + "文件传输超时时，请确认手机的互传应用有本地网络权限，然后重新连接。如提示证书未验证，可在传输记录中选择“验证并重试”。\n\n"
            + backend.autoConnectHint)
    }
    function support() {
        showInfo("支持的设备", "在手机或平板的设置中搜索“与电脑互联”或“跨屏互联”。可用功能取决于设备型号、系统版本和权限。")
    }
    function zoom() { maximized ? showNormal() : showMaximized() }
    FilePreview { id: filePreview }
    PhoneDropPanel {}
    PhoneDropPanel {
        drop: backend.castExport
        title: "接收从投屏拖出的文件"
        fromMirror: true
    }
    DownloadVerification {
        id: recentVerification
        onExternalConfirmed: (revision, index) => backend.verifyRecent(revision, index)
    }
    DropWindow { preferences: uiPreferences }
    AssistantBall {
        preferences: uiPreferences
        onOpenAssistant: { backend.showWindow(); window.setSection("assistant") }
    }
    TrayWindow {
        id: tray
        onVerifyRecent: (name, revision, index) => {
            tray.hide()
            backend.showWindow()
            recentVerification.verifyResult(name, "下载", revision, index)
        }
        onOpenMain: route => {
            hide()
            backend.showWindow()
            if (route === "connect") {
                window.section = "devices"
                connectPanel.open()
            } else if (route === "newFiles") newFiles.open()
            else if (route === "handoff") relayPanel.open()
            else if (route === "screenRequest") screenRequestPanel.review()
            else if (route) window.setSection(route)
        }
    }
    function openSearch() {
        searchPanel.show(window.page === "search" && fileLoader.pane ? fileLoader.pane.searchTerm : "")
    }
    Shortcut {
        sequence: backend.cast.options.keys.toggle
        enabled: backend.cast.windows.length > 0 && window.active
        autoRepeat: false
        onActivated: backend.cast.toggleAll()
    }
    Shortcut {
        sequences: [StandardKey.Find]
        enabled: !searchPanel.visible && window.section === "files"
        onActivated: window.openSearch()
    }

    Sidebar {
        id: sidebar
        height: parent.height
        collapsed: window.collapsed
        profileOpen: accountPanel.visible || login.visible
        page: window.page
        onNavigate: value => window.setSection(value)
        onToggle: window.collapsed = !window.collapsed
        onSettings: window.openSettings("general")
        onAccount: accountPanel.open()
        onSearch: window.openSearch()
    }
    SearchPanel {
        id: searchPanel
        onSubmitted: term => fileLoader.pane?.searchIn("phone", term)
        onScoped: (scope, term) => {
            if (window.page !== "search") {
                fileLoader.searchReturn = window.page
                window.section = "search"
            }
            fileLoader.pane?.searchIn(scope, term)
        }
        onPreview: term => {
            if (!term.trim()) {
                if (window.page === "search") window.section = fileLoader.searchReturn
                return
            }
            if (window.page !== "search") {
                fileLoader.searchReturn = window.page
                window.section = "search"
            }
            if (fileLoader.pane) fileLoader.pane.searchTerm = term
        }
        onClosed: {
            if (window.page === "search" && fileLoader.pane) fileLoader.pane.focusSearch()
        }
        onConfirmHistory: mode => {
            clearHistory.nextMode = mode
            clearHistory.open()
        }
    }
    Connections {
        target: backend.searchHistory
        function onAccountChanged() {
            clearHistory.close()
            if (window.page === "search") {
                if (fileLoader.pane) fileLoader.pane.searchTerm = ""
                window.section = fileLoader.searchReturn
            }
        }
    }
    Item {
        id: titlebar
        width: parent.width
        height: 48
        MouseArea {
            anchors.fill: parent
            onPressed: window.startSystemMove()
            onDoubleClicked: window.zoom()
        }
        Row {
            anchors.right: parent.right
            OButton {
                objectName: "screenRequest"
                y: 8; height: 32
                visible: !!backend.screenRequest.token
                text: backend.screenRequest.title + "请求 · " + backend.screenRequest.seconds + " 秒"
                textColor: Theme.blue
                hint: "查看来自 " + backend.deviceName + " 的请求"
                onClicked: screenRequestPanel.review()
            }
            Repeater {
                model: ["最小化", window.maximized ? "还原" : "最大化", "关闭"]
                delegate: OButton {
                    id: control
                    required property int index
                    required property string modelData
                    width: 48; height: 48
                    hint: modelData
                    readonly property color ink: index === 2 && hovered ? "white" : Theme.ink
                    background: Rectangle {
                        color: control.hovered ? (control.index === 2 ? "#e81123" : Theme.hover) : "transparent"
                    }
                    contentItem: Item {
                        Rectangle {
                            visible: control.index === 0
                            anchors.centerIn: parent
                            width: 10; height: 1; color: control.ink
                        }
                        Rectangle {
                            visible: control.index === 1
                            anchors.centerIn: parent
                            width: 10; height: 10
                            radius: 1
                            border.color: control.ink
                            color: "transparent"
                            Rectangle {
                                visible: window.maximized
                                x: -2; y: 2; width: 9; height: 9
                                border.color: control.ink; color: Theme.surface
                            }
                        }
                        Repeater {
                            model: control.index === 2 ? [-45, 45] : []
                            Rectangle {
                                anchors.centerIn: parent
                                width: 14; height: 1
                                rotation: modelData
                                color: control.ink
                                antialiasing: true
                            }
                        }
                    }
                    onClicked: index === 0 ? window.showMinimized() : index === 1 ? window.zoom() : window.close()
                }
            }
        }
    }

    Item {
        id: content
        anchors.left: sidebar.right
        anchors.right: parent.right
        anchors.top: titlebar.bottom
        anchors.bottom: parent.bottom
        clip: true

        DevicesPane {
            anchors.fill: parent
            visible: window.page === "devices"
            onNavigate: value => window.setSection(value)
            onAddDevice: connectPanel.open()
            onSearchNearby: connectPanel.openNearby()
            onSync: syncDialog.open()
            onHelp: window.help()
            onSupport: window.support()
            onDeviceAction: (index, action, name) => {
                if (backend.prepareDeviceAction(index, action)) {
                    disconnectPanel.forget = action === "forget"
                    disconnectPanel.name = name
                    disconnectPanel.open()
                }
            }
        }
        Loader {
            id: fileLoader
            property string searchReturn: "devices"
            anchors.fill: parent
            active: ["files", "search"].includes(window.page)
            visible: active
            readonly property FilesPane pane: item as FilesPane
            sourceComponent: FilesPane { searching: window.page === "search" }
            Connections {
                target: fileLoader.pane
                function onBack() { window.section = fileLoader.searchReturn }
                function onSubmitted(term) { backend.searchHistory.record(term) }
                function onConnectDevice() { connectPanel.open() }
            }
        }
        WelcomePane {
            anchors.fill: parent
            notes: true
            visible: window.page === "notes" && !backend.accountLoggedIn
        }
        Loader {
            anchors.fill: parent
            active: window.page === "notes" && backend.accountLoggedIn && !login.visible
            visible: active
            source: "NotesPane.qml"
        }
        Loader {
            anchors.fill: parent
            anchors.margins: 16
            active: window.page === "mirror" || window.page === "extend"
            visible: active
            sourceComponent: ScreenPane { sharing: window.page === "extend" }
        }
        Loader {
            anchors.fill: parent
            anchors.leftMargin: 16
            anchors.rightMargin: 16
            active: window.page === "remote"
            visible: active
            source: "RemoteControlPane.qml"
        }
        Loader {
            anchors.fill: parent
            active: window.page === "assistant"
            visible: active
            sourceComponent: AssistantPane {
                preferences: uiPreferences
                sidebarWidth: sidebar.width
                onOpenSettings: window.openSettings("assistant")
            }
        }
        Loader {
            id: utilityLoader
            anchors.fill: parent
            anchors.margins: 20
            active: ["notifications", "clipboard", "logs", "account"].includes(window.page)
            visible: active
            sourceComponent: UtilityPane { page: window.page }
            Connections {
                target: utilityLoader.item
                function onBack() { window.section = "devices" }
                function onLogout() { logout.open() }
            }
        }
        FileDropArea {
            enabled: backend.uploadReady && (window.page === "devices" || (window.page === "files" && backend.fileCategory !== 1001))
            folder: window.page === "files" && fileLoader.pane ? fileLoader.pane.importPath : ""
            Rectangle {
                anchors.fill: parent; anchors.margins: 14
                visible: parent.containsDrag
                radius: 16; color: Theme.card; border.color: Theme.blue; border.width: 2
                OText { anchors.centerIn: parent; text: "松开以发送到 " + backend.deviceName; color: Theme.blue; font.pixelSize: 20 }
            }
        }
    }

    ScreenRequestPanel { id: screenRequestPanel }
    ConnectPanel {
        id: connectPanel
        onClosed: if (window.requestedDialog === "connect") window.requestedDialog = ""
    }
    SettingsPanel {
        id: settings
        preferences: uiPreferences
        onClosed: if (window.section === "settings") window.section = window.previousSection
        onNavigate: value => window.setSection(value)
        onHelp: window.help()
        onSupport: window.support()
        onAbout: window.showInfo("关于 OPPO 互联", productName + "\n" + productNameEn + "  " + productVersion +
            "\n\n界面参考 Windows 国内版 17.100.15。\n本项目是非官方 Linux 实现，与 OPPO 无隶属关系。\n\n图标、插画、字体和演示素材归各自权利人所有，不适用项目的 MITNC-1.1 许可证。")
    }
    SyncPanel {
        id: syncDialog
        onSettings: { close(); window.openSettings("connect") }
        onShowNewFiles: { close(); newFiles.open() }
        onShowHandoff: { close(); relayPanel.open() }
        onNavigate: value => { close(); window.setSection(value) }
    }
    HandoffPanel { id: relayPanel }
    NewFilesPanel { id: newFiles; onSettings: window.openSettings("connect") }
    Popup {
        id: accountPanel
        width: 226; height: 132
        parent: Overlay.overlay
        x: 12; y: window.height - height - 48
        padding: 0
        focus: true
        closePolicy: Popup.CloseOnEscape | Popup.CloseOnPressOutside
        background: Rectangle { color: Theme.card; radius: 8; border.color: Theme.line }
        Column {
            width: parent.width
            OButton {
                objectName: "accountDetails"
                width: parent.width; height: 83
                quiet: true; hint: "账号管理"
                contentItem: Row {
                    leftPadding: 16; spacing: 12
                    Image {
                        width: 48; height: 48
                        sourceSize: Qt.size(96, 96)
                        anchors.verticalCenter: parent.verticalCenter
                        source: backend.accountAvatar || officialAssets + "ds-avatar.svg"
                        fillMode: Image.PreserveAspectCrop
                    }
                    Column {
                        anchors.verticalCenter: parent.verticalCenter
                        spacing: 6
                        OText { width: 134; text: backend.accountName; font.weight: Font.Medium; font.pixelSize: 13 }
                        OText { width: 134; text: backend.accountCountry || "OPPO 账号"; color: Theme.muted; font.pixelSize: 12 }
                    }
                }
                onClicked: { accountPanel.close(); window.section = "account" }
            }
            Rectangle { anchors.horizontalCenter: parent.horizontalCenter; width: parent.width - 32; height: 1; color: Theme.line }
            OButton {
                width: parent.width; height: 48; quiet: true
                text: "退出账号"; textColor: Theme.danger; font.pixelSize: 13
                onClicked: { accountPanel.close(); logout.open() }
            }
        }
    }
    OPanel {
        id: login
        objectName: "loginPanel"
        title: "登录 OPPO 账号"
        width: Math.min(window.width - 40, 760)
        height: Math.min(window.height - 40, 620)
        onClosed: if (window.requestedDialog === "account") window.requestedDialog = ""
        ColumnLayout {
            anchors.fill: parent; anchors.margins: 14
            Loader {
                id: accountLoader
                active: login.opened
                source: "AccountLoginPane.qml"
                Layout.fillWidth: true; Layout.fillHeight: true
            }
            RowLayout {
                OButton { text: "重新加载"; enabled: !backend.accountBusy; onClicked: accountLoader.item?.reloadLogin() }
                OText {
                    text: backend.accountBusy ? "正在完成账号登录…" : backend.accountMessage
                    Layout.fillWidth: true
                    wrapMode: Text.Wrap
                }
            }
        }
    }
    component Confirm: OPanel {
        id: confirmation
        property string message
        property string confirm
        signal accepted()
        width: 364; height: 194
        OText {
            x: 26; width: parent.width - 52; height: 52
            text: confirmation.message
            color: Theme.muted; wrapMode: Text.Wrap
        }
        Row {
            anchors.bottom: parent.bottom; anchors.bottomMargin: 18
            anchors.horizontalCenter: parent.horizontalCenter; spacing: 12
            OButton { width: 148; text: "取消"; onClicked: confirmation.close() }
            OButton {
                objectName: "confirmAction"; width: 148; text: confirmation.confirm; textColor: Theme.danger
                onClicked: { confirmation.close(); confirmation.accepted() }
            }
        }
    }
    Confirm {
        id: quitPanel
        title: "要退出 OPPO 互联吗？"
        message: backend.remoteActive ? "正在远程控制本设备，退出后将结束连接" : "退出后，正在连接的设备将会断开连接"
        confirm: "退出"
        onAccepted: Qt.quit()
    }
    Confirm {
        id: clearHistory
        property int nextMode: -1
        title: nextMode === 1 ? "保存搜索记录到本机？" : nextMode === 0 ? "只保留本次记录？"
               : nextMode === 2 ? "关闭并清除搜索记录？" : "要清除全部搜索记录吗？"
        message: nextMode === 1 ? "保留当前和之后提交的最近 10 条搜索词。仅保存在本机，按账号分开存储。"
                 : nextMode === 0 ? "删除本机已保存的搜索词，本次运行中仍可查看。"
                 : nextMode === 2 ? "删除当前搜索记录，之后不再记录搜索词。"
                 : "删除当前账号或未登录时的全部搜索记录，不影响其他账号。"
        confirm: nextMode === 1 ? "保存" : nextMode === 0 ? "仅本次运行" : nextMode === 2 ? "关闭并清除" : "清除全部"
        onAccepted: {
            if (nextMode < 0) backend.searchHistory.clear()
            else backend.searchHistory.setMode(nextMode)
        }
    }
    Confirm {
        id: logout
        title: "退出 OPPO 账号"
        message: "退出后，云便签需要重新登录。"
        confirm: "退出账号"
        onAccepted: backend.logoutAccount()
    }
    Confirm {
        id: disconnectPanel
        objectName: "disconnectPanel"
        property bool forget: false
        property string name: ""
        title: forget ? "要删除设备吗？" : "要断开连接吗？"
        message: forget ? "删除“" + name + "”在本机的配对记录。再次连接时需重新配对。"
            : "断开“" + name + "”后，该设备今天不会再自动连接，传输和投屏也会停止。"
        confirm: forget ? "删除设备" : "断开连接"
        onAccepted: backend.confirmDeviceAction()
    }
    OPanel {
        id: information
        property string message: ""
        width: 442; height: explanation.implicitHeight + 96
        OText { id: explanation; x: 26; width: parent.width - 52; wrapMode: Text.Wrap; text: information.message; lineHeight: 1.25 }
    }

    NoteProgress { z: 20 }
    Rectangle {
        parent: Overlay.overlay
        z: 1000
        anchors.bottom: parent.bottom
        anchors.bottomMargin: 24
        anchors.horizontalCenter: parent.horizontalCenter
        width: Math.min(window.width - 48, toastText.implicitWidth + 36)
        height: 40
        radius: 20
        color: "#e52a2a2a"
        visible: window.toastMessage.length > 0
        OText { id: toastText; anchors.centerIn: parent; width: Math.min(implicitWidth, parent.width - 28); text: window.toastMessage; color: "white" }
    }
    Timer { id: toastTimer; interval: 3600; onTriggered: window.toastMessage = "" }
    Connections {
        target: backend
        function onPreviewReady(kind, name, url, text) { filePreview.display(kind, name, url, text) }
        function onToast(message) { window.toastMessage = message; toastTimer.restart() }
        function onConnectionAdded() {
            if (uiPreferences.connectionSound) backend.playConnectionSound()
        }
        function onNavigate(value) { window.section = value }
        function onDeviceSwitched() {
            filePreview.close()
            searchPanel.close()
            syncDialog.close()
            if (["files", "search", "mirror", "extend", "clipboard", "notifications"].includes(window.page))
                window.section = "devices"
        }
        function onConnectionChanged() {
            if (backend.connected && (!window.wasConnected || backend.onlineCount > connectPanel.initialCount))
                connectPanel.close()
            if (!backend.connected && window.wasConnected) {
                searchPanel.close()
                syncDialog.close()
                disconnectPanel.close()
                if (["files", "search", "mirror", "extend", "clipboard", "notifications"].includes(window.page)) window.section = "devices"
            }
            window.wasConnected = backend.connected
        }
        function onShowWindow() {
            tray.hide()
            if (!window.visible || window.visibility === Window.Minimized) window.showNormal()
            window.raise()
            window.requestActivate()
        }
        function onExitRequested() {
            if (backend.connected || backend.remoteActive) {
                backend.showWindow()
                quitPanel.open()
            } else Qt.quit()
        }
        function onAccountLoginRequested() { login.open() }
        function onAccountLoginFinished() { login.close() }
    }
    Repeater {
        model: [Qt.LeftEdge, Qt.RightEdge, Qt.TopEdge, Qt.BottomEdge, Qt.LeftEdge | Qt.TopEdge,
                Qt.LeftEdge | Qt.BottomEdge, Qt.RightEdge | Qt.TopEdge, Qt.RightEdge | Qt.BottomEdge]
        MouseArea {
            required property int modelData
            readonly property bool horizontal: Boolean(modelData & (Qt.LeftEdge | Qt.RightEdge))
            readonly property bool vertical: Boolean(modelData & (Qt.TopEdge | Qt.BottomEdge))
            enabled: !window.maximized
            width: horizontal ? vertical ? 8 : 4 : window.width
            height: vertical ? horizontal ? 8 : 4 : window.height
            x: modelData & Qt.RightEdge ? window.width - width : 0
            y: modelData & Qt.BottomEdge ? window.height - height : 0
            cursorShape: !horizontal ? Qt.SizeVerCursor : !vertical ? Qt.SizeHorCursor :
                modelData === (Qt.LeftEdge | Qt.TopEdge) || modelData === (Qt.RightEdge | Qt.BottomEdge) ?
                Qt.SizeFDiagCursor : Qt.SizeBDiagCursor
            onPressed: window.startSystemResize(modelData)
        }
    }
}
