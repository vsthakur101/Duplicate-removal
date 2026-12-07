"""Searchable review sessions and editable keeper suggestions."""

import fcntl
import json
import os
import re
import shutil
import subprocess
import sys
import textwrap
import tempfile
from contextlib import contextmanager
from dataclasses import asdict
from itertools import zip_longest
from pathlib import Path

from . import actions
from .scan import IMAGES, File, known_sync, opened, same_or_below


RULES = ("path", "oldest", "clean-name")


def protected(file, preferred):
    path = Path(file.path)
    return file.links != 1 or known_sync(path) or any(same_or_below(path, parent) for parent in preferred)


def suggestion(group, rule, preferred):
    def sort_key(file):
        stem = Path(file.path).stem
        duplicate_suffix = bool(re.search(r"(?:[ _-]copy(?:[ _-]\d+)?|\s*\(\d+\))$", stem, re.I))
        if rule == "oldest":
            preference = (file.modified,)
        elif rule == "clean-name":
            preference = (duplicate_suffix, len(stem))
        else:
            preference = ()
        return (not protected(file, preferred), *preference, file.path)

    keep = min(group, key=sort_key)
    return group.index(keep)


class Queue:
    def __init__(self, groups, preferred, rule, batch=False):
        self.groups = groups
        self.preferred = preferred
        self.rule = rule
        self.cursor = 0
        self.choices = {i: suggestion(g, rule, preferred) for i, g in enumerate(groups)} if batch else {}

    def plan(self):
        selected = []
        for index, keeper in sorted(self.choices.items()):
            if keeper is None:
                continue
            group = self.groups[index]
            targets = [f for i, f in enumerate(group)
                       if i != keeper and not protected(f, self.preferred)]
            if targets:
                selected.append((group[keeper], targets))
        return selected

    def save(self, path):
        payload = {"version": 1, "cursor": self.cursor, "choices": self.choices,
                   "preferred": [str(p) for p in self.preferred], "rule": self.rule,
                   "groups": [[asdict(file) for file in group] for group in self.groups]}
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent,
                                         prefix=".dupes-queue-", delete=False) as stream:
            temporary = Path(stream.name)
            try:
                json.dump(payload, stream)
                stream.flush()
                os.fsync(stream.fileno())
                os.replace(temporary, path)
            finally:
                temporary.unlink(missing_ok=True)

    @classmethod
    def load(cls, path):
        try:
            with path.open(encoding="utf-8") as stream:
                data = json.load(stream)
            if data["version"] != 1 or data["rule"] not in RULES:
                raise ValueError
            groups = [[File(**file) for file in group] for group in data["groups"]]
            paths = [file.path for group in groups for file in group]
            if any(len(group) < 2 for group in groups) or len(set(paths)) != len(paths):
                raise ValueError
            queue = cls(groups, [Path(p) for p in data["preferred"]], data["rule"])
            queue.cursor = data["cursor"]
            if not 0 <= queue.cursor < len(groups):
                raise ValueError
            for key, keep in data["choices"].items():
                index = int(key)
                if not 0 <= index < len(groups):
                    raise ValueError
                if keep is not None:
                    if not 0 <= keep < len(groups[index]) or keep not in allowed(queue, index):
                        raise ValueError
                queue.choices[index] = keep
            return queue
        except (KeyError, TypeError, ValueError) as error:
            raise ValueError("Invalid review session") from error


@contextmanager
def session(path):
    fd = os.open(str(path) + ".lock", os.O_NOFOLLOW | os.O_CREAT | os.O_RDWR, 0o600)
    with os.fdopen(fd, "r+") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as error:
            raise ValueError("This review session is already open") from error
        yield


def allowed(queue, index):
    group = queue.groups[index]
    matches = [i for i, file in enumerate(group) if protected(file, queue.preferred)]
    return matches or list(range(len(group)))


