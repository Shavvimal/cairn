# Rex: resume and recall from your terminal

Optional support for the Rex terminal multiplexer. This guide describes the current version. Start at the [README](../../README.md); the other guides are listed in the [documents index](../README.md).

Optional. If you run your agents in the Rex terminal multiplexer, cairn adds four things.
If you do not, cairn never calls `rex` and needs no config key. The one visible change is a
`placement` key in `cairn recall list --json` rows, which is `null`.

**A resume key.** Press one key in Rex and pick from your recent Claude Code, Codex and
Antigravity sessions, newest first, with title, project and time. If a Claude Code
session still runs in a pane, Rex jumps to that pane instead of starting a second copy.
Otherwise Rex opens a new tab in the session's folder and resumes it there. The picker
lists the sessions of every project and reaches every connected Rex app.

**Recall by Rex session.** When a session ends in a Rex pane, cairn records the Rex
session and the pane in the exported document, and every later export keeps them:

```bash
cairn recall list "last week" --all-projects --multiplexer-session "Cairn"   # what ran in the Rex session "Cairn"
cairn recall list today --json                                               # each row has "placement"
```

**Peers that do not inherit your pane.** An agent started by `cairn invoke`, and a routine
child, no longer inherit the caller's pane (`REX_BLOCK`, `REX_SESSION`, `REX_CLIENT`) or
its resume token (`OSC7577_TOKEN`). A `rex` command of the peer with no target no longer
acts on the pane of the agent that called it, and the peer cannot sign a resume command
for that pane. This removes the inherited identity; it is not a sandbox, and a peer can
still name a pane on purpose.

**One command to install and update.**

```bash
cairn rex install    # write cairn.lua beside your Rex init.lua; prints two lines to add to init.lua
cairn rex status     # absent | current | stale | foreign, and whether init.lua loads it
cairn rex remove     # delete the cairn.lua that cairn wrote
```

The two lines load the module and bind a key of your choice:

<!-- cairn-cli: skip -->
```lua
require("cairn").setup{ cairn = "/absolute/path/to/cairn" }
rex.bind("ctrl+cmd+r", "cairn_resume")
```

Then run `rex config reload`. cairn owns `cairn.lua` and never edits `init.lua`, so your
settings survive an update: after an upgrade that changed the add-on, `cairn rex status`
says `stale` and `cairn rex install` replaces the file. Each change is checked with `rex config check`
first: rex loads your real config with only `cairn.lua` swapped, and a change that would
give it a new error is not made. A `cairn.lua` that cairn did
not write is never replaced.

Limits: only Claude Code reports its resume command to Rex today, so the jump to a live
pane works for Claude Code sessions; a running Codex or Antigravity session opens a second
tab. The place a session ran is recorded just after the session ends, by the hook worker.
Details:
[the reference](../../skills/cairn/reference/rex.md) and [the spec](../rex-support-spec.md).
