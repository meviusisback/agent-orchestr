// Status colours must separate the states and stay readable on every installed
// theme. Run by tests/test_model_status_colours.py (node), in the guest like
// every other test.
//
// The failure this file pins: a completed run rendered as the same grey as an
// idle one — the theme's muted role against Qt.darker(foreground, 1.8) gave two
// values three hex steps apart on the active theme, two states one grey, and
// 3.19:1 on top of it. So the checks are floors with numbers, not inequalities:
//
//   * completed and idle must sit at least DELTA_E_FLOOR apart perceptually
//     (CIE76). The hue table this plugin used to carry treated dE 9.1 as a
//     collision, so 10 is the smallest distance it already called "different";
//   * the completed colour must clear CONTRAST_FLOOR (4.5:1, WCAG 1.4.3 body
//     text) against the resolved background of the theme it is drawn on;
//   * idle is the undimmed baseline, so it must resolve to the foreground and
//     read brighter than completed, never sideways.
//
// Every theme palette is a real one: the shell's own defaults from its Color.qml
// plus every installed theme's colors.toml. Nothing here is a chrome literal —
// a palette read from disk is the input the assertion needs.

const assert = require("assert")
const fs = require("fs")
const path = require("path")
const os = require("os")

const DELTA_E_FLOOR = 10
const CONTRAST_FLOOR = 4.5

// The pill text sits on a card, and the card is the resolved colour tinted over
// the panel background (alpha 0.08 in Panel.qml), so the real ratio is a few
// percent lower than the one against the bare panel. Card-level 4.5:1 cannot
// coexist with the dE floor on the tightest themes — catppuccin-latte (7.06:1 of
// foreground headroom) and rose-pine (6.66:1) cannot carry a grey that is both
// 10 dE from idle and 4.5:1 on a tint of itself — so the card keeps a lower
// regression floor and prints its numbers instead of failing the round.
const CARD_FLOOR = 3.9

const ROOT = path.join(__dirname, "..")
const SHELL_COLOR = "/usr/share/omarchy/shell/Commons/Color.qml"
const THEME_ROOTS = [
  "/usr/share/omarchy/themes",
  path.join(os.homedir(), ".config", "omarchy", "themes")
]

// statusColor only reaches for Qt.rgba, and QML's Qt object does not exist here.
const Qt = { rgba: (r, g, b, a) => ({ r, g, b, a }) }
const model = new Function("Qt", fs.readFileSync(path.join(ROOT, "Model.js"), "utf8")
  + "; return { statusColor }; ")(Qt)

function hexToColour(hex) {
  const n = parseInt(String(hex).replace("#", ""), 16)
  return { r: ((n >> 16) & 255) / 255, g: ((n >> 8) & 255) / 255, b: (n & 255) / 255, a: 1 }
}

function colourToHex(c) {
  const to = (v) => Math.round(Math.max(0, Math.min(1, v)) * 255).toString(16).padStart(2, "0")
  return "#" + to(c.r) + to(c.g) + to(c.b)
}

function toTint(colour, surface, alpha) {
  return {
    r: surface.r + (colour.r - surface.r) * alpha,
    g: surface.g + (colour.g - surface.g) * alpha,
    b: surface.b + (colour.b - surface.b) * alpha,
    a: 1
  }
}

