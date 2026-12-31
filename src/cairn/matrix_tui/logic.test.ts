// The tests of the logic. They need no terminal and no terminal library.
// Run them with: node --test
import assert from "node:assert/strict"
import { test } from "node:test"
import { detailOf, KEYS, PAIR_STATES, pairTone, parseMatrix, serverFact, statusOf, summaryOf, windowStart } from "./logic.ts"
import { FIXED_NOW_MS, good, listEngine, loadFixture, manualEngine, setupScreen } from "./helpers.test.ts"

const fixture = loadFixture()

test("the states of the TUI are the states of the engine", () => {
  // The fixture's list is held to the states of cairn/endpoints.py by tests/test_invoke_matrix.py.
  assert.deepEqual([...PAIR_STATES], fixture.states)
})

test("what the engine prints parses, with and without a check of the servers", () => {
  for (const which of ["checked", "unchecked"] as const) {
    const parsed = parseMatrix(JSON.stringify(fixture[which]))
    assert.equal(parsed.ok, true, which)
  }
  assert.equal(fixture.checked.checked, true)
  assert.equal(fixture.unchecked.endpoints[0]?.servers, null)
})

test("an answer that is not the matrix is refused with the place of the fault", () => {
  assert.deepEqual(parseMatrix("not json").ok, false)
  const renamed = JSON.stringify({ ...fixture.checked, harnesses: [{ ...fixture.checked.harnesses[0], label: 7 }] })
  assert.deepEqual(parseMatrix(renamed), { ok: false, error: "matrix.harnesses[0].label: expected a string, got number" })
  const added = JSON.stringify({ ...fixture.checked, cost: 1 })
  assert.deepEqual(parseMatrix(added), { ok: false, error: "matrix: unexpected key cost" })
  const state = JSON.stringify({ ...fixture.checked, pairs: [{ ...fixture.checked.pairs[0], state: "maybe" }] })
  assert.match(parseMatrix(state).ok ? "" : (parseMatrix(state) as { error: string }).error, /pairs\[0\].state: expected one of ready/)
})

test("each state has its own tone, so no two states look the same", () => {
  assert.deepEqual(PAIR_STATES.map(pairTone), ["ok", "unknown", "warn", "no"])
})

test("the first read asks no server, the second asks each", async () => {
  const { engine, asked } = listEngine([good(fixture.unchecked), good(fixture.checked)])
  const { screen } = setupScreen(engine)
  assert.equal(screen.view().load.kind, "loading")
  await screen.start()
  assert.deepEqual(asked, [false, true])
  const load = screen.view().load
  assert.equal(load.kind, "shown")
  assert.deepEqual(statusOf(load), { tone: "ok", text: "servers asked at 14:42:10" })
})

test("the table shows before the servers answer, and says that it asks", async () => {
  const engine = manualEngine()
  const { screen, calls } = setupScreen(engine.engine)
  const started = screen.start()
  engine.answer(0, good(fixture.unchecked))
  await Promise.resolve()
  await Promise.resolve()
  assert.deepEqual(statusOf(screen.view().load), { tone: "busy", text: "asking each server" })
  assert.equal(engine.reads[1]?.check, true)
  // One frame for the table, one for the word that the servers are asked: both before the answer.
  assert.equal(calls.redraws, 2)
  engine.answer(1, good(fixture.checked))
  await started
  assert.equal(statusOf(screen.view().load).tone, "ok")
  assert.equal(calls.redraws, 3, "the answer of the servers asks for a frame")
})

test("a first read that fails is a state of the screen, with the engine's words", async () => {
  const { engine, asked } = listEngine([{ ok: false, error: "Error: the config does not load" }])
  const { screen } = setupScreen(engine)
  await screen.start()
  assert.deepEqual(screen.view().load, { kind: "failed", error: "Error: the config does not load" })
  assert.deepEqual(statusOf(screen.view().load), { tone: "fail", text: "the engine gave no matrix" })
  assert.deepEqual(asked, [false], "no server is asked when there is no table")
})

