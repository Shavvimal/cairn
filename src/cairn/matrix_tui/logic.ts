// The logic of the matrix TUI: the schema of the engine's answer, the state of the
// screen, the key table and the lines of the detail panel.
// This file imports no terminal library, so a test runs it with no terminal (TUI-ARCH-02).
// It decides nothing about the work: which pair can run, and why not, comes from the
// engine (cairn invoke matrix --json). The TUI shows it (TUI-ARCH-01).
import { array, boolean, type Infer, nullable, number, object, oneOf, record, type Result, string } from "./schema.ts"

/** What one pair can do now. The engine owns the meaning (cairn/endpoints.py). */
export const PAIR_STATES = ["ready", "unchecked", "blocked", "refused"] as const
export type PairState = (typeof PAIR_STATES)[number]

const HarnessSchema = object({
  name: string,
  label: string,
  executable: string,
  /** Where the CLI is on PATH. null: not found. */
  path: nullable(string),
  apis: array(string),
})

const EndpointSchema = object({
  name: string,
  apis: record(string),
  model: nullable(string),
  models: record(string),
  context_tokens: nullable(number),
  max_profile: string,
  api_key_env: nullable(string),
  hint: nullable(string),
  key_set: boolean,
  /** For each URL, why no server answers there (null: one does). null: nothing was asked. */
  servers: nullable(record(nullable(string))),
})

const PairSchema = object({
  harness: string,
  endpoint: string,
  api: nullable(string),
  url: nullable(string),
  state: oneOf(PAIR_STATES),
  notes: array(string),
  command: nullable(string),
})

export const MatrixSchema = object({
  checked: boolean,
  harnesses: array(HarnessSchema),
  endpoints: array(EndpointSchema),
  pairs: array(PairSchema),
})

export type Harness = Infer<typeof HarnessSchema>
export type Endpoint = Infer<typeof EndpointSchema>
export type Pair = Infer<typeof PairSchema>
export type Matrix = Infer<typeof MatrixSchema>

/** The matrix from the text the engine printed. */
export function parseMatrix(text: string): Result<Matrix> {
  let data: unknown
  try {
    data = JSON.parse(text)
  } catch (error) {
    return { ok: false, error: "the engine did not print JSON: " + (error instanceof Error ? error.message : String(error)) }
  }
  return MatrixSchema(data, "matrix")
}

/** The channel to the engine, the code that owns the matrix. */
export interface Engine {
  /** Read the matrix. With check, the engine asks each server. It resolves, it never rejects. */
  read(check: boolean, signal: AbortSignal): Promise<Result<Matrix>>
}

export interface MatrixScreenDeps {
  readonly engine: Engine
  /** The wall clock, in milliseconds. */
  readonly now: () => number
  /** Ask the terminal for a frame after the state changed outside a key. */
  readonly redraw: () => void
  /** The one shutdown of the program (TUI-LIFE-02). */
  readonly quit: () => void
}

export type Load =
  | { readonly kind: "loading" }
  | { readonly kind: "failed"; readonly error: string }
  | {
      readonly kind: "shown"
      readonly matrix: Matrix
      /** True while the engine asks the servers again. */
      readonly checking: boolean
      /** When the servers last answered the engine. null: they were not asked yet. */
      readonly checkedAtMs: number | null
      /** Why the last read failed. The matrix on the screen is then the one before it. */
      readonly problem: string | null
    }

export interface ViewState {
  readonly load: Load
  /** The selected harness, an index of matrix.harnesses. */
  readonly row: number
  /** The selected endpoint, an index of matrix.endpoints. */
  readonly column: number
  readonly helpOpen: boolean
  /** True while the detail of the selected pair has the whole screen and the table is hidden. */
  readonly zoomed: boolean
}

/**
 * One table for every key: the key handler, the footer and the help read it (TUI-KEY-02).
 * alone marks a key that acts only when it came alone, never inside a paste (TUI-KEY-05).
 * inHelp marks a key that also acts while the help is open.
 * hint is the short form for the footer; a row without one is shown in the help only.
 */
