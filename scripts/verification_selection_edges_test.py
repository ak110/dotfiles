import pathlib

import pytest
import verification_targets
from agent_toolkit._testing.git_repository import init_repository, run_git

_ATK = "agent-toolkit/agent_toolkit/"
_HOOKS = _ATK + "_hooks/"


@pytest.mark.parametrize("changed", ["settings", "advisor", "delivery", "producer", "unrelated_hook", "unrelated_value"])
def test_integration_scope_follows_real_dependency_edges(tmp_path: pathlib.Path, changed: str) -> None:
    settings = _ATK + "_atk/config_settings.py"
    inventory = _ATK + "_atk/setting_key_inventory_invariant_test.py"
    stop_test = _HOOKS + "stop_test.py"
    hook = _ATK + "hook.py"
    advisor = _HOOKS + "notice_advisor.py"
    files = {
        _ATK + "__init__.py": "",
        _ATK + "_atk/__init__.py": "",
        _HOOKS + "__init__.py": "",
        settings: "MUTABLE_KEY_DEFAULTS = {}\n",
        inventory: "from agent_toolkit._atk.config_settings import MUTABLE_KEY_DEFAULTS\n",
        _HOOKS + "stop.py": 'CHECK_MODULE_NAMES = ("notice_advisor",)\ndef evaluate(payload): return payload\n',
        advisor: "def evaluate(payload): return (False, payload)\n",
        stop_test: 'from agent_toolkit._hooks import stop\ndef test_stop(): stop.evaluate("Stop")\n',
        hook: (
            "from agent_toolkit._hooks import notice\ndef _invoke_module(response):\n"
            '    message = response.get("systemMessage")\n'
            "    delivered = message\n"
            "    unrelated_value = 0\n"
            "    if isinstance(delivered, str):\n        notice.record_delivery(delivered)\n\n"
            "def unrelated(): return 0\n"
        ),
        "mentions_test.py": 'RESULT = "config_settings.py stop.evaluate notice_advisor.py"\n',
    }
    repo = init_repository(tmp_path / "repo", files=files, commit_message="基点")
    base = run_git(repo, "rev-parse", "HEAD").stdout.strip()
    source, text, expected = {
        "settings": (settings, files[settings].replace("{}", '{"sample": 1}'), {inventory}),
        "advisor": (advisor, files[advisor].replace("False", "True"), {stop_test}),
        "delivery": (
            hook,
            files[hook].replace("record_delivery(delivered)", "record_delivery(delivered.strip())"),
            {stop_test},
        ),
        "producer": (hook, files[hook].replace('get("systemMessage")', 'get("otherMessage")'), {stop_test}),
        "unrelated_hook": (hook, files[hook].replace("return 0", "return 1"), set()),
        "unrelated_value": (hook, files[hook].replace("unrelated_value = 0", "unrelated_value = 1"), set()),
    }[changed]
    (repo / source).write_text(text, encoding="utf-8")
    scope, _ = verification_targets.integration_scope(repo, base)
    query = verification_targets.consumer_tests(repo, [], base=base)
    interesting = {inventory, stop_test, "mentions_test.py"}
    assert scope.by_command("ty").get("pytest", set()) & interesting == expected
    assert {row["test"] for row in query.get("cross_contracts", ())} & interesting == expected
