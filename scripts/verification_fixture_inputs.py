import pathlib

from scripts.verification_script_uses import changed_definitions

_PLUGIN = "agent-toolkit/"
_TOOLKIT = _PLUGIN + "agent_toolkit/"
_WI = _TOOLKIT + "_atk/wi/"
_ISOLATION = _TOOLKIT + "_testing/isolation.py"
_ISOLATION_TEST = _TOOLKIT + "_testing/isolation_test.py"
_ROOT_CONFTEST = "conftest.py"
_TOOLKIT_CONFTEST = _PLUGIN + _ROOT_CONFTEST
_REGISTRATIONS = ("isolated_path_value", "isolate_development_state")
_REGISTRATION_TESTS = {
    _ROOT_CONFTEST: ("pytools/isolation_test.py", "scripts/isolation_test.py"),
    _TOOLKIT_CONFTEST: (
        _ISOLATION_TEST,
        _TOOLKIT + "_testing/isolation_probe_test.py",
        _PLUGIN + "skills/conftest_test.py",
    ),
}
# CLIの子に継承する抑止も対象なので、直接importではなく実際の予約・同期を観測する試験を記す。  # pyfltr: allow-comment
_SWEEP = (
    "pytools/post_apply_logging_test.py",
    _ISOLATION_TEST,
    _TOOLKIT + "atk_agent_parser_test.py",
    _TOOLKIT + "atk_test.py",
)
_SYNC = (
    _ISOLATION_TEST,
    _TOOLKIT + "_hooks/process_wi_notifications_test.py",
    *(
        _WI + name
        for name in (
            "add_target_repo_test.py",
            "attachments_test.py",
            "background_sync_test.py",
            "effect_check_test.py",
            "mutations/content_dry_run_test.py",
            "mutations/targets_test.py",
            "submit_test.py",
        )
    ),
)


def required_fixture_tests(root: pathlib.Path, base: str, changes: set[str]) -> list[dict[str, str]]:
    registrations = {
        path
        for path in _REGISTRATION_TESTS
        if changed_definitions(root, base, changes, ((path, name) for name in _REGISTRATIONS))
    }
    isolation_changed = changed_definitions(root, base, changes, ((_ISOLATION, name) for name in _REGISTRATIONS))
    rows = [
        {"test": test, "reason": "pytest-isolation:fixture-registration"}
        for conftest, tests in _REGISTRATION_TESTS.items()
        if isolation_changed or conftest in registrations
        for test in tests
    ]
    for reason, tests, implementations in (
        (
            "automatic-sweep",
            _SWEEP,
            ((_TOOLKIT + "_atk/managed_temp/auto_sweep.py", "schedule"), (_ISOLATION, "allow_automatic_sweep")),
        ),
        (
            "background-sync",
            _SYNC,
            (
                (_WI + "background_sync.py", "schedule"),
                (_WI + "background_sync.py", "schedule_if_stale"),
                (_ISOLATION, "allow_owned_background_sync"),
            ),
        ),
    ):
        applies_to_all = isolation_changed or changed_definitions(root, base, changes, implementations)
        rows.extend(
            {"test": test, "reason": f"pytest-isolation:{reason}"}
            for test in tests
            if applies_to_all or (_TOOLKIT_CONFTEST if test.startswith(_PLUGIN) else _ROOT_CONFTEST) in registrations
        )
    return rows
