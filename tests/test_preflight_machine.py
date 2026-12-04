"""The startup checks of the machine and of each repository's shape. Every one is a warning
that never blocks a run that would have worked, except very low disk and a git too old."""

import os
import shutil
import socket
import subprocess
import time
from collections import namedtuple

import pytest

from hazina_review import preflight
from tests.conftest import make_repo

GB = 1024**3
MB = 1024**2
Usage = namedtuple("Usage", "total used free")


def _disk(monkeypatch, free):
    monkeypatch.setattr(shutil, "disk_usage", lambda path: Usage(10 * GB, 0, free))


def test_low_disk_warns_and_very_low_refuses(monkeypatch, tmp_path):
    _disk(monkeypatch, 5 * GB)
    (ok,) = preflight.check_disk(tmp_path, "none")
    assert ok.state == preflight.OK
    _disk(monkeypatch, GB)
    (low,) = preflight.check_disk(tmp_path, "none")
    assert low.state == preflight.WARNING and low.fix
    _disk(monkeypatch, 100 * MB)
    (very,) = preflight.check_disk(tmp_path, "none")
    assert very.state == preflight.FAILED and very.fix
    assert str(tmp_path) not in very.says


def test_temp_disk_is_checked_only_for_a_full_build(monkeypatch, tmp_path):
    _disk(monkeypatch, 3 * GB)
    assert len(preflight.check_disk(tmp_path, "discover")) == 1
    output, temp = preflight.check_disk(tmp_path, "full")
    assert output.state == preflight.OK
    assert temp.state == preflight.WARNING and "build" in temp.says


def test_a_disk_that_cannot_be_read_is_skipped(monkeypatch, tmp_path):
    def broken(path):
        raise OSError("no")

    monkeypatch.setattr(shutil, "disk_usage", broken)
    assert preflight.check_disk(tmp_path, "none")[0].state == preflight.SKIPPED


def test_memory_unreadable_is_skipped(monkeypatch, tmp_path):
    monkeypatch.setattr(preflight, "_MEMINFO", tmp_path / "missing")
    monkeypatch.delattr(os, "sysconf", raising=False)
    assert preflight.check_memory().state == preflight.SKIPPED


def test_low_memory_warns(monkeypatch, tmp_path):
    info = tmp_path / "meminfo"
    info.write_text("MemTotal: 8000000 kB\nMemAvailable: 1000000 kB\n")
    monkeypatch.setattr(preflight, "_MEMINFO", info)
    assert preflight.check_memory().state == preflight.WARNING
    info.write_text("MemTotal: 8000000 kB\nMemAvailable: 6000000 kB\n")
    assert preflight.check_memory().state == preflight.OK


def _git_says(monkeypatch, text):
    done = subprocess.CompletedProcess(["git"], 0, stdout=text, stderr="")
    monkeypatch.setattr(preflight.subprocess, "run", lambda *a, **k: done)


def test_old_git_refuses(monkeypatch):
    _git_says(monkeypatch, "git version 2.17.1\n")
    result = preflight.check_git()
    assert result.state == preflight.FAILED and "2.22" in result.says and result.fix


def test_new_enough_or_unreadable_git_version_passes(monkeypatch):
    for text in ("git version 2.39.3 (Apple Git-145)\n", "git version 2.45.0.windows.1\n"):
        _git_says(monkeypatch, text)
        assert preflight.check_git().state == preflight.OK
    _git_says(monkeypatch, "git version unknown\n")
    assert preflight.check_git().state == preflight.OK


def _remotes(tmp_path, urls):
    return [
        make_repo(tmp_path, {"a.txt": "x\n"}, remote=url, name=f"r{i}")
        for i, url in enumerate(urls)
    ]


def test_network_hang_gives_up_in_three_seconds_and_checks_each_host_once(monkeypatch, tmp_path):
    repos = _remotes(tmp_path, ["https://example.org/a.git"] * 2 + ["git@example.org:b/c.git"])
    repos.append(_remotes_named(tmp_path, "https://example.org/z.git", "r9"))
    calls = []

    def hang(address, timeout=None):
        calls.append((address, timeout))
        time.sleep(30)

    monkeypatch.setattr(socket, "create_connection", hang)
    monkeypatch.setattr(preflight, "_CONNECT_WAIT", 0.3)
    began = time.monotonic()
    results = preflight.check_network(repos, True)
    assert time.monotonic() - began < 5
    # https on 443 and ssh on 22 are two different endpoints; each is tried once.
    assert sorted(a for a, _ in calls) == [("example.org", 22), ("example.org", 443)]
    assert {t for _, t in calls} == {3}
    assert all(r.state == preflight.WARNING for r in results)
    assert all("pass --no-remote-probe to skip them" in r.says for r in results)


def _remotes_named(tmp_path, url, name):
    return make_repo(tmp_path, {"a.txt": "x\n"}, remote=url, name=name)


def test_github_adds_the_api_host_and_a_reachable_host_is_ok(monkeypatch, tmp_path):
    repos = _remotes(tmp_path, ["git@github.com:acme/demo.git"])
    seen = []

    class Sock:
        def close(self):
            pass

    monkeypatch.setattr(
        socket, "create_connection", lambda address, timeout=None: seen.append(address) or Sock()
    )
    results = preflight.check_network(repos, True)
    assert sorted(seen) == [("api.github.com", 443), ("github.com", 22)]
    assert [r.state for r in results] == [preflight.OK, preflight.OK]


