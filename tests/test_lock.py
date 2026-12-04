"""One run at a time in an output folder, and the words for a progress file that cannot be read."""

import json
import os
import socket
import zipfile

import pytest

from hazina_review import cli, run, support
from tests.test_review_batch import PROVIDER, _Fake, _repos  # noqa: F401 -- fixtures
from tests.test_review_run import (  # noqa: F401 -- fixtures
    _builds_nothing_unless_asked,
    _provider_checks_pass,
    ready,
)

pytestmark = pytest.mark.usefixtures("ready")

DEAD_PID = 2**22 + 12345  # beyond the usual pid range: no such process


def _write_lock(out, pid, host=None):
    out.mkdir(parents=True, exist_ok=True)
    path = out / support.LOCK_NAME
    path.write_text(f"{pid}\n{host or socket.gethostname()}\n")
    return path


def test_second_run_refuses(monkeypatch, tmp_path, capsys):
    _Fake(monkeypatch)
    (repo,) = _repos(tmp_path, ("first",))
    out = tmp_path / "out"
    lock = _write_lock(out, os.getpid())  # a run that is alive: this one
    (out / support.PROGRESS_NAME).write_text("untouched")
    (out / support.LOG_NAME).write_text("untouched")
    assert cli.main([str(repo), "--out", str(out), "--no-build"]) == 2
    err = capsys.readouterr().err
    assert "another hazina-review run is using this folder" in err
    assert "If you are sure no other run is going, delete" in err
    assert "hazina-review.lock" in err
    # The first run's lock, progress and log are as they were.
    assert lock.read_text().startswith(f"{os.getpid()}\n")
    assert (out / support.PROGRESS_NAME).read_text() == "untouched"
    assert (out / support.LOG_NAME).read_text() == "untouched"


def test_stale_lock_is_taken_over_and_logged(monkeypatch, tmp_path):
    _Fake(monkeypatch)
    (repo,) = _repos(tmp_path, ("first",))
    out = tmp_path / "out"
    _write_lock(out, DEAD_PID)
    assert cli.main([str(repo), "--out", str(out), "--no-build"]) == 0
    log = (out / support.LOG_NAME).read_text()
    assert "took over a lock left by a run that stopped" in log
    assert str(DEAD_PID) not in log


def test_lock_removed_after_run(monkeypatch, tmp_path):
    _Fake(monkeypatch)
    (repo,) = _repos(tmp_path, ("first",))
    out = tmp_path / "out"
    assert cli.main([str(repo), "--out", str(out), "--no-build"]) == 0
    assert not (out / support.LOCK_NAME).exists()


def test_lock_removed_after_a_crash_and_ctrl_c(tmp_path):
    out = tmp_path / "out"
    with pytest.raises(KeyboardInterrupt), support.lock(out):
        assert (out / support.LOCK_NAME).is_file()
        raise KeyboardInterrupt
    assert not (out / support.LOCK_NAME).exists()


def test_lock_never_in_the_zip(monkeypatch, tmp_path):
    _Fake(monkeypatch)
    (repo,) = _repos(tmp_path, ("first",))
    out = tmp_path / "out"
    seen = []
    real = run.scan.write_zip

    def spying(*args, **kwargs):
        seen.append((out / support.LOCK_NAME).is_file())  # held while the zip is written
        return real(*args, **kwargs)

    monkeypatch.setattr(run.scan, "write_zip", spying)
    assert cli.main([str(repo), "--out", str(out), "--no-build"]) == 0
    assert seen == [True]
    with zipfile.ZipFile(out.parent / run.ZIP_NAME) as archive:
        assert not [n for n in archive.namelist() if support.LOCK_NAME in n]


def test_a_lock_from_another_host_is_kept(tmp_path):
    _write_lock(tmp_path / "out", DEAD_PID, host="some-other-computer")
    with pytest.raises(run.Refused), support.lock(tmp_path / "out"):
        pass


def test_a_failed_check_leaves_no_lock_and_no_folder(monkeypatch, tmp_path, capsys):
    (repo,) = _repos(tmp_path, ("first",))
    out = tmp_path / "out"
    monkeypatch.setattr(cli.preflight, "passed", lambda checked: False)
    assert cli.main([str(repo), "--out", str(out), "--no-build"]) == 2
    assert not out.exists()


def test_unreadable_progress_names_the_command(tmp_path):
    out = tmp_path / "out"
    out.mkdir()
    (out / support.PROGRESS_NAME).write_text("{not json")
    with pytest.raises(support.NoProgress) as refused:
        support.Progress.load(out)
    assert "hazina-review <the same repositories> --out <a new folder>" in str(refused.value)
    (out / support.PROGRESS_NAME).write_text(json.dumps({"options": {}}))
    with pytest.raises(support.NoProgress) as refused:
        support.Progress.load(out)
    assert "hazina-review <the same repositories> --out <a new folder>" in str(refused.value)


# --- an output folder that cannot be used is refused, never a crash ----------------------------


@pytest.mark.skipif(os.name == "nt" or os.geteuid() == 0, reason="needs file permissions")
def test_unwritable_out_is_refused_not_crashed(monkeypatch, tmp_path, capsys):
    (repo,) = _repos(tmp_path, ("first",))
    locked = tmp_path / "locked"
    locked.mkdir()
    locked.chmod(0o555)
    here = tmp_path / "cwd"
    here.mkdir()
    monkeypatch.chdir(here)
    try:
        for out in (locked, locked / "new"):
            assert cli.main([str(repo), "--out", str(out), "--no-build"]) == 2
        err = capsys.readouterr().err
        assert "Choose another directory with --out" in err
        assert list(here.iterdir()) == []  # no crash file in the current folder
    finally:
        locked.chmod(0o755)


@pytest.mark.skipif(os.name == "nt", reason="needs symbolic links")
def test_symlinked_out_is_refused_and_nothing_is_written(monkeypatch, tmp_path, capsys):
    (repo,) = _repos(tmp_path, ("first",))
    target = tmp_path / "target"
    target.mkdir()
    link = tmp_path / "link"
    link.symlink_to(target)
    assert cli.main([str(repo), "--out", str(link), "--no-build"]) == 2
    assert "symbolic link" in capsys.readouterr().err
    assert list(target.iterdir()) == []


def test_a_crash_outside_a_repository_hides_the_repository_path(monkeypatch, tmp_path, capsys):
    first, second = _repos(tmp_path, ("first", "second"))
    out = tmp_path / "out"
    elsewhere = tmp_path / "cwd"
    elsewhere.mkdir()
    monkeypatch.chdir(elsewhere)
    inside = second / "src" / "secret_client_file.py"

    def boom(*args, **kwargs):
        raise OSError(f"cannot read {inside}")

    monkeypatch.setattr(cli.preflight, "run_checks", boom)
    assert cli.main([str(first), str(second), "--out", str(out), "--no-build"]) == 3
    crash = (out / support.CRASH_NAME) if (out / support.CRASH_NAME).exists() else None
    text = "".join(
        p.read_text() for p in [*(out.glob("hazina-review-*.txt")), *tmp_path.glob("*crash*")]
    )
    assert "<repo>" in text and "secret_client_file" not in text
    assert crash is None or "secret_client_file" not in crash.read_text()
    assert "secret_client_file" not in capsys.readouterr().out
    assert list(elsewhere.iterdir()) == []  # the record is beside the results
