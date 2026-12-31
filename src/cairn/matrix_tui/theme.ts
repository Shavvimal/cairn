// Each colour, each mark and each line glyph of the screen, in one place (TUI-VIS-01).
// A view writes no colour value. Grey is the default: a colour says that a pair is ready,
// that something needs attention, or where the selection is.
import { defaultTheme, type StyleInput, type Theme } from "tui"
import { type PairState, type Tone, UnreachableError } from "./logic.ts"

/** The theme of the library follows the palette of the terminal, light or dark. */
export const theme: Theme = { ...defaultTheme }

/** The selected cell. Inverse is an attribute, so the cell also shows with NO_COLOR. */
export const selectedCell: StyleInput = theme.highlight

/** The name of the selected row and of the selected column: the accent, with no underline that would read as a link. */
export const selectedName: StyleInput = theme.primary

/** The mark of a tone. The mark and the word beside it carry the meaning; the colour only helps (TUI-VIS-02). */
export const MARKS: Readonly<Record<Tone, string>> = {
  ok: "✓",
  warn: "⚠",
  fail: "✗",
  no: "✗",
  unknown: "○",
  busy: "…",
  plain: "",
  quiet: "",
}

export function toneStyle(tone: Tone): StyleInput {
  switch (tone) {
    case "ok":
      return theme.success
    case "warn":
      return theme.warning
    case "fail":
      return theme.destructive
    case "no":
    case "unknown":
    case "busy":
    case "quiet":
      return theme.muted
    case "plain":
      return {}
    default:
      throw new UnreachableError(tone)
  }
}

/**
 * The line that joins the two cards of a pair. Its shape says the state with no colour:
 * a full line with an arrow runs, a dashed line waits, and a line with no arrow never runs.
 */
export const ROUTES: Readonly<Record<PairState, { readonly line: string; readonly end: string }>> = {
  ready: { line: "━", end: "→" },
  unchecked: { line: "┄", end: "→" },
  blocked: { line: "╌", end: "→" },
  refused: { line: "·", end: "✗" },
}
