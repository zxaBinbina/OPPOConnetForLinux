import QtQuick
import QtQuick.Controls
import QtQuick.Layouts
import "."
import QtWebEngine
import QtWebChannel

Item {
    id: notesRoot
    property string mode: backend.accountLoggedIn ? "notes" : "login"

    WebChannel {
        id: notesChannel
    }

    WebEngineProfilePrototype {
        id: notesProfileProto
        storageName: "oppo-notes-inline"
        persistentStoragePath: backend.notesProfilePath
        cachePath: backend.notesProfilePath + "/cache"
    }

    property var notesProfile: null

    function applyScriptsAndLoad(targetMode) {
        mode = targetMode
        var scriptUrl = targetMode === "login" ? backend.prepareAccountBridgeScript() : backend.prepareNotesBridgeScript()
        notesWeb.userScripts.collection = [{
            name: "oppo-notes-bridge",
            injectionPoint: WebEngineScript.DocumentCreation,
            worldId: WebEngineScript.MainWorld,
            sourceUrl: scriptUrl,
            runsOnSubFrames: false
        }]
        if (targetMode === "login") {
            notesWeb.loadHtml(backend.notesLoginHtml(), "https://pcassistant-account-gl.oppo.com/")
        } else {
            notesWeb.url = backend.notesUrl
        }
    }

    Component.onCompleted: {
        notesProfile = notesProfileProto.instance()
        notesProfile.httpAcceptLanguage = "zh-CN,zh;q=0.9"
        notesWeb.profile = notesProfile
        notesChannel.registerObject("oppoBridge", backend.notesBridge)
        applyScriptsAndLoad(backend.accountLoggedIn ? "notes" : "login")
    }

    Connections {
        target: backend.notesBridge
        function onLoginRequested() {
            notesRoot.applyScriptsAndLoad("login")
        }
        function onLoginCompleted() {
            notesRoot.applyScriptsAndLoad("notes")
        }
    }

    ColumnLayout {
        anchors.fill: parent
        spacing: 6
        RowLayout {
            Layout.fillWidth: true
            Layout.leftMargin: 18; Layout.rightMargin: 12
            OText { text: "便签"; font.pixelSize: 18; font.weight: Font.DemiBold; Layout.fillWidth: true }
            OButton {
                text: "云便签"; quiet: true
                visible: notesRoot.mode !== "notes" && backend.accountLoggedIn
                onClicked: notesRoot.applyScriptsAndLoad("notes")
            }
            OButton {
                hint: "刷新"; artwork: Theme.icon("refresh"); glass: true
                onClicked: notesWeb.reload()
            }
        }
        Rectangle {
            Layout.fillWidth: true; Layout.fillHeight: true
            color: Theme.card
            clip: true

            WebEngineView {
                id: notesWeb
                anchors.fill: parent
                webChannel: notesChannel

                onNavigationRequested: function(request) {
                    if (backend.handleNotesNavigation(request.url.toString())) {
                        request.reject()
                    } else if (notesRoot.mode === "notes" && request.isMainFrame &&
                               !request.url.toString().startsWith("https://owork-api-cn.oppo.com/")) {
                        request.reject()
                        backend.notesBridge.openExternal(request.url.toString())
                    }
                }

                onNewWindowRequested: function(request) {
                    if (!backend.handleNotesNavigation(request.requestedUrl.toString())) {
                        backend.notesBridge.openExternal(request.requestedUrl.toString())
                    }
                }
            }
        }
    }
}
