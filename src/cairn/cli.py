"""Shared argparse CLI - turns a ConversationSource into a full command set.

One canonical vocabulary, applied identically to every source. Shared flags live
in two parent parsers so they are declared once and attached everywhere:

* ``common`` - ``-q/--quiet`` and ``--json`` (every subcommand accepts them).
* ``window`` - ``--since`` / ``--all`` (the time filter for ``export``).

Verbs are stable across sources: ``export``, ``list``, ``context``, ``note``,
``close``, ``log``, ``decide``, ``supersede``, ``forget``, plus any source-specific extras (Claude adds ``sync`` / ``resume``).
The source supplies only its native ``run_export`` driver and, optionally, extra
positionals on ``export`` (via :meth:`ConversationSource.extend_export_parser`).
"""

from __future__ import annotations

import argparse
import contextlib
import json
import sys

from . import export_receipt
from .sources.base import ConversationSource
from .timeutil import parse_since

# Default export window when neither --since nor --all is given: the last 24h.
_DEFAULT_SINCE = "1d"
_SINCE_METAVAR = "today|yesterday|Nd|Nw|YYYY-MM-DD"


class _HelpFormatter(argparse.ArgumentDefaultsHelpFormatter, argparse.RawDescriptionHelpFormatter):
    """Show argument defaults *and* keep multi-line example epilogs verbatim."""


def _common_parent() -> argparse.ArgumentParser:
    """Flags every subcommand shares (attached via ``parents=``)."""
    p = argparse.ArgumentParser(add_help=False)
    p.add_argument(
        "-q", "--quiet", action="store_true", help="suppress human-facing output on stderr"
    )
    p.add_argument("--json", action="store_true", help="emit machine-readable JSON on stdout")
    return p


def _window_parent() -> argparse.ArgumentParser:
    """The ``export`` time filter: ``--since`` xor ``--all`` (mutually exclusive)."""
    p = argparse.ArgumentParser(add_help=False)
    g = p.add_mutually_exclusive_group()
    g.add_argument(
        "--since",
        type=parse_since,
        default=parse_since(_DEFAULT_SINCE),
        metavar=_SINCE_METAVAR,
        help="export items newer than this window",
    )
    g.add_argument("--all", action="store_true", help="export everything, ignoring --since")
    return p


def build_parser(source: ConversationSource, prog: str | None = None) -> argparse.ArgumentParser:
    common = _common_parent()
    window = _window_parent()

    # prog defaults to argparse's: invoked via the dispatcher, sys.argv[0] is already
    # "cairn <source>", so usage/help read naturally without hardcoding a name. A
    # caller that builds the parser outside a run (a test) passes it explicitly.
    parser = argparse.ArgumentParser(
        prog=prog,
        description=f"Export and annotate {source.name} to markdown.",
        formatter_class=_HelpFormatter,
    )
    parser.add_argument("--version", action="version", version=f"%(prog)s {source.version}")

    sub = parser.add_subparsers(dest="command", metavar="COMMAND", required=True)

    # export - shared window flags + the source's native driver
    p_export = sub.add_parser(
        "export",
        parents=[common, window],
        help="render items to markdown",
        formatter_class=_HelpFormatter,
        epilog=(
            "examples:\n"
            "  export                 # last 24h (the default window)\n"
            "  export --since 7d      # today|yesterday|Nd|Nw|YYYY-MM-DD\n"
            "  export --all --quiet   # everything, no per-item output"
        ),
    )
    source.extend_export_parser(p_export)
    p_export.set_defaults(func=source.run_export)

    # list
    p_list = sub.add_parser("list", parents=[common], help="list exported items")
    p_list.add_argument(
        "--all", action="store_true", help="include done/closed items, not just active"
    )
    p_list.set_defaults(func=source.cmd_list)

    # context
    p_ctx = sub.add_parser("context", parents=[common], help="register QMD context descriptions")
    p_ctx.set_defaults(func=source.cmd_context)

    # note / close / log - shared frontmatter mutations
    p_note = sub.add_parser("note", parents=[common], help="add a timestamped note")
    p_note.add_argument("text", nargs="+", help="note text")
    p_note.add_argument("--session-id", help="target item id (defaults to the current one)")
    p_note.set_defaults(func=source.cmd_note)

    p_close = sub.add_parser("close", parents=[common], help="mark an item done")
    p_close.add_argument("text", nargs="*", help="optional closing note")
    p_close.add_argument("--session-id", help="target item id (defaults to the current one)")
    p_close.set_defaults(func=source.cmd_close)

    p_log = sub.add_parser("log", parents=[common], help="annotate with status/tags/rating")
    p_log.add_argument("text", nargs="*", help="optional comment")
    p_log.add_argument("--status", "-s", help="set status (active|done|blocked|handoff)")
    p_log.add_argument("--tags", "-t", help="set tags (comma-separated)")
    p_log.add_argument("--rating", "-r", type=int, metavar="N", help="set rating (1-10)")
    p_log.add_argument("--session-id", help="target item id (defaults to the current one)")
    p_log.set_defaults(func=source.cmd_log)

    # decide / supersede / forget - rows of the ## Decisions table in the document body
    _add_decision_parsers(sub, common, source)

    # source-specific extras (e.g. Claude sync / resume) share the common flags too
    source.add_extra_parsers(sub, common)

    return parser