def preview(first, second):
    def lines(file):
        with opened(file) as stream:
            data = stream.read(4096)
        details = [repr(file.path), f"{file.size:,} bytes"]
        try:
            text = data.decode("utf-8")
            if "\0" not in text:
                details.extend(line.encode("unicode_escape").decode() for line in text.splitlines()[:6])
        except UnicodeDecodeError:
            pass
        return details

    left, right = lines(first), lines(second)
    columns = shutil.get_terminal_size().columns
    if columns < 35:
        for side in (left, right):
            print("\n".join(side))
        return
    width = (columns - 3) // 2
    def wrap(side):
        return [part for line in side for part in (textwrap.wrap(line, width, replace_whitespace=False) or [""])]

    for a, b in zip_longest(wrap(left), wrap(right), fillvalue=""):
        print(f"{a:{width}} | {b:{width}}")
    images = [Path(file.path).suffix.lower().lstrip(".") in IMAGES for file in (first, second)]
    if all(images) and sys.stdout.isatty() and os.environ.get("TERM") != "dumb":
        image_preview(first, second, width)


def image_preview(first, second, width):
    try:
        from PIL import Image, ImageOps
    except ImportError:
        return

    def rows(file):
        with opened(file) as stream, Image.open(stream) as source:
            image = ImageOps.exif_transpose(source).convert("RGB")
            image.thumbnail((min(width, 30), 16))
            return [[image.getpixel((x, y)) for x in range(image.width)]
                    for y in range(image.height)]

    def color(row):
        blocks = "".join(f"\x1b[48;2;{r};{g};{b}m " for r, g, b in row)
        return blocks + "\x1b[0m" + " " * (width - len(row))

    try:
        for a, b in zip_longest(rows(first), rows(second), fillvalue=()):
            print(f"{color(a)} | {color(b)}")
    except (OSError, ValueError, Image.DecompressionBombError) as error:
        print(f"Image thumbnail unavailable: {error}")


def edit(queue, persist):
    if not queue.groups:
        print("No exact duplicate groups found.")
        return False
    print("Groups are sorted by removable bytes. Type help for review controls.")
    while True:
        index = queue.cursor
        group = queue.groups[index]
        recommended = suggestion(group, queue.rule, queue.preferred)
        selected = queue.choices.get(index)
        print(f"\nGroup {index + 1}/{len(queue.groups)} · {group[0].size:,} bytes per copy")
        for i, file in enumerate(group):
            labels = []
            if i == recommended:
                labels.append("suggested")
            if i == selected:
                labels.append("keeper")
            if protected(file, queue.preferred):
                labels.append("protected")
            suffix = f" [{', '.join(labels)}]" if labels else ""
            print(f"  {i + 1}. {file.path!r}{suffix}")
        command, _, value = input("Review [next/back, keep N, search TEXT, plan, finish, q] ").strip().partition(" ")
        if command == "q":
            return False
        if command == "finish":
            return True
        if command == "plan":
            actions.show(queue.plan())
        elif command in {"next", "", "back", "largest"}:
            step = -1 if command == "back" else 1
            queue.cursor = 0 if command == "largest" else max(0, min(index + step, len(queue.groups) - 1))
        elif command in {"keep", "accept", "skip"}:
            if command == "skip":
                queue.choices[index] = None
            else:
                keep = recommended if command == "accept" else int(value) - 1 if value.isdecimal() and len(value) < 8 else -1
                if keep not in allowed(queue, index):
                    print("Choose a listed keeper. Protected copies stay in place.")
                    continue
                queue.choices[index] = keep
        elif command == "goto" and value.isdecimal() and len(value) < 8 and 1 <= int(value) <= len(queue.groups):
            queue.cursor = int(value) - 1
        elif command == "search" and value:
            matches = [i for i, files in enumerate(queue.groups)
                       if any(value.casefold() in file.path.casefold() for file in files)]
            for i in matches:
                print(f"  Group {i + 1}: {queue.groups[i][0].path!r}")
            if matches:
                queue.cursor = next((i for i in matches if i > index), matches[0])
            else:
                print("No groups match.")
        elif command in {"preview", "open"}:
            numbers = value.split()
            if len(numbers) != 2 or not all(n.isdecimal() and len(n) < 8
                                            and 1 <= int(n) <= len(group) for n in numbers):
                print(f"Use {command} with two listed file numbers.")
                continue
            first, second = (group[int(n) - 1] for n in numbers)
            try:
                if command == "preview":
                    preview(first, second)
                else:
                    with opened(first), opened(second):
                        subprocess.run(["open", first.path, second.path], check=False)
            except OSError as error:
                print(f"Preview unavailable: {error}")
        else:
            print("keep N selects a keeper · accept uses the suggestion · skip leaves the group alone")
            print("goto N, largest, search TEXT · preview N N compares details and text · open N N opens both")
            print("plan displays all choices · finish reviews the batch · q exits")
        persist()
