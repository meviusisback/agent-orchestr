// Model.js - Helper functions for Agent Orchestrator QML UI.

function statusColor(status, fg, accent, urgent) {
  var s = String(status || "").toLowerCase()
  if (s === "completed" || s === "done") {
    return "#10B981"
  }
  if (s === "working" || s === "busy" || s === "running") {
    return accent || "#38BDF8"
  }
  if (s === "waiting" || s === "prompt" || s === "input") {
    return "#F59E0B"
  }
  if (s === "error" || s === "failed") {
    return urgent || "#EF4444"
  }
  return Qt.darker(fg || "#FFFFFF", 1.8)
}

function statusBadgeText(status, waitingKind) {
  var s = String(status || "").toLowerCase()
  if (s === "completed" || s === "done") return "DONE ✓"
  if (s === "working") return "ACTIVE"
  if (s === "waiting") {
    // Waiting on an approval is not the same affordance as a question.
    return String(waitingKind || "").toLowerCase() === "approval" ? "APPROVAL" : "PROMPT"
  }
  if (s === "error") return "ERROR"
  if (s === "unknown") return "UNKNOWN"
  return "IDLE"
}

function originColor(origin) {
  var o = String(origin || "").toLowerCase()
  if (o === "orca") return "#22D3EE"
  if (o === "t3") return "#818CF8"
  if (o === "herdr_remote") return "#F97316"
  // Lime, not the teal #34D399: that sat CIELAB dE 9.1 from the DONE green
  // #10B981, so a completed peer card was green in four places at once. This is
  // the widest separation of every candidate (min dE 58.6 across all origins).
  if (o === "hermes_peer") return "#A3E635"
  if (o.indexOf("desktop") >= 0) return "#F59E0B"
  if (o === "terminal") return "#38BDF8"
  return "#A855F7"
}

function originBadgeText(origin) {
  var o = String(origin || "").toLowerCase()
  if (o === "orca") return "ORCA"
  if (o === "t3") return "T3 CODE"
  if (o === "herdr_remote") return "HERDR · REMOTE"
  if (o === "hermes_peer") return "PEER"
  if (o === "herdr_desktop") return "HERDR · GUI"
  if (o === "desktop") return "DESKTOP APP"
  if (o === "process") return "HERMES CLI"
  if (o === "terminal") return "TERMINAL"
  if (o === "herdr") return "HERDR"
  return String(origin || "AGENT").toUpperCase()
}

function originIcon(origin) {
  // Return "" so the panel falls back to the SVG brand mark (originIconPath)
  // instead of a possibly-missing font glyph.
  var o = String(origin || "").toLowerCase()
  if (o === "orca") return ""
  if (o === "hermes_peer") return ""  // the agent icon already renders hermes.svg
  if (o === "t3") return ""           // dedicated assets/icons/t3.svg, not the desktop glyph
  if (o.indexOf("desktop") >= 0) return "󰨇"
  if (o === "terminal") return ""
  return "󰘦"
}

function originIconPath(origin) {
  var o = String(origin || "").toLowerCase()
  if (o === "orca") return "assets/icons/orca.svg"
  if (o === "t3") return "assets/icons/t3.svg"
  return ""
}

function originSummaryText(agents) {
  var list = agents || []
  if (list.length === 0) return "No active agent instances"

  var herdrCount = 0
  var terminalCount = 0
  var desktopCount = 0
  var cliCount = 0
  var unknownCount = 0
  var orcaCount = 0
  var t3Count = 0
  var peerCount = 0

  for (var i = 0; i < list.length; i++) {
    var a = list[i]
    var o = String(a.origin || "").toLowerCase()
    if (o === "orca") {
      orcaCount++
    } else if (o === "t3") {
      t3Count++
    } else if (o === "desktop") {
      desktopCount++
    } else if (o === "terminal") {
      terminalCount++
    } else if (o === "hermes_peer") {
      peerCount++
    } else if (o === "herdr_remote") {
      herdrCount++
    } else if (o === "process") {
      cliCount++
    } else if (o === "herdr" || o === "herdr_desktop") {
      herdrCount++
    } else {
      unknownCount++
    }
  }

  var parts = []
  if (herdrCount > 0) {
    parts.push(herdrCount + " on Herdr")
  }
  if (t3Count > 0) {
    parts.push(t3Count + " on T3 Code")
  }
  if (peerCount > 0) {
    parts.push(peerCount + (peerCount === 1 ? " on a peer" : " on peers"))
  }
  if (terminalCount > 0) {
    parts.push(terminalCount + (terminalCount === 1 ? " on terminal" : " on terminals"))
  }
  if (cliCount > 0) {
    parts.push(cliCount + (cliCount === 1 ? " Hermes CLI" : " Hermes CLI instances"))
  }
  if (unknownCount > 0) {
    parts.push(unknownCount + (unknownCount === 1 ? " unknown" : " unknown agents"))
  }
  if (orcaCount > 0) {
    parts.push(orcaCount + (orcaCount === 1 ? " on Orca" : " on Orca"))
  }
  if (desktopCount > 0) {
    parts.push(desktopCount + (desktopCount === 1 ? " desktop app" : " desktop apps"))
  }

  return parts.join(" · ")
}

