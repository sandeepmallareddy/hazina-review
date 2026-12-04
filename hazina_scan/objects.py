"""One pass over every blob in the history of `HEAD`: secrets and binary weight.

Two of our own signals, so there is nothing to match against; the rules are the ones below.

- Sizes come from one `cat-file --batch-check` over the whole object store, narrowed to the
  blobs reachable from `HEAD`. Contents come from one `cat-file --batch` that is fed those
  blob ids, so each distinct blob is read once however many commits carry it.
- A blob is binary when a NUL turns up in its first 8,000 bytes. Binary blobs and blobs over
  1 MB are measured and never pattern-scanned; a large blob is read only as far as its first
  8,000 bytes and the rest is discarded as it streams past, so one blob is held at a time.
- A finding is one pattern match. `secret_findings_history` sums every match in each unique
  reachable blob (a blob is read once however many commits carry it); `secret_findings_head`
  sums the same over the blobs in `HEAD`'s tree; `secret_blobs_history` counts the blobs
  with at least one match. Only numbers leave this module: no match text is kept, logged or
  written, and the blob is dropped as soon as it has been matched.
- Anything that stops the pass part way gives `None` for every count, never a partial one.
  The reason is "budget" when our own allowance ran out, and "git_failed" when git itself
  failed or gave a truncated answer.
"""

from __future__ import annotations

import os
import re
import subprocess
import threading
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from . import env, notes

SCAN_LIMIT = 1_000_000
BINARY_SNIFF = 8_000
CHECK_EVERY = 500
GIT_SECONDS = 600
_CHUNK = 65_536
_FEED_CHUNK = 500

_KEYS = (
    "secret_findings_head",
    "secret_findings_history",
    "secret_blobs_history",
    "binary_blobs_history",
    "binary_bytes_history",
    "binary_bytes_head",
    "largest_blob_bytes",
)

_EDGE_BEFORE = rb"(?<![A-Za-z0-9])"
_EDGE_AFTER = rb"(?![A-Za-z0-9])"


def _bounded(body: bytes) -> re.Pattern[bytes]:
    """A token must stand alone: one inside a longer alphanumeric run is not a match."""
    return re.compile(_EDGE_BEFORE + body + _EDGE_AFTER)


SECRET_PATTERNS: tuple[re.Pattern[bytes], ...] = (
    _bounded(rb"AKIA[0-9A-Z]{16}"),
    re.compile(rb"-----BEGIN (?:RSA |EC |OPENSSH |DSA |PGP )?" + b"PRIV" + b"ATE KEY-----"),
    _bounded(rb"gh[pousr]_[A-Za-z0-9]{36,}"),
    _bounded(rb"xox[abprs]-[A-Za-z0-9-]{10,}"),
    _bounded(rb"sk_" + b"live_[A-Za-z0-9]{24,}"),
    _bounded(rb"AIza[0-9A-Za-z_-]{35}"),
    _bounded(rb"eyJ[A-Za-z0-9_-]{10,}\.eyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}"),
)


#: For each pattern above, in order, the literals one of which any match must contain. A blob
#: holding none of them cannot match, so the pattern is skipped without a scan: a plain
#: substring search is far cheaper than a regex that starts a lookbehind at every byte.
_ANCHORS: tuple[tuple[bytes, ...], ...] = (
    (b"AKIA",),
    (b"PRIV" + b"ATE KEY-----",),
    (b"ghp_", b"gho_", b"ghu_", b"ghs_", b"ghr_"),
    (b"xox",),
    (b"sk_" + b"live_",),
    (b"AIza",),
    (b"eyJ",),
)


def count_secrets(content: bytes) -> int:
    """How many secret-shaped tokens `content` holds, running only the patterns that can match."""
    total = 0
    for pattern, anchors in zip(SECRET_PATTERNS, _ANCHORS, strict=True):
        if any(anchor in content for anchor in anchors):
            total += len(pattern.findall(content))
    return total


