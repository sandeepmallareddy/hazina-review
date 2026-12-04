"""A crash in our own code leaves enough in the support log to find it, and nothing of the
client's: no code, no path, no secret."""

import os

import pytest

from hazina_review import cli, preflight, run, support
from hazina_scan import orchestrator
from tests.test_review_batch import SUPPORT, _Fake, _repos, _states  # noqa: F401 -- fixtures
from tests.test_review_run import (  # noqa: F401 -- fixtures
    _builds_nothing_unless_asked,
    ready,
)


def _module(name: str) -> dict:
    """Code that says it lives in module `name`, so a frame of 'ours' needs no real file."""
    namespace = {"__name__": name}
    exec(  # noqa: S102 -- test fixture
        "def inner():\n    return {}['missing']\ndef outer(_):\n    return inner()\n",
        namespace,
    )
    return namespace


def test_record_names_our_frames_only():
    scan = _module("hazina_scan.fake")
    try:
        list(map(scan["outer"], [0]))  # the test's own frame and `map` are not ours
    except KeyError as exc:
        lines = support.crash_record(exc, None)
    assert lines[0] == "error: KeyError"
    where = [line for line in lines if line.startswith("where: ")]
    assert [line.split(": ")[1].split(":")[0] for line in where] == [
        "hazina_scan.fake.outer",
        "hazina_scan.fake.inner",
    ]
    assert not any("/" in line or "\\" in line for line in where)


def test_message_is_scrubbed(tmp_path):
    repo = tmp_path / "x" / "y"
    secret = "ghp_" + "a1B2c3D4e5F6g7H8i9J0k1L2m3N4o5P6q7R8"
    text = f"mail me@example.com {secret} {repo} {repo}/src/private.py " + "z" * 500
    lines = support.crash_record(ValueError(text), repo)
    message = next(line for line in lines if line.startswith("message: "))
    body = message[len("message: ") :]
    assert "@" not in body and "ghp_" not in body
    assert "<repo>" in body and str(repo) not in body and "private.py" not in body
    assert len(body) <= 200


def test_a_repository_crash_is_logged_and_the_batch_goes_on(monkeypatch, tmp_path, capsys):
    _Fake(monkeypatch)
    first, second = _repos(tmp_path, ("first", "second"))
    real = orchestrator.measure

    def measure(repo, **kwargs):
        if repo.name == "first":
            raise KeyError("x")
        return real(repo, **kwargs)

    monkeypatch.setattr(orchestrator, "measure", measure)
    out = tmp_path / "out"
    cli.main([str(first), str(second), "--out", str(out)])
    assert _states(out)["second"] == "done"
    log = (out / support.LOG_NAME).read_text()
    assert "error: KeyError" in log
    assert "where: hazina_" in log
    err = capsys.readouterr().err
    assert "FAILED: KeyError" in err
    assert f"details are in {support.LOG_NAME}; send it to {SUPPORT}" in err


@pytest.fixture
def _checks_pass(monkeypatch):
    passing = [preflight.Result(preflight.GIT, preflight.OK, "Fine.")]
    monkeypatch.setattr(preflight, "run_checks", lambda *a, **k: passing)


def test_a_crash_outside_a_repository_writes_the_crash_file(
    monkeypatch, tmp_path, capsys, _checks_pass
):
    def boom(*args, **kwargs):
        raise RuntimeError("it broke")

    monkeypatch.setattr(run, "review_all", boom)
    monkeypatch.chdir(tmp_path)
    assert cli.main([str(tmp_path), "--out", str(tmp_path / "nowhere")]) == cli.EXIT_CRASH == 3
    # The lock made the folder, so the record sits beside where the results would be.
    record = (tmp_path / "nowhere" / support.CRASH_NAME).read_text()
    assert "error: RuntimeError" in record and "where: hazina_review.cli." in record
    assert SUPPORT in capsys.readouterr().out


