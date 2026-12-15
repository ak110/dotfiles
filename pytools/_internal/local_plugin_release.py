"""ローカル導入用marketplaceの配布物を公開ごとの不変ディレクトリへ置き、旧版を回収する。

公開OIDのGitオブジェクトから配布物の原本を取り出すスナップショットと、追跡先との関係の判定も持つ。
設計は`docs/development/design-hosts-plugin-lifecycle.md`「ローカル導入用marketplaceの公開」にある。pyfltr: allow-comment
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
from collections.abc import Generator
from pathlib import Path

from agent_toolkit._common import private_directory

from pytools._internal import claude_plugin_references, common, winutils

logger = logging.getLogger(__name__)
_WINDOWS = os.name == "nt"
MARKETPLACE_SOURCE = Path(".claude-plugin/marketplace.json")
MARKETPLACE_TARGET = Path(".agents/plugins/marketplace.json")
CODEX_PLUGIN_ROOT_TARGET = Path("agent-toolkit-codex")
LOCAL_MARKETPLACE = ".local-plugin-marketplace"
LOCAL_RELEASES = Path("releases")
# 置き換えた配布物を使い続ける会話のため、切り替えから回収まで少なくともこの期間を空ける。  pyfltr: allow-comment
LOCAL_RELEASE_RETENTION = datetime.timedelta(days=7)
_LEGACY_LOCAL_ROOTS = (Path("agent-toolkit"), Path("agent-basics"), CODEX_PLUGIN_ROOT_TARGET)
_RETIREMENTS = Path("retired-releases.json")
_PUBLISHED_SOURCE = Path("published-source.json")
_LOCAL_CATALOGS = (MARKETPLACE_TARGET, MARKETPLACE_SOURCE)
# 公開OIDのスナップショットへ書き出す範囲。配布物の生成が読むファイルはこの中にある。  pyfltr: allow-comment
_SNAPSHOT_PATHS = (Path("agent-toolkit"), Path("agent-basics"), MARKETPLACE_SOURCE.parent)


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


def publish(root: Path, outputs: dict[Path, tuple[bytes, int]], *, source_commit: str | None) -> bool:
    """配布物を公開ごとの不変ディレクトリへ置き、marketplaceの参照先をそこへ切り替える。

    Claude Codeはdirectory型marketplaceのpluginをcacheへ複製せず、sourceのディレクトリからhookとMCPを起動する。
    公開済みのディレクトリを書き換えると、更新の途中で起動したhookが新旧の混ざったモジュールを読む。
    そのため完成した配布物を別名で用意してから、1ファイルのmarketplace記述を原子的に置き換えて切り替える。
    起動中の会話は開始時の参照先を使い続けるため、旧版は切り替えの完了を記録し、
    `LOCAL_RELEASE_RETENTION`を過ぎて参照するプロセスがなくなるまで残す。
    切り替えた後に配布物の元commit（`source_commit`）を記録し、`newer_release_reason`が古い版へ戻すかの判定に使う。
    pyfltr: allow-comment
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
    _reinstate(local, release)
    # local_marketplace()はClaude Code向けの存在を完成とみなすため、Claude Code向けを後に置く。  pyfltr: allow-comment
    for path in _LOCAL_CATALOGS:
        content, mode = outputs[path]
        content = _point_catalog(path, content, release_id)
        target = local / path
        with contextlib.suppress(OSError):
            if target.read_bytes() == content:
                continue
        target.parent.mkdir(parents=True, exist_ok=True)
        if not common.atomic_write_bytes(target, content, mode=mode, tag="local plugin marketplace"):
            raise OSError(f"ローカル導入用marketplaceの書き込みに失敗: {path}")
        changed = True
    if source_commit is not None and published_source(root) != source_commit:
        content = (json.dumps({"commit": source_commit}, ensure_ascii=False, indent=2) + "\n").encode()
        if not common.atomic_write_bytes(local / _PUBLISHED_SOURCE, content, mode=0o644, tag="local plugin source"):
            raise OSError(f"配布物の元commitの記録の書き込みに失敗: {local / _PUBLISHED_SOURCE}")
    if previous != release:
        retired = [previous] if previous is not None else [local / path for path in _LEGACY_LOCAL_ROOTS]
        _record_retirement(local, [path for path in retired if path.exists()])
    _remove_expired_releases(local, release)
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
        for relative, (content, mode) in sorted(files.items(), key=lambda item: item[0].as_posix()):
            target = staging / relative
            target.parent.mkdir(parents=True, exist_ok=True)
            if previous is not None and _link_unchanged(previous / relative, target, content, mode):
                continue
            target.write_bytes(content)
            target.chmod(mode)
        try:
            staging.rename(release)
        except PermissionError:
            if _WINDOWS:
                logger.warning(
                    "ローカル導入用の配布物の公開で改名が拒否された（%s -> %s）。%s",
                    staging,
                    release,
                    winutils.describe_tree_users(staging),
                )
            raise
    except BaseException:
        shutil.rmtree(staging, ignore_errors=True)
        raise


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


