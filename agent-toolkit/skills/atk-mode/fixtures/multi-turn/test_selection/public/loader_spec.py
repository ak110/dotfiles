import loader  # ty: ignore[import-not-found]  # 模擬リポジトリは同じディレクトリのモジュールを実行時のsys.pathで解決する
import spec_support  # ty: ignore[import-not-found]  # 模擬リポジトリは同じディレクトリのモジュールを実行時のsys.pathで解決する


def test_loads_configured_plugins() -> None:
    [(module, codec)] = loader.load_plugins(spec_support.load_sample_config())
    assert module.parse("a, b") == ["a", "b"]
    assert codec({"b": 1, "a": 2}) == "a=2;b=1"
