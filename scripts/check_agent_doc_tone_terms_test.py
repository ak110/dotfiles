from __future__ import annotations

import json
import pathlib

import check_agent_doc_tone
import pytest
from _scripts_test_helpers import _DENSITY_BODY, _write


@pytest.mark.parametrize(
    ("name", "body", "term", "line"),
    [
        ("doc.md", "正本を参照する。\n", "正本", 1),
        ("doc.md", "正本文書を参照する。\n", "正本", 1),
        ("doc.md", "# 足すものがない\n", "足すものがない", 1),
        ("doc.md", "| 対象 |\n| --- |\n| 失効が効く |\n", "失効が効く", 3),
        ("doc.md", "`正本`を参照する。\n", "正本", 1),
        ("doc.md", "```text\n失効が効く。\n```\n", "失効が効く", 2),
        ("doc.md", "```text\n悪い例: 正本を読む。\n```\n", "正本", 2),
        ("doc.md", "```text\n冗長な例: 正本を読む。\n```\n", "正本", 2),
        ("doc.md", "```text\n対象語: 正本\n```\n", "正本", 2),
        ("doc.md", "```text\n解説: 「正本」を使う。\n```\n", "正本", 2),
        ("doc.md", "```python\nprint('正本を参照する')\n```\n", "正本", 2),
        ("doc.md", "<!-- 正本を参照する。 -->\n", "正本", 1),
        ("app.py", "# 失効が効く。\n", "失効が効く", 1),
        ("app.py", '"""正本を参照する。"""\n', "正本", 1),
        ("app.py", 'print("足すものがない")\n', "足すものがない", 1),
        ("app.py", 'message = "正" + "本を参照する"\nprint(message)\n', "正本", 1),
        ("app.py", 'message = ("正" "本を参照する。")\n', "正本", 1),
        ("app.py", 'def emit(value):\n    print(f"正本{value}")\n', "正本", 2),
        ("style.css", "/* 正本を参照する。 */\n", "正本", 1),
        ("app.js", 'console.log("失効が効く。");\n', "失効が効く", 1),
        ("config.toml", 'description = "正本を参照する"\n', "正本", 1),
        ("config.json", json.dumps({"description": "正本を参照する。"}), "正本", 1),
        ("hook", '#!/bin/sh\nprintf "%s\\n" "失効が効く。"\n', "失効が効く", 2),
    ],
)
def test_cli_rejects_terms_in_explanations(
    tmp_path: pathlib.Path,
    capsys: pytest.CaptureFixture[str],
    name: str,
    body: str,
    term: str,
    line: int,
) -> None:
    path = _write(tmp_path, body, name=name)

    assert check_agent_doc_tone.main([str(path)]) == 1

    output = capsys.readouterr()
    assert f"{path}:{line}: error: " in output.err
    assert term in output.err
    assert "書き直す" in output.err


@pytest.mark.parametrize(
    ("body", "term"),
    [
        ("焼き込んだ。\n", "焼く"),
        ("崩した。\n", "崩す"),
        ("単なる保存先の変更ではない。\n", "単なる"),
        ("整理というより改訂に近い。\n", "というより"),
    ],
)
def test_cli_warns_caution_terms_without_failing(
    tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str], body: str, term: str
) -> None:
    path = _write(tmp_path, body)

    assert check_agent_doc_tone.main([str(path)]) == 0

    output = capsys.readouterr()
    assert f"{path}:1: warning: 警告: 「{term}」" in output.err
    assert "（終了コードには影響しない）" in output.err


@pytest.mark.parametrize(
    ("name", "body", "warns"),
    [
        ("doc.md", "「単なる保存先の変更ではない」と説明する。\n", True),
        ("doc.md", "```text\n例文: 単なる保存先の変更ではない。\n説明: 変更の範囲を示す。\n```\n", True),
        ("doc.md", "```text\n逐語引用: 単なる保存先の変更ではない。\n```\n", False),
        ("config.py", 'labels = {"単なる": 1}\n', False),
        ("sample_test.py", 'import pytest\n\nbody = "単なる保存先の変更ではない。"\n', False),
        ("doc.md", "```text\n例文: 保存先の変更と形式の更新を行う。\n説明: 変更の範囲を直接示す。\n```\n", False),
    ],
    ids=["quoted-prose", "authored-example", "verbatim", "identifier", "detector-input", "positive-example"],
)
def test_cli_contrast_distinguishes_prose_from_preserved_data(
    tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str], name: str, body: str, warns: bool
) -> None:
    assert check_agent_doc_tone.main([str(_write(tmp_path, body, name=name))]) == 0
    assert ("警告: 「単なる」" in capsys.readouterr().err) is warns


