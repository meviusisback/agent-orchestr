import QtQuick
import QtQuick.Controls
import QtQuick.Layouts
import QtQuick.Effects
import Quickshell
import Quickshell.Io
import qs.Commons
import qs.Commons as Commons
import qs.Ui
import "Model.js" as Model

Panel {
  id: root
  moduleName: "meviusisback.agent-orchestr"
  ipcTarget: "meviusisback.agent-orchestr"
  manageIpc: false

  // Bar slot sizing driven by activeItem
  implicitWidth: root.barShowsText ? Math.max(dataButton.implicitWidth, Style.space(130)) : Style.bar.iconSlot
  implicitHeight: Style.bar.iconSlot

  // Panel text keeps the theme foreground: the popup draws on its own card
  // surface, not on the bar. The bar slot draws with the base Panel's
  // `barForeground` instead — the shell's contrast-aware colour for what is
  // behind the bar, and the colour every stock widget takes — because the theme
  // foreground can be light-on-light on a light bar and vanish there.
  readonly property color foreground: bar ? bar.foreground : Commons.Color.foreground
  readonly property color dim: Qt.darker(foreground, 1.6)
  // The same dim step, taken from the bar's colour rather than the theme's.
  readonly property color barDim: Qt.darker(barForeground, 1.6)
  readonly property color urgent: bar ? bar.urgent : Commons.Color.urgent
  readonly property color accent: Commons.Color.accent
  // Roles, never literals: a waiting agent is a real caution, a failure urgent.
  readonly property color warning: Commons.Color.warning
  readonly property color muted: Commons.Color.muted
  // The surface a status colour is read against. Opaque on purpose: the theme's
  // background is the only "resolved background" that exists when a popup is
  // translucent over a wallpaper, so the dimmed DONE colour is solved for
  // contrast against it (Model.statusColor).
  readonly property color surface: Commons.Color.background
  // The resolved "finished" colour for the tab, card and pill that are not part
  // of the status pill: Model solves the dimmest foreground that still clears
  // its contrast floor on this theme, so a done state is never a second grey.
  readonly property color completedColour: Model.statusColor("completed", root)
  readonly property string fontFamily: bar ? bar.fontFamily : Style.font.family
  readonly property color track: Style.selectedFillFor(foreground, Commons.Color.accent)

  // Configuration settings
  readonly property int refreshIntervalSec: Math.max(1, Number(root.setting("refreshIntervalSec", 3)) || 3)
  readonly property string barDisplay: String(root.setting("barDisplay", "Icon"))
  readonly property bool showIdleInBar: Boolean(root.setting("showIdleInBar", false))
  readonly property int maxTaskLength: Math.max(20, Number(root.setting("maxTaskLength", 45)) || 45)
  // Privacy option for screen-sharing: when on, no agent-supplied prompt/task
  // text is rendered anywhere in the widget (bar ticker or card), only counts,
  // status words and the repo breadcrumb. The collector still returns the text.
  readonly property bool privacyHidePrompts: Boolean(root.setting("privacyHidePrompts", false))

  readonly property bool barShowsText: barDisplay.toLowerCase() === "status" || barDisplay.toLowerCase() === "compact"

  // Live state
  property var rawData: ({
    ok: false,
    connected: false,
    summary: { total: 0, working: 0, idle: 0, waiting: 0, active_agents: [], headline: "Loading…" },
    agents: [],
    workspaces: []
  })

  property var summary: rawData && rawData.summary ? rawData.summary : ({ total: 0, working: 0, idle: 0, waiting: 0, headline: "Offline" })
  property var agents: rawData && rawData.agents ? rawData.agents : []
  property bool loading: false
  property string selectedFilter: "all" // "all" | "working" | "idle"
  property string lastFocusedPane: ""
  property string killError: ""
  // A Stop that signalled the agent but deliberately left its window open
  // (shared terminal, stale identity, skipped signal) is not a failure, but
  // it must not look like "the window disappeared" either.
  property string killNotice: ""

  // herdr-core status churns ('done' flips to idle as soon as the user looks),
  // so a conditional tab can vanish under the pointer: the list then showed
  // nothing with no chip highlighted.
  onSummaryChanged: {
    if (root.selectedFilter === "completed" && !(root.summary.completed > 0)) root.selectedFilter = "all"
    if (root.selectedFilter === "waiting" && !(root.summary.waiting > 0)) root.selectedFilter = "all"
  }

  readonly property var filteredAgents: {
    var list = root.agents || []
    if (root.selectedFilter === "working") {
      return list.filter(function(a) { return a.status === "working" })
    }
    if (root.selectedFilter === "completed") {
      return list.filter(function(a) { return a.status === "completed" || a.status === "done" })
    }
    if (root.selectedFilter === "waiting") {
      return list.filter(function(a) { return a.status === "waiting" })
    }
    if (root.selectedFilter === "idle") {
      return list.filter(function(a) { return a.status === "idle" || a.status === "error" })
    }
    return list
  }

  function alpha(c, a) { return Qt.rgba(c.r, c.g, c.b, a) }

  function scriptPath() {
    return Qt.resolvedUrl("agent_ctl.py").toString().replace(/^file:\/\//, "")
  }

  // Every collector launch goes through here. Two reasons, both security:
  //  - an ABSOLUTE interpreter, so the binary is not a PATH lookup (this
  //    collector now reads a credential);
  //  - `-I` (isolated), so PYTHONPATH / PYTHONSTARTUP / user-site cannot
  //    shadow json, ssl, http.client or urllib while the key is in memory.
  // agent_ctl.py imports stdlib only, so isolation costs it nothing.
  // NOT done here: dropping the inherited environment entirely. The collector
  // still runs hyprctl / orca / herdr by name, so removing PATH needs the
  // trusted-path resolvers; that residual is documented in the README.
  // The footer previously promised "Click card to focus · ✕ to terminate"
  // unconditionally, which is a lie on a peer card (no ✕ is rendered and the
  // click is a no-op), and the collector's per-peer failure reasons were never
  // read anywhere — the stderr collector discards stderr, so an unreachable peer
  // was indistinguishable from "no peer registered".
  function peerProblems() {
    var rows = (root.rawData && root.rawData.hermes_peers) || []
    var bad = 0
    for (var i = 0; i < rows.length; i++) {
      var row = rows[i]
      if (!row || row.reachable !== false) continue
      // A peer the collector never PROBED (over the per-tick budget) is not
      // unreachable — counting it showed a permanent, wrong "N remote peers
      // unreachable" for a fleet that was perfectly healthy. The collector
      // marks those state:"skipped"; the error prefix covers an older payload.
      if (row.state === "skipped") continue
      if (String(row.error || "").indexOf("skipped:") === 0) continue
      bad++
    }
    return bad
  }

  function footerHint() {
    if (root.killError) return "Terminate failed: " + root.killError
    if (root.killNotice) return root.killNotice
    // The Orca reader is bounded and reports different failures: why a READ
    // failed (orca_read_degraded), why the CLI was refused (orca_cli_refusal,
    // which hides terminal-only cards), and how many RECORDS it could not
    // represent (invalid/oversized/identity/cap). Say which, in the footer
    // vocabulary used for a failed peer.
    var orcaReason = String((root.rawData && root.rawData.orca_read_degraded) || "")
    var orcaCliReason = String((root.rawData && root.rawData.orca_cli_refusal) || "")
    var orcaSkipped = Number(root.rawData && root.rawData.orca_skipped_records) || 0
    var orcaCapped = Boolean(root.rawData && root.rawData.orca_skipped_capped)
    if (orcaReason) return "Orca read degraded: " + orcaReason
    if (orcaCliReason) return "Orca CLI refused: " + orcaCliReason
    if (orcaSkipped > 0) {
      if (orcaCapped) {
        return "at least " + orcaSkipped + " Orca records skipped · record count capped"
      }
      return orcaSkipped === 1
        ? "1 Orca record skipped · check the state DB"
        : orcaSkipped + " Orca records skipped · check the state DB"
    }
    var problems = root.peerProblems()
    if (problems > 0) {
      // Short enough to fit at the user's base-size 14: the longer wording
      // measured 356px against a ~347px residual and was silently elided,
      // losing the actionable half of the message.
      return problems === 1
        ? "1 peer unreachable · check its key or host"
        : problems + " peers unreachable · check their keys"
    }
    var list = root.agents || []
    if (list.length > 0) {
      // Derive the hint from BOTH flags and from which origin blocks control, so
      // it never contradicts the buttons actually rendered: a card can be
      // focusable but not killable, killable but not focusable, or neither.
      var focusable = false
      var controllable = false
      var blockedT3 = false
      var blockedRemote = false
      for (var i = 0; i < list.length; i++) {
        var a = list[i]
        if (!a || a.can_focus !== false) focusable = true
        if (!a || a.can_control !== false) controllable = true
        if (a && a.can_control === false) {
          var o = String(a.origin || "").toLowerCase()
          if (o === "t3") blockedT3 = true
          else if (o === "hermes_peer" || o === "herdr_remote") blockedRemote = true
        }
      }
      if (!focusable && !controllable) {
        // Everything on screen is inert. Say WHY, by origin: a windowless local
        // T3 server is not a remote session, and a local Hermes CLI server is
        // not remote either — only the genuinely remote origins are.
        if (blockedT3) return "T3 Code threads are managed in T3 Code"
        if (blockedRemote) return "Remote sessions are read-only"
        return "Cards are read-only"
      }
      if (!focusable) return "Click to view · ✕ to terminate"
      if (!controllable) return "Click card to focus"
      // Mixed set: some cards render ✕ and some do not, so do not promise it for
      // every card.
      if (blockedT3 || blockedRemote) return "Click card to focus · ✕ where available"
    }
    return "Click card to focus · ✕ to terminate"
  }

  function cliArgv(verb, extra) {
    var argv = ["/usr/bin/python3", "-I", root.scriptPath(), verb]
    if (extra) argv.push(extra)
    return argv
  }

  function fetchStatus() {
    if (!fetchProc.running) {
      root.loading = true
      fetchProc.running = true
    }
  }

  function focusPane(paneId) {
    if (!paneId) return
    var agent = root.agents.find(function(a) { return a.pane_id === paneId })
    if (agent && agent.can_focus === false) return
    root.lastFocusedPane = paneId
    focusProc.command = root.cliArgv("focus", paneId)
    focusProc.running = true
    root.close()
  }

  function killTarget(paneId) {
    if (!paneId) return
    root.killError = ""
    root.killNotice = ""
    killProc.command = root.cliArgv("kill", paneId)
    killProc.running = true
  }

  function launchAgent(agentName) {
    launchProc.command = root.cliArgv("launch", agentName || "")
    launchProc.running = true
    root.close()
  }

  // Periodic status poll: fast while the popup is open, slower while agents are
  // active in the background, and a 15 s floor when idle with the popup closed
  // so an idle widget spawns far fewer collector processes.
  Timer {
    interval: {
      if (root.opened) return 2000
      if (root.summary.working > 0 || root.summary.waiting > 0) return 5000
      return Math.max(15000, root.refreshIntervalSec * 1000)
    }
    running: true
    repeat: true
    triggeredOnStart: true
    onTriggered: root.fetchStatus()
  }
  // Live pulsing animation for working and waiting agents
  property real pulseOpacity: 1.0
  SequentialAnimation on pulseOpacity {
    running: (root.summary.working > 0 || root.summary.waiting > 0)
    loops: Animation.Infinite
    NumberAnimation { to: 0.35; duration: 750; easing.type: Easing.InOutQuad }
    NumberAnimation { to: 1.0; duration: 750; easing.type: Easing.InOutQuad }
  }

  // Background processes
  Process {
    id: fetchProc
    // The payload is bounded inside agent_ctl.py (dump_status_json: agent cap
    // plus a hard byte ceiling) rather than by `python3 … | head -c`, so the
    // collector itself is Quickshell's direct child. That matters for the stall
    // timer below: terminating the process only signals the direct child, and a
    // shell wrapper would leave the real collector running and leaked.
    // The Orca CLI is the child that could outlive a killed collector; it is
    // tied to this process, however: it runs in its own session, a failed call
    // (timeout, cap, non-zero exit) kills that whole group while this collector
    // is alive, and the CLI itself carries PR_SET_PDEATHSIG. Inside a status
    // tick the probe is also clamped to what is left of the collector's own
    // budget (agent_ctl.py: _TICK_WALL_BUDGET), so the stall timer below is
    // never what ends it. A clean poll kills nothing: whatever the runtime left
    // in the CLI's session is its own daemon. Helpers the CLI forks are covered
    // by the in-band group kill and, when the collector dies anyway, by the
    // orphan record the next probe reaps (PDEATHSIG is cleared for the children
    // of fork(), so it alone never reaches them).
    // The other external calls this status tick makes carry per-call wall-clock
    // budgets but no lifetime tie: their budgets are enforced by this collector,
    // so a tick this timer kills can leave one (an in-flight ssh) running.
    command: root.cliArgv("status")
    stdout: StdioCollector {
      waitForEnd: true
      onStreamFinished: {
        root.loading = false
        var output = text || ""
        if (output.length > 262144) {
          output = output.substring(0, 262144)
        }
        try {
          var data = JSON.parse(output)
          root.rawData = data
        } catch (e) {
          // ignore transient parse error
        }
      }
    }
    stderr: StdioCollector {
      waitForEnd: true
      onStreamFinished: root.loading = false
    }
  }

  // A collector tick that wedges (an unreadable or odd file in some agent's
  // session tree is the realistic case) must not leave the widget stuck on
  // "Loading…" forever: fetchStatus() no-ops while fetchProc.running, so a
  // Process that never exits can't be re-run. Give up on one that overstays,
  // exactly as the shell's own widgets do, and keep trying on the next tick.
  // This is a last-resort backstop, not a control loop of its own: the tick's
  // deadline lives in agent_ctl.py (_TICK_WALL_BUDGET, published once by
  // fetch_all_agents) and the Orca probe is clamped to what is left of it, so
  // this timer must never be what interrupts that probe's cleanup. A
  // multi-surface degraded tick (peer probes 4s, an SSH wave 2.5s per batch of
  // eight, herdr sockets ~1s each, plus a 1s detection read per Hermes pane and
  // 2.5s per remote machine with panes) can still reach this interval and lose
  // its reply: that costs a retry, and nothing is left behind — the CLI dies
  // with the killed collector (lifetime note above) and a helper it forked is
  // reaped by the next probe from the orphan record.
  // Keep this above _TICK_WALL_BUDGET: tests/test_orca_cli_bounds.py parses the
  // literal interval below and fails if the two files drift apart.
  Timer {
    id: fetchStallTimer
    interval: 18000
    running: fetchProc.running
    repeat: true
    onTriggered: {
      if (fetchProc.running) {
        fetchProc.running = false
        root.loading = false
      }
    }
  }

  Process {
    id: focusProc
    stdout: StdioCollector {
      waitForEnd: true
      onStreamFinished: {
        // A refused focus (no herdr-app on PATH, headless core) used to be
        // invisible: the popup closed and the click looked like a dead UI.
        try {
          var res = JSON.parse(text || "{}")
          root.killError = res.ok ? "" : String(res.error || "focus failed")
        } catch (e) {
          root.killError = "focus produced no usable reply"
        }
      }
    }
  }

  Process {
    id: killProc
    stdout: StdioCollector {
      waitForEnd: true
      onStreamFinished: {
        // kill_target reports a refused Herdr call or an unresolvable target as
        // ok:false, so a no-op terminate has to reach the footer rather than
        // look identical to a successful one.
        try {
          var res = JSON.parse(text || "{}")
          // The collector's status is authoritative even if a future reply
          // says ok:true: "skipped" / "gone" and signalled:false are not a
          // clean stop, so the footer must not fall back to its default hint.
          var notStopped = res.ok && (res.status === "skipped" || res.status === "gone"
                                      || res.signalled === false)
          root.killError = (res.ok && !notStopped)
            ? "" : String(res.error || (notStopped ? "process was not signalled"
                                                   : "terminate failed"))
          // The collector distinguishes signalled / skipped / gone and says
          // when it left the window open. Render that instead of implying a
          // clean stop when the selected process was not signalled.
          root.killNotice = (res.ok && !notStopped && res.window_closed === false
                             && res.window_close_skipped)
            ? "Stopped; window left open: " + String(res.window_close_skipped)
            : ""
        } catch (e) {
          root.killError = "terminate produced no usable reply"
          root.killNotice = ""
        }
        root.fetchStatus()
      }
    }
  }

  Process {
    id: launchProc
  }

  IpcHandler {
    enabled: true
    target: root.ipcTarget
    function open(): void { root.open() }
    function close(): void { root.close() }
    function toggle(): void { root.toggle() }
    function refresh(): void { root.fetchStatus() }
    function focus(paneId: string): void { root.focusPane(paneId) }
    function kill(paneId: string): void { root.killTarget(paneId) }
  }

  IpcHandler {
    enabled: true
    target: "agent-orchestr"
    function open(): void { root.open() }
    function close(): void { root.close() }
    function toggle(): void { root.toggle() }
    function refresh(): void { root.fetchStatus() }
    function focus(paneId: string): void { root.focusPane(paneId) }
    function kill(paneId: string): void { root.killTarget(paneId) }
  }

  // ------------------------------------------------------------- Bar Button (Icon Mode)
  BarIconButton {
    id: button
    anchors.fill: parent
    visible: !root.barShowsText
    bar: root.bar
    text: "󰚩" // nf-md-robot: glyph path follows theme + activeColor on shell 4.5
    tooltipText: Model.getTooltipText(root.summary)
    active: root.summary.working > 0 || root.summary.waiting > 0
    activeColor: root.summary.waiting > 0 ? root.warning : root.accent
    onPressed: function(buttonCode) {
      if (buttonCode === Qt.RightButton) {
        root.fetchStatus()
      } else if (buttonCode === Qt.MiddleButton && root.agents.length > 0) {
        root.focusPane(root.agents[0].pane_id)
      } else {
        root.toggle()
      }
    }

    // Active Badge on top of BarIconButton
    Rectangle {
      id: iconBadge
      visible: root.summary.working > 0 || root.summary.waiting > 0 || (root.showIdleInBar && root.summary.total > 0)
      anchors.top: parent.top
      anchors.right: parent.right
      anchors.topMargin: Style.space(2)
      anchors.rightMargin: Style.space(2)
      implicitWidth: badgeInnerRow.implicitWidth + Style.space(6)
      implicitHeight: Style.space(13)
      radius: Style.space(7)
      color: root.summary.waiting > 0 ? root.warning : (root.summary.working > 0 ? root.accent : root.alpha(root.barForeground, 0.2))

      RowLayout {
        id: badgeInnerRow
        anchors.centerIn: parent
        spacing: Style.space(2)

        Text {
          // The waiting mark rides on the count: a theme whose warning role
          // equals its accent (saule) would otherwise make a prompt look active.
          text: Model.barBadgeText(root.summary)
          textFormat: Text.PlainText
          font.family: root.fontFamily
          font.pixelSize: Style.space(8)
          font.bold: true
          color: (root.summary.working > 0 || root.summary.waiting > 0) ? Commons.Color.background : root.barForeground
        }
      }
    }
  }

  // ------------------------------------------------------------- Bar Button (Data / Status Mode)
  Item {
    id: dataButton
    anchors.fill: parent
    visible: root.barShowsText

    function triggerPress(buttonCode) {
      if (root.bar) root.bar.hideTooltip(dataButton)
      if (buttonCode === Qt.RightButton) {
        root.fetchStatus()
      } else if (buttonCode === Qt.MiddleButton && root.agents.length > 0) {
        root.focusPane(root.agents[0].pane_id)
      } else {
        root.toggle()
      }
    }

    implicitWidth: chipIcon.implicitWidth + chipLabel.implicitWidth + (chipBadge.visible ? chipBadge.implicitWidth + Style.space(4) : 0) + Style.space(18)
    implicitHeight: Math.max(chipIcon.implicitHeight, chipLabel.implicitHeight)

    RowLayout {
      anchors.centerIn: parent
      spacing: Style.space(6)

      Text {
        id: chipIcon
        text: ""
        textFormat: Text.PlainText
        font.family: root.fontFamily
        font.pixelSize: Style.font.body
        color: root.summary.waiting > 0 ? root.warning : (root.summary.working > 0 ? root.accent : root.barForeground)
      }

      Text {
        id: chipLabel
        text: Model.formatBarHeadline(root.summary, root.barDisplay, root.maxTaskLength, root.privacyHidePrompts)
        textFormat: Text.PlainText
        font.family: root.fontFamily
        font.pixelSize: Style.font.caption || Style.space(11)
        font.weight: (root.summary.working > 0 || root.summary.waiting > 0) ? Font.DemiBold : Font.Normal
        color: root.summary.waiting > 0 ? root.warning : (root.summary.working > 0 ? root.barForeground : root.barDim)
        elide: Text.ElideRight
        Layout.maximumWidth: Style.space(220)
      }

      Rectangle {
        id: chipBadge
        visible: root.summary.working > 0 || root.summary.waiting > 0
        implicitWidth: Style.space(6)
        implicitHeight: Style.space(6)
        radius: Style.space(3)
        color: root.summary.waiting > 0 ? root.warning : root.accent
        opacity: root.pulseOpacity
      }
    }

    MouseArea {
      id: dataMouse
      anchors.fill: parent
      acceptedButtons: Qt.LeftButton | Qt.RightButton | Qt.MiddleButton
      hoverEnabled: true
      onClicked: function(mouse) { dataButton.triggerPress(mouse.button) }
      onContainsMouseChanged: {
        if (!root.bar) return
        if (containsMouse) root.bar.showTooltip(dataButton, Model.getTooltipText(root.summary))
        else root.bar.hideTooltip(dataButton)
      }
      Component.onCompleted: if (root.bar && root.bar.registerClickTarget) root.bar.registerClickTarget(dataButton)
      Component.onDestruction: if (root.bar && root.bar.unregisterClickTarget) root.bar.unregisterClickTarget(dataButton)
    }
  }

  // ------------------------------------------------------------- Popup Panel
  PopupCard {
    id: popup
    anchorItem: root.barShowsText ? dataButton : button
    bar: root.bar
    owner: root
    open: root.opened
    contentWidth: Style.space(480)
    contentHeight: Style.space(680)

    ColumnLayout {
      anchors.fill: parent
      anchors.margins: Style.space(4)
      spacing: Style.space(12)

      // --------------------------------------------------------- Header Row
      RowLayout {
        Layout.fillWidth: true
        spacing: Style.space(14)

        Text {
          text: ""
          color: root.summary.waiting > 0 ? root.warning : (root.summary.working > 0 ? root.accent : root.foreground)
          textFormat: Text.PlainText
          font.family: root.fontFamily
          font.pixelSize: Style.space(32)
          Layout.alignment: Qt.AlignVCenter
        }

        ColumnLayout {
          Layout.fillWidth: true
          Layout.alignment: Qt.AlignVCenter
          spacing: Style.space(2)

          Text {
            text: "Agent Orchestrator"
            color: root.foreground
            textFormat: Text.PlainText
            font.family: root.fontFamily
            font.pixelSize: Style.font.title
            font.bold: true
          }

          Text {
            text: Model.originSummaryText(root.agents)
            textFormat: Text.PlainText
            color: root.dim
            font.family: root.fontFamily
            font.pixelSize: Style.font.caption
            elide: Text.ElideRight
            Layout.fillWidth: true
          }
        }

        // Refresh Button
        BorderSurface {
          implicitWidth: Style.space(32)
          implicitHeight: Style.space(32)
          radius: Style.cornerRadius
          color: refreshMouse.containsMouse ? Style.normalFillFor(root.foreground, root.accent) : "transparent"
          borderSpec: Border.controlSpec("normal", root.foreground, root.accent)
          Layout.alignment: Qt.AlignVCenter

          Text {
            anchors.centerIn: parent
            text: "󰑐"
            color: root.foreground
            textFormat: Text.PlainText
            font.family: root.fontFamily
            font.pixelSize: Style.space(14)
            rotation: root.loading ? 360 : 0
            Behavior on rotation { NumberAnimation { duration: 600; easing.type: Easing.InOutCubic } }
          }

          MouseArea {
            id: refreshMouse
            anchors.fill: parent
            hoverEnabled: true
            cursorShape: Qt.PointingHandCursor
            onClicked: root.fetchStatus()
          }
        }
      }

      // --------------------------------------------------------- Filter Tabs
      RowLayout {
        Layout.fillWidth: true
        spacing: Style.space(6)

        Repeater {
          model: {
            var tabs = [
              { id: "all", label: "All (" + (root.summary.total || 0) + ")" },
              { id: "working", label: "Active (" + (root.summary.working || 0) + ")" }
            ]
            if (root.summary.completed > 0) {
              tabs.push({ id: "completed", label: "Done (" + (root.summary.completed || 0) + ")" })
            }
            if (root.summary.waiting > 0) {
              tabs.push({ id: "waiting", label: "Prompt (" + (root.summary.waiting || 0) + ")" })
            }
            tabs.push({ id: "idle", label: "Idle (" + (root.summary.idle || 0) + ")" })
            return tabs
          }

          Rectangle {
            required property var modelData
            Layout.fillWidth: true
            implicitHeight: Style.space(26)
            radius: Style.space(13)
            color: {
              if (root.selectedFilter !== modelData.id) return root.alpha(root.foreground, 0.06)
              if (modelData.id === "completed") return root.alpha(root.completedColour, 0.2)
              if (modelData.id === "waiting") return root.alpha(root.warning, 0.2)
              return root.alpha(root.accent, 0.2)
            }
            border.width: 1
            border.color: {
              if (root.selectedFilter !== modelData.id) return "transparent"
              if (modelData.id === "completed") return root.completedColour
              if (modelData.id === "waiting") return root.warning
              return root.accent
            }

            Text {
              anchors.centerIn: parent
              text: modelData.label
              textFormat: Text.PlainText
              font.family: root.fontFamily
              font.pixelSize: Style.space(11)
              font.weight: root.selectedFilter === modelData.id ? Font.DemiBold : Font.Normal
              color: {
                if (root.selectedFilter !== modelData.id) return root.foreground
                // Same split as the status pill: the Done tab's fill and border
                // carry the state colour, its words stay in the foreground.
                if (modelData.id === "completed") return root.foreground
                if (modelData.id === "waiting") return root.warning
                return root.accent
              }
            }
            MouseArea {
              anchors.fill: parent
              cursorShape: Qt.PointingHandCursor
              onClicked: root.selectedFilter = modelData.id
            }
          }
        }
      }

      // --------------------------------------------------------- Agent Cards List
      ScrollView {
        Layout.fillWidth: true
        Layout.fillHeight: true
        clip: true
        ScrollBar.vertical.policy: ScrollBar.AsNeeded

        ListView {
          id: agentListView
          width: parent.width
          model: root.filteredAgents
          spacing: Style.space(8)
          boundsBehavior: Flickable.StopAtBounds

          delegate: Rectangle {
            required property var modelData
            required property int index

            width: agentListView.width - Style.space(4)
            implicitHeight: cardContent.implicitHeight + Style.space(16)
            radius: Style.cornerRadius

            color: {
              if (cardMouseArea.containsPress) return root.track
              if (cardMouseArea.containsMouse) return root.alpha(root.foreground, 0.1)
              if (modelData.status === "working") return root.alpha(root.accent, Model.statusCardAlpha("working"))
              if (modelData.status === "completed" || modelData.status === "done") return root.alpha(root.completedColour, Model.statusCardAlpha("completed"))
              if (modelData.status === "waiting") return root.alpha(root.warning, Model.statusCardAlpha("waiting"))
              return root.alpha(root.foreground, Model.statusCardAlpha("idle"))
            }
            border.width: (modelData.status === "working" || modelData.status === "waiting" || modelData.status === "completed" || modelData.status === "done") ? 1.5 : 1
            border.color: {
              if (modelData.status === "working") return root.alpha(root.accent, root.pulseOpacity * 0.8)
              if (modelData.status === "completed" || modelData.status === "done") return root.alpha(root.completedColour, 0.6)
              if (modelData.status === "waiting") return root.alpha(root.warning, root.pulseOpacity * 0.8)
              if (modelData.focused) return root.alpha(root.foreground, 0.3)
              return root.alpha(root.foreground, 0.08)
            }
            Behavior on color { ColorAnimation { duration: 120 } }

            // Click entire card to focus pane / window. This must stay declared
            // before cardContent: equal-z siblings are hit-tested in reverse
            // declaration order, so a trailing full-card MouseArea would cover
            // the header controls and swallow the terminate button's clicks and
            // hover instead of letting them through.
            MouseArea {
              id: cardMouseArea
              anchors.fill: parent
              cursorShape: modelData.can_focus === false ? Qt.ArrowCursor : Qt.PointingHandCursor
              hoverEnabled: true
              onClicked: if (modelData.can_focus !== false) root.focusPane(modelData.pane_id)
            }

            ColumnLayout {
              id: cardContent
              anchors.fill: parent
              anchors.margins: Style.space(10)
              spacing: Style.space(6)

              // Card Header: Brand Icon + Name + Origin Pill + Model + Status Badge + Terminate Button
              RowLayout {
                Layout.fillWidth: true
                spacing: Style.space(7)

                // Agent Brand SVG Mark
                Image {
                  source: Qt.resolvedUrl(Model.agentIconPath(modelData.agent))
                  sourceSize.width: Style.space(20)
                  sourceSize.height: Style.space(20)
                  Layout.preferredWidth: Style.space(20)
                  Layout.preferredHeight: Style.space(20)
                  fillMode: Image.PreserveAspectFit
                }

                // Agent Name
                Text {
                  text: modelData.agent_display || Model.agentDisplayName(modelData.agent)
                  textFormat: Text.PlainText
                  font.family: root.fontFamily
                  font.pixelSize: Style.font.body
                  font.bold: true
                  color: root.foreground
                  elide: Text.ElideRight
                  Layout.maximumWidth: Style.space(140)
                }

                // Origin Pill (Herdr vs Terminal vs Desktop). Identity is content:
                // the vendor hue lives in the brand mark beside it
                // (assets/icons/*.svg), so the pill itself takes the theme
                // foreground instead of repeating that colour as chrome.
                Rectangle {
                  // Capped + elided like the model chip below: a peer name is
                  // user-controlled (up to 64 chars upstream), and an uncapped
                  // pill pushed the status pill — the whole payload of a
                  // read-only card — outside the card's right edge.
                  implicitWidth: Math.min(originRow.implicitWidth + Style.space(8), Style.space(96))
                  implicitHeight: Style.space(16)
                  radius: Style.space(4)
                  color: root.alpha(root.foreground, 0.15)
                  border.width: 1
                  border.color: root.alpha(root.foreground, 0.4)

                  RowLayout {
                    id: originRow
                    anchors.centerIn: parent
                    spacing: Style.space(3)
                    Image {
                      visible: Boolean(Model.originIconPath(modelData.origin))
                      source: Model.originIconPath(modelData.origin) ? Qt.resolvedUrl(Model.originIconPath(modelData.origin)) : ""
                      sourceSize.width: Style.space(9)
                      sourceSize.height: Style.space(9)
                      fillMode: Image.PreserveAspectFit
                    }
                    Text {
                      visible: !Boolean(Model.originIconPath(modelData.origin)) && Boolean(Model.originIcon(modelData.origin))
                      text: Model.originIcon(modelData.origin)
                      textFormat: Text.PlainText
                      font.family: root.fontFamily
                      font.pixelSize: Style.space(8)
                      color: root.foreground
                    }
                    Text {
                      // A peer card carries its own badge ("PEER · <name>"); every
                      // other origin maps through the shared table.
                      text: modelData.origin_badge || Model.originBadgeText(modelData.origin)
                      textFormat: Text.PlainText
                      elide: Text.ElideRight
                      Layout.maximumWidth: Style.space(88)
                      font.family: root.fontFamily
                      font.pixelSize: Style.space(8)
                      font.bold: true
                      color: root.foreground
                    }
                  }
                }

                // Model Chip (if present)
                Rectangle {
                  visible: Boolean(modelData.model)
                  implicitWidth: Math.min(modelText.implicitWidth + Style.space(8), Style.space(120))
                  implicitHeight: Style.space(16)
                  radius: Style.space(4)
                  color: root.alpha(root.foreground, 0.1)

                  Text {
                    id: modelText
                    anchors.centerIn: parent
                    text: modelData.model || ""
                    textFormat: Text.PlainText
                    font.family: root.fontFamily
                    font.pixelSize: Style.space(9)
                    color: root.dim
                    elide: Text.ElideRight
                    width: Math.min(implicitWidth, Style.space(110))
                  }
                }

                Item { Layout.fillWidth: true }

                // Status Pill
                Rectangle {
                  implicitWidth: statusPillRow.implicitWidth + Style.space(8)
                  implicitHeight: Style.space(18)
                  radius: Style.space(9)
                  color: root.alpha(Model.statusColor(modelData.status, root), Model.statusPillAlpha())
                  border.width: 1
                  border.color: Model.statusColor(modelData.status, root)

                  RowLayout {
                    id: statusPillRow
                    anchors.centerIn: parent
                    spacing: Style.space(4)

                    Text {
                      // Shape per state, next to the words: on a theme whose
                      // roles collide two states share a colour, and this mark
                      // is what still separates them.
                      text: Model.statusMark(modelData.status)
                      textFormat: Text.PlainText
                      font.family: root.fontFamily
                      font.pixelSize: Style.space(8)
                      font.bold: true
                      color: Model.statusColor(modelData.status, root)
                      opacity: modelData.status === "working" ? root.pulseOpacity : 1.0
                    }

                    Text {
                      text: Model.statusBadgeText(modelData.status, modelData.waiting_kind)
                      textFormat: Text.PlainText
                      font.family: root.fontFamily
                      font.pixelSize: Style.space(9)
                      font.bold: true
                      color: Model.statusLabelColor(modelData.status, root)
                    }
                  }
                }

                // Terminate / Close Button (Replaces Focus button)
                // Hidden for read-only origins: remote Herdr panes and remote
                // Hermes peers (can_control === false, set by the collector).
                Rectangle {
                  implicitWidth: Style.space(22)
                  implicitHeight: Style.space(22)
                  visible: modelData.can_control !== false
                  radius: Style.space(6)
                  color: killMouse.containsMouse ? root.alpha(root.urgent, 0.35) : root.alpha(root.foreground, 0.08)
                  border.width: 1
                  border.color: killMouse.containsMouse ? root.urgent : "transparent"

                  Text {
                    anchors.centerIn: parent
                    text: "✕"
                    textFormat: Text.PlainText
                    font.family: root.fontFamily
                    font.pixelSize: Style.space(10)
                    font.bold: true
                    color: killMouse.containsMouse ? root.urgent : root.dim
                  }

                  MouseArea {
                    id: killMouse
                    anchors.fill: parent
                    hoverEnabled: true
                    cursorShape: modelData.can_control === false ? Qt.ArrowCursor : Qt.PointingHandCursor
                    onClicked: if (modelData.can_control !== false) root.killTarget(modelData.kill_id || modelData.pane_id)
                  }
                }
              }

              // Task Title
              Text {
                Layout.fillWidth: true
                text: root.privacyHidePrompts ? "Session details hidden" : (modelData.title || "Active agent session")
                textFormat: Text.PlainText
                font.family: root.fontFamily
                font.pixelSize: Style.font.caption
                font.weight: modelData.status === "working" ? Font.DemiBold : Font.Normal
                color: root.foreground
                wrapMode: Text.Wrap
                maximumLineCount: 2
                elide: Text.ElideRight
              }

              // Activity Detail (if running tool, prompt question, or concluding tail)
              Text {
                visible: !root.privacyHidePrompts && Boolean(modelData.detail) && modelData.detail !== modelData.title
                Layout.fillWidth: true
                text: modelData.detail || ""
                textFormat: Text.PlainText
                font.family: root.fontFamily
                font.pixelSize: Style.space(10)
                font.italic: modelData.status === "idle"
                color: {
                  if (modelData.status === "waiting") return root.warning
                  if (modelData.status === "working") return root.accent
                  return root.dim
                }
                font.weight: (modelData.status === "waiting" || modelData.status === "working") ? Font.DemiBold : Font.Normal
                wrapMode: Text.Wrap
                maximumLineCount: 3
                elide: Text.ElideRight
              }

              // Breadcrumbs / Location Metadata
              RowLayout {
                Layout.fillWidth: true
                spacing: Style.space(6)

                // Repo / Directory Pill
                Rectangle {
                  implicitWidth: Math.min(repoText.implicitWidth + Style.space(10), Style.space(140))
                  implicitHeight: Style.space(16)
                  radius: Style.space(4)
                  color: root.alpha(root.foreground, 0.08)

                  RowLayout {
                    id: repoText
                    anchors.centerIn: parent
                    spacing: Style.space(3)
                    Text {
                      text: "📁"
                      textFormat: Text.PlainText
                      font.pixelSize: Style.space(9)
                    }
                    Text {
                      text: modelData.repo || modelData.cwd || "~"
                      textFormat: Text.PlainText
                      font.family: root.fontFamily
                      font.pixelSize: Style.space(9)
                      color: root.foreground
                      elide: Text.ElideRight
                      Layout.maximumWidth: Style.space(110)
                    }
                  }
                }

                // Workspace & Tab Location. With privacyHidePrompts on, only the
                // workspace name is shown: tab and pane labels can carry the
                // task text too (Orca renames its tab to "<task> · <model>"), so
                // they are task text and must be hidden like the title.
                Text {
                  Layout.fillWidth: true
                  text: {
                    if (root.privacyHidePrompts) return modelData.workspace || ""
                    var parts = []
                    if (modelData.workspace) parts.push(modelData.workspace)
                    if (modelData.tab) parts.push(modelData.tab)
                    if (modelData.pane_label && modelData.pane_label !== modelData.tab) parts.push(modelData.pane_label)
                    return parts.join(" > ")
                  }
                  textFormat: Text.PlainText
                  font.family: root.fontFamily
                  font.pixelSize: Style.space(9)
                  color: root.dim
                  elide: Text.ElideRight
                }
              }
            }
          }
        }
      }

      // --------------------------------------------------------- Footer
      Rectangle {
        Layout.fillWidth: true
        implicitHeight: Style.space(28)
        radius: Style.cornerRadius
        color: root.alpha(root.foreground, 0.04)

        RowLayout {
          anchors.fill: parent
          anchors.leftMargin: Style.space(8)
          anchors.rightMargin: Style.space(8)

          // Socket / Service connection indicator
          RowLayout {
            spacing: Style.space(5)
            Rectangle {
              width: Style.space(6)
              height: Style.space(6)
              radius: Style.space(3)
              color: root.rawData.connected ? root.accent : root.muted
            }
            Text {
              text: (root.rawData.connected && root.rawData.orca_connected) ? "Herdr · Terminal · Orca Live"
                    : (root.rawData.connected) ? "Herdr + Terminal Live"
                    : (root.rawData.orca_connected) ? "Orca Scanner Active"
                    : "Standalone Scanner Active"
              textFormat: Text.PlainText
              font.family: root.fontFamily
              font.pixelSize: Style.space(9)
              color: root.dim
            }
          }

          Item { Layout.fillWidth: true }

          // Keyboard hint, or the reason the last terminate did nothing
          Text {
            text: root.footerHint()
            textFormat: Text.PlainText
            font.family: root.fontFamily
            font.pixelSize: Style.space(9)
            color: root.killError ? root.urgent : root.dim
            elide: Text.ElideRight
            Layout.maximumWidth: Style.space(300)
          }
        }
      }
    }
  }
}
