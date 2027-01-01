import QtQuick
import QtQuick.Controls
import QtQuick.Layouts
import "."

OPanel {
    id: panel
    title: "键鼠穿越偏好"
    width: Math.min(496, parent.width - 24)
    height: group.implicitHeight + 88
    property int side: 0
    property var link: backend.keyMouse
    onAboutToShow: {
        side = link.side
        autoEdge.checked = link.edge
        sensitivity.value = link.speed
    }
    ColumnLayout {
        id: group
        anchors.fill: parent
        anchors.leftMargin: 24; anchors.rightMargin: 24; anchors.bottomMargin: 22
        spacing: 16
        RowLayout {
            Layout.fillWidth: true
            OText { text: "鼠标穿越屏幕边缘"; font.weight: Font.Medium; Layout.fillWidth: true }
            OSwitch { id: autoEdge; objectName: "keyMouseEdge" }
        }
        OText {
            Layout.fillWidth: true; wrapMode: Text.Wrap; lineHeight: 1.25; color: Theme.muted; font.pixelSize: 13
            text: autoEdge.checked
                ? "每次开始共享后，需允许系统捕获键鼠。穿越时按键和鼠标会发送到手机。按 F12 或从手机原边缘返回。"
                : "仅在点击控制区后向手机发送按键与鼠标事件。移出控制区或按 F12 返回电脑。"
        }
        OText { text: "手机相对电脑的位置"; font.weight: Font.Medium }
        RowLayout {
            Layout.fillWidth: true
            spacing: 4
            Repeater {
                model: ["右侧", "左侧", "上方", "下方", "左右两侧"]
                delegate: OButton {
                    required property int index
                    required property string modelData
                    text: modelData; objectName: "keyMouseSide-" + index
                    font.pixelSize: 13; primary: panel.side === index
                    Layout.fillWidth: true; onClicked: panel.side = index
                }
            }
        }
        RowLayout {
            Layout.fillWidth: true
            OText { text: "移动速度"; font.weight: Font.Medium }
            Slider {
                id: sensitivity; objectName: "keyMouseSpeed"; Layout.fillWidth: true
                from: 25; to: 300; stepSize: 5; snapMode: Slider.SnapAlways
            }
            OText { text: Math.round(sensitivity.value) + "%"; Layout.preferredWidth: 48; horizontalAlignment: Text.AlignRight }
        }
        RowLayout {
            Layout.fillWidth: true
            OButton {
                text: "恢复默认"; quiet: true
                onClicked: { autoEdge.checked = false; panel.side = 0; sensitivity.value = 100 }
            }
            Item { Layout.fillWidth: true }
            OButton { text: "取消"; onClicked: panel.close() }
            OButton {
                text: "保存"; objectName: "keyMouseSave"; primary: true
                onClicked: if (panel.link.configure(panel.side, autoEdge.checked, Math.round(sensitivity.value))) panel.close()
            }
        }
    }
}
