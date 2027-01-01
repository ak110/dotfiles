from __future__ import annotations

import contextlib
import os
import pathlib
import shutil
from collections.abc import Callable
from typing import Any, Literal, cast

from agent_toolkit._agents_server import child_environment, claude_settings, claude_skills, clone_trust
from agent_toolkit._agents_server import plugin_root as plugin_roots
from agent_toolkit._agents_server.launch_prompts import (
    LIGHTWEIGHT_LAUNCH_KINDS,
    auto_resume_notice,
    cli_runtime_instructions,
    launch_prompt,
    python_runtime_instructions,
)
from agent_toolkit._agents_server.state import LaunchKind
from agent_toolkit._common import claude_connection as connection_settings
from agent_toolkit._common import delegated_session as _delegated_session
from agent_toolkit._common import plugin_environment, runtime_environment, startup_features, task_documents

_ENV_EMIT_SESSION_STATE_EVENTS = "CLAUDE_CODE_EMIT_SESSION_STATE_EVENTS"
_ENV_PROMPT_CACHE_TTL = "CLAUDE_CODE_PROMPT_CACHE_TTL"
_ENV_THREAD_POOL_SIZE = "UV_THREADPOOL_SIZE"
_THREAD_POOL_SIZE = "4"
"""Claude Codeの実行環境（Bun）は、作業のたびにプールの全スレッドを起こし、既定の数は論理CPU数で決まる。
2026年12月25日のeuryaleでは、担当17人のプールがCPUの順番待ちの約4割を占めた。
値はlibuvの既定と同じにし、引き継いだ子のコマンドの動作を変えない。
pyfltr: allow-comment(外部制約)
"""

_SHORT_CACHE_ROLES = frozenset(
    {"copilot-review-audit", "defect-investigation", "improvement-survey", "process-loop-audit", "wi-draft-review"}
)
"""前の要求から5分を超えて空くことが少なく、1時間の書き込み単価の方が高くつく役割。
空くことの多い役割を足すと、空いた後の書き直しで逆に高くなる。
pyfltr: allow-comment(判断の理由)
"""


_EffortLevel = Literal["low", "medium", "high", "xhigh", "max"]


_LAUNCH_ALLOWED_TOOLS: dict[str, list[str]] = {
    "explore": ["Read", "Glob", "Grep", "Bash", "WebSearch", "WebFetch"],
    "shell": ["Bash", "Read"],
    "write": ["Read", "Write", "Edit", "Glob", "Grep"],
}


def _settings_from_cmdline(cmdline: bytes) -> str | None:
    arguments = cmdline.split(b"\0")
    settings: str | None = None
    for index, argument in enumerate(arguments):
        if argument.startswith(b"--settings="):
            value = argument.removeprefix(b"--settings=")
            settings = os.fsdecode(value) if value else None
        elif argument == b"--settings":
            value = arguments[index + 1] if index + 1 < len(arguments) else b""
            settings = os.fsdecode(value) if value else None
    return settings


def _parent_settings() -> str | None:
    caller = runtime_environment.current()
    if caller is not None:
        settings = caller.parent_settings
        if settings and not settings.lstrip().startswith("{"):
            path = pathlib.Path(settings)
            return str(path if path.is_absolute() else caller.cwd / path)
        return settings
    try:
        cmdline = pathlib.Path(f"/proc/{os.getppid()}/cmdline").read_bytes()
    except OSError:
        return None
    return _settings_from_cmdline(cmdline)


_MAX_BUFFER_SIZE = 4 * 1024**3


