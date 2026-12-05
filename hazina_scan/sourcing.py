"""Sourcing signals: where the code and its history came from, as counts.

Everything is read from the checkout and from `HEAD`'s history, with no network call, and
only numbers and flags leave: no path, name, subject or file text. A value that could not be
measured is `None`, never `0` -- a failed or timed-out git call, a shallow clone, an
oversized history and a spent budget all mean "unknown". One budget covers the whole block.

- AI commits: a commit counts when a co-author trailer, or its author or committer, is an
  AI tool's own identity (its address, its agent account, or a product name used as the
  name). A tool that leaves no such mark is invisible, so the count is a floor.
- Merged pull requests: distinct numbers found in first-parent merge and squash subjects,
  and in GitLab merge bodies. A fast-forward merge leaves nothing to find.
- Lines since 2025-02: blame (`-w`) dates each non-empty first-party line. The date says
  when the line was last changed, not who wrote it.
  Shallow clones and single-commit snapshots date every line to one commit, so they are not
  measured, and a count is given only when blame reached every file.
- Seeded database: data files in seed-like folders or names, plus the seed scripts a few
  frameworks look for by name. Test, fixture and migration paths are left out.
- Makeup: non-empty source lines in three classes (third-party, generated, everything
  else), reported only if the walk read every file.
- History shape: shallow or single-commit checkout, which is what "full history" turns on.
"""

from __future__ import annotations

import re
import time
from collections import Counter
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any

from . import env, notes, tree, vocab
from .ai_identities import is_ai

AI_ERA_START = datetime(2025, 2, 1, tzinfo=UTC)
LANE_SECONDS = 300
BLAME_FILE_SECONDS = 30
GIT_SECONDS = 120
MAX_BLAME_BYTES = 1_000_000
MAX_COMMITS = 200_000

_PR_SUBJECT = (
    re.compile(r"^Merge pull request #(\d+)"),
    re.compile(r"^Merged in .*\(pull request #(\d+)\)"),
)
_PR_SQUASH = re.compile(r"\(#(\d+)\)\s*$")
_GITHUB_COMMITTER = "noreply@github.com"
_PR_MERGE_BODY = re.compile(r"See merge request [\w./-]*!(\d+)")

# The extensions the block reads: the shared source list, widened by a few older languages
# and the Visual Basic 6 header kinds.
_CODE_SUFFIXES = frozenset(
    vocab.SOURCE_SUFFIXES
    | {".cbl", ".cob", ".cpy", ".f", ".for", ".f77", ".f95", ".f03", ".f08"}
    | {".lisp", ".lsp", ".lean", ".bas"}
    | vocab.VB6_HEADER_EXTENSIONS
)
# Folders holding other people's code or build output. Deliberately narrow: `env`, `build`,
# `out` and `external` are often real first-party source, and skipping them would make a
# "complete" blame undercount.
_SKIP_SEGMENTS = frozenset({
    ".git", "node_modules", "vendor", "vendored", "third_party", "thirdparty", "third-party",
    "bower_components", "pods", ".venv", "venv", "site-packages", "dist", ".next", ".nuxt",
    "__pycache__", ".tox", ".gradle", ".mypy_cache",
})  # fmt: skip
_THIRD_PARTY_SEGMENTS = frozenset({
    "node_modules", "vendor", "vendored", "third_party", "thirdparty", "third-party",
    "bower_components", "pods", "carthage", "site-packages", ".venv", "venv",
})  # fmt: skip
_GENERATED_SEGMENTS = frozenset({
    "dist", ".next", ".nuxt", ".output", "generated", "__generated__",
})  # fmt: skip
_MINIFIED = (".min.js", ".min.mjs", ".min.cjs")
_NOT_SEED_SEGMENTS = frozenset({
    "test", "tests", "spec", "specs", "__tests__", "testdata", "testing", "e2e", "cypress",
    "playwright", "mocks", "__mocks__", "fixtures", "migrations", "migrate",
})  # fmt: skip

