"""Count vulnerable dependencies with the project's own package-manager audit.

This runs once, after the build check, and only when that check installed the dependencies at
level `full`. It reads the lockfile the project already has; it never installs, never fixes and
never writes into the checkout. The audit asks an advisory service, so it is switched off by the
same flag as the other network probes.

Tool choice is by lockfile, first match only, in this order: `package-lock.json` or
`npm-shrinkwrap.json` (npm, which reads either),
`pnpm-lock.yaml` (pnpm), a Berry `yarn.lock` (yarn), `composer.lock` (composer), then a root
`requirements*.txt` with every requirement pinned by `==` (pip-audit). A lockfile of a kind we
cannot audit (a yarn v1 `yarn.lock`, `uv.lock`, `poetry.lock`, `Cargo.lock`, a requirements
file that is pinned but holds `-e`, `-r` or path lines, ...) is skipped
when a supported one exists; when nothing else is audited the reason is `unsupported_lockfile`,
and `no_lockfile` is kept for a repository with no lockfile at all. pip-audit runs on that
file alone, with `--no-deps --disable-pip`, so it never
resolves, builds or installs the project and never inspects our own Python environment.
`requirements.txt` is tried before the other `requirements*.txt` files. pip-audit older than
about 2.5 prints a top-level list instead of an object; that reads as `failed`.

What the counts mean depends on the tool. npm (v7 and later) counts vulnerable packages; pnpm,
composer and pip-audit count advisories. pip-audit reports no severity, so for it `vuln_critical`
and `vuln_high` are null while `vuln_total` is set.

Child commands use the build probe's scrubbed environment and its process-group runner. A
non-zero exit is normal for an audit, so stdout is parsed whatever the status. Output carries
counts only.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import tempfile
from pathlib import Path

from .. import env as env_mod
from .. import fileguard
from . import probe, runtime

MAX_SECONDS = 120
MIN_SECONDS = 5
MAX_STDOUT_BYTES = 20 * 1024 * 1024

_PINNED = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._\-]*(\[[A-Za-z0-9._,\-]+\])?==[^\s=<>!~;,]+$")


def _result(tool=None, critical=None, high=None, total=None, reason=None) -> dict:
    return {
        "vuln_audit_tool": tool,
        "vuln_critical": critical,
        "vuln_high": high,
        "vuln_total": total,
        "vuln_audit_reason": reason,
    }


def find_pip_audit(child_env: dict) -> str | None:
    """Where pip-audit is: on the build child's PATH, else on the operator's own full PATH.

    pip-audit is the operator's tool, not part of the client's build, so a copy under their home
    (pipx puts it in `~/.local/bin`) counts even though the child's PATH leaves home entries out.
    It still runs inside the scrubbed child environment. The startup check asks this same
    function, so the warning and the audit cannot disagree.
    """
    # Absolute entries only: "." or an empty entry would find one planted in a checkout.
    absolute = os.pathsep.join(
        p for p in os.environ.get("PATH", "").split(os.pathsep) if os.path.isabs(p)
    )
    return runtime.which("pip-audit", child_env) or shutil.which("pip-audit", path=absolute)


def _default_runner(argv: list[str], cwd: Path, env: dict, timeout: float) -> tuple[int, str]:
    """Run through the build trust domain, resolving the binary on the child's own PATH."""
    resolved = find_pip_audit(env) if argv[0] == "pip-audit" else runtime.which(argv[0], env)
    if not resolved:
        raise FileNotFoundError(argv[0])
    done = env_mod.run(
        [resolved, *argv[1:]], domain=env_mod.BUILD, cwd=cwd, env=env, timeout=timeout
    )
    return done.returncode, (done.stdout or "")[:MAX_STDOUT_BYTES]


# --- choosing the tool -------------------------------------------------------------------------

_REQUIREMENTS_MAX_CHARS = 1_000_000


def _is_berry(root: Path) -> bool:
    if fileguard.is_regular_file(root / ".yarnrc.yml", root):
        return True
    return "__metadata" in fileguard.read_text(root / "yarn.lock", root, 65536)


