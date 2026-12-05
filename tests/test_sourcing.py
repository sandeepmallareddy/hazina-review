"""The sourcing block, on repositories built to hit each rule once."""

import subprocess
from collections import Counter
from datetime import date

from hazina_scan import orchestrator as orc
from hazina_scan import schema, sourcing
from tests.conftest import AI_NAME, AI_TRAILER, _git

OLD, NEW = "2024-06-01T10:00:00+00:00", "2025-03-01T10:00:00+00:00"
KEYS = {
    "history_shallow", "history_single_commit", "ai_authored_commit_count",
    "ai_authored_commit_share", "ai_coauthored_commit_count", "ai_agent_commit_count",
    "pr_merged_count", "loc_blamed", "loc_written_since_2025_02",
    "loc_written_since_2025_02_share", "loc_age_complete", "seeded_database",
    "seed_file_count", "loc_first_party", "loc_third_party", "loc_generated",
}  # fmt: skip


def public(repo, budget=60):
    out = sourcing.collect(repo, budget)
    out.pop("_line_dates")
    out.pop("_line_dates_complete")
    return out


def two_dates(repo_builder, path="src/app.py"):
    return repo_builder(
        {},
        commits=[
            {"msg": "one", "files": {path: "a = 1\nb = 2\nc = 3\n"}, "date": OLD},
            {"msg": "two", "files": {path: "a = 1\nb = 2\nc = 3\nd = 4\ne = 5\n"}, "date": NEW},
        ],
    )


def test_returns_exactly_the_sixteen_keys(repo_builder):
    assert set(public(two_dates(repo_builder))) == KEYS


def test_ai_coauthor_trailers_are_counted(repo_builder):
    repo = repo_builder(
        {},
        commits=[
            {"msg": "a", "files": {"a.py": "1\n"}},
            {"msg": f"b\n\n{AI_TRAILER}", "files": {"b.py": "1\n"}},
            {"msg": "c", "files": {"c.py": "1\n"}},
            {"msg": f"d\n\n{AI_TRAILER}", "files": {"d.py": "1\n"}},
        ],
    )
    out = public(repo)
    assert out["ai_coauthored_commit_count"] == 2
    assert out["ai_authored_commit_count"] == 2
    assert out["ai_authored_commit_share"] == 0.5
    assert out["ai_agent_commit_count"] == 0


def test_an_ai_account_as_author_is_an_agent_commit(repo_builder):
    repo = repo_builder(
        {},
        commits=[
            {"msg": "a", "files": {"a.py": "1\n"}},
            {"msg": "b", "files": {"b.py": "1\n"}, "name": "Copilot", "email": "x@example.com"},
            {"msg": "c", "files": {"c.py": "1\n"}, "name": AI_NAME, "email": "c@example.com"},
        ],
    )
    out = public(repo)
    assert out["ai_agent_commit_count"] == 1  # a bare first name is a person
    assert out["ai_coauthored_commit_count"] == 0


def test_lines_are_dated_by_when_they_were_written(repo_builder):
    out = public(two_dates(repo_builder))
    assert out["loc_blamed"] == 5
    assert out["loc_written_since_2025_02"] == 2
    assert out["loc_written_since_2025_02_share"] == 0.4
    assert out["loc_age_complete"] is True
    assert out["history_shallow"] is False
    assert out["history_single_commit"] is False


def test_line_dates_are_private_and_per_day(repo_builder):
    out = sourcing.collect(two_dates(repo_builder), 60)
    assert out["_line_dates"] == Counter({date(2024, 6, 1): 3, date(2025, 3, 1): 2})
    assert out["_line_dates_complete"] is True


def test_blame_line_dates_directly(repo_builder):
    repo = two_dates(repo_builder)
    days, complete = sourcing.blame_line_dates(repo, ["src/app.py"], 60)
    assert complete and sum(days.values()) == 5
    days, complete = sourcing.blame_line_dates(repo, ["src/app.py", "nope.py"], 60)
    assert not complete


def test_blank_lines_are_not_counted(repo_builder):
    repo = repo_builder(
        {}, commits=[{"msg": "one", "files": {"a.py": "a = 1\n\n   \nb = 2\n"}}, {"msg": "t"}]
    )
    assert public(repo)["loc_blamed"] == 2


