# Rex support

Date: 2026-12-08. Checked against Rex for Mac 1.0.0, Rex server 1.0.1, API revision 31,
on macOS. Implemented in 2.25.0.

Rex is a terminal multiplexer with a server that keeps sessions alive. It has a command
line (`rex`), a server API, a Lua configuration file and an iPhone client. This document
says what cairn does with it, where the code is, and what was checked with a real Rex.

## 1. What a user gets

1. **Each exported session says where it ran.** The session-end hook reads the pane it
   runs in and stores four keys in the document: `multiplexer`, `multiplexer_pane`,
   `multiplexer_session` and `multiplexer_session_label`. `cairn recall list` shows them
   and filters on the session.
2. **A resume picker in Rex.** The action `cairn_resume` lists recent sessions. A pick
   focuses the pane that already runs the session, or opens a new tab with the command
   that `cairn resume` gives.
3. **A headless peer does not inherit the caller's pane.** `cairn invoke` and routine
   children start without `OSC7577_TOKEN`, `REX_BLOCK`, `REX_SESSION` and `REX_CLIENT`.
4. **One command keeps the add-on current.** `cairn rex install` writes or replaces the
   Lua module, `cairn rex status` says whether it is stale, `cairn rex remove` deletes it.

For a user without Rex there is no new config key and no call to `rex`. One output
changes: `cairn recall list --json` rows gain a `placement` key, which is `null`.

## 2. What kind of thing Rex is to cairn

Rex is not a source: it produces no sessions. It is not a harness: it runs no agent and
hosts no skill. It is the place a session runs. cairn calls that a **multiplexer**, the
word Rex uses for itself, and the same word fits tmux and zellij: each has sessions,
windows or tabs, and panes.

The word "terminal" was not used for the package: in this codebase it already means
"final", as in the `terminal_hook` of a routine.

### The design decision

- **Problem.** The multiplexer varies (none for most users, Rex today, another one
  later). The hook, the queue, the exporter and `cairn invoke` must stay as they are.
- **Layer.** An adapter: it talks to an outside program and to the user's files.
- **Decision.** A partial boundary. One package, `cairn.multiplexers`, is what the rest
  of cairn imports. One adapter package, `cairn.multiplexers.rex`, holds every Rex fact.
  The stored keys and the `Placement` type name no multiplexer.
- **Why.** The stored format is the one part that is expensive to change later, so it is
  general now. Code is cheap to change, so it is not: there is no protocol class and no
  registry row for one adapter.
- **Cost.** One package root that hands on two names, and one small data module.
- **Rejected.** A `HarnessSpec` or `Source` row (Rex is neither). A registry with a
  protocol and a loader (one adapter does not justify it). Rex names in `hooks.py` and
  `invoke.py` (the second multiplexer would then edit both). `rex_*` keys in the
  documents (a second multiplexer would add a second key set and a second filter).
- **Revisit when** a second multiplexer is added. `capture` then asks each adapter in
  turn and `PEER_SCRUB_ENV` joins their names, both in `multiplexers/__init__.py`.

### Where the code is

| Path | Holds |
| --- | --- |
| `src/cairn/multiplexers/__init__.py` | The two names the rest of cairn uses: `capture` and `PEER_SCRUB_ENV`, and the types |
| `src/cairn/multiplexers/base.py` | `Placement` and `Capture`, plain data |
| `src/cairn/multiplexers/rex/environment.py` | The variables Rex sets, the lookup of the `rex` binary, one bounded read-only `rex` call |
| `src/cairn/multiplexers/rex/placement.py` | The pane from `REX_BLOCK`, the session from `target.resolve` |
| `src/cairn/multiplexers/rex/addon.py` | `cairn rex install`, `cairn rex status`, `cairn rex remove` |
| `src/cairn/multiplexers/rex/cairn.lua` | The Lua module that Rex loads |

`tests/test_architecture.py` holds the rule: only `cairn.multiplexers` and the
dispatcher import an adapter, and no module outside an adapter writes one of its
variable names.

## 3. The placement

### Capture

The hook process is the only cairn process that runs in the session's pane. One worker
drains the requests of every session, `cairn invoke` exports a peer's session from the
caller's process, and a cron export has no pane at all. So the placement starts in
`hooks.handle` and travels in the queued request.

It is read in two steps, in two processes:

1. **The hook reads its environment and starts nothing** (`multiplexers.capture`). The
   host gives a session-end hook 3 s, so the hook must not wait for Rex. It records the
   pane (`REX_BLOCK`) and the two variables that lead back to the pane's server
   (`REX_BIN_DIR`, `REX_SERVER`), and saves them with the request in one write:
   `placement`, `placement_env`. A value of `REX_BLOCK` that is not `block:<uuid>`
   gives no placement and a `placement_problem`.
