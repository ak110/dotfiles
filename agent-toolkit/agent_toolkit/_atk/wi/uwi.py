import argparse
import contextlib
import datetime
import os
import pathlib
import subprocess
import sys

from agent_toolkit._atk import outcome as _outcome
from agent_toolkit._atk.environment import is_agent_environment
from agent_toolkit._atk.wi import attachments, restore
from agent_toolkit._atk.wi import cli_input as _wi_cli_input
from agent_toolkit._atk.wi import entries as _wi_entries
from agent_toolkit._atk.wi import filenames as _wi_filenames
from agent_toolkit._atk.wi import frontmatter as _frontmatter
from agent_toolkit._atk.wi import github_submission_approval as _github_approval
from agent_toolkit._atk.wi import sync as _wi_sync
from agent_toolkit._atk.wi import uwi_scan as _wi_uwi_scan
from agent_toolkit._atk.wi import uwi_thread as _uwi_thread
from agent_toolkit._atk.wi.constants import (
    POST_APPROVAL_CHOICES,
    QUESTION_TYPE_POST_APPROVAL,
    WI_PROCESSABLE_STATES,
    WI_STATE_ADOPTED,
    WI_STATE_HOLD,
    WI_STATE_INBOX,
    WI_STATE_PROCESSING,
    WI_STATE_REJECTED,
    WI_TYPE_UWI,
)
from agent_toolkit._atk.wi.layout import iter_entry_paths, unique_dated_entry_path
from agent_toolkit._atk.wi.repo import resolve_repo_id
from agent_toolkit._atk.wi.uwi_body import (
    ANSWER_HEADING,
    ANSWER_MARKER,
    QUESTION_HEADING,
    reject_reserved_uwi_markup,
    strip_unanswered_uwi_wrapper,
)
from agent_toolkit._atk.wi.web_input import WebInputError
from agent_toolkit._common import operation_approvals
from agent_toolkit._common.next_action import recover_from_failure
from agent_toolkit._common.rejection import Check

__all__ = [
    "ANSWER_HEADING",
    "ANSWER_MARKER",
    "QUESTION_HEADING",
    "answer_uwi",
    "cmd_answer",
    "confirm_reply",
    "reject_reserved_uwi_markup",
    "strip_unanswered_uwi_wrapper",
]

_ANSWER_TARGET_STATES = (WI_STATE_PROCESSING, WI_STATE_INBOX, WI_STATE_HOLD)
"""状態を省略した回答対象の探索順。探索と対象不在のエラー文の双方が参照する。"""


def _resolve_active_entry(
    private_notes: pathlib.Path,
    filename: str,
    state: str | None = None,
    *,
    include_closed: bool = False,
) -> pathlib.Path:
    closed = (WI_STATE_ADOPTED, WI_STATE_REJECTED) if include_closed else ()
    if state is not None and state not in (*WI_PROCESSABLE_STATES, WI_STATE_HOLD, *closed):
        raise WebInputError(
            Check.MISTAKE.explain(f"stateが不正です: {state}"),
            next_action="stateはinbox、processingまたはholdで指定してください",
        )
    normalized = _wi_filenames.validate_filename(filename, private_notes).name
    states = (state,) if state else (*_ANSWER_TARGET_STATES, *closed)
    dated = unique_dated_entry_path(private_notes, normalized)
    candidates = (dated,) if dated is not None else iter_entry_paths(private_notes)
    for candidate in candidates:
        if candidate.name == normalized and _wi_entries.entry_state_of(candidate) in states:
            return candidate
    raise FileNotFoundError(filename)


def require_uwi_entry(path: pathlib.Path, text: str) -> None:
    entry_type = _wi_entries.entry_type_of(path, text)
    if entry_type != WI_TYPE_UWI:
        raise WebInputError(
            Check.MISTAKE.explain(f"回答はUWIのエントリにのみ適用できます（type={entry_type}）: {path.name}"),
            next_action="`atk wi list --type=uwi`で回答対象のUWIを確認し、そのファイル名を指定し直す",
        )


