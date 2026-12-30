from __future__ import annotations

import dataclasses
import io
import itertools
import pathlib
import sys
from collections.abc import Callable, Mapping

from agent_toolkit._atk import outcome as _outcome
from agent_toolkit._atk.environment import is_agent_environment
from agent_toolkit._atk.wi import add as _add
from agent_toolkit._atk.wi import add_drafts as _add_drafts
from agent_toolkit._atk.wi import add_validation as _add_validation
from agent_toolkit._atk.wi import attachment_references as _attachment_references
from agent_toolkit._atk.wi import attachments as _attachments
from agent_toolkit._atk.wi import constants as _constants
from agent_toolkit._atk.wi import entries as _wi_entries
from agent_toolkit._atk.wi import frontmatter as _frontmatter
from agent_toolkit._atk.wi import provisional
from agent_toolkit._atk.wi import sync as _wi_sync
from agent_toolkit._atk.wi import user_comment as _user_comment
from agent_toolkit._atk.wi import uwi as _uwi
from agent_toolkit._atk.wi import uwi_body as _uwi_body
from agent_toolkit._atk.wi import uwi_thread as _uwi_thread
from agent_toolkit._atk.wi.constants import (
    WI_EDITABLE_STATES,
    WI_TYPE_UWI,
)
from agent_toolkit._atk.wi.formatters import parse_target_repo
from agent_toolkit._atk.wi.mutations.targets import (
    invalidate_repo_bound_metadata,
)
from agent_toolkit._atk.wi.repo import append_entry as _append_entry
from agent_toolkit._atk.wi.repo import edit_entry as _edit_entry
from agent_toolkit._atk.wi.repo import (
    resolve_repo_id,
)
from agent_toolkit._atk.wi.web_input import WebInputError
from agent_toolkit._common import frontmatter as _raw_frontmatter
from agent_toolkit._common.markdown_headings import top_level_atx_headings
from agent_toolkit._common.next_action import recover_from_failure
from agent_toolkit._common.quotation_heading import QUOTATION_HEADING
from agent_toolkit._common.rejection import Check
from agent_toolkit._git import command as _git_command
lazy from agent_toolkit._atk.wi.mutations import unread_appends as _unread_appends

_UNCHANGED_BODY_COMMIT = "chore: update wi item without body change"

