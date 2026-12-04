"""The notes channel: one place for the readers' problems, never free text."""

from __future__ import annotations

import re
import threading
from pathlib import Path

import pytest

from hazina_scan import env, notes, orchestrator

PKG = Path(orchestrator.__file__).parent


def test_repeated_notes_are_counted_once():
    with notes.collecting() as c:
        for _ in range(3):
            notes.add("sourcing.blame_failed")
    (note,) = c.items()
    assert (note.code, note.count, note.level) == ("sourcing.blame_failed", 3, notes.PROBLEM)


def test_kinds_are_kept_apart():
    with notes.collecting() as c:
        notes.add("extended.reader_failed", kind="ValueError")
        notes.add("extended.reader_failed", kind="OSError")
    assert sorted(n.kind for n in c.items()) == ["OSError", "ValueError"]


def test_unknown_code_is_refused():
    with pytest.raises(KeyError):
        notes.add("sourcing.no_such_code")


def test_no_collector_prints_the_sentence(capsys):
    notes.add("extended.reader_failed", kind="ValueError")
    err = capsys.readouterr().err
    assert (
        err
        == "extended: "
        + notes.SENTENCES["extended.reader_failed"][1].format(kind="ValueError")
        + "\n"
    )


def test_reader_threads_report_into_the_collector(repo_builder, monkeypatch, capsys):
    repo = repo_builder(
        {"src/app.py": "a = 1\n"},
        commits=[
            {
                "msg": "one",
                "files": {},
                "name": "A",
                "email": "a@e.x",
                "date": "2024-01-15T10:00:00",
            },
            {
                "msg": "two",
                "files": {"src/app.py": "a = 1\nb = 2\n"},
                "name": "A",
                "email": "a@e.x",
                "date": "2024-02-15T10:00:00",
            },
        ],
    )
    real = env.run_git

    def fail_blame(repo_, *args, **kw):
        return "" if args and args[0] == "blame" else real(repo_, *args, **kw)

    monkeypatch.setattr(env, "run_git", fail_blame)
    c = notes.Collector()
    orchestrator.measure(repo, notes_out=c)
    codes = {n.code for n in c.items()}
    assert codes & {"sourcing.blame_failed", "sourcing.blame_incomplete"}
    err = capsys.readouterr().err
    assert "gave nothing" not in err and "sourcing:" not in err


def test_two_measures_keep_their_notes_apart(repo_builder, monkeypatch):
    repo = repo_builder({"src/app.py": "a = 1\n"})
    gate = threading.Event()
    late: list[threading.Thread] = []
    real = orchestrator.extended.from_history

    def note_late(*args, **kw):
        import contextvars

        def later():
            gate.wait(10)
            notes.add("objects.stopped")

        t = threading.Thread(target=contextvars.copy_context().run, args=(later,))
        t.start()
        late.append(t)
        return real(*args, **kw)

    first, second = notes.Collector(), notes.Collector()
    monkeypatch.setattr(orchestrator.extended, "from_history", note_late)
    orchestrator.measure(repo, notes_out=first)
    monkeypatch.setattr(orchestrator.extended, "from_history", real)
    orchestrator.measure(repo, notes_out=second)
    gate.set()
    for t in late:
        t.join()
    assert any(n.code == "objects.stopped" for n in first.items())
    assert not any(n.code == "objects.stopped" for n in second.items())


def test_every_stderr_write_in_the_readers_is_gone():
    for name in ("authenticity.py", "sourcing.py", "objects.py", "extended.py"):
        source = (PKG / name).read_text()
        assert "sys.stderr.write" not in source, name
        assert not re.search(r"file\s*=\s*sys\.stderr", source), name


def test_sentences_hold_only_count_and_kind():
    for code, (level, text) in notes.SENTENCES.items():
        assert level in (notes.PROBLEM, notes.INFO)
        assert set(re.findall(r"\{(\w*)\}", text)) <= {"count", "kind"}, code


def test_clean_repositories_raise_no_problem_notes(repo_builder):
    repo = repo_builder({"src/app.py": "a = 1\nb = 2\n"})
    c = notes.Collector()
    orchestrator.measure(repo, notes_out=c)
    assert [n for n in c.items() if n.level == notes.PROBLEM] == []


def test_a_repository_with_two_commits_and_no_merges_raises_no_problem_notes(repo_builder):
    repo = repo_builder(
        {"src/app.py": "a = 1\n"},
        commits=[
            {
                "msg": "one",
                "files": {},
                "name": "A",
                "email": "a@e.x",
                "date": "2024-01-15T10:00:00",
            },
            {
                "msg": "two",
                "files": {"src/app.py": "a = 1\nb = 2\n"},
                "name": "A",
                "email": "a@e.x",
                "date": "2024-02-15T10:00:00",
            },
        ],
    )
    c = notes.Collector()
    orchestrator.measure(repo, notes_out=c)
    assert [n for n in c.items() if n.level == notes.PROBLEM] == []
