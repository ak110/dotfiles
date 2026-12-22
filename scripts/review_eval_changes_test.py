import json
import pathlib
import subprocess

import pytest
import review_eval
import review_eval_changes

_REPO = pathlib.Path(__file__).resolve().parent.parent


def test_bundled_changes_have_defects_and_controls() -> None:
    changes = review_eval_changes.load_changes(review_eval.CASES_PATH)
    assert sum(change.defect is not None for change in changes) == 10
    assert sum(change.defect is None for change in changes) == 5


def test_reviewer_input_does_not_tell_the_answer() -> None:
    for change in review_eval_changes.load_changes(review_eval.CASES_PATH):
        prompt = review_eval_changes.review_prompt(change, _REPO)
        assert change.head in prompt
        assert change.id not in prompt
        assert change.defect is None or (change.defect not in prompt and str(change.fixed_by) not in prompt)


@pytest.mark.parametrize("broken", [{"fixed_by": None}, {"head": "abc123"}, {"wis": {}}])
def test_load_rejects_incomplete_change(tmp_path, broken) -> None:
    item = {"id": "x", "base": "0" * 40, "head": "1" * 40, "wis": {"20260101-000000-001.md": "2" * 40}}
    path = tmp_path / "cases.json"
    path.write_text(json.dumps({"changes": [item | {"defect": "壊れる", "fixed_by": "3" * 40} | broken]}), encoding="utf-8")
    with pytest.raises(ValueError, match="x: "):
        review_eval_changes.load_changes(path)


def test_later_commits_are_not_in_the_copy_given_to_the_reviewer(tmp_path) -> None:
    def git(repo: pathlib.Path, *args: str) -> str:
        identity = ("-c", "user.name=t", "-c", "user.email=t@example.test", "-c", "core.hooksPath=/dev/null")
        return subprocess.run(["git", "-C", str(repo), *identity, *args], capture_output=True, text=True, check=True).stdout

    source, notes, norms = tmp_path / "source", tmp_path / "notes", tmp_path / "norms"
    for repo in (source, notes):
        repo.mkdir()
        git(repo, "init", "-q")
    (notes / "2026/01").mkdir(parents=True)
    (notes / "2026/01/20260101-000000-001.md").write_text("要求\n", encoding="utf-8")
    git(notes, "add", "-A")
    git(notes, "commit", "-qm", "wi")
    oids = []
    for text in ("base", "change", "fix"):
        (source / "code.py").write_text(text, encoding="utf-8")
        git(source, "add", "-A")
        git(source, "commit", "-qm", text)
        oids.append(git(source, "rev-parse", "HEAD").strip())
    for part in ("agent-toolkit", "agent-basics"):
        (norms / part / "skills/x").mkdir(parents=True)
        (norms / part / "skills/x/SKILL.md").write_text("手順", encoding="utf-8")
        (norms / part / "skills/x/code.py").write_text("直した後のコード", encoding="utf-8")
    wis = {"20260101-000000-001.md": git(notes, "rev-parse", "HEAD").strip()}
    change = review_eval_changes.Change("x", oids[0], oids[1], wis, "壊れる", oids[2])
    out = tmp_path / "out"
    out.mkdir()
    review_eval_changes._prepare(change, review_eval_changes.Reviewer("m", "medium", norms, notes, "m"), source, out)
    assert (out / "repo/code.py").read_text(encoding="utf-8") == "change"
    assert (
        subprocess.run(["git", "-C", str(out / "repo"), "cat-file", "-e", oids[2]], capture_output=True, check=False).returncode
        != 0
    )
    assert str(source) not in (out / "repo/.git/config").read_text(encoding="utf-8")
    assert (out / "wi/20260101-000000-001.md").read_text(encoding="utf-8") == "要求\n"
    assert not list((out / "norms").rglob("*.py"))


def test_summary_counts_found_and_control_findings() -> None:
    results = [
        {"case": "a", "findings": 3, "usd": 1.0, "found": True},
        {"case": "b", "findings": 2, "usd": 1.5, "found": False},
        {"case": "c", "findings": 1, "usd": 0.5},
    ]
    assert review_eval_changes.summarize(results) == {
        "found": 1,
        "missed": ["b"],
        "control_findings": 1,
        "controls": 1,
        "usd": 3.0,
    }
