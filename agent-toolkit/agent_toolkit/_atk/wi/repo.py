import contextlib
import datetime
import pathlib
import re
import sys
import typing

from agent_toolkit._atk import outcome as _outcome
from agent_toolkit._atk import wi_save
from agent_toolkit._atk.wi.constants import WI_STATES, unrepairable_entry_next_action
from agent_toolkit._atk.wi.layout import entry_state_of, iter_entry_paths, unique_dated_entry_path
from agent_toolkit._common.next_action import for_error, recover_from_failure
from agent_toolkit._common.rejection import Check
from agent_toolkit._git import command as _git_command
from agent_toolkit._git import remote as _git_remote
lazy from agent_toolkit._atk import config_repositories, config_settings
lazy from agent_toolkit._atk.wi import attachment_references, attachments, lease, restore
lazy from agent_toolkit._atk.wi import entries as _wi_entries
lazy from agent_toolkit._atk.wi import filenames as _wi_filenames
lazy from agent_toolkit._atk.wi import frontmatter as _frontmatter
lazy from agent_toolkit._atk.wi import sync as _wi_sync
lazy from agent_toolkit._atk.wi import web_input as _wi_web_input
lazy from agent_toolkit._atk.wi.formatters import parse_target_repo, parse_type
lazy from agent_toolkit._atk.wi.web_input import WebInputError

TARGET_REPO_ALL = "all"

_TARGET_REPO_NEXT_ACTION = "`--target-repo`へローカルworktreeのパス、リモートURL、登録済みの短縮名のどれかを指定して再実行する"


def _entry_in_directory(private_notes: pathlib.Path, directory: pathlib.Path, filename: str) -> pathlib.Path:
    normalized = _wi_filenames.validate_filename(filename, directory).name
    if directory.name in WI_STATES:
        dated = unique_dated_entry_path(private_notes, normalized)
        if dated is not None:
            return dated if entry_state_of(dated) == directory.name else directory / normalized
        return next(
            (
                path
                for path in iter_entry_paths(private_notes)
                if path.name == normalized and entry_state_of(path) == directory.name
            ),
            directory / normalized,
        )
    return directory / normalized


def resolve_local_worktree(value: str | None) -> pathlib.Path:
    if value is not None:
        local_path = _git_remote.existing_local_path(value)
        if local_path is None:
            _outcome.report_failure(
                f"ローカルパスとして存在しない: {value}", next_action="実在するローカルパスを指定する", check=Check.MISTAKE
            )
            sys.exit(2)
        return local_path.resolve()

    result = _git_command.run(["rev-parse", "--show-toplevel"], capture_output=True, text=True, check=False)
    if result.returncode != 0:
        _outcome.report_failure(
            "git rev-parse --show-toplevel が失敗した",
            next_action=f"gitリポジトリ内で実行するか、{_TARGET_REPO_NEXT_ACTION}",
        )
        sys.exit(2)
    return pathlib.Path(result.stdout.strip())


def _origin_url(worktree: pathlib.Path) -> str:
    url = _git_remote.origin_url(worktree)
    if url is None:
        raise WebInputError(
            f"リモートURLを取得できない（git remote get-url origin）: {worktree}",
            next_action=(
                f"{_in_worktree(worktree, 'git remote add origin <URL>')}を実行してoriginを設定するか、"
                f"{_TARGET_REPO_NEXT_ACTION}"
            ),
        )
    return url


def _warn_non_origin_remote(repo_id: str, cwd: pathlib.Path | None) -> None:
    worktree = pathlib.Path.cwd() if cwd is None else cwd
    origin = _git_remote.origin_url(worktree)
    if origin is None:
        return
    try:
        origin_id = _git_remote.normalize_remote_url(origin)
    except ValueError:
        return
    if repo_id == origin_id:
        return
    result = _git_command.run(
        ["-C", str(worktree), "config", "--get-regexp", r"^remote\..*\.url$"],
        capture_output=True,
        text=True,
        check=False,
    )
    if result.returncode != 0:
        return
    for line in result.stdout.splitlines():
        key, _, url = line.partition(" ")
        name = key.removeprefix("remote.").removesuffix(".url")
        if name == "origin":
            continue
        try:
            remote_id = _git_remote.normalize_remote_url(url)
        except ValueError:
            continue
        if repo_id == remote_id:
            _outcome.report_warning(
                f"target_repoがorigin以外のリモート{name}に一致する: {repo_id}（origin: {origin_id}）",
                next_action="指定先を受理して続行します。意図した投入先かを確認してください",
                source="wi-non-origin-target",
            )
            return


