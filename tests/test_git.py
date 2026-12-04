"""History statistics and the four commit classes.

`COMMITS` is module-level on purpose: the history tests build the same repository from it,
so a change to the fixture moves both measurements together.
"""

import pytest

from hazina_scan import git as gitstats
from tests.conftest import _git

COMMITS = [
    {
        "msg": "feat: add core",
        "files": {
            "src/core.py": "a\n" * 30,
            "src/util.py": "b\n" * 20,
            "tests/test_core.py": "t\n" * 10,
        },
        "date": "2024-01-15T10:00:00+00:00",
    },
    # The repair rewrites a line rather than only appending one: a commit whose diff is
    # pure addition is not counted as a repair here, whatever its subject says.
    {
        "msg": "fix: off by one in paging",
        "files": {"src/core.py": "a\n" * 29 + "z\n", "tests/test_core.py": "t\n" * 12},
        "name": "Dev Two",
        "email": "dev2@example.com",
        "date": "2024-02-01T10:00:00+00:00",
    },
    {
        "msg": "chore(deps): bump lodash",
        "files": {"package.json": "{}\n"},
        "name": "dependabot[bot]",
        "email": "49699333+dependabot[bot]@users.noreply.github.com",
        "date": "2024-02-02T10:00:00+00:00",
    },
]

#: A second history, for the classes `COMMITS` does not reach: a bulk test-add (B), an
#: impl-only feature (C-pre) and a merge. Kept apart from `COMMITS` so the counts the
#: history tests pin stay as they are.
CLASS_COMMITS = [
    {
        "msg": "feat: add parser",
        "files": {"src/parser.py": "p\n" * 40, "tests/test_parser.py": "t\n" * 12},
        "date": "2024-03-01T10:00:00+00:00",
    },
    {
        "msg": "test: cover parser edge cases",
        "files": {f"tests/test_edge{i}.py": "t\n" * 6 for i in range(1, 6)},
        "date": "2024-03-02T10:00:00+00:00",
    },
    {
        "msg": "feat: add exporter",
        "files": {"src/export.py": "x\n" * 20},
        "name": "Dev Two",
        "email": "dev2@example.com",
        "date": "2024-03-03T10:00:00+00:00",
    },
    {
        "msg": "fix: correct rounding in exporter",
        "files": {"src/export.py": "x\n" * 19 + "y\n"},
        "name": "Dev Two",
        "email": "dev2@example.com",
        "date": "2024-03-04T10:00:00+00:00",
    },
]


def _class_repo(repo_builder, name="c"):
    """`CLASS_COMMITS` plus a real merge commit, which the builder cannot make itself."""
    repo = repo_builder({}, commits=CLASS_COMMITS, name=name)
    stamp = "2024-03-05T10:00:00+00:00"
    env = {"GIT_AUTHOR_DATE": stamp, "GIT_COMMITTER_DATE": stamp}
    _git(repo, "checkout", "-q", "-b", "side")
    (repo / "src" / "side.py").write_text("s\n" * 12, encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "feat: add side channel", env=env)
    _git(repo, "checkout", "-q", "main")
    _git(repo, "merge", "-q", "--no-ff", "-m", "merge side channel", "side", env=env)
    return repo


def test_aggregate_stats(repo_builder):
    repo = repo_builder({}, commits=COMMITS)
    stats = gitstats.aggregate_repo_stats(repo, gitstats.detect_anonymizer_tip(repo))
    assert stats["total_commits"] == 3
    assert stats["human_authors"] == 2 and stats["bot_authors"] == 1
    assert stats["bot_commit_count"] == 1
    assert stats["first_commit"].startswith("2024-01-15")
    assert stats["span_days"] == 18
    assert stats["top_authors"] == [] and stats["latest_tag"] is None


def test_bug_class_and_atomic_feature(repo_builder):
    repo = repo_builder({}, commits=COMMITS)
    out = gitstats.collect(repo)
    assert out["class_d_bug_count"] == 1
    assert out["analyzed_commits"] == 3 and out["full_history_scanned"] is True


def test_remaining_classes(repo_builder):
    out = gitstats.collect(_class_repo(repo_builder))
    assert out["class_a_count"] == 1  # feat + test, one impl file
    assert out["class_b_count"] == 1  # five specs, no impl
    assert out["class_c_pre_count"] == 2  # impl-only feature commits
    assert out["class_d_bug_count"] == 1
    assert out["confirmed_candidate_count"] == 6  # 1 + min(5, 15)
    assert out["provisional_candidate_count"] == 8  # plus the two C-pre
    assert out["repo_stats"]["merge_commit_count"] == 1
    # The merge itself is not one of the scanned commits.
    assert out["analyzed_commits"] == 5
    # The per-commit rows exist for the document's shape; no commit message is in them.
    assert all(row["subject"] is None for row in out["scanned_commits"])


