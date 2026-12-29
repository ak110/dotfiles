"""ローカル導入用マーケットプレイスの配布物を公開ごとの不変ディレクトリへ置き、旧バージョンを回収する。

コミットのGitオブジェクトからの配布物の原本の読み取りと、追跡先との関係の判定も持つ。
設計は`docs/development/design-hosts.md`「ローカル導入用マーケットプレイスの公開」にある。
pyfltr: allow-comment(判断の理由)
"""

import contextlib
import datetime
import hashlib
import io
import json
import logging
import os
import shutil
import stat
import subprocess
import tarfile
import time
from collections.abc import Iterable
from concurrent import futures
from pathlib import Path

from agent_toolkit._common import plugin_root_leases, private_directory, published_distribution, service_distribution

from pytools._internal import claude_plugin_references, common, log_format, winutils

logger = logging.getLogger(__name__)
_WINDOWS = os.name == "nt"
_RENAME_RETRY_SECONDS = 1.0
MARKETPLACE_SOURCE = Path(".claude-plugin/marketplace.json")
MARKETPLACE_TARGET = Path(".agents/plugins/marketplace.json")
CODEX_PLUGIN_ROOT_TARGET = Path("agent-toolkit-codex")
LOCAL_MARKETPLACE = published_distribution.LOCAL_MARKETPLACE
LOCAL_RELEASES = Path("releases")
_LEGACY_LOCAL_ROOTS = (Path("agent-toolkit"), Path("agent-basics"), CODEX_PLUGIN_ROOT_TARGET)
_LEGACY_RETIREMENTS = Path("retired-releases.json")
_PUBLISHED_SOURCE = Path(published_distribution.PUBLISHED_SOURCE)
_LOCAL_CATALOGS = (MARKETPLACE_TARGET, MARKETPLACE_SOURCE)
_REGISTRATION_PREFIX = ".registered-"
OPENCODE_SKILL_OWNER = ".dotfiles-opencode-skill"
_SOURCE_PATHS = (Path("agent-toolkit"), Path("agent-basics"), MARKETPLACE_SOURCE.parent)


def local_marketplace(root: Path) -> Path:
    local = root / LOCAL_MARKETPLACE
    if not local.is_dir():
        return root
    if not (local / MARKETPLACE_SOURCE).is_file():
        raise RuntimeError("ローカル導入用の配布物が未完成です。生成のエラーを解消してupdate-dotfilesを再実行してください")
    return local


def marketplace_plugin_root(marketplace: Path, name: str) -> Path:
    try:
        catalog = json.loads((marketplace / MARKETPLACE_SOURCE).read_text(encoding="utf-8"))
        source = Path(next(item["source"] for item in catalog["plugins"] if item["name"] == name))
    except (OSError, ValueError, KeyError, TypeError, StopIteration) as error:
        raise ValueError(f"{marketplace / MARKETPLACE_SOURCE}から{name}のsourceを読めない: {error}") from error
    return marketplace / source


def local_release(root: Path) -> Path | None:
    local = root / LOCAL_MARKETPLACE
    try:
        source = marketplace_plugin_root(local, "agent-toolkit").relative_to(local)
    except ValueError:
        return None
    if len(source.parts) != 3 or source.parts[0] != LOCAL_RELEASES.name:
        return None
    return local / LOCAL_RELEASES / source.parts[1]


def publish(root: Path, outputs: dict[Path, tuple[bytes, int]], *, source_commit: str) -> bool:
    """Claude Codeはディレクトリ型マーケットプレイスのプラグインをキャッシュへ複製せず、
    sourceのディレクトリからフックとMCPを起動する。
    公開済みのディレクトリを書き換えると、更新の途中で起動したフックが新旧の混ざったモジュールを読む。
    pyfltr: allow-comment(外部制約)
    """
    local = root / LOCAL_MARKETPLACE
    files = {path: item for path, item in outputs.items() if path not in _LOCAL_CATALOGS}
    release_id = _release_id(files)
    release = local / LOCAL_RELEASES / release_id
    previous = local_release(root)
    changed = False
    if not _release_is_complete(release, files):
        _stage_release(release, files, previous=previous)
        changed = True
    claude_plugin_references.mark_current(release)
    # local_marketplace()はClaude Code向けの存在を完成とみなすため、Claude Code向けを後に置く。
    # pyfltr: allow-comment(判断の理由)
    for path in _LOCAL_CATALOGS:
        content, mode = outputs[path]
        content = _point_catalog(path, content, release_id)
        target = local / path
        with contextlib.suppress(OSError):
            if target.read_bytes() == content:
                continue
        target.parent.mkdir(parents=True, exist_ok=True)
        if not common.atomic_write_bytes(target, content, mode=mode, tag="local plugin marketplace"):
            raise OSError(f"ローカル導入用マーケットプレイスの書き込みに失敗: {path}")
        changed = True
    if published_distribution.published_source(root) != source_commit:
        content = (json.dumps({"commit": source_commit}, ensure_ascii=False, indent=2) + "\n").encode()
        if not common.atomic_write_bytes(local / _PUBLISHED_SOURCE, content, mode=0o644, tag="local plugin source"):
            raise OSError(f"配布物の元コミットの記録の書き込みに失敗: {local / _PUBLISHED_SOURCE}")
    _remove_unused_releases(local, release)
    return changed