_SEED_DATA = r"\.(sql|sql\.gz|json|ya?ml|csv)$"
_SEED_PATH = re.compile(
    r"(^|/)(seeds?|seeders?|seed[-_]?data|sample[-_]?data|demo[-_]?data)/[^/]+" + _SEED_DATA
    + r"|(^|/)(seeds?|seed[-_]?data|sample[-_]?data|demo[-_]?data)[^/]*" + _SEED_DATA
    + r"|(^|/)prisma/seed\.(ts|js|mjs|cjs)$"
    r"|(^|/)db/seeds\.rb$|(^|/)db/seeds/[^/]+\.rb$"
    r"|(^|/)database/seeders/[^/]+\.php$"
    r"|(^|/)seeds/[^/]+\.(js|ts|mjs|cjs)$"
    r"|(^|/)management/commands/seed[^/]*\.py$",
    re.IGNORECASE,
)  # fmt: skip


class _Git:
    """Git reads for one repository, all inside the block's own time allowance.

    `env.run_git` answers an empty string for a failure, so `None` here means "empty or
    failed": a caller whose command can legitimately print nothing says so itself.
    """

    def __init__(self, repo: Path, budget: float) -> None:
        self.repo = repo
        self.deadline = time.monotonic() + max(0.0, budget)

    def left(self) -> float:
        return self.deadline - time.monotonic()

    def __call__(self, *args: str, cap: float = GIT_SECONDS, quiet: bool = False) -> str | None:
        """git's output, or None when it printed nothing. `quiet` leaves the note to the
        caller, for a command whose empty output can be a right answer."""
        left = self.left()
        if left <= 0:
            return None
        out = env.run_git(self.repo, *args, timeout=min(cap, left))
        if not out:
            if quiet:
                return None
            notes.add("sourcing.blame_failed" if args[0] == "blame" else "sourcing.git_failed")
            return None
        return out


def _segments(rel: str) -> set[str]:
    return {part.lower() for part in rel.split("/")[:-1]}


def _tracked(git: _Git, known_history: bool) -> list[str] | None:
    raw = git("ls-files", "-z", quiet=True)
    if raw is None:
        # An empty index is a real answer only if git could read the history and the time
        # was not what ran out; otherwise the empty text was a timeout.
        if known_history and git.left() > 0:
            return []
        notes.add("sourcing.git_failed")
        return None
    return sorted(p for p in raw.split("\0") if p)


def _shape(git: _Git) -> tuple[bool | None, int | None]:
    raw = git("rev-parse", "--is-shallow-repository")
    shallow = None if raw is None else raw.strip() == "true"
    count = (git("rev-list", "--count", "HEAD") or "").strip()
    return shallow, int(count) if count.isdigit() else None


def history_shape(shallow: bool | None, commits: int | None) -> dict[str, Any]:
    return {
        "history_shallow": shallow,
        "history_single_commit": None if commits is None else commits == 1,
    }


_NO_AI = {
    "ai_authored_commit_count": None,
    "ai_authored_commit_share": None,
    "ai_coauthored_commit_count": None,
    "ai_agent_commit_count": None,
}


def ai_authored_commits(git: _Git, shallow: bool | None, commits: int | None) -> dict[str, Any]:
    """Count commits on HEAD marked by an AI identity. Only identities and co-author trailer
    values are read, never the message. A shallow clone or an oversized history would give
    a share of a partial list, so those are not measured."""
    if shallow is not False or not commits:
        return dict(_NO_AI)
    if commits > MAX_COMMITS:
        notes.add("sourcing.too_many_commits")
        return dict(_NO_AI)
    raw = git(
        "log",
        "--format=%an <%ae>%x1f%cn <%ce>%x1f"
        "%(trailers:key=Co-authored-by,valueonly,separator=%x1d)%x1e",
        "HEAD",
    )
    if raw is None:
        return dict(_NO_AI)
    coauthored = agent = either = 0
    for record in raw.split("\x1e"):
        fields = record.strip("\n").split("\x1f")
        if len(fields) < 3:
            continue
        by_trailer = any(is_ai(v) for v in fields[2].split("\x1d") if v.strip())
        by_account = is_ai(fields[0]) or is_ai(fields[1])
        coauthored += by_trailer
        agent += by_account
        either += by_trailer or by_account
    return {
        "ai_authored_commit_count": either,
        "ai_authored_commit_share": round(either / commits, 4),
        "ai_coauthored_commit_count": coauthored,
        "ai_agent_commit_count": agent,
    }


