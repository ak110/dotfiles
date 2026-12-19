import datetime
import re
from collections.abc import Mapping

import markdown_it

from agent_toolkit._atk import outcome
from agent_toolkit._atk.environment import is_agent_environment
from agent_toolkit._atk.wi import constants as _constants
from agent_toolkit._atk.wi import frontmatter as _frontmatter
from agent_toolkit._atk.wi import observation_record as _observation_record
from agent_toolkit._atk.wi import uwi_body as _uwi
from agent_toolkit._atk.wi import uwi_thread as _uwi_thread
from agent_toolkit._atk.wi import waits as _waits
from agent_toolkit._atk.wi.constants import REPORT_TITLE_PREFIX, WI_TYPE_AWI, WI_TYPE_UWI
from agent_toolkit._atk.wi.repo import resolve_repo_id_or_raise
from agent_toolkit._atk.wi.web_input import MissingTargetRepoError, WebInputError
from agent_toolkit._common import markdown_headings, prevention_kinds, requirement_units, skill_modes
from agent_toolkit._common.rejection import Check
from agent_toolkit._plan import review_contract as _review_contract
from agent_toolkit._plan import structure as _plan_structure

_RETROSPECTIVE_SCOPES = frozenset(
    (
        *skill_modes.accepted_scopes("agent-toolkit:review-session", None),
        *skill_modes.accepted_scopes("agent-toolkit:review-session", "batch"),
    )
)


def validate_report_body(body: str, choices: object) -> None:
    """報告（`question_type: report`）の本文が質問の形を持たないかを確かめる。

    新規保存と本文編集が共有する。  pyfltr: allow-comment
    """
    if not body.lstrip().startswith(REPORT_TITLE_PREFIX):
        raise WebInputError(
            Check.MISTAKE.explain("報告の1行目は`# 報告: `で始める"),
            next_action="本文の1行目を`# 報告: <要点>`にして保存し直す",
        )
    if choices or any(line.strip() == "## 選択肢と帰結" for line in body.splitlines()):
        raise WebInputError(
            Check.MISTAKE.explain("報告は選択肢を持たない"),
            next_action="choicesと`## 選択肢と帰結`を除き、ユーザーの判断が必要な事項は別の質問のUWIとして投入する",
        )


def _target_repo_error(value: object, error: WebInputError) -> WebInputError:
    """target_repoの解決失敗を、投入を拒否する1件の`WebInputError`へ変換する。"""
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

_CAUSE_ANALYSIS_HEADING = _plan_structure.REQUEST_H2_CAUSE
_FINDINGS_HEADING = "調査結果と判断根拠"

"""観測した欠陥を起点とする通常AWIだけが持つH2見出し。

起点が観測した欠陥かは本文から機械判定できないため、必須集合へ加えず、置いた場合の順序と非空だけを判定する。
"""


def parse_entry_message(message: str, *, entry_type: str, check_thread: bool = True) -> tuple[dict[str, object], str]:
    """先頭frontmatterと論理本文を返し、`agent-toolkit:draft-wi/SKILL.md`「通常AWIの本文」の要件のうち種別共通のものを検証する。

    `check_thread`が偽なら、スレッド形式の本文は検査せずに返す（`atk wi edit`は保存済みの形式に合わせて検査し、
    `atk wi add`向けの案内を出さないため）。
    pyfltr: allow-comment
    """
    frontmatter, body = _parse_leading_frontmatter(_frontmatter.normalize_newlines(message))
    if entry_type == WI_TYPE_AWI and body_is_effectively_empty(body):
        raise WebInputError(_EMPTY_AWI_ERROR, next_action=_EMPTY_AWI_NEXT_ACTION)
    if entry_type != WI_TYPE_AWI and _uwi_thread.is_thread(body) and not check_thread:
        return frontmatter, body
    if entry_type != WI_TYPE_AWI and _uwi_thread.is_thread(body):
        try:
            thread = _uwi_thread.parse(body)
        except _uwi_thread.ThreadFormatError as error:
            raise WebInputError(
                Check.MISTAKE.explain(f"UWIのスレッド形式を読めません: {error}"),
                next_action="質問は`--question-file`のJSONで、報告は`--body-file`の本文で指定し直す。スレッドの標識は手で書かない",
            ) from error
        del thread
    elif entry_type != WI_TYPE_AWI:
        body = _uwi.strip_unanswered_uwi_wrapper(body)
        _uwi.reject_reserved_uwi_markup(body)
        _uwi_thread.reject_reserved_markup(body, what="UWIの本文")
        if not _uwi.question_opening(body).strip():
            raise WebInputError(
                Check.MISTAKE.explain("UWIの質問の冒頭が空です"),
                next_action=("本文の1行目（最初のH2見出しより前）に質問の文を書く。投稿の区切りと回答の場所は`atk`が付ける"),
            )
    return frontmatter, body


