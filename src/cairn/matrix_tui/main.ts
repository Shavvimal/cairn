// The runner: it checks for a terminal and starts the program with the real parts.
// cairn starts it (cairn invoke matrix --tui) with the command of the engine as its arguments.
// By hand, in a checkout: node main.ts cairn
import { runApp } from "tui"
import { createEngine } from "./engine.ts"
import { startProgram } from "./program.ts"

const PLAIN_COMMAND = "cairn invoke matrix"
const engineCommand = process.argv.slice(2)

// With no terminal, do not start the app (TUI-LIFE-01). isTTY is undefined in a pipe, not false.
if (process.stdin.isTTY !== true || process.stdout.isTTY !== true) {
  process.stderr.write("This screen needs a terminal. The same data as text: " + PLAIN_COMMAND + "\n")
  process.exitCode = 2
} else {
  startProgram({
    engine: createEngine(engineCommand.length > 0 ? engineCommand : ["cairn"]),
    now: () => Date.now(),
    startApp: runApp,
    setExitCode: (code) => {
      process.exitCode = code
    },
    onProcessExit: (run) => process.once("exit", run),
  })
}
