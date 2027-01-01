import QtQuick
import QtQuick.Controls
import QtQuick.Layouts
import "."

OPanel {
    id: pane
    property string kind: ""
    property url source
    property string content
    width: Math.min(850, parent.width - 72)
    height: Math.min(650, parent.height - 64)
    onClosed: { source = ""; kind = ""; content = "" }
    function display(type, name, url, text) {
        title = name
        kind = type
        source = url
        content = text
        picture.rotation = 0
        zoom.value = 1
        photo.contentX = photo.contentY = 0
        open()
    }
    ColumnLayout {
        anchors.fill: parent; anchors.margins: 18
        Item {
            Layout.fillHeight: true; Layout.fillWidth: true
            clip: true
            Flickable {
                id: photo
                objectName: "previewViewport"
                anchors.fill: parent; visible: pane.kind === "image"
                contentWidth: width * zoom.value
                contentHeight: height * zoom.value
                boundsBehavior: Flickable.StopAtBounds
                Image {
                    id: picture
                    objectName: "previewImage"
                    readonly property bool sideways: rotation % 180 !== 0
                    source: photo.visible ? pane.source : ""
                    width: sideways ? photo.contentHeight : photo.contentWidth
                    height: sideways ? photo.contentWidth : photo.contentHeight
                    x: (photo.contentWidth - width) / 2
                    y: (photo.contentHeight - height) / 2
                    asynchronous: true; autoTransform: true; fillMode: Image.PreserveAspectFit
                    sourceSize: Qt.size(4096, 4096)
                }
            }
            ScrollView {
                anchors.fill: parent; visible: pane.kind === "text"
                TextArea {
                    objectName: "previewText"; text: pane.content
                    textFormat: TextEdit.PlainText; readOnly: true; selectByMouse: true
                    wrapMode: TextEdit.WrapAnywhere; font.family: "monospace"
                }
            }
            Loader {
                id: movie
                anchors.fill: parent
                active: pane.visible && (pane.kind === "video" || pane.kind === "audio")
                source: "MediaPlayerPane.qml"
                Binding {
                    when: movie.status === Loader.Ready
                    target: movie.item
                    property: "mediaUrl"
                    value: pane.source
                }
            }
            OText {
                anchors.centerIn: parent; color: Theme.muted
                visible: (pane.kind === "image" && picture.status === Image.Error) ||
                         (movie.active && movie.status === Loader.Error)
                text: "无法预览，请在接收目录中打开文件"
            }
        }
        RowLayout {
            visible: pane.kind === "image"
            OButton {
                objectName: "rotatePreview"
                text: "旋转"
                onClicked: picture.rotation = (picture.rotation + 90) % 360
            }
            Slider { id: zoom; objectName: "zoomPreview"; from: 1; to: 4; value: 1; Layout.preferredWidth: 156 }
            OText { text: Math.round(zoom.value * 100) + "%" }
            Item { Layout.fillWidth: true }
            OButton { text: "打开接收目录"; onClicked: backend.openDownloads() }
        }
    }
}
