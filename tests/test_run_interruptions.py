"""During a run: a closed terminal or a stopped process, a computer that sleeps, a full disk,
too little memory, and a process the system killed. Each leaves a plain message, a log line
and a `--resume` that works."""

import errno
import json
import os
import signal
import subprocess
import sys
import textwrap
import threading
import time
import types

import pytest

from hazina_review import cli, run, support
from hazina_scan import orchestrator
from tests.test_review_batch import (  # noqa: F401 -- fixtures
    NAMES,
    PROVIDER,
    _Fake,
    _progress,
    _repos,
    _states,
)
from tests.test_review_run import (  # noqa: F401 -- fixtures
    _builds_nothing_unless_asked,
    _provider_checks_pass,
    ready,
)

pytestmark = pytest.mark.usefixtures("ready")


# --- SIGTERM and SIGHUP ------------------------------------------------------------------------

DRIVER = textwrap.dedent(
    """
    import sys, time
    from hazina_review import cli, preflight, run
    from hazina_scan import orchestrator

    flag = sys.argv[1]
    run.resolve = lambda provider: "/nowhere/provider"
    run.isolation_flags = lambda provider, executable: []
    passing = [preflight.Result(preflight.GIT, preflight.OK, "Fine.")]
    preflight.run_checks = lambda *a, **k: passing

    def slow(repo, **kwargs):
        open(flag, "w").close()
        time.sleep(60)

    orchestrator.measure = slow
    sys.exit(cli.main(sys.argv[2:]))
    """
)


