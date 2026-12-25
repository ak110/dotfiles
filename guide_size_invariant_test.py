import pathlib

from scripts.verification_scan_rules import scan_files

_LIMIT = 40_000


def _guide_size(paths: list[pathlib.Path]) -> int:
    return sum(len(path.read_text(encoding="utf-8")) for path in paths)


def _size_problem(size: int) -> str:
    if size <= _LIMIT:
        return ""
    return (
        f"docs/guide/（用語集を除く）が{size}字で、上限の{_LIMIT}字を{size - _LIMIT}字超えた。"
        "足す分だけ別の文を消す。残すのは、画面と`--help`だけでは分からない手順と選び方だけにする。"
        "上限はユーザーの決定である（docs/development/concepts-document-writing.md）。"
    )


def test_guide_stays_within_the_size_limit() -> None:
    paths = scan_files(__file__)
    assert paths
    problem = _size_problem(_guide_size(paths))
    assert not problem, problem


def test_guide_over_the_limit_tells_what_to_remove(tmp_path: pathlib.Path) -> None:
    page = tmp_path / "page.md"
    page.write_text("あ" * _LIMIT, encoding="utf-8")
    assert not _size_problem(_guide_size([page]))
    page.write_text("あ" * (_LIMIT + 1), encoding="utf-8")
    assert "足す分だけ別の文を消す" in _size_problem(_guide_size([page]))
