from __future__ import annotations

import dataclasses
import hashlib
import json
import pathlib
import re
from collections.abc import Sequence
from typing import Annotated, Any, Literal, TypedDict

import pydantic

from agent_toolkit._common import runtime_environment, storage_locations
from agent_toolkit._common.rejection import Check
from agent_toolkit._git import command as git
from agent_toolkit._git import remote


class _Branches(TypedDict, total=False):
    branches: list[str]
    default_branch: str
    merge_from: dict[str, str]


class RepositoryEntry(_Branches, total=False):
    edit: Literal["allow", "awi", "deny"]
    short_name: str
    path: str
    process_loop: bool
    github_issues: bool
    github_issue_trusted_authors: list[str]
    platforms: list[Literal["linux", "windows"]]
    overrides: RepositoryEntry


type Repositories = dict[str, RepositoryEntry]


class RepositoryAttributes(pydantic.BaseModel):
    model_config = pydantic.ConfigDict(extra="forbid", strict=True)
    edit: Literal["allow", "awi", "deny"]
    short_name: str = ""
    path: str = ""
    process_loop: bool = False
    github_issues: bool = False
    github_issue_trusted_authors: list[str] | None = None
    platforms: Annotated[list[Literal["linux", "windows"]], pydantic.Field(min_length=1)] = ["linux", "windows"]
    branches: list[str] = []
    default_branch: str = ""
    merge_from: dict[str, str] = {}


@dataclasses.dataclass(frozen=True)
class BranchSettings:
    branches: tuple[str, ...]
    default_branch: str
    merge_from: dict[str, str]


def branch_settings(item: RepositoryEntry) -> BranchSettings | None:
    if not item.get("branches"):
        return None
    return BranchSettings(tuple(item["branches"]), item["default_branch"], dict(item.get("merge_from", {})))


def branch_slug(branch: str) -> str:
    slug = re.sub(r"[^A-Za-z0-9._-]+", "-", branch).strip("-.") or "branch"
    if slug != branch:
        slug = f"{slug}-{hashlib.sha256(branch.encode('utf-8')).hexdigest()[:8]}"
    return slug


def _validate_branches(key: str, attributes: RepositoryAttributes) -> _Branches:
    if not attributes.branches:
        if attributes.default_branch or attributes.merge_from:
            raise ValueError(Check.MISTAKE.explain(f"{key}のdefault_branchとmerge_fromはbranchesを登録した場合だけ指定できる"))
        return {}
    names = attributes.branches
    if len(set(names)) != len(names):
        raise ValueError(Check.MISTAKE.explain(f"{key}のbranchesに重複がある"))
    invalid = [name for name in names if not name or name.startswith("-") or any(c.isspace() or c in ",=" for c in name)]
    if invalid:
        raise ValueError(Check.MISTAKE.explain(f"{key}のbranchesに使えない名前がある: {', '.join(map(repr, invalid))}"))
    if not attributes.default_branch:
        raise ValueError(
            Check.MISTAKE.explain(
                f"{key}はbranchesを登録する場合にdefault_branchが必要。--default-branchで系統を省略したWIの宛先にする系統を指定する"
            )
        )
    unknown = sorted({attributes.default_branch, *attributes.merge_from, *attributes.merge_from.values()} - set(names))
    if unknown:
        raise ValueError(
            Check.MISTAKE.explain(
                f"{key}のdefault_branchとmerge_fromはbranchesの名前だけを指定できる: {', '.join(unknown)}"
                f"（登録した系統: {', '.join(names)}）"
            )
        )
    if any(target == source for target, source in attributes.merge_from.items()):
        raise ValueError(Check.MISTAKE.explain(f"{key}のmerge_fromに同じ系統どうしの対応がある"))
    result: _Branches = {"branches": list(names), "default_branch": attributes.default_branch}
    if attributes.merge_from:
        result["merge_from"] = dict(attributes.merge_from)
    return result


def normalize_path(value: str) -> str:
    """未指定の空文字を保ち、パスをcwd起点の絶対パスへ揃える。"""
    if any(char in value for char in ("\n", "\r", "\0")):
        raise ValueError(Check.MISTAKE.explain("パスには改行とNULを含められない"))
    if not value:
        return ""
    caller = runtime_environment.current()
    parts = pathlib.Path(value).parts
    if caller is not None and parts[0] == "~":
        path = storage_locations.home().joinpath(*parts[1:])
    else:
        try:
            path = pathlib.Path(value).expanduser()
        except RuntimeError as error:
            raise ValueError(Check.MISTAKE.explain(f"`~`の後のユーザーがこのホストにいない: {value}")) from error
    if caller is None:
        return str(path.resolve())
    return str((path if path.is_absolute() else caller.cwd / path).resolve())