@pytest.mark.skipif(sys.platform == "win32", reason="Windows has no SIGTERM to send")
@pytest.mark.parametrize("sent", ["SIGTERM", "SIGHUP"])
def test_a_signal_saves_progress_and_prints_resume(tmp_path, sent):
    (repo,) = _repos(tmp_path, ("first",))
    driver, flag, out = tmp_path / "driver.py", tmp_path / "started", tmp_path / "out"
    driver.write_text(DRIVER)
    child = subprocess.Popen(
        [sys.executable, str(driver), str(flag), str(repo), "--out", str(out), "--no-build"],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        deadline = time.monotonic() + 15
        while not flag.exists() and time.monotonic() < deadline:
            time.sleep(0.1)
        assert flag.exists(), "the child never reached its review"
        child.send_signal(getattr(signal, sent))
        stdout, stderr = child.communicate(timeout=15)
    finally:
        child.kill()
    shown = stdout + stderr
    assert f"hazina-review --resume {out}" in shown
    (record,) = _progress(out)["repos"]
    assert (record["state"], record["kind"]) == (support.INCOMPLETE, support.INTERRUPTED)
    log = (out / support.LOG_NAME).read_text()
    assert f"first: stopped by {sent}" in log


SESSION_DRIVER = textwrap.dedent(
    """
    import sys
    from hazina_review import cli, preflight, run
    from hazina_review.providers import ask

    pids = sys.argv[1]
    sleeper = (
        "import os, time\\n"
        f"open({pids!r}, 'a').write(str(os.getpid()) + chr(10))\\n"
        "time.sleep(120)"
    )
    run.resolve = ask.resolve = lambda provider: "/nowhere/provider"
    run.isolation_flags = ask.isolation_flags = lambda provider, executable: []
    ask.build_argv = lambda *a, **k: [sys.executable, "-c", sleeper]
    passing = [preflight.Result(preflight.GIT, preflight.OK, "Fine.")]
    preflight.run_checks = lambda *a, **k: passing
    sys.exit(cli.main(sys.argv[2:]))
    """
)


def _alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    return True


@pytest.mark.skipif(sys.platform == "win32", reason="Windows has no SIGTERM to send")
@pytest.mark.parametrize("sent", ["SIGTERM", "SIGINT"])
def test_a_signal_ends_a_running_model_session_and_saves_progress(tmp_path, sent):
    (repo,) = _repos(tmp_path, ("first",))
    driver, pids, out = tmp_path / "driver.py", tmp_path / "pids", tmp_path / "out"
    driver.write_text(SESSION_DRIVER)
    child = subprocess.Popen(
        [sys.executable, str(driver), str(pids), str(repo), "--out", str(out), "--no-build"],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    sessions: list[int] = []
    try:
        deadline = time.monotonic() + 20
        while time.monotonic() < deadline and len(sessions) < 2:
            time.sleep(0.1)
            if pids.exists():
                sessions = [int(line) for line in pids.read_text().split()]
        assert sessions, "no model session was started"
        child.send_signal(getattr(signal, sent))
        began = time.monotonic()
        stdout, stderr = child.communicate(timeout=15)
        assert time.monotonic() - began < 10
    finally:
        child.kill()
    deadline = time.monotonic() + 5
    while any(_alive(pid) for pid in sessions) and time.monotonic() < deadline:
        time.sleep(0.1)
    assert not any(_alive(pid) for pid in sessions)
    assert f"hazina-review --resume {out}" in stdout + stderr
    (record,) = _progress(out)["repos"]
    assert (record["state"], record["kind"]) == (support.INCOMPLETE, support.INTERRUPTED)
    log = (out / support.LOG_NAME).read_text()
    assert (f"stopped by {sent}" in log) if sent != "SIGINT" else ("stopped by" not in log)
    assert f"to carry on, run: hazina-review --resume {out}" in log
    if sent == "SIGINT":
        assert "Ctrl-C" in stdout + stderr


def test_a_signal_after_the_work_finished_keeps_the_result(monkeypatch, tmp_path, capsys):
    _Fake(monkeypatch)
    first, second = _repos(tmp_path, ("first", "second"))
    out = tmp_path / "o"
    real = run._log_repository
    sent = []

    def log_then_signal(log, record, result):
        if not sent:
            sent.append(1)
            os.kill(os.getpid(), signal.SIGTERM)  # while the finished repository is noted
        return real(log, record, result)

    monkeypatch.setattr(run, "_log_repository", log_then_signal)
    assert cli.main([str(first), str(second), "--out", str(out)]) == 2
    assert _states(out) == {"first": "done", "second": "not started"}
    assert all(r["started_count"] == 0 for r in _progress(out)["repos"])
    shown = capsys.readouterr().err
    assert f"hazina-review --resume {out}" in shown
    log = (out / support.LOG_NAME).read_text()
    assert "first: stopped by SIGTERM" in log
    # the next resume reviews only the second, and does not call the first killed
    assert cli.main(["--resume", str(out)]) == 0
    assert "possibly killed" not in (out / support.LOG_NAME).read_text()


def test_no_sighup_on_this_platform_is_fine(monkeypatch, tmp_path):
    monkeypatch.delattr(signal, "SIGHUP", raising=False)
    _Fake(monkeypatch)
    (repo,) = _repos(tmp_path, ("first",))
    assert cli.main([str(repo), "--out", str(tmp_path / "o")]) == 0


def test_handlers_are_put_back_after_the_run(monkeypatch, tmp_path):
    _Fake(monkeypatch)
    (repo,) = _repos(tmp_path, ("first",))
    before = signal.getsignal(signal.SIGTERM)
    cli.main([str(repo), "--out", str(tmp_path / "o")])
    assert signal.getsignal(signal.SIGTERM) is before


def test_a_run_off_the_main_thread_installs_no_handler(monkeypatch, tmp_path):
    _Fake(monkeypatch)
    (repo,) = _repos(tmp_path, ("first",))
    seen = []
    monkeypatch.setattr(signal, "signal", lambda *a: seen.append(a))
    codes = []
    thread = threading.Thread(
        target=lambda: codes.append(cli.main([str(repo), "--out", str(tmp_path / "o")]))
    )
    thread.start()
    thread.join()
    assert codes == [0] and seen == []


# --- a repository left `started` -----------------------------------------------------------------


def _edit_progress(out, **changes):
    path = out / support.PROGRESS_NAME
    document = json.loads(path.read_text())
    document["repos"][0].update(changes)
    path.write_text(json.dumps(document))


def test_a_repository_left_started_is_retried_once_then_skipped(monkeypatch, tmp_path, capsys):
    fake = _Fake(monkeypatch)
    first, second = _repos(tmp_path, ("first", "second"))
    out = tmp_path / "o"
    assert cli.main([str(first), str(second), "--out", str(out)]) == 0
    assert all(repo["started_count"] == 0 for repo in _progress(out)["repos"])

    # killed during its first try: one more try
    _edit_progress(out, state=support.STARTED, started_count=1, packed=False)
    fake.asked.clear()
    assert cli.main(["--resume", str(out)]) == 0
    assert fake.repos_asked() == ["first"]
    log = (out / support.LOG_NAME).read_text()
    assert "the last run stopped without finishing first, possibly killed by the system" in log

    # killed during the second try as well: skipped, and it says how to run it alone
    _edit_progress(out, state=support.STARTED, started_count=2, packed=False)
    fake.asked.clear()
    capsys.readouterr()
    cli.main(["--resume", str(out)])
    assert fake.asked == []
    assert _progress(out)["repos"][0]["state"] == support.INCOMPLETE
    assert _progress(out)["repos"][0]["kind"] == support.KILLED
    assert "--build discover" in capsys.readouterr().err


def test_the_state_is_saved_as_started_before_the_review(monkeypatch, tmp_path):
    _Fake(monkeypatch)
    (repo,) = _repos(tmp_path, ("first",))
    out = tmp_path / "o"
    seen = []
    real = orchestrator.measure

    def measure(repo_dir, **kwargs):
        (record,) = _progress(out)["repos"]
        seen.append((record["state"], record["started_count"]))
        return real(repo_dir, **kwargs)

    monkeypatch.setattr(orchestrator, "measure", measure)
    cli.main([str(repo), "--out", str(out)])
    assert seen == [(support.STARTED, 1)]


def test_old_progress_file_without_started_count_loads(monkeypatch, tmp_path):
    _Fake(monkeypatch)
    (repo,) = _repos(tmp_path, ("first",))
    out = tmp_path / "o"
    cli.main([str(repo), "--out", str(out)])
    path = out / support.PROGRESS_NAME
    document = json.loads(path.read_text())
    for item in document["repos"]:
        del item["started_count"]
    path.write_text(json.dumps(document))
    loaded = support.Progress.load(out)
    assert [r.started_count for r in loaded.repos] == [0]


# --- sleep ---------------------------------------------------------------------------------------


class _Lines:
    def __init__(self):
        self.lines = []

    def write(self, message):
        self.lines.append(message)


def test_sleep_gap_is_logged(monkeypatch):
    jumps = iter(range(0, 10**6, 1200))  # twenty minutes between any two readings
    monkeypatch.setattr(
        run, "time", types.SimpleNamespace(time=lambda: next(jumps), monotonic=time.monotonic)
    )
    log = _Lines()
    watch = run._Watch(
        "[1/1] first", 0.05, provider=PROVIDER, model="m", mine_n=1, log=log, folder="first"
    )
    with watch:
        deadline = time.monotonic() + 5
        while not log.lines and time.monotonic() < deadline:
            time.sleep(0.02)
    assert log.lines
    assert log.lines[0] == (
        "first: the computer seems to have slept for 20 min; "
        "timings for this repository include that"
    )


def test_a_short_gap_is_not_a_sleep(monkeypatch):
    log = _Lines()
    watch = run._Watch("x", 0.05, provider=PROVIDER, model="m", mine_n=1, log=log, folder="first")
    with watch:
        time.sleep(0.3)
    assert log.lines == []


# --- disk full and memory ------------------------------------------------------------------------


def _full(*args, **kwargs):
    raise OSError(errno.ENOSPC, "No space left on device")


def test_disk_full_says_free_space(monkeypatch, tmp_path, capsys):
    _Fake(monkeypatch)
    first, second = _repos(tmp_path, ("first", "second"))
    out = tmp_path / "o"
    monkeypatch.setattr(orchestrator, "measure", _full)
    assert cli.main([str(first), str(second), "--out", str(out)]) == 2
    err = capsys.readouterr().err
    assert "the disk is full" in err.lower()
    assert "free some space" in err.lower()
    assert f"hazina-review --resume {out}" in err
    # every other repository would meet the same disk, so the batch stops
    assert _states(out) == {"first": "incomplete", "second": "not started"}
    assert _progress(out)["repos"][0]["kind"] == support.DISK_FULL
    log = (out / support.LOG_NAME).read_text()
    assert "error: OSError" in log


def test_disk_full_writing_the_zip_says_free_space(monkeypatch, tmp_path, capsys):
    _Fake(monkeypatch)
    (repo,) = _repos(tmp_path, ("first",))
    monkeypatch.setattr(run.scan, "write_zip", _full)
    out = tmp_path / "o"
    assert cli.main([str(repo), "--out", str(out)]) == cli.EXIT_CRASH
    said = capsys.readouterr().out
    assert "disk is full" in said.lower() and "free some space" in said.lower()
    assert f"hazina-review --resume {out}" in said
    assert "fault in this tool" not in said
    assert "error: OSError" in (out / support.LOG_NAME).read_text()


def test_disk_full_while_the_log_is_written_does_not_crash_the_handler(
    monkeypatch, tmp_path, capsys
):
    _Fake(monkeypatch)
    (repo,) = _repos(tmp_path, ("first",))
    out = tmp_path / "o"

    def full_log(self, lines):
        raise OSError(errno.ENOSPC, "No space left on device")

    real = support.Log._append
    # the zip step is the last; from there on the log is full as well
    calls = {"zip": False}

    def zip_then_full(*args, **kwargs):
        calls["zip"] = True
        return _full()

    monkeypatch.setattr(run.scan, "write_zip", zip_then_full)

    def append(self, lines):
        if calls["zip"]:
            return full_log(self, lines)
        return real(self, lines)

    monkeypatch.setattr(support.Log, "_append", append)
    assert cli.main([str(repo), "--out", str(out)]) == cli.EXIT_CRASH
    said = capsys.readouterr().out
    assert "disk is full" in said.lower()


def test_memory_error_says_close_programs(monkeypatch, tmp_path, capsys):
    _Fake(monkeypatch)
    first, second = _repos(tmp_path, ("first", "second"))
    out = tmp_path / "o"
    real = orchestrator.measure

    def measure(repo_dir, **kwargs):
        if repo_dir.name == "first":
            raise MemoryError
        return real(repo_dir, **kwargs)

    monkeypatch.setattr(orchestrator, "measure", measure)
    assert cli.main([str(first), str(second), "--out", str(out)]) == 1
    err = capsys.readouterr().err
    assert "ran out of memory" in err
    assert "close other programs" in err.lower() and "--build discover" in err
    assert _states(out) == {"first": "incomplete", "second": "done"}
    assert _progress(out)["repos"][0]["kind"] == support.OUT_OF_MEMORY
    assert "error: MemoryError" in (out / support.LOG_NAME).read_text()


def test_a_failed_empties_list_keeps_the_finished_result(monkeypatch, tmp_path):
    _Fake(monkeypatch)
    first, second = _repos(tmp_path, ("first", "second"))
    out = tmp_path / "o"

    def broken(*args, **kwargs):
        raise KeyError("a/secret/file.py")

    monkeypatch.setattr(support, "empties", broken)
    assert cli.main([str(first), str(second), "--out", str(out)]) == 0
    assert _states(out) == {"first": "done", "second": "done"}
    assert all(r["started_count"] == 0 for r in _progress(out)["repos"])
    log = (out / support.LOG_NAME).read_text()
    assert "could not list what was left empty (KeyError)" in log
    assert "secret" not in log


def test_a_crash_after_the_review_does_not_leave_the_repository_started(monkeypatch, tmp_path):
    _Fake(monkeypatch)
    (repo,) = _repos(tmp_path, ("first",))
    out = tmp_path / "o"

    def boom(*args, **kwargs):
        raise RuntimeError("x")

    monkeypatch.setattr(run, "_settle", boom)
    assert cli.main([str(repo), "--out", str(out)]) == 3
    (record,) = _progress(out)["repos"]
    assert record["state"] != support.STARTED and record["started_count"] == 0


def test_a_signal_between_repositories_keeps_another_ones_earlier_kill(monkeypatch, tmp_path):
    _Fake(monkeypatch)
    first, second = _repos(tmp_path, ("first", "second"))
    out = tmp_path / "o"
    assert cli.main([str(first), str(second), "--out", str(out)]) == 0
    path = out / support.PROGRESS_NAME
    document = json.loads(path.read_text())
    document["repos"][0].update(state=support.INCOMPLETE, kind=support.ERROR, packed=False)
    document["repos"][1].update(state=support.STARTED, started_count=1, packed=False)
    path.write_text(json.dumps(document))
    real = run._tell

    def tell(label, message):
        if label.startswith("[2/2]") and message == "starting":
            raise KeyboardInterrupt  # between repositories: nothing is being reviewed
        return real(label, message)

    monkeypatch.setattr(run, "_tell", tell)
    cli.main(["--resume", str(out)])
    second_record = _progress(out)["repos"][1]
    assert (second_record["state"], second_record["started_count"]) == (support.STARTED, 1)
