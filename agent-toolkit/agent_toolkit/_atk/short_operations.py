_SHORT_COMMANDS = frozenset({"info", "plans", "review-audit", "review-table", "status", "wi-processing-lists"})
_CONFIRMED_OPERATIONS = frozenset({"adopt", "hold", "reject", "return-to-inbox", "rm", "start-processing", "unhold"})
_SHORT_OPERATIONS = {
    ("agents",): frozenset({"list", "notify", "show", "start-status", "start-submit"}),
    ("config",): frozenset(
        {
            "add",
            "allocation",
            "approval-request",
            "get",
            "list",
            "remove",
            "repos",
            "show",
            "snapshot",
            "temporary",
            "usage",
        }
    ),
    ("wi",): _CONFIRMED_OPERATIONS
    | {
        "add",
        "attach",
        "attachments",
        "check-alerts",
        "commit",
        "detach",
        "edit",
        "grep",
        "list",
        "pull",
        "reconcile-remote",
        "record-observation",
        "reply",
        "set-dependencies",
        "show",
        "verify-merge",
    },
    ("wi", "process-loop"): frozenset(
        {
            "candidates",
            "handoff",
            "judgment",
            "logs",
            "periodic-done",
            "snapshot",
            "status",
            "stop",
        }
    ),
}
_WITHOUT_EDITOR = {
    "add": ("--body-file", "--question-file"),
    "edit": ("--body-file", "--cooldown-until", "--recheck"),
}


def defers_all_imports(argv: list[str]) -> bool:
    """全importを使う時まで遅らせてよい、すぐ終わる操作かを返す。  pyfltr: allow-comment

    人の入力か、ほかのプロセスの完了を待つ操作では、待つ間に配布物が置き換わると、後の読み込みが新旧の混在や欠落になる。
    `httpx`は全importの遅延の下で初期化に失敗するため、使う操作（`wi glatasks`）も登録しない。
    足し忘れても遅くなるだけで済むよう、待たないと確かめた操作だけを登録する。
    """
    if not argv:
        return False
    if argv[0] in _SHORT_COMMANDS:
        return True
    group = ("wi", "process-loop") if argv[:2] == ["wi", "process-loop"] else (argv[0],)
    if group not in _SHORT_OPERATIONS:
        return False
    arguments = argv[len(group) :]
    if not arguments or arguments[0] in ("-h", "--help"):
        return True
    operation = arguments[0]
    if operation not in _SHORT_OPERATIONS[group]:
        return False
    return "-h" in arguments or "--help" in arguments or not _waits_for_input(group, operation, arguments[1:])


def _waits_for_input(group: tuple[str, ...], operation: str, options: list[str]) -> bool:
    names = [option.partition("=")[0] for option in options if option.startswith("--") and option != "--"]
    if group == ("agents",):
        return any("--watch".startswith(name) for name in names)
    if group != ("wi",):
        return False
    if operation in _WITHOUT_EDITOR:
        return not any(name in _WITHOUT_EDITOR[operation] for name in names)
    return operation in _CONFIRMED_OPERATIONS and "--yes" not in names and any("--all".startswith(name) for name in names)
