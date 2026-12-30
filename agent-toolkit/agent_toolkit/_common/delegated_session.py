"""Function hooksのモジュールはPythonの関数を呼べないため、`agent-toolkit/hooks/register.ts`の`isDelegated`が同じ条件を持つ。
条件を変える場合は両方を変える。 pyfltr: allow-comment(連動先)
"""

import os
import pathlib
import re
from collections.abc import Mapping

from agent_toolkit._common import runtime_environment, wi_layout
from agent_toolkit._common.message_format import AUTO_INSERTED_ELEMENT, opening_tag

WI_SOURCE_ENV = "AGENT_TOOLKIT_WI_SOURCE"

RERUN_CALLER = "AGENT_TOOLKIT_ORCHESTRATOR_RERUN_CALLER"


DELEGATED_SESSION_ENV = "AGENT_TOOLKIT_DELEGATED_SESSION"

OWNER_SESSION_ENV = "AGENT_TOOLKIT_OWNER_SESSION"

LAUNCH_KIND_ENV = "AGENT_TOOLKIT_DELEGATED_LAUNCH_KIND"

PLUGIN_ROOT_ENV = "AGENT_TOOLKIT_DELEGATED_PLUGIN_ROOT"

CALLER_PLUGIN_ROOT_ENV = "AGENT_TOOLKIT_CALLER_PLUGIN_ROOT"

RECORD_NAME = "work-contract.md"
STARTUP_REQUEST_NAME = "startup-request.md"

FINAL_RESPONSE_NOTICE = (
    "agents_serverの委譲元が受け取るのは最後の応答の本文だけである。"
    "完了報告を書いた後に作業を続けた場合は、最後の応答へ完了報告の全文を書き直せ（前の応答を参照して省かない）。"
)
"""agents_serverは最後のターンの最終応答だけを委譲元へ返すため、続けた後の追記だけでは先の完了報告が失われる。
pyfltr: allow-comment(判断の理由)
"""

LIGHTWEIGHT_LAUNCH_KINDS = frozenset({"explore", "shell", "write"})
"""定義元は`_agents_server/launch_prompts.py`の`LIGHTWEIGHT_LAUNCH_KINDS`である。
層の順序で`_common`からインポートできないためコピーを置き、一致は`_agents_server/launch_prompts_test.py`が確かめる。
pyfltr: allow-comment(連動先)
"""


def is_delegated(environ: Mapping[str, str]) -> bool:
    """Codexバックエンドの委譲先は`AGENT_TOOLKIT_DELEGATED_SESSION`を持たないため、`AGENT_TOOLKIT_OWNER_SESSION`も入
    力とする。 pyfltr: allow-comment(判断の理由)
    """
    return environ.get(DELEGATED_SESSION_ENV) == "1" or bool(environ.get(OWNER_SESSION_ENV))


def is_lightweight_delegated(environ: Mapping[str, str]) -> bool:
    return environ.get(LAUNCH_KIND_ENV) in LIGHTWEIGHT_LAUNCH_KINDS


def owner_session_id(environ: Mapping[str, str]) -> str | None:
    return environ.get(OWNER_SESSION_ENV) or None


def is_claude_shell(environ: Mapping[str, str]) -> bool:
    return "CLAUDECODE" in environ and not any(environ.get(name) for name in CURRENT_CONVERSATION_ENVS[1:])


CURRENT_CONVERSATION_ENVS = ("CLAUDE_CODE_SESSION_ID", "CODEX_THREAD_ID", "ANTIGRAVITY_CONVERSATION_ID")
"""CodexとAntigravityはシェルに会話IDを渡すが、CLIが直接起動するMCPサーバーには渡さない。
pyfltr: allow-comment(外部制約)
"""


def current_conversation_session_id(environ: Mapping[str, str]) -> str | None:
    for name in CURRENT_CONVERSATION_ENVS:
        value = environ.get(name)
        if value:
            return value
    return None


PROCESS_ROOT_SESSION_PREFIX = "mcp-"


def resolve_owner_session_id() -> str | None:
    return owner_session_id(os.environ) or current_conversation_session_id(os.environ)


def resolve_conversation_session_id() -> str | None:
    session_id = resolve_owner_session_id()
    if session_id is None or session_id.startswith(PROCESS_ROOT_SESSION_PREFIX):
        return None
    return session_id


HANDOFF_PATH_ENV = "AGENT_TOOLKIT_HANDOFF_PATH"


def handoff_path(environ: Mapping[str, str]) -> str | None:
    value = environ.get(HANDOFF_PATH_ENV, "")
    return value if value and pathlib.Path(value).is_absolute() else None


def prompt_handoff_path(prompt: str) -> str | None:
    return parse_prompt_handoff_path(prompt)[1]


def parse_prompt_handoff_path(prompt: str) -> tuple[bool, str | None]:
    # `re.MULTILINE`の`$`はLFの直前だけに一致するため、CRLFの本文では行末のCRを消費してから`$`へ届かせる。
    # pyfltr: allow-comment(外部制約)
    match = re.search(r"^引き継ぎ記録先[:：]([^\r\n]*)\r?$", prompt, re.MULTILINE)
    if match is None:
        return False, None
    value = re.sub(r"[（(](?:新規|継続)[）)]\s*$", "", match[1]).strip()
    return True, handoff_path({HANDOFF_PATH_ENV: value})


def handoff_environment(prompt: str) -> dict[str, str]:
    path = prompt_handoff_path(prompt)
    return {HANDOFF_PATH_ENV: path} if path else {}