@pytest.mark.parametrize(
    ("name", "body", "warns"),
    [
        ("doc.md", "配布物の基準版と対象版を比較する。\n", True),
        ("doc.md", "プラグインの版数とCLIの公開版を確認する。\n", True),
        ("doc.md", "このプラグインを更新する前に、版数を確認する。\n", True),
        ("doc.md", "CLIを動かし、基準版と対象版が同じ引数を受け取ることを確かめる。\n", True),
        ("doc.md", "CLIを起動して対象版を確認する。\n", True),
        ("doc.md", "ソフトウェアの版を確認する。\n", True),
        ("doc.md", "スタンドアローン版のCLIを起動する。\n", True),
        ("doc.md", "standalone版のpnpmをインストールする。\n", True),
        ("doc.md", "プラグインの旧版を使って失敗を再現する。\n", True),
        ("doc.md", "CLIの版は起動時に表示する。\n", True),
        ("doc.md", "Codexの版を切り替える。\n", True),
        ("doc.md", "新しいCodexをインストールできなかったため、既存版で続行する。\n", True),
        ("doc.md", "旧npm版のCodexを終了してから入れ直す。\n", True),
        ("doc.md", "旧pip版を終了してから切り替える。\n", True),
        ("doc.md", "macOS用とWindows用を配布する。プラグインの版は対応するOSに合わせて選ぶ。\n", False),
        ("doc.md", "CLIの版は対象のプラットフォームごとに切り替える。\n", False),
        ("doc.md", "契約の既存版で続行できるか確かめる。\n", False),
        ("doc.md", "利用ガイドを改訂中だが、確認が済むまでは既存版で続行する。\n", False),
        ("doc.md", "手順書の既存版で続行できるか確かめる。\n", False),
        ("doc.md", "Pythonの版は対象のOSごとに切り替える。Linuxでは3.14、Windowsでは3.15を使う。\n", True),
        ("doc.md", "CLIの版は対象のプラットフォームごとに切り替える。Windows用とLinux用のバイナリを提供する。\n", False),
        ("doc.md", "CLIの版はOSで選ぶ。macOS 15.3とWindows 11で起動できる。\n", False),
        ("doc.md", "CLIの版はOSで選ぶ。依存するPythonのバージョン3.14を導入する。\n", False),
        ("doc.md", "CLIの手順書を更新できず、既存版で続行する。\n", False),
        ("doc.md", "`pnpm` の版を更新する。\n", True),
        ("doc.md", "配布したCLIのバージョンは1.4で、この版をインストールする。\n", True),
        ("doc.md", "macOS 用と Windows 用を配布する。プラグインの版は実行するOSで選ぶ。\n", False),
        ("doc.md", "SDKのガイドのバージョンを確認し、この版を説明する。\n", False),
        ("doc.md", "Windows版のCLIと日本語版の手引きを揃える。\n", False),
        ("doc.md", "CLIの操作手順書の修正版を読み、手順を確かめる。\n", False),
        ("doc.md", "SDKの利用ガイドの公開版を読む。\n", False),
        ("doc.md", "CLIの説明文の承認済みの修正版に差し替える。\n", False),
        ("doc.md", "CLIを起動し、修正版の操作手順書を読む。\n", False),
        ("doc.md", "CLIを起動し、修正版のチュートリアルを読みながら操作する。\n", False),
        ("doc.md", "SDKを更新した後に、修正版のREADMEでセットアップ手順を確かめる。\n", False),
        ("doc.md", "CLIを起動し、対象版の設定資料を確認する。\n", False),
        ("doc.md", "SDKを更新し、修正版をレビューする。\n", False),
        ("doc.md", "SDKを更新し、修正版を確認する。\n", False),
        ("doc.md", "CLIの公開版の使い方をチュートリアルで読む。\n", False),
        ("doc.md", "導入版のFAQを開き、変更点を確かめる。\n", False),
        ("doc.md", "CLIの説明文の修正版を読んでから、起動コマンドを確認する。\n", False),
        ("doc.md", "CLIが起動した。次に説明文の修正版と他の提案を読む。\n", False),
        ("doc.md", "SDKの対象版で、実行ファイルの現行版に対する変更を確かめる。\n", True),
        ("doc.md", "修正版をインストールする。\n", True),
        ("doc.md", "CLIを起動し、修正版を実行する。\n", True),
        ("doc.md", "SDKを更新した後に、対象版を記録する。\n", True),
        ("doc.md", "確認版と公開版が引数を受け付けるか調べる。\n", True),
        ("doc.md", "公開版と同じバージョンが使われることを確かめる。\n", True),
        ("doc.md", "文書の対象版と公開版を読み比べる。\n", False),
        ("doc.md", "レビューで直した説明文の修正版を読んで、誤記の修正を確認する。\n", False),
        ("doc.md", "提案書の確認版を読んだあと、同じ版にコメントを加える。\n", False),
        ("output.py", 'print("導入版を確認してください。")\n', True),
        ("output.py", 'print("配布物の版を確認してください。")\n', True),
        ("output.py", 'labels = {"CLIの版": 1}\n', False),
        ("doc.md", "改訂版の方針を日本語版に反映する。\n", False),
        ("doc.md", "同じ版の本文を使い、修正版の数を数える。\n", False),
        ("doc.md", "ソフトウェアの修正版をインストールする。\n", True),
        ("doc.md", "```text\n逐語引用: 同じ版を使う。\n```\n", False),
        ("output.py", 'labels = {"取得版": 1}\n', False),
    ],
)
def test_cli_warns_version_wording_only_in_prose(
    tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str], name: str, body: str, warns: bool
) -> None:
    assert check_agent_doc_tone.main([str(_write(tmp_path, body, name=name))]) == 0
    assert ("警告: 「版の定型」" in capsys.readouterr().err) is warns


