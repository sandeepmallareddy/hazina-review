"""The blob pass: secrets and binary weight across history."""

import subprocess

from hazina_scan import notes, objects
from tests.conftest import _git, make_repo

# Built at run time so no complete token sits in a committed file.
AWS = "AKIA" + "ABCDEFGHIJKLMNOP"
PEM = "-----BEGIN RSA " + "PRIVATE KEY-----"
GITHUB = "gh" + "p_" + "a1B2" * 9
SLACK = "xox" + "b-" + "1111111111-2222222222-abcdefghijklmnop"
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


def test_a_large_text_file_is_sized_and_scanned(repo_builder):
    big = ("x" * 99 + "\n") * 30_000 + AWS + "\n"
    repo = history(repo_builder, {"big.txt": big})
    out = objects.collect(repo, 60)
    assert out["largest_blob_bytes"] == len(big) > 1_000_000
    assert out["secret_findings_history"] == 1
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
        SLACK,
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
        f"{SLACK} AIza{'A' * 35} {jwt}".encode(),
        f"{jwt}{AWS}".encode(),
        (b"AKIA short " + b"gh" + b"p_tooshort " + b"sk_" + b"live_x"),
        b"\0\1\2" + AWS.encode(),
    ]
    for sample in samples:
        separate = sum(len(p.findall(sample)) for p in objects.SECRET_PATTERNS)
        assert objects.count_secrets(sample) == separate, sample


# --- the wider secret scan -------------------------------------------------------------------


def commit_bytes(repo, name, data: bytes, msg="add"):
    (repo / name).write_bytes(data)
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", msg)


def test_a_utf16_file_is_scanned_for_secrets(repo_builder):
    repo = history(repo_builder, {"a.txt": "hello\n"})
    commit_bytes(repo, "le.txt", f"key={AWS}\n".encode("utf-16"))
    commit_bytes(repo, "be.txt", b"\xfe\xff" + f"k={PEM}\n".encode("utf-16-be"))
    out = objects.collect(repo, 60)
    assert out["secret_findings_history"] == 2 and out["secret_findings_head"] == 2
    assert out["secret_blobs_history"] == 2


def test_a_key_at_the_end_of_a_large_text_file_is_found(repo_builder):
    big = ("x" * 99 + "\n") * 12_000 + AWS + "\n"
    repo = history(repo_builder, {"big.txt": big})
    out = objects.collect(repo, 60)
    assert len(big) > objects.SCAN_LIMIT
    assert out["secret_findings_history"] == 1 and out["secret_findings_head"] == 1
    assert out["binary_blobs_history"] == 0


def test_a_key_across_a_chunk_edge_is_counted_once_for_every_offset(tmp_path, monkeypatch):
    monkeypatch.setattr(objects, "SCAN_LIMIT", 1_000)
    monkeypatch.setattr(objects, "_BLOCK", 1_000)
    seen = set()
    for pad in (7_985, 7_995, 8_000, 8_990, 9_000, 9_005):
        big = "x" * pad + " " + AWS + " " + "y" * 3_000 + "\n"
        repo = make_repo(tmp_path, {"big.txt": big}, None, None, f"r{pad}")
        seen.add(objects.collect(repo, 60)["secret_findings_history"])
    assert seen == {1}


def test_text_past_the_scan_cap_is_not_scanned_and_says_so(repo_builder, monkeypatch):
    monkeypatch.setattr(objects, "SCAN_LIMIT", 1_000)
    monkeypatch.setattr(objects, "_BLOCK", 1_000)
    monkeypatch.setattr(objects, "SCAN_CAP", 10_000)
    big = "x" * 12_000 + " " + AWS + "\n"
    repo = history(repo_builder, {"big.txt": big})
    with notes.collecting() as collected:
        out = objects.collect(repo, 60)
    assert out["secret_findings_history"] == 0 and out["objects_complete"] is True
    assert [n.code for n in collected.items()] == ["objects.scan_capped"]


def test_every_private_key_header_matches(repo_builder):
    heads = ["", "RSA ", "EC ", "DSA ", "OPENSSH ", "ENCRYPTED ", "PGP "]
    lines = []
    for h in heads:
        tail = " BLOCK" if h == "PGP " else ""
        lines.append(f"-----BEGIN {h}" + "PRIV" + f"ATE KEY{tail}-----")
    repo = history(repo_builder, {"keys.txt": "\n".join(lines) + "\n"})
    assert objects.collect(repo, 60)["secret_findings_history"] == len(heads)


def test_more_token_kinds_match():
    samples = [
        "github_" + "pat_" + "A" * 22 + "_" + "b" * 59,
        "rk_" + "live_" + "x" * 24,
        "sk-" + "proj-" + "aB3_" * 12,
        "sk-" + "A" * 20 + "T3Blb" + "kFJ" + "B" * 20,
        "xox" + "p-" + "1111111111-2222222222-3333333333-abcdef0123",
        "xox" + "a-" + "1111111111-2222222222-abcdefghij",
    ]
    for sample in samples:
        assert objects.count_secrets(f" {sample} ".encode()) == 1, sample


JWT = "ey" + "J" + "a" * 12 + ".ey" + "J" + "b" * 12 + "." + "c" * 12


def test_a_token_in_a_documentation_file_is_not_a_secret(repo_builder):
    repo = history(repo_builder, {"README.md": f"use {JWT}\n", "docs/a.rst": f"{JWT} 1\n"})
    commit_bytes(repo, "notes.txt", f"{JWT} 2\n".encode())
    commit_bytes(repo, "guide.adoc", f"{JWT} 3\n".encode())
    assert objects.collect(repo, 60)["secret_findings_history"] == 0


