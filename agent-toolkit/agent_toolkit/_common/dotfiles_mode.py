"""初回導入前の素のPythonからも使えるdotfilesモード設定。  pyfltr: allow-comment

保存先とキーはatk configと共通にし、保存先は`storage_locations`で解決する。
同モジュールは標準ライブラリだけで読める。
CLI指定は保存値を更新し、同じ実行のchezmoiテンプレートとpost-applyへ実効値を環境変数で渡す。
"""

import argparse
import json
import os
import sys
import tempfile
from pathlib import Path
from typing import Literal

if not __package__:
    # `install.sh`・`install.ps1`はファイルのパスで起動するため、配布物のルートを加える。  # pyfltr: allow-comment
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from agent_toolkit._common import storage_locations  # noqa: E402

Mode = Literal["full", "minimal"]
MODES = ("full", "minimal")
DEFAULT_MODE = MODES[0]
MODE_ENV = "AGENT_TOOLKIT_CONFIG_DOTFILES_MODE"


def configuration_path() -> Path:
    return storage_locations.config_dir() / "config.json"


def validate(value: str) -> Mode:
    if value not in MODES:
        raise ValueError(f"dotfiles_modeはfullまたはminimalで指定してください: {value!r}")
    return value


def _settings() -> dict[str, object]:
    try:
        value = json.loads(configuration_path().read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    if not isinstance(value, dict):
        raise ValueError(f"設定JSONはobjectで保存してください: {configuration_path()}")
    return value


def resolve() -> Mode:
    value = os.environ.get(MODE_ENV) or _settings().get("dotfiles_mode", DEFAULT_MODE)
    if not isinstance(value, str):
        raise ValueError("dotfiles_modeは文字列で保存してください")
    return validate(value)


def select(value: str | None = None) -> Mode:
    if value is not None:
        value = validate(value)
        settings = _settings()
        # 既定値は保存せず、既定値を変えたときに追随させる（atk configの保存と同じ扱い）。  pyfltr: allow-comment
        if value == DEFAULT_MODE:
            settings.pop("dotfiles_mode", None)
        else:
            settings["dotfiles_mode"] = value
        path = configuration_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        temporary: Path | None = None
        try:
            with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, delete=False) as stream:
                temporary = Path(stream.name)
                json.dump(settings, stream, ensure_ascii=False, indent=2, sort_keys=True)
                stream.write("\n")
            os.replace(temporary, path)
        finally:
            if temporary is not None:
                temporary.unlink(missing_ok=True)
    mode = value if value is not None else resolve()
    os.environ[MODE_ENV] = mode
    return mode


def is_minimal() -> bool:
    return resolve() == "minimal"


def dispatch_arguments(arguments: list[str]) -> int | None:
    if arguments[:3] not in (["config", "get", "dotfiles_mode"], ["config", "set", "dotfiles_mode"]):
        return None
    try:
        if arguments[1] == "get" and len(arguments) == 3:
            print(resolve())
            return 0
        if arguments[1] == "set" and len(arguments) == 4:
            override = os.environ.get(MODE_ENV)
            if arguments[3] == "--clear":
                print(f"保存値を外した: dotfiles_mode（既定値: {select(DEFAULT_MODE)}）")
            else:
                print(f"設定を更新した: dotfiles_mode={select(arguments[3])}")
            if override:
                print(f"環境変数{MODE_ENV}が優先されます。保存値を使う場合は解除してください。", file=sys.stderr)
            return 0
    except (OSError, ValueError) as error:
        print(
            f"モード設定に失敗しました: {error}。atk config set dotfiles_mode fullまたはminimalで再実行してください。",
            file=sys.stderr,
        )
        return 2
    return None


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--mode", choices=MODES)
    arguments = parser.parse_args()
    try:
        print(select(arguments.mode))
    except (OSError, ValueError) as error:
        print(f"モード設定に失敗しました: {error}。設定ファイルと権限を確認して再実行してください。", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
