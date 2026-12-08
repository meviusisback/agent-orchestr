// Status colours and status cues, pinned per installed theme. Run by
// tests/test_model_status_colours.py (node), in the guest like every other test.
//
// Three things this file holds down:
//
//   * the finished pill's words clear 4.5:1 against the background they are
//     actually drawn on — the composited one (pill fill over card tint over the
//     theme surface), not the bare surface. Measuring the state colour against
//     the bare surface read 4.60:1 while the words sat at 2.99:1 on nord and
//     3.15:1 on saule, which is the finding this round answers;
//   * finished and idle stay at least DELTA_E_FLOOR apart in colour (CIE76; the
//     hue table this plugin used to carry treated dE 9.1 as a collision, so 10
//     is the smallest distance it already called "different");
//   * every state carries a non-colour cue (a shape and a word on the pill, a
//     mark on the bar badge), so a theme whose roles collide — saule sets
//     yellow == accent, shell defaults set accent == foreground — still tells
//     its states apart. A cue that disappears fails here.
//
// Every palette is a real one: the shell's own defaults from its Color.qml plus
// every installed theme's colors.toml. Nothing here is a chrome literal.

const assert = require("assert")
const fs = require("fs")
const path = require("path")
const os = require("os")

const CONTRAST_FLOOR = 4.5
const DELTA_E_FLOOR = 10

const ROOT = path.join(__dirname, "..")
const SHELL_COLOR = "/usr/share/omarchy/shell/Commons/Color.qml"
const THEME_ROOTS = [
  "/usr/share/omarchy/themes",
  path.join(os.homedir(), ".config", "omarchy", "themes")
]

const STATES = ["idle", "working", "waiting", "completed", "error", "unknown"]

// statusColor and friends only reach for Qt.rgba; QML's Qt object does not exist
// here.
const Qt = { rgba: (r, g, b, a) => ({ r, g, b, a }) }
const model = new Function("Qt", fs.readFileSync(path.join(ROOT, "Model.js"), "utf8")
  + "; return { statusColor, statusLabelColor, statusLabelBackground, statusCardAlpha,"
  + " statusPillAlpha, statusBadgeText, statusMark, barBadgeText }; ")(Qt)

function hexToColour(hex) {
  const n = parseInt(String(hex).replace("#", ""), 16)
  return { r: ((n >> 16) & 255) / 255, g: ((n >> 8) & 255) / 255, b: (n & 255) / 255, a: 1 }
}

function colourToHex(c) {
  const to = (v) => Math.round(Math.max(0, Math.min(1, v)) * 255).toString(16).padStart(2, "0")
  return "#" + to(c.r) + to(c.g) + to(c.b)
}

function channelLinear(c) {
  return c <= 0.04045 ? c / 12.92 : Math.pow((c + 0.055) / 1.055, 2.4)
}

function contrast(a, b) {
  const lum = (c) => 0.2126 * channelLinear(c.r) + 0.7152 * channelLinear(c.g) + 0.0722 * channelLinear(c.b)
  const la = lum(a)
  const lb = lum(b)
  return (Math.max(la, lb) + 0.05) / (Math.min(la, lb) + 0.05)
}

// CIE76 dE: sRGB -> XYZ (D65) -> Lab, then a plain Euclidean distance.
function lab(c) {
  const r = channelLinear(c.r)
  const g = channelLinear(c.g)
  const b = channelLinear(c.b)
  const X = 0.4124564 * r + 0.3575761 * g + 0.1804375 * b
  const Y = 0.2126729 * r + 0.7151522 * g + 0.0721750 * b
  const Z = 0.0193339 * r + 0.1191920 * g + 0.9503041 * b
  const f = (t) => t > Math.pow(6 / 29, 3) ? Math.cbrt(t) : t / (3 * Math.pow(6 / 29, 2)) + 4 / 29
  const fx = f(X / 0.95047)
  const fy = f(Y)
  const fz = f(Z / 1.08883)
  return [116 * fy - 16, 500 * (fx - fy), 200 * (fy - fz)]
}

function deltaE76(a, b) {
  const l1 = lab(a)
  const l2 = lab(b)
  return Math.sqrt(Math.pow(l1[0] - l2[0], 2) + Math.pow(l1[1] - l2[1], 2) + Math.pow(l1[2] - l2[2], 2))
}

function sameColour(a, b) {
  return colourToHex(a) === colourToHex(b)
}

