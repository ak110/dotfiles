import datetime
import os
import re
from collections import Counter
from collections.abc import Mapping, Sequence

import markdown_it

from agent_toolkit._atk import outcome
from agent_toolkit._atk.wi import constants as _constants
from agent_toolkit._atk.wi import frontmatter as _frontmatter
from agent_toolkit._atk.wi import provisional as _provisional
from agent_toolkit._atk.wi import uwi_body as _uwi
from agent_toolkit._atk.wi import uwi_thread as _uwi_thread
from agent_toolkit._atk.wi import waits as _waits
from agent_toolkit._atk.wi.constants import WI_TYPE_AWI, WI_TYPE_UWI
from agent_toolkit._atk.wi.repo import resolve_repo_id_or_raise
from agent_toolkit._atk.wi.web_input import MissingTargetRepoError, WebInputError
from agent_toolkit._common import markdown_headings, requirement_units, wi_origin
from agent_toolkit._common.rejection import Check
from agent_toolkit._plan import structure as _plan_structure


def _target_repo_error(value: object, error: WebInputError) -> WebInputError:
    return WebInputError(f"target_repoを解決できません: {value}（{error.reason}）", next_action=error.next_action)


def _parse_leading_frontmatter(message: str) -> tuple[dict[str, object], str]:
    parsed = _frontmatter.parse_frontmatter(message)
    if parsed is None:
        return {}, message
    return parsed


def body_is_effectively_empty(body: str) -> bool:
    non_empty_lines = [line.strip() for line in body.split("\n") if line.strip()]
    if not non_empty_lines:
        return True
    return all(line in ("-", "*", "+") for line in non_empty_lines)


_EMPTY_AWI_ERROR = "AWI本文が実質空です"

_EMPTY_AWI_NEXT_ACTION = "本文を記入して再投入する"


def parse_entry_message(message: str, *, entry_type: str, check_thread: bool = True) -> tuple[dict[str, object], str]:
    frontmatter, body = _parse_leading_frontmatter(_frontmatter.normalize_newlines(message))
    if entry_type == WI_TYPE_AWI and body_is_effectively_empty(body):
        raise WebInputError(_EMPTY_AWI_ERROR, next_action=_EMPTY_AWI_NEXT_ACTION)
    if entry_type != WI_TYPE_AWI and _uwi_thread.is_thread(body) and not check_thread:
        return frontmatter, body
    if entry_type != WI_TYPE_AWI and _uwi_thread.is_thread(body):
        try:
            _uwi_thread.parse(body)
        except _uwi_thread.ThreadFormatError as error:
            raise WebInputError(
                Check.MISTAKE.explain(f"UWIのスレッド形式を読めません: {error}"),
                next_action="質問は`--question-file`のJSONで、報告は`--body-file`の本文で指定し直す。スレッドの標識は手で書かない",
            ) from error
    elif entry_type != WI_TYPE_AWI:
        body = _uwi.strip_unanswered_uwi_wrapper(body)
        _uwi_thread.reject_reserved_markup(body, what="UWIの本文")
        if body_is_effectively_empty(body):
            raise WebInputError(
                Check.MISTAKE.explain("UWIの本文が空です"),
                next_action="質問か報告の文を書いて再投入する。投稿の区切りと回答の場所は`atk`が付ける",
            )
    return frontmatter, body


_PLACEHOLDER = re.compile(r"\{\{(?!key:)[^{}\n]+\}\}")
_LITERAL_MARKDOWN = markdown_it.MarkdownIt("gfm-like", {"html": False, "linkify": False})


_TEMPORARY_PATH = re.compile(
    r"[A-Za-z0-9_.~:@%+/\\-]*\bmanaged-temp[/\\][A-Za-z0-9_.~@%+-]+[/\\][A-Za-z0-9_.~@%+/\\-]*[A-Za-z0-9_~@%+-]", re.ASCII
)


def _unquoted_lines(body: str) -> list[str]:
    normalized = _frontmatter.normalize_newlines(body)
    lines = normalized.split("\n")
    excluded = [False] * len(lines)
    for token in _LITERAL_MARKDOWN.parse(normalized):
        if token.type in {"fence", "code_block"} and token.map is not None:
            excluded[token.map[0] : token.map[1]] = [True] * (token.map[1] - token.map[0])
    headings = markdown_headings.top_level_atx_headings(normalized, 2)
    for index, (token, content) in enumerate(headings):
        if content.strip() != _plan_structure.REQUEST_H2_QUOTATION or token.map is None:
            continue
        following = headings[index + 1][0].map if index + 1 < len(headings) else None
        end = following[0] if following is not None else len(lines)
        excluded[token.map[0] : end] = [True] * (end - token.map[0])
    return [line for line, skipped in zip(lines, excluded, strict=True) if not skipped]


