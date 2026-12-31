// The tests of the channel to the engine. They start a real child process: node itself,
// with a script that prints what the engine would. Run them with: node --test
import assert from "node:assert/strict"
import { test } from "node:test"
import { createEngine, READ_TIMEOUT_MS } from "./engine.ts"
import { loadFixture } from "./helpers.test.ts"

const fixture = loadFixture()

/** A stand-in engine: node runs script, which sees the arguments cairn would get from process.argv[1] on. */
function standIn(script: string, timeoutMs: number = READ_TIMEOUT_MS) {
  return createEngine([process.execPath, "-e", script, "--"], timeoutMs)
}

test("a read runs the matrix command of the engine and checks its answer", async () => {
  const script = "console.log(JSON.stringify({ args: process.argv.slice(1) }))"
  const echoed = await standIn(script).read(true, new AbortController().signal)
  // The stand-in printed its arguments, which is not a matrix: the schema says so.
  assert.deepEqual(echoed, { ok: false, error: "matrix: unexpected key args" })

  const printing = "console.log(" + JSON.stringify(JSON.stringify(fixture.checked)) + ")"
  const read = await standIn(printing).read(true, new AbortController().signal)
  assert.equal(read.ok, true)
  assert.equal(read.ok ? read.value.pairs.length : 0, fixture.checked.pairs.length)
})

test("a read with no check passes --no-check, and a checked read does not", async () => {
  const script =
    "const args = process.argv.slice(1); const want = " +
    JSON.stringify(["invoke", "matrix", "--json"]) +
    "; if (want.some((word, index) => args[index] !== word)) process.exit(3);" +
    "process.stderr.write(args.includes('--no-check') ? 'unchecked' : 'checked'); process.exit(1)"
  const engine = standIn(script)
  assert.deepEqual(await engine.read(false, new AbortController().signal), { ok: false, error: "unchecked" })
  assert.deepEqual(await engine.read(true, new AbortController().signal), { ok: false, error: "checked" })
})

test("a failed engine gives its error line, also when a warning came first", async () => {
  const script = "process.stderr.write('Error: the config does not load\\ncode: CONFIG_INVALID\\n'); process.exit(1)"
  assert.deepEqual(await standIn(script).read(true, new AbortController().signal), {
    ok: false,
    error: "Error: the config does not load",
  })
  const warned = "process.stderr.write('warning: something old\\nError: the real cause\\n'); process.exit(1)"
  assert.deepEqual(await standIn(warned).read(true, new AbortController().signal), { ok: false, error: "Error: the real cause" })
  const bare = "process.stderr.write('it broke\\n'); process.exit(1)"
  assert.deepEqual(await standIn(bare).read(true, new AbortController().signal), { ok: false, error: "it broke" })
})

test("an engine that does not answer in time is stopped, and the error says so", async () => {
  const started = performance.now()
  const read = await standIn("setTimeout(() => {}, 60000)", 300).read(true, new AbortController().signal)
  assert.deepEqual(read, { ok: false, error: "the engine did not answer in 0.3 s" })
  assert.ok(performance.now() - started < 5000, "the child was not stopped at the limit")
})

test("a command that does not exist is an error, not a throw", async () => {
  const read = await createEngine(["/nonexistent/cairn-engine"]).read(true, new AbortController().signal)
  assert.equal(read.ok, false)
  assert.match(read.ok ? "" : read.error, /ENOENT/)
  assert.deepEqual(await createEngine([]).read(true, new AbortController().signal), {
    ok: false,
    error: "no command for the cairn engine was given",
  })
})

test("the signal stops a read that is in flight, at once", async () => {
  const controller = new AbortController()
  const started = performance.now()
  // The child would run for a minute, and the read's own limit is 30 s: only the signal ends it early.
  const reading = standIn("setTimeout(() => {}, 60000)").read(true, controller.signal)
  controller.abort()
  const read = await reading
  assert.equal(read.ok, false)
  assert.ok(performance.now() - started < 5000, "the read waited for its timeout, not for the signal")
  assert.doesNotMatch(read.ok ? "" : read.error, /did not answer in/, "a stop is not a timeout")
})