@dataclasses.dataclass(frozen=True)
class RepositoryLocation:
    repo_id: str
    worktree: pathlib.Path
    common_dir: pathlib.Path


@dataclasses.dataclass(frozen=True)
class GitStorage:
    worktree: pathlib.Path
    common_dir: pathlib.Path
    origin: str | None


def git_storage(path: pathlib.Path, *, git_options: Sequence[str] = ()) -> GitStorage | None:
    result = git.run(
        ["-C", str(path), *git_options, "rev-parse", "--show-toplevel", "--path-format=absolute", "--git-common-dir"],
        capture_output=True,
        text=True,
        check=False,
    )
    if result.returncode:
        return None
    lines = result.stdout.splitlines()
    if len(lines) != 2:
        raise ValueError(Check.MISTAKE.explain(f"Git実体を解決できない: {path}"))
    worktree, common_dir = (pathlib.Path(line).resolve() for line in lines)
    origin_result = git.run(["--git-dir", str(common_dir), "remote", "get-url", "origin"], capture_output=True, text=True)
    origin = origin_result.stdout.strip() if origin_result.returncode == 0 else None
    return GitStorage(worktree, common_dir, origin or None)


def location_of(storage: GitStorage) -> RepositoryLocation:
    # originなしのlinked worktreeも、共通ディレクトリに属する元repositoryへそろえる。
    repo_id = remote.normalize_remote_url(storage.origin) if storage.origin else str(storage.common_dir.parent)
    return RepositoryLocation(repo_id, storage.worktree, storage.common_dir)


def locate(path: pathlib.Path, *, git_options: Sequence[str] = ()) -> RepositoryLocation | None:
    storage = git_storage(path, git_options=git_options)
    return None if storage is None else location_of(storage)


def local_bare_repository(origin: str) -> pathlib.Path | None:
    if not pathlib.Path(origin).is_absolute():
        return None
    result = git.run(
        ["--git-dir", origin, "rev-parse", "--is-bare-repository", "--path-format=absolute", "--git-common-dir"],
        capture_output=True,
        text=True,
        check=False,
    )
    lines = result.stdout.splitlines()
    if result.returncode or len(lines) != 2 or lines[0] != "true":
        return None
    common_dir = pathlib.Path(lines[1]).resolve()
    return common_dir if common_dir == pathlib.Path(origin).resolve() else None


def identifier(value: str) -> tuple[str, str | None]:
    if not value.strip():
        raise ValueError(Check.MISTAKE.explain("repository識別子または実在するGit作業ツリーを指定する"))
    local_path = remote.existing_local_path(value)
    if local_path is not None or pathlib.Path(value).is_absolute() or value.startswith((".", "~")):
        normalized = normalize_path(value)
        if local_path is None:
            return normalized, None
        location = locate(pathlib.Path(normalized))
        if location is None:
            raise ValueError(Check.MISTAKE.explain(f"Git作業ツリーを解決できない: {value}"))
        return location.repo_id, str(location.worktree)
    if any(char.isspace() for char in value):
        raise ValueError(Check.MISTAKE.explain("repository識別子には空白を含められない"))
    return remote.normalize_remote_url(value), None


SHARED_ATTRIBUTES = (
    "edit",
    "platforms",
    "branches",
    "default_branch",
    "merge_from",
    "github_issues",
    "github_issue_trusted_authors",
)

"""同じprivate-notesを使う端末で共有する登録属性。  pyfltr: allow-comment"""


HOST_ATTRIBUTES = ("path", "process_loop")
SHARED_UNITS = (
    ("edit",),
    ("platforms",),
    ("branches", "default_branch", "merge_from"),
    ("github_issues", "github_issue_trusted_authors"),
)


def shared_attributes(item: RepositoryEntry) -> RepositoryEntry:
    result: RepositoryEntry = {}
    if "edit" in item:
        result["edit"] = item["edit"]
    if "platforms" in item:
        result["platforms"] = item["platforms"]
    if "branches" in item:
        result["branches"] = item["branches"]
    if "default_branch" in item:
        result["default_branch"] = item["default_branch"]
    if "merge_from" in item:
        result["merge_from"] = item["merge_from"]
    if "github_issues" in item:
        result["github_issues"] = item["github_issues"]
    if "github_issue_trusted_authors" in item:
        result["github_issue_trusted_authors"] = item["github_issue_trusted_authors"]
    return result


def host_attributes(item: RepositoryEntry) -> RepositoryEntry:
    result: RepositoryEntry = {}
    if "path" in item:
        result["path"] = item["path"]
    if "process_loop" in item:
        result["process_loop"] = item["process_loop"]
    return result


