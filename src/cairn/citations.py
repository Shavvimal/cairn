"""The frame citation, ``[<source>:<id> f<N>]``: a pointer to frame ``N`` of one session.

This module is the one definition of the format. Three readers use it, and each has
its own pattern, because each has its own job:

============  =================  ================  ===============
reader        source             id                frame
============  =================  ================  ===============
``JOURNAL``   any source name    ``MIN_ID`` or more  any digits
``is_input``  a session source   ``MIN_ID`` or more  no leading zero
``STORED``    a session source   1 or more         no leading zero
============  =================  ================  ===============

- ``JOURNAL`` reads prose that a person or a model wrote (``cairn recall verify``). It
  takes any source name, so that the verifier can name the session it did not find,
  and it refuses Markdown link text (``[...](...)``).
- ``is_input`` is what ``decide --source`` accepts. It is the strict one: a row must not
  store a citation that the verifier calls malformed.
- ``STORED`` reads the source cell of a ``## Decisions`` row that is already on disk. It
  takes a shorter id, because rows written before ``MIN_ID`` applied to the input must
  still read. ``cairn recall upgrade-citations`` rewrites those to the full id.

The session sources come from the registry, so a new source is cited without an edit
here. An id is a full session id or the start of one. Whether it names exactly one
session is a question for the store, not for the format.
"""

from __future__ import annotations

import re
from typing import Final, NamedTuple

from .registry import SOURCES

# The shortest id a new citation can hold. A shorter start of an id matches too many
# sessions to be a stable pointer.
MIN_ID: Final = 8

_ANY_SOURCE: Final = r"[a-z][a-z0-9-]*"
_SESSION_SOURCES: Final = "|".join(re.escape(s.source) for s in SOURCES if s.session_type)
_ANY_FRAME: Final = r"[0-9]+"
_CANONICAL_FRAME: Final = r"0|[1-9][0-9]*"


class Citation(NamedTuple):
    """The three parts of one citation. ``str()`` gives the canonical text."""

    source: str
    id: str
    ordinal: int

    @classmethod
    def of(cls, match: re.Match[str]) -> Citation:
        """The citation that a match of ``JOURNAL`` or ``STORED`` found."""
        return cls(match["source"], match["id"], int(match["ordinal"]))

    def __str__(self) -> str:
        return f"[{self.source}:{self.id} f{self.ordinal}]"


def _pattern(sources: str, min_id: int, frame: str, *, groups: bool = True) -> str:
    """The regular expression text of one citation. ``groups`` names the three parts; a
    pattern that holds the citation twice cannot name them, so it passes ``False``."""
    ident = rf"[A-Za-z0-9][A-Za-z0-9._-]{{{min_id - 1},}}"
    if groups:
        return rf"\[(?P<source>{sources}):(?P<id>{ident}) f(?P<ordinal>{frame})\]"
    return rf"\[(?:{sources}):{ident} f(?:{frame})\]"


JOURNAL: Final = re.compile(_pattern(_ANY_SOURCE, MIN_ID, _ANY_FRAME) + r"(?!\()")
STORED: Final = re.compile(_pattern(_SESSION_SOURCES, 1, _CANONICAL_FRAME))
# Anything shaped like an attempt at a citation in prose. Where ``JOURNAL`` does not
# match at the same position, the verifier reports a ``malformed-citation``.
ATTEMPT: Final = re.compile(r"\[(?:[a-z][a-z0-9-]*:[^\][\s]*[ \t]+)?f[0-9]+[^\][\r\n]*\](?!\()")

_ONE_INPUT: Final = _pattern(_SESSION_SOURCES, MIN_ID, _CANONICAL_FRAME, groups=False)
_INPUT_LIST: Final = re.compile(rf"{_ONE_INPUT}(?: {_ONE_INPUT})*")


def is_input(value: str) -> bool:
    """True when ``value`` is one citation or several, each of a session source, with an
    id of ``MIN_ID`` characters or more and a frame without a leading zero, with one space
    between two of them, and nothing else."""
    return _INPUT_LIST.fullmatch(value) is not None


__all__ = ["ATTEMPT", "JOURNAL", "MIN_ID", "STORED", "Citation", "is_input"]
