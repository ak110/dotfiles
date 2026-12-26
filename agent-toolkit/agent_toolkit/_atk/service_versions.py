import dataclasses
import functools
import http.client
import io
import json
import logging
import os
import pathlib
import re
import subprocess
import sys
import tarfile
from collections.abc import Callable, Iterator
from typing import Literal

from agent_toolkit._atk.child_atk import PLUGIN_ROOT
from agent_toolkit._common import plugin_manifest, published_distribution
from agent_toolkit._common.diagnostic_redaction import diagnostic_excerpt
from agent_toolkit._common.service_code_identity import code_digest
from agent_toolkit._git import command as git_command

_MANIFEST = "agent-toolkit/.claude-plugin/plugin.json"
_DOTFILES_MARKER = "libexec/update_dotfiles.py"
_MODULES = "agent-toolkit/agent_toolkit"
_OID = re.compile(r"[a-f0-9]{40}|[a-f0-9]{64}")
_VERSION = re.compile(r"[0-9]+\.[0-9]+\.[0-9]+")
IDENTITY_PATH = "/api/runtime-identity"
_GIT_ERRORS = (OSError, subprocess.SubprocessError, ValueError)
_LOGGER = logging.getLogger(__name__)
Service = Literal["atk serve", "agents_server"]
type AgentsVersion = Callable[[], tuple[bool, str | None]]
type IsolatedAgentsVersion = Callable[[], tuple[str, str | None] | None]


@dataclasses.dataclass(frozen=True)
class VersionCheck:
    service: Service
    running: str | None
    published: str | None
    running_label: str | None = None
    published_label: str | None = None
    unfetched: str | None = None
    contains_published: bool | None = False

    @property
    def status(self) -> Literal["unavailable", "match", "mismatch"]:
        if self.running is None or self.published is None:
            return "unavailable"
        return "match" if self.running == self.published or self.contains_published is True else "mismatch"

    def message(self, *, explain_serve_oid: bool = False, other_publication: str | None = None) -> str:
        status = {"match": "一致", "mismatch": "公開バージョンと不一致（未反映）", "unavailable": "バージョンを取得できません"}[
            self.status
        ]
        if self.contains_published is True:
            status = "公開OIDを含む（より新しいバージョンで稼働）"
        elif self.contains_published is None and self.status == "mismatch":
            status = "公開OIDを含むか確認できません"
        elif explain_serve_oid and self.service == "atk serve":
            if self.status == "match":
                status = "Git OIDが一致"
            elif self.status == "mismatch":
                status = "Git OIDが不一致（未反映）"
        if other_publication is not None:
            status = f"公開バージョンと不一致（同じOIDの{other_publication}ブランチと一致）"
        running = self.running_label or _label(self.running)
        if self.unfetched is not None:
            return f"{self.service}: 公開コミットが未取得（稼働バージョン: {running}、公開: {self.unfetched[:12]}）"
        published = self.published_label or _label(self.published)
        return f"{self.service}: {status}（稼働バージョン: {running}、公開バージョン: {published}）"


def _label(identity: str | None) -> str:
    if identity is None:
        return "取得不能"
    if full_oid(identity) is not None:
        return "配布バージョン不明"
    return identity.partition("/")[0]


def package_checkout() -> pathlib.Path | None:
    candidate = published_distribution.checkout(PLUGIN_ROOT)
    return candidate if (candidate / _DOTFILES_MARKER).is_file() else None


def dotfiles_checkout(home: pathlib.Path) -> pathlib.Path | None:
    candidate = home / "dotfiles"
    return candidate if (candidate / _DOTFILES_MARKER).is_file() else package_checkout()


def _git(repo: pathlib.Path, *args: str) -> str:
    return git_command.run(
        ["--no-optional-locks", *args],
        repo,
        capture_output=True,
        check=True,
        text=True,
        timeout=5,
        env=git_command.repository_environment(GIT_TERMINAL_PROMPT="0", GIT_NO_LAZY_FETCH="1"),
        recover_stale_lock=False,
    ).stdout.strip()


