import QtQuick
import QtQuick.Controls
import QtQuick.Layouts
import "."

OPanel {
    id: panel
    required property int mode
    property bool tablet: false
    readonly property bool extending: mode === 1
    readonly property var share: backend.share
    readonly property bool editing: share.modern && !backend.expandActive
    readonly property string device: tablet ? "平板" : "手机"
    readonly property var sides: ["right", "left", "top", "bottom"]
    readonly property var limits: [1280, 1600, 1920, 2560]
    readonly property var rates: [15, 20, 30, 60]
    title: extending ? "电脑屏幕扩展" : "电脑屏幕镜像"
    width: Math.min(500, parent.width - 24)
    height: Math.min(group.implicitHeight + 88, parent.height - 24)

    function reload() {
        const settings = extending ? share.options.extend : share.options.mirror
        side.selected = sides.indexOf(settings.side)
        orientation.selected = Number(settings.portrait)
        resolution.selected = limits.indexOf(settings.limit)
        fps.selected = rates.indexOf(settings.fps)
        audio.checked = settings.audio
        primary.checked = settings.primary
        control.checked = settings.control
    }
    onAboutToShow: reload()
    Connections {
        target: backend
        function onDeviceSwitched() { panel.close() }
        function onScreenChanged() { if (panel.visible) panel.reload() }
    }
    Connections {
        target: panel.share
        function onChanged() { if (panel.visible && backend.expandActive) panel.reload() }
    }
    component Options: RowLayout {
        id: row
        required property string label
        required property string key
        required property var items
        property int selected: 0
        Layout.fillWidth: true
        spacing: 4
        OText { text: row.label; Layout.preferredWidth: 88; font.weight: Font.Medium }
        Repeater {
            model: row.items
            delegate: OButton {
                required property int index
                required property var modelData
                objectName: row.key + "-" + index
                Layout.fillWidth: true; Layout.preferredWidth: 70
                text: String(modelData); font.pixelSize: 13
                primary: index === row.selected
                enabled: panel.editing
                onClicked: row.selected = index
            }
        }
    }

    Flickable {
        anchors.fill: parent
        anchors.leftMargin: 24; anchors.rightMargin: 14; anchors.bottomMargin: 20
        clip: true; contentWidth: width; contentHeight: group.implicitHeight
        boundsBehavior: Flickable.StopAtBounds
        ScrollBar.vertical: ScrollBar {}
        ColumnLayout {
            id: group
            width: parent.width - 10
            spacing: 12
            OText {
                Layout.fillWidth: true; font.pixelSize: 13; color: Theme.muted; wrapMode: Text.Wrap; lineHeight: 1.3
                text: !panel.share.modern ? "旧服务可能同时共享声音和反控权限。使用新版连接服务可按需选择许可范围。"
                    : backend.expandActive ? panel.share.message + "。结束协同后可更改布局与画质。"
                    : panel.extending ? "使用 KDE 的虚拟显示器。可在协同页拖动设备调整位置，结束后恢复原布局。"
                    : "系统会请求共享屏幕。画面保持电脑原始比例，可选择" + panel.device + "的显示方向。"
            }
            Options {
                id: side; visible: panel.extending && panel.share.modern
                label: panel.device + "位置"; key: "shareSide"; items: ["右侧", "左侧", "上方", "下方"]
            }
            Options {
                id: orientation; visible: panel.share.modern
                label: "显示方向"; key: "shareRotation"; items: ["横屏", "竖屏"]
            }
            Options {
                id: resolution; visible: panel.share.modern
                label: "长边上限"; key: "shareSize"; items: panel.limits
            }
            Options {
                id: fps; visible: panel.share.modern
                label: "帧率上限"; key: "shareFps"; items: panel.rates
            }
            Rectangle { visible: panel.share.modern; Layout.fillWidth: true; height: 1; color: Theme.line }
            OText {
                visible: panel.share.modern; text: "仅本次协同"; color: Theme.muted; font.pixelSize: 12
            }
            RowLayout {
                visible: panel.extending && panel.share.modern
                Layout.fillWidth: true
                OText { Layout.fillWidth: true; text: "将" + panel.device + "设为电脑主屏" }
                OSwitch { id: primary; objectName: "sharePrimary"; enabled: panel.editing }
            }
            RowLayout {
                visible: panel.share.modern; Layout.fillWidth: true
                OText { Layout.fillWidth: true; text: "允许" + panel.device + "通过触摸和键鼠操作电脑" }
                OSwitch { id: control; objectName: "shareControl"; enabled: panel.editing }
            }
            RowLayout {
                visible: panel.share.modern; Layout.fillWidth: true
                OText {
                    Layout.fillWidth: true
                    text: backend.expandActive && panel.share.sound === "failed" ? "系统声音不可用，可重试"
                         : "共享电脑声音到" + panel.device + "，电脑仍播放"
                }
                OSwitch {
                    id: audio; objectName: "shareAudio"
                    enabled: panel.editing || !!panel.share.instance
                    onClicked: if (backend.expandActive) panel.share.setAudio(checked)
                }
            }
            RowLayout {
                Layout.fillWidth: true
                OButton { objectName: "displaySettings"; text: "系统显示设置"; quiet: true; onClicked: backend.openDisplaySettings() }
                Item { Layout.fillWidth: true }
                OButton { text: panel.editing ? "取消" : "关闭"; onClicked: panel.close() }
                OButton {
                    text: "保存"; objectName: "shareSave"; visible: panel.editing; primary: true
                    onClicked: {
                        if (panel.share.configure(panel.mode, {
                            side: panel.sides[side.selected], fps: panel.rates[fps.selected],
                            limit: panel.limits[resolution.selected], portrait: !!orientation.selected,
                            primary: panel.extending && primary.checked, control: control.checked, audio: audio.checked
                        })) panel.close()
                    }
                }
            }
        }
    }
}
