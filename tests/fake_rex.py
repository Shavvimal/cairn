"""A stand-in for the ``rex`` binary: the two commands cairn runs, with scripted answers.

``install`` writes an executable ``rex`` into a directory, to be named by ``REX_BIN_DIR``.
The stand-in appends each argv it gets to ``rex-calls.jsonl`` beside itself.

- ``api call target.resolve`` prints the ``resolve`` answer given to ``install``, or exits
  with ``exit`` and prints ``stderr``.
- ``config check PATH --json`` loads nothing. It follows the rules that the real rex
  and its Lua have. A file with the text ``LUA-ERROR`` has a syntax error, and nothing
  in it runs. The text ``RUNTIME-ERROR`` is an error at that place, and nothing after it
  runs. ``require("cairn")`` needs a ``cairn.lua`` that defines ``M.setup``, and with a
  sound one the config defines the action ``cairn_resume``. A file that says
  ``dofile("PATH")`` is the wrapper of ``cairn rex``: it loads the config at PATH, takes
  the module from the file that its ``package.preload["cairn"]`` loader names with
  ``loadfile``, and has no module at all when that loader only raises. A path that names no file gives ``exists: false``
  and exit 0.
- ``hang`` makes every call ignore SIGTERM and sleep, as a rex that is stuck would.
- ``config_exit`` makes ``config check`` fail with that status and no JSON.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

PANE = "block:00000000-0000-7000-8000-00000000000a"
SESSION = "session:00000000-0000-7000-8000-00000000000b"
LABEL = "🪨 Demo"

_BODY = """
import json, re, sys
from pathlib import Path

here = Path(__file__).parent
script = json.loads((here / "rex-script.json").read_text(encoding="utf-8"))
argv = sys.argv[1:]
with (here / "rex-calls.jsonl").open("a", encoding="utf-8") as log:
    log.write(json.dumps(argv) + "\\n")
args = [a for a in argv if a not in ("--autostart=false", "--timeout", "1s")]
if script.get("hang"):
    import signal, time

    signal.signal(signal.SIGTERM, signal.SIG_IGN)
    time.sleep(60)


def error(message):
    return {"severity": "error", "message": message}


def read(path):
    return path.read_text(encoding="utf-8", errors="replace") if path.is_file() else ""


def module_problem(module, removed):
    if removed:
        return "module cairn.lua not found: it is removed"
    if not module.is_file():
        return "module cairn not found"
    if "LUA-ERROR" in read(module):
        return "cairn.lua:1: syntax error"
    if "function M.setup" not in read(module):
        return "attempt to index a boolean value"
    return None


if args[:3] == ["api", "call", "target.resolve"]:
    if script.get("exit"):
        sys.stderr.write(script.get("stderr", ""))
        sys.exit(script["exit"])
    sys.stdout.write(script["stdout"])
elif args[:2] == ["config", "check"]:
    if script.get("config_exit"):
        sys.stderr.write("Error: rex could not read the file\\n")
        sys.exit(script["config_exit"])
    path = Path(args[2])
    exists = path.is_file()
    text = read(path)
    actions, diagnostics = [], []
    config, module, removed = path, path.parent / "cairn.lua", False
    wrapped = re.search(r'dofile\\("([^"]+)"\\)', text)
    if wrapped:
        config = Path(wrapped.group(1))
        candidate = re.search(r'loadfile\\("([^"]+)"\\)', text)
        removed = 'package.preload["cairn"]' in text and not candidate
        module = Path(candidate.group(1)) if candidate else config.parent / "cairn.lua"
        text = read(config)
    if "LUA-ERROR" in text:
        diagnostics.append(error(f"{config.name}:1: syntax error"))
    elif wrapped or path.name != "cairn.lua":
        steps = sorted((text.find(s), s) for s in ('require("cairn")', "RUNTIME-ERROR") if s in text)
        for _, step in steps:
            problem = "runtime error" if step == "RUNTIME-ERROR" else module_problem(module, removed)
            if problem:
                diagnostics.append(error(f"{config.name}: {problem}"))
                break
            actions.append({"name": "cairn_resume", "source": "cairn.lua:1"})
    print(json.dumps({"path": str(path), "exists": exists, "actions": actions,
                      "diagnostics": diagnostics}))
    sys.exit(1 if diagnostics else 0)
else:
    sys.stderr.write(f"fake rex: unexpected {args}\\n")
    sys.exit(2)
"""


def resolved(session: str = SESSION, label: str = LABEL, pane: str = PANE) -> dict:
    """The answer of ``target.resolve`` for a pane that is open."""
    target = {"kind": "session", "session_id": session, "label": label}
    return {"results": [{"query": pane, "status": "resolved", "target": target}]}


def not_found(pane: str = PANE) -> dict:
    """The answer of ``target.resolve`` for a pane that is closed or closing."""
    reason = f'no open block has ID "{pane}"'
    return {"results": [{"query": pane, "status": "not_found", "reason": reason}]}


def install(
    directory: Path,
    *,
    resolve: dict | None = None,
    stdout: str | None = None,
    exit: int = 0,
    stderr: str = "",
    hang: bool = False,
    config_exit: int = 0,
) -> Path:
    """Write the stand-in into ``directory`` and return the directory."""
    directory.mkdir(parents=True, exist_ok=True)
    text = stdout if stdout is not None else json.dumps(resolve if resolve else resolved())
    script = {
        "stdout": text,
        "exit": exit,
        "stderr": stderr,
        "hang": hang,
        "config_exit": config_exit,
    }
    (directory / "rex-script.json").write_text(json.dumps(script), encoding="utf-8")
    binary = directory / "rex"
    binary.write_text(f"#!{sys.executable}\n{_BODY}", encoding="utf-8")
    binary.chmod(0o755)
    return directory


def calls(directory: Path) -> list[list[str]]:
    """Every argv the stand-in in ``directory`` received, oldest first."""
    log = directory / "rex-calls.jsonl"
    if not log.exists():
        return []
    return [json.loads(line) for line in log.read_text(encoding="utf-8").splitlines()]