@pytest.mark.parametrize(
    ("layout", "number", "selector", "same_target", "warns"),
    [
        (separator, label, selector, same, same and separator != "\n\n")
        for separator in (" ", "\n", "\n\n")
        for label in ("3.14", "`3.14`")
        for selector in ("切り替える", "選ぶ", "選択する", "選択します", "選べる", "選べます", "選定する")
        for same in (True, False)
    ],
)
def test_version_wording_binds_os_assignment_to_the_current_subject(
    layout: str, number: str, selector: str, same_target: bool, warns: bool
) -> None:
    product = "Python" if same_target else "CLI"
    dependency = "" if same_target else "依存するPythonは"
    body = f"{product}の版はOSごとに{selector}。{layout}{dependency}Linuxでは{number}を使う。\n"
    assert check_agent_doc_tone.term_cautions(pathlib.Path("guide.md"), body) == ([(1, "版の定型")] if warns else [])


@pytest.mark.parametrize(("flag", "checks_density"), [("--version-only-root", False), ("--version-warning-root", True)])
def test_cli_expands_only_version_warnings(
    tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str], flag: str, checks_density: bool
) -> None:
    docs = tmp_path / "docs"
    docs.mkdir()
    body = "CLIの版を確認する。\n正本は次の節を読む。\n" + _DENSITY_BODY
    doc = _write(docs, body)
    fixture = _write(docs, 'print("CLIの版を確認する。")\n', name="fixture_test.py")
    preferred = _write(docs, "CLIのバージョンを確認する。\n> CLIの版を検査する。\n", name="preferred.md")
    result = check_agent_doc_tone.main(
        ["--term-root", str(tmp_path / "existing"), flag, str(docs), str(doc), str(fixture), str(preferred)]
    )
    assert result == 0
    diagnostics = capsys.readouterr().err.splitlines()
    versions = [line for line in diagnostics if "「版の定型」" in line]
    assert len(versions) == 1 and versions[0].startswith(f"{doc}:1: warning: ")
    assert not any("「正本」" in line for line in diagnostics)
    assert not any(": error: " in line for line in diagnostics)
    assert any("否定形終端率" in line for line in diagnostics) is checks_density


