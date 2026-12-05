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
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
from collections import Counter
from datetime import date
from pathlib import Path, PurePosixPath

from hazina_scan import env, fileguard, git, identity, layers, tree

# ---------------------------------------------------------------------------
# History
# ---------------------------------------------------------------------------

# The key part must be upper case, the closing keywords may be any case: the keyword
# alternative is matched on its own, case-insensitively.
_TICKET_URL_RE = re.compile(r"/issues/\d+")
#: Words that are never a tracker key, whatever the number: standards, hardware and
#: protocols ("UTF-8", "SHA-256", "X86-64", "COVID-19", "GPT-4"). Matched case-sensitively on
#: the key part; a key ending in digits ("SHA3", "ARM64", "HTTP2") is also checked without them.
_NOT_TICKET_WORDS = frozenset(
    """
    UTF UCS ISO IEC ANSI ASCII IEEE ECMA RFC PEP BIP EIP ERC NIST FIPS PKCS WCAG
    SHA MD AES RSA DES HMAC CRC ECDSA TLS SSL SSH WPA
    HTTP IP IPV TCP UDP USB PCI I2C MPEG JPEG
    X ARM AARCH RISC MSVC GCC ES IE
    PY WIN VS BASE MP VP
    GPT COVID CVE SMS Q H
    """.split()
)
#: Platform and product names that are also common project keys (`IOS-421`, `JDK-8012345`).
#: They are a version, not a ticket, only when the number has at most two digits.
_PLATFORM_WORDS = frozenset(
    """
    IOS ANDROID MAC MACOS WINDOWS LINUX NET DOTNET DNS JDK JRE JAVA PYTHON NODE PHP
    INTEL AMD CUDA OPENGL VULKAN
    """.split()
)
_TICKET_KEY_RE = re.compile(r"\b([A-Z][A-Z0-9]{1,9})-(\d+)\b")
_DIGITS = "0123456789"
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
    return any(not _is_known_word(m.group(1), m.group(2)) for m in _TICKET_KEY_RE.finditer(message))


def _is_known_word(key: str, number: str) -> bool:
    """Whether a would-be ticket key is a standard, or a platform name with a version number."""
    plain = key.rstrip(_DIGITS)
    if key in _NOT_TICKET_WORDS or plain in _NOT_TICKET_WORDS:
        return True
    return (key in _PLATFORM_WORDS or plain in _PLATFORM_WORDS) and len(number) <= 2


_NOREPLY_RE = re.compile(r"^(?:\d+\+)?([^@\s]+)@users\.noreply\.github\.com$")


def _name_key(name: str) -> str:
    """A name with case, accents and spacing folded away, so "José  García" is "jose garcia"."""
    plain = unicodedata.normalize("NFKD", name)
    plain = "".join(ch for ch in plain if not unicodedata.combining(ch))
    return " ".join(plain.casefold().split())


#: What git and common tools write when nobody set an identity. Such a value says nothing
#: about who the author is, so it never joins two authors.
_PLACEHOLDER_NAMES = frozenset(
    {
        "your name", "root", "unknown", "(no author)",
        "administrator", "admin", "user", "ubuntu", "ec2-user",
    }
)  # fmt: skip
# git's own `user@host.(none)`, example domains, localhost, and the machine names clouds and
# laptops give a host (ip-10-0-0-5, *.ec2.internal, *.compute.internal, *.local)
_PLACEHOLDER_ADDRESS_RE = re.compile(
    r"\.\(none\)$|@(?:localhost(?:\..*)?|(?:.+\.)?example\.com|ip-[0-9]+-[0-9]+-[0-9]+-[0-9]+(?:\.[^@]*)?"
    r"|.+\.(?:ec2|compute)\.internal|.+\.local)$"
)