def _answer_noninteractive(private_notes: pathlib.Path, *, filename: str, answer: str) -> None:
    """引数で受け取った回答本文をUWIの回答欄へ非対話で反映する。

    回答本文は回答欄マーカー以降へ置く本文だけを受け取る。
    マーカー自体を含む本文は、反映後にマーカーが二重化するため拒否する。
    対象解決・種別検証・commit・pushは`answer_uwi`が担う。
    対象不在時に`_resolve_active_entry`が送出する`FileNotFoundError`は、
    Tracebackを露出させず他サブコマンドと同じ文面の案内へ変換する。
    """
    if ANSWER_MARKER in answer:
        _outcome.report_failure(
            f"回答本文に回答欄マーカーを含められない: {filename}",
            next_action="マーカーを除いた本文だけを渡す",
            check=Check.MISTAKE,
        )
        sys.exit(1)
    try:
        changed = answer_uwi(private_notes, filename=filename, answer=answer)
    except FileNotFoundError:
        _outcome.report_failure(
            f"{'・'.join(_ANSWER_TARGET_STATES)}のいずれにも存在しない: {filename}",
            next_action="実在するファイル名を指定し直す",
            check=Check.MISTAKE,
        )
        sys.exit(1)
    except WebInputError as error:
        _outcome.report_failure(error.reason, next_action=error.next_action)
        sys.exit(1)
    if changed:
        _outcome.report_success(f"UWIへ回答を反映した: {filename}")
    else:
        _outcome.report_success(f"差分なし（変更は無い）: {filename}")


def answer_uwi(
    private_notes: pathlib.Path,
    *,
    filename: str,
    answer: str,
    state: str | None = None,
    storage: _wi_sync.Storage = _wi_sync.DEFAULT_STORAGE,
    expected_content: str | None = None,
    allow_clear: bool = False,
    edit_latest: bool = False,
    attachment_changes: attachments.Changes | None = None,
) -> bool:
    """UWIへユーザーの回答を書く。変更したら`True`を返す。

    旧形式は回答欄を置き換える（`allow_clear`なら空で取り消す）。
    スレッド形式はユーザーの投稿を積む。`edit_latest`では、次のエージェントの投稿がまだない最新のユーザー投稿を
    書き換え、`allow_clear`なら空で取り消す。閉じたスレッドへの投稿は`inbox`へ戻す。
    `attachment_changes`はスレッド形式だけが受け付け、投稿と同じcommitで保存する。
    pyfltr: allow-comment
    """
    if not answer.strip() and not allow_clear:
        raise WebInputError(Check.MISTAKE.explain("回答本文が空です"), next_action="回答を記入して再実行する")
    with storage.mutation(private_notes) as mutation, restore.restored(private_notes, [filename]) as restoration:
        try:
            path = _resolve_active_entry(private_notes, filename, state, include_closed=True)
            text = _frontmatter.decode_entry_text(path.read_bytes())
        except (OSError, UnicodeError) as error:
            if expected_content is None:
                raise
            raise RuntimeError("編集中に他プロセスが対象を変更しました") from error
        if expected_content is not None and text != expected_content:
            raise RuntimeError("編集中に他プロセスが対象を変更しました")
        require_uwi_entry(path, text)
        parsed_text = _frontmatter.parse_frontmatter(text)
        if parsed_text is not None and _uwi_thread.is_thread(parsed_text[1]):
            return _post_user_answer(
                private_notes,
                path,
                parsed_text,
                answer,
                edit_latest=edit_latest,
                allow_clear=allow_clear,
                attachment_changes=attachment_changes,
                mutation=mutation,
                restoration=restoration,
            )
        if _wi_entries.entry_state_of(path, text) not in _ANSWER_TARGET_STATES:
            raise FileNotFoundError(filename)
        if attachment_changes is not None:
            raise WebInputError(
                Check.MISTAKE.explain("以前の形式のUWIへの回答には添付を付けられません"),
                next_action="添付を外して、回答の本文だけを保存する",
            )
        if not answer.strip() and not _wi_uwi_scan.is_uwi_answered(text):
            raise WebInputError(
                Check.MISTAKE.explain("削除できる回答がありません"), next_action="現在の回答を確認してから再実行する"
            )
        if ANSWER_MARKER not in text:
            raise WebInputError(
                Check.MISTAKE.explain(f"回答欄マーカーがありません: {path.name}"),
                next_action=recover_from_failure(
                    component="UWIの回答反映",
                    evidence="保存原本",
                    first_step="回答を反映できなかったUWIの構造を確認する",
                    retry="元の内容を保持し、保存内容を修復してから未反映の回答を反映する",
                ),
            )

        content = text.rsplit(ANSWER_MARKER, maxsplit=1)[0] + ANSWER_MARKER + "\n" + answer.strip() + "\n"
        parsed_content = _frontmatter.parse_frontmatter(content)
        if parsed_content is not None:
            metadata, body = parsed_content
            if (state_after_answer := _github_approval.resolution(metadata, answer)) is not None:
                question = body.rsplit(ANSWER_MARKER, maxsplit=1)[0].strip()
                question = question.removeprefix(QUESTION_HEADING).strip().removesuffix(ANSWER_HEADING).rstrip()
                changed = _github_approval.apply(private_notes, path, metadata, body, question, state_after_answer)
                mutation.commit("chore: answer GitHub submission", changed)
                return True
            if "permission_request" in metadata or "operation_approval" in metadata:
                question, saved_answer = body.rsplit(ANSWER_MARKER, maxsplit=1)
                operation_approvals.bind_answer(metadata, question, saved_answer)
                content = _frontmatter.serialize_frontmatter(metadata, body)
        auto_adopt = _is_affirmative_post_approval(text, answer)
        if text == content and not auto_adopt:
            return False
        if text != content:
            _frontmatter.write_entry_text(path, content)
        if auto_adopt:
            _adopt_answered(path)
            mutation.commit(
                "chore: answer and adopt uwi item",
                [str(path.relative_to(private_notes))],
            )
        else:
            mutation.commit("chore: answer uwi item", [str(path.relative_to(private_notes))])
    return True


