import QtQuick
import QtQuick.Controls
import QtQuick.Layouts
import QtWebEngine
import QtWebChannel
import "."

Item {
    id: page
    readonly property var host: backend.assistantWeb
    property int sidebar: 180
    property bool failed: false
    readonly property bool dark: Theme.dark
    onSidebarChanged: host.appearance(dark, sidebar)
    onDarkChanged: host.appearance(dark, sidebar)

    WebChannel { id: channel }
    WebEngineProfile {
        id: temporary
        offTheRecord: true
        httpAcceptLanguage: "zh-CN,zh;q=0.9"
        onDownloadRequested: request => {
            request.cancel()
            page.host.preview(request.url.toString())
        }
    }
    function load() {
        const script = host.script(dark, sidebar)
        if (!script) { failed = true; return }
        failed = false
        chat.userScripts.collection = [{
            name: "assistant-chat", injectionPoint: WebEngineScript.DocumentCreation,
            worldId: WebEngineScript.MainWorld, sourceCode: script, runsOnSubFrames: false
        }]
        if (chat.url.toString() === host.url) chat.reload()
        else chat.url = host.url
    }
    Component.onCompleted: {
        channel.registerObject("xiaobuHost", host.bridge)
        load()
    }
    Connections {
        target: page.host
        function onRefresh() { page.load() }
        function onLinkRequested(url) { external.link = url; external.open() }
    }

    WebEngineView {
        id: chat
        objectName: "assistantWebView"
        anchors.fill: parent
        visible: !page.failed
        backgroundColor: Theme.card
        webChannel: channel
        profile: temporary
        settings.javascriptCanAccessClipboard: false
        settings.localContentCanAccessFileUrls: false
        settings.localContentCanAccessRemoteUrls: false
        onNavigationRequested: request => {
            if (request.isMainFrame && !page.host.accepts(request.url.toString())) {
                request.reject()
                page.host.preview(request.url.toString())
            }
        }
        onNewWindowRequested: request => page.host.preview(request.requestedUrl.toString())
        onWindowCloseRequested: page.host.close()
        onPermissionRequested: permission => permission.deny()
        onFileSystemAccessRequested: request => request.reject()
        onLoadingChanged: event => {
            if (event.status === WebEngineView.LoadFailedStatus) page.failed = true
        }
    }
    ProgressBar {
        anchors.top: parent.top; width: parent.width; height: 3
        visible: chat.loading && !page.failed; from: 0; to: 100; value: chat.loadProgress
    }
    Column {
        anchors.centerIn: parent
        visible: page.failed
        width: Math.min(parent.width - 32, 400)
        spacing: 18
        OText {
            width: parent.width; horizontalAlignment: Text.AlignHCenter
            text: "小布助手加载失败"; font.pixelSize: 20; font.weight: Font.DemiBold
        }
        OText {
            width: parent.width; horizontalAlignment: Text.AlignHCenter; wrapMode: Text.Wrap
            text: "请检查网络和账号状态。服务可用范围由官方页面决定。"; color: Theme.muted
        }
        OButton { anchors.horizontalCenter: parent.horizontalCenter; text: "重新加载"; primary: true; onClicked: page.load() }
    }
    OPanel {
        id: external
        title: "在浏览器中打开链接？"
        property string link
        width: Math.min(440, parent.width - 24); height: 230
        onClosed: page.host.confirmExternal(false)
        OText {
            x: 24; width: parent.width - 48; height: 88; wrapMode: Text.WrapAnywhere
            text: external.link; maximumLineCount: 4
        }
        Row {
            anchors.right: parent.right; anchors.rightMargin: 24; anchors.bottom: parent.bottom; anchors.bottomMargin: 22
            spacing: 8
            OButton { text: "取消"; onClicked: external.close() }
            OButton { text: "打开"; primary: true; onClicked: { page.host.confirmExternal(true); external.close() } }
        }
    }
}