def _registered_repo_id(name: str) -> str | None:
    if re.search(r"[/\\:]", name) is not None:
        return None
    try:
        repositories = config_settings.repository_settings(check_paths=False, read_only=True)
    except ValueError as exc:
        raise _wi_web_input.web_input_error_from(exc, next_action=_TARGET_REPO_NEXT_ACTION) from exc
    wanted = name.strip().casefold()
    found = sorted(
        repo_id
        for repo_id, item in repositories.items()
        if config_repositories.is_shared_id(repo_id)
        and wanted in {repo_id.rpartition("/")[2].casefold(), item.get("short_name", "").casefold()}
    )
    if len(found) > 1:
        raise WebInputError(
            Check.MISTAKE.explain(f"登録済みの複数のリポジトリに当たる名前: {name}（{'、'.join(found)}）"),
            next_action="`--target-repo`へ、候補のどれかの識別子を指定して再実行する",
        )
    return found[0] if found else None


def resolve_repo_id_or_raise(value: str | None, *, cwd: pathlib.Path | None = None, warn_non_origin: bool = False) -> str:
    if value is not None:
        local_path = _git_remote.existing_local_path(value)
        if local_path is not None:
            local_path = local_path.resolve()
            try:
                return _git_remote.normalize_remote_url(_origin_url(local_path))
            except ValueError as exc:
                raise _wi_web_input.web_input_error_from(exc, next_action=_TARGET_REPO_NEXT_ACTION) from exc
        try:
            repo_id = _git_remote.normalize_remote_url(value)
        except ValueError as exc:
            if (registered := _registered_repo_id(value)) is not None:
                return registered
            raise WebInputError(
                Check.MISTAKE.explain(f"パスが存在せずリモートURLとしても解析できない: {value}"),
                next_action=_TARGET_REPO_NEXT_ACTION,
            ) from exc
        if warn_non_origin:
            _warn_non_origin_remote(repo_id, cwd)
        return repo_id

    if cwd is None:
        cwd = resolve_local_worktree(None)
    try:
        return _git_remote.normalize_remote_url(_origin_url(cwd))
    except ValueError as exc:
        raise _wi_web_input.web_input_error_from(exc, next_action=_TARGET_REPO_NEXT_ACTION) from exc


def resolve_repo_id(value: str | None, *, cwd: pathlib.Path | None = None, warn_non_origin: bool = False) -> str:
    try:
        return resolve_repo_id_or_raise(value, cwd=cwd, warn_non_origin=warn_non_origin)
    except WebInputError as error:
        _outcome.report_failure(error.reason, next_action=error.next_action)
        sys.exit(2)


def detect_current_repo_id() -> str | None:
    toplevel = _git_command.run(["rev-parse", "--show-toplevel"], capture_output=True, text=True, check=False)
    if toplevel.returncode != 0:
        return None
    url = _git_remote.origin_url(toplevel.stdout.strip())
    if url is None:
        return None
    try:
        return _git_remote.normalize_remote_url(url)
    except ValueError:
        return None


def resolve_add_target(value: str | None) -> tuple[str, pathlib.Path | None]:
    if value is None:
        local_worktree = resolve_local_worktree(None)
        return resolve_repo_id(None, cwd=local_worktree), local_worktree

    local_path = _git_remote.existing_local_path(value)
    if local_path is not None:
        local_worktree = local_path.resolve()
        result = _git_command.run(
            ["-C", str(local_worktree), "rev-parse", "--is-inside-work-tree"], capture_output=True, text=True, check=False
        )
        if result.returncode != 0 or result.stdout.strip() != "true":
            _outcome.report_failure(
                f"ローカルworktreeではない: {local_worktree}",
                next_action="Gitの作業ツリーのパスを指定して再実行する",
                check=Check.MISTAKE,
            )
            sys.exit(2)
        return _worktree_origin_repo_id(local_worktree), local_worktree

    return resolve_repo_id(value, warn_non_origin=True), None


def _worktree_origin_repo_id(worktree: pathlib.Path) -> str:
    url = _git_remote.origin_url(worktree)
    if url is None:
        _outcome.report_failure(
            f"作業ツリーにoriginが設定されていない: {worktree}（対象リポジトリはoriginのURLから識別する）",
            next_action=(
                f"{_in_worktree(worktree, 'git remote add origin <URL>')}を実行して対象を識別できるURL"
                "（例: https://github.com/<owner>/<repo>）を設定し、同じコマンドを再実行する"
            ),
            check=Check.MISTAKE,
        )
        sys.exit(2)
    try:
        return _git_remote.normalize_remote_url(url)
    except ValueError:
        _outcome.report_failure(
            f"作業ツリーのoriginを対象リポジトリの識別子へ変換できない: {url}（{worktree}）",
            next_action=(
                f"{_in_worktree(worktree, 'git remote set-url origin <URL>')}を実行してoriginを"
                "`<ホスト>/<owner>/<repo>`を表すURL（https・ssh・scp形式）へ直し、同じコマンドを再実行する。"
                "ローカルのベアリポジトリへ送るときは`remote.origin.pushurl`へ設定する"
            ),
            check=Check.MISTAKE,
        )
        sys.exit(2)


