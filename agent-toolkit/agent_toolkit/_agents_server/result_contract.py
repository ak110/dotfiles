from __future__ import annotations

import itertools
import pathlib
import re
from collections.abc import Callable, Iterable
from typing import Any

from agent_toolkit._agents_server.launch_requests_continuation import named_followup_body
from agent_toolkit._agents_server.launch_requests_materials import READER_FIT_TARGETS_FORM, changed_screens, reader_fit_targets
from agent_toolkit._agents_server.result_contract_exec_review import exec_review_reason
from agent_toolkit._agents_server.result_projection import CONTEXT_HANDOFF_CLASSIFICATION
from agent_toolkit._agents_server.result_projection import visible_result_lines as _visible_result_lines
from agent_toolkit._agents_server.runtime_result_evidence import has_runtime_evidence
from agent_toolkit._agents_server.state import SessionState
from agent_toolkit._agents_server.tool_descriptions import FREEFORM_RESULT_CONTRACT_KINDS
from agent_toolkit._agents_server.turn_state import ResultContractWait
from agent_toolkit._common import task_documents
from agent_toolkit._common.next_action import ActionableError

_REASON_PREFIX = "続行できない理由:"
_CLASSIFICATION_PREFIX = "続行できない区分:"

_STATE_PREFIX = "状態:"
_STATE_HEAD = f"{_STATE_PREFIX} completed"
_WAIT_PREFIX = "待機中:"

INITIAL_FREEFORM_RESULT_GUIDANCE = (
    "初回依頼の返却書式:\n"
    "正常に終えたときは、最終応答の先頭を次の行にする。その下に指定の項目を書く。"
    "項目の指定がなければ「結果:」と「根拠:」を使う。\n"
    f"{_STATE_HEAD}\n"
    "続行できないときは、該当する結果の行を次の2行に置き換える。インデントは揃える。\n"
    f"{_CLASSIFICATION_PREFIX} <所定の区分>\n"
    f"{_REASON_PREFIX} <不足する前提と再開条件>\n"
    "完了通知で同じセッションが再開される対象を待つだけなら、最後の行に次の待機表明を置く。"
    "前に状況の説明を書いてよいが、返却の固定行と続行できない区分・理由は混ぜない。\n"
    "待機中: <実行識別子>"
)


def initial_result_guidance(launch_kind: str, role: object) -> str:
    return "\n\n" + INITIAL_FREEFORM_RESULT_GUIDANCE if launch_kind in FREEFORM_RESULT_CONTRACT_KINDS and not role else ""


def declared_result_heads(document: pathlib.Path | None) -> tuple[str, ...]:
    declaration = task_documents.read_declaration(document) if document is not None else None
    return declaration.result_heads if isinstance(declaration, task_documents.TaskDocumentDeclaration) else ()


def has_completed_line(visible_lines: Iterable[str]) -> bool:
    """完了を示す単独の行があるかを返す。前置きを書く担当がいるため、行の位置は問わない。  pyfltr: allow-comment"""
    return any(line.rstrip() == _STATE_HEAD for line in visible_lines)


def _has_result_lines(lines: list[str], result_heads: tuple[str, ...]) -> bool:
    return any(
        line.startswith((_STATE_PREFIX, _REASON_PREFIX, _CLASSIFICATION_PREFIX))
        or any(_head_matches(line, head) for head in result_heads)
        for raw in lines
        if (line := raw.strip().removeprefix("- "))
    )


def wait_statement_target(message: object, result_heads: tuple[str, ...] = ()) -> str | None:
    if not isinstance(message, str) or _WAIT_PREFIX not in message:
        return None
    lines = [line for line in _visible_result_lines(message) if line.strip()]
    if not lines or not lines[-1].startswith(_WAIT_PREFIX + " ") or _has_result_lines(lines[:-1], result_heads):
        return None
    return lines[-1].removeprefix(_WAIT_PREFIX).strip() or None


def is_wait_statement(message: object, result_heads: tuple[str, ...] = ()) -> bool:
    return wait_statement_target(message, result_heads) is not None


