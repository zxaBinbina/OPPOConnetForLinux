import QtQuick
import QtQuick.Controls
import "."

Item {
    id: page
    readonly property var picker: backend.nearby
    readonly property bool active: visible && backend.running
    onActiveChanged: {
        if (active) picker.search()
        else picker.stop()
    }
    OText {
        x: 4
        width: parent.width - refresh.width - 16
        height: 36
        text: "将手机或平板与电脑连接同一网络，开启跨屏互联。"
        color: Theme.muted
    }
    OButton {
        id: refresh
        objectName: "nearbyRefresh"
        anchors.right: parent.right
        text: !backend.running ? "启动服务" : picker.busy ? "正在搜索" : "重新搜索"
        artwork: Theme.icon("refresh")
        iconSize: 16
        quiet: true
        reason: picker.busy || backend.connecting ? "请稍候" : ""
        onClicked: backend.running ? picker.search() : backend.restart()
    }
    ListView {
        id: list
        anchors.fill: parent
        anchors.topMargin: 50
        anchors.bottomMargin: 44
        clip: true
        spacing: 6
        boundsBehavior: Flickable.StopAtBounds
        ScrollBar.vertical: ScrollBar {}
        model: page.picker.devices
        delegate: Rectangle {
            id: row
            required property var modelData
            required property int index
            height: 78
            width: list.width - 10
            radius: 12
            color: Theme.faint
            PhoneVisual {
                anchors.verticalCenter: parent.verticalCenter
                x: 39 - width / 2
                tablet: row.modelData.tablet
                width: tablet ? 48 : 24
            }
            Column {
                x: 80
                width: parent.width - 222
                anchors.verticalCenter: parent.verticalCenter
                spacing: 5
                OText {
                    text: row.modelData.name
                    font.pixelSize: 16
                    width: parent.width
                    font.weight: Font.DemiBold
                }
                OText {
                    width: parent.width
                    font.pixelSize: 12
                    color: Theme.muted
                    text: (row.modelData.tablet ? "平板" : "手机")
                        + (row.modelData.paired ? "  ·  已配对" : "  ·  未配对")
                        + (row.modelData.lan ? "  ·  局域网" : "  ·  仅蓝牙可见，请连接同一网络")
                }
            }
            OButton {
                objectName: "nearbyConnect" + row.index
                anchors.right: parent.right
                anchors.rightMargin: 18
                anchors.verticalCenter: parent.verticalCenter
                primary: row.modelData.lan
                text: row.modelData.lan ? "连接" : "等待网络"
                implicitWidth: 94
                reason: !row.modelData.lan ? "请连接同一网络后重试"
                    : backend.connecting ? "正在连接设备" : page.picker.busy ? "正在刷新设备列表" : ""
                onClicked: page.picker.requestConnection(row.modelData.token)
            }
        }
    }
    Column {
        visible: !list.count
        anchors.centerIn: parent
        spacing: 16
        Image {
            width: 150; height: 120
            anchors.horizontalCenter: parent.horizontalCenter
            source: officialAssets + "devices.png"
            fillMode: Image.PreserveAspectFit
            mipmap: true
        }
        OText {
            objectName: "nearbyEmpty"
            text: backend.running ? page.picker.hint : "请先启动连接服务"
            color: Theme.muted
            anchors.horizontalCenter: parent.horizontalCenter
        }
    }
    OText {
        x: 4
        width: parent.width - 8
        height: 30
        anchors.bottom: parent.bottom
        color: backend.connecting ? Theme.blue : Theme.muted
        text: backend.connecting ? backend.connectionHint : "请核对设备名称，在手机或平板上确认本次连接。未找到设备时，可尝试扫码或 USB 连接。"
        font.pixelSize: 12
    }
}