def _release_id(files: dict[Path, tuple[bytes, int]]) -> str:
    digest = hashlib.sha256()
    for path in sorted(files, key=lambda item: item.as_posix()):
        content, mode = files[path]
        digest.update(f"{path.as_posix()}\0{mode:o}\0{len(content)}\0".encode())
        digest.update(content)
    return digest.hexdigest()[:16]


def _release_is_complete(release: Path, files: dict[Path, tuple[bytes, int]]) -> bool:
    if not release.is_dir():
        return False
    for path, (content, _mode) in files.items():
        try:
            if (release / path).stat().st_size != len(content):
                break
        except OSError:
            break
    else:
        return True
    _discard(release, release.parent)
    return False


def _stage_release(release: Path, files: dict[Path, tuple[bytes, int]], *, previous: Path | None) -> None:
    release.parent.mkdir(parents=True, exist_ok=True)
    staging = private_directory.make_temporary(release.parent, ".staging-")
    try:
        with futures.ThreadPoolExecutor(common.FILE_WORKERS) as pool:
            for placed in [pool.submit(_place, staging, relative, item, previous) for relative, item in files.items()]:
                placed.result()
        common.read_ahead(staging)
        try:
            staging.rename(release)
        except PermissionError:
            if not (_WINDOWS and _retry_denied_rename(staging, release)):
                raise
    except BaseException:
        shutil.rmtree(staging, ignore_errors=True)
        raise


def _place(staging: Path, relative: Path, item: tuple[bytes, int], previous: Path | None) -> None:
    content, mode = item
    target = staging / relative
    target.parent.mkdir(parents=True, exist_ok=True)
    if previous is not None and _link_unchanged(previous / relative, target, content, mode):
        return
    target.write_bytes(content)
    target.chmod(mode)


def _retry_denied_rename(staging: Path, release: Path) -> bool:
    """診断は1分を超えることがあるため、一度待って改名し直しても拒否された時だけ行う。 pyfltr: allow-comment(判断の理由)"""
    denied = time.monotonic()
    release_existed = os.path.lexists(release)
    time.sleep(_RENAME_RETRY_SECONDS)
    with contextlib.suppress(OSError):
        staging.rename(release)
        logger.info(
            "ローカル導入用の配布物の公開で改名が拒否されたが、%.3f秒後の改名で公開した（%s -> %s）",
            time.monotonic() - denied,
            staging,
            release,
            extra=log_format.LOG_ONLY,
        )
        return True
    diagnosis_started = time.monotonic()
    users = winutils.describe_tree_users(staging)
    diagnosis_finished = time.monotonic()
    retried = time.monotonic()
    try:
        staging.rename(release)
        failure = None
    except OSError as error:
        failure = error
    logger.warning(
        "ローカル導入用の配布物の公開で改名が拒否された（%s -> %s）。%s。拒否の時点の改名先: %s。"
        "拒否からの経過: 診断の開始%.3f秒、診断の終了%.3f秒、3回目の改名%.3f秒。2回目の改名: 失敗。3回目の改名: %s",
        staging,
        release,
        users,
        "あり" if release_existed else "なし",
        diagnosis_started - denied,
        diagnosis_finished - denied,
        retried - denied,
        "成功（公開を続ける）" if failure is None else f"失敗: {failure!r}",
    )
    return failure is None


def _link_unchanged(source: Path, target: Path, content: bytes, mode: int) -> bool:
    compared_mode = stat.S_IWRITE if os.name == "nt" else 0o7777
    try:
        metadata = source.lstat()
        if (
            not stat.S_ISREG(metadata.st_mode)
            or metadata.st_size != len(content)
            or metadata.st_mode & compared_mode != mode & compared_mode
            or source.read_bytes() != content
        ):
            return False
        os.link(source, target)
    except OSError:
        return False
    return True


