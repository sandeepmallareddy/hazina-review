"""Our own extra signals: ticket references, bus factor, layers, licence, dates, public status."""

import http.client
import io
import json
import urllib.error
from collections import Counter
from datetime import date

import pytest

from hazina_scan import extended
from tests.conftest import _git, make_repo


def _commits(specs):
    """specs: list of (author, message). Each commit gets its own date, same email pattern."""
    out = []
    for i, (author, msg) in enumerate(specs):
        out.append(
            {
                "msg": msg,
                "name": author,
                "email": f"{author.lower().replace(' ', '')}@example.com",
                "date": f"2024-01-{i + 1:02d}T10:00:00+00:00",
            }
        )
    return out


def _history(tmp_path, specs):
    return make_repo(tmp_path, {"a.txt": "x\n"}, _commits(specs))


# --- history ---------------------------------------------------------------------------


def test_ticket_refs_are_counted_and_merges_excluded(tmp_path):
    repo = _history(
        tmp_path,
        [("Ann", "PAY-12 fix"), ("Ann", "fixes #4"), ("Ann", "tidy"), ("Ann", "more tidy")],
    )
    _git(repo, "checkout", "-q", "--orphan", "other")
    (repo / "b.txt").write_text("y\n")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "Merge pull request #9 side")
    _git(repo, "checkout", "-q", "main")
    _git(repo, "merge", "-q", "--allow-unrelated-histories", "-m", "Merge pull request #9", "other")
    out = extended.from_history(repo, 60)
    # 4 commits above + the "Merge pull request #9 side" commit on the orphan branch (not
    # a merge itself, so it counts as one commit without a ticket); the merge is excluded.
    assert out["ticket_ref_commit_count"] == 2
    assert out["ticket_ref_commit_share"] == pytest.approx(2 / 5)
    assert len(out["root_commit_digests"]) == 2
    assert out["root_commit_digests"] == sorted(out["root_commit_digests"])
    assert all(len(d) == 16 for d in out["root_commit_digests"])


def test_ticket_share_over_four_commits(tmp_path):
    repo = _history(
        tmp_path, [("Ann", "PAY-12 fix"), ("Ann", "fixes #4"), ("Ann", "x"), ("Ann", "y")]
    )
    # make_repo with explicit commits makes exactly those four commits
    out = extended.from_history(repo, 60)
    assert out["ticket_ref_commit_count"] == 2
    assert out["ticket_ref_commit_share"] == 0.5
    assert len(out["root_commit_digests"]) == 1


def test_ticket_key_is_case_sensitive_and_keywords_are_not(tmp_path):
    repo = _history(
        tmp_path, [("Ann", "pay-12 nothing"), ("Ann", "CLOSES #7"), ("Ann", "see /issues/3")]
    )
    assert extended.from_history(repo, 60)["ticket_ref_commit_count"] == 2


@pytest.mark.parametrize(
    "counts, expected",
    [((6, 2, 2), 1), ((3, 3, 3, 1), 2)],
)
def test_bus_factor(tmp_path, counts, expected):
    specs = []
    for i, n in enumerate(counts):
        specs += [(f"Dev {i}", f"work {i}-{k}") for k in range(n)]
    out = extended.from_history(_history(tmp_path, specs), 60)
    assert out["bus_factor"] == expected
    assert out["top_author_commit_share"] == pytest.approx(max(counts) / sum(counts))


def test_bots_are_excluded(tmp_path):
    specs = [("Ann", "a"), ("Ann", "b"), ("dependabot[bot]", "bump"), ("dependabot[bot]", "bump2")]
    out = extended.from_history(_history(tmp_path, specs), 60)
    assert out["bus_factor"] == 1
    assert out["top_author_commit_share"] == 1.0


def test_only_bots_leaves_nothing_measured(tmp_path):
    out = extended.from_history(_history(tmp_path, [("dependabot[bot]", "bump")]), 60)
    assert out["bus_factor"] is None
    assert out["ticket_ref_commit_share"] is None
    assert len(out["root_commit_digests"]) == 1


