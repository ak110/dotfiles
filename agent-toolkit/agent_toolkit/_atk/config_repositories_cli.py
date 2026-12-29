from __future__ import annotations

import argparse
import dataclasses
import json
import pathlib
import sys
from typing import Any

from agent_toolkit._atk import (
    config_local_migration,
    config_repositories,
    config_repository_readers,
    config_settings,
    config_shared_migration,
    help_text,
    outcome,
    publisher,
)
from agent_toolkit._atk.environment import is_human_terminal
from agent_toolkit._common.next_action import ActionableError
from agent_toolkit._common.rejection import Check
from agent_toolkit._git import command as git


@dataclasses.dataclass(frozen=True)
class _ShortNameSaved:
    repo: str


def build_parser(sub: argparse._SubParsersAction) -> None:
    parser = help_text.add_command(sub, "repos", **help_text.HELP["atk config repos"])
    commands = help_text.add_subcommands(parser, dest="repos_subcommand", required=True)
    for name in ("add", "set", "remove", "list"):
        command = help_text.add_command(commands, name, **help_text.HELP[f"atk config repos {name}"])
        if name == "list":
            command.add_argument("--json", action="store_true", help="登録をJSONで表示する")
            continue
        command.add_argument("repo", metavar="REPO", help="originのURL・host/owner/repository・ローカルworktreeのパス。")
        if name == "remove":
            continue
        if name == "set":
            command.add_argument(
                "--publisher", metavar="here|USER@HOST", help="全端末で共有する公開担当を変更する。他の属性とは別に指定する。"
            )
            command.add_argument(
                "--user-instruction", action="store_true", help="ユーザーから公開担当の変更を指示されたときだけ付ける。"
            )
        command.add_argument("--edit", choices=("allow", "awi", "deny"), required=name == "add", help="編集可否。addでは必須。")
        command.add_argument("--short-name", help="リポジトリの短縮名。画面でリポジトリを表す名前に使う。空文字列で解除する。")
        command.add_argument("--path", help="ローカルworktreeのパス。相対パスと~は絶対パスへ解決する。")
        command.add_argument(
            "--process-loop",
            action=argparse.BooleanOptionalAction,
            default=None,
            help="process-loopの対象か。対象にはpathが必要。",
        )
        command.add_argument(
            "--github-issues",
            action=argparse.BooleanOptionalAction,
            default=None,
            help="公開GitHubリポジトリのIssueとPRをprocess-loopで取り込む。既定は無効。",
        )
        command.add_argument(
            "--github-issue-trusted-authors",
            help="Issueを自動投入するアカウントをカンマ区切りで指定する。空文字列は誰も信頼せず、既定値に戻すには@defaultを指定する。",
        )
        command.add_argument("--platforms", help="検証OSをlinux,windowsのカンマ区切りで指定する。省略時は両方。")
        command.add_argument(
            "--branches",
            help="継続して作業が入るoriginのブランチをカンマ区切りで指定する。空文字列でブランチの登録を外す。",
        )
        command.add_argument(
            "--default-branch", help="ブランチを省略したWIの宛先にするブランチ。--branchesに挙げた名前を指定する。"
        )
        command.add_argument(
            "--merge-from",
            help="リリース前に取り込むブランチを<取り込む側>=<取り込み元>のカンマ区切りで指定する。空文字列で外す。",
        )