def test_a_token_in_code_or_config_still_counts(repo_builder):
    repo = history(repo_builder, {"app.js": f"const t = '{JWT}'\n", "cfg.json": f"{JWT} 4\n"})
    assert objects.collect(repo, 60)["secret_findings_history"] == 2


def test_a_real_key_in_a_documentation_file_still_counts(repo_builder):
    repo = history(repo_builder, {"README.md": f"{AWS}\n"})
    assert objects.collect(repo, 60)["secret_findings_history"] == 1


def lfs_pointer(size: int) -> bytes:
    return (
        b"version https://git-lfs.github.com/spec/v1\n"
        b"oid sha256:" + b"a" * 64 + b"\n"
        b"size " + str(size).encode() + b"\n"
    )


def test_an_lfs_pointer_counts_its_declared_size_as_binary(repo_builder):
    repo = history(repo_builder, {"a.txt": "hello\n"})
    commit_bytes(repo, "video.mp4", lfs_pointer(5_000_000))
    out = objects.collect(repo, 60)
    assert out["binary_blobs_history"] == 1
    assert out["binary_bytes_history"] == out["binary_bytes_head"] == 5_000_000
    assert out["secret_findings_history"] == 0


def test_a_deleted_lfs_pointer_is_history_weight_only(repo_builder):
    repo = history(repo_builder, {"a.txt": "hello\n"})
    commit_bytes(repo, "v.bin", lfs_pointer(777))
    _git(repo, "rm", "-q", "v.bin")
    _git(repo, "commit", "-q", "-m", "rm")
    out = objects.collect(repo, 60)
    assert (out["binary_bytes_history"], out["binary_bytes_head"]) == (777, 0)


def test_a_text_file_that_only_mentions_lfs_is_not_a_pointer(repo_builder):
    repo = history(repo_builder, {"a.txt": "version https://git-lfs.github.com/spec/v1\nsize x\n"})
    assert objects.collect(repo, 60)["binary_blobs_history"] == 0


# --- fix round 1 ---------------------------------------------------------------------------


def _blocked(monkeypatch):
    monkeypatch.setattr(objects, "SCAN_LIMIT", 1_000)
    monkeypatch.setattr(objects, "_BLOCK", 1_000)


def test_a_variable_length_token_cut_by_a_block_edge_counts_once(tmp_path, monkeypatch):
    _blocked(monkeypatch)
    token = GITHUB + "b2C3"  # 40 + 6 characters after the prefix
    seen = set()
    for pad in range(7_950, 8_000, 3):
        big = "x" * pad + " " + token + " " + "y" * 3_000 + "\n"
        repo = make_repo(tmp_path, {"big.txt": big}, None, None, f"v{pad}")
        seen.add(objects.collect(repo, 60)["secret_findings_history"])
    assert seen == {1}


def test_a_token_ending_exactly_on_a_block_edge_counts_once(tmp_path, monkeypatch):
    _blocked(monkeypatch)
    for i, end in enumerate((8_000, 9_000)):
        big = "x" * (end - len(GITHUB) - 1) + " " + GITHUB + " " + "y" * 3_000 + "\n"
        repo = make_repo(tmp_path, {"big.txt": big}, None, None, f"e{i}")
        assert objects.collect(repo, 60)["secret_findings_history"] == 1


def test_a_key_id_followed_by_more_letters_across_an_edge_is_not_a_key(tmp_path, monkeypatch):
    _blocked(monkeypatch)
    for i, pad in enumerate((7_977, 7_978, 7_979)):
        big = "x" * pad + " " + AWS + "ZZZZ " + "y" * 3_000 + "\n"
        repo = make_repo(tmp_path, {"big.txt": big}, None, None, f"z{i}")
        assert objects.collect(repo, 60)["secret_findings_history"] == 0


def test_a_run_of_eyj_pieces_does_not_make_the_jwt_scan_slow():
    import time

    run = (b"-eyJ" + b"a" * 50) * 20_000  # about 1 MB
    start = time.monotonic()
    assert objects.count_secrets(run * 4) == 0
    assert time.monotonic() - start < 1.0
    assert objects.count_secrets(f"x {JWT} y".encode()) == 1


def test_an_absurd_lfs_size_is_not_a_pointer(repo_builder):
    repo = history(repo_builder, {"a.txt": "hello\n"})
    commit_bytes(repo, "huge.bin", lfs_pointer(10**21))
    assert objects.collect(repo, 60)["binary_blobs_history"] == 0
    commit_bytes(repo, "ok.bin", lfs_pointer(2**63 - 1))
    assert objects.collect(repo, 60)["binary_bytes_history"] == 2**63 - 1


def test_the_documentation_example_aws_keys_are_not_secrets():
    for example in ("AKIA" + "IOSFODNN7" + "EXAMPLE", "AKIA" + "I44QH8DHB" + "EXAMPLE"):
        assert objects.count_secrets(f" {example} ".encode()) == 0
    assert objects.count_secrets(f" {AWS} ".encode()) == 1


def test_a_slack_placeholder_is_not_a_token():
    for fake in ("xox" + "b-your-bot-token", "xox" + "b-not-a-real-token", "xox" + "b-1234567890"):
        assert objects.count_secrets(f" {fake} ".encode()) == 0, fake
    assert objects.count_secrets(f" {SLACK} ".encode()) == 1


def test_older_and_workspace_slack_tokens_are_counted():
    shapes = [
        "xox" + "a-" + "2-" + "1111111111-2222222222-abcdefghij",  # workspace token
        "xox" + "b-" + "11111111111-" + "a" * 24,  # one-id bot token
        "xox" + "p-" + "1111111111-2222222222-3333333333-abcdef0123",
    ]
    for shape in shapes:
        assert objects.count_secrets(f" {shape} ".encode()) == 1, shape
    assert objects.count_secrets(b" xoxb-your-bot-token ") == 0
