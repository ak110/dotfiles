from typing import Any

AGENT_AWI_SECTIONS = "## 反映内容と反映先\n対象と反映先"

AGENT_AWI_BODY = f"# 要求の題名\n\n本文\n\n{AGENT_AWI_SECTIONS}"


__all__ = ["AGENT_AWI_BODY", "AGENT_AWI_SECTIONS"]


def question_json(
    question: str = "どの案を選びますか？",
    choices: tuple[str, ...] = ("A", "B"),
    *,
    reason: str | None = "どちらも仕様を満たし、作業しやすい順は試験で決まらない。",
    verification: str | None = "不要（選好を尋ねる問いで、環境の状態を確かめずに答えられる）",
    body: str = "",
    **extra: Any,
) -> str:
    """`atk wi add --question-file`へ渡す質問の入力（JSON）を返す。  pyfltr: allow-comment"""
    import json

    data: dict[str, object] = {
        "question": question,
        "choices": [{"label": label, "description": f"{label}を選ぶ。"} for label in choices],
        "body": body,
        **extra,
    }
    if reason is not None:
        data["reason"] = reason
    if verification is not None:
        data["verification"] = verification
    return json.dumps(data, ensure_ascii=False)


def question_message(question: str = "どの案を選びますか？", choices: tuple[str, ...] = ("A", "B"), **extra: Any) -> str:
    """`add_entries`へ渡す質問のUWIの本文（スレッド形式）を返す。  pyfltr: allow-comment"""
    from agent_toolkit._atk.wi import uwi_thread

    frontmatter = extra.pop("frontmatter", None)
    parsed, more, _type = uwi_thread.question_input_from_json(question_json(question, choices, **extra))
    del more
    return uwi_thread.question_message(parsed, frontmatter=frontmatter)
