"""Extra signals of our own, read from git history and the file tree.

Four small readers, each answering one question without naming anyone:

* `from_history` -- how much of the work points at a ticket, how concentrated authorship is,
  and a digest per root commit (two roots means two histories were joined).
* `from_tree` -- which application layers exist, the project's licence family, and how many
  locked dependencies carry a copyleft licence.
* `pre_ai_lines` -- the share of today's lines written before December 2022.
* `public_status` -- whether the remote host lists the repository publicly.

Output is counts, flags, enums and digests only. A figure that could not be measured is
`None`, and a history figure is all-or-nothing: out of time, a failed git call or a shallow
checkout leaves every history field `None` rather than a partial count.
"""

from __future__ import annotations

import hashlib
import http.client
import json
import re
import time
import tomllib
import urllib.error
import urllib.parse
import urllib.request
from collections import Counter
from datetime import date
from pathlib import Path

from hazina_scan import env, fileguard, git, identity, vocab

# ---------------------------------------------------------------------------
# History
# ---------------------------------------------------------------------------

# The key part must be upper case, the closing keywords may be any case: the keyword
# alternative is matched on its own, case-insensitively.
_TICKET_KEY_RE = re.compile(r"\b([A-Z][A-Z0-9]{1,9})-\d+\b")
_TICKET_URL_RE = re.compile(r"/issues/\d+")
#: Prefixes that look like a tracker key but name a standard, a version or an event
#: ("UTF-8", "SHA-256", "COVID-19", "GPT-4"). Matched case-sensitively on the key part.
_NOT_TICKET_PREFIXES = frozenset(
    "UTF SHA ISO AES RSA MD RFC PEP GPT COVID HTTP TLS SSL ES IE CVE ECMA IEEE X ARM SMS".split()
)
_TICKET_WORD_RE = re.compile(r"\b(?:close[sd]?|fix(?:e[sd])?|resolve[sd]?|refs?)\s+#\d+", re.I)

#: One commit is five NUL-separated fields. A NUL cannot occur in a name, an address or a
#: message, so the split is exact whatever else the message holds (record separators included).
_HISTORY_FORMAT = "--format=%H%x00%P%x00%aN%x00%aE%x00%B%x00"
_FIELDS = 5

_HISTORY_NONE = {
    "ticket_ref_commit_count": None,
    "ticket_ref_commit_share": None,
    "bus_factor": None,
    "top_author_commit_share": None,
    "root_commit_digests": None,
}


def _has_ticket(message: str) -> bool:
    if _TICKET_URL_RE.search(message) or _TICKET_WORD_RE.search(message):
        return True
    return any(m.group(1) not in _NOT_TICKET_PREFIXES for m in _TICKET_KEY_RE.finditer(message))


def _parse_log(raw: str) -> list[tuple[str, str, str, str, str]] | None:
    parts = raw.split("\x00")
    # Every commit ends its last field with a NUL, so the pieces are whole records plus the
    # trailing newline git adds after the final one.
    if parts and not parts[-1].strip():
        parts.pop()
    if len(parts) % _FIELDS:
        return None
    commits = []
    for i in range(0, len(parts), _FIELDS):
        sha, parents, name, email, message = parts[i : i + _FIELDS]
        commits.append((sha.strip(), parents.strip(), name, email, message))
    return commits


def from_history(repo: Path, budget: float) -> dict:
    """Ticket references, authorship concentration and root-commit digests from one git log.

    Merge commits and bot authors are left out of every figure except the root digests,
    which describe the graph rather than the people. Bus factor is the fewest authors whose
    commits reach half of the human, non-merge commits.
    """
    started = time.monotonic()
    if budget <= 0:
        return dict(_HISTORY_NONE)
    shallow = env.run_git(repo, "rev-parse", "--is-shallow-repository", timeout=max(1, int(budget)))
    left = budget - (time.monotonic() - started)
    if shallow.strip() != "false" or left <= 0:
        return dict(_HISTORY_NONE)
    raw = env.run_git(
        repo,
        "log",
        "--no-merges",
        "--no-textconv",
        "--no-ext-diff",
        _HISTORY_FORMAT,
        "HEAD",
        timeout=max(1, int(left)),
        quotepath_false=False,
    )
    commits = _parse_log(raw) if raw else None
    if not commits:
        return dict(_HISTORY_NONE)

    roots = sorted(
        hashlib.sha256(sha.encode()).hexdigest()[:16] for sha, parents, *_ in commits if not parents
    )
    humans = [c for c in commits if not git.is_bot_author(c[2], c[3])]
    out = {**_HISTORY_NONE, "root_commit_digests": roots}
    if not humans:
        return out

    ticketed = sum(1 for c in humans if _has_ticket(c[4]))
    by_author = Counter(git.author_key(c[2], c[3]) for c in humans)
    total = len(humans)
    covered = 0
    bus = 0
    for _, n in by_author.most_common():
        covered += n
        bus += 1
        if covered * 2 >= total:
            break
    out.update(
        ticket_ref_commit_count=ticketed,
        ticket_ref_commit_share=ticketed / total,
        bus_factor=bus,
        top_author_commit_share=by_author.most_common(1)[0][1] / total,
    )
    return out


