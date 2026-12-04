"""The startup check of the tools each repository needs: the build check's own questions,
asked read-only, so a missing tool is known before the run and not an hour into it."""

import io
import os
import shutil
import subprocess
import tempfile
import time
from pathlib import Path

import pytest

from hazina_review import preflight
from hazina_review.providers import registry
from hazina_scan import env
from hazina_scan.build import audit, probe, runtime
from hazina_scan.build import ecosystems as build_ecosystems
from tests.conftest import make_repo

FIRST = registry.PROVIDERS[0]


@pytest.fixture
def tools():
    """A folder of fake commands (and git, which the build check needs) to put alone on PATH.
    Made outside the pytest folder, whose digits-after-a-dash names look like a version."""
    folder = Path(tempfile.mkdtemp(prefix="tools_", dir="/tmp"))
    (folder / "git").symlink_to(shutil.which("git"))
    yield folder
    shutil.rmtree(folder, ignore_errors=True)


def _command(folder: Path, name: str, says: str = "") -> None:
    path = folder / name
    path.write_text(f"#!/bin/sh\necho '{says}'\n")
    path.chmod(0o755)


def _only(monkeypatch, folder: Path) -> None:
    monkeypatch.setenv("PATH", str(folder))


def _warnings(results):
    return [r for r in results if r.state == preflight.WARNING]


def _repo(tmp_path, files, name="app"):
    return make_repo(tmp_path, files, name=name)


def test_missing_node_is_named(tmp_path, tools, monkeypatch):
    repo = _repo(tmp_path, {"package.json": "{}"})
    _only(monkeypatch, tools)
    (warning,) = _warnings(preflight.check_tools([repo], "full", True))
    assert warning.says == (
        "app: needs npm, not found. Its build results will be empty unless you install it."
    )
    assert str(tmp_path) not in warning.says


def test_node_too_old_names_both_versions(tmp_path, tools, monkeypatch):
    repo = _repo(tmp_path, {"package.json": "{}", ".nvmrc": "20\n"})
    _command(tools, "node", "v16.20.0")
    _command(tools, "npm")
    _only(monkeypatch, tools)
    (warning,) = _warnings(preflight.check_tools([repo], "full", True))
    assert "app: needs node 20, found 16.20.0." in warning.says
    assert "Its build results will be empty unless you install it." in warning.says


def test_node_in_the_window_is_quiet(tmp_path, tools, monkeypatch):
    repo = _repo(tmp_path, {"package.json": "{}", ".nvmrc": "20\n"})
    _command(tools, "node", "v20.1.0")
    _command(tools, "npm")
    _only(monkeypatch, tools)
    assert _warnings(preflight.check_tools([repo], "full", True)) == []


def test_flutter_project_says_it_is_not_built(tmp_path, tools, monkeypatch):
    repo = _repo(tmp_path, {"mobile/pubspec.yaml": "dependencies:\n  flutter:\n    sdk: flutter\n"})
    _only(monkeypatch, tools)
    (warning,) = _warnings(preflight.check_tools([repo], "full", True))
    assert warning.says == (
        "app: the build check does not build Flutter projects; its build results will be empty."
    )


def test_agrees_with_the_build_check_on_a_wrong_runtime(tmp_path, tools, monkeypatch):
    repo = _repo(tmp_path, {"package.json": "{}", ".nvmrc": "20\n"})
    _command(tools, "node", "v16.20.0")
    _command(tools, "npm")
    _only(monkeypatch, tools)
    named = preflight.check_tools([repo], "full", True)
    block = probe.collect(repo, level="discover", timeout=30, budget_seconds=120)
    assert block["runtime_lanes_unsatisfied"] == ["node"]
    assert len(_warnings(named)) == 1 and "node" in _warnings(named)[0].says
    # Fix the machine: the build check resolves it, and the check says nothing.
    _command(tools, "node", "v20.1.0")
    block = probe.collect(repo, level="discover", timeout=30, budget_seconds=120)
    assert block["runtime_lanes_unsatisfied"] == []
    assert _warnings(preflight.check_tools([repo], "full", True)) == []


