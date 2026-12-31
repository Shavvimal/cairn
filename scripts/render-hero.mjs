#!/usr/bin/env node
// Draw the animated banner of README.md (docs/images/hero.gif): a cairn in ASCII characters.
//
//   make hero
//   node scripts/render-hero.mjs docs/images/hero.gif
//
// draw(t) turns a time in seconds into one grid of characters. Headless Chrome paints the
// grids, some on each sheet, and ffmpeg cuts the sheets into frames and writes the GIF.
//
// It needs Node.js 24, Chrome and ffmpeg, and no package. Set CHROME and FFMPEG when they
// are not at the defaults below. The glyphs come from the first font of FONT that the
// machine has, so the committed picture (made on macOS, with Menlo) differs a little from
// one made elsewhere.
import { execFile } from "node:child_process"
import { mkdtempSync, rmSync, statSync, writeFileSync } from "node:fs"
import { availableParallelism, tmpdir } from "node:os"
import { join } from "node:path"
import { pathToFileURL } from "node:url"
import { promisify } from "node:util"

const CHROME = process.env.CHROME ?? "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"
const FFMPEG = process.env.FFMPEG ?? "ffmpeg"
const FONT = "Menlo, 'DejaVu Sans Mono', Consolas, monospace"
const [out = "docs/images/hero.gif"] = process.argv.slice(2)

// The rows sit close together, so that the characters read as one surface and not as lines.
// Each sample below works in pixels, so a round stone stays round in a cell of any shape.
const CELL = { width: 6, height: 10, font: 10.5, baseline: 8 }
const COLUMNS = 200
const ROWS = 41
const WIDTH = COLUMNS * CELL.width
const HEIGHT = ROWS * CELL.height

// GIF counts time in hundredths of a second, so the frame time is a whole number of them.
const FRAME_CS = 7
const FRAMES_PER_SHEET = 8

const PAPER = "#0d1117"
const WORD_INK = "#e6edf3"
const SHADOW_INK = "#30363d"
const STONE_INK = ["#484f58", "#596069", "#6e7681", "#8b949e", "#a9b1ba", "#c9d1d9"]
const MARKER_INK = ["#1b6f77", "#22848c", "#2b9aa3", "#32b0ba", "#39c5cf", "#56d4dd"]
const RAMP = ".:-=+*#%@"

// ---------------------------------------------------------------- the loop, in seconds
// Frame 0 is the finished cairn: a viewer that does not animate shows that frame.
const TURN = { from: 0.2, to: 5 }
const FADE = { from: 5.2, to: 5.7 }
const BUILD = { from: 5.8, each: 0.44, lands: 0.6 }

// The stones, from the bottom. "half" is the half size on each axis, "at" the offset from
// the axis of the stack, "tilt" the lean, "yaw" the direction of the long side.
const STONES = [
  { half: [1.52, 0.42, 1.2], at: [0, 0], tilt: [0.02, -0.03], yaw: 0.3, tone: 0.94 },
  { half: [1.12, 0.36, 0.86], at: [-0.16, 0.08], tilt: [-0.05, 0.06], yaw: 1.1, tone: 1.06 },
  { half: [1.16, 0.32, 0.8], at: [0.1, -0.06], tilt: [0.05, -0.07], yaw: -0.3, tone: 0.92 },
  { half: [0.72, 0.33, 0.58], at: [-0.1, -0.04], tilt: [-0.05, 0.08], yaw: 0.9, tone: 1.08 },
  { half: [0.62, 0.23, 0.44], at: [0.08, 0.04], tilt: [0.05, -0.1], yaw: -0.6, tone: 0.95 },
  { half: [0.4, 0.28, 0.32], at: [-0.02, 0], tilt: [0.02, 0.07], yaw: 0.4, tone: 1.1, marker: true },
]
STONES.reduce((below, stone, index) => {
  stone.seed = index * 2.7 + 1
  stone.reach = Math.max(...stone.half) * 1.15
  // Two flat faces meet a little inside both stones, so no light shows between them.
  stone.rest = below === null ? stone.half[1] : below.rest + (below.half[1] + stone.half[1]) * 0.93
  return stone
}, null)
const BUILT = BUILD.from + BUILD.each * (STONES.length - 1) + BUILD.lands
const FRAMES = Math.round(((BUILT + 0.3) * 100) / FRAME_CS)

