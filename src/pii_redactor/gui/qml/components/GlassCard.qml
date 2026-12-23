import QtQuick

// Pure QtQuick Clear Liquid Glass card — recalibrated crystal alpha + hollow 1px specular border
Item {
    id: root
    property real cardRadius: 16
    property real alphaBoost: 0.0
    property bool activeHighlight: false
    default property alias contentData: contentHost.data

    readonly property int opPct: (typeof workbench !== "undefined" && workbench) ? workbench.glassOpacity : 72
    readonly property real normT: Math.max(0.0, Math.min(1.0, (opPct - 48.0) / 44.0))
    readonly property bool isSkyBlue: (typeof workbench !== "undefined" && workbench) && workbench.glassTheme === "sky_blue"
    // "内实外透" pattern: cards scale up to 0.96 at 92% to cleanly block underlying document text
    readonly property real topAlpha: Math.max(0.20, Math.min(0.96, 0.28 + normT * 0.68 + alphaBoost))
    readonly property real botAlpha: Math.max(0.14, Math.min(0.92, 0.18 + normT * 0.74 + alphaBoost))
    readonly property bool dwmOn: (typeof workbench !== "undefined" && workbench) ? workbench.dwmActive : false

    Rectangle {
        anchors.fill: parent
        radius: root.cardRadius
        gradient: Gradient {
            orientation: Gradient.Vertical
            GradientStop {
                position: 0.0
                color: root.dwmOn
                       ? (root.isSkyBlue ? Qt.rgba(0.910, 0.965, 1.0, root.topAlpha) : Qt.rgba(1.0, 1.0, 1.0, root.topAlpha))
                       : (root.isSkyBlue ? Qt.rgba(0.900, 0.960, 1.0, 0.96) : Qt.rgba(1.0, 1.0, 1.0, 0.95))
            }
            GradientStop {
                position: 1.0
                color: root.dwmOn
                       ? (root.isSkyBlue ? Qt.rgba(0.824, 0.925, 1.0, root.botAlpha) : Qt.rgba(0.945, 0.976, 1.0, root.botAlpha))
                       : (root.isSkyBlue ? Qt.rgba(0.840, 0.935, 1.0, 0.94) : Qt.rgba(0.945, 0.968, 1.0, 0.92))
            }
        }
        border.width: 1
        border.color: root.activeHighlight
                      ? Qt.rgba(10/255, 132/255, 255/255, 0.48)
                      : Qt.rgba(15/255, 23/255, 42/255, 0.09)

        // Hollow 1px inner specular ring (NEVER fills interior)
        Rectangle {
            anchors.fill: parent
            anchors.margins: 1
            radius: Math.max(1, root.cardRadius - 1)
            color: "transparent"
            border.width: 1
            border.color: Qt.rgba(1.0, 1.0, 1.0, 0.86)
        }

        // Top 1px bright specular highlight bar
        Rectangle {
            anchors.top: parent.top
            anchors.left: parent.left
            anchors.right: parent.right
            anchors.topMargin: 1
            anchors.leftMargin: root.cardRadius
            anchors.rightMargin: root.cardRadius
            height: 1
            color: Qt.rgba(1.0, 1.0, 1.0, 0.96)
        }
    }

    Item {
        id: contentHost
        anchors.fill: parent
    }
}
