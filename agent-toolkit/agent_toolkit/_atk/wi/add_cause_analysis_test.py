# pylint: disable=useless-import-alias  # pytestのfixtureを試験モジュールの名前空間へ登録するため。

# pylint: disable=protected-access,subprocess-run-check

import pathlib
import subprocess

import pytest

from agent_toolkit import atk
from agent_toolkit._atk.wi import add_cli
from agent_toolkit._atk.wi.constants import WI_TYPE_UWI
from agent_toolkit._testing import plan_fixture
from agent_toolkit._testing.wi_add_support import (
    _cmd_add_args,
    _patch_cmd_add_operations,
    _run_public_add,
    _with_cause,
)
from agent_toolkit._testing.wi_add_support import _isolate_managed_temp as _isolate_managed_temp
from agent_toolkit._testing.wi_bodies import AGENT_AWI_BODY as _AGENT_AWI_BODY
from agent_toolkit._testing.wi_bodies import question_json
from agent_toolkit.atk_test import _FIXED_DT, _make_subprocess_fake, _setup_notes, _write_awi_file

_RECORD = plan_fixture.cause_record()
_RECORD_WITHOUT_SPREAD = _RECORD.replace(f"{plan_fixture.cause_record_line('類似見直し')}\n", "")
_PREVIOUS_TABLE = plan_fixture.rows_table(
    ("直接的原因", "原因分析の根拠", "対策", "類似見直し観点", "再発防止策"), plan_fixture.BUG_FILLER
)
"""6区分化より前にAWIの`## 原因分析`へ置いた5行の表。"""
_UNTYPED_PREVENTION = (
    "- 再発防止: `prevention.md`「再発防止を採用しない場合」を改め、"
    "規範があっても起きた問題には規範の追記以外の対策を付けると書く。"
)
_RECORD_UNTYPED = _RECORD.replace(plan_fixture.cause_record_line("再発防止"), _UNTYPED_PREVENTION)

_SECTIONS: dict[str, tuple[str, str | None]] = {
    "valid": (_RECORD, None),
    "two_units": (f"### 事象A\n\n{_RECORD}\n\n### 事象B\n\n{_RECORD}", None),
    "missing_line": (_RECORD_WITHOUT_SPREAD, "`類似見直し:`の行が無い（書く内容: 各母集団の検索式と件数"),
    "empty_line": (_RECORD.replace(plan_fixture.cause_record_line("確認"), "- 確認:"), "`確認:`の行に本文が無い"),
    "second_unit_missing": (
        f"### 事象A\n\n{_RECORD}\n\n### 事象B\n\n{_RECORD_WITHOUT_SPREAD}",
        "`### 事象B`: `類似見直し:`の行が無い",
    ),
    "legacy_tables": (plan_fixture.legacy_cause_tables(), "原因分析を廃止した表で書いている"),
    "previous_table": (_PREVIOUS_TABLE, "原因分析を廃止した表で書いている"),
    "short_record": ("誤った設定値を訂正し、期待した値で再検証した。", "`期待:`の行が無い"),
    "untyped_prevention": (_RECORD_UNTYPED, "`再発防止:`の行が対策の種類の語で始まらない（採る策は`原因の除去`"),
    "typed_prevention_kinds": (
        _RECORD.replace(
            plan_fixture.cause_record_line("再発防止"), "- 再発防止: 自動検出: 保存時に検査する。文書: 実例を載せる。"
        ),
        None,
    ),
    "not_adopted_kind": (
        _RECORD.replace(plan_fixture.cause_record_line("再発防止"), "- 再発防止: 被覆 20261206-215456-001の検査が防ぐ。"),
        None,
    ),
    "covered_by_commit": (
        _RECORD.replace(plan_fixture.cause_record_line("再発防止"), "- 再発防止: 被覆: f844dba55の警告が止めた。"),
        None,
    ),
    "handover_without_location": (
        _RECORD.replace(plan_fixture.cause_record_line("再発防止"), "- 再発防止: 引き継ぎ: WIにも登録していない。"),
        "`再発防止:`の行の`引き継ぎ`に所在が無い",
    ),
}
"""`## 原因分析`の本文と、エージェントの投入を拒否する場合に診断へ含まれる文言。"""