_USER_COMMENT_EDIT_NEXT_ACTION = (
    "本文からユーザーコメント節（`## ユーザーコメント`見出し以降）を除いて再実行する。"
    "保存済みのユーザーコメント節は変更されずに残る"
)
_USER_COMMENT_BROKEN_NEXT_ACTION = recover_from_failure(
    component="WIのユーザーコメント",
    evidence="保存されたWIのファイル",
    first_step="`atk wi show {name}`でユーザーコメント節の構造を確認する",
    retry="ユーザーのコメントを改変せず、構造の不良を解消してから再試行する",
)
_BROKEN_STORED_NEXT_ACTION = recover_from_failure(
    component="WIの本文",
    evidence="保存されたWIのファイル",
    first_step="`atk wi show {name}`で本文の構造を確認する",
    retry="元の内容を保持し、構造を修復してから再試行する",
)
_EDITABLE_STATE_NEXT_ACTION = (
    "inbox・processing・holdの項目を指定する。終了した項目は"
    "`atk wi return-to-inbox <ファイル名> --state <adopted|rejected>`（現在の状態を指定）でinboxへ戻し、"
    "`atk wi start-processing`で着手してから編集する"
)
_RESERVED_EDIT_KEY_NEXT_ACTIONS = {
    "origin_awi": "元のAWIは--append --from-wi WI名で追加する",
    "state": "状態はatk wiの状態遷移コマンドで変更する",
    "depends_on": (
        "frontmatterからdepends_onを除き、依存は`atk wi set-dependencies <FILE>`で更新する"
        "（今ある依存に足す時は`--add <依存先>`。`--depends-on <依存先>`は一覧の全体を置き換える）"
    ),
    "target_commit": "frontmatterからtarget_commitを除き、調べ直した基点は--draft-base BRANCH OIDで指定する",
    "cooldown_until": "frontmatterからcooldown_untilを除き、期限は`atk wi edit <FILE> --cooldown-until`で設定する",
    "cooldown_reason": (
        "frontmatterからcooldown_reasonを除き、解除の契機は"
        "`atk wi edit <FILE> --cooldown-until <日時> --cooldown-reason <文>`で設定する"
    ),
    "cooldown_count": "frontmatterからcooldown_countを除く。見送りの回数はatkが記録する",
    "cooldown_recheck": "frontmatterからcooldown_recheckを除き、再確認は`atk wi edit <FILE> --recheck`で設定する",
    "upstream_releases": (
        "frontmatterからupstream_releasesを除き、上流のバージョンの待ちは`atk wi edit <FILE> --wait-release`で設定する"
    ),
    "next_step_missing": (
        "frontmatterからnext_step_missingを除く"
        "（`atk wi start-processing`の後に`atk wi return-to-inbox --next-step <文>`で外れる）"
    ),
    "owner": "frontmatterからownerを除いて再実行する（所有は`atk wi start-processing`が記録する）",
    "lease": "frontmatterからleaseを除いて再実行する（旧バージョンの所有の記録で、atkが読み取りにだけ使う）",
    "hold_record": "frontmatterからhold_recordを除いて再実行する（撤去した保留の記録で、新しく書けない）",
    "observation": "frontmatterのobservationは保存済みの値を保つ（撤去した観測待ちの記録で、新しく書けない）",
    "observes": '公開後の確認のAWIは`atk wi check-after-release`が作る。不合格を直すAWIへ変える時だけ、observes: ""と書く',
    "observed_by": "frontmatterからobserved_byを除く（`atk wi check-after-release`が記録する）",
    "effect_check": "frontmatterからeffect_checkを除いて再実行する（effect_checkは廃止した効果確認の記録で、新しく書けない）",
    "repair_target": "frontmatterからrepair_targetを除いて再実行する（撤去した修復UWIの記録で、新しく書けない）",
    "repair_kind": "frontmatterからrepair_kindを除いて再実行する（撤去した修復UWIの記録で、新しく書けない）",
    "plan_file": (
        "frontmatterからplan_fileを除いて再実行する（plan_fileは廃止した型で保存された項目のメタデータであり、新しく書けない）"
    ),
    "github_source": "frontmatterからgithub_sourceを除き、保存されたGitHubの出所は変更しない",
    "detailed": "frontmatterからdetailedを除き、詳細化した本文の保存では--detailを指定する",
    "proposal_fingerprint": "frontmatterからproposal_fingerprintを除いて再実行する（原稿の指紋はatkが記録する）",
    _add_drafts.RETRY_FINGERPRINT: "frontmatterのdraft_retry_fingerprintは編集前の値を保つ（再投入の照合値はatkが記録する）",
    "submitter_session": "frontmatterからsubmitter_sessionを除いて再実行する（submitter_sessionはatkが記録する）",
    "batch_run_ids": "朝のまとめと振り返りを結ぶ実行識別子はatkが記録する。手入力しない",
    "run_skill_run_id": "frontmatterからrun_skill_run_idを除いて再実行する（実行識別子はatkが記録する）",
}


_FIXED_AWI_KEYS = frozenset({"type", "scope", "question_type", "choices"})


def append_key_next_action(keys: set[str]) -> str:
    actions = [action for key, action in _RESERVED_EDIT_KEY_NEXT_ACTIONS.items() if key in keys]
    if fixed := sorted(keys & _FIXED_AWI_KEYS):
        actions.append(f"frontmatterから{'・'.join(fixed)}を除く")
    if editable := sorted(keys - _RESERVED_EDIT_KEY_NEXT_ACTIONS.keys() - _FIXED_AWI_KEYS):
        actions.append(
            f"frontmatterから{'・'.join(editable)}を除き、値は`--append`を付けない`atk wi edit <FILE> --body-file <原稿>`で変える"
            "（原稿には、変えるキーだけのfrontmatterと、今の本文の全体を書く）"
        )
    return "。".join([*actions, "追記の原稿を直し、`--append`で再実行する"])


def result_heading_offset(content: str) -> int | None:
    line = next(
        (token.map[0] for token, title in top_level_atx_headings(content, 2) if title == "処理結果" and token.map), None
    )
    if line is None:
        return None
    return len("".join(itertools.islice(io.StringIO(content, newline=""), line)).encode("utf-8"))


def _message_starts_result_heading(message: str) -> bool:
    return next((line for line in message.splitlines() if line.strip()), "") == "## 処理結果"