# ---------------------------------------------------------------------------
# Licence family
# ---------------------------------------------------------------------------

#: Least to most restrictive. An OR takes the lowest rank on offer, an AND the highest.
_RANK = {"permissive": 0, "weak_copyleft": 1, "strong_copyleft": 2, "other": 3, "proprietary": 4}

# Anchored at the start of a single identifier, so "LGPL" and "AGPL" are never read as
# "GPL": the letters before GPL are part of what the pattern has to match.
_ID_FAMILIES = (
    (re.compile(r"^(?:LGPL|MPL|EPL)(?![A-Z])"), "weak_copyleft"),
    (re.compile(r"^(?:AGPL|GPL)(?![A-Z])"), "strong_copyleft"),
    (
        re.compile(r"^(?:MIT|BSD|APACHE|ISC|UNLICENSE|ZLIB|0BSD)(?![A-Z])"),
        "permissive",
    ),
)
_SPDX_TOKEN = re.compile(r"\(|\)|[^\s()]+")


def _family_of_id(token: str) -> str:
    upper = token.upper()
    if upper == "UNLICENSED":
        return "proprietary"
    for pattern, family in _ID_FAMILIES:
        if pattern.match(upper):
            return family
    return "other"


def family_from_spdx(expression: str) -> str:
    """The family of an SPDX id or expression.

    A single id is classified by its leading letters. In an expression, `A OR B` takes the
    most permissive alternative, because a user may pick it, and `A AND B` takes the most
    restrictive, because both bind. AND groups tighter than OR, and parentheses nest.
    `WITH` exceptions are ignored.
    """
    tokens = _SPDX_TOKEN.findall(expression)
    pos = 0

    def parse_or() -> str:
        nonlocal pos
        ranks = [parse_and()]
        while pos < len(tokens) and tokens[pos].upper() == "OR":
            pos += 1
            ranks.append(parse_and())
        return min(ranks, key=_RANK.__getitem__)

    def parse_and() -> str:
        nonlocal pos
        ranks = [parse_atom()]
        while pos < len(tokens) and tokens[pos].upper() == "AND":
            pos += 1
            ranks.append(parse_atom())
        return max(ranks, key=_RANK.__getitem__)

    def parse_atom() -> str:
        nonlocal pos
        if pos >= len(tokens):
            return "other"
        token = tokens[pos]
        pos += 1
        if token == "(":
            family = parse_or()
            if pos < len(tokens) and tokens[pos] == ")":
                pos += 1
            return family
        family = _family_of_id(token)
        if pos + 1 < len(tokens) and tokens[pos].upper() == "WITH":
            pos += 2
        return family

    return parse_or()


_TEXT_FAMILIES = (
    (re.compile(r"GNU\s+LESSER\s+GENERAL\s+PUBLIC|\bLGPL\b"), "weak_copyleft"),
    (re.compile(r"MOZILLA\s+PUBLIC\s+LICENSE|ECLIPSE\s+PUBLIC\s+LICENSE"), "weak_copyleft"),
    (re.compile(r"GNU\s+AFFERO\s+GENERAL\s+PUBLIC|\bAGPL\b"), "strong_copyleft"),
    (re.compile(r"GNU\s+GENERAL\s+PUBLIC\s+LICENSE|\bGPL\b"), "strong_copyleft"),
    (
        re.compile(
            r"\bMIT\s+LICENSE\b|PERMISSION\s+IS\s+HEREBY\s+GRANTED,\s+FREE\s+OF\s+CHARGE"
            r"|APACHE\s+LICENSE|\bBSD\b|\bISC\s+LICENSE\b"
            r"|PERMISSION\s+TO\s+USE,\s+COPY,\s+MODIFY,\s+AND(?:/OR)?\s+DISTRIBUTE"
            r"|FREE\s+AND\s+UNENCUMBERED\s+SOFTWARE|\bZLIB\b"
        ),
        "permissive",
    ),
)
#: Wording that really hands rights over. A bare "permission" or "redistribution" is not
#: one: "No permission is granted" and "Redistribution prohibited" are refusals.
_GRANT_WORDS = re.compile(
    r"PERMISSION\s+IS\s+HEREBY\s+GRANTED"
    r"|\bLICENSED\s+UNDER\b"
    r"|REDISTRIBUTION\s+AND\s+USE\b[^.]*\bARE\s+PERMITTED"
    r"|\bYOU\s+MAY\s+(?:USE|COPY|MODIFY|REDISTRIBUTE)\b"
    r"|\bIS\s+FREE\s+SOFTWARE\b"
)


