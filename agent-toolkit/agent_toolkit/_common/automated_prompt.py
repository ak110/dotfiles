from agent_toolkit._common import message_format

ELEMENT = message_format.AUTO_INSERTED_ELEMENT
SOURCE_PROCESS_LOOP = "process-loop"
SOURCE_RUN_SKILL = "run-skill"
KIND_GOAL = "goal"
KIND_AVAILABILITY_PROBE = "availability-probe"
KIND_USAGE_LIMIT_RESUME = "usage-limit-resume"

_OPENING_TAGS = (f"<{ELEMENT}", f"<{message_format.LEGACY_AUTO_INSERTED_ELEMENT}")


def _batch_attributes(run_id: str | None) -> dict[str, str]:
    return {"batch-run": run_id} if run_id is not None else {}


def wrap(body: str, *, source: str, kind: str, batch_run_id: str | None = None) -> str:
    return message_format.auto_message(body, source=source, kind=kind, attributes=_batch_attributes(batch_run_id))


def carries_batch_run(prompt: str, run_id: str) -> bool:
    return bool(run_id) and _is_batch_prompt(prompt, run_id)


def carries_legacy_batch(prompt: str, manifest: str) -> bool:
    body, suffix, marker = prompt.removeprefix("/goal ").rpartition("\n")
    return bool(suffix) and marker == f"batch manifest: {manifest}" and _is_batch_prompt(body, None)


def _is_batch_prompt(prompt: str, run_id: str | None) -> bool:
    if not prompt.endswith(f"\n</{ELEMENT}>"):
        return False
    return any(
        prompt.startswith(
            message_format.opening_tag(ELEMENT, {"source": SOURCE_RUN_SKILL, "kind": kind, **_batch_attributes(run_id)}) + "\n"
        )
        for kind in (KIND_GOAL, KIND_USAGE_LIMIT_RESUME)
    )


def contains(prompt: str) -> bool:
    first_line = prompt.split("\n", 1)[0]
    return any(tag in first_line for tag in _OPENING_TAGS)