def _point_catalog(path: Path, content: bytes, release_id: str) -> bytes:
    catalog = json.loads(content)
    prefix = (LOCAL_RELEASES / release_id).as_posix()
    for plugin in catalog["plugins"]:
        if path == MARKETPLACE_SOURCE:
            plugin["source"] = f"./{prefix}/{Path(plugin['source']).as_posix().removeprefix('./')}"
        else:
            plugin["source"]["path"] = f"./{prefix}/{Path(plugin['source']['path']).as_posix().removeprefix('./')}"
    return (json.dumps(catalog, ensure_ascii=False, indent=2) + "\n").encode()


def record_registration_target(release: Path, destination: Path) -> None:
    # 登録直後の中断に備えて、登録前に照合先を残す。保持の要否は回収時の登録内容で決める。 pyfltr: allow-comment(判断の理由)
    target = destination.absolute()
    key = os.fsencode(os.path.normcase(target))
    marker = _REGISTRATION_PREFIX + hashlib.sha256(key).hexdigest()
    pin = release / marker
    if not pin.exists() and not common.atomic_write_bytes(pin, os.fsencode(target), tag="plugin registration"):
        raise OSError(f"配布物の登録先を記録できない: {pin}")


def _opencode_references(target: Path, release: Path) -> bool:
    # 中断時は規範と各スキルが別々の配布物を参照しうる。 pyfltr: allow-comment(判断の理由)
    needle = f"`{release.as_posix()}/agent-toolkit`".encode()
    with contextlib.suppress(FileNotFoundError):
        if needle in target.read_bytes():
            return True
    try:
        skills = list((target.parent / "skills").iterdir())
    except FileNotFoundError:
        return False
    for skill in skills:
        if not skill.name.startswith(("agent-toolkit-", "agent-basics-")) or common.is_link_like(skill):
            continue
        with contextlib.suppress(FileNotFoundError, NotADirectoryError):
            (skill / OPENCODE_SKILL_OWNER).stat()
            if needle in (skill / "SKILL.md").read_bytes():
                return True
    return False


def _registered(release: Path) -> bool:
    try:
        for pin in release.iterdir():
            if not pin.name.startswith(_REGISTRATION_PREFIX):
                continue
            target = Path(os.fsdecode(pin.read_bytes()))
            if target.name == "plugins.json":
                _, settings = common.read_settings(target)
                if any(
                    isinstance(item, dict) and item.get("path") == str(release.resolve())
                    for item in settings.get("entries", [])
                ):
                    return True
            elif target.name == "agent-toolkit.md":
                if _opencode_references(target, release):
                    return True
            else:
                return True
    except (OSError, ValueError, TypeError) as error:
        logger.warning("登録先を確認できないため配布物の回収を次回に回す: %s: %s", release, error, extra=log_format.LOG_ONLY)
        return True
    return False


def _remove_unused_releases(local: Path, current: Path) -> None:
    releases = local / LOCAL_RELEASES
    replaced = [path for name in _LEGACY_LOCAL_ROOTS if (path := local / name).exists()]
    for path in releases.iterdir():
        if path.name.startswith((".staging-", ".trash-")):
            with contextlib.suppress(OSError):
                if time.time() - path.stat().st_mtime >= datetime.timedelta(days=1).total_seconds():
                    _discard(path, releases)
        elif path != current and path.is_dir() and not _registered(path):
            replaced.append(path)
    (local / _LEGACY_RETIREMENTS).unlink(missing_ok=True)
    if not replaced:
        return
    processes = claude_plugin_references.scan()
    unused = [path for path in replaced if not claude_plugin_references.holding_reasons(processes, path)]
    for path in _without_copy_users(unused):
        _discard(path, releases)


def _without_copy_users(candidates: list[Path]) -> list[Path]:
    """管理サービスと担当は`agent-toolkit`の複製から動き、複製元の隣の`agent-basics`を新しい担当へ案内する。
    担当の引数と環境変数には複製のパスだけが現れるので、複製の使用記録から複製元の使用を判定する。
    使用を確かめられない時は残し、次の更新で判定し直す。 pyfltr: allow-comment(判断の理由)
    """
    if not candidates:
        return []
    roots = {path: path.resolve() for path in candidates}
    used: set[Path] = set()
    try:
        with plugin_root_leases.reuse_process_observation():
            for area in plugin_root_leases.leased_areas():
                copy = plugin_root_leases.completed_plugin_copy(area)
                if copy is None:
                    continue
                source = service_distribution.source_root(copy)
                sources = {path for path, root in roots.items() if source.is_relative_to(root)}
                if sources - used and plugin_root_leases.plugin_root_in_use(area):
                    used |= sources
    except (OSError, ValueError, KeyError, TypeError) as error:
        logger.warning("古い配布物を使う担当を確かめられないため、削除を次の更新に回す: %s", error, extra=log_format.LOG_ONLY)
        return []
    return [path for path in candidates if path not in used]