def _family_from_text(text: str) -> str:
    """The family a licence file's own words point at.

    The earliest recognised phrase wins, because a licence names itself at the top while the
    full GPL text mentions the LGPL near its end and the LGPL text leans on the GPL
    throughout. With no recognised name, "all rights reserved" and no clear grant is
    proprietary; anything else is `other`.
    """
    upper = text.upper()
    best = None
    for pattern, family in _TEXT_FAMILIES:
        match = pattern.search(upper)
        if match and (best is None or match.start() < best[0]):
            best = (match.start(), family)
    if best:
        return best[1]
    if "ALL RIGHTS RESERVED" in upper and not _GRANT_WORDS.search(upper):
        return "proprietary"
    return "other"


_LICENCE_FILE_PREFIXES = ("LICENSE", "LICENCE", "COPYING")
_MAX_MANIFEST_BYTES = 1_000_000
_MAX_LOCKFILE_BYTES = 50_000_000


def _licence_file_text(repo: Path) -> str | None:
    """The text of the first root LICENSE or COPYING file, or None when there is none."""
    try:
        entries = sorted(repo.iterdir(), key=lambda p: p.name)
    except OSError:
        return None
    for entry in entries:
        if entry.name.upper().startswith(_LICENCE_FILE_PREFIXES) and fileguard.is_regular_file(
            entry, repo
        ):
            return identity._read(entry, identity._MAX_LICENCE_BYTES)
    return None


def _read_capped(path: Path, repo: Path, cap: int) -> bytes | None:
    """The file's bytes, or None when it is absent, not a regular file inside the repository,
    unreadable or larger than `cap`."""
    if not fileguard.is_regular_file(path, repo):
        return None
    try:
        raw = fileguard.read_bytes(path, repo, cap + 1)
    except OSError:
        return None
    return raw if len(raw) <= cap else None


def _load(path: Path, repo: Path, kind: str, cap: int = _MAX_MANIFEST_BYTES):
    raw = _read_capped(path, repo, cap)
    if raw is None:
        return None
    try:
        text = raw.decode("utf-8", errors="replace")
        return json.loads(text) if kind == "json" else tomllib.loads(text)
    except (ValueError, RecursionError):
        return None


def _license_values(value) -> list[str]:
    """Every licence string a manifest field holds, whether it is a string, a table with a
    `type` or `text`, or a list of those."""
    if isinstance(value, str):
        return [value]
    if isinstance(value, dict):
        return _license_values(value.get("type") or value.get("text") or value.get("name"))
    if isinstance(value, list):
        return [v for item in value for v in _license_values(item)]
    return []


_SPDX_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9.+-]*$")


def _looks_like_spdx(text: str) -> bool:
    """Whether `text` is shaped like an SPDX id or expression, not a licence written out.

    A free-text value such as "MIT License, see file" or a pasted notice has two plain words
    side by side, which an expression never does.
    """
    previous_was_id = False
    seen = False
    for token in _SPDX_TOKEN.findall(text):
        if token in "()":
            previous_was_id = token == ")"
            continue
        if token.upper() in ("AND", "OR", "WITH"):
            previous_was_id = False
            continue
        if not _SPDX_ID.match(token) or previous_was_id:
            return False
        previous_was_id = True
        seen = True
    return seen


