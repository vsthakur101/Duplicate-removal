"""Command-line entry point."""

import argparse
import json
import re
import sys
from collections import Counter
from decimal import Decimal
from pathlib import Path

from . import actions, advanced, media, sizes, space, transfer
from .fingerprints import Progress, cache
from .queue import RULES, Queue
from .scan import TYPES, discover, exact, removable_count, same_or_below


def byte_size(value):
    match = re.fullmatch(r"(\d+(?:\.\d+)?)\s*(B|[KMGT]I?B)?", value.strip(), re.I)
    if not match:
        raise argparse.ArgumentTypeError("Use a byte count or a size such as 10MB or 1GiB")
    number, unit = match.groups()
    unit = (unit or "B").upper()
    power = "BKMGT".index(unit[0])
    return int(Decimal(number) * (1024 if "I" in unit else 1000) ** power)


def fraction(value):
    try:
        number = float(value)
        if 0 <= number <= 1:
            return number
    except ValueError:
        pass
    raise argparse.ArgumentTypeError("Use a number between 0 and 1")


def progress_control(parser):
    progress = parser.add_mutually_exclusive_group()
    progress.add_argument("--progress", dest="progress", action="store_true", help="show scan progress on stderr")
    progress.add_argument("--no-progress", dest="progress", action="store_false", help="hide scan progress")
    parser.set_defaults(progress=None)


def scan_controls(parser):
    parser.add_argument("--no-cache", action="store_true", help="hash files without reading or updating the local cache")
    progress_control(parser)


def nonnegative(value):
    try:
        number = int(value)
        if number >= 0:
            return number
    except ValueError:
        pass
    raise argparse.ArgumentTypeError("Use a nonnegative integer")


def positive(value):
    number = nonnegative(value)
    if number == 0:
        raise argparse.ArgumentTypeError("Use a positive integer")
    return number


def space_depth(value):
    return None if value.casefold() == "all" else nonnegative(value)


def filters(parser, directories="+", *, fingerprint=True):
    if directories is None:
        parser.add_argument("directories", metavar="DIR", nargs=1)
    else:
        parser.add_argument("directories", metavar="DIR", nargs=directories)
    (scan_controls if fingerprint else progress_control)(parser)
    parser.add_argument("--no-recursive", dest="recursive", action="store_false",
                        help="only examine direct children")
    parser.add_argument("--include-hidden", action="store_true", help="include dotfiles")
    parser.add_argument("--exclude", action="append", default=[], metavar="GLOB",
                        help="exclude paths relative to each root (repeatable)")
    parser.add_argument("--min-size", type=byte_size, default=0, metavar="SIZE")
    parser.add_argument("--type", metavar="LIST", help="comma-separated image,video,document")
    parser.add_argument("--ext", metavar="LIST", help="comma-separated extensions")
    parser.add_argument("--json", action="store_true", help="emit a machine-readable report")


