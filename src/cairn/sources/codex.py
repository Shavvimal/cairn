#!/usr/bin/env python3
"""Export Codex CLI sessions to markdown.

Thin adapter over :mod:`cairn`. Codex-specific parts only: discovery +
parse of ``~/.codex/sessions/**/rollout-*.jsonl`` (including the resume/fork
fragment de-duplication) and the Codex frontmatter layout.

Usage:
    codex-sessions export (--today | --all | --since DATE)
    codex-sessions list [--all] [--json]
    codex-sessions note/close/log ...   (shared)
    codex-sessions context
"""

import argparse
import json
import sys
import time
from pathlib import Path
from typing import Any, cast

from .. import cli
from ..config import get_config
from ..frontmatter import (
    head_close,
    head_open,
    resolve_title,
    scalar_line,
    title_line,
)
from ..jsonl import JsonlStats, iter_jsonl
from ..projects import project_from_folder_path, repo_label
from ..schema import SessionData
from ..store import file_revision, is_current
from ..timeutil import today_str
from .base import ConversationSource
from .codex_lineage import Lineage, rollout_id, rollout_lineage, spawn_fields
from .codex_replay import LIVE_CHILD_WINDOW_S, REPLAY_HEURISTIC_VERSION, ReplayCut
from .family import depth, parent_revision, plan_targets, subagent_index, subagent_ref
from .guards import DRIFT_KINDS, ERROR, INFO, Finding
from .spec_targets import SPEC_TARGETS

COLLECTION = "codex-sessions"
_config = get_config()
OUTPUT_DIR = _config.output_dir(COLLECTION)
SESSIONS_DIR = _config.collection(COLLECTION).require_store()


# =============================================================================
# Rollout parsing
# =============================================================================


def _content_text(content) -> str:
    """Join text from a list of content items (output_text / input_text)."""
    if not isinstance(content, list):
        return ""
    parts = []
    for item in content:
        if isinstance(item, dict) and item.get("type") in ("output_text", "input_text"):
            text = item.get("text", "")
            if text:
                parts.append(text)
    return "\n".join(parts).strip()


def _reasoning_summary(summary) -> str:
    """Pull cleartext text out of a reasoning ``summary`` list, if any."""
    if isinstance(summary, str):
        return summary
    if not isinstance(summary, list):
        return ""
    parts = []
    for item in summary:
        if isinstance(item, dict):
            text = item.get("text")
            if isinstance(text, str):
                parts.append(text)
        elif isinstance(item, str):
            parts.append(item)
    return "\n".join(parts)


def _tool_output_text(output: object, items_as_text: bool) -> str:
    """Normalise a tool result: ``{"output": ...}``, ``input_text`` lists, or JSON.

    ``items_as_text`` joins a list of text items (``custom_tool_call_output``); a
    ``function_call_output`` list keeps its JSON rendering.
    """
    if isinstance(output, dict):
        output = output.get("output", "")
    if items_as_text and isinstance(output, list):
        text = _content_text(output)
        if text or not output:
            return text
    if isinstance(output, str):
        return output
    try:
        return json.dumps(output)
    except (TypeError, ValueError):
        return str(output)


def _append_tool_call(
    messages: list[dict],
    pending: dict[str, int],
    call_id: object,
    name: str,
    arguments: object,
    timestamp: str | None,
) -> None:
    """One assistant turn carrying a tool call; its result arrives later by ``call_id``."""
    tool_call = {"name": name, "arguments": arguments, "status": None, "result": None}
    messages.append(
        {"role": "assistant", "timestamp": timestamp, "text": "", "tool_calls": [tool_call]}
    )
    if isinstance(call_id, str) and call_id:
        pending[call_id] = len(messages) - 1


