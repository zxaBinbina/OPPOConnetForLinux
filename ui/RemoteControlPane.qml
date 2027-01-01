import QtQuick
import QtQuick.Controls
import QtQuick.Layouts
import QtQuick.Dialogs
import "."

Item {
    id: pane
    readonly property var paste: backend.remotePaste
    RemotePastePanel {}
    Shortcut {
        sequences: [StandardKey.Paste]
        enabled: pane.visible && pane.paste.active && !pane.paste.reviewing && !backend.remoteSending
            && pane.Window.window.active && !(pane.Window.window.activeFocusItem instanceof TextInput)
            && !(pane.Window.window.activeFocusItem instanceof TextEdit)
        onActivated: pane.paste.prepare()
    }
    property bool passwordVisible: false
    readonly property bool remoteConnecting: backend.remoteReady && backend.remoteStatus === "connecting"
    readonly property string statusLabel: backend.remoteFileOnly ? "正在访问共享文件" : backend.remoteActive ? "正在控制本设备" :
        remoteConnecting ? "正在建立远控连接…" :
        backend.remoteBusy ? "正在连接服务器…" :
        backend.remoteReady ? "可连接" :
        backend.remoteEnabled ? "接收服务未就绪" : "不可连接"

    component LabelText: OText { font.pixelSize: 13 }
    component Hint: LabelText {
        width: parent.width
        color: Theme.muted
        font.pixelSize: 12
        wrapMode: Text.Wrap
        elide: Text.ElideNone
        lineHeight: 1.35
    }
    component IconAction: OButton {
        property string iconName
        property string accessibleLabel
        artwork: iconName
        hint: accessibleLabel
        quiet: true
        implicitHeight: 32
    }

    FileDialog {
        id: remotePicker
        title: "发送到当前远控设备"
        fileMode: FileDialog.OpenFiles
        onAccepted: backend.sendRemoteFiles(selectedFiles)
    }
    ScrollView {
        id: scroll
        anchors.fill: parent
        clip: true
        contentWidth: availableWidth
        ColumnLayout {
            width: scroll.availableWidth
            spacing: 16
            RowLayout {
                Layout.fillWidth: true
                Item { Layout.fillWidth: true }
                OButton { objectName: "remoteGuide"; hint: "操作指引"; glass: true; artwork: Theme.icon("help"); onClicked: guide.open() }
                OButton { objectName: "remoteHistory"; hint: "连接记录"; glass: true; artwork: Theme.icon("history"); onClicked: history.open() }
            }
            RowLayout {
                Layout.fillWidth: true
                Layout.preferredHeight: Math.max(164, Math.min(310, scroll.availableHeight - 414))
                spacing: 8
                ColumnLayout {
                    Layout.fillWidth: true
                    Layout.leftMargin: 32
                    spacing: 9
                    LabelText { text: "本设备名称"; font.pixelSize: 13 }
                    RowLayout {
                        spacing: 8
                        LabelText {
                            text: backend.computerName
                            font.pixelSize: Window.width >= 1080 ? 32 : 24
                            font.weight: Font.DemiBold
                            Layout.maximumWidth: Math.max(124, scroll.availableWidth * 0.44 - badge.implicitWidth - 38)
                        }
                        Rectangle {
                            implicitWidth: badge.implicitWidth + 18
                            implicitHeight: 25
                            radius: 4
                            color: backend.remoteActive ? "#2021a45a" : backend.remoteReady || backend.remoteBusy ? "#20168bff" : Theme.hover
                            Row {
                                id: badge
                                anchors.centerIn: parent
                                spacing: 5
                                Rectangle {
                                    width: 4; height: 4; radius: 2
                                    anchors.verticalCenter: parent.verticalCenter
                                    color: backend.remoteActive ? "#21a45a" : backend.remoteReady || backend.remoteBusy ? "#168bff" : "#999999"
                                }
                                LabelText {
                                    text: pane.statusLabel
                                    font.pixelSize: 11
                                    color: backend.remoteActive ? "#21a45a" : backend.remoteReady || backend.remoteBusy ? Theme.blue : Theme.muted
                                }
                            }
                        }
                    }
                    Item { Layout.preferredHeight: 10 }
                    RowLayout {
                        visible: !backend.remoteActive && !pane.remoteConnecting
                        spacing: 5
                        OSwitch {
                            checked: backend.remoteEnabled
                            enabled: !backend.remoteBusy
                            Accessible.name: "允许远程控制"
                            onToggled: backend.setRemoteEnabled(checked)
                        }
                        LabelText { text: "允许远程控制"; font.weight: Font.DemiBold }
                    }
                    RowLayout {
                        visible: backend.remoteActive || pane.remoteConnecting
                        LabelText { text: backend.remotePeer; Layout.fillWidth: true }
                        OButton {
                            text: pane.remoteConnecting ? "取消连接" : "断开连接"
                            onClicked: backend.stopRemote()
                        }
                    }
                }
                Image {
                    Layout.preferredWidth: Math.min(350, scroll.availableWidth * 0.48)
                    Layout.fillHeight: true
                    source: officialAssets + (backend.remoteActive ? "rc-connected.png" : backend.remoteReady ? "rc-connectable.png" : "rc-off.png")
                    fillMode: Image.PreserveAspectFit
                    horizontalAlignment: Image.AlignRight
                    sourceSize.width: 700
                }
            }
            Rectangle {
                visible: backend.remoteEnabled && backend.remoteMessage.length > 0
                Layout.fillWidth: true
                implicitHeight: errorRow.implicitHeight + 20
                radius: 8
                color: Theme.faint
                RowLayout {
                    id: errorRow
                    anchors.fill: parent
                    anchors.margins: 10
                    LabelText {
                        text: backend.remoteMessage
                        wrapMode: Text.WordWrap
                        elide: Text.ElideNone
                        font.pixelSize: 12
                        color: Theme.muted
                        Layout.fillWidth: true
                    }
                    OButton { text: "重试"; quiet: true; enabled: !backend.remoteBusy; onClicked: backend.retryRemote() }
                }
            }
            Rectangle {
                visible: backend.remoteActive
                Layout.fillWidth: true; implicitHeight: 78
                radius: 16; color: Theme.card
                RowLayout {
                    anchors.fill: parent; anchors.margins: 16
                    ColumnLayout {
                        Layout.fillWidth: true
                        LabelText { text: "发送文件至 " + backend.remotePeer; font.weight: Font.DemiBold; Layout.fillWidth: true }
                        LabelText {
                            text: backend.remoteTransfer || (backend.remoteFilesReady ? "手机确认后开始传输" : "等待文件通道连接")
                            font.pixelSize: 12; color: Theme.muted; Layout.fillWidth: true
                        }
                    }
                    OButton {
                        objectName: "remotePaste"
                        visible: pane.paste.active && !backend.remoteSending
                        text: "粘贴发送"
                        hint: "复制文件或图片后按 Ctrl+V，确认后发送"
                        onClicked: pane.paste.prepare()
                    }
                    OButton {
                        objectName: "remoteSend"
                        text: backend.remoteSending ? "取消发送" : "选择文件"
                        reason: backend.remoteFilesReady ? "" : "手机尚未连接文件通道"
                        primary: !backend.remoteSending
                        onClicked: {
                            if (backend.remoteSending) backend.cancelRemoteSend()
                            else { backend.prepareRemoteSend(); remotePicker.open() }
                        }
                    }
                }
            }
            Rectangle {
                visible: backend.remoteActive && !!backend.remoteIncoming
                Layout.fillWidth: true; implicitHeight: 78
                radius: 16; color: Theme.card
                RowLayout {
                    anchors.fill: parent; anchors.margins: 16
                    ColumnLayout {
                        Layout.fillWidth: true
                        LabelText { text: "接收来自 " + backend.remotePeer + " 的文件"; font.weight: Font.DemiBold; Layout.fillWidth: true }
                        LabelText { text: backend.remoteIncoming; font.pixelSize: 12; color: Theme.muted; Layout.fillWidth: true }
                    }
                    OButton {
                        objectName: "remoteCopyImage"
                        visible: pane.paste.receivedCount === 1
                        text: "复制为图片"
                        onClicked: pane.paste.copyReceived(true)
                    }
                    OButton {
                        objectName: "remoteCopyFiles"
                        visible: pane.paste.receivedCount > 0 && pane.paste.receivedCount <= 64
                        text: "复制文件"
                        onClicked: pane.paste.copyReceived(false)
                    }
                    OButton {
                        objectName: "remoteReceive"
                        text: backend.remoteReceiving ? "取消接收" : "打开接收目录"
                        onClicked: backend.remoteReceiving ? backend.cancelRemoteReceive() : backend.openDownloads()
                    }
                }
            }
            GridLayout {
                Layout.fillWidth: true
                columns: scroll.availableWidth < 580 ? 1 : 2
                columnSpacing: 8
                rowSpacing: 16
                Rectangle {
                    Layout.fillWidth: true
                    Layout.preferredHeight: 304
                    Layout.minimumWidth: 240
                    radius: 16
                    color: Theme.card
                    ColumnLayout {
                        anchors.fill: parent
                        anchors.margins: 16
                        spacing: 10
                        RowLayout {
                            LabelText { text: "同账号连接"; font.pixelSize: 17; font.weight: Font.DemiBold }
                            Rectangle {
                                implicitWidth: 35; implicitHeight: 21; radius: 4; color: "#200080ff"
                                LabelText { text: "推荐"; anchors.centerIn: parent; color: Theme.blue; font.pixelSize: 11; font.weight: Font.Medium }
                            }
                            Item { Layout.fillWidth: true }
                        }
                        Column {
                            Layout.fillWidth: true
                            spacing: 5
                            Hint { text: "• 在手机或平板上登录同一账号" }
                            Hint { text: "• 前往“设置 - 设备互联 - 与电脑互联 - 远程控制电脑”，或在全局搜索中搜索“远程控制电脑”" }
                        }
                        Item { Layout.fillHeight: true }
                        Rectangle {
                            Layout.fillWidth: true
                            Layout.preferredHeight: 132
                            radius: 12
                            color: Theme.faint
                            ColumnLayout {
                                anchors.fill: parent
                                anchors.margins: 12
                                spacing: 12
                                LabelText { text: "当前账号"; font.weight: Font.Medium }
                                RowLayout {
                                    visible: backend.accountLoggedIn
                                    Layout.fillWidth: true
                                    Layout.fillHeight: true
                                    LabelText {
                                        text: backend.accountName
                                        font.pixelSize: 17
                                        font.weight: Font.DemiBold
                                        Layout.fillWidth: true
                                    }
                                    Image {
                                        source: backend.accountAvatar
                                        visible: source.toString().length > 0
                                        Layout.preferredWidth: 48
                                        Layout.preferredHeight: 48
                                        fillMode: Image.PreserveAspectCrop
                                    }
                                }
                                ColumnLayout {
                                    visible: !backend.accountLoggedIn
                                    Layout.alignment: Qt.AlignHCenter
                                    Layout.fillHeight: true
                                    spacing: 12
                                    LabelText { text: "请先登录账号"; font.pixelSize: 17; font.weight: Font.DemiBold; Layout.alignment: Qt.AlignHCenter }
                                    OButton { text: "登录"; primary: true; implicitWidth: 152; Layout.alignment: Qt.AlignHCenter; onClicked: backend.openAccountLogin() }
                                }
                            }
                        }
                    }
                }
                Rectangle {
                    Layout.fillWidth: true
                    Layout.preferredHeight: 304
                    Layout.minimumWidth: 240
                    radius: 16
                    color: Theme.card
                    ColumnLayout {
                        anchors.fill: parent
                        anchors.margins: 16
                        spacing: 10
                        LabelText { text: "密码连接"; font.pixelSize: 17; font.weight: Font.DemiBold }
                        Column {
                            Layout.fillWidth: true
                            spacing: 5
                            Hint { text: "• 在手机或平板上打开“远程控制电脑”" }
                            Hint { text: "• 手动输入设备识别码和连接密码进行连接" }
                        }
                        Item { Layout.fillHeight: true }
                        Rectangle {
                            Layout.fillWidth: true
                            Layout.preferredHeight: 132
                            radius: 12
                            color: Theme.faint
                            ColumnLayout {
                                anchors.fill: parent
                                anchors.margins: 12
                                spacing: 5
                                LabelText { text: "本设备识别码"; font.pixelSize: 12; color: Theme.muted }
                                RowLayout {
                                    Layout.fillWidth: true
                                    LabelText { text: backend.remoteDeviceCode || "—"; font.pixelSize: 21; font.weight: Font.DemiBold; Layout.fillWidth: true }
                                    IconAction { iconName: "rc-copy.png"; accessibleLabel: "复制设备识别码"; enabled: backend.remoteDeviceCode.length > 0; onClicked: backend.copy(backend.remoteDeviceCode) }
                                }
                                LabelText { text: "连接密码"; font.pixelSize: 12; color: Theme.muted }
                                RowLayout {
                                    Layout.fillWidth: true
                                    LabelText {
                                        text: !backend.remoteAllowPassword ? "不允许密码连接" : !backend.remotePassword ? "—" : pane.passwordVisible ? backend.remotePassword : "••••••••"
                                        font.pixelSize: 17
                                        Layout.fillWidth: true
                                    }
                                    IconAction { iconName: pane.passwordVisible ? "rc-password-view.png" : "rc-password-hidden.png"; accessibleLabel: pane.passwordVisible ? "隐藏密码" : "显示密码"; enabled: backend.remoteAllowPassword && backend.remotePassword.length > 0; onClicked: pane.passwordVisible = !pane.passwordVisible }
                                    IconAction { iconName: "rc-edit.png"; accessibleLabel: "修改连接密码"; enabled: !backend.remoteActive; onClicked: passwordDialog.open() }
                                }
                            }
                        }
                    }
                }
            }
            Item { Layout.preferredHeight: 0 }
        }
    }
    OPanel {
        id: guide
        title: "远程控制操作指引"
        width: 494; height: 398
        OText {
            x: 24; width: parent.width - 48
            text: "1. 在电脑上打开“允许远程控制”。\n\n2. 在手机或平板上登录同一账号，打开“设置 - 设备互联 - 与电脑互联 - 远程控制电脑”。\n\n3. 选择此电脑，或输入设备识别码和连接密码。首次共享桌面须在电脑上授权。\n\n4. 在电脑的远控设置中可选一个只读共享文件夹，也可开启控制期间的文字剪贴板同步。\n\n锁屏时仍需通过 Linux 系统认证。请保持电脑连接网络与电源。"
            wrapMode: Text.Wrap
            lineHeight: 1.25
        }
    }
    OPanel {
        id: history
        title: "连接记录"
        width: 512; height: 350
        ColumnLayout {
            anchors.fill: parent; anchors.margins: 18
            OText {
                visible: backend.remoteHistory.length === 0; text: "暂无连接历史"; color: Theme.muted
                Layout.alignment: Qt.AlignCenter; Layout.fillHeight: true
            }
            ListView {
                visible: backend.remoteHistory.length > 0
                Layout.fillWidth: true; Layout.fillHeight: true
                clip: true
                model: backend.remoteHistory
                delegate: OText {
                    required property var modelData
                    width: ListView.view.width; height: 52
                    text: modelData.device_name + "\n" + modelData.connected_at
                }
            }
            OButton { text: "清空记录"; visible: backend.remoteHistory.length > 0; onClicked: backend.clearRemoteHistory() }
        }
    }
    OPanel {
        id: passwordDialog
        title: "修改连接密码"
        width: 380; height: 280
        onOpened: { passwordInput.clear(); passwordConfirm.clear(); passwordError.text = ""; passwordInput.forceActiveFocus() }
        ColumnLayout {
            anchors.fill: parent; anchors.margins: 20; spacing: 10
            TextField { id: passwordInput; Layout.fillWidth: true; placeholderText: "新密码（6–32 位字母或数字）"; echoMode: TextInput.Password; maximumLength: 32 }
            TextField { id: passwordConfirm; Layout.fillWidth: true; placeholderText: "确认密码"; echoMode: TextInput.Password; maximumLength: 32 }
            LabelText { id: passwordError; color: Theme.danger; font.pixelSize: 12 }
            Row {
                spacing: 10
                Layout.alignment: Qt.AlignRight
                OButton { text: "取消"; onClicked: passwordDialog.close() }
                OButton {
                    text: "确定"; primary: true
                    onClicked: {
                        if (!/^[a-zA-Z0-9]{6,32}$/.test(passwordInput.text)) passwordError.text = "请输入 6–32 位字母或数字"
                        else if (passwordInput.text !== passwordConfirm.text) passwordError.text = "两次输入密码不一致"
                        else {
                            backend.setRemotePassword(passwordInput.text)
                            passwordDialog.close()
                        }
                    }
                }
            }
        }
    }
}