def _in_worktree(worktree: pathlib.Path, command: str) -> str:
    """パスをコマンドへ埋め込むと、空白や`&`を含むパスで実行するシェル（POSIXシェル・PowerShell・cmd.exe）ごとに
    引用が要るため。 pyfltr: allow-comment(判断の理由)
    """
    return f"作業ツリー（{worktree}）の中で`{command}`"


def resolve_head_commit(local_worktree: pathlib.Path, *, revision: str = "HEAD") -> str:
    result = _git_command.run(
        ["-C", str(local_worktree), "rev-parse", "--verify", f"{revision}^{{commit}}"],
        capture_output=True,
        text=True,
        check=False,
    )
    if result.returncode != 0:
        detail = result.stderr.strip()
        suffix = f": {detail}" if detail else ""
        _outcome.report_failure(
            f"HEADコミットを取得できない（git rev-parse --verify {revision}^{{commit}}）{suffix}",
            next_action=(
                f"{_in_worktree(local_worktree, 'git log -1')}を実行してコミットが1件以上あるか確認し、"
                "無い場合は最初のコミットを作成してから再実行する"
                if revision == "HEAD"
                else f"{_in_worktree(local_worktree, 'git fetch origin')}を実行して"
                "宛先のリモートブランチを取得してから再実行する"
            ),
        )
        sys.exit(2)
    commit = result.stdout.strip()
    if re.fullmatch(r"(?:[0-9a-f]{40}|[0-9a-f]{64})", commit) is None:
        _outcome.report_failure(
            f"HEADコミットが40桁または64桁OIDではない: {commit!r}",
            next_action=recover_from_failure(
                component="GitのHEAD",
                evidence="Gitの診断と元の出力",
                first_step=f"{_in_worktree(local_worktree, 'git rev-parse HEAD')}の出力が有効なOIDか確認する",
                retry="有効なOIDを確認してから未反映の処理を再試行する",
            ),
            check=Check.MISTAKE,
        )
        sys.exit(2)
    return commit


def verify_target_repo_content(
    path: pathlib.Path, content: str, normalized_expected: str | None, *, edited: bool = False
) -> None:
    if normalized_expected is None:
        return
    actual = parse_target_repo(content)
    if actual == "(unknown)":
        _outcome.report_failure(
            f"frontmatterにtarget_repoが無い: {path}",
            next_action=(
                "編集後のfrontmatterに元のtarget_repoを戻して再実行する"
                if edited
                else unrepairable_entry_next_action(path.name)
            ),
            check=Check.MISTAKE,
        )
        sys.exit(2)
    normalized_actual = _git_remote.resolve_repo_identifier(actual)
    if normalized_actual != normalized_expected:
        _outcome.report_failure(
            f"target_repoが一致しない: 期待={normalized_expected} 実際={normalized_actual} ファイル={path}",
            next_action=(
                "編集後のtarget_repoを指定した宛先に戻して再実行する"
                if edited
                else f"実際の値で`--target-repo={normalized_actual}`を指定し直すか、別リポジトリの項目か確認する"
            ),
            check=Check.MISTAKE,
        )
        sys.exit(2)