test("r after a failed first read shows at once that it reads again", async () => {
  const engine = manualEngine()
  const { screen, calls } = setupScreen(engine.engine)
  const started = screen.start()
  engine.answer(0, { ok: false, error: "Error: the config does not load" })
  await started
  const before = calls.redraws
  screen.act("refresh")
  assert.deepEqual(statusOf(screen.view().load), { tone: "busy", text: "reading the matrix" })
  assert.equal(calls.redraws, before + 1, "the key drew a frame before the engine answered")
  engine.answer(1, { ok: false, error: "Error: the config does not load" })
  await screen.settled()
  assert.equal(screen.view().load.kind, "failed")
})

test("a refresh that fails keeps the table and says why", async () => {
  const { engine } = listEngine([good(fixture.unchecked), good(fixture.checked), { ok: false, error: "the engine timed out" }])
  const { screen } = setupScreen(engine)
  await screen.start()
  screen.act("refresh")
  await screen.settled()
  const load = screen.view().load
  assert.equal(load.kind, "shown")
  assert.deepEqual(statusOf(load), { tone: "warn", text: "the last read failed" })
  assert.equal(load.kind === "shown" ? load.problem : null, "the engine timed out")
  assert.equal(load.kind === "shown" ? load.checkedAtMs : null, FIXED_NOW_MS, "the time of the last good answer stays")
})

test("a newer read stops the older one, and a late answer of the older one changes nothing", async () => {
  const engine = manualEngine()
  const { screen } = setupScreen(engine.engine)
  const started = screen.start()
  engine.answer(0, good(fixture.unchecked))
  await Promise.resolve()
  await Promise.resolve()
  screen.act("refresh")
  assert.equal(engine.reads[1]?.signal.aborted, true, "the read in flight was stopped")
  engine.answer(2, { ok: false, error: "the newer read failed" })
  await screen.settled()
  engine.answer(1, good(fixture.checked))
  await started
  const load = screen.view().load
  assert.equal(load.kind === "shown" ? load.problem : null, "the newer read failed")
})

test("dispose stops the read in flight", () => {
  const engine = manualEngine()
  const { screen } = setupScreen(engine.engine)
  void screen.start()
  screen.dispose()
  assert.equal(engine.reads[0]?.signal.aborted, true)
})

test("the selection moves inside the table and stops at its edges", async () => {
  const { engine } = listEngine([good(fixture.unchecked), good(fixture.checked)])
  const { screen } = setupScreen(engine)
  screen.act("down")
  assert.equal(screen.view().row, 0, "nothing moves before there is a table")
  await screen.start()
  for (let step = 0; step < 9; step++) {
    screen.act("down")
    screen.act("right")
  }
  assert.equal(screen.view().row, fixture.checked.harnesses.length - 1)
  assert.equal(screen.view().column, fixture.checked.endpoints.length - 1)
  screen.act("up")
  screen.act("left")
  assert.equal(screen.view().row, fixture.checked.harnesses.length - 2)
  assert.equal(screen.view().column, fixture.checked.endpoints.length - 2)
})

test("a table that shrinks pulls the selection back inside it", async () => {
  const small = { ...fixture.checked, endpoints: [], pairs: [] }
  const { engine } = listEngine([good(fixture.unchecked), good(fixture.checked), good(small)])
  const { screen } = setupScreen(engine)
  await screen.start()
  screen.act("right")
  screen.act("right")
  screen.act("refresh")
  await screen.settled()
  assert.equal(screen.view().column, 0)
})

test("quit calls the one shutdown, and help and zoom each go on and off", () => {
  const { screen, calls } = setupScreen(listEngine([]).engine)
  screen.act("help")
  assert.equal(screen.view().helpOpen, true)
  screen.act("help")
  assert.equal(screen.view().helpOpen, false)
  screen.act("zoom")
  assert.equal(screen.view().zoomed, true)
  screen.act("zoom")
  assert.equal(screen.view().zoomed, false)
  screen.act("quit")
  assert.equal(calls.quits, 1)
})