def test_separator_characters_inside_a_message_do_not_break_the_read(tmp_path):
    msg = "PAY-1 odd\x1f body\x1e more\nsecond line"
    repo = make_repo(
        tmp_path,
        {"a.txt": "x\n"},
        [{"msg": "first"}, {"msg": "second"}],
    )
    # git refuses control characters nowhere in -m; write the message through a file
    (repo / "a.txt").write_text("changed\n")
    _git(repo, "add", "-A")
    msgfile = tmp_path / "msg.txt"
    msgfile.write_bytes(msg.encode())
    _git(repo, "commit", "-q", "--cleanup=verbatim", "-F", str(msgfile))
    out = extended.from_history(repo, 60)
    assert out["ticket_ref_commit_count"] == 1
    assert out["ticket_ref_commit_share"] == pytest.approx(1 / 3)
    assert out["bus_factor"] == 1


def test_a_shallow_checkout_reads_as_not_measured(tmp_path):
    src = _history(tmp_path, [("Ann", "a"), ("Ann", "b"), ("Ann", "c")])
    import subprocess

    dest = tmp_path / "shallow"
    subprocess.run(["git", "clone", "-q", "--depth", "1", f"file://{src}", str(dest)], check=True)
    out = extended.from_history(dest, 60)
    assert set(out.values()) == {None}


def test_no_time_or_no_git_leaves_every_field_none(tmp_path):
    repo = _history(tmp_path, [("Ann", "a")])
    assert set(extended.from_history(repo, 0).values()) == {None}
    assert set(extended.from_history(tmp_path / "missing", 60).values()) == {None}


# --- tree ------------------------------------------------------------------------------


def _tree(frameworks=(), languages=None, iac=0):
    languages = languages or {}
    return {
        "detected_frameworks": list(frameworks),
        "loc_by_language": dict(languages),
        "file_count_by_language": {k: 1 for k in languages},
        "iac_file_count": iac,
        "_languages_outside_tests": sorted(languages),
    }


def _repo(tmp_path, files):
    root = tmp_path / "proj"
    root.mkdir()
    for rel, text in files.items():
        (root / rel).write_text(text, encoding="utf-8")
    return root


def test_three_layers(tmp_path):
    out = extended.from_tree(_repo(tmp_path, {}), _tree(["React", "Express", "Docker"], iac=1))
    assert (out["has_client"], out["has_server"], out["has_infra"]) == (True, True, True)
    assert out["app_layer_count"] == 3


def test_layers_from_source_languages(tmp_path):
    out = extended.from_tree(_repo(tmp_path, {}), _tree([], {"Swift": 10, "Go": 5}))
    assert (out["has_client"], out["has_server"], out["has_infra"]) == (True, True, False)
    assert out["app_layer_count"] == 2
    assert extended.from_tree(tmp_path, _tree())["app_layer_count"] == 0


def test_a_vue_or_svelte_app_with_no_detected_framework_is_a_client(tmp_path):
    for lang in ("Vue", "Svelte"):
        (tmp_path / lang).mkdir()
        out = extended.from_tree(
            _repo(tmp_path / lang, {}), _tree([], {lang: 800, "JavaScript": 50})
        )
        assert (out["has_client"], out["has_server"], out["app_layer_count"]) == (True, False, 1)


def test_mit_project_with_agpl_package_conflicts(tmp_path):
    lock = {
        "lockfileVersion": 3,
        "packages": {
            "": {"name": "p", "license": "MIT"},
            "node_modules/a": {"license": "MIT"},
            "node_modules/b": {"license": "AGPL-3.0-only"},
            "node_modules/c": {"license": "LGPL-2.1"},
            "node_modules/d": {"license": "(MIT OR GPL-3.0)"},
            "node_modules/e": {"license": "(MIT AND GPL-3.0)"},
        },
    }
    root = _repo(
        tmp_path,
        {"package.json": json.dumps({"license": "MIT"}), "package-lock.json": json.dumps(lock)},
    )
    out = extended.from_tree(root, _tree())
    assert out["license_present"] is True
    assert out["license_family"] == "permissive"
    assert out["strong_copyleft_dependency_count"] == 2  # AGPL and the AND-with-GPL
    assert out["copyleft_dependency_count"] == 3  # plus the LGPL
    assert out["copyleft_conflict"] is True


