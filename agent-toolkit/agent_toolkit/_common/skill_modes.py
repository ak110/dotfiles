import json
import re

from agent_toolkit._common import weekly_work

_MODES = {
    "process-wi": {"single-lane", "all-repos"},
    "review-session": {"batch", *weekly_work.DEFINITIONS},
}

ENTRY_SKILL = "atk-mode"
ENTRY_WORKS = (
    "add-awi-by-user",
    "implement",
    "process-user-comments",
    "process-wi",
    "process-loop",
    "intervene",
    "review-session",
    "export-session",
)

AUTONOMOUS_WORKS = frozenset({"process-wi", "process-loop"})
_DIALOGUE_ENTRIES = frozenset({ENTRY_SKILL, "add-awi-by-user", "implement", "process-user-comments", "intervene"})


def ends_with_report(typed: str, resolved: str) -> bool | None:
    """終わり方を変えないコマンドはNoneを返す。 pyfltr: allow-comment(判断の理由)"""
    if resolved.removeprefix("agent-toolkit:") in AUTONOMOUS_WORKS:
        return False
    return True if typed.removeprefix("agent-toolkit:") in _DIALOGUE_ENTRIES else None


PROCESS_WI = "agent-toolkit:process-wi"


ORCHESTRATOR_BOOT_PROMPT = "`agent-toolkit:process-loop`スキルを読み、その手順に従ってオーケストレーターとして動く。"
PROCESS_WI_LAUNCH_MARKER = f"スキル`agent-toolkit:{ENTRY_SKILL}`を作業`process-wi"


def entry_launch(scope: str, *, free_text: bool) -> str:
    tail = "（起動入力の`free_text`が空でなければ引数の後ろへ続ける）" if free_text else ""
    return f"スキル`agent-toolkit:{ENTRY_SKILL}`を作業`{scope}`で起動して始める{tail}。"


def entry_work(skill: str) -> str | None:
    name = skill.removeprefix("agent-toolkit:")
    return name if name in ENTRY_WORKS else None


def resolve_work(skill: str, arguments: str | None) -> tuple[str, str | None]:
    if skill.removeprefix("agent-toolkit:") != ENTRY_SKILL:
        return skill, arguments
    match = re.match(r"\s*(\S+)(?:\s+|$)", arguments or "")
    if match is None or match[1] not in ENTRY_WORKS:
        return skill, arguments
    return f"agent-toolkit:{match[1]}", (arguments or "")[match.end() :]


def qualified(skill: str) -> str:
    """修飾名へそろえる前の`atk run-skill`は無修飾の作業名を実行記録へ保存した。
    再開したホストはその起動入力どおりの`scope`で報告を保存するため、保存済みの値は書き換えずに比べる側でそろえる。
    pyfltr: allow-comment(判断の理由)
    """
    return f"agent-toolkit:{skill}" if skill in ENTRY_WORKS else skill


def canonical_scope(scope: str) -> str:
    name, separator, rest = scope.partition(" ")
    return f"{qualified(name)}{separator}{rest}"


def entry_command(host: str, arguments: str) -> str:
    return f"{'$' if host == 'codex' else '/'}{ENTRY_SKILL} {arguments}"


def split_mode(skill: str, arguments: str | None) -> tuple[str | None, str | None]:
    if not arguments:
        return None, arguments
    match = re.match(r"\s*(\S+)(?:\s+|$)", arguments)
    if match is None or match[1] not in _MODES.get(skill.removeprefix("agent-toolkit:"), set()):
        return None, arguments
    return match[1], arguments[match.end() :]


def invocation_scope(skill: str, arguments: str | None) -> str:
    skill = qualified(skill)
    mode, _ = split_mode(skill, arguments)
    return f"{skill} {mode}" if mode else skill


def accepted_scopes(skill: str, arguments: str | None) -> tuple[str, ...]:
    scope = invocation_scope(skill, arguments)
    legacy = {
        "agent-toolkit:review-session": ("agent-toolkit:session-review",),
        "agent-toolkit:review-session batch": (
            "agent-toolkit:session-review batch",
            "agent-toolkit:session-review-batch",
        ),
    }
    candidates = (scope, *legacy.get(scope, ()))
    unqualified = (
        name.removeprefix("agent-toolkit:") + separator + rest
        for candidate in candidates
        for name, separator, rest in [candidate.partition(" ")]
        if entry_work(name) is not None and name.startswith("agent-toolkit:")
    )
    return (*candidates, *unqualified)


def launched_scope(raw: str) -> str | None:
    try:
        data = json.loads(raw)
    except ValueError:
        return None
    if not isinstance(data, dict) or not isinstance(skill := data.get("skill"), str) or not skill:
        return None
    arguments = data.get("arguments")
    return invocation_scope(skill, arguments if isinstance(arguments, str) else None)