export const KEYS = [
  { keys: ["up", "k"], action: "up", description: "the harness above", alone: false, inHelp: false, hint: "arrows or hjkl move" },
  { keys: ["down", "j"], action: "down", description: "the harness below", alone: false, inHelp: false, hint: "" },
  { keys: ["left", "h"], action: "left", description: "the endpoint to the left", alone: false, inHelp: false, hint: "" },
  { keys: ["right", "l"], action: "right", description: "the endpoint to the right", alone: false, inHelp: false, hint: "" },
  { keys: ["enter"], action: "zoom", description: "show the detail alone, or bring the table back", alone: true, inHelp: false, hint: "enter detail" },
  { keys: ["r"], action: "refresh", description: "ask each server again", alone: true, inHelp: false, hint: "r ask again" },
  { keys: ["?"], action: "help", description: "open or close this help", alone: true, inHelp: true, hint: "? help" },
  { keys: ["q"], action: "quit", description: "end the screen", alone: true, inHelp: true, hint: "q quit" },
] as const

export type Action = (typeof KEYS)[number]["action"]

/** How a line or a mark reads: the theme gives each a mark and a style (TUI-VIS-02). */
export type Tone = "ok" | "warn" | "fail" | "no" | "unknown" | "busy" | "plain" | "quiet"

export class UnreachableError extends Error {
  constructor(value: never) {
    super("Unhandled case: " + JSON.stringify(value))
    this.name = "UnreachableError"
  }
}

export function pairTone(state: PairState): Tone {
  switch (state) {
    case "ready":
      return "ok"
    case "unchecked":
      return "unknown"
    case "blocked":
      return "warn"
    case "refused":
      return "no"
    default:
      throw new UnreachableError(state)
  }
}

/** What each state means, for the help. The engine owns the rule; this is its short form. */
export const STATE_MEANING: Readonly<Record<PairState, string>> = {
  ready: "nothing known stops a round",
  unchecked: "the pair can run; its server was not asked",
  blocked: "the pair can run once its notes are dealt with",
  refused: "the harness and the endpoint share no wire API",
}

/** The time of day of a wall-clock time, as HH:MM:SS. */
function clockText(ms: number): string {
  return new Date(ms).toTimeString().slice(0, 8)
}

/** The one-line status of the screen: what the engine last said, or what it is doing. */
export function statusOf(load: Load): { readonly tone: Tone; readonly text: string } {
  switch (load.kind) {
    case "loading":
      return { tone: "busy", text: "reading the matrix" }
    case "failed":
      // The words of the engine are drawn in full below the title: a status line would cut them.
      return { tone: "fail", text: "the engine gave no matrix" }
    case "shown":
      if (load.checking) {
        return { tone: "busy", text: "asking each server" }
      }
      if (load.problem !== null) {
        return { tone: "warn", text: "the last read failed" }
      }
      return load.checkedAtMs === null
        ? { tone: "unknown", text: "the servers were not asked" }
        : { tone: "ok", text: "servers asked at " + clockText(load.checkedAtMs) }
    default:
      throw new UnreachableError(load)
  }
}

/** The first index to draw when total items share visible places and one is selected. */
export function windowStart(selected: number, visible: number, total: number): number {
  if (visible <= 0 || total <= visible) {
    return 0
  }
  return Math.max(0, Math.min(selected - Math.floor(visible / 2), total - visible))
}

export function pairOf(matrix: Matrix, harness: string, endpoint: string): Pair | undefined {
  return matrix.pairs.find((pair) => pair.harness === harness && pair.endpoint === endpoint)
}

/** A text with the tone it reads in. */
export interface Fact {
  readonly tone: Tone
  readonly text: string
}

/** One side of a pair, for the detail panel: its name, its state and what it can do. */
export interface Card {
  readonly title: string
  readonly status: Fact
  /** What this side can do. A fact that needs attention has a tone of its own. */
  readonly facts: readonly Fact[]
}

/** The link between the two sides: the wire API they share, or null when they share none. */
export interface Route {
  readonly state: PairState
  readonly api: string | null
}

/** What the detail panel shows for the selected harness and endpoint. */
export interface Detail {
  readonly title: string
  readonly harness: Card | null
  readonly endpoint: Card | null
  readonly route: Route | null
  /** Why the pair cannot run, how to run it, and the hint of the endpoint. The view draws them before the facts. */
  readonly notes: readonly Fact[]
}

/** The names on the other axis that a harness or an endpoint can pair with. */
function partners(matrix: Matrix, axis: "harness" | "endpoint", name: string): string {
  const other = axis === "harness" ? "endpoint" : "harness"
  const names = matrix.pairs.filter((pair) => pair[axis] === name && pair.state !== "refused").map((pair) => pair[other])
  return names.length > 0 ? names.join(", ") : "none"
}

