"""The authenticity block, on repositories built to hit each count once."""

import subprocess

import pytest

from hazina_scan import ai_identities, authenticity, schema, vocab
from hazina_scan import orchestrator as orc
from tests.conftest import AI_EMAIL, AI_NAME, AI_TRAILER, _git

KEYS = {
    "files_scanned", "comment_ratio_median", "comment_length_mean", "comment_outlier_files",
    "restating_hits", "unevidenced_claim_hits", "llm_marker_hits", "generated_marker_hits",
    "mock_assertion_count", "real_assertion_count", "explicit_ai_coauthor_ratio",
    "top_contributor_share", "reachable_to_head_ratio", "initial_commit_share",
}  # fmt: skip
RATIOS = KEYS - {
    "files_scanned", "comment_outlier_files", "restating_hits", "unevidenced_claim_hits",
    "llm_marker_hits", "generated_marker_hits", "mock_assertion_count", "real_assertion_count",
}  # fmt: skip


def test_returns_exactly_the_fourteen_keys(repo_builder):
    assert set(authenticity.collect(repo_builder({"a.py": "x = 1\n"}))) == KEYS


def test_a_comment_that_restates_the_code_is_a_restating_hit(repo_builder):
    repo = repo_builder({"a.py": "i = 0\n# increment i\ni += 1\n# because the API is 1-based\n"})
    out = authenticity.collect(repo)
    assert out["restating_hits"] == 1
    assert out["files_scanned"] == 1


def test_a_claim_the_code_cannot_support_is_counted(repo_builder):
    repo = repo_builder({"a.py": "# production-ready, battle-tested\nx = 1\n"})
    assert authenticity.collect(repo)["unevidenced_claim_hits"] == 1


def test_markers_are_read_in_the_first_forty_lines_only(repo_builder):
    marker = "# Generated " + "with " + AI_NAME + "\n"
    late = "x = 1\n" * 40 + marker + "# DO NOT EDIT\n"
    repo = repo_builder({"early.py": marker + "# DO NOT EDIT\nx = 1\n", "late.py": late})
    out = authenticity.collect(repo)
    assert out["llm_marker_hits"] == 1
    assert out["generated_marker_hits"] == 1


def test_mock_and_real_assertions_are_counted_in_test_files_only(repo_builder):
    repo = repo_builder(
        {
            "tests/test_a.py": "def test_a():\n    assert mock.called\n    assert x == 3\n",
            "src/app.py": "assert y == 1\n",
        }
    )
    out = authenticity.collect(repo)
    assert out["mock_assertion_count"] == 1
    assert out["real_assertion_count"] == 2  # `assert mock.called` also opens with `assert`


def test_a_file_without_a_source_suffix_is_not_read(repo_builder):
    repo = repo_builder({"a.py": "x = 1\n"})
    (repo / "blob.png").write_bytes(b"# increment i\n\x00\x01\x02")
    out = authenticity.collect(repo)
    assert out["files_scanned"] == 1
    assert out["restating_hits"] == 0


def test_a_source_file_holding_nul_bytes_is_still_read(repo_builder):
    repo = repo_builder({"a.py": "x = 1\n"})
    (repo / "odd.py").write_bytes(b"# increment i\n\x00\x01\x02\n")
    out = authenticity.collect(repo)
    assert out["files_scanned"] == 2
    assert out["restating_hits"] == 1


def test_a_linked_file_and_a_skipped_folder_are_not_read(repo_builder, tmp_path):
    outside = tmp_path / "outside.py"
    outside.write_text("# increment i\n")
    repo = repo_builder({"a.py": "x = 1\n", "node_modules/m.py": "# increment i\n"})
    (repo / "link.py").symlink_to(outside)
    out = authenticity.collect(repo)
    assert out["files_scanned"] == 1
    assert out["restating_hits"] == 0


def test_comment_density_outliers_need_a_dozen_files(repo_builder):
    files = {f"f{i}.py": "x = 1\ny = 2\nz = 3\nw = 4\n" for i in range(12)}
    files["noisy.py"] = "# a\n# b\n# c\nx = 1\n"
    repo = repo_builder(files)
    out = authenticity.collect(repo)
    assert out["files_scanned"] == 13
    assert out["comment_ratio_median"] == 0.0
    assert out["comment_outlier_files"] == 1
    few = authenticity.collect(repo_builder({"noisy.py": "# a\nx = 1\n"}, name="few"))
    assert few["comment_outlier_files"] is None


def _commits(n_main, n_other):
    commits = [{"msg": f"m{i}", "files": {f"m{i}.py": "1\n"}} for i in range(n_main)]
    commits += [
        {"msg": f"o{i}", "files": {f"o{i}.py": "1\n"}, "name": "Dev Two", "email": "d2@example.com"}
        for i in range(n_other)
    ]
    return commits


def test_the_top_contributor_share_is_the_biggest_authors_part(repo_builder):
    out = authenticity.collect(repo_builder({}, commits=_commits(9, 1)))
    assert out["top_contributor_share"] == 0.9


