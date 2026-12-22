import datetime
import pathlib
from collections.abc import Mapping

import pytest

from agent_toolkit._agents_server import progress_evidence_lifecycle, progress_findings
from agent_toolkit._atk.config_settings import ConfiguredRepository
from agent_toolkit._atk.wi import frontmatter
from agent_toolkit._atk.wi.listing import RepositorySnapshot
from agent_toolkit._atk.wi.readiness import ReadinessResult

_NOW = datetime.datetime(2026, 12, 8, 12, 0, tzinfo=datetime.UTC).timestamp()
_HEAD = "a" * 40
_COMMIT = "b" * 40
_VALID = {"head": _HEAD, "confirmed_at": "2026-12-08T10:00:00+09:00", "result": "update-dotfilesの出力の所在とHEAD"}


def _scope(tmp_path: pathlib.Path) -> RepositorySnapshot:
    repository = ConfiguredRepository("github.com/ak110/dotfiles", tmp_path, tmp_path / ".git")
    return RepositorySnapshot(repository, (), ReadinessResult(), tmp_path)


def _record(evidence: Mapping[str, str]) -> str:
    observation = {
        "resume": "observe",
        "commit": _COMMIT,
        "earliest": "2026-12-08T09:00:00+09:00",
        "waiting": "none",
        "reflection": evidence,
    }
    return frontmatter.serialize_frontmatter({"type": "awi", "observation": observation}, "# 要求\n")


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
        {**_VALID, "head": _HEAD[:12]},
        {key: value for key, value in _VALID.items() if key != "confirmed_at"},
        {**_VALID, "confirmed_at": "2026-12-08T10:00:00"},
        {**_VALID, "result": " "},
    ],
    ids=["short-oid", "no-time", "naive-time", "empty-result"],
)
def test_reflection_rejects_malformed_evidence(tmp_path: pathlib.Path, evidence: dict[str, str]) -> None:
    """残る欄の書式が誤った記録は反映済みと読まず、点検は`unknown`にする。  pyfltr: allow-comment"""
    reflected, waiting, available = _reflection(tmp_path, _record(evidence))
    assert reflected is None
    status = progress_findings.observation_status(
        reflected=reflected, assigned=False, waiting=waiting, available_since=available, now=_NOW
    )
    assert status == "unknown"
