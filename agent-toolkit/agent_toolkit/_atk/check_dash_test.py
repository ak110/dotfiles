"""agent-toolkit/agent_toolkit/_atk/check_dash.py のテスト。

禁止されたダッシュ文字を検出するスクリプトをfork-server経由（フォールバック時はsubprocess）で起動し、
違反検出・除外・出力形式・ディレクトリ再帰・拡張子フィルタを検証する。
"""

import pathlib
import re
import subprocess
import tomllib

import pytest

from agent_toolkit._testing import (
    fork_runner as _fork_runner,  # noqa: E402  # pylint: disable=wrong-import-position,import-error
)

_SCRIPT = pathlib.Path(__file__).resolve().parent / "check_dash.py"


_EM_DASH = "—"
_HORIZ_BAR = "―"
_BOX_SINGLE = "─"
_BOX_DOUBLE = "──"


def _run(*args: str) -> subprocess.CompletedProcess[str]:
    return _fork_runner.run_script(_SCRIPT, argv=args)


def _write(path: pathlib.Path, content: str) -> pathlib.Path:
    path.write_text(content, encoding="utf-8")
    return path


_EM = "em-dash(U+2014)"
_BAR = "horizontal-bar(U+2015)"
_DOUBLE = "double-dash(U+2500x2)"

# 判定は1件ずつ別の対象で見る。1回の起動へまとめ、対象名ごとの診断（行・列・種別）を照合する。
_FLAGGED: dict[str, tuple[str, list[tuple[int, int, str]]]] = {
    "em-dash": (f"本文{_EM_DASH}続き\n", [(1, 3, _EM)]),
    "horizontal-bar": (f"# 見出し{_HORIZ_BAR}説明\n", [(1, 6, _BAR)]),
    "double-box-dash": (f"区切り{_BOX_DOUBLE}線\n", [(1, 4, _DOUBLE)]),
    "second-line": (f"1行目\n2行目{_EM_DASH}続き\n", [(2, 4, _EM)]),
    "nested-shorter-fence": (
        f"````text\n```\n{_EM_DASH}\n```\n````\nその後{_EM_DASH}を含む\n",
        [(6, 4, _EM)],
    ),
    "different-fence-kind": (f"```text\n~~~\n{_EM_DASH}\n~~~\n```\nその後{_EM_DASH}を含む\n", [(6, 4, _EM)]),
    "four-space-indented-fence": (f"    ```text\n地の文{_EM_DASH}続き\n    ```\n", [(2, 4, _EM)]),
    "inline-code-outside": (f"`ok`{_EM_DASH}外側\n", [(1, 5, _EM)]),
    "escaped-backticks": (f"\\`{_EM_DASH}\\`を含む\n", [(1, 3, _EM)]),
    "longer-backtick-run": (f"`{_EM_DASH}``を含む\n", [(1, 2, _EM)]),
    "after-multiline-span": (f"``\n{_EM_DASH}\n``\n外側{_EM_DASH}\n", [(4, 3, _EM)]),
    "span-over-blank-line": (f"`\n{_EM_DASH}\n\n`\n", [(2, 1, _EM)]),
    "span-over-list-item": (f"- `{_EM_DASH}\n- second`\n", [(1, 4, _EM)]),
    "span-over-heading": (f"`{_EM_DASH}\n### heading `\n", [(1, 2, _EM)]),
    "span-over-quote": (f"`{_EM_DASH}\n> quote `\n", [(1, 2, _EM)]),
    "span-over-thematic-break": (f"`{_EM_DASH}\n***\ntext `\n", [(1, 2, _EM)]),
    "url-ended-by-dashes": (
        f"https://example.com/{_EM_DASH}/{_HORIZ_BAR}/{_BOX_DOUBLE}\n",
        [(1, 21, _EM), (1, 23, _BAR), (1, 25, _DOUBLE)],
    ),
    "relative-link": (f"docs/{_EM_DASH}/guide.md\n", [(1, 6, _EM)]),
    "url-ended-by-japanese": (f"https://example.com/aを参照する{_EM_DASH}外側\n", [(1, 27, _EM)]),
    "url-ended-by-angle": (f"https://example.com/path>{_EM_DASH}外側\n", [(1, 26, _EM)]),
    "url-ended-by-space": (f"https://example.com/path {_EM_DASH}外側\n", [(1, 26, _EM)]),
    **{
        f"url-{scheme}": (f"{url}を参照する{_EM_DASH}外側\n", [(1, len(url) + 6, _EM)])
        for scheme, url in {
            "ftp": "ftp://example.com/path",
            "custom": "custom+scheme://example.com/path",
            "www": "www.example.com/path",
            "ipv6": "http://[::1]:8080/path",
        }.items()
    },
}