const UNIT = 92 // pixels for each unit of length
const AXIS = { x: 282, floor: 362 } // where the axis of the stack meets the floor, in pixels
const PITCH = 0.24 // the camera looks down a little, in radians
const LIGHT = unit([-0.55, 0.58, 0.62]) // from the upper left, in front

// ---------------------------------------------------------------- small maths
function unit([x, y, z]) {
  const length = Math.hypot(x, y, z)
  return [x / length, y / length, z / length]
}
const clamp = (value, low = 0, high = 1) => Math.min(high, Math.max(low, value))
const progress = (t, from, to) => clamp((t - from) / (to - from))
// One steady speed with a soft start and a soft stop, each a sixth of the way.
const steady = (p) => (p < 1 / 6 ? 3.6 * p * p : p > 5 / 6 ? 1 - 3.6 * (1 - p) ** 2 : 1.2 * (p - 1 / 12))
const easeOut = (p) => 1 - (1 - p) ** 3
const turnY = ([x, y, z], angle) => {
  const c = Math.cos(angle)
  const s = Math.sin(angle)
  return [c * x + s * z, y, c * z - s * x]
}

// ---------------------------------------------------------------- one stone
// A point or a direction of the stack, in the axes of the stone.
function toStone(stone, vector) {
  let [x, y, z] = turnY(vector, -stone.yaw)
  const [leanX, leanZ] = stone.tilt
  ;[x, y] = [x * Math.cos(leanZ) + y * Math.sin(leanZ), y * Math.cos(leanZ) - x * Math.sin(leanZ)]
  ;[y, z] = [y * Math.cos(leanX) + z * Math.sin(leanX), z * Math.cos(leanX) - y * Math.sin(leanX)]
  return [x, y, z]
}

// Below zero inside the stone. An ellipsoid with a flatter top and base, and wide lumps.
function surface(stone, x, y, z) {
  const u = x / stone.half[0]
  const v = y / stone.half[1]
  const w = z / stone.half[2]
  const round = Math.sqrt(u * u + w * w)
  const s = stone.seed
  const lumps = 0.05 * Math.sin(2.3 * u + s) * Math.cos(2.1 * w - s) + 0.035 * Math.sin(3.7 * w + 1.9 * v + 2 * s) + 0.025 * Math.sin(4.3 * u - 2.2 * v + 3 * s)
  return (round ** 2.2 + Math.abs(v) ** 2.2) ** (1 / 2.2) - 1 + lumps
}

// The distance along the ray to the stone, or Infinity.
function hit(stone, lift, origin, direction) {
  const [x, y, z] = origin
  const from = [x - stone.at[0], y - stone.rest - lift, z - stone.at[1]]
  const middle = -(from[0] * direction[0] + from[1] * direction[1] + from[2] * direction[2])
  const gap = from[0] ** 2 + from[1] ** 2 + from[2] ** 2 - middle ** 2
  const span = stone.reach ** 2 - gap
  if (span <= 0 || middle + Math.sqrt(span) <= 0) {
    return Infinity
  }
  const o = toStone(stone, from)
  const d = toStone(stone, direction)
  const end = middle + Math.sqrt(span)
  let along = Math.max(0, middle - Math.sqrt(span))
  for (let step = 0; step < 70 && along < end; step++) {
    const value = surface(stone, o[0] + d[0] * along, o[1] + d[1] * along, o[2] + d[2] * along)
    if (value < 0.004) {
      return along
    }
    along += Math.max(0.004, value * stone.half[1] * 0.75)
  }
  return Infinity
}

// About how far a point of the stack is from the surface of a stone.
function gapTo({ stone, lift }, [x, y, z]) {
  return surface(stone, ...toStone(stone, [x - stone.at[0], y - stone.rest - lift, z - stone.at[1]])) * stone.half[1]
}