def parser():
    command = argparse.ArgumentParser(prog="dupes", description="Find and review local duplicate files.",
                                      epilog="Run dupes without arguments in a terminal for the guided menu.")
    command.add_argument("--version", action="version", version="dupes 0.1.0")
    commands = command.add_subparsers(dest="command", required=True)
    scan = commands.add_parser("scan", help="summarize exact duplicates and offer cleanup")
    filters(scan)
    scan.add_argument("--report-only", action="store_true", help="show the report without a cleanup prompt")
    scan.add_argument("--details", action="store_true", help="show the matching file paths")
    review = commands.add_parser("review", help="choose exact copies to Trash")
    filters(review)
    review.add_argument("--prefer-dir", action="append", default=[], metavar="DIR",
                        help="protect all files inside DIR (repeatable)")
    review.add_argument("--save-plan", metavar="FILE", help="save selections for later review and confirmation")
    apply = commands.add_parser("apply", help="confirm and execute a saved cleanup plan")
    apply.add_argument("plan")
    apply.add_argument("--dry-run", action="store_true", help="display the plan without moving anything")
    restore = commands.add_parser("restore", help="list or restore a file moved by dupes")
    restore.add_argument("id", nargs="?")
    similar = commands.add_parser("similar", help="report similar images, videos, or text-bearing PDFs")
    similar.add_argument("kind", choices=("image", "video", "pdf"))
    filters(similar)
    similar.add_argument("--threshold", type=fraction, help="minimum similarity from 0 to 1")
    similar.add_argument("--duration-tolerance", type=fraction, default=0.07, help="video duration tolerance")
    similar.add_argument("--review", action="store_true", help="step through pairs and open previews")
    compare = commands.add_parser("compare", help="verify source files against a read-only reference")
    filters(compare, None)
    compare.add_argument("--against", required=True, metavar="DIR")
    mode = compare.add_mutually_exclusive_group()
    mode.add_argument("--review", action="store_true", help="review eligible matches for Trash")
    mode.add_argument("--save-plan", metavar="FILE")
    for name, description in (
        ("batch", "suggest keepers and review a full cleanup batch"),
        ("queue", "create or resume a searchable duplicate review"),
    ):
        editor = commands.add_parser(name, help=description)
        filters(editor, "*" if name == "queue" else "+")
        editor.add_argument("--keep", choices=RULES, default="path")
        editor.add_argument("--prefer-dir", action="append", default=[], metavar="DIR")
        editor.add_argument("--save-plan", metavar="FILE")
        if name == "queue":
            editor.add_argument("--session", metavar="FILE")
        else:
            editor.add_argument("--dry-run", action="store_true", help="show the suggested plan without interaction")
    folders = commands.add_parser("folders", help="find, compare, or clean duplicate folders")
    folders.add_argument("directory", metavar="DIR")
    folders.add_argument("--json", action="store_true")
    scan_controls(folders)
    mode = folders.add_mutually_exclusive_group()
    mode.add_argument("--diff", nargs=2, metavar=("LEFT", "RIGHT"))
    mode.add_argument("--clean", nargs=2, metavar=("KEEP", "TRASH"))
    storage = commands.add_parser("storage", help="summarize duplicate bytes and live volume availability")
    filters(storage)
    baseline = storage.add_mutually_exclusive_group()
    baseline.add_argument("--baseline", metavar="FILE", help="save measured volume availability")
    baseline.add_argument("--since", metavar="FILE", help="compare current availability with a baseline")
    usage = commands.add_parser("space", help="rank folders by disk usage")
    usage.add_argument("directory", metavar="DIR", nargs="?", help="folder to scan (default: current directory)")
    usage.add_argument("--whole-mac", action="store_true", help="scan the macOS startup System and Data volumes")
    usage.add_argument("--depth", type=space_depth, default=1, metavar="N|all",
                       help="show folders up to N levels deep, or all levels (default: 1)")
    usage.add_argument("--top", type=positive, default=20, metavar="N",
                       help="maximum folders shown per scan root (default: 20)")
    usage.add_argument("--logical", action="store_true", help="rank by logical file bytes")
    usage.add_argument("--json", action="store_true", help="emit a machine-readable report")
    progress_control(usage)
    categories = commands.add_parser("sizes", help="group files by size and review a category for Trash")
    filters(categories, None, fingerprint=False)
    categories.add_argument("--bucket-size", type=byte_size, default=sizes.DEFAULT_WIDTH,
                            metavar="SIZE", help="width of each size range (default: 100 MB)")
    selection = categories.add_mutually_exclusive_group()
    selection.add_argument("--review", action="store_true", help="select a category in the guided menu")
    selection.add_argument("--organize-videos", action="store_true",
                           help="move videos into size folders after confirmation")
    selection.add_argument("--trash", type=byte_size, metavar="LOWER",
                           help="review one category by its lower bound, such as 400MB")
    mover = commands.add_parser("transfer", help="move a file or folder to another location")
    mover.add_argument("source", metavar="SOURCE")
    mover.add_argument("destination", metavar="DESTINATION_DIR")
    mover.add_argument("--dry-run", action="store_true", help="preview without making changes")
    return command


def report_exact(groups, links, files, skipped, warnings, as_json, *, details=False):
    reclaim = sum(removable_count(g) * g[0].size for g in groups)
    if as_json:
        print(json.dumps({"version": 1, "kind": "exact", "complete": not warnings,
                          "files_examined": len(files), "duplicate_logical_bytes": reclaim,
                          "groups": [{"bytes_each": g[0].size, "paths": [f.path for f in g],
                                      "removable_copies": removable_count(g)}
                                     for g in groups],
                          "hard_links": links, "skipped": dict(skipped), "warnings": warnings}, indent=2))
        return
    if details:
        for group in groups:
            print(f"\n{len(group)} exact copies · {group[0].size:,} bytes each")
            for file in group:
                print(f"  {file.path!r}")
        for paths in links:
            print("Hard-linked file: " + ", ".join(repr(path) for path in paths))
    copies = sum(removable_count(group) for group in groups)
    copy_label = "copy" if copies == 1 else "copies"
    group_label = "group" if len(groups) == 1 else "groups"
    print(f"Found {copies:,} extra {copy_label} across {len(groups):,} duplicate {group_label}.")


