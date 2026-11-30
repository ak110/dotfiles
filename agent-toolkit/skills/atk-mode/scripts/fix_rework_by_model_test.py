from __future__ import annotations

import datetime
import os
import pathlib
from typing import Any

import fix_rework_by_model
import pytest
from agent_toolkit._testing import git_repository

_DAY0 = datetime.datetime(2026, 11, 1, 12, 0, tzinfo=datetime.UTC)
_SOL = "Co-Authored-By: GPT-6.2 Sol / High <noreply@openai.com>"
_OPUS = "Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>"
_FIXER = "Co-Authored-By: Fixer Model <noreply@example.com>"


def _commit(repository: pathlib.Path, when: datetime.datetime, message: str, files: dict[str, str]) -> None:
    for relative, content in files.items():
        target = repository / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")
    stamp = when.isoformat()
    env = {**os.environ, "GIT_AUTHOR_DATE": stamp, "GIT_COMMITTER_DATE": stamp}
    git_repository.commit_all(repository, message, env=env)


@pytest.fixture(name="history")
def _history(tmp_path: pathlib.Path) -> pathlib.Path:
    repository = git_repository.init_repository(tmp_path / "repo")
    hours = datetime.timedelta(hours=1)
    days = datetime.timedelta(days=1)
    _commit(repository, _DAY0 - days, "chore: 初期化", {"agent-toolkit/keep.txt": "keep\n"})
    _commit(repository, _DAY0, f"feat: Aを足す\n\n{_SOL}", {"agent-toolkit/a.txt": "a1\na2\na3\n"})
    _commit(repository, _DAY0 + hours, f"feat: Bを足す\n\n{_OPUS}", {"agent-toolkit/b.txt": "b1\nb2\n"})
    _commit(repository, _DAY0 + 2 * hours, "feat: Cを足す", {"agent-toolkit/c.txt": "c1\n"})
    _commit(repository, _DAY0 + 3 * hours, "docs: 対象外を足す", {"docs/other.txt": "x\n"})
    # 同じ作業内のレビュー対応にあたる、書かれて1時間後の書き換え。  # pyfltr: allow-comment
    _commit(repository, _DAY0 + 2 * hours, f"fix: Aを直す\n\n{_FIXER}", {"agent-toolkit/a.txt": "a1\nA2\na3\n"})
    _commit(repository, _DAY0 + 2 * days, f"fix: Bを直す\n\n{_FIXER}", {"agent-toolkit/b.txt": "B1\nb2\n"})
    _commit(repository, _DAY0 + 9 * days, f"fix: Cを直す\n\n{_FIXER}", {"agent-toolkit/c.txt": "C1\n"})
    _commit(repository, _DAY0 + 11 * days, f"feat: 新しいDを足す\n\n{_SOL}", {"agent-toolkit/d.txt": "d\n"})
    return repository


def _collect(repository: pathlib.Path) -> dict[str, Any]:
    return fix_rework_by_model.collect(
        repository,
        _DAY0 - datetime.timedelta(hours=1),
        _DAY0 + datetime.timedelta(days=12),
        paths=["agent-toolkit"],
        window=datetime.timedelta(days=7),
        min_age=datetime.timedelta(hours=3),
        now=_DAY0 + datetime.timedelta(days=12),
    )


def test_counts_rework_only_between_min_age_and_window(history: pathlib.Path) -> None:
    result = _collect(history)
    models = {entry["model"]: entry for entry in result["models"]}

    # Aは1時間後の書き換えだけで数えず、Bは2日後を数え、Cは9日後で観測期間を超える。  # pyfltr: allow-comment
    assert models["GPT-6.2 Sol"]["reworked_commits"] == 0
    assert models["Claude Opus 5.5"] == {
        "model": "Claude Opus 5.5",
        "commits": 1,
        "median_added_lines": 2,
        "reworked_commits": 1,
        "rework_ratio": 1.0,
    }
    assert models[fix_rework_by_model.NO_TRAILER]["reworked_commits"] == 0


def test_excludes_commits_without_full_window_and_other_paths(history: pathlib.Path) -> None:
    result = _collect(history)
    models = {entry["model"]: entry for entry in result["models"]}

    # Cの修正（9日後）とD（11日後）は観測期間を経ていない。対象外パスだけのcommitは母集団に入らない。  # pyfltr: allow-comment
    assert result["excluded_unobserved_commits"] == 2
    assert models["GPT-6.2 Sol"]["commits"] == 1
    assert models["Fixer Model"]["commits"] == 2
    assert result["commits"] == 5


@pytest.mark.parametrize(
    ("trailers", "expected"),
    [
        ("GPT-6.2 Sol / High <noreply@openai.com>", "GPT-6.2 Sol"),
        ("Claude Opus 5.5 <noreply@anthropic.com>;Other <x@example.com>", "Claude Opus 5.5"),
        ("", fix_rework_by_model.NO_TRAILER),
    ],
)
def test_model_name_uses_first_trailer_name(trailers: str, expected: str) -> None:
    assert fix_rework_by_model.model_name(trailers) == expected


def test_main_rejects_reversed_period(capsys: pytest.CaptureFixture[str]) -> None:
    assert fix_rework_by_model.main(["--since", "2026-11-02", "--until", "2026-11-01"]) == 2
    assert "失敗:" in capsys.readouterr().err