def _post_user_answer(
    private_notes: pathlib.Path,
    path: pathlib.Path,
    parsed: tuple[dict, str],
    answer: str,
    *,
    edit_latest: bool,
    allow_clear: bool,
    attachment_changes: attachments.Changes | None,
    mutation: _wi_sync.Mutation,
    restoration: restore.Restoration,
) -> bool:
    metadata, body = parsed
    try:
        thread = _uwi_thread.parse(body)
    except _uwi_thread.ThreadFormatError as error:
        raise WebInputError(
            f"UWIのスレッドを読めません: {path.name}（{error}）",
            next_action=recover_from_failure(
                component="UWIの回答反映",
                evidence="保存原本",
                first_step=f"`atk wi show {path.name}`で投稿の標識を確認する",
                retry="元の内容を保持し、保存内容を修復してから未反映の回答を反映する",
            ),
        ) from error
    posts = list(thread.posts)
    state = _wi_entries.entry_state_of(path)
    closed = state in (WI_STATE_ADOPTED, WI_STATE_REJECTED)
    # 閉じたUWIの投稿は編集・取り消しせず、新しい返信として積んでinboxへ戻す。  pyfltr: allow-comment
    editable = None if closed else thread.editable_user_post()
    if edit_latest and editable is not None:
        if not answer.strip():
            if not allow_clear:
                raise WebInputError(Check.MISTAKE.explain("回答本文が空です"), next_action="回答を記入して再実行する")
            posts.pop()
        elif answer.strip("\n") == editable.body:
            if attachment_changes is None:
                return False
        else:
            posts[-1] = _uwi_thread.user_post(answer)
    elif not answer.strip():
        raise WebInputError(
            Check.MISTAKE.explain("取り消せる回答がありません"),
            next_action="閉じたUWIとエージェントの投稿の後の訂正は、新しい返信として書く",
        )
    else:
        posts.append(_uwi_thread.user_post(answer))
    updated = thread.with_posts(posts)
    metadata.pop("unconfirmed_reply", None)
    if closed:
        metadata["state"] = WI_STATE_INBOX
    approval = updated.approval()
    effective = approval[1].body if approval is not None and approval[1] is not None else ""
    # 検査で拒否する添付があれば、本文も書かずに終える。  pyfltr: allow-comment
    saving = (
        attachment_changes.applied(private_notes, path.name) if attachment_changes is not None else contextlib.nullcontext()
    )
    if approval is not None and (state_after_answer := _github_approval.resolution(metadata, effective)) is not None:
        with saving:
            names = _github_approval.apply(
                private_notes, path, metadata, updated.render(), _uwi_thread.first_post_document(updated), state_after_answer
            )
            changed = restoration.changes(private_notes / name for name in names)
        mutation.commit("chore: answer GitHub submission", changed + _attachment_paths(private_notes, attachment_changes))
        return True
    if approval is not None and ("permission_request" in metadata or "operation_approval" in metadata):
        operation_approvals.bind_answer(
            metadata, approval[0].approval_text(), effective, choices=[choice.label for choice in approval[0].choices]
        )
    auto_adopt = (
        approval is not None
        and approval[1] is not None
        and approval[1] is posts[-1]
        and metadata.get("question_type") == QUESTION_TYPE_POST_APPROVAL
        and tuple(choice.label for choice in approval[0].choices) == POST_APPROVAL_CHOICES
        and effective.strip() == POST_APPROVAL_CHOICES[0]
    )
    with saving:
        _frontmatter.write_entry_text(path, _frontmatter.serialize_frontmatter(metadata, updated.render()))
        if auto_adopt:
            _adopt_answered(path)
        changed = restoration.changes([path])
    if auto_adopt:
        message = "chore: answer and adopt uwi item"
    else:
        message = "chore: reopen uwi item with answer" if closed else "chore: answer uwi item"
    mutation.commit(message, changed + _attachment_paths(private_notes, attachment_changes))
    return True