def is_session_wait_statement(session: SessionState, message: object) -> bool:
    if not isinstance(message, str) or _WAIT_PREFIX not in message:
        return False
    return is_wait_statement(message, declared_result_heads(task_documents.launched_task_document(session.prompt)))


RECOVERY_NEXT_ACTION = (
    "agents_server.send_messageのsession_idにこの結果のsession_idを指定し、promptで同じsessionへ、"
    "診断に従い、正常返却は所定の成功行、続行不能は同じインデントの有効な区分と非空の理由の"
    "連続する2行を用い、成果と追加報告を保持して再提出するよう指示する。"
    "送信できない場合は、session_id・返却本文・診断を委譲元へ報告する。"
)
_UI_UX_EVIDENCE = (
    "類例の比較",
    "情報設計",
    "行の揃い",
    "冗長表示",
    "入力負担",
    "可読性・アクセシビリティ",
    "modern-web-guidanceのガイドと適用結果",
)
_UI_UX_VERDICTS = {"合格", "不合格", "未確定"}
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
    reason = _invalid_result_reason(session, result)
    message = result.get("agent_message")
    if reason is None or not isinstance(message, str) or _WAIT_PREFIX not in message:
        return reason
    lines = [line for line in _visible_result_lines(message) if line.strip()]
    if not any(line.startswith(_WAIT_PREFIX) for line in lines):
        return reason
    heads = declared_result_heads(task_documents.launched_task_document(session.prompt))
    if _has_result_lines(lines, heads):
        conflict = "返却の固定行または続行できない区分・理由と待機表明が混ざっています。"
    elif not lines[-1].startswith(_WAIT_PREFIX):
        conflict = "待機表明が最後の行にありません。"
    elif not lines[-1].removeprefix(_WAIT_PREFIX).strip():
        conflict = "待機表明に実行識別子がありません。"
    elif not lines[-1].startswith(_WAIT_PREFIX + " "):
        conflict = "コロンと実行識別子の間に半角空白が必要です。"
    else:
        return reason
    return (
        f"{reason}。{conflict}"
        "待機を続けるなら、返却の固定行や続行できない区分・理由と混ぜず、"
        "最後の行を「待機中: <実行識別子>」にしてください"
    )