#: Pip options that say where to look, not what to install: they change nothing we audit.
_PIP_OPTION_PREFIXES = (
    "--index-url", "-i ", "--extra-index-url", "--find-links", "-f ", "--trusted-host",
    "--only-binary", "--prefer-binary", "--no-binary", "--pre", "--hash", "--require-hashes",
    "--no-deps", "--no-index", "--use-feature", "--config-settings", "--global-option",
)  # fmt: skip
#: Words in a file name that mark development, documentation, test, lint or CI requirements.
_NOT_RUNTIME_WORDS = frozenset(
    "dev develop development doc docs test tests testing lint linting ci".split()
)


def _requirement_lines(path: Path, root: Path) -> list[str]:
    """The lines that name something to install: comments, blanks and pip options dropped."""
    lines = []
    for raw in fileguard.read_text(path, root, _REQUIREMENTS_MAX_CHARS).splitlines():
        line = raw.split(" #")[0].split("\t#")[0].strip().rstrip("\\").strip()
        if not line or line.startswith("#") or line.startswith(_PIP_OPTION_PREFIXES):
            continue
        lines.append(line.split(";")[0].strip())
    return lines


def _is_runtime_file(path: Path) -> bool:
    words = set(re.split(r"[-_.]+", path.stem.lower()))
    return not words & _NOT_RUNTIME_WORDS


def _requirement_files(root: Path) -> list[Path]:
    others = sorted(p for p in root.glob("requirements*.txt") if p.name != "requirements.txt")
    files = [root / "requirements.txt", *others]
    return [p for p in files if _is_runtime_file(p) and fileguard.is_regular_file(p, root)]


def _classify_requirements(path: Path, root: Path) -> str:
    """ "audit" when every package line is pinned and nothing else remains, "unsupported" when
    every package line is pinned but includes, editable installs, URLs or paths remain, and
    "none" for anything else (an unpinned package, or no package at all)."""
    pinned = others = 0
    for line in _requirement_lines(path, root):
        if _PINNED.match(line):
            pinned += 1
        elif line.startswith(("-", ".", "/", "~")) or "://" in line or " @ " in line:
            others += 1
        else:
            return "none"
    if not pinned:
        return "none"
    return "unsupported" if others else "audit"


def pinned_requirements(root: Path) -> Path | None:
    for path in _requirement_files(root):
        if _classify_requirements(path, root) == "audit":
            return path
    return None


def _unsupported_requirements(root: Path) -> bool:
    """A runtime requirements file that is pinned throughout but holds includes or paths too."""
    return any(_classify_requirements(p, root) == "unsupported" for p in _requirement_files(root))


#: Lockfiles of other package managers, read only to say "there is one, we cannot audit it".
_UNSUPPORTED_LOCKFILES = (
    "uv.lock",
    "poetry.lock",
    "Pipfile.lock",
    "pdm.lock",
    "Cargo.lock",
    "Gemfile.lock",
    "go.sum",
    "mix.lock",
    "pubspec.lock",
    "Podfile.lock",
    "Package.resolved",
    "packages.lock.json",
    "gradle.lockfile",
    "bun.lock",
    "bun.lockb",
    "deno.lock",
)


def _has_unsupported_lockfile(root: Path) -> bool:
    return (
        (root / "yarn.lock").is_file()
        or any((root / name).is_file() for name in _UNSUPPORTED_LOCKFILES)
        or _unsupported_requirements(root)
    )


def _choose(root: Path) -> tuple[str, list[str]] | None:
    if (root / "package-lock.json").is_file() or (root / "npm-shrinkwrap.json").is_file():
        return "npm", ["npm", "audit", "--json", "--package-lock-only"]
    if (root / "pnpm-lock.yaml").is_file():
        return "pnpm", ["pnpm", "audit", "--json"]
    if (root / "yarn.lock").is_file() and _is_berry(root):
        return "yarn", ["yarn", "npm", "audit", "--json"]
    if (root / "composer.lock").is_file():
        return "composer", ["composer", "audit", "--format=json", "--locked"]
    pinned = pinned_requirements(root)
    if pinned is not None:
        return "pip-audit", [
            "pip-audit", "--no-deps", "--disable-pip", "-r", str(pinned), "-f", "json",
        ]  # fmt: skip
    return None


# --- reading the answer ------------------------------------------------------------------------