function quiet(text: string): Fact {
  return { tone: "quiet", text }
}

function harnessCard(matrix: Matrix, harness: Harness): Card {
  const found = harness.path !== null
  const reach =
    harness.apis.length > 0
      ? ["drives " + harness.apis.join(", "), "can use: " + partners(matrix, "harness", harness.name)]
      : ["its CLI has no setting for another model server"]
  return {
    title: harness.label,
    status: { tone: found ? "ok" : "fail", text: found ? harness.executable + " found" : harness.executable + " is not on PATH" },
    facts: [...(found ? ["at " + harness.path] : []), ...reach].map(quiet),
  }
}

/**
 * Whether the server of an endpoint answers. An endpoint can have one address for each
 * wire API, and the engine judges a pair on its own address. So with url, the answer is
 * for that address alone; without it, for all of them, and a part of them is said as such.
 */
function serverStatus(endpoint: Endpoint, url: string | null): Fact {
  if (endpoint.servers === null) {
    return { tone: "unknown", text: "server not asked" }
  }
  const asked = url === null ? Object.values(endpoint.servers) : [endpoint.servers[url] ?? null]
  const up = asked.filter((problem) => problem === null).length
  if (up === asked.length) {
    return { tone: "ok", text: "server answers" }
  }
  return { tone: "warn", text: up === 0 ? "no answer" : up + " of " + asked.length + " answer" }
}

/** The key variable of an endpoint: quiet when it is set, a warning when it is not. */
function keyFacts(endpoint: Endpoint): Fact[] {
  if (endpoint.api_key_env === null) {
    return []
  }
  return endpoint.key_set
    ? [quiet("key variable " + endpoint.api_key_env + " is set")]
    : [{ tone: "warn", text: "key variable " + endpoint.api_key_env + " is not set" }]
}

function endpointCard(matrix: Matrix, endpoint: Endpoint, url: string | null): Card {
  const short = Object.entries(endpoint.models).map(([name, id]) => name + " = " + id)
  return {
    title: endpoint.name,
    status: serverStatus(endpoint, url),
    facts: [
      quiet("serves " + Object.keys(endpoint.apis).join(", ")),
      quiet("used by: " + partners(matrix, "endpoint", endpoint.name)),
      quiet("model " + (endpoint.model ?? "(pass --model)") + " · max_profile " + endpoint.max_profile),
      ...(short.length > 0 ? [quiet("short names: " + short.join(", "))] : []),
      ...(endpoint.context_tokens === null ? [] : [quiet("context " + endpoint.context_tokens + " tokens")]),
      ...keyFacts(endpoint),
    ],
  }
}

function pairNotes(pair: Pair, endpoint: Endpoint): Fact[] {
  const tone: Tone = pair.state === "refused" ? "quiet" : "warn"
  const notes: Fact[] = pair.notes.map((text) => ({ tone, text }))
  // The command before the hint: on a short panel the hint is the part that can wait.
  if (pair.command !== null) {
    notes.push({ tone: "plain", text: "run: " + pair.command })
  }
  if (endpoint.hint !== null && pair.state === "blocked") {
    notes.push({ tone: "plain", text: "hint: " + endpoint.hint })
  }
  return notes
}

/** The detail panel for the selected harness and endpoint. */
export function detailOf(matrix: Matrix, row: number, column: number): Detail {
  const harness = matrix.harnesses[row]
  const endpoint = matrix.endpoints[column]
  if (harness === undefined) {
    return { title: "Detail", harness: null, endpoint: null, route: null, notes: [{ tone: "quiet", text: "The engine named no harness." }] }
  }
  if (endpoint === undefined) {
    return {
      title: harness.name,
      harness: harnessCard(matrix, harness),
      endpoint: null,
      route: null,
      notes: [
        { tone: "plain", text: "No model endpoint is configured." },
        { tone: "plain", text: "See what a server serves: cairn invoke discover URL" },
      ],
    }
  }
  const pair = pairOf(matrix, harness.name, endpoint.name)
  return {
    title: harness.name + " on " + endpoint.name,
    harness: harnessCard(matrix, harness),
    // The card of a pair that can run shows the address that pair would use.
    endpoint: endpointCard(matrix, endpoint, pair?.url ?? null),
    route: pair === undefined ? null : { state: pair.state, api: pair.api },
    notes: pair === undefined ? [] : pairNotes(pair, endpoint),
  }
}