// Lambert light on the point where the ray meets the stone, 0 to 1.
function shade(stone, lift, point, light, others) {
  const p = toStone(stone, [point[0] - stone.at[0], point[1] - stone.rest - lift, point[2] - stone.at[1]])
  const here = surface(stone, ...p)
  const step = 0.01
  const normal = unit([surface(stone, p[0] + step, p[1], p[2]) - here, surface(stone, p[0], p[1] + step, p[2]) - here, surface(stone, p[0], p[1], p[2] + step) - here])
  const l = toStone(stone, light)
  const facing = Math.max(0, normal[0] * l[0] + normal[1] * l[1] + normal[2] * l[2])
  const start = point.map((value, axis) => value + light[axis] * 0.05)
  const hidden = facing > 0 && others.some((other) => other.stone !== stone && hit(other.stone, other.lift, start, light) < Infinity)
  // Less light reaches the joint between two stones. This dark line tells them apart.
  const out = point.map((value, axis) => value + 0.1 * (light[axis] + (axis === 1 ? 0 : value - stone.at[axis / 2]) / stone.half[0]))
  const joint = Math.min(1, ...others.filter((other) => other.stone !== stone).map((other) => clamp(0.1 + 5 * gapTo(other, out))))
  // The grain belongs to the stone and turns with it, so the turn shows and nothing shimmers.
  const grain = 0.07 * Math.sin(p[0] * 6.1 + stone.seed) * Math.sin(p[2] * 5.7 - stone.seed)
  return clamp((0.2 + 0.8 * facing * (hidden ? 0.45 : 1) + grain) * stone.tone * joint)
}

// ---------------------------------------------------------------- the word
// One mark for each square of 2 x 1 cells.
const WORD = { column: 103, row: 13, ink: "#", shadow: ":" }
const LETTERS = [
  ["", "", "", ".######.", "########", "##....##", "##", "##", "##", "##", "##....##", "########", ".######."],
  ["", "", "", ".######.", "########", "......##", ".#######", "########", "##....##", "##....##", "##....##", "########", ".#######"],
  ["##", "##", "", "##", "##", "##", "##", "##", "##", "##", "##", "##", "##"],
  ["", "", "", "##.###", "######", "###", "##", "##", "##", "##", "##", "##", "##"],
  ["", "", "", "##.####.", "########", "###..###", "##....##", "##....##", "##....##", "##....##", "##....##", "##....##", "##....##"],
]

function drawWord(grid) {
  const marks = []
  let left = WORD.column
  for (const letter of LETTERS) {
    letter.forEach((line, y) => {
      for (let x = 0; x < line.length; x++) {
        if (line[x] === "#") marks.push([left + x * 2, WORD.row + y], [left + x * 2 + 1, WORD.row + y])
      }
    })
    left += (Math.max(...letter.map((line) => line.length)) + 2) * 2
  }
  // The shadow falls to the lower right, away from the light on the stones.
  for (const [x, y] of marks) grid[y + 1][x + 2] = [WORD.shadow, SHADOW_INK]
  for (const [x, y] of marks) grid[y][x] = [WORD.ink, WORD_INK]
}

// ---------------------------------------------------------------- one frame
// The places in a cell where a ray goes through: two columns of three.
const SAMPLES = [1 / 6, 3 / 6, 5 / 6].flatMap((y) => [[0.25, y], [0.75, y]])
const SOFT = [[0, 0, 0], [0.16, 0, 0.1], [-0.16, 0, -0.1], [0.1, 0, -0.16], [-0.1, 0, 0.16]]

// How high above its place each stone is, and how much of it shows, 0 to 1.
function placed(t) {
  return STONES.map((stone, index) => {
    if (t < BUILD.from) {
      return { stone, lift: 0, seen: 1 - progress(t, FADE.from, FADE.to) }
    }
    const from = BUILD.from + BUILD.each * index
    const p = progress(t, from, from + BUILD.lands)
    return { stone, lift: 0.7 * (1 - easeOut(p)), seen: clamp(p * 2) }
  }).filter((item) => item.seen > 0)
}

