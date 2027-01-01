# Contributing to cairn

Thanks for your interest in improving cairn. This project is small and pragmatic — contributions of all sizes are welcome, from typo fixes to new source adapters.

## Ground rules

- Be respectful. This project follows the [Code of Conduct](CODE_OF_CONDUCT.md).
- Keep changes focused. One logical change per pull request.
- Discuss large changes first by opening an issue, so we agree on direction before you invest time.

## Development setup

cairn's runtime is standard-library only; the dev tooling and the optional Granola path live behind extras.

```bash
git clone https://github.com/shavvimal/cairn
cd cairn
make install        # uv sync --extra granola
```

The editable install resolves `cairn.config.json` at the repo root via the dev fallback, so local edits are picked up without a global install.

## Before you open a PR

Run the full local gate — this mirrors CI exactly:

```bash
make check          # ruff lint + ruff format --check + mypy + unittest
```

Individual targets are available too: `make lint`, `make format`, `make typecheck`, `make test`.

CI runs the same checks across Python 3.11, 3.12, and 3.13. A PR must be green before it can merge.

## A new test must fail without its fix

A test that passes with and without its fix pins nothing, and it keeps passing after a
later change breaks the behaviour. A comparable project audited its new tests and found
that most of them passed on the baseline, without the fix they claimed to cover. cairn
therefore asks for evidence with every new or changed test.

Run the check for each new test:

```bash
make discriminates TEST=tests.test_x.TestY.test_z
```

On a stacked branch, name the parent so that only your change is reverted:

```bash
make discriminates TEST=tests.test_x.TestY.test_z SINCE=my-parent-branch
```

The script (`scripts/check-test-discriminates.py`) copies the working tree to a temporary
directory and reverts the source files there to their content at the base ref. By default
these are the files under `src/` that changed since the merge-base with `main`, and
`FILES='hooks/launch.sh'` picks others. The script runs the test in the copy and requires
it to fail. Then it runs the test in your real tree and requires it to pass. Your working
tree is never modified, so an interrupted run cannot lose work. Paste the line it prints
into the PR:

```text
reverted src/cairn/x.py (+12 -3) to f0ea1e1, ran tests.test_x.TestY.test_z -> FAIL (1), restored -> PASS
```

| Exit | Meaning | What to do |
| --- | --- | --- |
| 0 | the test fails without the fix and passes with it | paste the line |
| 1 | the test passes without the fix | tighten the assertions |
| 2 | usage or setup error | read the message |
| 3 | the test did not run on one tree (import error, nothing ran, all skipped) | see below |
| 4 | the test fails with the fix | fix the test or the code |

Exit 3 usually means the test imports a name the fix adds. That proves a name changed,
not that the behaviour did. Paste the line anyway, and add one mutation probe: break the
new code on purpose (return the wrong value, drop the check), run the test, record how
many tests failed, then undo the edit. A test of unchanged behaviour (a characterisation
test) states that in place of the line.

Assertions that pass on broken code, and that review will reject:

- only `assertNotEqual(code, 0)`: a missing binary or a crash also exits non-zero;
- a substring that the broken output also contains;
- membership in a set that holds every value the code can return;
- a mock of the function under test.

### Save test output to a file

Save test output to a file and read it with the real exit code. Never pipe a test run
through `head` or `tail`:

```bash
make check > /tmp/cairn-check.txt 2>&1; echo "exit=$?"
```

A pipe reports the exit status of its last command, so `make check | tail` exits 0 when
the tests fail. `tail` also drops the start of the log, where the first error is. Read
the whole file, and report the number that `echo` printed.

### Tests never touch the real home

No test reads or writes the home directory of the person or the runner that runs it.
Two things hold this:

- A fixture takes every per-user directory from `tests.homes.home_env(root)`: `HOME`
  and the four `XDG_*` directories, all under the test's own temporary directory. It
  puts them in `os.environ` for code that runs in the test process, and in the `env` of
  every process it starts. The engine keeps lock files under `HOME` and its receipts,
  catalogs and stamps under the `XDG_*` directories, so a fixture that sets only some of
  the five leaves the rest in the real home.
