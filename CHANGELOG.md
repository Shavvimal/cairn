# Changelog

All notable changes to this project are documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [2.29.1]

### Changed
- The package description, the plugin manifests and the first line of `cairn help` now
  describe cairn as the local interop layer for AI coding agents: one searchable memory,
  agent-to-agent calls, and each harness on the model you choose. They said "local,
  searchable memory", which left out `cairn invoke`, model endpoints and routines. The
  README changed in the same way in the change before this one. The Claude Code plugin
  manifest gets five more keywords (`antigravity`, `pi`, `ollama`, `model-endpoints`,
  `agents`). No command changes its behaviour.
- For contributors: `make test` and CI run the suite on every core, with the new
  `scripts/run-tests.py` (standard library only). Each test class goes to one of the
  worker processes, and each worker has its own empty home. On 18 cores the suite takes
  about 35 s, where one process took 260 s. A run fails when the results are not exactly
  the tests that discovery found, when a worker process ends early or with an exit code
  other than 0, when a class leaves a file in its home, and when a class leaves an
  environment variable, the working directory or the umask of its process changed, or a
  signal handler of its own. Each of these errors names the class or the test. The
  report shows the output of a failed test only, with the command that runs that test
  again, and lists each skipped test with its reason and each warning with its count.
  Not shipped in the plugin.

### Fixed
- Tests: the fixture of the source adapters restored the environment in `tearDown`, and a
  fixture built on it restored an older copy afterwards. So five classes of
  `tests/test_subagents_codex.py` left `HOME` and the four `XDG_*` variables pointing
  at a deleted directory for every later test of the process. The fixture now undoes each
  change with `addCleanup`, in reverse order.
- Tests: one test of the embed step expected the text `FAILED (0.0s)`, and failed when the
  stub process took 0.05 s or more. It now accepts any duration under a minute.

## [2.29.0]

### Added
- `cairn invoke deny-secrets` keeps each peer CLI away from SSH keys and dotenv files,
  through the user settings of that CLI, which every `cairn invoke` round loads. The
  command writes only what is missing and prints each rule, so a second run changes
  nothing. `--dry-run` writes nothing, and `--peer NAME` takes one peer and exits 1 when
  that peer is not covered.
  - Claude Code (`settings.json` in its config directory): `Read` and `Edit` deny rules
    for `~/.ssh/**`, `//**/.env` and `//**/.env.*`. The `//` form matches anywhere on
    the disk, and `.env.*` includes `.env.example`.
  - agy (`settings.json` in its app data): `read_file` and `write_file` deny rules for
    the dotenv names that `--grant-commands` already denied to `read_file`, and for the
    SSH directory as an absolute path.
  - Codex (`config.toml`): two permission profiles in one block between two marker
    lines. `cairn-review` extends `:read-only` and `cairn-edit` extends `:workspace`.
    Each denies `~/.ssh`, and `.env` and `.env.*` at any depth of the workspace; on
    macOS also anywhere on the disk. A later run replaces the block when its text
    differs. `default_permissions` is not set, and the report says which profile your
    own Codex sessions use.
  - Pi (its agent directory, `$PI_CODING_AGENT_DIR` or `~/.pi/agent`): the extension
    `extensions/cairn-deny-secrets.ts`. It refuses a tool call that names `~/.ssh` or a
    dotenv file, by the path of `read`, `edit`, `write`, `ls`, `grep` and `find`, or in
    the text of a shell command. Pi has no permission settings and no sandbox, so the
    extension is a best-effort gate.

  The Claude and agy rules are tool-permission rules, not an operating-system sandbox: a
  shell command that the CLI may run can still read the files. A rule that the user
  allows explicitly is skipped and reported, and a peer whose settings directory does not
  exist gets no file. A rule that is also in `permissions.ask` is denied, and every run
  prints a line that names it. A Codex config that is not valid TOML, or that defines a
  `cairn-` profile outside the block, fails with its path and stays as it is.
- A `cairn invoke codex` round with `--profile review` or `edit` names its permission
  profile (`-c default_permissions="cairn-review"`) in place of `-s`, once the profiles
  are in Codex's config. A resume and a fork name it again. Before the command runs,
  every Codex round is as it was. A round with `--profile full`, with `--sandbox`, or
  with a config profile that has `--add-dir` keeps its sandbox mode and runs without the
  rules. Checked live on Codex 0.180.0 and macOS: the sandbox refused a file that the
  profile denies in a fresh round, a resumed round and a round on a model endpoint, the
  profile held when `sandbox_mode` was set as well, and `-s` switched it off. No Linux
  run is on record.
- A `cairn invoke pi` round loads the extension from Pi's agent directory, below
  `full` too. Checked live on Pi 1.11.0 with a model endpoint: a `read` of `./.env` was
  refused.

### Changed
- `cairn hook install --harness antigravity --grant-commands` also denies the SSH
  directory and writes to the dotenv files (`write_file`), because its deny set and the
  new command use one list of secret rules. It also prints a line for each deny rule that
  is in `permissions.ask`.
- A Codex config profile (`invoke.codex.profiles`) may not set `default_permissions` or
  a `permissions.*` key in its `extra_args`: the permission profile is cairn's to choose.
- The function that adds rules to a settings file (`grant_rules`, now in
  `cairn.harnesses.permission_file`) replaces the file in one step, keeps its mode,
  writes through a symlink, keeps non-ASCII text as it is, and stops when the file
  changed after it was read. It no longer adds an empty `allow` list, and an invalid
  JSON file fails with its path.

## [2.28.1]

