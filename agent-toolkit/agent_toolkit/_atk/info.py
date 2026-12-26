import argparse
import pathlib
import sys

from agent_toolkit._atk import config as _config_cmd
from agent_toolkit._common import plugin_manifest
from agent_toolkit._common import state_paths as _state_paths


def build_parser(parser: argparse.ArgumentParser) -> None:
    del parser


_PLUGIN_ROOT = pathlib.Path(__file__).resolve().parents[2]


def _plugin_version(plugin_root: pathlib.Path) -> str | None:
    return plugin_manifest.text(plugin_manifest.load(plugin_root), "version")


def version_text() -> str:
    return _plugin_version(_PLUGIN_ROOT) or "不明"


def dispatch(args: argparse.Namespace) -> None:
    del args
    config_file = _config_cmd._config_file_path()
    print(f"作業ディレクトリ: {pathlib.Path.cwd()}")
    print(f"起動ファイル: {pathlib.Path(sys.argv[0]).resolve()}")
    print(f"plugin root: {_PLUGIN_ROOT}")
    print(f"plugin version (plugin.json): {version_text()}")
    print(f"設定ファイル: {config_file}{'' if config_file.is_file() else '（未作成）'}")
    print(f"状態ディレクトリ: {_state_paths.state_dir()}")