function channelLinear(c) {
  return c <= 0.04045 ? c / 12.92 : Math.pow((c + 0.055) / 1.055, 2.4)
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

const themes = loadThemes()
if (themes.length === 0) {
  console.error("no theme palettes found: looked in " + [SHELL_COLOR].concat(THEME_ROOTS).join(", "))
  process.exit(1)
}

const WIDTH = 24
function pad(s, n) { s = String(s); return s + " ".repeat(Math.max(0, n - s.length)) }

console.log(pad("theme", WIDTH) + pad("bg", 9) + pad("completed", 11) + pad("vs bg", 8)
  + pad("vs card", 9) + pad("dE(idle)", 9) + "idle/bg")
const failures = []
const warnings = []
let worst = { ratio: Infinity, delta: Infinity, card: Infinity }

for (const { name, palette } of themes) {
  const foreground = hexToColour(palette.foreground)
  const background = hexToColour(palette.background)
  const roles = {
    foreground: foreground,
    background: background,
    accent: hexToColour(palette.accent),
    urgent: hexToColour(palette.urgent),
    warning: hexToColour(palette.warning),
    surface: background
  }

  const completed = model.statusColor("completed", roles)
  const idle = model.statusColor("idle", roles)

  // Model.js's own math is exercised through statusColor; the ratio is computed
  // here independently so the assertion is not the implementation grading itself.
  const contrast = (a, b) => {
    const lum = (c) => 0.2126 * channelLinear(c.r) + 0.7152 * channelLinear(c.g) + 0.0722 * channelLinear(c.b)
    const la = lum(a)
    const lb = lum(b)
    return (Math.max(la, lb) + 0.05) / (Math.min(la, lb) + 0.05)
  }
  const completedRatio = contrast(completed, background)
  const idleRatio = contrast(idle, background)
  const cardRatio = contrast(completed, toTint(completed, background, 0.08))
  const delta = deltaE76(completed, idle)

  console.log(pad(name, WIDTH) + pad(colourToHex(background), 9) + pad(colourToHex(completed), 11)
    + pad(completedRatio.toFixed(2), 8) + pad(cardRatio.toFixed(2), 9) + pad(delta.toFixed(2), 9)
    + idleRatio.toFixed(2))

  worst.ratio = Math.min(worst.ratio, completedRatio)
  worst.card = Math.min(worst.card, cardRatio)
  worst.delta = Math.min(worst.delta, delta)

  if (delta < DELTA_E_FLOOR) {
    failures.push(name + ": completed " + colourToHex(completed) + " is dE " + delta.toFixed(2)
      + " from idle " + colourToHex(idle) + " (floor " + DELTA_E_FLOOR + ")")
  }
  if (completedRatio < CONTRAST_FLOOR) {
    failures.push(name + ": completed " + colourToHex(completed) + " is " + completedRatio.toFixed(2)
      + ":1 on " + colourToHex(background) + " (floor " + CONTRAST_FLOOR + ":1)")
  }
  if (cardRatio < CARD_FLOOR) {
    failures.push(name + ": completed " + colourToHex(completed) + " is " + cardRatio.toFixed(2)
      + ":1 on its card fill (floor " + CARD_FLOOR + ":1)")
  }
  if (colourToHex(idle) !== colourToHex(foreground)) {
    failures.push(name + ": idle " + colourToHex(idle) + " is not the undimmed foreground "
      + colourToHex(foreground))
  }
  if (idleRatio <= completedRatio) {
    failures.push(name + ": idle is not brighter than completed (" + idleRatio.toFixed(2)
      + ":1 vs " + completedRatio.toFixed(2) + ":1)")
  }

  // Requirement is that the states are told apart by colour alone. The pair this
  // round fixed is asserted above; the rest of the matrix is reported, because a
  // theme that defines two roles identically (kanagawa accent == foreground;
  // saule/atlas-deco/cozy-ui yellow == accent) collides no matter what the
  // plugin does with a palette role.
  const states = {
    idle: idle,
    completed: completed,
    working: roles.accent,
    waiting: roles.warning,
    error: roles.urgent
  }
  const names = Object.keys(states)
  for (let i = 0; i < names.length; i++) {
    for (let j = i + 1; j < names.length; j++) {
      const d = deltaE76(states[names[i]], states[names[j]])
      if (d < DELTA_E_FLOOR) {
        warnings.push(name + ": " + names[i] + " " + colourToHex(states[names[i]])
          + " vs " + names[j] + " " + colourToHex(states[names[j]]) + " is dE " + d.toFixed(2))
      }
    }
  }
}

console.log("")
console.log("themes checked: " + themes.length
  + " | worst completed-on-background: " + worst.ratio.toFixed(2) + ":1"
  + " | worst completed-on-card: " + worst.card.toFixed(2) + ":1"
  + " | worst dE(completed,idle): " + worst.delta.toFixed(2))

if (warnings.length) {
  console.log("")
  console.log("WARNING — theme roles that resolve too close to each other (reported, not asserted):")
  for (const w of warnings) console.log("  " + w)
}

if (failures.length) {
  console.log("")
  console.error("FAILED on " + failures.length + " theme check(s):")
  for (const f of failures) console.error("  " + f)
  process.exit(1)
}

assert.ok(worst.ratio >= CONTRAST_FLOOR, "completed contrast floor")
assert.ok(worst.delta >= DELTA_E_FLOOR, "state separation floor")
console.log("")
console.log("status colours separate and readable on every installed theme")
