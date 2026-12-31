// The tests of the screen, through the test app of the library: no terminal is needed.
// Run them with: node --test
import assert from "node:assert/strict"
import { test } from "node:test"
import { createTestApp } from "tui"
import { KEYS, type Matrix, STATE_MEANING } from "./logic.ts"
import { good, listEngine, loadFixture, setupScreen } from "./helpers.test.ts"
import { theme } from "./theme.ts"
import { createKeys, createView, LAYOUT } from "./view.ts"

const fixture = loadFixture()

async function setup(matrix: Matrix = fixture.checked, columns: number = LAYOUT.minColumns, rows: number = LAYOUT.minRows) {
  const { engine } = listEngine([good({ ...matrix, checked: false }), good(matrix)])
  const { screen, calls } = setupScreen(engine)
  const keys = createKeys(screen)
  const app = createTestApp({ columns, rows, theme, view: createView(screen, keys), keys: keys.app })
  await screen.start()
  app.frame.redraw()
  app.settle()
  const shows = (part: string) => assert.ok(app.find(part), "the screen does not show: " + part + "\n" + app.screen().join("\n"))
  const hides = (part: string) => assert.equal(app.find(part), null, "the screen shows: " + part + "\n" + app.screen().join("\n"))
  return { app, screen, calls, shows, hides }
}

/** A matrix with many endpoints, each with a long name. */
function dense(count: number): Matrix {
  const base = fixture.checked
  const endpoints = Array.from({ length: count }, (_, index) => ({
    ...base.endpoints[0],
    name: "endpoint-with-a-very-long-name-" + index,
  })).flatMap((endpoint) => (endpoint.apis === undefined ? [] : [endpoint as Matrix["endpoints"][number]]))
  const pairs = base.harnesses.flatMap((harness) =>
    endpoints.map((endpoint) => ({ ...base.pairs[0], harness: harness.name, endpoint: endpoint.name }) as Matrix["pairs"][number]),
  )
  return { ...base, endpoints, pairs }
}

test("at 80 x 24 the screen shows each harness, each endpoint and the state of each", async () => {
  const { shows } = await setup()
  for (const harness of fixture.checked.harnesses) {
    shows(harness.name)
  }
  for (const endpoint of fixture.checked.endpoints) {
    shows(endpoint.name)
  }
  shows("✓ servers asked at 14:42:10")
  shows("4 harnesses · 3 endpoints · ✓ 2 ready · ⚠ 4 blocked · ✗ 6 refused")
  shows("✓ found")
  shows("✗ missing")
  shows("⚠ no answer")
  shows("✓ answers")
  shows("arrows or hjkl move · enter detail · r ask again · ? help · q quit")
})

test("a state has a mark and a word, not only a colour", async () => {
  const { app } = await setup()
  for (const label of ["✓ ready", "⚠ blocked", "✗ refused", "✗ missing"]) {
    const at = app.find(label)
    assert.ok(at, label)
    assert.equal(app.cell(at.x, at.y).text, label[0])
  }
})

test("the selected cell is drawn inverse, and the detail names its pair", async () => {
  const { app, shows } = await setup()
  shows("codex on hosted")
  const first = app.find("✗ refused")
  assert.ok(first)
  assert.equal(app.cell(first.x, first.y).inverse, true, "the first cell is the selection at the start")
  app.press("down")
  app.press("right")
  app.press("right")
  shows("claude on ollama")
  shows("anthropic-messages")
  shows("run: cairn invoke claude --endpoint ollama --prompt TEXT")
  assert.equal(app.cell(first.x, first.y).inverse, false, "the selection left the first cell")
})

test("h, j, k and l move as the arrows do", async () => {
  const { app, shows } = await setup()
  app.type("jll")
  shows("claude on ollama")
  app.type("kh")
  shows("codex on muse")
})

test("the reason of a blocked pair and the hint of its endpoint are on the screen in full", async () => {
  const { app, shows } = await setup()
  app.press("down")
  app.press("right")
  shows("claude on muse")
  shows("⚠ no answer at http://localhost:8080 ([Errno 61] Connection refused)")
  shows("hint: open the tunnel to the model server, then start it")
})

test("with no endpoint the screen says how to add one, and still shows each CLI", async () => {
  const { shows } = await setup({ ...fixture.checked, endpoints: [], pairs: [] })
  shows("no endpoint is configured")
  shows("See what a server serves: cairn invoke discover URL")
  shows("✓ found")
})

test("a small terminal gets one line that gives the least size, and the quit key survives a cut", async () => {
  const { app, shows, hides } = await setup(fixture.checked, 60, 12)
  shows("q quits. Make the terminal 80 x 24 or larger.")
  hides("What runs where")
  app.resize(20, 5)
  shows("q quits.")
})

test("a resize draws the layout for the new size", async () => {
  const { app, shows, hides } = await setup()
  app.resize(60, 12)
  hides("What runs where")
  app.resize(120, 40)
  shows("What runs where")
})