def _attachment_paths(private_notes: pathlib.Path, changes: attachments.Changes | None) -> list[str]:
    return changes.relative_paths(private_notes) if changes is not None else []


def confirm_reply(
    private_notes: pathlib.Path,
    *,
    filename: str,
    expected_content: str,
    storage: _wi_sync.Storage = _wi_sync.DEFAULT_STORAGE,
) -> bool:
    """エージェントの返事をユーザーが確認したことを保存し、判断待ちから外す。変更したら`True`を返す。

    開いている報告は、返事のない報告の確認と同じく採用済みへ移す。
    pyfltr: allow-comment
    """
    with storage.mutation(private_notes) as mutation:
        path = _resolve_active_entry(private_notes, filename, include_closed=True)
        text = _frontmatter.decode_entry_text(path.read_bytes())
        # 確認の間に届いた新しい返事を、読まないまま確認済みにしない。  pyfltr: allow-comment
        if text != expected_content:
            raise RuntimeError("編集中に他プロセスが対象を変更しました")
        require_uwi_entry(path, text)
        parsed = _frontmatter.parse_frontmatter(text)
        if parsed is None or not _uwi_thread.has_unconfirmed_reply(parsed[0]):
            return False
        metadata, body = parsed
        metadata.pop("unconfirmed_reply")
        _frontmatter.write_entry_text(path, _frontmatter.serialize_frontmatter(metadata, body))
        if _wi_uwi_scan.is_report(text) and _wi_entries.entry_state_of(path) in _ANSWER_TARGET_STATES:
            _adopt_answered(path)
        mutation.commit("chore: confirm uwi reply", [str(path.relative_to(private_notes))])
    return True


def _adopt_answered(path: pathlib.Path) -> None:
    _wi_entries.stamp_result(path, outcome=WI_STATE_ADOPTED, now=datetime.datetime.now(datetime.UTC))
    parsed = _frontmatter.parse_frontmatter(path.read_text(encoding="utf-8"))
    assert parsed is not None
    metadata, body = parsed
    metadata["state"] = WI_STATE_ADOPTED
    _frontmatter.write_entry_text(path, _frontmatter.serialize_frontmatter(metadata, body))


def _is_affirmative_post_approval(text: str, answer: str) -> bool:
    parsed = _frontmatter.parse_frontmatter(text)
    if parsed is None or answer.strip() != POST_APPROVAL_CHOICES[0]:
        return False
    metadata, _body = parsed
    if metadata.get("question_type") == QUESTION_TYPE_POST_APPROVAL:
        return True
    choices = metadata.get("choices")
    if isinstance(choices, str):
        normalized_choices = tuple(choice.strip() for choice in choices.split(","))
    elif isinstance(choices, list) and all(isinstance(choice, str) for choice in choices):
        normalized_choices = tuple(choice.strip() for choice in choices)
    else:
        return False
    return metadata.get("question_type") == "choice" and normalized_choices == POST_APPROVAL_CHOICES


