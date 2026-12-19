import pathlib

from agent_toolkit._atk.wi import constants, frontmatter, sync
from agent_toolkit._atk.wi.mutations.entry_edit import edit_entry_content
from agent_toolkit._atk.wi.web_input import WebInputError
from agent_toolkit._common.rejection import Check


def set_when_idle(
    private_notes: pathlib.Path,
    state: str,
    filename: str,
    enabled: bool,
    expected_content: str,
    *,
    storage: sync.Storage,
) -> bool:
    if state not in {constants.WI_STATE_INBOX, constants.WI_STATE_HOLD}:
        raise WebInputError(
            Check.MISTAKE.explain("後回しの設定はinboxかholdのAWIが対象です"),
            next_action="対象の状態を確認し、inboxまたはholdのAWIを開く",
        )
    parsed = frontmatter.parse_frontmatter(expected_content)
    if parsed is None or constants.normalized_wi_type(parsed[0].get("type")) != constants.WI_TYPE_AWI:
        raise WebInputError(Check.MISTAKE.explain("後回しの設定はAWIが対象です"), next_action="AWIを開いて後回しを設定する")
    metadata, body = parsed
    if enabled:
        metadata[constants.WI_WHEN_IDLE_KEY] = True
    else:
        metadata.pop(constants.WI_WHEN_IDLE_KEY, None)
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
