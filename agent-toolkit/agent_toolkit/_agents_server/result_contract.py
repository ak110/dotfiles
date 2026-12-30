from __future__ import annotations

import contextlib
import pathlib
import re
from collections.abc import Iterable
from typing import Any

from agent_toolkit._agents_server.launch_requests_continuation import named_followup_body
from agent_toolkit._agents_server.launch_requests_materials import changed_screens, reader_fit_targets
from agent_toolkit._agents_server.result_projection import (
    CONTEXT_HANDOFF_CLASSIFICATION,
    RESULT_MARKER,
    reported_classifications,
    result_lines,
)
from agent_toolkit._agents_server.runtime_result_evidence import has_runtime_evidence
from agent_toolkit._agents_server.state import SessionState
from agent_toolkit._agents_server.tool_descriptions import FREEFORM_RESULT_CONTRACT_KINDS
from agent_toolkit._agents_server.turn_state import ResultContractWait
from agent_toolkit._common import renamed_fields, task_documents
from agent_toolkit._common.next_action import ActionableError

_REASON_PREFIX = "続行できない理由:"
_CLASSIFICATION_PREFIX = "続行できない区分:"

_STATE_HEAD = "状態: completed"

_RESULT_GUIDANCE = (
    "初回依頼の返却書式:\n"
    "正常に終えたときは、最終応答の先頭を次の行にする。その下に指定の項目を書く。"
    "項目の指定がなければ「結果:」と「根拠:」を使う。\n"
    f"{_STATE_HEAD}\n"
    "続行できないときは、該当する結果の行を次の2行に置き換える。インデントは揃える。\n"
    f"{_CLASSIFICATION_PREFIX} <所定の区分>\n"
    f"{_REASON_PREFIX} <不足する前提と再開条件>"
)
INITIAL_FREEFORM_RESULT_GUIDANCE = _RESULT_GUIDANCE + (
    "\n完了通知で同じセッションが再開される対象を待つだけなら、最後の行に次の待機表明を置く。"
    "前に状況の説明を書いてよいが、返却の固定行と続行できない区分・理由は混ぜない。\n"
    "待機中: <実行識別子>"
)


_ENGINES_WITHOUT_AUTO_RESUME = frozenset({"agy"})
"""`antigravity.py`が、待機表明でターンを終えないよう求める`PUBLIC_WAIT_NOTICE`を渡すエンジン。
pyfltr: allow-comment(連動先)
"""


def initial_result_guidance(launch_kind: str, role: object, engine: str) -> str:
    if launch_kind not in FREEFORM_RESULT_CONTRACT_KINDS or role:
        return ""
    return "\n\n" + (_RESULT_GUIDANCE if engine in _ENGINES_WITHOUT_AUTO_RESUME else INITIAL_FREEFORM_RESULT_GUIDANCE)


def declared_result_heads(document: pathlib.Path | None) -> tuple[str, ...]:
    declaration = task_documents.read_declaration(document) if document is not None else None
    return declaration.result_heads if isinstance(declaration, task_documents.TaskDocumentDeclaration) else ()


def has_completed_line(visible_lines: Iterable[str]) -> bool:
    return any(line.rstrip() == _STATE_HEAD for line in visible_lines)


def wait_statement_targets(message: object) -> list[str]:
    if not isinstance(message, str) or "待機" not in message:
        return []
    return [match[1] for line in result_lines(message) if (match := re.match(r"待機中?[:：]\s*(.*[0-9A-Za-z].*)", line))]


def wait_statement_target(message: object) -> str | None:
    targets = wait_statement_targets(message)
    return targets[-1] if targets else None


def declares_completion(session: SessionState, message: object) -> bool:
    if not isinstance(message, str) or wait_statement_target(message) is not None or reported_classifications(message):
        return False
    lines = result_lines(message)
    heads = declared_result_heads(task_documents.launched_task_document(session.prompt))
    return has_completed_line(lines) or any(leading_head(line, heads) for line in lines)


def is_wait_statement(message: object, result_heads: tuple[str, ...] = ()) -> bool:
    if not isinstance(message, str) or wait_statement_target(message) is None:
        return False
    rest = [line for line in result_lines(message) if not re.match(r"待機中?[:：]", line)]
    return not _has_result(rest, result_heads)


def is_session_wait_statement(session: SessionState, message: object) -> bool:
    return is_wait_statement(message, declared_result_heads(task_documents.launched_task_document(session.prompt)))


def _has_result(lines: list[str], heads: tuple[str, ...]) -> bool:
    return bool(RESULT_MARKER.search("\n".join(lines))) or any(leading_head(line, heads) for line in lines)