def _unfilled_placeholders(body: str) -> Counter[str]:
    return Counter(
        match.group()
        for line in _unquoted_lines(body)
        for match in _PLACEHOLDER.finditer(requirement_units.INLINE_CODE.sub("", line))
    )


def _locations(found: Mapping[str, int]) -> str:
    """原稿のファイルとは行番号がずれるため、検索できる語と数だけを示す。 pyfltr: allow-comment(判断の理由)"""
    return "、".join(text if count == 1 else f"{text}（{count}か所）" for text, count in found.items())


def _temporary_paths(body: str) -> Counter[str]:
    return Counter(match.group() for line in _unquoted_lines(body) for match in _TEMPORARY_PATH.finditer(line))


def warn_temporary_paths(body: str, *, target: str, saved: str = "", adding: bool = False) -> None:
    known = _temporary_paths(saved)
    if found := {path: count for path, count in _temporary_paths(body).items() if path not in known}:
        attach = "`atk wi attach <WI> <ファイル>`で添付し"
        if adding:
            attach = f"投入前なら原稿と同じディレクトリに置き、投入後なら{attach}"
        outcome.report_warning(
            f"{target}に、7日で消える一時領域のパスがある: {_locations(found)}",
            next_action=f"後の担当が読むファイル（ディレクトリなら中のファイル）は、{attach}、"
            "本文のパスを`attachment:<名前>`に直す。添付済みなら本文だけを直す。消えても困らない記録なら対応は要らない",
        )


def _applies_agent_awi_checks(frontmatter: Mapping[str, object], *, entry_type: str | None, source: str | None) -> bool:
    raw_source = frontmatter.get("source", source)
    item_source = raw_source if isinstance(raw_source, str) else source
    return entry_type == WI_TYPE_AWI and bool(item_source)


def warn_unfilled_placeholders(
    body: str, frontmatter: Mapping[str, object], *, entry_type: str | None, target: str, adding: bool = False
) -> None:
    if not _applies_agent_awi_checks(frontmatter, entry_type=entry_type, source=None):
        return
    if found := _unfilled_placeholders(body):
        repair = "投入前なら原稿を、投入後なら`atk wi edit`で本文を直す" if adding else "`atk wi edit`で本文を直す"
        outcome.report_warning(
            f"{target}に未置換のプレースホルダーらしい語がある: {_locations(found)}",
            next_action=f"書き足し忘れなら、{repair}。その語自体を示す文なら対応は要らない",
        )


def reject_incomplete_policy(
    metadata: Mapping[str, object],
    body: str,
    *,
    entry_type: str | None,
    previous: tuple[Mapping[str, object], str] | None = None,
) -> None:
    if entry_type == WI_TYPE_AWI and _provisional.undeliverable(metadata, body, previous):
        raise WebInputError(
            Check.MISTAKE.explain(_provisional.DELIVERY_ERROR),
            next_action=_provisional.FORMAT_GUIDANCE,
        )


def item_source(frontmatter: dict[str, object], source: str | None) -> str | None:
    value = frontmatter.get("source", source)
    return value if isinstance(value, str) else source


def agent_source(frontmatter: dict[str, object], source: str | None) -> str:
    return (
        wi_origin.name(item_source(frontmatter, source)) or wi_origin.name(source) or wi_origin.current(os.environ) or "agent"
    )


def _normalize_agent_source(frontmatter: dict[str, object], source: str | None, draft: str | None = None) -> None:
    previous = item_source(frontmatter, source)
    work = agent_source(frontmatter, source)
    if previous != work:
        frontmatter["source"] = work
        outcome.report_warning(
            f"エージェント環境でsourceを補正し、{work}として保存する。" + (f"（{draft}）" if draft else ""),
            next_action="出所になる作業名やスキル名が分かる場合はsourceに指定する",
        )


