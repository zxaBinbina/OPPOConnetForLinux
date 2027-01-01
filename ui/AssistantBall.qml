import QtQuick
import QtQuick.Controls
import "."

Window {
    id: ball
    objectName: "assistantBall"
    required property var preferences
    signal openAssistant()
    transientParent: null
    visible: preferences.assistantBall
    title: "小布助手"
    flags: Qt.Tool | Qt.FramelessWindowHint | Qt.WindowStaysOnTopHint
    width: 60; height: 60; color: "transparent"
    onClosing: event => { event.accepted = false; preferences.assistantBall = false }

    Rectangle {
        anchors.centerIn: parent
        width: 54; height: width; radius: width / 2
        color: mouse.containsMouse ? Theme.panel : Theme.card
        border.width: 1; border.color: Theme.line
        opacity: mouse.containsMouse ? 1 : 0.88
        Image {
            width: 36; height: 36; mipmap: true; anchors.centerIn: parent
            source: officialAssets + "sidebar_little_cloth.png"
        }
        MouseArea {
            id: mouse
            objectName: "assistantBallButton"
            anchors.fill: parent
            acceptedButtons: Qt.LeftButton | Qt.RightButton; hoverEnabled: true
            cursorShape: Qt.PointingHandCursor
            property point start
            property bool moved
            onPressed: event => { moved = false; start = Qt.point(event.x, event.y) }
            onPositionChanged: event => {
                if (pressedButtons & Qt.LeftButton && !moved && Math.hypot(start.x - event.x, start.y - event.y) > 6) {
                    moved = true
                    ball.startSystemMove()
                }
            }
            onClicked: event => {
                if (event.button === Qt.RightButton) menu.popup()
                else if (!moved) ball.openAssistant()
            }
            Accessible.name: "打开小布助手"
            Accessible.role: Accessible.Button
            Accessible.onPressAction: ball.openAssistant()
        }
    }
    Menu {
        id: menu
        popupType: Popup.Window
        MenuItem { text: "打开小布助手"; onTriggered: ball.openAssistant() }
        MenuItem { text: "关闭悬浮球"; onTriggered: ball.preferences.assistantBall = false }
    }
}
