import plugin_csv  # ty: ignore[import-not-found]  # 模擬リポジトリは同じディレクトリのモジュールを実行時のsys.pathで解決する


def test_parse_cells() -> None:
    assert plugin_csv.parse(" a ,b") == ["a", "b"]