def _empty(reason: str) -> dict[str, Any]:
    out: dict[str, Any] = dict.fromkeys(_KEYS)
    out["objects_complete"] = False
    out["objects_reason"] = reason
    return out


def unmeasured(reason: str) -> dict[str, Any]:
    """The all-null answer for a pass that did not run, with the reason it did not."""
    return _empty(reason)


class _Stop(Exception):
    """The pass cannot finish. `reason` is "budget" (our allowance) or "git_failed"."""

    def __init__(self, reason: str = "git_failed") -> None:
        super().__init__(reason)
        self.reason = reason


class _Clock:
    def __init__(self, budget: float) -> None:
        self._end = time.monotonic() + max(0.0, budget)

    def left(self) -> float:
        return self._end - time.monotonic()


def _limit(clock: _Clock) -> float:
    limit = min(float(GIT_SECONDS), clock.left())
    ceiling = env.git_ceiling_seconds()
    if ceiling is not None:
        limit = min(limit, float(ceiling))
    if limit <= 0:
        raise _Stop("budget")
    return limit


@contextmanager
def _stream(repo: Path, clock: _Clock, *args: str, feed: bool = False):
    """A long-running git child, killed when the allowance runs out and always reaped.

    Built from `env.git_argv`, so the repository's program-starting settings are off. Its
    stderr is discarded. Yields `(proc, timed_out)`.
    """
    limit = _limit(clock)
    timed_out = threading.Event()
    try:
        proc = subprocess.Popen(
            env.git_argv(repo, *args),
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            stdin=subprocess.PIPE if feed else subprocess.DEVNULL,
            env=env.build_env(passthrough=("HOME", "USERPROFILE")),
            shell=False,
            start_new_session=os.name == "posix",
        )
    except OSError:
        raise _Stop("git_failed") from None

    def stop() -> None:
        timed_out.set()
        proc.kill()

    timer = threading.Timer(limit, stop)
    timer.start()
    try:
        with proc:
            try:
                yield proc, timed_out
            except _Stop:
                # a read cut short by our own timer is a spent allowance, not a git failure
                if timed_out.is_set():
                    raise _Stop("budget") from None
                raise
            if proc.poll() is None:
                proc.wait()
    finally:
        timer.cancel()
        if proc.poll() is None:
            proc.kill()
            proc.wait()
    if timed_out.is_set():
        raise _Stop("budget")
    if proc.returncode != 0:
        raise _Stop("git_failed")


def _reachable_ids(repo: Path, clock: _Clock) -> set[bytes]:
    found: set[bytes] = set()
    with _stream(repo, clock, "rev-list", "--objects", "HEAD") as (proc, _):
        for line in proc.stdout:
            found.add(line.split(b" ", 1)[0].strip())
    return found


def _reachable_blob_sizes(repo: Path, clock: _Clock, reachable: set[bytes]) -> dict[bytes, int]:
    sizes: dict[bytes, int] = {}
    fmt = "--batch-check=%(objectname) %(objecttype) %(objectsize)"
    with _stream(repo, clock, "cat-file", "--batch-all-objects", fmt, "--unordered") as (proc, _):
        for count, line in enumerate(proc.stdout, 1):
            if count % CHECK_EVERY == 0 and clock.left() <= 0:
                raise _Stop("budget")
            parts = line.split()
            if len(parts) == 3 and parts[1] == b"blob" and parts[0] in reachable:
                sizes[parts[0]] = int(parts[2])
    return sizes


def _head_blob_ids(repo: Path, clock: _Clock) -> set[bytes]:
    found: set[bytes] = set()
    with _stream(repo, clock, "ls-tree", "-r", "-z", "HEAD") as (proc, _):
        for entry in proc.stdout.read().split(b"\0"):
            meta = entry.split(b"\t", 1)[0].split()
            if len(meta) == 3 and meta[1] == b"blob":
                found.add(meta[2])
    return found


