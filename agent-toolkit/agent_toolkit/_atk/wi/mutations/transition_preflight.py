from __future__ import annotations

import json
import os
import pathlib
import re
import shlex
import sys
import typing

from agent_toolkit._atk import outcome as _outcome
from agent_toolkit._atk.wi import entries as _wi_entries
from agent_toolkit._atk.wi import frontmatter as _frontmatter
from agent_toolkit._atk.wi import lease as _lease
from agent_toolkit._atk.wi import uwi_scan, uwi_thread
from agent_toolkit._atk.wi.constants import (
    BULK_SOURCE_STATES,
    TRANSITION_EXPLICIT_STATES,
    WI_AGENT_REMOVABLE_STATES,
    WI_STATE_HOLD,
    WI_STATE_INBOX,
    WI_STATE_PROCESSING,
    WI_TYPE_AWI,
    WI_TYPE_UWI,
    WI_USER_REMOVABLE_STATES,
)
from agent_toolkit._atk.wi.mutations.targets import (
    entry_target_repo,
)
from agent_toolkit._atk.wi.repo import (
    resolve_repo_id,
    verify_target_repo_content,
)
from agent_toolkit._atk.wi.web_input import WebInputError
from agent_toolkit._common.rejection import Check

_AGENT_REMOVE_NEXT_ACTION = "削除はユーザーへ依頼する。不要になった項目なら`atk wi reject`で不採用にする"

_IMPLICIT_TERMINAL_STATE_PRIORITY = (WI_STATE_PROCESSING, WI_STATE_INBOX, WI_STATE_HOLD)

_ANSWER_DISPOSITIONS_NEXT = (
    "AWI名だけでなく反映箇所と判断を1行で記す。例: --answer-dispositions のJSONで各UWI名に "
    '{"artifact":"20261201-090000-001.md の完成条件に、通知は手動時だけと明記"} '
    'または {"reason":"保存対象外の理由"} を対応させて再実行する。'
    "`atk wi show`が最後のユーザーの投稿のIDを示すUWIでは、同じ{}の中に"
    '"post":"<そのID>"も書く'
)


def answer_disposition_notes(
    paths: list[pathlib.Path], *, action: str, actor_is_agent: bool, raw: str | None, command: tuple[str, ...] = ()
) -> dict[pathlib.Path, str]:
    """`command`は、やり直す操作として案内するコマンド。省くと`atk wi`の同じ操作を示す。  pyfltr: allow-comment"""
    if action not in {"adopt", "reject"} or not (actor_is_agent or raw is not None):
        return {}
    required = {}
    for path in paths:
        text = path.read_text(encoding="utf-8")
        if _wi_entries.entry_type_of(path, text) == WI_TYPE_UWI and (
            uwi_scan.has_user_post(text) if uwi_scan.is_thread_text(text) else uwi_scan.answer_label(text) == "answered"
        ):
            required[path.name] = path
    try:
        values = {} if raw is None else json.loads(raw)
    except ValueError as exc:
        raise WebInputError(
            Check.MISTAKE.explain("--answer-dispositionsはJSONオブジェクトで指定する"), next_action=_ANSWER_DISPOSITIONS_NEXT
        ) from exc
    if not isinstance(values, dict):
        raise WebInputError(
            Check.MISTAKE.explain("--answer-dispositionsはJSONオブジェクトで指定する"), next_action=_ANSWER_DISPOSITIONS_NEXT
        )
    values = _read_dispositions(required, values, command=command or ("atk", "wi", action, *required))
    invalid = []
    notes = {}
    for name, path in required.items():
        value = values.get(name)
        if isinstance(value, dict) and len(value) == 1:
            key, text = next(iter(value.items()))
            if (
                key in {"artifact", "reason"}
                and isinstance(text, str)
                and text.strip()
                and len(text.splitlines()) == 1
                and (key == "reason" or not re.fullmatch(r"`?\d{8}-\d{6}-\d{3}(?:\.md)?`?", text.strip()))
            ):
                label = "回答の反映先" if key == "artifact" else "回答を保存対象外とした理由"
                notes[path] = f"{label}: {text.strip()}"
                continue
        invalid.append(name)
    extra = sorted(values.keys() - required.keys())
    if invalid or extra:
        problems = []
        if invalid:
            problems.append("未判定または不正: " + "、".join(invalid))
        if extra:
            problems.append("今回の判定対象外: " + "、".join(extra))
        raise WebInputError(
            Check.MISTAKE.explain("回答の保存判定を確認できない（" + "；".join(problems) + "）"),
            next_action=_ANSWER_DISPOSITIONS_NEXT,
        )
    return notes