def test_agrees_with_the_build_check_on_a_missing_command(tmp_path, tools, monkeypatch):
    repo = _repo(tmp_path, {"package.json": "{}"})
    _only(monkeypatch, tools)
    named = _warnings(preflight.check_tools([repo], "full", True))
    block = probe.collect(repo, level="discover", timeout=30, budget_seconds=120)
    assert block["failure_class"] == "ENVIRONMENT" and block["install_ok"] is not True
    assert len(named) == 1 and "npm" in named[0].says
    _command(tools, "npm")
    block = probe.collect(repo, level="discover", timeout=30, budget_seconds=120)
    assert block["failure_class"] != "ENVIRONMENT"
    assert _warnings(preflight.check_tools([repo], "full", True)) == []


def test_nothing_is_changed_in_the_checkout(tmp_path, tools, monkeypatch):
    repo = _repo(tmp_path, {"pom.xml": "<project/>", "mvnw": "#!/bin/sh\n", "setup.py": ""})
    wrapper = repo / "mvnw"
    wrapper.chmod(0o644)
    before = sorted(p.name for p in repo.iterdir())
    _only(monkeypatch, tools)
    preflight.check_tools([repo], "full", True)
    assert not os.access(wrapper, os.X_OK)
    assert sorted(p.name for p in repo.iterdir()) == before
    status = subprocess.run(["git", "status", "--short"], cwd=repo, capture_output=True, text=True)
    assert status.stdout == ""


def test_pip_audit_missing_warns_once(tmp_path, tools, monkeypatch):
    a = _repo(tmp_path, {"requirements.txt": "flask==3.0.0\n"}, name="a")
    b = _repo(tmp_path, {"pyproject.toml": "[project]\nname='b'\n"}, name="b")
    _only(monkeypatch, tools)
    said = "Python vulnerability counts will be empty: pipx install pip-audit to include them."
    warnings = [w for w in _warnings(preflight.check_tools([a, b], "full", True)) if said in w.says]
    assert len(warnings) == 1
    off = preflight.check_tools([a, b], "full", False)
    assert not any("pip-audit" in r.says for r in off)
    _command(tools, "pip-audit")
    assert not any("pip-audit" in r.says for r in preflight.check_tools([a, b], "full", True))


def test_an_unpinned_python_project_is_noted_in_the_log_only(tmp_path, tools, monkeypatch):
    repo = _repo(tmp_path, {"requirements.txt": "flask>=3\n"})
    _command(tools, "pip-audit")
    _only(monkeypatch, tools)
    results = preflight.check_tools([repo], "full", True)
    assert _warnings(results) == []
    (note,) = [r for r in results if "pinned" in r.says]
    assert note.state == preflight.OK and note.says.startswith("app: ")
    assert note.log_only
    screen = io.StringIO()
    preflight.say(results, screen, repos=1)
    assert "pinned" not in screen.getvalue()


def test_the_pinned_rule_is_the_audits(tmp_path, tools, monkeypatch):
    """A `-r` line and a bare URL requirement are not pinned for the audit, so not here; and
    only the top of the repository counts, as in the audit."""
    _command(tools, "pip-audit")
    _only(monkeypatch, tools)
    for body in ("flask==3.0.0\n-r more.txt\n", "pkg @ https://x.example/p.whl\n"):
        repo = _repo(tmp_path, {"requirements.txt": body}, name="r" + str(abs(hash(body))))
        results = preflight.check_tools([repo], "full", True)
        assert [r for r in results if "pinned" in r.says], body
        assert audit.pinned_requirements(repo) is None
    nested = _repo(tmp_path, {"sub/requirements.txt": "flask==3.0.0\n"}, name="nested")
    assert [r for r in preflight.check_tools([nested], "full", True) if "pinned" in r.says]


