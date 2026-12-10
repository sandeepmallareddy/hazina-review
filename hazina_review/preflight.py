"""What has to be true on this machine before a run starts, checked and said one line each.

The provider command, its sign-in, its sandbox, git and the output directory are outside this
tool's control, and each can stop a run part of the way through, after money has been spent.
So each is checked first, in order, and every check that fails says what to do about it. The
last check starts one small real session, built exactly as a run's turns are built, and asks
the model to read a file back: the only way to learn that the account, the model and the file
tools all work. It costs a little, and `--skip-model-check` leaves it out.

Nothing a provider command prints is repeated here. A status answer can name an account, an
organisation or an address, and a refusal can quote a key; only a yes or no, or the kind of
failure, is kept.
"""

from __future__ import annotations

import json
import os
import re
import secrets
import shutil
import socket
import stat
import subprocess
import tempfile
import threading
from dataclasses import dataclass
from pathlib import Path
from typing import TextIO
from urllib.parse import urlsplit

from hazina_review import support
from hazina_review.lanes.census import classify, envelope_error
from hazina_review.providers import ask as ask_mod
from hazina_review.providers import registry
from hazina_scan import cli as scan
from hazina_scan import env, fileguard, objects
from hazina_scan import git as scan_git
from hazina_scan.build import audit as build_audit
from hazina_scan.build import discover as build_discover
from hazina_scan.build import ecosystems as build_ecosystems
from hazina_scan.build import probe as build_probe
from hazina_scan.build import runtime as build_runtime

OK = "ok"
FAILED = "failed"
SKIPPED = "skipped"
WARNING = "warning"
MARKS = {OK: "✓", FAILED: "✗", SKIPPED: "–", WARNING: "!"}
#: For a terminal that cannot print the marks above.
PLAIN_MARKS = {OK: "+", FAILED: "x", SKIPPED: "-", WARNING: "!"}

INSTALLED = "Provider command"
FLAGS = "Required flags"
SIGNED_IN = "Signed in"
SANDBOX = "Sandbox"
GIT = "git"
REPO = "Repository"
OUTPUT = "Output directory"
MODEL = "Model"
BUILD = "Build check"
DISK = "Disk space"
MEMORY = "Memory"
NETWORK = "Network"
TOOLS = "Build tools"

#: Said before every run that builds: the check changes the checkout it runs in.
BUILD_WARNING = (
    "The build check runs each repository's own install, build and test commands and changes "
    "the checkout. Run it on a throwaway copy."
)
NO_BUILD_WARNING = (
    "The build check is skipped. The build and test results stay empty, and that severely "
    "lowers the value of your repositories."
)
NO_BUILD_FIX = "Leave out --no-build unless a project truly cannot be built on this computer."

#: Ubuntu 23.10 and later set this to 1, which stops an unconfined program such as the
#: second command's bundled bubblewrap from using the user namespaces its sandbox needs.
APPARMOR_SWITCH = Path("/proc/sys/kernel/apparmor_restrict_unprivileged_userns")

#: The model session's ceiling, in seconds.
MODEL_SECONDS = 120
PROBE_NAME = "hazina-review-check.txt"


@dataclass(frozen=True)
class Result:
    """One line of the checklist: what was checked, how it went, one sentence, and on a
    failure or a warning the one thing to do next."""

    name: str
    state: str
    says: str
    fix: str | None = None
    #: Written to the support log with the rest, but not shown on the screen.
    log_only: bool = False


def _skipped(name: str, why: str) -> Result:
    return Result(name, SKIPPED, why)


def _unchecked(exc: BaseException) -> str:
    """Why a warning-only check was not made: the exception's type, never its words."""
    return f"Skipped: could not be checked ({type(exc).__name__})."


def _guarded(name: str, check, *args) -> list[Result]:
    """The results of a warning-only `check`, or one SKIPPED line if it raises. A check that
    only warns must never be the thing that stops a run."""
    try:
        found = check(*args)
    except Exception as exc:  # noqa: BLE001 -- see above
        return [_skipped(name, _unchecked(exc))]
    return found if isinstance(found, list) else [found] if found is not None else []


# --- 1 to 4: the provider command -------------------------------------------------------------


def check_installed(provider: str) -> tuple[Result, str | None]:
    try:
        executable = registry.resolve(provider)
    except registry.ProviderUnavailable:
        return (
            Result(
                INSTALLED,
                FAILED,
                f"The `{provider}` command was not found on this machine.",
                f"Install `{provider}`, make sure it is on your PATH, and sign in.",
            ),
            None,
        )
    return Result(INSTALLED, OK, f"`{provider}` is installed at {executable}."), executable


def check_flags(provider: str, executable: str) -> Result:
    absent = registry.missing_flags(provider, executable)
    if absent:
        return Result(
            FLAGS,
            FAILED,
            f"The installed `{provider}` does not offer {', '.join(absent)}.",
            f"Upgrade `{provider}` to its latest version{registry.floor_hint(provider)}.",
        )
    return Result(FLAGS, OK, "The installed version offers every flag this tool needs.")


