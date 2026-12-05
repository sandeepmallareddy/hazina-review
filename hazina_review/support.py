"""What a batch tells the person running it, what it keeps so it can carry on, and the file they
can send us when something goes wrong.

A batch runs on a machine nobody at Hazina Labs can see. So three things are looked after here.
The words: every problem is said in plain language with the one command that deals with it.
The progress file: after every repository the whole state of the batch is written down, so
`--resume` can carry on with exactly the options it began with. And the support log: a plain
record of what happened, safe to email, that never holds the model's answers, a file's
contents, a sign-in detail or a full home-directory path.

Neither file is ever packed into the zip, and neither is removed by the clean-up of an earlier
version's local files.
"""

from __future__ import annotations

import errno
import json
import os
import platform
import re
import shlex
import socket
import stat
import sys
import threading
import time
from contextlib import contextmanager
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from pathlib import Path

from hazina_review import __version__
from hazina_review.providers import registry
from hazina_scan import notes, orchestrator

PROGRESS_NAME = "hazina-review-progress.json"
#: Held in the output folder while a run uses it; never packed, never one of the four files.
LOCK_NAME = "hazina-review.lock"
LOG_NAME = "hazina-review-log.txt"
#: Where a crash that happened before any log was opened is written.
CRASH_NAME = "hazina-review-crash.txt"
SUPPORT_ADDRESS = "partners@hazinalabs.com"
PROGRESS_FORMAT = 1

DONE = "done"
INCOMPLETE = "incomplete"
NOT_STARTED = "not started"
#: Saved before a repository begins: a run that is killed cannot log, but this stays behind.
STARTED = "started"

#: Kinds of this module's own, beside the census's failure kinds.
NOT_ISOLATED = "not_isolated"
INTERRUPTED = "interrupted"
ERROR = "error"
GONE = "gone"
KILLED = "killed"
DISK_FULL = "disk_full"
OUT_OF_MEMORY = "out_of_memory"

#: Problems that would meet every repository the same way: carrying on would only turn the
#: rest of the batch into rows that say nothing, some of them billed.
STOP_KINDS = ("rate_limited", "auth", "model_unavailable", "cli_missing", NOT_ISOLATED, DISK_FULL)

#: How the build check is sized, as the scanner sizes it, and the level a run that recorded
#: none of them ran at: a run started before the build check was part of a review.
BUILD_OPTIONS = {
    "build_level": "none",
    "build_budget_seconds": orchestrator.DEFAULT_BUILD_BUDGET_SECONDS,
    "full_attempt_seconds": orchestrator.DEFAULT_FULL_ATTEMPT_SECONDS,
    "timeout_build": orchestrator.DEFAULT_TIMEOUT_BUILD,
    "max_build_projects": orchestrator.DEFAULT_MAX_BUILD_PROJECTS,
    # Not a build size, but recorded and resumed the same way.
    "no_remote_probe": False,
}

#: The options a run is started with, recorded so a resumed run uses the same ones.
RECORDED = (
    "provider",
    "model",
    "budget_seconds",
    "mine_n",
    "census_timeout",
    "mine_timeout",
    *BUILD_OPTIONS,
)

#: The kinds a build check that did not complete leaves on its repository.
BUILD_TIMED_OUT = "build_timed_out"
BUILD_UNAVAILABLE = "build_unavailable"

_NOFOLLOW = getattr(os, "O_NOFOLLOW", 0)
_NONBLOCK = getattr(os, "O_NONBLOCK", 0)
_NOCTTY = getattr(os, "O_NOCTTY", 0)


# --- the run's own two files -------------------------------------------------------------------


class UnsafeRunFile(ValueError):
    """Something other than this run's own file is at the log's or the progress file's name.
    Nothing was written to it."""


def _unsafe(path: Path, why: str) -> UnsafeRunFile:
    return UnsafeRunFile(
        f"refusing to use {path}: it is {why}, and writing to it could change a file outside "
        "the output directory or wait forever. Remove it, or choose another directory for --out."
    )


def _why_unsafe(status: os.stat_result) -> str | None:
    """What is wrong with the file `status` describes, or None for a file of this run's own:
    a regular file with no other name. A second name (a hard link) may be anywhere on the
    same disk, so a write through this one would land there too."""
    if stat.S_ISLNK(status.st_mode):
        return "a symbolic link"
    if not stat.S_ISREG(status.st_mode):
        return "not a regular file"
    if status.st_nlink != 1:
        return "a hard link, a second name for a file that may be anywhere on the disk"
    return None