def test_pip_audit_under_home_is_found_by_the_check_and_the_audit(tmp_path, tools, monkeypatch):
    home = tmp_path / "home"
    (home / ".local" / "bin").mkdir(parents=True)
    _command(home / ".local" / "bin", "pip-audit", "[]")
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("PATH", f"{tools}{os.pathsep}{home / '.local' / 'bin'}")
    repo = _repo(tmp_path, {"requirements.txt": "flask==3.0.0\n"})
    with env.scratch_home() as scratch:
        assert audit.find_pip_audit(probe._scratch_env(scratch))
    assert not any("pip-audit" in r.says for r in preflight.check_tools([repo], "full", True))
    ran = audit.run(repo, {"build_level": "full", "install_ok": True}, 60, True)
    assert ran["vuln_audit_reason"] != "tool_missing"


def test_pip_audit_missing_agrees_with_the_audit(tmp_path, tools, monkeypatch):
    _only(monkeypatch, tools)
    repo = _repo(tmp_path, {"requirements.txt": "flask==3.0.0\n"})
    said = [r for r in preflight.check_tools([repo], "full", True) if "pip-audit" in r.says]
    assert len(said) == 1
    ran = audit.run(repo, {"build_level": "full", "install_ok": True}, 60, True)
    assert ran["vuln_audit_reason"] == "tool_missing"


def test_a_linked_or_piped_pubspec_is_skipped_without_hanging(tmp_path, tools, monkeypatch):
    outside = tmp_path / "outside.yaml"
    outside.write_text("flutter:\n")
    repo = _repo(tmp_path, {"README": "x"})
    (repo / "a").mkdir()
    (repo / "a" / "pubspec.yaml").symlink_to(outside)
    (repo / "b").mkdir()
    os.mkfifo(repo / "b" / "pubspec.yaml")
    _only(monkeypatch, tools)
    results = preflight.check_tools([repo], "full", True)
    assert not [r for r in results if "does not build" in r.says]


def test_a_pinned_python_project_is_not_noted(tmp_path, tools, monkeypatch):
    repo = _repo(tmp_path, {"requirements.txt": "# pins\nflask==3.0.0\n"})
    _command(tools, "pip-audit")
    _only(monkeypatch, tools)
    assert not [r for r in preflight.check_tools([repo], "full", True) if "pinned" in r.says]


def test_nothing_with_no_build(tmp_path, tools, monkeypatch):
    repo = _repo(tmp_path, {"package.json": "{}", "pubspec.yaml": "flutter:\n"})
    _only(monkeypatch, tools)
    assert preflight.check_tools([repo], "none", True) == []


def test_a_hundred_repositories_stay_fast(tmp_path, tools, monkeypatch):
    repos = [
        _repo(tmp_path, {"package.json": "{}", ".nvmrc": "20\n"}, name=f"r{n}") for n in range(100)
    ]
    _command(tools, "node", "v20.1.0")
    _command(tools, "npm")
    _only(monkeypatch, tools)
    seen = []
    real = runtime.candidates
    monkeypatch.setattr(
        runtime,
        "candidates",
        lambda lane, env, budget: seen.append(lane) or real(lane, env, budget),
    )
    started = time.monotonic()
    results = preflight.check_tools(repos, "full", True)
    assert time.monotonic() - started < 60
    assert seen == ["node"]
    assert _warnings(results) == []


def test_run_checks_runs_it_after_the_repositories(tmp_path, tools, monkeypatch):
    repo = _repo(tmp_path, {"package.json": "{}"})
    out = tmp_path / "out"
    out.mkdir()
    monkeypatch.setattr(preflight, "provider_checks", lambda provider: [])
    monkeypatch.setattr(preflight, "check_network", lambda repos, remote_probe: [])
    seen = []
    monkeypatch.setattr(
        preflight, "check_tools", lambda repos, level, probes: seen.append((level, probes)) or []
    )
    preflight.run_checks(FIRST, None, [repo], out, model_check=False, build_level="full")
    preflight.run_checks(
        FIRST, None, [repo], out, model_check=False, build_level="none", remote_probe=False
    )
    assert seen[0] == ("full", True)
    assert len(seen) == 1 or seen[1] == ("none", False)


