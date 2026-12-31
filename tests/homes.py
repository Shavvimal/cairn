"""The per-user directories of a test.

No test may read or write the real home of the person or the runner that runs it. The
engine finds its per-user directories through five variables, and a fixture that sets
only some of them leaves the rest pointing at the real home. So a fixture takes all
five from one place.
"""

from __future__ import annotations

from pathlib import Path


def home_env(root: Path) -> dict[str, str]:
    """Every variable that names a per-user directory, pointed under ``root`` (a
    temporary directory of the test). Put it in ``os.environ`` for code that runs in the
    test process (``patch.dict(os.environ, home_env(root))``), and in the ``env`` of
    every process the test starts.

    ``make test`` runs the suite with the same five variables set to an empty directory
    and fails when a test leaves a file there: that is how a fixture that forgot this
    shows.
    """
    return {
        "HOME": str(root / "home"),
        "XDG_CONFIG_HOME": str(root / "xdg"),
        "XDG_STATE_HOME": str(root / "state"),
        "XDG_CACHE_HOME": str(root / "cache"),
        "XDG_DATA_HOME": str(root / "share"),
    }