- `make test` (and so `make check`) gives each worker process of the suite its own
  empty temporary home, with the same five variables set. A class that leaves anything
  there fails with `left files in HOME:`, the paths and the name of the class. A file
  that appears later, from a process that a test left running, fails the run at the end
  with `tests left files in HOME:`. CI runs the same command, and checks afterwards that
  `~/.local/state/cairn` and `~/.cache/cairn` do not exist in the runner's own home. A
  fixture that forgot a variable shows as that error, not as files in a real home. The
  private-terms list of the hygiene test is the one file read from the real home; the
  test script passes its path in `CAIRN_PRIVATE_TERMS`.

A single test run by hand (`python -m unittest tests.test_x`) has only the first of the
two, so write the fixture first.

### The suite runs in parallel

`make test` runs `scripts/run-tests.py`. The script finds the tests as
`python -m unittest discover -s tests` does, starts one worker process for each core and
gives each test class to the next free worker. The tests of a class keep their order and
stay in one process. A module with a `setUpModule` or a `tearDownModule` goes to one worker
as a whole, so that fixture runs once. On 18 cores the suite takes about 35 s, where one process took
260 s (1,841 tests, 2026-12-31).

Which classes share a process changes from run to run. So a test must pass whatever ran
before it, and while other tests run in other processes:

- It writes only under its own temporary directory, never to a fixed path such as
  `/tmp/cairn-test`.
- It listens on port 0 and reads the port that the system gave it.
- It waits for a state (a file, a line of output, an exit) with a deadline that fails
  the test. It does not sleep for a fixed time and then assert, and it does not expect
  an exact duration in a text, because on a loaded machine a process can be slower.
- It leaves its process as it found it. A fixture undoes each change of an environment
  variable, the working directory, the umask or a signal handler with `addCleanup`, for example
  `patch.dict(os.environ, ...)` started in `setUp` and stopped with
  `self.addCleanup(patcher.stop)`. Clean-ups run after `tearDown` and in reverse order,
  so a fixture built on another fixture is undone first. A base fixture that restores in
  `tearDown` gets this order wrong when a subclass adds a patch.
- It does not need a test of another class to run first.

The script checks what it can on every run, and each error names the class or the test.
It cannot see other state that a class leaves in its process, such as a module attribute
or a filled cache (`config.get_config` is one), so a fixture clears those itself. A signal
handler that a class leaves at the default of the system is put back with no error,
because a library that takes its handler away again does that (`asyncio`).

| The run fails when | The error says |
|---|---|
| a test that discovery found gives no result, or a result arrives that discovery did not ask for | `N tests gave no result: ...` |
| a class leaves a file in the home of its worker | `left files in HOME:` and the paths |
| a class leaves an environment variable, the working directory or the umask changed, or leaves a signal handler of its own or an ignored signal (the worker then puts the old state back) | `(the process after the class)` and the names of the variables, never their values |
| `load_tests` of a test module returns a suite class of its own, whose `run` method no worker would call | `(a suite class of a test module)` |
| a worker process ends while it runs a test | `worker N ended with exit code C while it ran ...`; the other workers go on |
| a worker process ends with an exit code other than 0 after its last class | `worker N ended with exit code C after its last class` |
| a fixture ends the process with `sys.exit`, also with code 0 | `outside a test, the class ended with:` |

The report shows the output of a test only when that test fails, under its traceback,
with the command that runs that one test again. After a failure it also names the
classes that the same process ran before. If the test passes alone, run it after those
classes in one process, for example
`uv run python -m unittest tests.test_a.FirstTest tests.test_b.FailingTest`. Every run
ends with each skipped test and its reason, and with each warning and the number of
times it showed. A test that still runs after 60 s is named while it runs.

