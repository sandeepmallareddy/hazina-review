"""Which application layers a repository has: a user-facing client, a server, or both.

Used only by the extra signals (`extended.from_tree`). A layer comes from evidence and never
from the language of a file: a framework dependency in a manifest, or a file that exists to
configure one platform. Go, Java, C#, PHP, Ruby and Rust are used for servers and for
command-line tools and libraries alike, so a source file in one of them says nothing.

Manifests and markers are looked for in the repository root and in folders a few levels down
(`vocab.LAYER_MAX_DEPTH`), because a monorepo keeps `frontend/`, `backend/` and `infra/`
side by side. The file list is the one the tree pass already built (`tree.layer_paths` narrows
it), so no folder is walked a second time.

A server framework counts only when it is a shipped (runtime) dependency: a library that
lists `express` in `devDependencies`, `axum` in `[dev-dependencies]` or `flask` in an extra
uses it for tests or as an optional integration, and is not a server. Client frameworks also
count from dev dependencies, because front-end apps list `svelte`, `electron` and the like there.
This reader is separate from the tree module's, which merges every kind of dependency for the
fields it also reports.

The tree module's parsing helpers are reused read-only; nothing here changes what that module
reports.
"""

from __future__ import annotations

import json
import re
import tomllib
from pathlib import Path, PurePosixPath

from hazina_scan import fileguard, tree, vocab

#: Manifests the dependency reader opens, one folder at a time.
_DEPENDENCY_MANIFESTS = frozenset(
    {
        "package.json",
        "requirements.txt",
        "pyproject.toml",
        "Pipfile",
        "setup.py",
        "setup.cfg",
        "go.mod",
        "Cargo.toml",
        "Gemfile",
        "composer.json",
    }
)

#: Python requirement files inside a `requirements/` folder that are shipped, not dev or test.
_SHIPPED_REQUIREMENTS = frozenset({"base.txt", "prod.txt", "production.txt", "common.txt"})

_GEM_LINE = re.compile(r"""^\s*gem\s+['"]([^'"]+)['"](.*)$""")
_GEM_GROUP_DO = re.compile(r"^\s*group\s+(.+?)\s+do\b")
_ANY_DO = re.compile(r"\bdo\s*(\|[^|]*\|)?\s*$")
_BLOCK_START = re.compile(r"^\s*(if|unless|case|begin|while|until)\b")
_GEM_INLINE_GROUP = re.compile(r"(?:\bgroups?:|:groups?\s*=>)\s*(\[[^\]]*\]|:\w+|['\"]\w+['\"])")
_GEM_DEV_GROUPS = frozenset({"development", "test"})

#: The most of one build file or project file that is read.
_TEXT_BYTES = 2_000_000

_DEPENDENCY_RULES: dict[tuple[str, str], list[tuple[str, tuple[str, ...]]]] = {}
for _eco, _name, _label, _layers in vocab.LAYER_DEPENDENCIES:
    _DEPENDENCY_RULES.setdefault((_eco, _name), []).append((_label, _layers))

_TEXT_RULES = [
    (name, re.compile(pattern), label, layers)
    for name, pattern, label, layers in vocab.LAYER_MANIFEST_TEXT
]
_MARKER_RULES = {name: (label, layers) for name, label, layers in vocab.LAYER_MARKER_FILES}
#: The shipped requirement list a setup.py passes to setup(); extras and test lists are not it.
_INSTALL_REQUIRES = re.compile(r"\binstall_requires\s*=\s*\[(.*?)\]", re.DOTALL)
_GO_VERSION_SUFFIX = re.compile(r"/v\d+$")


def _read(path: Path, root: Path, cap: int = tree.MANIFEST_PARSE_BYTES) -> str:
    """The text of a file inside `root`, or "" when missing, not a regular file or unreadable."""
    if not fileguard.is_regular_file(path, root):
        return ""
    try:
        return fileguard.read_bytes(path, root, cap).decode("utf-8", errors="replace")
    except OSError:
        return ""


def _json(path: Path, root: Path) -> dict:
    try:
        parsed = json.loads(_read(path, root))
    except ValueError:
        return {}
    return parsed if isinstance(parsed, dict) else {}


def _toml(path: Path, root: Path) -> dict:
    try:
        return tomllib.loads(_read(path, root))
    except (ValueError, RecursionError):
        return {}


