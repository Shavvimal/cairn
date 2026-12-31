// The view: one function that draws the whole screen from the state (TUI-DRAW-01).
// It holds no state of its own and it starts no work.
import { center, createKeymap, Dialog, drawBox, type Frame, type Key, type Rect, split, type StyleInput, text, truncate, widthOf, wrap } from "tui"
import {
  type Action,
  type Card,
  detailOf,
  type Fact,
  KEYS,
  type Load,
  type Matrix,
  type MatrixScreen,
  PAIR_STATES,
  pairOf,
  pairTone,
  type Route,
  serverFact,
  STATE_MEANING,
  statusOf,
  summaryOf,
  type Tone,
  windowStart,
} from "./logic.ts"
import { MARKS, ROUTES, selectedCell, selectedName, theme, toneStyle } from "./theme.ts"

/** Each size of the layout, in cells (TUI-LAY-03). */
export const LAYOUT = {
  minColumns: 80,
  minRows: 24,
  /** The title line and the count line. */
  headRows: 2,
  /** The most rows the reason of a failed read takes under the count line. */
  problemRows: 2,
  /** The table has a border above and below, a row of names and a row of server states. */
  tableFrameRows: 4,
  /** The least height of the detail panel: its border, the cards, two notes and four facts. */
  minDetailRows: 11,
  /** A card is a border, one line and a border. */
  cardRows: 3,
  /** The least and the most width of a card. The route takes what is left between two cards. */
  minCardColumns: 24,
  maxCardColumns: 40,
  /** "antigravity" and a gap. */
  harnessColumns: 14,
  /** "✗ missing" and a gap. */
  cliColumns: 12,
  /** "○ unchecked" and a gap. */
  cellColumns: 14,
  helpColumns: 64,
  /** "left, h" and a gap, in the help. */
  helpKeyColumns: 13,
} as const

const TITLE = "cairn invoke matrix"

/** The key handlers, both from the one table: for the app, and for the open help. */
export function createKeys(screen: MatrixScreen) {
  const keymap = createKeymap(KEYS.map((entry) => ({ keys: entry.keys, action: entry.action })))
  function handle(key: Key, allowed: (action: Action) => boolean): boolean {
    const action = keymap.handle(key)
    const entry = KEYS.find((each) => each.action === action)
    if (entry === undefined || !allowed(entry.action)) {
      return false
    }
    // A key that acts came alone: a paste with a q in it ends nothing (TUI-KEY-05).
    if (entry.alone && !key.alone) {
      return false
    }
    screen.act(entry.action)
    return true
  }
  return {
    app: (key: Key) => handle(key, () => true),
    /** While the help is open, only the keys that the table marks for it act. */
    help: (key: Key) => handle(key, (action) => KEYS.some((entry) => entry.action === action && entry.inHelp)),
  }
}

export type Keys = ReturnType<typeof createKeys>

function box(frame: Frame, rect: Rect, title: string, titleStyle: StyleInput = theme.heading): Rect {
  return drawBox(frame.cells, rect, {
    title,
    style: frame.styles.style(theme.muted),
    titleStyle: frame.styles.style(titleStyle),
  })
}

/** A mark and a word, as wide as columns, so that a mark or a word is never cut (TUI-LAY-04). */
function marked(tone: Tone, word: string, columns: number): string {
  const value = truncate(MARKS[tone] === "" ? word : MARKS[tone] + " " + word, columns)
  return value + " ".repeat(Math.max(0, columns - widthOf(value)))
}

/** Facts on one line, with a separator between them. Returns the column after the last. */
function drawFacts(frame: Frame, x: number, y: number, facts: readonly Fact[], clip: Rect): number {
  let at = x
  facts.forEach((fact, index) => {
    if (index > 0) {
      at = text(frame, at, y, " · ", theme.muted, clip)
    }
    at = text(frame, at, y, MARKS[fact.tone] === "" ? fact.text : MARKS[fact.tone] + " " + fact.text, toneStyle(fact.tone), clip)
  })
  return at
}

