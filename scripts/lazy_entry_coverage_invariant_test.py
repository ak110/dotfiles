import check_entry_imports


def test_lazy_files_belong_to_checked_entries() -> None:
    problems = check_entry_imports._check_lazy_files_have_entry()  # noqa: SLF001
    assert not problems, "\n".join(problems)