_PLACEHOLDER = re.compile(r"\{\{(?!key:)[^{}\n]+\}\}")
_LITERAL_MARKDOWN = markdown_it.MarkdownIt("gfm-like", {"html": False, "linkify": False})


def unfilled_placeholders(body: str) -> list[tuple[int, str]]:
    normalized = markdown_headings.normalize_newlines(body)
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
    return [
        (number, match.group())
        for number, line in enumerate(lines, start=1)
        if not excluded[number - 1]
        for match in _PLACEHOLDER.finditer(requirement_units.INLINE_CODE.sub("", line))
    ]


def _applies_agent_awi_checks(frontmatter: Mapping[str, object], *, entry_type: str | None, source: str | None) -> bool:
    raw_source = frontmatter.get("source", source)
    item_source = raw_source if isinstance(raw_source, str) else source
    return entry_type == WI_TYPE_AWI and bool(item_source) and item_source != "human"


def reject_unfilled_placeholders(
    body: str,
    frontmatter: Mapping[str, object],
    *,
    entry_type: str | None,
    source: str | None,
    intake_name: str | None = None,
    target: str = "本文（frontmatterを除く）",
) -> None:
    if not _applies_agent_awi_checks(frontmatter, entry_type=entry_type, source=source):
        return
    if not (found := unfilled_placeholders(body)):
        return
    locations = "、".join(f"{number}行目の{placeholder}" for number, placeholder in found)
    raise WebInputError(
        Check.MISTAKE.explain(
            (f"{intake_name}: " if intake_name is not None else "")
            + f"{target}に未置換のプレースホルダーが残っています: {locations}"
        ),
        next_action="プレースホルダーの箇所へ本文を書き足す。引用として残すならインラインコードかコードブロックで囲む",
    )


def reject_appended_placeholders(stored: str, message: str, *, entry_type: str | None) -> None:
    metadata = (_frontmatter.parse_frontmatter(stored) or ({}, stored))[0]
    try:
        reject_unfilled_placeholders(message, metadata, entry_type=entry_type, source=None, target="追記する本文")
    except WebInputError as error:
        raise WebInputError(f"追記を拒否した: {error.reason}", next_action=error.next_action) from error


def reject_appendix_headings(message: str) -> None:
    if not (problems := _review_contract.appendix_heading_problems(message)):
        return
    names = "・".join(f"### {name}" for name in _review_contract.APPENDIX_SUBSECTIONS)
    raise WebInputError(
        Check.MISTAKE.explain(
            f"追記を拒否した: 追記の反映内容・完成条件・逐語引用の見出しが決めた名前と一致しない: {'、'.join(problems)}"
        ),
        next_action=(
            f"見出しを{names}のどれかに直す。反映内容と完成条件の項目には本文と前の追記から続く番号を付ける"
            "（`agent-toolkit:draft-wi/SKILL.md`「追記」）"
        ),
    )


def reject_observation_resume_heading(message: str) -> None:
    heading = _constants.OBSERVATION_RESUME_HEADING
    if heading not in message:
        return
    for section in _observation_record.sections(message):
        if section.heading != heading and section.heading.startswith(heading):
            raise WebInputError(
                Check.MISTAKE.explain(f"見出し「## {section.heading}」が観測の再開記録の所定の見出しと一致しない"),
                next_action=f"補足を外して見出しを`## {heading}`に直し、同じ操作で保存し直す",
            )


