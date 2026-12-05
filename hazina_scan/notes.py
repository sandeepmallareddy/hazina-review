"""One channel for what the readers have to say about their own trouble.

A reader that could not finish its job calls `add` with a fixed code. Nothing free-form
travels: a note holds the code, a count and, at most, an exception's type name, so no text
from git, the repository or an exception can leak through it. The sentence for each code is
fixed here, in plain words.

Inside `collecting()` the notes are gathered for the caller to show later. Outside it they
are printed to stderr as before. The collector is held in a `ContextVar`, so a thread that
should report into it must be started under `contextvars.copy_context().run`.
"""

from __future__ import annotations

import contextlib
import contextvars
import sys
import threading
from dataclasses import dataclass

PROBLEM = "problem"
INFO = "info"

# code -> (level, sentence). A sentence may hold `{count}` and `{kind}` and nothing else.
SENTENCES: dict[str, tuple[str, str]] = {
    "sourcing.blame_failed": (
        PROBLEM,
        "git did not answer a blame request, so line ages are partial.",
    ),
    "sourcing.git_failed": (
        PROBLEM,
        "git did not answer a history request, so some counts are missing.",
    ),
    "sourcing.blame_incomplete": (
        PROBLEM,
        "Blame did not reach every file, so line ages are not reported.",
    ),
    "sourcing.lines_incomplete": (
        PROBLEM,
        "The line count did not reach every file, so it is not reported.",
    ),
    "sourcing.too_many_commits": (
        PROBLEM,
        "The history is too long to read in full, so AI commits were not counted.",
    ),
    "authenticity.git_failed": (
        PROBLEM,
        "git did not answer {count} time(s), so some authenticity ratios are empty.",
    ),
    "authenticity.git_unavailable": (
        PROBLEM,
        "git could not be started ({kind}), so some authenticity ratios are empty.",
    ),
    "authenticity.too_many_paths": (
        PROBLEM,
        "The history names too many distinct files, so the ratios that read it are empty.",
    ),
    "authenticity.out_of_time": (
        PROBLEM,
        "A git step ran out of time, so some authenticity ratios are empty.",
    ),
    "authenticity.files_out_of_time": (
        PROBLEM,
        "Reading source files ran out of time, so file counts are empty.",
    ),
    "authenticity.sampled": (INFO, "There are {count} source files, so an even sample was read."),
    "objects.stopped": (
        PROBLEM,
        "The pass over stored objects stopped early, so no object counts are reported.",
    ),
    "objects.scan_capped": (
        INFO,
        "{count} text file(s) were over 64 MB, so only their first 64 MB were scanned for secrets.",
    ),
    "extended.reader_failed": (
        PROBLEM,
        "An extra reader failed ({kind}), so its fields stay empty.",
    ),
}


@dataclass(frozen=True)
class Note:
    code: str
    level: str
    count: int
    kind: str | None
    sentence: str


class Collector:
    """Notes gathered during one run. Safe to add to from several threads."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._counts: dict[tuple[str, str | None], int] = {}

    def add(self, code: str, count: int = 1, kind: str | None = None) -> None:
        if code not in SENTENCES:
            raise KeyError(code)
        with self._lock:
            key = (code, kind)
            self._counts[key] = self._counts.get(key, 0) + count

    def items(self) -> list[Note]:
        with self._lock:
            counts = dict(self._counts)
        return [_note(code, count, kind) for (code, kind), count in counts.items()]


def _note(code: str, count: int, kind: str | None) -> Note:
    level, text = SENTENCES[code]
    return Note(code, level, count, kind, text.format(count=count, kind=kind))


_current: contextvars.ContextVar[Collector | None] = contextvars.ContextVar("notes", default=None)


@contextlib.contextmanager
def collecting(into: Collector | None = None):
    """Make `into` (or a new collector) the current one for this context."""
    collector = into if into is not None else Collector()
    token = _current.set(collector)
    try:
        yield collector
    finally:
        _current.reset(token)


def add(code: str, count: int = 1, kind: str | None = None) -> None:
    """Record a note; with no collector, print its sentence to stderr."""
    collector = _current.get()
    if collector is not None:
        collector.add(code, count, kind)
        return
    if code not in SENTENCES:
        raise KeyError(code)
    note = _note(code, count, kind)
    print(f"{code.split('.')[0]}: {note.sentence}", file=sys.stderr, flush=True)