def _feed(stdin, ids: list[bytes]) -> None:
    """Write the blob ids on a thread of their own, so a full pipe each way cannot deadlock."""
    try:
        for start in range(0, len(ids), _FEED_CHUNK):
            stdin.write(b"".join(oid + b"\n" for oid in ids[start : start + _FEED_CHUNK]))
        stdin.close()
    except (OSError, ValueError):
        pass


def _skip(stream, count: int) -> None:
    while count > 0:
        chunk = stream.read(min(_CHUNK, count))
        if not chunk:
            raise _Stop
        count -= len(chunk)


def _read_blobs(repo: Path, clock: _Clock, sizes: dict[bytes, int], head: set[bytes]):
    ids = list(sizes)
    tally = dict.fromkeys(_KEYS[:6], 0)
    with _stream(repo, clock, "cat-file", "--batch", feed=True) as (proc, _):
        feeder = threading.Thread(target=_feed, args=(proc.stdin, ids), daemon=True)
        feeder.start()
        try:
            for count, oid in enumerate(ids, 1):
                if count % CHECK_EVERY == 0 and clock.left() <= 0:
                    raise _Stop("budget")
                header = proc.stdout.readline().split()
                if len(header) != 3 or header[0] != oid:
                    raise _Stop
                size = int(header[2])
                if size > SCAN_LIMIT:
                    sniff = proc.stdout.read(BINARY_SNIFF)
                    _skip(proc.stdout, size - len(sniff) + 1)
                    content = sniff
                else:
                    content = proc.stdout.read(size + 1)[:size]
                if len(content) < min(size, BINARY_SNIFF):
                    raise _Stop
                if b"\0" in content[:BINARY_SNIFF]:
                    tally["binary_blobs_history"] += 1
                    tally["binary_bytes_history"] += size
                    if oid in head:
                        tally["binary_bytes_head"] += size
                elif size <= SCAN_LIMIT:
                    found = count_secrets(content)
                    if found:
                        tally["secret_blobs_history"] += 1
                        tally["secret_findings_history"] += found
                        if oid in head:
                            tally["secret_findings_head"] += found
                del content
        except BaseException:
            proc.kill()
            raise
        finally:
            feeder.join(timeout=5)
    return tally


def _is_partial_clone(repo: Path) -> bool:
    """A clone that fetches objects on demand: reading every blob would download them all."""
    if env.run_git(repo, "config", "--get", "extensions.partialClone", timeout=30).strip():
        return True
    promisors = env.run_git(repo, "config", "--get-regexp", r"^remote\..*\.promisor$", timeout=30)
    return any(line.split()[-1:] == ["true"] for line in promisors.splitlines())


def collect(repo: Path, budget: float) -> dict[str, Any]:
    """Secret and binary-weight counts across the history of `HEAD`, inside `budget` seconds."""
    repo = Path(repo)
    if budget <= 0:
        return _empty("budget")
    clock = _Clock(budget)
    if _is_partial_clone(repo):
        return _empty("partial_clone")
    shallow = env.run_git(repo, "rev-parse", "--is-shallow-repository", timeout=30).strip()
    if shallow not in ("true", "false") or not env.run_git(
        repo, "rev-parse", "--verify", "-q", "HEAD", timeout=30
    ):
        return _empty("not_a_repo")
    if shallow == "true":
        return _empty("shallow")
    try:
        reachable = _reachable_ids(repo, clock)
        sizes = _reachable_blob_sizes(repo, clock, reachable)
        del reachable
        head = _head_blob_ids(repo, clock)
        tally = _read_blobs(repo, clock, sizes, head)
    except _Stop as stop:
        notes.add("objects.stopped")
        return _empty(stop.reason)
    tally["largest_blob_bytes"] = max(sizes.values(), default=0)
    return {**tally, "objects_complete": True, "objects_reason": None}
