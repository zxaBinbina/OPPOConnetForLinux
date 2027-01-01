pragma Singleton
import QtQuick

QtObject {
    property int mode: 1
    readonly property bool dark: mode === 2 || (mode === 0 && Qt.styleHints.colorScheme === Qt.Dark)
    readonly property color surface: dark ? "#19191b" : "#f8f8f8"
    readonly property color sidebar: dark ? "#202022" : "#f4f4f4"
    readonly property color panel: dark ? "#232325" : "#f2f2f2"
    readonly property color card: dark ? "#2e2e31" : "#ffffff"
    readonly property color ink: dark ? "#eeeeee" : "#191919"
    readonly property color muted: dark ? "#a1a1a5" : "#767676"
    readonly property color faint: dark ? "#14ffffff" : "#0a000000"
    readonly property color line: dark ? "#20ffffff" : "#10000000"
    readonly property color hover: dark ? "#20ffffff" : "#10000000"
    readonly property color selected: dark ? "#30ffffff" : "#16000000"
    readonly property color blue: dark ? "#58abff" : "#0080ff"
    readonly property color danger: dark ? "#ff7373" : "#d93030"
    function icon(name) {
        return "ds-" + name + (dark ? "_dark" : "") + ".svg"
    }
    function fileIcon(item) {
        if (item.is_dir) return "folder.png"
        const type = item.name.split(".").pop().toLowerCase()
        const group = {jpeg:"jpg",png:"jpg",gif:"jpg",webp:"jpg",heic:"jpg",docx:"doc",xlsx:"xls",pptx:"ppt",
                       mp4:"avi",mov:"avi",mkv:"avi",flac:"mp3",m4a:"mp3",wav:"mp3",rar:"zip","7z":"zip"}
        const icon = group[type] || type
        return ["jpg","mp3","doc","pdf","ppt","xls","txt","apk","zip","avi","md","html"].includes(icon) ?
               icon + "_icon.png" : "file.png"
    }
}
