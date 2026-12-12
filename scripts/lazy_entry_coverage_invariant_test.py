import check_entry_imports


def test_lazy_files_belong_to_checked_entries() -> None:
    """各環境の起動はCIに任せ、実行レビュー前には対象の抜けだけを調べる。  pyfltr: allow-comment"""
    problems = check_entry_imports._check_lazy_files_have_entry()  # pylint: disable=protected-access  # noqa: SLF001
    assert not problems, "\n".join(problems)
