import json
import subprocess

import pytest

from agent_toolkit._agents_server import launch_prompts, result_contract, result_contract_exec_review, state
from agent_toolkit._common import task_documents

_HEAD = "0" * 40
_SESSIONS = '{"files":{"a.md":{"sessions":["0123abcd"]}},"external":{}}'
_DIRECT = '{"files":{"a.md":{"direct":[{"読者像":"実装担当","判定":"適合","根拠":"本文","証拠":"/r.md"}]}},"external":{}}'
_OMITTED = '{"files":{"a.md":{"omission":"再点検対象なし"}},"external":{}}'
_NOT_LAUNCHED = '{"files":{"a.md":{"sessions":[]}},"external":{}}（起動も直接確認もしていない）'


_SCAN = {"path": "/scan.md"}


@pytest.fixture(autouse=True)
def _scan_record(tmp_path):
    """申告する走査記録を実在させる。`/scan.md`の申告はこの記録の絶対パスに置き換わる。  pyfltr: allow-comment"""
    record = tmp_path / "scan-record.md"
    record.write_text("git grep -l '# 再発防止セルフチェック観点' 終了コード1\n", encoding="utf-8")
    _SCAN["path"] = str(record)


def _session(tmp_path, inputs: dict[str, str] | None = None, followups: tuple[str, ...] = ()):
    role = task_documents.require_role_document(launch_prompts.PLUGIN_ROOT, "exec-review")
    prompt = f"次の文書の手順を実行せよ（出所: {role}）。\n"
    if inputs is not None:
        prompt += "入力:\n" + "".join(f"{name}: {value}\n" for name, value in inputs.items())
    session = state.SessionState("exec-review", str(tmp_path), prompt=prompt)
    session.followup_prompts = tuple(followups)
    return session


def _message(reader: str | None, recurrence: str | None, *, start: str = _HEAD, head: str = _HEAD) -> str:
    lines = ["状態: completed", f"レビューHEAD: {head}", "未解決の指摘数: 0"]
    if reader is not None:
        lines.append(f"読者別探索: {reader}")
    if recurrence is not None:
        lines.append(f"再発防止観点: {recurrence.replace('/scan.md', _SCAN['path'])}")
    lines += [f"レビュー開始時点: {start}", "前回確認版の開始時点: なし", "前回確認版HEAD: なし", "再レビュー: 不要（初回）"]
    return "\n".join(lines) + "\n"


def _reason(tmp_path, message: str, **session) -> str | None:
    result = {"status": "completed", "agent_message": message}
    return result_contract.invalid_result_reason(_session(tmp_path, **session), result)


@pytest.mark.parametrize(
    ("reader", "recurrence"),
    [
        (_SESSIONS, "確認済み（/scan.md）"),
        (_DIRECT, "確認済み（/scan.md）"),
        (_OMITTED, "該当文書なし（rg -l 終了コード1）"),
        ("文章成果物なし", "確認済み（/scan.md）"),
    ],
)
def test_performed_viewpoints_are_accepted(tmp_path, reader, recurrence):
    assert _reason(tmp_path, _message(reader, recurrence)) is None


@pytest.mark.parametrize(
    ("reader", "recurrence", "missing"),
    [
        (_NOT_LAUNCHED, "時間の都合で実施していない。", ("読者別探索", "再発防止観点")),
        (_SESSIONS, None, ("再発防止観点",)),
        (_SESSIONS, "確認済み", ("再発防止観点",)),
        (None, "確認済み（/scan.md）", ("読者別探索",)),
        ('{"files":{},"external":{}}', "確認済み（/scan.md）", ("読者別探索",)),
        ("起動していない", "確認済み（/scan.md）", ("読者別探索",)),
    ],
)
def test_skipped_viewpoints_are_rejected(tmp_path, reader, recurrence, missing):
    reason = _reason(tmp_path, _message(reader, recurrence))
    assert reason is not None
    for name in missing:
        assert name in reason
    for name in {"読者別探索", "再発防止観点"} - set(missing):
        assert name not in reason


def test_original_document_is_checked(tmp_path):
    original = tmp_path / "result.md"
    original.write_text(_message(_NOT_LAUNCHED, None), encoding="utf-8")
    assert _reason(tmp_path, f"状態: completed\n正式原本: {original}\n") is not None
    original.write_text(_message(_SESSIONS, "確認済み（/scan.md）"), encoding="utf-8")
    assert _reason(tmp_path, f"状態: completed\n正式原本: {original}\n") is None


def test_unable_to_continue_is_not_checked(tmp_path):
    message = "続行できない区分: owner_input\n続行できない理由: 観点の文書を取得できない\n"
    assert _reason(tmp_path, message) is None


