import argparse
import dataclasses
import pathlib
import sys

from agent_toolkit._atk import outcome as _outcome
from agent_toolkit._atk.output_file import save_text
from agent_toolkit._atk.wi import attachments, background_sync, conflict_copy, history_view, lease_owner
from agent_toolkit._atk.wi import branches as _wi_branches
from agent_toolkit._atk.wi import entries as _wi_entries
from agent_toolkit._atk.wi import frontmatter as _frontmatter
from agent_toolkit._atk.wi import sections as _wi_sections
from agent_toolkit._atk.wi import user_comment as _user_comment
from agent_toolkit._atk.wi import uwi as _uwi
from agent_toolkit._atk.wi import uwi_scan as _wi_uwi_scan
from agent_toolkit._atk.wi import uwi_thread as _uwi_thread
from agent_toolkit._atk.wi.constants import WI_ACTIVE_STATES, WI_TYPE_UWI, WI_TYPES
from agent_toolkit._atk.wi.formatters import (
    body_summary,
    uwi_body_summary,
)
from agent_toolkit._atk.wi.repo import resolve_repo_id
from agent_toolkit._common import display_time
from agent_toolkit._common import wi_show_attachments as _show_attachments
from agent_toolkit._common.delegated_session import resolve_conversation_session_id
from agent_toolkit._common.frontmatter import serialize_frontmatter
from agent_toolkit._common.markdown_headings import top_level_atx_headings
from agent_toolkit._common.quotation_heading import current_heading
from agent_toolkit._common.rejection import Check
from agent_toolkit._git import remote as _git_remote

THREAD_USER_FIELD = "ユーザーの投稿"
COMPACT_PREFIX = "---\n#全項目: --full"
_OMITTED_KEYS = frozenset(
    {
        "draft_retry_fingerprint",
        "proposal_fingerprint",
        "submitter_session",
        "adopted_at",
        "run_skill_run_id",
        "observation",
        "question_review",
        "adopted_components",
    }
)


def user_field_location(text: str, kind: str | None) -> tuple[str, int] | None:
    section = _uwi.ANSWER_HEADING.removeprefix("## ") if kind == WI_TYPE_UWI else "ユーザーコメント"
    if kind != WI_TYPE_UWI and not _user_comment.has_reserved_heading(text):
        return None
    normalized = _frontmatter.normalize_newlines(text)
    parsed = _frontmatter.parse_frontmatter(normalized)
    body = parsed[1] if parsed is not None else normalized
    prefix_lines = normalized.count("\n") - body.count("\n")
    if kind == WI_TYPE_UWI and _uwi_thread.is_thread(body):
        line = _uwi_thread.first_user_post_line(body)
        return None if line is None else (THREAD_USER_FIELD, prefix_lines + line)
    for token, content in top_level_atx_headings(body, 2):
        if content == section:
            assert token.map is not None
            return section, prefix_lines + token.map[0] + 1
    return None


