"""ローカル導入用marketplaceの配布物を公開ごとの不変ディレクトリへ置き、旧版を回収する。

commitのGitオブジェクトからの配布物の原本の読み取りと、追跡先との関係の判定も持つ。
設計は`docs/development/design-hosts.md`「ローカル導入用marketplaceの公開」にある。pyfltr: allow-comment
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
from pathlib import Path

from agent_toolkit._common import json_file, private_directory

from pytools._internal import claude_plugin_references, common, winutils

logger = logging.getLogger(__name__)
_WINDOWS = os.name == "nt"
MARKETPLACE_SOURCE = Path(".claude-plugin/marketplace.json")
MARKETPLACE_TARGET = Path(".agents/plugins/marketplace.json")
CODEX_PLUGIN_ROOT_TARGET = Path("agent-toolkit-codex")
LOCAL_MARKETPLACE = ".local-plugin-marketplace"
LOCAL_RELEASES = Path("releases")
_LEGACY_LOCAL_ROOTS = (Path("agent-toolkit"), Path("agent-basics"), CODEX_PLUGIN_ROOT_TARGET)
# 以前の版が置き換えた時刻を記録していたファイル。残っていれば消す。  pyfltr: allow-comment
_LEGACY_RETIREMENTS = Path("retired-releases.json")
_PUBLISHED_SOURCE = Path("published-source.json")
_LOCAL_CATALOGS = (MARKETPLACE_TARGET, MARKETPLACE_SOURCE)
# 配布物の原本としてcommitから読む範囲。  pyfltr: allow-comment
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
    """配布物を公開ごとの不変ディレクトリへ置き、marketplaceの参照先をそこへ切り替える。

    Claude Codeはdirectory型marketplaceのpluginをcacheへ複製せず、sourceのディレクトリからhookとMCPを起動する。
    公開済みのディレクトリを書き換えると、更新の途中で起動したhookが新旧の混ざったモジュールを読む。
    そのため完成した配布物を別名で用意してから、1ファイルのmarketplace記述を原子的に置き換えて切り替える。
    起動中の会話は開始時の参照先を使い続けるため、旧版は使うプロセスがなくなるまで残し、なければ切り替えのたびに消す。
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
    # 再び公開する旧版に残る保持者の記録は、参照先を切り替える前に消す。  pyfltr: allow-comment
    claude_plugin_references.mark_current(release)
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
    if published_source(root) != source_commit:
        content = (json.dumps({"commit": source_commit}, ensure_ascii=False, indent=2) + "\n").encode()
        if not common.atomic_write_bytes(local / _PUBLISHED_SOURCE, content, mode=0o644, tag="local plugin source"):
            raise OSError(f"配布物の元commitの記録の書き込みに失敗: {local / _PUBLISHED_SOURCE}")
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
            if not (_WINDOWS and _rename_after_diagnosis(staging, release)):
                raise
    except BaseException:
        shutil.rmtree(staging, ignore_errors=True)
        raise


def _rename_after_diagnosis(staging: Path, release: Path) -> bool:
    """Windowsで改名が拒否されたときに使用者を診断し、もう一度だけ改名して成否を返す。

    診断の後に改名が通れば、拒否が一時的だったと分かる。
    原因が一時的な使用だと示せるまで、待ち時間と回数は増やさない。
    1件の拒否の記録を1回の検索で読めるよう、診断と結果を1行にまとめて残す。pyfltr: allow-comment
    """
    denied = time.monotonic()
    release_existed = os.path.lexists(release)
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
        "拒否からの経過: 診断の開始%.3f秒、診断の終了%.3f秒、2回目の改名%.3f秒。2回目の改名: %s",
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


def _remove_unused_releases(local: Path, current: Path) -> None:
    """今の版を除き、使うプロセスがない版をすべて消す。pyfltr: allow-comment"""
    releases = local / LOCAL_RELEASES
    replaced = [path for name in _LEGACY_LOCAL_ROOTS if (path := local / name).exists()]
    for path in releases.iterdir():
        if path.name.startswith((".staging-", ".trash-")):
            with contextlib.suppress(OSError):
                if time.time() - path.stat().st_mtime >= datetime.timedelta(days=1).total_seconds():
                    _discard(path, releases)
        elif path != current and path.is_dir():
            replaced.append(path)
    (local / _LEGACY_RETIREMENTS).unlink(missing_ok=True)
    if not replaced:
        return
    processes = claude_plugin_references.scan()
    for path in replaced:
        if not claude_plugin_references.holding_reasons(processes, path, retired=True):
            _discard(path, releases)


def _discard(path: Path, releases: Path) -> bool:
    # Windowsで使用中の配布物は改名できないため、次の回収まで残す。  pyfltr: allow-comment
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
    """配布物の範囲で、commitと内容が違うファイルの数を返す。`excluded`の派生物は数えない。  pyfltr: allow-comment"""
    pathspecs = (*(path.as_posix() for path in _SOURCE_PATHS), *(f":(exclude){path.as_posix()}" for path in excluded))
    status = subprocess.run(  # noqa: S603
        ["git", "--no-optional-locks", "status", "--porcelain=v1", "--untracked-files=all", "--", *pathspecs],
        cwd=root,
        check=True,
        capture_output=True,
    ).stdout
    return len(status.splitlines())


def unpublished_commits(root: Path, commit: str) -> int | None:
    """`commit`までのうち、追跡先にないcommitの数を返す。追跡先がなければ`None`を返す。  pyfltr: allow-comment"""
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


def published_source(root: Path) -> str | None:
    commit = (json_file.read_object(root / LOCAL_MARKETPLACE / _PUBLISHED_SOURCE) or {}).get("commit")
    return commit if isinstance(commit, str) and commit else None


def precedes(root: Path, commit: str, head: str) -> bool:
    """`commit`が追跡先に含まれ、`head`の祖先で`head`と異なる（手元の統合が先行している）かを返す。

    古い公開OIDで今より古い版の配布物を作らないことは、呼び出し元が`newer_release_reason`で先に確かめる。
    pyfltr: allow-comment
    """
    upstream = _upstream_head(root)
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


def committed_files(root: Path, commit: str) -> dict[Path, tuple[bytes, int]]:
    """`commit`のGitオブジェクトから、配布物の原本の内容とmodeを読む。

    作業ツリーに触れず、読む間に始まった別のGit操作の影響も受けずに、1つのcommitの内容を読むためにある。
    ファイルへ書き出すと、Windowsでは変更のない更新でも毎回約18秒かかるため、メモリー上に置く。
    `git archive`は`commit`の`.gitattributes`の改行変換（`*.cmd`のCRLFなど）を作業ツリーへのcheckoutと同じく適用する。
    tarのmodeは`tar.umask`に依存するため、実行ビットの有無から0755か0644に決め、同じcommitなら同じ`release_id`にする。
    pyfltr: allow-comment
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
            if member.isdir():
                continue
            contents = package.extractfile(member) if member.isfile() else None
            if contents is None:
                raise ValueError(f"プラグイン原本が通常ファイルではない: {member.name}")
            with contents:
                files[Path(member.name)] = (contents.read(), 0o755 if member.mode & 0o111 else 0o644)
    return files