def _resolve_tool_output(
    messages: list[dict],
    pending: dict[str, int],
    call_id: object,
    output: str,
    timestamp: str | None,
) -> None:
    """Attach a result to its call, or keep it as a standalone tool turn."""
    idx = pending.pop(call_id, None) if isinstance(call_id, str) and call_id else None
    if idx is not None:
        messages[idx]["tool_calls"][0]["result"] = output
        return
    messages.append(
        {
            "role": "tool",
            "timestamp": timestamp,
            "text": "",
            "tool_calls": [{"name": "tool", "arguments": None, "status": None, "result": output}],
        }
    )


def _agent_message_text(payload: dict) -> str:
    """``from <author> to <recipient>`` plus the plaintext header; the body is encrypted."""
    content = payload.get("content")
    items = content if isinstance(content, list) else []
    header = _content_text(items)
    encrypted = any(
        isinstance(item, dict)
        and (item.get("type") == "encrypted_content" or item.get("encrypted_content"))
        for item in items
    )
    author = payload.get("author") or "unknown"
    recipient = payload.get("recipient") or "unknown"
    body = "\n".join(part for part in (header, "[encrypted]" if encrypted else "") if part)
    return f"from {author} to {recipient}" + (f"\n\n{body}" if body else "")


def _sandbox_label(policy: object) -> str | None:
    if isinstance(policy, dict):
        policy = policy.get("type")
    return policy if isinstance(policy, str) and policy else None


def _subagent_title(data: dict) -> str | None:
    """``<agent_type> <agent_nickname>: <agent_path>`` from the parts that exist."""
    who = " ".join(part for part in (data.get("agent_type"), data.get("agent_nickname")) if part)
    where = data.get("agent_path")
    if who and where:
        return f"{who}: {where}"
    return who or where or None


