from __future__ import annotations

import logging
import pathlib

from agent_toolkit._agents_server import caller_credentials, steward
from agent_toolkit._common import connection_limit, delegated_session, inherited_venv, runtime_environment, storage_locations
lazy from agent_toolkit._atk import usage_control

ROLES = ("allocation-review", "allocation-reset-check")
PARENT_SETTINGS_ENV = "AGENT_TOOLKIT_REVIEW_PARENT_SETTINGS"
_LOG = logging.getLogger(__name__)


def enabled() -> bool:
    """管理サービス自身の環境は、起動時に`AGENT_TOOLKIT_`で始まる名前が除かれるため判定に使わない。
    pyfltr: allow-comment(判断の理由)
    """
    environment = runtime_environment.environment()
    if environment.get(storage_locations.STORAGE_ROOT_ENV):
        return environment.get(storage_locations.ALLOW_ISOLATED_ALLOCATION_REVIEW_ENV) == "1"
    return True


def after_start(caller: runtime_environment.CallerContext, role: str | None, root: pathlib.Path) -> None:
    if role in {f"{name}.subagent.md" for name in ROLES} or not enabled():
        return
    if connection_limit.read(caller.environment) is not None:
        # 見直しは全部の仕事の配分を決めるため、接続を絞った会話からは始めない。 pyfltr: allow-comment(判断の理由)
        return
    try:
        if not usage_control.review_due():
            return
        environment = caller_credentials.without_agent(caller.environment)
        environment.pop(delegated_session.RERUN_CALLER, None)
        if caller.parent_settings is not None:
            environment[PARENT_SETTINGS_ENV] = caller.parent_settings
        original = environment.get("PYTHONPATH")
        environment["PYTHONPATH"] = str(root)
        inherited_venv.record_launch_value(environment, "PYTHONPATH", original)
        steward.spawn("allocation_review", str(caller.cwd), plugin_root=root, environment=environment)
    except Exception:  # noqa: BLE001 -- 見直しは次の起動でやり直せる
        _LOG.warning("期間配分の見直しを始められません", exc_info=True)