test("each key that ends or restarts something acts only when it came alone", () => {
  const acting = KEYS.filter((entry) => entry.alone).map((entry) => entry.action)
  assert.deepEqual(acting, ["zoom", "refresh", "help", "quit"])
  const inHelp = KEYS.filter((entry) => entry.inHelp).map((entry) => entry.action)
  assert.deepEqual(inHelp, ["help", "quit"], "with the help open, only these keys act")
})

test("the window of a long list keeps the selected item in view", () => {
  assert.equal(windowStart(0, 3, 9), 0)
  assert.equal(windowStart(4, 3, 9), 3)
  assert.equal(windowStart(8, 3, 9), 6)
  assert.equal(windowStart(2, 5, 3), 0, "a list that fits starts at its first item")
  assert.equal(windowStart(2, 0, 3), 0)
})

test("the detail of a ready pair gives the route and the command", () => {
  const matrix = fixture.checked
  const row = matrix.harnesses.findIndex((harness) => harness.name === "claude")
  const column = matrix.endpoints.findIndex((endpoint) => endpoint.name === "ollama")
  const detail = detailOf(matrix, row, column)
  assert.equal(detail.title, "claude on ollama")
  assert.deepEqual(detail.route, { state: "ready", api: "anthropic-messages" })
  assert.deepEqual(detail.harness?.status, { tone: "ok", text: "claude found" })
  assert.deepEqual(detail.endpoint?.status, { tone: "ok", text: "server answers" })
  assert.deepEqual(detail.notes, [{ tone: "plain", text: "run: cairn invoke claude --endpoint ollama --prompt TEXT" }])
  const texts = (facts: readonly { text: string }[] | undefined) => (facts ?? []).map((fact) => fact.text)
  assert.ok(texts(detail.harness?.facts).includes("can use: muse, ollama"), "the harness axis: the endpoints it can use")
  assert.ok(texts(detail.endpoint?.facts).includes("used by: codex, claude, pi"), "the endpoint axis: the harnesses that can use it")
})

test("the detail of a blocked pair gives each reason, then the hint, then the command", () => {
  const matrix = fixture.checked
  const row = matrix.harnesses.findIndex((harness) => harness.name === "claude")
  const column = matrix.endpoints.findIndex((endpoint) => endpoint.name === "muse")
  const detail = detailOf(matrix, row, column)
  assert.equal(detail.route?.state, "blocked")
  assert.deepEqual(detail.endpoint?.status, { tone: "warn", text: "no answer" })
  assert.equal(detail.notes[0]?.tone, "warn")
  assert.match(detail.notes[0]?.text ?? "", /^no answer at http:\/\/localhost:8080/)
  // The command comes before the hint: on a short panel the hint is the part that can wait.
  assert.deepEqual(detail.notes.slice(1), [
    { tone: "plain", text: "run: cairn invoke claude --endpoint muse --prompt TEXT" },
    { tone: "plain", text: "hint: open the tunnel to the model server, then start it" },
  ])
})

test("the detail of a refused pair gives the engine's reason and no command", () => {
  const matrix = fixture.checked
  const row = matrix.harnesses.findIndex((harness) => harness.name === "antigravity")
  const detail = detailOf(matrix, row, 0)
  assert.deepEqual(detail.route, { state: "refused", api: null })
  assert.equal(detail.notes.length, 1)
  assert.match(detail.notes[0]?.text ?? "", /^antigravity cannot run on a model endpoint/)
  assert.deepEqual(detail.harness?.facts.at(-1), { tone: "quiet", text: "its CLI has no setting for another model server" })
})