def _scan_rollout(
    file_path: Path, honour_replay: bool, stats: JsonlStats | None = None
) -> tuple[dict | None, bool]:
    """One pass over a rollout. Returns ``(data, still_replaying_at_eof)``.

    The first ``session_meta`` names the thread. A second one (a forked child) starts
    the replayed parent history, which :class:`ReplayCut` skips when ``honour_replay``;
    otherwise later metas are ignored and every record counts.
    """
    data: dict[str, Any] = {
        "session_id": None,
        "cwd": None,
        "date": None,
        "model": None,
        "cli_version": None,
        "branch": None,
        "commit": None,
        "originator": None,
        "thread_source": None,
        "forked_from_id": None,
        "parent_session_id": None,
        "spawn_depth": None,
        "agent_type": None,
        "agent_nickname": None,
        "agent_path": None,
        "effort": None,
        "sandbox": None,
        "approval_policy": None,
        "finished": False,
        "first_timestamp": None,
        "last_timestamp": None,
        "user_messages": [],
        "messages": [],
    }

    pending_calls: dict[str, int] = {}  # call_id -> index of the assistant message carrying it
    turn_id = ""
    user_occurrences: dict[tuple[str, str], dict[str, int]] = {}
    cut: ReplayCut | None = None

    def user_message(text: str, timestamp: str | None, origin: str) -> None:
        # Older clients mirror a prompt in event_msg and response_item. Keep the
        # larger occurrence count, not both copies; repeated prompts still count.
        counts = user_occurrences.setdefault((turn_id, text), {"event": 0, "response": 0})
        counts[origin] += 1
        other = "response" if origin == "event" else "event"
        if counts[origin] <= counts[other]:
            return
        data["user_messages"].append(text)
        data["messages"].append(
            {"role": "user", "timestamp": timestamp, "text": text, "tool_calls": []}
        )

    for _, record in iter_jsonl(file_path, stats=stats):
        rtype = record.get("type")
        payload = record.get("payload")
        if not isinstance(payload, dict):
            continue

        ts = record.get("timestamp") or payload.get("timestamp")

        if rtype == "session_meta" and data["session_id"]:
            # A later meta is replayed history (or a duplicate); the first meta won.
            if honour_replay and payload.get("id") != data["session_id"]:
                cut = cut.with_meta() if cut else ReplayCut.start(data["session_id"])
            continue
        if cut is not None and not cut.ended:
            cut = cut.observe(rtype, payload)
            if not cut.ended:
                continue

        if ts:
            if not data["first_timestamp"]:
                data["first_timestamp"] = ts
            data["last_timestamp"] = ts

        if rtype == "session_meta":
            data["session_id"] = payload.get("id")
            data["cwd"] = payload.get("cwd")
            data["cli_version"] = payload.get("cli_version")
            for key in ("originator", "thread_source", "forked_from_id"):
                value = payload.get(key)
                data[key] = value if isinstance(value, str) and value else None
            data.update(spawn_fields(payload))
            meta_ts = payload.get("timestamp") or ts
            if meta_ts:
                data["date"] = meta_ts.split("T")[0]
            git = payload.get("git")
            if isinstance(git, dict):
                data["branch"] = git.get("branch") or data["branch"]
                data["commit"] = git.get("commit_hash") or data["commit"]
            if payload.get("model"):
                data["model"] = payload["model"]
            continue

        if rtype == "turn_context":
            turn_id = payload.get("turn_id") or turn_id
            if payload.get("model"):
                data["model"] = payload["model"]
            effort = payload.get("effort")
            if isinstance(effort, str) and effort:
                data["effort"] = effort
            sandbox = _sandbox_label(payload.get("sandbox_policy"))
            if sandbox:
                data["sandbox"] = sandbox
            approval = payload.get("approval_policy")
            if isinstance(approval, str) and approval:
                data["approval_policy"] = approval
            continue

        if rtype == "event_msg":
            ptype = payload.get("type")
            if ptype == "task_started":
                turn_id = payload.get("turn_id") or turn_id
                data["finished"] = False
            if ptype in ("token_count", "rate_limits", "task_started", "task_complete"):
                continue
            if ptype == "user_message":
                message = payload.get("message", "")
                if isinstance(message, str) and message.strip():
                    user_message(message.strip(), ts, "event")
            continue

        if rtype == "response_item":
            ptype = payload.get("type")
            if ptype == "message":
                if payload.get("role") == "user":
                    metadata = payload.get("internal_chat_message_metadata_passthrough") or {}
                    kinds = metadata.get("content_item_kinds")
                    content = payload.get("content")
                    if kinds is not None:
                        # New clients serialize harness context as user messages
                        # too, but label actual user input explicitly.
                        if not isinstance(content, list) or len(content) != len(kinds):
                            continue
                        content = [
                            c for c, k in zip(content, kinds, strict=True) if k == "user.text"
                        ]
                    text = _content_text(content)
                    if text and not text.startswith(
                        ("<environment_context>", "# AGENTS.md instructions for ", "<skill>")
                    ):
                        turn_id = metadata.get("turn_id") or turn_id
                        user_message(text, ts, "response")
                if payload.get("role") == "assistant":
                    if payload.get("phase") == "final_answer":
                        data["finished"] = True
                    text = _content_text(payload.get("content"))
                    if text:
                        data["messages"].append(
                            {
                                "role": "assistant",
                                "timestamp": ts,
                                "text": text,
                                "tool_calls": [],
                            }
                        )
                continue
            if ptype in ("function_call", "custom_tool_call"):
                if ptype == "custom_tool_call":
                    arguments = payload.get("input")
                else:
                    arguments = payload.get("arguments")
                    if arguments is None:
                        arguments = payload.get("rawArgs")
                _append_tool_call(
                    data["messages"],
                    pending_calls,
                    payload.get("call_id"),
                    payload.get("name", "tool"),
                    arguments,
                    ts,
                )
                continue
            if ptype in ("function_call_output", "custom_tool_call_output"):
                text_output = _tool_output_text(
                    payload.get("output", ""), items_as_text=ptype == "custom_tool_call_output"
                )
                _resolve_tool_output(
                    data["messages"], pending_calls, payload.get("call_id"), text_output, ts
                )
                continue
            if ptype == "agent_message":
                data["messages"].append(
                    {
                        "role": "agent",
                        "timestamp": ts,
                        "text": _agent_message_text(payload),
                        "tool_calls": [],
                    }
                )
                continue
            if ptype == "reasoning":
                summary = payload.get("summary")
                thinking = _reasoning_summary(summary)
                if thinking:
                    data["messages"].append(
                        {
                            "role": "assistant",
                            "timestamp": ts,
                            "text": "",
                            "thinking": thinking,
                            "tool_calls": [],
                        }
                    )
                elif payload.get("encrypted_content"):
                    data["messages"].append(
                        {
                            "role": "assistant",
                            "timestamp": ts,
                            "text": "",
                            "reasoning_recoverable": False,
                            "tool_calls": [],
                        }
                    )
                continue
            continue

    if not data["session_id"]:
        return None, False
    return data, cut is not None and not cut.ended