def _read_dispositions(
    required: dict[str, pathlib.Path], values: dict[str, typing.Any], *, command: tuple[str, ...]
) -> dict[str, typing.Any]:
    """読んだ最後の投稿のIDを照合し、IDを除いた判定を返す。

    回答を読んでから閉じるまでにユーザーが書き直すと、古い回答のまま閉じるため、保存のロックの中で確かめる。
    pyfltr: allow-comment
    """
    checked, corrected, unread = dict(values), dict(values), []
    for name, path in required.items():
        value = values.get(name)
        fields = dict(value) if isinstance(value, dict) else {}
        read_id = fields.pop("post", None)
        if isinstance(value, dict):
            checked[name] = fields
        text = path.read_text(encoding="utf-8")
        if posts := uwi_thread.unread_user_posts(text, read_id if isinstance(read_id, str) else None):
            unread.append(uwi_thread.unread_message(name, posts))
            corrected[name] = {**(fields or {"artifact": "<反映箇所と判断の1行>"}), "post": posts[-1].id}
    if unread:
        rerun = [*command, "--answer-dispositions", json.dumps(corrected, ensure_ascii=False)]
        raise WebInputError(
            Check.MISTAKE.explain("最後のユーザーの投稿を読んだと確かめられない。\n" + "\n\n".join(unread)),
            next_action=(
                "上の投稿を読み、反映と判定が合っているかを確かめる。合っていれば、付けていたほかの引数も添えて再実行する: "
                + shlex.join(rerun)
            ),
        )
    return checked


def _implicit_terminal_source_states(action: str) -> tuple[str, ...]:
    return tuple(
        sorted(
            BULK_SOURCE_STATES[action],
            key=lambda state: (
                _IMPLICIT_TERMINAL_STATE_PRIORITY.index(state)
                if state in _IMPLICIT_TERMINAL_STATE_PRIORITY
                else len(_IMPLICIT_TERMINAL_STATE_PRIORITY)
            ),
        )
    )


_AGENT_HOLD_NEXT_ACTION = (
    "保留はユーザーが置き、ユーザーが解く。エージェントは次のどれかで表す。"
    "自分の担当にして（押さえて）作業する時は`atk wi start-processing`（新規は`atk wi add --start-processing`）で着手し、"
    "作業を続けないなら`atk wi return-to-inbox`で戻す。"
    "先行WIの終了やユーザーの回答を待つ時は`atk wi set-dependencies`で依存（回答は事前承認型UWI）を付ける。"
    "決まった時刻まで待つ時は冷却期限（既知の時刻は`--cooldown-until`と`--cooldown-reason`、時刻の分からない外部の出来事は`--recheck`）を付ける。"
    "ユーザーが会話で明示に保留（解除）を指示した時だけ`--user-instruction`を付けて再実行する。"
    "手段ごとの効果は`agent-toolkit:manage-wi/references/wi-fields.md`にある"
)


def reject_agent_hold(paths: list[pathlib.Path], *, action: str, actor_is_agent: bool, user_instruction: bool) -> None:
    """エージェント環境の保留・保留解除・保留からの着手を、ユーザーの指示の指定がなければ拒否する。  pyfltr: allow-comment"""
    if not actor_is_agent or user_instruction:
        return
    if action in {"hold", "unhold"}:
        raise WebInputError(
            Check.AUTHORITY.explain(f"エージェント環境では{action}を実行できません（ユーザーの指示の指定が無い）"),
            next_action=_AGENT_HOLD_NEXT_ACTION,
        )
    if action == "start-processing":
        held = [path.name for path in paths if _wi_entries.entry_state_of(path) == WI_STATE_HOLD]
        if held:
            raise WebInputError(
                Check.AUTHORITY.explain(f"ユーザーが保留した項目はエージェント環境から着手できません: {', '.join(held)}"),
                next_action=_AGENT_HOLD_NEXT_ACTION,
            )


