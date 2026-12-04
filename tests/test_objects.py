"""The blob pass: secrets and binary weight across history."""

import subprocess

from hazina_scan import objects
from tests.conftest import _git

# Built at run time so no complete token sits in a committed file.
AWS = "AKIA" + "ABCDEFGHIJKLMNOP"
PEM = "-----BEGIN RSA " + "PRIVATE KEY-----"
GITHUB = "gh" + "p_" + "a1B2" * 9
STRIPE = "sk_" + "live_" + "x" * 24
PNG = b"\x89PNG\r\n\x1a\n" + b"\0" * 8 + bytes(range(256)) * 7 + b"\0" * 100


def history(repo_builder, *steps):
    return repo_builder({}, commits=[{"msg": f"c{i}", "files": f} for i, f in enumerate(steps)])


def test_a_key_added_then_deleted_is_found_in_history_only(repo_builder, tmp_path):
    repo = history(repo_builder, {"cfg.txt": f"key={AWS}\n"})
    (repo / "cfg.txt").write_text("key=none\n")
    _git(repo, "commit", "-q", "-am", "scrub")
    out = objects.collect(repo, 60)
    assert out["secret_findings_history"] == 1
    assert out["secret_blobs_history"] == 1
    assert out["secret_findings_head"] == 0
    assert out["objects_complete"] is True and out["objects_reason"] is None


def test_a_key_still_at_head_counts_in_both(repo_builder):
    repo = history(repo_builder, {"a.txt": f"{PEM}\nabc\n", "b.txt": f"t={GITHUB} {STRIPE}\n"})
    out = objects.collect(repo, 60)
    assert out["secret_findings_head"] == 3 and out["secret_findings_history"] == 3
    assert out["secret_blobs_history"] == 2


def test_one_blob_with_two_keys_is_two_findings_in_one_blob(repo_builder):
    repo = history(repo_builder, {"a.txt": f"{AWS}\n{PEM}\n{AWS}\n"})
    out = objects.collect(repo, 60)
    assert out["secret_findings_history"] == 3 and out["secret_findings_head"] == 3
    assert out["secret_blobs_history"] == 1


def test_the_same_content_in_two_commits_counts_once(repo_builder):
    repo = history(repo_builder, {"a.txt": f"{AWS}\n"}, {"b.txt": f"{AWS}\n"}, {"c.txt": "x\n"})
    out = objects.collect(repo, 60)
    assert out["secret_findings_history"] == 1 and out["secret_findings_head"] == 1


def test_a_token_inside_a_longer_word_does_not_match(repo_builder):
    repo = history(repo_builder, {"a.txt": f"XX{AWS}\n{AWS}YY\nnot{GITHUB}\n"})
    out = objects.collect(repo, 60)
    assert out["secret_findings_history"] == 0


def test_a_png_is_binary_weight(repo_builder, tmp_path):
    repo = history(repo_builder, {"a.txt": "hello\n"})
    (repo / "logo.png").write_bytes(b"\x89PNG\0" + b"\1" * 2043)
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "png")
    out = objects.collect(repo, 60)
    assert out["binary_blobs_history"] == 1
    assert out["binary_bytes_history"] == 2048
    assert out["binary_bytes_head"] == 2048
    assert out["largest_blob_bytes"] == 2048


def test_a_deleted_binary_is_history_weight_not_head_weight(repo_builder):
    repo = history(repo_builder, {"a.txt": "hello\n"})
    (repo / "logo.bin").write_bytes(b"\0" * 100)
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "bin")
    _git(repo, "rm", "-q", "logo.bin")
    _git(repo, "commit", "-q", "-m", "rm")
    out = objects.collect(repo, 60)
    assert (out["binary_bytes_history"], out["binary_bytes_head"]) == (100, 0)


def test_a_large_text_file_is_sized_and_not_scanned(repo_builder):
    big = ("x" * 99 + "\n") * 30_000 + AWS + "\n"
    repo = history(repo_builder, {"big.txt": big})
    out = objects.collect(repo, 60)
    assert out["largest_blob_bytes"] == len(big) > 1_000_000
    assert out["secret_findings_history"] == 0
    assert out["binary_blobs_history"] == 0


def test_a_large_binary_is_still_counted_as_binary(repo_builder):
    repo = history(repo_builder, {"a.txt": "hi\n"})
    (repo / "blob.bin").write_bytes(b"\0" * 3_000_000)
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "bin")
    out = objects.collect(repo, 60)
    assert out["binary_bytes_history"] == out["binary_bytes_head"] == 3_000_000


def test_a_spent_budget_gives_no_counts(repo_builder):
    out = objects.collect(history(repo_builder, {"a.txt": "x\n"}), 0)
    assert out["objects_reason"] == "budget" and out["objects_complete"] is False
    assert all(out[k] is None for k in objects._KEYS)


