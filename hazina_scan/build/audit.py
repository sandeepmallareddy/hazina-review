"""Count vulnerable dependencies with the project's own package-manager audit.

This runs once, after the build check, and only when that check installed the dependencies at
level `full`. It reads the lockfile the project already has; it never installs, never fixes and
never writes into the checkout. The audit asks an advisory service, so it is switched off by the
same flag as the other network probes.

Tool choice is by lockfile, first match only, in this order: `package-lock.json` (npm),
`pnpm-lock.yaml` (pnpm), a Berry `yarn.lock` (yarn), `composer.lock` (composer), then a root
`requirements*.txt` with every requirement pinned by `==` (pip-audit). A yarn v1 lockfile is an
unsupported kind: it is skipped like a missing one, so a repository with nothing else reports
`no_lockfile`. pip-audit runs on that file alone, with `--no-deps --disable-pip`, so it never
resolves, builds or installs the project and never inspects our own Python environment.
`requirements.txt` is tried before the other `requirements*.txt` files. pip-audit older than
about 2.5 prints a top-level list instead of an object; that reads as `failed`.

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


def pinned_requirements(root: Path) -> Path | None:
    others = sorted(p for p in root.glob("requirements*.txt") if p.name != "requirements.txt")
    for path in [root / "requirements.txt", *others]:
        if not fileguard.is_regular_file(path, root):
            continue
        lines = fileguard.read_text(path, root, _REQUIREMENTS_MAX_CHARS).splitlines()
        found = False
        ok = True
        for raw in lines:
            line = raw.split(" #")[0].split("\t#")[0].strip().rstrip("\\").strip()
            if not line or line.startswith("#") or line.startswith("--hash"):
                continue
            line = line.split(";")[0].strip()
            if not _PINNED.match(line):
                ok = False
                break
            found = True
        if ok and found:
            return path
    return None


def _choose(root: Path) -> tuple[str, list[str]] | None:
    if (root / "package-lock.json").is_file():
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
        return _result(reason="no_lockfile")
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
