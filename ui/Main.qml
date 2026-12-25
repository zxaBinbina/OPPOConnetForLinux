import QtQuick
import QtQuick.Controls
import QtQuick.Layouts
import QtQuick.Dialogs

ApplicationWindow {
    id: window
    width: 1060
    height: 730
    minimumWidth: 880
    minimumHeight: 620
    visible: true
    title: productName
    color: "#f8f8f8"
    flags: Qt.Window | Qt.FramelessWindowHint
    font.family: appFont
    font.pixelSize: 13
    property string section: "devices"
    property bool collapsed: false
    property string toastMessage: ""
    property int replyId: 0
    property string pendingTitle: ""
    property string pendingText: ""
    property string requestedDialog: ""
    onRequestedDialogChanged: {
        if (requestedDialog === "connect") connectDialog.open()
        else connectDialog.close()
        if (requestedDialog === "account") accountDialog.open()
        else accountDialog.close()
    }
    onClosing: function(close) { if (keepInTray) { close.accepted = false; window.hide() } }

    function setSection(value) {
        section = value
        if (value === "files") backend.refreshFiles()
        if (value === "logs") backend.showLogs()
    }
    function explain(titleText, description) {
        pendingTitle = titleText
        pendingText = description
        information.open()
    }

    component OText: Text {
        color: "#202020"
        font.family: appFont
        font.pixelSize: 13
        font.weight: Font.Normal
        elide: Text.ElideRight
    }
    component OButton: Button {
        id: button
        property bool primary: false
        property bool quiet: false
        property url artwork: ""
        implicitHeight: 36
        implicitWidth: Math.max(74, labelRow.implicitWidth + 30)
        hoverEnabled: true
        background: Rectangle {
            radius: button.primary ? height / 2 : 8
            color: !button.enabled ? (button.quiet ? "transparent" : "#ededed") :
                   button.primary ? (button.down ? "#0877e9" : button.hovered ? "#2c9cff" : "#168bff") :
                   button.down ? "#dfdfdf" : button.hovered ? "#e9e9e9" : button.quiet ? "transparent" : "#f1f1f1"
        }
        contentItem: Item {
            implicitWidth: labelRow.implicitWidth
            Row {
                id: labelRow
                anchors.centerIn: parent
                spacing: 7
                Image {
                    visible: button.artwork.toString() !== ""
                    source: button.artwork
                    width: visible ? 17 : 0
                    height: 17
                    anchors.verticalCenter: parent.verticalCenter
                    sourceSize.width: 24
                    sourceSize.height: 24
                    opacity: button.enabled ? 1 : 0.45
                }
                OText {
                    text: button.text
                    font.weight: Font.Medium
                    color: !button.enabled ? "#a2a2a2" : button.primary ? "white" : "#343434"
                    anchors.verticalCenter: parent.verticalCenter
                }
            }
        }
    }
    component NavButton: AbstractButton {
        id: nav
        property string page: ""
        property string iconName: ""
        property bool indent: false
        width: window.collapsed ? 54 : 160
        height: 34
        hoverEnabled: true
        background: Rectangle {
            radius: 7
            color: window.section === nav.page ? "#e3e3e3" : nav.hovered ? "#eaeaea" : "transparent"
        }
        contentItem: Row {
            leftPadding: window.collapsed ? 17 : nav.indent ? 18 : 6
            spacing: 9
            Image {
                anchors.verticalCenter: parent.verticalCenter
                width: 20
                height: 20
                source: officialAssets + nav.iconName
                sourceSize.width: 28
                sourceSize.height: 28
            }
            OText {
                visible: !window.collapsed
                anchors.verticalCenter: parent.verticalCenter
                text: nav.text
                font.weight: Font.Medium
                width: nav.indent ? 109 : 121
            }
        }
        onClicked: window.setSection(page)
    }
    component OSwitch: Switch {
        id: control
        implicitWidth: 42
        implicitHeight: 24
        indicator: Rectangle {
            width: 38
            height: 22
            radius: 11
            anchors.centerIn: parent
            color: control.checked ? "#168bff" : "#c9c9c9"
            Rectangle {
                x: control.checked ? 18 : 2
                y: 2
                width: 18
                height: 18
                radius: 9
                color: "white"
            }
        }
    }

    // Original Windows client: 180px grey sidebar, 32px rows, 20px artwork.
    Rectangle {
        id: sidebar
        width: window.collapsed ? 74 : 180
        anchors.top: parent.top
        anchors.bottom: parent.bottom
        color: "#f3f3f3"
        clip: true
        Item {
            width: parent.width
            height: 48
            MouseArea {
                anchors.fill: parent
                onPressed: window.startSystemMove()
            }
            Row {
                x: 16
                anchors.verticalCenter: parent.verticalCenter
                spacing: 7
                Image { source: officialAssets + "logo.png"; width: 22; height: 22; sourceSize.width: 32; sourceSize.height: 32 }
                OText { visible: !window.collapsed; text: productName; font.pixelSize: 10; width: 134; elide: Text.ElideRight; anchors.verticalCenter: parent.verticalCenter }
            }
        }
        Rectangle {
            x: 10
            y: 64
            width: window.collapsed ? 54 : 160
            height: 29
            radius: 6
            color: "white"
            border.color: "#dddddd"
            Row {
                anchors.fill: parent
                anchors.leftMargin: 9
                spacing: 7
                Image { anchors.verticalCenter: parent.verticalCenter; source: officialAssets + "search.svg"; width: 13; height: 13; opacity: 0.6 }
                TextInput {
                    visible: !window.collapsed
                    id: search
                    anchors.verticalCenter: parent.verticalCenter
                    width: 123
                    font.family: appFont
                    font.pixelSize: 12
                    color: "#333333"
                    selectByMouse: true
                    onTextChanged: { if (window.section !== "files" && text.length) window.setSection("files") }
                    OText { text: "搜索文件"; color: "#9b9b9b"; font.pixelSize: 12; visible: !search.text && !search.activeFocus }
                }
            }
        }
        Column {
            x: 10
            y: 108
            spacing: 5
            NavButton { text: "设备互联"; page: "devices"; iconName: "sidebar_device_manager.svg" }
            Column {
                visible: backend.connected
                spacing: 3
                NavButton { text: "文件管理"; page: "files"; indent: true; iconName: "sidebar_file_management.svg" }
                NavButton { text: "手机通知"; page: "notifications"; indent: true; iconName: "notify.svg" }
                NavButton { text: "剪贴板同步"; page: "clipboard"; indent: true; iconName: "clipboard_sync.svg" }
                NavButton { text: "屏幕镜像"; page: "mirror"; indent: true; iconName: "sidebar_screen_mirroring.svg" }
                NavButton { text: "屏幕扩展"; page: "extend"; indent: true; iconName: "sidebar_screen_extension.svg" }
            }
            Item { width: 160; height: 16 }
            NavButton { text: "便签"; page: "notes"; iconName: "sidebar_sticky_notes.svg" }
            NavButton { text: "小布助手"; page: "assistant"; iconName: "xiaobu.png" }
            NavButton { text: "远程控制"; page: "remote"; iconName: "sidebar_remote_control.svg" }
        }
        Row {
            visible: !window.collapsed
            x: 10
            anchors.bottom: parent.bottom
            anchors.bottomMargin: 12
            spacing: 56
            OButton {
                width: 34
                implicitWidth: 34
                quiet: true
                text: ""
                contentItem: Rectangle {
                    width: 20; height: 20; radius: 10; color: backend.accountLoggedIn ? "#168bff" : "#b6b6b6"
                    anchors.centerIn: parent
                    OText { anchors.centerIn: parent; text: backend.accountLoggedIn ? backend.accountName.slice(0, 1) : "●"; font.pixelSize: 12; color: "white" }
                }
                ToolTip.visible: hovered
                ToolTip.text: backend.accountLoggedIn ? backend.accountName : "登录 OPPO 账号"
                onClicked: backend.openAccount()
            }
            Row {
                spacing: 2
                OButton { width: 29; implicitWidth: 29; quiet: true; artwork: officialAssets + "setting.svg"; onClicked: window.setSection("settings") }
                OButton { width: 29; implicitWidth: 29; quiet: true; artwork: officialAssets + "sidebar_group_collapse.svg"; onClicked: window.collapsed = true }
            }
        }
        Column {
            visible: window.collapsed
            anchors.bottom: parent.bottom
            anchors.bottomMargin: 12
            anchors.horizontalCenter: parent.horizontalCenter
            spacing: 5
            OButton { implicitWidth: 32; quiet: true; text: "账号"; onClicked: backend.openAccount() }
            OButton { implicitWidth: 32; quiet: true; artwork: officialAssets + "setting.svg"; onClicked: window.setSection("settings") }
            OButton { implicitWidth: 32; quiet: true; artwork: officialAssets + "sidebar_group_expand.svg"; onClicked: window.collapsed = false }
        }
    }

    Item {
        id: titlebar
        anchors.top: parent.top
        anchors.left: sidebar.right
        anchors.right: parent.right
        height: 48
        MouseArea {
            anchors.fill: parent
            onPressed: window.startSystemMove()
            onDoubleClicked: window.visibility === Window.Maximized ? window.showNormal() : window.showMaximized()
        }
        Row {
            anchors.right: parent.right
            anchors.top: parent.top
            spacing: 0
            OButton { width: 44; implicitWidth: 44; implicitHeight: 42; quiet: true; text: "─"; onClicked: window.showMinimized() }
            OButton { width: 44; implicitWidth: 44; implicitHeight: 42; quiet: true; text: "□"; onClicked: window.visibility === Window.Maximized ? window.showNormal() : window.showMaximized() }
            OButton { width: 44; implicitWidth: 44; implicitHeight: 42; quiet: true; text: "×"; onClicked: window.close() }
        }
    }

    Item {
        id: content
        anchors.left: sidebar.right
        anchors.right: parent.right
        anchors.top: titlebar.bottom
        anchors.bottom: parent.bottom
        anchors.leftMargin: 30
        anchors.rightMargin: 30
        anchors.bottomMargin: 24

        ColumnLayout {
            anchors.fill: parent
            visible: window.section === "account"
            spacing: 18
            OText { text: "OPPO 账号"; font.pixelSize: 22; font.weight: Font.DemiBold }
            Rectangle {
                Layout.fillWidth: true
                Layout.preferredHeight: 220
                radius: 12
                color: "white"
                RowLayout {
                    anchors.fill: parent
                    anchors.margins: 24
                    spacing: 20
                    Rectangle {
                        Layout.preferredWidth: 64; Layout.preferredHeight: 64; radius: 32; color: "#e8f3ff"
                        OText { anchors.centerIn: parent; text: backend.accountLoggedIn ? backend.accountName.slice(0, 1) : "O+"; font.pixelSize: 24; color: "#168bff" }
                        Image { anchors.fill: parent; source: backend.accountAvatar; visible: source.toString() !== ""; fillMode: Image.PreserveAspectFit }
                    }
                    ColumnLayout {
                        Layout.fillWidth: true
                        spacing: 12
                        OText { text: backend.accountBusy ? "正在更新登录状态…" : backend.accountLoggedIn ? backend.accountName : "尚未登录"; font.pixelSize: 18; font.weight: Font.Medium }
                        OText { text: "客户端与云便签共用此账号。"; color: "#7f7f7f" }
                        OText { text: backend.accountCountry ? "账号区域：" + backend.accountCountry : "使用 OPPO / 欢太账号登录"; color: "#7f7f7f" }
                        Row {
                            spacing: 10
                            OButton { text: backend.accountLoggedIn ? "切换账号" : "登录账号"; primary: true; enabled: !backend.accountBusy; onClicked: backend.openAccountLogin() }
                            OButton { text: "打开云便签"; visible: backend.accountLoggedIn; onClicked: window.setSection("notes") }
                            OButton { text: "退出账号"; visible: backend.accountLoggedIn; enabled: !backend.accountBusy; onClicked: logoutDialog.open() }
                        }
                    }
                }
            }
            Item { Layout.fillHeight: true }
        }

        Item {
            anchors.fill: parent
            visible: window.section === "devices"
            Item {
                anchors.fill: parent
                visible: !backend.connected && !backend.hasPaired
                Column {
                    width: Math.min(570, parent.width)
                    anchors.horizontalCenter: parent.horizontalCenter
                    y: Math.max(38, (parent.height - height) / 2 - 24)
                    spacing: 28
                    Image {
                        source: officialAssets + "devices.png"
                        width: 230
                        height: 186
                        fillMode: Image.PreserveAspectFit
                        anchors.horizontalCenter: parent.horizontalCenter
                        sourceSize.width: 460
                        sourceSize.height: 372
                    }
                    OText { text: "跨屏互联"; font.pixelSize: 25; font.weight: Font.DemiBold; anchors.horizontalCenter: parent.horizontalCenter }
                    OText {
                        text: "连接手机或平板，在电脑上查看和管理文件，\n同步剪贴板与通知，让设备协同工作。"
                        color: "#868686"
                        font.pixelSize: 14
                        lineHeight: 1.7
                        horizontalAlignment: Text.AlignHCenter
                        width: parent.width
                        wrapMode: Text.WordWrap
                    }
                    Item { width: 1; height: 32 }
                    OButton { text: "连接手机"; primary: true; implicitHeight: 40; implicitWidth: 236; anchors.horizontalCenter: parent.horizontalCenter; onClicked: connectDialog.open() }
                    OButton { text: "手动连接"; quiet: true; anchors.horizontalCenter: parent.horizontalCenter; onClicked: connectDialog.open() }
                }
            }
            Column {
                anchors.fill: parent
                spacing: 20
                visible: backend.connected || backend.hasPaired
                RowLayout {
                    width: parent.width
                    height: 40
                    OText { text: "我的设备"; font.pixelSize: 20; font.weight: Font.DemiBold; Layout.fillWidth: true }
                    OButton { text: "手动连接"; quiet: true; onClicked: connectDialog.open() }
                }
                Rectangle {
                    width: parent.width
                    height: 270
                    radius: 14
                    color: "white"
                    Rectangle {
                        x: 48
                        y: 34
                        width: 88
                        height: 196
                        radius: 21
                        color: "#252d33"
                        Rectangle {
                            x: 3; y: 3; width: parent.width - 6; height: parent.height - 6; radius: 18
                            gradient: Gradient { GradientStop { position: 0; color: "#70b6f0" } GradientStop { position: 1; color: "#91e2e7" } }
                            Rectangle { anchors.horizontalCenter: parent.horizontalCenter; y: 7; width: 7; height: 7; radius: 4; color: "#2f5368" }
                            OText { anchors.centerIn: parent; text: "ColorOS"; color: "white"; font.pixelSize: 18; font.weight: Font.Medium }
                        }
                    }
                    Column {
                        x: 175
                        y: 44
                        width: parent.width - 210
                        spacing: 17
                        OText { text: backend.deviceName; width: parent.width; font.pixelSize: 22; font.weight: Font.DemiBold }
                        Row {
                            spacing: 9
                            Rectangle { width: 64; height: 24; radius: 6; color: backend.connected ? "#eaf7ef" : "#eeeeee"; OText { anchors.centerIn: parent; text: backend.connected ? "已连接" : "未连接"; color: backend.connected ? "#21945c" : "#999999"; font.pixelSize: 12 } }
                            OText { text: "无线连接"; color: "#888888"; anchors.verticalCenter: parent.verticalCenter }
                        }
                        Item { width: 1; height: 8 }
                        Row {
                            spacing: 12
                            OButton { visible: !backend.connected; text: "重新连接"; primary: true; onClicked: backend.reconnect() }
                            OButton { visible: backend.connected; enabled: backend.fileReady; text: "文件管理"; artwork: officialAssets + "sidebar_file_management.svg"; onClicked: backend.openFiles() }
                            OButton { visible: backend.connected; text: "手机投屏"; artwork: officialAssets + "sidebar_screen_mirroring.svg"; onClicked: window.setSection("mirror") }
                            OButton { visible: backend.connected; text: "屏幕扩展"; artwork: officialAssets + "sidebar_screen_extension.svg"; onClicked: window.setSection("extend") }
                        }
                        OText { text: !backend.connected ? "连接后即可继续使用手机文件与同步功能" : backend.fileReady ? "在电脑上查看和管理手机文件" : "正在准备手机文件服务"; color: "#8d8d8d"; font.pixelSize: 12 }
                    }
                    OButton { anchors.right: parent.right; anchors.rightMargin: 15; y: 12; quiet: true; text: "···"; implicitWidth: 34; onClicked: deviceMenu.popup() }
                }
                OText { text: "你可以将电脑文件拖入窗口，发送到手机。"; color: "#919191"; width: parent.width; horizontalAlignment: Text.AlignHCenter; font.pixelSize: 12 }
            }
            DropArea {
                anchors.fill: parent
                enabled: backend.connected
                onDropped: function(drop) { if (drop.hasUrls) backend.upload(drop.urls) }
                Rectangle { anchors.fill: parent; visible: parent.containsDrag; radius: 12; color: "#e8f4ff"; border.color: "#168bff"; border.width: 2; OText { anchors.centerIn: parent; text: "松开以发送到手机"; color: "#168bff"; font.pixelSize: 20 } }
            }
        }

        ColumnLayout {
            anchors.fill: parent
            visible: window.section === "files"
            spacing: 16
            RowLayout {
                Layout.fillWidth: true
                OText { text: "文件管理"; font.pixelSize: 20; font.weight: Font.DemiBold; Layout.fillWidth: true }
                OButton { text: "接收目录"; artwork: officialAssets + "folder.png"; quiet: true; onClicked: backend.openDownloads() }
            }
            RowLayout {
                Layout.fillWidth: true
                OButton { text: "‹"; implicitWidth: 36; onClicked: backend.parentDirectory() }
                Rectangle {
                    Layout.fillWidth: true
                    Layout.preferredHeight: 36
                    radius: 8
                    color: "#eeeeee"
                    TextInput {
                        id: pathInput
                        anchors.fill: parent
                        anchors.margins: 10
                        verticalAlignment: TextInput.AlignVCenter
                        font.family: appFont
                        font.pixelSize: 12
                        color: "#626262"
                        text: backend.remotePath
                        selectByMouse: true
                        clip: true
                        onAccepted: backend.goPath(text)
                    }
                }
                OButton { text: "刷新"; quiet: true; enabled: backend.fileReady && !backend.loading; onClicked: backend.refreshFiles() }
            }
            RowLayout {
                Layout.fillWidth: true
                OButton { text: "发送文件"; primary: true; artwork: officialAssets + "file_entry.svg"; enabled: backend.fileReady; onClicked: uploadDialog.open() }
                OButton { text: "下载"; enabled: fileList.currentIndex >= 0 && backend.fileReady; onClicked: backend.download(fileList.currentIndex) }
                OButton { text: "编辑并回写"; enabled: fileList.currentIndex >= 0 && backend.fileReady && backend.files[fileList.currentIndex] && !backend.files[fileList.currentIndex].is_dir; onClicked: backend.editFile(fileList.currentIndex) }
                OButton { text: "打开下载副本"; quiet: true; enabled: fileList.currentIndex >= 0 && backend.files[fileList.currentIndex] && !backend.files[fileList.currentIndex].is_dir; onClicked: backend.openCopy(fileList.currentIndex) }
                Item { Layout.fillWidth: true }
                OText { text: backend.deviceName; color: "#898989"; Layout.maximumWidth: 230 }
            }
            Rectangle {
                visible: backend.watchedEditLabel.length > 0
                Layout.fillWidth: true
                Layout.preferredHeight: 38
                radius: 8
                color: "#eef6ff"
                border.color: "#cfe4ff"
                RowLayout {
                    anchors.fill: parent
                    anchors.leftMargin: 14
                    anchors.rightMargin: 10
                    OText { text: backend.watchedEditLabel; color: "#1565c0"; font.pixelSize: 12; Layout.fillWidth: true }
                    OButton { visible: backend.watchedEditCount > 0; text: "停止监听"; quiet: true; implicitHeight: 28; onClicked: backend.stopEditWatches() }
                }
            }
            Rectangle {
                Layout.fillWidth: true
                Layout.fillHeight: true
                radius: 12
                color: "white"
                clip: true
                Column {
                    anchors.fill: parent
                    Rectangle {
                        width: parent.width
                        height: 42
                        color: "#fcfcfc"
                        RowLayout {
                            anchors.fill: parent
                            anchors.leftMargin: 22
                            anchors.rightMargin: 24
                            OText { text: "名称"; color: "#939393"; Layout.fillWidth: true; font.pixelSize: 12 }
                            OText { text: "类型"; color: "#939393"; Layout.preferredWidth: 90; font.pixelSize: 12 }
                            OText { text: "大小"; color: "#939393"; Layout.preferredWidth: 90; font.pixelSize: 12 }
                        }
                    }
                    ListView {
                        id: fileList
                        width: parent.width
                        height: parent.height - 42
                        clip: true
                        model: backend.files
                        currentIndex: -1
                        ScrollBar.vertical: ScrollBar { policy: ScrollBar.AsNeeded }
                        delegate: Rectangle {
                            id: entry
                            required property var modelData
                            required property int index
                            width: fileList.width
                            height: search.text && !modelData.name.toLowerCase().includes(search.text.toLowerCase()) ? 0 : 49
                            visible: height > 0
                            color: fileList.currentIndex === index ? "#eaf4ff" : rowMouse.containsMouse ? "#f7f7f7" : "white"
                            RowLayout {
                                anchors.fill: parent
                                anchors.leftMargin: 22
                                anchors.rightMargin: 24
                                spacing: 12
                                Image { source: officialAssets + (entry.modelData.is_dir ? "folder.png" : "file.png"); Layout.preferredWidth: 25; Layout.preferredHeight: 25; sourceSize.width: 40; sourceSize.height: 40; fillMode: Image.PreserveAspectFit }
                                OText { text: entry.modelData.name; Layout.fillWidth: true; font.pixelSize: 13 }
                                OText { text: entry.modelData.typeLabel; color: "#999999"; Layout.preferredWidth: 90; font.pixelSize: 12 }
                                OText { text: entry.modelData.sizeLabel; color: "#999999"; Layout.preferredWidth: 90; font.pixelSize: 12 }
                            }
                            MouseArea {
                                id: rowMouse
                                anchors.fill: parent
                                hoverEnabled: true
                                onClicked: fileList.currentIndex = entry.index
                                onDoubleClicked: backend.openEntry(entry.index)
                            }
                        }
                        OText { anchors.centerIn: parent; visible: !backend.files.length && !backend.loading; text: backend.fileReady ? "此文件夹为空" : "连接手机后，查看和管理手机文件"; color: "#999999"; font.pixelSize: 14 }
                    }
                }
                ProgressBar { anchors.top: parent.top; width: parent.width; height: 2; indeterminate: backend.loading; visible: backend.loading }
            }
            RowLayout {
                Layout.fillWidth: true
                OText { text: backend.fileHint; color: "#999999"; font.pixelSize: 12; Layout.fillWidth: true }
                OButton { text: "上一页"; quiet: true; enabled: backend.pageNumber > 1; onClicked: backend.nextPage(-1) }
                OText { text: backend.pageNumber; color: "#858585" }
                OButton { text: "下一页"; quiet: true; enabled: backend.hasNextPage; onClicked: backend.nextPage(1) }
            }
        }

        ColumnLayout {
            anchors.fill: parent
            visible: window.section === "notifications"
            spacing: 18
            OText { text: "手机通知"; font.pixelSize: 20; font.weight: Font.DemiBold }
            OText { text: "手机通知同步到电脑，支持在电脑上查看、关闭和回复。"; color: "#909090"; font.pixelSize: 13 }
            ListView {
                Layout.fillHeight: true
                Layout.fillWidth: true
                clip: true
                spacing: 12
                model: backend.notifications
                delegate: Rectangle {
                    required property var modelData
                    width: ListView.view.width
                    height: Math.max(116, noticeBody.implicitHeight + 86)
                    radius: 12
                    color: "white"
                    Column {
                        anchors.fill: parent
                        anchors.margins: 20
                        spacing: 8
                        OText { text: modelData.app + "  ·  " + modelData.title; width: parent.width; font.weight: Font.Medium }
                        OText { id: noticeBody; text: modelData.body; width: parent.width; wrapMode: Text.WordWrap; color: "#777777" }
                        Row {
                            spacing: 8
                            OButton { text: "关闭"; quiet: true; onClicked: backend.dismiss(modelData.id) }
                            OButton { text: "回复"; quiet: true; onClicked: { window.replyId = modelData.id; replyDialog.open() } }
                        }
                    }
                }
                OText { anchors.centerIn: parent; visible: !backend.notifications.length; text: "暂无手机通知"; color: "#a1a1a1"; font.pixelSize: 15 }
            }
        }

        ColumnLayout {
            anchors.fill: parent
            visible: window.section === "clipboard"
            spacing: 20
            OText { text: "剪贴板同步"; font.pixelSize: 20; font.weight: Font.DemiBold }
            Rectangle {
                Layout.fillWidth: true; Layout.preferredHeight: 82; radius: 12; color: "white"
                RowLayout {
                    anchors.fill: parent; anchors.margins: 20
                    Column { Layout.fillWidth: true; spacing: 8; OText { text: "跨设备复制与粘贴"; font.weight: Font.Medium } OText { text: "同步电脑与手机复制的文字和图片"; font.pixelSize: 12; color: "#919191" } }
                    OSwitch { checked: backend.clipboardOn; onToggled: backend.setPreferences(checked, backend.notificationsOn, backend.hideDetails) }
                }
            }
            OText { text: "输入文字，复制后即可在手机上粘贴。"; color: "#909090" }
            ScrollView {
                Layout.fillHeight: true; Layout.fillWidth: true
                TextArea { id: clipboardInput; placeholderText: "输入要复制的文字"; wrapMode: TextArea.Wrap; font.family: appFont; font.pixelSize: 14; padding: 20; background: Rectangle { color: "white"; radius: 12 } }
            }
            OButton { text: "复制到剪贴板"; primary: true; onClicked: backend.copy(clipboardInput.text) }
        }

        ScrollView {
            id: settingsScroll
            anchors.fill: parent
            visible: window.section === "settings"
            clip: true
            contentWidth: availableWidth
            ColumnLayout {
            width: settingsScroll.availableWidth
            spacing: 18
            OText { text: "设置"; font.pixelSize: 20; font.weight: Font.DemiBold }
            OText { text: "连接与协同"; color: "#898989"; font.pixelSize: 12 }
            Rectangle {
                Layout.fillWidth: true; Layout.preferredHeight: 304; radius: 12; color: "white"
                Column {
                    anchors.fill: parent
                    Repeater {
                        model: [{label: "自动连接", description: "启动时尝试连接已配对的手机", key: "auto"},
                                {label: "剪贴板同步", description: "跨设备复制和粘贴", key: "clipboard"},
                                {label: "通知同步", description: "在电脑上查看手机通知", key: "notifications"},
                                {label: "隐藏通知详细内容", description: "通知中只显示应用名称", key: "hide"}]
                        delegate: Item {
                            required property var modelData
                            width: parent.width; height: 76
                            RowLayout {
                                anchors.fill: parent; anchors.margins: 20
                                Column { Layout.fillWidth: true; spacing: 7; OText { text: modelData.label; font.weight: Font.Medium } OText { text: modelData.description; color: "#9b9b9b"; font.pixelSize: 12 } }
                                OSwitch {
                                    checked: modelData.key === "auto" ? backend.autoConnect : modelData.key === "clipboard" ? backend.clipboardOn : modelData.key === "notifications" ? backend.notificationsOn : backend.hideDetails
                                    onToggled: {
                                        if (modelData.key === "auto") backend.setAutoConnect(checked)
                                        else backend.setPreferences(modelData.key === "clipboard" ? checked : backend.clipboardOn, modelData.key === "notifications" ? checked : backend.notificationsOn, modelData.key === "hide" ? checked : backend.hideDetails)
                                    }
                                }
                            }
                            Rectangle { anchors.bottom: parent.bottom; x: 20; width: parent.width - 40; height: 1; color: "#f0f0f0"; visible: modelData.key !== "hide" }
                        }
                    }
                }
            }
            OText { text: "关于"; color: "#898989"; font.pixelSize: 12 }
            Rectangle {
                Layout.fillWidth: true; Layout.preferredHeight: 94; radius: 12; color: "white"
                RowLayout {
                    anchors.fill: parent; anchors.margins: 20
                    Image { source: officialAssets + "logo.png"; Layout.preferredWidth: 42; Layout.preferredHeight: 42 }
                    Column { spacing: 7; Layout.fillWidth: true; OText { text: productName; font.weight: Font.Medium } OText { text: productNameEn + " · " + productVersion; color: "#999999"; font.pixelSize: 11 } }
                    OButton { text: "运行日志"; quiet: true; onClicked: backend.showLogs() }
                }
            }
            OButton { text: "重启连接服务"; quiet: true; onClicked: backend.restart() }
            Item { Layout.fillHeight: true }
            }
        }

        Loader {
            id: notesPaneLoader
            anchors.fill: parent
            active: window.section === "notes"
            visible: active
            source: "NotesPane.qml"
        }

        ColumnLayout {
            anchors.fill: parent
            visible: window.section === "mirror"
            spacing: 18
            OText { text: "手机投屏与屏幕镜像"; font.pixelSize: 20; font.weight: Font.DemiBold }
            Rectangle {
                Layout.fillWidth: true
                Layout.preferredHeight: 200
                radius: 12
                color: "white"
                RowLayout {
                    anchors.fill: parent
                    anchors.margins: 24
                    spacing: 24
                    Image { source: officialAssets + "sidebar_screen_mirroring.svg"; Layout.preferredWidth: 68; Layout.preferredHeight: 68; sourceSize.width: 128; sourceSize.height: 128 }
                    ColumnLayout {
                        Layout.fillWidth: true
                        spacing: 10
                        OText { text: backend.castActive ? "手机投屏进行中" : "将手机画面投屏到电脑操作"; font.pixelSize: 16; font.weight: Font.Medium }
                        OText { text: backend.connected ? "基于 ODMF + WebRTC H.264 接收手机画面，支持键鼠反控与返回/主页/熄屏控制。" : "请先在“我的设备”中连接手机。"; color: "#7f7f7f"; font.pixelSize: 12; wrapMode: Text.WordWrap; Layout.fillWidth: true }
                        Row {
                            spacing: 12
                            OButton { text: backend.castActive ? "重新打开投屏窗口" : "开始手机投屏"; primary: true; enabled: backend.connected; onClicked: backend.startMirror() }
                            OButton { text: "停止投屏"; visible: backend.castActive; onClicked: backend.stopMirror() }
                        }
                    }
                }
            }
            Rectangle {
                Layout.fillWidth: true
                Layout.preferredHeight: 220
                radius: 12
                color: "white"
                ColumnLayout {
                    anchors.fill: parent
                    anchors.margins: 22
                    spacing: 14
                    OText { text: "投屏声音与画质"; font.weight: Font.Medium }
                    Row {
                        spacing: 10
                        OText { text: "音频输出："; color: "#666666"; anchors.verticalCenter: parent.verticalCenter }
                        OButton { text: "电脑播放"; primary: backend.audioMode === "pc"; onClicked: backend.setAudioMode("pc") }
                        OButton { text: "手机播放"; primary: backend.audioMode === "phone"; onClicked: backend.setAudioMode("phone") }
                        OButton { text: "双端播放"; primary: backend.audioMode === "both"; onClicked: backend.setAudioMode("both") }
                    }
                    Row {
                        spacing: 10
                        OText { text: "清晰度："; color: "#666666"; anchors.verticalCenter: parent.verticalCenter }
                        OButton { text: "流畅"; primary: backend.qualityMode === "smooth"; onClicked: backend.setQualityMode("smooth") }
                        OButton { text: "高清"; primary: backend.qualityMode === "hd" || backend.qualityMode === "standard"; onClicked: backend.setQualityMode("hd") }
                        OButton { text: "超清"; primary: backend.qualityMode === "uhd"; onClicked: backend.setQualityMode("uhd") }
                    }
                    Row {
                        spacing: 10
                        OText { text: "目标帧率："; color: "#666666"; anchors.verticalCenter: parent.verticalCenter }
                        SpinBox { from: 15; to: 240; value: backend.frameRate; editable: true; onValueModified: backend.setFrameRate(value) }
                        OText { text: "fps，实际帧率取决于手机编码能力"; color: "#7f7f7f"; anchors.verticalCenter: parent.verticalCenter }
                    }
                }
            }
            Item { Layout.fillHeight: true }
        }

        ColumnLayout {
            anchors.fill: parent
            visible: window.section === "extend"
            spacing: 18
            OText { text: "屏幕镜像与扩展"; font.pixelSize: 20; font.weight: Font.DemiBold }
            Rectangle {
                Layout.fillWidth: true
                Layout.preferredHeight: 224
                radius: 12
                color: "white"
                RowLayout {
                    anchors.fill: parent
                    anchors.margins: 24
                    spacing: 24
                    Image { source: officialAssets + "sidebar_screen_extension.svg"; Layout.preferredWidth: 68; Layout.preferredHeight: 68; sourceSize.width: 128; sourceSize.height: 128 }
                    ColumnLayout {
                        Layout.fillWidth: true
                        spacing: 10
                        OText {
                            text: !backend.expandActive ? "将电脑屏幕镜像或扩展到手机 / 平板"
                                : (backend.expandMode === 1 ? "正在运行：屏幕扩展（虚拟副屏）" : "正在运行：电脑屏幕镜像")
                            font.pixelSize: 16; font.weight: Font.Medium
                        }
                        OText {
                            text: "通过 KDE Wayland ScreenCast Portal + PipeWire + H.264 编码推送电脑桌面至 OPPO 设备，并支持触控回传。\n首次启动时请在系统弹窗中选择共享显示器或虚拟输出。"
                            color: "#7f7f7f"; font.pixelSize: 12; wrapMode: Text.WordWrap; Layout.fillWidth: true; lineHeight: 1.6
                        }
                        Row {
                            spacing: 12
                            OButton { text: "电脑镜像到手机"; primary: !backend.expandActive || backend.expandMode === 2; enabled: backend.connected; onClicked: backend.startExpand(2) }
                            OButton { text: "扩展为虚拟副屏"; primary: backend.expandActive && backend.expandMode === 1; enabled: backend.connected; onClicked: backend.startExpand(1) }
                            OButton { text: "停止镜像 / 扩展"; visible: backend.expandActive; onClicked: backend.stopExpand() }
                        }
                    }
                }
            }
            Item { Layout.fillHeight: true }
        }

        ColumnLayout {
            anchors.fill: parent
            visible: window.section === "remote"
            spacing: 18
            OText { text: "远程控制电脑"; font.pixelSize: 20; font.weight: Font.DemiBold }
            Rectangle {
                Layout.fillWidth: true
                Layout.preferredHeight: 206
                radius: 12
                color: "white"
                RowLayout {
                    anchors.fill: parent
                    anchors.margins: 24
                    spacing: 24
                    Image { source: officialAssets + "sidebar_remote_control.svg"; Layout.preferredWidth: 68; Layout.preferredHeight: 68; sourceSize.width: 128; sourceSize.height: 128 }
                    ColumnLayout {
                        Layout.fillWidth: true
                        spacing: 10
                        OText { text: backend.expandActive ? "OPPO 原生局域网远程桌面控制中" : "通过手机触控远程控制此电脑（OPPO 原生通道）"; font.pixelSize: 16; font.weight: Font.Medium }
                        OText {
                            text: "复用 Oplus_ExpandCast + KDE Wayland RemoteDesktop Portal，在手机屏幕直接显示并触控操作电脑桌面与音频，无需第三方闭源服务。"
                            color: "#7f7f7f"; font.pixelSize: 12; wrapMode: Text.WordWrap; Layout.fillWidth: true; lineHeight: 1.55
                        }
                        Row {
                            spacing: 12
                            OButton { text: "启动手机远控电脑"; primary: true; enabled: backend.connected; onClicked: backend.startExpand(2) }
                            OButton { text: "停止远控"; visible: backend.expandActive; onClicked: backend.stopExpand() }
                        }
                    }
                }
            }
            Rectangle {
                Layout.fillWidth: true
                Layout.preferredHeight: 190
                radius: 12
                color: "white"
                ColumnLayout {
                    anchors.fill: parent
                    anchors.margins: 22
                    spacing: 10
                    RowLayout {
                        Layout.fillWidth: true
                        OText { text: "标准 RDP 远程桌面（KDE KRdp）"; font.weight: Font.Medium; Layout.fillWidth: true }
                        OText { text: backend.krdpActive ? "运行中" : "已停止"; color: backend.krdpActive ? "#1ca34d" : "#999999"; font.pixelSize: 12 }
                    }
                    OText {
                        text: "连接地址：" + backend.rdpAddress + "（适用于局域网或 VPN 远程连接；官方公网云远控依赖闭源 Windows 商业 SDK `slsdk.dll`，Linux 端推荐使用原生通道或 RDP）"
                        color: "#7f7f7f"; font.pixelSize: 12; wrapMode: Text.WordWrap; Layout.fillWidth: true; lineHeight: 1.55
                    }
                    Row {
                        spacing: 10
                        OButton { text: backend.krdpActive ? "停止 KRdp 服务" : "启动 KRdp 服务"; onClicked: backend.toggleKrdp(!backend.krdpActive) }
                        OButton { text: "复制连接地址"; onClicked: backend.copy(backend.rdpAddress) }
                        OButton { text: "打开 KDE 远控设置"; quiet: true; onClicked: backend.openKrdpSettings() }
                    }
                }
            }
            Item { Layout.fillHeight: true }
        }

        Column {
            anchors.centerIn: parent
            width: Math.min(parent.width, 540)
            spacing: 26
            visible: window.section === "assistant"
            Image {
                anchors.horizontalCenter: parent.horizontalCenter
                source: officialAssets + "xiaobu.png"
                width: 76; height: 76; sourceSize.width: 128; sourceSize.height: 128
            }
            OText { anchors.horizontalCenter: parent.horizontalCenter; text: "小布助手"; font.pixelSize: 24; font.weight: Font.DemiBold }
            OText { width: parent.width; horizontalAlignment: Text.AlignHCenter; wrapMode: Text.WordWrap; font.pixelSize: 14; color: "#929292"; text: "此功能属于低优先级后置项，暂未开放。"; lineHeight: 1.8 }
        }

        ScrollView {
            anchors.fill: parent
            visible: window.section === "logs"
            TextArea { readOnly: true; text: backend.logs; wrapMode: TextArea.Wrap; font.family: "monospace"; font.pixelSize: 11; background: Rectangle { radius: 12; color: "white" } }
        }
    }

    Dialog {
        id: accountDialog
        anchors.centerIn: parent
        width: Math.min(window.width - 40, 760)
        height: Math.min(window.height - 40, 620)
        modal: true
        title: "登录 OPPO 账号"
        footer: Item {
            implicitHeight: 52
            OButton { anchors.right: parent.right; anchors.rightMargin: 16; text: "关闭"; onClicked: accountDialog.close() }
        }
        background: Rectangle { radius: 14; color: "white" }
        ColumnLayout {
            anchors.fill: parent
            Loader { id: accountLoader; active: accountDialog.opened; source: "AccountLoginPane.qml"; Layout.fillWidth: true; Layout.fillHeight: true }
            RowLayout {
                OButton { text: "重新加载"; enabled: !backend.accountBusy; onClicked: { if (accountLoader.item) accountLoader.item.reloadLogin() } }
                BusyIndicator { running: backend.accountBusy; visible: running; implicitWidth: 28; implicitHeight: 28 }
                OText { text: backend.accountBusy ? "正在完成账号登录…" : backend.accountMessage; Layout.fillWidth: true; wrapMode: Text.WordWrap }
            }
        }
    }
    Dialog {
        id: logoutDialog
        anchors.centerIn: parent
        width: 360
        modal: true
        title: "退出 OPPO 账号"
        footer: Row {
            padding: 12
            spacing: 10
            OButton { text: "取消"; onClicked: logoutDialog.close() }
            OButton { text: "退出账号"; primary: true; onClicked: { backend.logoutAccount(); logoutDialog.close() } }
        }
        OText { text: "退出后，云便签需要重新登录。"; width: parent.width; wrapMode: Text.WordWrap }
    }
    Dialog {
        id: connectDialog
        anchors.centerIn: parent
        width: 432
        height: 552
        modal: true
        title: "连接手机"
        padding: 26
        background: Rectangle { radius: 16; color: "white"; border.color: "#e9e9e9" }
        ColumnLayout {
            anchors.fill: parent
            spacing: 18
            OText { text: "手机和电脑连接同一网络"; font.pixelSize: 16; font.weight: Font.Medium; Layout.alignment: Qt.AlignHCenter }
            OText { text: backend.networkName; color: "#888888"; Layout.alignment: Qt.AlignHCenter }
            Image { source: backend.qrUrl; cache: false; Layout.preferredWidth: 270; Layout.preferredHeight: 270; Layout.alignment: Qt.AlignHCenter; sourceSize.width: 540; sourceSize.height: 540; fillMode: Image.PreserveAspectFit }
            OText { text: "在手机互联功能中打开扫一扫，\n扫描二维码，并在手机上确认连接。"; color: "#888888"; horizontalAlignment: Text.AlignHCenter; Layout.fillWidth: true; font.pixelSize: 13; lineHeight: 1.7 }
            OButton { text: "完成"; primary: true; Layout.alignment: Qt.AlignHCenter; implicitWidth: 130; onClicked: connectDialog.close() }
        }
    }
    Dialog {
        id: information
        anchors.centerIn: parent
        width: 410
        modal: true
        title: window.pendingTitle
        standardButtons: Dialog.Ok
        background: Rectangle { radius: 14; color: "white" }
        OText { width: parent.width; text: window.pendingText; wrapMode: Text.WordWrap; lineHeight: 1.6 }
    }
    Dialog {
        id: replyDialog
        anchors.centerIn: parent
        width: 410
        modal: true
        title: "回复手机通知"
        standardButtons: Dialog.Ok | Dialog.Cancel
        onAccepted: { backend.reply(window.replyId, replyInput.text); replyInput.text = "" }
        TextField { id: replyInput; width: parent.width; placeholderText: "输入回复内容" }
    }
    Menu {
        id: deviceMenu
        MenuItem { text: "打开文件管理"; onTriggered: backend.openFiles() }
        MenuItem { text: "断开连接"; onTriggered: backend.disconnect() }
    }
    FileDialog {
        id: uploadDialog
        title: "选择发送到手机的文件"
        fileMode: FileDialog.OpenFiles
        onAccepted: backend.upload(selectedFiles)
    }
    Rectangle {
        anchors.bottom: parent.bottom
        anchors.bottomMargin: 24
        anchors.horizontalCenter: content.horizontalCenter
        width: Math.min(content.width - 30, toastText.implicitWidth + 36)
        height: 40
        radius: 8
        color: "#eeeeee"
        visible: window.toastMessage.length > 0
        OText { id: toastText; anchors.centerIn: parent; width: Math.min(implicitWidth, parent.width - 24); text: window.toastMessage; color: "#565656" }
    }
    Timer { id: toastTimer; interval: 5000; onTriggered: window.toastMessage = "" }
    Connections {
        target: backend
        function onToast(message) { window.toastMessage = message; toastTimer.restart() }
        function onNavigate(value) { window.section = value }
        function onConnectionChanged() { if (backend.connected && connectDialog.opened) connectDialog.close() }
        function onShowWindow() { window.showNormal(); window.raise(); window.requestActivate() }
        function onAccountLoginRequested() { accountDialog.open() }
        function onAccountLoginFinished() { accountDialog.close() }
    }
    MouseArea {
        anchors.right: parent.right; anchors.bottom: parent.bottom; width: 12; height: 12
        cursorShape: Qt.SizeFDiagCursor
        onPressed: window.startSystemResize(Qt.RightEdge | Qt.BottomEdge)
    }
}
