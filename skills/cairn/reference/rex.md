# Rex (terminal multiplexer)

Rex is optional. Nothing here applies to a user who does not run agents in Rex, and
cairn calls `rex` only when a process has `REX_BLOCK` in its environment or the user runs
`cairn rex`. Design and evidence: `docs/rex-support-spec.md`.

## Contents

- What cairn does in Rex
- Front matter keys
- Recall by Rex session
- The add-on: install, status, remove
- The resume picker
- Peers and the caller's pane
- Limits

## What cairn does in Rex

1. The session-end hook stores the pane and the Rex session of each agent session.
2. `cairn rex` manages `cairn.lua`, a Lua module that adds the action `cairn_resume` to Rex.
3. `cairn invoke` starts a peer without the variables of the caller's pane.

## Front matter keys

Written by the session-end hook, only for a session that ran in a Rex pane. They are in
the preserved tail, so every later export keeps them:

```yaml
multiplexer: "rex"
multiplexer_pane: "block:00000000-0000-7000-8000-00000000000a"
multiplexer_session: "session:00000000-0000-7000-8000-00000000000b"
multiplexer_session_label: "Demo"
```

- `multiplexer_pane` is `REX_BLOCK` of the hook process. The hook only reads its
  environment.
- `multiplexer_session` and `multiplexer_session_label` are the session that held the pane
  when the hook worker asked Rex, a moment after the agent ended. When Rex could not be
  asked (the pane closed with the agent), a document that has no session yet gets
  none, and `cairn hook status` shows the reason as `placement_problem` on the request.
- The label is a snapshot: the user can rename a Rex session later. Use the id as a key.
- A session that is resumed in another pane gets the keys of the new pane. In the same
  pane, a later end that cannot ask Rex keeps the session that is already stored: the
  last known one.

## Recall by Rex session

```bash
cairn recall list "last week" --all-projects --multiplexer-session Demo
cairn recall list today --json     # each row has "placement": {...} or null
```

`--multiplexer-session` takes the session id or the stored label. Case is ignored, and an
empty value is refused. Text rows show ` rex=LABEL`.

## The add-on: install, status, remove

```bash
cairn rex status [--json]            # absent | current | stale | foreign; whether init.lua loads it
cairn rex install --dry-run          # the diff; writes nothing
cairn rex install                    # write cairn.lua, or replace an older copy
cairn rex remove [--dry-run]         # delete the cairn.lua that cairn wrote
```

- The file goes beside the `init.lua` that Rex loads: `$REX_CONFIG`'s directory, else
  `$XDG_CONFIG_HOME/rex`, else `~/.config/rex`.
- cairn owns that one file and never edits `init.lua`. The first `install` prints two
  lines for `init.lua`: one loads the module with the absolute path of `cairn`, one binds
  a key. Show them to the user and add them only on a yes. Then the user runs
  `rex config reload`.
- After an update of cairn that changed the module: `cairn rex status` says `stale`, and
  `cairn rex install` replaces the file. The lines in `init.lua` do not change.
- `install` and `remove` need the `rex` binary (`REX_BIN_DIR` in a Rex pane, else `PATH`),
  because each change is checked with `rex config check` before it is made: rex loads
  the real `init.lua` with only `cairn.lua` swapped. A change that would give
  `init.lua` a new error is not made.
- `remove` fails with `REX_CONFIG_BROKEN` while `init.lua` still loads the module. Delete
  the two lines first. An `init.lua` that has errors already is compared too: a change
  that adds an error is refused, and a change that leaves the same errors is made with
  a note.
- A `cairn.lua` that cairn did not write is never replaced or deleted
  (`REX_ADDON_FOREIGN`). The same holds for a link that leads nowhere, and for a file
  that changed while the command ran.
- A hand edit of the installed file is replaced by the next `install`. Settings belong
  in `init.lua`.

Error codes: `REX_UNAVAILABLE`, `REX_ADDON_FOREIGN`, `REX_CONFIG_BROKEN`,
`REX_ADDON_FAILED` (`cairn errors REX_CONFIG_BROKEN`). `cairn rex status` exits 0 for
every state: `loaded` is `null` when rex was not found or could not be asked.

## The resume picker

The action `cairn_resume` (palette title "cairn: Resume Session"):

1. lists the Claude Code, Codex and Antigravity sessions of a time window, newest first;
2. on a pick, focuses the pane that already runs that session;
3. otherwise opens a new tab with the command of `cairn resume` in the session's folder.

A binding can pass the window, and a script can skip the picker:

<!-- cairn-cli: skip -->
```lua
rex.bind("ctrl+cmd+r", "cairn_resume", { window = "today" })
```

```bash
rex do cairn_resume ref=claude:SESSION_ID
```

## Peers and the caller's pane

A peer of `cairn invoke` and a routine child start without `OSC7577_TOKEN`, `REX_BLOCK`,
`REX_SESSION` and `REX_CLIENT`. A peer therefore has no pane of its own: `rex send` or `rex capture`
without a target does not act on the pane of the agent that called it, and its session
is not stamped with that pane. `REX_SERVER` stays, so a peer can still use `rex` with an
explicit target. This is not a sandbox.

## Limits

- Only Claude Code reports its resume command to Rex today, so only a running Claude
  Code session is found and focused. A running Codex or Antigravity session gets a
  second tab.
- The picker lists the sessions of every project. To find a live pane, the action asks
  each terminal pane of each Rex session in turn, so a server with very many panes can
  use up the 30 seconds.
- The stored placement is where the pane was when the hook worker asked Rex, just after
  the session last ended there. A worker that is busy with an earlier export asks later.
  The keys are not updated when the Rex session is renamed or the tab is moved later.
- The picker shows UTC times.
- A Rex action has 30 seconds, and each cairn command in it has 10.
- The stamp is written when a session ends (for Antigravity: when a turn ends). A
  session that never ended in a Rex pane has none, and a resumed session keeps the
  stamp of its last end until the next one.
