import pathlib

from agent_toolkit._atk.wi import constants, frontmatter, sync
from agent_toolkit._atk.wi.mutations.entry_edit import edit_entry_content
from agent_toolkit._atk.wi.web_input import WebInputError
from agent_toolkit._common.rejection import Check


def set_priority(
    private_notes: pathlib.Path,
    state: str,
    filename: str,
    priority: str,
    expected_content: str,
    *,
    storage: sync.Storage,
) -> bool:
    if state not in {constants.WI_STATE_INBOX, constants.WI_STATE_HOLD}:
        raise WebInputError(
            Check.MISTAKE.explain("優先度の設定はinboxかholdのAWIが対象です"),
            next_action="対象の状態を確認し、inboxまたはholdのAWIを開く",
        )
    parsed = frontmatter.parse_frontmatter(expected_content)
    if parsed is None or constants.normalized_wi_type(parsed[0].get("type")) != constants.WI_TYPE_AWI:
        raise WebInputError(Check.MISTAKE.explain("優先度の設定はAWIが対象です"), next_action="AWIを開いて優先度を選ぶ")
    metadata, body = parsed
    metadata[constants.WI_PRIORITY_KEY] = priority
    if priority == "normal":
        del metadata[constants.WI_PRIORITY_KEY]
    content = frontmatter.serialize_frontmatter(metadata, body)
    return edit_entry_content(
        private_notes,
        state=state,
        filename=filename,
        content=content,
        storage=storage,
        expected_content=expected_content,
        check_request_body=False,
        check_layout=False,
    )