def _manifest_family(repo: Path) -> str | None:
    """The family named by the first manifest that declares an SPDX licence."""
    candidates = []
    pkg = _load(repo / "package.json", repo, "json")
    if isinstance(pkg, dict):
        candidates += _license_values(pkg.get("license") or pkg.get("licenses"))
    py = _load(repo / "pyproject.toml", repo, "toml")
    if isinstance(py, dict):
        project = py.get("project") if isinstance(py.get("project"), dict) else {}
        poetry = (py.get("tool") or {}).get("poetry") if isinstance(py.get("tool"), dict) else None
        candidates += _license_values(project.get("license-expression"))
        candidates += _license_values(project.get("license"))
        if isinstance(poetry, dict):
            candidates += _license_values(poetry.get("license"))
    cargo = _load(repo / "Cargo.toml", repo, "toml")
    if isinstance(cargo, dict) and isinstance(cargo.get("package"), dict):
        candidates += _license_values(cargo["package"].get("license"))
    composer = _load(repo / "composer.json", repo, "json")
    if isinstance(composer, dict):
        candidates += _license_values(composer.get("license"))
    for value in candidates:
        text = value.strip()
        # npm's "SEE LICENSE IN <file>" names a file, not an id: the file is read instead.
        if text and _looks_like_spdx(text) and not text.upper().startswith("SEE LICENSE"):
            return family_from_spdx(text)
    return None


def _count_copyleft(licences) -> tuple[int, int]:
    """(copyleft, strong copyleft) over an iterable of licence fields. Strong is a subset of
    copyleft."""
    copyleft = strong = 0
    for field in licences:
        values = _license_values(field)
        if not values:
            continue
        family = family_from_spdx(" AND ".join(f"({v})" for v in values))
        if family == "strong_copyleft":
            strong += 1
            copyleft += 1
        elif family == "weak_copyleft":
            copyleft += 1
    return copyleft, strong


def _copyleft_counts(repo: Path) -> tuple[int, int] | None:
    """Copyleft and strong-copyleft dependency counts from the lockfiles, or None when no
    supported lockfile is there or one that is cannot be read.

    Every locked package counts, development dependencies included, and each lockfile path
    (`node_modules/a`, `node_modules/x/node_modules/a`) counts once, so one package locked
    at two depths counts twice.
    """
    total = [0, 0]
    seen = False
    lock = repo / "package-lock.json"
    if fileguard.is_regular_file(lock, repo):
        data = _load(lock, repo, "json", _MAX_LOCKFILE_BYTES)
        if not isinstance(data, dict):
            return None
        version = data.get("lockfileVersion")
        if isinstance(version, int) and not isinstance(version, bool) and version >= 2:
            packages = data.get("packages")
            if not isinstance(packages, dict):
                return None
            found = _count_copyleft(
                entry.get("license")
                for key, entry in packages.items()
                if key != "" and isinstance(entry, dict)
            )
            total = [total[0] + found[0], total[1] + found[1]]
            seen = True
    composer = repo / "composer.lock"
    if fileguard.is_regular_file(composer, repo):
        data = _load(composer, repo, "json", _MAX_LOCKFILE_BYTES)
        if not isinstance(data, dict) or not isinstance(data.get("packages"), list):
            return None
        found = _count_copyleft(
            entry.get("license") for entry in data["packages"] if isinstance(entry, dict)
        )
        total = [total[0] + found[0], total[1] + found[1]]
        seen = True
    return (total[0], total[1]) if seen else None


# Vue and Svelte files are UI components by definition, framework detected or not.
_CLIENT_LANGUAGES = ("Swift", "Kotlin", "Dart", "Vue", "Svelte")
_SERVER_LANGUAGES = ("Go", "Java", "C#", "PHP", "Ruby", "Rust")


def _language_present(tree_raw: dict, names: tuple[str, ...]) -> bool:
    outside = tree_raw.get("_languages_outside_tests")
    if outside is not None:
        return any(name in outside for name in names)
    counts = tree_raw.get("file_count_by_language") or tree_raw.get("loc_by_language") or {}
    return any((counts.get(name) or 0) > 0 for name in names)


def from_tree(repo: Path, tree_raw: dict) -> dict:
    """Layer flags, licence family and copyleft dependency counts.

    A layer counts when a known framework for it was detected or source in one of its usual
    languages exists outside test code: the tree output's private `_languages_outside_tests`
    list says which. Without that key the plain language tally is used, which cannot tell
    test files from the rest.
    """
    frameworks = set(tree_raw.get("detected_frameworks") or [])
    has_client = bool(frameworks & set(vocab.CLIENT_FRAMEWORKS)) or _language_present(
        tree_raw, _CLIENT_LANGUAGES
    )
    has_server = bool(frameworks & set(vocab.SERVER_FRAMEWORKS)) or _language_present(
        tree_raw, _SERVER_LANGUAGES
    )
    iac = tree_raw.get("iac_file_count")
    has_infra = isinstance(iac, int) and iac > 0

    family = _manifest_family(repo)
    text = _licence_file_text(repo)
    present = family is not None or text is not None
    if family is None and text is not None:
        family = _family_from_text(text)

    counts = _copyleft_counts(repo)
    copyleft, strong = counts if counts else (None, None)
    if counts is None or family is None:
        conflict = None
    else:
        conflict = family == "permissive" and strong > 0

    return {
        "has_client": has_client,
        "has_server": has_server,
        "has_infra": has_infra,
        "app_layer_count": sum((has_client, has_server, has_infra)),
        "license_present": present,
        "license_family": family,
        "copyleft_dependency_count": copyleft,
        "strong_copyleft_dependency_count": strong,
        "copyleft_conflict": conflict,
    }


