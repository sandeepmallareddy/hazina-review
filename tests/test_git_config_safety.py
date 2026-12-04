"""A repository's own git configuration must not run anything while it is being measured.

`.git/config` travels with a local checkout, and several of its settings name a program for
git to start. `armed_repo` points each at a script that leaves a marker; after the measuring
call, no marker may exist.
"""

import os
import subprocess
import sys

import pytest

from hazina_scan import env
from tests.conftest import _git, fired

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="shell scripts as hooks")


@pytest.mark.parametrize(
    "args",
    [
        ("log", "-p", "--all"),
        ("log", "--all", "--numstat", "--format=%H"),
        ("show", "HEAD"),
        ("diff", "HEAD~1", "HEAD"),
    ],
)
def test_the_shared_git_runner_starts_nothing_the_repository_configured(armed_repo, args):
    repo, markers = armed_repo
    env.run_git(repo, *args)
    assert fired(markers) == []


def test_the_traps_are_real(armed_repo):
    # Guard against a test that passes because nothing could ever fire: plain git, without
    # the overrides, does start the configured programs. The signature checker is left out:
    # it only runs for a signed commit, and these are not signed, so its override is not
    # proven here.
    repo, markers = armed_repo
    _git(repo, "diff", "HEAD")
    _git(repo, "log", "-p", "-1")
    assert {"fsmonitor", "textconv", "extdiff", "clean"} <= set(fired(markers))


def test_the_sourcing_reader_starts_nothing_the_repository_configured(armed_repo):
    # blame, log and rev-list all run inside `sourcing.collect`; the trapped textconv driver
    # applies to every .py file in this repository.
    from hazina_scan import sourcing

    repo, markers = armed_repo
    out = sourcing.collect(repo, 60)
    assert out["loc_age_complete"] is True  # blame really ran
    assert fired(markers) == []


def test_blame_would_start_the_textconv_driver_without_the_switch(armed_repo):
    # The guard for the test above: plain blame on this repository does run the driver.
    repo, markers = armed_repo
    _git(repo, "blame", "--line-porcelain", "HEAD", "--", "src/app.py")
    assert "textconv" in fired(markers)


def _remote_with_prs(tmp_path, repo):
    bare = tmp_path / "remote.git"
    _git(tmp_path, "clone", "-q", "--bare", str(repo), str(bare))
    _git(bare, "update-ref", "refs/pull/1/head", _git(repo, "rev-parse", "HEAD").strip())
    return bare


def _trap(tmp_path, name):
    marker = tmp_path / f"{name}.ran"
    script = tmp_path / f"{name}.sh"
    script.write_text(f"#!/bin/sh\ntouch '{marker}'\nexit 1\n")
    script.chmod(0o755)
    return script, marker


_URLS = {
    "sshcommand": "ssh://127.0.0.1:1/x.git",
    "insteadof": "https://example.invalid/x.git",
    "gitproxy": "git://127.0.0.1:1/x.git",
}


def _arm_probe(setting, repo, tmp_path, script):
    """Point `origin` at something the setting acts on, and set the trap. Returns the URL."""
    bare = _remote_with_prs(tmp_path, repo)
    url = str(bare) if setting == "uploadpack" else _URLS[setting]
    _git(repo, "remote", "add", "origin", url)
    if setting == "sshcommand":
        _git(repo, "config", "core.sshCommand", str(script))
    elif setting == "insteadof":
        _git(repo, "config", "url.ssh://127.0.0.1:1/.insteadOf", "https://example.invalid/")
        _git(repo, "config", "core.sshCommand", str(script))
    elif setting == "uploadpack":
        _git(repo, "config", "remote.origin.uploadpack", str(script))
    else:
        _git(repo, "config", "core.gitProxy", str(script))
    return url


SETTINGS = ["sshcommand", "insteadof", "uploadpack", "gitproxy"]


@pytest.fixture
def real_ssh(monkeypatch):
    # The suite points ssh at `false` so no test reaches a network; that variable beats
    # `core.sshCommand`, so the traps are only live without it.
    monkeypatch.delenv("GIT_SSH_COMMAND", raising=False)


@pytest.mark.parametrize("setting", SETTINGS)
def test_the_trap_fires_when_the_reference_style_call_is_made(
    armed_repo, tmp_path, real_ssh, setting
):
    # `git -C repo ls-remote origin`, as a plain git call runs it, in the same environment
    # the probe tests run in: each trap must fire, or the next test proves nothing.
    repo, _ = armed_repo
    script, marker = _trap(tmp_path, "real")
    _arm_probe(setting, repo, tmp_path, script)
    subprocess.run(
        ["git", "-C", str(repo), "ls-remote", "origin"],
        capture_output=True,
        timeout=30,
        env={**os.environ, "GIT_TERMINAL_PROMPT": "0"},
    )
    assert marker.exists()


@pytest.mark.parametrize("setting", SETTINGS)
def test_the_pull_request_probe_runs_nothing_the_repository_configured(
    armed_repo, tmp_path, real_ssh, setting
):
    from hazina_scan import git as gitstats

    repo, markers = armed_repo
    script, marker = _trap(tmp_path, "probe")
    _arm_probe(setting, repo, tmp_path, script)
    gitstats.count_pull_request_refs(repo)
    assert not marker.exists()
    assert fired(markers) == []