def _reject_agent_user_comment_change(original: str, updated: str) -> bool:
    if not is_agent_environment():
        return False
    try:
        changed = _user_comment.extract_user_comment(original) != _user_comment.extract_user_comment(updated)
    except _user_comment.UserCommentError:
        changed = True
    if not changed:
        return False
    _outcome.report_failure(
        _user_comment.AGENT_USER_COMMENT_EDIT_ERROR, next_action=_USER_COMMENT_EDIT_NEXT_ACTION, check=Check.AUTHORITY
    )
    return True


def _reject_agent_user_comment_message(message: str) -> bool:
    if not is_agent_environment() or not _user_comment.has_reserved_heading(message):
        return False
    _outcome.report_failure(
        _user_comment.AGENT_USER_COMMENT_EDIT_ERROR,
        next_action=provisional.comment_guidance(message, _USER_COMMENT_EDIT_NEXT_ACTION),
        check=Check.AUTHORITY,
    )
    return True


def _preserve_agent_user_comment(original: str, updated: str) -> str:
    if not is_agent_environment():
        return updated
    try:
        _before, saved_user_comment = _user_comment.split_before_user_comment(original)
    except _user_comment.UserCommentError:
        _outcome.report_failure(
            _user_comment.AGENT_USER_COMMENT_EDIT_ERROR,
            next_action=_USER_COMMENT_BROKEN_NEXT_ACTION.format(name="<FILE>"),
            check=Check.AUTHORITY,
        )
        sys.exit(1)
    if not saved_user_comment:
        return updated
    joined = updated.rstrip("\r\n") + "\n\n" + saved_user_comment
    require_visible_user_comment(original, joined)
    return joined


def require_visible_user_comment(original: str, updated: str) -> None:
    if _user_comment.keeps_user_comment(original, updated):
        return
    _outcome.report_failure(
        "原稿のコードブロックが閉じていないため、保存するとユーザーコメントが読めなくなる。何も保存していない",
        next_action="開始の行（```か~~~）だけがあるコードブロックを原稿の中で閉じて再実行する",
        check=Check.DATA,
    )
    sys.exit(1)


def _read_expected_user_comment(path: str) -> str:
    try:
        return pathlib.Path(path).expanduser().read_text(encoding="utf-8")
    except (OSError, UnicodeError) as error:
        _outcome.report_failure(
            f"--move-user-commentのファイルをUTF-8として読めない: {path}: {error}",
            next_action="整理に使ったユーザーコメントの本文をUTF-8のファイルへ保存し、その絶対パスを指定する",
        )
        sys.exit(1)


def _move_user_comment(original: str, edited: str, name: str, expected: str) -> None:
    show_section = f"`atk wi show {name} --section ユーザーコメント`"
    try:
        comment = _user_comment.extract_user_comment(original)
    except _user_comment.UserCommentError:
        _outcome.report_failure(
            f"保存済みのユーザーコメント節の構造が壊れているため移せない: {name}",
            next_action=_USER_COMMENT_BROKEN_NEXT_ACTION.format(name=name),
            check=Check.DATA,
        )
        sys.exit(1)
    if not comment:
        _outcome.report_failure(
            f"保存済みのユーザーコメントが無いため、編集を反映しない: {name}",
            next_action=f"{show_section}で現在の記入を読み直し、取り下げられたコメントを本文へ反映し直してから再実行する",
            check=Check.DATA,
        )
        sys.exit(1)
    if not _user_comment.same_user_comment(comment, expected):
        _outcome.report_failure(
            f"保存済みのユーザーコメントが、整理に使ったコメントと一致しないため、編集を反映しない: {name}",
            next_action=f"{show_section}で現在のコメントを読み直し、変わった記入を本文へ反映して再実行する",
            check=Check.DATA,
        )
        sys.exit(1)
    if _user_comment.has_reserved_heading(edited):
        _outcome.report_failure(
            f"--move-user-commentでは本文へユーザーコメント節を含められない: {name}",
            next_action=f"本文から`## ユーザーコメント`節を除き、その内容を`## {QUOTATION_HEADING}`へ移して再実行する",
            check=Check.DATA,
        )
        sys.exit(1)
    if not _user_comment.quotes_user_comment(edited, comment):
        _outcome.report_failure(
            f"保存済みのユーザーコメントの全行が本文の`## {QUOTATION_HEADING}`に無いため、編集を反映しない: {name}",
            next_action=f"{show_section}で現在のコメントを読み直し、全行を`## {QUOTATION_HEADING}`へ移して再実行する",
            check=Check.DATA,
        )
        sys.exit(1)


