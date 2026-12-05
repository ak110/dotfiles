import pathlib

import pytest
import yaml

from agent_toolkit import atk
from agent_toolkit._atk.wi import entries, frontmatter
from agent_toolkit._common import frontmatter as common_frontmatter
from agent_toolkit._testing import git_repository
from agent_toolkit._testing.wi_bodies import AGENT_AWI_BODY
from agent_toolkit.atk_test import _FIXED_DT, _setup_notes


def test_write_entry_text_normalizes_crlf(
    tmp_path: pathlib.Path,
) -> None:
    """CRLFをLFのbytesで保存する。"""
    path = tmp_path / "entry.md"
    frontmatter.write_entry_text(path, "1行目\r\n2行目\r3行目\n")

    assert path.read_bytes() == "1行目\n2行目\n3行目\n".encode()


def test_decode_entry_text_normalizes_crlf_and_cr() -> None:
    """UTF-8のCRLFと単独CRをLFへ正規化する。"""
    assert frontmatter.decode_entry_text(b"1\r\n2\r3\n") == "1\n2\n3\n"


@pytest.mark.parametrize("newline", ["\n", "\r\n"])
def test_bom_input_keeps_body_and_entry_operations(tmp_path: pathlib.Path, newline: str) -> None:
    """先頭のBOMはfrontmatterの解析でだけ除き、本文中のBOM文字と、名前を指定した読取・保存で扱う原文は保持する。"""
    plain = "---\ntype: awi\ntarget_repo: github.com/example/repo\n---\n\ufeff本文\n途中\ufeffの文字\n"
    decoded = frontmatter.decode_entry_text(("\ufeff" + plain).replace("\n", newline).encode("utf-8"))
    assert frontmatter.parse_frontmatter(decoded) == frontmatter.parse_frontmatter(plain)
    parsed = frontmatter.parse_frontmatter(decoded)
    assert parsed is not None and parsed[1] == "\ufeff本文\n途中\ufeffの文字\n"
    inbox = tmp_path / "inbox"
    inbox.mkdir()
    path = inbox / "20261013-000000-001.md"
    frontmatter.write_entry_text(path, decoded)
    assert path.read_bytes() == ("\ufeff" + plain).encode("utf-8")
    records, missing = entries.read_named_entries(tmp_path, [(path.name, path.name)], target_repo=None)
    assert not missing and records[0][4] == "awi"
    assert records[0][2] == decoded


@pytest.mark.usefixtures("leaf_git_commands")
@pytest.mark.cpu_limit(
    1.5,
    reason=("実Gitの状態・履歴を使う結合境界。修正前Linux4並列全件計測の所有CPU最大0.821秒。"),
)
@pytest.mark.parametrize("bom", ["", "\ufeff"])
def test_public_wi_add_edit_show_accepts_bom(tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str], bom: str) -> None:
    """公開CLIの投入・編集・表示が先頭BOMの有無で同じ管理情報と本文を扱う。"""
    notes = _setup_notes(tmp_path)
    git_repository.init_repository(notes, initial_branch="main")
    git_repository.commit_all(notes, "初期状態")
    body = tmp_path / "body.md"
    body.write_text(bom + "---\nalert_keys: before\n---\n\n" + AGENT_AWI_BODY, encoding="utf-8")
    with pytest.raises(SystemExit) as added:
        atk.main(["wi", "add", "--target-repo=github.com/example/repo", "--body-file", str(body)], home=tmp_path, now=_FIXED_DT)
    assert added.value.code == 0
    path = next(entries.iter_entries(notes, ("inbox",), None))[0]
    parsed = frontmatter.parse_frontmatter(path.read_text(encoding="utf-8"))
    assert parsed is not None and parsed[0]["alert_keys"] == "before"
    body.write_text(bom + "---\nalert_keys: after\n---\n\n" + AGENT_AWI_BODY + "\n途中\ufeffの文字", encoding="utf-8")
    with pytest.raises(SystemExit) as edited:
        atk.main(
            ["wi", "edit", path.name, "--target-repo=github.com/example/repo", "--body-file", str(body)],
            home=tmp_path,
            now=_FIXED_DT,
        )
    assert edited.value.code == 0
    capsys.readouterr()
    with pytest.raises(SystemExit) as shown:
        atk.main(["wi", "show", path.name], home=tmp_path, now=_FIXED_DT)
    assert shown.value.code == 0
    output = capsys.readouterr().out
    assert "alert_keys: after" in output and "途中\ufeffの文字" in output
    assert "target_repo: github.com/example/repo" in output