@pytest.mark.parametrize("variable", ["GIT_DIR", "GIT_COMMON_DIR"])
def test_an_inherited_git_dir_does_not_reload_the_repository(
    armed_repo, tmp_path, real_ssh, monkeypatch, variable
):
    from hazina_scan import git as gitstats

    repo, _ = armed_repo
    script, marker = _trap(tmp_path, "inherited")
    _arm_probe("sshcommand", repo, tmp_path, script)
    monkeypatch.setenv(variable, str(repo / ".git"))
    monkeypatch.setenv("GIT_WORK_TREE", str(repo))
    gitstats.count_pull_request_refs(repo)
    assert not marker.exists()


def test_a_hostile_remote_url_is_not_run_as_a_helper(armed_repo, tmp_path, real_ssh):
    from hazina_scan import git as gitstats

    repo, _ = armed_repo
    script, marker = _trap(tmp_path, "ext")
    _git(repo, "remote", "add", "origin", f"ext::{script}")
    assert gitstats.count_pull_request_refs(repo)["available"] is False
    assert not marker.exists()


def test_the_authenticity_reader_starts_nothing_the_repository_configured(armed_repo):
    # rev-list with a trailer filter, shortlog, ls-tree, log --all --name-only and show all
    # run inside `authenticity.collect`; the trapped textconv and diff drivers apply to every
    # .py file in this repository.
    from hazina_scan import authenticity

    repo, markers = armed_repo
    out = authenticity.collect(repo)
    assert out["reachable_to_head_ratio"] is not None  # the path readers really ran
    assert out["top_contributor_share"] is not None
    assert fired(markers) == []


@pytest.mark.parametrize(
    "args",
    [
        ("ls-tree", "-r", "--name-only", "HEAD"),
        ("log", "--all", "--name-only", "--no-renames", "--format="),
        ("show", "--name-only", "--no-renames", "--format=", "HEAD"),
    ],
)
def test_the_streamed_path_reader_launches_the_safe_argument_list(armed_repo, monkeypatch, args):
    # The reader that streams git's output builds its own command line, so the check on what
    # it launches is made directly: the switches must be on it, not just absent a marker.
    from hazina_scan import authenticity

    repo, _ = armed_repo
    launched = []
    real = authenticity.subprocess.Popen

    def record(argv, *a, **kw):
        launched.append(list(argv))
        return real(argv, *a, **kw)

    monkeypatch.setattr(authenticity.subprocess, "Popen", record)
    git = authenticity._Git(repo, authenticity._Clock(60))
    assert git.paths(*args) is not None
    assert launched == [env.git_argv(repo, *args, quotepath_false=False)]
    argv = launched[0]
    assert "core.fsmonitor=false" in argv and "log.showSignature=false" in argv
    if args[0] in ("log", "show"):
        assert "--no-ext-diff" in argv and "--no-textconv" in argv


def test_the_blob_pass_starts_nothing_the_repository_configured(armed_repo):
    # rev-list, cat-file (both forms) and ls-tree all run inside `objects.collect`.
    from hazina_scan import objects

    repo, markers = armed_repo
    out = objects.collect(repo, 60)
    assert out["objects_complete"] is True  # the pass really ran
    assert fired(markers) == []


def test_the_blob_pass_launches_the_safe_argument_lists(armed_repo, monkeypatch):
    # The blob pass streams from `cat-file` processes it starts itself, so the argument list
    # is checked directly: the switches must be on each one.
    from hazina_scan import objects

    repo, _ = armed_repo
    launched = []
    real = objects.subprocess.Popen

    def record(argv, *a, **kw):
        launched.append(list(argv))
        return real(argv, *a, **kw)

    monkeypatch.setattr(objects.subprocess, "Popen", record)
    assert objects.collect(repo, 60)["objects_complete"] is True
    batch_check = "--batch-check=%(objectname) %(objecttype) %(objectsize)"
    assert (
        env.git_argv(repo, "cat-file", "--batch-all-objects", batch_check, "--unordered")
        in launched
    )
    assert env.git_argv(repo, "cat-file", "--batch") in launched
    assert launched
    for argv in launched:
        assert argv[0] == "git" and "core.fsmonitor=false" in argv
        assert "log.showSignature=false" in argv


def test_the_history_extras_start_nothing_the_repository_configured(armed_repo):
    # `log` with the commit-body format runs inside `extended.from_history`; the trapped
    # textconv and diff drivers apply to every .py file in this repository.
    from hazina_scan import extended

    repo, markers = armed_repo
    out = extended.from_history(repo, 60)
    assert out["bus_factor"] == 1  # the log really ran
    assert fired(markers) == []


def test_the_history_extras_launch_the_safe_argument_list(armed_repo, monkeypatch):
    from hazina_scan import extended

    repo, _ = armed_repo
    launched = []
    real = env.subprocess.run

    def record(argv, *a, **kw):
        launched.append(list(argv))
        return real(argv, *a, **kw)

    monkeypatch.setattr(env.subprocess, "run", record)
    extended.from_history(repo, 60)
    logs = [argv for argv in launched if "log" in argv]
    assert len(logs) == 1
    argv = logs[0]
    assert "core.fsmonitor=false" in argv and "log.showSignature=false" in argv
    assert "--no-ext-diff" in argv and "--no-textconv" in argv
