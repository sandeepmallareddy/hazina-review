"""Counting vulnerable dependencies with the project's own package-manager audit."""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from hazina_scan.build import audit, probe

FIX = Path(__file__).parent / "fixtures" / "audit"
FULL = {"build_level": "full", "install_ok": True}


def fake(stdout="", rc=1, calls=None, raises=None):
    def runner(argv, cwd, env, timeout):
        if calls is not None:
            calls.append({"argv": argv, "cwd": cwd, "env": env, "timeout": timeout})
        if raises:
            raise raises
        return rc, stdout

    return runner


def sample(name: str) -> str:
    return (FIX / name).read_text()


def repo_with(tmp_path: Path, **files: str) -> Path:
    for name, text in files.items():
        (tmp_path / name.replace("__", ".")).write_text(text)
    return tmp_path


def go(repo, runner, build=FULL, budget=60, enabled=True):
    return audit.run(repo, build, budget, enabled, runner=runner)


def test_npm_counts_and_command(tmp_path):
    repo = repo_with(tmp_path, **{"package-lock__json": "{}"})
    calls: list = []
    out = go(repo, fake(sample("npm_v7.json"), calls=calls))
    assert out == {
        "vuln_audit_tool": "npm",
        "vuln_critical": 1,
        "vuln_high": 2,
        "vuln_total": 5,
        "vuln_audit_reason": None,
    }
    argv = calls[0]["argv"]
    assert argv[:3] == ["npm", "audit", "--json"]
    assert "--fix" not in argv and "--package-lock-only" in argv
    assert calls[0]["cwd"] == repo


def test_child_env_has_no_secrets_and_scratch_home(tmp_path, monkeypatch):
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "x")
    monkeypatch.setenv("GITHUB_TOKEN", "x")
    repo = repo_with(tmp_path, **{"package-lock__json": "{}"})
    calls: list = []
    go(repo, fake(sample("npm_v7.json"), calls=calls))
    env = calls[0]["env"]
    assert "AWS_SECRET_ACCESS_KEY" not in env and "GITHUB_TOKEN" not in env
    assert env["HOME"] != str(Path.home())
    assert env["CI"] == "1"


def test_npm_v6_sums_when_no_total(tmp_path):
    repo = repo_with(tmp_path, **{"package-lock__json": "{}"})
    out = go(repo, fake(sample("npm_v6.json")))
    assert (out["vuln_critical"], out["vuln_high"], out["vuln_total"]) == (3, 1, 6)


def test_pnpm(tmp_path):
    repo = repo_with(tmp_path, **{"pnpm-lock__yaml": ""})
    calls: list = []
    out = go(repo, fake(sample("pnpm.json"), calls=calls))
    assert out["vuln_audit_tool"] == "pnpm" and out["vuln_high"] == 4
    assert calls[0]["argv"][:3] == ["pnpm", "audit", "--json"]


def test_yarn_berry_by_yarnrc(tmp_path):
    repo = repo_with(tmp_path, **{"yarn__lock": "", ".yarnrc__yml": ""})
    calls: list = []
    out = go(repo, fake(sample("yarn_berry.ndjson"), calls=calls))
    assert out["vuln_audit_tool"] == "yarn"
    assert (out["vuln_critical"], out["vuln_high"], out["vuln_total"]) == (1, 2, 4)
    assert calls[0]["argv"][:4] == ["yarn", "npm", "audit", "--json"]


def test_yarn_berry_by_metadata_in_lock(tmp_path):
    repo = repo_with(tmp_path, **{"yarn__lock": "__metadata:\n  version: 6\n"})
    out = go(repo, fake(sample("yarn_berry.ndjson")))
    assert out["vuln_audit_tool"] == "yarn"


def test_yarn_v1_lock_is_unsupported(tmp_path):
    repo = repo_with(tmp_path, **{"yarn__lock": "# yarn lockfile v1\n"})
    calls: list = []
    out = go(repo, fake("x", calls=calls))
    assert out["vuln_audit_reason"] == "unsupported_lockfile" and out["vuln_audit_tool"] is None
    assert calls == []


@pytest.mark.parametrize(
    "name",
    ["uv.lock", "poetry.lock", "Pipfile.lock", "pdm.lock", "Cargo.lock", "Gemfile.lock", "go.sum"],
)
def test_a_lockfile_we_cannot_audit_is_not_no_lockfile(tmp_path, name):
    repo = repo_with(tmp_path, **{name.replace(".", "__"): "x\n"})
    calls: list = []
    out = go(repo, fake("x", calls=calls))
    assert out == {
        "vuln_audit_tool": None,
        "vuln_critical": None,
        "vuln_high": None,
        "vuln_total": None,
        "vuln_audit_reason": "unsupported_lockfile",
    }
    assert calls == []