def check_signed_in(provider: str, executable: str) -> Result:
    keys = registry.api_key_names(provider)
    if registry.api_key_set(provider):
        return Result(SIGNED_IN, OK, "An API key for this provider is set in the environment.")
    login = registry.login_command(provider)
    answer = registry.signed_in(provider, executable)
    if answer is True:
        return Result(SIGNED_IN, OK, f"`{provider}` says it is signed in.")
    if answer is False and registry.signed_in(provider, executable, operator_env=True) is True:
        # Signed in as the operator sees it, signed out as this tool starts the command: the
        # command needs something from the environment this tool does not hand it.
        return Result(
            SIGNED_IN,
            FAILED,
            f"`{provider}` is signed in, but hazina-review cannot see the sign-in on this "
            "computer.",
            "This is a problem with hazina-review, not your account. Please copy these check "
            f"results into an email to {support.SUPPORT_ADDRESS} so we can fix it.",
        )
    if answer is False:
        return Result(
            SIGNED_IN,
            FAILED,
            f"`{provider}` says it is not signed in.",
            f"Sign in with `{login}`" + (f", or set {' or '.join(keys)}." if keys else "."),
        )
    return Result(
        SIGNED_IN,
        WARNING,
        f"Could not verify the sign-in: this version of `{provider}` did not answer a status "
        "request.",
        f"Make sure you are signed in (`{login}`); the model check below will confirm it.",
    )


def check_sandbox(provider: str, executable: str) -> Result:
    if not registry.has_sandbox(provider):
        return _skipped(SANDBOX, "Not applicable: this command's file tools need no sandbox.")
    works = registry.sandbox_works(provider, executable)
    if works is None:
        return _skipped(SANDBOX, "Not checked on this platform.")
    if works:
        return Result(SANDBOX, OK, f"`{provider}`'s sandbox can read files.")
    return Result(
        SANDBOX,
        FAILED,
        f"`{provider}`'s own sandbox cannot run a command here, so its model could not read "
        "any file.",
        _sandbox_fix(provider, executable),
    )


def _apparmor_restricts() -> bool:
    try:
        return APPARMOR_SWITCH.read_text().strip() == "1"
    except OSError:
        return False


def _bwrap_in_use(provider: str, executable: str) -> Path | None:
    """The bubblewrap the command actually runs: the system's when there is one (traced on
    Ubuntu 24.04, the command runs it even though it ships its own), otherwise the copy
    bundled beside its installation. The profile has to name the program that runs."""
    system = shutil.which("bwrap")
    if system:
        return Path(system)
    try:
        real = Path(os.path.realpath(executable))
    except (OSError, ValueError):
        return None
    for parent in list(real.parents)[:4]:
        for pattern in (
            f"node_modules/@openai/*/vendor/*/{provider}-resources/bwrap",
            f"vendor/*/{provider}-resources/bwrap",
        ):
            found = sorted(parent.glob(pattern))
            if found:
                return found[0]
    return None


def _sandbox_fix(provider: str, executable: str) -> str:
    other = registry.PROVIDERS[0]
    instead = f"Or run with `--provider {other}`, which needs no sandbox setup on this machine."
    bwrap = _bwrap_in_use(provider, executable) if _apparmor_restricts() else None
    if bwrap is None:
        return (
            "Allow programs to create user namespaces on this machine, then check with "
            f"`{provider} sandbox -- ls`.\n{instead}"
        )
    name = f"{provider}-bwrap"
    target = f'\\"{bwrap}\\"' if " " in str(bwrap) else str(bwrap)
    profile = f"/etc/apparmor.d/{name}"
    # One command, one password prompt. Two lines pasted together let the second be read as
    # the password for the first; and a here-document's closing word would not end it once
    # pasted with the indentation it is shown with.
    command = (
        'sudo sh -c \'printf "%s\\n" "abi <abi/4.0>," "include <tunables/global>" '
        f'"profile {name} {target} flags=(unconfined) {{" "  userns," "}}" > {profile} '
        f"&& apparmor_parser -r {profile}'"
    )
    undo = f"sudo sh -c 'apparmor_parser -R {profile} && rm {profile}'"
    return "\n".join(
        [
            "This system's AppArmor stops the sandbox from creating user namespaces. An",
            "administrator can allow it for the sandbox program, once, with this one command:",
            "",
            f"  {command}",
            "",
            f"Then check with `{provider} sandbox -- ls`. To undo it later:",
            f"  {undo}",
            instead,
        ]
    )


def provider_checks(provider: str) -> list[Result]:
    """Checks 1 to 4. A command that is not there skips the three that would ask it."""
    installed, executable = check_installed(provider)
    if executable is None:
        why = "Skipped: the command is not installed."
        return [installed, _skipped(FLAGS, why), _skipped(SIGNED_IN, why), _skipped(SANDBOX, why)]
    return [
        installed,
        check_flags(provider, executable),
        check_signed_in(provider, executable),
        check_sandbox(provider, executable),
    ]