def test_no_identity_survives_the_parse(repo_builder):
    """The author digest is run-local and nothing else about an author is kept."""
    repo = repo_builder({}, commits=COMMITS)
    commits = gitstats.parse_commits(repo, 0)
    keys = {c["author_key"] for c in commits}
    assert len(keys) == 3 and all(len(k) == 16 for k in keys)
    blob = repr(commits) + repr(gitstats.aggregate_repo_stats(repo))
    for secret in ("Dev One", "dev1@example.com", "Dev Two", "dependabot"):
        assert secret not in blob
    assert gitstats.author_key("Dev One", "dev1@example.com") != gitstats.author_key(
        "Dev Two", "dev1@example.com"
    )


# -- pull-request counts ------------------------------------------------------------------


def _bare_remote(tmp_path, repo, refs, name="remote.git"):
    """A local bare repository holding the repo's commit under each of `refs`."""
    bare = tmp_path / name
    _git(tmp_path, "clone", "-q", "--bare", str(repo), str(bare))
    sha = _git(repo, "rev-parse", "HEAD").strip()
    for ref in refs:
        _git(bare, "update-ref", ref, sha)
    return bare


def test_no_remote_is_unavailable_with_a_reason(repo_builder):
    repo = repo_builder({"a.py": "x\n"})
    assert gitstats.count_pull_request_refs(repo) == {
        "available": False,
        "reason": "no_remote",
        "host_style": None,
        "total": None,
    }


def test_pull_request_refs_are_counted_from_the_remote(repo_builder, tmp_path):
    repo = repo_builder({"a.py": "x\n"})
    bare = _bare_remote(tmp_path, repo, ["refs/pull/1/head", "refs/pull/2/head"])
    _git(repo, "remote", "add", "origin", str(bare))
    assert gitstats.count_pull_request_refs(repo) == {
        "available": True,
        "reason": None,
        "host_style": "github",
        "total": 2,
    }


def test_the_other_two_host_styles_are_recognised(repo_builder, tmp_path):
    repo = repo_builder({"a.py": "x\n"}, name="g")
    bare = _bare_remote(tmp_path, repo, ["refs/merge-requests/7/head"], "gl.git")
    _git(repo, "remote", "add", "origin", str(bare))
    got = gitstats.count_pull_request_refs(repo)
    assert (got["host_style"], got["total"]) == ("gitlab", 1)
    repo2 = repo_builder({"a.py": "x\n"}, name="b")
    bare2 = _bare_remote(tmp_path, repo2, ["refs/pull-requests/3/from"], "bb.git")
    _git(repo2, "remote", "add", "origin", str(bare2))
    got = gitstats.count_pull_request_refs(repo2)
    assert (got["host_style"], got["total"]) == ("bitbucket", 1)


def test_a_remote_without_pull_request_refs_is_not_a_zero(repo_builder, tmp_path):
    repo = repo_builder({"a.py": "x\n"})
    bare = _bare_remote(tmp_path, repo, [])
    _git(repo, "remote", "add", "origin", str(bare))
    got = gitstats.count_pull_request_refs(repo)
    assert got == {
        "available": False,
        "reason": "no_pr_refs_published",
        "host_style": None,
        "total": None,
    }


def test_a_remote_that_cannot_be_reached_is_refused_quickly(repo_builder, tmp_path):
    import time

    repo = repo_builder({"a.py": "x\n"}, remote=str(tmp_path / "does-not-exist.git"))
    start = time.monotonic()
    got = gitstats.count_pull_request_refs(repo)
    assert time.monotonic() - start < 30
    assert got["available"] is False and got["total"] is None
    assert got["reason"] in {"ls_remote_refused", "ls_remote_failed", "ls_remote_timeout"}
    closed = repo_builder({"a.py": "x\n"}, remote="git://127.0.0.1:1/x.git", name="closed")
    assert gitstats.count_pull_request_refs(closed)["reason"] == "ls_remote_refused"


def test_the_probe_reasons_are_the_closed_set():
    from hazina_scan import schema

    assert schema.PR_PROBE_REASONS == {
        "no_remote",
        "ls_remote_timeout",
        "ls_remote_failed",
        "ls_remote_refused",
        "no_pr_refs_published",
        "disabled_by_flag",
    }


# -- the start of history (1st-percentile commit date, in UTC) -----------------------------


