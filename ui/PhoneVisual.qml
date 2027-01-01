import QtQuick

Item {
    id: device
    property bool online: true
    property bool showClock: false
    property bool tablet: false
    implicitWidth: 114
    implicitHeight: width * (tablet ? 0.704 : 253 / 114)
    Image {
        anchors.centerIn: parent
        anchors.verticalCenterOffset: 6
        source: officialAssets + "screen_shadow.png"
        width: device.width * 1.32
        height: device.height * 1.1
        opacity: 0.65
    }
    Rectangle {
        anchors.fill: parent
        anchors.margins: device.width * 0.017
        radius: width * (device.tablet ? 0.065 : 0.19)
        border.color: "#222326"
        border.width: device.tablet ? Math.max(3, width * 0.027) : 0
        gradient: Gradient {
            GradientStop { position: 0; color: device.online ? "#4d9be3" : "#b7b7b7" }
            GradientStop { position: 1; color: device.online ? "#49c8d4" : "#e5e5e5" }
        }
    }
    Image {
        visible: !device.tablet
        source: officialAssets + "phone_frame.svg"
        anchors.fill: parent
        sourceSize: Qt.size(width * 2, height * 2)
    }
    Column {
        visible: device.showClock
        anchors.horizontalCenter: parent.horizontalCenter
        y: parent.height * 0.13
        property date now: new Date()
        Timer { interval: 10000; repeat: true; running: parent.visible; onTriggered: parent.now = new Date() }
        OText { text: Qt.locale("zh_CN").toString(parent.now, "M月d日 ddd"); font.pixelSize: 12; color: "white"; anchors.horizontalCenter: parent.horizontalCenter }
        OText { text: Qt.formatTime(parent.now, "hh:mm"); font.pixelSize: device.width * (device.tablet ? 0.14 : 0.25); font.weight: Font.Medium; color: "white" }
    }
}