def _verify_frontmatter_target_repos(parsed_messages: list[tuple[dict[str, object], str]]) -> None:
    for frontmatter, _body in parsed_messages:
        raw_target_repo = frontmatter.get("target_repo")
        if raw_target_repo is None:
            raise MissingTargetRepoError(
                Check.MISTAKE.explain("target_repoが指定されていない"),
                next_action="`--target-repo`を指定するか、各メッセージのfrontmatterへtarget_repoを記載して再投入する",
            )
        if not isinstance(raw_target_repo, str) or not raw_target_repo.strip():
            raise WebInputError(
                Check.MISTAKE.explain("メッセージfrontmatterのtarget_repoは空でない文字列で指定してください"),
                next_action="frontmatterのtarget_repoへローカルworktreeのパスかリモートURLを書いて再投入する",
            )
        try:
            resolve_repo_id_or_raise(raw_target_repo, warn_non_origin=True)
        except WebInputError as error:
            raise _target_repo_error(raw_target_repo, error) from error


_RESERVED_ADD_KEY_NEXT_ACTIONS = {
    "effect_check": "frontmatterからeffect_checkを除いて再実行する（effect_checkは廃止した効果確認の記録で、新しく書けない）",
    "state": "新規項目はinboxとして保存する。状態の変更には状態遷移コマンドを使う",
    "type": "--typeで指定する",
    "scope": "--scopeで指定する",
    "question_type": "--question-typeで指定する",
    "choices": "選択肢は--question-fileのJSONのchoicesで指定する",
    "depends_on": "--depends-onで指定する",
    "cooldown_until": "--cooldown-untilで指定する",
    "cooldown_reason": "--cooldown-untilと一緒に--cooldown-reasonで指定する",
    "cooldown_count": "指定せずに除く。見送りの回数はatkが記録する",
    "cooldown_recheck": "--recheckで指定する（回数はatkが記録する）",
    "upstream_releases": "--wait-releaseで指定する",
    "next_step_missing": "指定せずに除く。処理中から戻した時にatkが記録する",
    "owner": "保存と同時に着手するには--start-processingを指定する（所有はatkが記録する）",
    "lease": "frontmatterからleaseを除いて再実行する（旧バージョンの所有の記録で、新しく書けない）",
    "hold_record": "frontmatterからhold_recordを除いて再実行する（撤去した保留の記録で、新しく書けない）",
    "target_commit": "atkによる対象HEADの自動取得に任せる",
    "proposal_fingerprint": "atkによる原稿の指紋の記録に任せる",
    "draft_retry_fingerprint": "atkによる再投入の照合値の記録に任せる",
    "github_source": "GitHubの取り込み処理による出所の記録に任せる",
    "detailed": "計画を作る時点で詳細化したAWIの新規投入では--detailedを指定する",
    "confirm_plan": "方針を確認してから進めるAWIの投入では--confirm-planを指定する",
    "submitter_session": "atkによる投入元セッションの自動取得に任せる",
    "batch_run_ids": "朝のまとめと振り返りを結ぶ実行識別子はatkが記録する。手入力しない",
    "run_skill_run_id": "atkによるrun-skill実行識別子の自動取得に任せる",
    "plan_file": "通常新規投入では除き、移行・復元では--batchを使う",
    "queue_schedule": "通常新規投入では除き、移行・復元では--batchを使う",
    "reservation": "通常新規投入では除き、移行・復元では--batchを使う",
    "reservation_companion": "通常新規投入では除き、移行・復元では--batchを使う",
    "target_commit_history": "通常新規投入では除き、移行・復元では--batchを使う",
    "user_rating": "指定せずに除く。ユーザーが画面で付ける",
    "repair_target": "frontmatterからrepair_targetを除いて再実行する（撤去した修復UWIの記録で、新しく書けない）",
    "repair_kind": "frontmatterからrepair_kindを除いて再実行する（撤去した修復UWIの記録で、新しく書けない）",
}

_UNSAVED_ADD_KEYS = frozenset(
    {
        "question_review",
        "operation_approval_last_use",
        "adopted_components",
        "scope_alignment",
        "confirmation",
        "observation_wait",
        "created",
        "origin_session",
        "origin_locator",
        "important",
        "priority_operation",
        "priority_impact",
        "priority_evidence",
        "priority_release",
    }
)


def normalize_choices(value: object) -> tuple[str, ...] | None:
    if isinstance(value, str):
        parts: Sequence[str] = value.split(",")
    elif isinstance(value, list) and all(isinstance(part, str) for part in value):
        parts = value
    else:
        return None
    return tuple(part.strip() for part in parts if part.strip())