def _requirements(text: str) -> list[str]:
    return [tree._requirement_name(line.split("#", 1)[0]) for line in text.splitlines()]


def _group_names(text: str) -> set[str]:
    return {a or b for a, b in re.findall(r":(\w+)|['\"](\w+)['\"]", text)}


def _dev_only(text: str) -> bool:
    names = _group_names(text)
    return bool(names) and names <= _GEM_DEV_GROUPS


def _gems(gemfile: str) -> tuple[list[str], list[str]]:
    """(shipped, dev/test-only) gem names. A gem inside `group :development, :test do ... end`
    or with an inline `group: :test` is dev only. Production-group and `platforms` blocks stay
    shipped."""
    blocks: list[bool] = []  # one per open `do`; True for a dev/test-only group
    shipped: list[str] = []
    dev: list[str] = []
    for line in gemfile.splitlines():
        code = line.split("#", 1)[0]
        one_line = re.search(r"\bend\s*$", code)
        if group := _GEM_GROUP_DO.match(code):
            if not one_line:
                blocks.append(_dev_only(group.group(1)))
            elif gem := _GEM_LINE.match(code[group.end() :]):
                (dev if _dev_only(group.group(1)) else shipped).append(gem.group(1))
        elif _ANY_DO.search(code) or (_BLOCK_START.match(code) and not one_line):
            blocks.append(False)
        elif re.match(r"^\s*end\b", code):
            if blocks:
                blocks.pop()
        elif gem := _GEM_LINE.match(code):
            inline = _GEM_INLINE_GROUP.search(gem.group(2))
            is_dev = any(blocks) or bool(inline and _dev_only(inline.group(1)))
            (dev if is_dev else shipped).append(gem.group(1))
    return shipped, dev


def folder_dependencies(root: Path) -> tuple[dict[str, set[str]], dict[str, set[str]]]:
    """The dependencies one folder declares: (shipped, other), each keyed by ecosystem.

    Shipped means installed to run the project. Other means dev, test, build, peer-less
    extras and the like; only npm and Cargo keep them, because client frameworks (Svelte,
    Electron, Tauri) are often declared there. Names are normalised the way the tree module
    does, so the rule tables match both.
    """
    shipped: dict[str, set[str]] = {}
    other: dict[str, set[str]] = {}

    def add(table: dict[str, set[str]], ecosystem: str, names) -> None:
        for raw in names:
            name = tree._normalize_dep_name(raw)
            if name:
                table.setdefault(ecosystem, set()).add(name)

    def read(*parts: str) -> str:
        return _read(root.joinpath(*parts), root)

    package = _json(root / "package.json", root)
    add(shipped, "npm", tree._mapping(package.get("dependencies")))
    for field in ("devDependencies", "peerDependencies", "optionalDependencies"):
        add(other, "npm", tree._mapping(package.get(field)))

    cargo = _toml(root / "Cargo.toml", root)
    add(shipped, "cargo", tree._mapping(cargo.get("dependencies")))
    for field in ("dev-dependencies", "build-dependencies"):
        add(other, "cargo", tree._mapping(cargo.get(field)))
    add(other, "cargo", tree._mapping(tree._mapping(cargo.get("workspace")).get("dependencies")))

    # Python: only what is installed to run the project.
    add(shipped, "pypi", _requirements(read("requirements.txt")))
    for name in _SHIPPED_REQUIREMENTS:
        add(shipped, "pypi", _requirements(read("requirements", name)))
    pyproject = _toml(root / "pyproject.toml", root)
    add(
        shipped,
        "pypi",
        tree._python_requirement_names(tree._mapping(pyproject.get("project")).get("dependencies")),
    )
    poetry = tree._mapping(tree._mapping(pyproject.get("tool")).get("poetry"))
    add(shipped, "pypi", tree._mapping(poetry.get("dependencies")))
    add(shipped, "pypi", tree._mapping(_toml(root / "Pipfile", root).get("packages")))
    for block in _INSTALL_REQUIRES.findall(read("setup.py")):
        add(shipped, "pypi", [tree._requirement_name(q) for q in tree._QUOTED.findall(block)])
    cfg = read("setup.cfg")
    names = []
    in_block = False
    for line in cfg.splitlines():
        if re.match(r"^\s*install_requires\s*=", line):
            in_block = True
            names.append(tree._requirement_name(line.split("=", 1)[1]))
        elif in_block and line.strip() and not line[:1].isspace():
            in_block = False
        elif in_block:
            names.append(tree._requirement_name(line))
    add(shipped, "pypi", names)

    # Go: a requirement marked `// indirect` is somebody else's dependency.
    gomod = "\n".join(line for line in read("go.mod").splitlines() if "// indirect" not in line)
    add(shipped, "go", tree._GO_MODULE.findall(gomod))

    shipped_gems, dev_gems = _gems(read("Gemfile"))
    add(shipped, "gem", shipped_gems)
    add(other, "gem", dev_gems)
    add(shipped, "composer", tree._mapping(_json(root / "composer.json", root).get("require")))
    return shipped, other