_TEXT_ONLY_PREVENTION = plan_fixture.cause_record_line("再発防止")
_RECURRENCE_CASES: dict[str, tuple[str, str | None]] = {
    "recurrence_without_kind": (
        f"{_RECORD}\n- 再発: 前回は規範の追記で対処した。",
        "`再発:`の行が区分の語で始まらない",
    ),
    "recurrence_document": (
        _RECORD.replace(_TEXT_ONLY_PREVENTION, "- 再発防止: 文書: 送付先が逆の例を、実際の受理先を示す例に置き換える。")
        + "\n- 再発: 誘発入力: 前回の案内は受理されない送付先を示していた。",
        None,
    ),
    "recurrence_kind_without_reason": (f"{_RECORD}\n- 再発: 該当なし", "`再発:`の行が区分の語だけで根拠が無い"),
    "recurrence_structural": (f"{_RECORD}\n- 再発: 範囲不足: 前回は1つの経路だけを検査した。", None),
    "recurrence_not_applicable": (
        _RECORD.replace(_TEXT_ONLY_PREVENTION, "- 再発防止: 文書: 実例を載せる。") + "\n- 再発: 該当なし: 前回の対策が無い。",
        None,
    ),
}
"""再発の区分・理由を検査し、文書型の対策も受理する。 pyfltr: allow-comment"""
_SECTIONS.update(_RECURRENCE_CASES)


@pytest.mark.parametrize("case", list(_SECTIONS))
@pytest.mark.parametrize("agent", [False, True])
@pytest.mark.parametrize("operation", ["add", "edit"])
def test_public_add_cause_analysis_format(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    case: str,
    operation: str,
    *,
    agent: bool,
) -> None:
    notes = _setup_notes(tmp_path)
    _patch_cmd_add_operations(monkeypatch)
    for variable in ("AI_AGENT", "CODEX_CI", "CLAUDECODE", "CURSOR_AGENT"):
        monkeypatch.delenv(variable, raising=False)
    if agent:
        monkeypatch.setenv("CLAUDECODE", "1")
    section, diagnostic = _SECTIONS[case]
    body = f"# 表題\n\n説明\n\n## 反映内容と反映先\n対象\n\n## 原因分析\n\n{section}\n"
    args = _cmd_add_args(tmp_path, body, source="test", dry_run=True)

    def run() -> None:
        if operation == "add":
            _run_public_add(args, notes, _FIXED_DT, tmp_path)
            return
        monkeypatch.setattr(subprocess, "run", _make_subprocess_fake([]))
        _write_awi_file(notes, "cause.md", source="test")
        with pytest.raises(SystemExit) as finished:
            atk.main(["wi", "edit", "cause.md", "--body-file", args.body_file[0], "--dry-run"], home=tmp_path)
        if finished.value.code:
            raise SystemExit(finished.value.code)

    run()
    capture = capsys.readouterr()
    assert ("成功:" in capture.out) is ("警告: " not in capture.err)
    if agent and diagnostic is not None:
        assert "原因分析の書式" in capture.err
        assert diagnostic in capture.err
    else:
        assert "原因分析の書式" not in capture.err


@pytest.mark.parametrize("legacy", ["legacy_tables", "previous_table"])
@pytest.mark.parametrize("edit", ["append", "replace_other_section", "replace_cause_section"])
def test_public_edit_keeps_saved_legacy_cause_table(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    legacy: str,
    edit: str,
) -> None:
    notes = _setup_notes(tmp_path)
    _patch_cmd_add_operations(monkeypatch)
    monkeypatch.setenv("CLAUDECODE", "1")
    monkeypatch.setattr(subprocess, "run", _make_subprocess_fake([]))
    body = f"# 表題\n\n説明\n\n## 反映内容と反映先\n対象\n\n## 原因分析\n\n{_SECTIONS[legacy][0]}\n"
    path = _write_awi_file(notes, "legacy.md", body=body, source="test")
    edited = tmp_path / "edited.md"
    if edit == "append":
        edited.write_text("## 原因分析の訂正\n\n対策を分けて示す。\n", encoding="utf-8")
        argv = ["wi", "edit", "legacy.md", "--append", "--body-file", str(edited)]
    elif edit == "replace_other_section":
        edited.write_text(body.replace("## 反映内容と反映先\n対象", "## 反映内容と反映先\n対象を直した"), encoding="utf-8")
        argv = ["wi", "edit", "legacy.md", "--body-file", str(edited), "--dry-run"]
    else:
        edited.write_text(body.replace(plan_fixture.BUG_FILLER, "表の記入を直した。", 1), encoding="utf-8")
        argv = ["wi", "edit", "legacy.md", "--body-file", str(edited), "--dry-run"]

    with pytest.raises(SystemExit) as finished:
        atk.main(argv, home=tmp_path)

    err = capsys.readouterr().err
    if edit == "replace_cause_section":
        assert finished.value.code == 0
        assert "原因分析を廃止した表で書いている" in err
    else:
        assert finished.value.code == 0, err
        assert "原因分析の書式" not in err
    assert ("対策を分けて示す。" in path.read_text(encoding="utf-8")) is (edit == "append")