def test_original_document_is_checked_even_with_a_summary_in_the_body(tmp_path):
    original = tmp_path / "result.md"
    original.write_text(_message(_DIRECT, "該当文書なし（rg -l 終了コード1）"), encoding="utf-8")
    body = (
        f"状態: completed\n正式原本: {original}\n\n読者別探索と再発防止観点の申告を補った。\n\n"
        f"- 読者別探索: 変更した.md 1件に`direct`を記した。\n- 再発防止観点: `該当文書なし`。\n- レビューHEAD: {_HEAD}\n"
    )
    assert _reason(tmp_path, body) is None

    original.write_text(_message(_NOT_LAUNCHED, "時間の都合で実施していない。"), encoding="utf-8")
    reason = _reason(tmp_path, body)
    assert reason is not None
    assert f"読んだ本文: 正式原本 {original}" in reason


def test_unreadable_original_document_falls_back_to_the_body(tmp_path):
    missing = tmp_path / "missing.md"
    assert _reason(tmp_path, f"状態: completed\n正式原本: {missing}\n") is None
    reason = _reason(tmp_path, f"正式原本: {missing}\n" + _message(_NOT_LAUNCHED, "確認済み（/scan.md）"))
    assert reason is not None
    assert "読んだ本文: 返却の本文" in reason


@pytest.mark.parametrize(
    ("reader", "expected"),
    [
        ('{"files":{"omission":"再点検対象なし"},"external":{}}', "`files`の値全体を"),
        (f"`{_OMITTED}`", "インラインコードの記号や文章で始めるとJSONとして読めない"),
        ("変更した.md 7件それぞれに`direct`を記した。", "1行JSONの`{`か`文章成果物なし`で始まらない"),
        (None, "`読者別探索:`で始まる行が無い"),
    ],
)
def test_rejection_names_the_source_the_value_and_the_accepted_form(tmp_path, reader, expected):
    reason = _reason(tmp_path, _message(reader, "確認済み（/scan.md）"))
    assert reason is not None
    assert "読んだ本文: 返却の本文" in reason
    assert expected in reason
    assert '{"files":{"<相対パス>":{"omission":"再点検対象なし"}},"external":{}}' in reason
    assert _reason(tmp_path, _message(_OMITTED, "確認済み（/scan.md）")) is None


def test_empty_sessions_rejection_shows_the_direct_form_that_is_accepted(tmp_path):
    """空の`sessions`だけの申告の拒否文に`direct`の例が出て、その例どおりに書き直すと受理される。  pyfltr: allow-comment

    2026-12-15、例に`direct`が無く、直接確認した担当が空の`sessions`の返却を2回続けた事象の回帰を防ぐ。
    """
    reason = _reason(tmp_path, _message('{"files":{"a.md":{"sessions":[]}},"external":{}}', "確認済み（/scan.md）"))
    assert reason is not None
    example = next(e for e in result_contract_exec_review.READER_EXAMPLES if '"direct"' in e)
    assert example in reason
    rewritten = example.partition(": ")[2].replace("<相対パス>", "a.md").replace("<証拠の絶対パス>", "/結果.md")
    assert _reason(tmp_path, _message(rewritten, "確認済み（/scan.md）")) is None


def test_accepted_examples_match_the_role_document(tmp_path):
    role = task_documents.require_role_document(launch_prompts.PLUGIN_ROOT, "exec-review").read_text(encoding="utf-8")
    examples = (*result_contract_exec_review.READER_EXAMPLES, *result_contract_exec_review.RECURRENCE_EXAMPLES)
    for example in examples:
        assert example in role
        filled = example.replace("<相対パス>", "a.md").replace("<ID>", "0123abcd")
        head, _, value = filled.partition(": ")
        reader = value if head == "読者別探索" else _SESSIONS
        recurrence = value.replace("<走査記録の所在>", "/scan.md").replace("<検索と終了コード>", "rg 終了コード1")
        recurrence = recurrence if head == "再発防止観点" else "確認済み（/scan.md）"
        assert _reason(tmp_path, _message(reader, recurrence)) is None


@pytest.mark.parametrize(
    ("recurrence", "expected"),
    [
        ("確認済み（/nonexistent/scan.md）", "を読めない"),
        ("確認済み（走査記録はレーンの記録にある）", "走査記録の絶対パスではない"),
        ("該当文書なし（git grepで探した）", "終了コードが無い"),
    ],
)
def test_recurrence_without_a_performed_search_is_rejected(tmp_path, recurrence, expected):
    """2026-12-08、再発防止観点の検索を省いた返却が、形の合った申告行だけで受理された。  pyfltr: allow-comment"""
    reason = _reason(tmp_path, _message(_SESSIONS, recurrence))
    assert reason is not None and "再発防止観点" in reason and expected in reason