def reject_appended_reflection(message: str) -> None:
    now = datetime.datetime.now(datetime.UTC).timestamp()
    if not (problems := _observation_record.appended_reflection_problems(message, now)):
        return
    field = _observation_record.REFLECTION_FIELD
    raise WebInputError(
        Check.MISTAKE.explain(f"追記を拒否した: 再開記録の`{field}`の書式が誤っている: {'、'.join(problems)}"),
        next_action=(
            f"`- {field}: {_observation_record.REFLECTION_FORMAT}`の形に直して追記し直す"
            "（`agent-toolkit:delegate/roles/publication.subagent.md`「延期adoptの終了」）"
        ),
    )


def check_agent_awi_sections(
    body: str,
    frontmatter: dict[str, object],
    *,
    entry_type: str | None,
    source: str | None,
    intake_name: str | None = None,
    allow_legacy: bool = False,
    check_layout: bool = True,
) -> None:
    """エージェントが起草したAWIの本文の見出しとプレースホルダーを確かめる。

    `check_layout`が偽なら、本文の欠落の兆候（H1、必須節、空の節）だけを確かめる。
    一括取り込みとserveの本文編集は、保存済みの項目やユーザーの入力を受けるため、起草の書式
    （節の並び、引用の見出しの位置、未置換のプレースホルダー）では拒否しない。
    pyfltr: allow-comment
    """
    if not _applies_agent_awi_checks(frontmatter, entry_type=entry_type, source=source):
        return
    if check_layout:
        reject_unfilled_placeholders(body, frontmatter, entry_type=entry_type, source=source, intake_name=intake_name)
    problems = _plan_structure.awi_body_problems(body, allow_legacy=allow_legacy, check_layout=check_layout)
    if not problems:
        return
    order = "、".join(_plan_structure.REQUEST_H2_ORDER)
    required = "、".join(_plan_structure.REQUEST_H2_REQUIRED)
    if not check_layout and intake_name is not None:
        raise WebInputError(
            Check.MISTAKE.explain(f"{intake_name}: " + "。".join(problems)),
            next_action=f"元の本文と比べて欠けた部分を補い、保存し直す。新形式はH1を1つ置き、{required}へ本文を書く",
        )
    if intake_name is not None:
        raise WebInputError(
            Check.MISTAKE.explain(f"{intake_name}: " + "。".join(problems)),
            next_action=f"原稿の見出しと本文を直して再投入する。新形式はH1を1つ置き、H2は{order}の順に置く",
        )
    outcome.report_warning(
        "。".join(problems)
        + f"。`agent-toolkit:draft-wi/SKILL.md`「通常AWIの本文」が、H2を{order}の順に置くこと、"
        + f"{required}を必須とすること、"
        + "設置した節には本文を書くことを定めます。",
        next_action=(f"本文のH2を{order}の順に並べ、{required}へ本文を書く。設置した節にも本文を書く"),
    )


def warn_cause_analysis_format(
    body: str,
    *,
    original: str | None = None,
    entry_type: str = WI_TYPE_AWI,
    strict: bool = False,
    draft: str | None = None,
) -> None:
    """エージェントが保存するAWIの`## 原因分析`が、バグ単位ごとに記録の行をそろえていることを確かめる。  pyfltr: allow-comment

    記録の形は`agent-basics:bugfix`の`SKILL.md`「記録」が定め、検査は`cause_record_errors`が行う。
    UWIは`## 原因分析`の記録先ではないため対象外とする。
    既存項目の編集で`## 原因分析`節が変わらない場合（追記など）は、保存済みの旧形式の表を理由に警告しない。
    `draft`は複数の原稿を検証するときの原稿の所在で、診断の行に添えてどの原稿を直すかを示す。
    """
    if entry_type == WI_TYPE_UWI or not is_agent_environment():
        return
    sections = dict(markdown_headings.h2_section_bodies(body))
    saved_sections = dict(markdown_headings.h2_section_bodies(original)) if original is not None else None
    _warn_recurrence_record(sections, saved_sections, strict=strict, draft=draft)
    section = sections.get(_CAUSE_ANALYSIS_HEADING)
    if section is None:
        return
    content = "\n".join(section)
    saved = saved_sections.get(_CAUSE_ANALYSIS_HEADING) if saved_sections is not None else None
    if saved is not None and "\n".join(saved).strip() == content.strip():
        return
    _reject_retired_prevention_kinds(content)
    if errors := _plan_structure.cause_record_errors(content):
        labels = "・".join(f"`{label}:`" for label in _plan_structure.CAUSE_RECORD_REQUIRED_LABELS)
        _report_cause_problem(
            _cause_format_heading(draft) + "。".join(errors),
            strict=strict,
            next_action=(
                f"`## 原因分析`のバグ単位（H3が無ければ節全体、あればH3ごと）に{labels}で始まる行を置き、"
                "各行の本文を同じ行に書く。書く内容は`agent-basics:bugfix`の`SKILL.md`「記録」に従う"
            ),
        )


