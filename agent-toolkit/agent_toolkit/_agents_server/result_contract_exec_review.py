from __future__ import annotations

import json
import pathlib
import re
import subprocess
from collections.abc import Mapping

from agent_toolkit._agents_server.result_projection import visible_result_lines
from agent_toolkit._git import command as git_command
lazy from agent_toolkit._agents_server.launch_requests_materials import exec_review_originals
lazy from agent_toolkit._plan import review_contract

_REVIEW_HEAD = "レビューHEAD:"
_START = "レビュー開始時点:"
_OID = re.compile(r"[0-9a-f]{40}")
_EXIT_CODE = re.compile(r"終了|exit|rc=", re.IGNORECASE)
_ABSOLUTE_PATH = re.compile(r"(/[^\s（）()「」、。，,；;]+)")
_DOCUMENT_SUFFIXES = ("*.md", "*.md.tmpl")
_ORIGINAL = "正式原本:"
_READER = "読者別探索:"
_RECURRENCE = "再発防止観点:"
_RECURRENCE_VALUES = ("確認済み", "該当文書なし")
_NO_DOCUMENTS = "文章成果物なし"
READER_EXAMPLES = (
    '読者別探索: {"files":{"<相対パス>":{"sessions":["<ID>"]}},"external":{}}',
    '読者別探索: {"files":{"<相対パス>":{"omission":"再点検対象なし"}},"external":{}}',
    '読者別探索: {"files":{"<相対パス>":{"direct":[{"読者像":"<読者像>","判定":"<判定>",'
    '"根拠":"<根拠>","証拠":"<証拠の絶対パス>"}]}},"external":{}}',
    "読者別探索: 文章成果物なし",
)
RECURRENCE_EXAMPLES = (
    "再発防止観点: 確認済み（<走査記録の所在>）",
    "再発防止観点: 該当文書なし（<検索と終了コード>）",
)


def exec_review_reason(message: str, *, cwd: str | None = None, inputs: Mapping[str, str] | None = None) -> str | None:
    """申告行の形と、`cwd`・起動時の入力があれば差分・入力・管理表との一致を判定する。  pyfltr: allow-comment

    受領側と、担当が返却の前に実行する`atk run-script check-exec-review-return`が同じ判定を使う。
    """
    lines = _lines(message)
    original = _value(lines, _ORIGINAL)
    source = "返却の本文"
    if original is not None:
        try:
            lines = _lines(pathlib.Path(original).read_text(encoding="utf-8"))
            source = f"正式原本 {original}"
        except OSError, UnicodeDecodeError, ValueError:
            pass
    if _value(lines, _REVIEW_HEAD) is None:
        return None
    problems: list[str] = []
    reader = _value(lines, _READER)
    if (reader_problem := _reader_problem(reader)) is not None:
        problems.append(f"読者別探索: {reader_problem}。受理される行の例: {' / '.join(READER_EXAMPLES)}")
    elif cwd is not None and (document_problem := _document_problem(lines, reader, cwd)) is not None:
        problems.append(f"読者別探索: {document_problem}")
    recurrence = _value(lines, _RECURRENCE)
    if (recurrence_problem := _recurrence_problem(recurrence)) is not None:
        problems.append(f"再発防止観点: {recurrence_problem}。受理される行の例: {' / '.join(RECURRENCE_EXAMPLES)}")
    if inputs is not None:
        problems += _input_problems(lines, inputs)
        if contract_problem := _contract_problem(lines, inputs):
            problems.append(contract_problem)
    if not problems:
        return None
    return (
        f"実行レビューの返却で、行った観点の申告行を受理できません（読んだ本文: {source}）。\n"
        + "\n".join(f"- {problem}" for problem in problems)
        + "\n行の先頭に項目名を置き、値を例の形で書いて申告を直すか、"
        "担当の中で観点を行えなければ続行できない区分と理由の2行で返してください"
    )


def _contract_problem(lines: list[str], inputs: Mapping[str, str]) -> str | None:
    value = inputs.get("review_contract", "")
    originals = inputs.get("評価用WI原本", "")
    if not value and not originals:
        return None
    try:
        contract = review_contract.contract_text(value) if value else ""
        review_contract.validate_clause_verdicts(contract, lines)
        if originals or value:
            selected = exec_review_originals(inputs)
            texts = {name: text for name, (_path, text) in selected.items()}
            required = review_contract.condition_requirements(texts)
            if required and (value or any(reflections is not None for _count, reflections in required.values())):
                review_contract.validate(
                    contract, required, originals=texts, original_paths={name: path for name, (path, _text) in selected.items()}
                )
                review_contract.validate_condition_verdict_coverage(contract, lines, required.keys())
            if originals:
                review_contract.validate_origin_verdicts("\n".join(lines), texts)
    except (OSError, ValueError) as error:
        return f"review_contract: {error}"
    return None


def _lines(text: str) -> list[str]:
    return [line.strip().removeprefix("- ") for line in visible_result_lines(text)]


def _value(lines: list[str], prefix: str) -> str | None:
    for line in lines:
        if line.startswith(prefix):
            return line.removeprefix(prefix).strip()
    return None


def _shown(value: str) -> str:
    return f"`{value if len(value) <= 80 else value[:80] + '…'}`"


def _recurrence_problem(value: str | None) -> str | None:
    if value is None:
        return "`再発防止観点:`で始まる行が無い"
    for head in _RECURRENCE_VALUES:
        if value.startswith(head):
            detail = value.removeprefix(head).strip(" 　（）()")
            if not detail:
                return f"値{_shown(value)}に括弧書きの走査記録の所在か、検索と終了コードが無い"
            if head == _RECURRENCE_VALUES[1]:
                return None if _EXIT_CODE.search(detail) else f"値{_shown(value)}に検索の終了コードが無い"
            return _scan_record_problem(detail)
    return f"値{_shown(value)}が`確認済み`か`該当文書なし`で始まらない（インラインコードの記号や文章で始めると読めない）"