/** The reason of a failed refresh, as rows under the count line. A status line would cut it. */
function problemRows(load: Load, columns: number): string[] {
  if (load.kind !== "shown" || load.problem === null) {
    return []
  }
  const rows = wrap(MARKS.warn + " " + load.problem, columns)
  return rows.length <= LAYOUT.problemRows ? rows : [...rows.slice(0, LAYOUT.problemRows - 1), truncate(rows.slice(LAYOUT.problemRows - 1).join(" "), columns)]
}

function drawHead(frame: Frame, rect: Rect, load: Load, problem: readonly string[]) {
  const status = statusOf(load)
  const x = text(frame, rect.x, rect.y, TITLE, theme.heading, rect) + 2
  const label = truncate(MARKS[status.tone] + " " + status.text, rect.columns - x)
  // The status sits at the right edge, where the eye finds it after each key.
  text(frame, Math.max(x, rect.x + rect.columns - widthOf(label)), rect.y, label, toneStyle(status.tone), rect)
  if (load.kind === "shown") {
    drawFacts(frame, rect.x, rect.y + 1, summaryOf(load.matrix), rect)
  }
  problem.forEach((row, index) => {
    text(frame, rect.x, rect.y + LAYOUT.headRows + index, row, theme.warning, rect)
  })
}

/** The screen when the engine gave no matrix: its words in full, then the next step (TUI-LIFE-07). */
function drawFailure(frame: Frame, rect: Rect, error: string) {
  const rows = wrap(error, rect.columns)
  rows.slice(0, Math.max(0, rect.rows - 2)).forEach((row, index) => {
    text(frame, rect.x, rect.y + index, row, theme.destructive, rect)
  })
  const next = "Press r to read it again, or run: " + TITLE
  text(frame, rect.x, rect.y + Math.min(rows.length, rect.rows - 2) + 1, truncate(next, rect.columns), {}, rect)
}

function drawTable(frame: Frame, rect: Rect, matrix: Matrix, row: number, column: number) {
  const total = matrix.endpoints.length
  const places = Math.max(1, Math.floor((rect.columns - 2 - LAYOUT.harnessColumns - LAYOUT.cliColumns) / LAYOUT.cellColumns))
  const first = windowStart(column, places, total)
  const endpoints = matrix.endpoints.slice(first, first + places)
  const range = total > places ? " · endpoints " + (first + 1) + " to " + (first + endpoints.length) + " of " + total : ""
  const inner = box(frame, rect, "What runs where" + range)
  const nameX = inner.x + 1
  const cliX = nameX + LAYOUT.harnessColumns
  const cellX = cliX + LAYOUT.cliColumns
  const cellWidth = LAYOUT.cellColumns - 2
  text(frame, nameX, inner.y, "harness", theme.muted, inner)
  text(frame, cliX, inner.y, "cli", theme.muted, inner)
  endpoints.forEach((endpoint, index) => {
    const x = cellX + index * LAYOUT.cellColumns
    const server = serverFact(endpoint)
    text(frame, x, inner.y, truncate(endpoint.name, cellWidth), first + index === column ? selectedName : theme.heading, inner)
    text(frame, x, inner.y + 1, marked(server.tone, server.text, cellWidth), toneStyle(server.tone), inner)
  })
  if (total === 0) {
    text(frame, cellX, inner.y, "no endpoint is configured", theme.muted, inner)
  }
  const rows = inner.rows - 2
  const firstRow = windowStart(row, rows, matrix.harnesses.length)
  matrix.harnesses.slice(firstRow, firstRow + rows).forEach((harness, index) => {
    const y = inner.y + 2 + index
    const chosenRow = firstRow + index === row
    text(frame, nameX, y, truncate(harness.name, LAYOUT.harnessColumns - 1), chosenRow ? selectedName : {}, inner)
    const cli: Tone = harness.path === null ? "fail" : "ok"
    text(frame, cliX, y, marked(cli, harness.path === null ? "missing" : "found", LAYOUT.cliColumns - 2), toneStyle(cli), inner)
    endpoints.forEach((endpoint, at) => {
      const pair = pairOf(matrix, harness.name, endpoint.name)
      if (pair === undefined) {
        return
      }
      const tone = pairTone(pair.state)
      const chosen = chosenRow && first + at === column
      // The selected cell is one cell wider on each side, so the highlight reads as a block.
      const x = cellX + at * LAYOUT.cellColumns
      if (chosen) {
        text(frame, x - 1, y, " " + marked(tone, pair.state, cellWidth) + " ", selectedCell, inner)
      } else {
        text(frame, x, y, marked(tone, pair.state, cellWidth), toneStyle(tone), inner)
      }
    })
  })
}

