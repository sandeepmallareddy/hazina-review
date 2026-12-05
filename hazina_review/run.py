"""One run, start to finish: step 1's documents, with what the review found added to them.

Nothing is measured twice and nothing is written twice. The deterministic measurement, the
three files, the folder names and the zip writer are all step 1's, called as they stand. What
this module adds sits between them: a scratch copy of the repository and history, two
concurrent provider turns, and their shareable measurements. Each repository's folder, named
after its own directory, holds exactly the four files, and the zip holds those folders.

The two halves of `measurement.json` each pass their own boundary before they meet. Step 1's
comes back from `orchestrator.measure` already declared, scrubbed and audited; the `material`
block goes through `emit.material_block`. They are joined here, after both, because step 1's
schema has no business knowing this block exists and would rightly refuse it.
"""

from __future__ import annotations

import concurrent.futures as cf
import contextlib
import json
import os
import signal
import stat
import sys
import tempfile
import threading
import time
from datetime import UTC, datetime
from pathlib import Path

from hazina_review import __version__, brief, emit, record, snapshot, support
from hazina_review.lanes import census, mining
from hazina_review.providers.registry import (
    DEFAULT_MODELS,
    ProviderNotIsolated,
    ProviderUnavailable,
    isolation_flags,
    resolve,
)
from hazina_scan import cli as scan
from hazina_scan import env, fileguard, notes, orchestrator

#: This tool's own output directory and archive. The bundled scanner's command line writes
#: `hazina-out` and `hazina-out.zip`; sharing either would let one run remove or overwrite
#: the other's.
DEFAULT_OUT = "hazina-review-out"
ZIP_NAME = "hazina-review-out.zip"

#: The `measurer_version` in every file a review writes: this tool and its version, never the
#: bundled scanner's.
MEASURER_VERSION = f"hazina-review@{__version__}"


class Refused(ValueError):
    """The run cannot start as asked, and the message is the whole of why."""


class ZipFailed(Exception):
    """The zip could not be written. The four files of every repository are already on disk;
    the cause is `__cause__`."""


#: The files a review writes into each repository's folder, and packs into the zip.
OUTPUT_FILES = (*scan.OUTPUT_FILES, "codebase_repo_mining.json")


def _selected(repos: list[Path], out_dir: Path) -> tuple[list[Path], list[str]]:
    """The repositories as step 1 would select them, and the folder each one writes to."""
    chosen: list[Path] = []
    for raw in repos:
        path = Path(raw).expanduser().resolve()
        if not scan.is_git_repo(path):
            raise Refused(f"not a git repository: {path}")
        chosen.append(path)
    chosen = list(dict.fromkeys(chosen))
    names = scan.output_names(chosen)
    _safe_to_write(out_dir, chosen, names)
    return chosen, names


def _safe_to_write(out_dir: Path, chosen: list[Path], names: list[str]) -> None:
    """Raise `Refused` when writing these folders would go through a link or into a
    repository being reviewed."""
    blocker = scan._repo_containing(out_dir, chosen)
    if blocker is None:
        # Before the clash check, which resolves each folder: a link waiting at a folder is
        # named as a link, with what to do about it.
        unsafe = scan.unsafe_output(
            out_dir, names, OUTPUT_FILES, local_index=False, zip_name=ZIP_NAME
        )
        if unsafe is not None:
            raise Refused(unsafe)
        blocker = scan.out_name_clash(out_dir, chosen, names)
    if blocker is not None:
        raise Refused(
            f"--out would write inside the repository being reviewed, {blocker}. Choose a "
            f"directory outside it, for example --out {blocker.parent / DEFAULT_OUT}"
        )


#: What an earlier version of this tool left in an output directory, and why each is removed:
#: the local index beside the folders, and the raw answers inside each folder.
OLD_LOCAL_FILES = (
    ("INDEX.local.txt", "the local index from an earlier run"),
    ("DETAIL.local.md", "raw findings from an earlier run"),
)

#: The first line of the local index an earlier version (0.1.0) wrote, byte for byte, so it
#: names the tool that version's writer belonged to. Earlier versions of the bundled scanner
#: wrote the same line: the line alone does not say which tool wrote the file, and the folders
#: the index names are what settle it. This one line is the export guard's only exception to
#: the former tool name; a file already on a client's disk
#: cannot be recognised by any other text.
OLD_INDEX_FIRST_LINE = (
    "# hazina-scan index -- LOCAL ONLY. This file is not included in hazina-out.zip."
)

#: What an earlier version's folder held beside its raw findings. A folder without these is
#: not one this tool wrote, whatever else is in it.
OLD_FOLDER_FILES = ("measurement.json", "codebase_repos.json")

#: The most of an old index that is read to judge it. The index is one short line per folder.
_INDEX_READ_LIMIT = 1 << 20


def _regular(path: Path) -> bool:
    """A regular file at `path` itself, never what a link there points at."""
    try:
        return stat.S_ISREG(os.lstat(path).st_mode)
    except OSError:
        return False


def _earlier_review_folder(folder: Path) -> bool:
    """Does `folder` hold this tool's output files from an earlier run?"""
    return all(_regular(folder / name) for name in OLD_FOLDER_FILES)