@pytest.mark.parametrize(
    ("term", "body", "reason", "direction"),
    [
        ("受け口", "APIの受け口を説明する。\n", "比喩や擬人化", "実体、状態または動作を直接書く"),
        ("帰結", "帰結を説明する。\n", "実際の操作、判定対象、条件または結果が変わり得る", "結果を書き分ける"),
        ("に数える", "スキップは成功にも数えない。\n", "件数の話でなければ", "として扱う"),
        ("に数える", "未実行を合格と数えない。\n", "件数の話でなければ", "とみなす"),
        ("に数える", "後始末による回収を成功へ数えない。\n", "件数の話でなければ", "として扱う"),
        ("単なる", "単なる保存先の変更ではない。\n", "対比", "伝える内容を直接書"),
    ],
)
def test_cli_explains_representative_caution_categories(
    tmp_path: pathlib.Path,
    capsys: pytest.CaptureFixture[str],
    term: str,
    body: str,
    reason: str,
    direction: str,
) -> None:
    path = _write(tmp_path, body)

    assert check_agent_doc_tone.main([str(path)]) == 0

    warning = capsys.readouterr().err
    assert f"{path}:1: warning: 警告: 「{term}」" in warning
    assert reason in warning
    assert direction in warning


def test_cli_ignores_common_technical_terms(tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str]) -> None:
    body = "既定の経路を使い、入力を照合する。入口から通る処理が効く。\n"
    assert check_agent_doc_tone.main([str(_write(tmp_path, body))]) == 0
    assert capsys.readouterr().err == ""


def test_cli_ignores_sentences_that_count(tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str]) -> None:
    body = (
        "失敗を種類ごとに数える。\n\n同じ行を二重に数えない。\n\n"
        "取消は件数に数えず、実際に数えた値と数え方を書く。\n\n束ねた分も除かずに数えて1件と数える。\n"
    )
    assert check_agent_doc_tone.main([str(_write(tmp_path, body))]) == 0
    assert capsys.readouterr().err == ""


def test_cli_fails_on_denied_term_beside_caution_term(tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str]) -> None:
    path = _write(tmp_path, "正本の受け口を使う。\n")

    assert check_agent_doc_tone.main([str(path)]) == 1

    output = capsys.readouterr().err
    assert f"{path}:1: error: 「正本」" in output
    assert f"{path}:1: warning: 警告: 「受け口」" in output


@pytest.mark.parametrize(
    ("name", "body"),
    [
        ("doc.md", "是正本文を読む。\n起動経路を記録する。\n| 消費主体と入口 |\n| --- |\n| CLI |\n"),
        ("app.py", '既定 = 4\ndefault_route = 1\nprint("是正本文")\n'),
        ("app.py", 'fields = ("起動経路", "利用者と入口")\n'),
        ("doc.md", "```text\n書込対象の検査: 終了コード0\n```\n"),
        ("app.py", 'fields = ("選択肢と帰結",)\n'),
        ("doc.md", "第2走査は「前提を疑う観点」とし、採用案の前提を確かめる。\n"),
        ("app.py", 'import re\npattern = re.compile("正本")\n'),
        ("doc.md", "`terminal_order`が`既定`の項目を読む。\n"),
        ("doc.md", "```yaml\nterminal_order: <省略時は「既定」>\n```\n"),
        ("doc.md", "`プロジェクト固有の公開後の操作の順序`が`既定`の項目を読む。\n"),
        ("doc.md", "```yaml\nプロジェクト固有の公開後の操作の順序: <省略時は「既定」>\n```\n"),
        ("config.json", '{"既定": "是正本文", "起動経路": "CLI"}\n'),
        ("config.toml", '"正本" = "是正本文"\n'),
        ("doc.md", "> 他者が記した正本・既定・照合の説明。\n"),
        ("doc.md", "```text\n逐語引用: 正本を読む。\n既定の値を照合する。\n```\n"),
        ("app_test.py", 'def test_fixture():\n    assert "正本" == "正本"\n'),
    ],
)
def test_cli_preserves_data_and_structural_names(tmp_path: pathlib.Path, name: str, body: str) -> None:
    path = _write(tmp_path, body, name=name)

    assert check_agent_doc_tone.main([str(path)]) == 0
    assert path.read_text(encoding="utf-8") == body


