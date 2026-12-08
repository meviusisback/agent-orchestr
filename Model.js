// Model.js - Helper functions for Agent Orchestrator QML UI.

// Status is meaning, so every colour here is a palette role from the caller: the
// theme's warning/urgent/accent, the undimmed foreground for the idle baseline,
// and — for a finished run — the dimmest foreground that still clears
// STATUS_DIM_TARGET against the surface it is drawn on. No literal lives here.

// WCAG 1.4.3 asks 4.5:1 of body text; the extra 0.1 is margin for the 8-bit
// rounding of the resolved colour. The target is the *floor*: a finished state
// may never sit below it, so the fade is solved per theme instead of being a
// fixed alpha — the same alpha that keeps 4.5:1 on a dark theme drops to ~3.9:1
// on catppuccin-latte and rose-pine, whose foreground only starts at 7.1-7.5:1.
var STATUS_DIM_TARGET = 4.6

function channelLuminance(c) {
  return c <= 0.04045 ? c / 12.92 : Math.pow((c + 0.055) / 1.055, 2.4)
}

function relativeLuminance(c) {
  return 0.2126 * channelLuminance(c.r) + 0.7152 * channelLuminance(c.g) + 0.0722 * channelLuminance(c.b)
}

function contrastRatio(a, b) {
  var la = relativeLuminance(a)
  var lb = relativeLuminance(b)
  return (Math.max(la, lb) + 0.05) / (Math.min(la, lb) + 0.05)
}

// `amount` 0 keeps the colour, 1 lands on the surface.
function fadeToward(colour, surface, amount) {
  return {
    r: colour.r + (surface.r - colour.r) * amount,
    g: colour.g + (surface.g - colour.g) * amount,
    b: colour.b + (surface.b - colour.b) * amount
  }
}

// The dimmest fade of `foreground` toward `surface` that still clears `target`.
// Contrast falls as `amount` rises, so the largest feasible fade is the boundary
// found here; returning a solid colour keeps every alpha a caller derives from
// it (pill fill, card fill, card border) meaningful.
function dimmestToContrast(foreground, surface, target) {
  var lo = 0
  var hi = 1
  for (var i = 0; i < 40; i++) {
    var mid = (lo + hi) / 2
    if (contrastRatio(fadeToward(foreground, surface, mid), surface) >= target) lo = mid
    else hi = mid
  }
  return fadeToward(foreground, surface, lo)
}

// Fill alphas the pill and the card draw the state colour at. One source: the
// contrast test rebuilds the exact composite the label sits on from these, so a
// fill change cannot silently move the text below its floor.
var STATUS_PILL_ALPHA = 0.2

function statusPillAlpha() {
  return STATUS_PILL_ALPHA
}

function statusCardAlpha(status) {
  var s = String(status || "").toLowerCase()
  if (s === "waiting" || s === "prompt" || s === "input") return 0.1
  if (s === "working" || s === "busy" || s === "running") return 0.08
  if (s === "completed" || s === "done") return 0.08
  return 0.04
}

// The background the pill's label is actually drawn on: the state colour at
// STATUS_PILL_ALPHA over the card's tint over the surface. The test measures the
// label against exactly this, not against the bare surface.
function statusLabelBackground(status, palette) {
  var colour = statusColor(status, palette)
  var card = fadeToward(colour, palette.surface, 1 - statusCardAlpha(status))
  return fadeToward(colour, card, 1 - STATUS_PILL_ALPHA)
}

// The words on a pill. The state colour carries the state on the pill's fill and
// border; a finished run's words are the theme foreground, the one value that is
// measured against that composite. The dim grey set as its own label measured
// 2.99:1 on nord and 3.15:1 on saule, which is the finding this split answers.
function statusLabelColor(status, palette) {
  var s = String(status || "").toLowerCase()
  if (s === "completed" || s === "done") return palette.foreground
  return statusColor(status, palette)
}

// A shape per state, on the pill next to its words: on a theme whose roles
// collide (saule sets yellow == accent) two states share a colour, so the mark
// and the word are what tell them apart. idle and unknown resolve to the same
// colour everywhere, so they need different shapes as well as different words.
function statusMark(status) {
  var s = String(status || "").toLowerCase()
  if (s === "completed" || s === "done") return "✓"
  if (s === "working" || s === "busy" || s === "running") return "●"
  if (s === "waiting" || s === "prompt" || s === "input") return "?"
  if (s === "error" || s === "failed") return "!"
  if (s === "idle") return "·"
  return "○"
}

// The bar badge has room for a count and nothing else, so a state that is
// waiting on a human carries a mark of its own. Colours alone cannot do it: on
// a theme whose warning role equals its accent (saule) the count would read as
// "working".
function barBadgeText(summary) {
  var s = summary || {}
  var waiting = Number(s.waiting) || 0
  var working = Number(s.working) || 0
  var total = Number(s.total) || 0
  var count = waiting > 0 ? waiting : (working > 0 ? working : total)
  return count + (waiting > 0 ? "?" : "")
}

// The bar badge has room for a count and nothing else, so a state that is
// waiting on a human carries a mark of its own. Colours alone cannot do it: on
// a theme whose warning role equals its accent (saule) the count would read as
// "working".
function barBadgeText(summary) {
  var s = summary || {}
  var waiting = Number(s.waiting) || 0
  var working = Number(s.working) || 0
  var total = Number(s.total) || 0
  var count = waiting > 0 ? waiting : (working > 0 ? working : total)
  return count + (waiting > 0 ? "?" : "")
}

function statusColor(status, palette) {
  var s = String(status || "").toLowerCase()
  if (s === "completed" || s === "done") {
    var dim = dimmestToContrast(palette.foreground, palette.surface, STATUS_DIM_TARGET)
    return Qt.rgba(dim.r, dim.g, dim.b, 1)
  }
  if (s === "working" || s === "busy" || s === "running") {
    return palette.accent
  }
  if (s === "waiting" || s === "prompt" || s === "input") {
    return palette.warning
  }
  if (s === "error" || s === "failed") {
    return palette.urgent
  }
  // Idle is the undimmed baseline, not another dimmed state: a run that is doing
  // nothing is the reference every other state is read against. Dimming it made
  // it collide with the finished grey, which is the bug this mapping exists to
  // keep out.
  return palette.foreground
}

function statusBadgeText(status, waitingKind) {
  var s = String(status || "").toLowerCase()
  if (s === "completed" || s === "done") return "DONE"
  if (s === "working") return "ACTIVE"
  if (s === "waiting") {
    // Waiting on an approval is not the same affordance as a question.
    return String(waitingKind || "").toLowerCase() === "approval" ? "APPROVAL" : "PROMPT"
  }
  if (s === "error") return "ERROR"
  if (s === "unknown") return "UNKNOWN"
  return "IDLE"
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
  // Pi is its own card label and must never inherit the OMP label.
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
  // Pi has its own mark; no card may render Pi with the OMP logo.
  if (a === "pi") return "assets/icons/pi.svg"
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
