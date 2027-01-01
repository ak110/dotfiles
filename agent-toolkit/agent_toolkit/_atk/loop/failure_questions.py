import datetime
import json
import pathlib
import socket
import textwrap
from collections.abc import Callable, Mapping
from typing import Any, Literal

from agent_toolkit._atk.loop import children, failure_kinds
from agent_toolkit._atk.wi import add, add_drafts, frontmatter, layout, sync, uwi_body, uwi_scan, uwi_thread
from agent_toolkit._atk.wi.mutations import transitions
from agent_toolkit._atk.wi.web_input import WebInputError
from agent_toolkit._common import display_time, operation_approvals, payg_budget, plugin_manifest, usage_settings
from agent_toolkit._common.diagnostic_redaction import diagnostic_excerpt

_CAUSE_CHARS = 300
_RAISE_CHOICE = "上げる"
_KEEP_CHOICE = "上げない"


def _repository() -> str:
    return plugin_manifest.required_text(children.PLUGIN_ROOT, "repository")


def _action_lines(first_step: str, ctx: Mapping[str, Any]) -> str:
    raw_auth = ctx.get("auth")
    auth: Mapping[str, Any] = raw_auth if isinstance(raw_auth, Mapping) else {}
    auth_kind = auth.get("kind") or "none"
    engines = [str(item) for item in auth.get("engines") or () if item]
    target = "・".join(engines) if engines else "該当するエンジン"
    lines: list[str] = []
    if auth_kind == "all":
        lines.append(f"{target}へ再ログインしてください。それで直らなければAPIキーとアカウントの権限を確かめてください。")
    elif auth_kind == "mixed":
        lines.append(
            f"{target}へ再ログインしてください。それで直らなければAPIキーとアカウントの権限を確かめてください。"
            "認証の失敗以外の理由も残っています。"
        )
    else:
        lines.append(first_step)
    update = ctx.get("update") if isinstance(ctx.get("update"), Mapping) else None
    if update is not None:
        status = update.get("status")
        # 出力に`atk`の標識の行があると、UWIの本文として保存できない。 pyfltr: allow-comment(判断の理由)
        reason, _, output = str(update.get("reason") or "理由不明").replace("<!--", "< !--").partition("\n")
        if status == "failed":
            lines.append(f"配布物の自動更新に失敗しました（{reason}）。必要に応じて`update-dotfiles`を手動で実行してください。")
        elif status in {"no_candidate", "up_to_date"}:
            lines.append(
                f"取り込める新しい配布物の候補がありません（{reason}）。"
                "上流の修正を待っているか、必要なら`update-dotfiles`の実行とログを確認してください。"
            )
        if output:
            lines.append("\n" + textwrap.indent(output, "    ") + "\n")
    return "\n".join(lines)


def _budget_arguments(budget: Mapping[str, Any]) -> list[str]:
    return ["temporary", "set", "claude_payg_weekly_budget_usd", str(budget["amount"]), "--until", budget["until"]]


def _budget_message(host: str, proposal: str, budget: Mapping[str, Any]) -> str:
    from agent_toolkit._atk import config_approvals

    operation = config_approvals.normalize(_budget_arguments(budget))
    if operation is None:
        raise ValueError("週予算の一時指定を解析できません")
    shared = ""
    if budgets := operation.get("shared_budgets"):
        names = "、".join(f"`{key}`（{value}）" for key, value in budgets.items())
        shared = f"\n\n一時指定しているほかの週予算の期限も、同じ日時に変わります: {names}"
    question = uwi_thread.QuestionInput(
        question=f"{host}のprocess-loopを、Claudeの週予算を{budget['amount']}ドルに上げて再開しますか？",
        choices=(
            uwi_thread.Choice(
                config_approvals.ALLOW_CHOICE,
                "数分で再開します。ほかの文を書き足すと、許可とは扱わず、止まったままになります。",
            ),
            uwi_thread.Choice(config_approvals.DENY_CHOICE, "利用枠の回復を待ちます。"),
        ),
        body=(
            f"従量課金の今週の上限: {budget['limit']:g}ドル → {budget['amount']}ドル"
            f"（{display_time.format_display_iso(budget['until'])}まで）\n\n"
            f"今週の使用額: {budget['used']:.2f}ドル（実行中の作業の見込みを含む）\n\n"
            "再開に要る最小の額です。作業が続くとまた足りなくなり、次の依頼が届くことがあります。"
            f"余裕を持たせるなら、「{config_approvals.DENY_CHOICE}」と答え、設定画面の「一時指定」で{host}のClaudeの週予算を上げてください。{shared}"
        ),
    )
    request = json.dumps(config_approvals.build_request(operation), ensure_ascii=False)
    return uwi_thread.question_message(question, frontmatter={"permission_request": request, "proposal_id": proposal})


