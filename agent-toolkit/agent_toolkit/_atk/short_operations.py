_SHORT_COMMANDS = frozenset(
    {"agents", "config", "info", "plans", "review-audit", "review-table", "status", "wi", "wi-processing-lists"}
)
_LONG_OPERATIONS = (("agents", "logs"), ("agents", "wait"), ("wi", "process-loop", "run"), ("wi", "wait"))


def defers_all_imports(argv: list[str]) -> bool:
    """全importを使う時まで遅らせてよい、すぐ終わる操作かを返す。  pyfltr: allow-comment

    長く動く操作では、更新で配布物が置き換わった後の読み込みが新旧の混在や欠落になるため、起動時に読む。
    """
    if not argv or argv[0] not in _SHORT_COMMANDS or "--watch" in argv:
        return False
    return not any(tuple(argv[: len(operation)]) == operation for operation in _LONG_OPERATIONS)