def test_a_crash_after_the_log_opened_goes_in_the_log(monkeypatch, tmp_path, capsys, _checks_pass):
    out = tmp_path / "out"
    out.mkdir()
    (out / support.LOG_NAME).write_text("earlier\n")

    def boom(*args, **kwargs):
        raise RuntimeError("it broke")

    monkeypatch.setattr(run, "review_all", boom)
    assert cli.main([str(tmp_path), "--out", str(out)]) == 3
    assert "error: RuntimeError" in (out / support.LOG_NAME).read_text()
    assert not (out / support.CRASH_NAME).exists()


def test_a_crash_writing_the_zip_says_the_four_files_are_safe(monkeypatch, tmp_path, capsys):
    _Fake(monkeypatch)
    (repo,) = _repos(tmp_path, ("first",))

    def boom(*args, **kwargs):
        raise OSError("disk went away")

    monkeypatch.setattr(run.scan, "write_zip", boom)
    out = tmp_path / "out"
    assert cli.main([str(repo), "--out", str(out)]) == 3
    said = capsys.readouterr().out
    assert f"your four files are still in {out}" in said
    assert "error: OSError" in (out / support.LOG_NAME).read_text()


def test_a_crash_message_with_a_repository_path_never_reaches_the_screen(
    monkeypatch, tmp_path, capsys
):
    _Fake(monkeypatch)
    (repo,) = _repos(tmp_path, ("first",))
    secret_file = repo / "src" / "private_plans.py"

    def measure(repo_dir, **kwargs):
        raise KeyError(f"cannot read {secret_file} because the tokens leaked")

    monkeypatch.setattr(orchestrator, "measure", measure)
    cli.main([str(repo), "--out", str(tmp_path / "out")])
    shown = capsys.readouterr()
    for stream in (shown.out, shown.err):
        assert "private_plans" not in stream and "tokens leaked" not in stream
        assert str(secret_file) not in stream
    assert "first: FAILED -- KeyError" in shown.out
    log = (tmp_path / "out" / support.LOG_NAME).read_text()
    assert "private_plans" not in log and "<repo>" in log


def test_an_oserror_keeps_no_file_name(tmp_path):
    repo = tmp_path / "client"
    exc = FileNotFoundError(
        2,
        "No such file or directory",
        "/tmp/hazina-review-abc123/snapshot/src/payments/stripe_keys.py",
    )
    body = support.crash_record(exc, repo)[-1]
    assert "stripe_keys" not in body and "snapshot" not in body
    assert "[Errno 2] No such file or directory" in body


def test_a_path_with_a_space_and_a_scratch_path_are_cut(tmp_path):
    repo = tmp_path / "client"
    text = f"bad '/tmp/hazina-review-run-1/snapshot/a b/key.pem' and {repo}/secret dir/x.pem"
    body = support.crash_record(ValueError(text), repo)[-1]
    assert "key.pem" not in body and "snapshot" not in body
    assert "<repo>" in body and "<path>" in body


def test_a_windows_path_is_cut(tmp_path):
    body = support.crash_record(ValueError(r"cannot read C:\Users\bob\code\keys.py now"), None)[-1]
    assert "keys.py" not in body and "bob" not in body


def test_an_ordinary_message_survives(tmp_path):
    text = "unsupported operand 'int' and 'NoneType' for 'census'"
    body = support.crash_record(TypeError(text), None)[-1]
    assert text in body
    assert (
        "KeyError: 'config.yaml'".split(": ")[1]
        in support.crash_record(KeyError("config.yaml"), None)[-1]
    )


def test_the_crash_file_is_not_written_through_a_link(monkeypatch, tmp_path):
    elsewhere = tmp_path / "elsewhere.txt"
    elsewhere.write_text("kept\n")
    here = tmp_path / "cwd"
    here.mkdir()
    (here / support.CRASH_NAME).symlink_to(elsewhere)
    monkeypatch.chdir(here)
    cli._crashed(ValueError("x"), None)
    assert elsewhere.read_text() == "kept\n"