@pytest.mark.parametrize(
    "recurrence",
    ["確認済み（/scan.md。終了コード1）", "確認済み: /scan.md。", "確認済み（「/scan.md」を参照）", "確認済み（/scan.md；rg）"],
)
def test_scan_record_path_ends_before_japanese_punctuation(tmp_path, recurrence):
    """走査記録の絶対パスの直後に句点や鉤括弧が続いても、パスだけを読んで受理する。  pyfltr: allow-comment"""
    assert _reason(tmp_path, _message(_SESSIONS, recurrence)) is None


def test_scan_record_without_an_exit_code_is_rejected(tmp_path):
    (tmp_path / "empty-scan.md").write_text("観点の文書を探した。\n", encoding="utf-8")
    reason = _reason(tmp_path, _message(_SESSIONS, f"確認済み（{tmp_path / 'empty-scan.md'}）"))
    assert reason is not None and "終了コードが無い" in reason


def _git(cwd, *args: str) -> str:
    return subprocess.run(["git", "-C", str(cwd), *args], check=True, capture_output=True, text=True).stdout.strip()


def _repository(tmp_path):
    repository = tmp_path / "repo"
    repository.mkdir()
    _git(repository, "init", "-q")
    _git(repository, "-c", "user.name=t", "-c", "user.email=t@example.com", "commit", "-q", "--allow-empty", "-m", "base")
    start = _git(repository, "rev-parse", "HEAD")
    for name in ("a.md", "b.md", "c.py"):
        (repository / name).write_text("x\n", encoding="utf-8")
    _git(repository, "add", ".")
    _git(repository, "-c", "user.name=t", "-c", "user.email=t@example.com", "commit", "-q", "-m", "change")
    return repository, start, _git(repository, "rev-parse", "HEAD")


@pytest.mark.parametrize(
    ("reader", "missing"),
    [
        ("文章成果物なし", ("a.md", "b.md")),
        (_SESSIONS, ("b.md",)),
        ('{"files":{"a.md":{"sessions":["0123abcd"]},"b.md":{"omission":"判定対象外のcommitだけの変更"}},"external":{}}', ()),
    ],
)
def test_reader_declaration_must_cover_the_changed_documents(tmp_path, reader, missing):
    """2026-12-08、差分に.mdが2件あるのに`文章成果物なし`と申告した返却が受理された。  pyfltr: allow-comment"""
    repository, start, head = _repository(tmp_path)
    reason = _reason(repository, _message(reader, "確認済み（/scan.md）", start=start, head=head))
    if not missing:
        assert reason is None
        return
    assert reason is not None and "読者別探索" in reason and "c.py" not in reason
    assert all(name in reason for name in missing)


_START = "1" * 40


@pytest.mark.parametrize(
    ("inputs", "followups", "start", "rejected"),
    [
        ({"開始時のHEAD": _START, "round": "1"}, (), "1" * 9 + "2" * 31, True),
        ({"開始時のHEAD": _START, "round": "1"}, (), _START, False),
        ({"開始時のHEAD": _START, "round": "2"}, (), "3" * 40, False),
        ({"開始時のHEAD": _START, "round": "1", "rewrite_map": "/map.json"}, (), "3" * 40, False),
        ({"開始時のHEAD": _START, "round": "1"}, ("再レビューせよ\nround: 2",), "3" * 40, False),
        ({"round": "1"}, (), "3" * 40, False),
    ],
)
def test_first_review_start_must_copy_the_launch_input(tmp_path, inputs, followups, start, rejected):
    """2026-12-08、入力の40桁と先頭9桁だけが一致する`レビュー開始時点:`を2回続けて受理した。  pyfltr: allow-comment"""
    reason = _reason(tmp_path, _message(_SESSIONS, "確認済み（/scan.md）", start=start), inputs=inputs, followups=followups)
    assert (reason is not None and "開始時のHEAD" in reason) == rejected


@pytest.mark.parametrize("table_exists", [True, False])
def test_first_review_needs_the_official_table_beside_the_plan(tmp_path, table_exists):
    """2026-12-08、担当が正式でない場所に表を作り、正式の表が無いまま返した。  pyfltr: allow-comment"""
    plans = [tmp_path / "10-0001_process-wi_レーン01.md", tmp_path / "10-0002_process-wi_レーン01.md"]
    if table_exists:
        (tmp_path / "10-0001_process-wi_レーン01.exec-review.tsv").write_text("", encoding="utf-8")
    inputs = {"round": "1", "計画": json.dumps([str(plan) for plan in plans], ensure_ascii=False)}
    reason = _reason(tmp_path, _message(_SESSIONS, "確認済み（/scan.md）"), inputs=inputs)
    assert (reason is not None and "指摘管理表" in reason) != table_exists
