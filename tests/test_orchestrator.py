import csv
import json
import re
import time
from pathlib import Path

import pytest

from hazina_scan import orchestrator as orc
from hazina_scan.build import discover, ecosystems

# The build lane is exercised here through the same made-up ecosystems `tests/test_build_probe`
# uses, so a measurement that installs and tests a project can be run on a machine with no
# toolchain on it at all. Each fixture project's manifest is a small JSON document naming one
# of that module's stand-in scripts per phase.
from tests.conftest import PY_FILES
from tests.test_build_probe import FAKE, MANIFEST, _planner


@pytest.fixture
def fake_ecosystems(monkeypatch):
    """Teach discovery and the planner registry about the ecosystems used in this file.

    Deliberately narrower than the namesake in `tests/test_build_probe`: that one also keeps
    the per-project evidence on the block so its assertions can read the phase records, and
    the evidence is exactly what `collect()` drops before anybody sees it. Keeping it here
    would put an undeclared key through the write boundary and stop the run.
    """
    monkeypatch.setattr(
        discover,
        "_MARKERS",
        discover._MARKERS + tuple((eco, (MANIFEST[eco],)) for eco in FAKE),
    )
    for eco in FAKE:
        monkeypatch.setitem(ecosystems.PLANNERS, eco, _planner)


def test_repo_full_name_parsing(monkeypatch):
    cases = {
        "git@github.com:acme/demo.git": "acme/demo",
        "https://gitlab.com/group/sub/name.git": "group/sub/name",
        "file:///home/x/repo": None,
        "/srv/repo": None,
        "C:/src/repo": None,
        "ssh://git@host/a/b": "a/b",
        "": None,
    }
    for url, want in cases.items():
        monkeypatch.setattr(orc, "_remote_url", lambda repo, u=url: u)
        assert orc.repo_full_name(None) == want, url


def test_digest_is_stable_and_ignores_location(repo_builder, tmp_path):
    a = repo_builder({"a.py": "x\n"}, name="a")
    b = repo_builder({"a.py": "x\n"}, name="b")
    assert orc.repo_digest(a) == orc.repo_digest(b) and len(orc.repo_digest(a)) == 64


def test_deadline_slices_what_is_left():
    d = orc.Deadline(100)
    assert d.total == 100
    assert 0 < d.remaining() <= 100 and d.elapsed() >= 0
    assert d.slice(10) == 10  # its own ceiling binds
    assert d.slice(1000, reserve=40) in (59, 60)  # what is left, minus the reserve
    assert orc.Deadline(0).slice(10) == 0


def test_row_status_is_measured_without_a_build():
    assert orc.row_status(None) == ("measured", None)
    assert orc.row_status({"ok": True}) == ("measured", None)
    assert orc.row_status({"ok": False}) == ("partial", "lanes_unavailable")
    assert orc.row_status({"timed_out": True}) == ("partial", "lanes_timed_out")
    assert orc.row_status({"build_skipped": True}) == ("partial", "lanes_timed_out")


def test_a_level_nobody_declared_is_refused(py_repo):
    with pytest.raises(ValueError):
        orc.measure(py_repo, build_level="everything")


# --------------------------------------------------------------------------
# The build lane, driven by projects in an ecosystem that does not exist
# --------------------------------------------------------------------------


def _buildable(repo_builder, spec: dict, name: str = "repo"):
    """A one-commit repository holding one project the fake planner knows how to run."""
    return repo_builder({MANIFEST[FAKE[0]]: json.dumps(spec), "source.txt": "x" * 32}, name=name)