def _invalid_result_reason(session: SessionState, result: dict[str, Any]) -> str | None:
    if result.get("status") != "completed":
        return None
    message = result.get("agent_message")
    if isinstance(message, str) and session.launch_kind in FREEFORM_RESULT_CONTRACT_KINDS:
        unavailable = re.finditer(
            r"(?m)^(?P<indent>[ \t]*)続行できない区分:[ \t]*runtime_unavailable[ \t]*\r?\n"
            r"(?P=indent)続行できない理由:[ \t]*(?P<reason>[^\r\n]*)",
            message,
        )
        visible_lines = _visible_result_lines(message)
        for claim in unavailable:
            if not visible_lines[len(message[: claim.start()].splitlines())]:
                continue
            reason_parts = [claim["reason"]]

            for line in message[claim.end() :].splitlines():
                if not line.strip():
                    continue
                if not (line.startswith(claim["indent"] + " ") or line.startswith(claim["indent"] + "- ")):
                    break
                reason_parts.append(line.strip())
            if not has_runtime_evidence(session, "\n".join(reason_parts)):
                return (
                    "runtime_unavailableの理由に対応する当turnの実行診断を確認できません。"
                    "続けられる作業を続けるか、当turnの失敗した呼出しの結果から"
                    "空白正規化後24文字以上の逐語診断を引用して再提出してください。"
                    "予算・時間枠・ツール回数枠の自己推定は実行不能の証拠になりません"
                )
    document = task_documents.launched_task_document(session.prompt)
    freeform_checked = session.launch_kind in FREEFORM_RESULT_CONTRACT_KINDS and document is None
    if not freeform_checked and (document is None or not task_documents.is_agent_toolkit_task_document(document)):
        return None
    if not isinstance(message, str):
        return "委譲の返却本文が必要です"
    if is_session_wait_statement(session, message):
        return None
    lines = _visible_result_lines(message)
    has_reason = False
    for index, line in enumerate(lines):
        match = re.fullmatch(r"(?P<indent>\s*)" + re.escape(_REASON_PREFIX) + r".*", line)
        if match is None:
            continue
        has_reason = True
        if not line.removeprefix(match.group("indent") + _REASON_PREFIX).strip() and (
            document is None or document.name != "reader-fit-review.subagent.md"
        ):
            return f"{index + 1}行目の続行できない理由が空です"
        if index == 0:
            return f"{index + 1}行目の続行できない理由の直前に同じインデントの続行できない区分がありません"
        expected = match.group("indent") + _CLASSIFICATION_PREFIX
        previous = lines[index - 1]
        if not previous.startswith(expected):
            return f"{index + 1}行目の続行できない理由の直前に同じインデントの続行できない区分がありません"
        classification = previous.removeprefix(expected).strip()
        if classification not in _VALID_CLASSIFICATIONS:
            return f"{index}行目の続行できない区分が閉集合外です: {classification}"
    if freeform_checked and not has_reason and not has_completed_line(lines):
        return f"{session.launch_kind}の返却が完了を示しません。コードブロックと引用の外に、状態: completedだけの行が必要です"
    if document is not None and document.name == "reader-fit-review.subagent.md":
        return _reader_fit_reason(session, document, message)
    if (
        document is not None
        and document.name == "ui-ux-review.subagent.md"
        and (not has_reason or any(line.startswith("判定:") for line in lines))
    ):
        return _ui_ux_result_reason(session, document, message)
    if (
        document is not None
        and document.name == "external-write-review.subagent.md"
        and any(line.startswith("再レビュー:") for line in lines)
    ):
        for label in ("再レビュー", "対象", "根拠", "理由"):
            values = [line.removeprefix(f"{label}:").strip() for line in lines if line.startswith(f"{label}:")]
            if len(values) != 1 or not values[0] or (label == "再レビュー" and values[0] not in {"要", "不要"}):
                return f"投稿前レビューの要否回答に有効な{label}の行が1行必要です"
        return None
    if document is not None and not has_reason:
        reason = _role_head_reason(document, message)
        if reason is None and document.name == "exec-review.subagent.md":
            return exec_review_reason(message, cwd=session.cwd or None, inputs=_exec_review_inputs(session))
        return reason
    return None


def _exec_review_inputs(session: SessionState) -> dict[str, str] | None:
    """配送した再レビューの指定を順に反映し、最後に受理した対象と返却を照合する。  pyfltr: allow-comment"""
    try:
        inputs = task_documents.task_prompt_inputs(session.prompt)
    except ActionableError:
        return None
    for followup in session.followup_prompts:
        lines = named_followup_body(followup).strip().splitlines()
        if lines and lines[0] == "再レビューせよ":
            params = task_documents.parse_named_inputs(lines[1:])
            inputs["round"] = params.get("round", "2")
            if head := params.get("対象HEAD", "").strip():
                inputs["対象HEAD"] = head
            if "review_contract" in params:
                inputs["review_contract"] = params["review_contract"]
    return inputs