def _identity_keys(name: str, email: str) -> list[str]:
    """What can show that two (name, address) pairs are one person.

    The address in lower case; the name once folded, but only when it has two or more parts
    (a lone "John" is shared by many people); a GitHub noreply address by its login, which
    also matches a pair whose name is that login.
    """
    keys = []
    address = email.strip().casefold()
    placeholder_address = address == "noreply@github.com" or bool(
        _PLACEHOLDER_ADDRESS_RE.search(address)
    )
    if address and not placeholder_address:
        keys.append("e:" + address)
    folded = _name_key(name)
    if folded in _PLACEHOLDER_NAMES:
        folded = ""
    if len(folded.split()) >= 2:
        keys.append("n:" + folded)
    noreply = _NOREPLY_RE.match(address)
    if noreply:
        keys.append("login:" + noreply.group(1))
    elif folded and " " not in folded:
        # a lone name is only a hint: it joins a noreply login of the same text, never
        # another lone name (see `_commits_per_person`)
        keys.append("lone:" + folded)
    return keys


def _commits_per_person(commits: list[tuple[str, str, str, str, str]]) -> list[int]:
    """Commit counts per person, merging the pairs that share an identity key.

    Each distinct (name, address) pair is one node; pairs that share any key are joined
    (union-find), so the work grows with the number of pairs, not the number of commits.
    """
    pairs = Counter((c[2], c[3]) for c in commits)
    parent = list(range(len(pairs)))

    def find(i: int) -> int:
        while parent[i] != i:
            parent[i] = parent[parent[i]]
            i = parent[i]
        return i

    first_with: dict[str, int] = {}
    lone_names: list[tuple[str, int]] = []
    for index, (name, email) in enumerate(pairs):
        for key in _identity_keys(name, email):
            if key.startswith("lone:"):
                lone_names.append((key[5:], index))
                continue
            other = first_with.setdefault(key, index)
            parent[find(index)] = find(other)
    # A lone name joins a noreply login of the same text only when one identity has that
    # name; otherwise two different people called "John" would be joined through the login.
    by_name: dict[str, list[int]] = {}
    for login, index in lone_names:
        by_name.setdefault(login, []).append(index)
    for login, indexes in by_name.items():
        if len(indexes) == 1 and "login:" + login in first_with:
            parent[find(indexes[0])] = find(first_with["login:" + login])
    people: Counter[int] = Counter()
    for index, count in enumerate(pairs.values()):
        people[find(index)] += count
    return list(people.values())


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
    per_person = sorted(_commits_per_person(humans), reverse=True)
    total = len(humans)
    covered = 0
    bus = 0
    for n in per_person:
        covered += n
        bus += 1
        if covered * 2 >= total:
            break
    out.update(
        ticket_ref_commit_count=ticketed,
        ticket_ref_commit_share=ticketed / total,
        bus_factor=bus,
        top_author_commit_share=per_person[0] / total,
    )
    return out


# ---------------------------------------------------------------------------
# Licence family
# ---------------------------------------------------------------------------

#: Least to most restrictive. An OR takes the lowest rank on offer, an AND the highest.
_RANK = {"permissive": 0, "weak_copyleft": 1, "strong_copyleft": 2, "other": 3, "proprietary": 4}

# Anchored at the start of a single identifier, so "LGPL" and "AGPL" are never read as
# "GPL": the letters before GPL are part of what the pattern has to match.
_SOURCE_AVAILABLE_ID = re.compile(
    r"^(?:BUSL|BSL-1\.1|FSL|FCL|SSPL|ELASTIC|POLYFORM|COMMONS-CLAUSE)(?![A-Z0-9])"
)
#: GPL plus one of these exceptions lets other code link to the work, which is what the
#: weak copyleft licences do.
_LINKING_EXCEPTION_ID = re.compile(r"CLASSPATH|GCC-EXCEPTION|LINKING-EXCEPTION")
_ID_FAMILIES = (
    # Source-available licences first: they read like open source but are not, whatever
    # licence they promise to turn into later (FSL-1.1-MIT, BUSL-1.1 with an Apache change).
    # BSL-1.1 is the Business Source License; only BSL-1.0 (Boost) is permissive.
    (_SOURCE_AVAILABLE_ID, "other"),
    (re.compile(r"^(?:LGPL|MPL|EPL|CDDL)(?![A-Z])"), "weak_copyleft"),
    (re.compile(r"^(?:AGPL|GPL|EUPL|OSL)(?![A-Z])"), "strong_copyleft"),
    (
        re.compile(
            r"^(?:MIT|BSD|APACHE|ISC|UNLICENSE|ZLIB|0BSD|BSL-1\.0|CC0|PYTHON|PSF|AFL|NCSA"
            r"|POSTGRESQL|X11|UPL|HPND|WTFPL|ARTISTIC-2\.0)(?![A-Z])"
        ),
        "permissive",
    ),
    # Creative Commons Attribution only; the ShareAlike and NonCommercial kinds stay `other`.
    (re.compile(r"^CC-BY-[34]\.0(?![A-Z0-9.-])"), "permissive"),
)
_SPDX_TOKEN = re.compile(r"\(|\)|[^\s()]+")