def test_a_discover_level_run_fills_in_the_build_block(fake_ecosystems, repo_builder):
    repo = _buildable(repo_builder, {"install": "ok", "build": "ok", "discover": "collect3"})
    row, measurement = orc.measure(repo, build_level="discover", timeout_build=30, build_budget=120)

    block = measurement["ext_signals"]["build"]
    assert block is not None
    assert block["probe"] == "build"
    assert block["build_level"] == "discover"
    assert block["build_level_requested"] == "discover"
    assert block["build_ok"] is True
    assert block["install_ok"] is True
    assert block["tests_discovered"] is True
    assert block["discover_runnability"] == 3
    # The row carries the same two verdicts, and the suite one is absent at this level.
    assert row["build_ok"] is True
    assert row["testable_at_head"] is None
    assert row["status"] == "measured"


def test_the_build_lane_has_the_tree_to_itself(fake_ecosystems, repo_builder):
    """The exclusivity rule, read off the recorded spans rather than off the control flow."""
    repo = _buildable(repo_builder, {"install": "ok", "discover": "collect3"})
    clock = orc.LaneClock()
    orc.measure(repo, build_level="discover", clock=clock, timeout_build=30, build_budget=120)

    assert clock.seconds("build") is not None  # the lane really ran
    assert clock.overlaps("build") == []
    # And the readers still overlapped each other, so the emptiness above is not an artefact
    # of everything having been serialised.
    assert clock.overlaps("tree") != []


def test_a_probe_the_clock_never_reached_makes_the_row_partial(fake_ecosystems, repo_builder):
    repo = _buildable(repo_builder, {"install": "ok"})
    # Under the smallest phase a probe will start, so however fast the readers are there is
    # nothing left to start one with.
    budget = orc.build_probe.MIN_PHASE_SECONDS - 1
    row, measurement = orc.measure(repo, build_level="discover", deadline=orc.Deadline(budget))
    # Nothing is left for the lane that executes, so it is recorded as skipped rather than
    # run: every runnability field is null and the row says the run has a hole in it.
    block = measurement["ext_signals"]["build"]
    assert block["build_skipped"] is True
    # The stub carries no measurement at all rather than a false one, so there is no
    # `build_ok` on the block to read and the row's column is null.
    assert "build_ok" not in block
    assert "seconds left" in block["note"]
    assert row["build_ok"] is None
    assert (row["status"], row["skip_reason"]) == ("partial", "lanes_timed_out")


def test_a_full_attempt_that_runs_out_is_finished_at_the_cheaper_level(
    fake_ecosystems, repo_builder, capsys
):
    """The fallback. The suite cannot finish, so the measurement is completed at `discover`
    and both levels are recorded -- the one that ran and the one that was asked for.

    TWO roots, not one. The fallback fires only when the check's own clock stopped it, and
    what proves that is a root the clock never reached; a single root that merely hangs uses
    up the allowance without ever leaving one unvisited.
    """
    repo = _buildable(repo_builder, {"install": "hang"})
    second = repo / "part2"
    second.mkdir()
    (second / MANIFEST[FAKE[1]]).write_text(json.dumps({"install": "hang"}))
    (second / "source.txt").write_text("x" * 32)
    started = time.monotonic()
    row, measurement = orc.measure(
        repo,
        build_level="full",
        build_budget=36,
        full_attempt_seconds=16,
        timeout_build=900,
        deadline=orc.Deadline(300),
    )
    elapsed = time.monotonic() - started

    block = measurement["ext_signals"]["build"]
    assert block["build_level"] == "discover"
    assert block["build_level_requested"] == "full"
    assert "discover level" in block["build_level_fallback_reason"]
    assert block["run_budget_exhausted"] is True
    assert row["build_ok"] is None
    # Both calls together stayed inside the reserve they were given.
    assert elapsed < 36 + 25, f"the two attempts overran the build reserve: {elapsed:.1f}s"
    assert "ran at level discover (asked for full)" in capsys.readouterr().err


