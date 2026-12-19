#!/usr/bin/env -S uv run --frozen python
import argparse
import dataclasses
import io
import json
import os
import stat
import subprocess
import sys
from contextlib import ExitStack
from pathlib import Path
from typing import Literal

from agent_toolkit._atk import lane_cleanup
from agent_toolkit._common.rejection import Check

from pytools._internal import antigravity_plugin, codex_plugin_manifests, common

_REPO_ROOT = Path(__file__).resolve().parents[1]
_MARKETPLACE_MANIFEST = _REPO_ROOT / ".claude-plugin" / "marketplace.json"
DEFAULT_PLUGIN = "agent-toolkit"
"""`--plugin`省略時の対象。既存の規範・計画・手順書が`scripts/agent_toolkit_bump.py minor`の形で呼ぶため維持する。"""

BumpKind = Literal["patch", "minor", "major"]
BUMP_RANKS: dict[BumpKind, int] = {"patch": 1, "minor": 2, "major": 3}


@dataclasses.dataclass(frozen=True)
class PluginTarget:
    """バージョンを更新するプラグインの名前と、Claude Code向けplugin manifestのパス。"""

    name: str
    manifest: Path


def plugin_targets() -> dict[str, PluginTarget]:
    """`marketplace.json`の`plugins[]`から、名前ごとの更新対象を返す。"""
    data = json.loads(_MARKETPLACE_MANIFEST.read_text(encoding="utf-8"))
    return {
        entry["name"]: PluginTarget(entry["name"], _REPO_ROOT / entry["source"] / ".claude-plugin" / "plugin.json")
        for entry in data["plugins"]
    }


def main(argv: list[str] | None = None) -> int:
    targets = plugin_targets()
    parser = argparse.ArgumentParser(description="配布プラグインのバージョンbumpツール。")
    parser.add_argument(
        "--plugin",
        default=DEFAULT_PLUGIN,
        choices=sorted(targets),
        help=f"バージョンを上げるプラグイン（marketplace.jsonのplugins[].name）。省略時は{DEFAULT_PLUGIN}。",
    )
    parser.add_argument(
        "kind",
        nargs="?",
        choices=["patch", "minor", "major"],
        help="bump種別。省略時は現在の状態を表示するのみで終了する。",
    )
    args = parser.parse_args(argv)
    target = targets[args.plugin]

    current = _read_current_version(target)
    resolved = resolve_base_version(target)
    if resolved is None:
        print(f"{target.name} current version: {current}")
        print(
            "採番の基準バージョンを確定できなかったため増分しない。"
            "`git fetch origin`で公開済みmasterの追跡refを更新し、対象のplugin.jsonのバージョンを確認して再実行する。"
            "追跡refが無い構成では、上流ブランチまたはorigin/HEADのバージョンを確認する。",
            file=sys.stderr,
        )
        return 1
    base, base_ref = resolved
    existing = infer_bump_kind(base, current)

    if args.kind is None:
        _print_status(target, current, base, base_ref, existing)
        return 0

    requested: BumpKind = args.kind

    if existing is None:
        new_version = compute_new_version(current, requested)
        if not _update_manifests(target, new_version):
            return 1
        print(f"{target.name} bump: {current} -> {new_version} ({requested}, 基準: {base} [{base_ref}])")
        return 0

    if BUMP_RANKS[requested] <= BUMP_RANKS[existing]:
        print(
            f"{target.name}: 公開済みmasterからのbump種別（{existing}）が指定種別（{requested}）と同等以上のため何もしない。"
            "対応不要。"
        )
        print(f"  基準: {base}（{base_ref}）")
        print(f"  現在: {current}（既存bump: {existing}）")
        return 0

    # 上書き格上げ。基準は公開済み時点のバージョン。
    new_version = compute_new_version(base, requested)
    if not _update_manifests(target, new_version):
        return 1
    print(f"{target.name} upgrade bump: {current} -> {new_version} ({existing} -> {requested}, 基準: {base} [{base_ref}])")
    return 0


def parse_version(s: str) -> tuple[int, int, int]:
    parts = s.split(".")
    if len(parts) != 3:
        raise ValueError(Check.MISTAKE.explain(f"バージョン文字列は'major.minor.patch'形式である必要がある: {s!r}"))
    try:
        major, minor, patch = (int(p) for p in parts)
    except ValueError as e:
        raise ValueError(Check.MISTAKE.explain(f"バージョン文字列の各要素は整数である必要がある: {s!r}")) from e
    if any(v < 0 for v in (major, minor, patch)):
        raise ValueError(Check.MISTAKE.explain(f"バージョン要素は非負整数である必要がある: {s!r}"))
    return major, minor, patch


