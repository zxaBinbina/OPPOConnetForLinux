import QtQuick
import QtQuick.Controls
import QtQuick.Layouts
import "."

OPanel {
    id: panel
    objectName: "feedbackPanel"
    title: "反馈 Linux 客户端问题"
    width: 570
    height: 464
    onAboutToShow: {
        attachCounts.checked = false
        error.text = ""
    }
    onOpened: subject.forceActiveFocus()

    ColumnLayout {
        anchors.fill: parent
        anchors.leftMargin: 26; anchors.rightMargin: 26; anchors.bottomMargin: 20
        spacing: 10
        OText {
            text: "Linux 客户端 " + productVersion + "　·　请勿填写账号、配对码或个人信息"
            color: Theme.muted; font.pixelSize: 13
            Layout.fillWidth: true
        }
        TextField {
            id: subject
            objectName: "feedbackTitle"
            Layout.fillWidth: true
            Layout.preferredHeight: 38
            leftPadding: 12; rightPadding: 12
            maximumLength: 100
            placeholderText: "用一句话概括问题或建议"
            background: Rectangle { radius: 10; color: Theme.panel; border.color: subject.activeFocus ? Theme.blue : Theme.line }
        }
        Rectangle {
            Layout.fillWidth: true; Layout.fillHeight: true
            radius: 10; color: Theme.panel; border.color: body.activeFocus ? Theme.blue : Theme.line
            ScrollView {
                anchors.fill: parent
                anchors.margins: 4
                anchors.bottomMargin: 28
                TextArea {
                    id: body
                    objectName: "feedbackBody"
                    placeholderText: "请说明操作步骤、预期结果和实际情况。"
                    textFormat: TextEdit.PlainText
                    wrapMode: TextEdit.Wrap
                    selectByMouse: true
                    padding: 8
                    background: null
                }
            }
            OText {
                anchors.bottom: parent.bottom; anchors.right: parent.right; anchors.margins: 10
                text: body.length + " / 600"
                color: body.length > 600 ? Theme.danger : Theme.muted
                font.pixelSize: 12
            }
        }
        RowLayout {
            visible: backend.support.countLocally
            OSwitch { id: attachCounts; objectName: "attachCounts"; Accessible.name: "附上本地统计" }
            OText {
                Layout.fillWidth: true; wrapMode: Text.Wrap
                text: "附上本地统计　" + backend.support.summary
                font.pixelSize: 12; color: Theme.muted
            }
        }
        OText {
            id: error
            visible: text.length > 0; color: Theme.danger; font.pixelSize: 13
        }
        OText {
            Layout.fillWidth: true; wrapMode: Text.Wrap
            text: "点击后会将草稿带到 GitHub。请在浏览器中核对并决定是否公开提交。"
            font.pixelSize: 13; color: Theme.muted
        }
        RowLayout {
            Layout.fillWidth: true
            OButton { text: "查看已有反馈"; quiet: true; onClicked: backend.support.open("issues") }
            Item { Layout.fillWidth: true }
            OButton { text: "清空"; quiet: true; onClicked: { subject.clear(); body.clear(); attachCounts.checked = false } }
            OButton {
                text: "在 GitHub 预填"
                primary: true
                objectName: "feedbackOpen"
                reason: !subject.text.trim() || !body.text.trim() ? "请填写标题和内容" : body.length > 600 ? "内容最多 600 字" : ""
                onClicked: {
                    if (backend.support.feedback(subject.text, body.text, attachCounts.checked)) panel.close()
                    else error.text = "无法打开反馈草稿，请检查浏览器设置"
                }
            }
        }
    }
}