def _earlier_review_index(out_dir: Path, index: Path) -> bool:
    """Is `index` the local index an earlier version of this tool wrote?

    Its first line is the one that version wrote, and every folder it names that is still
    there is an earlier review's folder with its raw findings in it, and at least one is.
    The bundled scanner wrote the same first line, and its folders never hold raw findings.
    """
    try:
        with fileguard.open_binary(index, None) as handle:
            text = handle.read(_INDEX_READ_LIMIT).decode("utf-8")
    except (OSError, ValueError):
        return False
    lines = text.splitlines()
    if not lines or lines[0] != OLD_INDEX_FIRST_LINE:
        return False
    detail = OLD_LOCAL_FILES[1][0]
    named = 0
    for line in lines[1:]:
        if not line or line.startswith("#"):
            continue
        name = line.split("\t", 1)[0]
        if name in ("", ".", "..") or "/" in name or "\\" in name:
            return False
        folder = out_dir / name
        if not os.path.lexists(folder):
            continue
        if not (
            fileguard.is_directory(folder, None)
            and _earlier_review_folder(folder)
            and _regular(folder / detail)
        ):
            return False
        named += 1
    return named > 0


def _old_local_files(out_dir: Path) -> tuple[list[tuple[Path, str]], list[Path]]:
    """The earlier version's local files in `out_dir`, each with why it goes; and the files
    by those names that are left, because nothing says this tool wrote them.

    Only `INDEX.local.txt` directly in `out_dir` and `DETAIL.local.md` directly in one of its
    folders, and only a regular file at that name. A detail file goes only from a folder that
    also holds this tool's output files from an earlier run; the index goes only when it is
    the one an earlier version wrote (`_earlier_review_index`). A linked folder is never
    entered. A link at either name is refused, as a link at any output path is, and before
    anything is removed: deleting it would destroy something that was put there on purpose,
    and leaving it would keep what it points at beside the results.
    """
    (index, index_why), (detail, detail_why) = OLD_LOCAL_FILES
    candidates = [(out_dir / index, index_why)]
    try:
        with os.scandir(out_dir) as listing:
            folders = sorted(e.path for e in listing if e.is_dir(follow_symlinks=False))
    except (FileNotFoundError, NotADirectoryError):
        return [], []
    candidates += [(Path(folder) / detail, detail_why) for folder in folders]
    regular = []
    for path, why in candidates:
        try:
            mode = os.lstat(path).st_mode
        except FileNotFoundError:
            continue
        if stat.S_ISLNK(mode):
            raise Refused(
                f"refusing to remove the old {path.name} at {path}: it is a symbolic link, "
                f"and nothing a link points at is touched. Remove the link, or choose an "
                f"empty directory for --out."
            )
        if stat.S_ISREG(mode):
            regular.append((path, why))
    # Judged before anything goes: the index is recognised by the raw findings beside it.
    found, left = [], []
    for path, why in regular:
        if path.name == index:
            ours = _earlier_review_index(out_dir, path)
        else:
            ours = _earlier_review_folder(path.parent)
        (found if ours else left).append((path, why) if ours else path)
    return found, left


def _remove_old_local_files(out_dir: Path) -> None:
    """Remove what `_old_local_files` found, saying so once for each file, and say once for
    each file it left why it is still there."""
    found, left = _old_local_files(out_dir)
    for path in left:
        _tell(
            "",
            f"left {path} in place: it does not look like this tool's output from an earlier "
            "run, so it was not removed",
        )
    for path, why in found:
        path.unlink()  # never follows a link, and a link was refused above
        _tell("", f"removed old {path.name} from {path.parent} ({why})")


_TELLING = threading.Lock()


def _tell(label: str, message: str) -> None:
    """Progress and warnings go to stderr, under the repository's label. Each line is written
    whole, under a lock: both lanes can end at the same moment, and `print` writes the text
    and its newline separately."""
    line = f"{label}: {message}" if label else message
    with _TELLING:
        try:
            sys.stderr.write(line + "\n")
            sys.stderr.flush()
        except (OSError, ValueError):
            pass  # the terminal is gone (it was closed): the log and the progress file remain


#: Each model lane's own ceiling, in seconds, when the operator names none. Four hours: far
#: past where any real repository lands, so it only stops a command
#: that has hung. The run's budget is what bounds a run.
DEFAULT_LANE_TIMEOUT = 14400


#: How often, in seconds, a repository whose model sessions are still running says so.
HEARTBEAT_SECONDS = 60

#: A heartbeat that finds the wall clock this far ahead of its interval, in seconds, says the
#: computer slept.
SLEEP_GAP_SECONDS = 300

#: Each model lane, and the build check, as the person reading the progress lines knows it.
LANE_WORDS = {"census": "census", "mining": "task mining", "build": "build check"}


class _QuietClock(orchestrator.LaneClock):
    """Step 1's clock, keeping its record for the block's note and printing nothing: this
    tool's own progress lines say what is happening, in words meant for a person."""

    def _say(self, message: str) -> None:
        pass