# --- 5 and 6: git, the repositories and the output directory ----------------------------------

#: The oldest git this tool runs on. The newest feature any git call here needs sets it:
#: the trailers `separator=` option in `%(trailers:key=...,valueonly,separator=...)`, used by the
#: sourcing log: it is in git's pretty-formats documentation at v2.22.0 and not at v2.21.0.
#: Older ones asked for: `%cs` (2.21), `cat-file --batch-all-objects --unordered` (2.19),
#: `rev-parse --is-shallow-repository` (2.15), `log --date=format:` (2.6).
GIT_MINIMUM = (2, 22)


def check_git() -> Result:
    fix = "Install git and make sure it is on your PATH."
    found = shutil.which("git")
    if not found:
        return Result(GIT, FAILED, "git was not found on this machine.", fix)
    try:
        asked = subprocess.run(
            [found, "--version"],
            env=env.build_env(domain=env.STATIC),
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=20,
            shell=False,
        )
    except (subprocess.SubprocessError, OSError):
        return Result(GIT, FAILED, "git is there but would not start.", fix)
    if asked.returncode != 0:
        return Result(GIT, FAILED, "git is there but would not start.", fix)
    said = (asked.stdout or "git").strip().splitlines()[0]
    found_version = re.search(r"(\d+)\.(\d+)", said)
    # A version that cannot be read is not a reason to refuse a git that may work.
    if found_version and tuple(map(int, found_version.groups())) < GIT_MINIMUM:
        wanted = ".".join(map(str, GIT_MINIMUM))
        return Result(
            GIT,
            FAILED,
            f"{said} is older than {wanted}, the oldest this tool can use.",
            f"Update git to {wanted} or newer.",
        )
    return Result(GIT, OK, said + ".")


def check_repo(raw: Path) -> Result:
    path = Path(raw).expanduser().resolve()
    name = f"{REPO} {path.name}"
    if not path.is_dir():
        return Result(name, FAILED, f"{path} is not a folder.", "Check the path and try again.")
    if not scan.is_git_repo(path):
        return Result(
            name,
            FAILED,
            f"not a git repository: {path}",
            "Pass the top folder of a git checkout.",
        )
    if not env.run_git(path, "rev-parse", "--verify", "--quiet", "HEAD^{commit}").strip():
        # A warning and not a stop: the run still measures it, and writes its review as not
        # completed, while the other repositories named with it are reviewed as usual.
        return Result(
            name,
            WARNING,
            f"{path} has nothing committed, so its review will not complete.",
            "Commit your work at least once, then run this again.",
        )
    return Result(name, OK, f"{path} is a git repository with commits.")


def check_uncommitted(raw: Path) -> Result | None:
    """A warning when a repository the build check will run in has changes not yet committed,
    or None. Only files git already tracks are asked about.

    No git command here compares the working tree: any that does may read a file's contents
    and so run a clean filter the repository's configuration names (`git status` does).
    Staged changes come from the index against HEAD; unstaged ones from each tracked file's
    size and modified time as the index recorded them, against the file on disk."""
    path = Path(raw).expanduser().resolve()
    staged = env.run_git(path, "diff-index", "--cached", "--name-only", "HEAD", "--").strip()
    if not staged and not _tracked_files_changed(path):
        return None
    return Result(
        f"{REPO} {path.name}",
        WARNING,
        f"{path} has uncommitted changes, and the build check may overwrite them.",
        "Commit or stash them first, or run on a throwaway copy.",
    )


#: One index entry from `git ls-files --debug -z`: the path, then its recorded times and size.
_INDEX_ENTRY = re.compile(
    r"(?:^|\n)([^\0\n]+)\0  ctime: [^\n]*\n  mtime: (\d+):(\d+)\n[^\n]*\n[^\n]*\n  size: (\d+)"
)


def _tracked_files_changed(repo: Path) -> bool:
    """Whether a tracked file is missing, or its size or modified time differs from what the
    index recorded. Reads no file's contents. A file saved again unchanged counts as changed,
    and a change that keeps both size and time is missed: this only decides a warning."""
    for entry in _INDEX_ENTRY.finditer(env.run_git(repo, "ls-files", "--debug", "-z")):
        name, size = entry.group(1), int(entry.group(4))
        mtime_ns = int(entry.group(2)) * 1_000_000_000 + int(entry.group(3))
        try:
            info = (repo / name).lstat()
        except OSError:
            return True
        if stat.S_ISDIR(info.st_mode):
            continue  # a submodule
        on_disk = info.st_mtime_ns
        if mtime_ns % 1_000_000_000 == 0:  # a git that records whole seconds only
            on_disk -= on_disk % 1_000_000_000
        if info.st_size != size or on_disk != mtime_ns:
            return True
    return False


