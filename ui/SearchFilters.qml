import QtQuick
import QtQuick.Controls
import QtQuick.Layouts
import "."

RowLayout {
    id: filters
    required property string scope
    required property bool wholePhone
    readonly property bool phone: scope === "phone"
    readonly property bool local: scope === "local"
    readonly property int kind: fileType.currentIndex
    readonly property int period: interval.currentIndex
    readonly property int source: wholePhone ? origin.currentIndex : 0
    readonly property int order: phone ? phoneOrder.currentIndex : localOrder.currentIndex
    readonly property bool narrowed: period > 0 || ((phone || local) && (kind > 0 || order > 0)) || source > 0
    signal refined()
    spacing: 6

    function reset() {
        fileType.currentIndex = 0
        interval.currentIndex = 0
        origin.currentIndex = 0
        phoneOrder.currentIndex = 0
        localOrder.currentIndex = 0
    }

    component Choice: ComboBox {
        implicitWidth: 112
        implicitHeight: 30
        font.pixelSize: 13
        onActivated: filters.refined()
    }
    Choice {
        id: interval
        objectName: "searchPeriod"
        model: ["全部时间", "一周内", "一个月内", "半年内", "一年内"]
    }
    Choice {
        id: fileType
        objectName: "searchKind"
        visible: filters.local || filters.phone
        model: ["全部类型", "文件夹", "文档", "图片", "视频", "音频", "压缩包", "安装包", "其他文件"]
    }
    Choice {
        id: origin
        objectName: "searchOrigin"
        visible: filters.wholePhone
        model: ["全部来源", "文件管理", "相册"]
    }
    Choice {
        id: phoneOrder
        objectName: "phoneOrder"
        visible: filters.phone
        model: ["默认排序", "最近修改", "名称升序", "大小降序", "类型排序"]
    }
    Choice {
        id: localOrder
        objectName: "localOrder"
        visible: filters.local
        model: ["最近修改", "名称升序", "大小降序", "类型排序"]
    }
    OButton {
        objectName: "resetFilters"
        visible: filters.narrowed
        text: "重置"; quiet: true; font.pixelSize: 13
        onClicked: { filters.reset(); filters.refined() }
    }
    Item { Layout.fillWidth: true }
}
