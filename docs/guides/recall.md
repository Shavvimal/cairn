# Recall, search and the session commands

The `/recall`, `/search` and `/cairn` skills, deep recall, digests, citations, provenance, the exporter guards and the recall-first instructions. This guide describes the current version. Start at the [README](../../README.md); the other guides are listed in the [documents index](../README.md).

## `/recall` — load context from previous sessions

```text
/recall yesterday              # temporal: scan session history by date
/recall last week
/recall authentication work    # topic: BM25 across QMD collections, one hybrid search when BM25 finds too little
/recall --deep that pricing idea  # topic: also run one hybrid (vector) search
/recall digest yesterday       # one day's sessions condensed, every line cited to its frame
```

## `/search` — fast inline lookup

```text
/search webhook processing            # search all collections
/search analysis pipeline -n 3        # limit results
/search onboarding -c granola-sessions   # specific collection
/search ECONNRESET --exact            # exact string or regex, via ripgrep
```

`/search` uses QMD BM25 for topics and ripgrep for literal strings (identifiers, error text, paths, session IDs) and regex. ripgrep reads the markdown directly, so it also finds sessions exported after the last index update. `/search QUERY --deep` runs one hybrid (BM25 + vector) search through `cairn recall search`; it takes seconds rather than a fraction of a second. The skill resolves each collection's directory from `qmd collection show`, so collections outside cairn's data root (such as your own notes folder) are searched too.

## `/cairn` — drive the CLI (export, list, annotate, resume)

Every windowed source (claude, codex, cursor, granola) shares the same verbs — `export`, `list`, `context`, `note`, `close`, `log`, `decide`, `supersede`, `forget` — with `export` defaulting to the last 24h:

```bash
cairn claude export --since 7d   # export the last week of Claude sessions
cairn cursor export --all        # export all Cursor sessions
cairn granola export             # export the last 24h of meetings
cairn claude list --json         # list exported sessions as JSON
cairn resume codex:FULL_ID        # print a native resume command (Claude or Codex)
cairn claude resume --pick       # legacy interactive Claude picker
cairn codex note "progress"      # add a timestamped note
cairn codex decide "Use one PR per layer" --kind decision --revisit-by 2026-12-01
                                 # add a row to the session's ## Decisions table
cairn codex forget 3 --reason hallucination
                                 # withdraw row 3; a later decide of the claim exits 3
cairn recall decisions --overdue # active decision rows due for review
cairn recall upgrade-citations --dry-run
                                 # stored citations with an id under 8 characters
cairn claude memory import --dry-run
                                 # plan: Claude auto-memory notes as decision rows
```

`forget` strikes the row as `~~claim~~ withdrawn: <reason>` and appends a SHA-256
fingerprint of the normalised claim to `withdrawn.jsonl` in the data root. The ledger
holds no claim text. Withdrawal does not erase: the claim stays in the session document
until you edit the file, in the QMD index until the next index update after that edit,
and in any backup or copy of the file. Recall and the digest hide withdrawn rows.

`cairn claude memory import` adds each Claude Code auto-memory note of the current
project as a decision row: in the session that wrote it when cairn exported that
session, else in `<data_root>/decisions/<project>.md`. A re-run adds only new notes.
Notes hold whatever Claude saved, private names included. The import writes only into
the data root, beside the exported sessions. If the data root is inside a git work tree,
keep it git-ignored and untracked (the import does not check); do not copy a decisions
document into a tracked file.

Service docs is a verbatim mirror with no `--since`/`--all`:
`cairn service-docs export [--clean]`.

## Deep recall

`cairn recall search QUERY -q VARIANT... [-c COLLECTION]... [--deep | --no-deep] [--json]`
runs one `qmd search` (BM25) per phrasing per collection, then at most one hybrid
`qmd query` and merges the two by document (reciprocal rank fusion, each hit labelled
`bm25`, `hybrid` or `bm25+hybrid`). The hybrid query runs on `--deep`, or on its own when
BM25 finds fewer than `recall.deep.min_hits` distinct documents (default 3; a score floor,
`recall.deep.min_top_score`, is off by default because qmd 2.5.3 BM25 scores cluster between
0.8 and 0.95 for good and nonsense queries alike). It is skipped, with a one-line note, when
`qmd status` cannot be read, the index has no vectors, or the last embed is older than
`recall.deep.max_vector_age_h` (default 72); pending documents do not stop it, the note says
how many only BM25 can find. `recall.deep.timeout_s` (default 30) kills a slow query with its
process group; `recall.deep.rerank` (default false) passes `--no-rerank`. Measured once on
one machine: BM25 0.1 to 0.3 s, hybrid 8 to 24 s without rerank and more under load.

`cairn doctor` probes the configured QMD (`--version`, then `status` as a runtime check)
and reports pending embeddings. `cairn doctor --strict-index` fails unless the index is
readable and fully embedded; setup uses it. cairn is tested with QMD 2.5.3; a newer
version is judged by the same runtime and output checks, not by its number.