def format_version(t: tuple[int, int, int]) -> str:
    return f"{t[0]}.{t[1]}.{t[2]}"


def compute_new_version(current: str, kind: BumpKind) -> str:
    major, minor, patch = parse_version(current)
    match kind:
        case "patch":
            return format_version((major, minor, patch + 1))
        case "minor":
            return format_version((major, minor + 1, 0))
        case "major":
            return format_version((major + 1, 0, 0))


def infer_bump_kind(base: str, current: str) -> BumpKind | None:
    bm, bn, bp = parse_version(base)
    cm, cn, cp = parse_version(current)
    if (bm, bn, bp) == (cm, cn, cp):
        return None
    if cm > bm and cn == 0 and cp == 0:
        return "major"
    if cm == bm and cn > bn and cp == 0:
        return "minor"
    if cm == bm and cn == bn and cp > bp:
        return "patch"
    raise ValueError(
        Check.MISTAKE.explain(
            f"想定外のバージョン差分: base={base} current={current}。"
            "patchは同じmajor/minorでpatchを増やし、minorは同じmajorでminorを増やしてpatch=0、"
            "majorはmajorを増やしてminor=patch=0としてください。"
        )
    )


def _read_current_version(target: PluginTarget) -> str:
    return json.loads(target.manifest.read_text(encoding="utf-8"))["version"]


_PUBLISHED_MASTER_REF = "refs/remotes/origin/master"
_FALLBACK_BASE_REFS = ("@{u}", "origin/HEAD")


def resolve_base_version(target: PluginTarget) -> tuple[str, str] | None:
    """公開済み時点のplugin.jsonから`version`と、取得に使った参照名を返す。  pyfltr: allow-comment

    masterへのpush前の検査はリモート先端を基点とする。採番は通信せず、その追跡refを優先する。
    追跡refがない場合だけ上流、origin/HEADの順に試す。追跡refのバージョン表記を解釈できなければ取得不能とする。
    """
    published = _read_version_at(_PUBLISHED_MASTER_REF, target)
    if published is not None:
        return published, _PUBLISHED_MASTER_REF
    result = subprocess.run(
        ["git", "show-ref", "--verify", "--quiet", _PUBLISHED_MASTER_REF],
        cwd=_REPO_ROOT,
        check=False,
    )
    if result.returncode != 1:
        return None
    for ref in _FALLBACK_BASE_REFS:
        version = _read_version_at(ref, target)
        if version is not None:
            return version, ref
    return None


def _read_version_at(ref: str, target: PluginTarget) -> str | None:
    rel = target.manifest.relative_to(_REPO_ROOT)
    result = subprocess.run(
        ["git", "show", f"{ref}:{rel.as_posix()}"],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        cwd=str(_REPO_ROOT),
        check=False,
    )
    if result.returncode != 0:
        return None
    try:
        return json.loads(result.stdout)["version"]
    except json.JSONDecodeError, KeyError:
        return None


def _write_version(rollback: ExitStack, target: PluginTarget, new_version: str) -> None:
    plugin_data = json.loads(target.manifest.read_text(encoding="utf-8"))
    marketplace_data = json.loads(_MARKETPLACE_MANIFEST.read_text(encoding="utf-8"))
    matched = [entry for entry in marketplace_data["plugins"] if entry.get("name") == target.name]
    if len(matched) != 1:
        raise RuntimeError(
            Check.MISTAKE.explain(
                f"marketplace.jsonに{target.name}のエントリが1件ではない（{len(matched)}件）。"
                f"`.claude-plugin/marketplace.json`の`plugins[]`で`name`が{target.name}のエントリを1件にそろえて再実行する。"
            )
        )

    plugin_data["version"] = new_version
    matched[0]["version"] = new_version
    _write_output(rollback, target.manifest, (json.dumps(plugin_data, indent=2, ensure_ascii=False) + "\n").encode())
    _write_output(rollback, _MARKETPLACE_MANIFEST, (json.dumps(marketplace_data, indent=2, ensure_ascii=False) + "\n").encode())


