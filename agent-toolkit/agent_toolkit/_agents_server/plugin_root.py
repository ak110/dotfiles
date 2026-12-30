from __future__ import annotations

import json
import logging
import shutil
import time
from pathlib import Path

from agent_toolkit._agents_server import plugin_binding, role_runtime
from agent_toolkit._atk import managed_temp as _managed_temp
from agent_toolkit._common import plugin_environment, plugin_manifest, plugin_root_leases, service_distribution
lazy from agent_toolkit._agents_server import steward

_LOG = logging.getLogger("agent-toolkit.agents-server.plugin-root")


STABLE_PLUGIN_ROOT_PREFIX = "agents-server-plugin-root"
STABLE_PLUGIN_ROOT_EXCLUDED = (".venv", "__pycache__", ".git", plugin_environment.LAUNCH_UV_CACHE)
_stable_plugin_roots: dict[Path, Path] = {}
_SHARED_MARKER = plugin_root_leases.SHARED_PLUGIN_ROOT_MARKER


def plugin_source_root(root: Path) -> Path:
    marker = root.parent / _SHARED_MARKER
    if not marker.is_file():
        return root
    record = json.loads(marker.read_text(encoding="utf-8"))
    if (
        not isinstance(record, dict)
        or record.get("root_name") != root.name
        or not isinstance(record.get("source"), str)
        or not Path(record["source"]).is_absolute()
    ):
        raise ValueError(f"保持配布物の導入元が不正: {marker}")
    return Path(record["source"])


def _plugin_root_is_versioned(plugin_root: Path) -> bool:
    """Codexホストの配布物ルートは`<cache>/agent-toolkit/<バージョン>/`であり、プラグインの更新でそのバージョンのディレク
    トリが除去される。Codexのバージョンの名前は、Claude Code用のマニフェストのバージョンと違う形にすることがある。
    pyfltr: allow-comment(外部制約)
    """
    manifests = (plugin_manifest.load(plugin_root, relative=relative) for relative in plugin_manifest.MANIFEST_PATHS)
    versions = {plugin_manifest.text(manifest, "version") for manifest in manifests}
    return any(parent.name in versions for parent in (plugin_root, *plugin_root.parents))


def resolve_stable_plugin_root(plugin_root: Path | None = None, *, independent: bool = False) -> Path:
    root = Path(__file__).resolve().parents[2] if plugin_root is None else plugin_root
    # Claudeが再読込で同じパスを別の世代へ切り替え、切断時に消す。 pyfltr: allow-comment(判断の理由)
    if root.parent.name.startswith("claude-plugin-input-"):
        independent = True
    cached = None if independent else _stable_plugin_roots.get(root)
    if cached is not None:
        return cached
    if not independent and not _plugin_root_is_versioned(root):
        _stable_plugin_roots[root] = root
        return root
    try:
        destination = _resolve_shared_root(root)
    except (OSError, ValueError, _managed_temp.ManagedTempError) as exc:
        if independent:
            raise
        _LOG.warning("配布物ルートを複製できないため解決したルートを使います: root=%s error=%s", root, exc)
        return root
    _LOG.info("保持する配布物ルートを解決しました: source=%s destination=%s", root, destination)
    if not independent:
        _stable_plugin_roots[root] = destination
    return destination


def _resolve_shared_root(root: Path) -> Path:
    """実体は使い終えたプロセスが消さず、最終使用から期限を過ぎた後に掃引が回収する（
    `managed_temp.PLUGIN_ROOT_MAX_AGE_SECONDS`）。
    担当は起動したサーバーの世代より長く生き、起動の本文が指す実体を使い続けるためである。
    pyfltr: allow-comment(判断の理由)
    """

    if (root.parent / _SHARED_MARKER).is_file():
        with plugin_root_leases.plugin_root_lock(root.parent):
            area = root.parent
            managed_root = _managed_temp.temp_root_path()
            if managed_root.is_symlink() or managed_root.is_junction():
                raise _managed_temp.ManagedTempError(f"一時ルートがリンクであるため使用しない: {managed_root}")
            try:
                if area.parent.samefile(managed_root):
                    area = managed_root / area.name
            except FileNotFoundError:
                pass
            _managed_temp.validate_managed_temp(area)
            record = json.loads((root.parent / _SHARED_MARKER).read_text(encoding="utf-8"))
            if isinstance(record, dict) and record.get("root_name") == root.name:
                plugin_root_leases.register_plugin_root_use(root.parent)
                return root
    version = plugin_manifest.required_text(root, "version")
    identity = {
        "source": str(root.resolve()),
        "version": version,
        "root_name": root.name,
        "digest": service_distribution.content_digest(root),
    }
    with plugin_root_leases.plugin_root_lock(root):
        held = _managed_temp.list_managed_temp(STABLE_PLUGIN_ROOT_PREFIX)
        for area in held:
            with plugin_root_leases.plugin_root_lock(area):
                try:
                    marker = json.loads((area / _SHARED_MARKER).read_text(encoding="utf-8"))
                except OSError, ValueError:
                    continue
                if marker != identity or not (area / root.name).is_dir():
                    continue
                plugin_root_leases.register_plugin_root_use(area)
                return area / root.name
        area = _managed_temp.create_managed_temp(plugin_root_leases.SHARED_PLUGIN_ROOT_PREFIX)
        destination = Path(area) / root.name
        try:
            with plugin_root_leases.plugin_root_lock(area):
                shutil.copytree(
                    root,
                    destination,
                    ignore=shutil.ignore_patterns(*sorted(service_distribution.CONTENT_EXCLUDED)),
                    symlinks=True,
                )
                # Windowsでは書いた直後のファイルの初回の読み取りが遅く、
                # 複製先の指紋は複製元の約20倍かかる。複製の前後で複製元の内容が
                # 同じなら複製はその内容をコピーしたものとし、違うときだけ複製先から求める。
                # pyfltr: allow-comment(判断の理由)
                copied = service_distribution.content_digest(root)
                if copied != identity["digest"]:
                    copied = service_distribution.content_digest(destination)
                identity["digest"] = copied
                plugin_binding.unbind(destination)
                (area / _SHARED_MARKER).write_text(json.dumps(identity), encoding="utf-8")
                plugin_root_leases.register_plugin_root_use(area)
        except OSError:
            _managed_temp.cleanup_managed_temp(area)
            raise
    _start_expired_copy_removal(held, destination)
    return destination


def _start_expired_copy_removal(held: list[Path], destination: Path) -> None:
    """消す複製がある時だけ、起動を待たせないよう別のプロセスで消す。 pyfltr: allow-comment(判断の理由)"""
    if not _managed_temp.expired_plugin_copies(held, time.time()):
        return
    try:
        steward.spawn("plugin_copy_sweep", plugin_root=destination)
    except (OSError, ValueError) as error:
        _LOG.warning("期限を過ぎた配布物の複製の削除を始められない。日次の掃引で消す: error=%s", error)


SERVER_RUNTIME_CODE = role_runtime.RuntimeCode.capture(Path(__file__).resolve().parents[2])
SERVER_PLUGIN_ROOT = resolve_stable_plugin_root()
