from __future__ import annotations

import pathlib

import pytest

from agent_toolkit import atk
from agent_toolkit._atk.wi import high_reason
from agent_toolkit._testing.atk_support import _FIXED_DT, _setup_notes
from agent_toolkit._testing.wi_bodies import AGENT_AWI_BODY as _AGENT_AWI_BODY
from agent_toolkit._testing.wi_sync_stub import disable_git_sync

_REASON = "- highの理由: 停止（12月30日 09:10から`git push`が通らない）"


@pytest.mark.parametrize(
    ("body", "written"),
    [
        (_REASON, True),
        ("**highの理由:** 期限 2027-01-06 09:00の失効", True),
        ("highの理由：`喪失`（未同期の記録）", True),
        ("highの理由: ユーザーの指定（「真っ先に」）", True),
        ("highの理由: 停止", False),
        ("highの理由: 停止\n次の段落", False),
        ("highの理由: 負荷が高く、全部の作業が遅い", False),
        (f"highの理由: <{'か'.join(high_reason.KINDS)}>（期日）", False),
        ("急ぐので`priority: high`とする。", False),
    ],
)
def test_reads_only_a_reason_with_its_kind_and_facts(body: str, *, written: bool) -> None:
    assert high_reason.written(body) is written


def test_high_without_a_reason_is_noticed_when_it_is_given(
    monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str]
) -> None:
    notes = _setup_notes(tmp_path)
    disable_git_sync(monkeypatch)
    draft = tmp_path / "draft.md"

    def noticed(priority: str, body: str, *arguments: str) -> bool:
        draft.write_text(f"---\nkind: feature\npriority: {priority}\n---\n\n{body}\n", encoding="utf-8")
        with pytest.raises(SystemExit) as ended:
            atk.main(["wi", *arguments, "--body-file", str(draft)], home=tmp_path, now=_FIXED_DT)
        shown = capsys.readouterr()
        assert ended.value.code == 0, shown.err
        return "`priority: high`の理由の区分が本文にない" in shown.err

    repo = ("--target-repo", "github.com/example/repo")
    add = ("add", *repo)
    assert noticed("high", _AGENT_AWI_BODY, *add, "--dry-run")
    assert not noticed("high", f"{_AGENT_AWI_BODY}\n\n{_REASON}", *add, "--dry-run")
    assert not noticed("normal", _AGENT_AWI_BODY, *add)
    [path] = notes.glob("[0-9][0-9][0-9][0-9]/[0-9][0-9]/*.md")
    assert noticed("high", _AGENT_AWI_BODY, "edit", path.name, *repo)
    assert not noticed("high", f"{_AGENT_AWI_BODY}\n\n補足", "edit", path.name, *repo)
    assert not noticed("normal", _AGENT_AWI_BODY, "edit", path.name, *repo)
    assert not noticed("high", f"{_AGENT_AWI_BODY}\n\n{_REASON}", "edit", path.name, *repo)
    assert noticed("high", f"{_AGENT_AWI_BODY}\n\n別件", *add)