def test_a_supported_lockfile_beats_an_unsupported_one(tmp_path):
    repo = repo_with(tmp_path, **{"package-lock__json": "{}", "uv__lock": "x\n"})
    assert go(repo, fake(sample("npm_v7.json")))["vuln_audit_tool"] == "npm"


def test_composer_counts_by_severity(tmp_path):
    repo = repo_with(tmp_path, **{"composer__lock": "{}"})
    calls: list = []
    out = go(repo, fake(sample("composer.json"), calls=calls))
    assert out["vuln_audit_tool"] == "composer"
    assert (out["vuln_critical"], out["vuln_high"], out["vuln_total"]) == (1, 2, 5)
    assert calls[0]["argv"][:3] == ["composer", "audit", "--format=json"]


def test_composer_clean_empty_list(tmp_path):
    repo = repo_with(tmp_path, **{"composer__lock": "{}"})
    out = go(repo, fake(sample("composer_clean.json"), rc=0))
    assert (out["vuln_critical"], out["vuln_high"], out["vuln_total"]) == (0, 0, 0)
    assert out["vuln_audit_reason"] is None


def test_pip_audit_pinned_requirements(tmp_path):
    repo = repo_with(
        tmp_path,
        **{
            "requirements__txt": (
                "# c\nflask==2.0.1  # pin\nrequests[socks]==2.31.0 ; python_version>'3'\n\n"
            )
        },
    )
    calls: list = []
    out = go(repo, fake(sample("pip_audit.json"), calls=calls))
    assert out == {
        "vuln_audit_tool": "pip-audit",
        "vuln_critical": None,
        "vuln_high": None,
        "vuln_total": 2,
        "vuln_audit_reason": None,
    }
    argv = calls[0]["argv"]
    assert argv[:4] == ["pip-audit", "--no-deps", "--disable-pip", "-r"]
    assert argv[4] == str(repo / "requirements.txt") and argv[-2:] == ["-f", "json"]


@pytest.mark.parametrize("body", ["flask>=2\n", "-r base.txt\n", "-e .\n", "", "a\nb\nc==1\n"])
def test_pip_audit_needs_every_line_pinned(tmp_path, body):
    repo = repo_with(tmp_path, **{"requirements__txt": body})
    calls: list = []
    out = go(repo, fake(sample("pip_audit.json"), calls=calls))
    assert out["vuln_audit_reason"] == "no_lockfile" and calls == []


def test_first_match_wins(tmp_path):
    repo = repo_with(tmp_path, **{"package-lock__json": "{}", "composer__lock": "{}"})
    calls: list = []
    go(repo, fake(sample("npm_v7.json"), calls=calls))
    assert len(calls) == 1 and calls[0]["argv"][0] == "npm"


def test_nonzero_exit_still_parsed(tmp_path):
    repo = repo_with(tmp_path, **{"package-lock__json": "{}"})
    assert go(repo, fake(sample("npm_v7.json"), rc=1))["vuln_total"] == 5


@pytest.mark.parametrize(
    "text", ["", "   \n", "not json", sample("malformed.json"), sample("npm_error.json"), "[]"]
)
def test_garbage_is_failed(tmp_path, text):
    repo = repo_with(tmp_path, **{"package-lock__json": "{}"})
    out = go(repo, fake(text))
    assert out["vuln_audit_reason"] == "failed"
    assert out["vuln_audit_tool"] == "npm"
    assert out["vuln_total"] is None and out["vuln_critical"] is None


def test_no_lockfile(tmp_path):
    out = go(tmp_path, fake("x"))
    assert out == {
        "vuln_audit_tool": None,
        "vuln_critical": None,
        "vuln_high": None,
        "vuln_total": None,
        "vuln_audit_reason": "no_lockfile",
    }


def test_tool_missing(tmp_path):
    repo = repo_with(tmp_path, **{"package-lock__json": "{}"})
    out = go(repo, fake(raises=FileNotFoundError("npm")))
    assert out["vuln_audit_reason"] == "tool_missing" and out["vuln_audit_tool"] == "npm"
    out = go(repo, fake(raises=PermissionError("npm")))
    assert out["vuln_audit_reason"] == "tool_missing"


def test_timeout_is_budget(tmp_path):
    repo = repo_with(tmp_path, **{"package-lock__json": "{}"})
    out = go(repo, fake(raises=subprocess.TimeoutExpired("npm", 1)))
    assert out["vuln_audit_reason"] == "budget" and out["vuln_audit_tool"] == "npm"


def test_no_budget_runs_nothing(tmp_path):
    repo = repo_with(tmp_path, **{"package-lock__json": "{}"})
    calls: list = []
    out = go(repo, fake("x", calls=calls), budget=1)
    assert out["vuln_audit_reason"] == "budget" and calls == []


