from __future__ import annotations

import dataclasses
import json
import tempfile
from pathlib import Path

from agent_toolkit._atk import config_repositories, config_settings, environment, place
from agent_toolkit._common.rejection import Check
lazy from agent_toolkit._atk import config_shared_migration, git_sync, interrupted_save
lazy from agent_toolkit._atk.loop import place_status
lazy from agent_toolkit._atk.wi import background_sync, sync
lazy from agent_toolkit._git import command as git


@dataclasses.dataclass(frozen=True)
class Publisher:
    host: str
    user: str
    system: str

    def __str__(self) -> str:
        return f"{self.user}@{self.host} ({self.system})"


def here() -> Publisher:
    current = place.current()
    if not current.host or not current.user or not current.system:
        raise ValueError(Check.DATA.explain("この場所のホスト名・ユーザー・OSを確かめられない"))
    return Publisher(current.host, current.user, current.system)


def _destination(value: str) -> Publisher:
    if value == "here":
        return here()
    user, _, host = value.rpartition("@")
    if user and host:
        matches = set()
        for state in place_status.remote_states():
            name, _, node = state.name.rpartition("@")
            if place.addressed(value, place.Place(node, name)):
                if state.state == place_status.UNANSWERED or not state.system:
                    break
                matches.add(Publisher(node, name, state.system))
        else:
            if len(matches) == 1:
                return matches.pop()
    raise ValueError(Check.MISTAKE.explain(f"公開担当を特定できない: {value}。担当の場所で--publisher hereを指定する"))


def _path(settings: Path, repo: str) -> Path:
    filename = config_repositories.shared_short_name_path(settings, repo).name
    return settings.with_name("atk-repository-publishers") / filename


def _read(path: Path) -> Publisher | None:
    if path.parent.is_symlink() or path.is_symlink():
        raise ValueError(Check.DATA.explain(f"公開担当にシンボリックリンクは使えない: {path}"))
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None
    if (
        not isinstance(data, dict)
        or data.keys() != {"host", "user", "system"}
        or not all(isinstance(field, str) and field.strip() for field in data.values())
    ):
        raise ValueError(Check.DATA.explain(f"公開担当のホスト名・ユーザー・OSを確認する: {path}"))
    return Publisher(**data)


def get_publisher(repo: str) -> Publisher | None:
    settings = config_settings.shared_settings_path()
    if not settings or not config_repositories.is_shared_id(repo):
        return None
    return _read(_path(settings, repo))


def registered() -> list[Publisher]:
    """共有の公開担当の記録を、記録のファイル名の順に返す。共有先がなければ空。  pyfltr: allow-comment"""
    settings = config_settings.shared_settings_path()
    if not settings:
        return []
    directory = settings.with_name("atk-repository-publishers")
    if directory.is_symlink():
        raise ValueError(Check.DATA.explain(f"公開担当にシンボリックリンクは使えない: {directory}"))
    return [owner for path in sorted(directory.glob("*.json")) if (owner := _read(path)) is not None]


def _candidate(notes: Path, tracked: str, head: str, owner: Publisher) -> str:
    # 同時に登録した別の場所が先に送信した場合に、負けた候補をローカルの履歴にも残さない。  # pyfltr: allow-comment
    with tempfile.TemporaryDirectory() as directory:
        env = git.repository_environment(GIT_INDEX_FILE=str(Path(directory) / "index"))

        def run(args: list[str], data: bytes | None = None) -> str:
            return git.run(args, notes, check=True, capture_output=True, input=data, env=env).stdout.decode().strip()

        run(["read-tree", head])
        content = json.dumps(dataclasses.asdict(owner), ensure_ascii=False, indent=2, sort_keys=True) + "\n"
        blob = run(["hash-object", "-w", "--stdin"], content.encode())
        run(["update-index", "--add", "--cacheinfo", f"100644,{blob},{tracked}"])
        tree = run(["write-tree"])
        return run(["commit-tree", tree, "-p", head, "-m", "公開担当を設定"])


def _save(settings: Path, repo: str, owner: Publisher, *, initial: bool) -> Publisher:
    path = _path(settings, repo)
    notes = settings.parent
    tracked = path.relative_to(notes).as_posix()
    with background_sync.exclusive(notes), sync.repo_lock(notes):
        sync.ensure_mutation_allowed(notes)
        interrupted_save.settle(notes)
        remote = git_sync.has_remote(notes)
        if remote:
            git_sync.pull(notes)
        for attempt in range(3):
            if git.output(["status", "--porcelain", "--ignored=matching", "--", tracked], notes):
                raise ValueError(Check.DATA.explain(f"未保存の変更を確認する: {path}"))
            current = _read(path)
            if not remote:
                if current and (initial or current == owner):
                    return current
                config_shared_migration.commit_values(path, dataclasses.asdict(owner), "公開担当を設定", notes_root=notes)
                return owner
            target, ref, upstream = background_sync._upstream_refs(notes)
            head = git.output(["rev-parse", upstream], notes)
            if git.output(["diff", "--name-only", head, "HEAD", "--", tracked], notes):
                raise ValueError(Check.DATA.explain("公開担当に未送信の変更がある。private-notesを同期してからやり直す"))
            if current and (initial or current == owner):
                return current
            commit = _candidate(notes, tracked, head, owner)
            pushed = git.run(["push", "--", target, f"{commit}:{ref}"], notes, capture_output=True)
            git_sync.pull(notes)
            if pushed.returncode == 0 or current != _read(path):
                break
            if attempt == 2 or git.output(["rev-parse", upstream], notes) == head:
                raise ValueError(Check.DATA.explain("公開担当を送信できない。private-notesの同期を確認する"))
        saved = _read(path)
        if saved is None or (not initial and saved != owner):
            raise ValueError(Check.DATA.explain("公開担当が競合した。atk config repos listで現在の担当を確認する"))
        return saved


def claim_publisher(repo: str) -> Publisher:
    settings = config_settings.shared_storage_path()
    if settings is None or not config_repositories.is_shared_id(repo):
        return here()
    return _save(settings, repo, here(), initial=True)


def set_publisher(repo: str, value: str, *, user_instruction: bool) -> Publisher:
    if environment.is_agent_environment() and not user_instruction:
        raise ValueError(Check.AUTHORITY.explain("公開担当の変更はユーザーが指示した場合だけ--user-instructionを付けて行う"))
    settings = config_settings.shared_storage_path()
    if not settings or repo not in config_settings.repository_settings(check_paths=False):
        raise ValueError(Check.MISTAKE.explain(f"private-notesとリポジトリの登録を確認する: {repo}"))
    return _save(settings, repo, _destination(value), initial=False)
