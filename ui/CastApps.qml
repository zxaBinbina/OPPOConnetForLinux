import QtQuick
import QtQuick.Controls
import QtQuick.Layouts
import "."

OPanel {
    id: panel
    title: "投屏手机应用"
    width: 648
    height: 512
    readonly property var service: backend.cast
    property string suggestedApp: ""
    onAboutToShow: {
        filter.text = suggestedApp
        service.refresh()
    }
    onOpened: filter.forceActiveFocus()
    Connections {
        target: backend
        function onDeviceSwitched() { panel.close() }
        function onConnectionChanged() { if (!backend.connected) panel.close() }
    }
    ColumnLayout {
        anchors.fill: parent
        anchors.leftMargin: 24; anchors.rightMargin: 24; anchors.bottomMargin: 20
        spacing: 10
        RowLayout {
            Layout.fillWidth: true
            TextField {
                id: filter
                objectName: "castSearch"
                selectByMouse: true
                Layout.fillWidth: true
                Layout.preferredHeight: 36
                leftPadding: 12
                readOnly: !!panel.suggestedApp
                placeholderText: "搜索应用名称或包名"
                background: Rectangle { radius: 10; color: Theme.panel; border.color: filter.activeFocus ? Theme.blue : Theme.line }
            }
            BusyIndicator { running: panel.service.busy; visible: running; implicitHeight: 24; implicitWidth: 24 }
            OButton {
                objectName: "castRefresh"; artwork: Theme.icon("refresh"); hint: "刷新应用列表"; quiet: true
                enabled: !panel.service.busy; onClicked: panel.service.refresh()
            }
        }
        OText {
            Layout.fillWidth: true
            text: panel.suggestedApp && !panel.service.busy && !list.count
                ? panel.service.hint || "当前手机未提供此应用的投屏入口"
                : panel.service.hint || "由手机提供应用列表，最近使用的应用排在前面"
            color: Theme.muted; font.pixelSize: 13
        }
        ListView {
            id: list
            Layout.fillWidth: true; Layout.fillHeight: true
            clip: true
            ScrollBar.vertical: ScrollBar {}
            readonly property string query: filter.text.trim().toLowerCase()
            model: panel.service.apps.filter(app => panel.suggestedApp
                ? app.package === panel.suggestedApp : (app.name + " " + app.package).toLowerCase().includes(query))
            delegate: Rectangle {
                id: row
                required property var modelData
                required property int index
                readonly property var current: panel.service.windows.find(w => w.app === modelData.package)
                color: index % 2 ? Theme.panel : "transparent"
                radius: 10; width: list.width - 10; height: 66
                RowLayout {
                    anchors.fill: parent; anchors.leftMargin: 12; anchors.rightMargin: 12
                    spacing: 12
                    Image {
                        Layout.preferredWidth: 40; Layout.preferredHeight: 40
                        source: row.modelData.icon || officialAssets + "sidebar_screen_mirroring.png"
                        mipmap: true; fillMode: Image.PreserveAspectFit
                    }
                    ColumnLayout {
                        Layout.fillWidth: true; spacing: 3
                        OText { Layout.fillWidth: true; text: row.modelData.name; font.weight: Font.Medium }
                        OText { Layout.fillWidth: true; text: row.modelData.package; font.pixelSize: 12; color: Theme.muted }
                    }
                    OText { visible: row.modelData.recent && !row.current; text: "最近使用"; font.pixelSize: 12; color: Theme.muted }
                    OButton {
                        objectName: "castApp-" + row.index
                        text: row.current ? "显示" : "投屏"
                        enabled: !panel.service.pending
                        primary: !row.current
                        onClicked: {
                            if (row.current) panel.service.show(row.current.instance)
                            else panel.service.start(row.modelData.package, false)
                            panel.close()
                        }
                    }
                    OButton {
                        visible: !!row.current; text: "结束"; quiet: true
                        onClicked: if (row.current) panel.service.stop(row.current.instance)
                    }
                }
            }
            OText {
                anchors.centerIn: parent
                visible: !list.count && !panel.service.busy
                text: list.query ? "未找到匹配应用" : "暂无可投屏的应用"
                color: Theme.muted
            }
        }
        OText {
            Layout.fillWidth: true
            text: "应用在独立窗口中投屏。能否打开多个窗口取决于手机系统和应用权限。"
            font.pixelSize: 12; color: Theme.muted
        }
    }
}