class _Watch:
    """One repository's two model lanes and its build check, as they are reported: a line when
    each ends, and while any is still running, one every `interval` seconds naming those still
    at work. Entered once around the whole repository, and again by the model lanes; only the
    outermost entry starts and stops the heartbeat."""

    def __init__(
        self,
        label: str,
        interval: float,
        *,
        provider: str,
        model,
        mine_n: int,
        log: support.Log | None = None,
        folder: str = "",
    ):
        self.label, self.interval = label, interval
        self.log, self.folder = log, folder
        self.provider, self.model, self.mine_n = provider, model, mine_n
        self.outcomes: dict[str, dict] = {}
        self.build: dict | None = None
        self._started: dict[str, float] = {}
        self._ended: set[str] = set()
        self._lock = threading.Lock()
        self._quiet = threading.Event()
        self._beat: threading.Thread | None = None
        self._depth = 0

    def __enter__(self):
        self._depth += 1
        if self._depth == 1:
            self._quiet.clear()
            self._beat = threading.Thread(target=self._beating, daemon=True)
            self._beat.start()
        return self

    def __exit__(self, *exc) -> None:
        self._depth -= 1
        if self._depth:
            return
        self._quiet.set()
        if self._beat is not None:
            self._beat.join(timeout=2)

    def _beating(self) -> None:
        last_wall = time.time()
        while not self._quiet.wait(self.interval):
            # The wall clock keeps going while a computer sleeps, and the wait above may not:
            # a beat that finds the wall clock far past its interval says so, once.
            wall = time.time()
            gap = wall - last_wall - self.interval
            last_wall = wall
            if gap > SLEEP_GAP_SECONDS and self.log is not None:
                minutes = round(gap / 60)
                try:
                    self.log.write(
                        f"{self.folder}: the computer seems to have slept for {minutes} min; "
                        "timings for this repository include that"
                    )
                except OSError:
                    pass  # a log line that cannot be written must not stop the run
            now = time.monotonic()
            with self._lock:
                running = [
                    f"{LANE_WORDS[name]} {support.short(now - began)}"
                    for name, began in self._started.items()
                    if name not in self._ended
                ]
            if running:
                _tell(self.label, f"still working ({', '.join(running)})")

    def begin(self, name: str) -> None:
        with self._lock:
            self._started[name] = time.monotonic()

    def end(self, name: str, block: dict | None, outcome: dict) -> None:
        with self._lock:
            took = time.monotonic() - self._started.get(name, time.monotonic())
            self.outcomes[name] = {**outcome, "seconds": took}
            self._ended.add(name)
        word, spent = LANE_WORDS[name], support.duration(took)
        kind = outcome.get("kind")
        if kind is not None:
            why = support.reason(kind, self.provider, self.model)
            _tell(self.label, f"{word} did not complete after {spent}: {why}")
        elif name == "census":
            _tell(self.label, f"census done in {spent}")
        else:
            found = block["total_candidates"]
            said = f"{found} task{'s' if found != 1 else ''}"
            if found >= self.mine_n:
                said += ", the most it was asked for, so the counts are a lower bound"
            _tell(self.label, f"task mining done in {spent} ({said})")

    def build_ended(self, block: dict | None) -> None:
        """Say how the build check ended, and keep it for the log and the batch."""
        with self._lock:
            began = self._started.get("build")
            took = 0.0 if began is None else time.monotonic() - began
            self._ended.add("build")
            how, words = support.build_outcome(block)
            self.build = {"how": how, "words": words, "seconds": took}
            if how == support.INCOMPLETE:
                timed_out = bool((block or {}).get("timed_out"))
                self.build["kind"] = (
                    support.BUILD_TIMED_OUT if timed_out else support.BUILD_UNAVAILABLE
                )
            elif how == support.NOT_STARTED:
                self.build["kind"] = support.BUILD_TIMED_OUT
        spent = support.duration(took)
        if how == support.NOT_STARTED:
            _tell(self.label, f"build check did not start: {words}")
        elif how == support.INCOMPLETE:
            _tell(self.label, f"build check did not complete after {spent}: {words}")
        elif words.startswith("built"):
            _tell(self.label, f"build check done in {spent} ({words})")
        else:
            _tell(self.label, f"build check done in {spent}: {words}")


def _ceiling(deadline, cap: int, reserve: float = 0.0) -> int:
    """A lane's seconds: its own ceiling or what the run has left less the build check's
    reserve, whichever is less, and never under one second. A lane is always started; one given
    too little comes back timed out."""
    return max(1, deadline.slice(cap, reserve))


def lane_ceilings(
    deadline, *, build_level: str, build_budget: int, census_timeout: int, mine_timeout: int
) -> tuple[int, int]:
    """Each model lane's seconds, settled once when a repository starts: its own ceiling, or
    what the run has left less the time held back for the build check, whichever is less. The
    reserve is the scanner's own, so the build check gets the share it always had."""
    reserve = orchestrator.build_reserve(deadline.total, build_level, build_budget)
    return _ceiling(deadline, census_timeout, reserve), _ceiling(deadline, mine_timeout, reserve)