def _recurrence_sections(sections: dict[str, list[str]]) -> tuple[str, str, str]:
    def section(heading: str) -> str:
        return "\n".join(sections.get(heading, ()))

    findings = section(_FINDINGS_HEADING)
    records = "\n".join((section(_CAUSE_ANALYSIS_HEADING), findings))
    return section(_plan_structure.REQUEST_H2_QUOTATION), records, findings


def _warn_recurrence_record(
    sections: dict[str, list[str]], saved_sections: dict[str, list[str]] | None, *, strict: bool, draft: str | None
) -> None:
    """ユーザーの原文が反復に触れる原稿に、前回の対策が防げなかった理由の`再発:`の行があることを確かめる。

    再発の指摘を記録せずに保存すると、前回と同じ種類の対策を重ねても検出できない（2026年10月24日以降のcommit 2855件中、
    `再発:`の行を持つものは2件だった）。原因が未確定の原稿は`## 調査結果と判断根拠`に書いた行も数える。
    逐語引用と記録の節が保存済みの本文と変わらない編集（追記など）は、警告しない。 pyfltr: allow-comment
    """
    quote, records, findings = _recurrence_sections(sections)
    if saved_sections is not None and _recurrence_sections(saved_sections) == (quote, records, findings):
        return
    errors = _plan_structure.recurrence_quote_errors(records, quote) + _plan_structure.findings_recurrence_errors(findings)
    if errors:
        _report_cause_problem(
            _cause_format_heading(draft) + "。".join(errors),
            strict=strict,
            next_action=(
                "前回の対策の所在と種類を`agent-basics:bugfix/SKILL.md`「前回の対策を調べる」に従って調べ、"
                "`## 原因分析`か`## 調査結果と判断根拠`に区分の語で始まる`再発:`の行を置く"
            ),
        )


def _reject_retired_prevention_kinds(content: str) -> None:
    retired = sorted(
        {
            kind
            for line in _plan_structure.cause_record_lines(content)
            if line.label == "再発防止" and (kind := prevention_kinds.retired_kind(line.text)) is not None
        }
    )
    if retired:
        raise WebInputError(
            Check.MISTAKE.explain(
                "原因分析の`再発防止:`の行が、区分から外した語" + "・".join(f"`{kind}`" for kind in retired) + "で始まっている"
            ),
            next_action=f"採る策は変える成果物を名指してその種類の語で、採らない場合は残る区分で書き直す（{prevention_kinds.KINDS_GUIDANCE}）",
        )


def _cause_format_heading(draft: str | None) -> str:
    return f"原因分析の書式が不正です（{draft}）: " if draft else "原因分析の書式が不正です: "


def _report_cause_problem(reason: str, *, strict: bool, next_action: str) -> None:
    if strict:
        raise WebInputError(Check.MISTAKE.explain(reason), next_action=next_action)
    outcome.report_warning(reason, next_action=next_action)


def item_source(frontmatter: dict[str, object], source: str | None) -> str | None:
    value = frontmatter.get("source", source)
    return value if isinstance(value, str) else source