def _normalize_agent_edit_source(original: str, content: str) -> str:
    if not is_agent_environment():
        return content
    stored, _ = _frontmatter.parse_frontmatter(original) or ({}, original)
    parsed = _frontmatter.parse_frontmatter(content)
    if parsed is None:
        return content
    metadata, body = parsed
    if "source" not in metadata and "source" not in stored:
        return content
    previous = stored.get("source")
    source = metadata.get("source")
    if isinstance(source, str) and source and (source != "human" or previous == "human"):
        return content
    fallback = previous if isinstance(previous, str) and previous and previous != "human" else "agent"
    _outcome.report_warning(
        f"エージェントによる編集でsourceが未指定かhumanのため、{fallback}として保存する。",
        next_action="必要なら編集した作業名やスキル名をsourceに指定する",
    )
    return _frontmatter.serialize_frontmatter({**metadata, "source": fallback}, body)


def _require_interactive_awi_metadata(original: str, edited: str) -> None:
    previous, _ = _frontmatter.parse_frontmatter(original) or ({}, original)
    current, _ = _frontmatter.parse_frontmatter(edited) or ({}, edited)
    source = current.get("source")
    if is_agent_environment() and "source" in previous and not (isinstance(source, str) and source):
        raise WebInputError(
            Check.MISTAKE.explain("エージェント環境ではsourceの明示が必須です。"),
            next_action="本文先頭のfrontmatterで元のsourceを復元して再実行する",
        )
    if parse_target_repo(original) != "(unknown)" and parse_target_repo(edited) == "(unknown)":
        raise WebInputError(
            Check.MISTAKE.explain("frontmatterにtarget_repoが無い。"),
            next_action="本文先頭のfrontmatterで元のtarget_repoを復元して再実行する",
        )


def _require_unchanged_draft_retry_fingerprint(previous: str, updated: str) -> None:
    key = _add_drafts.RETRY_FINGERPRINT
    absent = object()
    before = (_frontmatter.parse_frontmatter(previous) or ({}, previous))[0]
    after = (_frontmatter.parse_frontmatter(updated) or ({}, updated))[0]
    if before.get(key, absent) != after.get(key, absent):
        raise WebInputError(
            Check.MISTAKE.explain(f"{key}は予約キーのため変更できない"), next_action=_RESERVED_EDIT_KEY_NEXT_ACTIONS[key]
        )


def reject_incomplete_policy(previous: str, updated: str) -> None:
    if (parsed := _frontmatter.parse_frontmatter(updated)) is not None:
        _add_validation.reject_incomplete_policy(
            *parsed,
            entry_type=_constants.normalized_wi_type(parsed[0].get("type")),
            previous=_frontmatter.parse_frontmatter(previous),
        )


def edit_entry_content(
    private_notes: pathlib.Path,
    *,
    state: str,
    filename: str,
    content: str,
    target_repo: str | None = None,
    storage: _wi_sync.Storage = _wi_sync.DEFAULT_STORAGE,
    expected_content: str | None = None,
    finalized_content: dict[str, str] | None = None,
    allow_terminal: bool = False,
    check_request_body: bool = True,
    content_transformer: Callable[[str, str], str] = invalidate_repo_bound_metadata,
    draft: _attachment_references.Draft | None,
    attachment_changes: _attachments.Changes | None = None,
) -> bool:
    """draftを省けると、新しい入口が添付の参照を確かめ忘れるため、本文を変えない操作と画面の保存にもNoneを書かせる。
    pyfltr: allow-comment(判断の理由)
    """
    editable_states = (
        (*WI_EDITABLE_STATES, _constants.WI_STATE_ADOPTED, _constants.WI_STATE_REJECTED)
        if allow_terminal
        else WI_EDITABLE_STATES
    )
    if state not in editable_states:
        raise WebInputError(
            Check.MISTAKE.explain("編集可能状態はinbox、processingまたはholdです"), next_action=_EDITABLE_STATE_NEXT_ACTION
        )

    directory = private_notes / state

    def transform(previous: str, updated: str) -> str:
        return content_transformer(previous, _normalize_thread_file_edit(previous, updated))

    def validate(previous: str, updated: str) -> None:
        _require_unchanged_draft_retry_fingerprint(previous, updated)
        if (parsed := _frontmatter.parse_frontmatter(updated)) is not None:
            metadata = parsed[0]
            stored = _frontmatter.parse_frontmatter(previous)
            _add_validation.validate_priority(
                metadata, _constants.normalized_wi_type(metadata.get("type")), None if stored is None else stored[0]
            )
        if check_request_body and previous != updated:
            reject_incomplete_policy(previous, updated)

    return _edit_entry(
        private_notes,
        directory=directory,
        filename=filename,
        content=content,
        target_repo=target_repo,
        storage=storage,
        expected_content=expected_content,
        commit_message=(
            _UNCHANGED_BODY_COMMIT
            if expected_content is not None and _unread_appends.same_body(expected_content, content)
            else _unread_appends.EDIT_COMMIT
        ),
        content_validator=validate,
        content_transformer=transform,
        finalized_content=finalized_content,
        draft=draft,
        attachment_changes=attachment_changes,
    )


