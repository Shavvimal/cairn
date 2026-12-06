"""Subagent families: where a child's document goes and what its parent says about it.

Shared by the sources whose sessions spawn children that are exported into the parent's
folder (Codex and Antigravity). A source plans every target path before it writes, so
the parent's ``## Subagents`` index links where each child really lands. Claude Code
writes a different index and keeps its own code (:mod:`cairn.sources.claude`).
"""

from __future__ import annotations

import hashlib
import os
from collections.abc import Mapping
from pathlib import Path
from typing import TYPE_CHECKING, Any

from ..frontmatter import FrontmatterParseError, read_frontmatter_head
from ..paths import session_dir_of, subagent_path
from ..schema import SubagentRef

if TYPE_CHECKING:
    from .base import ConversationSource


def collision_path(planned: Path, session_id: str) -> Path:
    """``planned`` with a suffix derived from ``session_id``: the path a session takes
    when another session already holds ``planned``."""
    digest = hashlib.sha256(session_id.encode()).hexdigest()[:16]
    return planned.with_stem(planned.stem + "-" + digest)


def depth(session_id: str, sessions: Mapping[str, Mapping[str, Any]]) -> int:
    """Ancestors of ``session_id`` present in this run (cycle-safe)."""
    seen = {session_id}
    count = 0
    parent = sessions[session_id].get("parent_session_id")
    while parent and parent in sessions and parent not in seen:
        seen.add(parent)
        count += 1
        parent = sessions[parent].get("parent_session_id")
    return count


def safe_target(
    source: ConversationSource, session_id: str, planned: Path, claimed: dict[Path, str]
) -> Path:
    """``planned``, or its collision-suffixed form when another session already holds
    it on disk or earlier in this run (as :meth:`ConversationSource.export_one` decides),
    so the parent index links where the child is really written."""
    holder = claimed.get(planned)
    if holder is None and planned.exists():
        try:
            holder = read_frontmatter_head(planned).get(source.id_field)
        except FrontmatterParseError:
            holder = session_id  # export_one refuses it and records the finding
    if holder is not None and holder != session_id:
        planned = collision_path(planned, session_id)
    return planned


def plan_targets(
    source: ConversationSource, sessions: Mapping[str, Mapping[str, Any]], order: list[str]
) -> dict[str, Path]:
    """Document path per session: an existing record's path, else the child folder of
    the parent's (planned or existing) document, else the canonical path. New paths get
    the collision suffix :meth:`ConversationSource.export_one` would give them.
    ``order`` lists parents before children."""
    targets: dict[str, Path] = {}
    claimed: dict[Path, str] = {}
    for sid in order:
        data = sessions[sid]
        record = source.find_record(sid)
        if record is not None:
            targets[sid] = record.path
            claimed[record.path] = sid
            continue
        parent = data.get("parent_session_id")
        parent_doc = targets.get(parent) if parent else None
        if parent and parent_doc is None:
            parent_record = source.find_record(parent)
            parent_doc = parent_record.path if parent_record else None
        if parent_doc is not None:
            planned = subagent_path(session_dir_of(parent_doc), source.short_id(sid))
        else:
            planned = source.output_path(
                sid, data["date"], data.get("project"), data.get("repo_subdir")
            )
        targets[sid] = safe_target(source, sid, planned, claimed)
        claimed[targets[sid]] = sid
    return targets


def subagent_ref(
    child_id: str,
    child: Mapping[str, Any],
    child_doc: Path,
    parent_doc: Path,
    *,
    agent_type: str | None,
) -> SubagentRef:
    """One row of a parent's index: the child's id, title, state and relative link."""
    rel = Path(os.path.relpath(child_doc, parent_doc.parent)).as_posix()
    return {
        "agent_id": child_id,
        "title": child.get("title") or "Untitled Session",
        "agent_type": agent_type,
        "finished": bool(child.get("finished")),
        "path": rel,
    }


def parent_revision(file_rev: str, refs: list[SubagentRef]) -> str:
    """The parent's revision folds in the index it renders (link paths included), so a
    new, retitled, finished or relocated child re-renders an unchanged parent."""
    rows = sorted(
        (
            ref["agent_id"],
            ref.get("title"),
            ref.get("agent_type"),
            ref.get("finished"),
            ref.get("path"),
        )
        for ref in refs
    )
    return hashlib.sha256(f"{file_rev}|{rows!r}".encode()).hexdigest()


def subagent_index(refs: list[SubagentRef]) -> list[str]:
    """``## Subagents`` lines for a parent document (empty without children)."""
    if not refs:
        return []
    lines = ["## Subagents", ""]
    for ref in refs:
        title = ref.get("title", "").replace("[", "\\[").replace("]", "\\]")
        rel = ref.get("path", "")
        link = rel if rel.startswith("../") else f"./{rel}"
        parts = [f"`{ref['agent_id']}`"]
        if ref.get("agent_type"):
            parts.append(str(ref["agent_type"]))
        parts.append("finished" if ref.get("finished") else "running")
        lines.append(f"- [{title}]({link}) - {', '.join(parts)}")
    lines.append("")
    return lines
