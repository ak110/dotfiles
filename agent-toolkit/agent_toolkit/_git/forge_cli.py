import base64
import os
import pathlib
import platform
import shlex
from collections.abc import Iterator
from urllib.parse import urlsplit

lazy import yaml

from agent_toolkit._common import storage_locations
from agent_toolkit._git import remote

_GLAB_HOST_VARIABLES = ("GITLAB_HOST", "GITLAB_URI", "GL_HOST")

_GLAB_HOST_API_VARIABLES = (
    "GITLAB_API_HOST",
    "GLAB_API_PROTOCOL",
    "API_PROTOCOL",
    "GITLAB_SUBFOLDER",
    "GITLAB_TOKEN",
    "GITLAB_ACCESS_TOKEN",
    "OAUTH_TOKEN",
)

_GLAB_CI_AUTOLOGIN = "GLAB_ENABLE_CI_AUTOLOGIN"

GITHUB_JOB_LIST = ".jobs[] | [.databaseId, .name, .conclusion] | @tsv"


def _registration_files(forge: str) -> Iterator[pathlib.Path]:
    config = storage_locations.user_directory("XDG_CONFIG_HOME", ".config")
    if forge == "github":
        if directory := os.environ.get("GH_CONFIG_DIR"):
            yield pathlib.Path(directory) / "hosts.yml"
            return
        yield config / "gh" / "hosts.yml"
        yield storage_locations.user_directory("APPDATA", "AppData/Roaming") / "GitHub CLI" / "hosts.yml"
        return
    if directory := os.environ.get("GLAB_CONFIG_DIR"):
        yield pathlib.Path(directory) / "config.yml"
        return
    yield storage_locations.home() / ".config" / "glab-cli" / "config.yml"
    yield config / "glab-cli" / "config.yml"
    yield storage_locations.local_app_data() / "glab-cli" / "config.yml"


def _hostname(authority: str) -> str | None:
    try:
        return urlsplit(f"//{authority}").hostname
    except ValueError:
        return None


def registered_authorities(forge: str, hostname: str) -> set[str]:
    """forge CLIに登録したホストのうち、Gitのホスト名が`hostname`のもの（`ホスト`か`ホスト:ポート`）を返す。

    `auth status`は通信して認証を確かめ、`config get`は未登録のホストにも既定値を返すため、設定を直接読む。
    glabは、SSHのホスト名がAPIと違う時に`ssh_host`へ分けて登録する。 pyfltr: allow-comment(外部制約)
    """
    found: set[str] = set()
    for path in dict.fromkeys(_registration_files(forge)):
        try:
            data = yaml.load(path.read_text(encoding="utf-8"), Loader=yaml.BaseLoader)
        except FileNotFoundError, NotADirectoryError:
            continue
        except OSError, UnicodeError, yaml.YAMLError:
            # 設定には認証情報があり、解析の失敗の説明はその行を含む。 pyfltr: allow-comment(判断の理由)
            raise ValueError(f"forge CLIの設定を読めない: {path}") from None
        hosts = data.get("hosts") if forge == "gitlab" and isinstance(data, dict) else data
        for authority, settings in hosts.items() if isinstance(hosts, dict) else ():
            names = {_hostname(authority)}
            if isinstance(settings, dict) and (ssh_host := settings.get("ssh_host")):
                names.add(_hostname(ssh_host))
            if hostname.lower() in names:
                found.add(authority)
    return found


def glab_environment(
    repository: str | remote.RemoteLocation, *, prefer_environment: bool = False, inferred_host: bool = False
) -> dict[str, str]:
    """glabの子環境へ、待機では明示指定、通知では公開環境指定を優先して反映する。

    ホストの解決はglabの公開の優先順（ホスト設定、`GL_HOST`などの環境変数、明示のHTTP(S) URL）に任せる。
    リポジトリ指定からHTTP APIのauthorityを独自に組み立てると、ホスト別のendpointの指定を失う。
    pyfltr: allow-comment(判断の理由)
    """
    return _glab_environment_and_unset(repository, prefer_environment=prefer_environment, inferred_host=inferred_host)[0]


def _glab_environment_and_unset(
    repository: str | remote.RemoteLocation, *, prefer_environment: bool, inferred_host: bool
) -> tuple[dict[str, str], tuple[str, ...]]:
    target = remote.parse_remote_location(repository) if isinstance(repository, str) else repository

    authority = (
        remote.RemoteLocation(target.hostname, target.project_path).authority if target.protocol == "ssh" else target.authority
    )
    env = os.environ.copy()
    inherited_host = next((env[name] for name in _GLAB_HOST_VARIABLES if env.get(name)), None)
    unset: tuple[str, ...] = ()
    if inferred_host:
        try:
            value = inherited_host or ""
            inherited_authority = urlsplit(value if "://" in value else f"//{value}").netloc
        except ValueError:
            inherited_authority = ""
        if inherited_authority.lower() != authority:
            unset = (*_GLAB_HOST_VARIABLES, *_GLAB_HOST_API_VARIABLES)
            inherited_host = None
        if (
            env.get(_GLAB_CI_AUTOLOGIN, "").lower() in {"true", "1"}
            and env.get("GITLAB_CI", "").lower() in {"true", "1"}
            and env.get("CI_SERVER_FQDN", "").lower() != authority
        ):
            unset += (_GLAB_CI_AUTOLOGIN,)
        for name in unset:
            env.pop(name, None)
    if inherited_host and (prefer_environment or authority is None):
        env["GITLAB_HOST"] = inherited_host
    elif authority is not None:
        env["GITLAB_HOST"] = authority

    explicit_endpoint = target.protocol in {"http", "https"} and not (prefer_environment and inherited_host)
    if authority is not None and explicit_endpoint:
        env["GITLAB_API_HOST"] = authority
    if explicit_endpoint and target.protocol is not None:
        env["GLAB_API_PROTOCOL"] = target.protocol
    return env, unset