def _finish_rollout(data: dict) -> dict:
    """Derived fields shared by every parse outcome: date, project, counts, title."""
    if not data["date"]:
        if data["first_timestamp"]:
            data["date"] = data["first_timestamp"].split("T")[0]
        else:
            data["date"] = today_str()

    project, repo_subdir = (None, None)
    if data["cwd"]:
        project, repo_subdir = project_from_folder_path(data["cwd"])

    data["project"] = project
    data["repo_subdir"] = repo_subdir
    data["repo"] = repo_label(project, repo_subdir)
    data["message_count"] = len(data["user_messages"])

    title = None
    if data["user_messages"]:
        title = data["user_messages"][0].replace("\n", " ").strip()[:80]
    elif data.get("parent_session_id"):
        title = _subagent_title(data)
    data["title"] = title or "Untitled Session"
    return data


def parse_rollout(file_path: Path, stats: JsonlStats | None = None) -> dict | None:
    """Parse a Codex rollout JSONL into structured session data (None if unusable).

    A forked child whose replayed parent history has no recognisable end is a live
    child when the file changed within :data:`LIVE_CHILD_WINDOW_S` (``None``: skipped
    this run, no error). An older one exports the whole file with
    ``replay_unresolved: True`` and a warning. Replay problems never raise.
    ``stats`` (optional) receives the line counts of the first pass.
    """
    data, replaying = _scan_rollout(file_path, honour_replay=True, stats=stats)
    if data is None:
        return None
    if replaying:
        try:
            age = time.time() - file_path.stat().st_mtime
        except OSError:
            return None
        if age < LIVE_CHILD_WINDOW_S:
            return None
        print(
            f"Warning: {file_path}: replayed parent history has no recognisable end "
            f"({REPLAY_HEURISTIC_VERSION} rules); exporting it whole with replay_unresolved",
            file=sys.stderr,
        )
        data, _ = _scan_rollout(file_path, honour_replay=False)
        if data is None:
            return None
        data["replay_unresolved"] = True
    return _finish_rollout(data)


def record_kind(record: dict) -> str | None:
    """``type/payload.type`` (plus ``/role`` for a message), for the drift guard."""
    payload = record.get("payload")
    if not isinstance(payload, dict) or not payload.get("type"):
        return None
    kind = f"{record.get('type')}/{payload.get('type')}"
    return f"{kind}/{payload.get('role')}" if payload.get("type") == "message" else kind


def _get_all_rollout_files() -> list[Path]:
    """All non-empty rollout JSONL files under ~/.codex/sessions/."""
    if not SESSIONS_DIR.is_dir():
        return []
    return [f for f in SESSIONS_DIR.rglob("rollout-*.jsonl") if f.stat().st_size > 0]


# Head keys from session_meta / turn_context, then the lineage keys of a child.
_CONTEXT_KEYS = (
    "originator",
    "thread_source",
    "effort",
    "sandbox",
    "approval_policy",
    "forked_from_id",
)
_CHILD_KEYS = ("parent_session_id", "spawn_depth", "agent_type", "agent_nickname", "agent_path")
# Free text from the spawn call: always quoted, also when it looks like a plain token.
_QUOTED_KEYS = ("agent_nickname", "agent_path")


