import re

_ASYNC_WAIT_TOOLS: frozenset[str] = frozenset({"Agent", "ScheduleWakeup", "CronCreate", "Monitor"})


_TASK_NOTIFICATION_RE = re.compile(r"<task-notification>.*?</task-notification>", re.DOTALL)


_MCP_BACKGROUND_NOTICE_RE = re.compile(
    r'MCP tool "[^"\n]+" is still running after [\d.]+s\. It was moved to the background as task\s+(\S+)'
)


"""ホストの通知はテキストの先頭から始まる単独の本文として届く（Claude Codeのトランスクリプトで観測した形）。
ツールの出力本文（前景Bashの`stdout`、MCPの検索結果、委譲先の返却など）は同じ文言を任意の位置に含み得るため、先頭から
一致する場合だけを通知とし、本文の途中の一致は識別子として扱わない。 pyfltr: allow-comment(判断の理由)
"""


_TRAILING_PUNCTUATION = ".,;:!?)]}\"'"


_TOOL_USE_ID_RE = re.compile(r"<tool-use-id>([^<]+)</tool-use-id>")


_TASK_ID_RE = re.compile(r"<task-id>([^<]+)</task-id>")


_HAND_BACK_RE = re.compile(r'<agent-message from="([^"]+)">\s*\[Subagent hand-back\]')


# 現行形式は本文言を持たず`toolUseResult.resumedAgentId`を持つため、本マーカーとの一致判定は`resumedAgentId`を欠く結果
# に対する後方互換のフォールバックとしてのみ用いる。 pyfltr: allow-comment(外部制約)
_SENDMESSAGE_BG_RESUME_MARKER = "resumed from transcript in the background"


_AGENT_ASYNC_LAUNCH_STATUS = "async_launched"


_AGENT_SYNC_COMPLETION_STATUSES: frozenset[str] = frozenset({"completed", "teammate_spawned"})


_AGENT_ASYNC_LAUNCH_MARKER = "Async agent launched successfully"


_TASK_STOP_SUCCESS_PREFIX = "Successfully stopped task"


_DEBUG_TRUTHY_VALUES: frozenset[str] = frozenset({"1", "true", "yes", "on"})


_PENDING_ASYNC_WORK_CACHE: dict[tuple[object, ...], str] = {}