RECOVERY_NEXT_ACTION = (
    "返却の本文を読む。求めた結果がそろっていれば、そのまま受け取る。"
    "途中の報告なら、この結果のsession_idへ`atk agents send-message`で残りを続けるよう指示する。"
)
_NOT_RECHECKED = frozenset({"external_wait", CONTEXT_HANDOFF_CLASSIFICATION})
_VALID_CLASSIFICATIONS = frozenset(
    {
        "user_decision",
        "authorization",
        "owner_input",
        "inaccessible_input",
        "permission_denied",
        "external_wait",
        "runtime_unavailable",
        CONTEXT_HANDOFF_CLASSIFICATION,
    }
)


def invalid_result_reason(session: SessionState, result: dict[str, Any]) -> str | None:
    document = task_documents.launched_task_document(session.prompt)
    freeform = session.launch_kind in FREEFORM_RESULT_CONTRACT_KINDS
    role = document is not None and task_documents.is_agent_toolkit_task_document(document)
    if result.get("status") != "completed" or not (role or freeform):
        return None
    message = result.get("agent_message")
    if not isinstance(message, str):
        return "返却の本文がありません" if role or document is None else None
    reported = reported_classifications(message)
    if freeform and "runtime_unavailable" in reported and not has_runtime_evidence(session, message):
        return (
            "runtime_unavailableに対応する、このターンの失敗した呼び出しを確認できません。"
            "続けられる作業を続けるか、失敗した呼び出しの結果の文を24文字以上そのまま引用してください。"
            "予算・時間枠・ツール回数枠の自己推定は実行不能の証拠になりません"
        )
    if not role and (document is not None or session.model_type == "orchestrate"):
        return None
    if not _has_result(result_lines(message), declared_result_heads(document)):
        return (
            "仕事が終わったのか途中なのかを示す行が、返却のどこにもありません。"
            f"途中なら残りを終えてから、完了なら`{_STATE_HEAD}`"
            + "".join(f"か`{head}`" for head in declared_result_heads(document))
            + "の行を付けて、結果の全文を返してください"
        )
    if document is None or reported or wait_statement_target(message) is not None:
        return None
    if document.name == "exec-review.subagent.md":
        return _missing_reader_check(message)
    if document.name == "reader-fit-review.subagent.md":
        return _missing_reader_fit_targets(session, document, message)
    if document.name == "ui-ux-review.subagent.md":
        return _missing_renderings(session, document, message)
    return None


def _missing_reader_check(message: str) -> str | None:
    text = message
    for line in result_lines(message):
        label, separator, path = line.partition(":")
        if separator and label in renamed_fields.REVIEW_RESULT_FILE_LABELS:
            with contextlib.suppress(OSError, UnicodeDecodeError, ValueError):
                text += "\n" + pathlib.Path(path.strip()).read_text(encoding="utf-8")
    if "レビューHEAD" not in text:
        return None
    if "読者別探索" in text and not re.search(
        r"(?m)^\W*読者別探索\W*[:：]\W*(?:未実施|未確認|行ってい?ない|行っていません)", text
    ):
        return None
    return "実行レビューの返却に、行った結果が書かれていない観点があります: 読者別探索"


def _missing_reader_fit_targets(session: SessionState, document: pathlib.Path, message: str) -> str | None:
    try:
        targets = reader_fit_targets(_current_named_input(session, document, "成果物"))
    except ActionableError, KeyError, ValueError:
        return None
    missing = []
    for target in targets:
        parts = pathlib.PurePath(target).parts
        tails = ["/".join(parts[-size:]) for size in range(1, len(parts) + 1)]
        others = ["/" + "/".join(pathlib.PurePath(other).parts) for other in targets if other != target]
        tail = next((tail for tail in tails if not any(other.endswith("/" + tail) for other in others)), target)
        if tail not in message.replace("\\", "/"):
            missing.append(target)
    return f"返却に、依頼した成果物の判定がありません: {'、'.join(missing)}" if missing else None


def _missing_renderings(session: SessionState, document: pathlib.Path, message: str) -> str | None:
    lines = message.replace("*", "").replace("`", "").splitlines()
    if not any(re.search(r"判定[:：]\s*合格", line) for line in lines):
        return None
    try:
        screens = changed_screens(_current_named_input(session, document, "変更画面"))
    except ActionableError, KeyError, ValueError:
        return None
    rows: dict[int, list[str]] = {}
    for line in lines:
        if match := re.search(r"変更画面の実描画[:：]?\s*(\d+)", line):
            rows.setdefault(int(match[1]), []).append(line)
    bases = _capture_bases(lines) if rows else {}
    others = [line for line in lines if not re.search(r"記録[:：]", line)]
    missing = [
        f"番号{number}（{screen[:40]}）"
        for number, screen in enumerate(screens, start=1)
        if not any(_shows_saved_file(line, bases) for line in (rows.get(number, []) if rows else others))
    ]
    if not missing:
        return None
    return (
        f"合格とした変更画面に、保存したキャプチャーがありません: {'、'.join(missing)}。"
        "実際に描画して保存したファイルの絶対パスを画面ごとに書いてください（修正の範囲外なら前回のものでよい）。"
        "描画できない画面がある時は合格にしないでください"
    )