function drawCell(column, row, items, angle, light) {
  const rays = SAMPLES.map(([fx, fy]) => {
    const right = ((column + fx) * CELL.width - AXIS.x) / UNIT
    const up = (AXIS.floor - (row + fy) * CELL.height) / UNIT
    const origin = turnY([right, up * Math.cos(PITCH) + 9 * Math.sin(PITCH), 9 * Math.cos(PITCH) - up * Math.sin(PITCH)], -angle)
    const direction = turnY([0, -Math.sin(PITCH), -Math.cos(PITCH)], -angle)
    let near = Infinity
    let found = null
    for (const item of items) {
      const along = hit(item.stone, item.lift, origin, direction)
      if (along < near) {
        near = along
        found = item
      }
    }
    const at = (along) => origin.map((value, axis) => value + direction[axis] * along)
    if (found !== null) {
      return { item: found, value: shade(found.stone, found.lift, at(near), light, items) * found.seen }
    }
    const floor = at(-origin[1] / direction[1])
    let dark = 0
    for (const [dx, dy, dz] of SOFT) {
      const to = unit([light[0] + dx, light[1] + dy, light[2] + dz])
      dark += Math.max(0, ...items.map((item) => (hit(item.stone, item.lift, floor, to) < Infinity ? item.seen : 0))) / SOFT.length
    }
    // The shadow gets thin away from the stones, so it has no hard end.
    return { item: null, dark: dark * clamp(2.4 - 0.8 * Math.hypot(floor[0], floor[2])) }
  })
  const stones = rays.filter((ray) => ray.item !== null)
  if (stones.length < 2) {
    const dark = rays.reduce((sum, ray) => sum + (ray.dark ?? 0), 0) / rays.length
    return dark < 0.12 ? null : [dark < 0.45 ? "." : dark < 0.8 ? ":" : "-", SHADOW_INK]
  }
  // A cell on the line between two stones stays nearly empty, so each stone keeps its outline.
  const seam = stones.some((ray) => ray.item !== stones[0].item) ? 0.3 : 1
  const value = (seam * stones.reduce((sum, ray) => sum + ray.value, 0)) / stones.length
  if (value < 0.05) {
    return null
  }
  const marker = stones.filter((ray) => ray.item.stone.marker).length * 2 > stones.length
  const ink = marker ? MARKER_INK : STONE_INK
  const colour = ink[Math.min(ink.length - 1, Math.floor(value * ink.length))]
  // On the outline, a character that fills the covered part of the cell keeps the edge smooth.
  const top = rays.slice(0, 2).every((ray) => ray.item === null)
  const low = rays.slice(4).every((ray) => ray.item === null)
  if (top && value > 0.2) {
    return [rays.slice(2, 4).some((ray) => ray.item !== null) ? (value > 0.5 ? "o" : "-") : value > 0.5 ? "_" : ".", colour]
  }
  if (low && value > 0.12) {
    return [value > 0.5 ? '"' : "'", colour]
  }
  return [RAMP[Math.min(RAMP.length - 1, Math.floor(value * RAMP.length))], colour]
}

function draw(t) {
  const angle = 2 * Math.PI * steady(progress(t, TURN.from, TURN.to))
  // The camera and the light stand still. The rays turn the other way, not the stones.
  const light = turnY(LIGHT, -angle)
  const items = placed(t)
  const grid = Array.from({ length: ROWS }, () => new Array(COLUMNS).fill(null))
  for (let row = 0; row < ROWS; row++) {
    for (let column = 0; column < WORD.column - 4; column++) {
      grid[row][column] = items.length === 0 ? null : drawCell(column, row, items, angle, light)
    }
  }
  drawWord(grid)
  return grid
}

// ---------------------------------------------------------------- paint and encode
const run = promisify(execFile)
const chromeWorkers = Math.min(4, availableParallelism())