def _model_lanes(
    repo: Path,
    clock,
    deadline,
    *,
    provider: str,
    model: str | None,
    mine_n: int = mining.DEFAULT_N,
    census_timeout: int = DEFAULT_LANE_TIMEOUT,
    mine_timeout: int = DEFAULT_LANE_TIMEOUT,
    watch: _Watch | None = None,
    seconds: tuple[int, int] | None = None,
    reserve: float = 0.0,
):
    """Both model lanes against one scratch copy, removed only after both finish.

    The agent's read tools are aimed at a directory, so the directory it is given is never
    the operator's: it is the files committed at `HEAD` with the credential-shaped ones left
    out, beside the history prepared the same way.

    Each lane's seconds are `seconds` when given (`lane_ceilings`, settled when the repository
    started), else settled here, before anything else starts, as its own ceiling or what the
    run has left. Preparing the copy and the history does not come out of them. `reserve` is
    the time held back for the build check, which the copy's git commands leave alone too.
    The history is written and the turns taken whatever the history turned out to hold; only
    a repository with nothing committed, or a copy that came out incomplete, has no turn.
    """
    model = model or DEFAULT_MODELS[provider]
    census_seconds, mine_seconds = seconds or (
        _ceiling(deadline, census_timeout, reserve),
        _ceiling(deadline, mine_timeout, reserve),
    )

    def no_turn(reason: str):
        return {
            "census": (census.no_turn(provider, model, reason, census_seconds), None),
            "mining": (mining.no_turn(provider, model, reason), None),
            "no_turn": reason,
        }

    if not env.run_git(repo, "rev-parse", "--verify", "--quiet", "HEAD^{commit}").strip():
        return no_turn("nothing_to_read")
    with tempfile.TemporaryDirectory(
        prefix="hazina-review-run-", ignore_cleanup_errors=True
    ) as scratch:
        copy, history = Path(scratch) / "snapshot", Path(scratch) / "history"
        watch = watch or _Watch(
            "", HEARTBEAT_SECONDS, provider=provider, model=model, mine_n=mine_n
        )
        git_seconds = max(1, deadline.slice(orchestrator.DEFAULT_TIMEOUT_GIT, reserve))
        with clock.lane("snapshot"), env.git_ceiling(git_seconds):
            copied = snapshot.write_snapshot(repo, copy)
        if copied["truncated"]:
            return no_turn("copy_incomplete")
        if not copied["files_written"]:
            # An empty directory would be answered with "nothing here", and that would be
            # scored as a finding about the repository. The turn is not taken, and the
            # working tree is never what it falls back to.
            return no_turn("nothing_to_read")
        with clock.lane("history brief"):
            brief.write_brief(repo, history)

        def collect(name):
            lane = census if name == "census" else mining
            options = {"timeout": census_seconds}
            if name == "mining":
                options = {"timeout": mine_seconds, "n": mine_n}
            outcome: dict = {}
            watch.begin(name)
            try:
                with clock.lane(name):
                    found = lane.collect(
                        copy, history, provider=provider, model=model, outcome=outcome, **options
                    )
            except ProviderNotIsolated:
                watch.end(name, None, {"kind": support.NOT_ISOLATED, "returncode": None})
                raise
            except ProviderUnavailable:
                watch.end(name, None, {"kind": "cli_missing", "returncode": None})
                raise
            watch.end(name, found[0], outcome)
            return found

        # Both workers finish before the temporary source/history directories are removed,
        # and a lane that ends early leaves the other to finish: it is already paid for.
        with watch, cf.ThreadPoolExecutor(max_workers=2) as pool:
            pending = {name: pool.submit(collect, name) for name in ("census", "mining")}
            return {name: future.result() for name, future in pending.items()}


def review_status(row: dict, material: dict, mined: dict) -> tuple[str, str | None]:
    """Only the census's clock running out is a timeout among the lanes; the build check's
    own verdict, the scanner's, stands whenever both lanes completed."""
    if material.get("timed_out"):
        return "partial", "lanes_timed_out"
    if not material.get("scored") or mined.get("total_candidates") is None:
        return "partial", "lanes_unavailable"
    return row["status"], row.get("skip_reason")


def _empties_or_none(measurement, found, build, log: support.Log | None) -> list:
    """What the files hold as empty; if working that out fails, none, and the log says only
    what kind of failure it was. A list that cannot be made must not cost a finished result."""
    try:
        return support.empties(measurement, found, build)
    except Exception as exc:  # noqa: BLE001 -- the list is only a courtesy
        if log is not None:
            log.write(f"could not list what was left empty ({type(exc).__name__})")
        return []


def mining_document(mined: dict, repo_id: str, mined_at: str) -> dict:
    """The mining file's content: the lane's block with the identity keys put first, in the
    documented order; the spread keeps each key where it was first put."""
    return emit.mining_block(
        {
            "repo_id": repo_id,
            "measurer_version": MEASURER_VERSION,
            "provider": mined["provider"],
            "model": mined["model"],
            "mined_at": mined_at,
            **mined,
        }
    )