def _nearest_existing(path: Path) -> Path:
    while not path.exists() and path != path.parent:
        path = path.parent
    return path


# --- the machine and the shape of each repository: warnings, but for very low disk ------------

LOW_OUTPUT_DISK = 2 * 1024**3
VERY_LOW_OUTPUT_DISK = 200 * 1024**2
LOW_TEMP_DISK = 5 * 1024**3
LOW_MEMORY = 2 * 1024**3
#: Where Linux says how much memory a program can still get, caches that can be dropped included.
_MEMINFO = Path("/proc/meminfo")
#: Seconds a connection may take, and how long to wait for the thread making it.
CONNECT_SECONDS = 3
_CONNECT_WAIT = CONNECT_SECONDS + 1


def _gb(size: int) -> str:
    return f"{size / 1024**3:.1f} GB"


def _free(path: Path) -> int | None:
    try:
        return shutil.disk_usage(_nearest_existing(Path(os.path.abspath(path)))).free
    except (OSError, ValueError):
        return None


def check_disk(out: Path, build_level: str) -> list[Result]:
    """Free space where the four files are written, and, for a full build, where the build
    check installs. Only the output folder, and only when almost none is left, refuses."""
    results = []
    free = _free(Path(out).expanduser())
    if free is None:
        results.append(_skipped(f"{DISK} (output)", "Skipped: the free space could not be read."))
    elif free < VERY_LOW_OUTPUT_DISK:
        results.append(
            Result(
                f"{DISK} (output)",
                FAILED,
                f"only {_gb(free)} is free where the results are written.",
                "Free some space, or choose another folder with --out.",
            )
        )
    elif free < LOW_OUTPUT_DISK:
        results.append(
            Result(
                f"{DISK} (output)",
                WARNING,
                f"{_gb(free)} is free where the results are written, which is little.",
                "Free some space if the run stops with a write error.",
            )
        )
    else:
        results.append(Result(f"{DISK} (output)", OK, f"{_gb(free)} is free."))
    if build_level == "full":
        free = _free(Path(tempfile.gettempdir()))
        if free is None:
            results.append(_skipped(f"{DISK} (temp)", "Skipped: the free space could not be read."))
        elif free < LOW_TEMP_DISK:
            results.append(
                Result(
                    f"{DISK} (temp)",
                    WARNING,
                    f"{_gb(free)} is free in the temporary folder, and the build check "
                    "installs dependencies there.",
                    "Free some space, or pass --build discover.",
                )
            )
        else:
            results.append(Result(f"{DISK} (temp)", OK, f"{_gb(free)} is free."))
    return results


def _available_memory() -> int | None:
    """Bytes a program can still get, or None where this machine does not say."""
    try:
        for line in _MEMINFO.read_text(encoding="ascii", errors="replace").splitlines():
            if line.startswith("MemAvailable:"):
                return int(line.split()[1]) * 1024
    except (OSError, ValueError, IndexError):
        pass
    try:
        return os.sysconf("SC_AVPHYS_PAGES") * os.sysconf("SC_PAGE_SIZE")
    except (AttributeError, ValueError, OSError):
        return None


def check_memory() -> Result:
    available = _available_memory()
    if available is None:
        return _skipped(MEMORY, "Skipped: this machine does not say how much is free.")
    if available < LOW_MEMORY:
        return Result(
            MEMORY,
            WARNING,
            f"{_gb(available)} of memory is free, which is little for a build.",
            "Close other programs, or pass --build discover.",
        )
    return Result(MEMORY, OK, f"{_gb(available)} is free.")


#: Hosts whose name is not a secret, so a line may say them. Any other is "a private host".
_PUBLIC_HOSTS = ("github.com", "api.github.com", "gitlab.com", "bitbucket.org")
_DEFAULT_PORTS = {"https": 443, "http": 80, "ssh": 22, "git": 9418}


def _endpoint(url: str) -> tuple[str, int] | None:
    """The host and port a remote address connects to, or None for a local path or anything
    this cannot read. The address is plain text from the repository's configuration."""
    url = url.strip()
    if not url or url.startswith("-") or os.path.isabs(url):
        return None
    if "://" in url:
        try:
            parts = urlsplit(url)
            host, port = parts.hostname, parts.port
        except ValueError:
            return None
        default = _DEFAULT_PORTS.get(parts.scheme)
        if not host or (port is None and default is None):
            return None
        return host, port or default
    if scan_git._SCP_LIKE.match(url):  # user@host:path
        host = url.split(":", 1)[0].rsplit("@", 1)[-1]
        if len(host) > 1 and "\\" not in url.split(":", 1)[1][:1]:
            return host, 22
    return None


def _reachable(host: str, port: int) -> bool:
    """Whether a connection opens within the limit. It runs in a thread that is left behind
    if the name lookup, which the socket's own timeout does not cover, never answers."""
    answer: list[bool] = []

    def attempt() -> None:
        try:
            socket.create_connection((host, port), timeout=CONNECT_SECONDS).close()
            answer.append(True)
        except OSError:
            answer.append(False)

    thread = threading.Thread(target=attempt, daemon=True)
    thread.start()
    thread.join(_CONNECT_WAIT)
    return bool(answer and answer[0])