def check_run_file(path: Path) -> None:
    """Raise `UnsafeRunFile` when something is at `path` and it is not a file this run may
    write: a link, a pipe, a device, a folder, or a file with another name elsewhere."""
    try:
        status = os.lstat(path)
    except (FileNotFoundError, NotADirectoryError):
        return
    why = _why_unsafe(status)
    if why is not None:
        raise _unsafe(Path(path), why)


def check_run_files(out_dir: Path) -> None:
    """The support log's and the progress file's names in `out_dir`, checked before anything
    else a run does: before the checks, the last of which is billed."""
    out_dir = Path(out_dir).expanduser()
    for name in (LOG_NAME, PROGRESS_NAME):
        check_run_file(out_dir / name)


def _open_own(path: Path, flags: int) -> int:
    """Open one of the run's own files and check what was opened before a byte is written.

    Never through a link, and never waiting on a pipe. The opened descriptor must be a regular
    file with one name, and the very file now at `path` in the output directory: a file put
    in place of the one checked is refused rather than written.
    """
    path = Path(path)
    check_run_file(path)
    try:
        fd = os.open(path, flags | _NOFOLLOW | _NONBLOCK | _NOCTTY, 0o600)
    except OSError:
        # A link or a pipe nobody reads, put at the name since it was checked.
        if os.path.lexists(path):
            check_run_file(path)
            raise _unsafe(path, "not a regular file") from None
        raise
    try:
        opened = os.fstat(fd)
        why = _why_unsafe(opened)
        if why is None:
            here = os.lstat(Path(os.path.realpath(path.parent)) / path.name)
            if (here.st_dev, here.st_ino) != (opened.st_dev, opened.st_ino):
                why = "no longer the file that was checked"
        if why is not None:
            raise _unsafe(path, why)
        if _NONBLOCK and hasattr(os, "set_blocking"):
            os.set_blocking(fd, True)
        return fd
    except BaseException:
        os.close(fd)
        raise


# --- the words ---------------------------------------------------------------------------------


def duration(seconds: float) -> str:
    """`5s`, `5m 12s`, `1h 02m 03s`."""
    whole = max(0, int(round(seconds)))
    hours, rest = divmod(whole, 3600)
    minutes, secs = divmod(rest, 60)
    if hours:
        return f"{hours}h {minutes:02d}m {secs:02d}s"
    if minutes:
        return f"{minutes}m {secs:02d}s"
    return f"{secs}s"


def short(seconds: float) -> str:
    """A running lane's age, to the minute once it has one: `45s`, `4m`, `1h 05m`."""
    whole = max(0, int(seconds))
    if whole < 60:
        return f"{whole}s"
    if whole < 3600:
        return f"{whole // 60}m"
    return f"{whole // 3600}h {whole % 3600 // 60:02d}m"


def reason(kind: str | None, provider: str, model: str | None) -> str:
    """What happened, as a clause a person reads, for one of the failure kinds."""
    name = registry.display_name(provider)
    said = {
        "rate_limited": f"{name}'s usage limit was reached",
        "auth": f"{name} refused the sign-in",
        "model_unavailable": f"the account cannot use the model {model}",
        "cli_missing": f"the `{provider}` command could not be found or started",
        NOT_ISOLATED: f"the `{provider}` command lacks a safety switch this tool needs",
        "timeout": "it ran out of time",
        "no_json": "the model's answer could not be read",
        "crashed": f"the `{provider}` command stopped before it answered",
        "unknown": f"the `{provider}` command failed without saying why",
        INTERRUPTED: "the run was stopped with Ctrl-C",
        ERROR: "this tool ran into an unexpected problem",
        GONE: "its folder is no longer there",
        KILLED: (
            "the last two tries stopped without finishing, possibly killed by the system; "
            "run it alone with --build discover"
        ),
        DISK_FULL: "the disk was full",
        OUT_OF_MEMORY: "the computer ran out of memory",
        "nothing_to_read": "there was nothing committed to read",
        "copy_incomplete": "the temporary copy of the repository came out incomplete",
        BUILD_TIMED_OUT: "the build check ran out of time",
        BUILD_UNAVAILABLE: "the build check could not be completed",
    }
    return said.get(kind or "unknown", said["unknown"])


_TOKEN = re.compile(r"[a-z0-9][a-z0-9._-]{0,31}")


def _could_not_build(block: dict) -> str:
    """The build check could not build: when the block says the machine was at fault and names
    a toolchain, say which. The name is repeated only if it is a short plain token."""
    words = "this machine could not build it"
    tool = block.get("toolchain")
    if block.get("failure_class") == "ENVIRONMENT" and isinstance(tool, str):
        if _TOKEN.fullmatch(tool):
            return f"{words}: the {tool} toolchain is missing or the wrong version"
    return words


