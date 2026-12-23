"""担当の起動を契機に、利用枠の期間配分の見直しを別のプロセスで始める。  pyfltr: allow-comment"""

from __future__ import annotations

import logging
import pathlib

from agent_toolkit._agents_server import caller_credentials, steward
from agent_toolkit._common import delegated_session, inherited_venv, runtime_environment, storage_locations
lazy from agent_toolkit._atk import usage_control

ROLES = ("allocation-review", "allocation-reset-check")
PARENT_SETTINGS_ENV = "AGENT_TOOLKIT_REVIEW_PARENT_SETTINGS"
_LOG = logging.getLogger(__name__)


def enabled() -> bool:
    """要求の呼出元に、期間配分の自動見直しを起動してよいかを返す。  pyfltr: allow-comment

    保存先を隔離した呼出元（`AGENT_TOOLKIT_STORAGE_ROOT`）では、検証の要求にない自動の担当で
    実ユーザーの利用枠を使わないよう既定で無効とし、明示指定がある時だけ有効にする。
    管理サービス自身の環境は、起動時に`AGENT_TOOLKIT_`で始まる名前が除かれるため判定に使わない。
    """
    environment = runtime_environment.environment()
    if environment.get(storage_locations.STORAGE_ROOT_ENV):
        return environment.get(storage_locations.ALLOW_ISOLATED_ALLOCATION_REVIEW_ENV) == "1"
    return True


def after_start(caller: runtime_environment.CallerContext, role: str | None, root: pathlib.Path) -> None:
    """担当の起動を受け付けた後、配分の材料が変わっていれば、別のプロセスで見直す。  pyfltr: allow-comment

    見直しの成否は、起動した担当へ影響させない。
    """
    if role in {f"{name}.subagent.md" for name in ROLES} or not enabled():
        return
    try:
        if not usage_control.review_due():
            return
        # 見直しは、契機になった担当やオーケストレーターの仕事ではない。  # pyfltr: allow-comment
        environment = caller_credentials.without_agent(caller.environment)
        environment.pop(delegated_session.RERUN_CALLER, None)
        if caller.parent_settings is not None:
            environment[PARENT_SETTINGS_ENV] = caller.parent_settings
        original = environment.get("PYTHONPATH")
        environment["PYTHONPATH"] = str(root)
        inherited_venv.record_launch_value(environment, "PYTHONPATH", original)
        steward.spawn("allocation_review", str(caller.cwd), plugin_root=root, environment=environment)
    except Exception as error:  # noqa: BLE001 -- 見直しは次の起動でやり直せる
        _LOG.warning("期間配分の見直しを始められません: %s", type(error).__name__)
