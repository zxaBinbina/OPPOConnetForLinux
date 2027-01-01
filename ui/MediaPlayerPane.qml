import QtQuick
import QtQuick.Layouts
import QtQuick.Controls
import QtMultimedia
import "."

ColumnLayout {
    id: view
    objectName: "mediaPreview"
    property url mediaUrl
    readonly property int duration: player.duration
    readonly property bool hasVideo: player.hasVideo
    MediaPlayer {
        id: player
        source: view.mediaUrl
        videoOutput: screen
        audioOutput: AudioOutput { id: audio }
        onSourceChanged: if (source.toString()) play()
    }
    VideoOutput {
        id: screen
        Layout.fillWidth: true; Layout.fillHeight: true
        OText {
            anchors.centerIn: parent
            visible: player.error !== MediaPlayer.NoError || !player.hasVideo
            text: player.error !== MediaPlayer.NoError ? "当前系统无法解码此文件" : "音频播放"
            font.pixelSize: 18; color: Theme.muted
        }
    }
    RowLayout {
        OButton { objectName: "mediaPlay"; text: player.playing ? "暂停" : "播放"; onClicked: player.playing ? player.pause() : player.play() }
        Slider {
            Layout.fillWidth: true; enabled: player.seekable
            value: player.position; from: 0; to: Math.max(1, player.duration)
            onMoved: player.setPosition(value)
        }
        OText { text: Math.floor(player.position / 1000) + " / " + Math.floor(player.duration / 1000) + " 秒"; font.pixelSize: 12 }
        OButton { objectName: "mediaMute"; text: audio.muted ? "取消静音" : "静音"; quiet: true; onClicked: audio.muted = !audio.muted }
    }
}