def validate_transition_options(
    action: str,
    filenames: list[str],
    *,
    state: str | None,
    expected_content: str | None,
    cooldown: typing.Any,
) -> None:
    if action not in {"start-processing", "return-to-inbox", "hold", "unhold", "adopt", "reject", "remove"}:
        raise WebInputError(
            Check.MISTAKE.explain(f"未知のエントリ操作です: {action}"),
            next_action="start-processing・return-to-inbox・hold・unhold・adopt・reject・removeのいずれかを指定する",
        )
    if cooldown.specified and action != "return-to-inbox":
        raise WebInputError(
            Check.MISTAKE.explain("冷却期限はreturn-to-inboxでだけ指定できます"),
            next_action="冷却期限の指定を外すか、return-to-inboxで指定して再実行する",
        )
    accepted_states = TRANSITION_EXPLICIT_STATES.get(action, ())
    state_is_valid = state in accepted_states
    if state is not None and not state_is_valid:
        rendered_states = "、".join(accepted_states) if accepted_states else "なし"
        raise WebInputError(
            Check.MISTAKE.explain(f"操作{action}はstate={state}を受理しません。明示stateとして受理する状態: {rendered_states}"),
            next_action=(
                f"stateの指定を外すか、{rendered_states}のいずれかを指定して再実行する"
                if accepted_states
                else "stateの指定を外して再実行する"
            ),
        )
    if expected_content is not None and (action not in {"adopt", "reject", "remove"} or len(filenames) != 1):
        raise WebInputError(
            Check.MISTAKE.explain("expected_contentはadopt・reject・removeで1件を指定する場合に限り使用できます"),
            next_action="expected_contentの指定を外すか、adopt・reject・removeで対象を1件だけ指定して再実行する",
        )


def resolve_transition_paths(
    private_notes: pathlib.Path,
    action: str,
    filenames: list[str],
    state: str | None,
    *,
    missing_is_conflict: bool,
    actor_is_agent: bool,
) -> list[pathlib.Path]:
    removable_states = (*WI_AGENT_REMOVABLE_STATES, WI_STATE_PROCESSING) if actor_is_agent else WI_USER_REMOVABLE_STATES
    if action == "remove" and state is not None and state not in removable_states:
        raise WebInputError(
            Check.DATA.explain(f"エージェント環境ではstate={state}の項目を削除できません"),
            next_action=_AGENT_REMOVE_NEXT_ACTION,
        )
    try:
        records, missing = _wi_entries.read_named_entries(
            private_notes, _wi_entries.validate_named_filenames(private_notes, filenames), target_repo=None
        )
    except (OSError, UnicodeError) as error:
        if missing_is_conflict:
            raise RuntimeError("編集中に他プロセスが対象を変更しました") from error
        raise
    if action == "remove" and actor_is_agent:
        _reject_unowned_processing_removal(private_notes, [(path, text, actual) for path, _, text, actual, _ in records])
    return _select_transition_paths(
        action,
        state,
        [(path, actual_state) for path, _, _, actual_state, _ in records],
        missing,
        missing_is_conflict=missing_is_conflict,
        actor_is_agent=actor_is_agent,
    )


def _reject_unowned_processing_removal(private_notes: pathlib.Path, records: list[tuple[pathlib.Path, str, str]]) -> None:
    """エージェントがprocessingの項目を削除できるのは、所有を持つ会話（着手した会話か委譲元が控える会話）に限る。

    中止や代表の組み替えで自分が押さえた項目を片付けるためで、別の担当の着手と所有の記録のない着手は守る。
    所有の照合は削除のときにも`lease.guard`が上流と突き合わせる。  pyfltr: allow-comment
    """
    for path, text, actual in records:
        if actual != WI_STATE_PROCESSING:
            continue
        parsed = _frontmatter.parse_frontmatter(text)
        holder = _lease.holder_of(parsed[0]) if parsed is not None else None
        if holder is None or not _lease.owns(holder, os.environ, private_notes, path.name):
            raise WebInputError(
                Check.OWNER.explain(f"エージェント環境では、所有を持たないprocessingの項目を削除できません: {path.name}"),
                next_action=(
                    "自分が`atk wi start-processing`で担当になった（押さえた）項目だけを削除できる。"
                    "別の担当の項目は所有者に任せ、`atk wi list`で所有者の判定（JSON Linesの`owner.status`）を確かめる"
                ),
            )


