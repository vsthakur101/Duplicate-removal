"""Compare exact copies against a read-only reference directory."""

from collections import Counter, defaultdict
from copy import copy
from pathlib import Path

from .scan import discover, identical, known_sync, same_or_below


def compare(args, fingerprint, progress):
    source = Path(args.directories[0]).expanduser().resolve(strict=True)
    reference = Path(args.against).expanduser().resolve(strict=True)
    if same_or_below(source, reference) or same_or_below(reference, source):
        raise ValueError("Source and reference folders must be disjoint")
    source_warnings, reference_warnings, skipped, reference_skipped = [], [], Counter(), Counter()
    files = progress.collect(discover(args, source_warnings, skipped))
    reference_args = copy(args)
    reference_args.directories = [reference]
    reference_args.include_hidden = True
    reference_args.recursive = True
    reference_args.type, reference_args.ext = None, None
    reference_args.min_size, reference_args.exclude = 0, []
    sizes = {file.size for file in files}
    by_hash = defaultdict(list)
    count = 0
    for file in discover(reference_args, reference_warnings, reference_skipped):
        if file.size not in sizes:
            continue
        count += 1
        progress("Indexed reference candidates", count)
        try:
            by_hash[file.size, fingerprint(file)].append(file)
        except OSError as error:
            reference_warnings.append(str(error))
    results, actions = [], []
    incomplete = bool(reference_warnings or any(reference_skipped.values()))
    for index, file in enumerate(files, 1):
        progress("Compared source files", index, len(files))
        match = None
        uncertain = incomplete
        try:
            candidates = by_hash.get((file.size, fingerprint(file)), ())
            for candidate in sorted(candidates, key=lambda f: (
                    (f.device, f.inode) == (file.device, file.inode), known_sync(f.path), f.path)):
                try:
                    if identical(file, candidate):
                        match = candidate
                        break
                except OSError:
                    uncertain = True
        except OSError as error:
            source_warnings.append(str(error))
            uncertain = True
        if match:
            same_inode = (match.device, match.inode) == (file.device, file.inode)
            eligible = (not same_inode and file.links == 1
                        and not known_sync(file.path) and not known_sync(match.path))
            results.append({"path": file.path, "status": "matched", "reference": match.path,
                            "independent_copy": not same_inode, "cleanup_eligible": eligible})
            if eligible:
                actions.append((match, [file]))
        else:
            results.append({"path": file.path, "status": "unverified" if uncertain else "unique"})
    counts = Counter(result["status"] for result in results)
    return {"source": str(source), "reference": str(reference), "counts": dict(counts),
            "files": results, "warnings": source_warnings + reference_warnings,
            "skipped": dict(skipped), "reference_skipped": dict(reference_skipped)}, actions