def test_lockfile_v1_gives_none(tmp_path):
    lock = {"lockfileVersion": 1, "dependencies": {"a": {"version": "1"}}}
    root = _repo(tmp_path, {"package-lock.json": json.dumps(lock), "LICENSE": "MIT License\n"})
    out = extended.from_tree(root, _tree())
    assert out["copyleft_dependency_count"] is None
    assert out["strong_copyleft_dependency_count"] is None
    assert out["copyleft_conflict"] is None
    assert out["license_family"] == "permissive"


def test_no_lockfile_and_malformed_lockfile_give_none(tmp_path):
    a = extended.from_tree(_repo(tmp_path, {}), _tree())
    assert a["license_present"] is False and a["license_family"] is None
    assert a["copyleft_dependency_count"] is None
    root = tmp_path / "bad"
    root.mkdir()
    (root / "package-lock.json").write_text("{not json")
    (root / "package.json").write_text("{also not")
    b = extended.from_tree(root, _tree())
    assert b["copyleft_dependency_count"] is None
    assert b["license_present"] is False


def test_composer_lock(tmp_path):
    lock = {"packages": [{"name": "a", "license": ["GPL-2.0-or-later"]}, {"license": ["MIT"]}]}
    root = _repo(tmp_path, {"composer.lock": json.dumps(lock)})
    out = extended.from_tree(root, _tree())
    assert out["strong_copyleft_dependency_count"] == 1
    assert out["copyleft_dependency_count"] == 1


def test_oversize_lockfile_is_none(tmp_path, monkeypatch):
    monkeypatch.setattr(extended, "_MAX_LOCKFILE_BYTES", 10)
    root = _repo(
        tmp_path, {"package-lock.json": json.dumps({"lockfileVersion": 3, "packages": {}})}
    )
    assert extended.from_tree(root, _tree())["copyleft_dependency_count"] is None


@pytest.mark.parametrize(
    "text, family",
    [
        ("Copyright (c) 2024 Acme\nAll rights reserved.\n", "proprietary"),
        ("MIT License\n\nCopyright (c) 2024\n", "permissive"),
        ("Apache License\nVersion 2.0, January 2004\n", "permissive"),
        (
            "GNU LESSER GENERAL PUBLIC LICENSE\nVersion 3\n...GNU General Public License...\n",
            "weak_copyleft",
        ),
        ("GNU AFFERO GENERAL PUBLIC LICENSE\nVersion 3\n", "strong_copyleft"),
        (
            "GNU GENERAL PUBLIC LICENSE\nVersion 3\n... GNU Lesser General Public License ...\n",
            "strong_copyleft",
        ),
        ("Mozilla Public License Version 2.0\n", "weak_copyleft"),
        ("Do what you like.\n", "other"),
        (
            "Copyright 2024 Acme. All rights reserved. Redistribution and use are permitted.\n",
            "other",
        ),
    ],
)
def test_family_from_licence_file(tmp_path, text, family):
    out = extended.from_tree(_repo(tmp_path, {"LICENSE": text}), _tree())
    assert out["license_present"] is True
    assert out["license_family"] == family