def _ui_ux_result_reason(session: SessionState, document: pathlib.Path, message: str) -> str | None:
    raw = message.splitlines()
    lines = _visible_result_lines(message)
    verdicts = [line.removeprefix("判定:").strip() for line in lines if line.startswith("判定:")]
    if len(verdicts) != 1 or verdicts[0] not in _UI_UX_VERDICTS:
        in_code = any(line.startswith("判定:") for line in raw) and not verdicts
        return "UI/UXレビューの返却には、有効な判定の行が1行必要です" + (_UI_UX_IN_CODE_HINT if in_code else "")
    if verdicts[0] != "合格":
        return None
    problems: list[str] = []
    observations: dict[str, list[str]] = {}
    for label in _UI_UX_EVIDENCE:
        prefix = f"{label}:"
        problem, observations[label] = _ui_ux_field(
            lines, raw, lambda line, prefix=prefix: prefix if line.startswith(prefix) else None
        )
        if problem is not None:
            problems.append(label + problem)
    if observations["類例の比較"]:
        comparison = "\n".join(observations["類例の比較"])
        observations_by_kind = re.split(r"(?: \| |^|\n)外見:", comparison, maxsplit=1)
        if len(observations_by_kind) != 2 or not all(
            any(map(_has_ui_ux_evidence, part.splitlines())) for part in observations_by_kind
        ):
            problems.append("類例の比較の外見")
    try:
        screens = changed_screens(_current_named_input(session, document, "変更画面"))
    except (ActionableError, KeyError, ValueError) as error:
        return (
            f"UI/UXレビューの入力`変更画面`を復元できません: {error}。"
            "この返却は直しても受理されないため、委譲元が`変更画面`を1画面1要素のJSON配列"
            '（例: `["/settings（設定を開く）"]`）にしてレビューを起動し直す'
        )
    missing_screens: list[str] = []
    for number, screen in enumerate(screens, start=1):
        pattern = re.compile(rf"{re.escape(_UI_UX_RENDERING)}:[ \t]*{number}[ \t]*\|")
        problem, _ = _ui_ux_field(lines, raw, lambda line, pattern=pattern: m[0] if (m := pattern.match(line)) else None)
        if problem is not None:
            missing_screens.append(f"番号{number}（{screen[:40]}）{problem}")
    if missing_screens:
        problems.append(f"{_UI_UX_RENDERING}の行: " + "、".join(missing_screens))
    if not problems:
        return None
    text = "".join(problems)
    return (
        "UI/UXレビューの合格に必要な確認結果がありません: "
        + "、".join(problems)
        + "。「欄名: 確認済み | 観測」の形で書いてください。"
        "複数行なら「欄名: 確認済み」の続く箇条書きか字下げ行に観測を書いてください。"
        + (
            "類例の比較では比較の後に「 | 外見: 観測」を付けるか、同じ欄の次の行に「- 外見: 観測」を書いてください。"
            if any(problem.startswith("類例の比較") and _UI_UX_IN_CODE not in problem for problem in problems)
            else ""
        )
        + (
            f"{_UI_UX_RENDERING}は`変更画面`の要素ごとに「{_UI_UX_RENDERING}: <番号> | 確認済み | "
            "<担当自身が保存したキャプチャーの絶対パスと観測>」を1行ずつ書いてください。"
            "round 2以降で修正の範囲に掛からない要素は、前回のroundのキャプチャーを参照して行を書けます。"
            "描画できない画面がある時は判定を`合格`にしないでください。"
            if missing_screens
            else ""
        )
        + (_UI_UX_IN_CODE_HINT if _UI_UX_IN_CODE in text else "")
        + (_UI_UX_STATUS_HINT if _UI_UX_STATUS in text else "")
    )


_UI_UX_RENDERING = "変更画面の実描画"
_UI_UX_IN_CODE = "（コードブロックの中にだけあります）"
_UI_UX_IN_CODE_HINT = "判定の行と確認の行は、コードブロックの外へ書いてください。コードブロックの中の行は検査が読みません。"
_UI_UX_STATUS = "（状態が`確認済み`ではありません: "
_UI_UX_STATUS_HINT = (
    "状態は`確認済み`の一語だけを書いてください。"
    "一部だけを確かめた欄は確認済みに当たらないため、判定を`合格`にせず、状態を`未実施`などにして範囲を観測に書いてください。"
)


def _ui_ux_field(lines: list[str], raw: list[str], prefix_of: Callable[[str], str | None]) -> tuple[str | None, list[str]]:
    """確認の行を読み、欠けていれば原因の補足（原因を示せなければ空文字列）と観測を返す。  pyfltr: allow-comment"""
    found = [(index, prefix) for index, line in enumerate(lines) if (prefix := prefix_of(line))]
    if not found:
        return (_UI_UX_IN_CODE if any(prefix_of(line) for line in raw) else ""), []
    if len(found) > 1:
        return "（同じ行が複数あります）", []
    index, prefix = found[0]
    observation = _ui_ux_observation(lines, index, prefix)
    if any(map(_has_ui_ux_evidence, observation)):
        return None, observation
    status = _ui_ux_status(lines, index, prefix)
    return (f"{_UI_UX_STATUS}`{status}`）" if status and status != "確認済み" else ""), []