def _failure_reason(error: Exception) -> str:
    stderr = error.stderr if isinstance(error, subprocess.CalledProcessError | subprocess.TimeoutExpired) else None
    if isinstance(stderr, bytes):
        stderr = stderr.decode("utf-8", errors="replace")
    name = f"終了{error.returncode}" if isinstance(error, subprocess.CalledProcessError) else type(error).__name__
    return diagnostic_excerpt(f"{name}: {stderr}" if stderr else name, collapse_whitespace=True, tail_chars=320)


def full_oid(value: object) -> str | None:
    return value if isinstance(value, str) and _OID.fullmatch(value) else None


def _release_version(value: object) -> str | None:
    return value if isinstance(value, str) and _VERSION.fullmatch(value) else None


def startup_revision(repo: pathlib.Path) -> str | None:
    try:
        revision = full_oid(_git(repo, "rev-parse", "--verify", "HEAD"))
        if (
            revision
            and not _git(repo, "status", "--porcelain", "--untracked-files=all", "--", "agent-toolkit")
            and _git(repo, "rev-parse", "--verify", "HEAD") == revision
        ):
            return revision
    except _GIT_ERRORS:
        pass
    return None


@dataclasses.dataclass(frozen=True)
class ServeIdentity:
    revision: str | None
    generation: str | None = None
    version: str | None = None


_published_generation = functools.lru_cache(maxsize=4)(published_distribution.serving_generation)


class RunningCode:
    """起動した`atk serve`のコードのバージョンを答える。

    中身が同じ配布物が公開し直されても再起動しないため、元のコミットとバージョン番号は、公開中の配布物の世代が稼働中と同じ間、
    照会のたびに読み直す。
    作業ツリーから動く時は、起動した時のHEADを答える。
    pyfltr: allow-comment(判断の理由)
    """

    def __init__(self, root: pathlib.Path) -> None:
        self._root = root
        self._dotfiles = published_distribution.checkout(root)
        self._released = published_distribution.is_released(root)
        revision = None if self._released else startup_revision(self._dotfiles)
        generation = published_distribution.serving_generation(root)
        if revision is not None and revision != startup_revision(self._dotfiles):
            revision = None
        self._identity = ServeIdentity(revision, generation, _manifest_version(root) if self._released else None)
        # 照会の前に中身の違う配布物が公開されると、元のコミットを知る手段がなくなる。 pyfltr: allow-comment(判断の理由)
        self._read_published_source()

    def identity(self) -> ServeIdentity:
        self._read_published_source()
        return self._identity

    def _generation_of(self, published: pathlib.Path) -> str | None:
        return self._identity.generation if published == self._root else _published_generation(published)

    def _read_published_source(self) -> None:
        if self._released:
            # `pytools/_internal/local_plugin_release.py`の公開は一覧、元のコミットの順に書く。
            # 逆の順に読めば、次の配布物のコミットを今のバージョンと取り違えない。
            # pyfltr: allow-comment(連動先)
            source = full_oid(published_distribution.published_source(self._dotfiles))
            published = published_distribution.published_root(self._root)
            try:
                if source and published and self._generation_of(published) == self._identity.generation:
                    self._identity = dataclasses.replace(self._identity, revision=source, version=_manifest_version(published))
            except OSError as error:
                _LOGGER.warning("公開中の配布物を読めないため、前に確かめたバージョンを答える: %s", error)


def _manifest_version(root: pathlib.Path) -> str | None:
    version = (plugin_manifest.load(root) or {}).get("version")
    return version if isinstance(version, str) else None


def _origin_tracking_ref(repo: pathlib.Path) -> str | None:
    try:
        branch = _git(repo, "symbolic-ref", "HEAD")
        remote, ref = _git(repo, "for-each-ref", "--format=%(upstream:remotename) %(upstream:remoteref)", branch).split()
        return ref if remote == "origin" and ref.startswith("refs/heads/") else None
    except _GIT_ERRORS:
        return None


