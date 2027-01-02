import QtQuick
import QtQuick.Controls
import QtQuick.Layouts
import "."

Popup {
    id: panel
    objectName: "searchPanel"
    parent: Overlay.overlay
    x: 0; y: 48
    width: 310; height: 370
    padding: 12
    topPadding: 16
    focus: true
    closePolicy: Popup.CloseOnEscape | Popup.CloseOnPressOutside
    signal preview(string term)
    signal submitted(string term)
    signal scoped(string scope, string term)
    signal confirmHistory(int mode)
    readonly property var recent: backend.searchHistory.recent

    Connections {
        target: backend.searchHistory
        function onAccountChanged() {
            input.clear()
            panel.close()
        }
    }

    function show(term) {
        input.text = term
        open()
        input.forceActiveFocus()
        input.selectAll()
    }
    function search(term) {
        input.text = term
        preview(term)
        if (term.trim()) {
            if (backend.managementReady) submitted(term)
            else scoped("local", term)
        }
        close()
    }
    background: Rectangle { color: Theme.card; radius: 10; border.color: Theme.line }
    ColumnLayout {
        anchors.fill: parent
        spacing: 8
        TextField {
            id: input
            objectName: "sideQuery"
            Layout.fillWidth: true
            Layout.preferredHeight: 32
            leftPadding: 32; rightPadding: 32
            maximumLength: 200
            selectByMouse: true
            placeholderText: "搜索"
            onTextEdited: panel.preview(text)
            onAccepted: panel.search(text)
            background: Rectangle { radius: 8; color: Theme.card; border.color: "#99ccff" }
            LineIcon {
                x: 10; width: 16; height: 16
                anchors.verticalCenter: parent.verticalCenter
                source: officialAssets + "search.svg"
            }
            OButton {
                visible: input.text.length > 0
                hint: "清空"; artwork: Theme.icon("close-line")
                iconSize: 12; implicitHeight: 26; quiet: true
                anchors.right: parent.right; anchors.verticalCenter: parent.verticalCenter
                onClicked: { input.clear(); panel.preview(""); input.forceActiveFocus() }
            }
        }
        RowLayout {
            Layout.fillWidth: true
            Rectangle { Layout.fillWidth: true; Layout.preferredHeight: 1; color: Theme.line }
            OText { text: backend.managementReady ? "输入筛选本页，回车搜索整台手机" : "回车搜索电脑文件"; font.pixelSize: 11; color: Theme.muted }
            Rectangle { Layout.fillWidth: true; Layout.preferredHeight: 1; color: Theme.line }
        }
        RowLayout {
            Layout.fillWidth: true
            Repeater {
                model: [{label:"电脑本地", scope:"local"}, {label:"手机 AI", scope:"ai"}, {label:"云便签", scope:"notes"}]
                OButton {
                    required property var modelData
                    Layout.fillWidth: true
                    objectName: "side-" + modelData.scope
                    implicitHeight: 30
                    font.pixelSize: 13
                    text: modelData.label
                    reason: modelData.scope === "ai" && !backend.managementReady ? "连接手机并开启跨端文件管理后使用" : ""
                    onClicked: { panel.scoped(modelData.scope, input.text); panel.close() }
                }
            }
        }
        RowLayout {
            Layout.fillWidth: true
            OText { text: "最近搜索"; font.pixelSize: 12; leftPadding: 4; Layout.fillWidth: true }
            ComboBox {
                objectName: "historyMode"
                implicitWidth: 115; implicitHeight: 29
                font.pixelSize: 12
                model: ["仅本次运行", "保存在本机", "不记录"]
                currentIndex: backend.searchHistory.mode
                onActivated: index => {
                    currentIndex = Qt.binding(() => backend.searchHistory.mode)
                    if (backend.searchHistory.mode === index) return
                    if (panel.recent.length) panel.confirmHistory(index)
                    else backend.searchHistory.setMode(index)
                }
            }
            OButton {
                visible: panel.recent.length > 0
                objectName: "clearRecent"
                text: "清除全部"; implicitHeight: 26; quiet: true; font.pixelSize: 12; textColor: Theme.muted
                onClicked: panel.confirmHistory(-1)
            }
        }
        ListView {
            id: history
            Layout.fillWidth: true; Layout.fillHeight: true
            clip: true
            model: panel.recent
            ScrollBar.vertical: ScrollBar {}
            delegate: OButton {
                id: row
                required property string modelData
                required property int index
                objectName: "recent-" + index
                width: history.width; height: 40
                quiet: true; text: modelData
                contentItem: RowLayout {
                    spacing: 8
                    LineIcon { Layout.leftMargin: 6; Layout.preferredWidth: 16; Layout.preferredHeight: 16; source: Qt.resolvedUrl(officialAssets + Theme.icon("history")) }
                    OText { text: row.text; Layout.fillWidth: true }
                    OButton {
                        hint: "删除此条记录"; artwork: Theme.icon("close-line")
                        iconSize: 12; implicitHeight: 26; quiet: true
                        objectName: "forget-" + row.index
                        onClicked: backend.searchHistory.forget(row.text)
                    }
                }
                onClicked: panel.search(modelData)
            }
            Column {
                visible: !history.count
                anchors.centerIn: parent; spacing: 8
                Image { source: officialAssets + "search_nodata.png"; width: 60; height: 60; fillMode: Image.PreserveAspectFit }
                OText {
                    anchors.horizontalCenter: parent.horizontalCenter
                    text: backend.searchHistory.mode === 2 ? "已关闭搜索记录" : "无记录"
                    font.pixelSize: 13; color: Theme.muted
                }
            }
        }
    }
}