def append_entry_content(
    private_notes: pathlib.Path,
    *,
    state: str,
    filename: str,
    content: bytes,
    target_repo: str | None = None,
    storage: _wi_sync.Storage = _wi_sync.DEFAULT_STORAGE,
    expected_content: bytes | None = None,
    finalized_content: dict[str, str] | None = None,
    dry_run: bool = False,
    history: list[str] | None = None,
    draft: _attachment_references.Draft | None,
) -> bool:
    if state not in WI_EDITABLE_STATES:
        raise WebInputError(
            Check.MISTAKE.explain("追記可能状態はinbox、processingまたはholdです"), next_action=_EDITABLE_STATE_NEXT_ACTION
        )

    return _append_entry(
        private_notes,
        directory=private_notes / state,
        filename=filename,
        content=content,
        target_repo=target_repo,
        storage=storage,
        expected_content=expected_content,
        commit_message="chore: append wi item",
        content_validator=reject_incomplete_policy,
        finalized_content=finalized_content,
        dry_run=dry_run,
        history=history,
        draft=draft,
    )


def normalize_thread_edit(
    stored_data: Mapping[str, object],
    updated_data: Mapping[str, object],
    stored_body: str,
    edited_body: str,
) -> str:
    """スレッド形式のUWIの本文の編集を検査し、保存する本文を返す。
    画面の保存API、エディターでの`atk wi edit`、`atk wi edit --body-file`の全てがこの関数を通り、同じ規則で受理・正規
    化・拒否する（入口ごとに検査を持つと食い違いが残ったため、2026-12-14の実行レビュー）。
    pyfltr: allow-comment(判断の理由)
    """
    if updated_data.get("question_type") != stored_data.get("question_type"):
        raise WebInputError(
            Check.MISTAKE.explain("スレッド形式のUWIの回答形式は変えられない"), next_action="question_typeを保存済みの値に戻す"
        )
    if "choices" in updated_data and "choices" not in stored_data:
        raise WebInputError(
            Check.MISTAKE.explain("スレッド形式のUWIの選択肢はfrontmatterに書かない"),
            next_action="frontmatterからchoicesを除く",
        )
    if not edited_body.strip() or edited_body.strip() == stored_body.strip():
        return stored_body
    try:
        stored = _uwi_thread.parse(stored_body)
    except _uwi_thread.ThreadFormatError as error:
        raise WebInputError(
            Check.DATA.explain(f"保存済みのやりとりを解析できないため本文を編集できない: {error}"),
            next_action=(
                "frontmatterだけを編集する。補足は回答欄（`atk wi answer`）から送る。エージェントは`atk wi reply`で投稿する"
            ),
        ) from error
    own_question, title_only = _require_first_post_editable(stored, stored_data)
    if _uwi_thread.is_thread(edited_body):
        try:
            edited = _uwi_thread.parse(edited_body)
        except _uwi_thread.ThreadFormatError as error:
            raise WebInputError(
                Check.MISTAKE.explain(f"やりとりの形が崩れている: {error}"),
                next_action="表題の行と投稿の区切りの行（`<!-- atk-uwi-` で始まる行）を保存済みのまま残し、"
                "表題と1件目の本文だけを直して保存し直す",
            ) from error
        if edited == stored:
            return stored_body
        title, first = _edited_first_post(stored, edited, own_question=own_question, title_only=title_only)
    elif own_question or title_only:
        raise WebInputError(
            Check.MISTAKE.explain(
                "投稿が付いた報告の表題は投稿の区切りの行を残して直す"
                if title_only
                else "自分で作った質問は投稿の区切りの行を残して直す"
            ),
            next_action="投稿の区切りの行（`<!-- atk-uwi-` で始まる行）を保存済みのまま残し、表題だけを直す"
            if title_only
            else "投稿の区切りの行（`<!-- atk-uwi-` で始まる行）を保存済みのまま残し、表題と1件目の本文だけを直す",
        )
    else:
        replaced = _uwi_thread.new_report_thread(edited_body)
        title, first = replaced.title, dataclasses.replace(stored.posts[0], body=replaced.posts[0].body)
    title = title.strip()
    if not title:
        raise WebInputError(Check.MISTAKE.explain("表題が空です"), next_action="1行目の`# `の後に表題を書く")
    _uwi_thread.reject_reserved_markup(first.body, what="1件目の本文")
    if own_question:
        if stored.posts[0].question == stored.title:
            first = dataclasses.replace(first, question=title)
    else:
        document = _uwi_body.with_report_title(f"# {title}\n", metadata=stored_data)
        title = document.partition("\n")[0].removeprefix("# ")
    return dataclasses.replace(stored, title=title, posts=(first, *stored.posts[1:])).render()