def _review_one(
    repo: Path,
    name: str,
    out_dir: Path,
    *,
    label: str,
    provider: str,
    model: str | None,
    budget_seconds: int,
    mine_n: int,
    census_timeout: int = DEFAULT_LANE_TIMEOUT,
    mine_timeout: int = DEFAULT_LANE_TIMEOUT,
    heartbeat_seconds: float | None = None,
    build: dict | None = None,
    log: support.Log | None = None,
) -> dict:
    """Review one repository and write its folder. Raises only what must stop the whole run.

    Anything else that goes wrong here is this repository's failure and is returned as one,
    for the reason step 1 gives: the others are still waiting, and so is the zip. A provider
    turn that fails is not a failure in that sense at all. It yields a block of nulls naming
    what happened, and the run around it is complete. How each lane ended is returned under
    `lanes`, for the batch to decide whether to go on and for the support log.

    The order is the scanner's readers, then both model lanes at once, then the build check
    alone, all of it `orchestrator.measure`: the lanes run between its readers and its
    build check. The build check executes the repository's own commands in the checkout; the
    lanes never read the checkout, only a copy of what is committed, and they have finished
    before it starts. `build` holds the check's level and sizes, as `BUILD_DEFAULTS` names
    them; how it ended is returned under `build`.
    """
    build = {**BUILD_DEFAULTS, **(build or {})}
    clock = _QuietClock(label="")
    deadline = orchestrator.Deadline(budget_seconds)
    # Settled before anything runs, as the whole-run budget is shared out: the build check's
    # reserve first, then each lane's ceiling from what is left.
    seconds = lane_ceilings(
        deadline,
        build_level=build["build_level"],
        build_budget=build["build_budget_seconds"],
        census_timeout=census_timeout,
        mine_timeout=mine_timeout,
    )
    reserve = orchestrator.build_reserve(
        deadline.total, build["build_level"], build["build_budget_seconds"]
    )
    watch = _Watch(
        label,
        HEARTBEAT_SECONDS if heartbeat_seconds is None else heartbeat_seconds,
        provider=provider,
        model=model or DEFAULT_MODELS[provider],
        mine_n=mine_n,
        log=log,
        folder=name,
    )
    result = {"name": name, "repo": str(repo), "status": None, "error": None, "lanes": {}}
    building = build["build_level"] != "none"
    lanes: dict = {}

    def between_readers_and_build() -> None:
        # Step 1's readers have finished: they are free, and a repository they cannot measure
        # is not worth a paid turn. The checkout is still exactly as it was found.
        lanes.update(
            _model_lanes(
                repo,
                clock,
                deadline,
                provider=provider,
                model=model,
                mine_n=mine_n,
                census_timeout=census_timeout,
                mine_timeout=mine_timeout,
                watch=watch,
                seconds=seconds,
                reserve=reserve,
            )
        )
        if building:
            watch.begin("build")

    found = notes.Collector()
    try:
        with watch:
            row, measurement = orchestrator.measure(
                repo,
                notes_out=found,
                clock=clock,
                deadline=deadline,
                build_level=build["build_level"],
                build_budget=build["build_budget_seconds"],
                timeout_build=build["timeout_build"],
                max_build_projects=build["max_build_projects"],
                full_attempt_seconds=build["full_attempt_seconds"],
                no_remote_probe=build["no_remote_probe"],
                before_build=between_readers_and_build,
                measurer=MEASURER_VERSION,
                # What the build check says in the scanner's words is left out: the line
                # below says how it ended, in this tool's.
                say=lambda _line: None,
            )
            if building:
                watch.build_ended(measurement["ext_signals"]["build"])
        block, _answer = lanes["census"]
        mined, _mining_answer = lanes["mining"]
        skipped = lanes.get("no_turn")
        mined = mining_document(mined, row["fake_repo_name"], datetime.now(UTC).isoformat())
        material = emit.material_block(
            {
                **block,
                "task_type_counts": {name: mined[name] for name in mining.COUNT_KEYS},
                # where the time went, in the one prose field the block has for the run itself
                "census_platform_note": "; ".join(
                    part for part in (block.get("census_platform_note"), clock.note()) if part
                ),
            }
        )
        row["status"], row["skip_reason"] = review_status(row, material, mined)
        target = out_dir / name
        # The row goes out with its record id first and blank; once all four files are on
        # disk, the id is computed over their bytes and written over the blank (`record`).
        written = orchestrator.write_outputs(
            target,
            {"record_id": record.BLANK, **row},
            {**measurement, "material": material},
            out_root=out_dir,
        )
        mining_path = target / "codebase_repo_mining.json"
        fileguard.write_text(mining_path, json.dumps(mined, indent=2) + "\n", out_dir)
        written.append(mining_path)
        record.seal(target, out_dir)
    except (ProviderUnavailable, ProviderNotIsolated):
        raise
    except Exception as exc:  # noqa: BLE001 -- one repository, not the run
        # A full disk and too little memory are the machine's, with their own words; the
        # crash record below is kept for both.
        failed = support.failure_kind(exc)
        if failed:
            _tell(label, support.failure_words(failed))
        else:
            _tell(
                label,
                f"FAILED: {type(exc).__name__}; details are in {support.LOG_NAME}; "
                f"send it to {support.SUPPORT_ADDRESS}",
            )
        return {
            **result,
            "error_kind": failed,
            "error": f"{type(exc).__name__}: {exc}",
            "crash": support.crash_record(exc, repo),
            "lanes": watch.outcomes,
            "build": watch.build,
        }
    if skipped:
        _tell(
            label,
            f"the review did not complete: {support.reason(skipped, provider, model)}, so no "
            "model session was started. Its counts are written as empty, meaning 'not "
            "measured', never as zero.",
        )
    return {
        **result,
        "status": row.get("status"),
        "skip_reason": row.get("skip_reason"),
        "real_repo_name": row.get("real_repo_name"),
        "mining": mined,
        "material": material,
        "written": written,
        "no_turn": skipped,
        "notes": found.items(),
        "empties": _empties_or_none(measurement, found.items(), build, log),
        "lanes": watch.outcomes,
        "build": watch.build,
    }


#: The build check as a run with none named runs it: not at all. The command line names
#: the scanner's default level, `full`, and these sizes are the scanner's own.
BUILD_DEFAULTS = support.BUILD_OPTIONS

#: Each build size as the operator types it.
_BUILD_FLAGS = {
    "build_budget_seconds": "--build-budget-seconds",
    "full_attempt_seconds": "--full-attempt-seconds",
    "timeout_build": "--timeout-build",
    "max_build_projects": "--max-build-projects",
}


def check_limits(
    *,
    mine_n: int,
    budget_seconds: int,
    census_timeout: int,
    mine_timeout: int,
    build_level: str = "none",
    build_budget_seconds: int = orchestrator.DEFAULT_BUILD_BUDGET_SECONDS,
    full_attempt_seconds: int = orchestrator.DEFAULT_FULL_ATTEMPT_SECONDS,
    timeout_build: int = orchestrator.DEFAULT_TIMEOUT_BUILD,
    max_build_projects: int = orchestrator.DEFAULT_MAX_BUILD_PROJECTS,
    no_remote_probe: bool = False,
):
    """Raise `Refused` when a limit the operator gave cannot bound a run.

    The command line asks this before its checks, the last of which is billed, and
    `review_all` asks it again for any caller that did not.
    """
    if type(mine_n) is not int or mine_n < 1 or budget_seconds <= 0:
        raise Refused("the task ceiling and time budget must be positive")
    if census_timeout <= 0 or mine_timeout <= 0:
        raise Refused("each lane's timeout must be positive")
    if build_level not in orchestrator.build_probe.BUILD_LEVELS:
        levels = ", ".join(orchestrator.build_probe.BUILD_LEVELS)
        raise Refused(f"--build must be one of {levels}, not {build_level!r}")
    sizes = {
        "build_budget_seconds": build_budget_seconds,
        "full_attempt_seconds": full_attempt_seconds,
        "timeout_build": timeout_build,
        "max_build_projects": max_build_projects,
    }
    for name, value in sizes.items():
        if type(value) is not int or value <= 0:
            raise Refused(f"{_BUILD_FLAGS[name]} must be a positive whole number")