2. **The worker asks Rex** (`multiplexers.locate`), as its first step for that request,
   because the pane can close at any moment. The worker is detached and has no
   deadline. It makes one call:
   `rex --autostart=false --timeout 1s api call target.resolve` with `kinds: ["session"]`
   and the pane id as the query. The answer is the session id and its label. The call
   took about 20 to 50 ms on the test machine.

Details of the call:

- `--autostart=false` matters: without it a `rex` command starts a server when none
  runs.
- It is bounded: `rex` gets 1 s for the server, is stopped 0.25 s later if it has not
  exited, and each step of that stop takes at most 0.1 s. A `rex` that hangs holds the
  worker for about 2 s.
- The binary is `$REX_BIN_DIR/rex` from the request first, then `PATH`. The worker
  inherits the environment of the hook that started it, which can be another session's
  pane or no pane, so the values in the request win over the worker's own.
- The session is the one that holds the pane when the worker asks. A tab can move to
  another session while its program runs, so nothing read at the start is used.
- A label that is not one printable line is not stored. The session id is kept.

If the session cannot be read (the pane closed with the agent, the server is down, no
binary), the pane alone is stored, and the request holds the reason as
`placement_problem`, which `cairn hook status` prints. The export does not depend on
Rex. If the worker cannot write the placement into the document, the document is
indexed all the same and the request then fails with that reason. A retried request
that has no session yet asks Rex again. A session that an earlier attempt found is
kept as it is.

Two limits of the timing. A worker that is busy with an earlier export asks Rex later,
and the pane can close in that time. And the answer of Rex is written to the request
file only when the attempt ends: a worker that dies during the export loses it.

### Storage

The keys are part of the preserved tail of the front matter, after `owner`:

```yaml
multiplexer: "rex"
multiplexer_pane: "block:00000000-0000-7000-8000-00000000000a"
multiplexer_session: "session:00000000-0000-7000-8000-00000000000b"
multiplexer_session_label: "Demo"
```

- They follow the `owner` precedent: a tool sets them, each is written only when it
  holds text, and every later export carries them forward. A document without them is
  byte-identical to an export of 2.24.0. `cairn_schema` stays 2 and nothing is
  re-exported.
- A placement replaces all four keys, so a session that is resumed in another pane
  never keeps the session of the old one, and a new session never keeps the label of
  the old one. There is one exception: a placement without a session, in the pane that
  the document already names, keeps the stored session and label. That is the last
  known session of the pane, not a fresh answer.
- The label is a snapshot. Rex lets the user rename a session and lets two sessions
  share a label, so the id is the key and the label is for people.
- The worker writes them with `mutations.set_placement` between the export and the
  index update.

### Recall

- `cairn recall list ... --json` rows have `placement`: an object with `multiplexer`,
  `pane`, `session` and `session_label`, or `null`.
- Text rows show ` rex=LABEL` (the pane id when there is no label).
- `--multiplexer-session VALUE` keeps the sessions whose stored session id or label is
  `VALUE`. Case is ignored. An empty value is refused (exit 2): an unset shell variable
  must not list every session.

## 4. The peer environment

`invoke.SCRUBBED_ENV` gains the names of `multiplexers.PEER_SCRUB_ENV`. Routine
children use the same list.

| Variable | Why a peer must not have it |
| --- | --- |
| `OSC7577_TOKEN` | It signs a resume report. Its holder can register a command that Rex runs again after a restart. The protocol says a program should remove it from a child that it restricts |
| `REX_BLOCK` | The default target of `rex send`, `rex capture` and others. Rex's own agent hook tells an agent that this is "your pane", so a peer would act on the caller's pane |
| `REX_SESSION`, `REX_CLIENT` | The same kind of default target. Rex does not set them in a pane today |

`REX_SERVER` and `REX_BIN_DIR` stay. The socket is open to every process of the user
anyway, and a peer without `REX_SERVER` would point `rex` at the default server, or
start one.

## 5. The add-on

### What it does

`cairn.lua` defines one action, `cairn_resume`, with two optional arguments: `window`
(a date expression, default `last week`) and `ref` (a session reference, which skips
the picker).

1. It runs `cairn recall list WINDOW --all-projects --json` and keeps the Claude Code, Codex and
   Antigravity sessions that are not subagents, newest first.
2. It shows them with `rex.ui.pick`. Every connected Rex app gets the picker, a phone
   included, and the first answer wins.
3. It runs `cairn resume REF --json`, which checks the reference and gives the command
   and the directory of that one session.
4. It looks for a pane whose program reported that command to Rex
   (`program_resume_records`): the same program, by name, and then the same arguments.
   If it finds one, it focuses that pane. A pane that closed during the search is
   passed over. A pane that cannot be asked for another reason stops the action, so
   that no second copy starts beside a session that might be live.
