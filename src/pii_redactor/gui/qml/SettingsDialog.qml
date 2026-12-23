import QtQuick
import QtQuick.Controls.Basic
import QtQuick.Layouts
import QtQuick.Window
import "components"

Window {
    id: dlg
    objectName: "SettingsDialog"
    width: 456
    height: 568
    minimumWidth: 456
    maximumWidth: 456
    minimumHeight: 568
    maximumHeight: 568
    visible: false
    flags: Qt.Window | Qt.FramelessWindowHint
    color: "transparent"
    title: "设置与加密词库"

    property int activeTab: 0
    property bool confirmResetOpen: false
    property bool changePwdOpen: false
    readonly property int opPct: (typeof workbench !== "undefined" && workbench) ? workbench.glassOpacity : 72
    readonly property real normT: Math.max(0.0, Math.min(1.0, (opPct - 48.0) / 44.0))
    readonly property bool isSkyBlue: (typeof workbench !== "undefined" && workbench) && workbench.glassTheme === "sky_blue"
    readonly property real shellTop: 0.14 + normT * 0.80
    readonly property real shellBot: 0.10 + normT * 0.84
    readonly property bool dwmOn: (typeof workbench !== "undefined" && workbench) ? workbench.dwmActive : false

    onVisibleChanged: {
        if (typeof settingsVault !== "undefined" && settingsVault) {
            settingsVault.onDialogVisibleChanged(visible)
        }
        if (!visible) {
            confirmResetOpen = false
        }
    }

    onClosing: function(close) {
        close.accepted = false
        dlg.hide()
    }

    Rectangle {
        anchors.fill: parent
        radius: 10
        gradient: Gradient {
            GradientStop {
                position: 0.0
                color: dlg.dwmOn
                       ? (dlg.isSkyBlue ? Qt.rgba(0.843, 0.933, 1.0, dlg.shellTop) : Qt.rgba(1.0, 1.0, 1.0, dlg.shellTop))
                       : (dlg.isSkyBlue ? Qt.rgba(0.843, 0.933, 1.0, 0.98) : Qt.rgba(0.945, 0.968, 1.0, 0.97))
            }
            GradientStop {
                position: 1.0
                color: dlg.dwmOn
                       ? (dlg.isSkyBlue ? Qt.rgba(0.875, 0.949, 1.0, dlg.shellBot) : Qt.rgba(0.945, 0.973, 1.0, dlg.shellBot))
                       : (dlg.isSkyBlue ? Qt.rgba(0.860, 0.942, 1.0, 0.98) : Qt.rgba(0.920, 0.948, 0.992, 0.97))
            }
        }
        border.width: 1
        border.color: Qt.rgba(15/255, 23/255, 42/255, 0.10)

        Rectangle {
            anchors.fill: parent
            anchors.margins: 1
            radius: 9
            color: "transparent"
            border.width: 1
            border.color: Qt.rgba(1, 1, 1, 0.80)
        }

        ColumnLayout {
            anchors.fill: parent
            anchors.margins: 14
            spacing: 10

            // Titlebar (fixed 36px — NEVER fillHeight!)
            RowLayout {
                Layout.fillWidth: true
                Layout.fillHeight: false
                Layout.preferredHeight: 36
                Layout.maximumHeight: 36

                Item {
                    Layout.fillWidth: true
                    Layout.preferredHeight: 36

                    RowLayout {
                        anchors.fill: parent
                        spacing: 8

                        Image {
                            source: "image://app-icon/logo"
                            width: 22; height: 22
                            sourceSize.width: 22; sourceSize.height: 22
                        }
                        Text {
                            text: "设置与加密词库"
                            font.pixelSize: 15
                            font.bold: true
                            color: "#0F172A"
                            Layout.fillWidth: true
                        }
                    }

                    MouseArea {
                        anchors.fill: parent
                        onPressed: dlg.startSystemMove()
                    }
                }
                Rectangle {
                    width: 32; height: 32; radius: 8
                    color: closeMa.containsMouse ? Qt.rgba(239/255, 68/255, 68/255, 0.88) : "transparent"
                    Image {
                        anchors.centerIn: parent
                        source: closeMa.containsMouse ? "image://app-icon/close-white" : "image://app-icon/close"
                        width: 16; height: 16
                        sourceSize.width: 16; sourceSize.height: 16
                    }
                    MouseArea {
                        id: closeMa
                        anchors.fill: parent
                        hoverEnabled: true
                        cursorShape: Qt.PointingHandCursor
                        onClicked: dlg.hide()
                    }
                }
            }

            // 2-Tab Switcher (>= 36px height, crisp contrast over dark wallpaper)
            Rectangle {
                Layout.fillWidth: true
                Layout.preferredHeight: 38
                radius: 11
                color: Qt.rgba(1, 1, 1, 0.28)
                border.width: 1
                border.color: Qt.rgba(1, 1, 1, 0.45)

                RowLayout {
                    anchors.fill: parent
                    anchors.margins: 3
                    spacing: 4
                    Repeater {
                        model: ["常规设置", "加密词库"]
                        delegate: Rectangle {
                            Layout.fillWidth: true
                            Layout.fillHeight: true
                            radius: 8
                            color: dlg.activeTab === index ? Qt.rgba(1, 1, 1, 0.92) : "transparent"
                            Text {
                                anchors.centerIn: parent
                                text: modelData
                                font.pixelSize: 13
                                font.weight: dlg.activeTab === index ? Font.Bold : Font.DemiBold
                                color: dlg.activeTab === index ? "#0F172A" : "#1E293B"
                            }
                            MouseArea {
                                anchors.fill: parent
                                cursorShape: Qt.PointingHandCursor
                                onClicked: dlg.activeTab = index
                            }
                        }
                    }
                }
            }

            // Tab 0: General Settings
            ColumnLayout {
                visible: dlg.activeTab === 0
                Layout.fillWidth: true
                Layout.fillHeight: true
                spacing: 9

                // Glass Opacity + Theme Card (bound directly to workbench.glassOpacity & glassTheme)
                GlassCard {
                    Layout.fillWidth: true
                    Layout.preferredHeight: 146

                    ColumnLayout {
                        anchors.fill: parent
                        anchors.margins: 12
                        spacing: 6

                        RowLayout {
                            Layout.fillWidth: true
                            Text { text: "玻璃通透度"; font.pixelSize: 13; font.bold: true; color: "#0F172A"; Layout.fillWidth: true }
                            Rectangle {
                                radius: 6
                                color: Qt.rgba(10/255, 132/255, 255/255, 0.12)
                                implicitWidth: pctTxt.implicitWidth + 12
                                implicitHeight: 20
                                Text {
                                    id: pctTxt
                                    anchors.centerIn: parent
                                    text: ((typeof workbench !== "undefined" && workbench) ? workbench.glassOpacity : 72) + "%"
                                    font.pixelSize: 11
                                    font.family: "Cascadia Mono"
                                    font.bold: true
                                    color: "#0A84FF"
                                }
                            }
                        }

                        Slider {
                            Layout.fillWidth: true
                            from: 48
                            to: 92
                            stepSize: 1
                            value: (typeof workbench !== "undefined" && workbench) ? workbench.glassOpacity : 72
                            onMoved: {
                                if (typeof workbench !== "undefined" && workbench) {
                                    workbench.glassOpacity = Math.round(value)
                                }
                            }
                        }

                        RowLayout {
                            Layout.fillWidth: true
                            spacing: 6
                            Repeater {
                                model: [
                                    { pct: 56, label: "极透 56%" },
                                    { pct: 72, label: "标准 72%" },
                                    { pct: 88, label: "高可读 88%" }
                                ]
                                delegate: Rectangle {
                                    Layout.fillWidth: true
                                    Layout.preferredHeight: 26
                                    radius: 8
                                    readonly property bool sel: (typeof workbench !== "undefined" && workbench) && workbench.glassOpacity === modelData.pct
                                    color: sel ? "#0F172A" : Qt.rgba(15/255, 23/255, 42/255, 0.06)
                                    Text {
                                        anchors.centerIn: parent
                                        text: modelData.label
                                        font.pixelSize: 11
                                        font.weight: sel ? Font.DemiBold : Font.Normal
                                        color: sel ? "#FFFFFF" : "#334155"
                                    }
                                    MouseArea {
                                        anchors.fill: parent
                                        cursorShape: Qt.PointingHandCursor
                                        onClicked: if (typeof workbench !== "undefined" && workbench) workbench.glassOpacity = modelData.pct
                                    }
                                }
                            }
                        }

                        // Glass Theme Switcher (清透冰白 / 晴空冰蓝)
                        RowLayout {
                            Layout.fillWidth: true
                            spacing: 6
                            Text { text: "冰玻色调"; font.pixelSize: 12; font.weight: Font.DemiBold; color: "#334155"; Layout.fillWidth: true }
                            Repeater {
                                model: [
                                    { key: "clear", label: "清透冰白" },
                                    { key: "sky_blue", label: "晴空冰蓝" }
                                ]
                                delegate: Rectangle {
                                    radius: 8
                                    implicitWidth: 74; implicitHeight: 26
                                    readonly property bool sel: (typeof workbench !== "undefined" && workbench) && workbench.glassTheme === modelData.key
                                    color: sel ? "#0F172A" : Qt.rgba(15/255, 23/255, 42/255, 0.06)
                                    Text {
                                        anchors.centerIn: parent
                                        text: modelData.label
                                        font.pixelSize: 12
                                        font.weight: sel ? Font.DemiBold : Font.Medium
                                        color: sel ? "#FFFFFF" : "#334155"
                                    }
                                    MouseArea {
                                        anchors.fill: parent
                                        cursorShape: Qt.PointingHandCursor
                                        onClicked: if (typeof workbench !== "undefined" && workbench) workbench.setGlassTheme(modelData.key)
                                    }
                                }
                            }
                        }
                    }
                }

                // Output Directory Card
                GlassCard {
                    Layout.fillWidth: true
                    Layout.preferredHeight: 74

                    ColumnLayout {
                        anchors.fill: parent
                        anchors.margins: 12
                        spacing: 6

                        RowLayout {
                            Layout.fillWidth: true
                            Text { text: "脱敏输出目录"; font.pixelSize: 13; font.bold: true; color: "#0F172A"; Layout.fillWidth: true }
                            OpticalPill {
                                implicitHeight: 26
                                text: "更改"
                                onClicked: if (typeof settingsVault !== "undefined" && settingsVault) settingsVault.pickOutputDir()
                            }
                            OpticalPill {
                                implicitHeight: 26
                                text: "恢复默认"
                                enabledState: (typeof settingsVault !== "undefined" && settingsVault) && !settingsVault.isDefaultOutputDir
                                onClicked: if (typeof settingsVault !== "undefined" && settingsVault) settingsVault.resetOutputDir()
                            }
                        }
                        Text {
                            Layout.fillWidth: true
                            elide: Text.ElideMiddle
                            text: (typeof settingsVault !== "undefined" && settingsVault) ? settingsVault.outputDir : ""
                            font.pixelSize: 12
                            color: "#64748B"
                        }
                    }
                }

                // Dock Edge & Autostart & Engine Release Card (content-fitted, zero dead bottom void)
                GlassCard {
                    Layout.fillWidth: true
                    Layout.preferredHeight: 204

                    ColumnLayout {
                        anchors.fill: parent
                        anchors.margins: 12
                        spacing: 10

                        RowLayout {
                            Layout.fillWidth: true
                            Text { text: "默认识别策略"; font.pixelSize: 13; font.weight: Font.DemiBold; color: "#0F172A"; Layout.fillWidth: true }
                            Repeater {
                                model: [
                                    { key: "auto", label: "自动" },
                                    { key: "standard", label: "文档" },
                                    { key: "chat", label: "聊天" }
                                ]
                                delegate: Rectangle {
                                    radius: 8
                                    implicitWidth: 48; implicitHeight: 26
                                    readonly property bool sel: (typeof settingsVault !== "undefined" && settingsVault) && settingsVault.mode === modelData.key
                                    color: sel ? "#0F172A" : Qt.rgba(15/255, 23/255, 42/255, 0.06)
                                    Text { anchors.centerIn: parent; text: modelData.label; font.pixelSize: 12; color: sel ? "#FFFFFF" : "#334155" }
                                    MouseArea {
                                        anchors.fill: parent
                                        cursorShape: Qt.PointingHandCursor
                                        onClicked: if (typeof settingsVault !== "undefined" && settingsVault) settingsVault.setMode(modelData.key)
                                    }
                                }
                            }
                        }

                        RowLayout {
                            Layout.fillWidth: true
                            Text { text: "悬浮岛形态与停靠"; font.pixelSize: 13; font.weight: Font.DemiBold; color: "#0F172A"; Layout.fillWidth: true }
                            Repeater {
                                model: [
                                    { key: "right", label: "右侧胶囊" },
                                    { key: "left", label: "左侧胶囊" },
                                    { key: "top", label: "顶部灵动岛" }
                                ]
                                delegate: Rectangle {
                                    radius: 8
                                    implicitWidth: edgeLbl.implicitWidth + 14; implicitHeight: 26
                                    readonly property bool sel: (typeof settingsVault !== "undefined" && settingsVault) && settingsVault.dockEdge === modelData.key
                                    color: sel ? "#0F172A" : Qt.rgba(15/255, 23/255, 42/255, 0.06)
                                    Text { id: edgeLbl; anchors.centerIn: parent; text: modelData.label; font.pixelSize: 11; color: sel ? "#FFFFFF" : "#334155" }
                                    MouseArea {
                                        anchors.fill: parent
                                        cursorShape: Qt.PointingHandCursor
                                        onClicked: if (typeof settingsVault !== "undefined" && settingsVault) settingsVault.setDockEdge(modelData.key)
                                    }
                                }
                            }
                        }

                        RowLayout {
                            Layout.fillWidth: true
                            Text { text: "开机自启"; font.pixelSize: 13; font.weight: Font.DemiBold; color: "#0F172A"; Layout.fillWidth: true }
                            OpticalPill {
                                implicitHeight: 28
                                readonly property bool onState: (typeof settingsVault !== "undefined" && settingsVault) && settingsVault.autostartEnabled
                                text: onState ? "已开启" : "已关闭"
                                emerald: onState
                                onClicked: if (typeof settingsVault !== "undefined" && settingsVault) settingsVault.setAutostart(!onState)
                            }
                        }

                        RowLayout {
                            Layout.fillWidth: true
                            spacing: 8
                            Text { text: "全局截屏快捷键"; font.pixelSize: 13; font.weight: Font.DemiBold; color: "#0F172A"; Layout.fillWidth: true }
                            Rectangle {
                                id: hkRecorder
                                property bool recording: false
                                radius: 8
                                color: recording ? Qt.rgba(10/255, 132/255, 255/255, 0.14)
                                       : (hkMa.containsMouse ? Qt.rgba(15/255, 23/255, 42/255, 0.11) : Qt.rgba(15/255, 23/255, 42/255, 0.06))
                                border.width: recording ? 1.5 : 0
                                border.color: "#0A84FF"
                                implicitWidth: hkTxt.implicitWidth + 18; implicitHeight: 26
                                focus: recording

                                Text {
                                    id: hkTxt
                                    anchors.centerIn: parent
                                    text: hkRecorder.recording
                                          ? "按下新组合键…"
                                          : ((typeof workbench !== "undefined" && workbench) ? workbench.captureHotkeyDisplay : "Ctrl + Shift + A")
                                    font.pixelSize: 11
                                    font.family: hkRecorder.recording ? "Microsoft YaHei UI" : "Cascadia Mono"
                                    font.bold: hkRecorder.recording
                                    color: hkRecorder.recording ? "#0A84FF" : "#1E293B"
                                }
                                MouseArea {
                                    id: hkMa
                                    anchors.fill: parent
                                    hoverEnabled: true
                                    cursorShape: Qt.PointingHandCursor
                                    onClicked: {
                                        hkRecorder.recording = !hkRecorder.recording
                                        if (hkRecorder.recording) hkRecorder.forceActiveFocus()
                                    }
                                }
                                Keys.onPressed: function(ev) {
                                    if (!hkRecorder.recording) return
                                    if (ev.key === Qt.Key_Escape) {
                                        hkRecorder.recording = false
                                        ev.accepted = true
                                        return
                                    }
                                    if (ev.key === Qt.Key_Control || ev.key === Qt.Key_Shift || ev.key === Qt.Key_Alt || ev.key === Qt.Key_Meta) {
                                        ev.accepted = true
                                        return
                                    }
                                    var mods = []
                                    if (ev.modifiers & Qt.ControlModifier) mods.push("Ctrl")
                                    if (ev.modifiers & Qt.AltModifier) mods.push("Alt")
                                    if (ev.modifiers & Qt.ShiftModifier) mods.push("Shift")
                                    if (ev.modifiers & Qt.MetaModifier) mods.push("Win")
                                    if (mods.length === 0) {
                                        ev.accepted = true
                                        return
                                    }
                                    var keyName = ""
                                    if (ev.key >= Qt.Key_A && ev.key <= Qt.Key_Z) {
                                        keyName = String.fromCharCode(ev.key)
                                    } else if (ev.key >= Qt.Key_0 && ev.key <= Qt.Key_9) {
                                        keyName = String.fromCharCode(ev.key)
                                    } else if (ev.key >= Qt.Key_F1 && ev.key <= Qt.Key_F12) {
                                        keyName = "F" + (ev.key - Qt.Key_F1 + 1)
                                    }
                                    if (keyName.length > 0 && typeof workbench !== "undefined" && workbench) {
                                        workbench.setCaptureHotkey(mods.join("+") + "+" + keyName)
                                        hkRecorder.recording = false
                                    }
                                    ev.accepted = true
                                }
                                onActiveFocusChanged: {
                                    if (!activeFocus) recording = false
                                }
                            }
                        }

                        Text {
                            visible: (typeof workbench !== "undefined" && workbench) && workbench.captureHotkeyError.length > 0
                            Layout.fillWidth: true
                            text: (typeof workbench !== "undefined" && workbench) ? workbench.captureHotkeyError : ""
                            font.pixelSize: 11
                            color: "#C81E1E"
                            elide: Text.ElideRight
                        }

                        RowLayout {
                            Layout.fillWidth: true
                            Text { text: "后台 OCR 引擎内存"; font.pixelSize: 13; font.weight: Font.DemiBold; color: "#0F172A"; Layout.fillWidth: true }
                            OpticalPill {
                                implicitHeight: 28
                                text: "立即释放"
                                onClicked: if (typeof settingsVault !== "undefined" && settingsVault) settingsVault.releaseWorkers()
                            }
                        }

                        Item { Layout.fillHeight: true }
                    }
                }
            }

            // Tab 1: Password-Locked DPAPI Vault
            GlassCard {
                visible: dlg.activeTab === 1
                Layout.fillWidth: true
                Layout.fillHeight: true

                // State A: First-time password setup
                ColumnLayout {
                    visible: (typeof settingsVault !== "undefined" && settingsVault) && !settingsVault.vaultHasPassword && !settingsVault.vaultUnlocked
                    anchors.fill: parent
                    anchors.margins: 24
                    spacing: 12

                    Item { Layout.fillHeight: true }
                    Image {
                        Layout.alignment: Qt.AlignHCenter
                        source: "image://app-icon/lock-blue"
                        width: 28; height: 28
                        sourceSize.width: 28; sourceSize.height: 28
                    }
                    Text {
                        Layout.alignment: Qt.AlignHCenter
                        text: "设置加密词库访问密码"
                        font.pixelSize: 14
                        font.bold: true
                        color: "#0F172A"
                    }
                    TextField {
                        id: setupPwd1
                        Layout.fillWidth: true
                        echoMode: TextInput.Password
                        placeholderText: "输入新密码（至少 4 位）"
                    }
                    TextField {
                        id: setupPwd2
                        Layout.fillWidth: true
                        echoMode: TextInput.Password
                        placeholderText: "再次确认密码"
                        onAccepted: {
                            if (typeof settingsVault !== "undefined" && settingsVault) {
                                if (settingsVault.initVault(setupPwd1.text, setupPwd2.text)) {
                                    setupPwd1.text = ""
                                    setupPwd2.text = ""
                                }
                            }
                        }
                    }
                    Text {
                        Layout.alignment: Qt.AlignHCenter
                        visible: text.length > 0
                        text: (typeof settingsVault !== "undefined" && settingsVault) ? settingsVault.vaultErrorText : ""
                        color: "#C81E1E"
                        font.pixelSize: 12
                    }
                    OpticalPill {
                        Layout.fillWidth: true
                        primary: true
                        text: "启用密码并进入"
                        onClicked: {
                            if (typeof settingsVault !== "undefined" && settingsVault) {
                                if (settingsVault.initVault(setupPwd1.text, setupPwd2.text)) {
                                    setupPwd1.text = ""
                                    setupPwd2.text = ""
                                }
                            }
                        }
                    }
                    Item { Layout.fillHeight: true }
                }

                // State B: Locked Gate
                ColumnLayout {
                    visible: (typeof settingsVault !== "undefined" && settingsVault) && settingsVault.vaultHasPassword && !settingsVault.vaultUnlocked
                    anchors.fill: parent
                    anchors.margins: 24
                    spacing: 12

                    Item { Layout.fillHeight: true }
                    Image {
                        Layout.alignment: Qt.AlignHCenter
                        source: "image://app-icon/lock-blue"
                        width: 28; height: 28
                        sourceSize.width: 28; sourceSize.height: 28
                    }
                    Text {
                        Layout.alignment: Qt.AlignHCenter
                        text: "加密词库已锁定"
                        font.pixelSize: 14
                        font.bold: true
                        color: "#0F172A"
                    }
                    TextField {
                        id: unlockPwd
                        Layout.fillWidth: true
                        echoMode: TextInput.Password
                        placeholderText: "输入词库访问密码"
                        onAccepted: {
                            if (typeof settingsVault !== "undefined" && settingsVault) {
                                if (settingsVault.unlockVault(unlockPwd.text)) {
                                    unlockPwd.text = ""
                                }
                            }
                        }
                    }
                    Text {
                        Layout.alignment: Qt.AlignHCenter
                        visible: text.length > 0
                        text: (typeof settingsVault !== "undefined" && settingsVault) ? settingsVault.vaultErrorText : ""
                        color: "#C81E1E"
                        font.pixelSize: 12
                    }
                    OpticalPill {
                        Layout.fillWidth: true
                        primary: true
                        text: "解锁"
                        onClicked: {
                            if (typeof settingsVault !== "undefined" && settingsVault) {
                                if (settingsVault.unlockVault(unlockPwd.text)) {
                                    unlockPwd.text = ""
                                }
                            }
                        }
                    }
                    Text {
                        Layout.alignment: Qt.AlignHCenter
                        text: dlg.confirmResetOpen ? "确认清空全部加密词条与密码？再次点击执行" : "忘记密码 · 清空重置"
                        font.pixelSize: 12
                        color: dlg.confirmResetOpen ? "#C81E1E" : "#64748B"
                        MouseArea {
                            anchors.fill: parent
                            cursorShape: Qt.PointingHandCursor
                            onClicked: {
                                if (!dlg.confirmResetOpen) {
                                    dlg.confirmResetOpen = true
                                } else if (typeof settingsVault !== "undefined" && settingsVault) {
                                    settingsVault.resetVaultAndPassword()
                                    dlg.confirmResetOpen = false
                                }
                            }
                        }
                    }
                    Item { Layout.fillHeight: true }
                }

                // State C: Unlocked Masked Vault Manager
                ColumnLayout {
                    visible: (typeof settingsVault !== "undefined" && settingsVault) && settingsVault.vaultUnlocked
                    anchors.fill: parent
                    anchors.margins: 12
                    spacing: 8

                    // Top toolbar: custom/allowlist + eye toggle + lock now
                    RowLayout {
                        Layout.fillWidth: true
                        spacing: 6

                        Repeater {
                            model: [
                                { key: "custom", label: "敏感词", cnt: (typeof settingsVault !== "undefined" && settingsVault) ? settingsVault.customCount : 0 },
                                { key: "allowlist", label: "白名单", cnt: (typeof settingsVault !== "undefined" && settingsVault) ? settingsVault.allowlistCount : 0 }
                            ]
                            delegate: Rectangle {
                                radius: 8
                                implicitHeight: 28
                                implicitWidth: kindTxt.implicitWidth + 16
                                readonly property bool sel: (typeof settingsVault !== "undefined" && settingsVault) && settingsVault.vaultListKind === modelData.key
                                color: sel ? "#0F172A" : Qt.rgba(15/255, 23/255, 42/255, 0.06)
                                Text {
                                    id: kindTxt
                                    anchors.centerIn: parent
                                    text: modelData.label + " (" + modelData.cnt + ")"
                                    font.pixelSize: 12
                                    color: sel ? "#FFFFFF" : "#334155"
                                }
                                MouseArea {
                                    anchors.fill: parent
                                    cursorShape: Qt.PointingHandCursor
                                    onClicked: if (typeof settingsVault !== "undefined" && settingsVault) settingsVault.setVaultListKind(modelData.key)
                                }
                            }
                        }

                        Item { Layout.fillWidth: true }

                        OpticalPill {
                            implicitHeight: 28
                            iconName: ((typeof settingsVault !== "undefined" && settingsVault) && settingsVault.vaultMasked) ? "eye-masked" : "eye-open"
                            text: ((typeof settingsVault !== "undefined" && settingsVault) && settingsVault.vaultMasked) ? "显示" : "隐藏"
                            onClicked: if (typeof settingsVault !== "undefined" && settingsVault) settingsVault.toggleMaskVisibility()
                        }

                        OpticalPill {
                            implicitHeight: 28
                            text: "改密"
                            onClicked: dlg.changePwdOpen = !dlg.changePwdOpen
                        }

                        OpticalPill {
                            implicitHeight: 28
                            text: "上锁"
                            onClicked: {
                                dlg.changePwdOpen = false
                                if (typeof settingsVault !== "undefined" && settingsVault) settingsVault.lockVault()
                            }
                        }
                    }

                    // Inline Change Password Panel
                    Rectangle {
                        visible: dlg.changePwdOpen
                        Layout.fillWidth: true
                        implicitHeight: 112
                        radius: 10
                        color: Qt.rgba(1, 1, 1, 0.85)
                        border.color: Qt.rgba(10/255, 132/255, 255/255, 0.25)

                        ColumnLayout {
                            anchors.fill: parent
                            anchors.margins: 8
                            spacing: 5
                            RowLayout {
                                Layout.fillWidth: true
                                spacing: 6
                                TextField { id: oldPwdFld; Layout.fillWidth: true; echoMode: TextInput.Password; placeholderText: "当前密码"; font.pixelSize: 12 }
                                TextField { id: newPwdFld; Layout.fillWidth: true; echoMode: TextInput.Password; placeholderText: "新密码(≥4位)"; font.pixelSize: 12 }
                            }
                            RowLayout {
                                Layout.fillWidth: true
                                spacing: 6
                                TextField { id: newPwd2Fld; Layout.fillWidth: true; echoMode: TextInput.Password; placeholderText: "确认新密码"; font.pixelSize: 12 }
                                OpticalPill {
                                    implicitHeight: 28
                                    primary: true
                                    text: "保存"
                                    onClicked: {
                                        if (typeof settingsVault !== "undefined" && settingsVault) {
                                            if (settingsVault.changeVaultPassword(oldPwdFld.text, newPwdFld.text, newPwd2Fld.text)) {
                                                oldPwdFld.text = ""
                                                newPwdFld.text = ""
                                                newPwd2Fld.text = ""
                                                dlg.changePwdOpen = false
                                            }
                                        }
                                    }
                                }
                            }
                            Text {
                                visible: text.length > 0
                                text: (typeof settingsVault !== "undefined" && settingsVault) ? settingsVault.vaultErrorText : ""
                                font.pixelSize: 11
                                color: "#C81E1E"
                            }
                        }
                    }

                    // Batch input (blocks Ctrl+C/Ctrl+X/Ctrl+Insert/Right-click & clears undo stack on add)
                    Rectangle {
                        Layout.fillWidth: true
                        Layout.preferredHeight: 62
                        radius: 10
                        color: Qt.rgba(1, 1, 1, 0.82)
                        border.color: Qt.rgba(15/255, 23/255, 42/255, 0.12)

                        TextArea {
                            id: batchInput
                            anchors.fill: parent
                            anchors.margins: 4
                            wrapMode: TextEdit.Wrap
                            placeholderText: "批量录入词条（逗号或换行分隔）"
                            font.pixelSize: 12
                            color: "#0F172A"
                            background: null

                            Keys.onPressed: function(ev) {
                                var ctrl = (ev.modifiers & Qt.ControlModifier) !== 0
                                if (ctrl && (ev.key === Qt.Key_C || ev.key === Qt.Key_X || ev.key === Qt.Key_Insert)) {
                                    ev.accepted = true
                                    return
                                }
                                if (ev.key === Qt.Key_Menu) {
                                    ev.accepted = true
                                }
                            }
                            MouseArea {
                                anchors.fill: parent
                                acceptedButtons: Qt.RightButton
                                onPressed: function(m) { m.accepted = true }
                            }
                        }
                    }

                    RowLayout {
                        Layout.fillWidth: true
                        spacing: 6

                        OpticalPill {
                            implicitHeight: 30
                            primary: true
                            text: "加密录入"
                            enabledState: !((typeof workbench !== "undefined" && workbench) && workbench.isRunning)
                            onClicked: {
                                if (typeof settingsVault !== "undefined" && settingsVault) {
                                    if (settingsVault.addBatchWords(batchInput.text)) {
                                        batchInput.clear()
                                        batchInput.text = ""
                                    }
                                }
                            }
                        }
                        OpticalPill {
                            implicitHeight: 30
                            text: "删除所选"
                            enabledState: (typeof settingsVault !== "undefined" && settingsVault) && settingsVault.checkedCount > 0 && !((typeof workbench !== "undefined" && workbench) && workbench.isRunning)
                            onClicked: if (typeof settingsVault !== "undefined" && settingsVault) settingsVault.removeCheckedWords()
                        }
                        Text {
                            Layout.fillWidth: true
                            elide: Text.ElideRight
                            horizontalAlignment: Text.AlignRight
                            text: (typeof settingsVault !== "undefined" && settingsVault) ? settingsVault.vaultStatusText : ""
                            font.pixelSize: 11
                            color: "#64748B"
                        }
                    }

                    Text {
                        visible: text.length > 0
                        Layout.fillWidth: true
                        elide: Text.ElideRight
                        text: (typeof settingsVault !== "undefined" && settingsVault) ? settingsVault.legacyWordlistHint : ""
                        font.pixelSize: 11
                        color: "#A15C00"
                    }

                    TextField {
                        id: searchInput
                        Layout.fillWidth: true
                        placeholderText: "搜索词条"
                        font.pixelSize: 12
                        onTextChanged: if (typeof settingsVault !== "undefined" && settingsVault) settingsVault.setFilterQuery(text)
                    }

                    // Vault Word List — STRICT UIA MASKING & COPY BLOCK
                    ListView {
                        id: vaultList
                        Layout.fillWidth: true
                        Layout.fillHeight: true
                        clip: true
                        focus: true
                        model: (typeof settingsVault !== "undefined" && settingsVault) ? settingsVault.vaultModel : null

                        Keys.onPressed: function(ev) {
                            var ctrl = (ev.modifiers & Qt.ControlModifier) !== 0
                            if (ctrl && (ev.key === Qt.Key_C || ev.key === Qt.Key_X || ev.key === Qt.Key_Insert)) {
                                ev.accepted = true
                                return
                            }
                            if (ev.key === Qt.Key_Menu) {
                                ev.accepted = true
                            }
                        }

                        delegate: Item {
                            id: wordRow
                            width: vaultList.width
                            height: 32
                            // Parent item ALWAYS exposes permanent maskedText to Windows UIA
                            Accessible.role: Accessible.ListItem
                            Accessible.name: model.maskedText

                            Rectangle {
                                anchors.fill: parent
                                anchors.bottomMargin: 3
                                radius: 8
                                color: model.isChecked ? Qt.rgba(10/255, 132/255, 255/255, 0.10) : Qt.rgba(1, 1, 1, 0.72)
                                border.color: Qt.rgba(15/255, 23/255, 42/255, 0.07)

                                RowLayout {
                                    anchors.fill: parent
                                    anchors.leftMargin: 10
                                    anchors.rightMargin: 10
                                    spacing: 8

                                    Rectangle {
                                        width: 16; height: 16; radius: 4
                                        color: model.isChecked ? "#0A84FF" : "#FFFFFF"
                                        border.color: model.isChecked ? "#0A84FF" : Qt.rgba(15/255, 23/255, 42/255, 0.25)
                                        Text {
                                            anchors.centerIn: parent
                                            visible: model.isChecked
                                            text: "✓"
                                            color: "#FFFFFF"
                                            font.pixelSize: 10
                                            font.bold: true
                                        }
                                    }

                                    // Plaintext child Text MUST be ignored by UIA accessibility tree
                                    Text {
                                        Layout.fillWidth: true
                                        text: model.displayText
                                        font.pixelSize: 13
                                        color: "#0F172A"
                                        elide: Text.ElideRight
                                        Accessible.ignored: true
                                    }
                                }

                                MouseArea {
                                    anchors.fill: parent
                                    acceptedButtons: Qt.LeftButton | Qt.RightButton
                                    cursorShape: Qt.PointingHandCursor
                                    onClicked: function(m) {
                                        if (m.button === Qt.RightButton) {
                                            m.accepted = true
                                            return
                                        }
                                        if (typeof settingsVault !== "undefined" && settingsVault) {
                                            settingsVault.toggleWordChecked(index)
                                        }
                                    }
                                }
                            }
                        }
                    }
                }
            }
        }
    }
}
