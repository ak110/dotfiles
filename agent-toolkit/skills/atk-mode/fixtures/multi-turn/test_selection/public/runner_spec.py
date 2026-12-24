import runner  # ty: ignore[import-not-found]  # 模擬リポジトリは同じディレクトリのモジュールを実行時のsys.pathで解決する


def test_runner_invokes_plugin() -> None:
    assert runner.run_plugin("plugin_csv", "a, b\n") == "a|b\n"
