from typing import Any

AGENT_AWI_SECTIONS = "## 反映内容と反映先\n対象と反映先"

AGENT_AWI_BODY = f"# 要求の題名\n\n本文\n\n{AGENT_AWI_SECTIONS}"


__all__ = ["AGENT_AWI_BODY", "AGENT_AWI_SECTIONS"]


def question_json(
    question: str = "どの案を選びますか？",
    choices: tuple[str, ...] = ("A", "B"),
    *,
    body: str = "",
    **extra: Any,
) -> str:
    import json

    data: dict[str, object] = {
        "question": question,
        "choices": [{"label": label, "description": f"{label}を選ぶ。"} for label in choices],
        "body": body,
        **extra,
    }
    return json.dumps(data, ensure_ascii=False)


def question_message(question: str = "どの案を選びますか？", choices: tuple[str, ...] = ("A", "B"), **extra: Any) -> str:
    from agent_toolkit._atk.wi import uwi_thread

    frontmatter = extra.pop("frontmatter", None)
    parsed, more, _type = uwi_thread.question_input_from_json(question_json(question, choices, **extra))
    del more
    return uwi_thread.question_message(parsed, frontmatter=frontmatter)