def _shared_budget_message(host: str, proposal: str, budget: Mapping[str, Any]) -> str:
    question = uwi_thread.QuestionInput(
        question=f"{host}のprocess-loopがClaudeの週予算の不足で止まっています。設定画面でアカウントの週予算を上げますか？",
        choices=(
            uwi_thread.Choice(_RAISE_CHOICE, "設定画面で上げると、数分で再開します。この回答だけでは上限は変わりません。"),
            uwi_thread.Choice(_KEEP_CHOICE, "利用枠の回復を待ちます。"),
        ),
        body=(
            f"再開に要る額: {budget['amount']}ドル以上（今の上限は{budget['limit']:g}ドル）\n\n"
            f"今週の使用額: {budget['used']:.2f}ドル（実行中の作業の見込みを含む）\n\n"
            f"同じ従量課金アカウントを使う別の端末の上限も足りないため、{host}の設定だけを変えても再開しません。"
            "要る額はこの質問を出した時のもので、作業が続くと増えるため、余裕を持たせて上げてください。\n\n"
            "再開すると、この質問は自動で閉じます。"
        ),
    )
    return uwi_thread.question_message(question, frontmatter={"proposal_id": proposal})


def open_question(
    notes: pathlib.Path,
    proposal: str,
    title: str,
    *,
    context: Mapping[str, Any] | None = None,
) -> str:
    if saved := add_drafts.registered_filename(notes, proposal):
        return saved
    host = socket.gethostname()
    if context and (budget := context.get("weekly_budget")):
        message = _shared_budget_message if budget["shared"] else _budget_message
        return _store(notes, proposal, message(host, proposal, budget))
    ctx = context or {}
    kind = failure_kinds.KINDS[ctx["kind"]]
    cause, first_step = kind.explain(str(ctx.get("cause") or "不明"))
    cause = diagnostic_excerpt(cause, collapse_whitespace=True, prefix_chars=_CAUSE_CHARS)
    question = uwi_thread.QuestionInput(
        question=f"{kind.impact}伝えたい状況はありますか？",
        choices=(
            uwi_thread.Choice("はい", "復旧後の担当が確認できるよう、秘密情報を含めずに状況を補足してください。"),
            uwi_thread.Choice("いいえ", "追加の対応は不要と伝えます。"),
        ),
        body=(
            "ログに残らない状況を知るために尋ねます。回答は不要で、自動の再試行で復旧すれば閉じます。\n\n"
            f"失敗の理由: `{cause.strip().replace('`', "'")}`\n\n最初の操作（{host}で）: {_action_lines(first_step, ctx)}"
        ),
        title=title,
    )
    return _store(notes, proposal, uwi_thread.question_message(question, frontmatter={"proposal_id": proposal}))


def _store(notes: pathlib.Path, proposal: str, message: str) -> str:
    names = add.add_entries(
        notes,
        messages=[message],
        source="process-loop",
        target_repo=_repository(),
        now=datetime.datetime.now(datetime.UTC),
        entry_type="uwi",
        question_type="choice",
    )
    name = names[0] if names else add_drafts.registered_filename(notes, proposal)
    if name is None:
        raise RuntimeError("失敗のUWIの保存先を確認できません")
    return name


def close_question(notes: pathlib.Path, proposal: str, name: str | None) -> bool:
    """ユーザーが承認か「上げる」以外を答えていた時だけ偽を返す（断った依頼を、金額を変えて聞き直さないため）。
    pyfltr: allow-comment(判断の理由)
    """
    name = name or add_drafts.registered_filename(notes, proposal)
    if name is None:
        return True
    path = layout.entry_path(notes, name)
    if not path.exists():
        return True
    text = path.read_text(encoding="utf-8")
    parsed = _parse(text, proposal, name)
    if uwi_scan.is_uwi_answered(text):
        if layout.entry_state_of(path, text) == "inbox":
            _finish_answered(notes, name, text, *parsed)
        return _approved(*parsed)
    if layout.entry_state_of(path, text) != "inbox":
        return True
    try:
        transitions.transition_entries(
            notes,
            filenames=[name],
            action="adopt",
            target_repo=_repository(),
            note="操作の失敗が続かなくなったか、新しい依頼に替わったため、確認は不要になりました。",
            now=datetime.datetime.now(datetime.UTC),
            actor_is_agent=True,
        )
    except WebInputError:
        latest = frontmatter.parse_frontmatter(layout.entry_path(notes, name).read_text(encoding="utf-8"))
        if latest is None or not uwi_scan.is_uwi_answered(frontmatter.serialize_frontmatter(*latest)):
            raise
        return close_question(notes, proposal, name)
    return True