def _family_of_id(token: str) -> str:
    upper = token.upper()
    if upper in ("UNLICENSED", "PROPRIETARY"):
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
    A `WITH` exception is ignored, except a source-available one (`MIT WITH Commons-Clause`
    is `other`) and a GPL linking exception (weak copyleft).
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
            exception = tokens[pos + 1].upper()
            if _SOURCE_AVAILABLE_ID.match(exception):
                family = "other"
            elif family == "strong_copyleft" and _LINKING_EXCEPTION_ID.search(exception):
                family = "weak_copyleft"
            pos += 2
        return family

    return parse_or()


#: Source-available licences follow the same rule as the others: the earliest licence name in
#: the text wins. An MIT file that mentions its BUSL history after its own MIT text is still
#: MIT, and a BUSL file naming Apache as its future licence is BUSL. They often name Apache or
#: MIT as the licence they become later, and the GNU text sits inside the SSPL. None of them
#: is open source, so the family is `other`.
_SOURCE_AVAILABLE_TEXT = re.compile(
    r"BUSINESS\s+SOURCE\s+LICENSE|\bBUSL\b|FUNCTIONAL\s+SOURCE\s+LICENSE|\bFSL-1"
    r"|FAIR\s+CORE\s+LICENSE|\bFCL-1|SERVER\s+SIDE\s+PUBLIC\s+LICENSE|\bSSPL\b"
    r"|ELASTIC\s+LICENSE|POLYFORM"
)
#: The Commons Clause is a condition added to another licence, above or below its text.
_COMMONS_CLAUSE = re.compile(r"COMMONS\s+CLAUSE\W+LICENSE\s+CONDITION")
#: A GPL text that says it lets other code link to it is not a strong copyleft grant.
_LINKING_EXCEPTION_TEXT = re.compile(
    r"CLASSPATH\s+EXCEPTION|LINKING\s+EXCEPTION|RUNTIME\s+LIBRARY\s+EXCEPTION"
)
#: Wording only a licence's own text has. A file with one of these is a licence, not a pointer
#: to other licence files, even if it also names a sibling such as LICENSE-DOCS.
_LICENCE_BODY = re.compile(
    r"PERMISSION\s+IS\s+HEREBY\s+GRANTED|REDISTRIBUTION\s+AND\s+USE\s+IN\s+SOURCE\s+AND\s+BINARY"
    r"|PERMISSION\s+TO\s+USE,\s+COPY,\s+MODIFY|TERMS\s+AND\s+CONDITIONS\s+FOR"
    r"|THE\s+LICENSES\s+FOR\s+MOST\s+SOFTWARE|THIS\s+PROGRAM\s+IS\s+FREE\s+SOFTWARE"
    r"|MOZILLA\s+PUBLIC\s+LICENSE,?\s+VERSION|1\.\s+DEFINITIONS"
    r"|LICENSED\s+UNDER\s+THE\s+APACHE\s+LICENSE"
)


def _is_source_available(text: str) -> bool:
    upper = text.upper()
    if _COMMONS_CLAUSE.search(upper):
        return True
    found = _SOURCE_AVAILABLE_TEXT.search(upper)
    if not found:
        return False
    open_source = [m.start() for p, _ in _TEXT_FAMILIES if (m := p.search(upper))]
    return not open_source or found.start() <= min(open_source)