def _first_commit(repo):
    return gitstats.aggregate_repo_stats(repo)["first_commit"]


def test_first_commit_is_written_in_utc_whatever_the_authors_offset(repo_builder):
    repo = repo_builder(
        {},
        commits=[{"msg": "one", "files": {"a.py": "x\n"}, "date": "2024-01-15T10:00:00+05:30"}],
    )
    assert _first_commit(repo) == "2024-01-15T04:30:00+00:00"


def test_the_earliest_commit_wins_over_the_newest_root(repo_builder):
    # Two roots: `rev-list` lists the newer one first, which is not the start of history.
    repo = repo_builder(
        {},
        commits=[
            {"msg": "old", "files": {"a.py": "x\n"}, "date": "2024-01-01T00:00:00+00:00"},
            {"msg": "mid", "files": {"b.py": "x\n"}, "date": "2024-02-01T00:00:00+00:00"},
        ],
    )
    _git(repo, "checkout", "-q", "--orphan", "other")
    env = {
        "GIT_AUTHOR_DATE": "2024-03-01T00:00:00+00:00",
        "GIT_COMMITTER_DATE": "2024-03-01T00:00:00+00:00",
    }
    _git(repo, "commit", "-q", "--allow-empty", "-m", "second root", env=env)
    _git(repo, "checkout", "-q", "main")
    _git(repo, "merge", "-q", "--allow-unrelated-histories", "--no-edit", "other", env=env)
    assert _first_commit(repo) == "2024-01-01T00:00:00+00:00"


def test_a_non_root_commit_dated_before_the_root_starts_history(repo_builder):
    repo = repo_builder(
        {},
        commits=[
            {"msg": "root", "files": {"a.py": "x\n"}, "date": "2024-03-01T00:00:00+00:00"},
            {"msg": "back", "files": {"b.py": "x\n"}, "date": "2024-01-01T00:00:00+00:00"},
        ],
    )
    assert _first_commit(repo) == "2024-01-01T00:00:00+00:00"


def test_a_backdated_prologue_is_skipped_at_a_hundred_commits(repo_builder):
    commits = [
        {
            "msg": f"c{i}",
            "files": {"a.py": f"{i}\n"},
            "date": (
                "1972-01-01T00:00:00+00:00" if i < 2 else f"2024-01-{1 + i % 28:02d}T00:00:00+00:00"
            ),
        }
        for i in range(120)
    ]
    repo = repo_builder({}, commits=commits)
    # 120 commits: index 120 // 100 = 1, so the second-earliest date is the start.
    assert _first_commit(repo) == "1972-01-01T00:00:00+00:00"
    commits[1]["date"] = "2024-01-02T00:00:00+00:00"
    assert (
        _first_commit(repo_builder({}, commits=commits, name="two")) == "2024-01-01T00:00:00+00:00"
    )


def test_ls_remote_has_no_terminal_and_runs_in_its_own_session(repo_builder, tmp_path, monkeypatch):
    import subprocess

    seen = {}
    real = subprocess.Popen

    def record(argv, *a, **kw):
        if "ls-remote" in argv:
            seen.update(kw)
        return real(argv, *a, **kw)

    monkeypatch.setattr(subprocess, "Popen", record)
    repo = repo_builder({"a.py": "x\n"}, remote=str(tmp_path / "nope.git"))
    gitstats.count_pull_request_refs(repo)
    assert seen["stdin"] == subprocess.DEVNULL
    assert seen["start_new_session"] is True
    assert seen["env"]["GCM_INTERACTIVE"] == "never"
    assert seen["env"]["GIT_TERMINAL_PROMPT"] == "0"


def test_ls_remote_ssh_cannot_read_the_terminal(repo_builder, tmp_path, monkeypatch):
    import stat
    import sys

    if sys.platform == "win32":
        pytest.skip("posix sessions only")
    marker = tmp_path / "tty-read"
    script = tmp_path / "fake-ssh"
    script.write_text(
        f"#!/bin/sh\nif (: </dev/tty) 2>/dev/null; then echo yes > {marker}; fi\nexit 1\n"
    )
    script.chmod(script.stat().st_mode | stat.S_IEXEC)
    monkeypatch.setenv("GIT_SSH_COMMAND", str(script))
    monkeypatch.setenv("GIT_ALLOW_PROTOCOL", "ssh")
    repo = repo_builder({"a.py": "x\n"}, remote="ssh://example.invalid/x.git")
    got = gitstats.count_pull_request_refs(repo)
    assert got["available"] is False
    assert not marker.exists()
