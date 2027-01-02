import QtQuick
import QtQuick.Controls
import QtQuick.Dialogs
import QtQuick.Layouts
import "."

ColumnLayout {
    id: page
    readonly property var agent: backend.assistant
    readonly property bool personal: agent.lane === "personal"
    readonly property bool checkRequired: !personal && !agent.allowed
    readonly property string pending: agent.busy ? "请先等待当前请求结束或点击停止" : ""
    readonly property string composerBusy: agent.preparing ? "正在准备附件…" : agent.canQueue ? "" : pending
    readonly property string endpoint: personal ? agent.model.base || "" : "OPPO 小布 Next"
    signal back()
    signal settings()
    spacing: 9

    function submit() {
        if (!submitButton.visible || !submitButton.enabled || draft.inputMethodComposing) return
        transcript.follow = true
        if (agent.canQueue ? agent.enqueue(draft.text) : agent.send(draft.text)) draft.clear()
    }
    Component.onCompleted: {
        if (agent.stage === "action") approval.show()
        else if (personal && !agent.models.length && !agent.busy) models.open()
    }
    Connections {
        target: page.agent
        function onDraftReset() { draft.clear(); preview.close(); files.close(); results.close() }
        function onClosed() { models.close(); history.close(); approval.close() }
    }

    RowLayout {
        Layout.fillWidth: true; spacing: 6
        OButton {
            objectName: "assistantBack"; artwork: "arrowLeft.svg"; quiet: true
            hint: "返回助手首页"; reason: page.pending; onClicked: page.back()
        }
        OText {
            Layout.fillWidth: true; Layout.minimumWidth: 72
            text: page.agent.title; font.pixelSize: 18; font.weight: Font.DemiBold
        }
        OText {
            visible: page.agent.tokens > 0 && page.width > 630; color: Theme.muted; font.pixelSize: 12
            text: page.agent.tokens + " tokens"
        }
        OButton {
            objectName: "assistantOutputs"; visible: page.agent.outputs.length > 0
            text: "已保存 " + page.agent.outputs.length; onClicked: results.open()
        }
        OButton {
            objectName: "assistantHistory"; hint: "历史会话"; reason: page.pending
            artwork: Theme.icon("history"); quiet: true; onClicked: history.open()
        }
        OButton {
            objectName: "assistantNew"; text: "新对话"; reason: page.pending
            onClicked: { page.agent.create(); draft.forceActiveFocus() }
        }
        OButton {
            objectName: "assistantSettings"; hint: "小布助手设置"; quiet: true
            artwork: Theme.icon("sidebar_settings"); onClicked: page.settings()
        }
    }

    Rectangle {
        Layout.fillWidth: true; Layout.fillHeight: true; radius: 18; color: Theme.card
        ColumnLayout {
            anchors.fill: parent; anchors.margins: 16; spacing: 10
            RowLayout {
                Layout.fillWidth: true
                OText {
                    text: page.personal ? "个人模型" : "小布 Next"
                    font.weight: Font.DemiBold; font.pixelSize: 15
                }
                OButton {
                    objectName: "assistantModel"
                    visible: !page.checkRequired
                    text: {
                        const label = page.agent.model.name || "添加模型"
                        return label.length > 18 ? label.slice(0, 16) + "…" : label
                    }
                    hint: page.agent.model.model || ""; reason: page.pending
                    onClicked: models.open()
                }
                OText {
                    Layout.fillWidth: true; visible: !page.checkRequired; color: Theme.muted
                    text: page.endpoint; elide: Text.ElideMiddle; font.pixelSize: 12
                }
                Item { Layout.fillWidth: true; visible: page.checkRequired }
                OButton {
                    objectName: "assistantPhonePair"; visible: !page.personal && page.agent.allowed
                    text: "手机配对"; reason: page.pending
                    onClicked: pairing.open()
                }
                OButton {
                    objectName: "assistantCheck"; visible: page.checkRequired
                    reason: page.pending || (backend.accountLoggedIn && !page.agent.available ? "请先准备本地 Windows 参考包" : "")
                    text: backend.accountLoggedIn ? "检查使用资格" : "登录 OPPO 账号"
                    onClicked: backend.accountLoggedIn ? page.agent.check() : backend.openAccountLogin()
                }
            }

            Item {
                Layout.fillWidth: true; Layout.fillHeight: true
                AssistantMessages { id: transcript; anchors.fill: parent }
                Column {
                    anchors.centerIn: parent; width: Math.min(456, parent.width - 32)
                    spacing: 12; visible: !page.agent.messages.length && parent.height > 86
                    OText {
                        width: parent.width; horizontalAlignment: Text.AlignHCenter
                        font.pixelSize: 21; font.weight: Font.DemiBold
                        text: page.checkRequired ? "小布 Next 需要账号资格" : "有什么想聊的？"
                    }
                    OText {
                        width: parent.width; horizontalAlignment: Text.AlignHCenter; wrapMode: Text.Wrap
                        color: Theme.muted; lineHeight: 1.4; font.pixelSize: 13
                        text: page.checkRequired ? "登录后，可向 OPPO 查询当前账号的使用资格。已有会话仍可在本机查看。"
                            : page.agent.tools ? "可请求保存文档、查找接收目录中的文件、选取网页文字和补充信息。每次操作都需要你确认。"
                            : "发送时将把问题、当前对话的近期文字和本次附件交给所选模型。会话记录仅保存在这台电脑。"
                    }
                }
            }
            RowLayout {
                Layout.fillWidth: true; visible: !!status.text || review.visible
                OText {
                    id: status; objectName: "assistantStatus"; color: Theme.muted
                    Layout.fillWidth: true; text: page.agent.preparing ? "正在准备附件…" : page.agent.status || page.agent.reason ||
                        (!page.agent.persistent ? "账号信息不完整，本次模型设置和对话仅在内存中保留" : "")
                    wrapMode: Text.Wrap; font.pixelSize: 13; maximumLineCount: 2
                }
                OButton {
                    id: review; objectName: "assistantReview"; visible: page.agent.stage === "action"
                    text: "查看请求"; onClicked: approval.show()
                }
            }

            ListView {
                id: queued
                objectName: "assistantQueue"
                visible: count > 0
                Layout.fillWidth: true; Layout.preferredHeight: Math.min(2, count) * 34
                model: page.agent.queue; clip: true
                ScrollBar.vertical: ScrollBar {}
                delegate: RowLayout {
                    id: waiting
                    required property int index
                    required property var modelData
                    width: queued.width - 12; height: 34
                    OText { text: "待发送 " + (waiting.index + 1); color: Theme.muted; font.pixelSize: 12 }
                    OText {
                        Layout.fillWidth: true; font.pixelSize: 13
                        text: [waiting.modelData.text, ...waiting.modelData.files].filter(Boolean).join("  ·  ")
                    }
                    OButton {
                        objectName: "assistantUnqueue-" + waiting.index
                        hint: "从队列移除"; quiet: true; implicitHeight: 28
                        artwork: Theme.icon("close-line"); iconSize: 14
                        onClicked: page.agent.unqueue(waiting.modelData.key)
                    }
                }
            }

            Rectangle {
                Layout.fillWidth: true
                implicitHeight: composer.implicitHeight + 18
                color: Theme.surface; border.color: draft.activeFocus ? Theme.blue : Theme.line; radius: 14
                ColumnLayout {
                    id: composer
                    anchors.fill: parent; anchors.margins: 9; spacing: 6
                    ListView {
                        id: attachments
                        visible: count > 0
                        Layout.fillWidth: true; Layout.preferredHeight: 56
                        model: page.agent.attachments; clip: true; spacing: 6
                        orientation: ListView.Horizontal
                        ScrollBar.horizontal: ScrollBar {}
                        delegate: Rectangle {
                            id: chip
                            required property int index
                            required property var modelData
                            width: 194; height: 50; radius: 8; color: Theme.card
                            RowLayout {
                                anchors.fill: parent; anchors.margins: 4; spacing: 2
                                OButton {
                                    objectName: "assistantPreview-" + chip.index
                                    implicitWidth: 112; Layout.fillWidth: true; Layout.fillHeight: true
                                    quiet: true; hint: "预览 " + chip.modelData.name
                                    contentItem: Column {
                                        leftPadding: 4; topPadding: 1; spacing: 1
                                        OText { width: parent.width - 4; text: chip.modelData.name; elide: Text.ElideMiddle }
                                        OText { width: parent.width - 4; text: chip.modelData.detail; font.pixelSize: 12; color: Theme.muted }
                                    }
                                    onClicked: preview.show(chip.index)
                                }
                                OButton {
                                    objectName: "assistantDetach-" + chip.index; implicitHeight: 28
                                    artwork: Theme.icon("close-line"); quiet: true; iconSize: 13
                                    hint: "移除附件"; reason: page.composerBusy
                                    onClicked: page.agent.detach(chip.index)
                                }
                            }
                        }
                    }
                    ScrollView {
                        Layout.fillWidth: true; Layout.preferredHeight: Math.max(52, Math.min(96, draft.contentHeight + 12))
                        TextArea {
                            id: draft; objectName: "assistantInput"
                            color: Theme.ink; background: null; font.pixelSize: 15; font.family: appFont
                            placeholderTextColor: Theme.muted
                            placeholderText: page.agent.canQueue ? "Ctrl+Enter 加入队列，当前回复完成后发送" : "输入问题，或拖入文件 · Ctrl+Enter 发送"
                            textFormat: TextEdit.PlainText; wrapMode: TextEdit.Wrap
                            selectByMouse: true; inputMethodHints: Qt.ImhNoPredictiveText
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
                        Layout.fillWidth: true; spacing: 8
                        OButton {
                            objectName: "assistantAttach"; text: "附件"; quiet: true
                            hint: "支持图片、文本、PDF 和 Office 文档，最多 6 个，单个不超过 8 MB"
                            reason: page.composerBusy || (attachments.count >= 6 ? "最多添加 6 个文件" : "")
                            onClicked: files.open()
                        }
                        OSwitch {
                            id: tools; objectName: "assistantTools"; Accessible.name: "允许模型请求工具"
                            enabled: !page.agent.busy; checked: page.agent.tools
                            onClicked: page.agent.enableTools(checked)
                        }
                        OText { text: "工具需确认"; font.pixelSize: 13; color: Theme.muted }
                        Item { Layout.fillWidth: true }
                        OText { visible: draft.length > 14000; text: draft.length + "/16000"; color: draft.length > 16000 ? Theme.danger : Theme.muted }
                        OButton {
                            id: submitButton; objectName: "assistantSubmit"; visible: !page.agent.busy || page.agent.canQueue
                            text: page.agent.canQueue ? "加入队列" : "发送"; primary: true; implicitWidth: 92
                            reason: page.composerBusy || (page.agent.canQueue ? "" : page.agent.reason) || (draft.length > 16000 ? "最多 16000 字"
                                : !draft.text.trim() && !attachments.count ? "请输入问题或选择文件" : "")
                            onClicked: page.submit()
                        }
                        OButton {
                            objectName: "assistantStop"; text: "停止"; textColor: Theme.danger
                            hint: queued.count ? "停止当前请求并取消所有排队消息" : "停止当前请求"
                            visible: page.agent.busy; onClicked: page.agent.stop()
                        }
                    }
                }
            }
        }

        DropArea {
            anchors.fill: parent; enabled: !page.composerBusy
            onEntered: drag => {
                drag.accepted = drag.hasUrls && Boolean(drag.supportedActions & Qt.CopyAction)
                if (drag.accepted) drag.accept(Qt.CopyAction)
            }
            onDropped: drop => {
                if (drop.hasUrls && (drop.supportedActions & Qt.CopyAction)) {
                    page.agent.attach(drop.urls); drop.accept(Qt.CopyAction)
                } else drop.accepted = false
            }
            Rectangle {
                anchors.fill: parent; visible: parent.containsDrag
                color: Theme.card; radius: 18; border.color: Theme.blue; border.width: 2
                OText { anchors.centerIn: parent; text: "松开以添加附件，确认发送后才会提交"; color: Theme.blue }
            }
        }
    }

    FileDialog {
        id: files; title: "选择本次会话的附件"; fileMode: FileDialog.OpenFiles
        onAccepted: page.agent.attach(selectedFiles)
    }
    AssistantModels { id: models }
    AssistantHistory { id: history }
    AssistantPairPanel { id: pairing }
    AssistantApproval { id: approval }
    OPanel {
        id: preview
        property var dataRow: ({})
        title: dataRow.name || "预览附件"
        width: Math.min(644, parent.width - 36); height: Math.min(536, parent.height - 36)
        function show(index) {
            dataRow = page.agent.preview(index)
            if (dataRow.name) open()
        }
        onClosed: dataRow = ({})
        Image {
            anchors.fill: parent; anchors.margins: 20; anchors.topMargin: 0
            source: preview.dataRow.image || ""; fillMode: Image.PreserveAspectFit
            cache: false; asynchronous: true
        }
        ScrollView {
            anchors.fill: parent; anchors.margins: 20; anchors.topMargin: 0
            visible: !!preview.dataRow.text
            TextArea {
                objectName: "assistantPreviewText"; text: preview.dataRow.text || ""
                textFormat: TextEdit.PlainText; readOnly: true; selectByMouse: true; wrapMode: TextEdit.Wrap
                font.family: appFont; color: Theme.ink
                background: Rectangle { radius: 10; color: Theme.panel }
            }
        }
    }
    OPanel {
        id: results
        title: "本次会话已保存的文件"
        width: Math.min(556, parent.width - 36); height: Math.min(400, parent.height - 36)
        ListView {
            id: fileList
            anchors.fill: parent; anchors.leftMargin: 22; anchors.rightMargin: 16; anchors.bottomMargin: 20
            model: page.agent.outputs; clip: true; spacing: 8
            ScrollBar.vertical: ScrollBar {}
            delegate: RowLayout {
                id: output
                required property var modelData
                required property int index
                width: fileList.width - 12
                OText { Layout.fillWidth: true; text: output.modelData.name; elide: Text.ElideMiddle }
                OButton { text: "目录"; quiet: true; onClicked: page.agent.outputAction(output.modelData.id, "locate") }
                OButton { text: "复制路径"; quiet: true; onClicked: page.agent.outputAction(output.modelData.id, "path") }
                OButton {
                    text: "发送到设备"; objectName: "assistantDeliver-" + output.index
                    reason: backend.uploadReady ? "" : "请先连接设备并授权文件传输"
                    onClicked: { page.agent.outputAction(output.modelData.id, "send"); results.close() }
                }
            }
        }
    }
}
