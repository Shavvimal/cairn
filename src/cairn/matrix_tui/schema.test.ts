// The tests of the runtime schema. Run them with: node --test
import assert from "node:assert/strict"
import { test } from "node:test"
import { array, boolean, nullable, number, object, oneOf, record, string } from "./schema.ts"

test("a value of the right type passes, and the type error names the place", () => {
  assert.deepEqual(string("a", "x"), { ok: true, value: "a" })
  assert.deepEqual(string(3, "matrix.name"), { ok: false, error: "matrix.name: expected a string, got number" })
  assert.deepEqual(boolean(null, "x"), { ok: false, error: "x: expected a boolean, got null" })
  assert.deepEqual(number(Number.NaN, "x"), { ok: false, error: "x: expected a number, got number" })
})

test("nullable lets null through and nothing else that is wrong", () => {
  assert.deepEqual(nullable(string)(null, "x"), { ok: true, value: null })
  assert.equal(nullable(string)(undefined, "x").ok, false)
})

test("oneOf takes only the listed strings", () => {
  const state = oneOf(["ready", "blocked"])
  assert.deepEqual(state("ready", "x"), { ok: true, value: "ready" })
  assert.deepEqual(state("done", "pairs[0].state"), { ok: false, error: "pairs[0].state: expected one of ready, blocked, got string" })
})

test("an array and a record name the item that is wrong", () => {
  assert.deepEqual(array(string)(["a", 2], "apis"), { ok: false, error: "apis[1]: expected a string, got number" })
  assert.deepEqual(record(string)({ a: "x", b: [] }, "models"), { ok: false, error: "models.b: expected a string, got an array" })
  assert.deepEqual(array(string)("a", "apis"), { ok: false, error: "apis: expected an array, got string" })
})

test("an object needs each key of its shape and takes no other key", () => {
  const row = object({ name: string, path: nullable(string) })
  assert.deepEqual(row({ name: "pi", path: null }, "row"), { ok: true, value: { name: "pi", path: null } })
  assert.deepEqual(row({ name: "pi" }, "row"), { ok: false, error: "row.path: expected a string, got undefined" })
  assert.deepEqual(row({ name: "pi", path: null, extra: 1 }, "row"), { ok: false, error: "row: unexpected key extra" })
  assert.deepEqual(row([], "row"), { ok: false, error: "row: expected an object, got an array" })
})
