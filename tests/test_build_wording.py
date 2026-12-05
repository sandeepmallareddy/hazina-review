"""The fixed sentences the build check writes into `ext_signals.build`, pinned word for word.

Each sentence here is the wording the owner chose on 2026-12-05, one sentence per case. A
reworded sentence is a change to what a client reads, so it has to be a deliberate edit to this
file as well.
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

from hazina_scan.build import discover, probe, runtime
from hazina_scan.build.ecosystems import dotnet, jvm, php, ruby, rust
from tests.test_build_probe import _project, fake_ecosystems  # noqa: F401
from tests.test_build_runtime import _shim, no_real_python  # noqa: F401

# --- the remediation notes -------------------------------------------------------------------


def test_the_environment_note_names_the_runner_and_the_toolchain():
    assert probe._remediation("ENVIRONMENT", "", "node") == (
        "trivial",
        "The failure was in the runner's environment rather than the repository "
        "(node toolchain unavailable or mismatched). Running on a host with the expected "
        "runtime is likely sufficient; the repository is not penalised.",
    )


def test_the_environment_note_says_unknown_without_a_toolchain():
    note = probe._remediation("ENVIRONMENT", "", None)[1]
    assert "(unknown toolchain unavailable or mismatched)" in note


def test_the_timeout_note():
    assert probe._remediation("TIMEOUT", "", "node") == (
        "unknown",
        "The build did not finish inside the time limit, so nothing can be concluded about "
        "whether it would have succeeded. Re-run with a longer --timeout-build to classify it.",
    )


def test_the_fallback_note_when_no_signature_matches():
    assert probe._remediation("REPO_INTRINSIC", "nothing recognisable", "node") == (
        "unknown",
        "The build failed but the cause did not match a known signature, so the work required "
        "cannot be estimated from the output alone. Manual inspection is needed.",
    )


@pytest.mark.parametrize(
    ("log", "effort", "note"),
    [
        (
            "npm ERR! code E401",
            "infeasible",
            "The build needs a private or internal artefact that cannot be obtained from "
            "outside the originating organisation; nothing in the repository alone will fix it.",
        ),
        (
            "ERROR: no matching distribution found for foo",
            "substantial",
            "One or more declared dependencies are no longer obtainable at the pinned version, "
            "so resolving this means finding replacements and adapting the code that uses them.",
        ),
        (
            "npm ERR! ERESOLVE unable to resolve",
            "moderate",
            "The dependency graph does not resolve as pinned; regenerating the lockfile or "
            "relaxing a small number of constraints is the likely fix.",
        ),
        (
            "error: compilation failed",
            "moderate",
            "The project does not compile as checked in, which points at either missing "
            "generated code or a toolchain version different from the one it was written "
            "against.",
        ),
        (
            "error: EBADENGINE",
            "trivial",
            "The declared runtime or an environment variable does not match what is present; "
            "pinning the expected version or supplying the variable should be sufficient.",
        ),
    ],
)
def test_each_remediation_signature_carries_its_fixed_note(log, effort, note):
    assert probe._remediation("REPO_INTRINSIC", log, "node") == (effort, note)


# --- why the index is null -------------------------------------------------------------------


def test_the_index_reasons():
    reason = probe._index_reason
    assert reason("discover", False, [], True) == (
        "the suite was not executed at this build level, so the index has no executed terms"
    )
    assert reason("full", True, [], True) == (
        "part of the probe was skipped when the run's time budget was spent"
    )
    assert reason("full", False, [], None) == (
        "the build verdict could not be established across the whole tree, so the index "
        "would sum terms that were never observed"
    )
    assert reason("full", False, ["runner"], True) == (
        "no suite executed, for a reason attributed to this runner rather than to the "
        "repository, so its executed terms are absent, not zero"
    )
    assert reason("full", False, [], True) == "the index has no executed terms"


# --- the tree-wide build verdict -------------------------------------------------------------


def _record(build: str = "passed", **extra) -> dict:
    record = {
        "required": True,
        "failure_class": "NONE",
        "attribution": "repository",
        "phases": [
            {"phase": "resolve", "status": "passed", "attribution": "repository"},
            {"phase": "build", "status": build, "attribution": "repository"},
            {"phase": "test", "status": "passed", "attribution": "repository"},
        ],
        "n_passed": 1,
        "n_failed": 0,
        "n_tests_collected": 1,
        "coverage_pct": None,
        "skipped_reason": None,
    }
    record.update(extra)
    return record


def _discovery(**extra) -> dict:
    found = {"no_manifest": False, "unreachable_ecosystems": [], "truncated": False}
    found.update(extra)
    return found


def _reason(records, **discovery_extra) -> str:
    return probe._aggregate(records, _discovery(**discovery_extra))["build_ok_reason"]


def test_the_build_verdict_reasons():
    assert _reason([], no_manifest=True) == (
        "no project root was discovered; nothing was attempted"
    )
    assert _reason([], unreachable_ecosystems=["go", "rust"]) == (
        "every discovered root was omitted by the scan: go, rust"
    )
    assert _reason([], unreachable_ecosystems=[]) == (
        "every discovered root was omitted by the scan: reason unrecorded"
    )
    assert _reason([_record(), _record()]) == "all 2 required projects built"
    assert _reason([_record()], unreachable_ecosystems=["go"]) == (
        "all 1 probed projects built, but the scan did not reach every declared project "
        "(go), so the tree is not fully covered"
    )
    skipped = _record(build="skipped_budget")
    assert _reason([_record(), skipped]) == (
        "1 of 2 required projects built and 1 were not reached before the run's time budget "
        "was spent, so no verdict is available"
    )
    intrinsic = _record(build="failed", failure_class="REPO_INTRINSIC")
    assert _reason([_record(), intrinsic]) == (
        "1 of 2 required projects failed with a repository-intrinsic cause"
    )
    limited = _record(build="unavailable", attribution="runner")
    assert _reason([_record(), limited]) == (
        "1 of 2 required projects built and the rest were limited by the runner or by an "
        "incomplete scan, so no verdict is available"
    )
    unknown = _record(build="failed", attribution="unknown")
    assert _reason([_record(), unknown]) == (
        "1 of 2 required projects built for reasons that could not be attributed"
    )


# --- the stubs, the coverage reasons and the notes -------------------------------------------


def test_the_skipped_stub_notes():
    assert probe._skipped()["note"] == "skipped by --no-build; runnability criteria unscored"
    assert probe.skipped_budget(12.7)["note"] == (
        "the run's time budget was spent before the build probe could start, with 12 seconds "
        "left; every runnability measurement is null"
    )


def test_the_coverage_reasons():
    reason = probe._coverage_reason
    assert reason([], {"tests_status": "no_tests"}) == (
        "the projects declare no tests to instrument"
    )
    assert reason([], {"tests_status": "not_attempted"}) == (
        "the suite was not executed, so there was nothing to instrument; run the probe at "
        "the full build level for coverage"
    )
    assert reason([], {"tests_status": "tests_did_not_run"}) == (
        "no test suite executed, so there was nothing to instrument"
    )
    assert reason([], {"tests_status": "tests_passed"}) == (
        "no coverage reporter produced a parseable total"
    )


def test_a_tree_with_no_manifest_says_so(tmp_path):
    block = probe.collect(tmp_path, level="full", budget_seconds=60)
    assert block["coverage_unsupported_reason"] == "no build definition was found to instrument"
    assert block["build_remediation_notes"] == (
        "No recognised build definition was found, so there is nothing to install or run. "
        "Adding one is a prerequisite to any further assessment."
    )
    assert block["observed_runnability_reason"] is None


def test_a_scan_that_reached_nothing_says_so(monkeypatch, tmp_path):
    def nothing_found(repo):
        report = {"no_manifest": False, "unreachable_ecosystems": ["go"], "truncated": True}
        return [], report

    monkeypatch.setattr(probe, "discover_projects", nothing_found)
    block = probe.collect(tmp_path, level="full", budget_seconds=60)
    assert block["observed_runnability_reason"] == (
        "the project scan did not reach every declared root, so nothing was executed"
    )


@pytest.mark.parametrize(
    ("module", "reason"),
    [
        (
            rust,
            "cargo ships no line-coverage reporter and cargo-llvm-cov is not assumed to be "
            "installed",
        ),
        (jvm, "jacoco is only reported when the project already applies the plugin"),
        (dotnet, "coverlet is only reported when the project already references it"),
        (ruby, "simplecov only reports when the project already configures it"),
        (php, "no PHP coverage driver is assumed to be installed"),
    ],
)
def test_the_plans_with_no_coverage_reporter_give_their_fixed_reason(module, reason, tmp_path):
    project = discover.Project(
        project_id="p", root=tmp_path, rel=".", ecosystem="maven", members=[]
    )
    plan = module.plan(project, tmp_path / "scratch", {}, 30, [])
    assert plan["coverage_reason"] == reason


# --- the runtime lanes -----------------------------------------------------------------------


def test_the_runtime_summary_with_nothing_declared():
    assert runtime.summarise([[]])["runtime_resolution_note"] == (
        "the tree declares no runtime version, so nothing was selected for it"
    )


# --- the runtime lane notes ------------------------------------------------------------------


def _resolved(
    tmp_path, monkeypatch, files, shims, lane, default=None
):  # callers hold no_real_python
    """The one record `runtime.resolve` writes for `lane`, with only the named fake runtimes
    on the search path and no real one anywhere else."""
    monkeypatch.setattr(runtime, "_SEARCH_GLOBS", {})
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path / "no-such-home"))
    project = tmp_path / "project"
    project.mkdir()
    for name, text in files.items():
        (project / name).write_text(text)
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    for name, banner in shims.items():
        _shim(bin_dir / name, banner)
    if default:
        monkeypatch.setattr(sys, "executable", str(bin_dir / default))
    [record] = runtime.resolve(project, {"PATH": str(bin_dir)}, lanes=(lane,)).records
    return record["note"]


PYTHON = {"pyproject.toml": '[project]\nrequires-python = ">=3.13"\n'}


@pytest.mark.usefixtures("no_real_python")
def test_the_runtime_note_when_the_host_has_the_version(tmp_path, monkeypatch):
    files = {"pyproject.toml": '[project]\nrequires-python = ">=3.9"\n'}
    note = _resolved(
        tmp_path,
        monkeypatch,
        files,
        {"python3.11": "Python 3.11.9", "python3.12": "Python 3.12.3"},
        "python",
        default="python3.11",
    )
    assert note == "the tree asks for python 3.9 and this host has it"


@pytest.mark.usefixtures("no_real_python")
def test_the_runtime_note_when_a_version_is_chosen_over_the_host_default(tmp_path, monkeypatch):
    files = {"pyproject.toml": '[project]\nrequires-python = ">=3.9,<3.12"\n'}
    shims = {"python3.11": "Python 3.11.9", "python3.12": "Python 3.12.3"}
    note = _resolved(tmp_path, monkeypatch, files, shims, "python")
    assert note == (
        "the tree asks for python 3.9-3.12 and this host has it, selected 3.11 over the host "
        "default"
    )


@pytest.mark.usefixtures("no_real_python")
def test_the_runtime_note_when_only_a_different_version_is_offered(tmp_path, monkeypatch):
    note = _resolved(tmp_path, monkeypatch, PYTHON, {"python3.12": "Python 3.12.3"}, "python")
    assert note == (
        "the tree asks for python 3.13 and the closest this host offers is 3.12, so any failure "
        "in this lane belongs to the runner rather than to the repository"
    )


@pytest.mark.usefixtures("no_real_python")
def test_the_runtime_note_when_the_host_has_no_such_runtime(tmp_path, monkeypatch):
    note = _resolved(tmp_path, monkeypatch, PYTHON, {}, "python")
    assert note == (
        "the tree asks for python 3.13 and no python runtime was found on this host, so this lane "
        "is a limit of the runner rather than a property of the repository"
    )


# --- the notes on a build block ---------------------------------------------------------------


@pytest.mark.usefixtures("fake_ecosystems")
def test_the_note_when_the_roots_past_the_cap_are_not_measured(tmp_path):
    for n in range(3):
        _project(tmp_path, f"part{n}", {"install": "ok", "build": "ok"})
    block = probe.collect(tmp_path, level="full", timeout=30, budget_seconds=300, max_projects=2)
    assert block["note"] == (
        "1 of 3 project roots were not measured, 1 past the limit on how many roots may be "
        "probed; their measurements are null, not zero"
    )


@pytest.mark.usefixtures("fake_ecosystems")
def test_the_note_when_the_clock_ran_out_before_the_roots(tmp_path):
    for n in range(3):
        _project(tmp_path, f"part{n}", {"install": "hang"})
    block = probe.collect(
        tmp_path,
        level="full",
        timeout=discover.MIN_PHASE_SECONDS,
        budget_seconds=20,
        max_projects=8,
    )
    skipped = sum(1 for r in block["build_projects"]["projects"] if r["skipped_reason"])
    assert block["note"] == (
        f"{skipped} of 3 project roots were not measured, {skipped} when the run's time budget "
        "was spent; their measurements are null, not zero"
    )


@pytest.mark.usefixtures("fake_ecosystems")
def test_the_note_when_both_the_clock_and_the_cap_left_roots_out(tmp_path):
    for n in range(4):
        _project(tmp_path, f"part{n}", {"install": "hang"})
    block = probe.collect(
        tmp_path,
        level="full",
        timeout=discover.MIN_PHASE_SECONDS,
        budget_seconds=20,
        max_projects=2,
    )
    records = block["build_projects"]["projects"]
    clock = sum(1 for r in records if r["skipped_reason"] == "run_budget_exhausted")
    cap = sum(1 for r in records if r["skipped_reason"] == "project_cap_reached")
    assert clock and cap
    assert block["note"] == (
        f"{clock + cap} of 4 project roots were not measured, {clock} when the run's time "
        f"budget was spent and {cap} past the limit on how many roots may be probed; their "
        "measurements are null, not zero"
    )


@pytest.mark.usefixtures("fake_ecosystems")
def test_the_note_below_the_full_level(tmp_path):
    _project(tmp_path, "part", {"install": "ok", "build": "ok", "discover": "collect3"})
    block = probe.collect(
        tmp_path, level="discover", timeout=30, budget_seconds=300, max_projects=8
    )
    assert block["note"] == (
        "dependencies were installed and the test runner was asked to list its tests; the "
        "suite itself was not executed at this build level"
    )