def update_repositories(
    args: argparse.Namespace, *, settings_form: bool = False
) -> str | config_repositories.Repositories | _ShortNameSaved:
    if args.repos_subcommand == "list":
        return config_settings.repository_settings(check_paths=False)
    stored = config_settings.load_config_strict()
    raw = stored.get("repositories", "{}")
    if not isinstance(raw, str):
        raise ValueError(Check.MISTAKE.explain("repositoriesの保存値はJSON文字列で指定する"))
    local = config_repositories.parse_local(raw)
    shared = _shared_repositories()
    repositories = config_repositories.merge(shared, local)
    repo_id, located = config_repositories.identifier(args.repo)
    exists = repo_id in repositories
    _require_editable_entry(shared, repo_id)
    if args.repos_subcommand == "add" and exists:
        change = "一覧にあるこのリポジトリの登録で" if settings_form else "`atk config repos set`で"
        raise ValueError(Check.MISTAKE.explain(f"登録済み: {repo_id}。{change}属性を変更する"))
    if args.repos_subcommand == "add" and located is None and pathlib.Path(repo_id).is_absolute():
        raise ActionableError(
            Check.MISTAKE.explain(f"repoに指定したパスが存在しない: {repo_id}"),
            next_action="実在するGit作業ツリーのパスか、リポジトリのURLを指定する",
        )
    if args.repos_subcommand != "add" and not exists:
        raise ValueError(Check.MISTAKE.explain(f"未登録: {repo_id}。現在の登録: {', '.join(repositories) or 'なし'}"))
    if (destination := getattr(args, "publisher", None)) is not None:
        if any(
            getattr(args, key, None) is not None
            for key in (*config_repositories.SHARED_ATTRIBUTES, "short_name", "path", "process_loop")
        ):
            raise ValueError(Check.MISTAKE.explain("--publisherは他の属性とは別に指定する"))
        publisher.set_publisher(repo_id, destination, user_instruction=args.user_instruction)
        return repo_id
    item: config_repositories.RepositoryEntry | None = None
    if args.repos_subcommand != "remove":
        draft: dict[str, Any] = dict(repositories.get(repo_id, {"process_loop": False, "platforms": ["linux", "windows"]}))
        if args.edit is not None:
            draft["edit"] = args.edit
        if (short_name := getattr(args, "short_name", None)) is not None:
            draft["short_name"] = short_name
        if args.path is not None:
            draft["path"] = args.path
        elif args.repos_subcommand == "add" and located:
            draft["path"] = located
        if args.process_loop is not None:
            draft["process_loop"] = args.process_loop
        if args.platforms is not None:
            draft["platforms"] = args.platforms.split(",")
        if args.github_issues is not None:
            draft["github_issues"] = args.github_issues
        if args.github_issue_trusted_authors is not None:
            authors = args.github_issue_trusted_authors
            draft["github_issue_trusted_authors"] = (
                None if authors == "@default" else [name.strip() for name in authors.split(",")] if authors else []
            )
        _apply_branch_arguments(args, draft)
        if not draft.get("path"):
            draft.pop("path", None)
        normalized = json.loads(config_settings.normalize_setting("repositories", json.dumps({repo_id: draft})))
        validated: config_repositories.RepositoryEntry = normalized[next(iter(normalized))]
        if args.process_loop is True and not validated.get("path"):
            raise ValueError(
                Check.MISTAKE.explain(f"{repo_id}をこの端末のprocess-loopの対象にするには、pathにクローンのパスを指定する")
            )
        item = validated
    shareable = config_repositories.is_shared_id(repo_id)
    shared_path = config_shared_migration.shared_write_path() if shareable else None
    before = repositories.get(repo_id, {})
    shared_fields = {key for key in config_repositories.SHARED_ATTRIBUTES if getattr(args, key, None) is not None}
    fields = {key for unit in config_repositories.SHARED_UNITS if set(unit) & shared_fields for key in unit}
    changes_shared = args.repos_subcommand != "set" or bool(fields)
    if shared_path is not None and item is not None and repo_id not in shared:
        changes_shared = True
    short_name_argument = getattr(args, "short_name", None)
    if (
        args.repos_subcommand == "set"
        and item is not None
        and shared_path is not None
        and short_name_argument is not None
        and repo_id in shared
        and all(item.get(key) == shared[repo_id].get(key) for key in fields)
        and all(item.get(key) == before.get(key) for key in config_repositories.HOST_ATTRIBUTES)
    ):
        alias = config_repositories.shared_short_name_path(shared_path, repo_id)
        _save_short_name(shared_path, alias, repo_id, item.get("short_name"))
        return _ShortNameSaved(repo_id)

    if item is not None:
        if args.repos_subcommand == "add" or (shareable and (args.path is not None or args.process_loop)):
            _require_matching_origin(repo_id, item.get("path"))
        if args.branches is not None:
            _require_remote_branches(repo_id, item)
    corrected_path = (
        item.get("path")
        if (
            shareable
            and not changes_shared
            and short_name_argument is None
            and args.path
            and args.process_loop is None
            and item is not None
        )
        else None
    )
    if shared_path is not None and corrected_path is None:
        operation = {"add": "追加", "remove": "削除"}.get(args.repos_subcommand, "変更")
        short_name_retry = None
        if short_name_argument is not None:
            short_name_retry = ""
            if operation == "変更":
                short_name_retry = (
                    "短縮名だけを先に保存するには、ほかの入力を元に戻して「保存」を押してください。"
                    if settings_form
                    else "短縮名だけを保存するには、変更の指定を --short-name だけにして実行してください。"
                )
        config_repository_readers.require_compatible_readers(operation, short_name_retry=short_name_retry)
    if shared_path is not None and changes_shared:
        attributes = None if item is None else config_repositories.shared_attributes(item)
        config_shared_migration.update_shared_settings(
            shared_path,
            lambda current: _with_shared_entry(current, repo_id, attributes, fields if repo_id in shared else None),
        )
    if shared_path is not None:
        alias = config_repositories.shared_short_name_path(shared_path, repo_id)
        if short_name_argument is not None or (item is None and alias.exists()):
            name = item.get("short_name") if item is not None else None
            _save_short_name(shared_path, alias, repo_id, name)

    path = config_settings.config_file_path()
    with config_settings.local_config_lock(path):
        latest = config_settings.load_config_strict()
        entries = config_repositories.local_entries(latest.get("repositories", "{}"))
        matches = config_repositories.local_entries_by_id(entries).get(repo_id, [])
        if len(matches) > 1:
            raise ActionableError(
                Check.MISTAKE.explain(f"同じリポジトリの端末登録が重複している: {repo_id}"),
                next_action=f"{path}の`repositories`から、片方の登録を消す",
            )
        old_key, current = matches[0] if matches else (repo_id, None)
        if corrected_path is not None and isinstance(current, dict):
            config_repositories.parse_local_entry(old_key, current)
            entries[old_key] = {**current, "path": corrected_path}
        elif shared_path is None:
            if item is None:
                entries.pop(old_key, None)
            else:
                entries.pop(old_key, None)
                entries[repo_id] = item
        elif item is None:
            entries.pop(old_key, None)
        elif args.repos_subcommand == "add" or args.path is not None or args.process_loop is not None:
            if corrected_path is not None:
                config_repository_readers.require_compatible_readers()
            entry = config_repositories.parse_local_entry(old_key, current)[1] if matches else {}
            entry = config_repositories.host_attributes(entry)
            if args.path is not None or args.repos_subcommand == "add":
                if item.get("path"):
                    entry["path"] = item["path"]
                else:
                    entry.pop("path", None)
            if args.process_loop is not None:
                entry["process_loop"] = args.process_loop
            elif "process_loop" not in entry:
                entry["process_loop"] = before.get("process_loop", False)
            entries.pop(old_key, None)
            entries[repo_id] = entry
        if entries != config_repositories.local_entries(latest.get("repositories", "{}")):
            config_settings.write_config_locked(path, {**latest, "repositories": json.dumps(entries, ensure_ascii=False)})
    return repo_id