def apply_budget(
    notes: pathlib.Path, budget: Mapping[str, Any], before_apply: Callable[[], None]
) -> Literal["applied", "declined", "outdated"] | None:
    """`declined`は「許可する」だけの回答でない時、`outdated`は依頼の後に一時指定が変わり、許可された変更と同じ変更にならない
    時に返す。 pyfltr: allow-comment(判断の理由)
    """
    from agent_toolkit._atk import config_approvals, config_resolution, config_usage_view

    name, proposal = str(budget["uwi"]), str(budget["proposal"])
    path = layout.entry_path(notes, name)
    if not path.exists() or not uwi_scan.is_uwi_answered(path.read_text(encoding="utf-8")):
        return None
    # 取り消しや訂正が別の端末にだけある間に、古い許可で課金の上限を上げない。 pyfltr: allow-comment(判断の理由)
    with sync.DEFAULT_STORAGE.mutation(notes):
        metadata, body = _parse(layout.entry_path(notes, name).read_text(encoding="utf-8"), proposal, name)
    if not _approved(metadata, body):
        close_question(notes, proposal, name)
        return "declined"
    operation = config_approvals.normalize(_budget_arguments(budget))
    request = operation_approvals.parse_request(metadata.get("permission_request"))
    if operation is None or request is None or request["tool_input"] != operation:
        return "outdated"
    key, until = operation["key"], operation["until"]
    budgets = operation.get("shared_budgets", {})

    def settle_until(values: Mapping[str, str], shared_until: str | None) -> str:
        limit = payg_budget.parse_budget(config_resolution.resolve_mutable_setting(key))
        if limit is None or limit >= budget["amount"]:
            raise _AlreadyRaised
        others = values.keys() - {key} - budgets.keys()
        if others and shared_until is not None and usage_settings.deadline(shared_until) < usage_settings.deadline(until):
            return shared_until
        return until

    before_apply()
    try:
        changed = config_usage_view.update_temporary(
            key,
            operation["value"],
            until,
            approved_budgets=config_approvals.BudgetApproval(budgets, operation.get("previous_until")),
            settle_until=settle_until,
        )
    except _AlreadyRaised:
        return None
    if changed is not None:
        print(f"一時指定の期限を{until}に変えた（元の期限: {changed[0] or 'なし'}、対象: {'、'.join(changed[1])}）", flush=True)
    return "applied"


class _AlreadyRaised(Exception):
    pass


def _parse(text: str, proposal: str, name: str) -> tuple[dict[str, Any], str]:
    parsed = frontmatter.parse_frontmatter(text)
    if not parsed or parsed[0].get("proposal_id") != proposal or parsed[0].get("type") != "uwi":
        raise ValueError(f"復旧した失敗とUWIの記録が一致しません: {name}")
    return parsed


def _finish_answered(notes: pathlib.Path, name: str, text: str, metadata: Mapping[str, Any], body: str) -> None:
    """選択肢のほかに書かれた文は、読んで扱う担当に残す。 pyfltr: allow-comment(判断の理由)"""
    from agent_toolkit._atk import config_approvals

    parts = uwi_body.approval_parts(body)
    post = uwi_thread.last_user_post(text)
    choices = (
        (config_approvals.ALLOW_CHOICE, config_approvals.DENY_CHOICE)
        if "permission_request" in metadata
        else (_RAISE_CHOICE, _KEEP_CHOICE)
    )
    if parts is None or post is None or parts.answer.strip() not in choices:
        return
    reason = "依頼を出したprocess-loopが回答を確かめ、この依頼を終えた"
    transitions.transition_entries(
        notes,
        filenames=[name],
        action="adopt",
        target_repo=_repository(),
        now=datetime.datetime.now(datetime.UTC),
        actor_is_agent=True,
        answer_dispositions=json.dumps({name: {"reason": reason, "post": post.id}}, ensure_ascii=False),
    )


def _approved(metadata: Mapping[str, Any], body: str) -> bool:
    """本文は照合用の記録でなく読みやすい文で書くため、`operation_approvals`の照合を使わず、許可した金額が問いにあることを見る。
    pyfltr: allow-comment(判断の理由)
    """
    from agent_toolkit._atk import config_approvals

    request = operation_approvals.parse_request(metadata.get("permission_request"))
    parts = uwi_body.approval_parts(body)
    if "permission_request" not in metadata:
        return parts is not None and parts.answer.strip() == _RAISE_CHOICE
    return (
        request is not None
        and parts is not None
        and parts.answer.strip() == config_approvals.ALLOW_CHOICE
        and (parts.choices or []).count(config_approvals.ALLOW_CHOICE) == 1
        and f"{request['tool_input'].get('value')}ドル" in parts.question
    )