def _has_ui_ux_evidence(line: str) -> bool:
    return line.strip(" \t・—ー-|") not in {"", "確認済み", "なし", "対象外", "N/A"}


def _ui_ux_observation(lines: list[str], index: int, prefix: str) -> list[str]:
    inline = lines[index].removeprefix(prefix).strip()
    values = [inline] if inline else []
    for line in lines[index + 1 :]:
        if not (_field_continuation(line, indent=0) or (line.startswith("\t") and line.strip())):
            break
        values.append(line.strip().removeprefix("- ").strip())
    if not values:
        return []
    head, *rest = values
    if head in {"確認済み", "確認済み |"}:
        return rest
    status, separator, observation = head.partition(" | ")
    return [observation, *rest] if status == "確認済み" and separator else []


def _ui_ux_status(lines: list[str], index: int, prefix: str) -> str:
    head = lines[index].removeprefix(prefix).strip()
    if not head and index + 1 < len(lines) and _field_continuation(lines[index + 1], indent=0):
        head = lines[index + 1].strip().removeprefix("- ").strip()
    return head.partition(" | ")[0].strip().removesuffix("|").strip()


def _role_head_reason(document: pathlib.Path, message: str) -> str | None:
    heads = (_STATE_HEAD, *declared_result_heads(document))
    lines = [line.strip().removeprefix("- ") for line in _visible_result_lines(message)]
    if any(line.startswith(_WAIT_PREFIX) for line in lines):
        return "返却の固定行と待機表明は同じ最終応答に書けません"
    if any(_head_matches(line, head) for line in lines for head in heads):
        return None
    accepted = "、".join(f"`{head}`" for head in heads)
    return (
        "役割文書の返却形式の固定行も、続行できない区分と理由の2行もありません。"
        f"担当内の作業を完遂して固定行（{accepted}）で返すか、続行不能の単位を区分と理由の2行で返してください"
    )


def _head_matches(line: str, head: str) -> bool:
    if head.endswith(":"):
        return line.startswith(head)
    if head.startswith("状態:"):
        return line == head
    return line == head or line.startswith((head + "（", head + ":", head + "："))