def check_network(repos: list[Path], remote_probe: bool) -> list[Result]:
    """Whether each repository's `origin` host answers, once per host and port, and the
    GitHub API when an origin is on GitHub. Nothing is opened with `remote_probe` off."""
    if not remote_probe:
        return []
    wanted: list[tuple[str, int]] = []
    for repo in repos:
        url = env.run_git(Path(repo), "config", "--get", "remote.origin.url").strip()
        found = _endpoint(url)
        for endpoint in [found] + (
            [("api.github.com", 443)] if found and found[0] == "github.com" else []
        ):
            if endpoint and endpoint not in wanted:
                wanted.append(endpoint)
    results = []
    private = 0
    for host, port in wanted:
        if host in _PUBLIC_HOSTS:
            label = f"{host}:{port}"
        else:
            private += 1
            label = f"private host {private}"
        name = f"{NETWORK} {label}"
        if _reachable(host, port):
            results.append(Result(name, OK, "answered."))
        else:
            results.append(
                Result(
                    name,
                    WARNING,
                    f"did not answer within {CONNECT_SECONDS} seconds: the PR count and public "
                    "check will be empty; pass --no-remote-probe to skip them.",
                    "Check the connection.",
                )
            )
    return results


def _tree_entries(repo: Path, *args: str) -> list[tuple[str, str]]:
    """(the part of each `ls-tree -z` line before the tab, the path) for HEAD."""
    entries = []
    for record in env.run_git(repo, "ls-tree", "-r", "-z", *args, "HEAD").split("\0"):
        head, tab, path = record.partition("\t")
        if tab:
            entries.append((head, path))
    return entries


_LFS_SIGNATURE = b"version https://git-lfs.github.com/spec/v1"
#: A pointer is about 130 bytes; only small files are opened, and only so many.
_LFS_MAX_SIZE = 300
_LFS_MAX_TRIED = 500


def _lfs_pointers_left(repo: Path) -> bool:
    """Whether a file in the checkout is still a Git LFS pointer. Only reads files on disk,
    and only in a repository whose attributes use LFS."""
    if "filter=lfs" not in env.run_git(repo, "show", "HEAD:.gitattributes"):
        return False
    tried = 0
    for head, path in _tree_entries(repo, "-l"):
        mode, _, _, size = head.split()[:4]
        if mode == "160000" or not size.isdigit() or int(size) > _LFS_MAX_SIZE:
            continue
        tried += 1
        if tried > _LFS_MAX_TRIED:
            break
        target = repo / path
        try:
            if not stat.S_ISREG(target.lstat().st_mode):
                continue
            with open(target, "rb") as handle:
                if handle.read(len(_LFS_SIGNATURE)) == _LFS_SIGNATURE:
                    return True
        except OSError:
            continue
    return False


def _submodules_missing(repo: Path) -> bool:
    if not env.run_git(repo, "show", "HEAD:.gitmodules").strip():
        return False
    for head, path in _tree_entries(repo):
        if head.startswith("160000") and not (repo / path / ".git").exists():
            return True
    return False


def check_repo_shape(repo: Path) -> Result | None:
    """A warning when a clone is cut short, so some counts will be empty or low, or None.
    Each problem names its fix. Reads git's answers and, for LFS, small files on disk."""
    path = Path(repo).expanduser().resolve()
    problems: list[tuple[str, str]] = []
    if env.run_git(path, "rev-parse", "--is-shallow-repository").strip() == "true":
        problems.append(("shallow, so only part of the history is there", "git fetch --unshallow"))
    if objects._is_partial_clone(path):
        problems.append(
            (
                "a partial clone, so some file contents are not downloaded",
                "clone it again without --filter",
            )
        )
    if _lfs_pointers_left(path):
        problems.append(("holding Git LFS pointers in place of large files", "git lfs pull"))
    if _submodules_missing(path):
        problems.append(
            ("missing submodules that are not checked out", "git submodule update --init")
        )
    if not problems:
        return None
    return Result(
        f"{REPO} {path.name}",
        WARNING,
        "these counts will be empty or low: the clone is "
        + "; and ".join(what for what, _ in problems)
        + ".",
        "To fix it, run in the repository: " + ", then ".join(how for _, how in problems) + ".",
    )