_TEXT_FAMILIES = (
    (re.compile(r"GNU\s+LESSER\s+GENERAL\s+PUBLIC|\bLGPL\b"), "weak_copyleft"),
    (
        re.compile(
            r"MOZILLA\s+PUBLIC\s+LICENSE|ECLIPSE\s+PUBLIC\s+LICENSE"
            r"|COMMON\s+DEVELOPMENT\s+AND\s+DISTRIBUTION\s+LICENSE"
        ),
        "weak_copyleft",
    ),
    (re.compile(r"GNU\s+AFFERO\s+GENERAL\s+PUBLIC|\bAGPL\b"), "strong_copyleft"),
    (re.compile(r"GNU\s+GENERAL\s+PUBLIC\s+LICENSE|\bGPL\b"), "strong_copyleft"),
    (
        re.compile(r"EUROPEAN\s+UNION\s+PUBLIC\s+LICEN[CS]E|\bEUPL\b|OPEN\s+SOFTWARE\s+LICENSE"),
        "strong_copyleft",
    ),
    (
        re.compile(
            r"\bMIT\s+LICENSE\b|PERMISSION\s+IS\s+HEREBY\s+GRANTED,\s+FREE\s+OF\s+CHARGE"
            r"|APACHE\s+LICENSE|\bBSD\b|\bISC\s+LICENSE\b"
            r"|PERMISSION\s+TO\s+USE,\s+COPY,\s+MODIFY,\s+AND(?:/OR)?\s+DISTRIBUTE"
            r"|FREE\s+AND\s+UNENCUMBERED\s+SOFTWARE|\bZLIB\b"
            # BSD text never says "BSD": it is known by its grant sentence.
            r"|REDISTRIBUTION\s+AND\s+USE\s+IN\s+SOURCE\s+AND\s+BINARY\s+FORMS"
            r"|BOOST\s+SOFTWARE\s+LICENSE|\bCC0\b|CREATIVE\s+COMMONS\s+ZERO"
            r"|PYTHON\s+SOFTWARE\s+FOUNDATION\s+LICENSE|\bWTFPL\b|DO\s+WHAT\s+THE\s+F\w+\s+YOU\s+WANT"
            r"|ARTISTIC\s+LICENSE|CREATIVE\s+COMMONS\s+ATTRIBUTION\s+[34]\.0"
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
    if _is_source_available(text):
        return "other"
    best = None
    for pattern, family in _TEXT_FAMILIES:
        match = pattern.search(upper)
        if match and (best is None or match.start() < best[0]):
            best = (match.start(), family)
    if best:
        if best[1] == "strong_copyleft" and _LINKING_EXCEPTION_TEXT.search(upper):
            return "weak_copyleft"
        return best[1]
    if "ALL RIGHTS RESERVED" in upper and not _GRANT_WORDS.search(upper):
        return "proprietary"
    return "other"


_LICENCE_FILE_PREFIXES = ("LICENSE", "LICENCE", "COPYING", "UNLICENSE")
#: A name part like these marks a file about the code the project bundles, not its own licence.
_BUNDLED_LICENCE_WORDS = ("THIRD", "3RD", "NOTICE", "VENDOR", "DEPENDENC", "BUNDLED")
#: Only these count as a file extension. `LICENSE.GPL` and `LICENSE.enterprise` name a licence.
_FILE_EXTENSIONS = (".MD", ".TXT", ".RST", ".MARKDOWN", ".HTML", ".ADOC", ".ORG")
_MAX_MANIFEST_BYTES = 1_000_000
_MAX_LOCKFILE_BYTES = 50_000_000
_MAX_LICENCE_FILES = 20


def _read_licence_file(entry: Path) -> str | None:
    """The file's text (capped), or None when it cannot be read. An empty file is ''."""
    try:
        raw = fileguard.read_bytes(entry, None, identity._MAX_LICENCE_BYTES)
    except OSError:
        return None
    return raw.decode("utf-8", errors="replace")


def _licence_files(repo: Path) -> list[tuple[str, str]]:
    """(upper-case name, text) for every root LICENSE, LICENCE, COPYING or UNLICENSE file,
    in name order. A directory, a symlink or a file that cannot be read is skipped."""
    try:
        entries = sorted(repo.iterdir(), key=lambda p: p.name)
    except OSError:
        return []
    found = []
    for entry in entries:
        name = entry.name.upper()
        if not name.startswith(_LICENCE_FILE_PREFIXES) or not fileguard.is_regular_file(
            entry, repo
        ):
            continue
        text = _read_licence_file(entry)
        if text is not None:
            found.append((name, text))
        if len(found) >= _MAX_LICENCE_FILES:
            break
    return found


def _stem(name: str) -> str:
    """The upper-case name without a real file extension."""
    for ext in _FILE_EXTENSIONS:
        if name.endswith(ext):
            return name[: -len(ext)]
    return name


def _is_lesser_name(stem: str) -> bool:
    """COPYING.LESSER, COPYING.LIB (the older name) and anything called LGPL."""
    return stem.startswith(("COPYING.LESSER", "COPYING.LIB")) or "LGPL" in stem


def _is_main_licence_name(name: str) -> bool:
    """Whether the name is plain LICENSE / COPYING (real extensions allowed), or a GNU lesser
    licence beside it, with no `-MIT` or `.GPL` style tail."""
    stem = _stem(name)
    return stem in _LICENCE_FILE_PREFIXES or _is_lesser_name(stem)


def _most(families: list[str], pick) -> str:
    """The most or least restrictive of the families, ignoring `other` when anything else is
    there: a file that names no licence does not outvote one that does."""
    return pick([f for f in families if f != "other"] or ["other"], key=_RANK.__getitem__)


def _family_from_files(files: list[tuple[str, str]]) -> tuple[str | None, bool]:
    """(family, recognised) from all the root licence files. Family is None with no files.
    `recognised` is false when no file named a licence, so a manifest may speak instead.

    - Files about bundled code (`LICENSE-THIRD-PARTY`, `LICENSE-3rdparty.csv`) are not the
      project's licence. With nothing else the family is `other`, not recognised.
    - A GNU layout, COPYING with the GPL plus COPYING.LESSER or COPYING.LIB, is the LGPL: the
      GPL file is only the base text it builds on.
    - A plain LICENSE that only points at sibling files (`see LICENSE-GPL and LICENSE-MIT`)
      is a pointer and is set aside.
    - Plain LICENSE / COPYING files all bind, so the most restrictive family wins, except
      that a source-available one wins outright.
    - With only tailed files (`LICENSE-MIT`, `LICENSE.APACHE`) the project is dual licensed,
      and the user picks, so the most permissive family wins.
    """
    if not files:
        return None, False
    own = [(n, t) for n, t in files if not any(w in n for w in _BUNDLED_LICENCE_WORDS)]
    if not own:
        return "other", False
    texts = dict(own)
    families = {n: _family_from_text(t) for n, t in own}
    main = {n: f for n, f in families.items() if _is_main_licence_name(n)}
    tailed = {n: f for n, f in families.items() if n not in main}

    if any(_is_lesser_name(_stem(n)) for n in main):
        for name in [n for n, f in main.items() if f == "strong_copyleft"]:
            if not _is_lesser_name(_stem(name)):
                del main[name]
    tailed_names = [_stem(n) for n in tailed]
    for name in list(main):
        text = texts[name]
        upper = text.upper()
        if any(t in upper for t in tailed_names) and not _LICENCE_BODY.search(upper):
            del main[name]

    if any(_is_source_available(texts[n]) for n in main):
        return "other", True
    if main:
        chosen = _most(list(main.values()), max)
    else:
        chosen = _most(list(tailed.values()), min)
    # Only the family actually chosen counts: a tailed file that was outvoted must not stop
    # the manifest from speaking when the main file names no licence.
    return chosen, chosen != "other"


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
        if text.upper().startswith("SEE LICENSE IN"):
            # npm's "SEE LICENSE IN <file>" names a file inside the repository: read it.
            family = _named_file_family(repo, text[len("SEE LICENSE IN") :].strip())
            if family is not None:
                return family
        elif text and _looks_like_spdx(text):
            return family_from_spdx(text)
    return None


def _named_file_family(repo: Path, name: str) -> str | None:
    """The family of the licence file a manifest names, or None when the name is not a plain
    path inside the repository, the file is a link or cannot be read."""
    path = PurePosixPath(name)
    if not name or path.is_absolute() or ".." in path.parts or "\\" in name:
        return None
    target = repo.joinpath(*path.parts)
    if not fileguard.is_regular_file(target, repo):
        return None
    text = _read_licence_file(target)
    if not text:
        return None
    # A readable file that names no licence is still a declared licence file: `other`.
    return _family_from_text(text)


def _count_copyleft(licences) -> tuple[int, int]:
    """(copyleft, strong copyleft) over an iterable of licence fields. Strong is a subset of
    copyleft."""
    copyleft = strong = 0
    for field in licences:
        values = _license_values(field)
        if not values:
            continue
        # A list of licences on one package is a choice (composer, old npm `licenses`).
        family = family_from_spdx(" OR ".join(f"({v})" for v in values))
        if family == "strong_copyleft":
            strong += 1
            copyleft += 1
        elif family == "weak_copyleft":
            copyleft += 1
    return copyleft, strong


def _ships_third_party(key: str, entry) -> bool:
    """Whether a package-lock `packages` entry is an installed, non-dev third-party package.

    Workspace sources (`packages/app`) have no `node_modules` in their key, and the stubs that
    point at them (`link: true`) are the project's own code.
    """
    if not isinstance(entry, dict):
        return False
    if entry.get("link") or entry.get("dev") or entry.get("extraneous"):
        return False
    return key.startswith("node_modules/") or "/node_modules/" in key


def _copyleft_counts(repo: Path) -> tuple[int, int] | None:
    """Copyleft and strong-copyleft dependency counts from the lockfiles, or None when no
    supported lockfile is there or one that is cannot be read.

    Only third-party packages that ship count: npm `node_modules/...` entries that are not
    `link` stubs (the project's own workspace packages), not `dev` and not `extraneous`
    (`devOptional` does count: it is needed by something that ships), and composer
    `packages` (not `packages-dev`). Each lockfile path (`node_modules/a`,
    `node_modules/x/node_modules/a`) counts once, so one package locked at two depths
    counts twice.
    """
    total = [0, 0]
    seen = False
    lock_counted = False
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
                if _ships_third_party(key, entry)
            )
            total = [total[0] + found[0], total[1] + found[1]]
            seen = True
            lock_counted = True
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
    # An npm lockfile in a format not read here (package-lock v1, yarn, pnpm) means the
    # count would miss packages. Null says "not measured"; a partial number would say "done".
    npm_read = lock_counted
    npm_present = any(
        fileguard.is_regular_file(repo / name, repo)
        for name in ("package-lock.json", "npm-shrinkwrap.json", "yarn.lock", "pnpm-lock.yaml")
    )
    if npm_present and not npm_read:
        return None
    return (total[0], total[1]) if seen else None


def from_tree(repo: Path, tree_raw: dict) -> dict:
    """Layer flags, licence family and copyleft dependency counts.

    A layer counts on evidence only: a framework dependency or marker file found by
    `layers.detect` in the root and a few folders down. The language of a source file is never
    evidence. The tree output's private `_layer_paths` is the file list for that; without it
    the tree is walked here.
    """
    paths = tree_raw.get("_layer_paths")
    if paths is None:
        paths = tree.layer_paths(tree.walk_source_files(repo))
    found = layers.detect(repo, paths)
    has_client = bool(found["client"])
    has_server = bool(found["server"])
    iac = tree_raw.get("iac_file_count")
    has_infra = isinstance(iac, int) and iac > 0

    # A recognised licence file is the legal text and wins over the manifest (npm init
    # writes ISC there by default). The manifest speaks only when no file names a licence.
    files = _licence_files(repo)
    family, recognised = _family_from_files(files)
    manifest = None if recognised else _manifest_family(repo)
    if manifest is not None:
        family = manifest
    present = family is not None

    counts = _copyleft_counts(repo)
    copyleft, strong = counts if counts else (None, None)
    if counts is None or family is None:
        conflict = None
    else:
        # Any project that is not itself strong copyleft cannot take on a strong copyleft
        # dependency without a licence question: permissive, weak, proprietary or other.
        conflict = family != "strong_copyleft" and strong > 0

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
    """Lines whose last change (by author date) falls before 1 December 2022, and their share.

    Blame has already followed moved lines and skipped the formatting commits the repository
    lists, so this is a floor on the code written then, over non-test source, not an exact count.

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


class _OneRedirect(urllib.request.HTTPRedirectHandler):
    """Follows one 301, 302, 307 or 308, and only when it stays on https://api.github.com.

    GitHub answers a renamed or moved repository with a redirect to `/repositories/<id>` on
    the same API host. Any other redirect, or a second one, is refused.
    """

    def __init__(self) -> None:
        self._followed = 0

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        target = urllib.parse.urlsplit(newurl)
        if (
            code not in (301, 302, 307, 308)
            or self._followed
            or target.scheme != "https"
            or target.hostname != "api.github.com"
        ):
            return None
        self._followed += 1
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def _on_api_host(response) -> bool:
    geturl = getattr(response, "geturl", None)
    if geturl is None:
        return True
    return urllib.parse.urlsplit(geturl()).hostname == "api.github.com"


def _is_rate_limited(exc: urllib.error.HTTPError) -> bool:
    """GitHub's anonymous limit (60 requests an hour): a 429, or a 403 that says none are left."""
    if exc.code == 429:
        return True
    headers = exc.headers
    if exc.code != 403 or headers is None:
        return False
    return headers.get("X-RateLimit-Remaining") == "0" or headers.get("Retry-After") is not None


def _public(public, fork, reason) -> dict:
    return {"public_on_host": public, "fork_of_public": fork, "public_probe_reason": reason}


def public_status(full_name: str | None, enabled: bool, host: str | None, opener=None) -> dict:
    """Whether github.com lists this repository publicly, from one anonymous request.

    Only github.com remotes are asked, and only for a name of the plain `owner/name` shape.
    No credential of any kind is sent. 200 is public (with the host's own fork flag), 404 is
    not, a 429 or a 403 that says the anonymous limit is spent is "rate_limited", and anything
    else -- including a slow or failed connection -- is "unreachable". One redirect to
    api.github.com (a renamed repository) is followed; `github.com` and `www.github.com`
    remotes are asked.
    `opener` stands in for urllib's in tests.
    """
    if not enabled:
        return _public(None, None, "disabled_by_flag")
    if (
        not full_name
        or host is None
        or host.lower() not in ("github.com", "www.github.com")
        or not _FULL_NAME_RE.match(full_name)
    ):
        return _public(None, None, "not_github")
    url = "https://api.github.com/repos/" + urllib.parse.quote(full_name, safe="/")
    request = urllib.request.Request(url, headers={"User-Agent": "hazina-review"}, method="GET")
    opener = opener or urllib.request.build_opener(_OneRedirect)
    try:
        with opener.open(request, timeout=_PROBE_TIMEOUT_S) as response:
            if getattr(response, "status", 200) != 200 or not _on_api_host(response):
                return _public(None, None, "unreachable")
            body = response.read(_PROBE_MAX_BODY)
    except urllib.error.HTTPError as exc:
        if exc.code == 404:
            return _public(False, None, None)
        if _is_rate_limited(exc):
            return _public(None, None, "rate_limited")
        return _public(None, None, "unreachable")
    except (urllib.error.URLError, http.client.HTTPException, OSError, ValueError):
        return _public(None, None, "unreachable")
    try:
        data = json.loads(body.decode("utf-8", errors="replace"))
    except (ValueError, RecursionError):
        data = None
    fork = data.get("fork") if isinstance(data, dict) else None
    return _public(True, fork if isinstance(fork, bool) else None, None)