def _from_dependencies(root: Path, found: dict[str, set[str]]) -> None:
    shipped, other = folder_dependencies(root)
    for table, is_shipped in ((shipped, True), (other, False)):
        for ecosystem, dependency_names in table.items():
            for name in dependency_names:
                if ecosystem == "go":
                    name = _GO_VERSION_SUFFIX.sub("", name)
                for label, layers in _DEPENDENCY_RULES.get((ecosystem, name), ()):
                    for layer in layers:
                        # Only a server-only framework must be shipped. A full-stack one
                        # (SvelteKit, Nuxt) is often declared as a dev dependency.
                        if layers == vocab.SERVER and not is_shipped:
                            continue
                        found[layer].add(label)


def _text_rules_for(rel_path: str) -> list:
    base = PurePosixPath(rel_path).name
    return [
        rule
        for rule in _TEXT_RULES
        if base == rule[0] or (rule[0][0] == "." and base.endswith(rule[0]))
    ]


def _from_text(repo: Path, rel_path: str, rules: list, found: dict[str, set[str]]) -> None:
    path = repo / rel_path
    if not fileguard.is_regular_file(path, repo):
        return
    try:
        text = fileguard.read_bytes(path, repo, _TEXT_BYTES).decode("utf-8", errors="replace")
    except OSError:
        return
    for _, pattern, label, layers in rules:
        if pattern.search(text):
            for layer in layers:
                found[layer].add(label)


def detect(repo: Path, rel_paths: list[str]) -> dict[str, set[str]]:
    """The labels found for each layer: `{"client": {...}, "server": {...}}`.

    `rel_paths` are posix paths relative to `repo`, already narrowed by `tree.layer_paths`.

    Cost: one pass over the list, then one read of each build or project file the text rules
    name (at most `vocab.LAYER_MAX_TEXT_FILES`) and of each manifest folder (at most
    `vocab.LAYER_MAX_MANIFEST_FOLDERS`), shallowest first, stopping once both layers are
    found. A repository with many thousands of files does no more than a few hundred reads.
    """
    found: dict[str, set[str]] = {"client": set(), "server": set()}
    manifest_folders: set[str] = set()
    text_files: list[tuple[str, list]] = []
    for rel in sorted(rel_paths, key=lambda p: (p.count("/"), p)):
        base = PurePosixPath(rel).name
        if base in _MARKER_RULES:
            label, layers = _MARKER_RULES[base]
            for layer in layers:
                found[layer].add(label)
        parent = PurePosixPath(rel).parent
        if base in _DEPENDENCY_MANIFESTS:
            manifest_folders.add(str(parent))
        elif base in _SHIPPED_REQUIREMENTS and parent.name == "requirements":
            manifest_folders.add(str(parent.parent))
        rules = _text_rules_for(rel)
        if rules:
            text_files.append((rel, rules))

    def done() -> bool:
        return bool(found["client"] and found["server"])

    for rel, rules in text_files[: vocab.LAYER_MAX_TEXT_FILES]:
        if done():
            return found
        _from_text(repo, rel, rules, found)
    shallow_first = sorted(manifest_folders, key=lambda f: (f.count("/"), f))
    for folder in shallow_first[: vocab.LAYER_MAX_MANIFEST_FOLDERS]:
        if done():
            break
        root = repo if folder == "." else repo / folder
        _from_dependencies(root, found)
    return found