def _normalize_agent_source(frontmatter: dict[str, object], source: str | None, draft: str | None = None) -> None:
    if item_source(frontmatter, source) in (None, "", "human"):
        frontmatter["source"] = "agent"
        outcome.report_warning(
            "エージェント環境でsourceが未指定かhumanのため、agentとして保存する。" + (f"（{draft}）" if draft else ""),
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
                next_action="frontmatterのtarget_repoへローカルworktreeのパスかremote URLを書いて再投入する",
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
    "owner": "保存と同時に着手するには--start-processingを指定する（所有はatkが記録する）",
    "lease": "frontmatterからleaseを除いて再実行する（旧版の所有の記録で、新しく書けない）",
    "hold_record": "frontmatterからhold_recordを除いて再実行する（撤去した保留の記録で、新しく書けない）",
    "target_commit": "atkによる対象HEADの自動取得に任せる",
    "proposal_fingerprint": "atkによる原稿の指紋の記録に任せる",
    "draft_retry_fingerprint": "atkによる再投入の照合値の記録に任せる",
    "github_source": "GitHubの取り込み処理による出所の記録に任せる",
    "detailed": "計画を作る時点で詳細化したAWIの新規投入では--detailedを指定する",
    "confirm_plan": "方針を確認してから進めるAWIの投入では--confirm-planを指定する",
    "submitter_session": "atkによる投入元セッションの自動取得に任せる",
    "run_skill_run_id": "atkによるrun-skill実行識別子の自動取得に任せる",
    "plan_file": "通常新規投入では除き、移行・復元では--batchを使う",
    "queue_schedule": "通常新規投入では除き、移行・復元では--batchを使う",
    "reservation": "通常新規投入では除き、移行・復元では--batchを使う",
    "reservation_companion": "通常新規投入では除き、移行・復元では--batchを使う",
    "target_commit_history": "通常新規投入では除き、移行・復元では--batchを使う",
    "repair_target": "通常新規投入では除き、修復UWIの生成処理に任せる",
    "repair_kind": "通常新規投入では除き、修復UWIの生成処理に任せる",
}

"""通常新規投入が採用しない管理キーと、指定方法の対応。保存前に存在自体を拒否する。"""

_RETIRED_ADD_KEYS = frozenset(
    {
        "scope_alignment",
        "confirmation",
        "observation_wait",
        "created",
        "origin_session",
        "origin_locator",
        "important",
        "priority",
        "priority_operation",
        "priority_impact",
        "priority_evidence",
        "priority_release",
    }
)


def normalize_choices(value: object) -> str | None:
    if isinstance(value, str):
        parts = value.split(",")
    elif isinstance(value, list) and all(isinstance(part, str) and "," not in part for part in value):
        parts = value
    else:
        return None
    return ",".join(part.strip() for part in parts if part.strip())


def _remove_matching_fields(
    frontmatter: dict[str, object],
    body: str,
    *,
    entry_type: str,
    question_type: str | None,
    scope: str | None,
    choices: str | None,
) -> str | None:
    body_scope = None
    fields: dict[str, str | None] = {"type": entry_type}
    if entry_type == WI_TYPE_UWI:
        fields.update(question_type=question_type, scope=scope, choices=choices)
    report = entry_type == WI_TYPE_UWI and _uwi.is_report_entry(body, question_type=question_type, metadata=frontmatter)
    for key, expected in fields.items():
        if key not in frontmatter:
            continue
        raw = frontmatter.pop(key)
        value = normalize_choices(raw) if key == "choices" else raw.strip() if isinstance(raw, str) else None
        if key == "scope" and scope is None and report and value in _RETROSPECTIVE_SCOPES:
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

"""生成側が所有するキー。target_repo・target_branch・sourceだけは入力値を優先して採用する。"""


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


def validate_when_idle(data: dict[str, object], entry_type: str | None) -> None:
    key = _constants.WI_WHEN_IDLE_KEY
    if key not in data:
        return
    if entry_type != WI_TYPE_AWI or type(data[key]) is not bool:
        raise WebInputError(
            Check.MISTAKE.explain("when_idleはAWIの真偽値です"),
            next_action="AWIではfrontmatterにwhen_idle: trueまたはwhen_idle: falseを書く。UWIではこの項目を省く",
        )