_RETIRED_KINDS = ["手順", "処置済み"]


def _retired_body(kind: str) -> str:
    record = _RECORD.replace(_TEXT_ONLY_PREVENTION, f"- 再発防止: {kind}: 検証後の確認を送信前へ移す。")
    return f"# 表題\n\n説明\n\n## 反映内容と反映先\n対象\n\n## 原因分析\n\n{record}\n"


def _retired_kind_error(kind: str) -> str:
    return f"区分から外した語`{kind}`で始まっている"


@pytest.mark.parametrize("kind", _RETIRED_KINDS)
@pytest.mark.parametrize("dry_run", [False, True])
def test_public_add_rejects_retired_procedure_kind(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    *,
    dry_run: bool,
    kind: str,
) -> None:
    notes = _setup_notes(tmp_path)
    _patch_cmd_add_operations(monkeypatch)
    monkeypatch.setenv("CLAUDECODE", "1")

    with pytest.raises(SystemExit) as finished:
        _run_public_add(
            _cmd_add_args(tmp_path, _retired_body(kind), source="test", dry_run=dry_run), notes, _FIXED_DT, tmp_path
        )

    assert finished.value.code != 0
    assert _retired_kind_error(kind) in capsys.readouterr().err
    assert not list(notes.glob("[0-9][0-9][0-9][0-9]/[0-9][0-9]/*.md"))


@pytest.mark.parametrize("kind", _RETIRED_KINDS)
@pytest.mark.parametrize("edit", ["append", "replace_other_section", "replace_cause_section", "replace_cause_with_current"])
def test_public_edit_keeps_saved_procedure_prevention_line(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    edit: str,
    kind: str,
) -> None:
    body = _retired_body(kind)
    notes = _setup_notes(tmp_path)
    _patch_cmd_add_operations(monkeypatch)
    monkeypatch.setenv("CLAUDECODE", "1")
    monkeypatch.setattr(subprocess, "run", _make_subprocess_fake([]))
    path = _write_awi_file(notes, "procedure.md", body=body, source="test")
    saved = path.read_text(encoding="utf-8")
    edited = tmp_path / "edited.md"
    argv = ["wi", "edit", "procedure.md", "--body-file", str(edited)]
    if edit == "append":
        edited.write_text("## 補足\n\n対象を補う。\n", encoding="utf-8")
        argv.append("--append")
    elif edit == "replace_other_section":
        edited.write_text(body.replace("\n対象\n", "\n対象を直した\n"), encoding="utf-8")
    elif edit == "replace_cause_section":
        edited.write_text(body.replace("送信前へ移す。", "送信の直前へ移す。"), encoding="utf-8")
    else:
        edited.write_text(body.replace(f"- 再発防止: {kind}:", "- 再発防止: 文書:"), encoding="utf-8")

    with pytest.raises(SystemExit) as finished:
        atk.main(argv, home=tmp_path)

    err = capsys.readouterr().err
    if edit == "replace_cause_section":
        assert finished.value.code != 0
        assert _retired_kind_error(kind) in err
        assert path.read_text(encoding="utf-8") == saved
    else:
        assert finished.value.code == 0, err
        assert _retired_kind_error(kind) not in err
        assert path.read_text(encoding="utf-8") != saved


