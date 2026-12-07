"""Read-only directory usage for an individual folder or the macOS startup disk."""

import heapq
import json
import os
import stat
import sys
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path

from .fingerprints import Progress

DATA_ROOT = Path("/System/Volumes/Data")
DIRECTORY_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
WARNING_LIMIT = 20


@dataclass
class Usage:
    path: str
    depth: int
    allocated_bytes: int = 0
    logical_bytes: int = 0
    files: int = 0
    partial: bool = False

    def include(self, child):
        self.allocated_bytes += child.allocated_bytes
        self.logical_bytes += child.logical_bytes
        self.files += child.files
        self.partial |= child.partial


@dataclass
class Frame:
    fd: int
    usage: Usage
    entries: object = field(default_factory=lambda: iter(()))


class DiskScan:
    def __init__(self, depth, top, metric, progress):
        self.depth = depth
        self.top = top
        self.metric = metric
        self.progress = progress
        self.seen_dirs = set()
        self.seen_links = set()
        self.examined = 0

    def scan(self, root, label=None, exclude=()):
        root = str(root)
        skipped = Counter()
        warnings = []
        errors = 0
        ranked = []

        def failed(usage, path, error):
            nonlocal errors
            errors += 1
            usage.partial = True
            if len(warnings) < WARNING_LIMIT:
                warnings.append(f"{path!r}: {error}")

        def frame(fd, usage):
            result = Frame(fd, usage)
            try:
                with os.scandir(fd) as entries:
                    # Stable ordering gives a shared hard link a consistent owner.
                    result.entries = iter(sorted(entry.name for entry in entries))
            except OSError as error:
                failed(usage, usage.path, error)
            return result

        def rank(usage):
            if usage.depth == 0 or (self.depth is not None and usage.depth > self.depth):
                return
            entry = (getattr(usage, self.metric), usage.path, usage)
            if len(ranked) < self.top:
                heapq.heappush(ranked, entry)
            else:
                heapq.heappushpop(ranked, entry)

        total = Usage(root, 0)
        stack = []
        root_fd = os.open(root, DIRECTORY_FLAGS)
        try:
            info = os.fstat(root_fd)
            root_device = info.st_dev
            self.seen_dirs.add((root_device, info.st_ino))
            stack.append(frame(root_fd, total))
            root_fd = None
            while stack:
                current = stack[-1]
                name = next(current.entries, None)
                if name is None:
                    finished = stack.pop()
                    os.close(finished.fd)
                    rank(finished.usage)
                    if stack:
                        stack[-1].usage.include(finished.usage)
                    continue
                path = os.path.join(current.usage.path, name)
                self.examined += 1
                self.progress("Examined entries", self.examined)
                if path in exclude:
                    skipped["outside scope"] += 1
                    continue
                try:
                    info = os.stat(name, dir_fd=current.fd, follow_symlinks=False)
                    if info.st_dev != root_device:
                        skipped["other volume"] += 1
                        continue
                    identity = info.st_dev, info.st_ino
                    if stat.S_ISDIR(info.st_mode):
                        if identity in self.seen_dirs:
                            skipped["directory already counted"] += 1
                            continue
                        child_fd = os.open(name, DIRECTORY_FLAGS, dir_fd=current.fd)
                        try:
                            if not os.path.samestat(info, os.fstat(child_fd)):
                                raise OSError("Directory changed during scan")
                            self.seen_dirs.add(identity)
                            stack.append(frame(child_fd, Usage(path, current.usage.depth + 1)))
                        except BaseException:
                            os.close(child_fd)
                            raise
                    elif stat.S_ISREG(info.st_mode):
                        if info.st_nlink > 1:
                            if identity in self.seen_links:
                                skipped["hard link already counted"] += 1
                                continue
                            self.seen_links.add(identity)
                        usage = current.usage
                        usage.files += 1
                        usage.logical_bytes += info.st_size
                        usage.allocated_bytes += info.st_blocks * 512
                    else:
                        skipped["symlink or special file"] += 1
                except OSError as error:
                    failed(current.usage, path, error)
        finally:
            if root_fd is not None:
                os.close(root_fd)
            for pending in reversed(stack):
                os.close(pending.fd)

        return {"label": label, "root": root, "total": vars(total),
                "directories": [vars(row[2]) for row in sorted(ranked, key=lambda r: (-r[0], r[1]))],
                "skipped": dict(skipped), "unreadable_entries": errors, "warnings": warnings}


def scan_roots(directory, whole):
    if whole:
        if sys.platform != "darwin":
            raise ValueError("--whole-mac requires macOS. Choose a directory instead")
        if DATA_ROOT.is_dir():
            # Scan Data first. The System tree can expose the same directories
            # through firmlinks, so the scanner shares directory identities.
            return [(DATA_ROOT, "Data", {str(DATA_ROOT / "Volumes")}),
                    (Path("/"), "System", {"/System/Volumes", "/Volumes"})]
        return [(Path("/"), "Startup volume", {"/Volumes"})]
    return [(Path(directory or ".").expanduser().resolve(strict=True), None, set())]


def human_size(size):
    for unit in ("B", "KiB", "MiB", "GiB", "TiB", "PiB"):
        if size < 1024 or unit == "PiB":
            return f"{size:,} B" if unit == "B" else f"{size:,.1f} {unit}"
        size /= 1024


def report_text(report, metric):
    total = report["total"]
    label = f"{report['label']} · " if report["label"] else ""
    print(f"\n{label}{report['root']!r}")
    qualifier = " counted (partial)" if total["partial"] else ""
    print(f"{human_size(total[metric])}{qualifier} across {total['files']:,} files")
    for row in report["directories"]:
        marker = " (partial)" if row["partial"] else ""
        print(f"{human_size(row[metric]):>12}  {row['path']!r}{marker}")
    for warning in report["warnings"]:
        print(f"Could not read {warning}", file=sys.stderr)
    if report["unreadable_entries"]:
        print(f"{report['unreadable_entries']:,} unreadable entries or directories under "
              f"{report['root']!r}. Contents may be missing from totals.", file=sys.stderr)


def run(args):
    if args.whole_mac and args.directory:
        raise ValueError("Choose a directory or --whole-mac")
    metric = "logical_bytes" if args.logical else "allocated_bytes"
    display = sys.stderr.isatty() if args.progress is None else args.progress
    scanner = DiskScan(args.depth, args.top, metric, Progress(display))
    reports = [scanner.scan(root, label, exclude)
               for root, label, exclude in scan_roots(args.directory, args.whole_mac)]
    scanner.progress("Examined entries", scanner.examined, scanner.examined)
    complete = not any(report["unreadable_entries"] for report in reports)
    totals = {key: sum(report["total"][key] for report in reports)
              for key in ("allocated_bytes", "logical_bytes", "files")}
    if args.json:
        print(json.dumps({"version": 1, "metric": metric, "complete": complete,
                          "total": totals, "volumes": reports}, indent=2))
    else:
        print("Logical file sizes" if args.logical else "Allocated file sizes (estimated)")
        if len(reports) > 1:
            qualifier = " (partial)" if not complete else ""
            print(f"Startup disk: {human_size(totals[metric])} across {totals['files']:,} files{qualifier}")
        for report in reports:
            report_text(report, metric)
    return 0 if complete else 1