def review(args, groups):
    preferred = [Path(path).expanduser().resolve(strict=True) for path in args.prefer_dir]
    if any(not path.is_dir() for path in preferred):
        raise ValueError("Each --prefer-dir must be a directory")
    selections = []
    moved = failed = selected = declined = 0
    if not args.save_plan:
        actions.trash_backend()
    cancelled = False
    try:
        for selection in actions.choose(groups, preferred):
            selected += 1
            if args.save_plan:
                selections.append(selection)
            elif actions.confirm(f"Move these {len(selection[1])} files to Trash?"):
                count, failures = actions.execute([selection])
                moved += count
                failed += failures
            else:
                declined += 1
    except (KeyboardInterrupt, EOFError):
        cancelled = True
        print("\nReview stopped.")
    if args.save_plan and selections and not cancelled:
        actions.save_plan(Path(args.save_plan).expanduser(), selections)
        print(f"Saved {len(selections)} groups to {args.save_plan!r}.")
    print(f"{moved} moved · {failed} errors · "
          f"{len(groups) - selected + declined} groups skipped")
    return 130 if cancelled else 1 if failed else 0


def scan_messages(warnings, skipped):
    for reason, count in sorted(skipped.items()):
        print(f"Skipped {count:,} ({reason})", file=sys.stderr)
    for warning in warnings:
        print(f"Warning: {warning}", file=sys.stderr)
    if warnings:
        print("Results are partial.", file=sys.stderr)


def auto_cleanup(groups, details):
    plan = []
    for keeper, candidates in Queue(groups, [], "path", batch=True).plan():
        try:
            actions.safe_path(keeper, keeper=True)
        except OSError as error:
            print(f"Skipping group with unavailable keeper {keeper.path!r}: {error}", file=sys.stderr)
        else:
            plan.append((keeper, candidates))
    if not plan:
        if groups:
            print("No extra copies are eligible for automatic cleanup.")
        return 0
    copies = sum(len(candidates) for _, candidates in plan)
    if details:
        actions.show(plan)
    print("Automatic cleanup keeps the first copy by sorted path. Protected copies stay in place.")
    if not actions.confirm(f"Move {copies:,} extra files from {len(plan):,} groups to Trash?"):
        return 0
    moved, failed = actions.execute(plan, show_moves=details)
    print(f"{moved:,} moved to Trash · {failed:,} skipped or failed")
    return int(bool(failed))


def parse_filters(args):
    if args.type:
        args.type = [kind.strip().lower() for kind in args.type.split(",")]
        if any(kind not in TYPES for kind in args.type):
            raise ValueError("--type accepts image, video, and document")
    if args.ext:
        args.ext = [ext.strip().lower().lstrip(".") for ext in args.ext.split(",")]
        if not all(args.ext):
            raise ValueError("--ext requires at least one nonempty extension")