def _shared_repositories() -> config_repositories.Repositories:
    path = config_settings.shared_settings_path(fetch_if_stale=True)
    shared = config_settings.load_shared_settings(path).get("repositories") if path is not None else None
    return config_repositories.parse_shared(shared) if shared is not None else {}


def _save_short_name(shared_path: pathlib.Path, alias: pathlib.Path, repo_id: str, short_name: str | None) -> None:
    def update_name(_current: dict[str, str]) -> dict[str, str]:
        if short_name:
            current = config_settings.load_shared_settings(shared_path).get("repositories", "{}")
            if repo_id not in config_repositories.parse_shared(current):
                raise ActionableError(
                    Check.MISTAKE.explain(f"共有側に登録がない: {repo_id}"), next_action="このリポジトリを登録し直す"
                )
            return {"name": short_name}
        return {}

    config_shared_migration.update_shared_settings(
        alias, update_name, read_values=config_repositories.read_short_name, notes_root=shared_path.parent
    )


def _require_editable_entry(shared: config_repositories.Repositories, repo_id: str) -> None:
    if repo_id in shared and not shared[repo_id]:
        raise ValueError(
            Check.MISTAKE.explain(f"{repo_id}にはこのバージョンで扱えない属性があるため、atkを更新してから変更する")
        )