function readKeys(file, keys) {
  const out = {}
  const raw = fs.readFileSync(file, "utf8")
  for (const key of keys) {
    const m = raw.match(new RegExp("^\\s*" + key + "\\s*=\\s*\"#?([0-9a-fA-F]{6})\"", "m"))
    if (m) out[key] = m[1]
  }
  return out
}

// colorRole mirrors Color.qml's loadColors(): the red/yellow Base24 aliases feed
// urgent/warning, accent falls back to the foreground when a theme has none.
function paletteFrom(keys) {
  const foreground = keys.foreground
  const background = keys.background
  if (!foreground || !background) return null
  return {
    foreground,
    background,
    accent: keys.accent || keys.color4 || foreground,
    urgent: keys.urgent || keys.red || keys.color1 || foreground,
    warning: keys.warning || keys.yellow || keys.color3 || foreground
  }
}

function loadThemes() {
  const themes = []
  if (fs.existsSync(SHELL_COLOR)) {
    const raw = fs.readFileSync(SHELL_COLOR, "utf8")
    const block = raw.match(/_paletteDefaults:\s*\(\{([\s\S]*?)\}\)/)
    if (block) {
      const keys = {}
      for (const key of ["foreground", "background", "accent", "urgent", "warning"]) {
        const m = block[1].match(new RegExp("\\b" + key + "\\s*:\\s*\"#([0-9a-fA-F]{6})\""))
        if (m) keys[key] = m[1]
      }
      const palette = paletteFrom(keys)
      if (palette) themes.push({ name: "shell defaults", palette })
    }
  }
  for (const root of THEME_ROOTS) {
    if (!fs.existsSync(root)) continue
    for (const entry of fs.readdirSync(root).sort()) {
      const colors = path.join(root, entry, "colors.toml")
      if (!fs.existsSync(colors)) continue
      const palette = paletteFrom(readKeys(colors, [
        "foreground", "background", "accent", "urgent", "warning",
        "color1", "color3", "color4", "red", "yellow", "muted"
      ]))
      if (palette) {
        const label = entry + (root.includes(path.join(os.homedir(), ".config")) ? " (user)" : "")
        themes.push({ name: label, palette })
      }
    }
  }
  return themes
}

function rolesFor(palette) {
  return {
    foreground: hexToColour(palette.foreground),
    background: hexToColour(palette.background),
    accent: hexToColour(palette.accent),
    urgent: hexToColour(palette.urgent),
    warning: hexToColour(palette.warning),
    surface: hexToColour(palette.background)
  }
}

// -- the cues ---------------------------------------------------------------
// A disappearing cue has to fail here, so this is asserted before any theme is
// looked at: every state needs its own shape and its own word.
const marks = {}
const words = {}
for (const state of STATES) {
  marks[state] = model.statusMark(state)
  words[state] = model.statusBadgeText(state, "")
}
const cueFailures = []
for (let i = 0; i < STATES.length; i++) {
  for (let j = i + 1; j < STATES.length; j++) {
    const a = STATES[i]
    const b = STATES[j]
    if (marks[a] === marks[b]) cueFailures.push("states " + a + " and " + b + " share the shape '" + marks[a] + "'")
    if (words[a] === words[b]) cueFailures.push("states " + a + " and " + b + " share the word '" + words[a] + "'")
  }
}

// The bar has space for a count only, so the waiting mark is its cue. Without
// it, a theme whose warning role equals its accent shows a prompt as active.
const workingBadge = model.barBadgeText({ total: 3, working: 2, waiting: 0 })
const waitingBadge = model.barBadgeText({ total: 3, working: 2, waiting: 1 })
if (workingBadge === waitingBadge) {
  cueFailures.push("bar badge shows '" + workingBadge + "' for both working and waiting")
}
if (waitingBadge.indexOf("?") < 0) {
  cueFailures.push("bar badge lost its waiting mark: '" + waitingBadge + "'")
}

// -- the themes -------------------------------------------------------------
const themes = loadThemes()
if (themes.length === 0) {
  console.error("no theme palettes found: looked in " + [SHELL_COLOR].concat(THEME_ROOTS).join(", "))
  process.exit(1)
}

const WIDTH = 24
function pad(s, n) { s = String(s); return s + " ".repeat(Math.max(0, n - s.length)) }

console.log(pad("theme", WIDTH) + pad("surface", 9) + pad("label on composite", 20)
  + pad("on surface", 12) + pad("dE(done,idle)", 14) + "state collision -> cue")