def test_shallow_clone_is_not_measured(repo_builder, tmp_path):
    src = two_dates(repo_builder)
    dest = tmp_path / "shallow"
    subprocess.run(["git", "clone", "-q", "--depth", "1", f"file://{src}", str(dest)], check=True)
    out = public(dest)
    assert out["history_shallow"] is True
    for key in ("loc_blamed", "pr_merged_count", "ai_authored_commit_count",
                "loc_written_since_2025_02", "loc_written_since_2025_02_share"):  # fmt: skip
        assert out[key] is None, key
    assert out["loc_age_complete"] is False
    assert out["loc_first_party"] == 5  # the checkout itself is still read


def test_single_commit_is_not_dated(repo_builder):
    out = public(repo_builder({"a.py": "a = 1\n"}))
    assert out["history_single_commit"] is True
    assert out["loc_blamed"] is None
    assert out["loc_age_complete"] is False
    assert out["ai_authored_commit_count"] == 0
    assert out["pr_merged_count"] == 0


def test_third_party_and_generated_lines(repo_builder):
    repo = repo_builder(
        {
            "node_modules/x.js": "a\nb\n",
            "static/app.min.js": "c\nd\ne\n",
            "src/real.js": "f\n\ng\n",
            "dist/out.js": "h\n",
        }
    )
    out = public(repo)
    assert out["loc_third_party"] == 2
    assert out["loc_generated"] == 4
    assert out["loc_first_party"] == 2


def test_seed_files(repo_builder):
    repo = repo_builder(
        {
            "prisma/seed.ts": "x\n",
            "tests/fixtures/seed.json": "{}\n",
            "db/seeds.rb": "x\n",
            "migrations/seed.sql": "x\n",
            "util/seed.py": "x\n",
        }
    )
    out = public(repo)
    assert out["seeded_database"] is True
    assert out["seed_file_count"] == 2
    assert public(repo_builder({"a.py": "1\n"}, name="plain"))["seeded_database"] is False


def test_merged_pull_requests(repo_builder):
    repo = repo_builder(
        {},
        commits=[
            {"msg": "init", "files": {"a.py": "1\n"}},
            {"msg": "Merge pull request #7 from x/y", "files": {"b.py": "1\n"}},
            {"msg": "Merge pull request #7 again", "files": {"c.py": "1\n"}},
            {"msg": "fix thing (#9)", "files": {"d.py": "1\n"}},  # not committed by GitHub
        ],
    )
    assert public(repo)["pr_merged_count"] == 1


def test_a_latin1_message_under_the_c_locale(repo_builder, monkeypatch, tmp_path):
    monkeypatch.setenv("LC_ALL", "C")
    repo = two_dates(repo_builder)
    message = tmp_path / "msg"
    message.write_bytes(f"caf\xe9 au lait\n\n{AI_TRAILER}\n".encode("latin-1"))
    (repo / "z.py").write_text("z = 1\n")
    _git(repo, "add", "-A")
    _git(repo, "-c", "i18n.commitEncoding=ISO-8859-1", "commit", "-q", "-F", str(message))
    out = public(repo)
    assert out["ai_coauthored_commit_count"] == 1
    assert out["loc_age_complete"] is True


def test_non_ascii_paths(repo_builder):
    out = public(two_dates(repo_builder, path="src/café.py"))
    assert out["loc_blamed"] == 5
    assert out["loc_written_since_2025_02"] == 2


def test_a_spent_budget_returns_the_nulls(repo_builder):
    out = public(two_dates(repo_builder), budget=0.0)
    assert out["loc_age_complete"] is False
    for key in KEYS - {"loc_age_complete"}:
        assert out[key] is None, key


def test_a_tiny_budget_never_gives_a_partial_count(repo_builder):
    repo = two_dates(repo_builder)
    full = public(repo)
    out = public(repo, budget=0.001)
    for key in ("loc_blamed", "loc_written_since_2025_02", "loc_first_party"):
        assert out[key] in (None, full[key]), key
    assert out["loc_age_complete"] is False


