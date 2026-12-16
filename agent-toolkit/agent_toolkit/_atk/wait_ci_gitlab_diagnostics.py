import os
import pathlib
import re
import subprocess

import yaml

from agent_toolkit._common import process_tree
from agent_toolkit._git import remote

_CHECK_HOST = "GitLabでは `--repo` のホスト名とポートがglabの登録ホストと一致するかも確かめる"


def _mapping(node: yaml.Node | None) -> dict[str, yaml.Node]:
    if not isinstance(node, yaml.MappingNode):
        return {}
    return {key.value: value for key, value in node.value if isinstance(key, yaml.ScalarNode)}


def _glab_hosts() -> dict[str, yaml.Node] | None:
    try:
        result = process_tree.run_with_timeout(
            ["glab", "config", "path"],
            env={**os.environ, "GLAB_CHECK_UPDATE": "false", "GLAB_ENABLE_CI_AUTOLOGIN": "false"},
            capture_output=True,
            timeout=5,
        )
        if result.returncode != 0:
            return None
        paths = result.stdout.decode("utf-8").splitlines()
        if len(paths) != 1:
            return None
        path = pathlib.Path(paths[0].strip())
        if not path.is_absolute():
            return None
        with path.open(encoding="utf-8") as config:
            node = yaml.compose(config, Loader=yaml.SafeLoader)
        hosts = _mapping(node).get("hosts")
        return _mapping(hosts) if isinstance(hosts, yaml.MappingNode) else None
    except OSError, ValueError, subprocess.TimeoutExpired, yaml.YAMLError:
        return None


def not_found_next_action(repository: str, *, fixed_record: bool) -> str:
    preserve = (
        "既存の待機記録では `--repo` を差し替えられない。記録を変更せず、保存時の接続指定で照会できるようにしてから再開する。"
        if fixed_record
        else ""
    )
    general = f"{preserve}{_CHECK_HOST}。`glab auth status`で認証とネットワーク到達を確かめる"
    try:
        target = remote.parse_remote_location(repository)
    except ValueError:
        return general
    if target.protocol not in {"http", "https"} or target.port is None or target.authority is None:
        return general
    authority = target.authority
    override = os.environ.get("GITLAB_API_HOST")
    if override and override.lower() != authority.lower():
        return general
    hosts = _glab_hosts()
    if hosts is None or authority.lower() in {host.lower() for host in hosts}:
        return general
    candidates = []
    for host, settings in hosts.items():
        endpoint = _mapping(settings).get("api_host")
        if isinstance(endpoint, yaml.ScalarNode) and endpoint.value.lower() == authority.lower():
            candidates.append(host)
    mismatch = f"`--repo` の接続先 `{authority}` はglabの登録ホスト名と一致しない。"
    if len(candidates) == 1 and re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9.-]*\.[a-zA-Z0-9.-]+(?::[0-9]+)?", candidates[0]):
        name = candidates[0]
        if fixed_record:
            return f"{mismatch}API接続先が一致する登録ホスト名は `{name}`。{preserve}"
        if re.fullmatch(r"[a-zA-Z0-9_.\-/]+", target.project_path):
            return f"{mismatch}登録ホスト名で `--repo {name}/{target.project_path}` と指定して再実行する"
    return f"{mismatch}{preserve}{_CHECK_HOST}。"