def check_output(out: Path, repos: list[Path]) -> Result:
    """Whether the output directory can be made and written, and is not a link or inside a
    repository being reviewed. Nothing is created. The repository and link rules are the run's
    own, asked of it rather than repeated here."""
    from hazina_review import run  # the run module imports this one's caller

    fix = "Choose another directory with --out."
    raw = Path(out).expanduser()
    absolute = Path(os.path.abspath(raw))
    if absolute.is_symlink():
        return Result(OUTPUT, FAILED, f"{absolute} is a symbolic link.", fix)
    if absolute.exists() and not absolute.is_dir():
        return Result(OUTPUT, FAILED, f"{absolute} exists and is not a folder.", fix)
    base = _nearest_existing(absolute)
    if not base.is_dir() or not os.access(base, os.W_OK | os.X_OK):
        return Result(OUTPUT, FAILED, f"{absolute} cannot be created or written here.", fix)
    if repos:
        try:
            run._selected([Path(r) for r in repos], absolute.resolve())
        except run.Refused as refused:
            return Result(OUTPUT, FAILED, str(refused), fix)
    return Result(OUTPUT, OK, f"{absolute} can be written.")


# --- 7: one real session ------------------------------------------------------------------


#: Each failure kind: what happened, and what to do. `{login}`, `{model}` and `{seconds}` are
#: filled in.
_KINDS = {
    "rate_limited": (
        "The provider refused the session because of a usage or rate limit.",
        "Wait and try again later, or check your plan's usage limits.",
    ),
    "auth": (
        "The provider refused the sign-in.",
        "Sign in again with `{login}`, then run this again.",
    ),
    "model_unavailable": (
        "The model {model} was refused or does not exist for this account.",
        "Pass a model your account can use with --model.",
    ),
    "timeout": (
        "The model did not answer within {seconds} seconds.",
        "Check your network connection and the provider's status page, then try again.",
    ),
    "crashed": (
        "The provider command stopped before it answered.",
        "Check your network connection, then run the provider command on its own to see its error.",
    ),
    "cli_missing": (
        "The provider command could not be started.",
        "Reinstall the provider command and make sure it is on your PATH.",
    ),
    "no_json": (
        "The provider command answered in a form this tool could not read.",
        "Upgrade the provider command to its latest version.",
    ),
    "unknown": (
        "The provider command failed without saying why.",
        "Run the provider command on its own with this model to see its error.",
    ),
}


def _failed_as(kind: str, provider: str, model: str, seconds: int) -> Result:
    said, fix = _KINDS.get(kind, _KINDS["unknown"])
    filled = {"login": registry.login_command(provider), "model": model, "seconds": seconds}
    return Result(MODEL, FAILED, f"{said.format(**filled)} ({kind})", fix.format(**filled))


def _answer_text(stdout: str, provider: str) -> str:
    key = ask_mod.ANSWER_KEYS.get(provider)
    if not key:
        return stdout
    try:
        envelope = json.loads(stdout)
    except (ValueError, RecursionError):
        return stdout
    said = envelope.get(key) if isinstance(envelope, dict) else None
    return said if isinstance(said, str) else ""


def check_model(provider: str, model: str | None, *, seconds: int = MODEL_SECONDS) -> Result:
    """One small real session, built by the same code, with the same flags, environment and
    model, as every turn of a run: the model is asked to read a file holding a random token and
    reply with it. The token coming back is the pass."""
    model = model or registry.DEFAULT_MODELS[provider]
    if model is None:
        return Result(
            MODEL,
            FAILED,
            f"--provider {provider} requires --model with an explicit model id.",
            "Pass a model your account can use with --model.",
        )
    token = f"hazina-{secrets.token_hex(8)}"
    with tempfile.TemporaryDirectory(prefix="hazina-review-check-") as folder:
        where = Path(folder)
        (where / PROBE_NAME).write_text(token + "\n", encoding="utf-8")
        prompt = (
            f"Read the file {PROBE_NAME} in the folder {where}. Reply with only the text it "
            "contains, and nothing else."
        )
        try:
            turn = ask_mod.ask(provider, model, prompt, where, [], seconds)
        except (registry.ProviderUnavailable, registry.ProviderNotIsolated):
            return _failed_as("cli_missing", provider, model, seconds)
    if turn.ended == "timeout":
        return _failed_as("timeout", provider, model, seconds)
    if turn.ended in ("missing", "unstartable"):
        kind = "cli_missing" if turn.ended == "missing" else "crashed"
        return _failed_as(kind, provider, model, seconds)
    if turn.returncode != 0:
        kind, _ = classify(turn.returncode, turn.stdout, turn.stderr)
        return _failed_as(kind, provider, model, seconds)
    if token in _answer_text(turn.stdout, provider):
        return Result(MODEL, OK, f"{model} answered and read a file.")
    refusal = envelope_error(turn.stdout)
    if refusal:
        kind, _ = classify(0, refusal, "")
        if kind != "unknown":
            return _failed_as(kind, provider, model, seconds)
    return Result(
        MODEL,
        FAILED,
        f"{model} answered, but not with the file's contents, so it may not be able to read files.",
        "Check that the provider command can read files in a folder you name, then try again.",
    )


# --- the tools each repository needs ------------------------------------------------------------