def test_blame_stops_at_the_budget(repo_builder):
    days, complete = sourcing.blame_line_dates(two_dates(repo_builder), ["src/app.py"], 0.0)
    assert complete is False


def test_an_empty_first_party_file_does_not_break_completeness(repo_builder):
    repo = repo_builder(
        {}, commits=[{"msg": "one", "files": {"a.py": "", "b.py": "x = 1\n"}}, {"msg": "t"}]
    )
    out = public(repo)
    assert out["loc_age_complete"] is True
    assert out["loc_blamed"] == 1


def test_an_empty_file_is_never_blamed_and_never_reported(repo_builder, capsys):
    repo = repo_builder(
        {}, commits=[{"msg": "one", "files": {"a.py": "", "b.py": "x = 1\n"}}, {"msg": "t"}]
    )
    days, complete = sourcing.blame_line_dates(repo, ["a.py", "b.py"], 60.0)
    assert complete is True
    assert sum(days.values()) == 1
    assert "gave nothing" not in capsys.readouterr().err


def test_the_orchestrator_never_writes_the_private_keys(repo_builder):
    row, measurement = orc.measure(two_dates(repo_builder))
    block = measurement["ext_signals"]["sourcing"]
    assert set(block) == KEYS
    assert block["loc_blamed"] == 5
    assert "_line_dates" not in str(measurement)


def test_the_schema_declares_the_block_field_for_field(repo_builder):
    assert set(schema._SOURCING.fields) == KEYS


def test_a_walk_that_runs_out_of_time_gives_no_age_count(repo_builder, monkeypatch):
    repo = two_dates(repo_builder)
    real = sourcing._Git.left
    state = {"walking": False}
    real_read = sourcing._read_files

    def read_files(git, tracked):
        state["walking"] = True
        return real_read(git, tracked)

    monkeypatch.setattr(sourcing, "_read_files", read_files)
    monkeypatch.setattr(
        sourcing._Git, "left", lambda self: -1.0 if state["walking"] else real(self)
    )
    out = sourcing.collect(repo, 60)
    assert out["loc_blamed"] is None
    assert out["loc_age_complete"] is False
    assert out["_line_dates_complete"] is False
    assert out["loc_first_party"] is None


# --- moved and reformatted lines are new lines ----------------------------------------------

LONG, LATE = "2020-05-01T10:00:00+00:00", "2024-02-01T10:00:00+00:00"


def block(prefix, n=10):
    return "".join(f"{prefix}_value_{i:03d} = compute_something({i:03d})\n" for i in range(n))


def blame_days(repo, path="src/app.py"):
    days, complete = sourcing.blame_line_dates(repo, [path], 60)
    assert complete
    return days


def test_lines_moved_inside_a_file_are_dated_by_the_move(repo_builder):
    top, rest = block("moved"), block("kept", 6)
    repo = repo_builder(
        {},
        commits=[
            {"msg": "write", "files": {"src/app.py": top + rest}, "date": LONG},
            {"msg": "reorder", "files": {"src/app.py": rest + top}, "date": LATE},
        ],
    )
    # plain `git blame -w`: git sees the 6 moved lines as new, not as the old ones
    assert blame_days(repo) == Counter({date(2020, 5, 1): 10, date(2024, 2, 1): 6})


def sha(repo, rev="HEAD"):
    return subprocess.run(
        ["git", "-C", str(repo), "rev-parse", rev], capture_output=True, text=True, check=True
    ).stdout.strip()


def reformat_repo(repo_builder):
    old = "".join(f"x{i}='a'\n" for i in range(8))
    new = "".join(f'x{i} = "a"\n' for i in range(8))
    repo = repo_builder(
        {},
        commits=[
            {"msg": "write", "files": {"src/app.py": old}, "date": LONG},
            {"msg": "format", "files": {"src/app.py": new}, "date": LATE},
        ],
    )
    return repo, sha(repo)


def test_a_reformatted_line_counts_as_new_even_with_an_ignore_file(repo_builder):
    repo, formatting = reformat_repo(repo_builder)
    assert blame_days(repo) == Counter({date(2024, 2, 1): 8})
    (repo / ".git-blame-ignore-revs").write_text(f"{formatting}\n")
    assert blame_days(repo) == Counter({date(2024, 2, 1): 8})