A doctor line or a failed command names a code such as `[QMD_MISSING]`; `cairn errors CODE`
prints its meaning, the next step and a verify command (`docs/error-codes.md`).

Recall uses the shared exported Markdown store, independent of the active harness:

```sh
cairn recall list yesterday --all-projects --refresh --json
cairn recall list "last week" --source codex --project /absolute/project
cairn recall expand codex:FULL_ID --max-msgs 30 --max-chars 20000
cairn recall digest yesterday --all-projects --json
cairn recall digest yesterday --all-projects --provenance tool --json
cairn recall frame claude:FULL_ID 12 --frames DIR/claude-SHORTID.frames.jsonl
cairn recall gaps --json
cairn recall verify journal.md --digest DIR   # every [SOURCE:ID fN] citation and quote checks
```

`cairn recall gaps` reports what recall cannot see right now: export lag per source,
files changed after the last `qmd update`, collections QMD has not registered, disabled
sources and a missing rg. Each gap has a severity and, where one exists, the command
that fixes it (`fix` is `null` for a disabled source or a missing rg), and the
last line is `status: clean` or `status: degraded`. `cairn recall list --json --coverage`
prints `{"sessions": [...], "coverage": {...}}`, and `cairn recall digest --json` gains a
`coverage` key: the store gaps that can hide a session in the window, with a verdict of
`found`, `clean-miss` or `degraded-miss`. An empty result with a degraded verdict is not
proof that nothing happened.

`digest` condenses one UTC day of sessions for a model to read, with provenance. Each
session gives two files in `--out` (default `$XDG_CACHE_HOME/cairn/digests/DATE/`):
`<source>-<shortid>.md`, the condensed body with one `<!-- fN TS ROLE -->` marker per frame,
and `<source>-<shortid>.frames.jsonl`, one row per frame with its offset, length and hash.
The digest ordinal `N` is the stable id; the `cairn:turn` markers in an export are length
frames, not ids. `cairn recall frame REF ORDINAL` prints one frame as exported, and with
`--frames` it warns when the frame changed since the digest. Dates are those of the
exported frames: a Codex tool result that arrives after midnight stays on its call's day.

`--json` prints `{"sessions": [...], "skipped": [...], "excluded": [...]}`: one row per
written session (`ref`, `path`, `frames_path`, `role`, `parent`, `provenance`, `owner`,
`project`, `cwd`, `frames_today`, `chars`, `truncated`), one `{"ref", "reason"}` per legacy or corrupt export
left out, and one `{"ref", "owner"}` per session a routine owns. A routine's own sessions
(`owner: routine:<name>`) and their subagents are left out of the digest so a journal run
never feeds the next journal; `--include-routine-sessions` keeps them. Exit 0
means at least one session was written. Exit 3 means an empty day: no session qualified,
so the directory holds only its marker. This is the routine's `prepare` contract, so a
digest as `prepare` stamps such a day `empty`.


Every session document and every peer exchange document carries a `provenance` key in its
front matter: directly before `status:` in a session document, directly before `title:` in
an exchange document. The key says who produced the body text. It is
not the digest's frame citations, which this guide also calls provenance.

| Value | Meaning |
|---|---|
| `tool` | cairn exported it from the harness log of a session that a person drove |
| `agent` | an agent wrote the prompts: a peer run (first user message is the `cairn invoke` preamble), a subagent transcript, an exchange document |
| `imported` | mirrored from another application: a Granola meeting |
| `user` | a person wrote it by hand |

The exporter owns the key and writes it again on every re-render, so a hand edit does not
last; use `tags` to label a document yourself. A document exported before the key existed
gets a value from its front matter when it is read: a subagent type reads `agent`, Granola
reads `imported`, an `owner` label or a `parent` link reads `agent`, and the rest read
`tool`. The digest also reads `agent` when the first user message with text starts with
the invoke preamble. A stored value outside the four prints a warning on stderr and reads as the derived value.

`cairn recall list --json` and `cairn recall digest --json` rows carry `provenance` and
`owner` (the stored owner label, or `null`; the digest also takes the label from the
invoke preamble). On both commands, the repeatable `--provenance VALUE` keeps only
documents with that value: `--provenance tool` leaves out peer runs and routine runs.
Neither filter needs QMD. The `recall list` filter reads front matter only. A digest
filtered down to no session exits 3, as an empty day does.

`verify` checks a journal written from a digest. A citation is `[SOURCE:ID fN]`, one frame
per bracket, with the digest's `ref` (full, or a unique prefix of at least 8 characters).
Each citation must name a frame the digest kept, unchanged since, and each quoted span (in
double quotes, at least 15 characters, or a `>` block quote) must be in a frame its block
cites. It prints `FILE:LINE: REASON: DETAIL` per failure and exits 0 when all pass, 4 when
one fails and 1 on an error; `--json` gives the counts and failures, and `--fix` moves
failing blocks under `## Unverified`. See `docs/journal-verify-spec.md`.