const failures = []
const collisions = []
let worst = { label: Infinity, labelTheme: null, delta: Infinity, deltaTheme: null, surface: Infinity }

for (const { name, palette } of themes) {
  const roles = rolesFor(palette)

  const completed = model.statusColor("completed", roles)
  const idle = model.statusColor("idle", roles)
  const label = model.statusLabelColor("completed", roles)
  const backdrop = model.statusLabelBackground("completed", roles)

  const labelRatio = contrast(label, backdrop)
  const surfaceRatio = contrast(label, roles.surface)
  const delta = deltaE76(completed, idle)

  if (labelRatio < worst.label) { worst.label = labelRatio; worst.labelTheme = name }
  if (surfaceRatio < worst.surface) worst.surface = surfaceRatio
  if (delta < worst.delta) { worst.delta = delta; worst.deltaTheme = name }

  const notes = []
  if (labelRatio < CONTRAST_FLOOR) {
    failures.push(name + ": finished label " + colourToHex(label) + " is " + labelRatio.toFixed(2)
      + ":1 on its composite " + colourToHex(backdrop) + " (floor " + CONTRAST_FLOOR + ":1)")
  }
  if (!sameColour(label, roles.foreground)) {
    failures.push(name + ": finished label " + colourToHex(label) + " is not the theme foreground "
      + colourToHex(roles.foreground))
  }
  if (!sameColour(idle, roles.foreground)) {
    failures.push(name + ": idle " + colourToHex(idle) + " is not the undimmed foreground "
      + colourToHex(roles.foreground))
  }
  if (delta < DELTA_E_FLOOR) {
    failures.push(name + ": completed " + colourToHex(completed) + " is dE " + delta.toFixed(2)
      + " from idle " + colourToHex(idle) + " (floor " + DELTA_E_FLOOR + ")")
  }

  // Every pair whose colours collide has to be told apart by the cue on the
  // pill. This is the check a removed mark turns red.
  const colours = {
    idle: idle,
    working: roles.accent,
    waiting: roles.warning,
    completed: completed,
    error: roles.urgent,
    unknown: idle
  }
  for (let i = 0; i < STATES.length; i++) {
    for (let j = i + 1; j < STATES.length; j++) {
      const a = STATES[i]
      const b = STATES[j]
      const d = deltaE76(colours[a], colours[b])
      if (d >= DELTA_E_FLOOR) continue
      const pairCue = marks[a] + " " + words[a] + " / " + marks[b] + " " + words[b]
      if (marks[a] === marks[b] && words[a] === words[b]) {
        failures.push(name + ": " + a + " and " + b + " share colour and cue (dE " + d.toFixed(2) + ")")
      } else {
        collisions.push(name + " " + a + "/" + b + " dE " + d.toFixed(2) + " -> " + pairCue)
        notes.push(a + "/" + b + " dE " + d.toFixed(2))
      }
    }
  }

  console.log(pad(name, WIDTH) + pad(colourToHex(roles.surface), 9)
    + pad(labelRatio.toFixed(2) + ":1", 20) + pad(surfaceRatio.toFixed(2) + ":1", 12)
    + pad(delta.toFixed(2), 14) + (notes.length ? notes.join(", ") : "none"))
}

console.log("")
console.log("themes checked: " + themes.length
  + " | worst label on composite: " + worst.label.toFixed(2) + ":1 (" + worst.labelTheme + ")"
  + " | worst label on surface: " + worst.surface.toFixed(2) + ":1"
  + " | worst dE(done,idle): " + worst.delta.toFixed(2) + " (" + worst.deltaTheme + ")")

if (collisions.length) {
  console.log("")
  console.log("state pairs whose colours collide, and the cue that separates each:")
  for (const c of collisions) console.log("  " + c)
}

if (cueFailures.length) {
  console.log("")
  console.error("FAILED cue checks:")
  for (const f of cueFailures) console.error("  " + f)
}

if (failures.length || cueFailures.length) {
  console.log("")
  console.error("FAILED on " + (failures.length + cueFailures.length) + " check(s):")
  for (const f of failures) console.error("  " + f)
  process.exit(1)
}

assert.ok(worst.label >= CONTRAST_FLOOR, "label contrast floor")
assert.ok(worst.delta >= DELTA_E_FLOOR, "state separation floor")
console.log("")
console.log("status colours separate and readable on every installed theme")