#: How far down a repository, and how many folders, the search for a project kind the build
#: check does not build will go.
_KIND_DEPTH = 6
_KIND_FOLDERS = 5000
_EMPTY = "its build results will be empty"
_AFTER_EMPTY = "Its build results will be empty unless you install it."
_PIP_AUDIT = "Python vulnerability counts will be empty: pipx install pip-audit to include them."


def _unbuilt_kinds(repo: Path) -> list[str]:
    """The project kinds `repo` holds that the build check has no planner for. Discovery does
    not report them, so a `pubspec.yaml` is looked for on its own, shallowly."""
    kinds: list[str] = []
    root = Path(repo)
    visited = 0
    for here, dirs, files in fileguard.walk(root):
        visited += 1
        depth = len(Path(here).relative_to(root).parts)
        dirs[:] = [d for d in dirs if d not in build_discover._IGNORE_DIRS and depth < _KIND_DEPTH]
        if "pubspec.yaml" in files:
            text = fileguard.read_text(Path(here) / "pubspec.yaml", root, 20000)
            kind = "Flutter" if "flutter" in text.lower() else "Dart"
            if kind not in kinds:
                kinds.append(kind)
        if visited >= _KIND_FOLDERS:
            break
    return kinds


def _needs(lane: str, requested: str, found: str | None) -> str:
    said = f"{lane} {requested}".rstrip() if requested else lane
    return f"needs {said}, " + (f"found {found}" if found else "not found")


def check_tools(repos: list[Path], build_level: str, remote_probe: bool) -> list[Result]:
    """For each repository, whether this machine has what the build check will ask of it.

    The build check's own questions, read-only: the projects it would find, the first command
    of each one's plan, and the runtime inside the version window the project declares, all
    under the environment the build check itself runs in. Nothing is built, installed, fetched
    or written. Each runtime lane is searched once and the answer reused for every repository.
    A warning only; the run goes ahead.
    """
    if build_level == "none":
        return []
    results: list[Result] = []
    python_found = False
    cache: dict = {}
    venv_asked: dict[str, bool | None] = {}
    with env.scratch_home() as scratch:
        child = build_probe._scratch_env(scratch)
        for repo in repos:
            folder = Path(repo).name
            said: set[str] = set()

            def warn(text: str, folder: str = folder, said: set[str] = said) -> None:
                if text not in said:
                    said.add(text)
                    results.append(Result(TOOLS, WARNING, f"{folder}: {text}"))

            try:
                try:
                    projects, _ = build_discover.discover_projects(Path(repo))
                except OSError:
                    results.append(_skipped(TOOLS, f"{folder}: could not be read, so not checked."))
                    continue
                for kind in _unbuilt_kinds(repo):
                    warn(f"the build check does not build {kind} projects; {_EMPTY}.")
                if any(p.ecosystem == "python" for p in projects) and (
                    build_audit.pinned_requirements(Path(repo)) is None
                ):
                    results.append(
                        Result(
                            TOOLS,
                            OK,
                            f"{folder}: no fully pinned requirements file at the top, so Python "
                            "vulnerability counts will be empty.",
                            log_only=True,
                        )
                    )
                for project in projects:
                    if project.ecosystem == "python":
                        python_found = True
                    if project.ecosystem not in build_ecosystems.PLANNERS:
                        warn(
                            f"the build check does not build {project.ecosystem} projects; "
                            f"{_EMPTY}."
                        )
                        continue
                    lane = build_ecosystems.ECOSYSTEM_LANE.get(project.ecosystem)
                    rt = (
                        build_runtime.resolve(project.root, child, lanes=(lane,), cache=cache)
                        if lane
                        else build_runtime.Plan()
                    )
                    gone = False
                    for record in rt.records:
                        if record["satisfied"] is False:
                            gone = gone or record["used"] is None
                            warn(
                                f"{_needs(record['lane'], record['requested'], record['used'])}. "
                                f"{_AFTER_EMPTY}"
                            )
                    plan = build_ecosystems.plan_for(
                        project, scratch, child, 0, [], rt, read_only=True
                    )
                    first = (plan.get("locked") or [None])[0]
                    if project.ecosystem == "python" and first and not gone:
                        # The build makes a venv with this same interpreter; ask once per one.
                        if first not in venv_asked:
                            venv_asked[first] = build_ecosystems.python.can_make_venv(
                                first, scratch, plan["env"]
                            )
                        if venv_asked[first] is False:
                            warn(
                                "needs Python's venv module (on Debian or Ubuntu: install "
                                "python3-venv, or python3.X-venv for your Python version). "
                                f"{_AFTER_EMPTY}"
                            )
                    if first and not gone:
                        if not build_runtime.which(first, plan["env"]) and not Path(first).exists():
                            warn(f"{_needs(Path(first).name, '', None)}. {_AFTER_EMPTY}")
            except Exception as exc:  # noqa: BLE001 -- a warning must not stop a run
                results.append(_skipped(TOOLS, f"{folder}: {_unchecked(exc)}"))
    if python_found and remote_probe and build_audit.find_pip_audit(child) is None:
        results.append(Result(TOOLS, WARNING, _PIP_AUDIT))
    return results