Options: `--jobs 1` runs the classes one after another, `--durations 20` lists the 20
slowest tests, `--logs DIR` keeps the whole output of every worker in `DIR`, and
`--grace SECONDS` sets how long a worker gets to end after a signal (5 s).

Ctrl-C, `SIGTERM` and `SIGHUP` stop the run, unless the run started with that signal
ignored (`nohup`, or a background job of a script). A worker handles signals as one
Python process does, because the script installs nothing in it:

- Ctrl-C in a terminal goes to the script and to the workers. Each test gets one
  `KeyboardInterrupt`, so its `finally` blocks and `with` blocks run. `tearDown` and the
  `addCleanup` functions do not run after an interrupt: `unittest` skips them.
- `SIGTERM` or `SIGHUP` to the script: the script sends each worker that runs a test
  one interrupt, with the same effect. One process would end at once.
- An interrupt to the script alone (`kill -INT` with its process id) does not reach the
  workers. A test that does not end in 5 s is then stopped.

A worker that has not ended after 5 s is stopped, and a worker whose parent process is
gone ends at its next test.

### Recording harness evidence

An acceptance document for a harness (`docs/codex-acceptance.md`) opens with a dated
table of three columns. "Behaviour" names one behaviour per row. "Automated evidence
(test name, date)" names the test and the date and commit it last passed, or `none`. "Remaining manual evidence (what, who, how to record)" names
what only a real host can show, who checks it, and where the result goes. A manual item
moves to the automated column when a test covers it, and is never deleted. Use the
template in `docs/test-discipline-spec.md`, section 5.2. When you add a file under
`docs/`, add its row to `docs/README.md`.

## Documented commands must parse

`tests/test_docs_cli.py` reads every `cairn ...` command in a fenced block, and every
inline code span that starts with `cairn `, in README.md, CONTRIBUTING.md, `skills/`,
`references/`, `docs/` and the `cairn help` text, and parses it with the real argparse
parser. If you rename a flag or a subcommand, fix the docs that name it. Write one command
per line, because `install | uninstall NAME` runs as a shell pipe when it is pasted. Put
`<!-- cairn-cli: historical -->` on the line above a fence that shows an older release's
CLI. Put `<!-- cairn-cli: skip -->` on a line whose inline code is not a command (an exact
error string or a label), or on the line above a fence that quotes a file body. Rerun the
check alone with `uv run python -m unittest tests.test_docs_cli`. Inline code is held to a
looser rule than a fence: it can name a command group or a flag without its required
arguments (`cairn routine`, `cairn recall digest --out`), but an unknown flag still fails.
The spec, `docs/docs-cli-truth-spec.md` section 3.5, lists the exact relaxations.

## Architecture rules

`tests/test_architecture.py` parses `src/cairn` and holds ten rules:

- No import cycle between modules. An import inside a function counts. An import under
  `if TYPE_CHECKING:` does not.
- No function body written twice. Keep one definition in the module that owns the
  concept, and import it.
- No name that the package never uses. A test of its own and a listing in `__all__` are
  not a use.
- No `_private` name used outside the module that defines it. Give the name a public
  form in its owner, or add a method that does the job.
- No name imported from a module that only imported it. Import each name from the
  module that defines it. A package `__init__` is the one place that hands names on.
- No list of harness names outside `src/cairn/registry.py`. Derive it from `HARNESSES`.
- No read of the config at import (a default argument and a decorator count), and no
  `get_config` outside a command entry point (a function that `cairn/__main__.py`
  dispatches to). Every other function takes the config, or the value it needs from
  it, as a parameter. An adapter gets the config through its constructor. The few
  functions that must read it themselves are in `_CONFIG_ROOTS`, each with its reason.
- No import in `src/cairn/__init__.py`. The package root holds `__version__` only.
- No regular expression for a frame citation (`[claude:3f2a9c1e f12]`) outside
  `src/cairn/citations.py`. That module owns the format: use `JOURNAL` for prose,
  `is_input` for what a command takes, `STORED` for a row on disk.