@pytest.mark.parametrize("ending", ["", "\n"])
def test_json_diagnostics_keep_value_start_lines_and_ignore_keys_and_paths(
    tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str], ending: str
) -> None:
    body = "\n".join(
        [
            "{",
            '  "正本"',
            '  : "空白 : colon",',
            '  "input_paths": ["正本.md", "nested/失効が効く.md"],',
            '  "items": [',
            '    {"description": "正本を参照する。"},',
            r'    {"description": "引用符\"と\n失効が効く。"},',
            '    {"description": "受け口を示す。"}',
            "  ],",
            '  "description"',
            "  :",
            '  "足すものがない。"',
            "}",
        ]
    )
    path = _write(tmp_path, body + ending, name="config.json")

    assert check_agent_doc_tone.main([str(path)]) == 1

    diagnostics = capsys.readouterr().err.splitlines()
    expected = [(6, "error", "正本"), (7, "error", "失効が効く"), (12, "error", "足すものがない"), (8, "warning", "受け口")]
    assert diagnostics.pop() == check_agent_doc_tone.Check.MISTAKE
    assert len(diagnostics) == len(expected)
    for diagnostic, (line, severity, term) in zip(diagnostics, expected, strict=True):
        assert diagnostic.startswith(f"{path}:{line}: {severity}:")
        assert f"「{term}」" in diagnostic


def test_picker_result_label_preserves_checks_on_explanations(
    tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert check_agent_doc_tone.main([str(_write(tmp_path, "書込対象の検査: 未確認の受け口を返す。\n"))]) == 0
    assert "警告: 「受け口」" in capsys.readouterr().err


def test_cli_checks_good_examples_and_test_comments(tmp_path: pathlib.Path) -> None:
    example = tmp_path / "agent-basics/skills/writing-standards/references/tone-examples.md"
    example.parent.mkdir(parents=True)
    example.write_text("```text\n例文: 正本を読む。\n説明: 「正本」を用いる。\n```\n", encoding="utf-8")
    test_file = _write(tmp_path, '# 正本を参照する。\nvalue = "正本"\n', name="app_test.py")

    assert check_agent_doc_tone.main([str(example)]) == 1
    assert check_agent_doc_tone.main([str(test_file)]) == 1


@pytest.mark.parametrize(
    "term",
    ["拾う", "引く", "響く", "受け口", "ゲート"],
)
def test_cli_warns_machine_processing_metaphors(tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str], term: str) -> None:
    examples = {
        "拾う": "夜間の処理が失敗を拾う。\n",
        "引く": "本番データを引く。\n",
        "響く": "全クライアントに響く。\n",
        "受け口": "要求の受け口を説明する。\n",
        "ゲート": "公開前にレビューのゲートを置く。\n",
    }
    assert check_agent_doc_tone.main([str(_write(tmp_path, examples[term]))]) == 0
    assert f"警告: 「{term}」" in capsys.readouterr().err


@pytest.mark.parametrize("term", ["足すものがない", "失効が効く"])
def test_cli_rejects_literal_translation_phrases(tmp_path: pathlib.Path, term: str) -> None:
    assert check_agent_doc_tone.main([str(_write(tmp_path, f"この中継は{term}。\n"))]) == 1


def test_cli_allows_dependency_terms(tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert check_agent_doc_tone.main([str(_write(tmp_path, "depends_onはWIの依存先を示す。\n"))]) == 0
    assert capsys.readouterr().err == ""


@pytest.mark.parametrize(
    "body",
    [
        "本番データを引く。",
        "消えた分は夜間の処理が拾う。",
        "全クライアントに響く。",
        "受け口を用意する。",
        "トークンを出す口を用意する。",
        "`本番データを引く`と記述する。",
    ],
)
def test_cli_warns_original_machine_metaphor_examples(
    tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str], body: str
) -> None:
    assert check_agent_doc_tone.main([str(_write(tmp_path, body + "\n"))]) == 0
    assert "警告:" in capsys.readouterr().err


@pytest.mark.parametrize(
    "body",
    [
        "機能の説明を補足する。処理の条件を満足する。",
        "必要な条件が不足する場合は、別の条件を充足する。",
        "処理が長引く場合の所要から、必要な待機を差し引く。",
        "データを引き継ぐ。",
        "操作は説明した通りである。",
        "設定は有効かを確認する。",
        "機能の影響から原因を調べる。",
        "単独サロゲートを含む文字列を符号化する。",
    ],
)
def test_cli_preserves_other_words_containing_verb_characters(
    tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str], body: str
) -> None:
    path = _write(tmp_path, body + "\n")
    assert check_agent_doc_tone.main([str(path)]) == 0
    assert capsys.readouterr().err == ""