def leading_head(line: str, heads: Iterable[str]) -> str | None:
    """最終応答の1行目が示す見出しを返す。見出しの後にコロンと値を続けた行も見出しとして扱う。  pyfltr: allow-comment

    2026-12-15、agyの担当が`計画作成完了: <パス>`と書き、正常な相の報告が失敗と判定された。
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


_MULTILINE_VALUE_HINT = "値は欄名と同じ行の`:`の後に書くか、次行へ3文字以上字下げするか先頭2空白の`  - `で続けてください"

_READER_FIT_FIELD = re.compile(r"^  ([^\s:-][^:\n]*):(?: (.*))?$")


def _field_continuation(line: str, *, indent: int) -> bool:
    prefix = " " * indent
    return bool(line.strip()) and line.startswith((prefix + " ", prefix + "- "))


def _reader_fit_fields(item_lines: list[str]) -> list[tuple[str, str, str]]:
    entries: list[tuple[str, str, str]] = []
    for line in item_lines:
        field = _READER_FIT_FIELD.match(line)
        if field is not None:
            inline = field[2] or ""
            entries.append((field[1], inline, inline))
        elif entries and _field_continuation(line, indent=2):
            key, inline, value = entries[-1]
            entries[-1] = (key, inline, value + "\n" + line.strip())
    return entries


def _reader_fit_reason(session: SessionState, document: pathlib.Path, message: str) -> str | None:
    # pyfltr: allow-comment 入力の不整合は担当には直せないため、委譲元が入力を直して起動し直す操作を示す。
    relaunch = (
        f"担当の返却ではなく起動入力の不整合です。委譲元が`成果物`を直して`start`で起動し直す（{READER_FIT_TARGETS_FORM}）"
    )
    try:
        targets = reader_fit_targets(_current_named_input(session, document, "成果物"))
    except (ActionableError, KeyError) as error:
        return f"reader-fitの入力成果物を復元できません: {error}。{relaunch}"
    except ValueError as error:
        return f"{error}。{relaunch}"

    message = "\n".join(line.rstrip() for line in message.splitlines())
    blocks = list(re.finditer(r"(?m)^- 成果物: (.+)$", message))
    paths = [match[1] for match in blocks]
    if len(paths) != len(set(paths)):
        return "reader-fitの返却成果物に重複があります"
    if set(paths) != set(targets):
        missing = sorted(set(targets) - set(paths))
        extra = sorted(set(paths) - set(targets))
        return f"reader-fitの対象集合が一致しません。欠落: {missing}、依頼外: {extra}。各成果物を個別に返してください"
    blocked = False
    for index, match in enumerate(blocks):
        block = message[match.end() : blocks[index + 1].start() if index + 1 < len(blocks) else len(message)]

        item_lines = []
        for line in block.splitlines():
            if line.strip() and not line.startswith("  "):
                break
            item_lines.append(line)
        entries = _reader_fit_fields(item_lines)
        if len(entries) != len({key for key, _, _ in entries}):
            return f"{match[1]}: 対象別の項目に重複があります"

        inline = {key: value for key, value, _ in entries}
        values = {key: value for key, _, value in entries}
        state = inline.get("完了状態")
        if state not in {"completed", "blocked"}:
            return f"{match[1]}: 完了状態はcompletedまたはblockedを1つ記載してください"
        for field in ("比較資料", "根拠"):
            if not values.get(field, "").strip():
                return f"{match[1]}: {field}が不足しています。{_MULTILINE_VALUE_HINT}"
        if state == "completed" and not values.get("判定", "").strip():
            return f"{match[1]}: 完了した対象の判定が不足しています。{_MULTILINE_VALUE_HINT}"
        if state == "completed" and ("続行できない区分" in inline or "続行できない理由" in inline):
            return f"{match[1]}: 続行不能の対象は完了状態をblockedにしてください"
        if state == "blocked":
            blocked = True
            if inline.get("続行できない区分") not in _VALID_CLASSIFICATIONS or not values.get("続行できない理由", "").strip():
                return f"{match[1]}: blockedには有効な区分と非空の理由が必要です。{_MULTILINE_VALUE_HINT}"
    overall = re.findall(r"(?m)^状態: (.+)$", message)
    if blocked and overall:
        return "reader-fitの個別未完了対象がある返却へ全体の状態: completedを付けないでください"
    if not blocked and overall != ["completed"]:
        return "reader-fitの全対象完了時には全体の状態: completedが1行必要です"
    return None


def _reported_classifications(message: str) -> set[str]:
    """形式に適合した返却の、理由の行を伴う区分を返す。不足の申告がなければ空とする。  pyfltr: allow-comment"""
    lines = _visible_result_lines(message)
    return {
        classification.strip().removeprefix(_CLASSIFICATION_PREFIX).strip()
        for classification, reason in itertools.pairwise(lines)
        if reason.lstrip().startswith(_REASON_PREFIX)
    }


def hold_invalid_result(session: SessionState, result: dict[str, Any], *, allow_hold: bool = True) -> bool:
    reason = invalid_result_reason(session, result)
    if reason is None:
        message = result.get("agent_message")
        document = task_documents.launched_task_document(session.prompt)
        role = document is not None and task_documents.is_agent_toolkit_task_document(document)
        if (
            (session.launch_kind != "explore" and not role)
            or result.get("status") != "completed"
            or not isinstance(message, str)
            # 容量の区切りで交代する担当に、満杯に近い会話で作業を再開させない。  pyfltr: allow-comment
            or _reported_classifications(message) <= {CONTEXT_HANDOFF_CLASSIFICATION}
            or session.result_contract_recovery_consumed
        ):
            return False
        reason = "不足の前提を再確認し、担当内で補える残工程を完遂してください"
    if not allow_hold or session.result_contract_recovery_consumed:
        error = result.get("error")
        details = dict(error) if isinstance(error, dict) else {}
        details["resultContract"] = reason
        if allow_hold:
            details["nextAction"] = RECOVERY_NEXT_ACTION
            result["status"] = "failed"
        result["error"] = details
        return False
    session.hold_result(ResultContractWait(result, reason))
    session.status = "running"
    session.record_turn_completed()
    session.touch()
    return True