5. Otherwise it opens a new tab with that command in that directory. The tab stays open when the agent exits, so a failed resume shows its
   error.

A failure raises an error that names the command and what it printed.

### Why cairn owns one file and never edits init.lua

Rex loads one file, `init.lua`, and `require` finds a module only beside it. So the
add-on is `cairn.lua` in that directory, and the user's `init.lua` holds two lines:

<!-- cairn-cli: skip -->
```lua
require("cairn").setup{ cairn = "/absolute/path/to/cairn" }
rex.bind("ctrl+cmd+r", "cairn_resume")
```

`cairn rex install` prints these lines with the path of the cairn command, and the user
adds them once. cairn does not write them, for three reasons:

- The key is the user's choice, so one line in `init.lua` is the user's anyway.
- The settings then sit outside the file that an update replaces. An update can never
  overwrite them.
- cairn needs no marker parsing, no ledger and no opt-out record. The module is the
  shipped file, byte for byte: that is what `current` means.

The cost: `cairn rex remove` cannot delete the two lines. It refuses while `init.lua`
still loads the module (see "Checks" below), and says so.

The alternative, a marked block in `init.lua` as `cairn instructions` does for
`CLAUDE.md`, was rejected for this version. It can be added later without a change to
the module.

### States

| State | Meaning | `install` | `remove` |
| --- | --- | --- | --- |
| `absent` | no `cairn.lua` beside `init.lua` | writes it | nothing to do, exit 0 |
| `current` | the file is the shipped text | writes nothing, keeps the mtime | deletes it |
| `stale` | the file starts with cairn's marker line and differs from the shipped text | replaces it | deletes it |
| `foreign` | a file without the marker line, a file that cannot be read, or a link that leads nowhere | refuses, exit 1 | refuses, exit 1 |

The marker is the first line, `-- cairn:rex-addon vN`. `N` rises when the text
changes, and a pinned hash in `tests/test_rex_addon.py` fails when the text changes
without it. A hand edit of an owned file reads as `stale` and is replaced: the first
line of the file says so, and `--dry-run` shows the diff.

`cairn rex status` exits 0 for every state of the files. `--json` gives `path`,
`state`, `reason` (why a file is foreign), `installed_version`, `shipped_version`,
`loaded` (whether `init.lua` defines the action; `null` when `rex` was not found or
could not be asked) and `problems` (the errors that `rex` reports for `init.lua`, or
why it could not be asked).

### Checks

Every change is checked before it is made, with `rex config check`, which loads a file
as Rex would and changes nothing:

1. The shipped module alone, as a draft in a temporary directory. A module that this
   `rex` does not load is not written.
2. The user's config, loaded in place with only `cairn.lua` swapped. `rex` loads a
   wrapper of two or three lines from a temporary directory. The wrapper sets
   `package.path` to what Rex gives the real config (the directory of `init.lua` and
   nothing else), and runs the real `init.lua` with `dofile`. So every other module,
   link and sub-directory is what Rex itself sees, nothing is copied, and no file of
   the wrapper can stand in for a module of the user. Only `require("cairn")` is
   redirected, through `package.preload`, which Lua asks before any path: to the
   candidate file, or to a loader that raises for a removal. A config that changes
   `package.path` itself still gets the candidate. A config that clears that entry of
   `package.preload` takes the redirection away: the wrapper sees it after the load and
   raises, so the change is refused as one that cannot be checked.
3. The config is loaded twice in this way: as it is, and with the change. If the change
   gives it an error that it does not have now, cairn changes nothing and exits 1
   (`REX_CONFIG_BROKEN`). A config that does not load takes the user's own keys and
   resume rules with it.
4. When the errors are the same with and without the change, the change is made and a
   note names them. An error stops Lua, so it hides the lines after it from the check:
   a syntax error in `init.lua` hides a loader line, and `remove` then cannot know
   that the line is there.

The write is the last change. A failed check, a `rex` that fails, or a command that is
stopped before the write leaves every file as it was, so there is nothing to undo. Just
before the write, cairn compares the file with the bytes it read at the start: a file
that an editor or a dotfiles tool changed, removed or created during the checks is left
alone (`REX_ADDON_FOREIGN`). The comparison and the write are two steps, so a change in
the instant between them is not caught. A `rex` command that fails is `REX_UNAVAILABLE`, and an error
of the operating system is `REX_ADDON_FAILED`. With `--json` each refusal prints the
failure object of the error registry.

A module that a user links under a second name is outside this check: only
`require("cairn")` is swapped.

So `install` and `remove` need the `rex` binary and an existing Rex config directory,
and fail with `REX_UNAVAILABLE` without them. cairn never creates the directory.