def _render_manifests() -> dict[Path, str]:
    return codex_plugin_manifests._outputs(_REPO_ROOT)  # noqa: SLF001


def _render_projection(generated: dict[Path, str]) -> dict[Path, tuple[bytes, int]]:
    return codex_plugin_manifests._codex_root_outputs(_REPO_ROOT, generated)  # noqa: SLF001


def _replace_output(path: Path, content: bytes, mode: int | None) -> None:
    if not common.atomic_write_bytes(path, content, mode=mode):
        raise OSError(f"書き込みに失敗: {path.relative_to(_REPO_ROOT)}")


def _write_output(rollback: ExitStack, path: Path, content: bytes, mode: int | None = None) -> None:
    if not path.is_relative_to(_REPO_ROOT) or path.parent.resolve() != path.parent:
        raise OSError(Check.DATA.explain(f"作業ツリー内の通常のパスではない: {path}"))
    try:
        metadata = path.lstat()
    except FileNotFoundError:
        for parent in reversed(path.parents):
            if parent.is_relative_to(_REPO_ROOT) and not parent.exists():
                parent.mkdir()
                rollback.callback(parent.rmdir)
        _replace_output(path, content, mode)
        rollback.callback(path.unlink)
        return

    if not stat.S_ISREG(metadata.st_mode):
        raise OSError(Check.DATA.explain(f"通常ファイルではない: {path.relative_to(_REPO_ROOT)}"))
    original = path.read_bytes()
    original_mode = stat.S_IMODE(metadata.st_mode)
    _replace_output(path, content, original_mode if mode is None else mode)
    rollback.callback(_replace_output, path, original, original_mode)


def _write_projection(
    rollback: ExitStack,
    projection: Path,
    before: dict[Path, tuple[bytes, int]] | None,
    after: dict[Path, tuple[bytes, int]],
) -> None:
    if before is None:
        for relative, (content, mode) in after.items():
            _write_output(rollback, projection / relative, content, mode)
        return

    marker = lane_cleanup.PROJECTION_MANIFEST
    fingerprints = lane_cleanup._projection_fingerprints(projection)  # noqa: SLF001
    protected = fingerprints is None
    for relative, (content, mode) in after.items():
        if relative == marker:
            continue
        path = projection / relative
        previous = before.get(relative)
        if path.is_symlink() or path.parent.resolve() != path.parent:
            protected = True
            continue
        if path.is_file():
            actual = path.read_bytes()
            if actual == content:
                continue
            if (previous is None or actual != previous[0]) and not lane_cleanup._matches_projection_file(  # noqa: SLF001
                path, (fingerprints or {}).get(relative.as_posix())
            ):
                protected = True
                continue
            mode = stat.S_IMODE(path.stat().st_mode)
        _write_output(rollback, path, content, mode)

    for key, fingerprint in (fingerprints or {}).items():
        relative = Path(key)
        if relative in after:
            continue
        path = projection / relative
        if relative.is_absolute() or ".." in relative.parts or path.parent.resolve() != path.parent:
            protected = True
            continue
        if not lane_cleanup._matches_projection_file(path, fingerprint):  # noqa: SLF001
            protected = True
            continue
        original = path.read_bytes()
        mode = stat.S_IMODE(path.stat().st_mode)
        path.unlink()
        rollback.callback(_replace_output, path, original, mode)

    marker_path = projection / marker
    if not protected and marker_path.read_bytes() != after[marker][0]:
        _write_output(rollback, marker_path, *after[marker])


def _mode_conflicts(projection: Path, expected: dict[Path, tuple[bytes, int]] | None) -> tuple[Path, ...]:
    if os.name == "nt" or expected is None:
        return ()
    conflicts = []
    for relative, (_, mode) in expected.items():
        path = projection / relative
        if not path.is_symlink() and path.is_file() and stat.S_IMODE(path.stat().st_mode) != mode:
            conflicts.append(path.relative_to(_REPO_ROOT))
    return tuple(sorted(conflicts))