def test_a_twenty_second_budget_stops_the_run_and_reports_nulls(fake_ecosystems, repo_builder):
    """The budget is enforced, not recorded. Nothing here can finish, so the only thing that
    can end the run is the clock -- and what it did not reach is null with a reason."""
    repo = _buildable(repo_builder, {"install": "hang"})
    started = time.monotonic()
    row, measurement = orc.measure(repo, build_level="full", deadline=orc.Deadline(20))
    elapsed = time.monotonic() - started

    assert elapsed < 35, f"the run overran its budget by {elapsed - 20:.1f}s"
    block = measurement["ext_signals"]["build"]
    assert block["build_ok"] is None
    assert block["observed_runnability"] is None
    assert block["observed_runnability_reason"]
    assert block["timed_out"] is True
    assert row["build_ok"] is None and row["testable_at_head"] is None
    assert (row["status"], row["skip_reason"]) == ("partial", "lanes_timed_out")


def test_measure_writes_three_files(py_repo, tmp_path):
    row, measurement = orc.measure(py_repo)
    written = orc.write_outputs(tmp_path / "out", row, measurement)
    assert sorted(p.name for p in written) == [
        "codebase_repos.csv",
        "codebase_repos.json",
        "measurement.json",
    ]
    assert row["status"] == "measured" and row["real_repo_name"] == "acme/demo"
    assert measurement["real_repo_name"] == "acme/demo"
    assert "material" not in measurement and measurement["ext_signals"]["build"] is None
    assert list(row) == orc.CSV_COLUMNS
    text = (tmp_path / "out" / "measurement.json").read_text()
    assert "src/" not in text and "dev1@example.com" not in text
    # The row is the same document, written twice.
    assert json.loads((tmp_path / "out" / "codebase_repos.json").read_text()) == row


def test_csv_cells_carry_the_row(py_repo, tmp_path):
    """The CSV is the spelling most readers actually load, so its cells are pinned.

    A null must arrive as an empty cell -- never the text `None`, which reads as a value,
    and never `0`, which reads as a measurement of none.
    """
    row, measurement = orc.measure(py_repo)
    orc.write_outputs(tmp_path / "out", row, measurement)
    path = tmp_path / "out" / "codebase_repos.csv"

    with path.open(newline="", encoding="utf-8") as f:
        reader = csv.DictReader(f)
        assert reader.fieldnames == orc.CSV_COLUMNS
        rows = list(reader)
    assert len(rows) == 1
    cells = rows[0]

    # null -> empty, and nothing anywhere spells a null as a word or as a zero.
    assert row["zip_bytes"] is None and cells["zip_bytes"] == ""
    assert "None" not in path.read_text(encoding="utf-8")

    # booleans are lower-case words, not Python's capitalised ones.
    assert isinstance(row["ci_present"], bool)
    assert cells["ci_present"] == ("true" if row["ci_present"] else "false")

    # containers are compact, key-sorted JSON that reads back as what the row holds.
    assert json.loads(cells["commits_by_month"]) == row["commits_by_month"]
    assert json.loads(cells["languages"]) == row["languages"]
    assert cells["languages"] == json.dumps(row["languages"], sort_keys=True, separators=(",", ":"))
    # and a plain number is its own digits.
    assert cells["loc"] == str(row["loc"])


def test_build_probe_never_overlaps_readers(py_repo):
    clock = orc.LaneClock()
    orc.measure(py_repo, clock=clock)
    assert clock.overlaps("build") == []
    assert clock.seconds("tree") is not None
    assert "lane wall clock" in clock.table() and "lane wall clock" in clock.note()
    # Every reader ran at the same time as at least one other, which is the whole point.
    assert clock.overlaps("tree") != []
    # Classification reads the tree lane's output, so it waits for it.
    assert "classify" not in clock.overlaps("tree")


def test_a_labelled_clock_names_the_repository_on_every_line(capsys):
    """Several repositories measured at once share one stderr, so the lane lines have to
    say WHICH repository they are about or they are noise."""
    clock = orc.LaneClock(label="api")
    with clock.lane("tree"):
        pass
    err = capsys.readouterr().err.splitlines()
    assert err == ["api: [lane] tree started", err[1]]
    assert err[1].startswith("api: [lane] tree finished after ")


