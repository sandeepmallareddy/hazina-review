import json
import os
import subprocess
import sys

import pytest

from hazina_review.providers import registry

# The export guard refuses a provider's name in any file the scan export carries, and that
# includes this one, so the name is read from the registry rather than spelled here.
FIRST = registry.PROVIDERS[0]
SECOND = registry.PROVIDERS[1]
_SANDBOX_READS = registry.sandbox_reads
_HELP_OF = registry.help_of
REQUIRED = (
    "--safe-mode",
    "--restricted",
    "--strict-mcp-config",
    "--no-session-persistence",
    "--permission-mode",
    "--tools",
)
EVERY_FLAG = "\n".join(f"  {flag}   what it does" for flag in REQUIRED)


@pytest.fixture(autouse=True)
def _fresh_help_cache(request, monkeypatch):
    # What the registry remembers, it remembers for the process. Forgotten on both sides of
    # every test so nothing one test learned about an executable can answer for it in another.
    _HELP_OF.cache_clear()
    _SANDBOX_READS.cache_clear()
    # Unless a test is about it, the provider's own sandbox works.
    if "sandbox_check" not in request.keywords:
        monkeypatch.setattr(registry, "sandbox_reads", lambda executable, check: True)
    yield
    _HELP_OF.cache_clear()
    _SANDBOX_READS.cache_clear()


def _fake_probe(monkeypatch, text=EVERY_FLAG, error=None):
    calls = []

    def fake_run(argv, **kwargs):
        calls.append((argv, kwargs))
        if error is not None:
            raise error
        return subprocess.CompletedProcess(argv, 0, stdout=text, stderr="")

    monkeypatch.setattr(registry.subprocess, "run", fake_run)
    return calls


def test_every_provider_names_the_model_a_run_uses_when_none_is_asked_for():
    from hazina_review import emit

    assert set(registry.DEFAULT_MODELS) == set(registry.PROVIDERS)
    assert registry.DEFAULT_MODELS[SECOND] == "gpt-6-sol"
    for provider, model in registry.DEFAULT_MODELS.items():
        # A pinned id and not an alias: an alias is a different model from one month to the
        # next, and two runs under different models are not the same measurement.
        assert emit.MODEL_ID.apply(model, "model") == model, provider
        assert any(ch.isdigit() for ch in model), provider


def test_second_provider_probes_its_exec_help_and_requires_its_switches(monkeypatch):
    known = registry._known(SECOND)
    calls = _fake_probe(monkeypatch, "\n".join(known.required))
    assert registry.isolation_flags(SECOND, f"/usr/bin/{SECOND}") == list(known.isolation)
    assert calls[0][0] == [f"/usr/bin/{SECOND}", "exec", "--help"]
    _HELP_OF.cache_clear()
    _fake_probe(monkeypatch, "--sandbox --ephemeral")
    with pytest.raises(registry.ProviderNotIsolated):
        registry.isolation_flags(SECOND, f"/usr/bin/{SECOND}")


def test_unknown_provider_is_rejected():
    with pytest.raises(ValueError):
        registry.resolve("wizard")


def test_missing_cli_raises_provider_unavailable(monkeypatch):
    monkeypatch.setattr(registry.shutil, "which", lambda _: None)
    with pytest.raises(registry.ProviderUnavailable):
        registry.resolve(FIRST)


def test_cli_without_the_required_flags_stops_the_run(monkeypatch):
    monkeypatch.setattr(registry, "_help_text", lambda *a: "--version\n--help\n")
    with pytest.raises(registry.ProviderNotIsolated) as exc:
        registry.isolation_flags(FIRST, f"/usr/bin/{FIRST}")
    assert "upgrade" in str(exc.value).lower()


def test_every_flag_is_required_and_every_flag_is_returned(monkeypatch):
    monkeypatch.setattr(registry, "_help_text", lambda *a: EVERY_FLAG)
    assert registry.isolation_flags(FIRST, f"/usr/bin/{FIRST}") == list(
        registry._known(FIRST).isolation
    )
    assert registry._known(FIRST).isolation[-2:] == ("--permission-mode", "dontAsk")


@pytest.mark.parametrize("absent", REQUIRED)
def test_a_cli_lacking_any_one_flag_stops_the_run_and_is_told_which(monkeypatch, absent):
    offered = "\n".join(flag for flag in REQUIRED if flag != absent)
    monkeypatch.setattr(registry, "_help_text", lambda *a: offered)
    with pytest.raises(registry.ProviderNotIsolated) as exc:
        registry.isolation_flags(FIRST, f"/usr/bin/{FIRST}")
    said = str(exc.value)
    assert f"does not offer {absent}." in said and "upgrade" in said.lower()
    assert "2.1.248" in said
    # The operator's own permission settings are named as a second thing the flags guard against.
    assert "permission settings" in said and "which tools" in said


