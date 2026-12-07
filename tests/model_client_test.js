// JS-level assertions for the client fallback used when a card omits
// agent_display. Run by tests/test_pi_standalone.py.
const assert = require("assert")
const fs = require("fs")
const path = require("path")

const source = fs.readFileSync(path.join(__dirname, "..", "Model.js"), "utf8")
const model = new Function(source + "; return { agentDisplayName, agentIconPath };")()
assert.strictEqual(model.agentDisplayName("pi"), "Pi")
assert.strictEqual(model.agentDisplayName("omp"), "OMP")
assert.strictEqual(model.agentIconPath("pi"), "assets/icons/pi.svg")
assert.strictEqual(model.agentIconPath("omp"), "assets/icons/omp.svg")
assert.notStrictEqual(model.agentIconPath("pi"), model.agentIconPath("omp"))
console.log("model client labels and icons agree")