@dataclasses.dataclass
class _ShowOutput:
    user_fields: list[str] | None
    line: int = 1
    without_field: int = 0

    def write(self, text: str = "") -> None:
        print(text)
        self.line += text.count("\n") + 1

    def body(self, name: str, text: str, kind: str | None, args: argparse.Namespace) -> None:
        start = self.line
        displayed = _display_body(text, kind, args)
        self.write(displayed)
        if not _full_output(args) or getattr(args, "section", None):
            self._last_user_post(name, text, kind, args)
        if self.user_fields is None or getattr(args, "meta", False):
            return
        field = user_field_location(displayed, kind)
        if field is None:
            self.without_field += 1
            return
        heading = field[0] if field[0] == THREAD_USER_FIELD else f"## {field[0]}"
        self.user_fields.append(f"記入欄: {name} {heading} あり 開始行: {start + field[1] - 1}")

    def _last_user_post(self, name: str, text: str, kind: str | None, args: argparse.Namespace) -> None:
        if kind != WI_TYPE_UWI or _omits_body(args):
            return
        if (post := _uwi_thread.last_user_post(text)) is not None:
            self.write(f"最後のユーザーの投稿のID: {post.id}（返事と閉じる操作に、読んだ印として渡す）")
            self.write(_uwi_thread.disposition_guide(name, post.id))

    def attachment_list(
        self, private_notes: pathlib.Path, name: str, entries: list[tuple[str, str]], args: argparse.Namespace
    ) -> None:
        for line in _show_attachments.list_lines(entries):
            self.write(line)
        if skipped := attachments.skipped_names(private_notes, name):
            print(f"情報: {name}の添付のディレクトリにある、添付でないものは表示しない: {'、'.join(skipped)}", file=sys.stderr)
        if _omits_body(args) or getattr(args, "section", None):
            return
        if not any(filename == attachments.HISTORY_NAME for filename, _ in entries):
            return
        history = history_view.read(private_notes, name)
        if not history:
            return
        if not getattr(args, "history", False):
            self.write(_show_attachments.history_notice(len(history)))
            return
        self.write(f"経緯: {len(history)}件")
        for timestamp, body in history:
            self.write(display_time.format_display_iso(timestamp, seconds=True))
            self.write(body)

    def finish(self) -> None:
        if self.user_fields is not None and self.without_field:
            self.user_fields.append(f"記入欄なし: {self.without_field}件")


def report_saved_user_fields(path: pathlib.Path, remaining: int, fields: list[str]) -> None:
    if not fields:
        return
    listing = "\n".join(fields) + "\n"
    if len(listing.encode("utf-8")) <= remaining:
        print(listing, end="")
        return
    try:
        index = save_text(listing, lambda: path.parent, filename="user-fields.txt")
    except OSError as error:
        _outcome.report_failure(
            f"記入欄の索引を保存できなかった: {error}",
            next_action="保存先の権限と空き容量を確かめ、対象を絞って再実行してください",
        )
        raise SystemExit(1) from error
    without_field = fields[-1] if fields[-1].startswith("記入欄なし:") else ""
    count = len(fields) - bool(without_field)
    heading = f"記入欄あり: 全{count}件\n"
    if without_field:
        heading += without_field + "\n"
    guide = f"記入欄の索引: {index}\n次の操作: 索引でファイル名を探し、保存先の本文を索引の開始行から読む\n"
    remaining -= len((heading + guide).encode("utf-8"))
    print(heading, end="")
    for field in fields[: min(count, 20)]:
        size = len(field.encode("utf-8")) + 1
        if size > remaining:
            break
        print(field)
        remaining -= size
    print(guide, end="")


def _omits_body(args: argparse.Namespace) -> bool:
    return bool(getattr(args, "summary_only", False) or getattr(args, "meta", False))


def _summary_line(text: str, kind: str | None) -> str:
    if kind == WI_TYPE_UWI:
        return uwi_body_summary(text, sys.maxsize)
    summary = body_summary(text, sys.maxsize)
    return summary.removeprefix("# ") if summary.startswith("# ") else summary


def _full_output(args: argparse.Namespace) -> bool:
    return bool(getattr(args, "all", False) or getattr(args, "full", False))


def _compact(text: str) -> str:
    parsed = _frontmatter.parse_frontmatter(text)
    if parsed is None:
        return text
    data, body = parsed
    if lease_owner.KEY not in data and _OMITTED_KEYS.isdisjoint(data):
        return text
    # 省略の印を知らない古いバージョンの一括取り込みも、typeがないと受け付けない。 pyfltr: allow-comment(外部制約)
    header = f"{COMPACT_PREFIX}  type: {data.pop('type', '不明')}"
    if lease_owner.KEY in data:
        owner = lease_owner.Owner.parse(data.pop(lease_owner.KEY))
        summary = f"{owner.kind}@{owner.place}" if owner else "不明"
        header += "  owner: " + " ".join(summary.splitlines())
    visible = {key: value for key, value in data.items() if key not in _OMITTED_KEYS}
    return header + "\n" + serialize_frontmatter(visible, body).removeprefix("---\n")


