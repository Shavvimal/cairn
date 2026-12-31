# Routines: run a peer on a schedule

A routine runs a prompt through a peer once a day, with a command that decides whether the day is done. This guide describes the current version. Start at the [README](../../README.md); the other guides are listed in the [documents index](../README.md).

## `cairn routine`: run a peer on a schedule

A routine is a named job in config. Once a day, at a local time, launchd starts
`cairn routine run NAME`. The run finds every UTC day in its window that has no done stamp,
refreshes the listed session exports once, and for each day, oldest first, renders a prompt
file, runs an optional `prepare` command, runs `cairn invoke <peer>` and then your
`validate` command. cairn knows nothing about what the peer writes: every path comes from
config. The config template ships one example, which runs nothing until you install it:

```json
"routines": {
  "example-daily": {
    "peer": "claude",
    "prompt_file": "~/projects/site/prompts/daily.md",
    "cd": "~/projects/site",
    "profile": "scheduled",
    "at": "05:20",
    "sources": ["claude", "codex"],
    "outputs": { "journal_dir": "{{DATA_ROOT}}/journal" },
    "validate": ["true"]
  }
}
```

`peer` is `claude` or `codex`. `at` is `HH:MM` local time; the day a run works on is always
`yesterday-utc`. Optional fields: `model`, `catch_up_days` (1 to 30, default 3),
`timeout_s`, `budget_usd_per_day` (Claude only; the remainder for the day goes to
`--max-budget-usd`, a client-side estimate that spend can pass, so leave headroom), `outputs` (named directories, created before each attempt) and
`prepare`. `prepare` and `validate` are argv lists, never shell strings; both run in `cd`.
Path fields expand a leading `~` and `{{DATA_ROOT}}`, nothing else, and must end up absolute.

```bash
cairn routine run example-daily --dry-run   # print each due day's argv and rendered prompt; run nothing
cairn routine install example-daily         # add the launchd job dev.cairn.routine.example-daily
cairn routine kickstart example-daily       # ask launchd to start it now (--force-restart kills a running instance first)
cairn routine status example-daily          # state, config, paths, per-day stamps, last run, cost, log tail (--json, --lines N)
cairn routine status example-daily --json > /tmp/status.json || echo "needs a look"   # exit 0 fresh, 1 needs attention, 2 paused or disabled
cairn routine list [--json]                 # every routine with install state, last exit and state
cairn routine pause example-daily --reason "away this week"   # every run skips until 'cairn routine resume example-daily'
cairn routine run example-daily --day 2026-10-27 --force   # re-run one day as a new attempt
cairn routine uninstall example-daily       # remove the job; stamps, attempts and the log stay
```

The prompt file, each `prepare` and `validate` element and the profile's `extra_args` are
rendered per day and per attempt:

| Variable | Value |
|---|---|
| `{{DAY}}` | the UTC day, `YYYY-MM-DD` |
| `{{DATA_ROOT}}` | the resolved `data_root` |
| `{{ATTEMPT_DIR}}` | `<data_root>/routines/<name>/<DAY>/attempt-<n>` |
| `{{DIGEST_DIR}}` | `<ATTEMPT_DIR>/digest`, created empty before each attempt; pass it to `prepare` as `--out` |
| `{{<KEY>}}` | one per `outputs` key, upper-cased: `journal_dir` gives `{{JOURNAL_DIR}}` |

An unknown variable stops the run with exit 2 and no stamp, because a typo would fail every
day the same way. `cairn invoke` itself never renders a template.

Exit codes are the contract. `prepare` exit 0 continues, exit 3 means the day had no input
(the day is stamped `empty`, and invoke and `validate` are skipped), anything else fails the
day. After an invoke exit 0, `validate` exit 0 stamps the day `done`, exit 3 stamps it
`empty`, and anything else (a timeout or a missing executable too) fails it. A day is done
only after `validate` passes: an invoke that exits non-zero fails the day without running
`validate`. A failed day is retried on the next run, up to 3 counted attempts. The run
stops at its first failed day and defers the rest, so a systemic fault (a logged-out peer, a
broken validator) costs one attempt per run, not one per day. `prepare` has 600 s,
`validate` 900 s.

Catch-up: launchd runs a job whose time passed during sleep once on wake, and coalesces
several missed times into one run. That run picks up every window day still without a done
stamp, so two days asleep cost nothing. A machine that was powered off misses the run
entirely; the next one covers what is still inside `catch_up_days`. An older day shows as
`expired` in `status`, and `cairn routine run NAME --day DATE` recovers it. Sources are
refreshed with `--since` set to the ISO date one day before the oldest due day, so the
window covers the whole UTC day in any time zone. Every listed source must refresh, or each
day fails with `incomplete-input` and no invoke runs.

Each round runs with `--owner routine:<name>`, so the peer session carries that owner label.
A digest leaves these sessions and their subagents out, so one journal run never feeds the
next one; `cairn recall digest DATE --include-routine-sessions` keeps them. One run at a time per routine: a second
start logs `skipped-lock` and exits 0. `routine run` refuses to start inside a peer run.
After 3 consecutive failed runs with a counted failure the routine disables itself, so a
broken validator costs at most 3 peer rounds in a row (a run with a done or empty day resets
the count); `cairn routine resume NAME` clears it.
`cairn routine run NAME --json` prints the run report, which is also `last-run.json`. A
run warns about a digest source that is enabled, not in `sources` and not exported in
the last 24 h (`stale_sources`: `warn`, `refuse` or `ignore`). To be told about each day,
set `terminal_hook`, an argv list whose first element is an absolute path:

```bash
cairn config set routines.example-daily.terminal_hook '["/usr/bin/osascript", "-e", "display notification \"cairn routine finished a day\""]'
```

It runs once per day stamp, with a 10 s timeout, the day's report row on stdin and
`CAIRN_ROUTINE_DAY`, `CAIRN_ROUTINE_OUTCOME`, `CAIRN_ROUTINE_REASON` and the other
`CAIRN_ROUTINE_*` names in its environment. A hook failure is logged and changes nothing
else. Details: [docs/routine-hardening-spec.md](../routine-hardening-spec.md).
State lives in `$XDG_STATE_HOME/cairn/routines/<name>/` (default `~/.local/state`), each
attempt keeps its prompt, args, invoke result, `prepare.out` (the stdout of `prepare`),
`validate.out` and `validate.err` under `{{ATTEMPT_DIR}}`. The stderr of `prepare` goes to
the log, `<data_root>/logs/routine-<name>.log`. Attempt
directories are not pruned in this version.

Scheduling is launchd only (macOS) in this version. On another OS `cairn routine install`
prints the crontab line it would need and exits 2. The step-by-step operator workflow is
[skills/cairn/workflows/routine.md](../../skills/cairn/workflows/routine.md); the design is in
[docs/routine-spec.md](../routine-spec.md).