def run_scan(args, fingerprint, progress):
    if args.command == "restore":
        return actions.restore(args.id)
    if args.command == "apply":
        selected = actions.load_plan(Path(args.plan).expanduser())
        if not selected:
            print("Plan has no actions.")
            return 0
        if not args.dry_run:
            actions.require_terminal()
            actions.trash_backend()
        actions.show(selected)
        if args.dry_run or not actions.confirm("Move all listed candidates to Trash?"):
            return 0
        moved, failed = actions.execute(selected)
        print(f"{moved} moved · {failed} errors")
        return int(failed > 0)

    if args.command == "folders":
        if args.clean:
            if args.json:
                raise ValueError("Use --diff for JSON output")
            actions.require_terminal()
        return advanced.folder_run(args, fingerprint, progress)

    parse_filters(args)
    if args.command == "review":
        if args.json:
            raise ValueError("Use scan for JSON output")
        actions.require_terminal()
    if args.command == "similar" and args.review:
        if args.json:
            raise ValueError("Choose interactive review or JSON output")
        actions.require_terminal()

    if args.command == "compare":
        if args.json and (args.review or args.save_plan):
            raise ValueError("Use a read-only comparison for JSON output")
        if args.review:
            actions.require_terminal()
        return advanced.compare_run(args, fingerprint, progress)
    if args.command in {"batch", "queue"} and args.json:
        raise ValueError("Use scan for JSON output")
    if args.command == "batch":
        if args.dry_run and args.save_plan:
            raise ValueError("Choose --dry-run or --save-plan")
        if not args.dry_run:
            actions.require_terminal()

    def exact_groups():
        warnings, skipped = [], Counter()
        files = progress.collect(discover(args, warnings, skipped))
        groups, links = exact(files, warnings, fingerprint, progress)
        return groups, links, files, warnings, skipped

    def queue_groups():
        groups, _, _, warnings, skipped = exact_groups()
        scan_messages(warnings, skipped)
        return groups, bool(warnings)

    if args.command == "queue":
        return advanced.queue_run(args, queue_groups)

    warnings, skipped = [], Counter()
    if args.command == "similar":
        files = progress.collect(discover(args, warnings, skipped))
        threshold = args.threshold if args.threshold is not None else 0.90
        pairs, samples = media.search(files, args.kind, threshold, args.duration_tolerance, warnings)
        if args.json:
            print(json.dumps({"version": 1, "kind": args.kind, "files_analyzed": samples,
                              "complete": not warnings, "skipped": dict(skipped), "warnings": warnings,
                              "pairs": [{"similarity": s, "paths": [a.file.path, b.file.path],
                                         "details": [a.details, b.details]} for s, a, b in pairs]}, indent=2))
        else:
            print(f"{samples} files analyzed · {len(pairs)} similar pairs")
            media.display(pairs, args.review)
    else:
        groups, links, files, warnings, skipped = exact_groups()
        if args.command == "storage":
            return advanced.storage_run(args, groups, warnings, skipped)
        if args.command == "batch":
            scan_messages(warnings, skipped)
            return advanced.batch_run(args, groups) or int(bool(warnings))
        if args.command == "scan":
            report_exact(groups, links, files, skipped, warnings, args.json, details=args.details)

    if not args.json:
        scan_messages(warnings, skipped)
    if (args.command == "scan" and not (args.json or args.report_only)
            and sys.stdin.isatty() and sys.stdout.isatty()):
        return auto_cleanup(groups, args.details) or int(bool(warnings))
    if args.command == "review" and groups:
        return review(args, groups) or int(bool(warnings))
    if args.command == "review":
        print("No exact duplicate groups found.")
    return int(bool(warnings))


def run(args):
    if args.command == "transfer":
        return transfer.run(args)
    if args.command == "sizes":
        parse_filters(args)
        return sizes.run(args)
    if args.command == "space":
        return space.run(args)
    if args.command in {"apply", "restore"}:
        return run_scan(args, None, None)
    display = sys.stderr.isatty() if args.progress is None else args.progress
    use_cache = (not args.no_cache and args.command != "similar"
                 and not (args.command == "queue" and not args.directories))
    if args.command == "compare":
        reference = Path(args.against).expanduser().resolve(strict=True)
        state = actions.STATE.resolve()
        if same_or_below(state, reference):
            use_cache = False
            if args.review:
                raise ValueError("The action history is inside the read-only reference folder")
        if args.save_plan:
            plan = Path(args.save_plan).expanduser().resolve()
            if same_or_below(plan, reference):
                raise ValueError("Save cleanup plans outside the read-only reference folder")
    with cache(actions.STATE, use_cache) as fingerprint:
        return run_scan(args, fingerprint, Progress(display))


def main():
    command = parser()
    argv = sys.argv[1:]
    try:
        if not argv:
            if not (sys.stdin.isatty() and sys.stdout.isatty()):
                command.print_help()
                return 0
            from .guided import launch

            argv = launch()
            if not argv:
                return 0
        return run(command.parse_args(argv))
    except (OSError, ValueError) as error:
        print(f"dupes: {error}", file=sys.stderr)
        return 1
    except (KeyboardInterrupt, EOFError):
        print("\nStopped.", file=sys.stderr)
        return 130
