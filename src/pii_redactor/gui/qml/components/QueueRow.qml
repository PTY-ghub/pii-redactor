import QtQuick
import QtQuick.Layouts

// Virtualized 68px queue row — finalized 13px/12px/11px Chinese typography & high contrast
Item {
    id: rowRoot
    height: 68

    property int rowIndex: 0
    property string taskId: ""
    property string outputFilename: ""
    property string routeTarget: ""
    property bool isOutput: false
    property bool isProcessing: false
    property bool checked: false
    property string reviewLabel: ""
    property string errorLabel: ""
    property string skipLabel: ""
    property bool hasThumb: false
    property bool hasSource: false
    property string statSummary: ""
    property int thumbRev: 0
    property var hostWindow: null

    signal thumbHovered(string tid, int rev, real globalY)
    signal thumbExited()

    readonly property bool isReview: !isProcessing && routeTarget === "review_needed"
    readonly property bool isFailed: !isProcessing && (routeTarget === "failed" || routeTarget === "skipped")
    readonly property int opPct: (typeof workbench !== "undefined" && workbench) ? workbench.glassOpacity : 72
    readonly property real normT: Math.max(0.0, Math.min(1.0, (opPct - 48.0) / 44.0))
    readonly property real rowAlpha: Math.min(0.90, 0.42 + normT * 0.44)

    Rectangle {
        id: card
        anchors.fill: parent
        anchors.bottomMargin: 6
        radius: 12
        color: rowHover.containsMouse
               ? Qt.rgba(1.0, 1.0, 1.0, Math.min(0.94, rowRoot.rowAlpha + 0.16))
               : Qt.rgba(1.0, 1.0, 1.0, rowRoot.rowAlpha)
        border.width: 1
        border.color: rowRoot.isReview
                      ? Qt.rgba(217/255, 119/255, 6/255, 0.36)
                      : rowRoot.isFailed
                        ? Qt.rgba(220/255, 38/255, 38/255, 0.32)
                        : Qt.rgba(15/255, 23/255, 42/255, 0.08)

        MouseArea {
            id: rowHover
            anchors.fill: parent
            hoverEnabled: true
            acceptedButtons: Qt.LeftButton
            property real pressX: 0
            property real pressY: 0
            property bool dragFired: false

            onPressed: function(mouse) {
                pressX = mouse.x
                pressY = mouse.y
                dragFired = false
            }
            onPositionChanged: function(mouse) {
                if (rowRoot.isOutput && pressed && !dragFired) {
                    if (Math.abs(mouse.x - pressX) > 6 || Math.abs(mouse.y - pressY) > 6) {
                        dragFired = true
                        if (typeof workbench !== "undefined" && workbench && rowRoot.hostWindow) {
                            workbench.startOutputDrag([rowRoot.taskId], rowRoot.hostWindow)
                        }
                    }
                }
            }
            onDoubleClicked: {
                if (typeof workbench !== "undefined" && workbench && (rowRoot.isOutput || rowRoot.isReview)) {
                    workbench.openQueueItem(rowRoot.rowIndex)
                }
            }
        }

        RowLayout {
            anchors.fill: parent
            anchors.leftMargin: 10
            anchors.rightMargin: 10
            spacing: 9

            // Checkbox (OUTPUT only)
            Rectangle {
                width: 18
                height: 18
                radius: 5
                visible: rowRoot.isOutput
                color: rowRoot.checked ? "#0A84FF" : Qt.rgba(1, 1, 1, 0.88)
                border.width: 1
                border.color: rowRoot.checked ? "#0A84FF" : Qt.rgba(15/255, 23/255, 42/255, 0.24)

                Text {
                    anchors.centerIn: parent
                    text: "✓"
                    visible: rowRoot.checked
                    color: "#FFFFFF"
                    font.pixelSize: 11
                    font.bold: true
                }
                MouseArea {
                    anchors.fill: parent
                    cursorShape: Qt.PointingHandCursor
                    onClicked: {
                        if (typeof workbench !== "undefined" && workbench) {
                            workbench.toggleItemChecked(rowRoot.rowIndex)
                        }
                    }
                }
            }

            // 36x44 Thumbnail box with hover preview trigger
            Rectangle {
                id: thumbBox
                width: 36
                height: 44
                radius: 7
                color: Qt.rgba(15/255, 23/255, 42/255, 0.05)
                border.width: 1
                border.color: Qt.rgba(15/255, 23/255, 42/255, 0.10)
                clip: true

                Image {
                    anchors.fill: parent
                    anchors.margins: 1
                    visible: rowRoot.hasThumb
                    source: rowRoot.hasThumb
                            ? ("image://queue-thumb/" + rowRoot.taskId + "?v=" + rowRoot.thumbRev)
                            : ""
                    fillMode: Image.PreserveAspectCrop
                    smooth: true
                }

                Image {
                    anchors.centerIn: parent
                    visible: !rowRoot.hasThumb && rowRoot.isReview
                    source: "image://app-icon/lock"
                    width: 16; height: 16
                    sourceSize.width: 16; sourceSize.height: 16
                }

                Text {
                    anchors.centerIn: parent
                    visible: !rowRoot.hasThumb && !rowRoot.isReview
                    text: rowRoot.isProcessing ? "…" : (rowRoot.isFailed ? "!" : "TM")
                    font.pixelSize: 11
                    font.bold: true
                    color: rowRoot.isFailed ? "#C81E1E" : "#475569"
                }

                MouseArea {
                    anchors.fill: parent
                    hoverEnabled: true
                    acceptedButtons: Qt.NoButton
                    onEntered: {
                        if (rowRoot.hasThumb) {
                            var pt = thumbBox.mapToItem(null, 0, 0)
                            rowRoot.thumbHovered(rowRoot.taskId, rowRoot.thumbRev, pt.y)
                        }
                    }
                    onExited: rowRoot.thumbExited()
                }
            }

            // Filename (13px) + zero-plaintext stat/reason line (12px/11px)
            ColumnLayout {
                Layout.fillWidth: true
                spacing: 3

                Text {
                    Layout.fillWidth: true
                    text: rowRoot.outputFilename
                    elide: Text.ElideMiddle
                    font.pixelSize: 13
                    font.weight: Font.Bold
                    color: "#0F172A"
                }

                RowLayout {
                    Layout.fillWidth: true
                    spacing: 6

                    Rectangle {
                        radius: 999
                        implicitHeight: 19
                        implicitWidth: badgeText.implicitWidth + 12
                        color: rowRoot.isProcessing ? Qt.rgba(10/255, 132/255, 255/255, 0.14)
                             : rowRoot.isOutput ? Qt.rgba(16/255, 185/255, 129/255, 0.16)
                             : rowRoot.isReview ? Qt.rgba(245/255, 158/255, 11/255, 0.18)
                             : Qt.rgba(239/255, 68/255, 68/255, 0.16)

                        Text {
                            id: badgeText
                            anchors.centerIn: parent
                            font.pixelSize: 11
                            font.weight: Font.DemiBold
                            color: rowRoot.isProcessing ? "#0A84FF"
                                 : rowRoot.isOutput ? "#0B7A4D"
                                 : rowRoot.isReview ? "#9A5700"
                                 : "#B91C1C"
                            text: rowRoot.isProcessing ? "脱敏中"
                                : rowRoot.isOutput ? "可拖出"
                                : rowRoot.isReview ? ("复核·" + (rowRoot.reviewLabel || "高风险"))
                                : (rowRoot.errorLabel || rowRoot.skipLabel || "已隔离")
                        }
                    }

                    Text {
                        Layout.fillWidth: true
                        text: rowRoot.statSummary
                        elide: Text.ElideRight
                        font.pixelSize: 12
                        color: "#475569"
                    }
                }
            }

            // Inline actions
            RowLayout {
                spacing: 5

                Rectangle {
                    visible: rowRoot.isReview
                    radius: 8
                    implicitHeight: 26
                    implicitWidth: 46
                    color: "#0A84FF"
                    Text { anchors.centerIn: parent; text: "放行"; color: "#FFFFFF"; font.pixelSize: 12; font.bold: true }
                    MouseArea {
                        anchors.fill: parent
                        cursorShape: Qt.PointingHandCursor
                        onClicked: {
                            if (typeof workbench !== "undefined" && workbench) {
                                workbench.promoteReviewedItem(rowRoot.rowIndex)
                            }
                        }
                    }
                }

                Rectangle {
                    visible: rowRoot.isOutput || rowRoot.isReview
                    radius: 8
                    implicitHeight: 26
                    implicitWidth: 44
                    color: Qt.rgba(15/255, 23/255, 42/255, 0.07)
                    Text { anchors.centerIn: parent; text: "打开"; color: "#1E293B"; font.pixelSize: 12; font.weight: Font.Medium }
                    MouseArea {
                        anchors.fill: parent
                        cursorShape: Qt.PointingHandCursor
                        onClicked: {
                            if (typeof workbench !== "undefined" && workbench) {
                                workbench.openQueueItem(rowRoot.rowIndex)
                            }
                        }
                    }
                }

                Rectangle {
                    visible: (rowRoot.isReview || rowRoot.isFailed) && rowRoot.hasSource
                    radius: 8
                    implicitHeight: 26
                    implicitWidth: 54
                    color: Qt.rgba(15/255, 23/255, 42/255, 0.07)
                    Text { anchors.centerIn: parent; text: "原文件"; color: "#1E293B"; font.pixelSize: 12; font.weight: Font.Medium }
                    MouseArea {
                        anchors.fill: parent
                        cursorShape: Qt.PointingHandCursor
                        onClicked: {
                            if (typeof workbench !== "undefined" && workbench) {
                                workbench.openSourceItem(rowRoot.rowIndex)
                            }
                        }
                    }
                }

                Image {
                    visible: rowRoot.isOutput
                    source: "image://app-icon/grip"
                    width: 14; height: 14
                    sourceSize.width: 14; sourceSize.height: 14
                    opacity: 0.72
                }
            }
        }
    }
}