@dataclass(frozen=True)
class Empty:
    """One thing a repository's files hold as empty. `chosen` is true when the operator asked
    for it (a flag, or no build check), so it is logged but never put on the screen."""

    what: str
    why: str
    chosen: bool
    #: True for a cause the operator cannot act on (no remote, not GitHub): logged with its
    #: reason, never put on the screen.
    quiet: bool = False


# What each problem note leaves empty. A code not listed here says "some counts".
_NOTE_WHAT = {
    "sourcing.blame_failed": "line ages",
    "sourcing.blame_incomplete": "line ages",
    "sourcing.lines_incomplete": "line counts",
    "sourcing.git_failed": "history counts",
    "sourcing.too_many_commits": "AI commit counts",
    "authenticity.files_out_of_time": "file counts",
    "objects.stopped": "stored-object counts",
    "extended.reader_failed": "extra fields",
}
_NOTE_WHAT_PREFIX = {"authenticity": "authenticity ratios"}

_PR_WHY = {
    "no_remote": "the repository has no remote",
    "ls_remote_timeout": "the git remote did not answer in time",
    "ls_remote_failed": "git could not reach the remote",
    "ls_remote_refused": "the remote refused git's login",
    "no_pr_refs_published": "the host does not publish pull-request references",
}
_OBJECTS_WHY = {
    "budget": "its time allowance ran out",
    "shallow": "the history is shallow",
    "not_a_repo": "git does not see a repository here",
    "git_failed": "git did not answer",
    "partial_clone": "the clone is partial",
}
_VULN_WHY = {
    "budget": "its time allowance ran out",
    "failed": "the audit tool did not give a report",
    "no_lockfile": "the repository has no lockfile",
    "not_installed": "the build did not install its packages",
    "tool_missing": "the audit tool could not be found",
    "unsupported_lockfile": (
        "this repository's lockfile type is not one the vulnerability check reads"
    ),
}
_PUBLIC_WHY = {
    "unreachable": "the host could not be reached",
    "not_github": "the host is not GitHub",
    "rate_limited": "GitHub limited anonymous requests from this machine; try again later",
}


def _note_what(code: str) -> str:
    return _NOTE_WHAT.get(code) or _NOTE_WHAT_PREFIX.get(code.split(".")[0], "some counts")


def empties(measurement: dict, found: list[notes.Note], options: dict) -> list[Empty]:
    """What this repository's files hold as empty, and why, from the notes its readers raised
    and from the reason fields the measurement itself carries. Only fixed words go in: a
    reason is looked up, never copied, and the build's reason comes from its yes-or-no and
    class fields, never from what a command printed."""
    out: list[Empty] = [
        Empty(_note_what(n.code), n.sentence.rstrip("."), False)
        for n in found
        if n.level == notes.PROBLEM
    ]
    shown = {e.what for e in out}
    building = options.get("build_level", "none") != "none"

    def add(
        what: str,
        reason: str | None,
        said: dict,
        *,
        chosen_when: tuple = (),
        quiet_when: tuple = (),
    ) -> None:
        if not reason or what in shown:
            return
        chosen = reason == "disabled_by_flag" or reason in chosen_when
        out.append(
            Empty(what, "", True)
            if chosen
            else Empty(what, said.get(reason, reason), False, reason in quiet_when)
        )
        shown.add(what)

    ext = (measurement.get("ext_signals") or {}).get("extended") or {}
    pulls = (measurement.get("git") or {}).get("pull_requests") or {}
    add(
        "pull-request counts",
        pulls.get("reason"),
        _PR_WHY,
        quiet_when=("no_remote", "no_pr_refs_published"),
    )
    add("stored-object counts", ext.get("objects_reason"), _OBJECTS_WHY)
    add(
        "known-vulnerability counts",
        ext.get("vuln_audit_reason"),
        _VULN_WHY,
        chosen_when=() if building else ("not_installed",),
    )
    add(
        "public-copy check",
        ext.get("public_probe_reason"),
        _PUBLIC_WHY,
        quiet_when=("not_github",),
    )
    sourcing = (measurement.get("ext_signals") or {}).get("sourcing") or {}
    if sourcing.get("loc_age_complete") is False and "line ages" not in shown:
        out.append(Empty("line ages", "blame did not reach every file", False))
    if not building:
        out.append(Empty("build check", "", True))
    else:
        block = (measurement.get("ext_signals") or {}).get("build")
        if block:
            how, words = build_outcome(block)
            if how != DONE:
                out.append(Empty("build check", words, False))
    return out