@pytest.mark.parametrize(
    "expr, family",
    [
        ("MIT OR GPL-3.0", "permissive"),
        ("(MIT AND Apache-2.0)", "permissive"),
        ("MIT AND GPL-3.0", "strong_copyleft"),
        ("(MIT OR GPL-3.0) AND LGPL-2.1", "weak_copyleft"),
        ("LGPL-3.0-or-later", "weak_copyleft"),
        ("AGPL-3.0", "strong_copyleft"),
        ("GPL-2.0+", "strong_copyleft"),
        ("MPL-2.0", "weak_copyleft"),
        ("UNLICENSED", "proprietary"),
        ("Zlib", "permissive"),
        ("WTFPL", "other"),
    ],
)
def test_spdx_expressions(expr, family):
    assert extended.family_from_spdx(expr) == family


def test_manifest_spdx_beats_licence_file(tmp_path):
    root = _repo(
        tmp_path,
        {
            "pyproject.toml": '[project]\nname = "x"\nlicense = "GPL-3.0-only"\n',
            "LICENSE": "MIT License\n",
        },
    )
    assert extended.from_tree(root, _tree())["license_family"] == "strong_copyleft"


def test_cargo_and_composer_manifests(tmp_path):
    a = _repo(tmp_path, {"Cargo.toml": '[package]\nname = "x"\nlicense = "MIT OR Apache-2.0"\n'})
    assert extended.from_tree(a, _tree())["license_family"] == "permissive"
    b = tmp_path / "b"
    b.mkdir()
    (b / "composer.json").write_text(json.dumps({"license": ["LGPL-3.0"]}))
    assert extended.from_tree(b, _tree())["license_family"] == "weak_copyleft"


def test_symlinked_licence_is_not_followed(tmp_path):
    secret = tmp_path / "outside.txt"
    secret.write_text("MIT License\n")
    root = tmp_path / "proj"
    root.mkdir()
    (root / "LICENSE").symlink_to(secret)
    assert extended.from_tree(root, _tree())["license_present"] is False


# --- dates -----------------------------------------------------------------------------


def test_pre_ai_lines():
    days = Counter({date(2021, 1, 1): 3, date(2024, 1, 1): 1})
    out = extended.pre_ai_lines(days, True)
    assert out == {"loc_written_before_2022_12": 3, "loc_written_before_2022_12_share": 0.75}
    edge = extended.pre_ai_lines(Counter({date(2022, 11, 30): 1, date(2022, 12, 1): 1}), True)
    assert edge["loc_written_before_2022_12"] == 1


def test_pre_ai_lines_incomplete_or_empty_is_none():
    none = {"loc_written_before_2022_12": None, "loc_written_before_2022_12_share": None}
    assert extended.pre_ai_lines(Counter({date(2021, 1, 1): 3}), False) == none
    assert extended.pre_ai_lines(Counter(), True) == none


# --- public status ---------------------------------------------------------------------


class _Response(io.BytesIO):
    def __init__(self, body, status=200):
        super().__init__(body)
        self.status = status

    def __enter__(self):
        return self

    def __exit__(self, *a):
        self.close()


class _Opener:
    def __init__(self, result):
        self.result = result
        self.calls = []

    def open(self, request, timeout=None):
        self.calls.append((request, timeout))
        if isinstance(self.result, Exception):
            raise self.result
        return self.result


def _status(full_name="acme/widget", enabled=True, host="github.com", opener=None):
    return extended.public_status(full_name, enabled, host, opener=opener)


def test_public_200_with_fork_flag():
    opener = _Opener(_Response(b'{"fork": true}'))
    out = _status(opener=opener)
    assert out == {"public_on_host": True, "fork_of_public": True, "public_probe_reason": None}
    request, timeout = opener.calls[0]
    assert request.full_url == "https://api.github.com/repos/acme/widget"
    assert timeout == 5
    assert request.get_header("User-agent") == "hazina-review"
    assert not any(k.lower() in ("authorization", "cookie") for k in request.headers)


def test_public_200_defensive_json():
    for body in (b"[]", b"{}", b"not json", b'{"fork": "yes"}'):
        out = _status(opener=_Opener(_Response(body)))
        assert out["public_on_host"] is True and out["fork_of_public"] is None