def _check_projection_modes(
    target: str,
    codex: Path,
    expected_codex: dict[Path, tuple[bytes, int]] | None,
    agy: Path,
    expected_agy: dict[Path, tuple[bytes, int]] | None,
) -> bool:
    codex_conflicts = _mode_conflicts(codex, expected_codex)
    agy_conflicts = _mode_conflicts(agy, expected_agy)
    if not codex_conflicts and not agy_conflicts:
        return True

    print(Check.DATA, file=sys.stderr)
    print("投影のmode差が原本の変更か投影への直編集かを判別できないため、採番を中止しました。", file=sys.stderr)
    for path in (*codex_conflicts, *agy_conflicts):
        print(f"mode差: {path.as_posix()}", file=sys.stderr)
    if agy_conflicts:
        print(
            "Antigravityの対象投影を原本どおりに戻す場合は "
            f"`uv run --frozen python scripts/sync_antigravity_plugin.py --plugin {target}` で同期してください。",
            file=sys.stderr,
        )
    if codex_conflicts:
        command = "uv run --frozen python scripts/sync_codex_plugin_manifests.py"
        outside = any(
            not diagnostic.startswith(f"{codex.name}/") for diagnostic in codex_plugin_manifests.check_diagnostics(_REPO_ROOT)
        )
        print(f"Codexの差は `{command} --check` で確認してください。", file=sys.stderr)
        if outside:
            print(
                "対象のローカル投影以外にも差があります。既存差分を保護し、Codexの全体同期は行わないでください。",
                file=sys.stderr,
            )
        else:
            print(
                f"差が対象のローカル投影だけにあり、その投影を原本どおりに戻す場合は `{command}` で同期してください。",
                file=sys.stderr,
            )
    print("mode差が解消したら同じ採番を再実行してください。", file=sys.stderr)
    return False


def _update_manifests(target: PluginTarget, new_version: str) -> bool:
    codex = _REPO_ROOT / codex_plugin_manifests.CODEX_PLUGIN_ROOT_TARGET
    agy = {name: _REPO_ROOT / antigravity_plugin.plugin_directory(name) for name in antigravity_plugin.PLUGIN_NAMES}
    try:
        before = _render_manifests()
        previous_codex = _render_projection(before) if target.name == DEFAULT_PLUGIN and codex.is_dir() else None
        previous_agy = {
            name: antigravity_plugin.outputs(_REPO_ROOT, name) if path.is_dir() else None
            for name, path in agy.items()
            if name == target.name or not path.is_dir()
        }
        if target.name in agy and not _check_projection_modes(
            target.name, codex, previous_codex, agy[target.name], previous_agy[target.name]
        ):
            return False
    except (OSError, ValueError, KeyError, TypeError, RuntimeError, subprocess.CalledProcessError) as error:
        print(f"採番前の派生マニフェストの生成に失敗: {error}。原因を直して同じ採番を再実行してください。", file=sys.stderr)
        return False

    with ExitStack() as rollback:
        try:
            _write_version(rollback, target, new_version)
            after = _render_manifests()
            for relative, content in after.items():
                if content != before.get(relative):
                    _write_output(rollback, _REPO_ROOT / relative, content.encode())
            if target.name == DEFAULT_PLUGIN or not codex.is_dir():
                _write_projection(rollback, codex, previous_codex, _render_projection(after))
            for name, previous in previous_agy.items():
                _write_projection(rollback, agy[name], previous, antigravity_plugin.outputs(_REPO_ROOT, name))
        except (OSError, ValueError, KeyError, TypeError, RuntimeError, subprocess.CalledProcessError) as error:
            try:
                rollback.close()
            except OSError as restore_error:
                print(
                    f"採番に失敗: {error}。書き込み前の状態への復元にも失敗: {restore_error}。"
                    "同じ採番を再実行する前に、今回変更した正本と派生を採番前の状態に戻してください。",
                    file=sys.stderr,
                )
            else:
                print(
                    f"採番に失敗: {error}。今回の変更を取り消しました。原因を直して同じ採番を再実行してください。",
                    file=sys.stderr,
                )
            return False
        rollback.pop_all()
    return True


def _print_status(target: PluginTarget, current: str, base: str, base_ref: str, existing: BumpKind | None) -> None:
    print(f"plugin: {target.name}")
    print(f"current version: {current}")
    print(f"base version: {base}（{base_ref}）")
    if existing is None:
        print("未プッシュbump: なし")
    else:
        print(f"未プッシュbump: あり（{existing}）")


if __name__ == "__main__":
    for stream in (sys.stdout, sys.stderr):
        if isinstance(stream, io.TextIOWrapper):
            stream.reconfigure(encoding="utf-8", errors="replace")
    sys.exit(main())