def _family(lineage: Lineage, session_id: str) -> list[str]:
    """Thread ids of ``session_id``'s whole family: its root ancestor and every
    transitive descendant of that root (cycle-safe)."""
    root = session_id
    seen = {root}
    while (parent := lineage.parent_of(root)) and parent not in seen:
        seen.add(parent)
        root = parent
    family = [root]
    queue = [root]
    visited = {root}
    while queue:
        for child in lineage.children_of(queue.pop()):
            meta = lineage.meta_of(child)
            if meta is not None and meta.id not in visited:
                visited.add(meta.id)
                family.append(meta.id)
                queue.append(meta.id)
    return family


# =============================================================================
# Source adapter
# =============================================================================


class CodexSource(ConversationSource):
    name = "codex-sessions"
    version = "2.0.0"
    spec_target = SPEC_TARGETS["codex"]
    output_dir = OUTPUT_DIR
    session_type = "codex-session"
    subagent_type = "codex-subagent"
    collection = "codex-sessions"
    list_default = "not-done"
    id_field = "session_id"
    session_env_var = "CODEX_THREAD_ID"
    preserved_note = "exports"

    def short_id(self, session_id: str) -> str:
        """Collision-resistant short id: 8 readable (time-ordered) hex + 4 random
        hex from the UUIDv7 tail, so sessions started seconds apart don't collide."""
        head = session_id.replace("-", "")[:8]
        tail = session_id.split("-")[-1][:4]
        return f"{head}{tail}"

    def list_mid_col(self, fm: dict) -> str:
        model = fm.get("model", "")
        return f"{(f' [{model}]' if model else ''):>12}"

    def render_document(
        self, data: SessionData, existing_fm: dict | None, my_notes: str | None
    ) -> str:
        child = bool(data.get("parent_session_id"))
        head = head_open(
            self.subagent_type if child else self.session_type,
            data["date"],
            self.id_field,
            data["session_id"],
        )
        if data.get("repo"):
            head.append(f"repo: {data['repo']}")
        if data.get("branch"):
            head.append(f"branch: {data['branch']}")
        if data.get("commit"):
            head.append(f"commit: {data['commit']}")
        if data.get("model"):
            head.append(f"model: {data['model']}")
        keys = _CONTEXT_KEYS + (_CHILD_KEYS if child else ())
        head.extend(
            scalar_line(key, data.get(key), always_quote=key in _QUOTED_KEYS)
            for key in keys
            if data.get(key)
        )
        if data.get("replay_unresolved"):
            head.append("replay_unresolved: true")

        title = resolve_title(data, existing_fm)
        head.append(title_line(title))
        head.extend(head_close(data.get("last_timestamp"), data["message_count"]))

        body_extra = subagent_index(data.get("subagents") or [])
        default_status = "done" if child and data.get("finished") else None
        return self.assemble(
            head, body_extra, title, existing_fm, my_notes, data["messages"], default_status
        )

    # ---- export driver ----
    def _parse_rollouts(
        self, rollouts: list[Path], since: float | None = None
    ) -> tuple[list[tuple[Path, dict]], list[Path]]:
        """Parse each rollout exactly once, stamping its native revision.

        Returns ``(parsed, failed)``: a file that cannot be decoded, or that the
        parser-drift guard refuses, is reported on stderr and listed in ``failed``
        so the others still export. A rollout without a ``session_meta`` id that is
        older than :data:`LIVE_CHILD_WINDOW_S` is checked under its filename id.

        The guard verdict is per logical session, not per file: when any fragment of
        a session is refused, its healthy fragments are held too (listed in
        ``failed``), so an older fragment never replaces the document a newer one
        wrote, and a session's finding clears only when no fragment raised one. An
        info finding is stored only for a session with no clean fragment, so a
        control-only resume beside a real fragment costs no write per run.

        ``since`` (the export's ``--since`` cutoff) makes the guard quiet for a file
        last changed before it: its finding is stored but not printed and does not
        fail the run, and a refused session is held without counting as failed.
        """
        parsed = []
        failed = []
        refused: dict[str, bool] = {}  # session -> refused by a file inside the window
        flagged: set[str] = set()  # sessions with an error or warn finding
        clean: set[str] = set()
        infos: dict[str, Finding] = {}
        for rollout in rollouts:
            stats = JsonlStats(kind_of=record_kind)
            try:
                revision = file_revision(rollout)
                data = parse_rollout(rollout, stats)
                mtime = rollout.stat().st_mtime
            except (OSError, ValueError) as exc:
                print(f"Error parsing {rollout}: {exc}", file=sys.stderr)
                failed.append(rollout)
                continue
            loud = since is None or mtime >= since
            if data:
                sid = data["session_id"]
                top_level = not data.get("parent_session_id")
                finding = self.classify_parse(
                    sid, rollout, stats, data, top_level=top_level, loud=loud, record_info=False
                )
            elif time.time() - mtime >= LIVE_CHILD_WINDOW_S:
                sid = rollout_id(rollout)
                finding = self.classify_parse(sid, rollout, stats, None, loud=loud)
            else:
                continue
            if finding is None:
                clean.add(sid)
            elif finding.severity == INFO:
                infos.setdefault(sid, finding)
            else:
                flagged.add(sid)
            if finding is not None and finding.severity == ERROR:
                refused[sid] = refused.get(sid, False) or loud
                if loud:
                    failed.append(rollout)
                continue
            if data:
                data["source_revision"] = revision
                parsed.append((rollout, data))
        failed += [rollout for rollout, data in parsed if refused.get(data["session_id"])]
        parsed = [(rollout, data) for rollout, data in parsed if data["session_id"] not in refused]
        for sid in sorted(clean - flagged):
            self.findings.clear(f"{self.source_name}:{sid}", DRIFT_KINDS)
        for sid, finding in sorted(infos.items()):
            if sid not in clean and sid not in flagged:
                self.findings.record(finding)
        return parsed, failed

    @staticmethod
    def _best_fragments(parsed: list[tuple[Path, dict]]) -> dict[str, tuple[float, dict]]:
        """Pick the most complete fragment per logical session.

        Codex resume/fork writes a *new* rollout per resume but keeps the same
        session_meta.id, so several files map to one logical session. Keep the
        most complete fragment (most user messages, then latest activity / mtime).
        A forked subagent keys on its own id (the first meta), so it never merges
        with its parent.
        """
        best: dict[str, tuple] = {}  # session_id -> (score, source_mtime, data)
        for rollout, data in parsed:
            source_mtime = rollout.stat().st_mtime
            score = (
                len(data["user_messages"]),
                len(data.get("messages", [])),
                data.get("last_timestamp") or "",
                source_mtime,
            )
            prev = best.get(data["session_id"])
            if prev is None or score > prev[0]:
                best[data["session_id"]] = (score, source_mtime, data)
        return {sid: (mtime, data) for sid, (_score, mtime, data) in best.items()}

    def export_rollouts(
        self,
        date_filter: float | None = None,
        quiet: bool = False,
        parsed: list[tuple[Path, dict]] | None = None,
    ) -> int:
        if parsed is None:
            parsed, _failed = self._parse_rollouts(_get_all_rollout_files())
        best = self._best_fragments(parsed)
        children: dict[str, list[str]] = {}
        for sid, (_mtime, data) in best.items():
            parent = data.get("parent_session_id")
            if parent and parent != sid:
                children.setdefault(parent, []).append(sid)
        # Parents before children, so a child lands in its parent's folder.
        sessions = {sid: data for sid, (_mtime, data) in best.items()}
        order = sorted(best, key=lambda sid: (depth(sid, sessions), sid))
        targets = plan_targets(self, sessions, order)

        exported = 0
        for session_id in order:
            source_mtime, data = best[session_id]
            kids = sorted(children.get(session_id, []))
            newest = max([source_mtime] + [best[kid][0] for kid in kids])
            if date_filter and newest < date_filter:
                continue
            if kids:
                data = dict(data)
                refs = [
                    subagent_ref(
                        kid,
                        sessions[kid],
                        targets[kid],
                        targets[session_id],
                        agent_type=sessions[kid].get("agent_type"),
                    )
                    for kid in kids
                ]
                data["subagents"] = refs
                data["source_revision"] = parent_revision(data["source_revision"], refs)

            record = self.find_record(session_id)
            if is_current(record, data["source_revision"]):
                continue

            output_file = self.export_one(session_id, cast(SessionData, data), targets[session_id])
            if output_file is None:
                continue

            exported += 1
            if not quiet:
                print(f"  Exported: {output_file}")

        if exported == 0 and not quiet:
            print("  All sessions up to date, nothing to export")

        return exported

    def export_target(self, session_id: str, transcript_path: str | None) -> Path:
        path = Path(transcript_path) if transcript_path else None
        candidates = [p for p in SESSIONS_DIR.rglob("*.jsonl") if session_id in p.name]
        if path:
            if not path.is_file():
                raise ValueError(f"Codex transcript unavailable: {path}")
            if path not in candidates:
                candidates.append(path)
        if not candidates:
            raise ValueError(f"Codex transcript unavailable for {session_id}")
        # Every document this call rewrites renders an index, so load the whole family:
        # the root above the target (each ancestor's index is refreshed) and every
        # transitive descendant of that root (no index renders from a partial set).
        lineage = rollout_lineage(SESSIONS_DIR)
        for thread_id in _family(lineage, session_id):
            candidates += [p for p in lineage.paths_of(thread_id) if p not in candidates]
        # One parse per candidate; the event's own transcript must carry the event's id.
        parsed, failed = self._parse_rollouts(candidates)
        own = [(p, d) for p, d in parsed if d["session_id"] == session_id]
        if path and path not in failed and not any(p == path for p, _ in own):
            raise ValueError("transcript session ID does not match requested session")
        if not own and not failed:
            raise ValueError(f"No readable Codex transcript for {session_id}")
        self.export_rollouts(quiet=True, parsed=parsed)
        drift = self.drift_error()
        if drift is not None:
            raise drift
        if failed:
            # Readable documents are written; fail so the durable hook job retries.
            names = ", ".join(str(p) for p in failed)
            raise ValueError(f"Codex export for {session_id} incomplete; unreadable: {names}")
        result = self.find_file(session_id)
        if result is None:
            raise ValueError(f"Codex export failed for {session_id}")
        return result

    def add_extra_parsers(
        self, subparsers: argparse._SubParsersAction, common: argparse.ArgumentParser
    ) -> None:
        from ..resume import add_source_parser

        add_source_parser(subparsers, common, "codex")

    def run_export(self, args: argparse.Namespace) -> int:
        if not SESSIONS_DIR.is_dir():
            print(f"Error: Sessions dir not found: {SESSIONS_DIR}", file=sys.stderr)
            return 1

        date_filter = None if args.all else args.since
        print(
            "Exporting all sessions..."
            if args.all
            else "Exporting sessions in the selected window..."
        )

        parsed, failed = self._parse_rollouts(_get_all_rollout_files(), date_filter)
        exported = self.export_rollouts(date_filter, quiet=args.quiet, parsed=parsed)
        print(f"\nExported {exported} sessions to {OUTPUT_DIR}")
        if failed:
            print(f"Error: {len(failed)} rollout(s) failed to parse", file=sys.stderr)
            return 1
        return 0


def build_parser() -> argparse.ArgumentParser:
    """The ``cairn codex`` parser, built without running a command."""
    return cli.build_parser(CodexSource(), prog="cairn codex")


def main() -> None:
    """Console entry point - drive the Codex source through the shared CLI."""
    cli.run(CodexSource())


if __name__ == "__main__":
    main()