def build_outcome(block: dict | None) -> tuple[str, str]:
    """How a build check ended, as `(how, words)`: `how` is `DONE`, `NOT_STARTED` or
    `INCOMPLETE`, and `words` says what came of it. Only the block's yes-or-no facts are read,
    never what a command printed."""
    block = block or {}
    if block.get("build_skipped"):
        return NOT_STARTED, "the run's time was used up"
    if block.get("timed_out"):
        return INCOMPLETE, "it ran out of time"
    if not block.get("ok"):
        return INCOMPLETE, "it ran into a problem"
    built = block.get("build_ok")
    if built is False:
        return DONE, "the repository did not build"
    if built is None:
        return INCOMPLETE, _could_not_build(block)
    ran = block.get("build_and_tests_ran")
    if ran:
        return DONE, "built, tests ran"
    if ran is None and block.get("tests_discovered"):
        return DONE, "built, tests listed"
    return DONE, "built, no tests ran"


#: How many incomplete repositories the summary names before it points to the log instead.
NAMED = 10


def _repositories(count: int) -> str:
    return f"{count} {'repository' if count == 1 else 'repositories'}"


def failure_kind(exc: BaseException) -> str | None:
    """`DISK_FULL` for a full disk, `OUT_OF_MEMORY` for `MemoryError`, else None: the two
    failures that are the machine's, not this tool's, and have their own words."""
    if isinstance(exc, MemoryError):
        return OUT_OF_MEMORY
    if isinstance(exc, OSError) and exc.errno == errno.ENOSPC:
        return DISK_FULL
    return None


def failure_words(kind: str, resume: str | None = None) -> str:
    """The one plain sentence, naming the fix, for a failure `failure_kind` named. `resume`
    is the command that carries on, when the caller has it."""
    then = f"then run: {resume}" if resume else "then resume."
    if kind == DISK_FULL:
        return f"the disk is full. Free some space, {then}"
    return (
        "the computer ran out of memory. Close other programs, or use --build discover "
        f"for this repository on its own, {then}"
    )


def resume_command(out_dir: Path) -> str:
    return f"hazina-review --resume {shlex.quote(str(out_dir))}"


def support_line(out_dir: Path) -> str:
    return f"If you need help, email {Path(out_dir) / LOG_NAME} to {SUPPORT_ADDRESS}."


def _dash(stream) -> str:
    try:
        "—".encode(getattr(stream, "encoding", None) or "ascii")
    except (UnicodeEncodeError, LookupError):
        return "-"
    return "—"


def _stopped(kind: str, provider: str, model: str | None, detail: str | None) -> list[str]:
    """The first line of a stop message, and what to do before resuming."""
    name = registry.display_name(provider)
    if kind == "rate_limited":
        return [
            f"The run stopped: your {name} account reached its usage limit.",
            "When the limit resets, carry on with:",
        ]
    if kind == "auth":
        return [
            f"The run stopped: {name} refused the sign-in. You are not signed in, or the "
            "sign-in has expired.",
            "Sign in with:",
            f"    {registry.login_command(provider)}",
            "then carry on with:",
        ]
    if kind == "model_unavailable":
        return [
            f"The run stopped: this {name} account cannot use the model {model}.",
            "Once the account can use it, carry on with:",
        ]
    if kind == "cli_missing":
        return [
            f"The run stopped: {detail}"
            if detail
            else f"The run stopped: the `{provider}` command could not be found or started.",
            f"Install `{provider}`, make sure it is on your PATH, and sign in. Then carry on with:",
        ]
    if kind == NOT_ISOLATED:
        first = (
            f"The run stopped: {detail}"
            if detail
            else (
                f"The run stopped: the installed `{provider}` command lacks a safety switch this "
                "tool needs."
            )
        )
        return [first, f"Upgrade `{provider}` to its latest version if needed. Then carry on with:"]
    if kind == DISK_FULL:
        return [
            "The run stopped: the disk is full.",
            "Free some space, then carry on with:",
        ]
    return ["The run was stopped with Ctrl-C.", "To carry on where it stopped:"]


