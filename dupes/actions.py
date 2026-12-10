"""Interactive review, saved plans, and a private action history."""

import fcntl
import json
import os
import stat
import subprocess
import sys
import uuid
from contextlib import contextmanager
from dataclasses import asdict
from pathlib import Path

from .mac import attribute_names, restore_path, trash_backend
from .scan import File, PACKAGES, TRASH_NAMES, identical, known_sync, native_flags, opened, same_or_below

STATE = Path.home() / "Library" / "Application Support" / "dupes"
HISTORY = STATE / "history.jsonl"


def confirm(message):
    return input(message + " [y/N] ").strip().casefold() in {"y", "yes"}


def require_terminal():
    if not sys.stdin.isatty() or not sys.stdout.isatty():
        raise ValueError("This command requires an interactive terminal")


def metadata(file):
    with opened(file) as stream:
        info = os.fstat(stream.fileno())
        names = attribute_names(stream.fileno()) if sys.platform == 'darwin' else ()
        # Include values to detect different Finder tags even with the same name.
        tags = ()
        try:
            from Foundation import NSURL, NSURLTagNamesKey
        except ImportError:
            pass
        else:
            values, error = NSURL.fileURLWithPath_(file.path).resourceValuesForKeys_error_(
                [NSURLTagNamesKey], None
            )
            if values is None:
                raise OSError(str(error))
            tags = tuple(sorted(values.get(NSURLTagNamesKey, ())))
        return stat.S_IMODE(info.st_mode), info.st_uid, info.st_gid, names, tags


def safe_path(file, *, keeper=False):
    path, root = Path(file.path), Path(file.root)
    if (not root.is_absolute() or root == Path(root.anchor)
            or not path.is_absolute() or ".." in path.parts or ".." in root.parts
            or root not in path.parents or path.resolve(strict=True) != path
            or root.stat().st_dev != file.device):
        raise OSError(f"Path outside its scan scope or changed: {file.path!r}")
    if (file.links != 1 and not keeper) or known_sync(path) or any(
            part.casefold() in TRASH_NAMES or Path(part).suffix.lower() in PACKAGES
            for part in path.parts):
        raise OSError(f"Path is protected from cleanup: {file.path!r}")
    if native_flags(path)[1] or any(any(native_flags(p)) for p in path.parents if p != Path(path.anchor)):
        raise OSError(f"Package or synced path: {file.path!r}")
    file.check(os.lstat(path))


@contextmanager
def history():
    STATE.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd = os.open(HISTORY, os.O_RDWR | os.O_CREAT | os.O_APPEND | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "a+", encoding="utf-8") as log:
        fcntl.flock(log, fcntl.LOCK_EX)
        yield log


def record(log, event):
    log.write(json.dumps(event) + "\n")
    log.flush()
    os.fsync(log.fileno())


def entry(origin, name, destination):
    return {"original": origin, "destination": destination, "event": name}


def verify_files(keeper, candidate):
    if (keeper.device, keeper.inode) == (candidate.device, candidate.inode):
        raise OSError("Candidate and keeper are the same underlying file")
    safe_path(keeper, keeper=True)
    safe_path(candidate)
    if not identical(keeper, candidate):
        raise OSError("Candidate no longer matches the keeper")
    safe_path(keeper, keeper=True)
    safe_path(candidate)


def directory_signature(info):
    if not stat.S_ISDIR(info.st_mode):
        raise OSError("Expected a directory")
    return [info.st_dev, info.st_ino, info.st_mtime_ns, info.st_ctime_ns]


def execute(actions, *, verify=verify_files, directories=False, show_moves=True):
    trash = trash_backend()
    moved = failed = 0
    with history() as log:
        for keeper, candidates in actions:
            for candidate in candidates:
                try:
                    verify(keeper, candidate)
                    parent = os.stat(Path(candidate.path).parent)
                    origin_parent = [parent.st_dev, parent.st_ino]
                    operation = str(uuid.uuid4())
                    record(log, dict(entry(candidate.path, "intent", None), id=operation))
                    destination = trash(candidate.path)
                except OSError as error:
                    failed += 1
                    print(f"Skipped or failed {candidate.path!r}: {error}", file=sys.stderr)
                    continue
                moved += 1
                if show_moves:
                    print(f"Moved to Trash {candidate.path!r}")
                try:
                    signature = None
                    if destination:
                        info = os.lstat(destination)
                        signature = (directory_signature(info) if directories else
                                     asdict(File.read(destination, Path(destination).parent, info)))
                    record(log, dict(entry(candidate.path, "trashed", destination),
                                     id=operation, signature=signature,
                                     origin_parent=origin_parent, directory=directories))
                    if not destination:
                        raise OSError("macOS did not return a Trash path")
                except OSError as error:
                    failed += 1
                    print(f"Moved, but restore information is incomplete. "
                          f"Trash location {destination!r}. {error}", file=sys.stderr)
    return moved, failed


