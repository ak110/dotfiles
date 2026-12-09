import datetime
import json
import pathlib

import pytest

from agent_toolkit._agents_server import progress_evidence_lifecycle, progress_findings
from agent_toolkit._atk.config_settings import ConfiguredRepository
from agent_toolkit._atk.wi.listing import RepositorySnapshot
from agent_toolkit._atk.wi.readiness import ReadinessResult

_NOW = datetime.datetime(2026, 12, 8, 12, 0, tzinfo=datetime.UTC).timestamp()
_HEAD = "a" * 40
_COMMIT = "b" * 40
# 雛形（publication.subagent.md「延期adoptの終了」）の欄の定義から作った正しい値。  pyfltr: allow-comment
_VALID = {"公開HEAD": _HEAD, "反映確認時刻": "2026-12-08T10:00:00+09:00", "結果": "update-dotfilesの出力の所在とHEAD"}


def _scope(tmp_path: pathlib.Path) -> RepositorySnapshot:
    repository = ConfiguredRepository("github.com/ak110/dotfiles", tmp_path, tmp_path / ".git")
    return RepositorySnapshot(repository, (), ReadinessResult(), tmp_path)


def _record(evidence: object, *, environment: str = "euryaleのprocess-loopで反映後の新プロセス") -> str:
    raw = evidence if isinstance(evidence, str) else json.dumps(evidence, ensure_ascii=False)
    return (
        "# 要求\n\n## 反映後の観測の再開記録\n\n"
        "- 再開区分: 反映後の観測だけが残る\n"
        f"- 実装commit: {_COMMIT}\n"
        f"- 観測環境: {environment}\n"
        f"- 観測先への反映: {raw}\n"
        "- 観測待機: なし\n"
        "- 観測できる最も早い時刻: 2026-12-08T09:00:00+09:00\n"
    )


def _reflection(tmp_path: pathlib.Path, text: str) -> progress_evidence_lifecycle.Reflection:
    return progress_evidence_lifecycle.reflection(_scope(tmp_path), text, _NOW, lambda *_: "published")


@pytest.mark.parametrize(
    "extra",
    [
        {},
        {"環境": "euryale"},
        {"対象": "github.com/ak110/dotfiles develop", "環境": "euryale"},
        {"対象": "other.example/repo", "環境": "stheno"},
    ],
    ids=["no-fields", "environment-differs", "target-with-branch", "target-differs"],
)
def test_reflection_ignores_target_and_environment_fields(tmp_path: pathlib.Path, extra: dict[str, str]) -> None:
    """`対象`と`環境`の表記を問わず残る欄が正しい記録は反映済みと読み、担当が無ければ`action`にする。  pyfltr: allow-comment"""
    reflected, waiting, available = _reflection(tmp_path, _record({**_VALID, **extra}))
    assert (reflected, waiting) == (True, False)
    status = progress_findings.observation_status(
        reflected=reflected, assigned=False, waiting=waiting, available_since=available, now=_NOW
    )
    assert status == "action"


@pytest.mark.parametrize(
    "evidence",
    [
        {**_VALID, "公開HEAD": _HEAD[:12]},
        {key: value for key, value in _VALID.items() if key != "反映確認時刻"},
        {**_VALID, "反映確認時刻": "2026-12-08T10:00:00"},
        {**_VALID, "結果": " "},
        '{"公開HEAD": "' + _HEAD + '",',
    ],
    ids=["short-oid", "no-time", "naive-time", "empty-result", "broken-json"],
)
def test_reflection_rejects_malformed_evidence(tmp_path: pathlib.Path, evidence: object) -> None:
    """残る欄の書式が誤った記録は反映済みと読まず、点検は`unknown`にする。  pyfltr: allow-comment"""
    reflected, waiting, available = _reflection(tmp_path, _record(evidence))
    assert reflected is None
    status = progress_findings.observation_status(
        reflected=reflected, assigned=False, waiting=waiting, available_since=available, now=_NOW
    )
    assert status == "unknown"
