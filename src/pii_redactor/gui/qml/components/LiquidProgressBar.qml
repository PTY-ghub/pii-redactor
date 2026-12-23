import QtQuick

// 60fps liquid progress bar — shimmer strictly bound to active && visible (0.0% idle CPU)
Item {
    id: root
    property real value: 0.0
    property bool active: false
    implicitHeight: 8

    Rectangle {
        id: track
        anchors.fill: parent
        radius: height / 2
        color: Qt.rgba(15/255, 23/255, 42/255, 0.08)
        clip: true

        Rectangle {
            id: fillBar
            height: parent.height
            width: Math.max(root.active ? 18 : 0, Math.round(track.width * Math.max(0.0, Math.min(1.0, root.value))))
            radius: height / 2
            gradient: Gradient {
                orientation: Gradient.Horizontal
                GradientStop {
                    position: 0.0
                    color: (!root.active && root.value >= 0.999) ? "#0E8A57" : "#0A84FF"
                }
                GradientStop {
                    position: 1.0
                    color: (!root.active && root.value >= 0.999) ? "#10B981" : "#38BDF8"
                }
            }

            Behavior on width {
                NumberAnimation { duration: 200; easing.type: Easing.OutCubic }
            }

            Rectangle {
                id: shimmer
                width: 48
                height: parent.height
                visible: root.active && root.visible
                x: -width
                gradient: Gradient {
                    orientation: Gradient.Horizontal
                    GradientStop { position: 0.0; color: Qt.rgba(1, 1, 1, 0.0) }
                    GradientStop { position: 0.5; color: Qt.rgba(1, 1, 1, 0.52) }
                    GradientStop { position: 1.0; color: Qt.rgba(1, 1, 1, 0.0) }
                }

                NumberAnimation on x {
                    running: root.active && root.visible
                    from: -48
                    to: Math.max(48, fillBar.width + 24)
                    duration: 1100
                    loops: Animation.Infinite
                    easing.type: Easing.InOutQuad
                }
            }
        }
    }
}
