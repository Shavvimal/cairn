// The tests of the program: the wiring of the engine, the state and the terminal app, and
// each way the program ends. The terminal app is a fake; main.ts gives the real one.
// Run them with: node --test
import assert from "node:assert/strict"
import { test } from "node:test"
import type { Key } from "tui"
import { good, loadFixture, manualEngine } from "./helpers.test.ts"
import { startProgram, type TerminalAppOptions } from "./program.ts"

const fixture = loadFixture()

function key(text: string, alone: boolean = true): Key {
  return { name: "char", text, base: text, event: "press", ctrl: false, alt: false, shift: false, alone }
}

function setup() {
  const engine = manualEngine()
  const calls = { stops: 0, redraws: 0, codes: [] as number[] }
  let options: TerminalAppOptions | null = null
  let settle: (code: number) => void = () => {}
  let atExit: () => void = () => {}
  const program = startProgram({
    engine: engine.engine,
    now: () => 0,
    startApp: (given) => {
      options = given
      return {
        stop: () => calls.stops++,
        redraw: () => calls.redraws++,
        done: () => new Promise((resolve) => (settle = resolve)),
      }
    },
    setExitCode: (code) => calls.codes.push(code),
    onProcessExit: (run) => (atExit = run),
  })
  const app = (): TerminalAppOptions => {
    assert.ok(options, "the program did not start the terminal app")
    return options
  }
  return { program, engine, calls, app, settle: (code: number) => settle(code), atExit: () => atExit() }
}

test("the program starts the first read and draws when it answers", async () => {
  const { program, engine, calls } = setup()
  assert.equal(engine.reads[0]?.check, false)
  engine.answer(0, good(fixture.unchecked))
  await Promise.resolve()
  await Promise.resolve()
  engine.answer(1, good(fixture.checked))
  await program.started
  assert.equal(program.screen.view().load.kind, "shown")
  assert.ok(calls.redraws >= 2)
})

test("q stops the read, gives the terminal back and sets code 0, once", () => {
  const { engine, calls, app } = setup()
  assert.equal(app().keys(key("q")), true)
  assert.equal(engine.reads[0]?.signal.aborted, true, "the read of the engine was left running")
  assert.deepEqual([calls.stops, calls.codes], [1, [0]])
  app().keys(key("q"))
  assert.deepEqual([calls.stops, calls.codes], [1, [0]], "a second quit ran the shutdown again")
})

test("a q that did not come alone ends nothing", () => {
  const { calls, app } = setup()
  assert.equal(app().keys(key("q", false)), false)
  assert.deepEqual([calls.stops, calls.codes], [0, []])
})

test("Ctrl+C, which settles done() with 130, runs the same shutdown with that code", async () => {
  const { engine, calls, settle } = setup()
  settle(130)
  await Promise.resolve()
  await Promise.resolve()
  assert.equal(engine.reads[0]?.signal.aborted, true)
  assert.deepEqual([calls.stops, calls.codes], [1, [130]])
})

test("the code of a quit stays when done() settles after it", async () => {
  const { calls, app, settle } = setup()
  app().keys(key("q"))
  settle(0)
  await Promise.resolve()
  await Promise.resolve()
  assert.deepEqual(calls.codes, [0])
})

test("a signal and the exit of the process each stop the read of the engine", () => {
  const signalled = setup()
  signalled.app().onSignal()
  assert.equal(signalled.engine.reads[0]?.signal.aborted, true)
  // The library ends the process itself after a signal: the program sets no code and stops no app.
  assert.deepEqual([signalled.calls.stops, signalled.calls.codes], [0, []])
  const exited = setup()
  exited.atExit()
  assert.equal(exited.engine.reads[0]?.signal.aborted, true)
})