def test_budget_caps_timeout(tmp_path):
    repo = repo_with(tmp_path, **{"package-lock__json": "{}"})
    calls: list = []
    go(repo, fake(sample("npm_v7.json"), calls=calls), budget=5000)
    assert calls[0]["timeout"] == 120


@pytest.mark.parametrize(
    "build",
    [
        {"build_level": "discover", "install_ok": True},
        {"build_level": "full", "install_ok": False},
        {"build_level": "full", "install_ok": None},
        {"build_level": "none"},
        {},
    ],
)
def test_not_installed(tmp_path, build):
    repo = repo_with(tmp_path, **{"package-lock__json": "{}"})
    calls: list = []
    out = go(repo, fake("x", calls=calls), build=build)
    assert out["vuln_audit_reason"] == "not_installed" and calls == []
    assert out["vuln_total"] is None


def test_disabled_by_flag(tmp_path):
    repo = repo_with(tmp_path, **{"package-lock__json": "{}"})
    calls: list = []
    out = go(repo, fake("x", calls=calls), enabled=False)
    assert out["vuln_audit_reason"] == "disabled_by_flag" and calls == []


def test_repo_not_written(tmp_path):
    repo = repo_with(tmp_path, **{"package-lock__json": "{}"})
    before = sorted(p.name for p in repo.iterdir())
    go(repo, fake(sample("npm_v7.json")))
    assert sorted(p.name for p in repo.iterdir()) == before


def test_default_runner_goes_through_build_runner(tmp_path, monkeypatch):
    seen = {}

    def fake_run(argv, *, domain, cwd, env, timeout, **kw):
        seen.update(argv=argv, domain=domain, env=env, timeout=timeout)
        return subprocess.CompletedProcess(argv, 1, sample("npm_v7.json"), "")

    monkeypatch.setattr(audit.env_mod, "run", fake_run)
    monkeypatch.setattr(audit.runtime, "which", lambda name, env: "/usr/bin/" + name)
    repo = repo_with(tmp_path, **{"package-lock__json": "{}"})
    out = audit.run(repo, FULL, 60, True)
    assert out["vuln_total"] == 5
    assert seen["domain"] == audit.env_mod.BUILD and seen["argv"][0] == "/usr/bin/npm"


def test_default_runner_missing_binary(tmp_path, monkeypatch):
    monkeypatch.setattr(audit.runtime, "which", lambda name, env: None)
    repo = repo_with(tmp_path, **{"package-lock__json": "{}"})
    assert audit.run(repo, FULL, 60, True)["vuln_audit_reason"] == "tool_missing"


def test_yarn_error_ndjson_is_failed(tmp_path):
    repo = repo_with(tmp_path, **{"yarn__lock": "__metadata:\n"})
    out = go(repo, fake(sample("yarn_error.ndjson"), rc=1))
    assert out["vuln_audit_reason"] == "failed" and out["vuln_total"] is None
    assert go(repo, fake(sample("yarn_error.ndjson"), rc=0))["vuln_audit_reason"] == "failed"


def test_yarn_nothing_found_with_error_exit_is_failed(tmp_path):
    repo = repo_with(tmp_path, **{"yarn__lock": "__metadata:\n"})
    assert go(repo, fake('{"type": "info"}\n', rc=1))["vuln_audit_reason"] == "failed"


def test_child_env_stops_corepack_pinning(tmp_path):
    repo = repo_with(tmp_path, **{"package-lock__json": "{}"})
    calls: list = []
    go(repo, fake(sample("npm_v7.json"), calls=calls))
    assert calls[0]["env"]["COREPACK_ENABLE_AUTO_PIN"] == "0"
    assert "COREPACK_ENABLE_AUTO_PIN" not in probe._scratch_env(tmp_path)


def test_any_runner_error_is_failed(tmp_path):
    repo = repo_with(tmp_path, **{"package-lock__json": "{}"})
    out = go(repo, fake(raises=ValueError("boom")))
    assert out["vuln_audit_reason"] == "failed" and out["vuln_audit_tool"] == "npm"


def test_requirements_txt_is_tried_first(tmp_path):
    repo = repo_with(tmp_path, **{"requirements-dev__txt": "a==1\n", "requirements__txt": "b==2\n"})
    calls: list = []
    go(repo, fake(sample("pip_audit.json"), calls=calls))
    assert calls[0]["argv"][4] == str(repo / "requirements.txt")


def test_a_symlinked_requirements_file_pointing_outside_is_ignored(tmp_path):
    outside = tmp_path / "outside.txt"
    outside.write_text("a==1\n")
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "requirements.txt").symlink_to(outside)
    calls: list = []
    out = go(repo, fake("x", calls=calls))
    assert calls == []
    assert out["vuln_audit_tool"] is None


