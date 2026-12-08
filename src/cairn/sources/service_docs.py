#!/usr/bin/env python3
"""Sync service documentation from repo docs/ folders into a single collection.

Copies markdown files from configured source directories into service-docs/,
organized by service name with preserved directory structure. Designed for
QMD indexing so all service documentation is searchable from one place.

Usage:
    service-docs export [--clean]
    service-docs list
    service-docs context
"""

import argparse
import shutil
import sys
from pathlib import Path

from .. import __version__
from ..config import CairnConfig, get_config
from ..qmd import register_descriptions

# Configuration comes from cairn.config (data, not code): each command takes the config,
# and the collection's service_sources map a service name to its docs directory
# (mirrored into <output dir>/<name>/).
COLLECTION = "service-docs"


# =============================================================================
# Sync Logic
# =============================================================================


def sync_service(
    output_dir: Path, name: str, source_dir: Path, quiet: bool = False
) -> tuple[int, int, int]:
    """Sync markdown files from a source directory into service-docs/{name}/.

    Returns (copied, unchanged, removed) counts.
    """
    dest_dir = output_dir / name
    dest_dir.mkdir(parents=True, exist_ok=True)

    if not source_dir.is_dir():
        if not quiet:
            print(f"  Warning: source not found: {source_dir}", file=sys.stderr)
        return 0, 0, 0

    # Collect source files (relative paths). rglob("*.md") also matches
    # directories whose name ends in .md (e.g. a "ui-prompt.md/" folder), so
    # skip non-files - only markdown files should sync.
    source_files = {}
    for f in source_dir.rglob("*.md"):
        if not f.is_file():
            continue
        rel = f.relative_to(source_dir)
        source_files[rel] = f

    # Collect existing dest files
    existing_files = {}
    for f in dest_dir.rglob("*.md"):
        if not f.is_file():
            continue
        rel = f.relative_to(dest_dir)
        existing_files[rel] = f

    copied = 0
    unchanged = 0

    # Copy new or changed files
    for rel, src in source_files.items():
        dst = dest_dir / rel
        dst.parent.mkdir(parents=True, exist_ok=True)

        # Skip if unchanged (same size and content hash via mtime)
        if dst.exists():
            try:
                if (
                    src.stat().st_size == dst.stat().st_size
                    and src.read_bytes() == dst.read_bytes()
                ):
                    unchanged += 1
                    continue
            except OSError:
                pass

        shutil.copy2(src, dst)
        copied += 1

    # Remove files that no longer exist in source
    removed = 0
    for rel, dst in existing_files.items():
        if rel not in source_files:
            dst.unlink()
            removed += 1
            # Clean up empty parent dirs
            parent = dst.parent
            while parent != dest_dir and not any(parent.iterdir()):
                parent.rmdir()
                parent = parent.parent

    return copied, unchanged, removed


# =============================================================================
# Commands
# =============================================================================


def cmd_export(config: CairnConfig, args: argparse.Namespace) -> int:
    """Export command - copy docs from all configured sources into the collection."""
    collection = config.collection(COLLECTION)  # before the clean: no collection, no delete
    output_dir = config.output_dir(COLLECTION)
    if args.clean and output_dir.exists():
        shutil.rmtree(output_dir)
        output_dir.mkdir(parents=True)
        print("Cleaned service-docs/")

    total_copied = 0
    total_unchanged = 0

    for source in collection.service_sources:
        print(f"\n  [{source.name}] {source.path}")
        copied, unchanged, removed = sync_service(
            output_dir, source.name, source.path, quiet=args.quiet
        )
        total_copied += copied
        total_unchanged += unchanged
        if not args.quiet:
            print(f"    {copied} copied, {unchanged} unchanged, {removed} removed")

    print(
        f"\nSynced {total_copied + total_unchanged} files ({total_copied} new/updated) to {output_dir}"
    )
    return 0


def cmd_list(config: CairnConfig, args: argparse.Namespace) -> int:
    """List command - show synced documentation files."""
    collection = config.collection(COLLECTION)
    output_dir = config.output_dir(COLLECTION)
    if not output_dir.exists():
        print("No service docs synced yet. Run: cairn service-docs export")
        return 0

    for name in sorted(source.name for source in collection.service_sources):
        service_dir = output_dir / name
        if not service_dir.exists():
            continue
        files = sorted(service_dir.rglob("*.md"))
        print(f"\n  {name}/ ({len(files)} files)")
        for f in files[:10]:
            rel = f.relative_to(service_dir)
            size_kb = f.stat().st_size / 1024
            print(f"    {rel} ({size_kb:.1f} KB)")
        if len(files) > 10:
            print(f"    ... and {len(files) - 10} more")

    total = sum(1 for _ in output_dir.rglob("*.md"))
    print(f"\n  Total: {total} files")
    return 0


def cmd_context(config: CairnConfig, args: argparse.Namespace) -> int:
    """Context command - register QMD context descriptions for service docs.

    Returns 0 only if every registration succeeded, 1 otherwise.
    """
    descriptions = {}
    collection = config.collection(COLLECTION)
    collection_desc = collection.extra.get("description")
    if collection_desc:
        descriptions[f"qmd://{COLLECTION}"] = collection_desc
    for source in collection.service_sources:
        descriptions[f"qmd://{COLLECTION}/{source.name}"] = source.description
    return register_descriptions(descriptions, config.qmd_binary)


# =============================================================================
# Main
# =============================================================================


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="service-docs",
        description="Sync service documentation into a single QMD collection",
    )
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")

    subparsers = parser.add_subparsers(dest="command", required=True)

    # export
    p_export = subparsers.add_parser("export", help="Export docs from all sources")
    p_export.add_argument("--clean", action="store_true", help="Remove all files before exporting")
    p_export.add_argument("-q", "--quiet", action="store_true", help="Suppress per-file output")
    p_export.set_defaults(func=cmd_export)

    # list
    p_list = subparsers.add_parser("list", help="List synced documentation")
    p_list.set_defaults(func=cmd_list)

    # context
    p_context = subparsers.add_parser("context", help="Register QMD context descriptions")
    p_context.set_defaults(func=cmd_context)
    return parser


def main(argv: list[str] | None = None):
    # The config and the collection are checked before the arguments, as every source
    # checks its store: a broken config fails first, whatever the command line holds.
    config = get_config()
    config.collection(COLLECTION)
    args = build_parser().parse_args(argv)
    sys.exit(args.func(config, args))


if __name__ == "__main__":
    main()