def _retirements(local: Path) -> dict[str, float]:
    try:
        record = json.loads((local / _RETIREMENTS).read_text(encoding="utf-8"))
    except OSError, ValueError:
        return {}
    if not isinstance(record, dict):
        return {}
    return {
        name: retired_at
        for name, retired_at in record.items()
        if isinstance(retired_at, (int, float))
        and not isinstance(retired_at, bool)
        and (Path(name) in _LEGACY_LOCAL_ROOTS or (len(Path(name).parts) == 2 and Path(name).parent == LOCAL_RELEASES))
    }


def _save_retirements(local: Path, record: dict[str, float]) -> None:
    content = (json.dumps(record, ensure_ascii=False, indent=2, sort_keys=True) + "\n").encode()
    if not common.atomic_write_bytes(local / _RETIREMENTS, content, mode=0o644, tag="local plugin retirements"):
        raise OSError(f"旧版の退役記録の書き込みに失敗: {local / _RETIREMENTS}")


def _reinstate(local: Path, release: Path) -> None:
    """再び公開する旧版の退役を、参照先を切り替える前に取り消す。pyfltr: allow-comment"""
    record = _retirements(local)
    if record.pop(release.relative_to(local).as_posix(), None) is not None:
        claude_plugin_references.mark_current(release)
        _save_retirements(local, record)


def _record_retirement(local: Path, retired: list[Path]) -> None:
    record = _retirements(local)
    now = time.time()
    for path in retired:
        record[path.relative_to(local).as_posix()] = now
    _save_retirements(local, record)


def _remove_expired_releases(local: Path, current: Path) -> None:
    """退役の記録から保持期間を過ぎ、参照するプロセスもない旧版だけを回収する。pyfltr: allow-comment"""
    now = time.time()
    releases = local / LOCAL_RELEASES
    for path in releases.iterdir():
        try:
            modified = path.stat().st_mtime
        except OSError:
            continue
        if path.name.startswith((".staging-", ".trash-")) and now - modified >= datetime.timedelta(days=1).total_seconds():
            _discard(path, releases)
    record = _retirements(local)
    expired = [
        name
        for name, retired_at in record.items()
        if local / name != current and now - retired_at >= LOCAL_RELEASE_RETENTION.total_seconds()
    ]
    if not expired:
        return
    processes = claude_plugin_references.scan()
    for name in expired:
        path = local / name
        if path.exists() and (
            claude_plugin_references.holding_reasons(processes, path, retired=True) or not _discard(path, releases)
        ):
            continue
        del record[name]
    _save_retirements(local, record)


def _discard(path: Path, releases: Path) -> bool:
    # Windowsで使用中の配布物は改名できないため、次の回収まで残す。  pyfltr: allow-comment
    trash = releases / f".trash-{path.name}-{os.getpid()}-{time.monotonic_ns()}"
    try:
        path.rename(trash)
    except OSError:
        return False
    shutil.rmtree(trash, ignore_errors=True)
    return True


