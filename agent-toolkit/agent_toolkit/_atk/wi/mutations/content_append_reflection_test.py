import json
import pathlib
import subprocess

import pytest

from agent_toolkit import atk
from agent_toolkit._testing.atk_support import _make_subprocess_fake, _setup_notes, _write_awi_file
from agent_toolkit._testing.wi_bodies import AGENT_AWI_SECTIONS

_REPO = "github.com/example/foo"
_BODY = f"# 既存の要求\n\n{AGENT_AWI_SECTIONS}"
# 雛形（publication.subagent.md「延期adoptの終了」）の欄の定義から作った正しい値。  pyfltr: allow-comment
_VALID = {"公開HEAD": "a" * 40, "反映確認時刻": "2026-12-08T10:00:00+09:00", "結果": "update-dotfilesの出力の所在とHEAD"}


@pytest.fixture(name="notes")
def _notes(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> pathlib.Path:
    notes = _setup_notes(tmp_path)
    monkeypatch.setenv("AGENT_TOOLKIT_PRIVATE_NOTES", str(notes))
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "state"))
    monkeypatch.setenv("AI_AGENT", "1")
    monkeypatch.setattr(subprocess, "run", _make_subprocess_fake([]))
    return notes


def _append(tmp_path: pathlib.Path, reflection: str | None) -> int:
    lines = ["## 反映後の観測の再開記録", "", "- 再開区分: 反映後の観測だけが残る", "- 観測環境: euryale"]
    if reflection is not None:
        lines.append(f"- 観測先への反映: {reflection}")
    draft = tmp_path / "append.md"
    draft.write_text("\n".join([*lines, "- 観測待機: なし", ""]), encoding="utf-8")
    with pytest.raises(SystemExit) as result:
        atk.main(["wi", "edit", "entry.md", "--append", "--body-file", str(draft)], home=tmp_path)
    assert isinstance(result.value.code, int)
    return result.value.code


@pytest.mark.parametrize(
    ("evidence", "missing"),
    [
        (json.dumps({**_VALID, "公開HEAD": "a" * 12}), "`公開HEAD`"),
        (json.dumps({key: value for key, value in _VALID.items() if key != "反映確認時刻"}), "`反映確認時刻`"),
        (json.dumps({**_VALID, "結果": ""}), "`結果`"),
        ('{"公開HEAD": ', "JSONとして読めない"),
    ],
    ids=["short-oid", "no-time", "empty-result", "broken-json"],
)
def test_append_rejects_malformed_reflection(
    notes: pathlib.Path, tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str], evidence: str, missing: str
) -> None:
    """書式の誤った`観測先への反映`の追記は、欠けた欄と正しい書式を示して拒否し、WIを変えない。  pyfltr: allow-comment"""
    path = _write_awi_file(notes, "entry.md", target_repo=_REPO, body=_BODY, source="process-wi")
    before = path.read_bytes()
    assert _append(tmp_path, evidence) == 1
    output = capsys.readouterr()
    assert missing in output.out + output.err
    assert '"公開HEAD":"<公開済みHEADの完全OID>"' in output.out + output.err
    assert path.read_bytes() == before


@pytest.mark.parametrize(
    "evidence",
    [json.dumps(_VALID, ensure_ascii=False), json.dumps({**_VALID, "対象": "x", "環境": "y"}, ensure_ascii=False), None],
    ids=["valid", "legacy-fields", "without-reflection"],
)
def test_append_accepts_wellformed_or_absent_reflection(
    notes: pathlib.Path, tmp_path: pathlib.Path, evidence: str | None
) -> None:
    """正しい追記と、`観測先への反映`を含まない再開記録は保存される。  pyfltr: allow-comment"""
    path = _write_awi_file(notes, "entry.md", target_repo=_REPO, body=_BODY, source="process-wi")
    assert _append(tmp_path, evidence) == 0
    assert "## 反映後の観測の再開記録" in path.read_text(encoding="utf-8")