def _with_shared_entry(
    shared: dict[str, str],
    repo_id: str,
    attributes: config_repositories.RepositoryEntry | None,
    fields: set[str] | None,
) -> dict[str, str]:
    existing = config_repositories.parse_shared(shared.get("repositories", "{}"))
    _require_editable_entry(existing, repo_id)
    repositories: dict[str, object] = dict(existing)
    if attributes is None:
        repositories.pop(repo_id, None)
    elif fields is None:
        if repo_id in repositories:
            raise ActionableError(
                Check.MISTAKE.explain(f"別の端末が先に登録した: {repo_id}"),
                next_action="登録の一覧を読み直し、変えたい属性だけを変更する",
            )
        repositories[repo_id] = attributes
    elif fields:
        if repo_id not in repositories:
            raise ValueError(Check.MISTAKE.explain(f"共有設定から登録が消えた: {repo_id}。リポジトリを登録し直す"))
        repositories[repo_id] = {key: value for key, value in existing[repo_id].items() if key not in fields} | {
            key: value for key, value in attributes.items() if key in fields
        }
    if repo_id in repositories:
        config_repositories.parse_shared(json.dumps({repo_id: repositories[repo_id]}))
    return {**shared, "repositories": json.dumps(repositories, ensure_ascii=False, sort_keys=True)}


def _require_matching_origin(repo_id: str, path: str | None) -> None:
    if not path:
        return
    location = config_repositories.locate(pathlib.Path(path))
    if location is None or location.repo_id != repo_id:
        found = "Git作業ツリーではない" if location is None else f"originは{location.repo_id}"
        wanted = "同じoriginのクローン"
        if not config_repositories.is_shared_id(repo_id):
            found = "Git作業ツリーではない" if location is None else f"{location.repo_id}のもの"
            wanted = "同じリポジトリの作業ツリー"
        raise ValueError(Check.MISTAKE.explain(f"{path}は{repo_id}のクローンではない（{found}）。{wanted}を指定する"))


def dispatch(args: argparse.Namespace) -> None:
    result = update_repositories(args)
    if isinstance(result, dict):
        if args.json or not is_human_terminal(sys.stdout):
            rows = {repo: dict(entry) for repo, entry in result.items()}
            for repo, row in rows.items():
                if owner := publisher.get_publisher(repo):
                    row["publisher"] = dataclasses.asdict(owner)
            print(json.dumps(rows, ensure_ascii=False, indent=2))
        elif result:
            _print_repositories(result, config_settings.repository_scopes(), config_local_migration.notices())
        else:
            print("登録済みのリポジトリはない。")
    elif isinstance(result, _ShortNameSaved):
        outcome.report_success(f"短縮名を保存した: {result.repo}")
    else:
        outcome.report_success(f"リポジトリ登録を更新した: {result}")