### Fixed
- The Claude export no longer fails for a conversation that Claude Code continued under a
  new session id (a resume, a fork, a branch or a compaction). Claude Code puts the
  subagent transcripts of the earlier session into the new session's folder, and they
  keep the earlier `sessionId`. cairn refused each one ("transcript sessionId ... does
  not match parent"), so the hourly sync and the session-end hook ended as failed, and the
  links of the parent document to those subagents led nowhere. Such a subagent is now
  exported under the new session when the new transcript names the earlier one (a
  `derived-from` record, or `forkedFrom` on a copied record). Its document carries
  `origin_session_id`. A transcript with a `sessionId` that the parent does not name is
  still refused.
- A Claude session that holds no turn (opened and closed) no longer reads as parser drift
  (`zero-messages`, `EXPORT_PARSER_DRIFT`). Claude Code 2.1.358 writes nine record types
  beside the turns that the adapter did not know: `api-request-route`, `call-started`,
  `continued-in`, `data-flow-incomplete`, `data-flow-records`, `derived-from`,
  `relocated`, `repl-mode` and `worktree-state`. None holds a turn. The spec target of
  the Claude adapter is now 2026-12-31 (Claude Code 2.1.358).

## [2.28.0]

### Added
- **`cairn invoke matrix`**: every harness against every model endpoint in one table.
  Each harness row says whether its CLI is on PATH. Each endpoint says whether its server
  answers and whether its key variable is set. A key, a context window or an `env` entry
  that a round would refuse blocks the pair, in the words of the round. The command of a
  pair holds `--profile review` when the endpoint does not take the peer's default
  profile. Each pair has one of four states: `ready`,
  `unchecked` (with `--no-check`), `blocked` (with each reason) or `refused` (no shared
  wire API, with the reason a round would give). `--json` prints the same data.
  `src/cairn/endpoints.py` computes it, so the rule for a pair stays in one place.
- **`cairn invoke matrix --tui`**: the same data in a terminal UI. The arrow keys or
  `hjkl` move over the pairs, the detail panel shows the selected harness and endpoint as
  two cards joined by the wire API they share, Enter gives that detail the whole screen,
  `r` asks each server again, `?` shows the keys and `q` ends it. The UI is a TypeScript app that ships in the wheel as source
  (`src/cairn/matrix_tui/`) and runs on Node.js 24 or later. The first run copies it into
  `$XDG_STATE_HOME/cairn/matrix-tui` and installs its npm packages there from the lockfile
  (`tui` 0.5.3 of Vercel Labs and its dependency `scriptc` 0.6.0) with
  `npm ci --ignore-scripts --omit=optional --omit=dev`: about 3 MB, no install script and
  no native compiler. Without Node.js or npm the command exits 1 with the new code
  `INVOKE_TUI_UNAVAILABLE` and names the plain command; so does a run with no terminal,
  before anything is installed. The engine itself stays standard-library Python.
- **`cairn invoke discover URL [--name NAME] [--key-env VARIABLE] [--json]`**: asks a
  model server that is in no config which wire APIs it has a route for and which models it
  lists, and prints the `cairn config` lines that add it. It sends one POST of an empty
  object per wire API, so no model runs and nothing is billed, and one to a route that
  cannot exist: a route counts only when its answer differs from that one, so a gateway
  that answers every path alike proves nothing. It uses no proxy, follows no redirect,
  and sends the key (read from the named variable) only to the host the caller named. The
  key is held to the rules of a round (8 characters or more, no white space) and is
  redacted from what the server sends back.
  For an endpoint that exists, the printed lines change only the addresses that differ
  and `unset` an API only when the server said its route is not there (an API whose
  route gave no clear answer is kept), so its models and limits stay. No answer
  is exit 2 (`INVOKE_ENDPOINT_UNREACHABLE`); a server that wants a key before it shows
  its routes, or refuses the key, is exit 2 with the next step; a server with no known
  route is exit 1 with the new code `INVOKE_ENDPOINT_NO_API`.
- **The `setup-endpoint` skill**: sets up a model endpoint from a server address. It runs
  `discover`, chooses the models and their short names, checks that the context window
  fits a coding agent (64000 tokens or more), writes the entry, reads the matrix, and runs
  one live round per harness with a prompt that needs a tool call. Its reference file has
  the address, the start command and the context setting of Ollama, llama.cpp, LM Studio,
  vLLM and a hosted provider, and says for each what was run and what is from documents.

### Changed
- CI has a second job, `tui`, which type-checks the TypeScript app and runs its tests on
  Node.js 24. `make tui-check` runs the same locally.

## [2.27.0]

### Added
- **Model endpoints**: the harness and the model are now two separate choices. A peer of
  `cairn invoke` can run on another model server (a local Ollama or llama.cpp server, a
  hosted provider) in place of its own service, with `--endpoint NAME`, so an open-weight
  model can work inside the Claude Code, Codex or Pi harness. The design, the rules, the
  limits, the live evidence and the record of three review rounds are in
  `docs/model-endpoints-spec.md`.
  - An endpoint is one entry under `invoke.endpoints` in the config. `apis` maps each wire
    API its server speaks (`anthropic-messages`, `openai-responses`, `openai-chat`) to its
    URL. It also takes a default `model`, short model names (`models`), `api_key_env` (the
    name of the variable that holds the key), `context_tokens`, `max_profile`, `hint` and
    `env`. `cairn config set` and `unset` edit it, `cairn config show` and `cairn doctor`
    report it.
  - Each harness row in the registry names the wire APIs its CLI can drive. cairn works
    out the pairs: Claude Code runs on `anthropic-messages`, Codex on `openai-responses`,
    Pi on all three. Antigravity is refused, with the reason: `agy` has no setting for
    another model server. A peer and an endpoint that share no API are refused before
    anything starts, and the message names the peers that can use the endpoint.
  - `cairn invoke endpoints [--json] [--no-check]` lists each endpoint: the peers that can
    run on it, with the API and the URL each would use and whether that URL answers, and
    its models. Every server is asked at the same time.
  - Before a round starts, cairn asks the server whether it answers: one request, sent
    straight to the host, with no redirect followed and no proxy. No answer, or a 502,
    503 or 504, ends the command with exit 2 and the new code
    `INVOKE_ENDPOINT_UNREACHABLE`, with the endpoint's `hint`. `--skip-self-check` skips
    the request.
  - A thread stays on the server it started on. A resume or a fork runs on the recorded
    endpoint, `--endpoint` with another name is refused, and an endpoint that the config
    moved to another URL needs `--endpoint NAME` stated again. `cairn resume` and the
    Claude picker refuse a thread that ran on an endpoint, because the harness's own
    resume would send its history to the harness's own service.
  - cairn puts the key in the peer's environment (`CAIRN_ENDPOINT_KEY`) and in no argv and
    no record, and redacts it from the answer, the progress, the error, the result line
    and the exchange document. It takes the key out of each stream line before the
    harness adapter reads the line, so a cut or a JSON escape cannot hide a part of it.
    A key has 8 characters or more and no white space. The raw stream files (now readable by their owner
    only) and the peer's exported transcript keep what the peer printed. A `status`, a
    `tail` or the adoption of a dead round in a shell that does not hold the key variable
    withholds the text of the peer and says so: the output, `cairn invoke status --json`,
    the result line and the exchange document carry `redaction`. So does a shell whose
    variable holds another key: a round records a check value of its key (`key_check`,
    four hex digits of a salted hash). Nothing is written to
    the configuration of Claude Code, Codex or Pi.
  - A round on an endpoint takes no `--extra` and cannot use a profile above the
    endpoint's `max_profile` (default `edit`). Below `full` it takes a built-in profile
    only: a native permission flag and a config profile with arguments of its own are
    refused. The peer's own model check, default model and default effort are not used
    there, an effort is checked against the CLI's own list, and `--fast` is refused.
  - An endpoint's `env` may not set a `CAIRN_*` variable, `PATH`, `HOME` or a variable the
    engine or the route sets. A nested peer does not inherit what an endpoint round set,
    its key included. A round on the
    peer's own service warns when the shell sets a variable that sends its CLI to
    another server (`ANTHROPIC_BASE_URL`).
  - The result line, `cairn invoke status --json`, the thread record and the exchange
    document carry `endpoint` (name, API and URL).
- **Pi as a peer**: `cairn invoke pi` runs the Pi coding agent headlessly
  (`pi --mode json`), on Pi's own providers or on a model endpoint. cairn reads the verdict
  from the stream, because Pi exits 0 after a failed answer. Pi has no sandbox, so a
  profile is a tool allowlist: `review` reads and searches, `edit` also writes files,
  `full` adds the shell. `review` and `edit` load no MCP server and no project extension.
  A `context_tokens` below 16,384 is refused for Pi, which keeps 4,096 tokens free.
  Pi is a peer only: no hook, no host support and no export of Pi's own session files. A
  Pi round is kept as its exchange document when the caller is known, and the result
  warns when it is not.
- Two skills: `invoke-pi` (the Pi harness) and `invoke-model` (a request that names a
  model or a model server, such as "use kimi" or "codex with kimi": it reads
  `cairn invoke endpoints --json` and picks the endpoint and a harness that can run it).
  The Claude, Codex and Antigravity invoke skills and the harness references name them.

### Changed
- `cairn hook install`, `cairn hook uninstall`, `cairn hook status`, `cairn hook handle`
  and `cairn doctor` take for `--harness` only a harness that sends a session-end event
  (`claude`, `codex`, `antigravity`). The choices derive from a new `hook` field of the
  registry row. The accepted values are the same as before this release.
- A fork is part of the request an adapter receives (`InvokeRequest.fork`). The Claude and
  Codex adapters now write `--fork-session` and `codex exec fork` themselves, where the
  runner used to edit their argv. The commands that run are the same.
- The peer policies of the config are a table by registry name (`InvokePolicy.peers`), and
  a peer with no native flag of its own gets its `cairn invoke` subcommand from its
  registry row. A new harness needs no config field and no parser entry.
- `cairn config show --json`: `invoke` has two more keys, `pi` (the peer's defaults) and
  `endpoints` (the endpoints by name).
- `--output-schema` is refused for a harness that cannot pass a schema on (Pi).
- For contributors: `make test` runs the suite with `HOME` and the `XDG_*` directories
  set to an empty temporary directory, and fails when a test leaves a file there. Three
  fixtures that left a per-user directory pointing at the real home are fixed
  (`tests/homes.py` gives a fixture all five variables).
- `cairn invoke status` shows the recorded progress of a finished round, where it
  read the stream again. The result line and `cairn invoke status --json` have one more
  key, `redaction` (null unless text was withheld on an endpoint round).

### Fixed
- `cairn config set` and `unset` edit the config file in effect and no other. With
  `$CAIRN_CONFIG` naming a file that did not load, they wrote the per-user config. They
  now validate the data in memory and replace the file in one step, so an invalid or
  half-written config is never on disk. Each edit holds one lock from its read to its
  replace, so two cairn editors do not lose each other's edit, and a write by another
  program in that time is refused when the replace sees it. A null `invoke` block or
  peer block is filled in by an edit. A config that is not a JSON object, or whose
  `invoke` block is not one, gets a message where `unset` gave a traceback.
- A resume whose thread got another round between its checks and the thread lock is
  refused, where it ran with settings resolved against the older record.
- The stream files of a round (`events-NN.jsonl`, `stderr-NN.log`) are created readable by
  their owner only.
- The Codex effort value is quoted as a TOML string in every case.

## [2.26.0]

### Added
- The plugin's install in Antigravity (`agy`) is documented, tested and recorded. The
  package already installed there from root `plugin.json`, but no document said so and
  the skills sent a session only to the Claude or the Codex reference. This is an install
  path, not full host support: the engine still treats Antigravity as a peer and does not
  detect a session that runs there. Now:
  - `references/harnesses/antigravity.md` is the reference for a session that runs in
    Antigravity: the shell and file tools, long work judged from the log, the skill names
    (Antigravity drops the plugin name, so `cairn:recall` is `/recall`), the `Stop` hook
    that `cairn hook install --harness antigravity` registers because Antigravity does
    not load the hook file of the plugin, session IDs, peer runs with an explicit
    `--parent`, and the install, update and remove commands. It says which host facts
    are checked and which are not.
  - README: install, update and remove lines for Antigravity, and how to try a branch
    there (`agy plugin install` refuses a checkout that holds a `.venv`).
  - `docs/antigravity-acceptance.md` records the evidence: checked on agy 1.5.32 are
    `agy plugin validate`, the install from the repository address and from a copy of
    this release, and the seven skill names. A live session, setup staying explicit-only
    there, and two plugins with a skill named `setup` are open.
- Tests for the references: every skill names the three references, the Antigravity
  reference lists every skill, the update workflow links the Antigravity reference, setup
  skips the recall-first block in Antigravity, a skill body fits the 24,000 bytes that
  Antigravity loads, and no second `SKILL.md` sits below a skill folder (Codex would read
  it as a skill of its own).

### Changed
- Every skill opens with "its relevant Claude, Codex or Antigravity reference", and the
  harness contract links the three. The setup skill says that in Antigravity its own text
  is the rule that keeps it explicit, and skips the recall-first question and step there.
  The update workflow links the Antigravity reference, takes `antigravity` as a HOST for
  `cairn hook install`, and skips the recall-first block: `cairn instructions` covers
  Claude Code and Codex only.

## [2.25.0]

### Added
- Rex support, for a user who runs agents in the Rex terminal multiplexer. Nothing
  changes for a user who does not, except one key: `cairn recall list --json` rows gain
  `placement`, which is `null`. There is no config key and no call to `rex`. See the
  README section "Rex: resume and recall from your terminal", `docs/rex-support-spec.md`
  and `skills/cairn/reference/rex.md`. The features:
  - **A resume key in Rex.** The action `cairn_resume` shows a picker of the recent
    Claude Code, Codex and Antigravity sessions. A pick jumps to the pane that already
    runs the session, or resumes it in a new tab in its folder.
  - **Recall by Rex session.** Each session that ends in a Rex pane records its Rex
    session and pane, and `cairn recall list --multiplexer-session SESSION` lists what
    ran there.
  - **One command to install and update.** `cairn rex install` writes the add-on,
    `cairn rex status` says when it is stale after an update of cairn, and
    `cairn rex install` then replaces it. Settings stay in the user's `init.lua`, which
    cairn never edits.
  - **Peers that do not inherit the caller's pane.** See "Fixed" below.

  The details of each follow.
- The session-end hook stores where a session ran. In a Rex pane the hook reads
  `REX_BLOCK` from its environment and starts nothing. The hook worker then asks the
  server for the session that holds the pane (one `rex api call target.resolve`, with
  `--autostart=false` and a 1 s limit). The document gets four keys
  in the preserved tail, after `owner`: `multiplexer`, `multiplexer_pane`,
  `multiplexer_session` and `multiplexer_session_label`. Each is written only when it
  holds text, so a document without a placement is byte-identical to an export of
  2.24.0, and `cairn_schema` stays 2. Every later export keeps the keys. When the
  session cannot be read (the pane closes with the agent, no server, no binary), the
  pane alone is stored, and the request holds the reason as `placement_problem`, which
  `cairn hook status` prints. Only the detached worker waits for Rex, for about 2 s at most, so
  a slow Rex costs the placement and never the export.
- `cairn recall list`: `--json` rows have `placement` (`multiplexer`, `pane`, `session`,
  `session_label`, or `null`) as their last key, text rows show ` rex=LABEL`, and
  `--multiplexer-session SESSION` keeps the sessions whose stored session id or label is
  `SESSION` (case is ignored; an empty value is refused with exit 2).
- `cairn rex install`, `cairn rex status` and `cairn rex remove` manage `cairn.lua`, a Lua module beside the Rex
  `init.lua` that adds the action `cairn_resume`: pick a recent session, then focus the
  pane that already runs it, or resume it in a new tab. cairn owns that one file and
  never edits `init.lua`: `install` prints the two lines that load the module and bind a
  key. `status` reports `absent`, `current`, `stale` or `foreign` and whether `init.lua`
  loads the module, and exits 0 for every state. `install` replaces a stale copy, so an update of
  cairn reaches a machine with one command. `--dry-run` prints the diff. Each change is
  checked with `rex config check`: a module that this `rex` does not load is not
  written, and a change that would give the user's config a new error is not made (rex
  loads the real config with only `cairn.lua` swapped). The write is the last change,
  so a failed check, or a command that is stopped before the write, changes nothing. A
  file that changed during the checks is left alone, and so is a link that leads
  nowhere. A `cairn.lua` that cairn did not write is never replaced or deleted.
- Error codes `REX_UNAVAILABLE`, `REX_ADDON_FOREIGN`, `REX_CONFIG_BROKEN` and
  `REX_ADDON_FAILED`.
- `src/cairn/multiplexers/` (new): the placement types, and the Rex adapter under
  `rex/`. A tenth architecture rule keeps the adapter behind the package: only
  `cairn/multiplexers/__init__.py` and the dispatcher import it, and no other module
  writes one of its variable names. See CONTRIBUTING.md, "Architecture rules" and
  "Adding a multiplexer".

### Fixed
- A peer of `cairn invoke`, and a routine child, no longer inherit `OSC7577_TOKEN`,
  `REX_BLOCK`, `REX_SESSION` and `REX_CLIENT` from a caller that runs in a Rex pane.
  With the token a peer could register a command that Rex runs again after a restart,
  and with the others `rex send` or `rex capture` without a target acted on the
  caller's pane. `REX_SERVER` and `REX_BIN_DIR` are kept, so a peer can still name a
  pane on purpose: this removes the inherited identity and is not a sandbox.

## [2.24.0]

### Added
- `cairn recall upgrade-citations [--dry-run] [--json]` gives each stored citation with
  an id under 8 characters the full session id, when it names exactly one session and
  that session holds the cited frame. Only the characters of the id change: spacing,
  escapes and line breaks of the row stay. A citation that names no session, several,
  or a frame that the session does not hold is listed and left as it is. A row that
  does not parse is not checked: a warning names it, and `--json` lists it under
  `problems`.

### Changed
- `decide --source` and `supersede --source` take a session id of 8 characters or more,
  as `cairn recall verify` does, and exit 2 for a shorter one, as for every other
  invalid `--source`. Before, they stored `[claude:3f2a f1]`, which the verifier then
  reported as `malformed-citation`. A row already on disk with a shorter id still reads.
- `src/cairn/citations.py` (new) is the one definition of the citation format.
  `verify.py` and `decisions.py` each had their own pattern (`verify.CITATION_RE`,
  `verify.NEAR_CITATION_RE`, `decisions.CITATION_RE`), and the two disagreed on the id
  length.
- The rest of this release is an internal refactor: no command, message or stored
  format changes. The Codex and Antigravity exporters share one copy of the
  subagent-family helpers (`sources/family.py`, `frontmatter.scalar_line`,
  `paths.collision_path`). Four import cycles that imports inside functions hid are
  gone: `admin`, `schedule` and `routine`; `exchange` and `invoke`; `decisions` and
  `claude_memory`; `config` and the harness adapters. `clip`, `now_iso`, `now_iso_z`
  and `as_text` have one definition each. A name that modules shared with a leading
  underscore has a public name in its owner (`frontmatter.escape_scalar`,
  `frontmatter.read_prefix`, `mutations.bare_link`, `qmd.has_markdown` and six more).
- `src/cairn/registry.py` holds one `HarnessSpec` row per agent CLI (label, adapter
  class, host or peer, profiles, routines, budget, billing). The peer lists of the
  config, the `--harness` choices, the caller and session patterns and `get_harness`
  derive from the rows. The members, their order and every message are unchanged.
  The event types of the harness adapters are defined in `harnesses/base.py`;
  `cairn.harnesses` exports them as before.
- A source adapter takes the config through its constructor (`CodexSource(config)`,
  `load_source(name, config)`). No adapter module reads the config when it is imported,
  so a module imports without a valid config and tests need no module reload. The
  module constants for store paths (for example `sources.codex.SESSIONS_DIR`,
  `sources.service_docs.SOURCES`) are gone. The `decide`, `supersede`, `forget` and
  `memory import` verbs use the config of the adapter they receive.
- Only an entry point reads the config. The project and repo functions of
  `projects.py`, the parse functions of the Codex, Antigravity and Cursor adapters,
  `qmd.register_context`, `digest.run_digest`, `recall.refresh` and the recall search
  take the config as a parameter. The `qmd` functions take the binary path as a
  required argument: the fallback to the global config had no caller. The `resume`
  verb of a source uses the config of its adapter.
- `import cairn` gives `__version__` only. The package root no longer re-exports ten
  modules and `ConversationSource`: import a module by its own name
  (`from cairn import config`, `from cairn.sources.base import ConversationSource`).
  The hook launcher (`hooks/launch.sh`) therefore checks a candidate Python with
  `import cairn.hooks`, so a Python that is too old for cairn is still skipped.
- `instructions.render` raises `ValueError` for a harness that is not a host (it was a
  `KeyError`). `ConversationSource.discard_catalog()` replaces the reset of a private
  attribute in the dry run of `cairn claude memory import`, and it also drops the id
  index built from the catalog.
- `tests/test_architecture.py` (new) holds nine rules on the parsed source: no import
  cycle, no function body written twice, no name that the package never uses, no
  private name used outside its owner, no name imported from a module that only
  imported it, no list of harness names outside the registry, no config read at
  import or outside an entry point, a package root that holds the version only, and
  no citation pattern outside `citations.py`. See CONTRIBUTING.md,
  "Architecture rules".
- `tests/test_skill_review.py` is now `tests/test_skill_frontmatter.py`. It keeps the
  two checks on shipped skills (description length, and frontmatter inside the YAML
  subset that Codex and Antigravity parse) with the subset check moved in from
  `measure.py`.

### Fixed
- A `CODEX_HOME` or `CLAUDE_CONFIG_DIR` value that starts with `~` names the same
  directory in every reader. `codex_home()` is now the one reader of `CODEX_HOME`. The
  Codex adapter read the raw value, and the hook registration and the pinned
  background environment resolved it without expanding the tilde, so a value from a
  launchd plist or a crontab line gave a path under the working directory.

### Removed
- The repo-local `skill-review` skill (`.agents/skills/skill-review` and its
  `.claude/skills` link), with its rubric, references and `measure.py`. The review
  skill now lives in the maintainer's personal plugin set, so one copy serves every
  repository. Not shipped in the plugin.
- Code that nothing reached: `sources.claude.extract_file_operations`,
  `Lineage.children_of_all`, `routine_state.STATES`, `sync.verify_index`,
  `admin._log_file`, `harnesses.antigravity.grant_commands` (only its test called it),
  `agents.codex_turn_outcome`, `decisions.mutate_table`, `decisions.render`,
  `errors.CONTRACT`, `exchange.resolve_anchor`, `schedule.JOB_NAMES`,
  `schedule.remove_agents`, `sources.spec_targets.spec_target_of`,
  `sources.claude.find_jsonl`, the unused state lists in `health` and `recall_search`,
  and four flag checks in `cairn invoke` that argparse made unreachable.
- Names that only tests used: the `build_parser` functions of the five session
  sources, `decisions.parse`, `decisions.CANONICAL_ROW_RE`, `errors.exit_for`,
  `errors.PLACEHOLDERS`, `jsonl.parse_jsonl`, `verify.REASONS`,
  `frontmatter.extract_my_notes_section` and `store.read_record`. Also unused:
  `frontmatter.PRESERVED_FIELDS`, `paths.session_dir`,
  `timeutil.recent_cutoff_timestamp`, `timeutil.SECONDS_PER_DAY` and
  `instructions.SKILL_NAMES` (the registry rows hold the skill names).

## [2.23.0]

### Added
- The Claude export saves the images of a session as files. An image the user pasted
  into a prompt goes to an `images/` folder beside the session document, under a name
  that is the first 16 hex characters of its SHA-256, and the `[Image #N]` placeholder
  in the exported turn becomes `![Image #N](./images/<hash>.png)`. Until now the export
  kept the placeholder only, so the picture was lost when Claude Code deleted the
  transcript. QMD indexes `**/*.md`, so it does not index the image files; an agent
  that reads a session opens the file through the link. See
  `docs/pasted-images-spec.md`.
- `collections.claude-code-sessions.images`: `off`, `pasted` (the default) or `all`.
  `all` also saves the images inside tool results (screenshots, image files read) and
  replaces their `[image]` placeholder. `cairn config set claude.images all` sets it and
  `cairn config show` prints it. The key is refused on a collection whose source saves
  no images.
- The recall and search skills say how to open an image that a session document links.

### Changed
- A Claude document's `source_revision` includes the image mode unless the mode is
  `off`. The first sync after the upgrade therefore renders the Claude sessions of its
  window once more, and so does a sync after the mode changes.
  `cairn claude export --all` adds the images of every session whose transcript still
  exists.

## [2.22.0]

### Added
- The `index` config block: `index.update_timeout_s` (default 120) bounds one
  `qmd update` in a sync, the hook worker and an invoke publish;
  `index.collection_timeout_s` (default 300) bounds one `qmd collection add`;
  `index.analyze` (default true). `cairn config set`, `unset` and `show` know the keys.
- `cairn sync` runs SQLite `ANALYZE` on the QMD index before `qmd update`, on the first
  sync and again when the index file changed size by more than a fifth. QMD 2.9.0
  removes orphaned vectors at the end of every update and never analyses its index:
  on an index with 1.46 million vectors that step took 183 s without planner
  statistics and 1.9 s with them, so every sync failed at the fixed 120 s limit. The
  statement names no QMD table and writes statistics only. A refusal logs
  `[qmd-analyze] skipped - REASON` and the update still runs.
- Error code `QMD_UPDATE_SLOW`: a failed `qmd-update` step logs the active
  `index.update_timeout_s` and the code.

### Changed
- `qmd collection add` gets 300 s instead of 30 s. A first registration scans the whole
  directory: a store of 14,000 exported sessions passed 30 s on a new index, and the
  first sync failed at `qmd-collections`. The timeout message now says that QMD keeps
  the scanned files and names the key.

## [2.21.2]

### Changed
- The Antigravity spec target is 2026-11-20, agy 1.5.13 (it was 2026-10-30, agy 1.4.10).
  The record types (`USER_INPUT`, `PLANNER_RESPONSE`, `GENERIC`), their fields and the
  `conversation_summaries` columns the adapter reads are the same on a live 1.5.13 store,
  so the parser did not change. `cairn doctor` and the `exporter_spec_target` stamp of
  each Antigravity document show the new date.

## [2.21.1]

### Fixed
- Claude session discovery skips a transcript Claude Code renamed to
  `<id>.orphaned-<ms>-<hash>.jsonl`. Its stem is not the session id, so the export
  raised "transcript session ID does not match requested session", failed the
  `claude-code-sessions` sync step and stopped the daily journal at the refresh. The
  recall gap scan skips the same file, so it no longer reports an export lag that no
  sync can clear.
- The Claude spec target (2026-11-03, Claude Code 2.1.317) ignores the new
  `session-owner` record, so a session with no turns is `empty` info, not
  `zero-messages` drift.
- Granola export names the real cause when Granola 7.726+ keeps its data key in an
  app-only Keychain item and no longer writes `storage.dek`, and says how to disable
  the source.

## [2.21.0]

### Added
- `cairn sync --light` (all exports and `qmd update`, no embed) and `cairn sync --nightly`
  (the same, then up to `cron.embed_max_sessions` QMD embed sessions while the pending
  count falls, under `cron.embed_on_battery`).
- `cairn cron install` installs an hourly light job and a nightly embed job (03:00 local by
  default). On macOS they are LaunchAgents (`dev.cairn.sync.light`,
  `dev.cairn.sync.nightly`) with `ProcessType Background` and `LowPriorityIO`; elsewhere
  they are crontab lines under `nice` and `ionice`. A night deferred on battery runs at the
  next light sync on AC power, at most once a day.
- `cairn cron status [--json]` and `cairn embed [--sessions N | --until-complete]
  [--respect-power]`.
- `cairn recall search QUERY [-q VARIANT]... [-c COLLECTION]... [--deep | --no-deep]
  [--json]`: BM25 for each phrasing, then one hybrid `qmd query` on `--deep` or when BM25
  finds fewer than `recall.deep.min_hits` distinct documents. Results are merged by
  document and labelled `bm25`, `hybrid` or `bm25+hybrid`. The hybrid query has a time
  budget and is skipped, with a one-line note, when the index has no vectors or the last
  embed is older than `recall.deep.max_vector_age_h`.
- Config keys `cron.backend`, `cron.priority`, `cron.embed`, `cron.embed_at`,
  `cron.embed_deadline`, `cron.embed_max_sessions`, `cron.embed_on_battery`,
  `cron.embed_catchup` and `recall.deep.*`; `cairn config set` and `unset` accept them.
- The embed stamp `$XDG_STATE_HOME/cairn/qmd-embed.json` and the owed marker
  `embed-owed.json`.
- Error codes `SYNC_SCHEDULE_LEGACY` and `EMBED_OVERDUE`.

### Changed
- The scheduled sync no longer embeds every hour. Run `cairn cron install` once after the
  upgrade: it removes the old hourly `cairn sync --cron` entry. Until then that entry keeps
  embedding every hour and `cairn doctor` warns. Set `cron.embed` to `hourly` to keep the
  old behaviour. If you downgrade later, run `cairn cron uninstall` first.
- `cairn sync` mode flags are mutually exclusive. Unknown keys under `cron` are now
  `CONFIG_UNKNOWN_KEY` errors (they were ignored).
- `cairn doctor`: pending documents are an ok line, not a warning, within 30 hours of a
  nightly embed (`--strict-index` still fails). The next step for an incomplete index is
  `cairn embed`. The `cron` line became a `sync schedule` group.
- Skills: `/recall` runs topic search through `cairn recall search`, runs one deep
  (hybrid) search on "deep recall", "search harder" or `--deep`, or when no BM25 hit is
  about the topic, and labels each hit `bm25`, `hybrid`, `bm25+hybrid` or `rg`. `/search`
  accepts `--deep`. The setup skill drains a first-embed backlog with
  `cairn embed --until-complete`.

## [2.20.1]

### Changed
- Skills: the cairn skill triggers on recording, replacing and withdrawing decisions,
  pausing and resuming a routine, a daily routine check, the recall-first block, error
  codes and Antigravity export; the recall skill on decision questions, journal checks and
  missing sessions. New workflows `daily-check.md` and `memory-import.md` (the memory
  import steps moved there from `log-session.md`). The search and recall skills run
  `cairn errors CODE` on a failure. Codex skill names and policy files for every skill.
### Added
- `.agents/skills/skill-review` (repo-local, not shipped): a skill review with a rubric
  cited to the Claude Code, Codex, Antigravity and Agent Skills documentation, a
  `measure.py` script and `tests/test_skill_review.py`.
### Fixed
- invoke-codex, invoke-claude and invoke-antigravity skills: `argument-hint` is quoted.
  The unquoted `[a] [b] [c]` form is not valid YAML, so a host with a strict YAML parser
  could load these skills without their metadata.
- cairn skill: the supersede and forget steps take the source, id and row number from
  the row's `session` and `number` fields and pass `--session-id`, so they change the
  document that holds the decision. The supersede step names its output line
  (`Struck #N; added #M`) and exit 3.
- Memory import verification reads both stores (`--source claude --source memory`) and
  keeps the rows imported into a session.
- recall skill: a coverage answer explains each gap from its `message`. An
  `index-unknown` gap stays unknown, not "not indexed". A clean report and a gap with a
  null `fix` are handled.
- Daily check: it no longer says it changes no file. It names the lock files the
  commands open and the Codex client the hook check starts, reports a blocked step as
  "not checked", and lists `last-run-exit-unknown`. The memory import privacy note says
  that QMD and rg still find a withdrawn claim's text.
- skill-review (repo-local): step 1 diffs against the PR's base (the base the requester
  names, else `gh pr view`, else `main`) after a `git rev-parse` check, not against
  `origin/main`. When the host denies `python3` (cairn's Antigravity preset does), the
  review reads attached `measure.py` output or the files and writes "measure.py not
  run". `measure.py` checks every frontmatter key and folded line against a YAML subset
  and flags inline command substitution. Rubric: A1 no longer calls `read_head` a YAML
  parser, A6 covers onboarding and install skills only, B5 covers shipped skills only,
  and F7 diffs against the same base as step 1.

## [2.20.0]

### Added
- `cairn claude memory import` adds Claude Code auto-memory notes as `## Decisions`
  rows: into the session that wrote them when cairn exported it, else into
  `<data_root>/decisions/<project>.md`. The source cell is `memory:<project>/<file>`.
  Re-runs add only new memories, warn on changed ones, and skip withdrawn claims.
  `--dry-run`, `--json`, `--all-projects`, `--memory-dir`, `--include-reference`.
- `recall decisions` lists project decisions documents (`--source memory`), shows their
  refs as `memory:<project>#N` and marks imported rows `[memory]`. `decide`,
  `supersede` and `forget` take `--session-id memory:<project>`.
- Error codes `MEMORY_DIR_MISSING` and `MEMORY_IMPORT_WRITE_FAILED`.
- `config.example.json` gains the store-less `decisions` collection.

## [2.19.3]

### Added
- A retrieval-quality test: an invented exported store of 33 documents and 36 fixed
  queries (`tests/fixtures/recall-qrels.json`) in three families (temporal, exact,
  title-bare). `tests/test_recall_qrels.py` runs `cairn recall list` and the skills' rg
  pass over it and gates recall@5 and top-1 per family. See `docs/recall-qrels-spec.md`.
- CI installs ripgrep, so the exact-match families run on every pull request.

### Changed
- `parse_date_range` reads the clock through `cairn.timeutil._utcnow()`, a seam for tests.

### Fixed
- An exact search for a term that starts with `-` failed with an rg flag error. The
  `/search` and `/recall` skills now pass the query with `-e`.

## [2.19.2]

### Added
- `tests/test_docs_cli.py`: every `cairn ...` command in README, CONTRIBUTING, skills,
  references, docs and `cairn help` is parsed by the real argparse parser; a mismatch fails
  with `path:line` and the parser's error. `<!-- cairn-cli: historical -->` and
  `<!-- cairn-cli: skip -->` exempt old examples and non-command spans. Skill
  `allowed-tools` Bash rules are checked for shape and coverage.
- Each dispatch target builds its parser in a function (`build_parser()`,
  `admin.build_config_parser()` and peers), with no behaviour change.

### Fixed
- `cairn help` and the cairn skill list one command per line; `install | uninstall NAME`
  forms ran as a shell pipe when pasted.
- `docs/routine-spec.md` names `--force-restart`, not `--kill`; routine and digest
  specs write `cairn invoke <peer> --owner`.

## [2.19.1]

### Added
- `skills/<name>/routing-eval.jsonl` for all seven skills: 77 paraphrased user intents, each
  naming the skill it should reach, `null` for "no skill", and an optional `ambiguous_with`.
- `tests/test_skill_routing.py`: checks that each intent matches the quoted triggers of its
  skill and of no other skill unless declared, and rejects an intent that copies a trigger.
  A failure message includes the overlap table across skills. It checks trigger text, not the harness router.
- CONTRIBUTING: "Changing a skill description".
- `docs/skill-routing-eval-spec.md`.

### Changed
- The `search` skill description now lists quoted triggers ("cairn search", "search my
  sessions", "search past sessions", "search my meetings", "grep my sessions", "exact search").

## [2.19.0]

### Added
- `cairn errors [CODE] [--json]`: a registry of 38 stable failure codes. Each row gives the meaning,
  why cairn stops, the next step, a verify command (it edits no config or instruction file; it can
  create `data_root`, refresh the catalog cache, or finalise a dead invoke round), the exit status
  and whether a retry can help. It reads no config. `docs/error-codes.md` is generated from it (`python -m cairn.errors
  --render`) and a test keeps it current.
- A converted failure keeps its first stderr line and adds `code: CODE (run 'cairn errors CODE')`.
  With `--json`, `recall`, `invoke`, `config show` and `instructions` print a failure object
  (`ok`, `code`, `error`, `exit`, `retryable`, `fix`) on stdout.
- The invoke result line (runner, `result-NN.json`, `invoke wait`, busy) and `invoke publish --json`
  carry `code` and `fix` for every round that did not succeed. `routine run --json`, `last-run.json`,
  `routine status --json`, `recall digest --json` (empty day) and `recall verify --json` carry `code`.
- `cairn doctor` lines end with ` [CODE]` for config, QMD, index, hook trust, Codex trust, parser
  drift, gap check and recall-first findings.

### Changed
- Exit codes and first stderr lines are unchanged. A script that compared a whole stderr string, a
  whole doctor line or the exact key set of these JSON objects sees the added line, suffix or keys.

## [2.18.0]

### Added
- `cairn instructions install | remove | show | status --harness claude|codex` writes, upgrades,
  removes and reports a marked recall-first block in the user instruction file (`CLAUDE.md` in the
  Claude Code config directory, `AGENTS.md` or a non-empty `AGENTS.override.md` in the Codex home).
  Text outside the markers is kept byte for byte; `--dry-run` prints a unified diff. `remove`, or
  deleting the block by hand, records an opt-out that `install` keeps until `--force`.
- `cairn doctor` reports the recall-first block state (warn only, no config needed).
- Setup asks before it adds the block and shows the diff; the update workflow upgrades a stale
  block and asks before a first install.

### Changed
- `atomic_write` takes opt-in `follow_symlinks` and `check_unchanged` keywords; existing writers
  are unchanged.

## [2.17.0]

### Added
- `cairn <source> forget N --reason R` withdraws row N of the `## Decisions` table. It
  strikes the row as `~~claim~~ withdrawn: R` and appends a SHA-256 fingerprint of the
  normalised claim to `<data_root>/withdrawn.jsonl` (mode 0600, no claim text). `R` is one
  of `stale`, `wrong_source`, `hallucination`, `cross_attribution`, `private`, `other`.
- `decide` and `supersede` refuse a withdrawn claim, in any session and any source, with
  exit 3. `--force` adds it and records it as unwithdrawn.
- `recall decisions --json` and the digest `overdue` rows carry `withdrawn`,
  `withdrawn_reason` and `withdrawn_via`.

### Changed
- `recall decisions` and the digest `overdue` list hide withdrawn rows, including an
  unstruck row whose claim the ledger lists as withdrawn. `recall decisions
  --include-struck` shows them; the digest has no such flag and never lists a withdrawn
  row.

## [2.16.0]

### Added
- A `## Decisions` table in session documents, directly after `## My Notes`, with the
  columns `# | claim | kind | confidence | since | revisit_by | source`. `kind` is one of
  `decision`, `fact`, `commitment`, `hunch`; `confidence` is `high`, `medium` or `low`;
  `source` holds frame citations like `[claude:3f2a9c1e f12]`.
- `cairn <source> decide CLAIM` adds a row; `cairn <source> supersede N CLAIM` strikes row N
  as `~~claim~~ superseded by #M` and adds row M. Rows are never renumbered; a row's id is
  `<source>:<native_id>#<n>`. Both verbs change only table lines: everything from
  `## Conversation` on stays byte-identical, so frame offsets and digest sidecars stay valid.
- `cairn recall decisions [DATE] [--overdue] [--include-struck] [--as-of D] [--json]` lists
  rows across sessions; struck rows are hidden by default and a bad row is skipped with a
  warning.
- `cairn recall digest --json` adds an `overdue` list: active rows whose `revisit_by` is on
  or before the digest day. Routine-owned sessions and their subagents give no rows unless
  `--include-routine-sessions` is given, and `--provenance` filters the rows. Exit codes
  are unchanged.

### Changed
- Re-export preserves a `## Decisions` section that directly follows `## My Notes`, in
  session and peer-exchange documents. A table cairn wrote stays byte for byte; a hand
  edit keeps its text, with LF line endings, as for My Notes. An older cairn drops the section on
  its next export, so this version cannot be downgraded without losing the table.

## [2.15.0]

### Added
- `cairn recall verify FILE --digest DIR [--json] [--fix]` checks a journal written from a
  digest: every `[SOURCE:ID fN]` citation must name a frame the digest kept, unchanged
  since, and every quoted span must be in a cited frame. One `FILE:LINE: REASON: DETAIL`
  line per failure, 10 fixed reason codes, `--json` with `schema_version`, exit 0 / 4 / 1.
  `--fix` moves failing blocks under `## Unverified`; a second run changes nothing.
- `cairn recall digest --include-routine-sessions` keeps routine-owned sessions.
- The example routine writes the day's digest in `prepare` and runs `recall verify` as
  `validate`; its `scheduled` profile allows `Bash(cairn recall verify *)`.

### Changed
- `cairn recall digest` leaves out sessions owned by a routine (`owner: routine:<name>`,
  from front matter or the owner-form preamble) and their subagents, so a journal run is
  never input to the next day's journal. `--json` lists them under `excluded`.

## [2.14.0]

### Added
- `cairn recall gaps [--json] [--source S]`: a deterministic coverage report. It shows export lag per source, files changed after the last `qmd update`, collections QMD has not registered, unreadable exports, disabled sources, a missing store, an unknown index and a missing rg. Each gap has a severity and the command that fixes it, and the report ends with `status: clean` or `status: degraded`.
- `cairn recall list --json --coverage` wraps the rows as `{"sessions": [...], "coverage": {...}}` with a `found`, `clean-miss` or `degraded-miss` verdict. `cairn recall digest --json` gains the same `coverage` key. In text mode, both print one stderr note when coverage is degraded.
- cairn records an index stamp (`$XDG_STATE_HOME/cairn/qmd-index.json`) after each successful `qmd update` in sync, the session-end hook and `cairn invoke`.
- `/recall` prints a computed **Gaps** line before One Thing, tells a clean miss from a degraded miss, and resolves past work with both recalls before it asks the user. `/search` reports a degraded miss with its gaps.

### Changed
- `qmd.list_collections` now uses the new `qmd.parse_collection_list` parser. Its names, timeout and errors do not change.

## [2.13.0]

### Added

- `cairn routine pause NAME --reason TEXT` and `cairn routine resume NAME`. A paused
  routine skips every run (exit 0, no stamp, no `last-run.json`) until resumed; `--force`
  does not bypass it.
- A routine-level breaker: after 3 consecutive failed runs with a counted failure the
  routine writes `disabled.json` and stops spending peer rounds; `resume` clears it.
- `routines.<name>.terminal_hook`: an argv list (absolute first element) run once per day
  stamp with a 10 s timeout, the day's report row on stdin and `CAIRN_ROUTINE_*` in its
  environment. Its failure is logged and changes nothing else.
- `routines.<name>.stale_sources` (`warn`, `refuse`, `ignore`) and
  `cairn routine run --stale-sources`: warn about, or refuse on, a digest source not
  exported in the last 24 h. A collection-wide `export` (no FILE argument) now writes a
  receipt to `<state_home>/cairn/exports/<source>-<key>.json`, keyed by its output
  directory. An export of one FILE and `sync` write none.
- `cairn routine run --json`: one run report with `schema_version` and `status`; the same
  object is `last-run.json` (the old keys are kept).
- `cairn routine status` names a state (`fresh`, `running`, `never_run`, `stale`,
  `paused`, `disabled`) and attention codes from files only; `list` shows the state;
  `doctor` reports a paused or disabled routine.
- `procs.run_capped` takes an `input` string for the child's stdin.

### Changed

- `cairn routine status NAME` exit codes: 0 fresh or running, 1 needs attention (never
  run, stale, a failed day, a non-zero last run, an interrupted run, a missing launchd
  plist, a stale source), 2 paused or disabled. It always exited 0 before, so a script
  that runs `status` under `set -e` now stops on a failed day.
- `stale-source` joins the reasons that cost no attempt.

## [2.12.0]

### Added
- `cairn hook install --harness codex` trusts the SessionEnd fallback it registers: on Codex
  0.165.x it writes the `[hooks.state."<key>"]` `trusted_hash` table in
  `$CODEX_HOME/config.toml` (backup in `config.toml.cairn-bak`), then asks Codex once more
  and removes the table if Codex does not report the hook as trusted. Other Codex versions
  keep the manual `/hooks` step.
- `--dry-run` for `cairn hook install|uninstall --harness codex` prints every planned write
  with its file, key or index and sha256, and writes no cairn file; install still asks
  Codex for its loaded hooks, and the Codex app-server can write its own state in
  `$CODEX_HOME` while it answers. `--no-trust` registers without trust.
- `$CODEX_HOME/cairn-hook-receipt.json` records a sha256 per entry cairn wrote.
- `cairn hook status --harness codex` reports `codex_trust`; `cairn doctor --harness codex`
  prints a `Codex hook trust` line (trusted, stale, missing, disabled or manual).

### Changed
- Reinstalling the Codex fallback replaces cairn's group in place, so later SessionEnd
  groups keep their index and their trust. If a person edited cairn's group since cairn
  wrote it, reinstall exits 1 and changes nothing.
- `cairn hook uninstall --harness codex` removes a group or trust table only while its
  sha256 equals the receipt, warns about changed entries and about index shifts.
- The XDG `codex-hook-registration.json` ownership file is migrated into the receipt and deleted.

## [2.11.0]

### Added
- Parser-drift guard. An export refuses to write a session whose source file holds
  records but renders no user or assistant message (`zero-messages`), whose lines do not
  parse (`unreadable-lines`) or, for a Codex rollout, has no session id
  (`no-session-id`). It prints `Error: parser drift: SOURCE:ID KIND: ...`, keeps the last
  good document and exits 1. A top-level session with no user turn is still written,
  with a `no-user-turns` warning. Findings persist in `<data_root>/exporter/findings.json`
  until a later parse succeeds. The hook worker records the same message as the request
  error.
- `cairn <source> export --json` prints one JSON object on stdout: documents written,
  findings and the spec target. Human lines go to stderr.
- Trailing-window gap check in `cairn sync --cron` / `--all` for Claude Code, Codex and
  Antigravity. Sessions changed in the last 30 days with no document are re-exported once
  and checked again. A gap that stays open fails `gap-check:<collection>`. A
  `[exporter-drift]` log line repeats while any finding is open.
- `cairn doctor` prints warn-only `exporter [SOURCE]` (spec target), `parser drift` and
  `gap check [COLLECTION]` lines.
- Every exported document carries `exporter_version` and `exporter_spec_target`.
- Invented per-source parser fixtures with an exact message-recall test.

### Changed
- An existing document with unparseable frontmatter now blocks its re-export with
  `Error: refusing to re-export SOURCE:ID: ...; fix or move it`, recorded as a finding.
  The export no longer aborts with a traceback.
- A document deleted by hand comes back on the next full sync while its source file is
  under 30 days old.

## [2.10.0]

### Added
- Every exported session document and every peer exchange document carries a
  `provenance` key in its front matter: `tool` (a session a person drove), `agent` (a
  peer run, a subagent or an exchange), `imported` (a Granola meeting) or `user`
  (hand-written). A session document carries it directly before `status:`, an exchange
  document directly before `title:`. Documents exported earlier get a value derived from
  their front matter when they are read; nothing is rewritten and no backfill is needed.
- `cairn recall list --provenance VALUE` and `cairn recall digest --provenance VALUE`
  (repeatable) keep only documents with that value. `--provenance tool` leaves out peer
  and routine runs.

### Changed
- `cairn recall list --json` and `cairn recall digest --json` rows carry `provenance` and
  `owner`. Text rows of both commands show the provenance value, and `cairn recall expand`
  prints a `Provenance:` line. Digest files carry `provenance` in their front matter.
- A present but empty `provenance` value warns and is derived again, as an invalid one is.
- The digest reads the `cairn invoke` preamble (role, parent, owner, provenance) only at
  the start of the first user frame with text. A preamble pasted later in a session no
  longer marks it as a peer or routine run.

## [2.9.0]

### Added
- `cairn recall digest DATE`: one UTC day of sessions condensed for a model to read, with
  provenance. Each session gives `<source>-<shortid>.md` (user text, assistant prose,
  one line per tool call, the head and tail of each tool output, no reasoning) and
  `<source>-<shortid>.frames.jsonl` (ordinal, UTC time, role, offset from the
  `## Conversation` heading, length, `sha1_8`, `in_window`, `kept` for every frame of
  the session). A `<!-- fN TS ROLE -->` marker cites frame ordinal `N`, the stable id;
  the `cairn:turn` markers stay length frames. The window must be one day.
  `--min-msgs` defaults to 1, so short sessions appear. `--max-chars` (default 40000)
  caps each body by whole frames, keeping user frames, then the tail, then the head.
  Output goes to `$XDG_CACHE_HOME/cairn/digests/DATE/` by default; `--out` refuses a
  non-empty directory without the `.cairn-digest` marker. A peer session from
  `cairn invoke` keeps the start of its prompt and one answer per round, and names its
  caller as `parent`. A legacy or corrupt export is skipped with a warning, never
  guessed, and `--json` lists both under `skipped`; exit 3 means an empty day (nothing written).
- `cairn recall frame REF ORDINAL [--frames FILE]`: prints one frame exactly as exported.
  With the sidecar it checks offset, length and hash, and on a change prints a warning
  on stderr and the current frame, exit 0.
- `cairn routine install | uninstall | run | list | status | kickstart`: a named job under
  `routines` in config that runs a prompt file through `claude` or `codex` once a day.
  launchd starts `cairn routine run NAME` at `at` (local time); each run handles every UTC
  day in the last `catch_up_days` (default 3) without a done stamp, oldest first: refresh
  the listed `sources` once (`--since` the ISO date before the oldest day), render the
  prompt, run `prepare`, run `cairn invoke <peer> --owner routine:NAME`, run `validate`.
  Template variables `{{DAY}}`, `{{DATA_ROOT}}`, `{{ATTEMPT_DIR}}`, `{{DIGEST_DIR}}` and
  one `{{KEY}}` per `outputs` key; an unknown one exits 2 with no stamp. Exit 0 from
  `validate` stamps the day `done`, 3 stamps it `empty`, anything else fails it; `prepare`
  exit 3 stamps `empty` and skips the peer. A day is done only after `validate` passes. A
  failed day is retried up to 3 attempts, and a run stops at its first failed day.
  `budget_usd_per_day` (Claude only) caps a day's spend through `--max-budget-usd`.
  `run --dry-run` prints every argv and the rendered prompt; `run --day D --force` re-runs
  one day. Stamps live under `$XDG_STATE_HOME/cairn/routines/NAME/`, each attempt under
  `<data_root>/routines/NAME/DAY/attempt-N/`, the log at
  `<data_root>/logs/routine-NAME.log`. `kickstart` leaves a running instance alone unless
  `--force-restart`. launchd only (macOS): on another OS `install` prints the crontab line
  and exits 2. The config template ships `example-daily`, which runs nothing until
  installed. The workflow is `skills/cairn/workflows/routine.md`.
- Config profiles: `invoke.claude.profiles` and `invoke.codex.profiles` hold named profiles,
  each a built-in `base` (`review`, `edit`, `full`) plus `extra_args` emitted after the
  base's flags. A profile cannot drop its base's deny rules or switch to a looser
  permission mode; flags cairn sets itself are refused. Claude: one `--permission-mode`
  (the profile's replaces the base's), `--disallowedTools` appends to `review`'s list,
  `--allowedTools` and `--disallowedTools` take one comma-joined string, and `--settings`,
  `--mcp-config`, `--strict-mcp-config` and `--permission-prompt-tool` need base `full`. Codex:
  only `--add-dir DIR` and `-c KEY=VALUE` pairs; a resume drops `--add-dir` with a warning.
  A resumed thread reuses the recorded profile args, not today's config. An explicit
  `--permission-mode` or `--sandbox` replaces only the mode of a config profile.
- `cairn invoke --profile-args-file PATH`: plumbing for `cairn routine run`, a JSON array of
  rendered args that replaces a config profile's `extra_args` for one round. Plain `cairn
  invoke` refuses a profile whose args hold a `{{NAME}}` token.
- `cairn invoke --owner LABEL`: an owner label on the thread, each round, the result line,
  the exchange document and the peer session's front matter (`owner:`, kept across
  re-exports). A resume keeps the recorded owner and refuses a different one.
- The `journal` collection in the config template: a store-less collection that `cairn
  sync` registers as `<data_root>/journal` once a routine has written markdown there.
  `config show` labels a store-less collection other than `service-docs` as `notes`.
- `cairn config unset KEY` for `routines.<name>`, an optional routine field, a routine
  output and `invoke.<peer>.profiles.<name>`. It re-validates the file and restores it on
  failure. Unsetting a routine reminds you that its launchd job stays until `cairn routine
  uninstall`.

### Changed
- `--profile` and `invoke.<peer>.profile` accept a config profile name next to the
  built-ins.
- `cairn config set` takes JSON objects for `routines.<name>` and
  `invoke.<peer>.profiles.<name>`, JSON arrays for argv fields (`prepare`, `validate`,
  `extra_args`), and a JSON array or comma list for `routines.<name>.sources`.

### Fixed
- The recorded background environment (cron line, hook launcher, Codex and Antigravity hook
  registrations, a routine's launchd job) no longer pins `CLAUDE_CONFIG_DIR` and
  `CODEX_HOME` unless the host set them. With `CLAUDE_CONFIG_DIR` exported, headless
  `claude -p` read `<dir>/.claude.json` instead of `~/.claude.json` and reported `Not
  logged in`. An existing install picks up the change on the next `cairn hook install` and
  `cairn cron install`.

## [2.8.1]

### Changed
- The Claude Code update instructions (README, the Claude harness reference) are one
  command, `/plugin marketplace update cairn`: in a session it refreshes the marketplace
  and updates the plugins installed from it, and closing the panel reloads them.
  `/plugin update cairn@cairn` on its own reinstalls the version the marketplace last saw.

## [2.8.0]

The fix for the two dead rounds in `docs/antigravity-soft-deny-postmortem.md`: a headless
`agy` run on billing route `gcp` whose Application Default Credentials file existed but whose
refresh token Google had expired, and a plan-mode run that was soft-denied one `read_file`
outside the workspace, ended with no answer and still reported success.

### Added
- `cairn invoke antigravity` on route `gcp` probes the ADC token before the spawn
  (`gcloud auth application-default print-access-token`, token discarded): a rejected
  credential (`invalid_rapt`, the Workspace session-length policy, which gcloud with no
  terminal reports as "Reauthentication failed. cannot prompt during non-interactive
  execution") refuses the run with exit 2 and the login command; gcloud missing, a timeout or a transport failure is a
  `billing:` warning, never a refusal. `cairn doctor` runs the same probe (up to 20 s): `token ok`, a
  warn line for a rejected credential, or `token not verified` with the reason. A run agy
  itself could not authenticate names the cause from agy's log (`ADC token refresh
  failed: ...`), not retryable for a rejected credential.
- A refused `read_file` names its path: agy's log says which step it soft-denied and the
  harness joins that to the path the stream showed. The `denied` outcome's error, the
  `permissions:` warning and the resume note judge it against the read rules in force
  (deny beats ask beats allow, and an `ask` rule denies headlessly; `read_file(<dir>)`
  covers its subtree; a relative target is workspace-relative; `write_file` grants read; a
  bare target matches the file name) and the roots the round could read with no rule (the
  workspace and every `--extra --add-dir`), which the round records as `permissions.roots`:
  `now readable (inside <dir>)`, `still denied by read_file(.env*)`, or `still outside the
  workspace with no read_file rule`.

### Fixed
- A soft-denied tool call ended the turn with an empty answer and the round reported
  `status succeeded`, exit 0, `last_message null`. agy may show no tool error for a soft
  deny; the result's `denied_actions` always counts it, and cairn read that count after
  the outcome was fixed. The outcome now counts it, in the live runner, in `adopt`, in
  `cairn invoke tail` (which follows a live runner to its record, adopts the round when
  both processes are gone, and holds for another reader's adoption before classifying the
  stream itself) and in `status` (a finished round's record is authoritative, so no progress
  message poses as the answer of a denied round). An adopted `denied` round exits 2 like
  a live one. Refusals merge the stream's tool errors, the log's soft denials and one
  entry per counted action type the others did not name.
- `cairn invoke wait` on a round that another reader is adopting (both processes gone,
  the thread lock held, no `finished_at`) holds for that reader's record up to the peer's
  `quiet_after_s`, then reports `status: busy` (exit 75) with the reason; it never builds a
  result from an unfinished round.
- The docstrings and the skill said the turn goes on after an auto-denied call. Live runs
  show both shapes (a refusal with a tool error in the stream, a soft deny with none) and
  both can end the turn; the text says so.

### Changed
- The `invoke-antigravity` skill says which credential each billing route needs (ADC on
  `gcp`, agy's own login on `plan`), that `agy models` can fail while a `gcp` run works,
  and that plan mode reads the `--cd` tree with no rule: a file outside it goes inside, through
  a `read_file(<dir>)` allow rule,
  `--extra --add-dir <dir>` (last on the line, repeated on every resume) or pasted into
  the prompt.

## [2.7.1]

### Fixed
- `cairn invoke`: when a peer reports its thread id, the run directory is renamed from
  `pending-<uuid>/` to the id. `thread.json` was rewritten with the id after the rename, so
  for an instant the directory existed under its final name with a null `thread_id` beside a
  running round; a reader without the thread lock (one CI run was that reader) could see it.
  The file is now rewritten while the directory is still pending, so it is coherent the
  moment it appears.

## [2.7.0]

The fix for the dead round in `docs/antigravity-invoke-postmortem.md`: a headless `agy`
run that was refused one shell command, gave up with an empty answer and still reported
success, after an 8-minute detour through settings files and hand-written log filters.

### Added
- `cairn invoke antigravity` refuses an `accept-edits` run (`--profile edit`, `--mode
  accept-edits`) before anything is spawned when agy has no `command(...)` allow rule
  (exit 2, `permissions check failed`, the `--grant-commands` line in the message), like
  the billing check. Plan and auto runs still start and carry a `permissions:` warning.
  `--skip-permission-check` starts an edit run that needs no shell.
- Outcome `denied` (exit 2, `retryable: true`): a round whose peer refused tool calls for
  want of a permission and ended with an empty answer. The `error` names each refused
  command and the exact rule it needs (`command(git log)`, judged against the rules
  recorded for the round; a compound command lists its unmatched segments). A refusal
  beside a real answer stays `succeeded` with a `permissions:` warning that carries the
  same verdicts. The result and `thread.json` carry `denied` (tool and target per
  refusal) and `permissions` (the allow and deny rules in force when the round started).
- `cairn hook install --harness antigravity --grant-commands` now also writes a deny set
  (`supabase`, `psql`, `terraform`, `aws`, `gcloud`, `kubectl`, `curl`, `wget`, `python`,
  `python3`, `git commit|push|checkout|stash|reset`, `read_file(.env*)` by name), prints
  every rule it added, and skips a default deny whose target the user allows explicitly
  (deny beats allow in agy). `cairn doctor` lists both rule sets.
- `cairn invoke tail <id>`: one line per event of the last round (`START`, `TOOL`, `CMD`,
  `WRITE`, `DENIED`, `MSG`, `RESULT <outcome>`), replayed from `events-NN.jsonl` and
  followed until the final event; `--round N`, `--no-follow`, `--json`. Exit 0 on
  `succeeded`, else the round's exit code. Works for every peer.
- `cairn invoke wait <id>`: block until the last round exits, print the same result line
  the runner printed (from `result-NN.json`; an abandoned round is adopted first) and exit
  with its code. One completion handle instead of a second waiter loop.
- The result carries `files_written`: every path the peer's write tools finished, from the
  event stream (antigravity; `null` for peers that do not report writes), so a peer's
  claims can be checked against what it did. The human summary and the exchange document
  list them; progress bullets read `run: <cmd>`, `wrote: <path>`, `denied: <tool> <target>`.
- On `--resume`, cairn prepends a permissions note to the prompt when the agy rules changed
  since the previous round or that round had refusals: the rules added and removed, and
  for each refused command whether it is now allowed, still denied by a rule, or still
  unmatched (so the peer does not retry it). The note is recorded as `permissions.note`.
- The first stderr line now carries the events path next to the run directory.
- A `succeeded` round with no final message carries an `empty answer` warning.

### Fixed
- `cairn invoke antigravity` passed `--disable-slash-commands`, which agy 1.4.6 refuses to
  combine with `--mode plan` ("--mode plan has no effect while slash command expansion is
  disabled"), so the review profile ran without plan mode. `accept-edits` was unaffected
  (the run logs show it applied). The flag is no longer passed; the prompt starts with
  cairn's preamble and cannot expand as a command.
- A tool step agy ends in state `ERROR` (how a refusal is reported) was ignored; it now
  yields the `denied` event, or a `tool failed` bullet for any other error.

## [2.6.0]

### Added
- `cairn invoke antigravity`: run Google Antigravity's `agy` CLI headlessly as a peer, the
  way `codex` and `claude` already run. Verified against agy 1.4.6: `-p=<prompt>` with
  `--output-format stream-json`, the conversation id captured from the `init` event,
  `--resume` continuing the same conversation with `--conversation`, large prompts through
  `--input-format stream-json`, and `--json-schema` for structured answers. Profiles map
  to `--mode plan` (review: writes and shell commands deferred), `--mode accept-edits`
  (edit) and `--dangerously-skip-permissions` (full); `--mode` passes a native mode
  directly. An unknown model or a missing login is reported as not retryable. Defaults
  live under `invoke.antigravity` in the config.
- Skill `invoke-antigravity` for both hosts.
- Source adapter `antigravity` (`cairn antigravity export|list|context|note|close|log|resume`,
  collection `antigravity-sessions`): every agy conversation exports from the JSONL
  transcript agy keeps under `<app data>/brain/<id>/.system_generated/logs/`, with the
  title, workspace, run status and lineage from `conversation_summaries.db`. User prompts
  lose agy's wrapper blocks, thinking is folded, tool results are paired with their calls,
  system messages render as `### System`, subagent conversations become
  `antigravity-subagent` documents in the parent's folder, and the agent's artifacts are
  listed. Peer runs (`cairn invoke antigravity`) now export and link the conversation like
  Codex and Claude peers.
- `cairn hook install|uninstall|status --harness antigravity`: a cairn-owned `Stop` hook in
  the global `~/.gemini/config/hooks.json` (agy has no SessionEnd; `Stop` fires per turn).
  `cairn hook handle --harness antigravity` queues the export and always answers `{}` so it
  never blocks agy. Link references accept every registered session source.
- `invoke.antigravity.billing` (`route`, `project`, `location`): which credits a headless
  `agy` run bills. `inherit` (default) passes the host environment through; `plan` strips
  `AGY_ADC_AUTH` so the consumer plan quota pays; `gcp` sets `AGY_ADC_AUTH=true` and the
  `GOOGLE_CLOUD_QUOTA_PROJECT` / `GOOGLE_CLOUD_LOCATION` exports, refuses to spawn (exit 2)
  unless the Application Default Credentials file and a quota project exist, and after the
  run reads agy's own log (`--log-file`, kept as `peer-NN.log`) to record the auth method,
  quota project and request projects as `billing.observed`; a mismatch is a `billing:`
  warning. `cairn invoke antigravity --billing ROUTE` overrides one round,
  `cairn config set invoke.antigravity.billing.route gcp` sets the machine default, and
  `cairn doctor` reports whether the `gcp` route is ready.

### Changed
- Publication steps are decided per peer: a peer whose collection is not configured has no
  session document to export or link, so those steps are not applicable to its rounds
  (one warning in the result) instead of pending forever. With a known caller the exchange
  document still lands in the caller's folder and is indexed; without one, only the answer
  is kept under the run directory.
- Harness adapters own the bytes a large prompt takes on the peer's stdin
  (`stdin_payload`), and the recorded argv masks a prompt glued to a flag.

## [2.5.1]

### Fixed

- Claude Code exports `CLAUDE_CODE_SESSION_ID` to every tool process, not
  `CLAUDE_SESSION_ID` (that name is only a template variable substituted into skill
  text). cairn read the wrong one, so under Claude Code `cairn invoke` never detected
  its caller without `--parent` (the exchange document then landed in the Codex session
  folder with no `links:`), and `cairn claude note|close|log` could not infer the
  current session. The Claude adapter now reads `CLAUDE_CODE_SESSION_ID` first and
  still accepts a hand-set `CLAUDE_SESSION_ID`; conflicting values are refused like
  the Codex pair.
- The test suite scrubs host identity variables, so running it from inside a Claude
  Code session no longer leaks that session into subprocess tests.

## [2.5.0]

### Upgrading from 2.4.0

Upgrade the engine (`uv tool upgrade cairn`) and the plugin, then run
`cairn claude export --all` and `cairn codex export --all` once. The export schema is now 2:
the full run re-renders every session document with the new head fields and, for the first
time, exports subagent transcripts as child documents. On a machine with a year of history
this is a one-time cost of a few minutes plus the embedding of the new child documents on
the next `cairn sync --cron`. Windowed cron runs never re-export old documents.

### Added
- `cairn invoke codex|claude`: run the other agent headlessly from either host, stream its
  events to a per-thread log, capture the real thread id, continue the same thread later
  with `--resume`, read progress mid-run with `cairn invoke status`, cancel with
  `cairn invoke cancel`, and finish pending publishing with `cairn invoke publish`. Defaults
  per peer (model, effort, profile, timeouts) live in the config `invoke` block.
- Every peer run exports the peer session at once, writes `links:` on both session
  documents, and records an exchange document (prompt, progress, answer and result per
  round) in the calling session's folder, so `/search` and `rg` find it (session recall
  lists the peer session; exchange documents stay out of the session timeline by design).
- Health for long-running work: execution state, activity with age, and outcome are
  reported separately; an idle watchdog kills a hung run; one invocation per thread is
  enforced; a runner killed mid-run leaves an orphaned round that `status` adopts.
- `cairn agents list|wait`: one view over the peer runs and the Claude and Codex subagents
  a session spawned, and a blocking wait for a whole fan-out.
- Claude Code subagent transcripts (`<session>/subagents/agent-*.jsonl`, including
  workflow agents) export as `claude-subagent` documents in the parent's folder with the
  agent's type, description, tool use id, spawn depth, request shape, model and lineage;
  parents gain a `## Subagents` index; child-to-parent messages render as Agent turns.
- Codex subagent rollouts export as `codex-subagent` documents with parent thread, role,
  nickname, path and depth; rollouts carry `originator`, `thread_source`, `effort`,
  `sandbox` and `approval_policy`; `custom_tool_call` records render like function calls;
  inter-agent messages render as Agent turns marked encrypted.
- `cairn recall list --include-subagents`; JSON rows carry `type` and `parent`.
- Skills `invoke-codex` and `invoke-claude` for both hosts, `references/peer-review.md`
  (gate prompts, critical evaluation, the bounded convergence loop), and peer-run recipes
  in the harness references.
- `links` is a preserved frontmatter field.
- `cairn doctor` probes the configured QMD: `qmd --version` (warns below the tested 2.5.3
  or on a prerelease) and `qmd status` as a runtime check (a binary that crashes opening
  its index is now a critical failure). The embeddings line reports documents, vectors and
  pending documents. `cairn doctor --strict-index` fails unless the index is readable and
  fully embedded; an empty index passes but says nothing can be verified.
- Full sync logs a `[qmd-verify]` line with the index-wide counts after `qmd embed`, and
  a `failed steps:` line naming every failed step before `=== FAILED ===`.

### Fixed
- Sync reported `[qmd-embed] ok` when QMD exited 0 with failed chunks (seen: 48,219 of
  131,291 chunks after QMD's 30-minute embed session expired). The whole embed output is
  now checked for failed-chunk reports and chunk errors, and the run fails. A clean exit
  logs `[qmd-embed] exited 0`; `[qmd-verify]` gives the verdict. Pending documents after
  the embed fail the run as `INCOMPLETE` (`failed steps: qmd-verify (incomplete)`), and a
  non-empty index with no vectors, an unreadable `qmd status`, or a `Pending` line in an
  unknown shape also fails it.
- Two `cairn sync` runs could overlap (an hourly cron run during a manual one) and
  interleave their log blocks. A per-data-root sync lock now lets one run at a time. The
  other records its mode under `<data_root>/sync-requests/`, logs one `skipped` line and
  exits 0; the running sync then runs, once, the stages the request needs that it did not
  run (a `--cron` request after a legacy `--hook` run gets the worker retry, the other
  exports, update, embed and verify; a full request after a full run gets a hook-worker
  retry). Requests that arrive during that pass wait for the next invocation.
- A timed-out sync step, hook export or `qmd update` killed only its direct child, so the
  Node grandchild behind the `qmd` launcher could keep running outside the index lock. The
  whole process group is now killed (also on Ctrl-C). A timeout keeps the partial stdout
  and stderr even when a descendant escaped the group, and process cleanup is bounded
  (`cleanup incomplete` is reported instead of an unbounded wait).
- Full sync no longer runs `qmd embed` after `qmd update` failed.
- The test suite wrote catalogs and lock files into the real home (`~/.cache/cairn`,
  `~/.local/state/cairn`); CI now fails if it does.
- Codex: a forked subagent rollout carries two `session_meta` records; the parser let the
  last one win, so the child was parsed as its parent and dropped by the fragment dedupe.
  The first record now wins and the replayed parent history is cut. On the author's
  machine this recovers 100 of 108 subagent rollouts.
- Codex: `custom_tool_call` and `custom_tool_call_output` records were silently skipped.
- Claude: messages a subagent sent to its parent were dropped as meta records.

### Changed
- Export schema 2; see Upgrading.
- `cairn doctor` no longer says "All critical checks passed." without a qualifier when the
  semantic index is empty, unreadable or has pending documents.
- Setup verifies keyword, vector and hybrid search separately and documents QMD
  compatibility and recovery without touching QMD's database.
- `cairn resume` refuses a subagent transcript and names the parent to resume instead.

## [2.4.0]

### Upgrading from 2.3.0

Run the [setup skill](skills/setup/SKILL.md) again to follow its
[update workflow](skills/setup/references/updating.md). It upgrades the engine first,
then the plugin, using the relevant host adapter. Afterwards it runs
`cairn hook install --harness claude` (or `codex`) so
the SessionEnd hook records the engine's interpreter and config. Until then the
bundled launcher falls back to `cairn` on PATH. If the plugin updates before the
engine, the launcher detects the 2.3.0 engine, runs the legacy `cairn sync --hook`
detached, and prints the upgrade command to the hook log.

Keep the existing Markdown store and QMD database; no full rebuild is required.
Legacy metadata remains readable and upgrades on export when native data is available.
For older history, optionally export each enabled source with `--all`, then run
`cairn sync --cron`. Rewritten documents need their embeddings refreshed; unchanged
documents do not. See the setup skill's update workflow for preservation and
unavailable-history behavior.
Reinstall hooks and the existing cron entry to record the complete QMD environment.

### Added
- Hooks and cron retain the selected QMD configuration, cache and database paths,
  including effective defaults, instead of inheriting a different host index.
- Index writers coordinate on canonical configuration and database resources, even
  when environment aliases or different cache directories refer to shared state.
- Collection discovery and registration time out after 30 seconds; failed hook jobs
  release their locks and can be retried.
- Legacy Claude `agent-*` sidechains are intentional skips, not export failures.
- Legacy date-only records retain their recorded day label across machine timezones.
- Structurally invalid catalog caches rebuild from Markdown instead of crashing.

- Shared Claude/Codex harness adapters, portable packaging, explicit Codex onboarding,
  and discovery-based lifecycle registration with trust diagnostics.
- Durable session exports queued to a detached worker; failures get at most three attempts,
  index updates are serialised, and embedding stays out of the callback. Completed and
  disabled requests and exhausted failures are pruned seven days after becoming terminal.
  `cairn hook retry SOURCE:FULL_SESSION_ID` explicitly resets a failed request's attempt
  budget; `cairn hook status`
  shows every actionable request plus the ten most recent completed ones (`--all`).
- Recall of exported conversations across sources with source-qualified IDs, UTC activity
  filtering, schema migration, bounded expansion, and safe concurrent annotations.
- Native resume command selection, host-aware diagnostics, and shared skill references.
- A stat-validated session catalog (`$XDG_CACHE_HOME/cairn/catalogs/`) so session lookup,
  `list` and `recall` cost one directory walk instead of parsing every exported file.
  The catalog is a derived cache: entries are trusted only while the file's
  mtime/ctime/size/inode match, and a missing or corrupt catalog is rebuilt.
- A POSIX `sh` hook launcher (`hooks/launch.sh`) that never depends on the macOS
  `/usr/bin/python3` stub.
- Resource locks under `~/.local/state/cairn/locks/` keep lock files out of Markdown
  and QMD directories while coordinating shared canonical paths across profiles.
- Community health files: `CODE_OF_CONDUCT.md`, `SECURITY.md`, issue and pull
  request templates, and Dependabot configuration.
- CI: a `version-bump` gate that requires `__version__` to change when
  `src/cairn/` is modified.
- Live verification and outstanding desktop/skill-evaluation acceptance recorded in
  `docs/codex-acceptance.md`.

### Fixed
- Hook and cron index updates create the QMD database and config directories they
  pin, so the first job on a machine where QMD has never run no longer fails.
- A code fence left open in `## My Notes` no longer swallows the conversation that
  follows it, which made every export append another copy of the conversation.
- Granola notes and summaries containing `## Conversation` no longer cause
  handwritten `## My Notes` content to be discarded on re-export.
- Recall expansion preserves embedded CRLF line endings so message limits remain
  accurate for existing exports. Annotation edits preserve transcript bytes and
  their turn lengths as well.

### Changed
- The setup skill handles existing installations through a dedicated update workflow;
  the README points users there for upgrades and optional historical metadata backfill.
- Exported frontmatter records `activity_dates` (unique UTC days) instead of one line
  per message timestamp; the full timestamps remain in each turn header. Files written
  by the pre-release branch with `activity_timestamps` are still read.

## [2.3.0]

### Added
- First-class ripgrep search in the skills. `/search` gets an rg engine (`--exact`,
  or chosen automatically for identifiers, error strings, paths, session IDs and
  regex), and `/recall` topic mode runs an exact-match rg pass next to the BM25
  searches. rg reads the markdown directly, so it also finds files that QMD has not
  indexed yet.
- The skills resolve each collection's directory from `qmd collection show`, so rg
  also covers collections outside `data_root`. No path is hardcoded.
- Output guardrails for rg in both skills: list files first (`-l`, newest first via
  `--sortr modified`, capped with `head`), then print lines for chosen files only with
  `-M 300 -m 5`. A session transcript can hold a single line of several megabytes.
- `cairn doctor` checks for `rg` on PATH. A missing rg is a warning, never a failure.
- `/cairn:setup` preflight reports `rg` and offers to install it (optional).

## [2.2.0]

### Added
- The plugin manifest version is now locked to the Python package version:
  `.claude-plugin/plugin.json` declares `version` equal to `cairn.__version__`,
  enforced by a test (and `release.yml`) so the plugin and engine can never drift
  apart in the repo. One release is one version across both artifacts.
- `cairn doctor` detects plugin/engine drift: given the plugin manifest
  (`--plugin-manifest`, or `$CLAUDE_PLUGIN_ROOT` when run from the plugin) it compares
  the installed engine version to the plugin version and tells you to
  `uv tool upgrade cairn` (or `/plugin update`) when they differ.

### Changed
- The CI `version-bump` gate now fires for any user-facing change - the engine
  (`src/cairn/`) **or** the plugin (`skills/`, `hooks/`, `.claude-plugin/`,
  `commands/`, `agents/`) - so plugin-only changes also bump the shared version (and
  the plugin cache actually refreshes for users).
- `service-docs --version` now reports the cairn package version instead of a stale
  hardcoded `1.0.0`.

## [2.1.0]

### Added
- Self-healing QMD collection registration: `cairn sync` now idempotently runs
  `qmd collection add` for every enabled collection that has markdown on disk
  (new `qmd-collections` step, before `qmd update`, in all modes). A fresh install
  no longer needs the manual `qmd collection add` step, and sources that produce
  data later (Cursor/Codex/Granola) register automatically on a subsequent sync.
- `cairn doctor` now checks that enabled collections are registered in qmd and that
  the index has embedded vectors - so a green doctor reflects a searchable index,
  not just wired-up plumbing. Both are warnings (a fresh install is legitimately
  empty until the first embed).
- `cairn.qmd.list_collections()` and `cairn.qmd.ensure_collection()` helpers.
- `cairn config add-service-doc NAME PATH [-d DESC]` and `cairn config
  remove-service-doc NAME` to configure the `service-docs` collection's folders from
  the CLI (previously `service_sources` could only be set by hand-editing JSON). The
  add command validates the path exists and clears the bundled placeholder on first
  use. `cairn config show` now lists each service-docs folder.
- `/cairn:setup` now gives service docs their own question (separate from the session
  sources) and prompts for the folders to mirror, instead of bundling service-docs on
  the same checkbox as granola.

### Changed
- The first `qmd embed` during `cairn sync --cron`/`--all` may download ~2GB of
  models; its timeout is raised from 600s to 3600s so an unattended first run can
  finish.
- `/cairn:setup` now bootstraps collections and runs the first embed (watched via
  the Monitor tool) and verifies a real query returns results before declaring
  success - it no longer stops at a green `cairn doctor`.

## [2.0.0]

- Repackaged as an installable CLI (`src/` layout, hatchling) and a Claude Code
  marketplace plugin (skills + SessionEnd hook).
