"""Top-level ``cairn`` command - a lazy dispatcher over the per-source CLIs.

``cairn <source> <args…>`` routes to that source's entry point, importing ONLY
the chosen module so a single invocation never pulls in all five sources (and
``cryptography``, and five config reads). ``cairn help`` prints an overview an
LLM agent can read to drive the tool, importing nothing.

Each target reads ``sys.argv`` for its own argparse, so the dispatcher rewrites
``sys.argv`` to drop the ``cairn`` and ``<command>`` tokens before handing off:
``cairn claude export --since 7d`` becomes ``export --since 7d`` for the source.
"""

from __future__ import annotations

import importlib
import sys

# name -> "module:function". Values are strings so nothing imports until dispatch.
from .registry import SOURCES

_SOURCES = {source.source: source.entrypoint for source in SOURCES}

# Top-level orchestration / admin commands.
_ADMIN: dict[str, str] = {
    "hook": "cairn.hooks:main",
    "instructions": "cairn.instructions:main",
    "resume": "cairn.resume:main",
    "sync": "cairn.sync:main",
    "embed": "cairn.sync:embed_main",
    "recall": "cairn.recall:main",
    "doctor": "cairn.admin:doctor_main",
    "config": "cairn.admin:config_main",
    "cron": "cairn.admin:cron_main",
    "invoke": "cairn.invoke:main",
    "agents": "cairn.agents:main",
    "routine": "cairn.routine:main",
    "errors": "cairn.errors:main",
    "rex": "cairn.multiplexers.rex.addon:main",
}