@pytest.mark.parametrize(
    ("value", "dry_run"),
    [
        ("未確定。調査を後続へ分ける", False),
        ("**調査中**", True),
        ("`不明`", False),
        ("未特定（再現待ち）", False),
        ("未確認 原因候補は2件", False),
        ("**調査中**: 再現条件を確認している", False),
        ("`不明`: ログが残っていない", False),
        ("　未確定", False),
        ("　**未確定**（再現待ち）", False),
        ("** 　調査中**", False),
    ],
)
def test_add_accepts_undetermined_cause_in_awi(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    value: str,
    dry_run: bool,
) -> None:
    notes = _setup_notes(tmp_path)
    _patch_cmd_add_operations(monkeypatch)
    monkeypatch.setenv("CLAUDECODE", "1")

    _run_public_add(
        _cmd_add_args(tmp_path, _with_cause(_AGENT_AWI_BODY, value), source="test", dry_run=dry_run),
        notes,
        _FIXED_DT,
        tmp_path,
    )

    assert "原因が未確定のまま保存しようとした" not in capsys.readouterr().err
    if dry_run:
        assert not list(notes.glob("[0-9][0-9][0-9][0-9]/[0-9][0-9]/*.md"))
    else:
        assert len(list(notes.glob("[0-9][0-9][0-9][0-9]/[0-9][0-9]/*.md"))) == 1


@pytest.mark.parametrize(
    "material",
    [
        "| 項目 | 内容 |\n| --- | --- |\n| 直接的原因 | 調査中 |\n",
        "- **原因**: 未確定（再現待ち）\n",
    ],
    ids=["saved-table-row", "record-line"],
)
def test_add_saves_undetermined_cause_in_uwi(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    material: str,
) -> None:
    notes = _setup_notes(tmp_path)
    _patch_cmd_add_operations(monkeypatch)
    monkeypatch.setenv("CLAUDECODE", "1")

    args = _cmd_add_args(tmp_path, "", source="test", entry_type=WI_TYPE_UWI)
    question = tmp_path / "question.json"
    question.write_text(question_json("どちらを選ぶか？", body=material), encoding="utf-8")
    args.body_file, args.question_file, args.question_type = None, [str(question)], None
    add_cli.cmd_add(args, notes, _FIXED_DT, tmp_path)

    assert "原因が未確定のまま保存しようとした" not in capsys.readouterr().err
    assert list(notes.glob("[0-9][0-9][0-9][0-9]/[0-9][0-9]/*.md"))


@pytest.mark.parametrize(
    "message",
    [
        _with_cause(_AGENT_AWI_BODY, "旧値の残存。`git log -S`で、それまで不明だった設定値の由来を特定した"),
        _with_cause(_AGENT_AWI_BODY, "不明だった設定を特定した"),
        _with_cause(_AGENT_AWI_BODY, "　不明だった設定を特定した"),
        _with_cause(_AGENT_AWI_BODY, "調査中の設定変更が旧値を残していたと特定した"),
        _AGENT_AWI_BODY.replace(
            "## 反映内容と反映先\n対象と反映先",
            "## 反映内容と反映先\n対象と反映先\n\n## 原因分析\n\n確定した原因の説明。例示:\n\n"
            f"```markdown\n- 原因: 未確定\n```\n\n{_RECORD}",
            1,
        ),
    ],
)
def test_add_accepts_determined_cause_variants(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    message: str,
) -> None:
    notes = _setup_notes(tmp_path)
    _patch_cmd_add_operations(monkeypatch)
    monkeypatch.setenv("CLAUDECODE", "1")

    _run_public_add(_cmd_add_args(tmp_path, message, source="test"), notes, _FIXED_DT, tmp_path)

    assert len(list(notes.glob("[0-9][0-9][0-9][0-9]/[0-9][0-9]/*.md"))) == 1


