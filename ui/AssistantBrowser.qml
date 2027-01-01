import QtQuick
import QtQuick.Controls
import QtQuick.Layouts
import QtWebEngine
import "."

Item {
    id: page
    property string sourceUrl
    property bool failed: false
    property bool empty: false
    signal selected(string value)

    WebEngineProfile {
        id: sandbox
        offTheRecord: true
        onDownloadRequested: request => request.cancel()
    }
    ColumnLayout {
        anchors.fill: parent; spacing: 6
        RowLayout {
            Layout.fillWidth: true
            OText {
                Layout.fillWidth: true; font.pixelSize: 12; color: Theme.muted
                text: page.failed ? "无法打开网页，请关闭并重新选择"
                      : page.empty ? "请在网页中选择文字后再添加" : browser.url.toString()
                elide: Text.ElideMiddle
            }
            OButton {
                objectName: "assistantTakeSelection"
                text: "添加选中文字"; reason: browser.loading || page.failed ? "网页尚未就绪" : ""
                onClicked: browser.runJavaScript("window.getSelection().toString().slice(0,16000)",
                    WebEngineScript.ApplicationWorld, value => {
                        if (!page) return
                        page.empty = typeof value !== "string" || !value.trim()
                        if (!page.empty) page.selected(value)
                    })
            }
        }
        WebEngineView {
            id: browser
            objectName: "assistantSourcePage"
            Layout.fillWidth: true; Layout.fillHeight: true
            profile: sandbox; url: page.sourceUrl
            settings.javascriptCanAccessClipboard: false
            settings.localContentCanAccessFileUrls: false
            settings.localContentCanAccessRemoteUrls: false
            settings.javascriptCanOpenWindows: false
            onNavigationRequested: request => {
                if (request.isMainFrame && !request.url.toString().startsWith("https://")) request.reject()
            }
            onNewWindowRequested: request => {}
            onPermissionRequested: permission => permission.deny()
            onFileDialogRequested: request => { request.accepted = true; request.dialogReject() }
            onFileSystemAccessRequested: request => request.reject()
            onContextMenuRequested: request => request.accepted = true
            onLoadingChanged: event => page.failed = event.status === WebEngineView.LoadFailedStatus
        }
    }
}