def test_a_folder_that_is_not_a_repo(tmp_path):
    plain = tmp_path / "plain"
    plain.mkdir()
    out = objects.collect(plain, 60)
    assert out["objects_reason"] == "not_a_repo" and out["objects_complete"] is False
    assert all(out[k] is None for k in objects._KEYS)


def test_a_shallow_clone_gives_no_counts(repo_builder, tmp_path):
    repo = history(repo_builder, {"a.txt": "1\n"}, {"a.txt": "2\n"})
    clone = tmp_path / "clone"
    subprocess.run(["git", "clone", "-q", "--depth", "1", f"file://{repo}", str(clone)], check=True)
    out = objects.collect(clone, 60)
    assert out["objects_reason"] == "shallow" and out["objects_complete"] is False
    assert all(out[k] is None for k in objects._KEYS)


def test_the_output_is_counts_only(repo_builder):
    out = objects.collect(history(repo_builder, {"a.txt": f"{AWS}\n"}), 60)
    assert all(v is None or isinstance(v, (int, bool, str)) for v in out.values())
    assert AWS not in repr(out)


def test_the_pattern_set_matches_each_kind():
    samples = [
        AWS,
        PEM,
        GITHUB,
        "xox" + "b-" + "1234567890-abc",
        STRIPE,
        "AI" + "za" + "A" * 35,
        "ey" + "J" + "a" * 12 + ".ey" + "J" + "b" * 12 + "." + "c" * 12,
    ]
    for sample in samples:
        assert any(p.search(f" {sample} ".encode()) for p in objects.SECRET_PATTERNS), sample


def test_a_failed_git_process_is_git_failed_not_budget(repo_builder, monkeypatch):
    repo = history(repo_builder, {"a.txt": "x\n"})
    real = objects.subprocess.Popen

    def broken(argv, *a, **kw):
        if "--batch" in argv:
            argv = [*argv[:-1], "--no-such-option"]
        return real(argv, *a, **kw)

    monkeypatch.setattr(objects.subprocess, "Popen", broken)
    out = objects.collect(repo, 60)
    assert out["objects_reason"] == "git_failed" and out["objects_complete"] is False
    assert all(out[k] is None for k in objects._KEYS)


def test_git_that_cannot_start_is_git_failed(repo_builder, monkeypatch):
    repo = history(repo_builder, {"a.txt": "x\n"})

    real = objects.subprocess.Popen

    def refuse(argv, *a, **kw):
        if "rev-list" in argv:
            raise OSError("no git")
        return real(argv, *a, **kw)

    monkeypatch.setattr(objects.subprocess, "Popen", refuse)
    assert objects.collect(repo, 60)["objects_reason"] == "git_failed"


def test_our_own_timer_is_budget(repo_builder, monkeypatch):
    repo = history(repo_builder, {"a.txt": "x\n"})
    real = objects.subprocess.Popen

    def slow(argv, *a, **kw):
        if "--batch" in argv:
            return real(["sleep", "30"], *a, **kw)
        return real(argv, *a, **kw)

    monkeypatch.setattr(objects.subprocess, "Popen", slow)
    monkeypatch.setattr(objects, "_limit", lambda clock: 0.3)
    out = objects.collect(repo, 60)
    assert out["objects_reason"] == "budget" and out["objects_complete"] is False


def test_a_partial_clone_gives_no_counts(repo_builder):
    repo = history(repo_builder, {"a.txt": "x\n"})
    _git(repo, "config", "extensions.partialClone", "origin")
    out = objects.collect(repo, 60)
    assert out["objects_reason"] == "partial_clone" and out["objects_complete"] is False
    assert out["secret_findings_head"] is None


def test_a_promisor_remote_gives_no_counts(repo_builder):
    repo = history(repo_builder, {"a.txt": "x\n"})
    _git(repo, "config", "remote.origin.promisor", "true")
    assert objects.collect(repo, 60)["objects_reason"] == "partial_clone"


def test_the_anchored_scan_counts_the_same_as_the_seven_patterns():
    jwt = "ey" + "J" + "a" * 12 + ".ey" + "J" + "b" * 12 + "." + "c" * 12
    samples = [
        b"",
        b"nothing here",
        f"{AWS} {AWS}\n{PEM}\n".encode(),
        f"x{AWS}x {GITHUB} gho_{'z' * 36} {STRIPE}".encode(),
        f"xoxb-1234567890 AIza{'A' * 35} {jwt}".encode(),
        f"{jwt}{AWS}".encode(),
        (b"AKIA short " + b"gh" + b"p_tooshort " + b"sk_" + b"live_x"),
        b"\0\1\2" + AWS.encode(),
    ]
    for sample in samples:
        separate = sum(len(p.findall(sample)) for p in objects.SECRET_PATTERNS)
        assert objects.count_secrets(sample) == separate, sample