def _validate_add_entries(
    *,
    messages: list[str],
    target_repo: str | None,
    entry_type: str,
    question_type: str | None,
    choices: str | None,
    target_commit: str | None,
    scope: str | None = None,
    source: str | None = None,
    cooldown_until: str | None = None,
    cooldown_reason: str | None = None,
    agent_cli: bool = False,
    recheck: bool = False,
    draft_sources: list[str] | None = None,
    now: datetime.datetime | None = None,
) -> tuple[list[tuple[dict[str, object], str]], str | None, str | None]:
    if not messages:
        raise WebInputError(
            Check.MISTAKE.explain("messagesには1件以上を指定してください"), next_action="本文を1件以上指定して再投入する"
        )
    normalized_cooldown = None
    if (cooldown_until is not None or recheck) and entry_type != WI_TYPE_AWI:
        raise WebInputError(
            Check.MISTAKE.explain("冷却期限はAWIでのみ指定できる"),
            next_action="--cooldown-until・--recheckを外すか--type=awiで投入する",
        )
    _waits.validate_cooldown_options(cooldown_until, cooldown_reason, recheck, deadline_option="--cooldown-until")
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
                "問いごとに個別のUWIとし、`--question-file`のJSONで問いと選択肢を渡す（回答形式は既定でchoice）。"
                "報告は`--question-type=report`か`--question-type=post-approval`と`--body-file`で投入する。選択肢に無い回答は自由記入で受ける"
            ),
        )
    parsed_messages = []
    for index, message in enumerate(messages, 1):
        input_name = f"入力{index}"
        try:
            frontmatter, body = parse_entry_message(message, entry_type=entry_type)
            validate_when_idle(frontmatter, entry_type)
            if entry_type == WI_TYPE_AWI:
                reject_observation_resume_heading(body)
        except WebInputError as error:
            raise WebInputError(
                Check.MISTAKE.explain(f"{input_name}: {error.reason}"), next_action=error.next_action
            ) from error
        for key in _RETIRED_ADD_KEYS:
            frontmatter.pop(key, None)
        body_scope = _remove_matching_fields(
            frontmatter, body, entry_type=entry_type, question_type=question_type, scope=scope, choices=choices
        )
        rejected_keys = [key for key in _RESERVED_ADD_KEY_NEXT_ACTIONS if key in frontmatter]
        if rejected_keys:
            raise WebInputError(
                Check.MISTAKE.explain("本文frontmatterでは指定できない予約キーです: " + "、".join(rejected_keys)),
                next_action="。".join(
                    f"frontmatterから{key}を除き、{_RESERVED_ADD_KEY_NEXT_ACTIONS[key]}" for key in rejected_keys
                ),
            )
        if entry_type == WI_TYPE_UWI and question_type == _constants.QUESTION_TYPE_REPORT:
            validate_report_body(body, choices)
        if agent_cli:
            _normalize_agent_source(
                frontmatter, source, draft_sources[index - 1] if draft_sources and len(messages) > 1 else None
            )
        check_agent_awi_sections(
            body,
            frontmatter,
            entry_type=entry_type,
            source=source,
            intake_name=input_name,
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
    "質問は`atk wi add --type=uwi --question-file <JSON>`で、問い（question）、選択肢（choices）、"
    "尋ねる理由（reason）、確かめ方（verification）、背景（body）を1つのJSONに書いて投入する"
    "（書き方はagent-toolkit:draft-uwi）"
)