@contextlib.contextmanager
def _stop_on_signals(caught: dict):
    """While a run is going, SIGINT (Ctrl-C), SIGTERM and SIGHUP (the terminal was closed) end
    the run the same way: they raise `KeyboardInterrupt` in the main thread, where the
    repository loop already saves its progress and says how to resume. The name of SIGTERM or
    SIGHUP goes in `caught["signal"]`; Ctrl-C is left to say "Ctrl-C". The earlier handlers
    come back afterwards. A handler can only be set from the main thread, so anywhere else
    this does nothing, and a platform without SIGHUP just has the others."""
    if threading.current_thread() is not threading.main_thread():
        yield
        return

    def stop(number, frame):
        name = None if number == signal.SIGINT else signal.Signals(number).name
        if caught.get("defer"):
            # A repository's work is done and is being written down. The result is kept; the
            # run stops once it is saved.
            caught["pending"] = name or "Ctrl-C"
            return
        if name:
            caught["signal"] = name
        # Each model session runs in a session of its own, so no signal sent to us, not even a
        # terminal's Ctrl-C, reaches it. The commands this run started are ended here, or the
        # run would wait for them. Only commands this run started: never a process group of
        # ours.
        env.end_children()
        raise KeyboardInterrupt

    wanted = [signal.SIGINT, signal.SIGTERM] + (
        [signal.SIGHUP] if hasattr(signal, "SIGHUP") else []
    )
    before = {}
    try:
        for number in wanted:
            before[number] = signal.signal(number, stop)
        yield
    finally:
        for number, handler in before.items():
            signal.signal(number, handler)
        env.allow_children()


def _settle(record: support.Repo, result: dict) -> str | None:
    """Record how one repository ended, and return the stop kind when the batch must stop.

    A repository is done when both of its sessions completed. Otherwise it is incomplete,
    under the kind that explains it best: one that would stop the batch first, then the
    reason no session was started, then the census's, then task mining's. Its folder is
    packed, as it always was, whenever its files were written, except when a problem that
    meets every repository stopped it: that one is redone on resume.
    """
    lanes = result.get("lanes") or {}
    kinds = [lanes[name].get("kind") for name in ("census", "mining") if name in lanes]
    stop = next((kind for kind in kinds if kind in support.STOP_KINDS), None)
    if result["error"] is not None:
        failed = result.get("error_kind")
        stop = stop or (failed if failed in support.STOP_KINDS else None)
        record.state, record.packed = support.INCOMPLETE, False
        record.kind = stop or failed or support.ERROR
        return stop
    if result["status"] == "measured":
        record.state, record.kind, record.packed = support.DONE, None, True
        return None
    built = (result.get("build") or {}).get("kind")
    named = stop or result.get("no_turn") or next((k for k in kinds if k), None) or built
    named = named or "unknown"
    record.state, record.kind, record.packed = support.INCOMPLETE, named, stop is None
    return stop


#: How many empties a repository's result shows on the screen before it points to the log.
EMPTIES_SHOWN = 5


def _report_empties(log: support.Log, label: str, record: support.Repo, result: dict | None):
    """Log every empty and note of one repository. The screen gets the first few the operator
    did not choose; the rest are in the log. Fixed words only: no path, no file name."""
    result = result or {}
    for note in result.get("notes") or []:
        if note.level == notes.INFO:
            log.write(f"{record.folder}: note: {note.sentence}")
    unchosen = []
    for empty in result.get("empties") or []:
        if empty.chosen:
            log.write(f"{record.folder}: left empty by your choice: {empty.what}")
        else:
            log.write(f"{record.folder}: left empty: {empty.what} ({empty.why})")
            if not empty.quiet:
                unchosen.append(empty)
    for empty in unchosen[:EMPTIES_SHOWN]:
        _tell(label, f"left empty: {empty.what} ({empty.why})")
    if len(unchosen) > EMPTIES_SHOWN:
        _tell(label, f"the rest are in {support.LOG_NAME}")


def _log_repository(log: support.Log, record: support.Repo, result: dict | None) -> None:
    """What the support log keeps of one repository: how long each session took, how it
    ended and its exit status, and the masked excerpt the block itself carries. Never an
    answer, a finding or a path."""
    for name, outcome in ((result or {}).get("lanes") or {}).items():
        said = outcome.get("kind") or "done"
        line = f"{record.folder}: {LANE_WORDS[name]} ended after "
        line += f"{support.duration(outcome.get('seconds', 0))}: {said}"
        if outcome.get("returncode") is not None:
            line += f", exit code {outcome['returncode']}"
        if outcome.get("kind"):
            if name == "census":
                excerpt = ((result or {}).get("material") or {}).get("census_error_detail")
            else:
                excerpt = ((result or {}).get("mining") or {}).get("mine_unavailable_reason")
            if excerpt:
                line += f"; masked excerpt: {excerpt}"
        log.write(line)
    built = (result or {}).get("build")
    if built:
        log.write(
            f"{record.folder}: build check ended after {support.duration(built['seconds'])}: "
            f"{built['words']}"
        )
    if result and result.get("no_turn"):
        log.write(f"{record.folder}: no session was started: {result['no_turn']}")
    if result and result.get("error"):
        log.write(f"{record.folder}: this tool failed: {result['error'].split(':')[0]}")
        for line in result.get("crash") or []:
            log.write(f"{record.folder}: {line}")
    kind = f" ({record.kind})" if record.kind else ""
    log.write(f"{record.folder}: finished: {record.state}{kind}")


