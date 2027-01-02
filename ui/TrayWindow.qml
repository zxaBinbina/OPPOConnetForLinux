import QtQuick
import QtQuick.Controls
import QtQuick.Layouts
import "."

Window {
    id: mini
    objectName: "miniWindow"
    visible: false
    transientParent: null
    flags: Qt.Tool | Qt.FramelessWindowHint | Qt.WindowStaysOnTopHint
    title: productName
    width: 368
    height: body.implicitHeight + 26
    color: "transparent"
    signal openMain(string route)
    signal verifyRecent(string name, int revision, int index)
    readonly property bool canDownload: backend.fileReady || (backend.managementReady && backend.verifiedDownloadReady)
    property string message: ""
    property bool refreshPending: false
    property rect trayAnchor
    property rect workArea

    function positionWindow() {
        x = Math.max(workArea.x, Math.min(workArea.x + workArea.width - width, trayAnchor.x + trayAnchor.width / 2 - width / 2))
        const top = trayAnchor.y > workArea.y + workArea.height / 2 ? trayAnchor.y - height - 4 : trayAnchor.y + trayAnchor.height + 4
        y = Math.max(workArea.y, Math.min(workArea.y + workArea.height - height, top))
    }
    onHeightChanged: if (visible) positionWindow()
    function toggle(anchor, area) {
        if (visible) { hide(); return }
        trayAnchor = anchor
        workArea = area
        positionWindow()
        message = ""
        show()
        requestActivate()
        refreshPending = !canDownload
        if (canDownload) backend.refreshRecent()
    }
    onActiveChanged: if (!active && visible) hide()
    Shortcut { sequence: "Escape"; enabled: mini.visible; onActivated: mini.hide() }
    Connections {
        target: backend
        function onTrayRequested(anchor, area) { mini.toggle(anchor, area) }
        function onToast(text) {
            if (mini.visible) { mini.message = text; clearMessage.restart() }
        }
        function onDeviceSwitched() {
            if (mini.visible && mini.canDownload) backend.refreshRecent()
        }
    }
    onCanDownloadChanged: {
        if (!canDownload) refreshPending = true
        if (visible && canDownload && refreshPending) {
            refreshPending = false
            backend.refreshRecent()
        }
    }
    Timer { id: clearMessage; interval: 3000; onTriggered: mini.message = "" }

    Rectangle { anchors.fill: parent; color: Theme.panel; radius: 10; border.color: Theme.line }
    ColumnLayout {
        id: body
        x: 16; y: 10; width: parent.width - 32
        spacing: 10
        RowLayout {
            Layout.fillWidth: true
            spacing: 8
            Image { source: officialAssets + "logo.png"; Layout.preferredWidth: 20; Layout.preferredHeight: 20; mipmap: true }
            OText { text: productName; font.weight: Font.Medium; Layout.fillWidth: true }
            OButton {
                visible: backend.connected
                objectName: "miniNotifications"; artwork: "notify.svg"; implicitHeight: 32; quiet: true
                hint: "手机通知"; onClicked: mini.openMain("notifications")
            }
            OButton {
                objectName: "miniHome"; artwork: "home.svg"; implicitHeight: 32; quiet: true
                hint: "主窗口"; onClicked: mini.openMain("")
            }
        }
        Rectangle {
            visible: !backend.connected
            color: Theme.card; radius: 8
            Layout.fillWidth: true; Layout.preferredHeight: 230
            Column {
                anchors.centerIn: parent
                spacing: 10
                Image {
                    anchors.horizontalCenter: parent.horizontalCenter; width: 160; height: 120
                    source: officialAssets + "mini_unconnected_devices.png"; fillMode: Image.PreserveAspectFit
                }
                OText { text: "连接设备后，可快速开启功能或管理文件"; font.weight: Font.DemiBold }
                OButton {
                    objectName: "miniConnect"
                    anchors.horizontalCenter: parent.horizontalCenter
                    text: "连接设备"; primary: true; implicitHeight: 32
                    onClicked: mini.openMain("connect")
                }
            }
        }
        ColumnLayout {
            visible: backend.connected
            Layout.fillWidth: true
            spacing: 10
            RowLayout {
                Layout.fillWidth: true
                OText { text: backend.deviceName; Layout.fillWidth: true; font.pixelSize: 18; font.weight: Font.DemiBold }
                OText {
                    readonly property var device: backend.devices[0] || ({})
                    text: device.level === undefined ? "" : (device.charging ? "充电中 " : "") + device.level + "%"
                    color: device.level <= 20 && !device.charging ? Theme.danger : Theme.muted
                }
            }
            Rectangle {
                Layout.fillWidth: true; Layout.preferredHeight: 86
                color: Theme.card; radius: 10
                Row {
                    anchors.centerIn: parent
                    spacing: 10
                    Repeater {
                        model: [
                            { icon: "cast_screen_min", title: backend.castActive ? "结束投屏" : "手机投屏", active: backend.castActive },
                            { icon: "screen_joint", title: backend.expandActive ? "结束协同" : "电脑屏幕扩展", active: backend.expandActive },
                            { icon: "union", title: backend.keyMouse.running ? "结束键鼠共享" : "键鼠共享", active: backend.keyMouse.running }
                        ]
                        delegate: OButton {
                            id: button
                            required property int index
                            required property var modelData
                            objectName: "miniMode-" + index
                            text: modelData.title
                            width: 94; height: 74; quiet: true
                            reason: index === 2 ? (!backend.keyMouse.available ? "请连接支持键鼠共享的设备" :
                                backend.castActive || backend.expandActive || backend.cast.pending ? "请先结束投屏或屏幕协同" : "")
                                : backend.keyMouse.running ? "请先结束键鼠共享" : ""
                            contentItem: Column {
                                spacing: 5; topPadding: 3; opacity: button.enabled ? 1 : 0.4
                                Rectangle {
                                    width: 44; height: 44; radius: 22
                                    anchors.horizontalCenter: parent.horizontalCenter
                                    color: button.modelData.active ? Theme.blue : Theme.faint
                                    LineIcon {
                                        anchors.centerIn: parent; width: 22; height: 22
                                        color: button.modelData.active ? "white" : Theme.ink
                                        source: officialAssets + button.modelData.icon + ".svg"
                                    }
                                }
                                OText { anchors.horizontalCenter: parent.horizontalCenter; font.pixelSize: 12; text: button.text }
                            }
                            onClicked: {
                                if (index === 0) backend.castActive ? backend.stopMirror() : backend.startMirror()
                                if (index === 1) backend.expandActive ? backend.stopExpand() : backend.startExpand(1)
                                if (index === 2) {
                                    if (backend.keyMouse.running) backend.keyMouse.stop()
                                    else {
                                        backend.startExpand(0)
                                        backend.navigate("extend")
                                        backend.showWindow()
                                    }
                                }
                            }
                        }
                    }
                }
            }
            OButton {
                objectName: "miniScreenRequest"; visible: !!backend.screenRequest.token
                Layout.fillWidth: true; implicitHeight: 32; textColor: Theme.blue
                text: "查看" + backend.screenRequest.title + "请求 · " + backend.screenRequest.seconds + " 秒"
                onClicked: mini.openMain("screenRequest")
            }
            OButton {
                objectName: "miniHandoff"; visible: backend.handoff.items.length > 0
                Layout.fillWidth: true; implicitHeight: 32; textColor: Theme.blue
                text: "应用与网络接力  ·  " + backend.handoff.items.length + " 条待处理"
                onClicked: mini.openMain("handoff")
            }
            RowLayout {
                Layout.fillWidth: true
                OText { text: "最近文件"; Layout.fillWidth: true; font.weight: Font.Medium }
                OButton {
                    objectName: "miniNewFiles"; visible: !!backend.incomingFiles.items.length
                    text: backend.incomingFiles.items.length + " 条新增提醒"; textColor: Theme.blue
                    quiet: true; font.pixelSize: 12; implicitHeight: 28; onClicked: mini.openMain("newFiles")
                }
                OButton {
                    objectName: "miniFiles"; text: "文件管理"; textColor: Theme.blue; font.pixelSize: 12
                    quiet: true; implicitHeight: 28; onClicked: mini.openMain("files")
                }
            }
            OText {
                objectName: "miniRecentHint"
                visible: !mini.canDownload || !backend.recentFiles.length
                Layout.fillWidth: true; Layout.preferredHeight: 44
                horizontalAlignment: Text.AlignHCenter; color: Theme.muted; font.pixelSize: 12
                text: mini.canDownload ? backend.recentHint
                      : backend.managementReady ? "文件传输尚未就绪，可打开文件管理"
                      : "请在手机上允许文件访问"
            }
            Repeater {
                model: mini.canDownload ? backend.recentFiles : []
                delegate: OButton {
                    id: file
                    required property int index
                    required property var modelData
                    objectName: "miniFile-" + index
                    Layout.fillWidth: true; implicitHeight: 40; quiet: true
                    hint: (backend.fileReady ? "下载 " : "验证并下载 ") + modelData.name
                    contentItem: RowLayout {
                        Image {
                            Layout.preferredWidth: 32; Layout.preferredHeight: 32
                            source: Qt.resolvedUrl(officialAssets + Theme.fileIcon(file.modelData)); fillMode: Image.PreserveAspectFit
                        }
                        OText { Layout.fillWidth: true; text: file.modelData.name; font.pixelSize: 13 }
                        OText { text: backend.fileReady ? "下载" : "验证并下载"; color: Theme.blue; font.pixelSize: 12; rightPadding: 8 }
                    }
                    onClicked: {
                        if (backend.fileReady) backend.downloadRecent(index)
                        else mini.verifyRecent(modelData.name, backend.recentRevision, index)
                    }
                }
            }
        }
        OButton {
            visible: backend.remoteActive
            text: "正在远程控制本电脑"; Layout.fillWidth: true; onClicked: mini.openMain("remote")
        }
        OText {
            visible: backend.uploadReady || mini.message.length > 0
            text: mini.message || "将电脑本地文件拖动到此处，可快速发送至手机/平板"
            color: Theme.muted; font.pixelSize: 12
            horizontalAlignment: Text.AlignHCenter; Layout.fillWidth: true
        }
    }
    FileDropArea {
        Rectangle {
            anchors.fill: parent; anchors.margins: 8
            radius: 12; color: Theme.card; border.color: Theme.blue; border.width: 2
            visible: parent.containsDrag
            OText { anchors.centerIn: parent; text: "松开以发送到 " + backend.deviceName; color: Theme.blue }
        }
    }
}
