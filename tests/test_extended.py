"""Our own extra signals: ticket references, bus factor, layers, licence, dates, public status."""

import http.client
import io
import json
import urllib.error
from collections import Counter
from datetime import date
from pathlib import Path

import pytest

from hazina_scan import extended, vocab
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
    }


def _repo(tmp_path, files):
    root = tmp_path / "proj"
    root.mkdir()
    for rel, text in files.items():
        (root / rel).write_text(text, encoding="utf-8")
    return root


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
        # Permissive in the standard classification (the licence imposes nothing).
        ("WTFPL", "permissive"),
    ],
)
def test_spdx_expressions(expr, family):
    assert extended.family_from_spdx(expr) == family


def test_licence_file_beats_manifest_when_it_is_recognised(tmp_path):
    # npm init writes ISC into package.json; the licence file is the legal text.
    root = _repo(
        tmp_path,
        {
            "pyproject.toml": '[project]\nname = "x"\nlicense = "GPL-3.0-only"\n',
            "LICENSE": "MIT License\n",
        },
    )
    assert extended.from_tree(root, _tree())["license_family"] == "permissive"


def test_manifest_is_used_when_the_licence_file_names_no_licence(tmp_path):
    root = _repo(
        tmp_path,
        {
            "package.json": json.dumps({"license": "GPL-3.0-only"}),
            "LICENSE": "See the website.\n",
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


def test_the_default_opener_follows_one_redirect_to_the_api_host_only():
    import urllib.request

    request = urllib.request.Request("https://api.github.com/repos/acme/widget")
    handler = extended._OneRedirect()
    for elsewhere in ("https://evil.example/x", "http://api.github.com/x", "https://github.com/x"):
        assert handler.redirect_request(request, None, 301, "x", {}, elsewhere) is None
    assert handler.redirect_request(request, None, 303, "x", {}, "https://api.github.com/x") is None
    for code in (307, 308):
        fresh = extended._OneRedirect()
        moved = fresh.redirect_request(request, None, code, "x", {}, "https://api.github.com/z")
        assert moved is not None and moved.full_url == "https://api.github.com/z"
    again = handler.redirect_request(
        request, None, 301, "x", {}, "https://api.github.com/repositories/1"
    )
    assert again is not None and again.full_url == "https://api.github.com/repositories/1"
    # only one hop: a second redirect, even to the API host, is refused
    assert handler.redirect_request(request, None, 302, "x", {}, "https://api.github.com/y") is None


def test_a_renamed_repository_is_followed_through_the_real_handler():
    import urllib.request

    seen = []

    class Fake(urllib.request.BaseHandler):
        handler_order = 100

        def https_open(self, req):
            import email.message

            seen.append(req.full_url)
            headers = email.message.Message()
            if "repositories" in req.full_url:
                return _FakeHTTPResponse(req.full_url, 200, headers, b'{"fork": false}')
            headers["Location"] = "https://api.github.com/repositories/42"
            return _FakeHTTPResponse(req.full_url, 301, headers, b"")

    opener = urllib.request.build_opener(Fake, extended._OneRedirect)
    out = _status(opener=opener)
    assert out == {"public_on_host": True, "fork_of_public": False, "public_probe_reason": None}
    assert seen == [
        "https://api.github.com/repos/acme/widget",
        "https://api.github.com/repositories/42",
    ]


class _FakeHTTPResponse(io.BytesIO):
    def __init__(self, url, status, headers, body):
        super().__init__(body)
        self.url, self.status, self.code, self.msg, self.headers = url, status, status, "x", headers

    def geturl(self):
        return self.url

    def info(self):
        return self.headers

    def __enter__(self):
        return self

    def __exit__(self, *a):
        self.close()


def test_a_www_github_remote_is_probed(tmp_path):
    opener = _Opener(_Response(b'{"fork": false}'))
    out = _status(host="www.github.com", opener=opener)
    assert out["public_on_host"] is True and len(opener.calls) == 1


@pytest.mark.parametrize(
    "code, headers",
    [(403, {"X-RateLimit-Remaining": "0"}), (429, {"Retry-After": "60"}), (429, {})],
)
def test_the_anonymous_rate_limit_has_its_own_reason(code, headers):
    err = urllib.error.HTTPError("u", code, "limit", headers, None)
    out = _status(opener=_Opener(err))
    assert out == {
        "public_on_host": None,
        "fork_of_public": None,
        "public_probe_reason": "rate_limited",
    }


def test_a_plain_403_is_still_unreachable():
    err = urllib.error.HTTPError("u", 403, "forbidden", {"X-RateLimit-Remaining": "17"}, None)
    assert _status(opener=_Opener(err))["public_probe_reason"] == "unreachable"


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


def test_the_private_layer_key_never_reaches_the_measurement(py_repo):
    from hazina_scan import orchestrator

    row, measurement = orchestrator.measure(py_repo)
    assert "_layer_paths" not in str(measurement)
    assert "_layer_paths" not in str(row)


# ---------------------------------------------------------------------------
# Licence family and copyleft dependencies (accuracy fixes)
# ---------------------------------------------------------------------------

_LICENCE_FIXTURES = Path(__file__).parent / "fixtures" / "licences"

_BSD_3 = (
    "BSD 3-Clause style\n\nCopyright (c) 2024, Acme\nAll rights reserved.\n\n"
    "Redistribution and use in source and binary forms, with or without\n"
    "modification, are permitted provided that the following conditions are met:\n"
)


def _family(tmp_path, files):
    return extended.from_tree(_repo(tmp_path, files), _tree())["license_family"]


def test_bsd_text_is_permissive_without_the_word_bsd(tmp_path):
    text = _BSD_3.replace("BSD 3-Clause style", "Licence")
    assert _family(tmp_path, {"LICENSE": text}) == "permissive"


@pytest.mark.parametrize(
    "text",
    [
        "Boost Software License - Version 1.0 - August 17th, 2003\n",
        "CC0 1.0 Universal\n\nStatement of Purpose\n",
        "PYTHON SOFTWARE FOUNDATION LICENSE VERSION 2\n",
        "This is free and unencumbered software released into the public domain.\n",
    ],
)
def test_other_permissive_licence_texts(tmp_path, text):
    assert _family(tmp_path, {"LICENSE": text}) == "permissive"


@pytest.mark.parametrize(
    "text, family",
    [
        ("European Union Public Licence v. 1.2\n", "strong_copyleft"),
        ('Open Software License ("OSL") v. 3.0\n', "strong_copyleft"),
        ("COMMON DEVELOPMENT AND DISTRIBUTION LICENSE (CDDL) Version 1.0\n", "weak_copyleft"),
    ],
)
def test_other_copyleft_licence_texts(tmp_path, text, family):
    assert _family(tmp_path, {"LICENSE": text}) == family


@pytest.mark.parametrize(
    "name",
    ["busl-cockroach.txt", "busl-terraform.txt", "fsl-1.1-apache-2.0.txt"],
)
def test_source_available_licence_with_a_permissive_future_licence_is_other(tmp_path, name):
    text = (_LICENCE_FIXTURES / name).read_text(encoding="utf-8", errors="replace")
    assert _family(tmp_path, {"LICENSE": text}) == "other"


@pytest.mark.parametrize(
    "text",
    [
        "Server Side Public License\nVersion 1, October 16, 2018\nGNU AFFERO GENERAL PUBLIC\n",
        "Elastic License 2.0\n\nURL: https://www.elastic.co/licensing/elastic-license\n",
        "MIT License\n\nPermission is hereby granted, free of charge, to any person\n"
        "Commons Clause License Condition v1.0\nThe Software is provided to you by the Licensor "
        "under the License, as defined below, subject to the following condition.\n",
        "PolyForm Noncommercial License 1.0.0\n",
    ],
)
def test_other_source_available_texts_are_other(tmp_path, text):
    assert _family(tmp_path, {"LICENSE": text}) == "other"


@pytest.mark.parametrize(
    "expression, family",
    [
        ("BSL-1.0", "permissive"),
        ("CC0-1.0", "permissive"),
        ("Python-2.0", "permissive"),
        ("EUPL-1.2", "strong_copyleft"),
        ("OSL-3.0", "strong_copyleft"),
        ("CDDL-1.0", "weak_copyleft"),
        ("BUSL-1.1", "other"),
        ("FSL-1.1-MIT", "other"),
        ("SSPL-1.0", "other"),
        ("Elastic-2.0", "other"),
        ("PolyForm-Noncommercial-1.0.0", "other"),
        ("MIT OR BUSL-1.1", "permissive"),
    ],
)
def test_wider_spdx_table(expression, family):
    assert extended.family_from_spdx(expression) == family


def test_gnu_layout_with_lesser_file_is_weak_copyleft(tmp_path):
    gpl = "GNU GENERAL PUBLIC LICENSE\nVersion 3, 29 June 2007\n"
    lgpl = "GNU LESSER GENERAL PUBLIC LICENSE\nVersion 3, 29 June 2007\n"
    assert _family(tmp_path, {"COPYING": gpl, "COPYING.LESSER": lgpl}) == "weak_copyleft"


def test_a_plain_gpl_copying_file_stays_strong(tmp_path):
    assert _family(tmp_path, {"COPYING": "GNU GENERAL PUBLIC LICENSE\nVersion 3\n"}) == (
        "strong_copyleft"
    )


def test_dual_licence_files_take_the_most_permissive(tmp_path):
    files = {
        "LICENSE-GPL": "GNU GENERAL PUBLIC LICENSE\nVersion 2\n",
        "LICENSE-MIT": "MIT License\n\nCopyright (c) 2024\n",
    }
    assert _family(tmp_path, files) == "permissive"


def test_dual_licence_apache_and_mit(tmp_path):
    files = {
        "LICENSE-APACHE": "Apache License\nVersion 2.0, January 2004\n",
        "LICENSE-MIT": "MIT License\n\nCopyright (c) 2024\n",
    }
    assert _family(tmp_path, files) == "permissive"


def test_a_third_party_licence_file_does_not_loosen_the_project_licence(tmp_path):
    files = {
        "LICENSE": "GNU GENERAL PUBLIC LICENSE\nVersion 3\n",
        "LICENSE-THIRD-PARTY": "MIT License\n\nCopyright (c) 2024 Someone\n",
    }
    assert _family(tmp_path, files) == "strong_copyleft"


def test_every_root_licence_file_is_read(tmp_path):
    # An unrecognised first file no longer hides the licence in the second.
    files = {"COPYING": "See the docs.\n", "LICENSE": "MIT License\n\nCopyright (c) 2024\n"}
    assert _family(tmp_path, files) == "permissive"


def test_unlicense_file_is_permissive(tmp_path):
    text = "This is free and unencumbered software released into the public domain.\n"
    assert _family(tmp_path, {"UNLICENSE": text}) == "permissive"


def test_mit_only_and_gpl_only_repos_are_unchanged(tmp_path):
    mit = tmp_path / "m"
    mit.mkdir()
    out = extended.from_tree(
        _repo(mit, {"LICENSE": "MIT License\n\nCopyright (c) 2024\n"}), _tree()
    )
    assert (out["license_present"], out["license_family"]) == (True, "permissive")
    gpl = tmp_path / "g"
    gpl.mkdir()
    out = extended.from_tree(
        _repo(gpl, {"LICENSE": "GNU GENERAL PUBLIC LICENSE\nVersion 3\n"}), _tree()
    )
    assert (out["license_present"], out["license_family"]) == (True, "strong_copyleft")


def test_a_repo_with_no_licence_is_unchanged(tmp_path):
    out = extended.from_tree(_repo(tmp_path, {"README.md": "hi"}), _tree())
    assert (out["license_present"], out["license_family"]) == (False, None)
    assert out["copyleft_conflict"] is None


def test_manifest_or_and_and_expressions_for_the_project(tmp_path):
    for expression, family in (
        ("MIT OR GPL-3.0", "permissive"),
        ("MIT AND GPL-3.0", "strong_copyleft"),
    ):
        sub = tmp_path / expression.replace(" ", "_")
        sub.mkdir()
        files = {"package.json": json.dumps({"license": expression})}
        assert _family(sub, files) == family


def test_composer_licence_array_is_a_choice(tmp_path):
    lock = {"packages": [{"name": "a", "license": ["MIT", "GPL-3.0-or-later"]}]}
    root = _repo(tmp_path, {"composer.lock": json.dumps(lock), "LICENSE": "MIT License\n"})
    out = extended.from_tree(root, _tree())
    assert out["strong_copyleft_dependency_count"] == 0
    assert out["copyleft_dependency_count"] == 0
    assert out["copyleft_conflict"] is False


def test_composer_array_of_only_copyleft_still_counts(tmp_path):
    lock = {"packages": [{"license": ["GPL-2.0-only", "GPL-3.0-only"]}]}
    out = extended.from_tree(_repo(tmp_path, {"composer.lock": json.dumps(lock)}), _tree())
    assert out["strong_copyleft_dependency_count"] == 1


def test_npm_workspace_lockfile_counts_only_shipped_third_party_packages(tmp_path):
    lock = {
        "lockfileVersion": 3,
        "packages": {
            "": {"name": "root", "workspaces": ["packages/*"]},
            "packages/own": {"name": "own", "license": "GPL-3.0"},
            "node_modules/own": {"resolved": "packages/own", "link": True},
            "node_modules/dev-tool": {"license": "GPL-3.0", "dev": True},
            "node_modules/real": {"license": "MIT"},
            "node_modules/x/node_modules/shipped": {"license": "AGPL-3.0"},
            "node_modules/weak": {"license": "LGPL-2.1"},
        },
    }
    files = {"package-lock.json": json.dumps(lock), "LICENSE": "MIT License\n"}
    out = extended.from_tree(_repo(tmp_path, files), _tree())
    assert out["strong_copyleft_dependency_count"] == 1
    assert out["copyleft_dependency_count"] == 2
    assert out["copyleft_conflict"] is True


def test_npm_lockfile_with_only_workspace_and_dev_copyleft_is_zero(tmp_path):
    lock = {
        "lockfileVersion": 3,
        "packages": {
            "": {"name": "root"},
            "packages/own": {"name": "own", "license": "GPL-3.0"},
            "node_modules/own": {"resolved": "packages/own", "link": True},
            "node_modules/dev-tool": {"license": "GPL-3.0", "dev": True},
        },
    }
    files = {"package-lock.json": json.dumps(lock), "LICENSE": "MIT License\n"}
    out = extended.from_tree(_repo(tmp_path, files), _tree())
    assert (out["copyleft_dependency_count"], out["strong_copyleft_dependency_count"]) == (0, 0)
    assert out["copyleft_conflict"] is False


@pytest.mark.parametrize(
    "files, conflict",
    [
        ({"package.json": json.dumps({"license": "UNLICENSED"})}, True),
        ({"LICENSE": "Copyright Acme. All rights reserved.\n"}, True),
        ({"LICENSE": "Do what you like.\n"}, True),
        ({"LICENSE": "GNU LESSER GENERAL PUBLIC LICENSE\nVersion 3\n"}, True),
        ({"LICENSE": "GNU AFFERO GENERAL PUBLIC LICENSE\nVersion 3\n"}, False),
        ({"LICENSE": "GNU GENERAL PUBLIC LICENSE\nVersion 3\n"}, False),
        ({"LICENSE": "MIT License\n"}, True),
        ({}, None),
    ],
)
def test_conflict_when_strong_copyleft_dep_and_project_is_not_strong(tmp_path, files, conflict):
    lock = {"lockfileVersion": 3, "packages": {"node_modules/a": {"license": "AGPL-3.0"}}}
    files = {**files, "package-lock.json": json.dumps(lock)}
    assert extended.from_tree(_repo(tmp_path, files), _tree())["copyleft_conflict"] is conflict


def test_no_strong_copyleft_dep_is_no_conflict(tmp_path):
    lock = {"lockfileVersion": 3, "packages": {"node_modules/a": {"license": "MIT"}}}
    files = {
        "package-lock.json": json.dumps(lock),
        "LICENSE": "Copyright Acme. All rights reserved.\n",
    }
    assert extended.from_tree(_repo(tmp_path, files), _tree())["copyleft_conflict"] is False


# ---------------------------------------------------------------------------
# Application layers: evidence from manifests and marker files, in subfolders too
# ---------------------------------------------------------------------------


def _layers(tmp_path, files):
    """Write `files` (paths may be nested), run the real tree pass, return the layer fields."""
    from hazina_scan import tree

    root = tmp_path / "app"
    for rel, text in files.items():
        path = root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    out = extended.from_tree(root, tree.collect_with_languages(root))
    return out["has_client"], out["has_server"], out["has_infra"], out["app_layer_count"]


def _pkg(**deps):
    return json.dumps({"name": "x", "dependencies": deps})


def test_react_fastapi_terraform_in_subfolders_make_three_layers(tmp_path):
    files = {
        "frontend/package.json": _pkg(react="18", **{"react-dom": "18"}),
        "frontend/src/App.tsx": "export default function App() { return null }\n",
        "backend/requirements.txt": "fastapi==0.110.0\nuvicorn==0.29.0\n",
        "backend/main.py": "from fastapi import FastAPI\n",
        "infra/main.tf": 'resource "aws_s3_bucket" "b" { bucket = "x" }\n',
    }
    assert _layers(tmp_path, files) == (True, True, True, 3)


def test_django_backend_and_vue_web_in_subfolders_make_two(tmp_path):
    files = {
        "backend/manage.py": "import django\n",
        "backend/app/settings.py": "DEBUG = True\n",
        "web/package.json": _pkg(vue="3"),
        "web/src/main.ts": "import { createApp } from 'vue'\n",
    }
    assert _layers(tmp_path, files) == (True, True, False, 2)


def test_root_vite_vue_typescript_app_is_a_client(tmp_path):
    files = {
        "package.json": json.dumps(
            {"dependencies": {"vue": "3"}, "devDependencies": {"vite": "5"}}
        ),
        "vite.config.ts": "export default {}\n",
        "src/main.ts": "import { createApp } from 'vue'\n",
    }
    assert _layers(tmp_path, files) == (True, False, False, 1)


def test_kotlin_spring_boot_is_a_server_only(tmp_path):
    files = {
        "build.gradle.kts": 'plugins { id("org.springframework.boot") version "3.2.0" }\n',
        "src/main/kotlin/demo/App.kt": "package demo\nfun main() {}\n",
    }
    assert _layers(tmp_path, files) == (False, True, False, 1)


def test_ktor_server_is_a_server_only(tmp_path):
    files = {
        "build.gradle.kts": 'dependencies { implementation("io.ktor:ktor-server-core:2.3.0") }\n',
        "src/main/kotlin/App.kt": "fun main() {}\n",
    }
    assert _layers(tmp_path, files) == (False, True, False, 1)


def test_java_android_app_is_a_client_only(tmp_path):
    files = {
        "app/build.gradle": "apply plugin: 'com.android.application'\n",
        "app/src/main/AndroidManifest.xml": '<manifest package="a.b"><application/></manifest>\n',
        "app/src/main/java/a/b/Main.java": "package a.b;\npublic class Main {}\n",
    }
    assert _layers(tmp_path, files) == (True, False, False, 1)


def test_android_manifest_alone_is_a_client(tmp_path):
    files = {"app/src/main/AndroidManifest.xml": "<manifest/>\n"}
    assert _layers(tmp_path, files)[:2] == (True, False)


@pytest.mark.parametrize(
    "files",
    [
        {"go.mod": "module x\ngo 1.21\n", "main.go": "package main\nfunc main() {}\n"},
        {
            "Cargo.toml": '[package]\nname = "x"\nversion = "0.1.0"\n',
            "src/lib.rs": "pub fn a() {}\n",
        },
        {"Assets/Scripts/Player.cs": "using UnityEngine;\npublic class Player {}\n"},
        {"src/Lib.java": "public class Lib {}\n", "Gemfile": "source 'https://rubygems.org'\n"},
        {"composer.json": json.dumps({"require": {"monolog/monolog": "^3"}})},
    ],
)
def test_a_library_cli_or_game_has_no_application_layer(tmp_path, files):
    assert _layers(tmp_path, files) == (False, False, False, 0)


@pytest.mark.parametrize("dep", ["next", "nuxt", "@sveltejs/kit", "@remix-run/node"])
def test_full_stack_frameworks_count_as_both(tmp_path, dep):
    assert _layers(tmp_path, {"package.json": _pkg(**{dep: "1"})})[:2] == (True, True)


def test_astro_is_a_client_and_a_server_only_with_server_output(tmp_path):
    (tmp_path / "a").mkdir()
    (tmp_path / "b").mkdir()
    static = _layers(tmp_path / "a", {"package.json": _pkg(astro="4")})
    assert static[:2] == (True, False)
    config = "export default { output: 'server' }\n"
    server = _layers(tmp_path / "b", {"package.json": _pkg(astro="4"), "astro.config.mjs": config})
    assert server[:2] == (True, True)


def test_a_react_package_in_a_vendored_folder_is_not_a_client(tmp_path):
    for i, folder in enumerate(("node_modules/react-thing", "vendor/ui", "third_party/ui")):
        (tmp_path / str(i)).mkdir()
        files = {f"{folder}/package.json": _pkg(react="18")}
        assert _layers(tmp_path / str(i), files)[:2] == (False, False), folder


def test_manifests_deeper_than_the_limit_are_ignored(tmp_path):
    deep = "/".join(["d"] * (vocab.LAYER_MAX_DEPTH + 1))
    assert _layers(tmp_path, {f"{deep}/package.json": _pkg(react="18")})[:2] == (False, False)


def test_a_test_folder_manifest_is_ignored(tmp_path):
    files = {"tests/app/package.json": _pkg(express="4")}
    assert _layers(tmp_path, files)[:2] == (False, False)


def test_a_manifest_that_only_mentions_a_framework_in_prose_is_not_evidence(tmp_path):
    files = {"pyproject.toml": '[project]\nname = "x"\ndescription = "Migrating off Flask"\n'}
    assert _layers(tmp_path, files)[:2] == (False, False)


# One tiny project per framework in the vocabulary. Each is the smallest honest evidence.
_PROJECTS = {
    "Express": ("package.json", _pkg(express="4")),
    "Fastify": ("package.json", _pkg(fastify="4")),
    "Koa": ("package.json", _pkg(koa="2")),
    "NestJS": ("package.json", _pkg(**{"@nestjs/core": "10"})),
    "hapi": ("package.json", _pkg(**{"@hapi/hapi": "21"})),
    "Hono": ("package.json", _pkg(hono="4")),
    "Elysia": ("package.json", _pkg(elysia="1")),
    "React": ("package.json", _pkg(react="18")),
    "Vue": ("package.json", _pkg(vue="3")),
    "Svelte": ("package.json", _pkg(svelte="4")),
    "Angular": ("package.json", _pkg(**{"@angular/core": "17"})),
    "Solid": ("package.json", _pkg(**{"solid-js": "1"})),
    "Preact": ("package.json", _pkg(preact="10")),
    "React Native": ("package.json", _pkg(**{"react-native": "0.73"})),
    "Expo": ("package.json", _pkg(expo="50")),
    "Electron": ("package.json", _pkg(electron="28")),
    "Astro": ("package.json", _pkg(astro="4")),
    "Gatsby": ("package.json", _pkg(gatsby="5")),
    "Next.js": ("package.json", _pkg(next="14")),
    "Nuxt": ("package.json", _pkg(nuxt="3")),
    "SvelteKit": ("package.json", _pkg(**{"@sveltejs/kit": "2"})),
    "Remix": ("package.json", _pkg(**{"@remix-run/react": "2"})),
    "Django": ("manage.py", "import django\n"),
    "Flask": ("requirements.txt", "Flask>=3\n"),
    "FastAPI": ("requirements.txt", "fastapi\n"),
    "Starlette": ("requirements.txt", "starlette\n"),
    "Tornado": ("requirements.txt", "tornado\n"),
    "aiohttp": ("requirements.txt", "aiohttp\n"),
    "Rails": ("Gemfile", "gem 'rails', '7.1'\n"),
    "Sinatra": ("Gemfile", "gem 'sinatra'\n"),
    "Laravel": ("composer.json", json.dumps({"require": {"laravel/framework": "^10"}})),
    "Symfony": ("composer.json", json.dumps({"require": {"symfony/framework-bundle": "^7"}})),
    "Slim": ("composer.json", json.dumps({"require": {"slim/slim": "^4"}})),
    "Gin": ("go.mod", "module x\nrequire github.com/gin-gonic/gin v1.9.1\n"),
    "Echo": ("go.mod", "module x\nrequire github.com/labstack/echo/v4 v4.11.0\n"),
    "Fiber": ("go.mod", "module x\nrequire github.com/gofiber/fiber/v2 v2.52.0\n"),
    "chi": ("go.mod", "module x\nrequire github.com/go-chi/chi/v5 v5.0.0\n"),
    "gorilla/mux": ("go.mod", "module x\nrequire github.com/gorilla/mux v1.8.0\n"),
    "Actix Web": ("Cargo.toml", '[dependencies]\nactix-web = "4"\n'),
    "Axum": ("Cargo.toml", '[dependencies]\naxum = "0.7"\n'),
    "Rocket": ("Cargo.toml", '[dependencies]\nrocket = "0.5"\n'),
    "Warp": ("Cargo.toml", '[dependencies]\nwarp = "0.3"\n'),
    "Tauri": ("Cargo.toml", '[dependencies]\ntauri = "1"\n'),
    "Spring Boot": ("pom.xml", "<groupId>org.springframework.boot</groupId>\n"),
    "Ktor": ("build.gradle.kts", 'implementation("io.ktor:ktor-server-netty:2.3.0")\n'),
    "Micronaut": ("build.gradle", "plugins { id 'io.micronaut.application' }\n"),
    "Quarkus": ("pom.xml", "<groupId>io.quarkus</groupId>\n"),
    "Android": ("app/build.gradle", "plugins { id 'com.android.application' }\n"),
    "ASP.NET Core": ("Web/Web.csproj", '<Project Sdk="Microsoft.NET.Sdk.Web"></Project>\n'),
    "Phoenix": ("mix.exs", 'defp deps do\n  [{:phoenix, "~> 1.7"}]\nend\n'),
    "Flutter": ("pubspec.yaml", "dependencies:\n  flutter:\n    sdk: flutter\n"),
    "SwiftUI/iOS": (
        "ios/App.xcodeproj/project.pbxproj",
        'SDKROOT = iphoneos; productType = "com.apple.product-type.application";\n',
    ),
    "Pyramid": ("requirements.txt", "pyramid\n"),
    "Sanic": ("requirements.txt", "sanic\n"),
    "Litestar": ("requirements.txt", "litestar\n"),
    "Falcon": ("requirements.txt", "falcon\n"),
    "Bottle": ("requirements.txt", "bottle\n"),
    "Apollo Server": ("package.json", _pkg(**{"@apollo/server": "4"})),
    "Spring MVC": ("pom.xml", "<artifactId>spring-webmvc</artifactId>\n"),
    "Vert.x Web": ("pom.xml", "<artifactId>vertx-web</artifactId>\n"),
    "Javalin": ("build.gradle", "implementation 'io.javalin:javalin:6.0.0'\n"),
    "Dropwizard": ("pom.xml", "<groupId>io.dropwizard</groupId>\n"),
    "CodeIgniter": ("composer.json", json.dumps({"require": {"codeigniter4/framework": "^4"}})),
    "CakePHP": ("composer.json", json.dumps({"require": {"cakephp/cakephp": "^5"}})),
    "Yii": ("composer.json", json.dumps({"require": {"yiisoft/yii2": "~2.0"}})),
    "Vapor": (
        "Package.swift",
        '.package(url: "https://github.com/vapor/vapor.git", from: "4.0.0")\n',
    ),
    "Compose Multiplatform": ("build.gradle.kts", 'id("org.jetbrains.compose") version "1.6.0"\n'),
    "JavaFX": ("build.gradle", "plugins { id 'org.openjfx.javafxplugin' }\n"),
    "Qwik": ("package.json", _pkg(**{"@builder.io/qwik": "1"})),
    "Lit": ("package.json", _pkg(lit="3")),
    "Ember": ("package.json", _pkg(**{"ember-source": "5"})),
    "Ionic": ("package.json", _pkg(**{"@ionic/core": "7"})),
    "Capacitor": ("package.json", _pkg(**{"@capacitor/core": "5"})),
    "NativeScript": ("package.json", _pkg(**{"@nativescript/core": "8"})),
    "Blazor WebAssembly": (
        "Client/Client.csproj",
        '<Project Sdk="Microsoft.NET.Sdk.BlazorWebAssembly"/>\n',
    ),
    ".NET MAUI": ("App/App.csproj", "<PropertyGroup><UseMaui>true</UseMaui></PropertyGroup>\n"),
    "WPF": ("App/App.csproj", "<PropertyGroup><UseWPF>true</UseWPF></PropertyGroup>\n"),
    "Windows Forms": ("App/App.csproj", "<UseWindowsForms>true</UseWindowsForms>\n"),
    "Avalonia": ("App/App.csproj", '<PackageReference Include="Avalonia" Version="11.0.0" />\n'),
    "Astro (server output)": ("astro.config.ts", "export default { output: 'hybrid' }\n"),
}


def test_every_vocabulary_framework_can_be_detected(tmp_path):
    """A name in the client or server list that no rule can produce would be a dead name."""
    from hazina_scan import layers as layer_reader

    for name in (*vocab.CLIENT_FRAMEWORKS, *vocab.SERVER_FRAMEWORKS):
        assert name in _PROJECTS, f"{name} has no detection test"
    for i, (name, (rel, text)) in enumerate(_PROJECTS.items()):
        root = tmp_path / str(i)
        (root / rel).parent.mkdir(parents=True)
        (root / rel).write_text(text)
        found = layer_reader.detect(root, [rel])
        assert name in found["client"] | found["server"], name
        in_client = name in vocab.CLIENT_FRAMEWORKS
        in_server = name in vocab.SERVER_FRAMEWORKS
        assert (name in found["client"]) == in_client, name
        assert (name in found["server"]) == in_server, name


def test_a_plain_svelte_vite_app_is_a_client_not_a_server(tmp_path):
    files = {"package.json": _pkg(svelte="4"), "svelte.config.js": "export default {}\n"}
    assert _layers(tmp_path, files)[:2] == (True, False)


def test_a_settings_file_alone_is_not_a_server(tmp_path):
    assert _layers(tmp_path, {"settings.py": "DEBUG = True\n"})[:2] == (False, False)


# ---------------------------------------------------------------------------
# Licence fix round 1
# ---------------------------------------------------------------------------

_MIT = "MIT License\n\nCopyright (c) 2024\n"
_GPL = "GNU GENERAL PUBLIC LICENSE\nVersion 3\n"


def test_dot_named_dual_licence_files_take_the_most_permissive(tmp_path):
    assert _family(tmp_path, {"LICENSE.GPL": _GPL, "LICENSE.MIT": _MIT}) == "permissive"


def test_dot_named_proprietary_file_does_not_beat_a_permissive_one(tmp_path):
    files = {"LICENSE.enterprise": "All rights reserved.\n", "LICENSE.MIT": _MIT}
    assert _family(tmp_path, files) == "permissive"


def test_real_extensions_are_stripped_from_the_name(tmp_path):
    files = {"LICENSE.md": _GPL, "COPYING.txt": _MIT}
    assert _family(tmp_path, files) == "strong_copyleft"


def test_a_main_licence_that_only_points_at_siblings_is_a_pointer(tmp_path):
    files = {
        "LICENSE": "This project is dual licensed. See LICENSE-GPL and LICENSE-MIT.\n",
        "LICENSE-GPL": _GPL,
        "LICENSE-MIT": _MIT,
    }
    assert _family(tmp_path, files) == "permissive"


@pytest.mark.parametrize(
    "expression",
    ["MIT WITH Commons-Clause", "(Apache-2.0 WITH Commons-Clause)", "GPL-3.0 WITH Commons-Clause"],
)
def test_source_available_exception_makes_it_other(expression):
    assert extended.family_from_spdx(expression) == "other"


def test_bsl_1_0_is_permissive_and_bsl_1_1_is_not():
    assert extended.family_from_spdx("BSL-1.0") == "permissive"
    assert extended.family_from_spdx("BSL-1.1") == "other"
    assert extended.family_from_spdx("BSL") == "other"
    assert extended.family_from_spdx("MIT OR BSL-1.1") == "permissive"


def test_bare_bsl_with_business_source_text_is_other(tmp_path):
    text = (_LICENCE_FIXTURES / "busl-cockroach.txt").read_text(errors="replace")
    files = {"LICENSE": text, "package.json": json.dumps({"license": "BSL"})}
    assert _family(tmp_path, files) == "other"


@pytest.mark.parametrize("value", ["proprietary", "UNLICENSED", "Proprietary"])
def test_proprietary_manifest_values(tmp_path, value):
    for manifest in (
        {"composer.json": json.dumps({"license": value})},
        {"package.json": json.dumps({"license": value})},
    ):
        sub = tmp_path / str(len(list(tmp_path.iterdir())))
        sub.mkdir()
        assert _family(sub, manifest) == "proprietary"


@pytest.mark.parametrize(
    "name", ["LICENSE-THIRD-PARTY", "LICENSE-3rdparty.csv", "LICENSE-THIRD-PARTY-NOTICES"]
)
def test_only_a_third_party_file_gives_other(tmp_path, name):
    out = extended.from_tree(_repo(tmp_path, {name: _GPL}), _tree())
    assert out["license_family"] == "other"
    assert out["license_present"] is True


def test_third_party_file_name_may_not_start_with_licence(tmp_path):
    assert _family(tmp_path, {"LICENSE-3RDPARTY": _GPL, "LICENSE": _MIT}) == "permissive"


def test_copying_lib_is_the_old_lesser_name(tmp_path):
    files = {"COPYING": _GPL, "COPYING.LIB": "GNU LIBRARY GENERAL PUBLIC LICENSE\nLGPL\n"}
    assert _family(tmp_path, files) == "weak_copyleft"


@pytest.mark.parametrize(
    "expression", ["GPL-2.0 WITH Classpath-exception-2.0", "GPL-3.0-only WITH GCC-exception-3.1"]
)
def test_gpl_with_linking_exception_is_weak(expression):
    assert extended.family_from_spdx(expression) == "weak_copyleft"


def test_gpl_with_linking_exception_text_is_weak(tmp_path):
    text = _GPL + "\nLinking exception: you may link this library with other code.\n"
    assert _family(tmp_path, {"LICENSE": text}) == "weak_copyleft"
    text = _GPL + "\nThe Classpath exception applies.\n"
    (tmp_path / "b").mkdir()
    assert _family(tmp_path / "b", {"LICENSE": text}) == "weak_copyleft"


def test_a_source_available_main_file_outvotes_a_permissive_one(tmp_path):
    busl = (_LICENCE_FIXTURES / "busl-cockroach.txt").read_text(errors="replace")
    assert _family(tmp_path, {"LICENSE": busl, "COPYING": _MIT}) == "other"


@pytest.mark.parametrize(
    "expression",
    ["WTFPL", "Artistic-2.0", "CC-BY-4.0", "CC-BY-3.0"],
)
def test_more_permissive_ids(expression):
    assert extended.family_from_spdx(expression) == "permissive"


def test_cc_by_sa_stays_other():
    assert extended.family_from_spdx("CC-BY-SA-4.0") == "other"


def test_fair_core_licence_is_source_available(tmp_path):
    assert extended.family_from_spdx("FCL-1.0-MIT") == "other"
    text = "Fair Core License, Version 1.0, MIT Future License\n\nPermission is hereby granted\n"
    assert _family(tmp_path, {"LICENSE": text}) == "other"


def test_see_license_in_reads_the_named_file(tmp_path):
    files = {"package.json": json.dumps({"license": "SEE LICENSE IN terms.txt"}), "terms.txt": _GPL}
    assert _family(tmp_path, files) == "strong_copyleft"


def test_see_license_in_refuses_paths_outside_the_repo(tmp_path):
    (tmp_path / "outside.txt").write_text(_GPL)
    repo = tmp_path / "r"
    repo.mkdir()
    (repo / "package.json").write_text(json.dumps({"license": "SEE LICENSE IN ../outside.txt"}))
    assert extended.from_tree(repo, _tree())["license_family"] is None


def test_see_license_in_refuses_a_link(tmp_path):
    (tmp_path / "outside.txt").write_text(_GPL)
    repo = tmp_path / "r"
    repo.mkdir()
    (repo / "package.json").write_text(json.dumps({"license": "SEE LICENSE IN terms.txt"}))
    (repo / "terms.txt").symlink_to(tmp_path / "outside.txt")
    assert extended.from_tree(repo, _tree())["license_family"] is None


def test_extraneous_npm_entries_are_not_counted(tmp_path):
    lock = {
        "lockfileVersion": 3,
        "packages": {
            "node_modules/a": {"license": "GPL-3.0", "extraneous": True},
            "node_modules/b": {"license": "GPL-3.0", "devOptional": True},
        },
    }
    out = extended.from_tree(_repo(tmp_path, {"package-lock.json": json.dumps(lock)}), _tree())
    assert out["strong_copyleft_dependency_count"] == 1


@pytest.mark.parametrize(
    "lock_name, content",
    [
        ("package-lock.json", json.dumps({"lockfileVersion": 1, "dependencies": {}})),
        ("yarn.lock", "# yarn lockfile v1\n"),
        ("pnpm-lock.yaml", "lockfileVersion: 9.0\n"),
    ],
)
def test_unreadable_npm_lockfile_makes_the_counts_null_even_with_composer(
    tmp_path, lock_name, content
):
    composer = {"packages": [{"license": ["GPL-3.0-only"]}]}
    files = {lock_name: content, "composer.lock": json.dumps(composer), "LICENSE": _MIT}
    out = extended.from_tree(_repo(tmp_path, files), _tree())
    assert out["copyleft_dependency_count"] is None
    assert out["strong_copyleft_dependency_count"] is None
    assert out["copyleft_conflict"] is None


def test_unreadable_licence_file_is_skipped_empty_one_is_present(tmp_path):
    root = _repo(tmp_path, {"LICENSE": ""})
    assert extended.from_tree(root, _tree())["license_present"] is True
    other = tmp_path / "o"
    other.mkdir()
    (other / "LICENSE").mkdir()
    assert extended.from_tree(other, _tree())["license_present"] is False


# --- one person under several identities --------------------------------------------------


def _people(tmp_path, rows):
    """rows: list of (name, email, number of commits)."""
    commits, n = [], 0
    for name, email, count in rows:
        for _ in range(count):
            n += 1
            commits.append(
                {
                    "msg": f"c{n}",
                    "name": name,
                    "email": email,
                    "date": f"2024-{(n - 1) // 28 + 1:02d}-{(n - 1) % 28 + 1:02d}T10:00:00+00:00",
                }
            )
    return extended.from_history(make_repo(tmp_path, {"a.txt": "x\n"}, commits), 60)


def test_one_person_under_two_addresses_with_the_same_name_is_one_author(tmp_path):
    out = _people(
        tmp_path,
        [
            ("Ann Lee", "ann@work.com", 4),
            ("Ann Lee", "ann@home.org", 4),
            ("Bo Ray", "bo@x.com", 3),
            ("Cy Dunn", "cy@x.com", 3),
        ],
    )
    assert out["bus_factor"] == 1
    assert out["top_author_commit_share"] == pytest.approx(8 / 14)


def test_the_same_address_in_another_case_or_name_is_one_author(tmp_path):
    out = _people(
        tmp_path,
        [("ann", "Ann@Work.com", 3), ("A. Lee", "ann@work.com", 3), ("Bo Ray", "bo@x.com", 4)],
    )
    assert out["top_author_commit_share"] == pytest.approx(6 / 10)


def test_a_name_in_other_case_spacing_and_accents_is_one_author(tmp_path):
    out = _people(
        tmp_path,
        [("José García", "j1@x.com", 3), ("jose  GARCIA", "j2@y.com", 3), ("Bo Ray", "b@x.com", 1)],
    )
    assert out["top_author_commit_share"] == pytest.approx(6 / 7)


def test_github_noreply_addresses_join_the_same_login_and_name(tmp_path):
    out = _people(
        tmp_path,
        [
            ("octocat", "12345+octocat@users.noreply.github.com", 2),
            ("Octo Cat", "octocat@users.noreply.github.com", 2),
            ("octocat", "mona@private.example", 2),
            ("Bo Ray", "b@x.com", 3),
        ],
    )
    assert out["top_author_commit_share"] == pytest.approx(6 / 9)


def test_a_common_first_name_alone_does_not_merge_people(tmp_path):
    out = _people(
        tmp_path, [("John", "j1@x.com", 3), ("John", "j2@y.com", 3), ("Bo Ray", "b@z", 3)]
    )
    assert out["top_author_commit_share"] == pytest.approx(3 / 9)
    assert out["bus_factor"] == 2


def test_two_different_people_stay_apart(tmp_path):
    out = _people(
        tmp_path, [("Ann Lee", "a@x.com", 3), ("Ann Li", "b@x.com", 3), ("Bo Ray", "c@x.com", 2)]
    )
    assert out["bus_factor"] == 2


def test_the_ticket_stoplist_covers_standards_and_technology_words(tmp_path):
    repo = _history(
        tmp_path,
        [
            ("Ann", "Support X86-64 builds"),
            ("Ann", "SHA3-256 and SHA1-2"),
            ("Ann", "BASE-64 encode"),
            ("Ann", "PY-3 syntax"),
            ("Ann", "WIN-32 api"),
            ("Ann", "VS-2019 project"),
            ("Ann", "ARM64-8 port"),
            ("Ann", "X509-3 certs"),
            ("Ann", "HTTP2-0 push"),
            ("Ann", "IPV-6 sockets"),
            ("Ann", "MP-3 audio"),
            ("Ann", "see CVE-2024-1234"),
            ("Ann", "fixes #12"),
            ("Ann", "PAY-12 real ticket"),
        ],
    )
    assert extended.from_history(repo, 60)["ticket_ref_commit_count"] == 2


# ---------------------------------------------------------------------------
# Licence fix round 2
# ---------------------------------------------------------------------------

_MIT_FULL = (
    "MIT License\n\nCopyright (c) 2024 Acme\n\n"
    "Permission is hereby granted, free of charge, to any person obtaining a copy\n"
    'of this software and associated documentation files (the "Software"), to deal\n'
    "in the Software without restriction, including without limitation the rights\n"
    "to use, copy, modify, merge, publish, distribute, sublicense, and/or sell\n"
    "copies of the Software, and to permit persons to whom the Software is\n"
    "furnished to do so, subject to the following conditions:\n\n"
    "The above copyright notice and this permission notice shall be included in all\n"
    "copies or substantial portions of the Software.\n\n"
    'THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR\n'
    "IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,\n"
    "FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE\n"
    "AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER\n"
    "LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM,\n"
    "OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE\n"
    "SOFTWARE.\n"
)


def test_mit_that_names_a_docs_licence_file_is_still_mit(tmp_path):
    files = {
        "LICENSE": _MIT_FULL + "\nThe docs are under LICENSE-DOCS.\n",
        "LICENSE-DOCS": "Creative Commons Attribution-ShareAlike 4.0 International\n",
    }
    assert _family(tmp_path, files) == "permissive"


def test_open_core_mit_with_an_ee_licence_file_is_still_mit(tmp_path):
    files = {
        "LICENSE": "The ee/ folder is under LICENSE-EE.\n\n" + _MIT_FULL,
        "LICENSE-EE": "Copyright Acme. All rights reserved.\n",
    }
    assert _family(tmp_path, files) == "permissive"


def test_bsd_that_says_see_also_a_patents_file_is_still_bsd(tmp_path):
    files = {
        "LICENSE": _BSD_3 + "\nSee also LICENSE-PATENTS.\n",
        "LICENSE-PATENTS": "Additional IP Rights Grant (Patents)\n",
    }
    assert _family(tmp_path, files) == "permissive"


def test_a_long_pointer_file_with_no_grant_is_still_a_pointer(tmp_path):
    files = {
        "LICENSE": "This project is dual licensed.\n" * 400 + "See LICENSE-GPL and LICENSE-MIT.\n",
        "LICENSE-GPL": _GPL,
        "LICENSE-MIT": _MIT,
    }
    assert _family(tmp_path, files) == "permissive"


def test_mit_text_followed_by_a_busl_history_note_stays_permissive(tmp_path):
    text = _MIT_FULL + "\nVersions before 2.0 were under the Business Source License.\n"
    assert _family(tmp_path, {"LICENSE": text}) == "permissive"


@pytest.mark.parametrize(
    "name", ["busl-cockroach.txt", "busl-terraform.txt", "fsl-1.1-apache-2.0.txt"]
)
def test_real_source_available_texts_stay_other_by_earliest_name(tmp_path, name):
    text = (_LICENCE_FIXTURES / name).read_text(encoding="utf-8", errors="replace")
    assert _family(tmp_path, {"LICENSE": text}) == "other"


def test_a_source_available_title_far_down_still_counts(tmp_path):
    text = "\n" * 60 + "Business Source License 1.1\n\nChange License: Apache License\n"
    assert _family(tmp_path, {"LICENSE": text}) == "other"


def test_a_custom_licence_file_lets_the_manifest_speak(tmp_path):
    files = {
        "LICENSE": "Acme terms, ask us.\n",
        "LICENSE-MIT": _MIT,
        "package.json": json.dumps({"license": "GPL-3.0-only"}),
    }
    assert _family(tmp_path, files) == "strong_copyleft"


def test_see_license_in_a_custom_eula_is_present_and_other(tmp_path):
    files = {
        "package.json": json.dumps({"license": "SEE LICENSE IN EULA.txt"}),
        "EULA.txt": "Acme end user terms. Ask us for details.\n",
    }
    out = extended.from_tree(_repo(tmp_path, files), _tree())
    assert (out["license_present"], out["license_family"]) == (True, "other")


# --- shipped dependencies only for servers --------------------------------------------------


def _toml_pkg(deps):
    return "[project]\nname = 'x'\nversion = '1'\n" + deps


@pytest.mark.parametrize(
    "files",
    [
        {"package.json": json.dumps({"devDependencies": {"express": "4"}})},
        {"package.json": json.dumps({"peerDependencies": {"express": "4"}})},
        {"package.json": json.dumps({"optionalDependencies": {"koa": "2"}})},
        {"Cargo.toml": '[package]\nname = "x"\n[dev-dependencies]\naxum = "0.7"\n'},
        {"Cargo.toml": '[package]\nname = "x"\n[build-dependencies]\naxum = "0.7"\n'},
        {"pyproject.toml": _toml_pkg('[project.optional-dependencies]\nweb = ["flask"]\n')},
        {"pyproject.toml": _toml_pkg('[dependency-groups]\ntest = ["fastapi"]\n')},
        {"pyproject.toml": _toml_pkg('[tool.poetry.group.dev.dependencies]\nflask = "*"\n')},
        {"requirements-dev.txt": "flask\n"},
        {"requirements/dev.txt": "flask\n", "requirements/test.txt": "flask\n"},
        {"Pipfile": '[packages]\nrequests = "*"\n[dev-packages]\nflask = "*"\n'},
        {"setup.py": "setup(extras_require={'web': ['flask']}, tests_require=['flask'])\n"},
        {"composer.json": json.dumps({"require-dev": {"slim/slim": "^4"}})},
    ],
)
def test_a_server_framework_that_is_not_shipped_is_not_a_server(tmp_path, files):
    assert _layers(tmp_path, files)[:2] == (False, False)


@pytest.mark.parametrize(
    "files",
    [
        {"package.json": json.dumps({"dependencies": {"express": "4"}})},
        {"Cargo.toml": '[package]\nname = "x"\n[dependencies]\naxum = "0.7"\n'},
        {"pyproject.toml": _toml_pkg("dependencies = ['flask>=3']\n")},
        {"pyproject.toml": '[tool.poetry.dependencies]\npython = "^3.11"\nfastapi = "*"\n'},
        {"Pipfile": '[packages]\nflask = "*"\n'},
        {"setup.py": "setup(name='x', install_requires=['flask>=2'])\n"},
        {"requirements.txt": "flask==3.0\n"},
        {"requirements/base.txt": "flask==3.0\n"},
        {"requirements/prod.txt": "flask==3.0\n"},
        {"requirements/production.txt": "flask==3.0\n"},
        {"requirements/common.txt": "flask==3.0\n"},
        {"api/requirements/base.txt": "fastapi\n"},
        {"composer.json": json.dumps({"require": {"slim/slim": "^4"}})},
    ],
)
def test_a_shipped_server_framework_is_a_server(tmp_path, files):
    assert _layers(tmp_path, files)[:2] == (False, True)


def test_a_client_framework_still_counts_from_dev_dependencies(tmp_path):
    files = {"package.json": json.dumps({"devDependencies": {"svelte": "4", "electron": "28"}})}
    assert _layers(tmp_path, files)[:2] == (True, False)


def test_go_indirect_requirements_are_ignored(tmp_path):
    gomod = (
        "module x\nrequire (\n\tgithub.com/spf13/cobra v1.8.0\n"
        "\tgithub.com/gin-gonic/gin v1.9.1 // indirect\n)\n"
    )
    assert _layers(tmp_path, {"go.mod": gomod})[:2] == (False, False)


def test_go_direct_gin_is_a_server(tmp_path):
    direct = "module x\nrequire github.com/gin-gonic/gin v1.9.1\n"
    assert _layers(tmp_path, {"go.mod": direct})[:2] == (False, True)


# --- folders that are samples or documentation ----------------------------------------------


@pytest.mark.parametrize(
    "folder",
    [
        "docs", "doc", "documentation", "example", "examples", "_examples", "sample", "samples",
        "demo", "demos", "playground", "playgrounds", "e2e", "cypress", "bench", "benches",
        "benchmark", "benchmarks", "Docs", "template-vue", "packages/create-app/template-react",
    ],
)  # fmt: skip
def test_sample_and_documentation_folders_are_not_the_project(tmp_path, folder):
    files = {
        f"{folder}/package.json": _pkg(react="18", express="4"),
        f"{folder}/go.mod": "module x\nrequire github.com/gin-gonic/gin v1.9.1\n",
    }
    assert _layers(tmp_path, files)[:2] == (False, False)


def test_a_real_apps_folder_is_still_read(tmp_path):
    files = {
        "apps/web/package.json": _pkg(react="18"),
        "examples/a/package.json": _pkg(express="4"),
    }
    assert _layers(tmp_path, files)[:2] == (True, False)


# --- .NET ------------------------------------------------------------------------------------


def test_a_dotnet_signalr_client_is_not_a_server(tmp_path):
    csproj = '<Project Sdk="Microsoft.NET.Sdk"><ItemGroup>\n'
    csproj += '<PackageReference Include="Microsoft.AspNetCore.SignalR.Client" Version="8.0.0" />\n'
    csproj += "</ItemGroup></Project>\n"
    assert _layers(tmp_path, {"Cli/Cli.csproj": csproj})[:2] == (False, False)


def test_a_dotnet_aspnetcore_framework_reference_is_a_server(tmp_path):
    csproj = '<Project Sdk="Microsoft.NET.Sdk"><ItemGroup>\n'
    csproj += '<FrameworkReference Include="Microsoft.AspNetCore.App" />\n</ItemGroup></Project>\n'
    assert _layers(tmp_path, {"Api/Api.csproj": csproj})[:2] == (False, True)


def test_blazor_webassembly_is_a_client_not_a_server(tmp_path):
    csproj = '<Project Sdk="Microsoft.NET.Sdk.BlazorWebAssembly"><ItemGroup>\n'
    csproj += '<PackageReference Include="Microsoft.AspNetCore.Components.WebAssembly" />\n'
    csproj += "</ItemGroup></Project>\n"
    assert _layers(tmp_path, {"Client/Client.csproj": csproj})[:2] == (True, False)


# --- Xcode and depth ---------------------------------------------------------------------------


def test_an_xcode_project_that_builds_a_library_is_not_a_client(tmp_path):
    files = {"Lib.xcodeproj/project.pbxproj": "SDKROOT = iphoneos; UIKit; product-type.framework\n"}
    assert _layers(tmp_path, files)[:2] == (False, False)


def test_an_xcode_project_that_builds_an_app_is_a_client(tmp_path):
    files = {"App.xcodeproj/project.pbxproj": "UIKit; com.apple.product-type.application\n"}
    assert _layers(tmp_path, files)[:2] == (True, False)


def test_manifests_exactly_at_the_depth_limit_are_read(tmp_path):
    deep = "/".join(["d"] * vocab.LAYER_MAX_DEPTH)
    assert _layers(tmp_path, {f"{deep}/package.json": _pkg(react="18")})[:2] == (True, False)
    assert vocab.LAYER_MAX_DEPTH == 4


@pytest.mark.parametrize("dep", ["@sveltejs/kit", "nuxt", "next"])
def test_a_full_stack_framework_in_dev_dependencies_is_still_both(tmp_path, dep):
    files = {"package.json": json.dumps({"devDependencies": {dep: "1"}})}
    assert _layers(tmp_path, files)[:2] == (True, True)


@pytest.mark.parametrize(
    "manifest",
    [
        ("pom.xml", "<groupId>io.dropwizard.metrics</groupId>\n"),
        ("pom.xml", "<artifactId>vertx-web-client</artifactId>\n"),
    ],
)
def test_a_metrics_library_or_http_client_is_not_a_server(tmp_path, manifest):
    assert _layers(tmp_path, {manifest[0]: manifest[1]})[:2] == (False, False)


# --- fix round 1 ---------------------------------------------------------------------------


def test_two_lone_johns_are_not_joined_through_one_noreply_login(tmp_path):
    out = _people(
        tmp_path,
        [
            ("John", "j1@a.com", 5),
            ("John", "j2@b.com", 5),
            ("Zed Roe", "john@users.noreply.github.com", 1),
        ],
    )
    assert out["top_author_commit_share"] == pytest.approx(5 / 11)


def test_a_single_lone_name_still_joins_the_noreply_login(tmp_path):
    out = _people(
        tmp_path,
        [("octocat", "mona@x.com", 3), ("Zed Roe", "octocat@users.noreply.github.com", 3)],
    )
    assert out["top_author_commit_share"] == 1.0


@pytest.mark.parametrize(
    "key", ["IOS-421", "ANDROID-1234", "MAC-150", "NET-880", "DNS-120", "JDK-8012345"]
)
def test_a_platform_word_with_a_long_number_is_a_ticket(tmp_path, key):
    repo = _history(tmp_path, [("Ann", f"fix {key} crash")])
    assert extended.from_history(repo, 60)["ticket_ref_commit_count"] == 1


@pytest.mark.parametrize(
    "text",
    [
        "IOS-15 support", "JDK-17 build", "ANDROID-12 target", "MAC-11 port", "NET-6 upgrade",
        "X64 and X64-1 builds", "ARM-8 cores", "AARCH64-2 abi", "SHA2-512", "HTTP3-0",
        "H-1B visa", "BASE-64", "UTF-16", "RFC-2616", "CVE-2024-1234", "X509-3", "GPT-4",
    ],
)  # fmt: skip
def test_standards_and_small_version_numbers_are_not_tickets(tmp_path, text):
    repo = _history(tmp_path, [("Ann", text)])
    assert extended.from_history(repo, 60)["ticket_ref_commit_count"] == 0


@pytest.mark.parametrize(
    "rows",
    [
        [("Your Name", "a@x.com", 3), ("Your Name", "b@y.com", 3), ("Bo Ray", "c@z.com", 3)],
        [("Ann One", "you@example.com", 3), ("Bo Two", "you@example.com", 3), ("Cy Ray", "c@z", 3)],
        [("Ann One", "root@localhost", 3), ("Bo Two", "root@localhost.localdomain", 3)],
        [("Ann One", "noreply@github.com", 3), ("Bo Two", "noreply@github.com", 3)],
        [("Ann One", "ann@localhost", 3), ("Bo Two", "ann@localhost", 3)],
        [("root", "a@x.com", 3), ("root", "b@y.com", 3), ("Cy Ray", "c@z", 3)],
        [("(no author)", "a@x.com", 3), ("(no author)", "b@y.com", 3)],
        [("unknown", "a@x.com", 3), ("unknown", "b@y.com", 3)],
    ],
)
def test_git_placeholder_identities_do_not_merge_people(tmp_path, rows):
    out = _people(tmp_path, rows)
    assert out["top_author_commit_share"] == pytest.approx(3 / sum(r[2] for r in rows))


# --- whole-word folder skip, Gemfile groups --------------------------------------------------


def test_a_folder_with_a_sample_word_in_its_name_is_skipped(tmp_path):
    app = 'productType = "com.apple.product-type.application";\n'
    files = {"watchOS Example/App.xcodeproj/project.pbxproj": app}
    assert _layers(tmp_path, files)[:2] == (False, False)
    (tmp_path / "b").mkdir()
    files = {"apps/ssr-testing/package.json": _pkg(next="14")}
    assert _layers(tmp_path / "b", files)[:2] == (False, False)


def test_a_real_app_folder_is_read_and_partial_words_are_not_skipped(tmp_path):
    for i, folder in enumerate(("apps/web", "contest", "latest", "attested")):
        (tmp_path / str(i)).mkdir()
        files = {f"{folder}/package.json": _pkg(next="14")}
        assert _layers(tmp_path / str(i), files)[:2] == (True, True), folder


def test_a_gem_only_in_a_dev_or_test_group_is_not_a_server(tmp_path):
    gemfile = (
        'source "https://rubygems.org"\ngemspec\n'
        "group :development, :test do\n  gem 'sinatra'\nend\n"
        "gem 'roda', group: :test\n"
        "gem 'grape', groups: [:development, :test]\n"
    )
    assert _layers(tmp_path, {"Gemfile": gemfile})[:2] == (False, False)


def test_a_rails_app_with_production_and_platform_blocks_is_a_server(tmp_path):
    gemfile = "gem 'rack-test', group: :test\ngem 'rails', '~> 7.1'\n"
    assert _layers(tmp_path, {"Gemfile": gemfile})[:2] == (False, True)
    for i, body in enumerate(
        (
            "group :production do\n  gem 'sinatra'\nend\n",
            "platforms :jruby do\n  gem 'sinatra'\nend\n",
        )
    ):
        (tmp_path / str(i)).mkdir()
        assert _layers(tmp_path / str(i), {"Gemfile": body})[:2] == (False, True)


def test_a_gem_after_a_closed_dev_group_is_shipped(tmp_path):
    gemfile = "group :test do\n  gem 'rspec'\nend\ngem 'sinatra'\n"
    assert _layers(tmp_path, {"Gemfile": gemfile})[:2] == (False, True)


def test_an_if_block_inside_a_dev_group_does_not_close_the_group(tmp_path):
    gemfile = (
        'group :test do\n  if RUBY_VERSION >= "3"\n    gem "x"\n  end\n  gem "sinatra"\n'
        "  case ENV['A']\n  when 'b'\n    gem 'y'\n  end\nend\n"
    )
    assert _layers(tmp_path, {"Gemfile": gemfile})[:2] == (False, False)


def test_the_older_hash_rocket_group_form_is_read(tmp_path):
    gemfile = "gem 'sinatra', :group => :test\ngem 'roda', :groups => [:development, :test]\n"
    assert _layers(tmp_path, {"Gemfile": gemfile})[:2] == (False, False)


def test_a_one_line_dev_group_does_not_stay_open(tmp_path):
    gemfile = 'group :test do gem "x" end\ngem "rails"\n'
    assert _layers(tmp_path, {"Gemfile": gemfile})[:2] == (False, True)


def test_a_one_line_production_group_still_counts_its_gem(tmp_path):
    gemfile = "group :production do gem 'rails' end\n"
    assert _layers(tmp_path, {"Gemfile": gemfile})[:2] == (False, True)


def test_a_one_line_test_group_does_not_count_its_server_gem(tmp_path):
    gemfile = "group :test do gem 'sinatra' end\n"
    assert _layers(tmp_path, {"Gemfile": gemfile})[:2] == (False, False)


@pytest.mark.parametrize(
    "rows",
    [
        [("Ann One", "ann@laptop.(none)", 3), ("Bo Two", "ann@laptop.(none)", 3)],
        [("Ann One", "me@team.example.com", 3), ("Bo Two", "me@team.example.com", 3)],
        [("Ann One", "u@ip-10-0-0-5.ec2.internal", 3), ("Bo Two", "u@ip-10-0-0-5.ec2.internal", 3)],
        [("Ann One", "u@box.compute.internal", 3), ("Bo Two", "u@box.compute.internal", 3)],
        [("Ann One", "u@ip-10-0-0-5", 3), ("Bo Two", "u@ip-10-0-0-5", 3)],
        [("Ann One", "u@mac.local", 3), ("Bo Two", "u@mac.local", 3)],
        [("Administrator", "a@x.com", 3), ("Administrator", "b@y.com", 3)],
        [("admin", "a@x.com", 3), ("admin", "b@y.com", 3)],
        [("user", "a@x.com", 3), ("user", "b@y.com", 3)],
        [("ubuntu", "a@x.com", 3), ("ubuntu", "b@y.com", 3)],
        [("ec2-user", "a@x.com", 3), ("ec2-user", "b@y.com", 3)],
    ],
)
def test_more_placeholder_identities_do_not_merge_people(tmp_path, rows):
    out = _people(tmp_path, rows)
    assert out["top_author_commit_share"] == pytest.approx(0.5)


def test_a_real_domain_that_starts_with_ip_is_not_a_placeholder(tmp_path):
    rows = [("John Smith", "john@ip-label.com", 3), ("John Smith", "john@work.com", 3)]
    assert _people(tmp_path, rows)["top_author_commit_share"] == 1.0
    (tmp_path / "b").mkdir()
    rows = [("Ann One", "john@ip-label.com", 3), ("Bo Two", "john@ip-label.com", 3)]
    assert _people(tmp_path / "b", rows)["top_author_commit_share"] == 1.0
