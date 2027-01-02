import QtQuick
import QtQuick.Controls
import QtQuick.Layouts
import "."

OPanel {
    id: pane
    property string kind: ""
    property url source
    property string content
    readonly property bool streaming: pane.kind === "stream"
    readonly property var video: backend.phoneVideo
    width: Math.min(850, parent.width - 72)
    height: Math.min(650, parent.height - 64)
    onAboutToHide: {
        verification.close()
        if (streaming) video.stop()
    }
    DownloadVerification {
        id: verification
        onExternalConfirmed: (revision, index) => {
            if (pane.video.downloadVerified(revision)) pane.close()
        }
    }
    onClosed: { source = ""; kind = ""; content = "" }
    Connections {
        target: pane.video
        function onDismissed() { if (pane.streaming) pane.close() }
    }
    function display(type, name, url, text) {
        if (streaming && type !== "stream") video.stop()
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
                active: pane.visible && (pane.kind === "video" || pane.kind === "audio"
                        || (pane.streaming && pane.video.url.length > 0))
                source: "MediaPlayerPane.qml"
                Binding {
                    when: movie.status === Loader.Ready
                    target: movie.item
                    property: "mediaUrl"
                    value: pane.streaming ? pane.video.url : pane.source
                }
            }
            OText {
                anchors.centerIn: parent; color: Theme.muted
                visible: (pane.kind === "image" && picture.status === Image.Error) ||
                         (movie.active && movie.status === Loader.Error)
                text: "无法预览，请在接收目录中打开文件"
            }
            Column {
                visible: pane.streaming && !pane.video.url
                anchors.centerIn: parent; width: parent.width - 24; spacing: 16
                BusyIndicator { anchors.horizontalCenter: parent.horizontalCenter; running: parent.visible && !pane.video.error }
                OText {
                    objectName: "phoneVideoHint"
                    width: parent.width; wrapMode: Text.Wrap; horizontalAlignment: Text.AlignHCenter
                    text: pane.video.error || "正在从手机读取视频…"
                    color: Theme.muted
                }
                OButton {
                    objectName: "retryPhoneVideo"
                    anchors.horizontalCenter: parent.horizontalCenter
                    visible: !!pane.video.error; text: "重试播放"; onClicked: pane.video.retry()
                }
            }
        }
        RowLayout {
            visible: pane.streaming; Layout.fillWidth: true
            OText {
                Layout.fillWidth: true; color: Theme.muted; font.pixelSize: 12; wrapMode: Text.Wrap
                text: "正在预览手机上的视频，关闭后不会在电脑上保留副本。"
            }
            OButton {
                objectName: "downloadPhoneVideo"
                text: backend.fileReady ? "下载后预览" : "验证并下载预览"
                visible: backend.fileReady || backend.verifiedDownloadReady
                onClicked: {
                    if (!backend.fileReady) verification.verifyResult(pane.title, "预览", pane.video.revision, -1)
                    else if (pane.video.download()) pane.close()
                }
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
