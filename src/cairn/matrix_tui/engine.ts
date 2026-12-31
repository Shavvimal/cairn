// The channel to the engine: it runs "cairn invoke matrix --json" and checks the answer.
// The stdio of the child is piped, so nothing but the app writes to the terminal (TUI-ARCH-07).
import { execFile, type ExecFileException } from "node:child_process"
import { type Engine, parseMatrix } from "./logic.ts"

/** A checked read asks each server for up to 3 s, all at once. This leaves room for a slow start. */
export const READ_TIMEOUT_MS = 30_000
const MAX_OUTPUT_BYTES = 4 * 1024 * 1024

/** Why a read failed, in one line: the engine's own error line when it wrote one. */
function failureText(error: ExecFileException, stderr: string, stopped: boolean, timeoutMs: number): string {
  if (error.killed === true && !stopped) {
    return "the engine did not answer in " + timeoutMs / 1000 + " s"
  }
  const lines = stderr.split("\n").filter((line) => line.trim() !== "")
  // A warning can come before the error: the line that starts with "Error:" is the cause.
  return lines.find((line) => line.startsWith("Error:")) ?? lines[0] ?? error.message
}

/** command is the argv that starts this cairn, for example ["cairn"] or ["python", "-P", "-m", "cairn"]. */
export function createEngine(command: readonly string[], timeoutMs: number = READ_TIMEOUT_MS): Engine {
  return {
    read: (check, signal) =>
      new Promise((resolve) => {
        const [file, ...rest] = command
        if (file === undefined) {
          resolve({ ok: false, error: "no command for the cairn engine was given" })
          return
        }
        const args = [...rest, "invoke", "matrix", "--json", ...(check ? [] : ["--no-check"])]
        // The read changes nothing, so a child that must stop is killed outright.
        const options = { signal, timeout: timeoutMs, maxBuffer: MAX_OUTPUT_BYTES, killSignal: "SIGKILL" as const }
        execFile(file, args, options, (error, stdout, stderr) => {
          if (error !== null) {
            resolve({ ok: false, error: failureText(error, stderr, signal.aborted, timeoutMs) })
            return
          }
          resolve(parseMatrix(stdout))
        })
      }),
  }
}