def test_a_symlinked_yarn_lock_is_not_read_for_berry(tmp_path):
    outside = tmp_path / "lock"
    outside.write_text("__metadata:\n  version: 6\n")
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "yarn.lock").symlink_to(outside)
    assert audit._is_berry(repo) is False


PIP_COMPILE = """\
#
# This file is autogenerated by pip-compile
#
--index-url https://pypi.example/simple
--extra-index-url https://other.example/simple
--trusted-host pypi.example
flask==2.0.1
    # via -c constraints.txt
    --hash=sha256:abc
requests==2.31.0
"""


def test_a_pip_compile_file_with_index_options_is_audited(tmp_path):
    repo = repo_with(tmp_path, **{"requirements__txt": PIP_COMPILE})
    calls: list = []
    out = go(repo, fake(sample("pip_audit.json"), calls=calls))
    assert out["vuln_audit_tool"] == "pip-audit" and len(calls) == 1


@pytest.mark.parametrize(
    "body",
    [
        "flask==2.0\nrequests==2.31\n-e .\n",
        "flask==2.0\n-r base.txt\n",
        "flask==2.0\n-c cons.txt\n",
        "flask==2.0\nmypkg @ https://host/pkg.whl\n",
        "flask==2.0\n./local/pkg\n",
    ],
)
def test_pins_plus_includes_or_paths_are_an_unsupported_lockfile(tmp_path, body):
    repo = repo_with(tmp_path, **{"requirements__txt": body})
    calls: list = []
    out = go(repo, fake(sample("pip_audit.json"), calls=calls))
    assert out["vuln_audit_reason"] == "unsupported_lockfile" and calls == []


@pytest.mark.parametrize(
    "body",
    [
        "pytest==7.0\nblack\n",
        "a==1\nb==2\nc>=3\n",
        "flask==2.0\nrequests\n",
        "flask==2.0\nrequests===2.31.0\n",
    ],
)
def test_an_unpinned_package_line_means_no_lockfile(tmp_path, body):
    repo = repo_with(tmp_path, **{"requirements__txt": body})
    out = go(repo, fake(sample("pip_audit.json")))
    assert out["vuln_audit_reason"] == "no_lockfile"


@pytest.mark.parametrize(
    "name", ["requirements-dev.txt", "requirements_test.txt", "requirements-docs.txt",
             "requirements-lint.txt", "requirements-ci.txt", "requirements.dev.txt"]
)  # fmt: skip
def test_only_runtime_requirement_files_are_audited(tmp_path, name):
    repo = repo_with(tmp_path, **{name.replace(".", "__"): "flask==2.0\n"})
    calls: list = []
    out = go(repo, fake(sample("pip_audit.json"), calls=calls))
    assert out["vuln_audit_reason"] == "no_lockfile" and calls == []


def test_a_runtime_file_is_chosen_over_a_dev_file(tmp_path):
    repo = repo_with(
        tmp_path, **{"requirements-dev__txt": "pytest==7.0\n", "requirements-prod__txt": "a==1\n"}
    )
    calls: list = []
    go(repo, fake(sample("pip_audit.json"), calls=calls))
    assert calls[0]["argv"][calls[0]["argv"].index("-r") + 1].endswith("requirements-prod.txt")


def test_npm_shrinkwrap_is_audited_like_a_package_lock(tmp_path):
    repo = repo_with(tmp_path, **{"npm-shrinkwrap__json": "{}"})
    calls: list = []
    out = go(repo, fake(sample("npm_v7.json"), calls=calls))
    assert out["vuln_audit_tool"] == "npm" and calls[0]["argv"][:3] == ["npm", "audit", "--json"]


@pytest.mark.parametrize(
    "option",
    ["--no-index", "--use-feature=truststore", "--config-settings=a=b", "--global-option=x"],
)
def test_a_pinned_file_with_one_more_pip_option_is_audited(tmp_path, option):
    repo = repo_with(tmp_path, **{"requirements__txt": f"{option}\nflask==2.0.1\n"})
    calls: list = []
    out = go(repo, fake(sample("pip_audit.json"), calls=calls))
    assert out["vuln_audit_tool"] == "pip-audit" and len(calls) == 1


def test_a_hashed_file_that_starts_with_require_hashes_is_audited(tmp_path):
    body = "--require-hashes\n--no-deps\nflask==2.0.1 \\\n    --hash=sha256:abc\n"
    repo = repo_with(tmp_path, **{"requirements__txt": body})
    calls: list = []
    out = go(repo, fake(sample("pip_audit.json"), calls=calls))
    assert out["vuln_audit_tool"] == "pip-audit" and len(calls) == 1