- No import of a multiplexer adapter (`src/cairn/multiplexers/<name>/`) from outside it,
  except by `cairn/multiplexers/__init__.py` and by the dispatch table of
  `cairn/__main__.py`. No environment variable name of an adapter in a module outside
  it. The rest of cairn imports `cairn.multiplexers`, so a user without a multiplexer
  never runs adapter code, and one adapter can be removed in one place.

An allowlist entry needs a reason, and the test fails when an entry no longer applies.
The lists for import cycles and unused names are empty. Fix the code before you add an
entry.
Rerun the check alone with `uv run python -m unittest tests.test_architecture`.

## Public-repo hygiene

This repository is public. Do not commit a private project or client name, a private
repository link, an absolute home directory path, a personal email or a cloud account id,
in files, commit messages or PR text. Anonymise a post-mortem or plan that comes from work
on a private codebase. `tests/test_public_hygiene.py` fails the gate on the generic shapes
and, locally, on the names you list in `$XDG_CONFIG_HOME/cairn/private-terms` (untracked,
one per line). See `CLAUDE.md` for the full rule.

## Adding a new source

Each source is a thin adapter over the shared renderer. Adding one is typically:

1. An adapter module `src/cairn/sources/<name>.py` with a class `<Name>Source` that
   subclasses `ConversationSource`. Its constructor takes the config: `self.store` and
   `self.output_dir` come from it. Only `main()` calls `get_config()`.
2. One `Source(...)` row in `src/cairn/registry.py`. The dispatcher, `load_source` and
   the lists of source names derive from the rows.
3. A config block in `cairn.config.example.json` (and its packaged copy) and a reference
   doc under `skills/cairn/reference/`.
4. Tests under `tests/`, with invented fixtures.

## Adding a harness

A harness is an agent CLI that hosts cairn or runs as a peer of `cairn invoke`.

1. One `HarnessSpec(...)` row in `src/cairn/registry.py`: its label, its adapter class and
   what it can do (host, profiles, routines, budget, billing, hook, output schema, the
   wire APIs its CLI can be pointed at). Every list of harness names derives from the
   rows, and so do the peer's policy (`invoke.<peer>` in the config) and its
   `cairn invoke <peer>` subcommand.
2. An adapter module under `src/cairn/harnesses/` that follows the `Harness` protocol of
   `harnesses/base.py`.
3. Only when the CLI has a native permission flag of its own to expose: its subparser in
   `build_parser` of `src/cairn/invoke.py`.
4. When its CLI can be pointed at another model server: the wire APIs in the row's
   `endpoint_apis`, most preferred first, and an `endpoint_route` method and a
   `redirect_env` tuple on the adapter (the `EndpointRouter` protocol). See "Model
   endpoints" below.
5. A row in `RULES_BY_PEER` of `src/cairn/harnesses/secret_rules.py`, when it is a peer:
   a function that puts what keeps the CLI away from `~/.ssh` and dotenv files into the
   CLI's own user settings (deny rules, a permission profile, an extension), writes only
   what is missing, and says in its `scope` line what that does not stop.
   `cairn invoke deny-secrets` reads the rows, and `tests/test_secret_rules.py` fails
   while a peer has no row.

## Model endpoints

A peer can run on a model endpoint (`cairn invoke <peer> --endpoint <name>`) in place of
its own service. The design is in `docs/model-endpoints-spec.md`. Five rules keep it open
for a new provider and a new harness:

- An endpoint is data (`EndpointSpec`, from `invoke.endpoints` in the config). It lists
  the wire APIs its server speaks and names no harness. A new provider or model is a
  config entry and no code.
- A harness row lists the wire APIs its CLI can drive and names no endpoint.
  `src/cairn/endpoints.py` is the only module that joins the two: it picks the API they
  share and builds an `EndpointTarget`. Do not test a peer name or an endpoint name
  anywhere else.