def _select_transition_paths(
    action: str,
    state: str | None,
    candidates: list[tuple[pathlib.Path, str]],
    missing: list[str],
    *,
    missing_is_conflict: bool,
    actor_is_agent: bool,
) -> list[pathlib.Path]:
    removable_states = (*WI_AGENT_REMOVABLE_STATES, WI_STATE_PROCESSING) if actor_is_agent else WI_USER_REMOVABLE_STATES
    for _path, actual_state in candidates:
        if action == "remove" and actual_state not in removable_states:
            raise WebInputError(
                Check.DATA.explain(f"エージェント環境ではstate={actual_state}の項目を削除できません"),
                next_action=_AGENT_REMOVE_NEXT_ACTION,
            )
    accepted = (
        (state,)
        if state is not None
        else {
            "start-processing": (WI_STATE_INBOX, WI_STATE_PROCESSING),
            "return-to-inbox": (WI_STATE_PROCESSING,),
            "unhold": (WI_STATE_HOLD,),
            "hold": (WI_STATE_INBOX, WI_STATE_PROCESSING),
            "adopt": _implicit_terminal_source_states("adopt"),
            "reject": _implicit_terminal_source_states("reject"),
            "remove": removable_states,
        }[action]
    )
    missing = [*missing, *(path.name for path, actual in candidates if actual not in accepted)]
    if missing:
        if missing_is_conflict:
            raise RuntimeError("編集中に他プロセスが対象を変更しました")
        _outcome.report_failure(
            f"{'・'.join(accepted)}に存在しない: {', '.join(missing)}",
            next_action="`atk wi list --state=all`でファイル名と保存状態を確認して再実行する",
            check=Check.MISTAKE,
        )
        sys.exit(2)
    return [path for path, _ in candidates]


def validate_transition_targets(
    paths: list[pathlib.Path],
    *,
    action: str,
    target_repo: str | typing.Iterable[str] | None,
    expected_content: str | None,
    cooldown: typing.Any,
    force: bool,
) -> str | None:
    current_content: str | None = None
    if expected_content is not None:
        try:
            current_content = paths[0].read_text(encoding="utf-8")
        except (OSError, UnicodeError) as error:
            raise RuntimeError("編集中に他プロセスが対象を変更しました") from error
        if current_content != expected_content:
            raise RuntimeError("編集中に他プロセスが対象を変更しました")
    raw_target_repos = (target_repo,) if isinstance(target_repo, str) else tuple(target_repo or ())
    normalized_target_repos = tuple(dict.fromkeys(resolve_repo_id(repo) for repo in raw_target_repos))
    for path in paths:
        content = current_content if current_content is not None else path.read_text(encoding="utf-8")
        if action == "start-processing":
            _wi_entries.entry_type_of(path, content)

            entry_target_repo(path, content)
        if len(normalized_target_repos) <= 1:
            verify_target_repo_content(path, content, normalized_target_repos[0] if normalized_target_repos else None)
        else:
            actual_target_repo = entry_target_repo(path, content)
            if actual_target_repo not in normalized_target_repos:
                _outcome.report_failure(
                    f"target_repoが一致しない: 期待={', '.join(normalized_target_repos)} 実際={actual_target_repo} "
                    f"ファイル={path}",
                    next_action=(
                        f"実際の値を--target-repoへ指定し直すか、`atk wi show {path.name}`で別リポジトリの項目でないか確認する"
                    ),
                    check=Check.DATA,
                )
                sys.exit(2)
    if cooldown.until is not None or cooldown.recheck:
        non_awi = [
            path.name for path in paths if _wi_entries.entry_type_of(path, path.read_text(encoding="utf-8")) != WI_TYPE_AWI
        ]
        if non_awi:
            raise WebInputError(
                Check.MISTAKE.explain(f"冷却期限はAWI専用です: {', '.join(non_awi)}"),
                next_action="冷却期限の対象からAWI以外の項目を外して再実行する",
            )
    if action == "remove" and not force:
        protected = [path.name for path in paths if _wi_entries.entry_state_of(path) == WI_STATE_PROCESSING]
        if protected:
            _outcome.report_failure(
                f"processing状態のファイルは、--forceを指定しない限り削除できない: {', '.join(protected)}",
                next_action="削除するには--force（Web APIはforce指定）を指定する",
                check=Check.MISTAKE,
            )
            sys.exit(2)
    return current_content