def _display_body(text: str, kind: str | None, args: argparse.Namespace) -> str:
    if getattr(args, "summary_only", False):
        return _summary_line(text, kind)
    if getattr(args, "meta", False):
        normalized = _frontmatter.normalize_newlines(text)
        parsed = _frontmatter.parse_frontmatter(normalized)
        return "" if parsed is None else normalized.removesuffix(parsed[1]).strip("\n")
    sections_option = getattr(args, "section", None)
    if sections_option is None:
        return text if _full_output(args) else _compact(text)
    names = {current_heading(name) for name in sections_option}
    answer_section = _uwi.ANSWER_HEADING.removeprefix("## ")
    if kind == WI_TYPE_UWI and answer_section in names and (thread := _thread_of(text)) is not None:
        posts = [
            f"- {display_time.format_display_iso(post.at, seconds=True)}\n\n{post.body.strip()}"
            for post in thread.posts
            if post.is_user
        ]
        sections: list[tuple[str, str]] = [(answer_section, "\n\n".join(posts) or "（ユーザーの投稿はまだない）")]
        sections += [(name, body) for name, body in _wi_sections.h2_section_items(text) if name in names]
        return "\n\n".join(f"#### {name}\n{body}" for name, body in sections if name in names)
    return "\n\n".join(f"#### {name}\n{body}" for name, body in _wi_sections.h2_section_items(text) if name in names)


def _thread_of(text: str) -> _uwi_thread.Thread | None:
    return _uwi_thread.parse_or_none(_uwi_thread.body_of(text)) if _uwi_thread.is_thread(text) else None


def _report_missing(
    private_notes: pathlib.Path,
    filenames: list[tuple[str, str]],
    missing: list[str],
    repos: tuple[str, ...],
    args: argparse.Namespace,
) -> None:
    requested = [(name, normalized) for name, normalized in filenames if name in missing]
    entries, _ = _wi_entries.read_named_entries(
        private_notes, requested, target_repo=None, entry_type=args.type, source=args.source
    )
    stored_repos = {path.name: repo for path, repo, *_ in entries}
    for filename, normalized in requested:
        stored = stored_repos.get(normalized)
        if repos and stored is not None:
            canonical = _git_remote.canonical_repo(stored, {}) or stored
            _outcome.report_failure(
                f"対象リポジトリが一致しない: {filename}（指定値: {', '.join(repos)}、保存値: {canonical}）",
                next_action="保存値で--target-repoを指定し直すか、別リポジトリの項目か確かめる",
                check=Check.MISTAKE,
            )
        else:
            _outcome.report_failure(
                f"年月配置に存在しない: {filename}",
                next_action="実在するファイル名を指定し直す（`atk wi list`で候補を確認できる）",
                check=Check.MISTAKE,
            )


def _is_own_run_skill_report(text: str) -> bool:
    parsed = _frontmatter.parse_frontmatter(text)
    if parsed is None or str(parsed[0].get("run_skill_report")).lower() != "true":
        return False
    submitter = parsed[0].get("submitter_session")
    return isinstance(submitter, str) and bool(submitter) and submitter == resolve_conversation_session_id()


def _warn_unanswered(name: str, *, pulled: bool) -> None:
    retry = f"`atk wi show {name} --pull`"
    _outcome.report_warning(
        f"{name}は回答待ち",
        next_action=(
            f"ユーザーから回答済みと告げられた場合は、尋ね直さず、次の`atk wi wait`が返った時に{retry}で取り直す"
            if pulled
            else f"ユーザーから回答済みと告げられた場合は、尋ね直さず{retry}で取り直す"
        ),
    )