- An adapter turns the target into its own flags and variables in `endpoint_route`. It
  reads no config and no environment there, puts the key in no argv (the runner sets
  `CAIRN_ENDPOINT_KEY` for the peer), and writes nothing to the CLI's own configuration.
  It raises `ValueError` for a wire API outside its row. Its `exec_argv` puts
  `InvokeRequest.route_argv` in every argv: fresh, resume and fork.
- The runner tests no peer name for an endpoint. What a round may not do on an endpoint
  (the profile cap, the thread's server, the environment) is checked once, in the runner,
  for every harness. The profile rule (`profile_refusal`) and the environment rule
  (`env_refusal`) are functions of `src/cairn/endpoints.py`, because the matrix asks them
  too. The variables that cairn itself owns are in `src/cairn/peer_env.py`.
- An adapter never holds the endpoint key. `Redactor` in `src/cairn/endpoints.py` takes
  the key out of each stream line before `parse_event` reads it, calls the adapter once
  for each line, and withholds the text in a process that does not hold the round's key. Every text of a peer that becomes a
  record or an output goes through it (`Redactor.parse`, `replay_file`, `_stderr_tail`,
  `_finish`). Do not parse a stream line for a record in any other way, and do not add
  key handling to an adapter.

Two listings read the same join and must not restate it: `matrix` (every harness against
every endpoint, `cairn invoke matrix`) and `discover` (what a server that is in no config
serves, `cairn invoke discover`). `matrix` calls `target_for` and the adapter's
`endpoint_route`, so a limit that an adapter raises there shows as a note of the pair, and
then `env_refusal`. It calls `profile_refusal` for the default profile of the peer, and
puts `--profile review` in the command when the endpoint refuses that profile.
`discover` reads its key with `endpoint_key`, as `target_for` does, and passes what the
server sent through `Redactor.text`: add no key rule to either listing. A new wire API
also gets its route in `API_ROUTES` of `src/cairn/endpoints.py`; `TestDiscover` in
`tests/test_invoke_matrix.py` fails when one has none.

`tests/test_invoke_endpoints.py` holds these: `TestHarnessRowsAndRouters` fails for a row
that names an unknown wire API, one its adapter cannot route, an argv that leaves the
route out, or a peer with no policy or subcommand, and `TestRoutes` fails when a route
puts the key in an argv or an adapter routes an API outside its row. `TestRedactor` fails
when a part of the key reaches an event's text through a cut or an escape of an adapter. A new wire API is a name in `WIRE_APIS` of
`src/cairn/registry.py`, then the rows and adapters of the harnesses that can drive it.

## The matrix TUI

`cairn invoke matrix --tui` starts a TypeScript app, `src/cairn/matrix_tui/`. It is the
one part of cairn that is not Python, and it ships in the wheel as source. Its
`README.md` names each module.

```bash
make tui-install    # npm ci in src/cairn/matrix_tui (needs Node.js 24 or later)
make tui-check      # tsc --noEmit, then node --test
```

CI runs `make tui-check` in its own job. `make check` stays Python only, so a machine
with no Node.js still runs the gate.

Rules, each with its guard:

- The app decides nothing about the work. A state, a note and a command come from
  `cairn invoke matrix --json`. `logic.ts` and `schema.ts` import no terminal library.
- The engine's answer passes a strict schema (`MatrixSchema` in `logic.ts`): an unknown key
  is an error. `tests/fixtures/invoke/matrix.json` is the contract of the two sides.
  `TestMatrix.test_the_fixture_of_the_tui_has_the_keys_and_states_the_engine_prints` holds
  it to the engine, and `logic.test.ts` parses it. If you add a key to the matrix, change
  the fixture and the schema in the same commit.
- Each npm package has an exact version, and the lockfile is committed
  (`TestTuiLauncher.test_each_npm_package_has_an_exact_version`). A new version of `tui`
  is its own change: read its changelog and run `make tui-check`.
- The launcher copies each `.ts` module that is not a test. A module that a shipped
  module imports must ship too
  (`TestTuiLauncher.test_the_app_ships_its_modules_and_manifests_and_no_test`).
- A test file ends in `.test.ts`. Any other `.ts` file in the folder ships to users.

## Adding a multiplexer

A multiplexer is the terminal program a session runs in (Rex today). It is not a source
and not a harness. See `docs/rex-support-spec.md`.

1. A package `src/cairn/multiplexers/<name>/`. Its `environment` module names each
   variable the multiplexer sets in a `..._ENV` constant, and the ones a headless peer
   must not inherit in `PEER_SCRUB_ENV`. Its `placement` module has two functions.
   `capture(env) -> Capture` runs in the session-end hook: it reads the environment,
   starts no process and raises nothing. `locate(captured, env) -> Capture` runs in
   the hook worker: it asks the multiplexer for the rest, within a bound, and turns a
   failure into the capture's `problem`.
2. `src/cairn/multiplexers/__init__.py` is the only importer: make `capture` ask each
   adapter in turn, and join the `PEER_SCRUB_ENV` tuples.
3. The stored keys stay the four `multiplexer*` keys of `frontmatter.PLACEMENT_FIELDS`.
   Store the multiplexer's own ids as it prints them.
4. A command of its own in the dispatch table, when the multiplexer loads an add-on.
5. A reference doc under `skills/cairn/reference/`, and tests with a stand-in binary
   (see `tests/fake_rex.py`).

## Changing a skill description

A harness picks a skill from the `description` in its `SKILL.md` frontmatter. The
quoted phrases after "Use when the user says" are the trigger list.

1. If you add, remove or reword a quoted phrase, update `skills/<name>/routing-eval.jsonl`.
   Each line is `{"intent": ..., "expected": ..., "ambiguous_with": [...]}`. Write the
   intent as a user would type it. Never copy a phrase of two or more words into it; a
   single-word trigger such as "recall" may appear inside a longer request. Each phrase
   needs one row that matches it and no other phrase of the same skill, unless it holds
   every word of a shorter phrase of that skill.
2. Run `uv run python -m unittest tests.test_skill_routing -v`. If you add or remove a
   `recall` phrase on purpose, also update the count in
   `test_quoted_phrases_after_marker_only`.
3. If the test reports a new overlap pair, decide whether the overlap is real. If it is,
   add the skill to the row's `ambiguous_with` and the pair to `DECLARED_OVERLAPS`. If it
   is not, reword the trigger.

The test checks the trigger text, not the harness router. A pass means the description
still names each request; it does not prove the harness picks that skill.

Before you open a PR that touches `skills/`, have each changed skill reviewed in a fresh
context (a person, or an agent that did not write the change) against the authoring
rules of its hosts: the Agent Skills specification, and the skill pages of Claude Code,
Codex and Antigravity. Paste the verdict in the PR body. cairn carried a repo-local
`skill-review` skill for this until 2.23.0; it now lives in the maintainer's personal
plugin set, so that one copy serves every repository. The limits that cairn enforces
stay as tests: `tests/test_skill_frontmatter.py` (description length and the YAML
subset), `tests/test_skill_routing.py`, `tests/test_docs_cli.py`,
`tests/test_plugin_manifest.py` and `tests/test_public_hygiene.py`.
Write skill text plainly: imperative steps, British spelling, no marketing adjectives.

## Pull request process

1. Fork and create a topic branch (`git checkout -b my-change`).
2. Make your change with tests and a green `make check`.
3. Open a PR against `main` and fill in the PR template.
4. A maintainer reviews; address review threads (they must be resolved before merge).
5. PRs are merged via **squash** to keep history linear.

## Commit messages

Keep them short and imperative ("add cursor workspace filter", not "added/adds"). Reference an issue number when relevant.
