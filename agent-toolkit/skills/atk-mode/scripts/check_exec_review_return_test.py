import check_exec_review_return

_HEAD = "0" * 40
_START = "1" * 40


def _original(tmp_path, recurrence: str, start: str = _START) -> str:
    original = tmp_path / "result.md"
    original.write_text(
        "\n".join(
            [
                "状態: completed",
                f"レビューHEAD: {_HEAD}",
                "未解決の指摘数: 0",
                "読者別探索: 文章成果物なし",
                f"再発防止観点: {recurrence}",
                f"レビュー開始時点: {start}",
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    return str(original)


def test_accepts_the_same_return_as_the_receiver(tmp_path, capsys):
    record = tmp_path / "scan.md"
    record.write_text("git grep -l 観点 終了コード1\n", encoding="utf-8")
    original = _original(tmp_path, f"確認済み（{record}）")
    assert check_exec_review_return.main([original, "--cwd", str(tmp_path), "--start-head", _START]) == 0
    assert "合格" in capsys.readouterr().out


def test_rejects_with_the_receivers_reason(tmp_path, capsys):
    """受理されなかった返却の形（走査記録の無い申告と、入力と違う開始時点）を返却の前に見つける。  pyfltr: allow-comment"""
    original = _original(tmp_path, "確認済み（/nonexistent/scan.md）", start="1" * 9 + "2" * 31)
    assert check_exec_review_return.main([original, "--cwd", str(tmp_path), "--start-head", _START]) == 1
    error = capsys.readouterr().err
    assert "再発防止観点" in error and "開始時のHEAD" in error


def test_unreadable_original_fails(tmp_path):
    assert check_exec_review_return.main([str(tmp_path / "missing.md")]) == 2
