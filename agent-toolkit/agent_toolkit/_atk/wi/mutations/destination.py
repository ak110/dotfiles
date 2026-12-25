import pathlib

from agent_toolkit._atk.wi import branches, constants, frontmatter, repo, sync
from agent_toolkit._atk.wi.mutations.entry_edit import edit_entry_content
from agent_toolkit._atk.wi.web_input import WebInputError
from agent_toolkit._common.rejection import Check


def set_destination(
    private_notes: pathlib.Path,
    state: str,
    filename: str,
    target_repo: str,
    expected_content: str,
    *,
    storage: sync.Storage,
) -> bool:
    if state not in {constants.WI_STATE_INBOX, constants.WI_STATE_HOLD}:
        raise WebInputError(
            Check.MISTAKE.explain("対象リポジトリの変更はinboxかholdのAWIが対象です"),
            next_action="対象の状態を確認し、inboxまたはholdのAWIを開く",
        )
    parsed = frontmatter.parse_frontmatter(expected_content)
    if parsed is None or constants.normalized_wi_type(parsed[0].get("type")) != constants.WI_TYPE_AWI:
        raise WebInputError(
            Check.MISTAKE.explain("対象リポジトリの変更はAWIが対象です"), next_action="AWIを開いて対象リポジトリを選ぶ"
        )
    metadata, body = parsed
    metadata["target_repo"] = repo.resolve_repo_id_or_raise(target_repo)
    for key in (branches.KEY, "target_commit"):
        metadata.pop(key, None)
    return edit_entry_content(
        private_notes,
        state=state,
        filename=filename,
        content=frontmatter.serialize_frontmatter(metadata, body),
        storage=storage,
        expected_content=expected_content,
        check_request_body=False,
    )
