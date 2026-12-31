// A small runtime schema. Each value that enters from outside the process passes one
// before the logic uses it, and its type is inferred from the schema (TUI-ARCH-05).
// This file imports nothing, so it knows no terminal and no domain.

export type Result<T> = { readonly ok: true; readonly value: T } | { readonly ok: false; readonly error: string }

/** Checks one value. path says where the value sits, for the error text. */
export type Schema<T> = (input: unknown, path: string) => Result<T>

/** The type a schema accepts. */
export type Infer<S> = S extends Schema<infer T> ? T : never

function ok<T>(value: T): Result<T> {
  return { ok: true, value }
}

function describe(input: unknown): string {
  if (input === null) {
    return "null"
  }
  return Array.isArray(input) ? "an array" : typeof input
}

function mismatch(path: string, expected: string, input: unknown): Result<never> {
  return { ok: false, error: path + ": expected " + expected + ", got " + describe(input) }
}

function isRecord(input: unknown): input is Record<string, unknown> {
  return typeof input === "object" && input !== null && !Array.isArray(input)
}

export const string: Schema<string> = (input, path) => (typeof input === "string" ? ok(input) : mismatch(path, "a string", input))

export const boolean: Schema<boolean> = (input, path) => (typeof input === "boolean" ? ok(input) : mismatch(path, "a boolean", input))

export const number: Schema<number> = (input, path) =>
  typeof input === "number" && Number.isFinite(input) ? ok(input) : mismatch(path, "a number", input)

export function nullable<T>(inner: Schema<T>): Schema<T | null> {
  return (input, path) => (input === null ? ok(null) : inner(input, path))
}

/** One of a fixed list of strings. */
export function oneOf<const T extends readonly string[]>(values: T): Schema<T[number]> {
  return (input, path) => {
    const found = values.find((value) => value === input)
    return found === undefined ? mismatch(path, "one of " + values.join(", "), input) : ok(found)
  }
}

export function array<T>(inner: Schema<T>): Schema<readonly T[]> {
  return (input, path) => {
    if (!Array.isArray(input)) {
      return mismatch(path, "an array", input)
    }
    const values: T[] = []
    for (const [index, item] of input.entries()) {
      const checked = inner(item, path + "[" + index + "]")
      if (!checked.ok) {
        return checked
      }
      values.push(checked.value)
    }
    return ok(values)
  }
}

/** An object with any keys, each value of one schema. */
export function record<T>(inner: Schema<T>): Schema<Readonly<Record<string, T>>> {
  return (input, path) => {
    if (!isRecord(input)) {
      return mismatch(path, "an object", input)
    }
    const values: Record<string, T> = {}
    for (const [key, item] of Object.entries(input)) {
      const checked = inner(item, path + "." + key)
      if (!checked.ok) {
        return checked
      }
      values[key] = checked.value
    }
    return ok(values)
  }
}

/**
 * An object with exactly the keys of shape. A key that the shape does not name is an
 * error: the sender and this reader ship together, so a new key means that one of the
 * two was changed alone.
 */
export function object<S extends Readonly<Record<string, Schema<unknown>>>>(shape: S): Schema<{ readonly [K in keyof S]: Infer<S[K]> }> {
  return (input, path) => {
    if (!isRecord(input)) {
      return mismatch(path, "an object", input)
    }
    const unknownKey = Object.keys(input).find((key) => !Object.hasOwn(shape, key))
    if (unknownKey !== undefined) {
      return { ok: false, error: path + ": unexpected key " + unknownKey }
    }
    const values: Record<string, unknown> = {}
    for (const [key, inner] of Object.entries(shape)) {
      const checked = inner(input[key], path + "." + key)
      if (!checked.ok) {
        return checked
      }
      values[key] = checked.value
    }
    // Checked above: each key of the shape passed its own schema.
    return ok(values as { readonly [K in keyof S]: Infer<S[K]> })
  }
}
