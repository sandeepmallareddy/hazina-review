"""What a run left empty, and why: the list, the build's reason, and what is shown and logged."""

import re

import pytest

from hazina_review import support
from hazina_scan import notes, orchestrator
from tests.test_review_run import (  # noqa: F401 -- the fixture  # noqa: F401
    PROVIDER,
    _builds_nothing_unless_asked,
    _provider_checks_pass,
    _review,
    ready,
)


def _measurement(**blocks):
    return {"git": {}, "ext_signals": {}, **blocks}


def _pr(reason):
    return _measurement(
        git={"pull_requests": {"available": False, "reason": reason, "total": None}}
    )


def _problem(code, **kw):
    collector = notes.Collector()
    collector.add(code, **kw)
    return collector.items()


def test_refused_pr_count_is_listed():
    found = support.empties(_pr("ls_remote_refused"), [], {"build_level": "none"})
    pr = [e for e in found if e.what == "pull-request counts"]
    assert len(pr) == 1
    assert "login" in pr[0].why and "refused" in pr[0].why
    assert pr[0].chosen is False


def test_flagged_off_is_chosen():
    found = support.empties(_pr("disabled_by_flag"), [], {"build_level": "none"})
    assert [e.chosen for e in found if e.what == "pull-request counts"] == [True]


def test_build_level_none_is_chosen_and_a_present_one_is_not():
    found = support.empties(_measurement(), [], {"build_level": "none"})
    assert [e.chosen for e in found if e.what == "build check"] == [True]
    assert not [e for e in support.empties(_measurement(), [], {"build_level": "full"})]


def test_problem_notes_are_listed_and_info_notes_are_not():
    found = notes.Collector()
    found.add("sourcing.blame_failed")
    found.add("authenticity.sampled", count=3)
    listed = support.empties(_measurement(), found.items(), {"build_level": "full"})
    assert len(listed) == 1 and "blame" in listed[0].why


def test_incomplete_line_ages_are_listed_once_beside_their_note():
    measured = _measurement(ext_signals={"sourcing": {"loc_age_complete": False}})
    found = _problem("sourcing.blame_incomplete")
    listed = support.empties(measured, found, {"build_level": "full"})
    assert [e.what for e in listed] == ["line ages"]


def _build_block(**changes):
    return {
        "ok": True,
        "timed_out": False,
        "build_ok": None,
        "build_attempted": True,
        "failure_class": "ENVIRONMENT",
        "toolchain": "python-venv",
        **changes,
    }


def test_build_names_the_missing_toolchain():
    how, words = support.build_outcome(_build_block())
    assert how == support.INCOMPLETE
    assert "python-venv" in words and words.startswith("this machine could not build it")
    listed = support.empties(
        _measurement(ext_signals={"build": _build_block()}), [], {"build_level": "full"}
    )
    assert any("python-venv" in e.why for e in listed if e.what == "build check")


def test_a_toolchain_that_is_not_a_plain_token_is_never_repeated():
    how, words = support.build_outcome(_build_block(toolchain="x\n/home/me/secret"))
    assert words == "this machine could not build it"


def test_build_without_a_class_keeps_the_plain_words():
    assert support.build_outcome(_build_block(failure_class=None, toolchain=None))[1] == (
        "this machine could not build it"
    )


# --- the run: log and screen -----------------------------------------------------------------


@pytest.fixture
def faked(monkeypatch):
    """`measure` as it is, then given the notes and fields a test wants to see reported."""
    state = {"codes": [], "pr": None}
    real = orchestrator.measure

    def fake(repo, *, notes_out=None, **options):
        row, measurement = real(repo, notes_out=notes_out, **options)
        for code in state["codes"]:
            notes_out.add(code)
        if state["pr"]:
            measurement["git"]["pull_requests"]["reason"] = state["pr"]
            measurement["git"]["pull_requests"]["available"] = False
        return row, measurement

    monkeypatch.setattr(orchestrator, "measure", fake)
    return state


def _log(out):
    return (out / support.LOG_NAME).read_text()


def test_flagged_off_is_chosen_and_never_on_screen(ready, faked, tmp_path, py_repo, capsys):  # noqa: F811
    out = tmp_path / "out"
    _review(py_repo, out, no_remote_probe=True)
    screen = capsys.readouterr()
    assert "left empty by your choice: pull-request counts" in _log(out)
    assert "pull-request counts" not in screen.out + screen.err