def report(done: dict, stream=None) -> tuple[list[str], int]:
    """The end of a run as the person reads it, and the exit code.

    0 when every repository is done; 1 when the run went to the end and some repository is
    not; 2 when it stopped early (to be resumed). A refusal (2) and a crash (3) are the
    command line's.
    """
    stream = stream or sys.stderr
    dash = _dash(stream)
    repos: list[Repo] = done["repos"]
    out_dir, provider, model = done["out_dir"], done["provider"], done["model"]
    kind = done["stop_kind"]
    finished = sum(repo.state == DONE for repo in repos)
    unfinished = [repo for repo in repos if repo.state == INCOMPLETE]
    waiting = sum(repo.state == NOT_STARTED for repo in repos)
    # A count, then only what needs attention: a batch can be hundreds long, and a line per
    # repository buries the few that did not complete. The log keeps every one.
    if finished == len(repos):
        done = "done" if len(repos) == 1 else f"all {_repositories(len(repos))} done"
        return ["", f"Summary: {done}."], 0
    counts = f"Summary: {finished} of {_repositories(len(repos))} done"
    counts += f", {len(unfinished)} incomplete" if unfinished else ""
    counts += f", {waiting} not started" if waiting else ""
    lines = ["", counts + "."]
    for repo in unfinished[:NAMED]:
        lines.append(f"  {repo.folder} {dash} {reason(repo.kind, provider, model)}")
    if len(unfinished) > NAMED:
        lines.append(f"  and {len(unfinished) - NAMED} more, listed in {Path(out_dir) / LOG_NAME}")
    resume = f"    {resume_command(out_dir)}"
    lines.append("")
    if kind is not None:
        first, *todo = _stopped(kind, provider, model, done.get("stop_detail"))
        kept = (
            f"Nothing that was finished is lost: the zip holds the {finished} finished "
            f"{'repository' if finished == 1 else 'repositories'}."
            if finished
            else "Nothing had finished yet."
        )
        lines += [first, kept, *todo, resume]
        if kind == "model_unavailable":
            lines += [
                "Or start a new run with --model <a model your account can use> and a new",
                "--out. A resumed run always keeps the model it started with, so that every",
                "result in one batch comes from one model.",
            ]
    else:
        lines += [
            "Some repositories did not complete. What could be measured is written, and",
            "counts that could not be measured are left empty. To try just those again:",
            resume,
        ]
    lines.append(support_line(out_dir))
    return lines, 2 if kind is not None else 1


# --- the progress file -------------------------------------------------------------------------


class NoProgress(ValueError):
    """There is no run here that can be carried on, and the message says why."""


@dataclass
class Repo:
    """One repository of a batch, as the progress file keeps it. `packed` says whether its
    folder goes into the zip."""

    path: str
    folder: str
    state: str = NOT_STARTED
    kind: str | None = None
    packed: bool = False
    #: How many times this repository was begun without ending. Zero once it ends.
    started_count: int = 0