def test_local_and_missing_origins_are_not_probed(monkeypatch, tmp_path):
    repos = _remotes(tmp_path, [None, str(tmp_path / "elsewhere.git")])

    def never(*a, **k):
        raise AssertionError("no connection expected")

    monkeypatch.setattr(socket, "create_connection", never)
    assert preflight.check_network(repos, True) == []


def test_no_network_check_with_no_remote_probe(monkeypatch, tmp_path):
    repos = _remotes(tmp_path, ["https://example.org/a.git"])

    def never(*a, **k):
        raise AssertionError("the network was used")

    monkeypatch.setattr(socket, "create_connection", never)
    assert preflight.check_network(repos, False) == []
    seen = []
    monkeypatch.setattr(preflight, "check_network", lambda repos, probe: seen.append(probe) or [])
    results = preflight.run_checks(
        preflight.registry.PROVIDERS[0],
        None,
        repos,
        tmp_path / "o",
        model_check=False,
        remote_probe=False,
    )
    assert results and seen == [False]
    preflight.run_checks(
        preflight.registry.PROVIDERS[0], None, repos, tmp_path / "o", model_check=False
    )
    assert seen == [False, True]


def test_shallow_clone_warns_with_the_fix(tmp_path):
    source = make_repo(
        tmp_path,
        {"a.txt": "1\n"},
        commits=[
            {"msg": "one", "files": {"a.txt": "1\n"}},
            {"msg": "two", "files": {"a.txt": "2\n"}},
        ],
        name="source",
    )
    clone = tmp_path / "clone"
    subprocess.run(
        ["git", "clone", "-q", "--depth", "1", f"file://{source}", str(clone)], check=True
    )
    result = preflight.check_repo_shape(clone)
    assert result.state == preflight.WARNING
    assert "git fetch --unshallow" in result.fix
    assert "empty or low" in result.says
    assert preflight.check_repo_shape(source) is None


def test_lfs_pointers_and_unpopulated_submodules_warn(tmp_path):
    pointer = "version https://git-lfs.github.com/spec/v1\noid sha256:" + "0" * 64 + "\nsize 5\n"
    repo = make_repo(tmp_path, {"big.bin": pointer, ".gitattributes": "*.bin filter=lfs\n"})
    result = preflight.check_repo_shape(repo)
    assert result.state == preflight.WARNING and "git lfs pull" in result.fix

    plain = make_repo(
        tmp_path, {".gitattributes": "*.bin filter=lfs\n", "a.bin": "real bytes\n"}, name="plain"
    )
    assert preflight.check_repo_shape(plain) is None

    sub = make_repo(tmp_path, {"a.txt": "x\n"}, name="sub")
    host = make_repo(tmp_path, {"a.txt": "x\n"}, name="host")
    subprocess.run(
        [
            "git",
            "-C",
            str(host),
            "-c",
            "protocol.file.allow=always",
            "submodule",
            "add",
            "-q",
            str(sub),
            "lib",
        ],
        check=True,
    )
    subprocess.run(["git", "-C", str(host), "commit", "-qm", "sub"], check=True)
    shutil.rmtree(host / "lib")
    (host / "lib").mkdir()
    shape = preflight.check_repo_shape(host)
    assert shape.state == preflight.WARNING and "git submodule update --init" in shape.fix


def test_warnings_never_block():
    every = [
        preflight.Result("Disk space", preflight.WARNING, "low", "free some"),
        preflight.Result("Memory", preflight.WARNING, "low", "close programs"),
        preflight.Result("Network x", preflight.WARNING, "no", "--no-remote-probe"),
        preflight.Result("Repository r", preflight.WARNING, "shallow", "git fetch --unshallow"),
    ]
    assert preflight.passed(every)


@pytest.mark.parametrize("name", ["check_memory", "check_disk", "check_network", "check_tools"])
def test_a_warning_check_that_raises_is_skipped_not_fatal(monkeypatch, tmp_path, name):
    repos = _remotes(tmp_path, ["https://example.org/a.git"])

    def boom(*args, **kwargs):
        raise KeyError("/home/client/secret.py")

    monkeypatch.setattr(preflight, name, boom)
    results = preflight.run_checks(
        preflight.registry.PROVIDERS[0], None, repos, tmp_path / "o", model_check=False
    )
    skipped = [r for r in results if r.state == preflight.SKIPPED and "(KeyError)" in r.says]
    assert len(skipped) == 1
    assert "secret" not in skipped[0].says
    assert any(r.name == preflight.OUTPUT for r in results)


def test_a_shape_check_that_raises_is_skipped_for_that_repository(monkeypatch, tmp_path):
    repos = _remotes(tmp_path, ["https://example.org/a.git"])

    def boom(repo):
        raise ValueError("x")

    monkeypatch.setattr(preflight, "check_repo_shape", boom)
    results = preflight.run_checks(
        preflight.registry.PROVIDERS[0], None, repos, tmp_path / "o", model_check=False
    )
    assert [r for r in results if "(ValueError)" in r.says]