def test_404_means_not_public():
    err = urllib.error.HTTPError("u", 404, "nf", {}, None)
    out = _status(opener=_Opener(err))
    assert out == {"public_on_host": False, "fork_of_public": None, "public_probe_reason": None}


@pytest.mark.parametrize(
    "result",
    [
        TimeoutError("slow"),
        urllib.error.URLError("down"),
        urllib.error.HTTPError("u", 403, "rate", {}, None),
        urllib.error.HTTPError("u", 500, "boom", {}, None),
        OSError("x"),
        _Response(b"{}", status=302),
    ],
)
def test_other_outcomes_are_unreachable(result):
    out = _status(opener=_Opener(result))
    assert out == {
        "public_on_host": None,
        "fork_of_public": None,
        "public_probe_reason": "unreachable",
    }


def test_disabled_never_calls_out():
    opener = _Opener(_Response(b"{}"))
    out = _status(enabled=False, opener=opener)
    assert out == {
        "public_on_host": None,
        "fork_of_public": None,
        "public_probe_reason": "disabled_by_flag",
    }
    assert opener.calls == []


@pytest.mark.parametrize(
    "full_name, host",
    [
        (None, "github.com"),
        ("acme/widget", "gitlab.com"),
        ("acme/widget", None),
        ("acme/widget/extra", "github.com"),
        ("acme/wid get", "github.com"),
        ("../etc/passwd", "github.com"),
        ("acme/widget?x=1", "github.com"),
    ],
)
def test_not_github_or_unsafe_name(full_name, host):
    opener = _Opener(_Response(b"{}"))
    out = _status(full_name=full_name, host=host, opener=opener)
    assert out == {
        "public_on_host": None,
        "fork_of_public": None,
        "public_probe_reason": "not_github",
    }
    assert opener.calls == []


def test_body_read_is_capped():
    class Big(_Response):
        asked = None

        def read(self, n=-1):
            Big.asked = n
            return b'{"fork": false}'

    out = _status(opener=_Opener(Big(b"")))
    assert Big.asked == 1_000_000
    assert out["fork_of_public"] is False


def test_remote_host_reads_the_origin(tmp_path):
    ssh = make_repo(tmp_path, {"a": "x"}, remote="git@github.com:acme/widget.git")
    assert extended.remote_host(ssh) == "github.com"
    https = make_repo(
        tmp_path, {"a": "x"}, remote="https://user@GitHub.com:443/acme/w.git", name="r2"
    )
    assert extended.remote_host(https) == "github.com"
    local = make_repo(tmp_path, {"a": "x"}, remote="/srv/repo", name="r3")
    assert extended.remote_host(local) is None
    none = make_repo(tmp_path, {"a": "x"}, name="r4")
    assert extended.remote_host(none) is None


# --- review fixes ----------------------------------------------------------------------


class _ReadFails(_Response):
    def read(self, n=-1):
        raise http.client.IncompleteRead(b"x")


def test_http_client_errors_are_unreachable_from_open_and_from_read():
    for opener in (
        _Opener(http.client.BadStatusLine("junk")),
        _Opener(http.client.LineTooLong("line")),
        _Opener(_ReadFails(b"")),
    ):
        out = _status(opener=opener)
        assert out["public_probe_reason"] == "unreachable" and out["public_on_host"] is None


def test_redirects_are_refused():
    for status in (301, 302, 307, 308):
        out = _status(opener=_Opener(_Response(b'{"fork": true}', status=status)))
        assert out["public_probe_reason"] == "unreachable"
    err = urllib.error.HTTPError("u", 301, "moved", {}, None)
    assert _status(opener=_Opener(err))["public_probe_reason"] == "unreachable"

    class Elsewhere(_Response):
        def geturl(self):
            return "https://evil.example/repos/acme/widget"

    assert _status(opener=_Opener(Elsewhere(b"{}")))["public_probe_reason"] == "unreachable"

    class Home(_Response):
        def geturl(self):
            return "https://api.github.com/repos/acme/widget"

    assert _status(opener=_Opener(Home(b"{}")))["public_on_host"] is True


