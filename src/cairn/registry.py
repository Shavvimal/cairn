"""Source and harness identities and capabilities, as data.

A source is the store that sessions come from; a harness is an agent CLI that hosts
cairn or runs as a peer. The two are independent: each has its own table here, and
every list of names elsewhere derives from these rows.
"""

from dataclasses import dataclass


@dataclass(frozen=True)
class Source:
    source: str
    collection: str
    session_type: str
    id_field: str = "session_id"
    windowed: bool = True
    targeted: bool = False
    on_hook_default: bool = False  # legacy `sync --hook` policy only
    # Frontmatter ``type`` of child documents (subagent transcripts) that share this
    # source's collection and CLI but are hidden from plain listings.
    subagent_type: str = ""

    @property
    def entrypoint(self) -> str:
        return f"cairn.sources.{self.source.replace('-', '_')}:main"

    @property
    def session_types(self) -> tuple[str, ...]:
        """Every frontmatter ``type`` this source owns: the session, then its children."""
        return tuple(t for t in (self.session_type, self.subagent_type) if t)


SOURCES = (
    Source(
        "claude",
        "claude-code-sessions",
        "claude-session",
        targeted=True,
        on_hook_default=True,
        subagent_type="claude-subagent",
    ),
    Source(
        "codex", "codex-sessions", "codex-session", targeted=True, subagent_type="codex-subagent"
    ),
    Source(
        "antigravity",
        "antigravity-sessions",
        "antigravity-session",
        targeted=True,
        subagent_type="antigravity-subagent",
    ),
    Source("cursor", "cursor-sessions", "cursor-session", "composer_id"),
    Source("granola", "granola-sessions", "granola-meeting", "meeting_id"),
    Source("service-docs", "service-docs", "", windowed=False),
)
BY_NAME = {source.source: source for source in SOURCES}


@dataclass(frozen=True)
class HarnessSpec:
    """One agent CLI that cairn works with. A host runs cairn's skills and hooks, so a
    session of it can call a peer. A peer is run headless by ``cairn invoke``.
    ``adapter`` names the class that knows the CLI (``module:Class``); see
    :func:`cairn.harnesses.get_harness`."""

    name: str
    label: str
    adapter: str
    # Position in the peer listings of cairn invoke (config show, doctor, messages).
    invoke_rank: int
    host: bool = False
    # (recall skill, search skill) as the host writes them. Hosts only.
    skills: tuple[str, str] | None = None
    profiles: bool = False  # takes config-defined invoke profiles
    routines: bool = False  # can run a routine
    budget: bool = False  # reports a cost, so a routine can cap its spend per day
    billing: bool = False  # has a billing route to choose


HARNESSES = (
    HarnessSpec(
        "claude",
        "Claude Code",
        "cairn.harnesses.claude:Claude",
        invoke_rank=2,
        host=True,
        skills=("/cairn:recall", "/cairn:search"),
        profiles=True,
        routines=True,
        budget=True,
    ),
    HarnessSpec(
        "codex",
        "Codex",
        "cairn.harnesses.codex:Codex",
        invoke_rank=1,
        host=True,
        skills=("$recall", "$search"),
        profiles=True,
        routines=True,
    ),
    HarnessSpec(
        "antigravity",
        "Antigravity",
        "cairn.harnesses.antigravity:Antigravity",
        invoke_rank=3,
        billing=True,
    ),
)
HARNESS_BY_NAME = {harness.name: harness for harness in HARNESSES}
HARNESS_NAMES = tuple(HARNESS_BY_NAME)
HOST_NAMES = tuple(harness.name for harness in HARNESSES if harness.host)
SOURCE_COLLECTIONS = {source.source: source.collection for source in SOURCES}
