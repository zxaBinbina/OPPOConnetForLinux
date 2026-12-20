import QtQuick
import QtQuick.Controls
import QtQuick.Layouts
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
        var scriptUrl = backend.prepareNotesBridgeScript()
        notesWeb.userScripts.collection = [{
            name: "oppo-notes-bridge",
            injectionPoint: WebEngineScript.DocumentCreation,
            worldId: WebEngineScript.MainWorld,
            sourceUrl: scriptUrl,
            runsOnSubFrames: true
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
        spacing: 10

        Rectangle {
            Layout.fillWidth: true
            Layout.preferredHeight: 46
            radius: 10
            color: "white"
            RowLayout {
                anchors.fill: parent
                anchors.leftMargin: 14
                anchors.rightMargin: 12
                spacing: 10
                Text {
                    text: backend.accountLoggedIn ? ("OPPO 云便签 · " + backend.accountName) : "OPPO 云便签 · 请登录账号"
                    font.family: appFont
                    font.pixelSize: 13
                    font.weight: Font.Medium
                    color: "#222222"
                    Layout.fillWidth: true
                    elide: Text.ElideRight
                }
                Button {
                    text: "云便签"
                    visible: notesRoot.mode !== "notes" && backend.accountLoggedIn
                    onClicked: notesRoot.applyScriptsAndLoad("notes")
                }
                Button {
                    text: backend.accountLoggedIn ? "切换账号" : "登录 OPPO 账号"
                    onClicked: notesRoot.applyScriptsAndLoad("login")
                }
                Button {
                    text: "刷新"
                    onClicked: notesWeb.reload()
                }
                Button {
                    text: "退出账号"
                    visible: backend.accountLoggedIn
                    onClicked: {
                        backend.logoutAccount()
                        notesRoot.applyScriptsAndLoad("login")
                    }
                }
            }
        }

        Rectangle {
            Layout.fillWidth: true
            Layout.fillHeight: true
            radius: 12
            color: "white"
            clip: true

            WebEngineView {
                id: notesWeb
                anchors.fill: parent
                webChannel: notesChannel

                onNavigationRequested: function(request) {
                    if (backend.handleNotesNavigation(request.url.toString())) {
                        request.reject()
                    }
                }

                onNewWindowRequested: function(request) {
                    if (!backend.handleNotesNavigation(request.requestedUrl.toString())) {
                        notesWeb.url = request.requestedUrl
                    }
                }
            }
        }
    }
}