def merged_pull_requests(git: _Git, shallow: bool | None, commits: int | None) -> int | None:
    """Distinct pull-request numbers named by merge and squash subjects on the first parent."""
    if shallow is not False or commits is None or commits > MAX_COMMITS:
        return None
    raw = git("log", "--first-parent", "--format=%s%x1f%ce%x1e", "HEAD")
    bodies = git("log", "--first-parent", "--merges", "--format=%b%x1e", "HEAD", quiet=True)
    if bodies is None:
        if git("rev-list", "--first-parent", "--merges", "--count", "HEAD") == "0\n":
            bodies = ""  # no merge commits at all: the empty answer is the right one
        else:
            notes.add("sourcing.git_failed")
    if raw is None or bodies is None:
        return None
    numbers: set[str] = set()
    for record in raw.split("\x1e"):
        subject, _, committer = record.strip("\n").partition("\x1f")
        for pattern in _PR_SUBJECT:
            numbers.update(pattern.findall(subject))
        if committer.strip().lower() == _GITHUB_COMMITTER:
            numbers.update(_PR_SQUASH.findall(subject))
    for body in bodies.split("\x1e"):
        numbers.update(_PR_MERGE_BODY.findall(body))
    return len(numbers)


def _day(stamp: int) -> date:
    try:
        return datetime.fromtimestamp(stamp, UTC).date()
    except (OverflowError, OSError, ValueError):
        return date(1970, 1, 1)


def _blame_file(git: _Git, repo: Path, rel: str) -> Counter[date] | None:
    # An empty file has no lines to date: blame would print nothing and read as a failure.
    try:
        if (repo / rel).stat().st_size == 0:
            return Counter()
    except OSError:
        return None
    # `HEAD` is named so blame never compares the working tree; `--no-textconv` keeps a
    # repository's own converter from starting. No `-M`, `-C` or ignore-revs file: the line dates
    # must stay what plain `git blame -w` gives: that is how these fields are defined.
    raw = git(
        "blame", "--line-porcelain", "-w", "--no-textconv", "HEAD", "--", rel,
        cap=BLAME_FILE_SECONDS,
    )  # fmt: skip
    if raw is None:
        return None
    days: Counter[date] = Counter()
    written = 0
    for line in raw.splitlines():
        if line.startswith("author-time "):
            value = line[len("author-time ") :].strip()
            written = int(value) if value.isdigit() else 0
        elif line.startswith("\t") and line[1:].strip():
            days[_day(written)] += 1
    return days


def blame_line_dates(repo: Path, files: list[str], budget: float) -> tuple[Counter[date], bool]:
    """Non-empty lines of `files` at HEAD, counted by the UTC day they were written, and
    whether blame reached every file within `budget` seconds. When it did not, the counter
    holds only what was reached and must not be reported as a total."""
    git = _Git(Path(repo), budget)
    days: Counter[date] = Counter()
    for rel in files:
        counts = _blame_file(git, git.repo, rel)
        if counts is None:
            notes.add("sourcing.blame_incomplete")
            return days, False
        days.update(counts)
    return days, True


_NO_AGE = {
    "loc_blamed": None,
    "loc_written_since_2025_02": None,
    "loc_written_since_2025_02_share": None,
    "loc_age_complete": False,
}
_NO_MAKEUP = {"loc_first_party": None, "loc_third_party": None, "loc_generated": None}


def _non_empty_lines(path: Path) -> int | None:
    try:
        with path.open("rb") as handle:
            return sum(1 for line in handle if line.strip())
    except OSError:
        return None