def _reader_problem(value: str | None) -> str | None:
    if value is None:
        return "`読者別探索:`で始まる行が無い"
    if value == _NO_DOCUMENTS:
        return None
    try:
        declared, _ = json.JSONDecoder().raw_decode(value)
    except ValueError:
        return (
            f"値{_shown(value)}が1行JSONの`{{`か`文章成果物なし`で始まらない"
            "（インラインコードの記号や文章で始めるとJSONとして読めない）"
        )
    if not isinstance(declared, dict):
        return f"値{_shown(value)}がJSONのオブジェクトではない"
    groups = {group: declared.get(group) for group in ("files", "external")}
    for group, targets in groups.items():
        if isinstance(targets, dict) and any(key in targets for key in ("omission", "sessions", "direct")):
            return (
                f'`{group}`の値全体を`{{"omission":…}}`などの申告にしている。'
                f'申告は`{group}`の対象パスごとの値に書く（`{{"{group}":{{"<パス>":{{"omission":"再点検対象なし"}}}}}}`）'
            )
    targets = {
        f"{group}の{key}": target for group, items in groups.items() if isinstance(items, dict) for key, target in items.items()
    }
    if not targets:
        return "`files`・`external`のどちらにも対象が無い（対象が無い初回は`文章成果物なし`と書く）"
    undone = [name for name, target in targets.items() if not _target_done(target)]
    if undone:
        return f"対象{'、'.join(undone)}の値に空でない`sessions`・`direct`・`omission`のどれも無い"
    return None


def _target_done(target: object) -> bool:
    if not isinstance(target, dict):
        return False
    sessions = target.get("sessions")
    direct = target.get("direct")
    omission = target.get("omission")
    return (
        (isinstance(sessions, list) and bool(sessions))
        or (isinstance(direct, list) and bool(direct))
        or (isinstance(omission, str) and bool(omission.strip()))
    )


def _scan_record_problem(detail: str) -> str | None:
    match = _ABSOLUTE_PATH.search(detail)
    if match is None:
        return f"確認済みの所在{_shown(detail)}が走査記録の絶対パスではない"
    try:
        record = pathlib.Path(match[1]).read_text(encoding="utf-8")
    except OSError, UnicodeDecodeError:
        return f"走査記録{_shown(match[1])}を読めない（検索を行い、その記録を保存してから申告する）"
    if not _EXIT_CODE.search(record):
        return f"走査記録{_shown(match[1])}に検索のコマンドの終了コードが無い"
    return None


def _changed_documents(cwd: str, start: str, head: str) -> list[str] | None:
    try:
        completed = git_command.run(
            ["diff", "--name-only", "--diff-filter=d", start, head, "--", *_DOCUMENT_SUFFIXES],
            cwd=cwd,
            capture_output=True,
            text=True,
            check=False,
            timeout=30,
        )
    except OSError, subprocess.SubprocessError:
        return None
    if completed.returncode != 0:
        return None
    return [line for line in completed.stdout.splitlines() if line]


def _document_problem(lines: list[str], reader: str | None, cwd: str) -> str | None:
    start, head = _value(lines, _START), _value(lines, _REVIEW_HEAD)
    if reader is None or start is None or head is None or not (_OID.fullmatch(start) and _OID.fullmatch(head)):
        return None
    changed = _changed_documents(cwd, start, head)
    if not changed:
        return None
    if reader == _NO_DOCUMENTS:
        missing = changed
    else:
        declared, _ = json.JSONDecoder().raw_decode(reader)
        files = declared.get("files")
        missing = [path for path in changed if not (isinstance(files, dict) and path in files)]
    if not missing:
        return None
    shown = "、".join(missing[:5]) + (" ほか" if len(missing) > 5 else "")
    return (
        f"レビュー開始時点からレビューHEADまでに変わった文章成果物{shown}が`files`に無い。"
        '判定対象外のcommitだけの変更なら、そのパスの値を`{"omission":"<判定対象外の理由>"}`にする'
    )


def _input_problems(lines: list[str], inputs: Mapping[str, str]) -> list[str]:
    if inputs.get("round", "1").strip() != "1" or inputs.get("rewrite_map", "").strip():
        return []
    problems: list[str] = []
    expected = inputs.get("開始時のHEAD", "").strip()
    start = _value(lines, _START)
    if _OID.fullmatch(expected) and start is not None and start != expected:
        problems.append(
            f"レビュー開始時点: 値{_shown(start)}が起動時の入力`開始時のHEAD`の{expected}と違う。"
            "初回で履歴の書き換えが無い時は、入力の40桁をそのままコピーする"
        )
    if (table := _missing_review_table(inputs.get("計画", ""))) is not None:
        problems.append(
            f"指摘管理表: 正式の表{table}が無い。表は`atk review-table init {table}`で計画と同じ場所に作り、"
            "別の場所に作った表は使わない"
        )
    return problems


def _missing_review_table(plans: str) -> str | None:
    value = plans.strip()
    if not value:
        return None
    try:
        decoded = json.loads(value) if value.startswith("[") else [value]
    except ValueError:
        return None
    paths = [pathlib.Path(item) for item in decoded if isinstance(item, str) and item.endswith(".md")]
    if not paths or not all(path.is_absolute() for path in paths):
        return None
    tables = [path.with_name(path.name.removesuffix(".md") + ".exec-review.tsv") for path in paths]
    if any(table.exists() for table in tables):
        return None
    return str(tables[0])
