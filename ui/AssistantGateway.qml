import QtQuick
import QtQuick.Controls
import QtQuick.Dialogs
import QtQuick.Layouts
import "."

ColumnLayout {
    id: page
    readonly property var g: backend.assistantGateway
    readonly property bool write: g.ready && g.writable && !g.phone
    signal back()
    spacing: 10
    function submit() {
        if (!send.enabled || !send.visible || draft.inputMethodComposing) return
        transcript.follow = true
        if (g.send(g.current, draft.text)) draft.clear()
    }
    Connections {
        target: page.g
        function onDraftReset() { draft.clear(); choose.close() }
        function onClosed() { secret.clear(); writable.checked = false; leave.close() }
    }

    RowLayout {
        Layout.fillWidth: true; spacing: 8
        OButton {
            objectName: "gatewayBack"; artwork: "arrowLeft.svg"; quiet: true
            hint: page.g.connected ? "断开并返回" : "返回助手首页"
            onClicked: {
                if (page.g.ready) leave.open()
                else { page.g.close(); page.back() }
            }
        }
        OText {
            text: "本机网关"; font.pixelSize: 20; font.weight: Font.DemiBold
        }
        Item { Layout.fillWidth: true }
        OText {
            visible: page.g.ready; color: Theme.muted; font.pixelSize: 13
            text: page.g.phoneCount + " 部手机在线 · " + page.g.activeCount + " 个任务运行中"
        }
        OButton {
            objectName: "gatewayRefresh"; visible: page.g.ready; quiet: true
            artwork: Theme.icon("refresh"); hint: "刷新网关任务数"; onClicked: page.g.refresh()
        }
        OButton {
            objectName: "gatewayNew"; text: "新任务"; visible: page.g.ready && page.g.writable
            onClicked: { page.g.create(); draft.forceActiveFocus() }
        }
    }

    component Field: TextField {
        id: field
        Layout.fillWidth: true; Layout.preferredHeight: 42
        leftPadding: 12; rightPadding: 12; font.family: appFont
        color: Theme.ink; placeholderTextColor: Theme.muted
        enabled: !page.g.connected
        background: Rectangle { color: Theme.panel; radius: 10; border.color: field.activeFocus ? Theme.blue : Theme.line }
    }
    Rectangle {
        visible: !page.g.ready
        Layout.fillWidth: true; Layout.fillHeight: true
        color: Theme.card; radius: 18
        ColumnLayout {
            width: Math.min(448, parent.width - 48)
            anchors.centerIn: parent; spacing: 14
            OText { text: "连接 GenericAgent"; font.weight: Font.DemiBold; font.pixelSize: 19 }
            OText {
                Layout.fillWidth: true; color: Theme.muted; wrapMode: Text.Wrap; lineHeight: 1.4
                text: "使用你在本机启动的网关，查看已配对手机的实时会话。只连接开启令牌验证、关闭局域网访问的可信服务。"
            }
            RowLayout {
                Layout.fillWidth: true; spacing: 8
                OText { text: "127.0.0.1"; font.pixelSize: 15; Layout.preferredWidth: 90 }
                Field {
                    id: port; objectName: "gatewayPort"; text: "48765"; maximumLength: 5
                    inputMethodHints: Qt.ImhDigitsOnly; placeholderText: "网关端口"
                }
            }
            RowLayout {
                Layout.fillWidth: true; spacing: 8
                OText { text: "网关令牌"; Layout.preferredWidth: 90 }
                Field {
                    id: secret; objectName: "gatewayToken"; echoMode: TextInput.Password
                    inputMethodHints: Qt.ImhHiddenText | Qt.ImhNoPredictiveText
                    maximumLength: 8192; placeholderText: "GA_WS_TOKEN，仅用于本次认证"
                }
            }
            RowLayout {
                Layout.fillWidth: true
                OText { text: "本次允许向网关发送任务"; Layout.fillWidth: true }
                OSwitch {
                    id: writable; objectName: "gatewayWrite"; Accessible.name: "允许向网关发送任务"
                    enabled: !page.g.connected
                }
            }
            OText {
                Layout.fillWidth: true; Layout.minimumHeight: 48
                color: writable.checked ? Theme.ink : Theme.muted; font.pixelSize: 13
                wrapMode: Text.Wrap; lineHeight: 1.35
                text: writable.checked
                    ? "网关自行决定工具权限，可能读取本地文件、运行命令、保存会话或联系外部模型。请先核对网关的权限。手机会话仍为只读。"
                    : "默认只读。Linux 客户端在断开时清除本次任务列表和消息，网关端的记录按其自身设置保存。"
            }
            RowLayout {
                Layout.fillWidth: true; spacing: 12
                OText {
                    Layout.fillWidth: true; text: page.g.notice; wrapMode: Text.Wrap
                    font.pixelSize: 13; color: page.g.connected ? Theme.muted : Theme.danger
                }
                OButton {
                    objectName: "gatewayConnect"; primary: true
                    text: page.g.connected ? "取消连接" : writable.checked ? "连接并允许发送" : "只读连接"
                    reason: !page.g.connected && (!secret.text || !port.text) ? "请输入端口和网关令牌" : ""
                    onClicked: {
                        if (page.g.connected) page.g.close()
                        else if (page.g.open(port.text, secret.text, writable.checked)) secret.clear()
                    }
                }
            }
        }
    }

    RowLayout {
        visible: page.g.ready; spacing: 10
        Layout.fillWidth: true; Layout.fillHeight: true
        Rectangle {
            Layout.preferredWidth: Math.min(232, page.width * 0.28); Layout.fillHeight: true
            color: Theme.card; radius: 16
            ColumnLayout {
                anchors.fill: parent; anchors.margins: 10
                OText { text: "本次任务"; leftPadding: 6; font.weight: Font.Medium; Layout.preferredHeight: 30 }
                ListView {
                    id: tasks; objectName: "gatewayTasks"
                    Layout.fillWidth: true; Layout.fillHeight: true; spacing: 5
                    model: page.g.tasks; clip: true
                    ScrollBar.vertical: ScrollBar {}
                    delegate: OButton {
                        required property int index
                        required property var modelData
                        objectName: "gatewayTask-" + index
                        width: tasks.width - 5; height: 62
                        active: modelData.key === page.g.current
                        quiet: true; hint: modelData.title
                        onClicked: page.g.select(modelData.key)
                        contentItem: Column {
                            spacing: 5; leftPadding: 9; topPadding: 9
                            OText { text: modelData.title; width: parent.width - 14; font.weight: Font.Medium }
                            OText {
                                text: (modelData.phone ? "手机" : "电脑") + " · " + modelData.state
                                color: modelData.active ? Theme.blue : Theme.muted
                                width: parent.width - 14; font.pixelSize: 12
                            }
                        }
                    }
                }
                OButton {
                    objectName: "gatewayDisconnect"; text: "断开连接"; quiet: true
                    Layout.fillWidth: true; onClicked: leave.open()
                }
            }
        }
        Rectangle {
            Layout.fillWidth: true; Layout.fillHeight: true; radius: 16; color: Theme.card
            ColumnLayout {
                anchors.fill: parent; anchors.margins: 14; spacing: 9
                RowLayout {
                    Layout.fillWidth: true
                    OText { Layout.fillWidth: true; text: page.g.title; font.pixelSize: 16; font.weight: Font.DemiBold }
                    OText {
                        visible: page.g.tokens > 0; text: page.g.tokens + " tokens"
                        color: Theme.muted; font.pixelSize: 12
                    }
                    OButton {
                        objectName: "gatewayForget"; visible: page.write && !page.g.busy
                        artwork: Theme.icon("close-line"); hint: "从本次列表移除，保留网关记录"; quiet: true
                        onClicked: page.g.forget()
                    }
                }
                Item {
                    Layout.fillWidth: true; Layout.fillHeight: true
                    AssistantMessages { id: transcript; agent: page.g; anchors.fill: parent }
                    OText {
                        anchors.centerIn: parent; width: parent.width - 20
                        visible: !page.g.messages.length && parent.height > 74
                        text: page.g.phone ? "等待手机发送新消息" : page.write ? "输入任务，使用网关配置的模型和工具"
                            : "只读模式已连接，等待手机会话"
                        horizontalAlignment: Text.AlignHCenter; color: Theme.muted
                        wrapMode: Text.Wrap; lineHeight: 1.5
                    }
                }
                OText {
                    Layout.fillWidth: true; font.pixelSize: 12
                    text: page.g.notice || (page.g.phone ? "手机会话只读 · " + page.g.status
                        : page.write ? page.g.status : "网关只读")
                    color: page.g.notice ? Theme.danger : Theme.muted
                }
                Rectangle { visible: page.write; Layout.fillWidth: true; height: 1; color: Theme.line }
                ScrollView {
                    visible: page.write && !!page.g.question
                    Layout.fillWidth: true; Layout.preferredHeight: 64; clip: true
                    TextArea {
                        readOnly: true; textFormat: TextEdit.PlainText; selectByMouse: true
                        color: Theme.ink; background: null; wrapMode: TextEdit.Wrap; font.family: appFont
                        text: page.g.question + (page.g.choices.length ? "\n" + page.g.choices.join(" / ") : "")
                    }
                }
                ScrollView {
                    Layout.fillWidth: true; Layout.preferredHeight: 62; visible: page.write
                    TextArea {
                        id: draft; objectName: "gatewayInput"
                        font.family: appFont; font.pixelSize: 15; background: null; color: Theme.ink
                        placeholderTextColor: Theme.muted; selectByMouse: true
                        placeholderText: page.g.question ? "输入你的回答" : "输入任务 · Ctrl+Enter 发送"
                        wrapMode: TextEdit.Wrap; textFormat: TextEdit.PlainText
                        inputMethodHints: Qt.ImhNoPredictiveText
                        Keys.onPressed: event => {
                            if ((event.key === Qt.Key_Return || event.key === Qt.Key_Enter)
                                    && (event.modifiers & Qt.ControlModifier) && !inputMethodComposing) {
                                if (!event.isAutoRepeat) page.submit()
                                event.accepted = true
                            }
                        }
                    }
                }
                RowLayout {
                    visible: page.write; Layout.fillWidth: true; spacing: 4
                    OButton {
                        objectName: "gatewayAttach"; text: page.g.picture || page.g.preparing ? "移除" : "图片"
                        quiet: true; visible: !page.g.question
                        reason: page.g.busy ? "请先等待任务结束" : ""
                        onClicked: page.g.picture || page.g.preparing ? page.g.detach() : choose.open()
                    }
                    OText {
                        Layout.fillWidth: true; font.pixelSize: 12; color: Theme.muted
                        text: page.g.preparing ? "正在准备…" : page.g.picture
                    }
                    OButton {
                        objectName: "gatewayStop"; text: "停止"; visible: page.g.busy || !!page.g.question
                        onClicked: page.g.cancel(page.g.current)
                    }
                    OButton {
                        id: send; objectName: "gatewaySend"; primary: true
                        text: page.g.question ? "回答" : "发送"
                        reason: page.g.reason || (draft.length > 16000 ? "最多 16000 字" : draft.text.trim() ? "" : "请输入消息")
                        onClicked: page.submit()
                    }
                }
            }
        }
    }
    FileDialog {
        id: choose; title: "发送本次图片"; nameFilters: ["图片 (*.png *.jpg *.jpeg *.webp)"]
        onAccepted: page.g.attach(selectedFile)
    }
    OPanel {
        id: leave
        title: "断开本机网关？"; width: Math.min(430, parent.width - 30); height: 222
        ColumnLayout {
            anchors.fill: parent; anchors.leftMargin: 24; anchors.rightMargin: 24; anchors.bottomMargin: 20
            OText {
                Layout.fillWidth: true; Layout.fillHeight: true; wrapMode: Text.Wrap; lineHeight: 1.4
                text: (page.g.localBusy ? "你有正在进行的任务。如需停止，请先返回任务点击停止。" : "")
                    + "本次实时消息将清空，网关上的记录和任务会保留。"
            }
            RowLayout {
                Layout.alignment: Qt.AlignRight
                OButton { text: "返回"; onClicked: leave.close() }
                OButton {
                    objectName: "gatewayLeave"; primary: true; text: "断开连接"
                    onClicked: { page.g.close(); page.back() }
                }
            }
        }
    }
}