def glab_repository(repository: str, *, prefer_environment: bool = False, environment: dict[str, str] | None = None) -> str:
    target = remote.parse_remote_location(repository)
    env = environment if environment is not None else glab_environment(repository, prefer_environment=prefer_environment)
    host = env.get("GITLAB_HOST")
    if not host:
        return target.project_path
    if "://" in host:
        return f"{host.rstrip('/')}/{target.project_path}"
    protocol = env.get("GLAB_API_PROTOCOL") or env.get("API_PROTOCOL") or "https"
    return f"{protocol}://{host}/{target.project_path}"


def failure_log_commands(
    forge: str,
    repository: str,
    identifier: str,
    *,
    job: bool = False,
    prefer_environment: bool = False,
    inferred_host: bool = False,
) -> tuple[tuple[str, ...], ...]:
    target = remote.parse_remote_location(repository)
    if forge == "github":
        command = ["gh", "api", f"repos/{target.project_path}/actions/jobs/{identifier if job else '<job ID>'}/logs"]
        command.append("--allow-escape-sequences")
        if target.hostname:
            command.extend(("--hostname", target.hostname))
        if job:
            return (tuple(command),)
        repo = f"{target.authority}/{target.project_path}" if target.authority else target.project_path
        jobs = ("gh", "run", "view", identifier, "--repo", repo, "--json", "jobs", "--jq", GITHUB_JOB_LIST)
        return (jobs, tuple(command))
    environment, unset = _glab_environment_and_unset(target, prefer_environment=prefer_environment, inferred_host=inferred_host)
    repo = glab_repository(repository, environment=environment)
    assignments: list[str] = []
    if inferred_host and "GITLAB_HOST" in unset:
        assignments.append(f"GITLAB_HOST={environment['GITLAB_HOST']}")
    inherited_host = any(os.environ.get(name) for name in _GLAB_HOST_VARIABLES)
    explicit_endpoint = target.protocol in {"http", "https"} and not (prefer_environment and inherited_host)
    if target.authority is not None and explicit_endpoint:
        assignments.append(f"GITLAB_API_HOST={environment['GITLAB_API_HOST']}")
    if explicit_endpoint:
        protocol = environment.get("GLAB_API_PROTOCOL") or environment.get("API_PROTOCOL")
        if protocol:
            assignments.append(f"GLAB_API_PROTOCOL={protocol}")
    prefix = ("env", *(arg for name in unset for arg in ("-u", name)), *assignments) if unset or assignments else ()
    if job:
        return ((*prefix, "glab", "ci", "trace", identifier, "--repo", repo),)
    return (
        (*prefix, "glab", "ci", "get", "--repo", repo, "-p", identifier, "-d", "--status=failed", "-F", "json"),
        (*prefix, "glab", "ci", "trace", "<job ID>", "--repo", repo),
    )


def _powershell_literal(value: str) -> str:
    if any(char in value for char in '"“”$`%!\r\n'):
        encoded = base64.b64encode(value.encode("utf-8")).decode("ascii")
        return f"([Text.Encoding]::UTF8.GetString([Convert]::FromBase64String('{encoded}')))"
    return "'" + value.translate({ord(char): char * 2 for char in "'‘’"}) + "'"


def _powershell_glab_commands(commands: tuple[tuple[str, ...], ...]) -> list[str]:
    setup: list[str] = []
    if commands[0][0] == "env":
        prefix = commands[0][1 : commands[0].index("glab")]
        remaining = iter(prefix)
        for argument in remaining:
            if argument == "-u":
                setup.append(f"Remove-Item Env:{next(remaining)} -ErrorAction SilentlyContinue")
            else:
                name, _, value = argument.partition("=")
                setup.append(f"[Environment]::SetEnvironmentVariable('{name}',{_powershell_literal(value)})")
    rendered = []
    for command in commands:
        glab = "glab " + " ".join(_powershell_literal(arg) for arg in command[command.index("glab") + 1 :])
        script = "; ".join([*setup, glab])
        rendered.append(f'`powershell.exe -NoProfile -Command "{script}"`')
    return rendered


def failure_next_action(
    forge: str,
    repository: str,
    identifier: str,
    *,
    job: bool = False,
    prefer_environment: bool = False,
    inferred_host: bool = False,
) -> str:
    commands = failure_log_commands(
        forge, repository, identifier, job=job, prefer_environment=prefer_environment, inferred_host=inferred_host
    )
    rendered = [f"`{shlex.join(command)}`" for command in commands]
    if forge == "github":
        save = "全jobログをmanaged-tempの中のファイルへ保存し、失敗箇所を読んで原因を調べる"
        if job:
            return f"{rendered[0]}で{save}"
        return f"{rendered[0]}で失敗jobのIDを取得し、{rendered[1]}の`<job ID>`を置換して失敗jobごとに{save}"
    prepare = ""
    if inferred_host and platform.system() == "Windows":
        prepare = "待機を実行したシェルで、"
        rendered = _powershell_glab_commands(commands)
    if len(rendered) == 2:
        return f"{prepare}{rendered[0]}で失敗jobのIDを取得し、{rendered[1]}の`<job ID>`を置換してログを取得し原因を調べる"
    return f"{prepare}{rendered[0]}で失敗ログを取得して原因を調べる"