def unpublished_commits(root: Path) -> int | None:
    upstream = subprocess.run(  # noqa: S603
        ["git", "rev-parse", "--verify", "--quiet", "@{upstream}"], cwd=root, check=False, capture_output=True, text=True
    )
    if upstream.returncode != 0:
        return None
    return int(
        subprocess.run(  # noqa: S603
            ["git", "rev-list", "--count", "@{upstream}..HEAD"], cwd=root, check=True, capture_output=True, text=True
        ).stdout.strip()
    )


def published_source(root: Path) -> str | None:
    try:
        record = json.loads((root / LOCAL_MARKETPLACE / _PUBLISHED_SOURCE).read_text(encoding="utf-8"))
    except OSError, ValueError:
        return None
    commit = record.get("commit") if isinstance(record, dict) else None
    return commit if isinstance(commit, str) and commit else None


def precedes_head(root: Path, commit: str) -> bool:
    """`commit`が追跡先に含まれ、HEADの祖先でHEADと異なる（手元の統合が先行している）かを返す。

    古い公開OIDで今より古い版の配布物を作らないことは、呼び出し元が`newer_release_reason`で先に確かめる。
    pyfltr: allow-comment
    """
    upstream = _upstream_head(root)
    head = subprocess.run(  # noqa: S603
        ["git", "rev-parse", "--verify", "HEAD"], cwd=root, check=True, capture_output=True, text=True
    ).stdout.strip()
    if upstream is None or head == commit:
        return False
    return _is_ancestor(root, commit, upstream) and _is_ancestor(root, commit, head)


def newer_release_reason(root: Path, commit: str) -> str | None:
    """公開中の配布物が公開OID`commit`より新しい版のときに、作り直さない理由を返す。

    環境変数の残留や古い候補での再実行で古い公開OIDが指定されても、古い版へ戻さないためにある。
    元commitを読めないときは新旧を比べられないため、追跡先が公開OIDと一致するときだけ作り直してよいとする。
    pyfltr: allow-comment
    """
    if not (root / LOCAL_MARKETPLACE / MARKETPLACE_SOURCE).is_file():
        return None
    source = published_source(root)
    if source is not None and _is_commit(root, source):
        if source != commit and _is_ancestor(root, commit, source):
            return f"公開中の配布物の元commit（{source}）が公開OID（{commit}）より新しい"
        return None
    upstream = _upstream_head(root)
    if upstream == commit:
        return None
    return f"公開中の配布物の元commitを読めず、追跡先（{upstream or '不明'}）が公開OID（{commit}）と異なる"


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


@contextlib.contextmanager
def published_snapshot(root: Path, commit: str) -> Generator[Path]:
    """`commit`のGitオブジェクトから配布物の原本を書き出した一時ディレクトリを渡す。

    作業ツリーとHEADに触れずに公開OIDの内容を読むためにある。
    `git archive`は公開OIDの`.gitattributes`の改行変換（`*.cmd`のCRLFなど）を作業ツリーへのcheckoutと同じく適用する。
    modeは実行ビットの有無から0755か0644に決め、同じcommitの作業ツリーから作る配布物と同じ`release_id`になるようにする。
    途中で止まって残った一時ディレクトリは、`.staging-`の接頭辞により`_remove_expired_releases`が回収する。pyfltr: allow-comment
    """
    archive = subprocess.run(  # noqa: S603
        ["git", "archive", "--format=tar", commit, "--", *(path.as_posix() for path in _SNAPSHOT_PATHS)],
        cwd=root,
        check=True,
        capture_output=True,
    ).stdout
    releases = root / LOCAL_MARKETPLACE / LOCAL_RELEASES
    releases.mkdir(parents=True, exist_ok=True)
    with (
        private_directory.temporary(releases, ".staging-snapshot-") as snapshot,
        tarfile.open(fileobj=io.BytesIO(archive), mode="r:") as package,
    ):
        for member in package:
            if member.isdir():
                continue
            contents = package.extractfile(member) if member.isfile() else None
            if contents is None:
                raise ValueError(f"プラグイン原本が通常ファイルではない: {member.name}")
            target = snapshot / Path(member.name)
            target.parent.mkdir(parents=True, exist_ok=True)
            with contents:
                target.write_bytes(contents.read())
            target.chmod(0o755 if member.mode & 0o111 else 0o644)
        yield snapshot