def _makeup_key(rel: str, path: Path) -> str:
    segments = _segments(rel)
    if segments & _THIRD_PARTY_SEGMENTS:
        return "loc_third_party"
    if segments & _GENERATED_SEGMENTS or rel.lower().endswith(_MINIFIED) or tree.is_generated(path):
        return "loc_generated"
    return "loc_first_party"


def _read_files(git: _Git, tracked: list[str] | None) -> tuple[dict[str, Any], list[str], bool]:
    """One walk over the tracked source: the makeup counts, and the first-party files blame
    should date, and whether the walk reached every file. Each file is opened once, so the
    two answers share that read."""
    counts = {"loc_first_party": 0, "loc_third_party": 0, "loc_generated": 0}
    blameable: list[str] = []
    if tracked is None:
        return dict(_NO_MAKEUP), blameable, False
    complete = True
    for rel in tracked:
        suffix = Path(rel).suffix.lower()
        if suffix not in _CODE_SUFFIXES:
            continue
        if git.left() <= 0:
            notes.add("sourcing.lines_incomplete")
            return dict(_NO_MAKEUP), blameable, False
        path = git.repo / rel
        if path.is_symlink() or not path.is_file():
            continue
        if suffix in vocab.VB6_HEADER_EXTENSIONS and not tree.is_vb6_source(path):
            continue
        key = _makeup_key(rel, path)
        lines = _non_empty_lines(path)
        if lines is None:
            complete = False
        else:
            counts[key] += lines
        if key != "loc_first_party" or _segments(rel) & _SKIP_SEGMENTS or tree.is_test_file(rel):
            continue
        try:
            if path.stat().st_size > MAX_BLAME_BYTES:
                continue
        except OSError:
            continue
        blameable.append(rel)
    return (counts if complete else dict(_NO_MAKEUP)), blameable, True


def seeded_database(tracked: list[str] | None) -> dict[str, Any]:
    """Count the files shipped to load into the repository's own database."""
    if tracked is None:
        return {"seeded_database": None, "seed_file_count": None}
    count = sum(
        1
        for rel in tracked
        if not (_segments(rel) & (_NOT_SEED_SEGMENTS | _SKIP_SEGMENTS)) and _SEED_PATH.search(rel)
    )
    return {"seeded_database": count > 0, "seed_file_count": count}


def _age_fields(days: Counter[date], complete: bool) -> dict[str, Any]:
    if not complete:
        return dict(_NO_AGE)
    cutoff = AI_ERA_START.date()
    blamed = sum(days.values())
    recent = sum(n for day, n in days.items() if day >= cutoff)
    return {
        "loc_blamed": blamed,
        "loc_written_since_2025_02": recent,
        "loc_written_since_2025_02_share": round(recent / blamed, 4) if blamed else None,
        "loc_age_complete": True,
    }


def collect(repo: Path, budget: float = LANE_SECONDS) -> dict[str, Any]:
    """Every sourcing signal inside `budget` seconds, plus two private keys for the caller.

    `_line_dates` and `_line_dates_complete` carry the blame pass for a reader that wants the
    dates themselves; the orchestrator removes both before anything is written out.
    """
    git = _Git(Path(repo), budget)
    shallow, commits = _shape(git)
    tracked = _tracked(git, shallow is not None)
    out: dict[str, Any] = {}
    out.update(history_shape(shallow, commits))
    out.update(ai_authored_commits(git, shallow, commits))
    out["pr_merged_count"] = merged_pull_requests(git, shallow, commits)
    makeup, blameable, reached = _read_files(git, tracked)
    out.update(makeup)
    days: Counter[date] = Counter()
    complete = False
    if shallow is False and (commits or 0) >= 2 and tracked is not None and reached:
        days, complete = blame_line_dates(git.repo, blameable, max(0.0, git.left()))
    out.update(_age_fields(days, complete))
    out.update(seeded_database(tracked))
    out["_line_dates"] = days if complete else Counter()
    out["_line_dates_complete"] = complete
    return out