def is_shared_id(repo_id: str) -> bool:
    """正規化したリモートURLで識別でき、別端末でも同じ対象と確定できる登録かを返す。  pyfltr: allow-comment"""
    try:
        return remote.normalize_remote_url(repo_id) == repo_id
    except ValueError:
        return False


def shared_short_name_path(settings_path: pathlib.Path, repo_id: str) -> pathlib.Path:
    if not is_shared_id(repo_id):
        raise ValueError(Check.MISTAKE.explain(f"共有するリポジトリの識別子ではない: {repo_id}"))
    name = hashlib.sha256(repo_id.encode("utf-8")).hexdigest()
    return settings_path.with_name("atk-repository-short-names") / f"{name}.json"


def read_short_name(path: pathlib.Path) -> dict[str, str]:
    try:
        if path.parent.is_symlink() or path.is_symlink():
            raise ValueError(Check.DATA.explain("シンボリックリンクは使えません"))
        data = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(data, dict) or (
            data and (set(data) != {"name"} or not isinstance(data["name"], str) or not data["name"].strip())
        ):
            raise ValueError(Check.MISTAKE.explain("空でない短縮名をnameに指定する"))
        return data
    except FileNotFoundError:
        return {}
    except (OSError, ValueError) as error:
        raise ValueError(f"リポジトリの短縮名を{path}から読み取れない: {error}") from error


def _load_object(value: str) -> dict[str, Any]:
    try:
        data = json.loads(value)
    except ValueError as error:
        raise ValueError(Check.MISTAKE.explain("repositoriesはrepository識別子をキーとするJSON objectで指定する")) from error
    if not isinstance(data, dict):
        raise ValueError(Check.MISTAKE.explain("repositoriesはJSON objectで指定する"))
    return data


def parse_shared(value: str) -> Repositories:
    """共有先に保存した登録属性（pathを持たない）を検証して返す。  pyfltr: allow-comment"""
    repositories: Repositories = {}
    for key, raw in _load_object(value).items():
        if not is_shared_id(key):
            raise ValueError(Check.MISTAKE.explain(f"共有する登録は正規化したリモートURLで指定する: {key}"))
        if not isinstance(raw, dict) or "path" in raw:
            raise ValueError(Check.MISTAKE.explain(f"共有する登録{key}にはpathを含めない"))
        item = _parse_item(key, raw, None, check_paths=False, require_path=False)
        if "process_loop" not in raw:
            item.pop("process_loop")
        repositories[key] = item
    return repositories


def is_link(item: RepositoryEntry) -> bool:
    return item.keys() <= {*HOST_ATTRIBUTES, "overrides"}


def local_entries(value: str) -> dict[str, Any]:
    return _load_object(value)


def local_entries_by_id(entries: dict[str, Any]) -> dict[str, list[tuple[str, Any]]]:
    groups: dict[str, list[tuple[str, Any]]] = {}
    for key, raw in entries.items():
        try:
            repo_id, _ = identifier(key)
        except ValueError, OSError:
            repo_id = key
        groups.setdefault(repo_id, []).append((key, raw))
    return groups


def parse_local_entry(key: str, raw: Any) -> tuple[str, RepositoryEntry]:
    if isinstance(raw, dict) and is_shared_id(key) and is_link(raw):
        item: RepositoryEntry = {**raw}
        if "path" in item:
            if not isinstance(item["path"], str) or not item["path"]:
                raise ValueError(Check.MISTAKE.explain(f"{key}のpathは空でない文字列で指定する"))
            item["path"] = normalize_path(item["path"])
        if "process_loop" in item and not isinstance(item["process_loop"], bool):
            raise ValueError(Check.MISTAKE.explain(f"{key}のprocess_loopは真偽値で指定する"))
        if "overrides" in item:
            overrides = item["overrides"]
            if not isinstance(overrides, dict) or not overrides.keys() <= set(SHARED_ATTRIBUTES):
                raise ValueError(Check.MISTAKE.explain(f"{key}の端末側の上書き属性が不正"))
            item["overrides"] = shared_attributes(
                _parse_item(key, {"edit": "deny", **overrides}, None, check_paths=False, require_path=False)
            )
            if "edit" not in overrides:
                item["overrides"].pop("edit")
            if "platforms" not in overrides:
                item["overrides"].pop("platforms")
            # 空の組も、共有値を端末側で無効にする上書きとして残す。  # pyfltr: allow-comment
            if "branches" in overrides and "branches" not in item["overrides"]:
                item["overrides"]["branches"] = overrides["branches"]
            if "github_issues" in overrides and "github_issues" not in item["overrides"]:
                item["overrides"]["github_issues"] = overrides["github_issues"]
        return key, item
    repo_id, located = identifier(key)
    return repo_id, _parse_item(key, raw, located, check_paths=False, require_path=not is_shared_id(repo_id), repo_id=repo_id)