Dates are UTC and match recorded activity, not every day between start and finish.
Listing defaults strictly to the current directory; use `--all-projects` to broaden it.
Legacy date-only records are labeled; unknown counts do not exclude meetings. Unique
prefixes are accepted, collisions fail with source-qualified choices. `--refresh` exports
without QMD and returns failure if refresh failed. Schema upgrades preserve annotations
even when native mtime is unchanged; unavailable native data leaves old exports intact.

Every export checks whether its source actually changed (mtime/timestamp/hash) before doing work, so a "nothing changed" run is nearly instant. Steps are timed and logged to `.context/logs/context-sync.log`.

**Exporter guards.** A host can change its transcript format without notice. An export
refuses to write a session whose source file holds records but renders no user or
assistant message, prints `Error: parser drift: SOURCE:ID KIND: ...` and exits 1. The
last good document stays in place. The finding is kept in
`<data_root>/exporter/findings.json` until a later parse of that session succeeds; the
hook worker stores the same message as the request error. A top-level session with
assistant turns but no user turn is written with a `Warning: parser drift: ... no-user-turns`
line. An existing document whose frontmatter does not parse blocks its re-export with
`Error: refusing to re-export ...; fix or move it`. `cairn <source> export --json` prints
one JSON object on stdout (documents written, findings, the spec target) and sends the
human lines to stderr. Every exported document carries `exporter_version` and
`exporter_spec_target`: the adapter version and the date its record shapes were last
checked against a live store.

`cairn sync --cron` and `cairn sync --all` then run a gap check for Claude Code, Codex
and Antigravity. It compares the session files changed in the last 30 days (leaving out
files changed in the last 10 minutes) with the documents in the collection, re-exports
the missing ones once with `--since 30d` and checks again:

```text
  [gap-check] codex-sessions: 41 on disk in 30d, 1 missing, 0 held by parser drift
  [gap-heal:codex-sessions] ok (2.1s)
  [gap-check] codex-sessions: after heal 0 missing
  [exporter-drift] 1 open findings: claude:5e551000 zero-messages
```

A session with an open drift finding is "held", not missing. A gap the heal cannot close
fails the `gap-check:<collection>` step, so the run ends `=== FAILED ===` with that step
named. The `[exporter-drift]` line repeats on every sync while a finding stays open.
Cursor is not in the gap check. A document you delete by hand comes back on the next full
sync while its source file is under 30 days old; move the source file or wait for the
window to pass. `cairn sync --hook` runs neither step.

`cairn doctor` prints one `exporter [SOURCE]` line per enabled adapter with its spec
target, up to five `parser drift` warnings (oldest first), and a read-only
`gap check [COLLECTION]` line per covered collection. These lines warn and never fail
the doctor run.

Everything a session spawned lives in one folder named after its document,
`<collection>/<project>/<date>-<shortid>/`: subagent transcripts as `agent-<id>.md`
(`type: claude-subagent` or `codex-subagent`, hidden from `list`, shown by
`cairn recall list --include-subagents`) and peer exchanges as `exchange-<peer>-<short>.md`.
The parent document carries a `## Subagents` index. Export windows use the newest mtime
across a parent and its children, so a background agent that finishes after the parent's
SessionEnd is still picked up. After upgrading to 2.5.0, run `cairn claude export --all` and
`cairn codex export --all` once to render the new schema and the child documents.

Session lookup, `list` and `recall` read a per-collection catalog under
`$XDG_CACHE_HOME/cairn/catalogs/` rather than parsing every exported file. The markdown
stays the only source of truth: an entry is trusted only while the file's mtime, ctime,
size and inode still match, changed files are re-parsed, and a missing or corrupt catalog
is rebuilt from the files. On a store of 8,000 Claude sessions a lookup drops from about
a second to under 100 ms. The catalog never lives inside the corpus, so a git-tracked
data root does not see it.

Locks live under `~/.local/state/cairn/locks/`, outside the corpus and QMD directories.
Their identities use canonical resource paths, so different config/cache environments
still coordinate on shared files. Lock files remain in place to keep waiting writers
on the same inode.

## Recall-first instructions

The recall and search skills only help when the agent thinks to use them.
`cairn instructions install --harness claude|codex` adds a short marked block to the user
instruction file: `CLAUDE.md` in the Claude Code config directory (`$CLAUDE_CONFIG_DIR`,
else `~/.claude`), or `AGENTS.md` in the Codex home (`AGENTS.override.md` when that file
holds text, because Codex then loads it instead). The block tells the agent to run recall
before it asks about past work, to use `--exact` search for literals, and to ask with a
hypothesis. cairn changes only the text between `<!-- cairn:recall-first:begin v1 -->` and
`<!-- cairn:recall-first:end -->`, plus the one blank line that separates the block from the
text above it. `--dry-run` prints the diff, `show` prints the block for
a paste by hand, and `status` reports each harness. `cairn instructions remove --harness
claude|codex` deletes the block and records an opt-out, so a later `install` from the setup or update workflow does
not add it back without `--force`. Deleting the block by hand counts as the same opt-out.
`cairn doctor` reports the block state as a warning only.
