import argparse
import pathlib
import sys
import typing

import pytest
import yaml

from agent_toolkit._atk import run_script
from agent_toolkit._testing import git_repository

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[2] / "skills/atk-mode/scripts"))
import check_selection  # noqa: E402  # pylint: disable=wrong-import-position,wrong-import-order,import-error

_REPO_FILES = (
    "README.md",
    "src/model.py",
    "src-old/model.py",
    "docs/development/design.md",
    "agent-toolkit/agent_toolkit/_agents_server/status_file.py",
    "rust/claude-statusline/src/agents_server.rs",
    "bin/update-dotfiles",
    "bin/update-dotfiles.cmd",
    "scripts/update_dotfiles.py",
    "pytools/post_apply.py",
)


@pytest.fixture(name="env")
def fixture_env(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> tuple[pathlib.Path, pathlib.Path]:
    repo = tmp_path / "repo"
    for relative in _REPO_FILES:
        (repo / relative).parent.mkdir(parents=True, exist_ok=True)
        (repo / relative).write_text("x\n", encoding="utf-8")
    git_repository.init_repository(repo, origin="https://github.com/test/repo.git")
    notes = tmp_path / "notes"
    (notes / "processing").mkdir(parents=True)
    monkeypatch.setenv("AGENT_TOOLKIT_PRIVATE_NOTES", str(notes))
    return repo, notes


def _awi(
    notes: pathlib.Path, name: str, reflected: str, *, state: str = "processing", dependencies: list[str] | None = None
) -> None:
    (notes / state).mkdir(exist_ok=True)
    metadata = yaml.safe_dump({"target_repo": "github.com/test/repo", "depends_on": dependencies or []})
    body = (
        f"---\ntype: awi\nsource: test\n{metadata}---\n\n# 題\n\n## 反映内容と反映先\n\n{reflected}\n\n"
        "## 完成条件\n\n- `outside.py`を変える\n"
    )
    (notes / state / name).write_text(body, encoding="utf-8")


def _write_selection(
    path: pathlib.Path, decisions: list[dict[str, typing.Any]], costs: list[dict[str, typing.Any]] | None = None
) -> pathlib.Path:
    legacy = any("awi" in decision for decision in decisions)
    for decision in decisions:
        decision.setdefault("staleness" if "awi" in decision else "鮮度", {"status": "current", "later_commit_count": 0})
    if costs is None:
        lanes = {str(decision.get("lane", decision.get("レーン"))) for decision in decisions} - {"なし"}
        costs = [{"レーン": lane} for lane in sorted(lanes)]
    for row in costs:
        row.setdefault("実装秒数", 600)
        row.setdefault("統合秒数", 60)
        row.setdefault("補正前の実装秒数", row["実装秒数"])
        row.setdefault("補正前の統合秒数", row["統合秒数"])
        if "rationale" not in row:
            row.setdefault("根拠", "検査用の根拠")
    selection: dict[str, object] = {"decisions" if legacy else "選定": decisions, "レーンの所要時間": costs}
    selection["見込みの補正"] = {"係数": 1, "参照した記録": [], "除外した記録": []}
    selection["初回配分"] = _initial_allocation(decisions)
    if any(isinstance(row.get("段階"), int) and row["段階"] >= 2 for row in costs):
        selection["単一段階案の完了見込み秒数"] = 1320
    path.write_text(yaml.safe_dump(selection, allow_unicode=True), encoding="utf-8")
    return path


def _initial_allocation(decisions: list[dict[str, typing.Any]]) -> dict[str, object]:
    assignments = {str(item.get("WI", item.get("awi"))): str(item.get("レーン", item.get("lane"))) for item in decisions}

    lanes = set(assignments.values()) - {"なし"}
    candidates = [
        *assignments,
        *(f"unselected-{index}.md" for index in range(max(0, 10 * (len(lanes) - 1) + 1 - len(assignments)))),
    ]
    return {
        "候補WI": candidates,
        "レーン割当": assignments,
        "不可分成分": [{"WI": [name], "結合条件": []} for name, lane in assignments.items() if lane != "なし"],
    }


def _run(tmp_path: pathlib.Path, repo: pathlib.Path, decisions: list[dict[str, typing.Any]]) -> int:
    selection = _write_selection(tmp_path / "selection.yaml", decisions)
    return check_selection.main(["--work-dir", str(repo), str(selection)])


def _dispatch(*args: str) -> int:
    return run_script.dispatch(argparse.Namespace(script_name="pick-wi-check", script_args=["--", *args]))


def _track(repo: pathlib.Path, *relatives: str) -> None:
    for relative in relatives:
        (repo / relative).parent.mkdir(parents=True, exist_ok=True)
        (repo / relative).write_text("x\n", encoding="utf-8")
    git_repository.init_repository(repo)
    git_repository.run_git(repo, "add", "-A")


def _write_files(repo: pathlib.Path, *relatives: str) -> None:
    for relative in relatives:
        (repo / relative).parent.mkdir(parents=True, exist_ok=True)
        (repo / relative).write_text("x\n", encoding="utf-8")


def additional_active_items(repo: pathlib.Path, notes: pathlib.Path, lane: str, count: int) -> list[dict[str, typing.Any]]:
    """上限の算定集合に含める、互いに独立した処理対象WIを作る。  pyfltr: allow-comment"""
    items = []
    for index in range(count):
        stem = f"active-{lane}-{index}"
        target = stem + ".py"
        (repo / target).write_text("x\n", encoding="utf-8")
        _awi(notes, stem + ".md", f"`{target}`を変更する。")
        items.append(
            {
                "WI": stem + ".md",
                "レーン": lane,
                "鮮度": {"status": "current", "later_commit_count": 0},
            }
        )
    return items