function agentDisplayName(agent) {
  var a = String(agent || "").toLowerCase()
  // Pi is its own card label; only the brand icon is shared with OMP.
  if (a === "omp") return "OMP"
  if (a === "pi") return "Pi"
  if (a === "herdr") return "Herdr"
  if (a === "hermes") return "Hermes"
  if (a === "claude") return "Claude"
  if (a === "codex") return "Codex"
  if (a === "opencode") return "OpenCode"
  if (a === "grok") return "Grok"
  return a ? a.charAt(0).toUpperCase() + a.slice(1) : "Agent"
}

function agentIconPath(agent) {
  var a = String(agent || "").toLowerCase()
  // Pi shares the OMP mark by design; the Pi label distinguishes the card.
  if (a === "pi") return "assets/icons/omp.svg"
  var known = ["omp", "hermes", "herdr", "claude", "codex", "opencode", "grok"]
  if (known.indexOf(a) >= 0) {
    return "assets/icons/" + a + ".svg"
  }
  return "assets/icons/generic.svg"
}

function truncateText(text, maxLen) {
  if (!text) return ""
  var str = String(text).trim()
  var limit = Number(maxLen) || 45
  if (str.length <= limit) return str
  return str.slice(0, limit - 1).trim() + "…"
}

function formatBarHeadline(summary, displayMode, maxLen, hideTask) {
  if (!summary) return "Agents"
  var total = Number(summary.total) || 0
  var working = Number(summary.working) || 0
  var waiting = Number(summary.waiting) || 0
  var completed = Number(summary.completed) || 0
  // hideTask (privacyHidePrompts): the headline string is agent-supplied task
  // text, so it is never rendered when the user asked for prompts to be hidden —
  // falls through to the counts-only form below.
  var mode = hideTask ? "compact" : String(displayMode || "Icon").toLowerCase()

  if (mode === "compact") {
    if (waiting > 0) return total + " ag · " + waiting + " prompt"
    if (working > 0) return total + " ag · " + working + " busy"
    if (completed > 0) return total + " ag · " + completed + " done"
    return total + " agents"
  }

  if (mode === "status") {
    if (summary.headline && (working > 0 || waiting > 0 || completed > 0)) {
      return truncateText(summary.headline, maxLen || 40)
    }
    if (total > 0) return total + " agents idle"
    return "Agents idle"
  }

  return ""
}

function getTooltipText(summary) {
  // SECURITY CONTRACT: tooltip strings are rendered by the host bar (textFormat
  // outside this plugin's control), so this must stay numeric-coerced fields and
  // fixed literals only — never route raw agent-controlled JSON strings (e.g.
  // summary.headline, labels) into the returned text.
  if (!summary) return "Agent Orchestrator"
  var total = Number(summary.total) || 0
  var working = Number(summary.working) || 0
  var completed = Number(summary.completed) || 0
  var idle = Number(summary.idle) || 0
  var waiting = Number(summary.waiting) || 0
  var unknown = Number(summary.unknown) || 0

  if (total === 0) return "Agent Orchestrator: No active agents"
  var parts = []
  if (working > 0) parts.push(working + " working")
  if (waiting > 0) parts.push(waiting + " awaiting input")
  if (completed > 0) parts.push(completed + " completed")
  if (unknown > 0) parts.push(unknown + " unknown")
  if (idle > 0) parts.push(idle + " idle")
  return "Agent Orchestrator · " + parts.join(", ") + " (" + total + " total)"
}
