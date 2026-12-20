import QtQuick
import QtWebEngine
import QtWebChannel

Item {
    WebChannel { id: channel }
    WebEngineProfilePrototype {
        id: profilePrototype
        storageName: "oppo-notes-inline"
        persistentStoragePath: backend.notesProfilePath
        cachePath: backend.notesProfilePath + "/cache"
    }
    property var accountProfile: null
    function reloadLogin() {
        loginWeb.loadHtml(backend.notesLoginHtml(), "https://pcassistant-account-gl.oppo.com/")
    }
    Component.onCompleted: {
        accountProfile = profilePrototype.instance()
        accountProfile.httpAcceptLanguage = "zh-CN,zh;q=0.9"
        loginWeb.profile = accountProfile
        channel.registerObject("oppoBridge", backend.notesBridge)
        loginWeb.userScripts.collection = [{
            name: "oppo-account-login",
            injectionPoint: WebEngineScript.DocumentCreation,
            worldId: WebEngineScript.MainWorld,
            sourceUrl: backend.prepareAccountBridgeScript(),
            runsOnSubFrames: true
        }]
        reloadLogin()
    }
    WebEngineView {
        id: loginWeb
        anchors.fill: parent
        webChannel: channel
        zoomFactor: 0.85
        onNavigationRequested: function(request) {
            if (backend.handleNotesNavigation(request.url.toString())) request.reject()
        }
        onNewWindowRequested: function(request) {
            if (!backend.handleNotesNavigation(request.requestedUrl.toString())) loginWeb.url = request.requestedUrl
        }
    }
}