def test_an_unlabelled_clock_prints_exactly_as_before(capsys):
    clock = orc.LaneClock()
    with clock.lane("tree"):
        pass
    err = capsys.readouterr().err.splitlines()
    assert err[0] == "[lane] tree started"
    assert err[1].startswith("[lane] tree finished after ")


def test_a_labelled_heartbeat_names_the_repository_too(capsys):
    clock = orc.LaneClock(interval=1, label="api")
    with clock.lane("tree"):
        clock.start_heartbeat()
        deadline = time.monotonic() + 5
        while "[alive]" not in capsys.readouterr().err and time.monotonic() < deadline:
            time.sleep(0.1)
        clock.stop_heartbeat()
    # The pulse above was consumed by the poll, so run one more and read it whole.
    clock2 = orc.LaneClock(interval=1, label="api")
    with clock2.lane("tree"):
        clock2.start_heartbeat()
        time.sleep(1.4)
        clock2.stop_heartbeat()
    lines = capsys.readouterr().err.splitlines()
    alive = [line for line in lines if "[alive]" in line]
    assert alive and all(line.startswith("api: [alive] ") for line in alive)


def test_two_runs_over_an_unchanged_tree_agree_on_the_digest(py_repo):
    """The digest is what ties a measurement to a tree, so measuring must not disturb it.

    Running `measure` twice against a repository nobody touched in between has to produce
    the same `repo_digest`. It would not if the run wrote anything into the tree, which is
    why the CLI refuses an `--out` inside a measured repository.
    """
    first, first_measurement = orc.measure(py_repo, build_level="none")
    second, second_measurement = orc.measure(py_repo, build_level="none")
    assert first["repo_digest"] == second["repo_digest"]
    assert first_measurement["repo_digest"] == first["repo_digest"]
    assert first["fake_repo_name"] == second["fake_repo_name"]


def test_the_row_names_the_repository_from_its_remote(py_repo):
    row, measurement = orc.measure(py_repo)
    assert row["real_repo_name"] == "acme/demo" == measurement["real_repo_name"]
    # The handle is unchanged: the quality inbox checks its shape.
    assert re.fullmatch(r"repo-[0-9a-f]{12}", row["fake_repo_name"])


def test_the_row_falls_back_to_the_folder_name(repo_builder):
    repo = repo_builder(PY_FILES, name="my-repo")
    row, measurement = orc.measure(repo)
    assert row["real_repo_name"] == "my-repo"
    assert measurement["real_repo_name"] is None  # the measurement keeps no name


def test_the_csv_carries_the_name(py_repo, tmp_path):
    row, measurement = orc.measure(py_repo)
    orc.write_outputs(tmp_path / "out", row, measurement)
    with (tmp_path / "out" / "codebase_repos.csv").open(newline="", encoding="utf-8") as f:
        assert list(csv.DictReader(f))[0]["real_repo_name"] == "acme/demo"


def test_display_name_prefers_the_remote(tmp_path):
    assert orc.display_name(tmp_path / "x", "acme/shop") == "acme/shop"
    assert orc.display_name(tmp_path / "x", None) == "x"


@pytest.mark.parametrize(
    "folder", ["my repo with spaces", "r\u00e9pertoire-\u4e2d\u6587", "caf\u00e9"]
)
def test_a_folder_name_the_output_folder_carries_comes_through(repo_builder, folder):
    row, _ = orc.measure(repo_builder(PY_FILES, name=folder))
    assert row["real_repo_name"] == folder and row["status"] == "measured"


@pytest.mark.parametrize(
    "folder",
    [
        "AKIA" + "X" * 16 + "Y" * 20,
        "ghp_" + "a" * 36,
        "x" * 150,
        "bad\x07bell",
        "back\\slash",
    ],
)
def test_a_rejected_folder_name_gives_null_and_the_run_goes_on(repo_builder, tmp_path, folder):
    repo = repo_builder(PY_FILES, name=folder)
    row, measurement = orc.measure(repo)
    assert row["real_repo_name"] is None
    assert row["status"] == "measured"
    orc.write_outputs(tmp_path / "out", row, measurement)
    assert folder not in (tmp_path / "out" / "codebase_repos.json").read_text()