def _require_first_post_editable(stored: _uwi_thread.Thread, stored_data: Mapping[str, object]) -> tuple[bool, bool]:
    if stored.own_question_editable():
        return True, False
    question_type = stored_data.get("question_type")
    document = _uwi_thread.first_post_document(stored)
    if _uwi_body.is_report_entry(document, question_type=question_type, metadata=stored_data):
        return False, len(stored.posts) > 1
    if stored.posts[0].author == _uwi_thread.AUTHOR_USER:
        raise WebInputError(
            Check.DATA.explain("自分で作った質問は、エージェントの投稿の後は書き換えられない"),
            next_action="補足や訂正は回答欄（`atk wi answer`）から新しい投稿として送る",
        )
    raise WebInputError(
        Check.MISTAKE.explain("本文を直せるのは、返事のない報告と自分の質問だけ"),
        next_action="補足や訂正は回答欄（`atk wi answer`）から送る。エージェントは`atk wi reply`で投稿する",
    )


def _edited_first_post(
    stored: _uwi_thread.Thread, edited: _uwi_thread.Thread, *, own_question: bool, title_only: bool = False
) -> tuple[str, _uwi_thread.Post]:
    first, new_first = stored.posts[0], edited.posts[0]
    if title_only:
        if edited.posts != stored.posts or edited.tail.strip() != stored.tail.strip():
            raise WebInputError(
                Check.DATA.explain("投稿が付いた報告で書き換えられるのは表題だけ"),
                next_action="投稿の区切りの行とすべての投稿を保存済みのままにして表題だけを直して保存し直す",
            )
        return edited.title, first
    editable = {"body": "", "question": None} if own_question else {"body": ""}
    if (
        [post.id for post in edited.posts] != [post.id for post in stored.posts]
        or edited.posts[1:] != stored.posts[1:]
        or edited.tail.strip() != stored.tail.strip()
        or dataclasses.replace(new_first, **editable) != dataclasses.replace(first, **editable)
    ):
        raise WebInputError(
            Check.DATA.explain("書き換えられるのは表題と1件目の本文だけ"),
            next_action="投稿の区切りの行と他の投稿を保存済みのままにして保存し直す",
        )
    return edited.title, new_first


def _normalize_thread_file_edit(previous: str, updated: str) -> str:
    stored = _frontmatter.parse_frontmatter(previous)
    edited = _frontmatter.parse_frontmatter(updated)
    if stored is None or edited is None or not _uwi_thread.is_thread(stored[1]):
        return updated
    if _constants.normalized_wi_type(stored[0].get("type")) != WI_TYPE_UWI:
        return updated
    body = normalize_thread_edit(stored[0], edited[0], stored[1], edited[1].strip("\n"))
    if body.strip() == edited[1].strip():
        return updated
    return _frontmatter.serialize_frontmatter(edited[0], body)