def test_an_empty_repository_has_no_ratio(tmp_path):
    repo = tmp_path / "empty"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "main")
    out = authenticity.collect(repo)
    assert {k: out[k] for k in RATIOS} == {k: None for k in RATIOS}
    assert out["files_scanned"] == 0


def test_a_folder_that_is_not_a_repository_has_no_history_ratio(tmp_path):
    (tmp_path / "a.py").write_text("x = 1\n")
    out = authenticity.collect(tmp_path)
    assert out["files_scanned"] == 1
    for key in ("explicit_ai_coauthor_ratio", "top_contributor_share",
                "reachable_to_head_ratio", "initial_commit_share"):  # fmt: skip
        assert out[key] is None


def test_the_coauthor_ratio_counts_an_ai_trailer_and_not_a_surname(repo_builder):
    other = "Co-authored-" + "by: Ann Campbell <ann@example.com>"
    repo = repo_builder(
        {},
        commits=[
            {"msg": "a", "files": {"a.py": "1\n"}},
            {"msg": f"b\n\n{AI_TRAILER}", "files": {"b.py": "1\n"}},
            {"msg": f"c\n\n{other}", "files": {"c.py": "1\n"}},
            {"msg": f"d\n\nmentions {AI_NAME} in the body", "files": {"d.py": "1\n"}},
        ],
    )
    assert authenticity.collect(repo)["explicit_ai_coauthor_ratio"] == 0.25


def test_the_path_ratios_describe_the_history(repo_builder):
    repo = repo_builder(
        {},
        commits=[
            {"msg": "one", "files": {"keep.py": "1\n", "caf\xe9.py": "1\n", "gone.py": "1\n"}},
            {"msg": "two", "files": {"new.py": "1\n"}},
        ],
    )
    (repo / "gone.py").unlink()
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "three")
    out = authenticity.collect(repo)
    # head: keep, café, new. Ever seen: those plus gone. First commit held keep, café, gone.
    assert out["reachable_to_head_ratio"] == round(4 / 3, 4)
    assert out["initial_commit_share"] == round(2 / 3, 4)


def test_a_shallow_clone_answers_neither_path_ratio(repo_builder, tmp_path):
    repo = repo_builder({}, commits=_commits(3, 0))
    shallow = tmp_path / "shallow"
    subprocess.run(
        ["git", "clone", "-q", "--depth", "1", f"file://{repo}", str(shallow)], check=True
    )
    out = authenticity.collect(shallow)
    assert out["reachable_to_head_ratio"] is None
    assert out["initial_commit_share"] is None
    assert out["top_contributor_share"] == 1.0


def test_a_spent_budget_reports_nothing_instead_of_a_part(repo_builder):
    repo = repo_builder({"a.py": "# increment i\n"}, commits=_commits(2, 0))
    out = authenticity.collect(repo, 0.0)
    assert set(out) == KEYS
    assert all(value is None for value in out.values())


def test_a_walk_that_runs_out_of_time_reports_no_file_counts(repo_builder, monkeypatch):
    repo = repo_builder({"a.py": "# increment i\n", "b.py": "x = 1\n", "c.py": "y = 2\n"})
    state = {"calls": 0}

    def two_files_worth(self):
        state["calls"] += 1
        return 100.0 if state["calls"] <= 2 else -1.0

    monkeypatch.setattr(authenticity._Clock, "left", two_files_worth)
    out = authenticity.collect(repo, 500.0)
    assert out["files_scanned"] is None and out["restating_hits"] is None


def test_the_path_cap_gives_no_ratio_rather_than_a_floor(repo_builder, monkeypatch):
    repo = repo_builder({}, commits=_commits(5, 0))
    monkeypatch.setattr(authenticity, "_MAX_PATHS", 3)
    out = authenticity.collect(repo)
    assert out["reachable_to_head_ratio"] is None
    assert out["initial_commit_share"] is None


def test_the_one_source_list_is_shared():
    assert authenticity.vocab.SOURCE_SUFFIXES is vocab.SOURCE_SUFFIXES
    assert ".py" in vocab.SOURCE_SUFFIXES


def test_the_identity_patterns_have_one_home():
    assert authenticity.ai_identities is ai_identities
    assert ai_identities.is_ai("Dev <" + AI_EMAIL + ">")
    assert not ai_identities.is_ai(AI_NAME + " <c@example.com>")


def test_the_orchestrator_writes_the_block(repo_builder):
    repo = repo_builder({"a.py": "x = 1\n"}, commits=_commits(2, 0))
    _, measurement = orc.measure(repo)
    block = measurement["ext_signals"]["authenticity"]
    assert set(block) == KEYS
    assert block["files_scanned"] == 3  # a.py and the two commits' files


def test_the_schema_declares_the_block_field_for_field():
    assert set(schema._AUTHENTICITY.fields) == KEYS


@pytest.mark.parametrize("repo_files", [{"a.py": "x = 1\n"}])
def test_nothing_but_numbers_leave(repo_builder, repo_files):
    out = authenticity.collect(repo_builder(repo_files))
    assert all(v is None or isinstance(v, (int, float)) for v in out.values())