def test_a_secret_with_a_slash_is_removed_whole(monkeypatch):
    # The path filter must not cut a secret at its slash before the scrub sees it whole.
    monkeypatch.setenv("MY_API_TOKEN", "notreal-first/notreal-second")
    record = support.crash_record(RuntimeError("token notreal-first/notreal-second failed"), None)
    message = record[-1]
    assert "notreal-first" not in message
    assert "notreal-second" not in message


def _body(message, repo=None):
    lines = support.crash_record(ValueError(message), repo)
    return next(line for line in lines if line.startswith("message: "))[len("message: ") :]


def test_an_unquoted_path_with_spaces_leaks_no_word_of_it():
    body = _body("cannot open /tmp/x/my secret plan.pem")
    assert body == "cannot open <path>"
    for word in ("secret", "plan", "pem"):
        assert word not in body


def test_a_repository_path_with_spaces_leaks_no_word_of_it(tmp_path):
    repo = tmp_path / "client repo"
    body = _body(f"bad file {repo}/sub dir/key.pem", repo)
    assert body == "bad file <repo>"
    assert "dir" not in body and "key" not in body


def test_a_relative_path_leaks_no_word_of_it():
    body = _body("failed on src/payments/x.py line")
    assert "payments" not in body and "x.py" not in body and "src" not in body


def test_a_quoted_path_stops_at_its_quote():
    assert _body("cannot open '/a/b c.txt' now") == "cannot open <path> now"


def test_messages_without_a_path_are_unchanged():
    for text in (
        "unsupported operand type(s) for +: 'int' and 'NoneType'",
        "KeyError: 'census'",
        "a plain sentence with no slash",
    ):
        assert _body(text) == text


def test_the_crash_file_is_opened_in_binary_mode_where_the_platform_has_it(monkeypatch, tmp_path):
    monkeypatch.setattr(os, "O_BINARY", 0x8000, raising=False)
    seen = []
    real_open = os.open

    def spy(path, flags, *args, **kwargs):
        seen.append(flags)
        return real_open(path, flags & ~0x8000, *args, **kwargs)

    monkeypatch.setattr(os, "open", spy)
    cli._crashed(ValueError("x"), tmp_path)
    assert seen and all(flags & 0x8000 for flags in seen)
    data = (tmp_path / support.CRASH_NAME).read_bytes()
    assert b"\r\n" not in data and data.endswith(b"\n")


def test_a_very_long_message_is_handled_quickly():
    import time

    started = time.monotonic()
    _body("a" * 200_000)
    _body("a/" * 100_000)
    assert time.monotonic() - started < 1


def test_a_path_with_an_apostrophe_leaks_no_word_of_it():
    body = _body("cannot open /tmp/it's secret plan.pem")
    assert body == "cannot open <path>"


def test_a_lone_tilde_is_not_a_path():
    assert _body("took ~5 min then failed: KeyError 'x'") == "took ~5 min then failed: KeyError 'x'"
    assert _body("bad operand type for unary ~: 'str'") == "bad operand type for unary ~: 'str'"
    assert _body("cannot open ~/my notes.txt") == "cannot open <path>"


def test_a_secret_cut_by_the_first_trim_never_leaves_a_piece(monkeypatch):
    # The message is trimmed before the scrub; a secret cut by that trim must not survive in part.
    value = "notreal-" * 10
    monkeypatch.setenv("MY_API_TOKEN", value)
    record = support.crash_record(RuntimeError(" ".join([value] * 20)), None)
    assert "notreal" not in record[-1]


def test_one_huge_word_cut_by_the_first_trim_is_dropped_whole():
    record = support.crash_record(RuntimeError("notreal" * 300), None)
    assert "notreal" not in record[-1]