def parse_local(value: str) -> Repositories:
    repositories: Repositories = {}
    for key, raw in local_entries(value).items():
        repo_id, item = parse_local_entry(key, raw)
        if repo_id in repositories:
            raise ValueError(Check.MISTAKE.explain(f"同じrepositoryの登録が重複している: {repo_id}"))
        repositories[repo_id] = item
    return repositories


def merge(shared: Repositories, local: Repositories, short_names: dict[str, str] | None = None) -> Repositories:
    """共有に登録がある対象は共有の属性と端末の`path`・`process_loop`で、ない対象は端末側の登録で動かす。

    端末側に残る共通属性と旧形式の`overrides`は、共有へ移すまでの入力であり、共有に登録がある対象では使わない。
    共有に登録がなく`path`・`process_loop`だけを持つ端末側の記録は、
    共有側で削除した登録の残りとして使わない。  pyfltr: allow-comment
    """
    result: Repositories = {repo_id: {**shared_attributes(item), "process_loop": False} for repo_id, item in shared.items()}
    for repo_id, item in local.items():
        if repo_id in shared:
            combined = result[repo_id]
            if item.get("path"):
                combined["path"] = item["path"]
            combined["process_loop"] = item.get("process_loop", shared[repo_id].get("process_loop", False))
        elif not is_link(item):
            result[repo_id] = item.copy()
    for repo_id, short_name in (short_names or {}).items():
        if repo_id in shared:
            result[repo_id]["short_name"] = short_name
    return result


def split(repositories: Repositories) -> tuple[Repositories, Repositories]:
    shared: Repositories = {}
    local: Repositories = {}
    for repo_id, item in repositories.items():
        if not is_shared_id(repo_id):
            local[repo_id] = item.copy()
            continue
        shared[repo_id] = shared_attributes(item)
        if item.get("path") or "process_loop" in item:
            local[repo_id] = host_attributes(item)
    return shared, local


def parse(value: str, *, check_paths: bool = True) -> Repositories:
    repositories: Repositories = {}
    for key, raw in _load_object(value).items():
        repo_id, local = identifier(key)
        if repo_id in repositories:
            raise ValueError(Check.MISTAKE.explain(f"同じrepositoryの登録が重複している: {repo_id}"))
        repositories[repo_id] = _parse_item(
            key, raw, local, check_paths=check_paths, require_path=not is_shared_id(repo_id), repo_id=repo_id
        )
    return repositories


def _parse_item(
    key: str,
    raw: Any,
    local: str | None,
    *,
    check_paths: bool,
    require_path: bool,
    repo_id: str | None = None,
) -> RepositoryEntry:
    repo_id = repo_id or key
    try:
        attributes = RepositoryAttributes.model_validate(raw)
    except pydantic.ValidationError as error:
        raise ValueError(Check.MISTAKE.explain(f"{key}のrepository属性が不正: {error}")) from error
    enabled = attributes.process_loop
    platforms = attributes.platforms
    if len(set(platforms)) != len(platforms):
        raise ValueError(Check.MISTAKE.explain(f"{key}のplatformsに重複がある"))
    path = attributes.path if "path" in attributes.model_fields_set else local
    item: RepositoryEntry = {
        "edit": attributes.edit,
        "process_loop": enabled,
        "platforms": platforms,
        **_validate_branches(key, attributes),
    }
    if short_name := attributes.short_name.strip():
        item["short_name"] = short_name
    if attributes.github_issues:
        item["github_issues"] = True
    authors = attributes.github_issue_trusted_authors
    if authors is not None:
        if any(re.fullmatch(r"[A-Za-z0-9]+(?:-[A-Za-z0-9]+)*", author) is None for author in authors):
            raise ValueError(Check.MISTAKE.explain(f"{key}のgithub_issue_trusted_authorsにはGitHubのアカウント名を指定する"))
        item["github_issue_trusted_authors"] = list(dict.fromkeys(author.lower() for author in authors))
    if path is not None:
        item["path"] = normalize_path(path)
    if enabled and require_path and not item.get("path"):
        raise ValueError(Check.MISTAKE.explain(f"{key}のprocess-loop対象にはpathが必要"))
    if enabled and check_paths:
        location = locate(pathlib.Path(item["path"])) if "path" in item else None
        if location is None or location.repo_id != repo_id:
            raise ValueError(Check.MISTAKE.explain(f"{key}のprocess-loop対象には同じrepositoryの実在するworktreeのpathが必要"))
    return item
