import QtQuick
import QtQuick.Layouts
import QtQuick.Window
import "components"

// Concept A (Side Dual-Core Capsule: 10x64 Peek <-> 38x96 Dual-Core <-> 38x156 Expanded)
// + Concept B (Top Horizontal Dynamic Island: 64x10 Peek <-> 184x40 Idle <-> 252x46 Busy Wave <-> 252x44 Done Drag Pill)
// STRICTLY NO DWM Acrylic, pure transparent envelope + QWindow.setMask
Window {
    id: island
    objectName: "EdgeIslandWindow"
    width: (typeof islandController !== "undefined" && islandController) ? islandController.envelopeWidth : 56
    height: (typeof islandController !== "undefined" && islandController) ? islandController.envelopeHeight : 176
    visible: false
    color: "transparent"
    flags: Qt.FramelessWindowHint | Qt.Tool | Qt.WindowStaysOnTopHint
    title: "PII 悬浮岛"

    readonly property string edge: (typeof islandController !== "undefined" && islandController) ? islandController.dockEdge : "right"
    readonly property bool isTop: edge === "top"
    readonly property bool isRight: edge === "right"
    readonly property bool isExpanded: (typeof islandController !== "undefined" && islandController) && islandController.expanded
    readonly property bool isRunning: (typeof islandController !== "undefined" && islandController) && islandController.isRunning
    readonly property bool isPeek: (typeof islandController !== "undefined" && islandController) && islandController.peekHidden && !islandDrop.containsDrag && !isExpanded && !isRunning
    readonly property bool hasQueue: (typeof islandController !== "undefined" && islandController) && islandController.totalQueueCount > 0
    readonly property int readyCount: (typeof islandController !== "undefined" && islandController) ? islandController.outputReadyCount : 0
    readonly property int opPct: (typeof workbench !== "undefined" && workbench) ? workbench.glassOpacity : 72
    readonly property real normT: Math.max(0.0, Math.min(1.0, (opPct - 48.0) / 44.0))
    readonly property bool isSkyBlue: (typeof workbench !== "undefined" && workbench) && workbench.glassTheme === "sky_blue"
    // +10% opacity compensation since EdgeIsland disables DWM Acrylic
    readonly property real islandAlpha: Math.min(0.96, 0.56 + normT * 0.40)

    // Concept A (Side: 10x64 Ice Blade <-> Full-Action 38x156 / 38x124) & Concept B (Top Dynamic Island)
    readonly property int capW: isTop
                                ? (isPeek ? 64 : (isRunning ? 252 : (readyCount > 0 ? 252 : (isExpanded ? 216 : 184))))
                                : (isPeek ? 10 : 38)
    readonly property int capH: isTop
                                ? (isPeek ? 10 : (isRunning ? 46 : (readyCount > 0 ? 44 : 40)))
                                : (isPeek ? 64 : 156)
    readonly property int capRadius: isPeek ? 5 : Math.round(Math.min(capW, capH) / 2)

    // 6px safe breathing room from screen edge when active (NEVER clipped on 150% DPI!); 0px flush when tucked
    readonly property int capX: isTop
                                ? Math.round((width - capW) / 2)
                                : (isRight ? (width - capW - (isPeek ? 0 : 6)) : (isPeek ? 0 : 6))
    readonly property int capY: isTop
                                ? (isPeek ? 0 : 6)
                                : Math.round((height - capH) / 2)

    function syncMaskNow() {
        if (typeof islandController !== "undefined" && islandController) {
            var ew = islandController.envelopeWidth
            var eh = islandController.envelopeHeight
            var tx = isTop
                     ? Math.round((ew - capW) / 2)
                     : (isRight ? (ew - capW - (isPeek ? 0 : 6)) : (isPeek ? 0 : 6))
            var ty = isTop
                     ? (isPeek ? 0 : 6)
                     : Math.round((eh - capH) / 2)
            islandController.applyMaskForState(island, tx, ty, capW, capH, capRadius)
        }
    }

    // Delay shrinking mask until 220ms collapse/tuck animation finishes
    Timer {
        id: shrinkMaskTimer
        interval: 240
        repeat: false
        onTriggered: island.syncMaskNow()
    }

    Component.onCompleted: Qt.callLater(syncMaskNow)
    onWidthChanged: Qt.callLater(syncMaskNow)
    onHeightChanged: Qt.callLater(syncMaskNow)
    onCapWChanged: {
        if (isExpanded || !isPeek) {
            shrinkMaskTimer.stop()
            Qt.callLater(syncMaskNow)
        } else {
            shrinkMaskTimer.restart()
        }
    }
    onCapHChanged: {
        if (!isPeek) {
            shrinkMaskTimer.stop()
            Qt.callLater(syncMaskNow)
        } else {
            shrinkMaskTimer.restart()
        }
    }
    onVisibleChanged: {
        if (visible) {
            Qt.callLater(syncMaskNow)
            if (typeof islandController !== "undefined" && islandController) {
                islandController.scheduleAutoPeekIfIdle()
            }
        }
    }

    Connections {
        target: (typeof islandController !== "undefined") ? islandController : null
        function onStateChanged() {
            if (!island.isPeek) {
                shrinkMaskTimer.stop()
                Qt.callLater(island.syncMaskNow)
            } else {
                shrinkMaskTimer.restart()
            }
        }
        function onPulseRequested() {
            pulseAnim.restart()
        }
    }

    Rectangle {
        id: capsule
        x: island.capX
        y: island.capY
        width: island.capW
        height: island.capH
        radius: island.capRadius
        clip: true
        gradient: Gradient {
            GradientStop {
                position: 0.0
                color: island.isSkyBlue
                       ? Qt.rgba(0.86, 0.94, 1.0, Math.min(0.97, island.islandAlpha + 0.05))
                       : Qt.rgba(1.0, 1.0, 1.0, Math.min(0.97, island.islandAlpha + 0.05))
            }
            GradientStop {
                position: 1.0
                color: island.isSkyBlue
                       ? Qt.rgba(0.76, 0.89, 1.0, Math.max(0.78, island.islandAlpha - 0.04))
                       : Qt.rgba(0.95, 0.975, 1.0, Math.max(0.78, island.islandAlpha - 0.04))
            }
        }
        border.width: 1
        border.color: islandDrop.containsDrag
                      ? "#0A84FF"
                      : Qt.rgba(15/255, 23/255, 42/255, 0.16)

        Behavior on width { NumberAnimation { duration: 220; easing.type: Easing.BezierSpline; easing.bezierCurve: [0.22, 1.0, 0.36, 1.0, 1.0, 1.0] } }
        Behavior on height { NumberAnimation { duration: 220; easing.type: Easing.BezierSpline; easing.bezierCurve: [0.22, 1.0, 0.36, 1.0, 1.0, 1.0] } }
        Behavior on x { NumberAnimation { duration: 220; easing.type: Easing.BezierSpline; easing.bezierCurve: [0.22, 1.0, 0.36, 1.0, 1.0, 1.0] } }
        Behavior on y { NumberAnimation { duration: 220; easing.type: Easing.BezierSpline; easing.bezierCurve: [0.22, 1.0, 0.36, 1.0, 1.0, 1.0] } }

        // Hollow 1px specular border
        Rectangle {
            anchors.fill: parent
            anchors.margins: 1
            radius: Math.max(2, island.capRadius - 1)
            color: "transparent"
            border.width: 1
            border.color: Qt.rgba(1, 1, 1, 0.92)
        }

        // HoverHandler tracks hover across capsule AND all child buttons without false leave
        HoverHandler {
            id: capsuleHover
            onHoveredChanged: {
                if (typeof islandController !== "undefined" && islandController) {
                    islandController.expanded = hovered
                }
            }
        }

        // State 1: Ultra-Slim Edge-Tucked Ice Blade Visual (10x64 side or 64x10 top)
        Rectangle {
            visible: island.isPeek
            anchors.centerIn: parent
            width: island.isTop ? 34 : 3
            height: island.isTop ? 3 : 34
            radius: 2
            color: island.isSkyBlue ? "#0A84FF" : "#0E8A57"
            opacity: 0.88
        }

        // Right-click menu & pointer-delta window drag (NEVER startSystemMove)
        MouseArea {
            id: capsuleMa
            anchors.fill: parent
            acceptedButtons: Qt.LeftButton | Qt.RightButton
            property real startGlobalX: 0
            property real startGlobalY: 0
            property bool moved: false

            onPressed: function(m) {
                if (m.button === Qt.RightButton) {
                    if (typeof islandController !== "undefined" && islandController) {
                        islandController.showContextMenu(island, island.x + capsule.x + m.x, island.y + capsule.y + m.y)
                    }
                    return
                }
                if (island.isPeek && typeof islandController !== "undefined" && islandController) {
                    islandController.setPeekHidden(false)
                }
                startGlobalX = island.x + capsule.x + m.x
                startGlobalY = island.y + capsule.y + m.y
                moved = false
                if (typeof islandController !== "undefined" && islandController) {
                    islandController.isDragging = true
                }
            }
            onPositionChanged: function(m) {
                if (!pressed) return
                var gx = island.x + capsule.x + m.x
                var gy = island.y + capsule.y + m.y
                var dx = Math.round(gx - startGlobalX)
                var dy = Math.round(gy - startGlobalY)
                if (Math.abs(dx) > 2 || Math.abs(dy) > 2) {
                    moved = true
                    startGlobalX = gx
                    startGlobalY = gy
                    if (typeof islandController !== "undefined" && islandController) {
                        islandController.moveWindowByDelta(island, dx, dy)
                    }
                }
            }
            onReleased: function(m) {
                if (typeof islandController !== "undefined" && islandController) {
                    islandController.isDragging = false
                    if (moved) {
                        var gx = island.x + capsule.x + m.x
                        var gy = island.y + capsule.y + m.y
                        islandController.commitDropSnap(island, gx, gy)
                    }
                }
            }
            onDoubleClicked: {
                if (typeof islandController !== "undefined" && islandController) {
                    islandController.restoreMainWindow()
                }
            }
        }

        // Concept A: Side Vertical Capsule (2 States: 10x64 Ice Blade <-> Full-Action 38x156 / 38x124)
        ColumnLayout {
            visible: !island.isTop && !island.isPeek
            anchors.centerIn: parent
            spacing: 8

            // Top Focal Point: Logo (click = restore MainWindow; drag > 5px = move & snap island!)
            Item {
                id: sideLogoBtn
                Layout.alignment: Qt.AlignHCenter
                width: 28; height: 28

                Image {
                    anchors.centerIn: parent
                    source: "image://app-icon/logo"
                    width: 22; height: 22
                    sourceSize.width: 22; sourceSize.height: 22
                }

                MouseArea {
                    anchors.fill: parent
                    acceptedButtons: Qt.LeftButton | Qt.RightButton
                    cursorShape: Qt.PointingHandCursor
                    property real startGX: 0
                    property real startGY: 0
                    property bool dragged: false

                    onPressed: function(m) {
                        var pt = sideLogoBtn.mapToItem(capsule, m.x, m.y)
                        if (m.button === Qt.RightButton) {
                            if (typeof islandController !== "undefined" && islandController) {
                                islandController.showContextMenu(island, island.x + capsule.x + pt.x, island.y + capsule.y + pt.y)
                            }
                            return
                        }
                        startGX = island.x + capsule.x + pt.x
                        startGY = island.y + capsule.y + pt.y
                        dragged = false
                        if (typeof islandController !== "undefined" && islandController) {
                            islandController.isDragging = true
                        }
                    }
                    onPositionChanged: function(m) {
                        if (!pressed) return
                        var pt = sideLogoBtn.mapToItem(capsule, m.x, m.y)
                        var gx = island.x + capsule.x + pt.x
                        var gy = island.y + capsule.y + pt.y
                        var dx = Math.round(gx - startGX)
                        var dy = Math.round(gy - startGY)
                        if (Math.abs(dx) > 4 || Math.abs(dy) > 4) {
                            dragged = true
                            startGX = gx
                            startGY = gy
                            if (typeof islandController !== "undefined" && islandController) {
                                islandController.moveWindowByDelta(island, dx, dy)
                            }
                        }
                    }
                    onReleased: function(m) {
                        if (typeof islandController !== "undefined" && islandController) {
                            islandController.isDragging = false
                            if (dragged) {
                                var pt = sideLogoBtn.mapToItem(capsule, m.x, m.y)
                                islandController.commitDropSnap(island, island.x + capsule.x + pt.x, island.y + capsule.y + pt.y)
                            } else if (m.button === Qt.LeftButton) {
                                islandController.restoreMainWindow()
                            }
                        }
                    }
                }

                // Finite completion pulse (loops: 2 -> 0.0% idle CPU)
                Rectangle {
                    id: sidePulseDot
                    width: 7; height: 7; radius: 3.5
                    anchors.right: parent.right
                    anchors.top: parent.top
                    anchors.rightMargin: 1
                    anchors.topMargin: 1
                    border.width: 1
                    border.color: "#FFFFFF"
                    color: ((typeof islandController !== "undefined" && islandController) && islandController.isRunning)
                           ? "#0A84FF"
                           : "#0E8A57"

                    SequentialAnimation on opacity {
                        id: pulseAnim
                        running: false
                        loops: 2
                        NumberAnimation { to: 0.25; duration: 260 }
                        NumberAnimation { to: 1.0; duration: 260 }
                    }
                }
            }

            // Quick Snip Capture (always visible in Full-Action state)
            Rectangle {
                Layout.alignment: Qt.AlignHCenter
                width: 28; height: 28; radius: 14
                color: snipMa.containsMouse ? Qt.rgba(10/255, 132/255, 255/255, 0.22) : Qt.rgba(10/255, 132/255, 255/255, 0.12)
                Image { anchors.centerIn: parent; source: "image://app-icon/snip"; width: 14; height: 14; sourceSize.width: 14; sourceSize.height: 14 }
                MouseArea {
                    id: snipMa
                    anchors.fill: parent
                    hoverEnabled: true
                    cursorShape: Qt.PointingHandCursor
                    onClicked: if (typeof islandController !== "undefined" && islandController) islandController.triggerQuickCapture()
                }
            }

            // Clear Queue (always visible in Side Full-Action state; subtle when empty)
            Rectangle {
                Layout.alignment: Qt.AlignHCenter
                width: 28; height: 28; radius: 14
                opacity: island.hasQueue ? 1.0 : 0.42
                color: clrMa.containsMouse && island.hasQueue
                       ? Qt.rgba(15/255, 23/255, 42/255, 0.14)
                       : Qt.rgba(15/255, 23/255, 42/255, 0.07)
                Image { anchors.centerIn: parent; source: "image://app-icon/clear"; width: 14; height: 14; sourceSize.width: 14; sourceSize.height: 14 }
                MouseArea {
                    id: clrMa
                    anchors.fill: parent
                    hoverEnabled: true
                    enabled: island.hasQueue
                    cursorShape: island.hasQueue ? Qt.PointingHandCursor : Qt.ArrowCursor
                    onClicked: if (typeof islandController !== "undefined" && islandController) islandController.clearQueue()
                }
            }

            // Bottom Focal Point: Smart Dual-State Action (Idle: Clipboard / Ready: Copy or CF_HDROP Drag + Count Badge)
            Item {
                Layout.alignment: Qt.AlignHCenter
                width: 28; height: 28
                readonly property bool hasReady: island.readyCount > 0

                Rectangle {
                    anchors.fill: parent
                    radius: 14
                    color: parent.hasReady ? "#0E8A57" : Qt.rgba(10/255, 132/255, 255/255, 0.14)

                    Image {
                        anchors.centerIn: parent
                        source: parent.parent.hasReady ? "image://app-icon/copy-bundle-white" : "image://app-icon/clipboard"
                        width: 15; height: 15
                        sourceSize.width: 15; sourceSize.height: 15
                    }
                }

                // Numeric ready count badge (visible in both Dual-Core 96px and Expanded 156px states)
                Rectangle {
                    visible: parent.hasReady
                    anchors.right: parent.right
                    anchors.top: parent.top
                    anchors.rightMargin: -2
                    anchors.topMargin: -2
                    width: 14; height: 14; radius: 7
                    color: "#0F172A"
                    border.width: 1
                    border.color: "#FFFFFF"
                    Text {
                        anchors.centerIn: parent
                        text: island.readyCount > 9 ? "9+" : String(island.readyCount)
                        font.pixelSize: 9
                        font.bold: true
                        color: "#FFFFFF"
                    }
                }

                MouseArea {
                    anchors.fill: parent
                    cursorShape: parent.hasReady ? Qt.OpenHandCursor : Qt.PointingHandCursor
                    property real px: 0
                    property real py: 0
                    property bool dragOut: false
                    onPressed: function(m) { px = m.x; py = m.y; dragOut = false }
                    onPositionChanged: function(m) {
                        if (parent.hasReady && pressed && !dragOut && (Math.abs(m.x - px) > 5 || Math.abs(m.y - py) > 5)) {
                            dragOut = true
                            if (typeof islandController !== "undefined" && islandController) {
                                islandController.startQuickOutputDrag(island)
                            }
                        }
                    }
                    onClicked: {
                        if (dragOut || typeof islandController === "undefined" || !islandController) return
                        if (parent.hasReady) {
                            islandController.copyQuickOutputs()
                        } else {
                            islandController.triggerQuickClipboard()
                        }
                    }
                }
            }
        }

        // Concept B: Top Horizontal Dynamic Island (Idle Mini / Busy Liquid Wave / Done Emerald "拖出 N 份" Pill)
        RowLayout {
            visible: island.isTop && !island.isPeek
            anchors.fill: parent
            anchors.leftMargin: 10
            anchors.rightMargin: 8
            spacing: 8

            // Logo (click = restore MainWindow; drag > 4px = move & snap to left/right/top)
            Item {
                id: topLogoBtn
                width: 24; height: 24
                Image {
                    anchors.centerIn: parent
                    source: "image://app-icon/logo"
                    width: 21; height: 21
                    sourceSize.width: 21; sourceSize.height: 21
                }
                MouseArea {
                    anchors.fill: parent
                    acceptedButtons: Qt.LeftButton | Qt.RightButton
                    cursorShape: Qt.PointingHandCursor
                    property real startGX: 0
                    property real startGY: 0
                    property bool dragged: false
                    onPressed: function(m) {
                        var pt = topLogoBtn.mapToItem(capsule, m.x, m.y)
                        if (m.button === Qt.RightButton) {
                            if (typeof islandController !== "undefined" && islandController) {
                                islandController.showContextMenu(island, island.x + capsule.x + pt.x, island.y + capsule.y + pt.y)
                            }
                            return
                        }
                        startGX = island.x + capsule.x + pt.x
                        startGY = island.y + capsule.y + pt.y
                        dragged = false
                        if (typeof islandController !== "undefined" && islandController) islandController.isDragging = true
                    }
                    onPositionChanged: function(m) {
                        if (!pressed) return
                        var pt = topLogoBtn.mapToItem(capsule, m.x, m.y)
                        var gx = island.x + capsule.x + pt.x
                        var gy = island.y + capsule.y + pt.y
                        var dx = Math.round(gx - startGX)
                        var dy = Math.round(gy - startGY)
                        if (Math.abs(dx) > 4 || Math.abs(dy) > 4) {
                            dragged = true
                            startGX = gx
                            startGY = gy
                            if (typeof islandController !== "undefined" && islandController) islandController.moveWindowByDelta(island, dx, dy)
                        }
                    }
                    onReleased: function(m) {
                        if (typeof islandController !== "undefined" && islandController) {
                            islandController.isDragging = false
                            if (dragged) {
                                var pt = topLogoBtn.mapToItem(capsule, m.x, m.y)
                                islandController.commitDropSnap(island, island.x + capsule.x + pt.x, island.y + capsule.y + pt.y)
                            } else if (m.button === Qt.LeftButton) {
                                islandController.restoreMainWindow()
                            }
                        }
                    }
                }
            }

            // Middle Micro-Status + Busy Liquid Progress Wave (Concept B signature!)
            ColumnLayout {
                Layout.fillWidth: true
                spacing: 3

                Text {
                    Layout.fillWidth: true
                    text: (typeof islandController !== "undefined" && islandController) ? islandController.statusLabel : "离线就绪"
                    font.pixelSize: 11
                    font.bold: true
                    color: "#0F172A"
                    elide: Text.ElideRight
                }

                LiquidProgressBar {
                    visible: island.isRunning
                    Layout.fillWidth: true
                    implicitHeight: 5
                    active: island.isRunning
                    value: (typeof islandController !== "undefined" && islandController) ? islandController.progressValue : 0.0
                }
            }

            // Hover-only Clear button when queue > 0 and not running
            Rectangle {
                visible: island.isExpanded && island.hasQueue && !island.isRunning
                width: 22; height: 22; radius: 11
                color: Qt.rgba(15/255, 23/255, 42/255, 0.08)
                Image { anchors.centerIn: parent; source: "image://app-icon/clear"; width: 12; height: 12; sourceSize.width: 12; sourceSize.height: 12 }
                MouseArea {
                    anchors.fill: parent
                    cursorShape: Qt.PointingHandCursor
                    onClicked: if (typeof islandController !== "undefined" && islandController) islandController.clearQueue()
                }
            }

            // Right Action Pill: Idle -> "✂ 截屏" | Busy -> "4 核" | Done -> Emerald "拖出 N 份" (Drag or Click Copy!)
            Rectangle {
                id: topActPill
                readonly property bool hasReady: island.readyCount > 0 && !island.isRunning
                radius: 13
                implicitHeight: 26
                implicitWidth: topActRow.implicitWidth + 16
                color: hasReady
                       ? "#0E8A57"
                       : (island.isRunning ? Qt.rgba(10/255, 132/255, 255/255, 0.16) : Qt.rgba(10/255, 132/255, 255/255, 0.14))

                RowLayout {
                    id: topActRow
                    anchors.centerIn: parent
                    spacing: 4

                    Image {
                        visible: !island.isRunning && !topActPill.hasReady
                        source: "image://app-icon/snip"
                        width: 12; height: 12
                        sourceSize.width: 12; sourceSize.height: 12
                    }

                    Text {
                        text: (typeof islandController !== "undefined" && islandController) ? islandController.topActionLabel : "截屏"
                        font.pixelSize: 11
                        font.bold: true
                        color: topActPill.hasReady ? "#FFFFFF" : "#0A84FF"
                    }
                }

                MouseArea {
                    anchors.fill: parent
                    cursorShape: topActPill.hasReady ? Qt.OpenHandCursor : (island.isRunning ? Qt.ArrowCursor : Qt.PointingHandCursor)
                    property real px: 0
                    property real py: 0
                    property bool dragOut: false
                    onPressed: function(m) { px = m.x; py = m.y; dragOut = false }
                    onPositionChanged: function(m) {
                        if (topActPill.hasReady && pressed && !dragOut && (Math.abs(m.x - px) > 5 || Math.abs(m.y - py) > 5)) {
                            dragOut = true
                            if (typeof islandController !== "undefined" && islandController) {
                                islandController.startQuickOutputDrag(island)
                            }
                        }
                    }
                    onClicked: {
                        if (dragOut || island.isRunning || typeof islandController === "undefined" || !islandController) return
                        if (topActPill.hasReady) {
                            islandController.copyQuickOutputs()
                        } else {
                            islandController.triggerQuickCapture()
                        }
                    }
                }
            }
        }

        // External file DropArea (auto un-peeks on drag enter, rejects internal self-drag MIME)
        DropArea {
            id: islandDrop
            anchors.fill: parent
            onEntered: function(drag) {
                if (typeof islandController !== "undefined" && islandController) {
                    if (islandController.isInternalDropMime(drag.formats) || !drag.hasUrls) {
                        drag.accepted = false
                        return
                    }
                    islandController.setPeekHidden(false)
                    drag.accepted = true
                }
            }
            onDropped: function(drop) {
                if (typeof islandController !== "undefined" && islandController) {
                    if (islandController.isInternalDropMime(drop.formats) || !drop.hasUrls) {
                        drop.accepted = false
                        return
                    }
                    islandController.enqueueDroppedUrls(drop.urls)
                    drop.accepted = true
                }
            }
        }
    }
}
