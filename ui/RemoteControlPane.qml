import QtQuick
import QtQuick.Controls
import QtQuick.Layouts

Item {
    id: pane
    property bool passwordVisible: false
    readonly property bool remoteConnecting: backend.remoteReady && backend.remoteStatus === "connecting"
    readonly property string statusLabel: backend.remoteActive ? "正在控制本设备" :
        remoteConnecting ? "正在建立远控连接…" :
        backend.remoteBusy ? "正在连接服务器…" :
        backend.remoteReady ? "可连接" :
        backend.remoteEnabled ? "接收服务未就绪" : "不可连接"

    component LabelText: Text {
        font.family: appFont
        font.pixelSize: 13
        color: "#242424"
        elide: Text.ElideRight
    }
    component Action: Button {
        id: button
        property bool primary: false
        property bool quiet: false
        implicitHeight: 34
        implicitWidth: Math.max(32, contentItem.implicitWidth + 26)
        hoverEnabled: true
        background: Rectangle {
            radius: button.primary ? 17 : 7
            color: !button.enabled ? "#e8e8e8" : button.primary ? (button.down ? "#0877e9" : "#168bff") :
                button.hovered ? "#e9e9e9" : button.quiet ? "transparent" : "#eeeeee"
        }
        contentItem: LabelText {
            text: button.text
            horizontalAlignment: Text.AlignHCenter
            verticalAlignment: Text.AlignVCenter
            color: !button.enabled ? "#aaaaaa" : button.primary ? "white" : "#343434"
        }
    }
    component Toggle: Switch {
        id: toggle
        implicitWidth: 42
        implicitHeight: 26
        indicator: Rectangle {
            anchors.centerIn: parent
            width: 36
            height: 20
            radius: 10
            color: toggle.checked ? "#168bff" : "#c9c9c9"
            opacity: toggle.enabled ? 1 : 0.5
            Rectangle {
                x: toggle.checked ? 18 : 2
                y: 2
                width: 16
                height: 16
                radius: 8
                color: "white"
            }
        }
    }
    component Hint: LabelText {
        width: parent.width
        color: "#858585"
        font.pixelSize: 12
        wrapMode: Text.WordWrap
        elide: Text.ElideNone
        lineHeight: 1.5
    }
    component IconAction: Action {
        id: iconButton
        property string iconName: ""
        property string accessibleLabel: ""
        implicitWidth: 32
        quiet: true
        Accessible.name: accessibleLabel
        ToolTip.visible: hovered
        ToolTip.text: accessibleLabel
        contentItem: Image {
            source: officialAssets + iconButton.iconName
            sourceSize.width: 24
            sourceSize.height: 24
            fillMode: Image.PreserveAspectFit
        }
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
                Action { text: "操作指引"; quiet: true; onClicked: guide.open() }
                Action { text: "连接记录"; quiet: true; onClicked: history.open() }
            }
            RowLayout {
                Layout.fillWidth: true
                Layout.preferredHeight: 216
                spacing: 8
                ColumnLayout {
                    Layout.fillWidth: true
                    Layout.leftMargin: 16
                    spacing: 9
                    LabelText { text: "本设备名称"; font.pixelSize: 13 }
                    LabelText {
                        text: backend.computerName
                        font.pixelSize: 28
                        font.weight: Font.DemiBold
                        Layout.fillWidth: true
                    }
                    Rectangle {
                        implicitWidth: badge.implicitWidth + 18
                        implicitHeight: 25
                        radius: 4
                        color: backend.remoteActive ? "#e7f5eb" : backend.remoteReady || backend.remoteBusy ? "#e8f3ff" : "#ededed"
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
                                color: backend.remoteActive ? "#21a45a" : backend.remoteReady || backend.remoteBusy ? "#168bff" : "#888888"
                            }
                        }
                    }
                    Item { Layout.preferredHeight: 10 }
                    RowLayout {
                        visible: !backend.remoteActive && !pane.remoteConnecting
                        spacing: 5
                        Toggle {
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
                        Action {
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
                color: "#eeeeee"
                RowLayout {
                    id: errorRow
                    anchors.fill: parent
                    anchors.margins: 10
                    LabelText {
                        text: backend.remoteMessage
                        wrapMode: Text.WordWrap
                        elide: Text.ElideNone
                        font.pixelSize: 12
                        color: "#747474"
                        Layout.fillWidth: true
                    }
                    Action { text: "重试"; quiet: true; enabled: !backend.remoteBusy; onClicked: backend.retryRemote() }
                }
            }
            GridLayout {
                Layout.fillWidth: true
                columns: scroll.availableWidth < 580 ? 1 : 2
                columnSpacing: 16
                rowSpacing: 16
                Rectangle {
                    Layout.fillWidth: true
                    Layout.preferredHeight: 304
                    Layout.minimumWidth: 240
                    radius: 16
                    color: "white"
                    ColumnLayout {
                        anchors.fill: parent
                        anchors.margins: 16
                        spacing: 10
                        RowLayout {
                            LabelText { text: "同账号连接"; font.pixelSize: 17; font.weight: Font.DemiBold }
                            Rectangle {
                                implicitWidth: 35; implicitHeight: 21; radius: 4; color: "#e5f2ff"
                                LabelText { text: "推荐"; anchors.centerIn: parent; color: "#168bff"; font.pixelSize: 11; font.weight: Font.Medium }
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
                            color: "#f6f6f6"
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
                                    Action { text: "登录"; primary: true; implicitWidth: 152; Layout.alignment: Qt.AlignHCenter; onClicked: backend.openAccountLogin() }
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
                    color: "white"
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
                            color: "#f6f6f6"
                            ColumnLayout {
                                anchors.fill: parent
                                anchors.margins: 12
                                spacing: 5
                                LabelText { text: "本设备识别码"; font.pixelSize: 12; color: "#777777" }
                                RowLayout {
                                    Layout.fillWidth: true
                                    LabelText { text: backend.remoteDeviceCode || "—"; font.pixelSize: 21; font.weight: Font.DemiBold; Layout.fillWidth: true }
                                    IconAction { iconName: "rc-copy.png"; accessibleLabel: "复制设备识别码"; enabled: backend.remoteDeviceCode.length > 0; onClicked: backend.copy(backend.remoteDeviceCode) }
                                }
                                LabelText { text: "连接密码"; font.pixelSize: 12; color: "#777777" }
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
            RowLayout {
                Layout.fillWidth: true
                LabelText { text: "允许使用密码连接"; color: "#777777"; font.pixelSize: 12; Layout.fillWidth: true }
                Toggle { checked: backend.remoteAllowPassword; enabled: !backend.remoteActive && !backend.remoteBusy; onToggled: backend.setRemoteAllowPassword(checked) }
            }
            RowLayout {
                Layout.fillWidth: true
                LabelText { text: "远程控制结束后锁屏"; color: "#777777"; font.pixelSize: 12; Layout.fillWidth: true }
                Toggle { checked: backend.remoteLockAfterEnd; onToggled: backend.setRemoteLockAfterEnd(checked) }
            }
            Item { Layout.preferredHeight: 8 }
        }
    }
    Dialog {
        id: guide
        title: "远程控制操作指引"
        modal: true
        anchors.centerIn: Overlay.overlay
        width: Math.min(520, pane.width)
        standardButtons: Dialog.Ok
        contentItem: LabelText {
            text: "1. 在电脑上打开“允许远程控制”。\n\n2. 在手机或平板上登录同一账号，打开“设置 - 设备互联 - 与电脑互联 - 远程控制电脑”。\n\n3. 选择此电脑，或输入设备识别码和连接密码。\n\n请保持电脑连接网络与电源。"
            wrapMode: Text.WordWrap
            elide: Text.ElideNone
            lineHeight: 1.5
        }
    }
    Dialog {
        id: history
        title: "连接记录"
        modal: true
        anchors.centerIn: Overlay.overlay
        width: Math.min(520, pane.width)
        height: 350
        standardButtons: Dialog.Close
        contentItem: ColumnLayout {
            LabelText { visible: backend.remoteHistory.length === 0; text: "暂无连接历史"; color: "#999999"; Layout.alignment: Qt.AlignCenter; Layout.fillHeight: true }
            ListView {
                visible: backend.remoteHistory.length > 0
                Layout.fillWidth: true
                Layout.fillHeight: true
                clip: true
                model: backend.remoteHistory
                delegate: LabelText {
                    required property var modelData
                    width: ListView.view.width
                    height: 52
                    text: modelData.device_name + "\n" + modelData.connected_at
                }
            }
            Action { text: "清空记录"; visible: backend.remoteHistory.length > 0; onClicked: backend.clearRemoteHistory() }
        }
    }
    Dialog {
        id: passwordDialog
        title: "修改连接密码"
        modal: true
        anchors.centerIn: Overlay.overlay
        width: 360
        onOpened: { passwordInput.text = ""; passwordConfirm.text = ""; passwordError.text = "" }
        footer: DialogButtonBox {
            standardButtons: Dialog.Ok | Dialog.Cancel
            onAccepted: {
                if (!/^[a-zA-Z0-9]{6,32}$/.test(passwordInput.text)) passwordError.text = "请输入 6–32 位字母或数字"
                else if (passwordInput.text !== passwordConfirm.text) passwordError.text = "两次输入密码不一致"
                else {
                    backend.setRemotePassword(passwordInput.text)
                    passwordDialog.close()
                }
            }
            onRejected: passwordDialog.close()
        }
        contentItem: ColumnLayout {
            TextField { id: passwordInput; Layout.fillWidth: true; placeholderText: "新密码（6–32 位字母或数字）"; echoMode: TextInput.Password; maximumLength: 32 }
            TextField { id: passwordConfirm; Layout.fillWidth: true; placeholderText: "确认密码"; echoMode: TextInput.Password; maximumLength: 32 }
            LabelText { id: passwordError; color: "#e35858"; font.pixelSize: 12; text: "" }
        }
    }
}