def _publication_branch(ref: str | None) -> str | None:
    return {"refs/heads/develop": "develop", "refs/heads/master": "master"}.get(ref) if ref is not None else None


def latest_publication(repo: pathlib.Path, *, local_only: bool = False) -> tuple[str | None, str | None]:
    ref = _origin_tracking_ref(repo)
    if ref is None:
        return None, None
    route = _publication_branch(ref)
    try:
        if local_only:
            tracking = "refs/remotes/origin/" + ref.removeprefix("refs/heads/")
            return full_oid(_git(repo, "rev-parse", "--verify", tracking)), route
    except _GIT_ERRORS:
        return None, None
    try:
        oid, returned_ref = _git(repo, "ls-remote", "--exit-code", "--refs", "origin", ref).split()
    except _GIT_ERRORS as error:
        _LOGGER.warning("公開先ブランチのコミット取得に失敗しました: %s", _failure_reason(error))
        return None, None
    return (full_oid(oid), route) if returned_ref == ref else (None, None)


@functools.lru_cache(maxsize=8)
def _revision_version(repo: pathlib.Path, revision: str, development: bool) -> str:
    manifest = json.loads(_git(repo, "show", f"{revision}:{_MANIFEST}"))
    version = _release_version(manifest.get("version")) if isinstance(manifest, dict) else None
    if version is None:
        raise ValueError("agent-toolkitの配布バージョンが不正")
    if development:
        count = _git(repo, "rev-list", "--count", revision)
        version = f"{version}.{count}"
    return version


def revision_version(repo: pathlib.Path, revision: str | None, branch: str | None) -> str | None:
    if revision is None or full_oid(revision) is None or branch not in ("develop", "master"):
        return None
    try:
        return _revision_version(repo, revision, branch == "develop")
    except _GIT_ERRORS:
        return None


@functools.lru_cache(maxsize=4)
def _published_plugin(repo: pathlib.Path, revision: str, development: bool) -> str:
    version = _revision_version(repo, revision, development)
    archive = git_command.run(
        ["archive", revision, _MODULES],
        repo,
        capture_output=True,
        check=True,
        timeout=5,
        env=git_command.repository_environment(GIT_NO_LAZY_FETCH="1"),
        recover_stale_lock=False,
    ).stdout
    with tarfile.open(fileobj=io.BytesIO(archive), mode="r:") as package:
        modules = {
            pathlib.Path(member.name).relative_to("agent-toolkit"): member
            for member in package
            if member.isfile() and os.path.normcase(member.name).endswith(".py") and not member.name.endswith("_test.py")
        }
        return f"{version}/{code_digest(version, _module_contents(package, modules))}"


def _module_contents(
    package: tarfile.TarFile, modules: dict[pathlib.Path, tarfile.TarInfo]
) -> Iterator[tuple[pathlib.Path, bytes]]:
    for path, member in sorted(modules.items()):
        contents = package.extractfile(member)
        if contents is None:
            raise ValueError("公開モジュールを取得できない")
        with contents:
            yield path, contents.read()


def published_plugin(repo: pathlib.Path, revision: str | None, branch: str | None) -> str | None:
    if revision is None or full_oid(revision) is None:
        return None
    if branch not in ("develop", "master"):
        return None
    try:
        return _published_plugin(repo, revision, branch == "develop")
    except (*_GIT_ERRORS, tarfile.TarError) as error:
        _LOGGER.warning("agents_serverの公開中のバージョンを取得できない: %s", _failure_reason(error))
        return None