SEVEN = [
    "sourcing.blame_failed",
    "sourcing.git_failed",
    "sourcing.lines_incomplete",
    "sourcing.too_many_commits",
    "authenticity.git_failed",
    "authenticity.files_out_of_time",
    "objects.stopped",
]


def test_screen_shows_five_then_points_to_the_log(ready, faked, tmp_path, py_repo, capsys):  # noqa: F811
    faked["codes"] = SEVEN
    out = tmp_path / "out"
    _review(py_repo, out)
    err = capsys.readouterr().err
    shown = [line for line in err.splitlines() if "left empty" in line]
    assert len(shown) == 5
    assert "the rest are in hazina-review-log.txt" in err
    assert len(re.findall(r"left empty: ", _log(out))) >= 7


def test_a_note_with_info_level_goes_to_the_log_as_a_note(ready, faked, tmp_path, py_repo):  # noqa: F811
    faked["codes"] = ["authenticity.sampled"]
    out = tmp_path / "out"
    _review(py_repo, out)
    assert re.search(r": note: There are 1 source files", _log(out))


def test_empty_lines_hold_no_paths(ready, faked, tmp_path, py_repo, capsys):  # noqa: F811
    faked["codes"] = SEVEN
    faked["pr"] = "ls_remote_refused"
    out = tmp_path / "out"
    _review(py_repo, out)
    err = capsys.readouterr().err
    lines = [
        line
        for line in (_log(out) + "\n" + err).splitlines()
        if "left empty" in line or ": note: " in line
    ]
    assert lines
    names = [str(py_repo), str(tmp_path), *(p.name for p in py_repo.iterdir() if p.name != ".git")]
    for line in lines:
        assert not any(name in line for name in names), line


@pytest.mark.parametrize("reason", ["no_remote", "no_pr_refs_published"])
def test_pr_causes_nobody_can_act_on_are_quiet(reason):
    (found,) = support.empties(_pr(reason), [], {"build_level": "full"})
    assert found.quiet and not found.chosen and found.why


def test_a_refused_remote_is_not_quiet():
    (found,) = support.empties(_pr("ls_remote_refused"), [], {"build_level": "full"})
    assert not found.quiet


def test_a_host_that_is_not_github_is_quiet_in_the_public_check():
    measurement = _measurement(ext_signals={"extended": {"public_probe_reason": "not_github"}})
    (found,) = support.empties(measurement, [], {"build_level": "full"})
    assert found.quiet and found.what == "public-copy check"


def test_a_repository_with_no_remote_is_logged_but_not_shown(
    ready,  # noqa: F811
    faked,
    tmp_path,
    py_repo,
    capsys,
):
    faked["pr"] = "no_remote"
    out = tmp_path / "out"
    _review(py_repo, out)
    screen = capsys.readouterr()
    assert "pull-request counts" not in screen.out + screen.err
    assert "left empty: pull-request counts (the repository has no remote)" in _log(out)


def _values(field):
    from hazina_scan import schema

    return set(schema._EXTENDED.fields[field].vocabulary)


def test_every_reason_the_measurement_can_give_has_a_plain_sentence():
    for field, said in (
        ("objects_reason", support._OBJECTS_WHY),
        ("vuln_audit_reason", support._VULN_WHY),
        ("public_probe_reason", support._PUBLIC_WHY),
    ):
        missing = _values(field) - set(said) - {"disabled_by_flag"}
        assert not missing, (field, missing)


def test_the_new_reasons_read_plainly_and_show_no_raw_code():
    for reason, field in (
        ("unsupported_lockfile", "vuln_audit_reason"),
        ("rate_limited", "public_probe_reason"),
    ):
        found = support.empties({"ext_signals": {"extended": {field: reason}}}, [], {})
        sentence = " ".join(e.why for e in found)
        assert reason not in sentence and sentence.strip()


def test_a_capped_scan_is_information_and_leaves_nothing_empty():
    assert notes.SENTENCES["objects.scan_capped"][0] == notes.INFO
    with notes.collecting() as collected:
        notes.add("objects.scan_capped", 2)
    assert support.empties({}, collected.items(), {"build_level": "full"}) == []