# --- the whole list ---------------------------------------------------------------------------


def run_checks(
    provider: str,
    model: str | None,
    repos: list[Path],
    out: Path,
    *,
    model_check: bool = True,
    build_level: str = "none",
    remote_probe: bool = True,
) -> list[Result]:
    """Every check, in order. The paid one is started only when everything before it passed.

    A run that builds is warned, once, that the build check changes the checkout, and once
    for each repository whose uncommitted changes it may overwrite. A run that skips the
    build is warned, once, that its results are worth much less. None of these stops the run.
    """
    building = build_level != "none"
    results = provider_checks(provider)
    git = check_git()
    results.append(git)
    good: list[Path] = []
    for repo in repos:
        if git.state != OK:
            results.append(_skipped(f"{REPO} {Path(repo).name}", "Skipped: git is not there."))
            continue
        found = check_repo(repo)
        results.append(found)
        if found.state != FAILED:
            good.append(Path(repo))
            results.extend(_guarded(f"{REPO} {Path(repo).name}", check_repo_shape, repo))
            dirty = check_uncommitted(repo) if building else None
            if dirty is not None:
                results.append(dirty)
    results.append(check_output(out, good))
    results.extend(_guarded(DISK, check_disk, out, build_level))
    results.extend(_guarded(MEMORY, check_memory))
    results.extend(_guarded(NETWORK, check_network, good, remote_probe))
    results.extend(_guarded(TOOLS, check_tools, good, build_level, remote_probe))
    if building:
        results.append(
            Result(BUILD, WARNING, BUILD_WARNING, "Use a fresh clone, not the folder you work in.")
        )
    else:
        results.append(Result(BUILD, WARNING, NO_BUILD_WARNING, NO_BUILD_FIX))
    if not model_check:
        results.append(
            _skipped(
                MODEL,
                "Skipped (--skip-model-check): a run may still stop on the account's limits or "
                "the model.",
            )
        )
    elif not passed(results):
        results.append(_skipped(MODEL, "Skipped: fix the failed check above first."))
    else:
        results.append(check_model(provider, model))
    return results


def passed(results: list[Result]) -> bool:
    return not any(result.state == FAILED for result in results)


def _marks(stream: TextIO) -> dict[str, str]:
    try:
        "".join(MARKS.values()).encode(getattr(stream, "encoding", None) or "ascii")
    except (UnicodeEncodeError, LookupError):
        return PLAIN_MARKS
    return MARKS


#: Up to this many repositories, each has its own line in the checklist.
REPO_LINES = 5
#: Past that, how many repository problems are named before the rest are counted.
NAMED_PROBLEMS = 10


def _line(result: Result, marks: dict[str, str], stream: TextIO) -> None:
    print(f"{marks[result.state]} {result.name}: {result.says}", file=stream)
    if result.fix and result.state in (FAILED, WARNING):
        for line in result.fix.splitlines():
            print(f"    {line}" if line else "", file=stream)


def _repositories(results: list[Result], count: int, log, marks, stream) -> None:
    """The repository lines of a long batch: one line for those that pass, then one for each
    problem. With a support log to come, ten are named and the rest counted; without one the
    screen is the only record, so every problem is shown."""
    ok = sum(result.state == OK for result in results)
    if all(result.state == SKIPPED for result in results):
        print(
            f"{marks[SKIPPED]} Repositories: {count} found, not checked. {results[0].says}",
            file=stream,
        )
    elif ok == count:
        print(
            f"{marks[OK]} Repositories: {count} found, each a git repository with commits.",
            file=stream,
        )
    else:
        print(
            f"{marks[OK if ok else WARNING]} Repositories: {ok} of {count} found are git "
            "repositories with commits.",
            file=stream,
        )
    problems = [result for result in results if result.state in (FAILED, WARNING)]
    shown = problems if log is None else problems[:NAMED_PROBLEMS]
    for result in shown:
        _line(result, marks, stream)
    if len(problems) > len(shown):
        print(
            f"  and {len(problems) - len(shown)} more (listed in the support file, {log})",
            file=stream,
        )


def say(results: list[Result], stream: TextIO, *, repos: int = 0, log=None) -> None:
    """The checklist: one line each, and the fix beneath a failure or a warning.

    For more than `REPO_LINES` repositories (`repos`), their lines are folded into one, with a
    line for each that has a problem. `log` is the support log the run will write every line
    to, or None when there will be none.
    """
    marks = _marks(stream)
    about_repos = [result for result in results if result.name.startswith(f"{REPO} ")]
    folded = False
    for result in results:
        if result.log_only:
            continue
        if repos <= REPO_LINES or not result.name.startswith(f"{REPO} "):
            _line(result, marks, stream)
        elif not folded:
            _repositories(about_repos, repos, log, marks, stream)
            folded = True
    stream.flush()