/** One side of the pair: a small box with the name in its border and the state inside. */
function drawCard(frame: Frame, rect: Rect, card: Card) {
  const inner = box(frame, rect, truncate(card.title, rect.columns - 4), selectedName)
  text(frame, inner.x + 1, inner.y, marked(card.status.tone, card.status.text, inner.columns - 2), toneStyle(card.status.tone), inner)
}

/** The line between the two cards, with the wire API on it and the state under it. */
function drawRoute(frame: Frame, rect: Rect, route: Route) {
  const tone = pairTone(route.state)
  const shape = ROUTES[route.state]
  const y = rect.y + 1
  const label = " " + truncate(route.api ?? "no shared wire API", Math.max(1, rect.columns - 8)) + " "
  const before = Math.max(1, Math.floor((rect.columns - 2 - widthOf(label)) / 2))
  const after = Math.max(1, rect.columns - 2 - widthOf(label) - before)
  let x = text(frame, rect.x + 1, y, shape.line.repeat(before), toneStyle(tone), rect)
  x = text(frame, x, y, label, route.api === null ? theme.muted : theme.heading, rect)
  text(frame, x, y, shape.line.repeat(after - 1) + shape.end, toneStyle(tone), rect)
  const state = MARKS[tone] + " " + route.state
  text(frame, rect.x + Math.max(0, Math.floor((rect.columns - widthOf(state)) / 2)), y + 1, state, toneStyle(tone), rect)
}

interface Row {
  readonly part: string
  readonly tone: Tone
}

/** Lines as rows of at most columns. A long line goes on to the next row: text() cuts at its clip with no mark (TUI-LAY-04). */
function rowsOf(lines: readonly Fact[], columns: number): Row[] {
  return lines.flatMap((line) =>
    wrap((MARKS[line.tone] === "" ? "" : MARKS[line.tone] + " ") + line.text, columns).map((part) => ({ part, tone: line.tone })),
  )
}

/** Rows in a rect, from its top. A row that does not fit is not drawn: the caller says how many. */
function drawRows(frame: Frame, rect: Rect, rows: readonly Row[]) {
  rows.slice(0, Math.max(0, rect.rows)).forEach((line, index) => {
    text(frame, rect.x, rect.y + index, line.part, toneStyle(line.tone), rect)
  })
}

function drawDetail(frame: Frame, rect: Rect, matrix: Matrix, row: number, column: number, zoomed: boolean) {
  const detail = detailOf(matrix, row, column)
  const inner = box(frame, rect, detail.title)
  const body = { x: inner.x + 1, y: inner.y, columns: inner.columns - 2, rows: inner.rows }
  const cardColumns = Math.max(LAYOUT.minCardColumns, Math.min(LAYOUT.maxCardColumns, Math.floor(body.columns / 3)))
  const [left, middle, right] = split({ ...body, rows: LAYOUT.cardRows }, "columns", [cardColumns, -1, cardColumns])
  if (!left || !middle || !right || body.rows < LAYOUT.cardRows) {
    return
  }
  if (detail.harness !== null) {
    drawCard(frame, left, detail.harness)
  }
  if (detail.endpoint !== null) {
    drawCard(frame, right, detail.endpoint)
  }
  if (detail.route !== null) {
    drawRoute(frame, middle, detail.route)
  }
  // The notes come before the facts: when the panel is short, a fact is cut before a reason.
  const below = { x: body.x, y: body.y + LAYOUT.cardRows, columns: body.columns, rows: body.rows - LAYOUT.cardRows }
  const notes = rowsOf(detail.notes, below.columns)
  const half = Math.floor((body.columns - 2) / 2)
  const harnessFacts = rowsOf(detail.harness?.facts ?? [], half)
  const endpointFacts = rowsOf(detail.endpoint?.facts ?? [], half)
  const facts = Math.max(harnessFacts.length, endpointFacts.length)
  // An empty row parts the notes from the facts when all of it still fits.
  const gap = notes.length > 0 && notes.length + 1 + facts <= below.rows ? 1 : 0
  const hidden = notes.length + gap + facts - below.rows
  // When rows are hidden, the last row says how many and which key shows them.
  const room = hidden > 0 ? below.rows - 1 : below.rows
  drawRows(frame, { ...below, rows: room }, notes)
  const factsY = below.y + notes.length + gap
  const factRows = Math.max(0, below.y + room - factsY)
  drawRows(frame, { x: body.x, y: factsY, columns: half, rows: factRows }, harnessFacts)
  drawRows(frame, { x: body.x + body.columns - half, y: factsY, columns: half, rows: factRows }, endpointFacts)
  if (hidden > 0 && below.rows > 0) {
    const how = zoomed ? "make the terminal taller" : "enter shows all"
    text(frame, body.x, below.y + below.rows - 1, truncate(MARKS.busy + " " + (hidden + 1) + " more lines: " + how, below.columns), theme.warning, below)
  }
}