def _strip_trailing_blank_lines(body: str) -> str:
    lines = body.split("\n")
    while lines and not lines[-1].strip():
        lines.pop()
    return "\n".join(lines)


def _validate_merge_settings(updated_data: dict[str, object], updates: Mapping[str, object], message: str) -> None:
    if "merge_branch" in updates:
        branch = updates["merge_branch"]
        typed = _raw_frontmatter.parse_frontmatter(
            _frontmatter.normalize_newlines(message), typed_keys=frozenset({"merge_branch"})
        )
        if branch == "" and typed is not None and typed[0]["merge_branch"] == "":
            for key in _constants.WI_MERGE_KEYS:
                updated_data.pop(key, None)
        elif (
            not isinstance(branch, str)
            or not branch.strip()
            or typed is None
            or typed[0]["merge_branch"] is None
            or _git_command.run(["check-ref-format", f"refs/heads/{branch}"], check=False, capture_output=True).returncode != 0
        ):
            raise WebInputError(
                Check.MISTAKE.explain("merge_branchは有効なブランチ名か明示解除の空文字で指定してください"),
                next_action='マージ指定を解除する場合はmerge_branch: ""と書く',
            )


def _build_noninteractive_edit_content(path: pathlib.Path, original: str, message: str) -> str:
    parsed = _frontmatter.parse_frontmatter(original)
    if parsed is None:
        raise WebInputError(
            Check.MISTAKE.explain(f"frontmatterが破損しているため編集できません: {path.name}"),
            next_action=_BROKEN_STORED_NEXT_ACTION.format(name=path.name),
        )
    stored_data, stored_body = parsed
    entry_type = _wi_entries.entry_type_of(path, original)
    assert entry_type is not None
    message_frontmatter, message_body = _add.parse_entry_message(message, entry_type=entry_type, check_thread=False)
    if entry_type == WI_TYPE_UWI and _uwi_thread.is_thread(message_body) and not _uwi_thread.is_thread(stored_body):
        raise WebInputError(
            Check.MISTAKE.explain(f"旧形式のUWIの本文には投稿の区切りの行を書けない: {path.name}"),
            next_action="`<!-- atk-uwi-` で始まる行を除き、質問の本文だけを書いて`atk wi edit --body-file`で保存し直す",
        )
    normalized_message_body = message_body.strip("\n")

    requested_type = message_frontmatter.get("type")
    if requested_type is not None and requested_type != entry_type:
        _outcome.report_failure(
            f"typeは変更できない（現在値: {entry_type}）: {path.name}",
            next_action="frontmatterのtypeを元の値へ戻して再実行する",
            check=Check.MISTAKE,
        )
        sys.exit(2)
    if entry_type != WI_TYPE_UWI:
        uwi_only_keys = sorted({"scope", "question_type", "choices"} & message_frontmatter.keys())
        if uwi_only_keys:
            raise WebInputError(
                Check.MISTAKE.explain(f"AWIでは指定できないメタデータです: {', '.join(uwi_only_keys)}"),
                next_action=f"frontmatterから{'・'.join(uwi_only_keys)}を除いて再実行する",
            )

    _add_validation.validate_priority(message_frontmatter, entry_type, stored_data)
    updates = dict(message_frontmatter)
    if "target_repo" in updates:
        raw_target_repo = updates["target_repo"]
        if not isinstance(raw_target_repo, str):
            raise WebInputError(
                Check.MISTAKE.explain("target_repoは文字列で指定してください"),
                next_action="frontmatterのtarget_repoへローカルworktreeのパスかリモートURLを文字列で指定する",
            )
        updates["target_repo"] = resolve_repo_id(raw_target_repo, warn_non_origin=True)
    fixing = _constants.WI_OBSERVES_KEY in updates and not updates[_constants.WI_OBSERVES_KEY]
    if fixing:
        del updates[_constants.WI_OBSERVES_KEY]
    for reserved_key, reserved_next_action in _RESERVED_EDIT_KEY_NEXT_ACTIONS.items():
        if reserved_key in updates and (reserved_key not in stored_data or updates[reserved_key] != stored_data[reserved_key]):
            raise WebInputError(
                Check.MISTAKE.explain(f"{reserved_key}は予約キーのため atk wi edit では指定できません"),
                next_action=(
                    f"{reserved_next_action}。frontmatterには変更する欄（merge_branchなど）だけを書く。"
                    "予約キーは保存済みと同じ値なら残してよい"
                ),
            )
    updated_data = {**stored_data, **updates}
    if fixing:
        updated_data.pop(_constants.WI_OBSERVES_KEY, None)
    if entry_type != WI_TYPE_UWI:
        _validate_merge_settings(updated_data, updates, message)
    for retired_key in (
        "important",
        "priority_operation",
        "priority_impact",
        "priority_evidence",
        "priority_release",
    ):
        updated_data.pop(retired_key, None)
    if _constants.priority_of(updated_data) == "normal":
        updated_data.pop(_constants.WI_PRIORITY_KEY, None)
    if entry_type == WI_TYPE_UWI:
        updated_data = _add.run_report_metadata(updated_data)
    target_repo_changed = "target_repo" in updates and stored_data.get("target_repo") != updates["target_repo"]
    if target_repo_changed:
        updated_data.pop("target_commit", None)

    if entry_type != WI_TYPE_UWI:
        return _frontmatter.serialize_frontmatter(
            updated_data, "\n" + _strip_trailing_blank_lines(normalized_message_body) + "\n"
        )

    if _uwi_thread.is_thread(stored_body):
        return _frontmatter.serialize_frontmatter(
            updated_data, normalize_thread_edit(stored_data, updated_data, stored_body, normalized_message_body)
        )

    question_type = updated_data.get("question_type")
    accepted_question_types = (
        _constants.STORED_QUESTION_TYPES
        if stored_data.get("question_type") == _constants.QUESTION_TYPE_FREE_FORM
        else _constants.NEW_QUESTION_TYPES
    )
    if question_type not in accepted_question_types:
        raise WebInputError(
            Check.MISTAKE.explain(f"question_typeが不正です: {question_type}"),
            next_action="frontmatterのquestion_typeへchoice、yes-no、post-approval、reportを指定する（free-formは新しく指定できない）",
        )
    if question_type == _constants.QUESTION_TYPE_CHOICE and not updated_data.get("choices"):
        raise WebInputError(
            Check.MISTAKE.explain("choice形式にはchoicesが必要です"),
            next_action="frontmatterのchoicesへ選択肢を指定するか、question_typeをyes-noへ変える",
        )

    if question_type == _constants.QUESTION_TYPE_POST_APPROVAL:
        if "choices" in updates:
            raise WebInputError(
                Check.MISTAKE.explain("post-approval形式の選択肢は固定です"),
                next_action="編集本文のfrontmatterからchoicesを外す",
            )
        updated_data.pop("choices", None)

    if question_type == _constants.QUESTION_TYPE_REPORT or stored_data.get("question_type") == _constants.QUESTION_TYPE_REPORT:
        if question_type != stored_data.get("question_type"):
            raise WebInputError(
                Check.MISTAKE.explain("報告と質問の回答形式は相互に変えられない"),
                next_action="frontmatterのquestion_typeを保存済みの値に戻し、質問が必要なら別のUWIとして投入する",
            )
        return _frontmatter.serialize_frontmatter(
            updated_data, "\n" + _strip_trailing_blank_lines(normalized_message_body) + "\n"
        )

    marker_index = stored_body.rfind(_uwi.ANSWER_MARKER)
    if marker_index < 0:
        raise WebInputError(
            Check.MISTAKE.explain("回答欄マーカーがありません"), next_action=_BROKEN_STORED_NEXT_ACTION.format(name=path.name)
        )
    answer_heading_index = stored_body.rfind(_uwi.ANSWER_HEADING, 0, marker_index)
    question_heading_index = stored_body.rfind(_uwi.QUESTION_HEADING, 0, answer_heading_index)
    if answer_heading_index < 0 or question_heading_index < 0:
        raise WebInputError(
            Check.MISTAKE.explain("UWIの質問見出しまたは回答見出しがありません"),
            next_action=_BROKEN_STORED_NEXT_ACTION.format(name=path.name),
        )
    question_heading_end = question_heading_index + len(_uwi.QUESTION_HEADING)
    updated_body = (
        stored_body[:question_heading_end]
        + "\n\n"
        + normalized_message_body.rstrip()
        + "\n\n"
        + stored_body[answer_heading_index:]
    )
    return _frontmatter.serialize_frontmatter(updated_data, updated_body)