cairn does not run `rex config reload`. A reload changes the keys of every connected
app, so the user runs it.

### Update path

A change of `cairn.lua` in a pull request raises the version in its first line. After
`uv tool upgrade cairn` to a release that changed the module, `cairn rex status` says
`stale` and `cairn rex install` replaces the file. A release that did not change it
leaves the state `current`. The update workflow of the setup skill runs these two commands. It
never installs the add-on for a user who does not have it.

## 6. What was checked with a real Rex

| Fact | How |
| --- | --- |
| A pane's program has `REX_BLOCK`, `REX_BIN_DIR`, `REX_SERVER` and `OSC7577_TOKEN`, and no `REX_SESSION` | Read from the environment of a tool process of Claude Code in a pane |
| `target.resolve` with `kinds: ["session"]` answers a pane id with its session id and label. A closed pane gives `not_found` and exit 0 | Run against a live server |
| `rex config check` of a wrapper that runs the real `init.lua` with `dofile` gives the same bindings and actions as a check of `init.lua` itself, loads a candidate module through `package.preload`, and reports a removed module in the same way | Run with the real `rex` on a config with a sibling module, a module in a sub-directory, one behind a relative link, a module of the user named `check`, and a config that replaces `package.path` |
| A pane that is closed answers `block.method` with an error that holds `code=not_found` | Run against a live server with an id that names no pane |
| An action reaches only its own session: `session.list_blocks` on another session fails with "stream is not attached to session" | Run on a separate test server with two sessions |
| `session.attach_all` opens every session to that one run of the action, and the next run starts unattached again | The same test server, three runs in a row |
| The action opens a tab with the label, directory and command from `cairn resume`, and the tab becomes the active one | The same test server, with a stand-in for `cairn` |
| The action finds the pane of a running Claude Code session through `program_resume_records` and returns that pane | Run on a live server against a real session, with `ref=` |
| A failing `cairn` command, a bad reference and a picker with no app each raise an error with the cause | The same test server |
| `cairn rex install`, `status` and `remove`: write, unchanged, stale, replace, a remove that is refused while `init.lua` loads the module, a foreign file | Run with the real `rex` binary in a temporary config directory |
| `rex` loads `cairn.lua`, and the item builder and `setup` give the expected values | `tests/test_rex_addon.py`, class `TestWithRealRex`, which runs where `rex` is installed |
| The action itself: every project is listed, cairn names the session first, a live pane is matched on the whole command, a new tab gets the command, folder and label, a refused reference and a cancelled picker | The same class, with stand-ins for the Rex calls and the real Lua of `rex` (`tests/fixtures/rex/action_test.lua`) |
| A `rex` that ignores SIGTERM is stopped in under 2.5 s, and the hook itself runs no `rex` | `tests/test_multiplexers.py` and `tests/test_hooks.py`, with a stand-in binary |
| A short reference focuses the live pane and opens no second tab. A reference with a wrong source is refused | Run on a live server against a real session |

Not checked:

- The picker in the Rex app from a key or the palette. A run without an app answers
  `no_client`, which was checked.
- `session.select`, which brings the app to the tab after a key or palette run.
- The stamp from a real session-end hook of Claude Code, Codex or Antigravity. The
  capture and the lookup were run with the pane's variables and the real `rex` binary.
- Whether pane and session ids survive a restart of the Rex server. The Rex docs say an
  id never changes.
- Anything on a remote Rex server.

## 7. Limits

- Only a program that reports a resume command to Rex is found in a live pane. Claude
  Code does. For a Codex or Antigravity session that still runs, the action opens a
  second tab.
- A live pane is matched on the whole command that `cairn resume` gives (the program
  by name, the resume word and the full id, in that order), so an id inside another
  argument does not match. A program that reports its resume command with a flag
  before the resume word is not found, and the action opens a second tab for it.
- To find a live pane the action asks each terminal pane of each session in turn. The
  scan has no limit of its own besides the 30 s of the action.
- The placement is the last place the session ended in Rex. A later rename or move in
  Rex does not change the stored keys.
- The scrub is not a sandbox. A peer keeps `REX_SERVER` and can name a pane on purpose.
- A Rex action has 30 s. Each cairn command in it has 10 s. Time in the picker does not
  count.
- The picker shows times in UTC, as `cairn recall list` gives them.
- The Rex server does not have the `PATH` of the user's shell. The `setup` line takes
  the absolute path of `cairn` for that reason.
- cairn hooks the end of a session only. A session whose pane closes with it is stored
  with the pane and no session.

## 8. Not in this version

- A placement read at the start of a session, which would also give the session of a
  pane that closes with its agent.
- A doctor line for the add-on.
- Exports from other machines that run a Rex server.
- A second multiplexer.
