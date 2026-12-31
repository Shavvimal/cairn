#!/usr/bin/env node
// Draw the matrix TUI as an SVG, for the picture in README.md (docs/images/matrix-tui.svg).
//
//   make tui-shot
//   node scripts/render-matrix-tui.mjs docs/images/matrix-tui.svg [columns rows key...]
//
// It runs the real view on the test app of the tui library and reads each cell back, so
// the picture is what the app draws. The data is the shared fixture
// (tests/fixtures/invoke/matrix.json), whose paths are invented: no path of a real
// machine can reach a tracked file this way. Needs "make tui-install" first.
import { writeFileSync } from "node:fs"
import { createTestApp } from "../src/cairn/matrix_tui/node_modules/tui/dist/index.js"
import { good, listEngine, loadFixture, setupScreen } from "../src/cairn/matrix_tui/helpers.test.ts"
import { theme } from "../src/cairn/matrix_tui/theme.ts"
import { createKeys, createView } from "../src/cairn/matrix_tui/view.ts"

const [out = "docs/images/matrix-tui.svg", columnsText = "100", rowsText = "28", ...given] = process.argv.slice(2)
const presses = given.length > 0 ? given : ["down", "right", "right"]
const columns = Number(columnsText)
const rows = Number(rowsText)

// The fixture marks one CLI as missing, to show that state to the tests. The picture
// shows a machine that has each CLI.
const fixture = loadFixture()
const harnesses = fixture.checked.harnesses.map((harness) => ({ ...harness, path: "/usr/local/bin/" + harness.executable }))
const pairs = fixture.checked.pairs.map((pair) => {
  if (pair.harness !== "pi" || pair.state === "refused") {
    return pair
  }
  const notes = pair.notes.filter((note) => !note.includes("CLI is not on PATH"))
  return { ...pair, notes, state: notes.length === 0 ? "ready" : "blocked" }
})
const matrix = { ...fixture.checked, harnesses, pairs }

const { screen } = setupScreen(listEngine([good({ ...matrix, checked: false }), good(matrix)]).engine)
const keys = createKeys(screen)
const app = createTestApp({ columns, rows, theme, view: createView(screen, keys), keys: keys.app })
await screen.start()
app.frame.redraw()
app.settle()
for (const press of presses) {
  app.press(press)
}
app.settle()

// The terminal's palette as one dark theme: the app itself names palette numbers only.
const PALETTE = { 0: "#0d1117", 1: "#ff7b72", 2: "#56d364", 3: "#e3b341", 4: "#79c0ff", 5: "#d2a8ff", 6: "#39c5cf", 7: "#c9d1d9", 8: "#484f58" }
const INK = "#c9d1d9"
const PAPER = "#0d1117"
const CELL = { width: 9, height: 20, baseline: 15 }
const PAD = 18
const BAR = 34

const colour = (value, base) => (value === "default" ? base : (PALETTE[value] ?? String(value)))
const escape = (text) => text.replaceAll("&", "&amp;").replaceAll("<", "&lt;").replaceAll(">", "&gt;")
const parts = []
for (let y = 0; y < rows; y++) {
  const top = BAR + PAD + y * CELL.height
  let run = null
  for (let x = 0; x <= columns; x++) {
    const cell = x < columns ? app.cell(x, y) : null
    const fg = cell === null ? INK : colour(cell.inverse ? cell.bg : cell.fg, cell.inverse ? PAPER : INK)
    const bg = cell === null ? PAPER : colour(cell.inverse ? cell.fg : cell.bg, cell.inverse ? INK : PAPER)
    // One rect for each run of cells with the same background, so no seam shows between cells.
    if (run !== null && run.bg !== bg) {
      parts.push('<rect x="' + (PAD + run.from * CELL.width) + '" y="' + top + '" width="' + (x - run.from) * CELL.width + '" height="' + CELL.height + '" fill="' + run.bg + '"/>')
      run = null
    }
    if (run === null && bg !== PAPER) {
      run = { from: x, bg }
    }
    if (cell === null || cell.text.trim() === "") {
      continue
    }
    const attributes = ['x="' + (PAD + x * CELL.width + CELL.width / 2) + '"', 'y="' + (top + CELL.baseline) + '"', 'fill="' + fg + '"']
    if (cell.bold) attributes.push('font-weight="700"')
    if (cell.dim) attributes.push('opacity="0.55"')
    if (cell.underline) attributes.push('text-decoration="underline"')
    parts.push("<text " + attributes.join(" ") + ">" + escape(cell.text) + "</text>")
  }
}
// Each rect before each glyph: a glyph must not sit under the background of its own run.
parts.sort((a, b) => Number(b.startsWith("<rect")) - Number(a.startsWith("<rect")))

const width = PAD * 2 + columns * CELL.width
const height = BAR + PAD * 2 + rows * CELL.height
const svg = [
  '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 ' + width + " " + height + '" width="' + width + '" height="' + height + '" role="img" aria-labelledby="title desc">',
  '<title id="title">cairn invoke matrix --tui</title>',
  '<desc id="desc">A terminal screen. A table lists four harnesses (codex, claude, antigravity, pi) against three model endpoints (hosted, muse, ollama), each pair marked ready, blocked or refused. Below it, the selected pair, claude on ollama, is drawn as two cards joined by a line that carries the wire API anthropic-messages and the word ready, with the command that runs it.</desc>',
  '<rect width="' + width + '" height="' + height + '" rx="10" fill="' + PAPER + '"/>',
  '<path d="M0 10a10 10 0 0 1 10-10h' + (width - 20) + "a10 10 0 0 1 10 10v" + (BAR - 10) + "h-" + width + 'z" fill="#161b22"/>',
  '<circle cx="20" cy="17" r="6" fill="#ff5f57"/><circle cx="40" cy="17" r="6" fill="#febc2e"/><circle cx="60" cy="17" r="6" fill="#28c840"/>',
  '<text x="' + width / 2 + '" y="22" fill="#8b949e" font-family="ui-sans-serif, system-ui, -apple-system, Segoe UI, sans-serif" font-size="13" text-anchor="middle">cairn invoke matrix --tui</text>',
  '<g font-family="ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, Liberation Mono, DejaVu Sans Mono, monospace" font-size="15" text-anchor="middle">',
  ...parts,
  "</g>",
  "</svg>",
  "",
].join("\n")
writeFileSync(out, svg)
process.stdout.write(out + ": " + columns + " x " + rows + ", " + parts.length + " shapes\n")
