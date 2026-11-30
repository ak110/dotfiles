import pathlib
import re

from scripts.verification_scan_rules import scan_files

_REPO_ROOT = pathlib.Path(__file__).resolve().parent
_RESULT_FILE_TOKENS = ("result_file", "結果JSON", "writer_sessions")
_OBSOLETE_RESULT_SUBJECT = re.compile(r"(?:(?:各対象|対象別|対象ごと)の(?:処理)?結果|再開先を結果ファイル)")
_DUAL_RECORD = re.compile(r"(引き継ぎ記録|進捗ログ)(と|および|及び|、)(既存の|計画の)?(引き継ぎ記録|進捗ログ)")
_SUBSECOND_TERMS = ("秒以下", "開始・終了", "開始と終了")
_TIMING_EXCEPTIONS = ("旧形式", "計画が無い", "計画なし", "境界と離れ", "境界から離れ", "計画前")


def _result_file_violations(text: str) -> list[str]:
    write_actions = ("保存する", "書き出す", "へ書く")
    return [
        sentence
        for sentence in _sentences(text)
        if any(token in sentence for token in _RESULT_FILE_TOKENS)
        or (
            _OBSOLETE_RESULT_SUBJECT.search(sentence)
            and "ファイル" in sentence
            and any(verb in sentence for verb in write_actions)
        )
    ]


def _sentences(text: str) -> list[str]:
    blocks = re.split(r"\n\s*\n|\n(?=\s*(?:[-*] |\d+\. |#+ ))", text)
    return [sentence for block in blocks for sentence in "".join(line.strip() for line in block.splitlines()).split("。")]


def _dual_verification_record_violations(text: str) -> list[str]:
    return [sentence for sentence in _sentences(text) if "検証結果" in sentence and _DUAL_RECORD.search(sentence)]


def _handwritten_timing_violations(text: str) -> list[str]:
    violations = []
    for sentence in _sentences(text):
        if "結果・特記事項" not in sentence or not any(term in sentence for term in _SUBSECOND_TERMS):
            continue
        limited = ("だけ" in sentence or "のみ" in sentence) and any(scope in sentence for scope in _TIMING_EXCEPTIONS)
        if not limited:
            violations.append(sentence)
    return violations


def _skill_documents() -> list[pathlib.Path]:
    return scan_files(__file__)


def _all_repos_documents() -> list[pathlib.Path]:
    return scan_files(__file__, "all-repos")


# test-copy-contract: testerは文書に書かれた永続化の契約を直接確認する。
def test_all_repos_has_no_unread_result_file() -> None:
    documents = _all_repos_documents()
    assert documents
    for path in documents:
        assert not _result_file_violations(path.read_text(encoding="utf-8")), (
            f"{path}に読み手のいない結果ファイルの書込要求が戻った。対象別の結果は完了報告へ書く。"
        )


def test_skills_record_verification_once() -> None:
    violations = [
        f"{path}: {sentence}"
        for path in _skill_documents()
        for sentence in _dual_verification_record_violations(path.read_text(encoding="utf-8"))
    ]
    assert not violations, "検証結果を引き継ぎ記録と進捗ログへ重ねて記録する要求が戻った。記録先は1か所にする。\n" + "\n".join(
        violations
    )


def test_skills_have_no_handwritten_subsecond_times() -> None:
    violations = [
        f"{path}: {sentence}"
        for path in _skill_documents()
        for sentence in _handwritten_timing_violations(path.read_text(encoding="utf-8"))
    ]
    assert not violations, (
        "新形式の計画の結果・特記事項欄へ秒以下の開始・終了を手書きする要求が戻った。日時セルの時刻を使う。\n"
        + "\n".join(violations)
    )


def test_invariants_reject_reintroduced_records() -> None:
    assert _result_file_violations("結果を`result_file`へUTF-8のJSONで保存する。\n")
    assert _result_file_violations("対象別の結果を管理下の一時領域の結果ファイルへUTF-8のJSONで保存する。")
    assert not _result_file_violations("初回取得の結果は、候補と開始時集合に分け、それぞれのファイルへ保存する。")
    assert not _result_file_violations("候補取得の結果ファイル（candidate_file）と開始時集合（snapshot_file）を保存する。")
    assert _result_file_violations("各対象の処理結果を完了報告へ書き、管理下の一時領域の結果ファイルへUTF-8のJSONで保存する。")

    dual = "## 継続する工程\n\n2. 実装: `検証結果`を引き継ぎ記録と進捗ログへ記録する。\n"
    assert _dual_verification_record_violations(dual)
    assert _dual_verification_record_violations(dual.replace("引き継ぎ記録と進捗ログ", "引き継ぎ記録と\n   進捗ログ"))

    handwritten = "## 工程の計測と統合準備\n\n- 秒以下を持つ時差付きの開始・終了と観測元を`結果・特記事項`欄へ保存する。"
    assert _handwritten_timing_violations(handwritten)
    assert _handwritten_timing_violations(handwritten.replace("と観測元を`結果", "と観測元を\n  `結果"))


def test_invariants_accept_legitimate_time_records() -> None:
    legacy = (
        "## 工程の計測と統合準備\n\n"
        "- 日時セルが分の精度の旧形式の計画と計画が無い引き継ぎ記録だけ、"
        "秒以下の時差付きの開始・終了と観測元を`結果・特記事項`欄へ書く。\n"
        "- 計画の進捗ログへ検証の開始と終了を記録する。\n"
    )
    assert not _handwritten_timing_violations(legacy)
    separate = "## 工程の計測と統合準備\n\n- 追記の時刻が工程の境界と離れる場合だけ、秒以下の時刻を`結果・特記事項`欄へ書く。"
    assert not _handwritten_timing_violations(separate)
    single = "## 継続する工程\n\n2. 実装: `検証結果`は計画の進捗ログ（計画が無ければ引き継ぎ記録）の1か所へ記録する。\n3. 次\n"
    assert not _dual_verification_record_violations(single)
    assert not _dual_verification_record_violations(single.replace("検証結果", "結合と単体の両方の検証結果"))