def test_pip_audit_is_not_taken_from_a_relative_path_entry(tmp_path, tools, monkeypatch):
    planted = tmp_path / "checkout"
    planted.mkdir()
    _command(planted, "pip-audit", "[]")
    _only(monkeypatch, tools)
    monkeypatch.chdir(planted)
    for entry in (".", "", "bin"):
        monkeypatch.setenv("PATH", f"{entry}{os.pathsep}{tools}")
        assert audit.find_pip_audit({"PATH": ""}) is None


def _python(folder: Path, can_venv: bool, counter: Path | None = None) -> None:
    """A fake python3: answers its version, and either can or cannot make a venv."""
    count = f"echo x >> '{counter}'\n    " if counter else ""
    path = folder / "python3"
    path.write_text(
        "#!/bin/sh\n"
        'case "$1" in\n'
        f"  -c) {count}exit {0 if can_venv else 1};;\n"
        f'  -m) echo "ensurepip is not available"; exit {0 if can_venv else 1};;\n'
        "esac\n"
        "echo 'Python 3.11.4'\n"
    )
    path.chmod(0o755)


def _py_repo(tmp_path, name="app"):
    return _repo(
        tmp_path, {"requirements.txt": "flask==1.0\n", ".python-version": "3.11\n"}, name=name
    )


def test_a_python_that_cannot_make_a_venv_is_warned(tmp_path, tools, monkeypatch):
    repo = _py_repo(tmp_path)
    _python(tools, can_venv=False)
    _only(monkeypatch, tools)
    named = [w for w in _warnings(preflight.check_tools([repo], "full", False)) if "venv" in w.says]
    assert [w.says for w in named] == [
        "app: needs Python's venv module (on Debian or Ubuntu: install python3-venv, "
        "or python3.X-venv for your Python version). "
        "Its build results will be empty unless you install it."
    ]


def test_a_python_that_can_make_a_venv_is_quiet(tmp_path, tools, monkeypatch):
    repo = _py_repo(tmp_path)
    _python(tools, can_venv=True)
    _only(monkeypatch, tools)
    assert _warnings(preflight.check_tools([repo], "full", False)) == []


def test_the_venv_question_is_asked_once_for_many_repositories(tmp_path, tools, monkeypatch):
    repos = [_py_repo(tmp_path, name=f"r{n}") for n in range(5)]
    counter = tmp_path / "asked"
    _python(tools, can_venv=False, counter=counter)
    _only(monkeypatch, tools)
    results = _warnings(preflight.check_tools(repos, "full", False))
    assert len([w for w in results if "venv" in w.says]) == 5
    assert len(counter.read_text().split()) == 1


def test_no_venv_question_with_no_build(tmp_path, tools, monkeypatch):
    repo = _py_repo(tmp_path)
    _python(tools, can_venv=False)
    _only(monkeypatch, tools)
    assert preflight.check_tools([repo], "none", False) == []


def test_the_venv_warning_agrees_with_the_build_check(tmp_path, tools, monkeypatch):
    repo = _py_repo(tmp_path)
    _python(tools, can_venv=False)
    _only(monkeypatch, tools)
    assert [w for w in _warnings(preflight.check_tools([repo], "full", False)) if "venv" in w.says]
    block = probe.collect(repo, level="discover", timeout=30, budget_seconds=120)
    assert block["toolchain"] == "python" and block["failure_class"] == "ENVIRONMENT"
    assert block["install_ok"] is not True
    # The build's own plan says why: the venv could not be made.
    from hazina_scan.build import discover

    (project,) = discover.discover_projects(repo)[0]
    with env.scratch_home() as scratch:
        child = probe._scratch_env(scratch)
        rt = runtime.resolve(project.root, child, lanes=("python",), cache={})
        plan = build_ecosystems.plan_for(project, scratch, child, 30, [], rt)
    assert plan["tool"] is None and "ensurepip" in plan["preflight"]
    # Fix the machine: the build check gets past the venv, and the check says nothing.
    _python(tools, can_venv=True)
    assert _warnings(preflight.check_tools([repo], "full", False)) == []