def _print_repositories(
    repositories: config_repositories.Repositories, scopes: dict[str, str], notices: list[dict[str, str]]
) -> None:
    edit = {"allow": "可", "awi": "AWIのみ", "deny": "不可"}
    for repo, entry in sorted(repositories.items()):
        print(repo)
        if (scope := scopes.get(repo, "shared")) != "shared":
            print(f"  保存先: {config_settings.REPOSITORY_SCOPE_LABELS[scope]}")
        if owner := publisher.get_publisher(repo):
            print(f"  publisher: {owner}")
        if short_name := entry.get("short_name"):
            print(f"  短縮名: {short_name}")
        print(f"  編集: {edit[entry['edit']]} / process-loop: {'対象' if entry['process_loop'] else '対象外'}")
        print(f"  検証OS: {', '.join(entry['platforms'])}")
        if path := entry.get("path"):
            print(f"  作業ツリー: {path}")
        else:
            print(f"  この端末には未登録: atk config repos set {repo} --path <clone>")
        if branches := entry.get("branches"):
            print(f"  ブランチ: {', '.join(branches)}（省略時: {entry['default_branch']}）")
        for target, source in entry.get("merge_from", {}).items():
            print(f"  リリース前の取込: {source} → {target}")
        if entry.get("github_issues"):
            print("  GitHub Issue・PRの取込: 有効")
        if (authors := entry.get("github_issue_trusted_authors")) is not None:
            print(f"  Issueの自動投入を許す投稿者: {', '.join(authors) or 'なし'}")
        for notice in notices:
            if notice.get("target") == repo:
                print(f"  共有設定への移行: {notice.get('detail', '')}")


def _apply_branch_arguments(args: argparse.Namespace, item: dict[str, Any]) -> None:
    if args.branches is not None:
        names = [name.strip() for name in args.branches.split(",") if name.strip()]
        if names:
            item["branches"] = names
        else:
            for key in ("branches", "default_branch", "merge_from"):
                item.pop(key, None)
    if args.default_branch is not None:
        item["default_branch"] = args.default_branch
    if args.merge_from is not None:
        pairs = [pair.strip() for pair in args.merge_from.split(",") if pair.strip()]
        mapping: dict[str, str] = {}
        for pair in pairs:
            target, separator, source = pair.partition("=")
            if not separator or not target.strip() or not source.strip():
                raise ValueError(Check.MISTAKE.explain(f"merge_fromは<取り込む側>=<取り込み元>の形で指定する: {pair}"))
            mapping[target.strip()] = source.strip()
        if mapping:
            item["merge_from"] = mapping
        else:
            item.pop("merge_from", None)


def _require_remote_branches(repo_id: str, item: config_repositories.RepositoryEntry) -> None:
    settings = config_repositories.branch_settings(item)
    if settings is None:
        return
    path = item.get("path")
    if not path:
        raise ValueError(Check.MISTAKE.explain(f"{repo_id}のブランチを登録するには、pathにローカルのworktreeを指定する"))
    result = git.run(
        ["-C", path, "ls-remote", "--heads", "origin", *(f"refs/heads/{name}" for name in settings.branches)],
        capture_output=True,
        text=True,
        check=False,
    )
    if result.returncode:
        raise ValueError(
            Check.MISTAKE.explain(
                f"originのブランチを照会できない: {result.stderr.strip()}。"
                f"`git -C {path} ls-remote --heads origin`が成功する状態にして再実行する"
            )
        )
    present = {line.split("\t", 1)[1].removeprefix("refs/heads/") for line in result.stdout.splitlines() if "\t" in line}
    missing = [name for name in settings.branches if name not in present]
    if missing:
        raise ValueError(
            Check.MISTAKE.explain(
                f"originに無いブランチは登録できない: {', '.join(missing)}。"
                f"originへブランチをプッシュするか、`git -C {path} branch -r`で名前を確かめてbranchesを直す"
            )
        )
