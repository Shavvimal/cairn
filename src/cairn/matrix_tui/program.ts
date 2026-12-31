// The program: it joins the engine, the state and the terminal app, and owns the one
// shutdown (TUI-LIFE-02). main.ts gives it the real parts; a test gives it fakes.
import type { Frame, Key, Theme } from "tui"
import { createMatrixScreen, type Engine } from "./logic.ts"
import { theme } from "./theme.ts"
import { createKeys, createView } from "./view.ts"

/** What the program needs of a running terminal app. The library's runApp gives it. */
export interface TerminalApp {
  stop(): void
  redraw(): void
  /** Settles when the app stops, with its exit code: 130 for a Ctrl+C that nothing took. */
  done(): Promise<number>
}

export interface TerminalAppOptions {
  readonly view: (frame: Frame) => void
  readonly keys: (key: Key) => boolean
  readonly theme: Theme
  /** Runs when a signal ends the app, after the terminal is given back. */
  readonly onSignal: () => void
}

export interface ProgramDeps {
  readonly engine: Engine
  /** The wall clock, in milliseconds. */
  readonly now: () => number
  readonly startApp: (options: TerminalAppOptions) => TerminalApp
  readonly setExitCode: (code: number) => void
  /** Register a function for the exit of the process. It must be synchronous. */
  readonly onProcessExit: (run: () => void) => void
}

export function startProgram(deps: ProgramDeps) {
  let closing = false
  // One shutdown, run once, in a fixed order: stop the read, give the terminal back, set the code.
  function shutdown(code: number) {
    if (closing) {
      return
    }
    closing = true
    screen.dispose()
    app.stop()
    deps.setExitCode(code)
  }

  const screen = createMatrixScreen({
    engine: deps.engine,
    now: deps.now,
    redraw: () => app.redraw(),
    quit: () => shutdown(0),
  })
  const keys = createKeys(screen)
  const app = deps.startApp({
    view: createView(screen, keys),
    keys: keys.app,
    theme,
    // A signal ends the process inside the library: stop the read of the engine first.
    onSignal: () => screen.dispose(),
  })
  // done() takes over Ctrl+C: the library gives the terminal back and this runs the shutdown.
  // The promise does not reject, and shutdown() does nothing on its second call.
  void app.done().then(shutdown)
  // The last guard for an end that passes the shutdown by.
  deps.onProcessExit(() => screen.dispose())
  // start() never rejects: a failed read is a state of the screen.
  const started = screen.start()
  return { screen, shutdown, started }
}