_HELP = """\
cairn - the local interop layer for AI coding agents

usage:
  cairn <command> [args…]

sources (each forwards its remaining args to that source's CLI):
  cairn claude export [--since 7d | --all]   export Claude Code sessions
  cairn claude resume --pick                 resume a Claude session (interactive)
  cairn claude memory import --dry-run       add Claude auto-memory notes as decision rows
  cairn codex export                         export Codex CLI sessions (last 24h)
  cairn antigravity export [--all]           export Google Antigravity (agy) conversations
  cairn cursor export --all                  export Cursor IDE sessions
  cairn granola export --since 2w            export Granola meetings + transcripts
  cairn service-docs export [--clean]        mirror service docs into one collection

shared per-source commands: export, list, context, note, close, log, decide, supersede, forget
  cairn claude list --json
  cairn codex note "got it working"
  cairn codex decide "Use one PR per layer" --kind decision --revisit-by 2026-12-01
  cairn codex forget 3 --reason hallucination
  cairn cursor log --status done --tags "x,y" --rating 8

recall (temporal view over shared exported sessions; topic search runs BM25, hybrid on demand):
  cairn recall list yesterday                sessions from a date window
  cairn recall list "last week" --json       machine-readable session list
  cairn recall expand <source:session-id>           condensed transcript for one session
  cairn recall digest yesterday --all-projects --json   one UTC day condensed, cited by f<N>
  cairn recall frame <source:session-id> N [--frames FILE]   print frame N, check its hash
  cairn recall gaps --json                   what recall cannot see right now
  cairn recall verify FILE --digest DIR [--fix]   check a journal's [SOURCE:ID fN] citations and quotes
  cairn recall decisions [DATE] [--overdue] [--json]   ## Decisions rows across sessions
  cairn recall upgrade-citations [--dry-run] [--json]   give stored citations with a short id the full session id
  cairn recall search "QUERY" -q "VARIANT" --json   one BM25 search per phrasing; hybrid on --deep or too few hits

peer agents (one foreground round per call; run it in the background):
  cairn invoke codex --prompt TEXT [--effort E] [--profile review|edit|full] [--json]
  cairn invoke claude --prompt-file FILE [--model M] [--permission-mode MODE]
  cairn invoke antigravity --prompt TEXT [--model M] [--mode plan|accept-edits|auto]
  cairn invoke codex --resume THREAD_ID --prompt TEXT   follow up in the same thread
  cairn invoke status THREAD_ID [--follow] [--json]     health, progress and answer
  cairn invoke tail THREAD_ID [--round N] [--no-follow]  one line per tool call, until the final event
  cairn invoke wait THREAD_ID [--json]                  block until the round exits, print its result line
  cairn invoke cancel THREAD_ID                         stop a running round
  cairn invoke publish THREAD_ID                        finish pending exports/index
  cairn hook install --harness claude|codex|antigravity  register the session-end hook
  cairn invoke list-models [--json]                     the Codex model catalogue
  cairn invoke matrix [--json] [--tui]                  each harness on each model endpoint, with its state
  cairn invoke discover URL [--name NAME] [--json]      the wire APIs and models a server offers
  cairn invoke deny-secrets [--peer NAME] [--dry-run]   keep each peer away from ~/.ssh and dotenv files

agents (peer runs and subagents of a session):
  cairn agents list [--session SOURCE:ID] [--all] [--json] [--watch]
  cairn agents wait [--session SOURCE:ID | ID...] [--timeout-s N] [--stall-after-s N]

orchestration / admin:
  cairn sync [--hook | --light | --nightly | --cron | --all]   sync every source, then refresh QMD
  cairn embed [--sessions N | --until-complete]   run QMD embed sessions now (drains a backlog)
  cairn hook install [--harness H]           register a host hook / record the launcher
  cairn hook status                          inspect hook runs and the queue
  cairn hook worker                          drain / retry queued sync work
  cairn instructions install --harness claude|codex   add the recall-first block to the user instruction file
  cairn instructions remove --harness claude|codex    delete the block and record an opt-out
  cairn instructions show --harness claude|codex      print the block for a paste by hand
  cairn instructions status [--json]         the block state per harness
  cairn resume <source:session-id>            print the correct native resume command
  cairn doctor [--strict-index]              check install, config, qmd + index, rg, sync schedule, PATH
  cairn config init                          create the per-user config
  cairn config path                          print the resolved config path
  cairn config show [--json]                 print the resolved config + integrations
  cairn config set KEY VALUE                 set one config value (e.g. claude.store …)
  cairn config unset KEY                     remove a routine, routine field or invoke profile
  cairn config add-service-doc NAME PATH     mirror a docs folder into service-docs
  cairn cron install                         install the hourly light sync and the nightly embed jobs
  cairn cron uninstall                       remove the cairn sync jobs (crontab and LaunchAgents)
  cairn cron status [--json]                 the installed sync jobs, the last embed and any owed embed
  cairn routine install NAME                 add the launchd job (macOS)
  cairn routine uninstall NAME               remove the launchd job; stamps are kept
  cairn routine run NAME [--day D] [--force] [--dry-run] [--json]   run due days now
  cairn routine list [--json]                every configured routine
  cairn routine status NAME [--json]         state, stamps, last run; exits 0/1/2
  cairn routine pause NAME --reason TEXT     skip runs until resumed
  cairn routine resume NAME                  remove the pause
  cairn routine kickstart NAME [--force-restart]   ask launchd to start the job now
  cairn errors [CODE] [--json]               what a failure code means and the next step

terminal multiplexer (optional; only for a user of Rex):
  cairn rex install [--dry-run] [--json]     write or update cairn.lua beside the Rex init.lua (action cairn_resume)
  cairn rex status [--json]                  absent, current, stale or foreign; whether init.lua loads it
  cairn rex remove [--dry-run] [--json]      delete the cairn.lua that cairn wrote

other:
  cairn help                                 show this overview
  cairn --version                            print the cairn version

config resolution: $CAIRN_CONFIG, else $XDG_CONFIG_HOME/cairn/config.json
(else ~/.config/cairn/config.json), else the repo root (dev checkouts).
"""


def _resolve(spec: str):
    """Import ``"module:function"`` lazily and return the callable."""
    module_name, func_name = spec.split(":", 1)
    return getattr(importlib.import_module(module_name), func_name)


def _version() -> str:
    from . import __version__

    return __version__


def main() -> None:
    argv = sys.argv[1:]

    if not argv or argv[0] in ("help", "-h", "--help"):
        print(_HELP)
        sys.exit(0)
    if argv[0] in ("--version", "-V"):
        print(f"cairn {_version()}")
        sys.exit(0)

    command, rest = argv[0], argv[1:]
    spec = _SOURCES.get(command) or _ADMIN.get(command)
    if spec is None:
        from . import errors

        known = ", ".join(sorted([*_SOURCES, *_ADMIN, "help"]))
        sys.exit(
            errors.fail(
                "CLI_UNKNOWN_COMMAND",
                f"cairn: unknown command {command!r}.\nknown commands: {known}\n"
                f"run 'cairn help' for usage.",
                exit=2,
            )
        )

    # Re-point argv at the target's own parser, then hand off. Sources call
    # sys.exit() themselves (via cli.run); admin/sync return an int - propagate it.
    sys.argv = [f"cairn {command}", *rest]
    sys.exit(_resolve(spec)())


if __name__ == "__main__":
    main()
