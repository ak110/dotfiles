import argparse
import pathlib
import sys

from agent_toolkit._atk import config as _config_cmd
from agent_toolkit._common import plugin_manifest
from agent_toolkit._common import state_paths as _state_paths


def build_parser(parser: argparse.ArgumentParser) -> None:
    """`atk info`は引数を持たない。登録表の形をそろえるために置く。"""
    del parser


_PLUGIN_ROOT = pathlib.Path(__file__).resolve().parents[2]


def _plugin_version(plugin_root: pathlib.Path) -> str | None:
    return plugin_manifest.text(plugin_manifest.load(plugin_root), "version")


def dispatch(args: argparse.Namespace) -> None:
    del args
    plugin_root = _PLUGIN_ROOT
    version = _plugin_version(plugin_root) or "不明"
    config_file = _config_cmd._config_file_path()
    print(f"作業ディレクトリ: {pathlib.Path.cwd()}")
    print(f"起動ファイル: {pathlib.Path(sys.argv[0]).resolve()}")
    print(f"plugin root: {plugin_root}")
    print(f"plugin version (plugin.json): {version}")
    print(f"設定ファイル: {config_file}{'' if config_file.is_file() else '（未作成）'}")
    print(f"状態ディレクトリ: {_state_paths.state_dir()}")