def test_the_default_opener_does_not_follow_redirects():
    handler = extended._NoRedirect()
    assert handler.redirect_request(None, None, 301, "x", {}, "https://elsewhere/") is None


def test_go_test_files_alone_are_not_a_server(tmp_path):
    from hazina_scan import tree

    root = tmp_path / "gotests"
    root.mkdir()
    (root / "a_test.go").write_text("package a\nfunc TestA() {}\n")
    raw = tree.collect_with_languages(root)
    assert raw["file_count_by_language"].get("Go") == 1
    assert raw["_languages_outside_tests"] == []
    assert extended.from_tree(root, raw)["has_server"] is False
    (root / "main.go").write_text("package main\nfunc main() {}\n")
    raw = tree.collect_with_languages(root)
    assert raw["_languages_outside_tests"] == ["Go"]
    assert extended.from_tree(root, raw)["has_server"] is True


@pytest.mark.parametrize(
    "text, family",
    [
        ("Copyright 2024 Acme. All rights reserved. Redistribution prohibited.\n", "proprietary"),
        ("All rights reserved. No permission is granted to copy this.\n", "proprietary"),
        (
            "MIT License\nCopyright (c) 2024 Acme. All rights reserved.\n"
            "Permission is hereby granted, free of charge, to any person\n",
            "permissive",
        ),
        ("All rights reserved. Licensed under the Acme terms.\n", "other"),
    ],
)
def test_proprietary_needs_no_clear_grant(tmp_path, text, family):
    assert (
        extended.from_tree(_repo(tmp_path, {"LICENSE": text}), _tree())["license_family"] == family
    )


def test_ticket_prefix_stoplist(tmp_path):
    repo = _history(
        tmp_path,
        [
            ("Ann", "switch to UTF-8"),
            ("Ann", "use SHA-256"),
            ("Ann", "COVID-19 banner"),
            ("Ann", "try GPT-4"),
            ("Ann", "PAY-12 fix"),
            ("Ann", "US-016 story"),
            ("Ann", "UTF-8 and ABC-7"),
        ],
    )
    assert extended.from_history(repo, 60)["ticket_ref_commit_count"] == 3


def test_second_git_call_gets_what_is_left(tmp_path, monkeypatch):
    repo = _history(tmp_path, [("Ann", "a")])
    timeouts = []
    real = extended.env.run_git
    clock = iter([0.0, 40.0, 40.0, 40.0])
    monkeypatch.setattr(extended.time, "monotonic", lambda: next(clock))

    def spy(r, *args, **kw):
        timeouts.append(kw["timeout"])
        return real(r, *args, **kw)

    monkeypatch.setattr(extended.env, "run_git", spy)
    extended.from_history(repo, 100)
    assert timeouts == [100, 60]


def test_a_free_text_pyproject_licence_falls_back_to_the_file(tmp_path):
    root = _repo(
        tmp_path,
        {
            "pyproject.toml": '[project]\nname = "x"\nlicense = {text = "Proprietary, see file"}\n',
            "LICENSE": "GNU AFFERO GENERAL PUBLIC LICENSE\nVersion 3\n",
        },
    )
    out = extended.from_tree(root, _tree())
    assert out["license_family"] == "strong_copyleft"
    other = tmp_path / "b"
    other.mkdir()
    (other / "pyproject.toml").write_text('[project]\nname = "x"\nlicense = {text = "MIT"}\n')
    assert extended.from_tree(other, _tree())["license_family"] == "permissive"


def test_the_private_language_key_never_reaches_the_measurement(py_repo):
    from hazina_scan import orchestrator

    row, measurement = orchestrator.measure(py_repo)
    assert "_languages_outside_tests" not in str(measurement)
    assert "_languages_outside_tests" not in str(row)
