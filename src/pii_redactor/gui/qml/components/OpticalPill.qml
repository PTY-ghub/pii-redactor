import QtQuick
import QtQuick.Layouts

// Tactile dual-layer optical pill button — finalized 13px/11px typography & crystal translucency
Item {
    id: root
    property string text: ""
    property string iconName: ""
    property string shortcutHint: ""
    property bool primary: false
    property bool emerald: false
    property bool enabledState: true
    property bool twoLine: false
    signal clicked()

    readonly property int opPct: (typeof workbench !== "undefined" && workbench) ? workbench.glassOpacity : 72
    readonly property real normT: Math.max(0.0, Math.min(1.0, (opPct - 48.0) / 44.0))
    readonly property real pillTop: 0.34 + normT * 0.48
    readonly property real pillBot: 0.18 + normT * 0.40

    implicitHeight: twoLine ? 46 : 36
    implicitWidth: contentRow.implicitWidth + 24

    Rectangle {
        id: bg
        anchors.fill: parent
        radius: 13
        opacity: root.enabledState ? 1.0 : 0.45
        scale: mouseArea.pressed && root.enabledState ? 0.97 : 1.0

        gradient: Gradient {
            orientation: Gradient.Vertical
            GradientStop {
                position: 0.0
                color: root.primary ? "#1E2430"
                     : root.emerald ? "#12A167"
                     : (mouseArea.containsMouse ? Qt.rgba(1, 1, 1, Math.min(0.92, root.pillTop + 0.18)) : Qt.rgba(1, 1, 1, root.pillTop))
            }
            GradientStop {
                position: 1.0
                color: root.primary ? "#0B0E14"
                     : root.emerald ? "#0B7B4D"
                     : (mouseArea.containsMouse ? Qt.rgba(0.945, 0.976, 1.0, Math.min(0.80, root.pillBot + 0.16)) : Qt.rgba(0.945, 0.976, 1.0, root.pillBot))
            }
        }
        border.width: 1
        border.color: (root.primary || root.emerald)
                      ? Qt.rgba(1, 1, 1, 0.20)
                      : (mouseArea.containsMouse ? Qt.rgba(10/255, 132/255, 255/255, 0.30) : Qt.rgba(15/255, 23/255, 42/255, 0.09))

        Behavior on scale {
            NumberAnimation { duration: 120; easing.type: Easing.OutCubic }
        }

        // Hollow 1px specular inner ring
        Rectangle {
            anchors.fill: parent
            anchors.margins: 1
            radius: 12
            color: "transparent"
            border.width: 1
            border.color: (root.primary || root.emerald)
                          ? Qt.rgba(1, 1, 1, 0.22)
                          : Qt.rgba(1, 1, 1, 0.88)
        }

        RowLayout {
            id: contentRow
            anchors.centerIn: parent
            spacing: 8

            Rectangle {
                visible: root.iconName.length > 0 && root.twoLine
                width: 26
                height: 26
                radius: 8
                color: Qt.rgba(10/255, 132/255, 255/255, 0.12)
                Image {
                    anchors.centerIn: parent
                    source: root.iconName.length > 0 ? ("image://app-icon/" + root.iconName) : ""
                    sourceSize.width: 15
                    sourceSize.height: 15
                    width: 15
                    height: 15
                    smooth: true
                }
            }

            Image {
                visible: root.iconName.length > 0 && !root.twoLine
                source: root.iconName.length > 0 ? ("image://app-icon/" + root.iconName) : ""
                sourceSize.width: 16
                sourceSize.height: 16
                width: 16
                height: 16
                smooth: true
            }

            ColumnLayout {
                visible: root.twoLine
                spacing: 1
                Text {
                    text: root.text
                    font.pixelSize: 13
                    font.weight: Font.Bold
                    color: (root.primary || root.emerald) ? "#FFFFFF" : "#0F172A"
                }
                Text {
                    visible: root.shortcutHint.length > 0
                    text: root.shortcutHint
                    font.pixelSize: 11
                    font.family: "Cascadia Mono"
                    font.weight: Font.DemiBold
                    color: (root.primary || root.emerald) ? "#E2E8F0" : "#475569"
                }
            }

            Text {
                visible: !root.twoLine
                text: root.text
                font.pixelSize: 13
                font.weight: Font.DemiBold
                color: (root.primary || root.emerald) ? "#FFFFFF" : "#0F172A"
            }
        }
    }

    MouseArea {
        id: mouseArea
        anchors.fill: parent
        hoverEnabled: true
        enabled: root.enabledState
        cursorShape: root.enabledState ? Qt.PointingHandCursor : Qt.ArrowCursor
        onClicked: root.clicked()
    }
}
