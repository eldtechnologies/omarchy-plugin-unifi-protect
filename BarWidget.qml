import QtQuick
import Quickshell
import Quickshell.Io
import qs.Commons as Commons
import qs.Ui

// Bar entry for UniFi Protect.
//
// A single camera glyph. It turns the bar's urgent colour when a camera is
// offline, and carries a quiet dot when the console could not be reached on
// the last poll. Everything else lives in the panel.
BarWidget {
  id: root
  moduleName: "com.eldtechnologies.unifi-protect"

  readonly property bool configured: panelLoader.item ? panelLoader.item.configured : false
  readonly property bool healthy: panelLoader.item ? panelLoader.item.healthy : true
  readonly property bool stale: panelLoader.item ? panelLoader.item.stale : false
  // An armed camera saw something that nobody has looked at yet.
  readonly property bool alerting: panelLoader.item ? panelLoader.item.alerting === true : false

  // nf-fa-video_camera
  readonly property string icon: ""

  // Shape contract for Bar.findPanelWidget popout routing.
  readonly property bool opened: panelLoader.item ? panelLoader.item.opened === true : false
  readonly property bool popoutSwitchClosing: panelLoader.item
    ? panelLoader.item.popoutSwitchClosing === true : false

  function open() { if (panelLoader.item) panelLoader.item.open() }
  function close() { if (panelLoader.item) panelLoader.item.close() }
  function togglePanel() { if (panelLoader.item) panelLoader.item.toggle() }
  function toggle() { togglePanel() }
  function closeForPopoutSwitch() {
    if (panelLoader.item) panelLoader.item.closeForPopoutSwitch()
  }
  function refresh() { if (panelLoader.item) panelLoader.item.reloadState() }

  function injectPanel() {
    var target = panelLoader.item
    if (!target) return
    if ("bar" in target) target.bar = root.bar
    if ("settings" in target) target.settings = root.settings
    if ("anchorItem" in target) target.anchorItem = button
    if ("hostWidget" in target) target.hostWidget = root
  }

  implicitWidth: button.implicitWidth
  implicitHeight: button.implicitHeight

  onBarChanged: injectPanel()
  onSettingsChanged: injectPanel()

  Loader {
    id: panelLoader
    active: true
    source: Qt.resolvedUrl("Panel.qml")
    visible: false
    onLoaded: {
      root.injectPanel()
      Qt.callLater(root.injectPanel)
    }
  }

  IpcHandler {
    target: "com.eldtechnologies.unifi-protect"

    function refresh(): void { root.refresh() }
    function open(): void { root.open() }
    function close(): void { root.close() }
    function show(): void { root.open() }
    function hide(): void { root.close() }
    function toggle(): void { root.togglePanel() }
    // For scripts: {"alerting": bool, "latest": {...} | null, "armed": n, "log": n}
    function alertStatus(): string {
      var panel = panelLoader.item
      return JSON.stringify({
        alerting: root.alerting,
        latest: panel ? panel.latestAlert : null,
        armed: panel ? panel.armedCount : 0,
        log: panel ? panel.logAlerts.length : 0
      })
    }
    // Fullscreen grid of every visible camera; calling again closes it.
    function wall(): void {
      var layout = String(root.setting("wallLayout", "auto")).trim().toLowerCase()
      Quickshell.execDetached([decodeURIComponent(String(Qt.resolvedUrl("bin/eld-unifi-protect"))
                                 .replace("file://", "")), "wall", "--mode",
                               root.setting("wallMode", "window") === "overlay" ? "overlay" : "window",
                               "--sound", root.setting("sound", true) !== false ? "on" : "off",
                               "--layout", /^(auto|row|column|[1-6]x[1-6]|1\+[57])$/.test(layout) ? layout : "auto"])
    }
    // Jump straight into a camera's live view, e.g. from a keybinding:
    //   omarchy-shell com.eldtechnologies.unifi-protect live "Front Door"
    function live(name: string): void {
      if (panelLoader.item) panelLoader.item.openLiveByName(name)
    }
    // The camera grid over a timeline of recordings, in its own window;
    // calling again closes it.
    function timeline(): void {
      var layout = String(root.setting("wallLayout", "auto")).trim().toLowerCase()
      Quickshell.execDetached([decodeURIComponent(String(Qt.resolvedUrl("bin/eld-unifi-protect"))
                                 .replace("file://", "")), "timeline", "--mode",
                               root.setting("wallMode", "window") === "overlay" ? "overlay" : "window",
                               "--sound", root.setting("sound", true) !== false ? "on" : "off",
                               "--layout", /^(auto|row|column|[1-6]x[1-6]|1\+[57])$/.test(layout) ? layout : "auto"])
    }
    // The same camera's recorded detections, newest playing.
    function recordings(name: string): void {
      if (panelLoader.item) panelLoader.item.openRecordingsByName(name)
    }
  }

  WidgetButton {
    id: button
    anchors.fill: parent
    bar: root.bar
    // A vertical bar is one icon wide: no room for a word beside it.
    text: root.configured || root.vertical ? root.icon : root.icon + "  setup"
    labelVisible: true
    hasVisualContent: text !== ""
    horizontalMargin: 9.625
    verticalPadding: 8.75

    active: (!root.healthy && root.configured) || root.alerting
    useActiveColor: true

    tooltipText: panelLoader.item ? panelLoader.item.barTooltip : "UniFi Protect"

    // Pulses in the urgent colour when an alert arrives, then stays lit in
    // the urgent colour so an unattended alert never repaints the bar forever.
    SequentialAnimation on opacity {
      id: alertPulse
      running: root.alerting
      loops: 12
      NumberAnimation { to: 0.3; duration: 650; easing.type: Easing.InOutSine }
      NumberAnimation { to: 1; duration: 650; easing.type: Easing.InOutSine }
      onRunningChanged: if (!running) button.opacity = 1
    }

    Connections {
      target: panelLoader.item
      enabled: panelLoader.item !== null
      function onLatestAlertChanged() {
        if (root.alerting) alertPulse.restart()
      }
    }

    onPressed: function(buttonCode) {
      if (buttonCode === Qt.LeftButton) root.togglePanel()
      else if (buttonCode === Qt.MiddleButton) root.refresh()
      else if (buttonCode === Qt.RightButton && panelLoader.item)
        panelLoader.item.openConsole()
    }

    Rectangle {
      visible: root.stale && root.configured
      width: Commons.Style.space(5)
      height: width
      radius: width / 2
      color: root.bar ? root.bar.urgent : Commons.Color.urgent
      opacity: 0.8
      anchors.right: parent.right
      anchors.top: parent.top
      anchors.rightMargin: Commons.Style.space(2)
      anchors.topMargin: Commons.Style.space(2)
    }
  }
}