class TestParseFrontmatter:
    """parse_frontmatterの契約テスト。"""

    @pytest.mark.parametrize(
        "text",
        [
            "target_repo: example\n本文",
            "---\ninvalid: [unterminated\n---\n本文",
            "---\n- item1\n- item2\n---\n本文",
            "---\nnull\n---\n本文",
            "---\n~\n---\n本文",
        ],
        ids=["no-delimiter", "yaml-syntax-error", "top-level-sequence", "top-level-null", "top-level-tilde"],
    )
    def test_parse_frontmatter_returns_none_for_non_mapping_frontmatter(self, text: str) -> None:
        assert frontmatter.parse_frontmatter(text) is None

    @pytest.mark.parametrize(("text", "body"), [("---\n---\n", ""), ("---\n---\n本文のみ", "本文のみ")])
    def test_parse_frontmatter_returns_empty_dict_for_empty_frontmatter(self, text: str, body: str) -> None:
        assert frontmatter.parse_frontmatter(text) == ({}, body)

    def test_parse_frontmatter_keeps_nested_and_typed_structures(self) -> None:
        text = """---
queue_schedule:
  type: normal
  carry_count: 2
depends_on:
  - a.md
  - b.md
metadata:
  nested_map:
    key: value
  nested_list:
    - a
    - b
---
本文"""
        assert frontmatter.parse_frontmatter(text) == (
            {
                "queue_schedule": {"type": "normal", "carry_count": 2},
                "depends_on": ["a.md", "b.md"],
                "metadata": {"nested_map": {"key": "value"}, "nested_list": ["a", "b"]},
            },
            "本文",
        )

    @pytest.mark.parametrize(
        ("source", "expected"),
        [
            ("flag: yes\n", "yes"),
            ("flag: no\n", "no"),
            ("flag: on\n", "on"),
            ("flag: off\n", "off"),
            ("flag: true\n", "true"),
            ("flag: 42\n", "42"),
            ("flag: 1.5\n", "1.5"),
            ("flag: null\n", "null"),
            ("flag: ~\n", "~"),
            ("flag: 2024-01-01T12:00:00+09:00\n", "2024-01-01T12:00:00+09:00"),
        ],
    )
    def test_parse_frontmatter_keeps_bool_null_number_and_timestamp_scalars_as_literal_string(
        self, source: str, expected: str
    ) -> None:
        assert frontmatter.parse_frontmatter(f"---\n{source}---\n本文") == ({"flag": expected}, "本文")

    def test_parse_frontmatter_does_not_mutate_body_leading_or_trailing_bytes(self) -> None:
        original_body = "  先頭空白\n本文\n末尾改行\n"
        result = frontmatter.parse_frontmatter(f"---\ntarget_repo: example\n---\n{original_body}")
        assert result is not None
        assert result[1] == original_body

    def test_serialize_frontmatter_preserves_insertion_order(self) -> None:
        data = {"target_repo": "example", "type": "normal", "custom_key": "value"}
        lines = frontmatter.serialize_frontmatter(data, "本文").split("\n")
        assert lines[0] == "---"
        assert "target_repo:" in lines[1]
        assert "type:" in lines[2]
        assert "custom_key:" in lines[3]
        assert lines[4] == "---"
        assert lines[5] == "本文"

    @pytest.mark.parametrize(
        "frontmatter_source",
        [
            "target_repo: example\ntype: normal\nsource: awi\n",
            "created: 2024-01-01T12:00:00+09:00\n",
            "created: 2024-01-01T12:00:00Z\n",
            "flag: yes\n",
            "flag: no\n",
            "flag: on\n",
            "flag: off\n",
            "value: null\n",
            "value: ~\n",
            "code: 0042\n",
            "nested:\n  key: value\n  list:\n    - a\n    - b\n",
        ],
    )
    def test_round_trip_over_fixed_scalar_shapes_preserves_literal_values(self, frontmatter_source: str) -> None:
        parsed = frontmatter.parse_frontmatter(f"---\n{frontmatter_source}---\n本文")
        assert parsed is not None
        data, body = parsed
        assert frontmatter.parse_frontmatter(frontmatter.serialize_frontmatter(data, body)) == (data, body)


def test_parse_frontmatter_keeps_bool_type_only_for_important() -> None:
    """型付きの値を使うキーはimportantで、他のbool様の値は文字列のまま保つ。"""
    assert frontmatter.parse_frontmatter("---\ntype: awi\nflag: true\n---\n\n本文\n") == (
        {"type": "awi", "flag": "true"},
        "\n本文\n",
    )
    assert frontmatter.parse_frontmatter("---\ntype: awi\nimportant: true\n---\n\n本文\n") == (
        {"type": "awi", "important": True},
        "\n本文\n",
    )


@pytest.mark.parametrize(
    "source",
    [
        "type: awi\nstate: inbox\ntarget_repo: github.com/ak110/dotfiles\n",
        "title: 日本語の値 と 空白\nurl: https://example.com/a#b\nratio: 1:2\n",
        'quote: it\'s "ok"\nflag: yes\nempty_like: ~\ncode: 0042\n',
        "created: '2026-06-21T10:57:03.425545'\n",
        "comment: value # 注記\n",
        "colon: a: b\n",
        "trailing: value:\n",
        "blank:\n",
        "list:\n  - a\n",
        "important: true\n",
        "- top-level-sequence\n",
        "key: [a, b]\n",
        "key: &anchor value\n",
    ],
)
def test_simple_frontmatter_lines_match_yaml_result(source: str) -> None:
    text = f"---\n{source}---\n本文"
    try:
        literal = yaml.load(source, Loader=common_frontmatter._LiteralScalarLoader)  # pylint: disable=protected-access
        typed = yaml.load(source, Loader=common_frontmatter._SafeLoaderBase)  # pylint: disable=protected-access
    except yaml.YAMLError:
        literal = typed = None
    expected = None
    if isinstance(literal, dict):
        assert isinstance(typed, dict)
        expected = (
            {key: typed[key] if key in {"queue_schedule", "important"} else value for key, value in literal.items()},
            "本文",
        )
    assert frontmatter.parse_frontmatter(text) == expected
