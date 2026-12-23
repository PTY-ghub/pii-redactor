import QtQuick
import QtQuick.Controls.Basic
import QtQuick.Layouts
import QtQuick.Window
import "components"

Window {
    id: root
    objectName: "MainWindow"
    width: 456
    height: 660
    minimumWidth: 456
    maximumWidth: 456
    minimumHeight: 660
    maximumHeight: 660
    visible: false
    flags: Qt.Window | Qt.FramelessWindowHint
    color: "transparent"
    title: "PII 离线脱敏"

    readonly property int opPct: (typeof workbench !== "undefined" && workbench) ? workbench.glassOpacity : 72
    readonly property real normT: Math.max(0.0, Math.min(1.0, (opPct - 48.0) / 44.0))
    readonly property bool isSkyBlue: (typeof workbench !== "undefined" && workbench) && workbench.glassTheme === "sky_blue"
    // 48% crystal clear (0.12) -> 92% high-readability solid scrim (0.94) to block underlying documents
    readonly property real shellTop: 0.12 + normT * 0.82
    readonly property real shellMid: 0.06 + normT * 0.86
    readonly property real shellBot: 0.10 + normT * 0.84
    readonly property bool dwmOn: (typeof workbench !== "undefined" && workbench) ? workbench.dwmActive : false
    readonly property bool compactDrop: (typeof workbench !== "undefined" && workbench) ? workbench.totalCount >= 4 : false
    readonly property bool isEmptyQueue: (typeof workbench !== "undefined" && workbench) ? workbench.totalCount === 0 : true
    readonly property string modeShortLabel: {
        var m = (typeof workbench !== "undefined" && workbench) ? workbench.mode : "auto"
        return m === "standard" ? "文档" : (m === "chat" ? "聊天" : "自动")
    }
    property string previewTaskId: ""
    property int previewThumbRev: 0

    Shortcut {
        sequence: "Ctrl+Shift+V"
        onActivated: {
            if (typeof workbench !== "undefined" && workbench) {
                workbench.redactClipboard()
            }
        }
    }
    Shortcut {
        sequence: "Ctrl+C"
        onActivated: {
            if (typeof workbench !== "undefined" && workbench) {
                workbench.copySelectedOutputs()
            }
        }
    }

    onClosing: function(close) {
        if (typeof workbench !== "undefined" && workbench) {
            close.accepted = false
            workbench.toggleDockToIsland()
        }
    }

    // Outer ultra-sheer Clear Liquid Glass shell
    Rectangle {
        id: shell
        anchors.fill: parent
        radius: 12
        gradient: Gradient {
            orientation: Gradient.Vertical
            GradientStop {
                position: 0.0
                color: root.dwmOn
                       ? (root.isSkyBlue ? Qt.rgba(0.843, 0.933, 1.0, root.shellTop) : Qt.rgba(1.0, 1.0, 1.0, root.shellTop))
                       : (root.isSkyBlue ? Qt.rgba(0.843, 0.933, 1.0, 0.98) : Qt.rgba(0.945, 0.968, 1.0, 0.97))
            }
            GradientStop {
                position: 0.52
                color: root.dwmOn
                       ? (root.isSkyBlue ? Qt.rgba(0.765, 0.894, 1.0, root.shellMid) : Qt.rgba(0.933, 0.969, 1.0, root.shellMid))
                       : (root.isSkyBlue ? Qt.rgba(0.790, 0.905, 1.0, 0.97) : Qt.rgba(0.915, 0.945, 0.992, 0.96))
            }
            GradientStop {
                position: 1.0
                color: root.dwmOn
                       ? (root.isSkyBlue ? Qt.rgba(0.875, 0.949, 1.0, root.shellBot) : Qt.rgba(0.973, 0.988, 1.0, root.shellBot))
                       : (root.isSkyBlue ? Qt.rgba(0.860, 0.942, 1.0, 0.98) : Qt.rgba(0.935, 0.960, 0.996, 0.97))
            }
        }
        border.width: 1
        border.color: Qt.rgba(1.0, 1.0, 1.0, 0.56)

        // Hollow 1px inner specular highlight ring
        Rectangle {
            anchors.fill: parent
            anchors.margins: 1
            radius: 11
            color: "transparent"
            border.width: 1
            border.color: Qt.rgba(1, 1, 1, 0.52)
        }
        Rectangle {
            anchors.top: parent.top
            anchors.left: parent.left
            anchors.right: parent.right
            anchors.topMargin: 1
            anchors.leftMargin: 14
            anchors.rightMargin: 14
            height: 1
            color: Qt.rgba(1, 1, 1, 0.94)
        }

        // Whole-window external file DropArea (covers drop card, middle queue area, and empty state)
        DropArea {
            id: fileDropArea
            anchors.fill: parent
            z: 20
            onEntered: function(drag) {
                if (typeof workbench !== "undefined" && workbench) {
                    if (workbench.isInternalDropMime(drag.formats) || !drag.hasUrls) {
                        drag.accepted = false
                        return
                    }
                    drag.accepted = true
                }
            }
            onDropped: function(drop) {
                if (typeof workbench !== "undefined" && workbench) {
                    if (workbench.isInternalDropMime(drop.formats) || !drop.hasUrls) {
                        drop.accepted = false
                        return
                    }
                    workbench.enqueueUrls(drop.urls)
                    drop.accepted = true
                }
            }
        }

        ColumnLayout {
            anchors.fill: parent
            anchors.leftMargin: 15
            anchors.rightMargin: 15
            anchors.topMargin: 10
            anchors.bottomMargin: 14
            spacing: 11

            // 1. Custom Titlebar (fixed 36px height — NEVER fillHeight!)
            RowLayout {
                id: titleBar
                Layout.fillWidth: true
                Layout.fillHeight: false
                Layout.preferredHeight: 36
                Layout.maximumHeight: 36
                spacing: 9

                // Draggable title area (native startSystemMove, never blocks right-side buttons)
                Item {
                    Layout.fillWidth: true
                    Layout.preferredHeight: 36

                    RowLayout {
                        anchors.fill: parent
                        spacing: 9

                        Image {
                            source: "image://app-icon/logo"
                            width: 26; height: 26
                            sourceSize.width: 26; sourceSize.height: 26
                            smooth: true
                        }

                        Text {
                            text: "PII 离线脱敏"
                            font.pixelSize: 15
                            font.bold: true
                            color: "#0F172A"
                            Layout.fillWidth: true
                        }
                    }

                    MouseArea {
                        anchors.fill: parent
                        onPressed: root.startSystemMove()
                    }
                }

                // Right-side 32x32 frameless vector controls (excluded from HTCAPTION)
                RowLayout {
                    id: captionControls
                    spacing: 3

                    Rectangle {
                        width: 32; height: 32; radius: 8
                        color: setMa.containsMouse ? Qt.rgba(1, 1, 1, 0.72) : "transparent"
                        border.width: setMa.containsMouse ? 1 : 0
                        border.color: Qt.rgba(1, 1, 1, 0.88)
                        Image {
                            anchors.centerIn: parent
                            source: "image://app-icon/settings"
                            width: 16; height: 16
                            sourceSize.width: 16; sourceSize.height: 16
                        }
                        MouseArea {
                            id: setMa
                            anchors.fill: parent
                            hoverEnabled: true
                            cursorShape: Qt.PointingHandCursor
                            onClicked: if (typeof workbench !== "undefined" && workbench) workbench.openSettings()
                        }
                    }

                    Rectangle {
                        width: 32; height: 32; radius: 8
                        color: dockMa.containsMouse ? Qt.rgba(1, 1, 1, 0.72) : "transparent"
                        border.width: dockMa.containsMouse ? 1 : 0
                        border.color: Qt.rgba(1, 1, 1, 0.88)
                        Image {
                            anchors.centerIn: parent
                            source: "image://app-icon/dock"
                            width: 16; height: 16
                            sourceSize.width: 16; sourceSize.height: 16
                        }
                        MouseArea {
                            id: dockMa
                            anchors.fill: parent
                            hoverEnabled: true
                            cursorShape: Qt.PointingHandCursor
                            onClicked: if (typeof workbench !== "undefined" && workbench) workbench.toggleDockToIsland()
                        }
                    }

                    Rectangle {
                        width: 32; height: 32; radius: 8
                        color: minMa.containsMouse ? Qt.rgba(1, 1, 1, 0.72) : "transparent"
                        border.width: minMa.containsMouse ? 1 : 0
                        border.color: Qt.rgba(1, 1, 1, 0.88)
                        Image {
                            anchors.centerIn: parent
                            source: "image://app-icon/minimize"
                            width: 16; height: 16
                            sourceSize.width: 16; sourceSize.height: 16
                        }
                        MouseArea {
                            id: minMa
                            anchors.fill: parent
                            hoverEnabled: true
                            cursorShape: Qt.PointingHandCursor
                            onClicked: root.showMinimized()
                        }
                    }

                    Rectangle {
                        width: 32; height: 32; radius: 8
                        color: clsMa.containsMouse ? Qt.rgba(239/255, 68/255, 68/255, 0.88) : "transparent"
                        Image {
                            anchors.centerIn: parent
                            source: clsMa.containsMouse ? "image://app-icon/close-white" : "image://app-icon/close"
                            width: 16; height: 16
                            sourceSize.width: 16; sourceSize.height: 16
                        }
                        MouseArea {
                            id: clsMa
                            anchors.fill: parent
                            hoverEnabled: true
                            cursorShape: Qt.PointingHandCursor
                            onClicked: if (typeof workbench !== "undefined" && workbench) workbench.toggleDockToIsland()
                        }
                    }
                }
            }

            // Optional fallback banner
            Rectangle {
                visible: (typeof workbench !== "undefined" && workbench) && workbench.outputDirFallbackText.length > 0
                Layout.fillWidth: true
                implicitHeight: 32
                radius: 10
                color: Qt.rgba(245/255, 158/255, 11/255, 0.18)
                border.color: Qt.rgba(217/255, 119/255, 6/255, 0.36)
                Text {
                    anchors.fill: parent
                    anchors.leftMargin: 10
                    anchors.rightMargin: 10
                    verticalAlignment: Text.AlignVCenter
                    elide: Text.ElideRight
                    text: (typeof workbench !== "undefined" && workbench) ? workbench.outputDirFallbackText : ""
                    color: "#9A5700"
                    font.pixelSize: 12
                }
            }

            // 2. Single-Layer Unified Drop Card (clean, zero redundant subtitle)
            GlassCard {
                id: dropCard
                Layout.fillWidth: true
                Layout.preferredHeight: 62
                activeHighlight: fileDropArea.containsDrag || dropMa.containsMouse

                RowLayout {
                    anchors.fill: parent
                    anchors.leftMargin: 14
                    anchors.rightMargin: 14
                    spacing: 12

                    // Glowing ice-blue document icon badge
                    Rectangle {
                        width: 38
                        height: 38
                        radius: 12
                        gradient: Gradient {
                            GradientStop { position: 0.0; color: Qt.rgba(10/255, 132/255, 255/255, 0.20) }
                            GradientStop { position: 1.0; color: Qt.rgba(56/255, 189/255, 248/255, 0.08) }
                        }
                        border.width: 1
                        border.color: Qt.rgba(10/255, 132/255, 255/255, 0.24)
                        Image {
                            anchors.centerIn: parent
                            source: "image://app-icon/drop"
                            width: 20
                            height: 20
                            sourceSize.width: 20; sourceSize.height: 20
                        }
                    }

                    Text {
                        Layout.fillWidth: true
                        text: fileDropArea.containsDrag ? "松开立即脱敏" : "拖入 PDF / 图片"
                        font.pixelSize: 15
                        font.bold: true
                        color: "#0F172A"
                    }

                    Rectangle {
                        radius: 999
                        implicitHeight: 28
                        implicitWidth: pickLbl.implicitWidth + 20
                        color: dropMa.containsMouse ? "#0A84FF" : Qt.rgba(10/255, 132/255, 255/255, 0.12)
                        border.width: 1
                        border.color: dropMa.containsMouse ? "transparent" : Qt.rgba(10/255, 132/255, 255/255, 0.20)
                        Text {
                            id: pickLbl
                            anchors.centerIn: parent
                            text: "选择文件"
                            font.pixelSize: 12
                            font.weight: Font.DemiBold
                            color: dropMa.containsMouse ? "#FFFFFF" : "#0A84FF"
                        }
                    }
                }

                MouseArea {
                    id: dropMa
                    anchors.fill: parent
                    hoverEnabled: true
                    cursorShape: Qt.PointingHandCursor
                    onClicked: if (typeof workbench !== "undefined" && workbench) workbench.pickFilesAndEnqueue()
                }
            }

            // 3. Airy 46px Twin Optical Quick Pills
            RowLayout {
                Layout.fillWidth: true
                spacing: 10

                OpticalPill {
                    Layout.fillWidth: true
                    twoLine: true
                    text: "截屏脱敏"
                    iconName: "snip"
                    shortcutHint: (typeof workbench !== "undefined" && workbench) ? workbench.captureHotkeyDisplay : "Ctrl + Shift + A"
                    onClicked: if (typeof workbench !== "undefined" && workbench) workbench.triggerScreenCapture()
                }
                OpticalPill {
                    Layout.fillWidth: true
                    twoLine: true
                    text: "剪贴板脱敏"
                    iconName: "clipboard"
                    shortcutHint: "Ctrl + Shift + V"
                    onClicked: if (typeof workbench !== "undefined" && workbench) workbench.redactClipboard()
                }
            }

            // 3b. 4-Core Engine Telemetry & Batch Progress Card (auto-hidden when idle -> airy layout + 0.0% idle CPU)
            GlassCard {
                id: telemetryCard
                readonly property bool showBar: (typeof workbench !== "undefined" && workbench)
                                                && (workbench.isRunning || workbench.batchTotal > 0)
                visible: showBar
                Layout.fillWidth: true
                Layout.preferredHeight: 46
                cardRadius: 12

                ColumnLayout {
                    anchors.fill: parent
                    anchors.leftMargin: 11
                    anchors.rightMargin: 11
                    anchors.topMargin: 6
                    anchors.bottomMargin: 6
                    spacing: 5

                    RowLayout {
                        Layout.fillWidth: true
                        spacing: 7

                        Rectangle {
                            width: 7; height: 7; radius: 4
                            color: ((typeof workbench !== "undefined" && workbench) && workbench.isRunning)
                                   ? "#0A84FF"
                                   : "#0E8A57"
                        }

                        Text {
                            Layout.fillWidth: true
                            text: (typeof workbench !== "undefined" && workbench)
                                  ? workbench.telemetryText
                                  : "引擎就绪"
                            font.pixelSize: 11
                            font.weight: Font.DemiBold
                            color: "#1E293B"
                            elide: Text.ElideRight
                        }

                        // 4-Core LED Cluster
                        Row {
                            spacing: 3
                            Repeater {
                                model: (typeof workbench !== "undefined" && workbench) ? workbench.maxWorkers : 4
                                Rectangle {
                                    width: 7; height: 7; radius: 3.5
                                    readonly property bool running: (typeof workbench !== "undefined" && workbench) && workbench.isRunning
                                    readonly property int activeCnt: (typeof workbench !== "undefined" && workbench) ? workbench.activeWorkers : 0
                                    readonly property bool isLit: index < activeCnt || (running && index === 0)
                                    color: running && isLit ? "#0A84FF"
                                         : isLit ? "#0E8A57"
                                         : Qt.rgba(100/255, 116/255, 139/255, 0.28)
                                }
                            }
                        }

                        Rectangle {
                            radius: 6
                            implicitHeight: 17
                            implicitWidth: coreLbl.implicitWidth + 10
                            color: Qt.rgba(10/255, 132/255, 255/255, 0.11)
                            Text {
                                id: coreLbl
                                anchors.centerIn: parent
                                text: ((typeof workbench !== "undefined" && workbench) ? workbench.maxWorkers : 4) + " 核"
                                font.pixelSize: 10
                                font.bold: true
                                color: "#0A84FF"
                            }
                        }
                    }

                    LiquidProgressBar {
                        visible: telemetryCard.showBar
                        Layout.fillWidth: true
                        active: (typeof workbench !== "undefined" && workbench) && workbench.isRunning
                        value: (typeof workbench !== "undefined" && workbench) ? workbench.progressValue : 0.0
                    }
                }
            }

            // Status banner + Clipboard REVIEW_NEEDED action bar
            Rectangle {
                id: statusBanner
                visible: (typeof workbench !== "undefined" && workbench) && workbench.statusBannerText.length > 0
                Layout.fillWidth: true
                implicitHeight: ((typeof workbench !== "undefined" && workbench) && workbench.hasClipboardReviewPending) ? 62 : 30
                radius: 10
                readonly property string tone: (typeof workbench !== "undefined" && workbench) ? workbench.statusBannerTone : "info"
                color: tone === "ok" ? Qt.rgba(16/255, 185/255, 129/255, 0.16)
                     : tone === "warn" ? Qt.rgba(245/255, 158/255, 11/255, 0.18)
                     : tone === "error" ? Qt.rgba(239/255, 68/255, 68/255, 0.16)
                     : Qt.rgba(10/255, 132/255, 255/255, 0.14)

                ColumnLayout {
                    anchors.fill: parent
                    anchors.leftMargin: 10
                    anchors.rightMargin: 10
                    anchors.topMargin: 5
                    anchors.bottomMargin: 5
                    spacing: 5

                    Text {
                        Layout.fillWidth: true
                        elide: Text.ElideRight
                        text: (typeof workbench !== "undefined" && workbench) ? workbench.statusBannerText : ""
                        font.pixelSize: 12
                        font.weight: Font.Medium
                        color: statusBanner.tone === "ok" ? "#0B7A4D"
                             : statusBanner.tone === "warn" ? "#9A5700"
                             : statusBanner.tone === "error" ? "#B91C1C"
                             : "#0A84FF"
                    }

                    RowLayout {
                        visible: (typeof workbench !== "undefined" && workbench) && workbench.hasClipboardReviewPending
                        Layout.fillWidth: true
                        spacing: 6

                        Rectangle {
                            radius: 7
                            implicitHeight: 24
                            implicitWidth: retryTxt.implicitWidth + 14
                            color: "#0A84FF"
                            Text { id: retryTxt; anchors.centerIn: parent; text: "聊天模式重试"; font.pixelSize: 11; font.bold: true; color: "#FFFFFF" }
                            MouseArea {
                                anchors.fill: parent
                                cursorShape: Qt.PointingHandCursor
                                onClicked: if (typeof workbench !== "undefined" && workbench) workbench.retryClipboardChatMode()
                            }
                        }

                        Rectangle {
                            radius: 7
                            implicitHeight: 24
                            implicitWidth: confTxt.implicitWidth + 14
                            color: "#0E8A57"
                            Text { id: confTxt; anchors.centerIn: parent; text: "我已核对，写入剪贴板"; font.pixelSize: 11; font.bold: true; color: "#FFFFFF" }
                            MouseArea {
                                anchors.fill: parent
                                cursorShape: Qt.PointingHandCursor
                                onClicked: if (typeof workbench !== "undefined" && workbench) workbench.confirmClipboardReviewWrite()
                            }
                        }

                        Item { Layout.fillWidth: true }

                        Text {
                            text: "忽略"
                            font.pixelSize: 11
                            color: "#64748B"
                            MouseArea {
                                anchors.fill: parent
                                cursorShape: Qt.PointingHandCursor
                                onClicked: if (typeof workbench !== "undefined" && workbench) workbench.dismissClipboardReview()
                            }
                        }
                    }
                }
            }

            // 4. Unified Queue GlassCard (12px 4-way filter + compact mode dropdown pill)
            GlassCard {
                id: queueCard
                Layout.fillWidth: true
                Layout.fillHeight: true
                activeHighlight: fileDropArea.containsDrag

                ColumnLayout {
                    anchors.fill: parent
                    anchors.margins: 11
                    spacing: 9

                    // Queue Header: Select-all + 4-way filter (left) + Compact Mode Dropdown Pill (right)
                    RowLayout {
                        Layout.fillWidth: true
                        spacing: 4

                        // Select-All OUTPUT checkbox (visible when ready outputs > 0)
                        Rectangle {
                            visible: (typeof workbench !== "undefined" && workbench) && workbench.outputReadyCount > 0
                            width: 18; height: 18; radius: 5
                            readonly property bool allChk: (typeof workbench !== "undefined" && workbench) && workbench.allOutputChecked
                            color: allChk ? "#0A84FF" : Qt.rgba(1, 1, 1, 0.85)
                            border.width: 1
                            border.color: allChk ? "#0A84FF" : Qt.rgba(15/255, 23/255, 42/255, 0.25)
                            Text {
                                anchors.centerIn: parent
                                visible: parent.allChk
                                text: "✓"
                                color: "#FFFFFF"
                                font.pixelSize: 11
                                font.bold: true
                            }
                            MouseArea {
                                anchors.fill: parent
                                cursorShape: Qt.PointingHandCursor
                                onClicked: {
                                    if (typeof workbench !== "undefined" && workbench) {
                                        workbench.setAllOutputChecked(!workbench.allOutputChecked)
                                    }
                                }
                            }
                        }

                        Repeater {
                            model: [
                                { key: "all", label: "全部", count: (typeof workbench !== "undefined" && workbench) ? workbench.totalCount : 0 },
                                { key: "ok", label: "可拖出", count: (typeof workbench !== "undefined" && workbench) ? workbench.outputReadyCount : 0 },
                                { key: "review", label: "复核", count: (typeof workbench !== "undefined" && workbench) ? workbench.reviewCount : 0 },
                                { key: "fail", label: "异常", count: (typeof workbench !== "undefined" && workbench) ? workbench.failedCount : 0 }
                            ]
                            delegate: Rectangle {
                                radius: 999
                                implicitHeight: 26
                                implicitWidth: fText.implicitWidth + 16
                                readonly property bool active: (typeof workbench !== "undefined" && workbench) && workbench.filterMode === modelData.key
                                opacity: (!active && root.isEmptyQueue) ? 0.50 : 1.0
                                color: active ? Qt.rgba(15/255, 23/255, 42/255, 0.86) : "transparent"

                                Text {
                                    id: fText
                                    anchors.centerIn: parent
                                    text: modelData.label + (modelData.count > 0 ? (" " + modelData.count) : "")
                                    font.pixelSize: 12
                                    font.weight: active ? Font.DemiBold : Font.Medium
                                    color: active ? "#FFFFFF" : "#334155"
                                }
                                MouseArea {
                                    anchors.fill: parent
                                    cursorShape: Qt.PointingHandCursor
                                    onClicked: if (typeof workbench !== "undefined" && workbench) workbench.setFilter(modelData.key)
                                }
                            }
                        }

                        Item { Layout.fillWidth: true }

                        // Clear queue link (only visible when queue has items)
                        Text {
                            visible: !root.isEmptyQueue
                            text: "清空"
                            font.pixelSize: 12
                            font.weight: Font.Medium
                            color: "#475569"
                            MouseArea {
                                anchors.fill: parent
                                cursorShape: Qt.PointingHandCursor
                                onClicked: if (typeof workbench !== "undefined" && workbench) workbench.clearCompleted()
                            }
                        }

                        // Frameless hover-only Mode Dropdown ("模式：自动 ▾") — keeps 4-way filter as sole primary focus
                        Rectangle {
                            id: modePill
                            radius: 8
                            implicitHeight: 26
                            implicitWidth: modeTxt.implicitWidth + 14
                            color: modeMa.containsMouse ? Qt.rgba(1, 1, 1, 0.72) : "transparent"
                            border.width: 0

                            Text {
                                id: modeTxt
                                anchors.centerIn: parent
                                text: "模式：" + root.modeShortLabel + " ▾"
                                font.pixelSize: 12
                                font.weight: Font.Medium
                                color: "#334155"
                            }
                            MouseArea {
                                id: modeMa
                                anchors.fill: parent
                                hoverEnabled: true
                                cursorShape: Qt.PointingHandCursor
                                onClicked: {
                                    var pt = modePill.mapToItem(shell, 0, modePill.height + 4)
                                    modeMenuPopup.x = Math.max(12, Math.min(root.width - modeMenuPopup.width - 14, pt.x + modePill.width - modeMenuPopup.width))
                                    modeMenuPopup.y = pt.y
                                    modeMenuPopup.open()
                                }
                            }
                        }
                    }

                    // Hairline divider
                    Rectangle {
                        Layout.fillWidth: true
                        height: 1
                        color: Qt.rgba(15/255, 23/255, 42/255, 0.06)
                    }

                    // Virtualized Queue ListView + Refined Shield-Check Empty Guide
                    Item {
                        Layout.fillWidth: true
                        Layout.fillHeight: true

                        ListView {
                            id: queueList
                            anchors.fill: parent
                            clip: true
                            boundsBehavior: Flickable.StopAtBounds
                            model: (typeof workbench !== "undefined" && workbench) ? workbench.queueModel : null

                            delegate: QueueRow {
                                width: queueList.width
                                rowIndex: index
                                taskId: model.taskId
                                outputFilename: model.outputFilename
                                routeTarget: model.routeTarget
                                isOutput: model.isOutput
                                isProcessing: model.isProcessing
                                checked: model.checked
                                reviewLabel: model.reviewLabel
                                errorLabel: model.errorLabel
                                skipLabel: model.skipLabel
                                hasThumb: model.hasThumb
                                hasSource: model.hasSource
                                statSummary: model.statSummary
                                thumbRev: model.thumbRev
                                hostWindow: root

                                onThumbHovered: function(tid, rev, gy) {
                                    root.previewTaskId = tid
                                    root.previewThumbRev = rev
                                    thumbPreviewPopup.y = Math.max(56, Math.min(root.height - 270, gy - 40))
                                    thumbPreviewPopup.open()
                                }
                                onThumbExited: thumbPreviewPopup.close()
                            }
                        }

                        // Refined Empty State (shield-check badge + 3-step guide)
                        ColumnLayout {
                            anchors.centerIn: parent
                            visible: queueList.count === 0 && !fileDropArea.containsDrag
                            spacing: 10

                            Rectangle {
                                Layout.alignment: Qt.AlignHCenter
                                width: 54
                                height: 54
                                radius: 18
                                gradient: Gradient {
                                    GradientStop { position: 0.0; color: Qt.rgba(1, 1, 1, 0.68) }
                                    GradientStop { position: 1.0; color: Qt.rgba(224/255, 242/255, 254/255, 0.36) }
                                }
                                border.width: 1
                                border.color: Qt.rgba(1, 1, 1, 0.84)

                                Image {
                                    anchors.centerIn: parent
                                    source: "image://app-icon/shield-check"
                                    width: 24; height: 24
                                    sourceSize.width: 24; sourceSize.height: 24
                                }
                            }

                            Text {
                                Layout.alignment: Qt.AlignHCenter
                                text: "拖入文件或截屏开始"
                                font.pixelSize: 13
                                font.weight: Font.DemiBold
                                color: "#475569"
                            }
                        }

                        // Whole-queue frosted drag-over overlay (clean, zero redundant subtitle)
                        Rectangle {
                            anchors.fill: parent
                            anchors.margins: 4
                            radius: 12
                            visible: fileDropArea.containsDrag
                            color: Qt.rgba(224/255, 242/255, 254/255, 0.86)
                            border.width: 2
                            border.color: "#0A84FF"

                            ColumnLayout {
                                anchors.centerIn: parent
                                spacing: 8
                                Image {
                                    Layout.alignment: Qt.AlignHCenter
                                    source: "image://app-icon/drop"
                                    width: 30; height: 30
                                    sourceSize.width: 30; sourceSize.height: 30
                                }
                                Text {
                                    Layout.alignment: Qt.AlignHCenter
                                    text: "松开立即脱敏"
                                    font.pixelSize: 14
                                    font.bold: true
                                    color: "#0369A1"
                                }
                            }
                        }
                    }
                }
            }

            // 5. Footer Action Bar (42px Ghost-Glass Idle CTA -> Emerald Liquid CTA)
            RowLayout {
                Layout.fillWidth: true
                spacing: 9

                Rectangle {
                    id: bundleDragHandle
                    Layout.fillWidth: true
                    Layout.preferredHeight: 42
                    radius: 13
                    readonly property int readyN: (typeof workbench !== "undefined" && workbench) ? workbench.checkedCount : 0
                    readonly property bool canDrag: readyN > 0

                    gradient: Gradient {
                        GradientStop {
                            position: 0.0
                            color: bundleDragHandle.canDrag ? "#12A167" : Qt.rgba(1, 1, 1, 0.42)
                        }
                        GradientStop {
                            position: 1.0
                            color: bundleDragHandle.canDrag ? "#0B7B4D" : Qt.rgba(0.945, 0.976, 1.0, 0.28)
                        }
                    }
                    border.width: 1
                    border.color: bundleDragHandle.canDrag
                                  ? Qt.rgba(1, 1, 1, 0.26)
                                  : Qt.rgba(15/255, 23/255, 42/255, 0.09)

                    Rectangle {
                        anchors.fill: parent
                        anchors.margins: 1
                        radius: 12
                        color: "transparent"
                        border.width: 1
                        border.color: bundleDragHandle.canDrag
                                      ? Qt.rgba(1, 1, 1, 0.24)
                                      : Qt.rgba(1, 1, 1, 0.72)
                    }

                    RowLayout {
                        anchors.centerIn: parent
                        spacing: 7
                        Image {
                            source: bundleDragHandle.canDrag
                                    ? "image://app-icon/copy-bundle-white"
                                    : "image://app-icon/copy-bundle-muted"
                            width: 15; height: 15
                            sourceSize.width: 15; sourceSize.height: 15
                        }
                        Text {
                            text: bundleDragHandle.canDrag
                                  ? ("按住拖出 " + bundleDragHandle.readyN + " 份成品 / 单击复制")
                                  : "暂无可拖出成品"
                            color: bundleDragHandle.canDrag ? "#FFFFFF" : "#475569"
                            font.pixelSize: 13
                            font.bold: true
                        }
                    }

                    MouseArea {
                        anchors.fill: parent
                        enabled: bundleDragHandle.canDrag
                        cursorShape: bundleDragHandle.canDrag ? Qt.OpenHandCursor : Qt.ArrowCursor
                        property real px: 0
                        property real py: 0
                        property bool dragged: false
                        onPressed: function(m) { px = m.x; py = m.y; dragged = false }
                        onPositionChanged: function(m) {
                            if (pressed && !dragged && (Math.abs(m.x - px) > 6 || Math.abs(m.y - py) > 6)) {
                                dragged = true
                                if (typeof workbench !== "undefined" && workbench) {
                                    workbench.startOutputDrag([], root)
                                }
                            }
                        }
                        onClicked: {
                            if (!dragged && typeof workbench !== "undefined" && workbench) {
                                workbench.copySelectedOutputs()
                            }
                        }
                    }
                }

                OpticalPill {
                    implicitHeight: 42
                    text: "打开目录"
                    onClicked: if (typeof workbench !== "undefined" && workbench) workbench.openOutputDir()
                }
            }
        }
    }

    // Compact Mode Dropdown Popup Menu
    Popup {
        id: modeMenuPopup
        x: root.width - width - 26
        y: 236
        width: 148
        padding: 6
        modal: false
        focus: true
        closePolicy: Popup.CloseOnEscape | Popup.CloseOnPressOutside

        background: Rectangle {
            radius: 13
            color: Qt.rgba(0.98, 0.99, 1.0, 0.96)
            border.width: 1
            border.color: Qt.rgba(15/255, 23/255, 42/255, 0.12)
        }

        ColumnLayout {
            width: parent.width
            spacing: 3

            Repeater {
                model: [
                    { key: "auto", label: "自动识别" },
                    { key: "standard", label: "标准文档" },
                    { key: "chat", label: "强制聊天盲涂" }
                ]
                delegate: Rectangle {
                    Layout.fillWidth: true
                    Layout.preferredHeight: 34
                    radius: 8
                    readonly property bool sel: (typeof workbench !== "undefined" && workbench) && workbench.mode === modelData.key
                    color: sel ? Qt.rgba(10/255, 132/255, 255/255, 0.12) : (mItemMa.containsMouse ? Qt.rgba(15/255, 23/255, 42/255, 0.05) : "transparent")

                    RowLayout {
                        anchors.fill: parent
                        anchors.leftMargin: 10
                        anchors.rightMargin: 10
                        Text {
                            Layout.fillWidth: true
                            text: modelData.label
                            font.pixelSize: 13
                            font.weight: sel ? Font.Bold : Font.Medium
                            color: sel ? "#0A84FF" : "#0F172A"
                        }
                        Text {
                            visible: sel
                            text: "✓"
                            font.pixelSize: 12
                            font.bold: true
                            color: "#0A84FF"
                        }
                    }

                    MouseArea {
                        id: mItemMa
                        anchors.fill: parent
                        hoverEnabled: true
                        cursorShape: Qt.PointingHandCursor
                        onClicked: {
                            if (typeof workbench !== "undefined" && workbench) {
                                workbench.setMode(modelData.key)
                            }
                            modeMenuPopup.close()
                        }
                    }
                }
            }
        }
    }

    // Built-in lightweight thumbnail hover preview Popup (zero extra QQuickWindow)
    Popup {
        id: thumbPreviewPopup
        x: 64
        width: 210
        height: 256
        padding: 8
        modal: false
        focus: false
        closePolicy: Popup.CloseOnEscape | Popup.CloseOnPressOutside

        background: Rectangle {
            radius: 14
            color: Qt.rgba(1, 1, 1, 0.96)
            border.width: 1
            border.color: Qt.rgba(15/255, 23/255, 42/255, 0.14)
        }

        Image {
            anchors.fill: parent
            source: root.previewTaskId.length > 0
                    ? ("image://queue-thumb/" + root.previewTaskId + "?v=" + root.previewThumbRev)
                    : ""
            fillMode: Image.PreserveAspectFit
            smooth: true
        }
    }
}
