from __future__ import annotations

import re

from agent_toolkit._atk import secret_values
from agent_toolkit._common.message_format import SECRET_MARKER_PREFIX
from agent_toolkit._common.shell_tokens import ATK_SHELL_TOOLS
from agent_toolkit._common.write_targets import bash_write_paths
from agent_toolkit._hooks import tool_input
from agent_toolkit._hooks.notice import block_formatter
from agent_toolkit._hooks.notice_text import REDACTED_VALUE_WRITE

_block = block_formatter("redacted-value-writes")
_POWERSHELL_WRITE = re.compile(
    r"\b(?:(?:Set|Add)-Content|Out-File|Tee-Object|WriteAll(?:Text|Lines|Bytes))\b|(?<![-=])>{1,2}(?!>|&\d|\s*\$null\b)",
    re.IGNORECASE | re.ASCII,
)


def _written_texts(tool_name: str, value: dict, cwd: str) -> list[str]:
    if tool_name == "NotebookEdit":
        texts = [value.get("new_source")]
    elif tool_name in ATK_SHELL_TOOLS:
        texts = [value.get("command")]
    else:
        texts = [text for _, text in tool_input.new_content_fields(tool_name, value, cwd) or ()]
    return [text for text in texts if isinstance(text, str) and SECRET_MARKER_PREFIX in text]


def check(tool_name: str, value: dict, cwd: str) -> str | None:
    texts = _written_texts(tool_name, value, cwd)
    if not texts:
        return None
    if tool_name == "Bash" and not bash_write_paths(texts[0], cwd):
        return None
    if tool_name == "PowerShell" and _POWERSHELL_WRITE.search(texts[0]) is None:
        return None
    found = sorted(marker for marker in secret_values.collect().markers() if any(marker in text for text in texts))
    return _block(REDACTED_VALUE_WRITE, details="含まれている印: " + "、".join(found)) if found else None
