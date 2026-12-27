import argparse
import json
import pathlib

import pytest
from agent_toolkit._agents_server.launch_requests_materials import _check_reader_materials
from agent_toolkit._atk import run_script
from agent_toolkit._testing import git_repository


def _commit_all(repository: pathlib.Path, message: str) -> str:
    git_repository.git_output(repository, "add", "-A")
    git_repository.git_output(repository, "commit", "-q", "-m", message)
    return git_repository.git_output(repository, "rev-parse", "HEAD")


def _write(path: pathlib.Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def _run(capsys: pytest.CaptureFixture[str], *args: str) -> tuple[int, str, str]:
    code = run_script.dispatch(argparse.Namespace(script_name="agent-doc-changes", script_args=["--", *args]))
    captured = capsys.readouterr()
    return code, captured.out, captured.err


@pytest.fixture(name="repository")
def _repository(tmp_path: pathlib.Path) -> pathlib.Path:
    repository = tmp_path / "repo"
    repository.mkdir()
    git_repository.init_repository(repository)
    _write(repository / "README.md", "初版\n")
    _write(repository / "agent-toolkit/skills/sample/roles/old.subagent.md", "旧\n")
    return repository


def test_lists_only_agent_documents_changed_between_revisions(
    repository: pathlib.Path, capsys: pytest.CaptureFixture[str]
) -> None:
    base = _commit_all(repository, "base")
    _write(repository / "AGENTS.md", "規範\n")
    _write(repository / "agent-basics/skills/search/SKILL.md", "検索\n")
    _write(repository / "README.md", "改訂\n")
    _write(repository / "agent-toolkit" / "agent_toolkit" / "tool.py", "VALUE = 1\n")
    (repository / "agent-toolkit/skills/sample/roles/old.subagent.md").rename(
        repository / "agent-toolkit/skills/sample/roles/new.subagent.md"
    )
    target = _commit_all(repository, "change")

    code, out, err = _run(capsys, "--repo", str(repository), base, target)

    assert (code, err) == (0, "")
    assert json.loads(out) == [
        "AGENTS.md",
        "agent-basics/skills/search/SKILL.md",
        "agent-toolkit/skills/sample/roles/new.subagent.md",
        "agent-toolkit/skills/sample/roles/old.subagent.md",
    ]


def test_lists_project_subagent_definition(repository: pathlib.Path, capsys: pytest.CaptureFixture[str]) -> None:
    base = _commit_all(repository, "base")
    _write(repository / ".claude" / "agents" / "reviewer.md", "レビュー担当\n")
    target = _commit_all(repository, "change")

    code, out, err = _run(capsys, "--repo", str(repository), base, target)

    assert (code, err) == (0, "")
    assert json.loads(out) == [".claude/agents/reviewer.md"]


def test_prints_empty_array_without_agent_document_changes(
    repository: pathlib.Path, capsys: pytest.CaptureFixture[str]
) -> None:
    base = _commit_all(repository, "base")
    _write(repository / "README.md", "改訂\n")
    target = _commit_all(repository, "change")

    assert _run(capsys, "--repo", str(repository), base, target) == (0, "[]\n", "")


def test_unknown_revision_fails_with_reason(repository: pathlib.Path, capsys: pytest.CaptureFixture[str]) -> None:
    base = _commit_all(repository, "base")

    code, out, err = _run(capsys, "--repo", str(repository), base, "no-such-revision")

    assert code == 1
    assert out == ""
    assert err.startswith("失敗: ")


@pytest.mark.parametrize(
    ("path", "risk"),
    [
        ("README.md", "低リスク"),
        ("docs/guide/help.md.tmpl", "低リスク"),
        ("docs/development/design.md", "低リスク"),
        ("AGENTS.md", "通常"),
        ("CLAUDE.md", "通常"),
        (".claude/rules/rule.md", "通常"),
        (".claude/skills/tool/SKILL.md", "通常"),
        (".chezmoi-source/dot_agents/skills/tool/SKILL.md.tmpl", "通常"),
        (".claude/agents/reviewer.md", "通常"),
        ("agent-toolkit/skills/sample/roles/reviewer.subagent.md", "通常"),
        ("agent-toolkit/skills/sample/references/rule.md", "通常"),
        ("agent-toolkit/skills/tool/SKILL.md", "通常"),
        ("agent-toolkit/skills/tool/references/detail.md", "通常"),
        ("agent-toolkit/agents/reviewer.md", "通常"),
        (".claude/skills/tool/references/detail.md", "通常"),
        (".chezmoi-source/dot_config/agent-toolkit/rules/rule.md.tmpl", "通常"),
        ("main.py", "通常"),
        ("settings.toml", "通常"),
    ],
)
def test_public_review_risk_uses_all_changed_paths(
    repository: pathlib.Path, capsys: pytest.CaptureFixture[str], path: str, risk: str
) -> None:
    base = _commit_all(repository, "base")
    _write(repository / "README.md", "改訂\n")
    _write(repository / path, "変更\n")
    head = _commit_all(repository, "change")
    assert _run(capsys, "--repo", str(repository), "--review-risk", base, head) == (0, risk + "\n", "")
    assert _run(capsys, "--repo", str(repository), "--review-risk", head, head) == (0, "低リスク\n", "")


@pytest.mark.parametrize("rename", [False, True])
def test_public_review_risk_includes_deleted_and_renamed_source(
    repository: pathlib.Path, capsys: pytest.CaptureFixture[str], rename: bool
) -> None:
    base = _commit_all(repository, "base")
    source = repository / "agent-toolkit/skills/sample/roles/old.subagent.md"
    if rename:
        source.rename(repository / "guide.md")
    else:
        source.unlink()
    head = _commit_all(repository, "change")
    assert _run(capsys, "--repo", str(repository), "--review-risk", base, head) == (0, "通常\n", "")
    code, out, err = _run(capsys, "--repo", str(repository), "--review-risk", base, "missing")
    assert code != 0 and not out and "実行し直す" in err


def test_saved_materials_match_the_launch_input(repository: pathlib.Path, capsys: pytest.CaptureFixture[str]) -> None:
    base = _commit_all(repository, "base")
    (repository / "agent-toolkit/skills/sample/roles/old.subagent.md").rename(repository / "guide.md")
    _write(repository / "README.md", "本文を改める\n")
    _write(repository / "docs/文書.md.tmpl", "追加した文書\n")
    head = _commit_all(repository, "change")
    _write(repository / "README.md", "未コミットの本文\n")

    code, out, err = _run(capsys, "--repo", str(repository), base, head, "--reader-inputs", str(repository.parent / "review"))
    assert (code, err) == (0, "")
    result = json.loads(out)
    assert (result["repository"], result["base"], result["head"]) == (str(repository), base, head)
    (group,) = result["起動単位"]
    assert group["paths"] == ["README.md", "guide.md", "docs/文書.md.tmpl"]
    assert pathlib.Path(group["成果物"][0]).read_text(encoding="utf-8") == "本文を改める\n"
    assert pathlib.Path(group["比較資料"][1]["比較元本文"]).read_text(encoding="utf-8") == "旧\n"
    assert group["比較資料"][2]["比較元本文"] == "新規"
    assert group["比較資料"][2]["今回差分"] == "全文"
    _check_reader_materials(
        {
            "成果物": json.dumps(group["成果物"]),
            "比較資料": json.dumps(group["比較資料"]),
            "修正範囲": f"{base}..{head}",
        }
    )


def test_reader_inputs_split_on_file_and_character_limits(repository: pathlib.Path, capsys: pytest.CaptureFixture[str]) -> None:
    base = _commit_all(repository, "base")
    for i in range(61):
        _write(repository / "a" / f"{i:02}.md", "文書\n")
    _write(repository / "b/long.md", "あ" * 26_000 + "\n")
    _write(repository / "c/guide.md", "最後の文書\n")
    head = _commit_all(repository, "change")

    code, out, err = _run(capsys, "--repo", str(repository), base, head, "--reader-inputs", str(repository.parent / "review"))
    assert (code, err) == (0, "")
    groups = [group["paths"] for group in json.loads(out)["起動単位"]]
    assert groups == [[f"a/{i:02}.md" for i in range(60)], ["a/60.md"], ["b/long.md"], ["c/guide.md"]]


def test_reader_inputs_keep_a_skill_together_when_a_batch_nears_the_character_limit(
    repository: pathlib.Path, capsys: pytest.CaptureFixture[str]
) -> None:
    base = _commit_all(repository, "base")
    _write(repository / "README.md", "前半\n" + "あ" * 16_000 + "\n")
    paths = ["skills/help/SKILL.md", "skills/help/references/guide.md"]
    for path in paths:
        _write(repository / path, "範囲\n" + "い" * 5_000 + "\n")
    head = _commit_all(repository, "change")

    code, out, err = _run(capsys, "--repo", str(repository), base, head, "--reader-inputs", str(repository.parent / "review"))
    assert (code, err) == (0, "")
    assert [group["paths"] for group in json.loads(out)["起動単位"]] == [["README.md"], paths]


@pytest.mark.parametrize(("body_chars", "group_lengths"), [(100, [15]), (7000, [8, 7])])
def test_reader_inputs_split_on_the_total_material_not_just_the_diff(
    repository: pathlib.Path,
    capsys: pytest.CaptureFixture[str],
    body_chars: int,
    group_lengths: list[int],
) -> None:
    paths = [f"skills/help/references/guide-{i:02}.md" for i in range(15)]
    unchanged = ("文" * 99 + "\n") * (body_chars // 100)
    for path in paths:
        _write(repository / path, unchanged + "変更前\n")
    base = _commit_all(repository, "base")
    for path in paths:
        _write(repository / path, unchanged + "変更後\n")
    head = _commit_all(repository, "change")

    code, out, err = _run(capsys, "--repo", str(repository), base, head, "--reader-inputs", str(repository.parent / "review"))
    assert (code, err) == (0, "")
    groups = json.loads(out)["起動単位"]
    assert [len(group["paths"]) for group in groups] == group_lengths
    assert [path for group in groups for path in group["paths"]] == paths
    for group in groups:
        _check_reader_materials(
            {"成果物": json.dumps(group["成果物"]), "比較資料": json.dumps(group["比較資料"]), "修正範囲": f"{base}..{head}"}
        )
        for material in group["比較資料"]:
            assert pathlib.Path(material["比較元本文"]).read_text(encoding="utf-8") == unchanged + "変更前\n"
            assert pathlib.Path(material["現行本文"]).read_text(encoding="utf-8") == unchanged + "変更後\n"
            diff = pathlib.Path(material["今回差分"]).read_text(encoding="utf-8")
            assert "-変更前\n+変更後\n" in diff


def test_reader_inputs_isolate_a_single_oversized_document_and_count_new_body_once(
    repository: pathlib.Path, capsys: pytest.CaptureFixture[str]
) -> None:
    prefix = "skills/help/references/"
    path = prefix + "a-oversized.md"
    old = ("長" * 99 + "\n") * 630
    unchanged = ("文" * 99 + "\n") * 540
    _write(repository / path, old + "変更前\n")
    _write(repository / (prefix + "b-change.md"), unchanged + "前\n")
    base = _commit_all(repository, "base")
    _write(repository / path, old + "変更後\n")
    _write(repository / (prefix + "b-change.md"), unchanged + "後\n")
    _write(repository / (prefix + "c-new.md"), "新" * 15_000 + "\n")
    head = _commit_all(repository, "change")

    code, out, err = _run(capsys, "--repo", str(repository), base, head, "--reader-inputs", str(repository.parent / "review"))
    assert (code, err) == (0, "")
    groups = json.loads(out)["起動単位"]
    assert [group["paths"] for group in groups] == [[path], [prefix + "b-change.md", prefix + "c-new.md"]]