test("a missing CLI and a missing key each show on their own side", () => {
  const matrix = fixture.checked
  const row = matrix.harnesses.findIndex((harness) => harness.name === "pi")
  const column = matrix.endpoints.findIndex((endpoint) => endpoint.name === "hosted")
  const detail = detailOf(matrix, row, column)
  assert.deepEqual(detail.harness?.status, { tone: "fail", text: "pi is not on PATH" })
  assert.deepEqual(detail.endpoint?.facts.at(-1), { tone: "warn", text: "key variable EXAMPLE_HOSTED_KEY is not set" }, "a missing key is a warning, not a quiet fact")
  assert.deepEqual(
    detail.notes.slice(0, 2).map((note) => note.text),
    ["the pi CLI is not on PATH", "the variable EXAMPLE_HOSTED_KEY is not set"],
  )
})

test("an endpoint with one address up and one off: each pair shows its own address", () => {
  const base = fixture.checked
  const split = {
    ...base.endpoints[0],
    name: "split",
    apis: { "anthropic-messages": "http://localhost:1", "openai-chat": "http://localhost:2/v1" },
    servers: { "http://localhost:1": null, "http://localhost:2/v1": "no answer at http://localhost:2/v1" },
  }
  const pairs = [
    { ...base.pairs[0], harness: "claude", endpoint: "split", api: "anthropic-messages", url: "http://localhost:1", state: "ready", notes: [] },
    { ...base.pairs[0], harness: "pi", endpoint: "split", api: "openai-chat", url: "http://localhost:2/v1", state: "blocked", notes: ["no answer at http://localhost:2/v1"] },
  ]
  const parsed = parseMatrix(JSON.stringify({ ...base, endpoints: [split], pairs }))
  assert.equal(parsed.ok, true)
  if (!parsed.ok) {
    return
  }
  const row = (name: string) => parsed.value.harnesses.findIndex((harness) => harness.name === name)
  // The ready pair must not sit beside a card that says "no answer": its own address answers.
  assert.deepEqual(detailOf(parsed.value, row("claude"), 0).endpoint?.status, { tone: "ok", text: "server answers" })
  assert.deepEqual(detailOf(parsed.value, row("pi"), 0).endpoint?.status, { tone: "warn", text: "no answer" })
  // A refused pair uses no address, and the table has one cell for the endpoint: both say the part.
  assert.deepEqual(detailOf(parsed.value, row("codex"), 0).endpoint?.status, { tone: "warn", text: "1 of 2 answer" })
  const [endpoint] = parsed.value.endpoints
  assert.ok(endpoint)
  assert.deepEqual(serverFact(endpoint), { tone: "warn", text: "1 of 2 answer" })
})

test("the row of server states says answers, no answer or not asked", () => {
  const byName = (matrix: typeof fixture.checked, name: string) => {
    const found = matrix.endpoints.find((endpoint) => endpoint.name === name)
    assert.ok(found, name)
    return found
  }
  assert.deepEqual(serverFact(byName(fixture.checked, "ollama")), { tone: "ok", text: "answers" })
  assert.deepEqual(serverFact(byName(fixture.checked, "muse")), { tone: "warn", text: "no answer" })
  assert.deepEqual(serverFact(byName(fixture.unchecked, "ollama")), { tone: "unknown", text: "not asked" })
})

test("with no endpoint the detail says how to add one", () => {
  const detail = detailOf({ ...fixture.checked, endpoints: [], pairs: [] }, 0, 0)
  assert.equal(detail.endpoint, null)
  assert.equal(detail.route, null)
  assert.deepEqual(detail.notes.at(-1), { tone: "plain", text: "See what a server serves: cairn invoke discover URL" })
})

test("the count line names each state that occurs, and no state that does not", () => {
  assert.deepEqual(
    summaryOf(fixture.checked).map((fact) => fact.text),
    ["4 harnesses", "3 endpoints", "2 ready", "4 blocked", "6 refused"],
  )
  const one = { ...fixture.checked, harnesses: fixture.checked.harnesses.slice(0, 1), endpoints: fixture.checked.endpoints.slice(0, 1), pairs: [] }
  assert.deepEqual(
    summaryOf(one).map((fact) => fact.text),
    ["1 harness", "1 endpoint"],
  )
})