def test_every_flag_in_the_isolation_argv_is_required():
    known = registry._known(FIRST)
    assert {a for a in known.isolation if a.startswith("--")} <= set(known.required)


def test_what_a_help_text_lacks_is_answered_without_starting_anything(monkeypatch):
    monkeypatch.setattr(registry.subprocess, "run", lambda *a, **k: pytest.fail("started"))
    (known,) = (k for k in registry._KNOWN if k.name == FIRST)
    assert known.lacking(EVERY_FLAG) == ()
    assert known.lacking("--restricted-mode --safe-mode") == REQUIRED[1:]


@pytest.mark.parametrize(
    "lookalike", ["--safe-mode-off", "--no-safe-mode", "--unsafe-mode", "x--safe-mode"]
)
def test_a_longer_flag_that_merely_contains_the_name_does_not_count(monkeypatch, lookalike):
    offered = EVERY_FLAG.replace("--safe-mode", lookalike)
    monkeypatch.setattr(registry, "_help_text", lambda *a: offered)
    with pytest.raises(registry.ProviderNotIsolated) as exc:
        registry.isolation_flags(FIRST, f"/usr/bin/{FIRST}")
    assert "does not offer --safe-mode." in str(exc.value)


def test_help_that_cannot_be_read_stops_the_run(monkeypatch):
    _fake_probe(monkeypatch, error=subprocess.TimeoutExpired(cmd=FIRST, timeout=30))
    with pytest.raises(registry.ProviderNotIsolated):
        registry.isolation_flags(FIRST, f"/usr/bin/{FIRST}")


def test_a_command_that_will_not_start_stops_the_run(monkeypatch):
    _fake_probe(monkeypatch, error=FileNotFoundError("gone"))
    with pytest.raises(registry.ProviderNotIsolated):
        registry.isolation_flags(FIRST, f"/usr/bin/{FIRST}")


def test_help_is_read_once_per_executable(monkeypatch):
    calls = _fake_probe(monkeypatch)
    registry.isolation_flags(FIRST, f"/usr/bin/{FIRST}")
    registry.isolation_flags(FIRST, f"/usr/bin/{FIRST}")
    assert len(calls) == 1
    registry.isolation_flags(FIRST, f"/opt/other/{FIRST}")
    assert len(calls) == 2


def test_the_probe_carries_no_credential_and_no_shell(monkeypatch, tmp_path):
    for name in (registry.AUTH_VARS[FIRST][0], "AWS_SECRET_ACCESS_KEY", "GITHUB_TOKEN"):
        monkeypatch.setenv(name, "planted")
    monkeypatch.chdir(tmp_path)
    calls = _fake_probe(monkeypatch)
    registry.isolation_flags(FIRST, f"/usr/bin/{FIRST}")
    argv, kwargs = calls[0]
    assert argv == [f"/usr/bin/{FIRST}", "--help"]
    assert kwargs["shell"] is False
    assert "planted" not in kwargs["env"].values()
    # Isolation is not proven yet, so the probe does not start inside the measured tree.
    assert kwargs["cwd"] is not None and kwargs["cwd"] != str(tmp_path)


def test_auth_variables_are_named_for_every_provider_and_none_is_denied(monkeypatch):
    from hazina_scan.env import MODEL, build_env

    assert set(registry.AUTH_VARS) == set(registry.PROVIDERS)
    assert all(registry.AUTH_VARS[provider] for provider in registry.PROVIDERS)
    for names in registry.AUTH_VARS.values():
        for name in names:
            monkeypatch.setenv(name, "x")
        build_env(passthrough=names, domain=MODEL)


def test_the_second_command_is_not_required_to_offer_a_flag_it_is_never_given():
    known = next(p for p in registry._KNOWN if p.name == registry.PROVIDERS[1])
    assert "--output-schema" not in known.required


# --- the second command's own sandbox has to be able to read a file -----------------------


def _fake_sandbox(monkeypatch, *, reads: bool, code: int = 0):
    calls = []

    def fake_run(argv, **kwargs):
        calls.append((argv, kwargs))
        if not reads:
            return subprocess.CompletedProcess(
                argv, code, stdout="bwrap: loopback: Failed", stderr=""
            )
        # a working sandbox prints the file it was asked to read
        target = argv[-1]
        from pathlib import Path

        return subprocess.CompletedProcess(
            argv, 0, stdout=(Path(kwargs["cwd"]) / target).read_text(), stderr=""
        )

    monkeypatch.setattr(registry.subprocess, "run", fake_run)
    return calls