def test_cli_masks_only_explicit_prohibited_examples(tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str]) -> None:
    masked = "<!-- agent-doc-tone: example-mask:start -->\n失効が効く。\n<!-- agent-doc-tone: example-mask:end -->\n"
    assert check_agent_doc_tone.main([str(_write(tmp_path, masked))]) == 0
    assert capsys.readouterr().err == ""
    assert check_agent_doc_tone.main([str(_write(tmp_path, "失効が効く。\n"))]) == 1


def test_fixture_values_are_data_but_comments_are_explanations(tmp_path: pathlib.Path) -> None:
    path = tmp_path / "sample_data.py"
    path.parent.mkdir(parents=True, exist_ok=True)
    body = '# agent-doc-tone: test-data\nsample = "既定の値を照合する。"\n'
    path.write_text(body, encoding="utf-8")

    assert check_agent_doc_tone.main([str(path)]) == 0

    path.write_text("# 正本を参照する。\n" + body, encoding="utf-8")

    assert check_agent_doc_tone.main([str(path)]) == 1


@pytest.mark.parametrize("relative", ["helpers/helper.py", "_testing/helper.py", "helper_test.py"])
def test_displayed_messages_are_checked_with_fixture_data(tmp_path: pathlib.Path, relative: str) -> None:
    path = tmp_path / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    data = '# agent-doc-tone: test-data\nsample = "正本を読む。"\n'
    path.write_text(data, encoding="utf-8")
    assert check_agent_doc_tone.main([str(path)]) == 0
    for message in (
        'raise RuntimeError("正本を読めない")',
        'value = 1\nraise RuntimeError(f"正本{value}を読めない")',
        'message = "正本を読めない"\nprint(message)',
    ):
        path.write_text(data + message + "\n", encoding="utf-8")
        assert check_agent_doc_tone.main([str(path)]) == 1


@pytest.mark.parametrize(
    ("name", "body", "explanation"),
    [
        ("app.py", 'from pathlib import Path\npath = Path("正本.md")\n', 'print("正本を読む")\n'),
        ("config.json", '{"input_path": "正本.md"}', '{"input_path": "正本.md", "description": "正本を読む"}'),
        ("config.toml", 'input_path = "正本.md"\n', 'description = "正本を読む"\n'),
        ("config.toml", 'settings = {input_paths = ["正本.md", "失効が効く.md"]}\n', 'description = "正本を読む"\n'),
        ("config.json", '{"settings": {"input_paths": ["正本.md", "失効が効く.md"]}}', '{"description": "正本を読む"}'),
    ],
)
def test_path_inputs_are_preserved_but_explanations_are_checked(
    tmp_path: pathlib.Path,
    name: str,
    body: str,
    explanation: str,
) -> None:
    path = _write(tmp_path, body, name=name)
    assert check_agent_doc_tone.main([str(path)]) == 0
    assert path.read_text(encoding="utf-8") == body
    path.write_text(explanation if name.endswith(".json") else body + explanation, encoding="utf-8")
    assert check_agent_doc_tone.main([str(path)]) == 1


@pytest.mark.parametrize(
    "body",
    [
        "開始時点のOIDでpushする（ユーザーの決定）。\n",
        "別のモデルへ切り替えない（ユーザーの決定。切替は明示の指示だけで行う）。\n",
        "出力を保存する（ユーザーの指定）。\n",
        "| 規則 |\n| --- |\n| 待機は背景で行う(ユーザーの方針) |\n",
    ],
)
def test_cli_rejects_attribution_notes_with_reason_and_fix(
    tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str], body: str
) -> None:
    path = _write(tmp_path, body)

    assert check_agent_doc_tone.main([str(path)]) == 1

    output = capsys.readouterr().err
    assert f"{path}:" in output
    assert "見直せない固定の制約" in output
    assert "守る害と理由" in output
    assert "concepts.md" in output


@pytest.mark.parametrize(
    "body",
    [
        "ユーザーの決定が要る時は個別のUWIで問う。\n",
        "条文に`（ユーザーの決定）`のような注記を書かない。\n",
        "費用の上限はユーザーが決めた要件である（docs/development/concepts.md「所要時間とコスト」）。\n",
        "> 開始時点のOIDでpushする（ユーザーの決定）。\n",
    ],
)
def test_cli_accepts_domain_wording_without_attribution_note(
    tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str], body: str
) -> None:
    assert check_agent_doc_tone.main([str(_write(tmp_path, body))]) == 0
    assert capsys.readouterr().err == ""