/** The state of the server of each endpoint, for the row under the names of the table. */
export function serverFact(endpoint: Endpoint): Fact {
  const status = serverStatus(endpoint, null)
  switch (status.text) {
    case "server answers":
      return { tone: status.tone, text: "answers" }
    case "server not asked":
      return { tone: status.tone, text: "not asked" }
    default:
      // "no answer", or "1 of 2 answer" when only a part of the addresses is silent.
      return status
  }
}

/** The counts of the matrix for the line under the title: the sizes, then each state that occurs. */
export function summaryOf(matrix: Matrix): readonly Fact[] {
  const states = PAIR_STATES.map((state) => ({ state, pairs: matrix.pairs.filter((pair) => pair.state === state).length }))
  return [
    { tone: "quiet", text: matrix.harnesses.length + (matrix.harnesses.length === 1 ? " harness" : " harnesses") },
    { tone: "quiet", text: matrix.endpoints.length + (matrix.endpoints.length === 1 ? " endpoint" : " endpoints") },
    ...states.filter((each) => each.pairs > 0).map((each) => ({ tone: pairTone(each.state), text: each.pairs + " " + each.state })),
  ]
}

function clamp(value: number, last: number): number {
  return Math.max(0, Math.min(value, Math.max(0, last)))
}

/** Make the state of one matrix screen. Each dependency comes in through deps (TUI-ARCH-03). */
export function createMatrixScreen(deps: MatrixScreenDeps) {
  let load: Load = { kind: "loading" }
  let row = 0
  let column = 0
  let helpOpen = false
  let zoomed = false
  let reading: AbortController | null = null
  let pending: Promise<void> = Promise.resolve()

  /** One read of the engine. A newer read, or dispose, stops the one before it. */
  async function read(check: boolean): Promise<void> {
    reading?.abort()
    const controller = new AbortController()
    reading = controller
    // Each read shows at once that it began, also after a read that failed (TUI-KEY-07).
    if (load.kind === "shown") {
      load = { ...load, checking: check }
      deps.redraw()
    } else if (load.kind === "failed") {
      load = { kind: "loading" }
      deps.redraw()
    }
    const result = await deps.engine.read(check, controller.signal)
    if (controller.signal.aborted) {
      return
    }
    reading = null
    if (result.ok) {
      const before = load.kind === "shown" ? load.checkedAtMs : null
      load = {
        kind: "shown",
        matrix: result.value,
        checking: false,
        checkedAtMs: result.value.checked ? deps.now() : before,
        problem: null,
      }
      row = clamp(row, result.value.harnesses.length - 1)
      column = clamp(column, result.value.endpoints.length - 1)
    } else if (load.kind === "shown") {
      load = { ...load, checking: false, problem: result.error }
    } else {
      load = { kind: "failed", error: result.error }
    }
    deps.redraw()
  }

  /** The table first, with no server asked, so the screen fills at once. Then the servers. */
  async function fill(): Promise<void> {
    await read(false)
    if (load.kind === "shown") {
      await read(true)
    }
  }

  function move(rows: number, columns: number) {
    if (load.kind !== "shown") {
      return
    }
    row = clamp(row + rows, load.matrix.harnesses.length - 1)
    column = clamp(column + columns, load.matrix.endpoints.length - 1)
  }

  function act(action: Action) {
    switch (action) {
      case "up":
        return move(-1, 0)
      case "down":
        return move(1, 0)
      case "left":
        return move(0, -1)
      case "right":
        return move(0, 1)
      case "refresh":
        pending = load.kind === "shown" ? read(true) : fill()
        return
      case "zoom":
        zoomed = !zoomed
        return
      case "help":
        helpOpen = !helpOpen
        return
      case "quit":
        return deps.quit()
      default:
        throw new UnreachableError(action)
    }
  }

  return {
    view: (): ViewState => ({ load, row, column, helpOpen, zoomed }),
    act,
    setHelpOpen: (open: boolean) => {
      helpOpen = open
    },
    /** Start the first reads. The promise resolves when they end; it never rejects. */
    start: (): Promise<void> => {
      pending = fill()
      return pending
    },
    /** Resolves when the read that a key started has ended. For tests. */
    settled: (): Promise<void> => pending,
    /** Stop the read in flight. The shutdown calls it (TUI-LIFE-04). */
    dispose: () => {
      reading?.abort()
      reading = null
    },
  }
}

export type MatrixScreen = ReturnType<typeof createMatrixScreen>