@dataclass
class Progress:
    out_dir: Path
    options: dict
    repos: list[Repo]
    stopped: str | None = None
    tool_version: str = __version__

    @property
    def path(self) -> Path:
        return self.out_dir / PROGRESS_NAME

    def save(self) -> None:
        """Written whole to a new file beside it and moved into place, so a run killed
        part-way through leaves either the last copy or this one, never half of one."""
        document = {
            "format": PROGRESS_FORMAT,
            "tool_version": self.tool_version,
            "updated_at": datetime.now(UTC).isoformat(timespec="seconds"),
            "options": self.options,
            "stopped": self.stopped,
            "repos": [asdict(repo) for repo in self.repos],
        }
        temporary = self.out_dir / f".{PROGRESS_NAME}.tmp-{os.getpid()}"
        check_run_file(self.path)
        # The temporary name is this run's alone. Whatever an earlier run left there is only
        # unnamed, which never touches what a link or a second name points at; the file is
        # then made new, and refused if anything else is there by the time it is opened.
        try:
            os.unlink(temporary)
        except FileNotFoundError:
            pass
        fd = _open_own(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                handle.write(json.dumps(document, indent=2) + "\n")
                handle.flush()
                os.fsync(handle.fileno())
            check_run_file(self.path)
            os.replace(temporary, self.path)
        except BaseException:
            Path(temporary).unlink(missing_ok=True)
            raise

    @classmethod
    def load(cls, out_dir: Path) -> Progress:
        out_dir = Path(out_dir).expanduser().resolve()
        path = out_dir / PROGRESS_NAME
        start_new = "Start a new run by naming the repositories instead."
        # When the file cannot be read, the repositories it named are not known either.
        fresh = "To start fresh, run: hazina-review <the same repositories> --out <a new folder>"
        if path.is_symlink() or (path.exists() and not path.is_file()):
            raise NoProgress(f"{path} is not a regular file, so it is not read. {start_new}")
        if not path.is_file():
            raise NoProgress(
                f"There is nothing to resume in {out_dir}: no earlier run left its progress "
                f"file ({PROGRESS_NAME}) there. Check the folder you gave. {start_new}"
            )
        try:
            document = json.loads(path.read_text(encoding="utf-8"))
            # A run recorded before the build check was part of a review ran without one.
            recorded = {**BUILD_OPTIONS, **document["options"]}
            options = {key: recorded[key] for key in RECORDED}
            repos = [
                Repo(
                    path=str(item["path"]),
                    folder=str(item["folder"]),
                    state=str(item["state"]),
                    kind=item.get("kind"),
                    packed=bool(item.get("packed")),
                    started_count=int(item.get("started_count", 0)),
                )
                for item in document["repos"]
            ]
            version = str(document["tool_version"])
        except (OSError, ValueError, KeyError, TypeError):
            raise NoProgress(
                f"There is nothing to resume in {out_dir}: its progress file could not be "
                f"read. {fresh}"
            ) from None
        if options["provider"] not in registry.PROVIDERS or not repos:
            raise NoProgress(f"The progress file in {out_dir} is not one this tool wrote. {fresh}")
        if version != __version__:
            raise NoProgress(
                f"The run in {out_dir} was started with hazina-review {version}, and this is "
                f"{__version__}. Results in one batch must come from one version, so start a "
                "new run with a new --out."
            )
        return cls(out_dir=out_dir, options=options, repos=repos)


# --- the folder lock ---------------------------------------------------------------------------

#: Output folders this process holds the lock of: a run that takes it again, as the command line
#: and then the run itself both do, is the same run.
_HELD: set[str] = set()
#: A lock whose owner cannot be asked is taken over only once this old. A lock that cannot be
#: read, which only a crash between its creation and its first write leaves, once a minute old.
STALE_SECONDS = 24 * 60 * 60
UNREADABLE_STALE_SECONDS = 60


def _running(pid: int) -> bool | None:
    """Whether process `pid` on this machine is running; None where that cannot be asked."""
    if os.name == "nt":
        return None
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True  # it exists; it is someone else's
    except OSError:
        return None
    return True


def _lock_is_stale(path: Path) -> bool:
    """Whether the lock at `path` was left by a run that is gone."""
    try:
        age = time.time() - os.lstat(path).st_mtime
    except FileNotFoundError:
        return True  # released since it was seen
    except OSError:
        return False
    try:
        pid_text, host, *_ = path.read_text(encoding="utf-8").splitlines()
        pid = int(pid_text)
    except FileNotFoundError:
        return True
    except (OSError, ValueError):
        return age > UNREADABLE_STALE_SECONDS
    if host == socket.gethostname():
        alive = _running(pid)
        if alive is not None:
            return not alive
    return age > STALE_SECONDS


def _try_lock(path: Path) -> bool:
    try:
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | _NOFOLLOW, 0o600)
    except FileExistsError:
        return False
    with os.fdopen(fd, "w", encoding="utf-8") as handle:
        handle.write(f"{os.getpid()}\n{socket.gethostname()}\n")
    return True


_BUSY = (
    "another hazina-review run is using this folder. If you are sure no other run is going, "
    "delete {lock}."
)


def _home_form(path: Path) -> str:
    """`path` with the home folder written `~`."""
    text = str(path)
    home = str(Path.home())
    return "~" + text[len(home) :] if len(home) > 1 and text.startswith(home) else text


_UNWRITABLE = "the output folder cannot be written here. Choose another directory with --out."


@contextmanager
def lock(out_dir: Path):
    """Hold `out_dir` for one run. A second run in the folder is refused, naming why. A lock
    whose run is gone (killed, crashed, the computer switched off) is taken over and logged, so
    it never stops a resume. Released on the way out, whatever ends the run."""
    from hazina_review.run import Refused  # run imports this module

    out_dir = Path(out_dir).expanduser().resolve()
    key = str(out_dir)
    if key in _HELD:
        yield
        return
    # The folders this makes, outermost first, so that a run that wrote nothing leaves none.
    made: list[Path] = []
    ancestor = out_dir
    while not ancestor.exists() and ancestor != ancestor.parent:
        made.insert(0, ancestor)
        ancestor = ancestor.parent
    try:
        out_dir.mkdir(parents=True, exist_ok=True)
    except (FileExistsError, NotADirectoryError):
        raise Refused(f"{out_dir} is not a folder. Choose another directory with --out.") from None
    except PermissionError:
        raise Refused(_UNWRITABLE) from None
    path = out_dir / LOCK_NAME
    check_run_file(path)
    took_over = False
    for _ in range(3):
        try:
            made_lock = _try_lock(path)
        except PermissionError:
            raise Refused(_UNWRITABLE) from None
        if made_lock:
            break
        check_run_file(path)
        if not _lock_is_stale(path):
            raise Refused(_BUSY.format(lock=_home_form(path)))
        path.unlink(missing_ok=True)
        took_over = True
    else:
        raise Refused(_BUSY.format(lock=_home_form(path)))
    _HELD.add(key)
    try:
        if took_over:
            try:
                Log(out_dir).write("took over a lock left by a run that stopped")
            except (OSError, ValueError):
                pass  # the note is not worth stopping the run for
        yield
    except BaseException:
        made = []  # a crash's record goes in this folder, so it stays
        raise
    finally:
        _HELD.discard(key)
        path.unlink(missing_ok=True)
        for folder in reversed(made):
            try:
                folder.rmdir()  # only when empty: a run that wrote nothing leaves nothing
            except OSError:
                break