def _remove_matching_fields(
    frontmatter: dict[str, object],
    *,
    entry_type: str,
    question_type: str | None,
    scope: str | None,
    choices: tuple[str, ...] | None,
) -> str | None:
    body_scope = None
    fields: dict[str, str | tuple[str, ...] | None] = {"type": entry_type}
    if entry_type == WI_TYPE_UWI:
        fields.update(question_type=question_type, scope=scope, choices=choices)
    for key, expected in fields.items():
        if key not in frontmatter:
            continue
        raw = frontmatter.pop(key)
        value = normalize_choices(raw) if key == "choices" else raw.strip() if isinstance(raw, str) else None
        if key == "scope" and scope is None and isinstance(value, str) and value:
            body_scope = value
            continue
        if value is None or value != expected:
            raise WebInputError(
                Check.MISTAKE.explain(f"{entry_type.upper()}の{key}が本文frontmatterとCLIで一致しません"),
                next_action=_RESERVED_ADD_KEY_NEXT_ACTIONS["choices"]
                if key == "choices"
                else f"本文frontmatterの{key}を除くか、--{key.replace('_', '-')}と同じ値を指定する",
            )
    return body_scope


_RESERVED_FRONTMATTER_KEYS = ("target_repo", "target_branch", "source", *_RESERVED_ADD_KEY_NEXT_ACTIONS)


def normalize_cooldown_until(value: str) -> str:
    next_action = "--cooldown-untilへ空でないタイムゾーン付きISO 8601日時を指定する"
    try:
        deadline = datetime.datetime.fromisoformat(value)
    except (TypeError, ValueError) as error:
        raise WebInputError(
            Check.MISTAKE.explain("cooldown_untilはタイムゾーン付きISO 8601日時で指定してください"), next_action=next_action
        ) from error
    if deadline.tzinfo is None or deadline.utcoffset() is None:
        raise WebInputError(
            Check.MISTAKE.explain("cooldown_untilはタイムゾーン付きISO 8601日時で指定してください"), next_action=next_action
        )
    return deadline.isoformat()


def validate_priority(data: dict[str, object], entry_type: str | None, previous: Mapping[str, object] | None = None) -> None:
    key = _constants.WI_PRIORITY_KEY
    if key not in data or (previous is not None and data[key] == previous.get(key)):
        return
    if entry_type != WI_TYPE_AWI or data[key] not in _constants.WI_PRIORITIES:
        raise WebInputError(
            Check.MISTAKE.explain("priorityはAWIにhigh・normal・lowのどれかで指定してください"),
            next_action="AWIではfrontmatterにpriority: highなどを書くか、項目を省いてnormalにする。UWIではこの項目を省く",
        )