def _count(value) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def _npm_like(text: str):
    data = json.loads(text)
    meta = data.get("metadata") if isinstance(data, dict) else None
    counts = meta.get("vulnerabilities") if isinstance(meta, dict) else None
    if not isinstance(counts, dict):
        return None
    parts = [_count(counts.get(k)) or 0 for k in ("info", "low", "moderate", "high", "critical")]
    total = _count(counts.get("total"))
    return (_count(counts.get("critical")) or 0, _count(counts.get("high")) or 0,
            sum(parts) if total is None else total)  # fmt: skip


def _yarn(text: str, rc: int):
    crit = high = total = 0
    for line in text.splitlines():
        line = line.strip()
        if not line:
            continue
        item = json.loads(line)
        if not isinstance(item, dict):
            continue
        if item.get("type") == "error":
            return None
        kids = item.get("children")
        body = kids if isinstance(kids, dict) else item
        sev = body.get("Severity", body.get("severity"))
        if sev is None and not (isinstance(kids, dict) and ("ID" in kids or "Issue" in kids)):
            continue
        total += 1
        sev = str(sev).lower()
        crit += sev == "critical"
        high += sev == "high"
    if total == 0 and rc != 0:
        return None
    return crit, high, total


def _composer(text: str):
    data = json.loads(text)
    adv = data.get("advisories") if isinstance(data, dict) else None
    if isinstance(adv, list) and not adv:
        return 0, 0, 0
    if not isinstance(adv, dict):
        return None
    crit = high = total = 0
    for items in adv.values():
        for item in items if isinstance(items, list) else []:
            total += 1
            sev = str(item.get("severity", "")).lower() if isinstance(item, dict) else ""
            crit += sev == "critical"
            high += sev == "high"
    return crit, high, total


def _pip_audit(text: str):
    data = json.loads(text)
    deps = data.get("dependencies") if isinstance(data, dict) else None
    if not isinstance(deps, list):
        return None
    total = sum(
        len(d["vulns"]) for d in deps if isinstance(d, dict) and isinstance(d.get("vulns"), list)
    )
    return None, None, total


def _parse(tool: str, text: str, rc: int):
    if tool == "yarn":
        if not text.strip():
            return (0, 0, 0) if rc == 0 else None
        return _yarn(text, rc)
    if not text.strip():
        return None
    if tool in ("npm", "pnpm"):
        return _npm_like(text)
    if tool == "composer":
        return _composer(text)
    return _pip_audit(text)


# --- entry point -------------------------------------------------------------------------------


def run(
    repo: Path,
    build_raw: dict,
    budget: float,
    enabled: bool,
    runner=None,
) -> dict:
    """Audit `repo`'s lockfile and return the five `vuln_*` fields.

    `runner(argv, cwd, env, timeout)` returns `(exit code, stdout)`; the default routes through
    the build trust domain. A missing binary is `tool_missing`, a timeout `budget`, output that
    is not an audit report `failed`. Counts are null, never zero, whenever nothing was measured.
    """
    if not enabled:
        return _result(reason="disabled_by_flag")
    build_raw = build_raw or {}
    if build_raw.get("build_level") != "full" or build_raw.get("install_ok") is not True:
        return _result(reason="not_installed")
    repo = Path(repo)
    chosen = _choose(repo)
    if chosen is None:
        return _result(
            reason="unsupported_lockfile" if _has_unsupported_lockfile(repo) else "no_lockfile"
        )
    tool, argv = chosen
    timeout = min(float(budget), MAX_SECONDS)
    if timeout < MIN_SECONDS:
        return _result(tool, reason="budget")

    scratch = Path(tempfile.mkdtemp(prefix="hazina-audit-"))
    try:
        child_env = probe._scratch_env(scratch)
        child_env["COREPACK_ENABLE_AUTO_PIN"] = "0"
        try:
            rc, out = (runner or _default_runner)(argv, repo, child_env, timeout)
        except subprocess.TimeoutExpired:
            return _result(tool, reason="budget")
        except OSError:
            return _result(tool, reason="tool_missing")
        except Exception:  # an extra signal must never stop the measurement
            return _result(tool, reason="failed")
    finally:
        shutil.rmtree(scratch, ignore_errors=True)

    out = (out or "")[:MAX_STDOUT_BYTES]
    try:
        counts = _parse(tool, out, rc)
    except Exception:
        counts = None
    if counts is None:
        return _result(tool, reason="failed")
    return _result(tool, *counts)
