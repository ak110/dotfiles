import pathlib
import typing

from agent_toolkit._atk.wi import branches, constants, frontmatter, repo, sync
from agent_toolkit._atk.wi.mutations.entry_edit import edit_entry_content
from agent_toolkit._atk.wi.web_input import WebInputError
from agent_toolkit._common.rejection import Check


class Changes(typing.TypedDict, total=False):
    target_repo: str
    priority: str
    confirm_plan: bool


def change(
    private_notes: pathlib.Path,
    state: str,
    filename: str,
    changes: Changes,
    expected_content: str,
    *,
    storage: sync.Storage,
) -> bool:
    if state not in {constants.WI_STATE_INBOX, constants.WI_STATE_HOLD}:
        raise WebInputError(
            Check.MISTAKE.explain("target_repo・priority・confirm_planの変更はinboxかholdのAWIが対象です"),
            next_action="対象の状態を確認し、inboxまたはholdのAWIを開く",
        )
    parsed = frontmatter.parse_frontmatter(expected_content)
    if parsed is None or constants.normalized_wi_type(parsed[0].get("type")) != constants.WI_TYPE_AWI:
        raise WebInputError(
            Check.MISTAKE.explain("target_repo・priority・confirm_planの変更はAWIが対象です"),
            next_action="AWIを開いて変更する",
        )
    metadata, body = parsed
    if "target_repo" in changes:
        metadata["target_repo"] = repo.resolve_repo_id_or_raise(changes["target_repo"])
        for key in (branches.KEY, "target_commit"):
            metadata.pop(key, None)
    if "priority" in changes:
        metadata[constants.WI_PRIORITY_KEY] = changes["priority"]
        if changes["priority"] == "normal":
            del metadata[constants.WI_PRIORITY_KEY]
    if "confirm_plan" in changes:
        metadata[constants.CONFIRM_PLAN_KEY] = True
        if not changes["confirm_plan"]:
            del metadata[constants.CONFIRM_PLAN_KEY]
    return edit_entry_content(
        private_notes,
        state=state,
        filename=filename,
        content=frontmatter.serialize_frontmatter(metadata, body),
        storage=storage,
        expected_content=expected_content,
        check_request_body=False,
        draft=None,
    )
