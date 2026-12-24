import report  # ty: ignore[import-not-found]  # 模擬リポジトリは同じディレクトリのモジュールを実行時のsys.pathで解決する


def test_build_report_values() -> None:
    assert report.build_report(["a", "b"])["count"] == 2