SLOT_PRIORITY_ENV = "AGENT_TOOLKIT_SLOT_PRIORITY"

_CI_FIX_ROLE = re.compile(r"^担当種別[:：][ \t]*CI修正担当[ \t]*\r?$", re.MULTILINE)
_EXEC_TASK = re.compile(r"^役割[:：][^\r\n]*[（(]exec[）)][ \t]*\r?$", re.MULTILINE)


def launch_environment(prompt: str) -> dict[str, str]:
    environment = handoff_environment(prompt)
    if work := runtime_environment.environment().get(WI_SOURCE_ENV):
        environment[WI_SOURCE_ENV] = work
    if _EXEC_TASK.search(prompt) and _CI_FIX_ROLE.search(prompt):
        environment[SLOT_PRIORITY_ENV] = "1"
    environment.update(provisional_exclusion_environment(prompt))
    return environment


EVALUATION_SUBJECT_ENV = "AGENT_TOOLKIT_EVALUATION_SUBJECT"
"""委譲先の印は委譲先向けの通知を変えるため流用しない。 pyfltr: allow-comment(判断の理由)"""


def is_evaluation_subject(environ: Mapping[str, str]) -> bool:
    return environ.get(EVALUATION_SUBJECT_ENV) == "1"


PROVISIONAL_EXCLUDE_ENV = "AGENT_TOOLKIT_PROVISIONAL_EXCLUDE"
"""案を見せずに影響を洗い出す担当へ、検討中のAWIの方式を届けないために使う。 pyfltr: allow-comment(判断の理由)"""

_PROVISIONAL_EXCLUDE_LINE = re.compile(r"^先行適用から除くWI[:：][ \t]*([^\r\n]*?)[ \t]*\r?$", re.MULTILINE)


def provisional_exclusion_environment(prompt: str) -> dict[str, str]:
    match = _PROVISIONAL_EXCLUDE_LINE.search(prompt)
    if match is None:
        return {}
    names = [pathlib.PurePosixPath(token).name for token in re.split(r"[\s,、]+", match[1]) if token]
    if not names or not all(wi_layout.DATED_NAME.fullmatch(name) for name in names):
        return {}
    return {PROVISIONAL_EXCLUDE_ENV: " ".join(names)}


def provisional_exclusions(environ: Mapping[str, str]) -> frozenset[str]:
    return frozenset(environ.get(PROVISIONAL_EXCLUDE_ENV, "").split())


def slot_priority(environ: Mapping[str, str]) -> bool:
    return environ.get(SLOT_PRIORITY_ENV) == "1"


WHOLE_CONTRACT_KIND = "work-contract-reference"

WHOLE_CONTRACT_LINE_PREFIX = "全体作業契約: "
WHOLE_CONTRACT_DIGEST_PREFIX = "本文識別子: "
OWN_CONTRACT_KIND = "own-work-contract"
OWN_REQUEST_LINE_PREFIX = "自身の起動依頼: "
_LEGACY_CONTRACT_LINE_PREFIX = "自身の作業契約: "


def prompt_own_request_path(prompt: str, root: pathlib.Path) -> pathlib.Path | None:
    _, notice = split_own_contract_notice(prompt)
    if not notice:
        return None
    _, _, remainder = notice.partition("\n")
    line = remainder.partition("\n")[0]
    for prefix, name in ((OWN_REQUEST_LINE_PREFIX, STARTUP_REQUEST_NAME), (_LEGACY_CONTRACT_LINE_PREFIX, RECORD_NAME)):
        path = pathlib.Path(line.removeprefix(prefix))
        if line.startswith(prefix) and path.name == name and path.parent.name.startswith("work-contract-"):
            break
    else:
        return None
    try:
        if path.parent.parent != root or path.resolve() != root.resolve() / path.parent.name / path.name:
            return None
    except OSError, RuntimeError:
        return None
    return path.with_name(STARTUP_REQUEST_NAME)


def split_own_contract_notice(prompt: str) -> tuple[str, str]:
    opening = opening_tag(AUTO_INSERTED_ELEMENT, {"source": "agents-server", "kind": OWN_CONTRACT_KIND})
    original, separator, notice = prompt.rpartition("\n\n" + opening + "\n")
    closing = f"</{AUTO_INSERTED_ELEMENT}>"
    if separator and notice.endswith(closing) and closing not in notice.removesuffix(closing):
        return original, opening + "\n" + notice
    return prompt, ""


def _whole_contract_reference_lines(prompt: str) -> list[str]:
    opening = opening_tag(AUTO_INSERTED_ELEMENT, {"source": "agents-server", "kind": WHOLE_CONTRACT_KIND})
    _prefix, separator, reference = prompt.rpartition(opening)
    if not separator:
        return []
    body, closing, _suffix = reference.partition(f"</{AUTO_INSERTED_ELEMENT}>")
    return body.lstrip("\n").splitlines() if closing else []


def prompt_whole_contract_path(prompt: str) -> pathlib.Path | None:
    """依頼本文が同じ語を含んでも取り違えないよう、サーバーが付けた要素の内側だけを読む。
    pyfltr: allow-comment(判断の理由)
    """
    lines = _whole_contract_reference_lines(prompt)
    if not lines or not lines[0].startswith(WHOLE_CONTRACT_LINE_PREFIX):
        return None
    path = pathlib.Path(lines[0].removeprefix(WHOLE_CONTRACT_LINE_PREFIX).strip())
    return path if path.is_absolute() else None
