import argparse
import contextlib
import datetime
import pathlib
import sys

from agent_toolkit._atk import outcome as _outcome
from agent_toolkit._atk.wi import add as _add
from agent_toolkit._atk.wi import attachment_references as _attachment_references
from agent_toolkit._atk.wi import attachments as _attachments
from agent_toolkit._atk.wi import frontmatter as _frontmatter
from agent_toolkit._atk.wi import sync as _wi_sync
from agent_toolkit._atk.wi import uwi as _uwi
from agent_toolkit._atk.wi import uwi_body as _uwi_body
from agent_toolkit._atk.wi import uwi_thread as _uwi_thread
from agent_toolkit._atk.wi.add_question_review import REVIEW_KEY, review_question, review_record_from_args
from agent_toolkit._atk.wi.constants import WI_TYPE_UWI
from agent_toolkit._atk.wi.web_input import WebInputError
from agent_toolkit._common.rejection import Check


def reply_uwi(
    private_notes: pathlib.Path,
    *,
    filename: str,
    body: str,
    question: _uwi_thread.QuestionInput | None = None,
    question_review: object = None,
    read_post: str | None = None,
    attachment_directory: pathlib.Path | None = None,
    storage: _wi_sync.Storage = _wi_sync.DEFAULT_STORAGE,
    now: datetime.datetime | None = None,
) -> str:
    with storage.mutation(private_notes) as mutation:
        path = _uwi._resolve_active_entry(private_notes, filename)
        text = _frontmatter.decode_entry_text(path.read_bytes())
        _uwi.require_uwi_entry(path, text)
        parsed = _frontmatter.parse_frontmatter(text)
        if parsed is None:
            raise WebInputError(
                f"UWIのfrontmatterを読めません: {path.name}", next_action=f"`atk wi show {path.name}`で確かめる"
            )
        metadata, stored_body = parsed
        if read_post is not None and _uwi_thread.last_user_post(text) is None:
            raise WebInputError(
                f"読んだユーザーの投稿が取り消されている: {path.name}",
                next_action=f"`atk wi show {path.name}`で今の内容を読み、まだ要る投稿だけを`--post`なしでやり直す",
            )
        if unread := _uwi_thread.unread_user_posts(text, read_post):
            raise WebInputError(
                Check.MISTAKE.explain(
                    "最後のユーザーの投稿を読んだと確かめられない。\n" + _uwi_thread.unread_message(path.name, unread)
                ),
                next_action=(
                    "上の投稿を読み、原稿が答えになっているかを確かめる。合っていれば、付けていた`--body-file`か`--question-file`も"
                    f"添えて再実行する: atk wi reply {path.name} --post {unread[-1].id}"
                ),
            )
        if not _uwi_thread.is_thread(stored_body):
            if question is not None:
                raise WebInputError(
                    Check.MISTAKE.explain(f"旧形式のUWIは聞き直せません: {path.name}"),
                    next_action=(
                        "答えを`atk wi adopt --note`か`atk wi reject --note`の処理結果のメモに書いて閉じ、"
                        "問いが残るなら新しいUWIを`atk wi add --question-file`で出す"
                    ),
                )
            review = review_question(
                {**metadata, REVIEW_KEY: question_review} if question_review is not None else metadata,
                entry_type=WI_TYPE_UWI,
                question_type=None,
                asking_again=False,
                body=body,
                is_reply=True,
                thread_text=text,
                override_record=question_review,
            )
            if review is not None:
                text = _frontmatter.serialize_frontmatter({**metadata, REVIEW_KEY: review}, stored_body)
            content, _inserted = _uwi_body.append_progress(text, body, filename=path.name)
            kind = _uwi_thread.KIND_REPLY
            posted = body
        else:
            if question is not None:
                source = metadata.get("source")
                question = _uwi_thread.validate_question(
                    question, require_grounds=isinstance(source, str) and bool(source.strip())
                )
            post = _uwi_thread.agent_post(body, kind=_uwi_thread.KIND_REPLY, now=now, question=question)
            review = review_question(
                {**metadata, REVIEW_KEY: question_review} if question_review is not None else metadata,
                entry_type=WI_TYPE_UWI,
                question_type=None,
                asking_again=question is not None,
                body=body,
                is_reply=True,
                thread_text=text,
                override_record=question_review,
            )
            if review is not None:
                text = _frontmatter.serialize_frontmatter({**metadata, REVIEW_KEY: review}, stored_body)
            content, _inserted = _uwi_thread.add_agent_post(text, post, read_post=read_post)
            kind = post.kind
            posted = _attachment_references.post_text(post)
        attached = (
            _attachment_references.changes(posted, attachment_directory, saved=_attachments.paths(private_notes, path.name))
            if attachment_directory is not None
            else None
        )
        changed = [str(path.relative_to(private_notes))]
        with attached.applied(private_notes, path.name) if attached is not None else contextlib.nullcontext():
            _frontmatter.write_entry_text(path, content)
        if attached is not None:
            changed += attached.relative_paths(private_notes)
        mutation.commit("chore: reply to uwi item", changed)
    return kind


def cmd_reply(args: argparse.Namespace, private_notes: pathlib.Path) -> None:
    try:
        if (args.body_file is None) == (args.question_file is None):
            raise WebInputError(
                Check.MISTAKE.explain("--body-fileか--question-fileのどちらか一方を指定する"),
                next_action="返事は--body-file、選択肢を添えた聞き直しは--question-fileで指定する",
            )
        question = None
        review: object = review_record_from_args(
            getattr(args, "review_session", None), getattr(args, "review_unavailable_reason", None)
        )
        if args.question_file is not None:
            text = _add.read_body_files([args.question_file], option="--question-file")[0]
            question, extra, question_type = _uwi_thread.question_input_from_json(text, source_name=args.question_file)
            file_review = extra.pop(REVIEW_KEY, None)
            if review is None:
                review = file_review
            if extra or question_type is not None or question.title is not None:
                raise WebInputError(
                    Check.MISTAKE.explain("聞き直しの入力にtitle・question_typeと、question_review以外のfrontmatterは書けない"),
                    next_action="question・choices・reason・verification・bodyと、frontmatterのquestion_reviewだけで書く",
                )
            body = question.body
        else:
            body = _add.read_body_files([args.body_file])[0]
            parsed_body = _frontmatter.parse_frontmatter(body)
            if parsed_body is not None and REVIEW_KEY in parsed_body[0]:
                if review is None:
                    review = parsed_body[0][REVIEW_KEY]
                body = parsed_body[1]
        kind = reply_uwi(
            private_notes,
            filename=args.filename,
            body=body,
            question=question,
            question_review=review,
            read_post=args.post,
            attachment_directory=pathlib.Path(args.question_file or args.body_file).expanduser().absolute().parent,
        )
    except FileNotFoundError:
        _outcome.report_failure(
            f"inbox・processing・holdのいずれにも存在しない: {args.filename}",
            next_action=(
                "`atk wi list --type=uwi`で対象を確かめる。"
                "完了済み項目の状態不整合を防ぐため閉じたUWIには投稿せず、必要な連絡は新規項目で行う"
            ),
            check=Check.MISTAKE,
        )
        sys.exit(1)
    except WebInputError as error:
        _outcome.report_failure(f"投稿を拒否した: {error.reason}", next_action=error.next_action)
        sys.exit(1)
    label = "聞き直し（回答待ちに戻した）" if kind == _uwi_thread.KIND_QUESTION else "返事"
    _outcome.report_success(f"UWIへ{label}を投稿した: {args.filename}")
