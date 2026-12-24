import importlib

import registry  # ty: ignore[import-not-found]  # 模擬リポジトリは同じディレクトリのモジュールを実行時のsys.pathで解決する


def load_plugins(config: dict) -> list:
    codec = registry.resolve(config["codec"])
    return [(importlib.import_module(name), codec) for name in config["plugins"]]