def choose(groups, preferred):
    for index, group in enumerate(groups, 1):
        print(f"\nGroup {index} of {len(groups)} · {len(group)} copies · {group[0].size:,} bytes each")
        try:
            if len({metadata(file) for file in group}) > 1:
                print("Copies differ in permissions, ownership, Finder tags, or extended attribute names.")
        except OSError as error:
            print(f"Could not inspect all metadata. {error}", file=sys.stderr)
        protected = [f for f in group if f.links > 1
                     or any(same_or_below(f.path, p) for p in preferred)]
        suggestion = protected[0] if protected else group[0]
        while True:
            for number, file in enumerate(group, 1):
                label = " [protected]" if file in protected else ""
                if file == suggestion:
                    label += " [suggested keeper]"
                print(f"  [{number}] {file.path!r}{label}")
            answer = input("Which copy should stay? [number, r NUMBER to reveal, s to skip, q to quit] ").strip()
            if answer == "q":
                return
            if answer in {"", "s"}:
                break
            if answer.startswith("r "):
                number = answer[2:].strip()
                if number in {str(n) for n in range(1, len(group) + 1)}:
                    subprocess.run(["open", "-R", group[int(number) - 1].path], check=False)
                continue
            if answer not in {str(n) for n in range(1, len(group) + 1)}:
                continue
            keeper = group[int(answer) - 1]
            if protected and keeper not in protected:
                print("Choose a protected copy as the keeper.")
                continue
            candidates = [f for f in group if f != keeper and f not in protected]
            if candidates:
                show([(keeper, candidates)])
                yield keeper, candidates
            break


def show(actions):
    for keeper, candidates in actions:
        print(f"Keep  {keeper.path!r}")
        for file in candidates:
            print(f"Trash {file.path!r}")


def save_plan(path, actions):
    payload = {"version": 1, "groups": [{"keep": asdict(keeper),
                "trash": [asdict(f) for f in candidates]} for keeper, candidates in actions]}
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as output:
        json.dump(payload, output, indent=2)
        output.write("\n")


def load_plan(path):
    try:
        payload = json.loads(Path(path).read_text(encoding="utf-8"))
        if payload["version"] != 1 or not isinstance(payload["groups"], list):
            raise ValueError
        actions = [(File(**g["keep"]), [File(**f) for f in g["trash"]])
                   for g in payload["groups"]]
        keepers = {f.path for f, _ in actions}
        targets = [f.path for _, group in actions for f in group]
        if keepers.intersection(targets) or len(targets) != len(set(targets)):
            raise ValueError
        return actions
    except (KeyError, TypeError, ValueError) as error:
        raise ValueError("Invalid, unsupported, or conflicting cleanup plan") from error


def restore(operation):
    if operation is not None:
        require_terminal()
    if sys.platform != "darwin":
        raise ValueError("Restore requires macOS")
    with history() as log:
        log.seek(0)
        events = [json.loads(line) for line in log if line.strip()]
        restored = {e["id"] for e in events if e["event"] == "restored"}
        available = [e for e in events if e["event"] == "trashed"
                     and e["signature"] and e["id"] not in restored]
        if operation is None:
            for event in available:
                print(f'{event["id"]}  {event["original"]!r}')
            if not available:
                print("No recorded files available to restore.")
            return 0
        event = next((e for e in available if e["id"] == operation), None)
        if event is None:
            raise ValueError("No restorable file with that ID")
        source = Path(event["destination"])
        original = Path(event["original"])
        if not source.is_absolute() or not original.is_absolute() or ".." in original.parts:
            raise ValueError("Invalid path in action history")
        if original.parent.resolve(strict=True) != original.parent:
            raise OSError("Original parent has changed")
        if os.path.lexists(original):
            raise OSError(f"Original path is occupied: {str(original)!r}")
        if not confirm(f"Restore to {str(original)!r}?"):
            return 0
        flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_DIRECTORY
        dst_fd = os.open(original.parent, flags)
        try:
            info = os.lstat(source)
            if event.get("directory"):
                if directory_signature(info) != event["signature"]:
                    raise OSError("Trashed directory changed")
            else:
                File(**event["signature"]).check(info)
            parent = os.fstat(dst_fd)
            if (original.parent.resolve(strict=True) != original.parent
                    or event.get("origin_parent") != [parent.st_dev, parent.st_ino]):
                raise OSError("Original parent has changed")
            restore_path(source, dst_fd, original.name)
            record(log, dict(event, event="restored"))
        finally:
            os.close(dst_fd)
        print(f"Restored {str(original)!r}")
    return 0
