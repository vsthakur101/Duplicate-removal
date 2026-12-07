"""Local fingerprint reuse and scan progress."""

import os
import sqlite3
import sys
from contextlib import contextmanager

from .scan import digest, opened


@contextmanager
def cache(state, enabled):
    if not enabled:
        yield digest
        return
    database = None
    try:
        state.mkdir(mode=0o700, parents=True, exist_ok=True)
        path = state / "fingerprints.sqlite3"
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_NOFOLLOW, 0o600)
        os.close(fd)
        database = sqlite3.connect(path, timeout=0.2)
        database.execute("""CREATE TABLE IF NOT EXISTS sha256_v1
            (path BLOB PRIMARY KEY, stamp TEXT NOT NULL, hash BLOB NOT NULL)""")
    except (OSError, sqlite3.Error) as error:
        if database is not None:
            database.close()
        print(f"Cache unavailable: {error}", file=sys.stderr)
        yield digest
        return

    pending = 0

    def fingerprint(file):
        nonlocal pending
        key = os.fsencode(file.path)
        stamp = f"{file.device}:{file.inode}:{file.size}:{file.modified}:{file.changed}"
        try:
            row = database.execute("SELECT hash FROM sha256_v1 WHERE path = ? AND stamp = ?",
                                   (key, stamp)).fetchone()
        except sqlite3.Error:
            row = None
        if row and isinstance(row[0], bytes) and len(row[0]) == 32:
            with opened(file):
                return row[0]
        value = digest(file)
        try:
            database.execute("INSERT OR REPLACE INTO sha256_v1 VALUES (?, ?, ?)", (key, stamp, value))
            pending += 1
            if pending >= 128:
                database.commit()
                pending = 0
        except sqlite3.Error:
            pass
        return value

    try:
        yield fingerprint
    finally:
        try:
            database.commit()
        except sqlite3.Error:
            pass
        database.close()


class Progress:
    def __init__(self, enabled):
        self.enabled = enabled
        self.previous = None

    def __call__(self, phase, count, total=None):
        if self.enabled and (phase != self.previous or count % 100 == 0 or count == total):
            amount = f"{count:,}" if total is None else f"{count:,}/{total:,}"
            print(f"{phase} {amount}", file=sys.stderr, flush=True)
            self.previous = phase

    def collect(self, files):
        result = []
        for file in files:
            result.append(file)
            self("Discovered files", len(result))
        self("Discovered files", len(result), len(result))
        return result