# --- the support log ---------------------------------------------------------------------------

_EMAIL = re.compile(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+")
#: What a credential tends to look like on its own: a known prefix, a signed web token, or a
#: long run of letters and digits mixed that is not a plain identifier such as a folder's id.
_TOKENS = re.compile(
    r"\b(?:sk|pk|rk|tok|ghp|gho|ghs|ghu|github_pat|xox[abpr])[-_][A-Za-z0-9_\-]{8,}"
    r"|\beyJ[A-Za-z0-9_\-]{10,}(?:\.[A-Za-z0-9_\-]+)*"
    r"|\b(?![0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\b)"
    r"(?=[A-Za-z0-9_\-]*\d)(?=[A-Za-z0-9_\-]*[A-Za-z])[A-Za-z0-9_\-]{32,}"
)
#: Environment variables whose values are never written, by the shape of their names.
_SECRET_NAMES = re.compile(r"KEY|TOKEN|SECRET|PASS|AUTH|CREDENTIAL|COOKIE|SESSION", re.I)


def _secret_values() -> list[str]:
    named = {name for names in registry.AUTH_VARS.values() for name in names}
    values = {
        value
        for name, value in os.environ.items()
        if (name in named or _SECRET_NAMES.search(name)) and len(value) >= 6
    }
    return sorted(values, key=len, reverse=True)


def scrub(text: str) -> str:
    """`text` with every secret-shaped thing taken out: the values of credential variables,
    email addresses, token-shaped strings; and the home directory written as `~`."""
    for value in _secret_values():
        text = text.replace(value, "[removed]")
    home = str(Path.home())
    if len(home) > 1:
        text = text.replace(home, "~")
    text = _EMAIL.sub("[email address removed]", text)
    return _TOKENS.sub("[removed]", text)


#: Any path left in a crash message: a quoted string holding a slash, or a word holding a slash,
#: a backslash or a `~` that starts a home path (which covers a drive letter and a relative
#: path). An unquoted path may hold spaces and we cannot tell where it ends, so it takes
#: everything to the next quote or the end of the message (an apostrophe inside a word does not
#: end it). Bare names with no slash stay.
_PATHS = re.compile(
    r"""(['"])(?:(?!\1).)*[/\\](?:(?!\1).)*\1"""
    r"""|(?<![^\s'"])[^\s'"]*(?:[/\\]|~(?=[\w.-]*[/\\]))(?:[^'"]|(?<=\w)'(?=\w))*"""
)

#: The longest a crash's message is kept: enough to name the cause, too short to carry much.
CRASH_MESSAGE_LIMIT = 200


def crash_record(exc: BaseException, repo: Path | list[Path] | None) -> list[str]:
    """What the log keeps of a crash in our own code: the exception's type, each frame of ours
    (module, function, line; innermost last; never a file path), and the message with every
    secret taken out, the repository's path and anything below it written `<repo>`, and
    the whole cut short."""
    lines = [f"error: {type(exc).__name__}"]
    tb = exc.__traceback__
    while tb is not None:
        module = tb.tb_frame.f_globals.get("__name__") or ""
        if module.split(".")[0] in ("hazina_review", "hazina_scan"):
            lines.append(f"where: {module}.{tb.tb_frame.f_code.co_name}:{tb.tb_lineno}")
        tb = tb.tb_next
    if isinstance(exc, OSError) and exc.errno is not None:
        # Its file names are the client's: only the number and the system's words are kept.
        message = f"[Errno {exc.errno}] {exc.strerror}"
    else:
        message = str(exc)
    # Cut first: the steps below must not run long on a huge message. The paths swallow to the
    # end, so what is cut off never carries one past the final limit. When the cut falls inside
    # a word, that word goes too: a piece of a secret is no longer recognised as one.
    if len(message) > CRASH_MESSAGE_LIMIT * 5:
        kept = message[: CRASH_MESSAGE_LIMIT * 5].rsplit(None, 1)
        message = kept[0] if len(kept) == 2 else ""
    message = " ".join(message.split())
    if repo is not None:
        # Before the scrub, which would turn a path under the home folder into `~/...`. The
        # path and what follows it up to a quote or the end: a file's name is the client's, and a
        # name with spaces has no end we can find.
        repos = repo if isinstance(repo, (list, tuple, set)) else [repo]
        forms = {f for r in repos for f in (str(r), str(Path(r).resolve()))}
        for form in sorted(forms, key=len, reverse=True):
            message = re.sub(re.escape(form) + r"[^'\"]*", "<repo>", message)
    # The scrub first, so a secret holding a slash is removed whole, not cut at the slash.
    message = _PATHS.sub("<path>", scrub(message))
    lines.append(f"message: {message[:CRASH_MESSAGE_LIMIT]}")
    return lines


#: The variables a provider command may need to find its sign-in or its settings. The log says
#: of each whether it is set and whether a provider command is handed it: the name and a yes or
#: no, never the value. Enough to see, on a machine nobody here can reach, what a command that
#: cannot find its sign-in was and was not given.
ENVIRONMENT_NAMES = (
    "HOME",
    "USER",
    "LOGNAME",
    "TMPDIR",
    "USERPROFILE",
    "XDG_CONFIG_HOME",
    "CLAUDE_CONFIG_DIR",
    "CODEX_HOME",
)


def environment_lines(provider: str) -> list[str]:
    """Two lines for the log: the provider-relevant variables, then the provider's own sign-in
    variables, each by name with whether it is set and whether the command is handed it."""
    handed = registry.provider_env(provider)

    def said(name: str) -> str:
        if not os.environ.get(name):
            return f"{name}: not set"
        return f"{name}: set, {'passed' if name in handed else 'not passed'}"

    return [
        "provider environment (names only): " + "; ".join(said(name) for name in ENVIRONMENT_NAMES),
        "provider sign-in variables (names only): "
        + "; ".join(said(name) for name in registry.AUTH_VARS[provider]),
    ]


def _system() -> str:
    """The operating system, and on a Mac the macOS version, which the kernel's does not say."""
    said = f"{platform.system()} {platform.release()} ({platform.machine()})"
    mac = platform.mac_ver()[0] if sys.platform == "darwin" else ""
    return f"{said}, macOS {mac}" if mac else said


def provider_version(executable: str) -> str:
    return registry.version_line(executable) or "unknown"


def _git_version() -> str:
    from hazina_review import preflight  # preflight's own check, asked again here

    return preflight.check_git().says.rstrip(".")


class Log:
    """The support log: appended to, never rewritten, one timestamped line at a time, and
    every line scrubbed on its way in."""

    def __init__(self, out_dir: Path) -> None:
        self.path = Path(out_dir) / LOG_NAME
        self._lock = threading.Lock()
        check_run_file(self.path)

    def _append(self, lines: list[str]) -> None:
        text = "".join(f"{line}\n" for line in lines)
        with self._lock:
            fd = _open_own(self.path, os.O_WRONLY | os.O_APPEND | os.O_CREAT)
            with os.fdopen(fd, "a", encoding="utf-8") as handle:
                handle.write(text)

    def write(self, message: str) -> None:
        stamp = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
        self._append([f"{stamp} {scrub(line)}" for line in str(message).splitlines() or [""]])

    def begin(
        self,
        *,
        resumed: bool,
        provider: str,
        executable: str,
        options: dict,
        out_dir: Path,
        repos: list[Repo],
        checklist,
    ) -> None:
        stamp = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
        kind = "resumed" if resumed else "new"
        self._append(["", f"==== hazina-review run started {stamp} ({kind} run) ===="])
        self.write(f"tool: hazina-review {__version__}")
        self.write(f"system: {_system()}")
        self.write(f"python: {platform.python_version()}")
        self.write(f"git: {_git_version()}")
        self.write(f"provider: {provider}, version {provider_version(executable)}")
        for line in environment_lines(provider):
            self.write(line)
        self.write(
            f"options: model {options['model']}, budget {options['budget_seconds']}s, task "
            f"ceiling {options['mine_n']}, census limit {options['census_timeout']}s, mining "
            f"limit {options['mine_timeout']}s"
        )
        level = options.get("build_level", "none")
        if level == "none":
            self.write("build check: none")
        else:
            self.write(
                f"build check: {level}, its share {options['build_budget_seconds']}s, a full "
                f"attempt {options['full_attempt_seconds']}s, one command "
                f"{options['timeout_build']}s, up to {options['max_build_projects']} projects"
            )
        self.write(f"output: {out_dir}")
        states = ", ".join(f"{repo.folder} ({repo.state})" for repo in repos)
        self.write(f"repositories: {len(repos)}: {states}")
        for result in checklist or []:
            self.write(f"check {result.state}: {result.name}: {result.says}")