def test_the_row_name_rule_is_the_output_folder_rule(tmp_path):
    from hazina_scan import cli

    repos = [tmp_path / "a" / "My Repo"]
    assert cli.output_names(repos) == [orc.folder_name(repos[0])] == ["My Repo"]


def test_a_plain_folder_name_with_underscore_and_dots_is_kept(repo_builder):
    repo = repo_builder(PY_FILES, name="mtabe_app.main-2")
    row, _ = orc.measure(repo)
    assert row["real_repo_name"] == "mtabe_app.main-2"


def test_the_git_block_carries_the_pull_request_count(repo_builder, tmp_path):
    from tests.conftest import _git

    repo = repo_builder({"a.py": "x = 1\n"})
    bare = tmp_path / "remote.git"
    _git(tmp_path, "clone", "-q", "--bare", str(repo), str(bare))
    sha = _git(repo, "rev-parse", "HEAD").strip()
    for n in (1, 2, 3):
        _git(bare, "update-ref", f"refs/pull/{n}/head", sha)
    _git(repo, "remote", "add", "origin", str(bare))
    _row, measurement = orc.measure(repo, say=lambda _line: None)
    assert measurement["git"]["pull_requests"] == {
        "available": True,
        "reason": None,
        "host_style": "github",
        "total": 3,
    }


def test_no_remote_probe_makes_no_call_and_says_why(repo_builder, tmp_path, monkeypatch):
    from hazina_scan import git as gitstats

    def never(*_a, **_k):
        raise AssertionError("the probe ran")

    monkeypatch.setattr(gitstats, "count_pull_request_refs", never)
    repo = repo_builder({"a.py": "x = 1\n"}, remote=str(tmp_path / "nowhere.git"))
    _row, measurement = orc.measure(repo, say=lambda _line: None, no_remote_probe=True)
    assert measurement["git"]["pull_requests"] == {
        "available": False,
        "reason": "disabled_by_flag",
        "host_style": None,
        "total": None,
    }


def test_audit_runs_after_the_build_with_the_flag_and_a_capped_budget(py_repo, monkeypatch):
    seen = []

    def fake_audit(repo, build_raw, budget, enabled, runner=None):
        seen.append((build_raw.get("build_level"), budget, enabled))
        return {}

    monkeypatch.setattr(orc.build_audit, "run", fake_audit)
    orc.measure(py_repo, build_level="discover", timeout_build=30, build_budget=1000)
    orc.measure(py_repo, build_level="discover", no_remote_probe=True, build_budget=60)
    assert seen[0][0] == "discover" and seen[0][2] is True and seen[0][1] <= 120
    assert len(seen) == 2 and seen[1][2] is False


def test_audit_after_a_full_installed_build_gets_what_the_build_left(py_repo, monkeypatch):
    seen = []

    def slow_build(*args, **kwargs):
        time.sleep(1.2)
        return {"build_level": "full", "install_ok": True, "build_ok": True}

    monkeypatch.setattr(orc, "build_lane", slow_build)
    monkeypatch.setattr(
        orc.build_audit,
        "run",
        lambda repo, raw, budget, enabled, runner=None: seen.append((raw, budget)) or {},
    )
    orc.measure(py_repo, build_level="full", build_budget=100, no_remote_probe=False)
    raw, budget = seen[0]
    assert raw["install_ok"] is True and raw["build_level"] == "full"
    assert budget <= 100 - 1.2 and budget <= build_audit_cap()
    orc.measure(py_repo, build_level="full", build_budget=1000)
    assert seen[1][1] == build_audit_cap()


def build_audit_cap():
    return orc.build_audit.MAX_SECONDS


# --- the extended block ------------------------------------------------------------------