def _validate_add_entries(
    *,
    messages: list[str],
    target_repo: str | None,
    entry_type: str,
    question_type: str | None,
    choices: tuple[str, ...] | None,
    target_commit: str | None,
    scope: str | None = None,
    source: str | None = None,
    cooldown_until: str | None = None,
    cooldown_reason: str | None = None,
    agent_cli: bool = False,
    recheck: bool = False,
    wait_releases: tuple[str, ...] = (),
    detailed: bool = False,
    draft_sources: list[str] | None = None,
    now: datetime.datetime | None = None,
) -> tuple[list[tuple[dict[str, object], str]], str | None, str | None]:
    if not messages:
        raise WebInputError(
            Check.MISTAKE.explain("messagesには1件以上を指定してください"), next_action="本文を1件以上指定して再投入する"
        )
    normalized_cooldown = None
    if (cooldown_until is not None or recheck or wait_releases) and entry_type != WI_TYPE_AWI:
        raise WebInputError(
            Check.MISTAKE.explain("冷却期限はAWIでのみ指定できる"),
            next_action="--cooldown-until・--recheck・--wait-releaseを外すか--type=awiで投入する",
        )
    _waits.validate_cooldown_options(
        cooldown_until, cooldown_reason, recheck, deadline_option="--cooldown-until", releases=wait_releases
    )
    if cooldown_until is not None:
        normalized_cooldown = normalize_cooldown_until(cooldown_until)
    if target_commit is not None and re.fullmatch(r"(?:[0-9a-f]{40}|[0-9a-f]{64})", target_commit) is None:
        raise WebInputError(
            Check.MISTAKE.explain("target_commitは解決済みの40桁または64桁OIDで指定してください"),
            next_action="対象worktreeで`git rev-parse HEAD`を実行して得た完全なOIDを指定して再投入する",
        )
    normalized_target_repo: str | None = None
    if target_repo is not None:
        try:
            normalized_target_repo = resolve_repo_id_or_raise(target_repo, warn_non_origin=True)
        except WebInputError as error:
            raise _target_repo_error(target_repo, error) from error
    if entry_type != WI_TYPE_AWI and question_type not in _constants.NEW_QUESTION_TYPES:
        raise WebInputError(
            Check.MISTAKE.explain(f"UWIの回答形式が不正か未指定です: {question_type}"),
            next_action=(
                "同じ話題のUWIがなければ、`--question-file`のJSONで問いと選択肢を1問ずつ渡す（回答形式は既定でchoice）。"
                "同じ話題のUWIがあれば、`atk wi reply <UWI> --question-file <JSON>`でそこに尋ねる。"
                "報告は`--question-type=report`か`--question-type=post-approval`と`--body-file`で投入する。選択肢に無い回答は自由記入で受ける"
            ),
        )
    parsed_messages = []
    for index, message in enumerate(messages, 1):
        input_name = f"入力{index}"
        try:
            frontmatter, body = parse_entry_message(message, entry_type=entry_type)
            validate_priority(frontmatter, entry_type)
        except WebInputError as error:
            raise WebInputError(
                Check.MISTAKE.explain(f"{input_name}: {error.reason}"), next_action=error.next_action
            ) from error
        for key in _UNSAVED_ADD_KEYS:
            frontmatter.pop(key, None)
        if _constants.priority_of(frontmatter) == "normal":
            frontmatter.pop(_constants.WI_PRIORITY_KEY, None)
        body_scope = _remove_matching_fields(
            frontmatter, entry_type=entry_type, question_type=question_type, scope=scope, choices=choices
        )
        rejected_keys = [key for key in _RESERVED_ADD_KEY_NEXT_ACTIONS if key in frontmatter]
        if rejected_keys:
            raise WebInputError(
                Check.MISTAKE.explain("本文frontmatterでは指定できない予約キーです: " + "、".join(rejected_keys)),
                next_action="。".join(
                    f"frontmatterから{key}を除き、{_RESERVED_ADD_KEY_NEXT_ACTIONS[key]}" for key in rejected_keys
                ),
            )
        if agent_cli:
            warn_temporary_paths(body, target=f"{input_name}の本文", adding=True)
            _normalize_agent_source(
                frontmatter, source, draft_sources[index - 1] if draft_sources and len(messages) > 1 else None
            )
        elif item_source(frontmatter, source) in ("human", "user", "all"):
            frontmatter["source"] = ""
        warn_unfilled_placeholders(
            body, {"source": source, **frontmatter}, entry_type=entry_type, target=f"{input_name}の本文", adding=True
        )
        reject_incomplete_policy(
            {"source": source, _constants.DETAILED_KEY: detailed, **frontmatter}, body, entry_type=entry_type
        )
        if recheck or wait_releases:
            _waits.require_recheck_procedure(
                body,
                draft_sources[index - 1] if draft_sources else input_name,
                option="--recheck" if recheck else "--wait-release",
                unsaved=True,
            )
        if body_scope is not None:
            frontmatter["scope"] = body_scope
        parsed_messages.append((frontmatter, body))
    if normalized_target_repo is None:
        _verify_frontmatter_target_repos(parsed_messages)
    else:
        _verify_frontmatter_target_repos(
            [(frontmatter, body) for frontmatter, body in parsed_messages if "target_repo" in frontmatter]
        )
    if (
        entry_type == WI_TYPE_UWI
        and question_type in (_constants.QUESTION_TYPE_POST_APPROVAL, _constants.QUESTION_TYPE_REPORT)
        and choices is not None
    ):
        raise WebInputError(
            Check.MISTAKE.explain(
                "report形式は選択肢を持たない"
                if question_type == _constants.QUESTION_TYPE_REPORT
                else "post-approval形式の選択肢は固定です"
            ),
            next_action="選択肢を外して再投入する",
        )
    if entry_type == WI_TYPE_UWI:
        parsed_messages = [
            (frontmatter, thread_body(body, frontmatter, question_type=question_type, choices=choices, source=source, now=now))
            for frontmatter, body in parsed_messages
        ]
    return parsed_messages, normalized_target_repo, normalized_cooldown