def _discard(path: Path, releases: Path) -> bool:
    trash = releases / f".trash-{path.name}-{os.getpid()}-{time.monotonic_ns()}"
    try:
        path.rename(trash)
    except OSError:
        return False
    shutil.rmtree(trash, ignore_errors=True)
    return True


def head_commit(root: Path) -> str:
    return subprocess.run(  # noqa: S603
        ["git", "rev-parse", "--verify", "HEAD"], cwd=root, check=True, capture_output=True, text=True
    ).stdout.strip()


def uncommitted_files(root: Path, *, excluded: Iterable[Path]) -> int:
    pathspecs = (*(path.as_posix() for path in _SOURCE_PATHS), *(f":(exclude){path.as_posix()}" for path in excluded))
    status = subprocess.run(  # noqa: S603
        ["git", "--no-optional-locks", "status", "--porcelain=v1", "--untracked-files=all", "--", *pathspecs],
        cwd=root,
        check=True,
        capture_output=True,
    ).stdout
    return len(status.splitlines())


def unpublished_commits(root: Path, commit: str) -> int | None:
    upstream = subprocess.run(  # noqa: S603
        ["git", "rev-parse", "--verify", "--quiet", "@{upstream}"], cwd=root, check=False, capture_output=True, text=True
    )
    if upstream.returncode != 0:
        return None
    return int(
        subprocess.run(  # noqa: S603
            ["git", "rev-list", "--count", f"@{{upstream}}..{commit}"], cwd=root, check=True, capture_output=True, text=True
        ).stdout.strip()
    )


def precedes(root: Path, commit: str, head: str) -> bool:
    upstream = _upstream_head(root)
    if upstream is None or head == commit:
        return False
    return _is_ancestor(root, commit, upstream) and _is_ancestor(root, commit, head)


def newer_release_reason(root: Path, commit: str) -> str | None:
    if not (root / LOCAL_MARKETPLACE / MARKETPLACE_SOURCE).is_file():
        return None
    source = published_distribution.published_source(root)
    if source is not None and _is_commit(root, source):
        if source != commit and _is_ancestor(root, commit, source):
            return f"公開中の配布物の元コミット（{source}）が公開OID（{commit}）より新しい"
        return None
    upstream = _upstream_head(root)
    if upstream == commit:
        return None
    return f"公開中の配布物の元コミットを読めず、追跡先（{upstream or '不明'}）が公開OID（{commit}）と異なる"


def _upstream_head(root: Path) -> str | None:
    result = subprocess.run(  # noqa: S603
        ["git", "rev-parse", "--verify", "--quiet", "@{upstream}^{commit}"],
        cwd=root,
        check=False,
        capture_output=True,
        text=True,
    )
    return result.stdout.strip() if result.returncode == 0 else None


def _is_commit(root: Path, commit: str) -> bool:
    return (
        subprocess.run(  # noqa: S603
            ["git", "cat-file", "-e", f"{commit}^{{commit}}"], cwd=root, check=False, capture_output=True
        ).returncode
        == 0
    )


def _is_ancestor(root: Path, ancestor: str, descendant: str) -> bool:
    return (
        subprocess.run(  # noqa: S603
            ["git", "merge-base", "--is-ancestor", ancestor, descendant], cwd=root, check=False, capture_output=True
        ).returncode
        == 0
    )


def committed_files(root: Path, commit: str) -> dict[Path, tuple[bytes, int]]:
    """ファイルへ書き出すと、Windowsでは変更のない更新でも毎回約18秒かかるため、メモリー上に置く。
    `git archive`は`commit`の`.gitattributes`の改行変換（`*.cmd`のCRLFなど）を作業ツリーへのチェックアウトと同じく
    適用する。
    試験のファイルは、配布先で動かず、Windowsでは複製と初回の読み取りの時間の約半分を占めるため除く。
    tarのmodeは`tar.umask`に依存するため、実行ビットの有無から0755か0644に決め、同じコミットなら同じ
    `release_id`にする。 pyfltr: allow-comment(判断の理由)
    """
    archive = subprocess.run(  # noqa: S603
        ["git", "archive", "--format=tar", commit, "--", *(path.as_posix() for path in _SOURCE_PATHS)],
        cwd=root,
        check=True,
        capture_output=True,
    ).stdout
    files: dict[Path, tuple[bytes, int]] = {}
    with tarfile.open(fileobj=io.BytesIO(archive), mode="r:") as package:
        for member in package:
            if member.isdir() or not published_distribution.is_distributed(Path(member.name)):
                continue
            contents = package.extractfile(member) if member.isfile() else None
            if contents is None:
                raise ValueError(f"プラグイン原本が通常ファイルではない: {member.name}")
            with contents:
                files[Path(member.name)] = (contents.read(), 0o755 if member.mode & 0o111 else 0o644)
    return files