EXTENDED_FIELDS = {
    "loc_written_before_2022_12", "loc_written_before_2022_12_share", "root_commit_digests",
    "public_on_host", "fork_of_public", "public_probe_reason", "secret_findings_head",
    "secret_findings_history", "secret_blobs_history", "binary_blobs_history",
    "binary_bytes_history", "binary_bytes_head", "largest_blob_bytes", "objects_complete",
    "objects_reason", "ticket_ref_commit_count", "ticket_ref_commit_share", "has_client",
    "has_server", "has_infra", "app_layer_count", "license_present", "license_family",
    "copyleft_dependency_count", "strong_copyleft_dependency_count", "copyleft_conflict",
    "bus_factor", "top_author_commit_share", "vuln_audit_tool", "vuln_critical", "vuln_high",
    "vuln_total", "vuln_audit_reason",
}  # fmt: skip


def _extended(repo, **kwargs):
    kwargs.setdefault("no_remote_probe", True)
    return orc.measure(repo, say=lambda _line: None, **kwargs)[1]["ext_signals"]["extended"]


def test_the_extended_block_has_every_declared_field(py_repo):
    block = _extended(py_repo)
    assert set(block) == EXTENDED_FIELDS
    assert block["has_server"] is False and block["license_present"] is True
    assert block["objects_complete"] is True and block["secret_findings_history"] == 0
    assert block["public_probe_reason"] == "disabled_by_flag"
    assert block["vuln_audit_reason"] == "not_installed" and block["vuln_total"] is None
    assert len(block["root_commit_digests"]) == 1


def test_a_go_program_is_not_a_server_but_a_go_web_framework_is(repo_builder):
    repo = repo_builder({"go.mod": "module x\n", "main.go": "package main\n"})
    assert _extended(repo)["has_server"] is False
    gin = "module x\nrequire github.com/gin-gonic/gin v1.9.1\n"
    repo2 = repo_builder({"go.mod": gin, "main.go": "package main\n"}, name="two")
    assert _extended(repo2)["has_server"] is True


def test_an_exhausted_budget_gives_none_not_missing(py_repo):
    block = _extended(py_repo, deadline=orc.Deadline(0))
    assert set(block) == EXTENDED_FIELDS
    for field in (
        "secret_findings_history", "ticket_ref_commit_count", "bus_factor",
        "root_commit_digests", "loc_written_before_2022_12",
    ):  # fmt: skip
        assert block[field] is None, field


def test_a_reader_that_breaks_gives_none_and_the_run_goes_on(py_repo, monkeypatch):
    def boom(*_a, **_k):
        raise RuntimeError("reader fell over")

    monkeypatch.setattr(orc.objects, "collect", boom)
    monkeypatch.setattr(orc.extended, "from_history", boom)
    block = _extended(py_repo)
    assert block["secret_findings_head"] is None and block["objects_complete"] is False
    assert block["objects_reason"] == "git_failed" and block["bus_factor"] is None


def test_a_path_injected_into_any_extended_field_is_refused(py_repo, monkeypatch):
    from hazina_scan import redact, schema

    for field in ("root_commit_digests", "license_family", "objects_reason", "bus_factor"):
        real = orc.extended.from_history

        def tainted(repo, budget, field=field, real=real):
            out = real(repo, budget)
            out[field if field in out else "bus_factor"] = "/home/someone/project/src/app.py"
            return out

        monkeypatch.setattr(orc.extended, "from_history", tainted)
        if field in ("license_family", "objects_reason"):
            real_tree = orc.extended.from_tree
            monkeypatch.setattr(
                orc.extended,
                "from_tree",
                lambda repo, raw, f=field, rt=real_tree: {
                    **rt(repo, raw),
                    "license_family": "/home/x/y.py",
                },
            )
        with pytest.raises((schema.EmissionRefused, redact.LeakDetected)):
            _extended(py_repo)
        monkeypatch.undo()


def test_audit_none_maps_to_not_installed(py_repo):
    block = _extended(py_repo, build_level="none")
    assert block["vuln_audit_tool"] is None and block["vuln_audit_reason"] == "not_installed"


