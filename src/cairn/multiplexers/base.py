"""Where an agent session ran inside a terminal multiplexer, as plain data.

A multiplexer runs each program in a pane, and a session holds the panes of one piece
of work. A :class:`Placement` names the pane an agent ran in and, when the multiplexer
answered, the session that held that pane. It knows nothing about any one multiplexer:
each adapter package under :mod:`cairn.multiplexers` builds it from its own facts.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import asdict, dataclass, field

from ..frontmatter import PLACEMENT_FIELDS


@dataclass(frozen=True)
class Placement:
    """One agent process in one pane.

    ``pane`` and ``session`` are the multiplexer's own ids, written as it prints them.
    ``session_label`` is the name the user gave the session: it can change later and
    two sessions can share it, so it is a snapshot for people, never a key.
    """

    multiplexer: str
    pane: str
    session: str | None = None
    session_label: str | None = None

    def tail_fields(self) -> dict[str, str | None]:
        """The front-matter key of each field (:data:`cairn.frontmatter.PLACEMENT_FIELDS`)."""
        values = (self.multiplexer, self.pane, self.session, self.session_label)
        return dict(zip(PLACEMENT_FIELDS, values, strict=True))

    @classmethod
    def from_front_matter(cls, fm: Mapping[str, object]) -> Placement | None:
        """The placement a document records, or ``None`` when it records no pane."""
        # ``preserved_tail`` writes a key only when it holds text, so a key is text or absent.
        stored = (fm.get(key) for key in PLACEMENT_FIELDS)
        multiplexer, pane, session, label = (
            v if isinstance(v, str) and v else None for v in stored
        )
        if multiplexer is None or pane is None:
            return None
        return cls(multiplexer, pane, session, label)


# The keys that a capture has in a queued request and in the result of the hook.
_REPORT_KEYS = ("placement", "placement_problem", "placement_env")


@dataclass(frozen=True)
class Capture:
    """What a process learned about its own placement.

    ``placement`` is ``None`` outside a multiplexer. ``problem`` says what could not be
    read; a capture can hold both, when the pane is known and its session is not.
    ``environment`` holds the variables of that process with which its multiplexer can
    be asked later, by a process that runs elsewhere.
    """

    placement: Placement | None = None
    problem: str | None = None
    environment: dict[str, str] = field(default_factory=dict)

    def report(self) -> dict[str, object]:
        """The JSON keys of this capture; empty outside a multiplexer."""
        found: dict[str, object] = {}
        if self.placement is not None:
            found["placement"] = asdict(self.placement)
        if self.problem is not None:
            found["placement_problem"] = self.problem
        if self.environment:
            found["placement_env"] = dict(self.environment)
        return found

    def write_into(self, request: dict) -> None:
        """Make ``request`` hold this capture: its keys replace those of an older capture,
        so a problem that is solved does not stay in the request."""
        for key in _REPORT_KEYS:
            request.pop(key, None)
        request.update(self.report())

    @classmethod
    def from_report(cls, report: Mapping[str, object]) -> Capture:
        """The capture that :meth:`report` wrote into ``report`` (other keys are ignored)."""
        placement = report.get("placement")
        problem = report.get("placement_problem")
        if placement is not None and not isinstance(placement, dict):
            raise TypeError("placement must be an object")
        if problem is not None and not isinstance(problem, str):
            raise TypeError("placement_problem must be a string")
        environment = report.get("placement_env", {})
        if not isinstance(environment, dict) or not all(
            isinstance(name, str) and isinstance(value, str) for name, value in environment.items()
        ):
            raise TypeError("placement_env must map names to strings")
        return cls(
            Placement(**placement) if placement is not None else None, problem, dict(environment)
        )