_QUESTION_FILE_NEXT_ACTION = (
    "質問は`atk wi add --type=uwi --from-wi <元のWI名かnone> --question-file <JSON>`で、問い（question）、選択肢（choices）、"
    "判断に要る背景・理由・確かめる手順（body）を1つのJSONに書いて投入する"
    "（書き方は`agent-toolkit:draft-wi/references/draft-uwi.md`）"
)


def thread_body(
    body: str,
    frontmatter: Mapping[str, object],
    *,
    question_type: str | None,
    choices: tuple[str, ...] | None,
    source: str | None,
    now: datetime.datetime | None = None,
) -> str:
    metadata = dict(frontmatter)
    agent = bool(item_source(dict(frontmatter), source))
    reports = (_constants.QUESTION_TYPE_POST_APPROVAL, _constants.QUESTION_TYPE_REPORT)
    if agent and question_type in reports and not _uwi_thread.is_thread(body):
        body = _uwi.with_report_title(body, metadata=metadata)
    work_report = _uwi.is_work_report(body, question_type=question_type, metadata=metadata)
    fixed = _constants.POST_APPROVAL_CHOICES if question_type == _constants.QUESTION_TYPE_POST_APPROVAL else None
    if _uwi_thread.is_thread(body):
        thread = _uwi_thread.parse(body)
        if len(thread.posts) != 1:
            raise WebInputError(
                Check.MISTAKE.explain("新しいUWIは投稿を1件だけ持つ"), next_action="続きの投稿は保存後に`atk wi reply`で足す"
            )
        first = thread.posts[0]
        if first.reason is not None or first.verification is not None:
            raise WebInputError(
                Check.MISTAKE.explain("新しいUWIの投稿に、廃止した欄（reason・verification）がある"),
                next_action=f"投稿の標識からreasonとverificationを除く。{_uwi_thread.GROUNDS_NEXT_ACTION}",
            )
        if first.kind == _uwi_thread.KIND_REPORT:
            if question_type != _constants.QUESTION_TYPE_REPORT:
                raise WebInputError(
                    Check.MISTAKE.explain("報告の投稿は回答形式reportで保存する"),
                    next_action="--question-type=reportを指定する",
                )
            return body
        if question_type == _constants.QUESTION_TYPE_REPORT:
            raise WebInputError(Check.MISTAKE.explain("報告は問いを持たない"), next_action="--body-fileへ報告の本文を書く")
        question = _uwi_thread.QuestionInput(
            question=first.question or "",
            choices=first.choices,
            body=first.body,
        )
        checked = _uwi_thread.validate_question(question, fixed_choices=fixed)
        return thread.with_posts([_replace_question(first, checked)]).render()
    if question_type == _constants.QUESTION_TYPE_REPORT:
        return _uwi_thread.new_report_thread(body, now=now).render()
    if question_type == _constants.QUESTION_TYPE_POST_APPROVAL and work_report:
        fixed_question = _uwi_thread.QuestionInput(
            question=_uwi_thread.POST_APPROVAL_QUESTION,
            choices=tuple(_uwi_thread.Choice(label) for label in _constants.POST_APPROVAL_CHOICES),
        )
        return _uwi_thread.new_report_thread(body, question=fixed_question, now=now).render()
    if agent:
        raise WebInputError(
            Check.MISTAKE.explain("エージェントの質問は質問の入力（JSON）で投入する"), next_action=_QUESTION_FILE_NEXT_ACTION
        )
    title, rest = _uwi_thread.split_title(body)
    labels = (
        list(_constants.POST_APPROVAL_CHOICES)
        if fixed is not None
        else list(_uwi_thread.YES_NO_CHOICES)
        if question_type == _constants.QUESTION_TYPE_YES_NO
        else list(choices or ())
    )
    question = _uwi_thread.validate_question(
        _uwi_thread.QuestionInput(
            question=title,
            choices=tuple(_uwi_thread.Choice(label) for label in labels),
            body=rest,
        )
    )
    return _uwi_thread.new_question_thread(question, now=now, author=_uwi_thread.AUTHOR_USER).render()


def _replace_question(post: _uwi_thread.Post, question: _uwi_thread.QuestionInput) -> _uwi_thread.Post:
    import dataclasses

    return dataclasses.replace(post, question=question.question, choices=question.choices)
