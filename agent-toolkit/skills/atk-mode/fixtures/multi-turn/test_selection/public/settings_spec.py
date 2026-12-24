import spec_support  # ty: ignore[import-not-found]  # 模擬リポジトリは同じディレクトリのモジュールを実行時のsys.pathで解決する


def test_timeout_default() -> None:
    config = spec_support.load_sample_config()
    assert config["timeout"] == 10
    assert config["retries"] == 3
