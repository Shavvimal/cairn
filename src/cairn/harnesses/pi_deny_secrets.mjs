// A Pi extension that refuses tool calls on ~/.ssh and on dotenv files (.env, .env.*).
// `cairn invoke deny-secrets` copies it into Pi's extension directory, where every Pi
// session of the user loads it, a `cairn invoke pi` round included.
//
// Pi has no permission settings and no sandbox, so this is the only gate. It reads the
// path of read, edit, write, ls, grep and find, and the text of a bash or powershell
// command. It is a best-effort gate: a command that builds the path at run time, or a
// program that opens the file itself, is not seen.
import { realpathSync } from "node:fs";
import { homedir } from "node:os";
import { basename, resolve, sep } from "node:path";

const PATH_TOOLS = new Set(["read", "edit", "write", "ls", "grep", "find"]);
const SHELL_TOOLS = new Set(["bash", "powershell"]);

// A path segment named .ssh, or a file named .env or .env.<suffix>, as a whole word.
const SHELL_PATTERNS = [
  [/(?:^|[\s"'`=:\/<>|;&(,])\.ssh(?=$|[\/\s"'`;|&)<>,])/, "~/.ssh"],
  [/(?:^|[\s"'`=:\/<>|;&(,])\.env(?:\.[A-Za-z0-9_.-]+)?(?=$|[\s"'`;|&)<>,:])/, "a dotenv file"],
];

// A file-name pattern that selects dotenv files: .env, .env.local, .env*, .env.{a,b}.
const ENV_GLOB = /^\.env(?:$|[.*?[{])/;

function isEnvName(name) {
  return name === ".env" || name.startsWith(".env.");
}

function absolute(path, cwd) {
  let p = path.trim();
  if (p.startsWith("file://")) {
    try {
      p = decodeURIComponent(new URL(p).pathname);
    } catch {
      p = p.slice("file://".length);
    }
  }
  if (p === "~") p = homedir();
  else if (p.startsWith("~/")) p = homedir() + p.slice(1);
  return resolve(cwd, p);
}

/** What a path names that is denied, or undefined: the path as written, and where its links lead. */
export function deniedPath(path, cwd) {
  const sshDir = resolve(homedir(), ".ssh");
  const written = absolute(path, cwd);
  const places = [written];
  try {
    places.push(realpathSync(written));
  } catch {
    // The path names nothing yet: the written form is all there is.
  }
  for (const place of places) {
    if (place === sshDir || place.startsWith(sshDir + sep)) return "~/.ssh";
    if (isEnvName(basename(place))) return "a dotenv file";
  }
  return undefined;
}

/** What a shell command names that is denied, or undefined. */
export function deniedCommand(command) {
  for (const [pattern, what] of SHELL_PATTERNS) {
    if (pattern.test(command)) return what;
  }
  return undefined;
}

/** What one tool call names that is denied, or undefined. */
export function deniedCall(toolName, input, cwd) {
  if (PATH_TOOLS.has(toolName)) {
    if (typeof input.path === "string") {
      const what = deniedPath(input.path, cwd);
      if (what) return what;
    }
    // grep (glob) and find (pattern) can also select files by name.
    const names = toolName === "grep" ? [input.glob] : toolName === "find" ? [input.pattern, input.glob] : [];
    for (const name of names) {
      if (typeof name === "string" && ENV_GLOB.test(basename(name))) return "a dotenv file";
    }
    return undefined;
  }
  if (SHELL_TOOLS.has(toolName) && typeof input.command === "string") {
    return deniedCommand(input.command);
  }
  return undefined;
}

export default function (pi) {
  pi.on("tool_call", async (event, ctx) => {
    const what = deniedCall(event.toolName, event.input ?? {}, ctx.cwd);
    if (!what) return undefined;
    if (ctx.hasUI) ctx.ui.notify(`cairn deny-secrets blocked ${event.toolName}: ${what}`, "warning");
    return {
      block: true,
      reason: `${event.toolName} was blocked: it names ${what}, which the user denies to agents. Do not try another route. Tell the user.`,
    };
  });
}