def review_all(
    repos: list[Path],
    out_dir: Path,
    *,
    provider: str,
    model: str | None,
    budget_seconds: int,
    mine_n: int = mining.DEFAULT_N,
    census_timeout: int = DEFAULT_LANE_TIMEOUT,
    mine_timeout: int = DEFAULT_LANE_TIMEOUT,
    heartbeat_seconds: float | None = None,
    checklist: list | None = None,
    resume: support.Progress | None = None,
    skipped_folders: list[str] | None = None,
    **build,
) -> dict:
    """Review every repository in turn, then write the zip.

    Repositories are processed one after another; each one's model lanes run concurrently
    under its own deadline. A problem that would meet every repository the same way (the
    account's usage limit, a refused sign-in, a model the account cannot use, a provider
    command that is gone or no longer isolated) stops the batch once the repository it met
    has finished, and so does Ctrl-C. What was done is packed either way, and the progress
    file in `out_dir` records where the batch stands, so that `resume` (that file, loaded)
    carries on with only what is left.

    `skipped_folders` are the folders `--all` passed over as not git repositories, named in
    the support log only.

    `build` names the build check's level and sizes by `BUILD_DEFAULTS`'s names; left out, no
    build check runs.

    Returns `{"results", "zip", "asked", "stopped", "stop_kind", "stop_detail", "repos",
    "out_dir", "provider", "model"}`. `stopped` is the exception or kind that ended the run
    early, or None; `repos` is every repository of the batch with its state.
    """
    # All of these raise, and all before anything is measured or written: a run that cannot
    # be trusted should leave nothing behind that looks like a result.
    unknown = set(build) - set(BUILD_DEFAULTS)
    if unknown:
        raise TypeError(f"unexpected options: {', '.join(sorted(unknown))}")
    build = {**BUILD_DEFAULTS, **build}
    check_limits(
        mine_n=mine_n,
        budget_seconds=budget_seconds,
        census_timeout=census_timeout,
        mine_timeout=mine_timeout,
        **build,
    )
    if model is None and DEFAULT_MODELS[provider] is None:
        raise Refused(f"--provider {provider} requires --model with an explicit model id")
    executable = resolve(provider)
    isolation_flags(provider, executable)
    # Never left to the command to choose: it would pick its newest, and the block would not
    # be able to say which model that was.
    model = model or DEFAULT_MODELS[provider]

    if resume is None:
        out_dir = Path(out_dir).expanduser().resolve()
        chosen, names = _selected(repos, out_dir)
        records = [support.Repo(str(path), name) for path, name in zip(chosen, names, strict=True)]
    else:
        out_dir = resume.out_dir
        records = resume.repos
        present = [r for r in records if r.state != support.DONE and Path(r.path).is_dir()]
        for record in present:
            if not scan.is_git_repo(Path(record.path)):
                raise Refused(f"not a git repository: {record.path}")
        _safe_to_write(out_dir, [Path(r.path) for r in present], [r.folder for r in present])
    # One run at a time in the folder, from before anything in it is changed or logged to after
    # the zip is written. Released on Ctrl-C, signals and crashes too.
    with support.lock(out_dir):
        # An earlier version kept raw answers beside the results. They are removed before this run
        # writes anything, so a reused output directory holds only what this version writes.
        _remove_old_local_files(out_dir)
        try:
            log = support.Log(out_dir)
        except ValueError as refused:
            raise Refused(str(refused)) from None
        out_dir.mkdir(parents=True, exist_ok=True)
        options = {
            "provider": provider,
            "model": model,
            "budget_seconds": budget_seconds,
            "mine_n": mine_n,
            "census_timeout": census_timeout,
            "mine_timeout": mine_timeout,
            **build,
        }
        progress = support.Progress(out_dir, options, records)
        log.begin(
            resumed=resume is not None,
            provider=provider,
            executable=executable,
            options=options,
            out_dir=out_dir,
            repos=records,
            checklist=checklist,
        )
        if skipped_folders:
            log.write(f"skipped, not git repositories: {', '.join(skipped_folders)}")
        progress.save()

        results: list[dict] = []
        stopped = stop_kind = stop_detail = None
        total = len(records)
        caught: dict = {}
        current: support.Repo | None = None  # the one repository being reviewed right now
        with _stop_on_signals(caught):
            try:
                for position, record in enumerate(records, 1):
                    current = None
                    if record.state == support.DONE:
                        continue
                    label = f"[{position}/{total}] {record.folder}"
                    if not Path(record.path).is_dir():
                        record.state, record.kind, record.packed = (
                            support.NOT_STARTED,
                            support.GONE,
                            False,
                        )
                        _tell(
                            label,
                            f"skipped: its folder {record.path} is no longer there. Put it "
                            "back and resume again to review it.",
                        )
                        log.write(f"{record.folder}: skipped: its folder is no longer there")
                        progress.save()
                        continue
                    if record.state == support.STARTED:
                        # A run killed from outside cannot log itself; this is what it left.
                        log.write(
                            f"{record.folder}: the last run stopped without finishing "
                            f"{record.folder}, possibly killed by the system"
                        )
                    if record.state == support.STARTED and record.started_count >= 2:
                        record.state, record.kind, record.packed = (
                            support.INCOMPLETE,
                            support.KILLED,
                            False,
                        )
                    if record.state == support.INCOMPLETE and record.kind == support.KILLED:
                        # Never loop on a repository that takes the run down with it.
                        _tell(
                            label,
                            "skipped: two runs stopped without finishing it, possibly killed "
                            "by the system. Run it alone with --build discover.",
                        )
                        log.write(f"{record.folder}: skipped: stopped without finishing twice")
                        progress.save()
                        continue
                    _tell(label, "starting")
                    log.write(f"{record.folder}: started")
                    result = None
                    current = record
                    try:
                        record.state, record.started_count = (
                            support.STARTED,
                            record.started_count + 1,
                        )
                        progress.save()
                        result = _review_one(
                            Path(record.path),
                            record.folder,
                            out_dir,
                            label=label,
                            provider=provider,
                            model=model,
                            budget_seconds=budget_seconds,
                            mine_n=mine_n,
                            census_timeout=census_timeout,
                            mine_timeout=mine_timeout,
                            heartbeat_seconds=heartbeat_seconds,
                            build=build,
                            log=log,
                        )
                        # From here the finished work is kept, whatever signal comes.
                        caught["defer"] = True
                    except (ProviderUnavailable, ProviderNotIsolated) as stop:
                        # The command was there when the run began and is not now, or no longer
                        # offers what it must. Nothing more can be done with it on this machine.
                        isolated = isinstance(stop, ProviderNotIsolated)
                        stopped, stop_kind = (
                            stop,
                            support.NOT_ISOLATED if isolated else "cli_missing",
                        )
                        stop_detail = str(stop)
                        record.state, record.kind, record.packed = (
                            support.INCOMPLETE,
                            stop_kind,
                            False,
                        )
                    except KeyboardInterrupt:
                        if result is None:
                            stopped = stop_kind = support.INTERRUPTED
                            record.state, record.kind = support.INCOMPLETE, stop_kind
                            record.packed = False
                            if caught.get("signal"):
                                _tell(
                                    label,
                                    f"stopped: the run was asked to stop ({caught['signal']})",
                                )
                                log.write(f"{record.folder}: stopped by {caught['signal']}")
                            else:
                                _tell(label, "stopped with Ctrl-C")
                        else:
                            # It came after the review ended and before this was noted: the
                            # finished result is kept, and the run stops after saving it.
                            caught["defer"] = True
                            caught["pending"] = caught.get("signal") or "Ctrl-C"
                            results.append(result)
                            stop_kind = _settle(record, result)
                            stopped = stop_kind
                    else:
                        results.append(result)
                        stop_kind = _settle(record, result)
                        stopped = stop_kind
                    record.started_count = 0
                    _log_repository(log, record, result)
                    _report_empties(log, label, record, result)
                    progress.save()
                    caught["defer"] = False
                    if stop_kind is None and caught.get("pending"):
                        stopped = stop_kind = support.INTERRUPTED
                        _tell(label, f"stopped: the run was asked to stop ({caught['pending']})")
                        log.write(f"{record.folder}: stopped by {caught['pending']}")
                    current = None
                    if stop_kind is not None:
                        break
            except KeyboardInterrupt:
                # A signal in a stretch where a repository was only being written down: that
                # one was not finished, and says so. Another repository's earlier record stays.
                stopped = stop_kind = support.INTERRUPTED
                if current is not None and current.state == support.STARTED:
                    current.state, current.kind = support.INCOMPLETE, support.INTERRUPTED
                    current.packed, current.started_count = False, 0
                _tell("", "stopped with Ctrl-C")
                progress.save()
            except Exception:
                # The crash stays the one path (the command line writes its record). On the way
                # out the repository is not left as begun, so a crash here is not counted as
                # the machine killing it.
                if current is not None and current.state == support.STARTED:
                    current.state, current.kind = support.INCOMPLETE, support.ERROR
                    current.packed, current.started_count = False, 0
                    try:
                        progress.save()
                    except Exception:  # noqa: BLE001 -- the original crash is what matters
                        pass
                raise

        # Each folder goes into the zip under the name it has on disk, at the top of the archive.
        entries = [
            (r.folder, r.folder)
            for r in records
            if r.packed and all((out_dir / r.folder / name).is_file() for name in OUTPUT_FILES)
        ]
        try:
            packed = (
                scan.write_zip(
                    out_dir, entries, filenames=OUTPUT_FILES, top_folder=False, zip_name=ZIP_NAME
                )
                if entries
                else None
            )
        except fileguard.UnsafeOutput as refused:
            raise Refused(str(refused)) from None
        except Exception as crash:  # noqa: BLE001 -- said by the command line, with the files' place
            raise ZipFailed from crash
        progress.stopped = stop_kind
        progress.save()
        log.write(f"stopped: {stop_kind}" if stop_kind else "finished")
        if stop_kind:
            log.write(f"to carry on, run: {support.resume_command(out_dir)}")
        for record in records:
            log.write(
                f"summary: {record.folder}: {record.state}"
                + (f" ({record.kind})" if record.kind and record.state != support.DONE else "")
            )
        if packed is not None:
            log.write(f"zip: {packed} holds {len(entries)} of {total} repositories")
        return {
            "results": results,
            "zip": packed,
            "asked": total,
            "stopped": stopped,
            "stop_kind": stop_kind,
            "stop_detail": stop_detail,
            "repos": records,
            "out_dir": out_dir,
            "provider": provider,
            "model": model,
            "log": log.path,
        }


def review(
    repo: Path,
    out_dir: Path,
    *,
    provider: str,
    model: str | None,
    budget_seconds: int,
    mine_n: int = mining.DEFAULT_N,
    census_timeout: int = DEFAULT_LANE_TIMEOUT,
    mine_timeout: int = DEFAULT_LANE_TIMEOUT,
    **build,
) -> dict:
    """A run of one repository, and that repository's result."""
    done = review_all(
        [repo],
        out_dir,
        provider=provider,
        model=model,
        budget_seconds=budget_seconds,
        mine_n=mine_n,
        census_timeout=census_timeout,
        mine_timeout=mine_timeout,
        **build,
    )
    if not done["results"] and isinstance(done["stopped"], BaseException):
        raise done["stopped"]
    return done["results"][0]