test("many endpoints with long names: a window follows the selection, and no name runs into the next", async () => {
  const { app, shows } = await setup(dense(9))
  shows("endpoints 1 to 3 of 9")
  // Each name is cut with a mark and keeps the gap to the next one.
  shows("endpoint-wi…  endpoint-wi…  endpoint-wi…")
  for (let step = 0; step < 8; step++) {
    app.press("right")
  }
  shows("endpoints 7 to 9 of 9")
  shows("codex on endpoint-with-a-very-long-name-8")
})

test("a failed read shows the engine's words and the next step", async () => {
  const { engine } = listEngine([{ ok: false, error: "Error: the config does not load" }])
  const { screen } = setupScreen(engine)
  const keys = createKeys(screen)
  const app = createTestApp({ columns: 80, rows: 24, theme, view: createView(screen, keys), keys: keys.app })
  await screen.start()
  app.frame.redraw()
  app.settle()
  assert.ok(app.find("✗ the engine gave no matrix"), app.screen().join("\n"))
  assert.ok(app.find("Error: the config does not load"))
  assert.ok(app.find("Press r to read it again, or run: cairn invoke matrix"))
})

test("a long error of the engine is on the screen in full, not cut at the edge", async () => {
  const error = "Error: the config /tmp/example/cairn/config.json does not load: invoke.endpoints.orchard.apis.openai-chat must be an http(s) URL with a host"
  const { screen } = setupScreen(listEngine([{ ok: false, error }]).engine)
  const keys = createKeys(screen)
  const app = createTestApp({ columns: 80, rows: 24, theme, view: createView(screen, keys), keys: keys.app })
  await screen.start()
  app.frame.redraw()
  app.settle()
  const shown = app.screen().join(" ").replaceAll(/\s+/g, " ")
  assert.ok(shown.includes(error), app.screen().join("\n"))
})

test("the reason of a failed refresh is under the count line in full, and the table stays", async () => {
  const problem = "Error: the config /tmp/example/cairn/config.json does not load: it is not JSON at line 12"
  const { engine } = listEngine([good({ ...fixture.checked, checked: false }), good(fixture.checked), { ok: false, error: problem }])
  const { screen } = setupScreen(engine)
  const keys = createKeys(screen)
  const app = createTestApp({ columns: 80, rows: 24, theme, view: createView(screen, keys), keys: keys.app })
  await screen.start()
  app.press("r")
  await screen.settled()
  app.frame.redraw()
  app.settle()
  assert.ok(app.find("⚠ the last read failed"), app.screen().join("\n"))
  const shown = app.screen().join(" ").replaceAll(/\s+/g, " ")
  assert.ok(shown.includes(problem), app.screen().join("\n"))
  assert.ok(app.find("What runs where"))
  assert.ok(app.find("codex on hosted"))
})

test("a panel too short for its lines says how many are hidden, and enter shows them all", async () => {
  const { app, shows, hides } = await setup()
  // pi on hosted: three reasons, the command, and the facts of both sides.
  app.type("jjj")
  shows("more lines: enter shows all")
  hides("key variable EXAMPLE_HOSTED_KEY")
  app.press("enter")
  hides("What runs where")
  hides("more lines")
  // The fact wraps in its half of the panel; its mark and its start are on the screen.
  shows("⚠ key variable EXAMPLE_HOSTED_KEY is")
  shows("run: cairn invoke pi --endpoint hosted --prompt TEXT")
  app.press("enter")
  shows("What runs where")
})

test("? opens the help with each key and each state, and esc or ? closes it", async () => {
  const { app, screen, shows, hides } = await setup()
  app.press("?")
  shows("Keys and marks (esc closes)")
  // No line of the help is cut at the edge of the dialog.
  for (const entry of KEYS) {
    shows(entry.description)
  }
  for (const meaning of Object.values(STATE_MEANING)) {
    shows(meaning)
  }
  shows("the harness and the endpoint share no wire API")
  app.press("escape")
  assert.equal(screen.view().helpOpen, false)
  app.press("?")
  assert.equal(screen.view().helpOpen, true)
  app.press("?")
  assert.equal(screen.view().helpOpen, false)
  hides("Keys and marks (esc closes)")
})

test("while the help is open the selection does not move, and q still ends the screen", async () => {
  const { app, screen, calls, shows, hides } = await setup()
  app.press("?")
  app.press("down")
  app.type("j")
  app.press("enter")
  assert.equal(screen.view().row, 0)
  assert.equal(screen.view().zoomed, false)
  // The footer lists the keys that act now.
  shows("? help · q quit")
  hides("arrows or hjkl move")
  app.press("q")
  assert.equal(calls.quits, 1)
})

test("q ends the screen, and a q inside pasted or burst input ends nothing", async () => {
  const { app, calls } = await setup()
  // One read of the terminal with two keys: neither came alone.
  app.input("qq")
  assert.equal(calls.quits, 0)
  // A bracketed paste never acts as keys.
  app.input("\x1b[200~q\x1b[201~")
  assert.equal(calls.quits, 0)
  app.press("q")
  assert.equal(calls.quits, 1)
})