def _build_options(
    cwd: str,
    model: str | None,
    effort: str | None,
    session_id: str | None = None,
    launch_kind: LaunchKind = "delegate",
    stderr: Callable[[str], None] | None = None,
    debug_file: pathlib.Path | None = None,
    root_session_id: str | None = None,
    api_env_file: str | None = None,
    connection_kind: connection_settings.ConnectionKind = "inherit",
    isolation_env_files: tuple[str, ...] = (),
    handoff_prompt: str = "",
    model_type: str | None = None,
    startup_profile: startup_features.StartupProfile | None = None,
) -> Any:
    """起動区分ごとの自前システム指示と委譲先の印を持つSDKオプションを組む。

    `ClaudeAgentOptions.env`は継承環境へ後から重なるため、継承した印を残したまま委譲先の印を追加する。
    共有状態を所有するManagerから受け取ったルートを委譲先へ渡す。
    親の`--settings`層へ同じenvを合成し、ユーザー・project設定のenvより優先させる。
    親を取得・解析できない場合はenvだけのsettingsを使う。
    合成した設定は内容をargvへ展開せず、起動ごとに作成した所有者だけが読めるファイルを渡す。
    軽量起動はSkillを明示除外し、基準の参照にはReadを使う。

    起動区分によらず権限モードをbypass系にしない。Claude Codeのセッション間メッセージの受信方針は、
    受信側がbypass系であり送信側が権限モードを申告していない場合にそのメッセージを保留する。
    委譲元は起動直後にメッセージを送るため、bypass系で起動したセッションは保留のまま
    初期化を完了できない。この保留動作は起動区分によらず同じである。
    2026-09-15の計測では`bypassPermissions`の起動が6回中6回とも初期化の時間切れで終わり、権限モードだけを変えると完了した。
    `crossSessionInbound`で受信を拒否する案は、追加設定ファイルとユーザー設定のどちらで与えても解消しなかった。
    pyfltr: allow-comment(判断の理由)
    """
    from claude_agent_sdk import ClaudeAgentOptions

    profile = startup_features.effective(launch_kind, startup_profile)
    plugin_root = plugin_roots.SERVER_PLUGIN_ROOT
    inherited = runtime_environment.environment()
    cli_env = plugin_environment.cli_environment(plugin_root, inherited)
    env = {
        _delegated_session.DELEGATED_SESSION_ENV: "1",
        _delegated_session.PLUGIN_ROOT_ENV: plugin_root.as_posix(),
        _delegated_session.LAUNCH_KIND_ENV: launch_kind,
        "PATH": cli_env["PATH"],
        plugin_environment.RUNTIME_DATA_ENV: cli_env[plugin_environment.RUNTIME_DATA_ENV],
        _ENV_THREAD_POOL_SIZE: inherited.get(_ENV_THREAD_POOL_SIZE, _THREAD_POOL_SIZE),
    }
    env.update(_delegated_session.launch_environment(handoff_prompt))
    cli_instructions = cli_runtime_instructions(plugin_root)
    # CLIのターン状態の報告（`SystemMessage`のsubtype `session_state_changed`）を受け取る。
    # Claude Agent SDKはこの変数がない場合だけ報告を自身の判定用に要求し、呼び出し側のストリームから除く。
    # pyfltr: allow-comment(外部制約)
    env[_ENV_EMIT_SESSION_STATE_EVENTS] = "1"
    if root_session_id is not None:
        env[_delegated_session.OWNER_SESSION_ENV] = root_session_id
    # 軽量起動（探索委譲とシェル実行委譲）は連続する要求の間隔が短く、5分でも失効しないため、書き込み単価の低い
    # 側を選ぶ。
    # 通常起動は配下のサブエージェントへユーザー設定ファイルの指定が届かないため、1時間を明示する。
    # 本体は、役割文書のない担当（オーケストレーターを除く）と`_SHORT_CACHE_ROLES`の役割だけを5分にする。
    # pyfltr: allow-comment(判断の理由)
    lightweight = profile == "lightweight"
    if lightweight:
        env["CLAUDE_CODE_DISABLE_AUTO_MEMORY"] = "1"
        env[_ENV_PROMPT_CACHE_TTL] = "5m"
    else:
        env["CLAUDE_CODE_SUBAGENT_PROMPT_CACHE_TTL"] = "1h"
        document = task_documents.launched_task_document(handoff_prompt)
        if (
            model_type != "orchestrate"
            if document is None
            else document.name.removesuffix(task_documents.TASK_DOCUMENT_SUFFIX) in _SHORT_CACHE_ROLES
        ):
            env[_ENV_PROMPT_CACHE_TTL] = "5m"
    options: dict[str, Any] = {
        "cwd": cwd,
        "model": model,
        "effort": cast(_EffortLevel, effort),
        "resume": session_id,
        "permission_mode": "auto",
        "include_partial_messages": True,
        "env": env,
        "plugins": [{"type": "local", "path": str(plugin_root)}],
        "max_buffer_size": _MAX_BUFFER_SIZE,
        "setting_sources": ["user"] if lightweight else ["user", "project"],
        "system_prompt": (
            f"{launch_prompt(launch_kind)}\n{auto_resume_notice(short_cache=env.get(_ENV_PROMPT_CACHE_TTL) == '5m')}\n"
            + (f"{python_runtime_instructions()}\n" if lightweight else "")
            + cli_instructions
        ),
    }
    if stderr is not None:
        options["stderr"] = stderr
    if debug_file is not None:
        options["extra_args"] = {"debug-file": str(debug_file)}
    if (cli_path := shutil.which("claude", path=cli_env["PATH"])) is not None:
        options["cli_path"] = cli_path
    connection = connection_settings.Connection(connection_kind, api_env_file, isolation_env_files)
    isolate_auth = connection.kind != "inherit"
    selected_environment = connection_settings.connection_environment(child_environment.inherited(), connection)
    if runtime_environment.current() is not None:
        env.update(selected_environment)
        env["PATH"] = cli_env["PATH"]
        env[plugin_environment.RUNTIME_DATA_ENV] = cli_env[plugin_environment.RUNTIME_DATA_ENV]
    else:
        env.update({key: value for key, value in selected_environment.items() if key not in os.environ})
    env.update(connection_settings.connection_overrides(connection))
    env.update(clone_trust.environment(cwd))
    env["CLAUDE_CODE_EXPERIMENTAL_CODE_MODE"] = "0"
    if lightweight:
        options.update(
            skills=[],
            disallowed_tools=["Skill", "Agent"],
            tools={"type": "preset", "preset": "claude_code"},
        )
    else:
        options["disallowed_tools"] = list(claude_skills.UNUSED_TOOLS)
        declared = claude_skills.role_skills(handoff_prompt)
        if declared is not None and (listed := claude_skills.listed_skills(declared, cwd)) is not None:
            options["skills"] = listed
    if launch_kind in LIGHTWEIGHT_LAUNCH_KINDS:
        options["allowed_tools"] = _LAUNCH_ALLOWED_TOOLS[launch_kind]
    if launch_kind == "explore":
        options.setdefault("extra_args", {}).update({"permission-prompts": "none"})
    with contextlib.ExitStack() as settings_owner:
        if profile != "full":
            options.setdefault("extra_args", {})["no-chrome"] = None
        options["settings"] = claude_settings.merge_settings(
            _parent_settings(),
            env,
            root_session_id,
            force_file=True,
            isolate_auth=isolate_auth,
            isolation_keys=connection_settings.isolation_keys(connection),
            cwd=cwd,
            project_settings=not lightweight,
            drop_parent_env=frozenset(
                {_delegated_session.HANDOFF_PATH_ENV, _delegated_session.SLOT_PRIORITY_ENV, _ENV_PROMPT_CACHE_TTL}
            ),
            startup_overrides=startup_features.CLAUDE_SETTINGS if profile != "full" else None,
        )
        if isinstance(options["settings"], claude_settings.SettingsFile):
            settings_owner.enter_context(options["settings"])
        if (
            not lightweight
            and profile != "full"
            and model_type != "orchestrate"
            and not claude_skills.custom_agents_possible(cwd, options["settings"])
        ):
            options["disallowed_tools"].append("Agent")
        result = ClaudeAgentOptions(**options)
        settings_owner.pop_all()
        return result