def _identity_object(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("稼働中のバージョンの応答に重複した欄がある")
    return result


def _reject_identity_constant(value: str) -> object:
    raise ValueError(f"稼働中のバージョンのJSONに非有限値がある: {value}")


def serve_running(host: str, port: int) -> str | None:
    identity = serve_identity(host, port)
    return None if identity is None else identity.revision


def serve_identity(host: str, port: int, *, strict: bool = False) -> ServeIdentity | None:
    identity, reason = _query_serve(host, port, strict=strict)
    if strict and (identity is None or identity.revision is None):
        _LOGGER.warning("atk serveの稼働中のバージョンを取得できない: %s", reason)
    return identity


def reachable_host(host: str) -> str:
    return {"0.0.0.0": "127.0.0.1", "::": "::1"}.get(host, host)


def _query_serve(host: str, port: int, *, strict: bool) -> tuple[ServeIdentity | None, str]:
    connection = http.client.HTTPConnection(reachable_host(host), port, timeout=5)
    try:
        connection.request("GET", IDENTITY_PATH)
        with connection.getresponse() as response:
            if response.status != 200:
                return None, f"HTTP {response.status}"
            if strict:
                payload = response.read(4097)
                if len(payload) > 4096 or response.length not in (None, 0):
                    return None, "応答が大きすぎるか途中で切れた"
                result = json.loads(payload, object_pairs_hook=_identity_object, parse_constant=_reject_identity_constant)
            else:
                result = json.loads(response.read(4096))
            fields = result if isinstance(result, dict) else {}
            texts = {key: value if isinstance(value := fields.get(key), str) else None for key in ("generation", "version")}
            return ServeIdentity(full_oid(fields.get("revision")), **texts), "応答にバージョンがない"
    except (OSError, http.client.HTTPException, ValueError, RecursionError) as error:
        return None, f"{type(error).__name__}: {error}"
    finally:
        connection.close()


def _contains_published(repo: pathlib.Path, running: str, published: str) -> bool | None:
    try:
        _git(repo, "merge-base", "--is-ancestor", f"{published}^{{commit}}", f"{running}^{{commit}}")
        return True
    except subprocess.CalledProcessError as exc:
        reason = _failure_reason(exc)
        if exc.returncode == 1:
            try:
                if _git(repo, "rev-parse", "--is-shallow-repository") == "false":
                    return False
                reason = "履歴が浅い複製で祖先関係を決められない"
            except _GIT_ERRORS as error:
                reason = _failure_reason(error)
    except _GIT_ERRORS as error:
        reason = _failure_reason(error)
    _LOGGER.warning("atk serveの稼働中のバージョンが公開OIDを含むか確認できない: %s", reason)
    return None


def check_versions(
    repo: pathlib.Path,
    published: str | None,
    *,
    published_branch: str | None,
    serve_revision: str | None,
    include_serve: bool,
    agents: tuple[bool, str | None],
    serve_version: str | None = None,
) -> list[VersionCheck]:
    checks = []
    if include_serve:
        contains_published: bool | None = False
        if serve_revision is not None and published is not None and serve_revision != published:
            if full_oid(serve_revision) is None or full_oid(published) is None:
                contains_published = None
            else:
                contains_published = _contains_published(repo, serve_revision, published)
        checks.append(
            VersionCheck(
                "atk serve",
                serve_revision,
                published,
                running_label=serve_version,
                published_label=revision_version(repo, published, published_branch),
                contains_published=contains_published,
            )
        )
    include_agents, agents_version = agents
    if include_agents:
        plugin = published_plugin(repo, published, published_branch)
        unfetched = published if plugin is None and published_branch is not None and _unfetched(repo, published) else None
        checks.append(VersionCheck("agents_server", agents_version, plugin, unfetched=unfetched))
    return checks


def _unfetched(repo: pathlib.Path, revision: str | None) -> bool:
    if full_oid(revision) is None:
        return False
    try:
        _git(repo, "cat-file", "-e", f"{revision}^{{commit}}")
    except subprocess.CalledProcessError:
        return True
    except _GIT_ERRORS:
        return False
    return False


def _matching_other_publication(repo: pathlib.Path, target: str, branch: str | None, check: VersionCheck) -> str | None:
    if check.service != "agents_server" or check.status != "mismatch" or branch not in ("develop", "master"):
        return None
    other = "develop" if branch == "master" else "master"
    return other if check.running == published_plugin(repo, target, other) else None


def comparison_checkout(cwd: pathlib.Path) -> pathlib.Path | None:
    try:
        repo = cwd.resolve(strict=True)
        if (repo / _DOTFILES_MARKER).is_file() and pathlib.Path(_git(repo, "rev-parse", "--show-toplevel")).resolve() == repo:
            return repo
    except _GIT_ERRORS:
        pass
    return None


def _comparison_status(checks: list[VersionCheck]) -> Literal["match", "mismatch"] | None:
    unknown = [check for check in checks if check.status == "unavailable" or check.contains_published is None]
    if unknown or not checks:
        print("、".join(check.message() for check in unknown) or "照合する対象がない", file=sys.stderr)
        return None
    return "mismatch" if any(check.status == "mismatch" for check in checks) else "match"


def _checkout_status(repo: pathlib.Path, target: str | None) -> Literal["match", "mismatch"] | None:
    try:
        head = full_oid(_git(repo, "rev-parse", "--verify", "HEAD"))
    except _GIT_ERRORS:
        return None
    if head is None or target is None:
        return None
    contained = True if head == target else _contains_published(repo, head, target)
    return None if contained is None else "match" if contained else "mismatch"


def show_versions(
    repo: pathlib.Path,
    *,
    published: str | None,
    serve_address: tuple[str, int] | None,
    agents: tuple[bool, str | None],
    isolated_agents: tuple[str, str | None] | None = None,
    published_branch: str | None = None,
    comparison_json: bool = False,
) -> int:
    if published is None:
        target, branch = latest_publication(repo)
    else:
        target = published
        branch = published_branch
    observed_serve = None
    if serve_address is not None:
        observed_serve = serve_identity(*serve_address, strict=comparison_json)
    checks = check_versions(
        repo,
        target,
        published_branch=branch,
        serve_revision=observed_serve.revision if observed_serve else None,
        serve_version=observed_serve.version if observed_serve else None,
        include_serve=serve_address is not None,
        agents=agents,
    )
    if comparison_json:
        match = _comparison_status(checks) if checks else _checkout_status(repo, target)
        print(json.dumps({"status": match, "published": target, "branch": branch, "checkout": str(repo)}))
        return 0 if match is not None else 1
    print(f"公開バージョン: {revision_version(repo, target, branch) or '取得不能'}")
    unresolved = False
    for check in checks:
        other = _matching_other_publication(repo, published, branch, check) if published is not None else None
        print(check.message(explain_serve_oid=True, other_publication=other))
        unresolved |= check.status != "match" and other is None
    if not checks:
        status = _checkout_status(repo, target)
        labels = {"match": "公開コミットを含む", "mismatch": "公開コミットを含まない", None: "確認不能"}
        print(f"作業ツリー（{repo}）: {labels[status]}")
        if status != "match":
            print("`update-dotfiles`で公開コミットを反映した後に、同じコマンドで再確認してください。")
            unresolved = True
    if published is not None and branch is not None:
        tracking = _publication_branch(_origin_tracking_ref(repo))
        if tracking != branch:
            print(f"照合ブランチ: {branch}、追跡ブランチ: {tracking or '確認不能'}")
    if isolated_agents is not None:
        directory, identity = isolated_agents
        print(f"CLIが選ぶ隔離領域: {directory}（agents_serverの稼働バージョン: {_label(identity)}）")
        print("共有の更新では隔離領域のagents_serverは置き換わりません。実際のMCP接続先は別に確認してください。")
    if agents[0] and target is not None and branch is None:
        print("公開の配布経路を特定できません。--published と --published-branch（develop または master）を指定してください。")
    mismatches = [check for check in checks if check.status != "match"]
    if mismatches:
        if not unresolved:
            print("検収対象の配布ブランチを確認してください。")
        elif any(check.unfetched is not None for check in checks):
            print(f"`git -C {repo} fetch origin`で公開コミットを取り込んだ後に、同じコマンドで再確認してください。")
        else:
            print("接続と稼働状態を確認し、必要な更新・再起動の後に同じコマンドで再確認してください。")
        return 1
    return 1 if unresolved else 0