def _run_export(source: ConversationSource, args: argparse.Namespace) -> int:
    """Run ``export`` / ``sync``: exit 1 on an error finding, one JSON object for ``--json``.

    With ``export --json`` every human line goes to stderr and stdout carries only
    the run's report (documents written, drift findings, the spec target).
    """
    as_json = args.command == "export" and bool(getattr(args, "json", False))
    if as_json:
        args.quiet = True
    with contextlib.redirect_stdout(sys.stderr) if as_json else contextlib.nullcontext():
        result = args.func(args)
    if source.report.errors:
        result = result or 1
    if as_json:
        report = source.report.as_dict(
            source.source_name, result, source.version, source.spec_target
        )
        print(json.dumps(report, indent=2))
    return result


def _add_decision_parsers(sub, common: argparse.ArgumentParser, source: ConversationSource) -> None:
    from .decisions import CONFIDENCES, DEFAULT_CONFIDENCE, KINDS

    p_decide = sub.add_parser(
        "decide", parents=[common], help="add a row to the ## Decisions table"
    )
    p_decide.add_argument("claim", nargs="+", help="the claim (one line, at most 500 characters)")
    p_supersede = sub.add_parser(
        "supersede", parents=[common], help="strike row N of ## Decisions and add its replacement"
    )
    p_supersede.add_argument("number", type=int, metavar="N", help="the row to strike")
    p_supersede.add_argument("claim", nargs="+", help="the replacement claim")
    for parser, kind_help in (
        (p_decide, "kind of claim (default: decision)"),
        (p_supersede, "kind of the new row (default: the kind of row N)"),
    ):
        parser.add_argument("--kind", choices=KINDS, help=kind_help)
        parser.add_argument(
            "--confidence",
            choices=CONFIDENCES,
            default=DEFAULT_CONFIDENCE,
            help=f"confidence (default: {DEFAULT_CONFIDENCE})",
        )
        parser.add_argument(
            "--revisit-by", default="", metavar="YYYY-MM-DD", help="date to review the row"
        )
        parser.add_argument(
            "--source",
            default="",
            metavar="CITE",
            help="frame citations like '[claude:3f2a9c1e f12]' (an id of 8 characters or more), "
            "separated by spaces",
        )
        parser.add_argument(
            "--force",
            action="store_true",
            help="add the claim even if it was withdrawn with forget (recorded as unwithdrawn)",
        )
        parser.add_argument("--session-id", help="target item id (defaults to the current one)")
        parser.set_defaults(func=source.cmd_decide)

    from .withdrawals import REASONS

    p_forget = sub.add_parser(
        "forget",
        parents=[common],
        help="withdraw row N of ## Decisions: strike it and record its fingerprint",
    )
    p_forget.add_argument("number", type=int, metavar="N", help="the row to withdraw")
    p_forget.add_argument(
        "--reason", required=True, choices=REASONS, help="why the claim is withdrawn"
    )
    p_forget.add_argument("--session-id", help="target item id (defaults to the current one)")
    p_forget.set_defaults(func=source.cmd_forget)


def run(source: ConversationSource, argv: list[str] | None = None) -> None:
    """Build the source's parser, dispatch, and exit with the handler's code.

    ``argv`` defaults to ``sys.argv[1:]``; the ``cairn`` dispatcher passes an
    explicit slice so ``cairn <source> <args…>`` routes here cleanly.
    """
    parser = build_parser(source)
    args = parser.parse_args(argv)
    if args.command in ("export", "sync"):
        from .storage import lock_path, locked

        with locked(lock_path(source.output_dir, "operation")):
            try:
                result = _run_export(source, args)
                if args.command == "export" and not getattr(args, "file", None):
                    export_receipt.record(source, args.command, result)  # collection-wide only
            finally:
                # Persist the catalog before the lock is released so the next
                # reader sees this run's write-through entries.
                source.flush_catalog()
        sys.exit(result)
    try:
        result = args.func(args)
    finally:
        source.flush_catalog()
    sys.exit(result)


__all__ = ["build_parser", "run"]