def edit_entry(
    private_notes: pathlib.Path,
    *,
    directory: pathlib.Path,
    filename: str,
    content: str,
    target_repo: str | None,
    storage: _wi_sync.Storage,
    expected_content: str | None,
    commit_message: str,
    content_validator: typing.Callable[[str, str], None] | None = None,
    content_transformer: typing.Callable[[str, str], str] | None = None,
    finalized_content: dict[str, str] | None = None,
    draft: attachment_references.Draft | None = None,
    attachment_changes: attachments.Changes | None = None,
) -> bool:
    with (
        storage.mutation(private_notes, push_pending=True) as mutation,
        restore.restored(private_notes, [filename]) as restoration,
    ):
        path = _entry_in_directory(private_notes, directory, filename)
        if not path.is_file():
            raise FileNotFoundError(filename)
        previous = _frontmatter.decode_entry_text(path.read_bytes())
        content = _frontmatter.normalize_newlines(content)
        normalized_target_repo = resolve_repo_id(target_repo) if target_repo is not None else None
        verify_target_repo_content(path, previous, normalized_target_repo)
        if expected_content is not None and previous != expected_content:
            raise RuntimeError("編集中に他プロセスが対象を変更しました")
        if content_validator is not None:
            content_validator(previous, content)
        if content_transformer is not None:
            content = content_transformer(previous, content)
        if content_validator is not None:
            content_validator(previous, content)
        if finalized_content is not None:
            finalized_content["content"] = content
        if draft is not None:
            attachment_changes = draft.changes(private_notes, path.name)
        if previous == content and attachment_changes is None:
            return False
        lease.check_expired_owner(private_notes, filename)
        previous_type = _wi_entries.entry_type_of(path, previous)
        new_type = parse_type(content)
        if new_type != previous_type:
            _outcome.report_failure(
                f"typeは変更も欠落もできない（現在値: {previous_type}）: {filename}",
                next_action="frontmatterのtypeを元の値へ戻して再実行する",
                check=Check.MISTAKE,
            )
            sys.exit(2)
        if path.parent.name not in WI_STATES:
            entry_state_of(path, content)
        if attachment_changes is None:
            _frontmatter.write_entry_text(path, content)
            changed = restoration.changes([path])
        else:
            with attachment_changes.applied(private_notes, path.name):
                _frontmatter.write_entry_text(path, content)
                changed = restoration.changes([path])
            changed += attachment_changes.relative_paths(private_notes)
        mutation.commit(commit_message, changed)
    return True


def _check_append_snapshot(
    path: pathlib.Path,
    *,
    previous_bytes: bytes,
    content: bytes,
    target_repo: str | None,
    expected_content: bytes | None,
    content_validator: typing.Callable[[str, str], None] | None = None,
    finalized_content: dict[str, str] | None = None,
) -> bool:
    previous = _frontmatter.decode_entry_text(previous_bytes)
    updated = _frontmatter.decode_entry_text(content)
    normalized_target_repo = resolve_repo_id(target_repo) if target_repo is not None else None
    verify_target_repo_content(path, previous, normalized_target_repo)
    if expected_content is not None and previous_bytes != expected_content:
        raise RuntimeError("編集中に他プロセスが対象を変更しました")
    if content_validator is not None:
        content_validator(previous, updated)
    if finalized_content is not None:
        finalized_content["content"] = updated
    if previous_bytes == content:
        return False
    previous_type = _wi_entries.entry_type_of(path, previous)
    new_type = parse_type(updated)
    if new_type != previous_type:
        _outcome.report_failure(
            f"typeは変更も欠落もできない（現在値: {previous_type}）: {path.name}",
            next_action="frontmatterのtypeを元の値へ戻して再実行する",
            check=Check.MISTAKE,
        )
        sys.exit(2)
    return True


def append_entry(
    private_notes: pathlib.Path,
    *,
    directory: pathlib.Path,
    filename: str,
    content: bytes,
    target_repo: str | None,
    storage: _wi_sync.Storage,
    expected_content: bytes | None,
    commit_message: str,
    content_validator: typing.Callable[[str, str], None] | None = None,
    finalized_content: dict[str, str] | None = None,
    dry_run: bool = False,
    history: list[str] | None = None,
    draft: attachment_references.Draft | None = None,
) -> bool:
    def check(path: pathlib.Path) -> bool:
        if not path.is_file():
            raise FileNotFoundError(filename)
        return _check_append_snapshot(
            path,
            previous_bytes=path.read_bytes(),
            content=content,
            target_repo=target_repo,
            expected_content=expected_content,
            content_validator=content_validator,
            finalized_content=finalized_content,
        )

    def save(path: pathlib.Path) -> list[str]:
        changed = check(path)
        if not history:
            if not changed or dry_run:
                return []
            wi_save.write(path, content)
            return [str(path.relative_to(private_notes))]
        try:
            return attachments.write_histories(
                private_notes,
                {path: content} if changed else {},
                {filename: history},
                datetime.datetime.now(datetime.UTC),
                dry_run=dry_run,
            )
        except ValueError as error:
            raise WebInputError(str(error), next_action=for_error(error, hint="添付と追記内容も確かめる")) from error

    if dry_run:
        save(_entry_in_directory(private_notes, directory, filename))
        if draft is not None:
            draft.changes(private_notes, filename)
        return False
    with storage.mutation(private_notes) as mutation:
        path = _entry_in_directory(private_notes, directory, filename)
        attached = draft.changes(private_notes, filename) if draft is not None else None
        with attached.applied(private_notes, filename) if attached is not None else contextlib.nullcontext():
            changed = save(path)
        if attached is not None:
            changed += attached.relative_paths(private_notes)
        if not changed:
            return False
        mutation.commit(commit_message, changed)
    return True