_CLEAN = {
    "clean-text": "# header\n\n通常のテキスト。\n",
    "en-dash": "範囲: 1–3\n",
    "hyphen": "2024-01-01\n",
    "single-box-dash": f"単独{_BOX_SINGLE}文字\n",
    "backtick-fence": f"通常文\n```text\n{_EM_DASH}\n```\n本文\n",
    "tilde-fence": f"~~~\n{_EM_DASH}\n~~~\n",
    "four-backtick-fence": f"````\n{_EM_DASH}\n````\n",
    "four-tilde-fence": f"~~~~\n{_EM_DASH}\n~~~~\n",
    "closing-candidate-with-info-string": f"```\n```text\n{_EM_DASH}\n```\n```\n",
    "inline-code": f"`{_EM_DASH}`の使い方\n",
    "span-closes-after-backslash": f"`{_EM_DASH}\\`を含む\n",
    "multiline-span": f"``\n{_EM_DASH}\n``\n",
    "span-in-indented-list": f"- item\n    `{_EM_DASH}`\n",
    "multiline-span-in-list": f"- ``\n  {_EM_DASH}\n  ``\n",
    "multiline-span-in-quote": f"> ``\n> {_EM_DASH}\n> ``\n",
    "span-opener-in-setext-heading": f"`{_EM_DASH}\nheading `\n---\n",
    "indented-code-block": f"    {_EM_DASH}\n",
    "plain-fence": f"```\n{_EM_DASH}\n```\n",
}


def test_each_text_is_judged_alone(tmp_path: pathlib.Path) -> None:
    paths = []
    for name, content in {**{key: value[0] for key, value in _FLAGGED.items()}, **_CLEAN}.items():
        paths.append(str(_write(tmp_path / f"{name}.md", content)))
    result = _run(*paths)
    found: dict[str, list[tuple[int, int, str]]] = {}
    for line in result.stderr.splitlines():
        match = re.match(r"(.+)\.md:(\d+):(\d+): error: (\S+) ", line)
        if match:
            found.setdefault(pathlib.Path(match[1]).name, []).append((int(match[2]), int(match[3]), match[4]))
    assert found == {name: expected for name, (_content, expected) in _FLAGGED.items()}
    assert result.returncode == 1


def test_diagnostic_format_and_next_action(tmp_path: pathlib.Path) -> None:
    path = _write(tmp_path / "doc.md", f"abc{_EM_DASH}def\n")
    result = _run(str(path))
    assert result.returncode == 1
    assert f'{path}:1:4: error: em-dash(U+2014) "' in result.stderr
    config = tomllib.loads((_SCRIPT.parents[3] / "pyproject.toml").read_text(encoding="utf-8"))
    pattern = config["tool"]["pyfltr"]["custom-commands"]["writing-check-dash"]["error-pattern"]
    diagnostic = re.fullmatch(pattern, result.stderr.splitlines()[0])
    assert diagnostic is not None
    assert (diagnostic["severity"], diagnostic["file"], diagnostic["line"], diagnostic["column"]) == (
        "error",
        str(path),
        "1",
        "4",
    )
    next_action = result.stderr.splitlines()[-1]
    assert next_action.startswith("次の操作: ")
    assert "読点" in next_action


@pytest.mark.parametrize("invalid_kind", ["missing", "invalid-utf8"])
def test_batch_with_unreadable_target_fails(tmp_path: pathlib.Path, invalid_kind: str) -> None:
    """正常な対象と未読取の対象を同時に指定した場合は、バッチ全体の未完了を終了コードで伝える。"""
    good = _write(tmp_path / "good.md", "正常な本文。\n")
    invalid = tmp_path / "unreadable.md"
    if invalid_kind == "invalid-utf8":
        invalid.write_bytes(b"\xff")
    result = _run(str(good), str(invalid))
    assert result.returncode == 2
    assert "error: 対象ファイルを読み取れない" in result.stderr
    assert "次の操作: " in result.stderr


def test_multiple_files_report_only_the_violating_one(tmp_path: pathlib.Path) -> None:
    good = _write(tmp_path / "good.md", "正常なテキスト\n")
    bad = _write(tmp_path / "bad.md", f"{_EM_DASH}\n")
    result = _run(str(good), str(bad))
    assert result.returncode == 1
    assert str(bad) in result.stderr
    assert str(good) not in result.stderr


def test_directory_scans_markdown_and_skips_known_directories(tmp_path: pathlib.Path) -> None:
    dash = f"{_EM_DASH}\n"
    (tmp_path / "docs").mkdir()
    scanned = [_write(tmp_path / "docs" / "ng.md", dash), _write(tmp_path / "note.md.tmpl", dash)]
    skipped = [_write(tmp_path / "docs" / "ignore.txt", dash), _write(tmp_path / "raw.tmpl", dash)]
    for excluded in (".git", ".venv", "node_modules", "__pycache__", "site"):
        (tmp_path / excluded).mkdir()
        skipped.append(_write(tmp_path / excluded / "x.md", dash))
    result = _run(str(tmp_path))
    assert result.returncode == 1
    assert all(str(path) in result.stderr for path in scanned)
    assert not any(str(path) in result.stderr for path in skipped)


def test_directory_argument_with_excluded_name_is_scanned(tmp_path: pathlib.Path) -> None:
    root = tmp_path / "site"
    root.mkdir()
    target = _write(root / "doc.md", f"{_EM_DASH}\n")
    result = _run(str(root))
    assert result.returncode == 1
    assert str(target) in result.stderr