@pytest.mark.sandbox_check
def test_a_sandbox_that_cannot_read_stops_the_run_before_any_turn(monkeypatch):
    known = registry._known(SECOND)
    monkeypatch.setattr(registry, "help_of", lambda *a: "\n".join(known.required))
    monkeypatch.setattr(registry.sys, "platform", "linux")
    _fake_sandbox(monkeypatch, reads=False, code=1)
    with pytest.raises(registry.ProviderSandboxBroken) as stop:
        registry.isolation_flags(SECOND, f"/usr/bin/{SECOND}")
    assert isinstance(stop.value, registry.ProviderNotIsolated)
    assert "could not open" in str(stop.value)


@pytest.mark.sandbox_check
def test_a_sandbox_that_exits_cleanly_but_prints_nothing_still_stops_the_run(monkeypatch):
    known = registry._known(SECOND)
    monkeypatch.setattr(registry, "help_of", lambda *a: "\n".join(known.required))
    monkeypatch.setattr(registry.sys, "platform", "darwin")
    _fake_sandbox(monkeypatch, reads=False, code=0)
    with pytest.raises(registry.ProviderSandboxBroken):
        registry.isolation_flags(SECOND, f"/usr/bin/{SECOND}")


@pytest.mark.sandbox_check
def test_a_working_sandbox_is_checked_once_with_no_credential(monkeypatch):
    known = registry._known(SECOND)
    monkeypatch.setattr(registry, "help_of", lambda *a: "\n".join(known.required))
    monkeypatch.setattr(registry.sys, "platform", "linux")
    monkeypatch.setenv("OPENAI_API_KEY", "should-not-be-passed")
    calls = _fake_sandbox(monkeypatch, reads=True)
    for _ in range(3):
        assert registry.isolation_flags(SECOND, f"/usr/bin/{SECOND}") == list(known.isolation)
    assert len(calls) == 1
    argv, kwargs = calls[0]
    assert argv[:3] == [f"/usr/bin/{SECOND}", "sandbox", "--"]
    assert "OPENAI_API_KEY" not in kwargs["env"]


@pytest.mark.sandbox_check
def test_the_sandbox_check_is_told_whose_it_is(monkeypatch):
    known = registry._known(SECOND)
    monkeypatch.setattr(registry, "help_of", lambda *a: "\n".join(known.required))
    monkeypatch.setattr(registry.sys, "platform", "darwin")
    monkeypatch.setenv("USER", "operator-login-name")
    monkeypatch.setenv("LOGNAME", "operator-login-name")
    calls = _fake_sandbox(monkeypatch, reads=True)
    registry.isolation_flags(SECOND, f"/usr/bin/{SECOND}")
    env = calls[0][1]["env"]
    assert env["USER"] == "operator-login-name" and env["LOGNAME"] == "operator-login-name"


@pytest.mark.sandbox_check
def test_the_first_command_and_other_platforms_are_not_checked(monkeypatch):
    calls = _fake_sandbox(monkeypatch, reads=False, code=1)
    monkeypatch.setattr(registry, "help_of", lambda *a: EVERY_FLAG)
    registry.isolation_flags(FIRST, f"/usr/bin/{FIRST}")
    known = registry._known(SECOND)
    monkeypatch.setattr(registry, "help_of", lambda *a: "\n".join(known.required))
    monkeypatch.setattr(registry.sys, "platform", "win32")
    registry.isolation_flags(SECOND, f"/usr/bin/{SECOND}")
    assert calls == []


def test_only_the_second_provider_gets_a_note_ahead_of_its_prompts():
    assert registry.prompt_note(FIRST) == ""
    note = registry.prompt_note(SECOND)
    # it names the shell as the way to read, and says git and changes are not wanted
    assert "shell" in note and "cat" in note and "git" in note
    assert note.endswith("\n\n")


@pytest.mark.parametrize(
    ("grant", "flags"),
    [
        ("Read Grep Glob", ["--tools", "Read,Grep,Glob"]),
        ("Read", ["--tools", "Read"]),
        ("", ["--tools", ""]),
    ],
)
def test_the_tool_surface_is_the_grant_with_commas(grant, flags):
    from hazina_review.providers import ask

    assert ask.tool_surface_flags(FIRST, grant) == flags


def test_a_provider_that_is_bounded_by_its_sandbox_takes_no_tool_flags():
    from hazina_review.providers import ask

    assert ask.tool_surface_flags(SECOND, "Read Grep Glob") == []