def test_add_accepts_undetermined_cause_from_human(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    notes = _setup_notes(tmp_path)
    _patch_cmd_add_operations(monkeypatch)

    _run_public_add(
        _cmd_add_args(tmp_path, _with_cause(_AGENT_AWI_BODY, "未確定"), source="test"),
        notes,
        _FIXED_DT,
        tmp_path,
    )

    assert len(list(notes.glob("[0-9][0-9][0-9][0-9]/[0-9][0-9]/*.md"))) == 1


@pytest.mark.parametrize("edit", ["append", "replace_other_section"])
def test_public_edit_keeps_saved_prevention_line_without_kind(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    edit: str,
) -> None:
    notes = _setup_notes(tmp_path)
    _patch_cmd_add_operations(monkeypatch)
    monkeypatch.setenv("CLAUDECODE", "1")
    monkeypatch.setattr(subprocess, "run", _make_subprocess_fake([]))
    body = f"# 表題\n\n説明\n\n## 反映内容と反映先\n対象\n\n## 原因分析\n\n{_RECORD_UNTYPED}\n"
    _write_awi_file(notes, "saved.md", body=body, source="test")
    edited = tmp_path / "edited.md"
    if edit == "append":
        edited.write_text("## 処理結果\n\n追記した。\n", encoding="utf-8")
        argv = ["wi", "edit", "saved.md", "--append", "--body-file", str(edited)]
    else:
        edited.write_text(body.replace("## 反映内容と反映先\n対象", "## 反映内容と反映先\n対象を直した"), encoding="utf-8")
        argv = ["wi", "edit", "saved.md", "--body-file", str(edited), "--dry-run"]

    with pytest.raises(SystemExit) as finished:
        atk.main(argv, home=tmp_path)

    assert finished.value.code == 0, capsys.readouterr().err


_REPEATED_QUOTE = "過去に何度もしているという指摘も過去に何度もしている。最近特に多い気もする。これ自体も何とかして。"
"""2026年11月6日の反復の指摘への対策AWIの逐語引用。

対策は規範の文章の改訂で終わり、その後も同じ指摘が続いた。 pyfltr: allow-comment
"""


@pytest.mark.parametrize(
    ("findings", "rejected"),
    [
        ("過去対策の配置と読込契機を比べ、原因に作用する箇所を直す。", True),
        ("- 再発: 未適用: 前回は規範の追記で対処した。今回は保存時の検査へ変える。", False),
        ("- 再発: 該当なし: 同じ指摘への前回の対策は無い。", False),
        ("- 再発: 未調査: 前回の対策を調べていない。", True),
        (
            "- 再発: 誘発入力: 前回の案内は受理されない送付先を示していた。\n"
            "- 再発防止: 文書: 送付先が逆の例を、実際の受理先を示す例に置き換える。",
            False,
        ),
    ],
)
def test_public_add_warns_about_missing_recurrence_line_when_quote_mentions_repetition(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    findings: str,
    *,
    rejected: bool,
) -> None:
    """逐語引用が同じ問題の反復に触れるのに`再発:`の行が無い原稿は、投入時に警告する。 pyfltr: allow-comment"""
    notes = _setup_notes(tmp_path)
    _patch_cmd_add_operations(monkeypatch)
    monkeypatch.setenv("CLAUDECODE", "1")
    body = (
        "# 同じ指摘の反復を減らす\n\n説明\n\n## 反映内容と反映先\n対象\n\n"
        f"## 調査結果と判断根拠\n\n{findings}\n\n## ユーザー指摘の逐語引用\n\n```text\n{_REPEATED_QUOTE}\n```\n"
    )
    args = _cmd_add_args(tmp_path, body, source="test", dry_run=True)
    if rejected:
        _run_public_add(args, notes, _FIXED_DT, tmp_path)
        err = capsys.readouterr().err
        assert any(
            text in err
            for text in (
                "反復の候補に当たるのに`再発:`の行が無い",
                "`再発:`の行が区分の語で始まらない",
            )
        )
    else:
        _run_public_add(args, notes, _FIXED_DT, tmp_path)
        assert "成功:" in capsys.readouterr().out


@pytest.mark.parametrize(
    "quote",
    [
        "毎回表示される確認画面に説明を足して。",
        "繰り返し処理の進み具合を表示して。",
        "確認画面が何度も表示されるフローに、各回の進捗を追加して。",
        "以前も使った確認画面を今回の設定画面にも追加して。",
        "研修では何度も入力を間違える操作を練習させたい。",
        "故障試験では何度も壊して再発を確かめる。",
        "前にも使った画面を再利用して。",
    ],
)
def test_public_add_accepts_steady_behavior_wording_without_recurrence_line(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    quote: str,
) -> None:
    """定常の挙動を説明する「毎回」「繰り返し」だけの逐語引用では、`再発:`の行を求めない。 pyfltr: allow-comment"""
    notes = _setup_notes(tmp_path)
    _patch_cmd_add_operations(monkeypatch)
    monkeypatch.setenv("CLAUDECODE", "1")
    body = (
        f"# 確認画面に説明を足す\n\n説明\n\n## 反映内容と反映先\n対象\n\n## ユーザー指摘の逐語引用\n\n```text\n{quote}\n```\n"
    )
    args = _cmd_add_args(tmp_path, body, source="test", dry_run=True)
    _run_public_add(args, notes, _FIXED_DT, tmp_path)
    assert "成功:" in capsys.readouterr().out


@pytest.mark.parametrize(
    "quote",
    [
        "過去に指摘した問題の再発が多すぎる。",
        "この問題過去に何度も指摘してるんだけど。",
        "前にも言ったけど、また同じ間違いをしている。",
    ],
)
def test_public_add_warns_about_missing_recurrence_line_for_repeated_complaints(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    quote: str,
) -> None:
    """ユーザーが過去の指摘の反復を述べた逐語引用には、`再発:`の行を求める。 pyfltr: allow-comment"""
    notes = _setup_notes(tmp_path)
    _patch_cmd_add_operations(monkeypatch)
    monkeypatch.setenv("CLAUDECODE", "1")
    body = (
        f"# 同じ指摘の反復を減らす\n\n説明\n\n## 反映内容と反映先\n対象\n\n## ユーザー指摘の逐語引用\n\n```text\n{quote}\n```\n"
    )
    _run_public_add(_cmd_add_args(tmp_path, body, source="test", dry_run=True), notes, _FIXED_DT, tmp_path)
    assert "反復の候補に当たるのに`再発:`の行が無い" in capsys.readouterr().err


def test_public_add_accepts_not_applicable_line_for_non_recurring_quote(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """反復の候補に当たっても同じ問題の反復でない時は、`再発: 該当なし`と根拠の1行で保存できる。 pyfltr: allow-comment"""
    notes = _setup_notes(tmp_path)
    _patch_cmd_add_operations(monkeypatch)
    monkeypatch.setenv("CLAUDECODE", "1")
    body = (
        "# 文言を直す\n\n説明\n\n## 反映内容と反映先\n対象\n\n"
        "## 調査結果と判断根拠\n\n- 再発: 該当なし: 前に1回指摘しただけで、同じ問題の反復ではない。\n\n"
        "## ユーザー指摘の逐語引用\n\n```text\n前に文言を1回指摘しただけだけど、ここも直して。\n```\n"
    )
    args = _cmd_add_args(tmp_path, body, source="test", dry_run=True)
    _run_public_add(args, notes, _FIXED_DT, tmp_path)
    assert "成功:" in capsys.readouterr().out


def test_public_add_dry_run_names_draft_for_cause_analysis_warning(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """複数の原稿のうち1つだけが原因分析の書式に当たる時、警告の行にその原稿のパスを示す。 pyfltr: allow-comment"""
    notes = _setup_notes(tmp_path)
    _patch_cmd_add_operations(monkeypatch)
    monkeypatch.setenv("CLAUDECODE", "1")
    valid, _ = _SECTIONS["valid"]
    invalid, diagnostic = _SECTIONS["untyped_prevention"]
    assert diagnostic is not None
    drafts = []
    for name, section in (("valid.md", valid), ("invalid.md", invalid)):
        path = tmp_path / name
        path.write_text(f"# {name}\n\n説明\n\n## 反映内容と反映先\n対象\n\n## 原因分析\n\n{section}\n", encoding="utf-8")
        drafts.append(str(path.resolve()))
    args = _cmd_add_args(tmp_path, "", source="test", dry_run=True)
    args.body_file = drafts
    _run_public_add(args, notes, _FIXED_DT, tmp_path)
    warnings = [line for line in capsys.readouterr().err.splitlines() if "原因分析の書式" in line]
    assert len(warnings) == 1
    assert diagnostic in warnings[0]
    assert drafts[1] in warnings[0]
    assert drafts[0] not in warnings[0]