def cmd_show(args: argparse.Namespace, private_notes: pathlib.Path) -> None:
    if getattr(args, "expect_revisions", None) is not None and not args.filenames and not args.all:
        return
    output = _ShowOutput(getattr(args, "_saved_show_fields", None))
    if getattr(args, "thread", False) and not args.filenames:
        args.subparser.error("--threadにはファイル名を指定する")
    if not args.filenames and not args.all:
        args.subparser.error("表示するファイル名または--allを指定してください。")
    validated_filenames = _wi_entries.validate_named_filenames(private_notes, args.filenames)
    background_sync.prepare_read(private_notes, skip=args.skip_pull, force=getattr(args, "pull", False))
    resolved_repos = tuple(dict.fromkeys(resolve_repo_id(repo) for repo in (args.target_repo or ())))
    branch_settings = _wi_branches.registry()

    if validated_filenames:
        explicit_repos = () if getattr(args, "target_repo_defaulted", False) else resolved_repos
        selected_by_name, missing = _wi_entries.read_named_entries(
            private_notes, validated_filenames, target_repo=explicit_repos, entry_type=args.type, source=args.source
        )
        if missing:
            _report_missing(private_notes, validated_filenames, missing, explicit_repos, args)
            sys.exit(2)
        for path, target_repo, text, state, kind in selected_by_name:
            label = f" [{state}]"
            if kind == WI_TYPE_UWI:
                answer = _wi_uwi_scan.answer_label(text)
                label = f" [{state}/{answer}]"
                if (
                    state in WI_ACTIVE_STATES
                    and answer == "unanswered"
                    and not _omits_body(args)
                    and not _is_own_run_skill_report(text)
                ):
                    _warn_unanswered(path.name, pulled=getattr(args, "pull", False))
            conflict_copy.warn_pending(private_notes, path.name)
            attached = _attachment_entries(private_notes, path.name)
            output.write(f"## target_repo: {target_repo}")
            output.write(
                f"### {path.name}{label}{_branch_label(text, target_repo, branch_settings)}"
                f"{_show_attachments.heading_suffix(len(attached))}"
            )
            if getattr(args, "thread", False):
                from agent_toolkit._atk.wi import request_thread

                for title, content in request_thread.read(private_notes, path.name):
                    output.write(f"\n### {title}\n\n{content}")
                continue
            output.body(path.name, text, kind, args)
            output.attachment_list(private_notes, path.name, attached, args)
            if len(selected_by_name) > 1:
                output.write()
        output.finish()
        return

    selected = _wi_entries.select_entries(
        private_notes,
        status=args.status,
        target_repo=resolved_repos or None,
        entry_type=args.type,
        answered=args.answered,
        source=args.source,
        target_branch=_wi_branches.requested_filter(args, resolved_repos, branch_settings),
        branch_settings=branch_settings,
        indexed=True,
    )
    for path, _, _, _, kind in selected:
        if kind is None:
            _outcome.report_warning(
                f"frontmatterを読めないため出力から除外した: {path}",
                next_action="ファイルの先頭の区切りと内容を確認してください",
            )
    for header_type in WI_TYPES:
        entries: dict[str, list[tuple[str, str, str]]] = {}
        for path, target_repo, text, state, entry_type in selected:
            if entry_type != header_type:
                continue
            entries.setdefault(target_repo, []).append((path.name, text, state))
        if entries:
            output.write(f"# {header_type}")
            for repo, items in entries.items():
                output.write(f"## target_repo: {repo}")
                for name, text, state in items:
                    label = f" [{state}]"
                    if header_type == WI_TYPE_UWI:
                        label = f" [{state}/{_wi_uwi_scan.answer_label(text)}]"
                    attached = _attachment_entries(private_notes, name)
                    output.write(
                        f"### {name}{label}{_branch_label(text, repo, branch_settings)}"
                        f"{_show_attachments.heading_suffix(len(attached))}"
                    )
                    output.body(name, text, header_type, args)
                    output.attachment_list(private_notes, name, attached, args)
                    output.write()
    output.finish()


def _attachment_entries(private_notes: pathlib.Path, name: str) -> list[tuple[str, str]]:
    """相対パスで示した時は、担当が添付の置き場所をディスク全体の検索で探していた。 pyfltr: allow-comment(判断の理由)"""
    return [(path.name, path.absolute().as_posix()) for path in attachments.paths(private_notes, name)]


def _branch_label(text: str, target_repo: str, branch_settings: _wi_branches.Registry) -> str:
    branch = _wi_branches.effective(text, target_repo, branch_settings)
    return "" if branch is None else f" target_branch={branch}"