def thread_body(
    body: str,
    frontmatter: Mapping[str, object],
    *,
    question_type: str | None,
    choices: str | None,
    source: str | None,
    now: datetime.datetime | None = None,
) -> str:
    """UWIの本文をスレッド形式の本文にし、1件目の投稿を検査する。

    質問の入力（`--question-file`）から作った本文はそのまま検査する。
    報告と事後承認の報告は`# 報告:`の本文から、`source`のないユーザー自身の質問は本文と選択肢から1件目の投稿を作る。
    `source`のある質問は、尋ねる理由と確かめ方を入力の欄で受けるため、質問の入力でだけ受け付ける。
    pyfltr: allow-comment
    """
    metadata = dict(frontmatter)
    agent = bool(item_source(dict(frontmatter), source))
    work_report = _uwi.is_work_report(body, question_type=question_type, metadata=metadata)
    fixed = _constants.POST_APPROVAL_CHOICES if question_type == _constants.QUESTION_TYPE_POST_APPROVAL else None
    if _uwi_thread.is_thread(body):
        thread = _uwi_thread.parse(body)
        if len(thread.posts) != 1:
            raise WebInputError(
                Check.MISTAKE.explain("新しいUWIは投稿を1件だけ持つ"), next_action="続きの投稿は保存後に`atk wi reply`で足す"
            )
        first = thread.posts[0]
        if first.kind == _uwi_thread.KIND_REPORT:
            if question_type != _constants.QUESTION_TYPE_REPORT:
                raise WebInputError(
                    Check.MISTAKE.explain("報告の投稿は回答形式reportで保存する"),
                    next_action="--question-type=reportを指定する",
                )
            return body
        if question_type == _constants.QUESTION_TYPE_REPORT:
            raise WebInputError(
                Check.MISTAKE.explain("報告は問いを持たない"), next_action="--body-fileへ`# 報告: <要点>`で始まる本文を書く"
            )
        question = _uwi_thread.QuestionInput(
            question=first.question or "",
            choices=first.choices,
            reason=first.reason,
            verification=first.verification,
            body=first.body,
        )
        checked = _uwi_thread.validate_question(question, require_grounds=agent and not work_report, fixed_choices=fixed)
        return thread.with_posts([_replace_question(first, checked)]).render()
    if question_type == _constants.QUESTION_TYPE_REPORT:
        return _uwi_thread.new_report_thread(body, now=now).render()
    if question_type == _constants.QUESTION_TYPE_POST_APPROVAL and work_report:
        fixed_question = _uwi_thread.QuestionInput(
            question=_uwi_thread.POST_APPROVAL_QUESTION,
            choices=tuple(_uwi_thread.Choice(label) for label in _constants.POST_APPROVAL_CHOICES),
            reason=None,
            verification=None,
        )
        return _uwi_thread.new_report_thread(body, question=fixed_question, now=now).render()
    if agent:
        raise WebInputError(
            Check.MISTAKE.explain("エージェントの質問は質問の入力（JSON）で投入する"), next_action=_QUESTION_FILE_NEXT_ACTION
        )
    title, rest = _split_title(body)
    labels = (
        list(_constants.POST_APPROVAL_CHOICES)
        if fixed is not None
        else list(_uwi_thread.YES_NO_CHOICES)
        if question_type == _constants.QUESTION_TYPE_YES_NO
        else [part.strip() for part in (choices or "").split(",") if part.strip()]
    )
    question = _uwi_thread.validate_question(
        _uwi_thread.QuestionInput(
            question=title,
            choices=tuple(_uwi_thread.Choice(label) for label in labels),
            reason=None,
            verification=None,
            body=rest,
        ),
        require_grounds=False,
    )
    return _uwi_thread.new_question_thread(question, now=now, author=_uwi_thread.AUTHOR_USER).render()


def _replace_question(post: _uwi_thread.Post, question: _uwi_thread.QuestionInput) -> _uwi_thread.Post:
    import dataclasses

    return dataclasses.replace(post, question=question.question, choices=question.choices)


_TITLE_LIMIT = 200


def _split_title(body: str) -> tuple[str, str]:
    """ユーザーが書いた質問の本文から、表題（最初のH1か最初の行）と残りの本文を分ける。  pyfltr: allow-comment"""
    lines = body.strip("\n").split("\n")
    first = lines[0].strip() if lines else ""
    title = first.removeprefix("# ").strip() if first.startswith("# ") else first
    rest = "\n".join(lines[1:]).strip("\n")
    if len(title) <= _TITLE_LIMIT:
        return title, rest
    # 表題に収まらない1行目は、入力を失わないよう全文を本文の先頭に残す。  pyfltr: allow-comment
    return title[: _TITLE_LIMIT - 1] + "…", (title + "\n\n" + rest).strip("\n")