function drawHelp(frame: Frame, screen: MatrixScreen, open: boolean, keys: Keys) {
  const lines = [
    ...KEYS.map((entry) => entry.keys.join(", ").padEnd(LAYOUT.helpKeyColumns) + entry.description),
    "",
    ...PAIR_STATES.map((state) => marked(pairTone(state), state, LAYOUT.helpKeyColumns) + STATE_MEANING[state]),
  ]
  Dialog.Root(
    frame,
    {
      id: "help",
      label: "Help",
      title: "Keys and marks (esc closes)",
      open,
      onOpenChange: (next) => screen.setHelpOpen(next),
      keys: keys.help,
    },
    (root) =>
      Dialog.Content(root, center(frame.rect, LAYOUT.helpColumns, lines.length + 2), (content) => {
        lines.forEach((line, index) => {
          text(frame, content.rect.x + 1, content.rect.y + index, line, {}, content.rect)
        })
      }),
  )
}

/** Make the view of a matrix screen. */
export function createView(screen: MatrixScreen, keys: Keys) {
  return function view(frame: Frame) {
    const state = screen.view()
    if (frame.rect.columns < LAYOUT.minColumns || frame.rect.rows < LAYOUT.minRows) {
      // The key that ends the screen comes first: it must survive the cut of a narrow terminal.
      const need = "q quits. Make the terminal " + LAYOUT.minColumns + " x " + LAYOUT.minRows + " or larger."
      text(frame, 0, 0, truncate(need, frame.rect.columns), theme.warning)
      return
    }
    const problem = problemRows(state.load, frame.rect.columns)
    const headRows = LAYOUT.headRows + problem.length
    const harnesses = state.load.kind === "shown" ? state.load.matrix.harnesses.length : 0
    // Zoomed, the table gives its rows to the detail of the selected pair.
    const tableRows = state.zoomed ? 0 : Math.min(harnesses + LAYOUT.tableFrameRows, frame.rect.rows - headRows - 1 - LAYOUT.minDetailRows)
    const [head, table, detail, footer] = split(frame.rect, "rows", [headRows, tableRows, -1, 1])
    if (!head || !table || !detail || !footer) {
      return
    }
    drawHead(frame, head, state.load, problem)
    if (state.load.kind === "shown") {
      if (!state.zoomed) {
        drawTable(frame, table, state.load.matrix, state.row, state.column)
      }
      drawDetail(frame, detail, state.load.matrix, state.row, state.column, state.zoomed)
    } else if (state.load.kind === "failed") {
      drawFailure(frame, { x: 0, y: head.y + headRows + 1, columns: frame.rect.columns, rows: footer.y - head.y - headRows - 2 }, state.load.error)
    }
    // The footer lists the keys that act now: with the help open, only the keys the help takes.
    const hints = KEYS.filter((entry) => entry.hint !== "" && (!state.helpOpen || entry.inHelp)).map((entry) => entry.hint)
    text(frame, 0, footer.y, truncate(hints.join(" · "), footer.columns), theme.muted)
    drawHelp(frame, screen, state.helpOpen, keys)
  }
}