@pytest.mark.parametrize(
    "name",
    ["=x", "+cmd", "@SUM(1)", "-2+3", "a\u202eb", "a\u200bb", "a\x85b", "\ufeffab", "a\u2066b"],
)
def test_a_folder_name_that_could_be_a_formula_or_hide_text_is_left_out(tmp_path, name):
    assert orc.row_name(tmp_path / name, None) is None


@pytest.mark.parametrize("name", ["my project", "café", "mtabe_app.main-2"])
def test_an_ordinary_folder_name_is_kept_in_the_row(tmp_path, name):
    assert orc.row_name(tmp_path / name, None) == name


def test_public_status_makes_no_request_with_under_8_seconds_left(monkeypatch, tmp_path):
    def never(*_a, **_k):
        raise AssertionError("the request was made")

    monkeypatch.setattr(orc.extended, "public_status", never)
    out = orc._public_status(tmp_path, "acme/widget", True, orc.Deadline(5))
    assert out == {
        "public_on_host": None,
        "fork_of_public": None,
        "public_probe_reason": "unreachable",
    }


def test_public_status_asks_when_there_is_time(monkeypatch, tmp_path):
    monkeypatch.setattr(orc.extended, "public_status", lambda *_a: {"public_on_host": True})
    assert orc._public_status(tmp_path, "acme/widget", True, orc.Deadline(600)) == {
        "public_on_host": True
    }


def test_ext_signals_keep_the_documented_key_order(fake_ecosystems, repo_builder):
    repo = _buildable(repo_builder, {"install": "ok", "build": "ok", "discover": "collect3"})
    _, measurement = orc.measure(repo, build_level="discover", timeout_build=30, build_budget=120)
    assert list(measurement["ext_signals"]) == [
        "structure",
        "history",
        "build",
        "authenticity",
        "sourcing",
        "extended",
    ]


# --- the sentence a full run that stalled leaves behind -----------------------------------------


def _stalled_full_run(monkeypatch, *, probe_budget, deadline_seconds):
    """`build_lane` at the full level, the full attempt having run out of clock with nothing
    measured. Returns the block and the budget the discover retry was given, if it ran."""
    calls = []

    def collect(repo, level, budget_seconds, **kwargs):
        calls.append((level, budget_seconds))
        if level == "full":
            return {"run_budget_exhausted": True, "observed_runnability": None}
        return {"build_level": "discover"}

    monkeypatch.setattr(orc.build_probe, "collect", collect)
    block = orc.build_lane(
        Path("unused"),
        "full",
        probe_budget,
        timeout_build=30,
        max_projects=4,
        full_attempt_seconds=200,
        deadline=orc.Deadline(deadline_seconds),
        say=lambda _line: None,
    )
    retried = [seconds for level, seconds in calls if level == "discover"]
    return block, (retried[0] if retried else None)


def test_a_stalled_full_run_with_no_budget_left_says_so_in_the_fixed_words(monkeypatch):
    block, retried = _stalled_full_run(monkeypatch, probe_budget=1000, deadline_seconds=0)
    assert retried is None
    assert block["build_level_fallback_reason"] == (
        "the full run did not finish inside its 200 second share of the build budget, and too "
        "little of the budget remained to complete the measurement at the discover level; the "
        "executed indices are null with a reason, never a low band"
    )


def test_a_stalled_full_run_finished_at_discover_says_so_in_the_fixed_words(monkeypatch):
    block, left = _stalled_full_run(monkeypatch, probe_budget=1000, deadline_seconds=5000)
    assert left is not None
    assert block["build_level_fallback_reason"] == (
        "the full run did not finish inside its 200 second share of the build budget, so the "
        f"measurement was completed at the discover level with the {left} seconds that "
        "remained; dependencies, the build and test enumeration are executed facts, the suite "
        "was not run, and the full-level index is unscored with a reason rather than scored low"
    )
