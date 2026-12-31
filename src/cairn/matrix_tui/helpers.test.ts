// What the tests share: the fixture of the engine's answer, and a screen over a fake engine.
// The fixture is tests/fixtures/invoke/matrix.json of the repository. tests/test_invoke_matrix.py
// holds its keys to what the engine prints, so a parse here is a parse of the real answer.
// This file has no test of its own: node --test loads it and finds none.
import { readFileSync } from "node:fs"
import { createMatrixScreen, type Engine, type Matrix, MatrixSchema } from "./logic.ts"
import { array, object, type Result, string } from "./schema.ts"

const FIXTURE_URL = new URL("../../../tests/fixtures/invoke/matrix.json", import.meta.url)

const FixtureSchema = object({ "//": string, states: array(string), checked: MatrixSchema, unchecked: MatrixSchema })

export function loadFixture() {
  const parsed = FixtureSchema(JSON.parse(readFileSync(FIXTURE_URL, "utf8")), "fixture")
  if (!parsed.ok) {
    throw new TypeError("the fixture does not match the schema of the TUI: " + parsed.error)
  }
  return parsed.value
}

export function good(matrix: Matrix): Result<Matrix> {
  return { ok: true, value: matrix }
}

/**
 * An engine whose reads the test answers by hand. Each read waits until answer(index, result)
 * is called, so a test decides the order in which two reads end.
 */
export function manualEngine() {
  const reads: { check: boolean; signal: AbortSignal; resolve: (result: Result<Matrix>) => void }[] = []
  const engine: Engine = {
    read: (check, signal) => new Promise((resolve) => reads.push({ check, signal, resolve })),
  }
  return {
    engine,
    reads,
    answer: (index: number, result: Result<Matrix>) => {
      const read = reads[index]
      if (read === undefined) {
        throw new RangeError("the engine was not asked for read " + index)
      }
      read.resolve(result)
    },
  }
}

/** An engine that gives the next answer of a list at once, and records what was asked. */
export function listEngine(answers: Result<Matrix>[]) {
  const asked: boolean[] = []
  const engine: Engine = {
    read: (check) => {
      asked.push(check)
      return Promise.resolve(answers.shift() ?? { ok: false, error: "the list engine has no answer left" })
    },
  }
  return { engine, asked }
}

export const FIXED_NOW_MS = new Date(2026, 11, 31, 14, 42, 10).getTime()

export function setupScreen(engine: Engine) {
  const calls = { redraws: 0, quits: 0 }
  const screen = createMatrixScreen({
    engine,
    now: () => FIXED_NOW_MS,
    redraw: () => calls.redraws++,
    quit: () => calls.quits++,
  })
  return { screen, calls }
}
