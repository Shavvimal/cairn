.PHONY: install lint format typecheck test check discriminates tui-install tui-check tui-shot hero

# Sync the dev env including the optional `granola` extra (cryptography), so the
# Granola decrypt/export path is exercisable locally and in CI.
install:
	uv sync --extra granola

# scripts/check-test-discriminates.py is named alone: scripts/sync_plugin_manifest.py
# predates the linter config and is left as it is.
LINTED = src tests scripts/check-test-discriminates.py

lint:
	uv run ruff check $(LINTED)
	uv run ruff format --check $(LINTED)

format:
	uv run ruff check --fix $(LINTED)
	uv run ruff format $(LINTED)

typecheck:
	uv run mypy

# The tests never touch the developer's home. The suite runs with HOME and the XDG
# directories set to an empty temporary directory, and it fails when a test leaves
# anything there. So a fixture that forgets to point HOME at its own temp root shows as
# an error here, not as files in a real home. The one file read from the real home is
# the private-terms list of the hygiene test, passed by path.
test:
	@terms="$${XDG_CONFIG_HOME:-$$HOME/.config}/cairn/private-terms"; \
	home="$$(mktemp -d)"; \
	uv run env -u CAIRN_CONFIG -u CODEX_HOME -u CLAUDE_CONFIG_DIR \
		HOME="$$home" XDG_CONFIG_HOME="$$home/.config" XDG_STATE_HOME="$$home/.local/state" \
		XDG_CACHE_HOME="$$home/.cache" XDG_DATA_HOME="$$home/.local/share" \
		CAIRN_PRIVATE_TERMS="$$terms" \
		python -m unittest discover -s tests; code=$$?; \
	left="$$(find "$$home" -mindepth 1 | head -20)"; rm -rf "$$home"; \
	if [ -n "$$left" ]; then echo "tests left files in HOME:" >&2; echo "$$left" >&2; exit 1; fi; \
	exit $$code

check: lint typecheck test

# The matrix TUI (cairn invoke matrix --tui) is TypeScript and needs Node.js 24 or later.
# It has its own gate, so that "make check" runs on a machine with no Node.js.
TUI = src/cairn/matrix_tui

tui-install:
	cd $(TUI) && npm ci --ignore-scripts

tui-check:
	cd $(TUI) && npm run check

# The picture of the TUI in README.md, drawn from what the app draws.
tui-shot:
	node scripts/render-matrix-tui.mjs docs/images/matrix-tui.svg 100 24

# The animated cairn at the top of README.md. It needs Node.js 24, Chrome and ffmpeg.
hero:
	node scripts/render-hero.mjs docs/images/hero.gif

# Run one test with the fix reverted (it must fail) and with it (it must pass); print the
# evidence line for the PR body. See CONTRIBUTING.md, "A new test must fail without its fix".
discriminates:
	@test -n "$(TEST)" || { echo "usage: make discriminates TEST=tests.test_x.TestY.test_z [SINCE=REF] [FILES='src/cairn/x.py ...']" >&2; exit 2; }
	uv run python scripts/check-test-discriminates.py $(TEST) $(if $(SINCE),--since $(SINCE)) $(if $(FILES),--files $(FILES))
