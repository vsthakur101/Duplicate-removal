"""Categorize files by logical size and review one bucket for Trash."""

import json
import sys
from collections import Counter, defaultdict
from pathlib import Path

from . import actions, guided, organizer
from .fingerprints import Progress
from .scan import discover, same_or_below

DEFAULT_WIDTH = 100_000_000


def bucket_files(files, width):
    buckets = defaultdict(list)
    for file in files:
        buckets[file.size // width * width].append(file)
    return {start: sorted(group, key=lambda file: file.path)
            for start, group in sorted(buckets.items())}


def amount(size):
    return f"{size // 1_000_000:,} MB" if size % 1_000_000 == 0 else f"{size:,} bytes"


def label(start, width):
    if start % 1_000_000 == width % 1_000_000 == 0:
        return f"{start // 1_000_000:,}–{(start + width) // 1_000_000:,} MB"
    return f"{amount(start)}–{amount(start + width)}"


def verify_candidate(file, start, width):
    if not start <= file.size < start + width:
        raise OSError("File is outside this size category")
    if same_or_below(file.path, actions.STATE):
        raise OSError("File belongs to the dupes application state")
    actions.safe_path(file)


def review(files, start, width):
    eligible = {}
    print(f"\n{label(start, width)} · {len(files):,} files")
    for index, file in enumerate(files, 1):
        note = ""
        try:
            verify_candidate(file, start, width)
        except OSError as error:
            note = f" [unavailable: {error}]"
        else:
            eligible[index] = file
        print(f"  {index:>4}. {file.path!r} · {file.size:,} bytes{note}")
    if not eligible:
        print("No files in this category can be moved to Trash.")
        return 0

    while True:
        choice = input(f"Select all {len(eligible):,} eligible files? "
                       "Type all, except 1,2, or press Enter to cancel: ").strip().lower()
        if not choice or choice == "q":
            return 0
        if choice == "all":
            excluded = set()
            break
        if choice.startswith("except "):
            numbers = [value.strip() for value in choice[7:].split(",")]
            if all(value.isascii() and value.isdecimal() and len(value) <= 10
                   and int(value) in eligible for value in numbers):
                excluded = {int(value) for value in numbers}
                break
        print("Use all or list eligible file numbers to leave in place, such as except 1,2.")

    selected = [file for index, file in eligible.items() if index not in excluded]
    if not selected:
        print("No files selected.")
        return 0
    if excluded:
        print("Leave in place " + ", ".join(repr(eligible[index].path) for index in sorted(excluded)))
    if not actions.confirm(f"Move {len(selected):,} selected files to Trash?"):
        return 0

    def verify(_, file):
        verify_candidate(file, start, width)

    moved, failed = actions.execute([(None, selected)], verify=verify)
    print(f"{moved:,} moved · {failed:,} skipped or failed")
    return int(bool(failed))


def run(args):
    width = args.bucket_size
    if width <= 0:
        raise ValueError("Bucket size must be at least one byte")
    interactive = args.review or args.trash is not None or args.organize_videos
    if interactive:
        if args.json:
            raise ValueError("Use a read-only scan for JSON output")
        actions.require_terminal()
    if args.trash is not None and args.trash % width:
        raise ValueError("Use the category's lower bound, aligned with the bucket size")

    if args.organize_videos:
        root = Path(args.directories[0]).expanduser().resolve(strict=True)
        args.exclude = [*args.exclude, organizer.OUTPUT, f"{organizer.OUTPUT}/**"]
    warnings, skipped = [], Counter()
    display = sys.stderr.isatty() if args.progress is None else args.progress
    files = Progress(display).collect(discover(args, warnings, skipped))
    if args.organize_videos:
        for warning in warnings:
            print(f"Warning: {warning}", file=sys.stderr)
        return organizer.organize(root, files, width) or int(bool(warnings))
    buckets = bucket_files(files, width)
    summary = [{"lower_bytes": start, "upper_exclusive_bytes": start + width,
                "files": len(group), "logical_bytes": sum(file.size for file in group)}
               for start, group in buckets.items()]
    if args.json:
        print(json.dumps({"version": 1, "bucket_bytes": width, "complete": not warnings,
                          "categories": summary, "skipped": dict(skipped), "warnings": warnings}, indent=2))
        return int(bool(warnings))

    for reason, count in sorted(skipped.items()):
        print(f"Skipped {count:,} ({reason})", file=sys.stderr)
    for warning in warnings:
        print(f"Warning: {warning}", file=sys.stderr)
    if warnings:
        print("Results are partial.", file=sys.stderr)
    if not buckets:
        print("No eligible files found.")
        return int(bool(warnings))

    if args.review:
        choices = [(item["lower_bytes"],
                    f"{label(item['lower_bytes'], width)} · {item['files']:,} files",
                    f"{item['logical_bytes']:,} total bytes. Open to review files and select a batch.")
                   for item in summary]
        start = guided.select(choices, "File size categories")
    elif args.trash is not None:
        start = args.trash
    else:
        print(f"{'Size range':>24}  {'Files':>10}  {'Total bytes':>18}")
        for item in summary:
            print(f"{label(item['lower_bytes'], width):>24}  {item['files']:>10,}  {item['logical_bytes']:>18,}")
        return int(bool(warnings))
    if start is None:
        return int(bool(warnings))
    if start not in buckets:
        print(f"No files in {label(start, width)}.")
        return int(bool(warnings))
    return review(buckets[start], start, width) or int(bool(warnings))