def cmd_answer(args: argparse.Namespace, private_notes: pathlib.Path) -> None:
    """answerサブコマンド: UWIへ回答する。

    `filename`と`answer_body`の双方を指定した場合は、指定したUWIの回答欄を非対話で更新する。
    いずれかを省略した場合は、active状態（inbox・processing）のうちfrontmatterの`type`が`uwi`かつ
    未回答のエントリを1件ずつ画面表示し`$EDITOR`で回答する。
    エディターが非ゼロ終了コードで終了した場合、以降の対象を中断してexit 1を返す
    （エディター起動失敗・ユーザーによる強制終了などを成功として扱わないため）。
    """
    if is_agent_environment():
        _outcome.report_failure(
            "UWIの回答はユーザーだけが書き込む。エージェント環境から起動したatkでは回答できない",
            next_action="ユーザーへ回答を依頼する",
            check=Check.AUTHORITY,
        )
        sys.exit(1)
    filename = getattr(args, "filename", None)
    answer_body = getattr(args, "answer_body", None)
    if filename is not None and answer_body is not None:
        _answer_noninteractive(private_notes, filename=filename, answer=answer_body)
        return
    if filename is not None or answer_body is not None:
        _outcome.report_failure(
            "ファイル名と回答本文の一方だけが指定された",
            next_action="非対話で回答する場合はファイル名と回答本文の両方を指定する",
            check=Check.MISTAKE,
        )
        sys.exit(1)
    editor = os.environ.get("EDITOR")
    if not editor:
        _outcome.report_failure(
            "$EDITORが未設定のためエディターで回答を入力できない",
            next_action="$EDITORを設定してから再実行するか、`atk wi answer <ファイル名> <回答本文>`で回答する",
        )
        sys.exit(1)
    targets: list[pathlib.Path] = []
    with _wi_sync.repo_lock(private_notes):
        _wi_sync.pull(private_notes)
        filter_repo: str | None = None
        if args.target_repo is not None:
            filter_repo = resolve_repo_id(args.target_repo)
        for path, _repo, text, _state, _kind in _wi_entries.iter_entries(
            private_notes, WI_PROCESSABLE_STATES, filter_repo, WI_TYPE_UWI
        ):
            if _wi_uwi_scan.is_uwi_answered(text):
                continue
            targets.append(path)
    if not targets:
        _outcome.report_success("未回答のUWIが無いため回答しなかった（変更は無い）")
        return
    edited: list[str] = []
    had_conflict = False
    editor_failed = False
    for path in targets:
        with _wi_sync.repo_lock(private_notes):
            _wi_sync.pull(private_notes)
            if not path.exists():
                continue
            print(f"--- {path.name} ---")
            print(path.read_text(encoding="utf-8"))
            snapshot = path.read_bytes()
        # スレッド形式は回答欄を持たないため、編集用の写しの末尾にだけ回答欄の標識を置く。  pyfltr: allow-comment
        # 標識の後ろを新しい投稿にする。  pyfltr: allow-comment
        thread = _wi_uwi_scan.is_thread_text(_frontmatter.decode_entry_text(snapshot))
        tmp_path = _wi_cli_input.copy_to_tempfile(snapshot + f"\n{ANSWER_MARKER}\n".encode() if thread else snapshot)
        # 時間上限なし: 対話型のエディターであり、ユーザーが終了させる。共有ロックは解放済みである。
        result = subprocess.run([editor, str(tmp_path)], check=False)
        if result.returncode != 0:
            _outcome.report_failure(
                f"エディターが終了コード{result.returncode}で終了したため中断した",
                next_action="この回答は反映していない。エディターの設定を確認して再実行する",
            )
            tmp_path.unlink(missing_ok=True)
            editor_failed = True
            break
        answered = tmp_path.read_bytes()
        if answered == snapshot or (thread and answered.rstrip() == (snapshot + f"\n{ANSWER_MARKER}\n".encode()).rstrip()):
            tmp_path.unlink(missing_ok=True)
            continue
        edited_text = _frontmatter.decode_entry_text(answered)
        if ANSWER_MARKER not in edited_text:
            _outcome.report_warning(
                f"回答欄マーカーが無いため反映しない: {path.name}",
                next_action="残りの回答は続行します。回答欄マーカーを残したまま回答を書き直す場合は再実行してください",
            )
            tmp_path.unlink(missing_ok=True)
            continue
        try:
            answer_uwi(
                private_notes,
                filename=path.name,
                answer=edited_text.rsplit(ANSWER_MARKER, maxsplit=1)[1],
                expected_content=_frontmatter.decode_entry_text(snapshot),
            )
        except RuntimeError:
            _outcome.report_warning(
                f"編集中に他プロセスが対象を変更したため反映しない: {path.name}。編集内容は{tmp_path}に残した。",
                next_action=f"`atk wi show {path.name}`で最新の内容を確認し、{tmp_path}の回答を移して再実行してください",
            )
            had_conflict = True
            continue
        tmp_path.unlink(missing_ok=True)
        edited.append(path.name)
    if edited:
        _outcome.report_success(f"UWIへ回答を反映した: {len(edited)}件（{', '.join(edited)}）")
    elif not had_conflict and not editor_failed:
        _outcome.report_success("差分なし（変更は無い）")
    if had_conflict or editor_failed:
        sys.exit(1)