// Each glyph goes to the whole pixel of its cell, so a cell that does not change has the
// same pixels in the next frame and costs no bytes in the GIF.
function sheetPage(grids) {
  const cells = grids.flatMap((grid, index) => grid.flatMap((line, y) => line.flatMap((cell, x) => (cell === null ? [] : [[x, index * ROWS + y, ...cell]]))))
  return [
    '<!doctype html><meta charset="utf-8"><style>html,body{margin:0;background:' + PAPER + '}canvas{display:block}</style>',
    '<canvas width="' + WIDTH + '" height="' + HEIGHT * FRAMES_PER_SHEET + '"></canvas><script>',
    'const g = document.querySelector("canvas").getContext("2d")',
    'g.font = "bold ' + CELL.font + "px " + FONT + '"; g.textAlign = "center"; g.textBaseline = "alphabetic"',
    "for (const [x, y, text, ink] of " + JSON.stringify(cells) + ") {",
    "  g.fillStyle = ink; g.fillText(text, x * " + CELL.width + " + " + CELL.width / 2 + ", y * " + CELL.height + " + " + CELL.baseline + ")",
    "}</script>",
  ].join("\n")
}

// Each ink in ten steps from the paper, for the smooth edge of the glyphs, and one
// transparent entry for the pixels that stay the same. A palette counted from the frames
// would give the small cyan stone away to the greys.
function writePalette(path) {
  const rgb = (hex) => [1, 3, 5].map((from) => parseInt(hex.slice(from, from + 2), 16))
  const paper = rgb(PAPER)
  const inks = [WORD_INK, SHADOW_INK, ...STONE_INK, ...MARKER_INK].map(rgb)
  const mixes = inks.flatMap((ink) => Array.from({ length: 10 }, (_, step) => paper.map((value, channel) => Math.round(value + ((ink[channel] - value) * (step + 1)) / 10))))
  const entries = [paper, ...mixes].map((colour) => [...colour, 255])
  while (entries.length < 255) entries.push([...paper, 255])
  entries.push([0, 0, 0, 0])
  const header = "P7\nWIDTH 16\nHEIGHT 16\nDEPTH 4\nMAXVAL 255\nTUPLTYPE RGB_ALPHA\nENDHDR\n"
  writeFileSync(path, Buffer.concat([Buffer.from(header), Buffer.from(entries.flat())]))
}

const work = mkdtempSync(join(tmpdir(), "cairn-hero-"))
try {
  const grids = Array.from({ length: FRAMES }, (_, index) => draw((index * FRAME_CS) / 100))
  const queue = Array.from({ length: Math.ceil(FRAMES / FRAMES_PER_SHEET) }, (_, index) => index)
  const paint = async (worker) => {
    for (let sheet = queue.shift(); sheet !== undefined; sheet = queue.shift()) {
      const name = join(work, "sheet-" + String(sheet).padStart(3, "0"))
      writeFileSync(name + ".html", sheetPage(grids.slice(sheet * FRAMES_PER_SHEET, (sheet + 1) * FRAMES_PER_SHEET)))
      await run(CHROME, ["--headless=new", "--disable-gpu", "--hide-scrollbars", "--no-first-run", "--force-device-scale-factor=1", "--user-data-dir=" + join(work, "chrome-" + worker), "--window-size=" + WIDTH + "," + HEIGHT * FRAMES_PER_SHEET, "--screenshot=" + name + ".png", pathToFileURL(name + ".html").href])
      statSync(name + ".png") // Chrome can end with code 0 and no picture
    }
  }
  await Promise.all(Array.from({ length: chromeWorkers }, (_, worker) => paint(worker)))
  const frames = "untile=1x" + FRAMES_PER_SHEET + ",trim=end_frame=" + FRAMES + "[frames]"
  const palette = join(work, "palette.pam")
  writePalette(palette)
  await run(FFMPEG, ["-y", "-v", "error", "-framerate", "100/" + FRAME_CS * FRAMES_PER_SHEET, "-i", join(work, "sheet-%03d.png"), "-i", palette, "-filter_complex", frames + ";[frames][1:v]paletteuse=dither=none:diff_mode=rectangle", "-loop", "0", out])
} finally {
  rmSync(work, { recursive: true, force: true })
}
const seconds = (FRAMES * FRAME_CS) / 100
process.stdout.write(out + ": " + WIDTH + " x " + HEIGHT + ", " + FRAMES + " frames, " + seconds.toFixed(2) + " s, " + Math.round(statSync(out).size / 1024) + " KiB\n")