def _capture_bases(lines: list[str]) -> dict[str, set[pathlib.Path]]:
    bases: dict[str, set[pathlib.Path]] = {}
    for line in lines:
        for name, value in re.findall(r"([\w.…-]+)>?\s*[=＝:：]\s*((?:/|[A-Za-z]:[\\/])[^\s|、。（）()「」]+)", line):
            path = pathlib.Path(value)
            if path.is_absolute() and path.is_dir():
                bases.setdefault(name, set()).add(path)
                if alias := re.search(r"[A-Za-z0-9_.…-]+$", name):
                    bases.setdefault(alias[0], set()).add(path)
    return bases


def _shows_saved_file(line: str, bases: dict[str, set[pathlib.Path]]) -> bool:
    candidates = [cell.strip() for cell in line.split("|")]
    candidates += re.findall(r"(?:[A-Za-z]:[\\/]|(?<![A-Za-z0-9_.…-])<?[A-Za-z0-9_.…-]+>?/|/)[^\s|、。（）()「」]+", line)
    for candidate in candidates:
        with contextlib.suppress(OSError, ValueError):
            path = pathlib.Path(candidate)
            if not path.is_absolute() and len(path.parts) > 1:
                name, *rest = path.parts
                if name in {"…", "..."}:
                    choices = {base for paths in bases.values() for base in paths}
                    matching = {base for base in choices if base.name == rest[0]}
                    if matching:
                        choices, rest = matching, rest[1:]
                else:
                    choices = bases.get(name.strip("<>"), set())
                if len(choices) != 1:
                    continue
                path = next(iter(choices)).joinpath(*rest)
            if path.is_absolute() and path.is_file():
                return True
    return False


def _head_matches(line: str, head: str) -> bool:
    if ":" in head:
        return line.startswith(head)
    return line == head or line.startswith((head + "（", head + ":", head + "："))


def leading_head(line: str, heads: Iterable[str]) -> str | None:
    """見出しの後にコロンと値を続けた行も見出しとして扱う。
    2026-12-15、agyの担当が`<見出し>: <パス>`と書き、正常な返却が失敗と判定された。
    pyfltr: allow-comment(判断の理由)
    """
    stripped = line.strip()
    return next((head for head in heads if _head_matches(stripped, head)), None)


def _current_named_input(session: SessionState, document: pathlib.Path, name: str) -> str:
    declaration = task_documents.read_declaration(document)
    instructions = (
        {item.instruction for item in declaration.continuations if name in item.accepted}
        if isinstance(declaration, task_documents.TaskDocumentDeclaration)
        else set()
    )
    for followup in reversed(session.followup_prompts):
        lines = followup.strip().splitlines()

        if lines and lines[0] in instructions:
            params = task_documents.parse_named_inputs(named_followup_body(followup).strip().splitlines()[1:])
            if name in params:
                return params[name]
    return task_documents.task_prompt_inputs(session.prompt)[name]


def hold_invalid_result(session: SessionState, result: dict[str, Any], *, allow_hold: bool = True) -> bool:
    reason = invalid_result_reason(session, result)
    if reason is None:
        if session.result_contract_recovery_consumed or not _needs_recheck(session, result):
            return False
        reason = "不足の前提を再確認し、担当内で補える残工程を完遂してください"
    if not allow_hold or session.result_contract_recovery_consumed:
        error = result.get("error")
        result["error"] = {
            **(error if isinstance(error, dict) else {}),
            "resultContract": reason,
            "nextAction": RECOVERY_NEXT_ACTION,
        }
        return False
    session.hold_result(ResultContractWait(result, reason))
    session.status = "running"
    session.record_turn_completed()
    session.touch()
    return True


def _needs_recheck(session: SessionState, result: dict[str, Any]) -> bool:
    document = task_documents.launched_task_document(session.prompt)
    role = document is not None and task_documents.is_agent_toolkit_task_document(document)
    message = result.get("agent_message")
    return (
        (session.launch_kind == "explore" or role)
        and result.get("status") == "completed"
        and isinstance(message, str)
        and bool(left := reported_classifications(message) - _NOT_RECHECKED)
        and not (left == {"owner_input"} and document is not None and _awaits_ci_fix(document, message))
    )


def _awaits_ci_fix(document: pathlib.Path, message: str) -> bool:
    """公開担当はCIの失敗を直さない定めで、確かめ直させても担当内で進む作業がない。 pyfltr: allow-comment(判断の理由)"""
    return document.name == "publication.subagent.md" and any(
        re.match(r"CIの結果[:：]\s*CI修正待ち", line) for line in result_lines(message)
    )