# ---------------------------------------------------------------------------
# Line dates
# ---------------------------------------------------------------------------

_AI_CUTOFF = date(2022, 12, 1)


def pre_ai_lines(line_dates: Counter, complete: bool) -> dict:
    """Lines whose author date falls before 1 December 2022, and their share of all lines.

    Both are None when the blame pass did not finish or no line was counted.
    """
    total = sum(line_dates.values()) if complete else 0
    if not complete or total <= 0:
        return {"loc_written_before_2022_12": None, "loc_written_before_2022_12_share": None}
    before = sum(n for day, n in line_dates.items() if day < _AI_CUTOFF)
    return {
        "loc_written_before_2022_12": before,
        "loc_written_before_2022_12_share": before / total,
    }


# ---------------------------------------------------------------------------
# Public on the host
# ---------------------------------------------------------------------------

_FULL_NAME_RE = re.compile(r"^[A-Za-z0-9._-]+/[A-Za-z0-9._-]+$")
_PROBE_TIMEOUT_S = 5
_PROBE_MAX_BODY = 1_000_000


def remote_host(repo: Path) -> str | None:
    """The host of the checkout's `origin`, lower-cased and without user or port, or None.

    Reuses the orchestrator's remote parsing, so a local path or `file://` URL has no host.
    The import is made here because the orchestrator imports this module.
    """
    from hazina_scan import orchestrator

    url = orchestrator._remote_url(repo)
    if not url:
        return None
    split = orchestrator._split_host_and_path(url[:-4] if url.endswith(".git") else url)
    if split is None:
        return None
    return split[0].split("@")[-1].split(":")[0].lower() or None


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """Refuses every redirect: the answer is read from api.github.com or not at all."""

    def redirect_request(self, *args, **kwargs):
        return None


def _on_api_host(response) -> bool:
    geturl = getattr(response, "geturl", None)
    if geturl is None:
        return True
    return urllib.parse.urlsplit(geturl()).hostname == "api.github.com"


def _public(public, fork, reason) -> dict:
    return {"public_on_host": public, "fork_of_public": fork, "public_probe_reason": reason}


def public_status(full_name: str | None, enabled: bool, host: str | None, opener=None) -> dict:
    """Whether github.com lists this repository publicly, from one anonymous request.

    Only github.com remotes are asked, and only for a name of the plain `owner/name` shape.
    No credential of any kind is sent. 200 is public (with the host's own fork flag), 404 is
    not, and anything else -- including a slow or failed connection -- is "unreachable".
    `opener` stands in for urllib's in tests.
    """
    if not enabled:
        return _public(None, None, "disabled_by_flag")
    if (
        not full_name
        or host is None
        or host.lower() != "github.com"
        or not _FULL_NAME_RE.match(full_name)
    ):
        return _public(None, None, "not_github")
    url = "https://api.github.com/repos/" + urllib.parse.quote(full_name, safe="/")
    request = urllib.request.Request(url, headers={"User-Agent": "hazina-review"}, method="GET")
    opener = opener or urllib.request.build_opener(_NoRedirect)
    try:
        with opener.open(request, timeout=_PROBE_TIMEOUT_S) as response:
            if getattr(response, "status", 200) != 200 or not _on_api_host(response):
                return _public(None, None, "unreachable")
            body = response.read(_PROBE_MAX_BODY)
    except urllib.error.HTTPError as exc:
        if exc.code == 404:
            return _public(False, None, None)
        return _public(None, None, "unreachable")
    except (urllib.error.URLError, http.client.HTTPException, OSError, ValueError):
        return _public(None, None, "unreachable")
    try:
        data = json.loads(body.decode("utf-8", errors="replace"))
    except (ValueError, RecursionError):
        data = None
    fork = data.get("fork") if isinstance(data, dict) else None
    return _public(True, fork if isinstance(fork, bool) else None, None)