def test_the_turn_environment_names_who_the_operator_is(monkeypatch):
    monkeypatch.setenv("USER", "someone")
    monkeypatch.setenv("LOGNAME", "someone")
    env = registry.provider_env(FIRST)
    assert env["USER"] == "someone" and env["LOGNAME"] == "someone"


_C_LOCALE_GIT = r"""
import json, os, subprocess, sys, stat
from pathlib import Path
from hazina_review.providers import registry
from hazina_scan import env

repo = Path(sys.argv[1])
def git(*args, message=None):
    subprocess.run(["git", *args], cwd=repo, check=True, capture_output=True,
                   env={**os.environ, "GIT_CONFIG_GLOBAL": os.devnull,
                        "GIT_CONFIG_SYSTEM": os.devnull,
                        "GIT_AUTHOR_NAME": "a", "GIT_AUTHOR_EMAIL": "a@x.invalid",
                        "GIT_COMMITTER_NAME": "a", "GIT_COMMITTER_EMAIL": "a@x.invalid"})
git("init", "-q")
(repo / "f.txt").write_text("x", encoding="utf-8")
git("add", "f.txt")
git("commit", "-q", "-F", str(repo / "utf8.bin"))
(repo / "f.txt").write_text("y", encoding="utf-8")
git("-c", "i18n.commitEncoding=ISO-8859-1", "commit", "-q", "-a", "-F", str(repo / "msg.bin"))
tool = repo / "fake-cli"
tool.write_bytes("#!/bin/sh\nprintf '%s\\n' 'caf\u00e9 --safe-mode'\n".encode())
tool.chmod(tool.stat().st_mode | stat.S_IXUSR)
print(json.dumps({
    "log": env.run_git(repo, "log", "--format=%s").splitlines(),
    "help": registry._help_text(str(tool), ("--help",)).strip(),
}))
"""


def test_git_and_the_help_probe_decode_utf_8_under_the_c_locale(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    # One commit message is Latin-1 bytes git was told are Latin-1 and so stored as they are.
    (repo / "msg.bin").write_bytes(b"caf\xe9 latin one")
    (repo / "utf8.bin").write_bytes("caf\u00e9 utf8".encode())
    script = tmp_path / "script.py"
    script.write_text(_C_LOCALE_GIT, encoding="utf-8")
    child_env = {
        **os.environ,
        "LC_ALL": "C",
        "LANG": "C",
        "PYTHONUTF8": "0",
        "PYTHONCOERCECLOCALE": "0",
    }
    done = subprocess.run(
        [sys.executable, str(script), str(repo)],
        capture_output=True,
        text=True,
        env=child_env,
        timeout=60,
    )
    assert done.returncode == 0, done.stderr
    seen = json.loads(done.stdout)
    # git re-encodes to UTF-8 on output, so a Latin-1 message arrives as UTF-8 too.
    assert seen["log"] == ["café latin one", "café utf8"]
    assert seen["help"] == "café --safe-mode"


def _folder_with(tmp_path, folder, filename):
    here = tmp_path / folder
    here.mkdir()
    (here / filename).write_text("#!/bin/sh\n", encoding="utf-8")
    (here / filename).chmod(0o755)
    return here


def test_a_native_exe_later_on_the_path_beats_a_batch_shim_earlier_on_it(monkeypatch, tmp_path):
    early = _folder_with(tmp_path, "early", f"{FIRST}.cmd")
    late = _folder_with(tmp_path, "late", f"{FIRST}.exe")
    monkeypatch.setenv("PATH", os.pathsep.join([str(early), str(late)]))
    monkeypatch.setenv("PATHEXT", ".COM;.EXE;.BAT;.CMD")
    assert registry.resolve(FIRST) == str(late / f"{FIRST}.exe")


def test_each_name_is_tried_across_the_whole_path_in_a_fixed_order(monkeypatch, tmp_path):
    early = _folder_with(tmp_path, "early", FIRST)
    late = _folder_with(tmp_path, "late", f"{FIRST}.com")
    monkeypatch.setenv("PATH", os.pathsep.join([str(early), str(late)]))
    assert registry.resolve(FIRST) == str(late / f"{FIRST}.com")
    assert registry._lookup_names(SECOND) == (f"{SECOND}.exe", SECOND)


def test_a_plain_command_is_found_as_before(monkeypatch, tmp_path):
    only = _folder_with(tmp_path, "bin", FIRST)
    monkeypatch.setenv("PATH", str(only))
    assert registry.resolve(FIRST) == str(only / FIRST)
