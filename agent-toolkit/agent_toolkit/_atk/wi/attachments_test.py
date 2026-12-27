import json
import pathlib
import re
import time

import pytest

from agent_toolkit import atk
from agent_toolkit._atk import config_settings, secret_values
from agent_toolkit._atk.wi import attachments, bulk_sync, sync
from agent_toolkit._atk.wi.web_input import WebInputError
from agent_toolkit._testing import git_repository as git
from agent_toolkit._testing import isolation
from agent_toolkit._testing.wi_entry_files import entry_path

leaf_git_commands = git.leaf_git_commands

_NAME = "20261125-101303-001.md"
_MIB = 1024 * 1024
_SECRET = "k7Qz" * 5
_RETIRED_RECORD = f"{500 * _MIB} {'0' * 32}\n"


def _command(notes: pathlib.Path, monkeypatch: pytest.MonkeyPatch, *args: str) -> None:
    monkeypatch.setenv("AGENT_TOOLKIT_PRIVATE_NOTES", str(notes))
    with pytest.raises(SystemExit) as exited:
        atk.main(["wi", *args], home=notes.parent)
    assert exited.value.code == 0


@pytest.mark.usefixtures("leaf_git_commands")
@pytest.mark.parametrize("single", [False, True], ids=["bulk", "single"])
def test_attachments_sync_and_remove(
    tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch, single: bool
) -> None:
    upstream = git.init_bare_repository(tmp_path / "upstream")
    first = git.init_repository(tmp_path / "first", initial_branch="main", origin=str(upstream))
    wi = entry_path(first, _NAME, state="inbox")
    wi.write_text("---\ntarget_repo: github.com/example/foo\ntype: awi\nstate: inbox\n---\n\n# 本文\n", encoding="utf-8")
    git.commit_all(first, "WI")
    git.run_git(first, "push", "-u", "origin", "main")
    second = tmp_path / "second"
    git.run_git(tmp_path, "clone", str(upstream), str(second))

    log = tmp_path / "log.txt"
    log.write_bytes(b"test log")
    image = tmp_path / "image.png"
    image.write_bytes(b"test bytes")
    _command(first, monkeypatch, "attach", _NAME, str(log), str(image))
    _command(second, monkeypatch, "attachments", _NAME)
    assert "attachments/20261125-101303-001/log.txt" in capsys.readouterr().out
    _command(second, monkeypatch, "show", "--skip-pull", _NAME)
    assert "/attachments/20261125-101303-001/log.txt)" in capsys.readouterr().out
    assert attachments.read_attachment(second, _NAME, log.name) == (b"test log", None)

    _command(second, monkeypatch, "detach", _NAME, log.name)
    with sync.repo_lock(first):
        sync.pull(first)
        assert [path.name for path in attachments.paths(first, _NAME)] == [image.name]
        if not single:
            bulk_sync.remove_candidates(first, [(wi, "", "", "inbox", "awi")], note=None)
    if single:
        isolation.allow_owned_background_sync(monkeypatch, tmp_path)
        _command(first, monkeypatch, "rm", _NAME, "--target-repo=github.com/example/foo")
        assert not attachments.paths(first, _NAME)
        expected = git.git_output(first, "rev-parse", "HEAD")
        while git.git_output(upstream, "rev-parse", "HEAD") != expected:
            time.sleep(0.02)
        assert git.git_output(upstream, "rev-parse", "HEAD") == expected
    with sync.repo_lock(second):
        sync.pull(second)
    assert not attachments.paths(second, _NAME)
    assert not git.git_output(second, "status", "--porcelain")


@pytest.fixture(name="notes")
def _notes(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> pathlib.Path:
    notes = git.init_repository(tmp_path / "notes", initial_branch="main")
    wi = entry_path(notes, _NAME, state="inbox")
    wi.write_text("---\ntarget_repo: github.com/example/foo\ntype: awi\nstate: inbox\n---\n\n# 本文\n", encoding="utf-8")
    git.commit_all(notes, "WI")
    monkeypatch.setenv("AGENT_TOOLKIT_PRIVATE_NOTES", str(notes))
    return notes


def _atk(notes: pathlib.Path, *args: str) -> int:
    with pytest.raises(SystemExit) as exited:
        atk.main(["wi", *args], home=notes.parent)
    assert isinstance(exited.value.code, int)
    return exited.value.code


def _source(notes: pathlib.Path, name: str, content: bytes) -> str:
    source = notes.parent / name
    source.write_bytes(content)
    return str(source)


def _saved(notes: pathlib.Path) -> dict[str, bytes]:
    return {path.name: path.read_bytes() for path in attachments.paths(notes, _NAME)}


def _commits(notes: pathlib.Path) -> int:
    return int(git.git_output(notes, "rev-list", "--count", "HEAD"))


@pytest.mark.usefixtures("leaf_git_commands")
def test_attach_replaces_only_when_asked(notes: pathlib.Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert _atk(notes, "attach", _NAME, _source(notes, "a.txt", b"old")) == 0
    before = _commits(notes)
    sources = [_source(notes, "a.txt", b"new"), _source(notes, "b.txt", b"added")]

    capsys.readouterr()
    assert _atk(notes, "attach", _NAME, *sources) != 0
    assert _saved(notes) == {"a.txt": b"old"}
    assert _commits(notes) == before
    rejected = capsys.readouterr().err
    assert "a.txt" in rejected and rejected.index("--replace") < rejected.index("別の名前")

    assert _atk(notes, "attach", "--replace", _NAME, *sources) == 0
    assert _saved(notes) == {"a.txt": b"new", "b.txt": b"added"}
    assert _commits(notes) == before + 1
    assert not git.git_output(notes, "status", "--porcelain")


@pytest.mark.usefixtures("leaf_git_commands")
def test_attach_skips_files_already_saved_with_the_same_content(notes: pathlib.Path) -> None:
    log = _source(notes, "log.txt", f"password={_SECRET}\n".encode())
    assert _atk(notes, "attach", _NAME, log) == 0
    saved = _saved(notes)
    assert _SECRET.encode() not in saved["log.txt"]

    assert _atk(notes, "attach", _NAME, log, _source(notes, "b.txt", b"added")) == 0
    assert _saved(notes) == {**saved, "b.txt": b"added"}
    before = _commits(notes)
    assert _atk(notes, "attach", _NAME, log) == 0
    assert _atk(notes, "attach", _NAME, _source(notes, "Log.txt", pathlib.Path(log).read_bytes())) == 0
    assert _saved(notes) == {**saved, "b.txt": b"added"}
    assert _commits(notes) == before


@pytest.mark.usefixtures("leaf_git_commands")
@pytest.mark.parametrize(
    "content",
    [b"x" * (5 * _MIB + 1), b"\x00\x01\xff" + f"password={_SECRET}\n".encode() + b"\x00"],
    ids=["file-limit", "secret"],
)
def test_failed_replacement_keeps_the_old_attachment(notes: pathlib.Path, content: bytes) -> None:
    assert _atk(notes, "attach", _NAME, _source(notes, "a.bin", b"old")) == 0
    sources = [_source(notes, "b.txt", b"added"), _source(notes, "a.bin", content)]
    assert _atk(notes, "attach", "--replace", _NAME, *sources) != 0
    assert _saved(notes) == {"a.bin": b"old"}
    assert not git.git_output(notes, "status", "--porcelain")


def test_replacement_is_measured_by_the_total_after_replacing(tmp_path: pathlib.Path) -> None:
    _prepare(tmp_path, existing=20 * _MIB, stored=500 * _MIB)
    replacement = tmp_path / "existing.bin"
    replacement.write_bytes(b"new")
    sources = [*_sources(tmp_path, [5 * _MIB]), replacement]
    changed = attachments._add(tmp_path, _NAME, sources, replace=True)  # noqa: SLF001
    assert sorted(path.name for path in changed) == ["existing.bin", "log0.txt"]
    assert {name: len(data) for name, data in _saved(tmp_path).items()} == {"existing.bin": 3, "log0.txt": 5 * _MIB}


def test_history_is_not_replaced(tmp_path: pathlib.Path) -> None:
    history = tmp_path / "attachments" / _NAME.removesuffix(".md") / "history.md"
    history.parent.mkdir(parents=True)
    content = b"<!-- atk:history:2026-12-26T00:00:00+00:00 -->\nrecord\n"
    history.write_bytes(content)
    source = tmp_path / "history.md"
    for data in (b"new", content):
        source.write_bytes(data)
        with pytest.raises(WebInputError, match="別の添付名を指定"):
            attachments._add(tmp_path, _NAME, [source], replace=True)  # noqa: SLF001
    assert history.read_bytes() == content


@pytest.mark.usefixtures("leaf_git_commands")
def test_detach_removes_all_names_or_none(notes: pathlib.Path) -> None:
    sources = [_source(notes, name, name.encode()) for name in ("a.txt", "b.txt", "c.txt")]
    assert _atk(notes, "attach", _NAME, *sources) == 0
    assert _atk(notes, "detach", _NAME, "a.txt", "missing.txt") != 0
    assert list(_saved(notes)) == ["a.txt", "b.txt", "c.txt"]
    assert _atk(notes, "detach", _NAME, "a.txt", "b.txt") == 0
    assert list(_saved(notes)) == ["c.txt"]


def _sources(directory: pathlib.Path, sizes: list[int]) -> list[pathlib.Path]:
    sources = []
    for i, size in enumerate(sizes):
        source = directory / f"log{i}.txt"
        source.write_bytes(b"x" * size)
        sources.append(source)
    return sources


def _prepare(notes: pathlib.Path, *, existing: int, stored: int) -> None:
    folder = notes / "attachments" / _NAME.removesuffix(".md")
    folder.mkdir(parents=True)
    if existing:
        with (folder / "existing.bin").open("wb") as file:
            file.truncate(existing)
    if stored > existing:
        other = folder.parent / "other"
        other.mkdir()
        with (other / "stored.bin").open("wb") as file:
            file.truncate(stored - existing)
    (folder.parent / "cumulative-bytes").write_text(_RETIRED_RECORD, encoding="ascii")


@pytest.fixture(name="retired_limit_keys")
def _retired_limit_keys(monkeypatch: pytest.MonkeyPatch) -> None:
    for key in ("wi_attachment_file_mib", "wi_attachment_item_mib", "wi_attachment_total_mib"):
        monkeypatch.setenv(config_settings.config_env_name(key), "1")


@pytest.mark.usefixtures("retired_limit_keys")
@pytest.mark.parametrize(
    ("label", "limit_mib", "existing", "stored", "sizes"),
    [
        ("1ファイル", 5, 0, 0, [5 * _MIB + 1]),
        ("1件のWIの合計", 20, 20 * _MIB - 1, 0, [2]),
        ("全WIの合計", 500, 0, 500 * _MIB - 1, [2]),
    ],
)
def test_rejects_over_fixed_limit(
    tmp_path: pathlib.Path, label: str, limit_mib: int, existing: int, stored: int, sizes: list[int]
) -> None:
    _prepare(tmp_path, existing=existing, stored=stored)
    with pytest.raises(ValueError, match=f"添付の上限超過（{label}、.*、上限: {limit_mib * _MIB}バイト）") as raised:
        attachments._add(tmp_path, _NAME, _sources(tmp_path, sizes))  # noqa: SLF001
    assert "atk config" not in str(raised.value)
    assert [path.name for path in attachments.paths(tmp_path, _NAME)] == (["existing.bin"] if existing else [])


@pytest.mark.usefixtures("retired_limit_keys")
def test_accepts_up_to_fixed_limit(tmp_path: pathlib.Path) -> None:
    _prepare(tmp_path, existing=20 * _MIB - 1, stored=500 * _MIB - 1)
    written = attachments._add(tmp_path, _NAME, _sources(tmp_path, [1]))  # noqa: SLF001
    assert [path.name for path in written] == ["log0.txt"]
    assert (tmp_path / "attachments/cumulative-bytes").read_text(encoding="ascii") == _RETIRED_RECORD


@pytest.mark.parametrize("encoding", ["utf-8", "utf-8-sig", "cp932", "utf-16", "utf-16-be", "utf-32", "utf-32-be"])
def test_text_secret_is_saved_hidden(tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str], encoding: str) -> None:
    source = tmp_path / "log.txt"
    source.write_bytes(f"# 記録\r\npassword={_SECRET}\r\n終了コード0\r\n".encode(encoding))
    (saved,) = attachments._add(tmp_path, _NAME, [source])  # noqa: SLF001
    marker = secret_values.marker(secret_values.CREDENTIAL_NAME)
    if encoding == "cp932":
        assert saved.read_bytes() == source.read_bytes().replace(_SECRET.encode(), marker.encode())
    else:
        assert saved.read_bytes().decode(encoding) == f"# 記録\r\npassword={marker}\r\n終了コード0\r\n"
    assert capsys.readouterr().err == "情報: 秘匿値を伏せて保存した: log.txt\n"


@pytest.mark.parametrize("encoding", ["utf-8", "utf-16"])
@pytest.mark.parametrize("before", ["接続先は", "値は", "（", "：", "入"])
@pytest.mark.parametrize(
    "form", ["https://user:{}@host/db です", "Bearer {} を使う", "Authorization: token {}", "API_TOKEN={}。"]
)
def test_secret_right_after_japanese_is_hidden(tmp_path: pathlib.Path, before: str, form: str, encoding: str) -> None:
    source = tmp_path / "log.txt"
    source.write_text(before + form.format(_SECRET), encoding=encoding)
    (saved,) = attachments._add(tmp_path, _NAME, [source])  # noqa: SLF001
    marker = secret_values.marker(secret_values.CREDENTIAL_NAME)
    assert saved.read_text(encoding=encoding) == before + form.format(marker)


def test_binary_secret_is_rejected_without_changing_the_file(tmp_path: pathlib.Path) -> None:
    source = tmp_path / "archive.bin"
    source.write_bytes(b"\x00\x01\xff" + f"password={_SECRET}\n".encode() + b"\x00\x02")
    with pytest.raises(ValueError, match="文字でない添付に秘匿値"):
        attachments._add(tmp_path, _NAME, [source])  # noqa: SLF001
    assert not attachments.paths(tmp_path, _NAME)


@pytest.mark.parametrize(
    ("filename", "content"),
    [
        ("metrics.json", '{"input_tokens": 1234, "cache_read_tokens": 99}\n'),
        ("summary.md", "| output_tokens: 5120 |\n"),
        ("measure.py", "    short_write_tokens=s\n"),
        ("rec_cost.py", '    "mean_read_tokens": round(sum(reads)/len(reads)) if reads else 0,\n'),
        ("speed.md", "BOUNDARY_TOKENS = 385_000\n"),
        ("observe.yaml", "GH_TOKEN: ${{ github.token }}\n"),
        ("dispositions.md", "`redact_secrets.ts:load（`\n"),
        ("compare.py", "if token == value:\n"),
    ],
)
def test_accepts_token_counts_and_identifier_assignments(tmp_path: pathlib.Path, filename: str, content: str) -> None:
    _prepare(tmp_path, existing=0, stored=0)
    source = tmp_path / filename
    source.write_text(content, encoding="utf-8")
    written = attachments._add(tmp_path, _NAME, [source])  # noqa: SLF001
    assert filename in [path.name for path in written]


def test_rejects_symlink_attachment_parent(tmp_path: pathlib.Path) -> None:
    target = tmp_path / "target"
    target.mkdir()
    (target / "log.txt").write_text("本文", encoding="utf-8")
    try:
        (tmp_path / "attachments").symlink_to(target, target_is_directory=True)
    except OSError as error:
        pytest.skip(f"この環境ではシンボリックリンクを作成できない: {error}")
    with pytest.raises(ValueError, match="通常のファイルまたはディレクトリ以外"):
        attachments.paths(tmp_path, _NAME)


def test_total_limit_guides_to_the_remaining_capacity(tmp_path: pathlib.Path) -> None:
    _prepare(tmp_path, existing=1, stored=500 * _MIB)
    with pytest.raises(WebInputError, match="全WIの合計") as raised:
        attachments._add(tmp_path, _NAME, _sources(tmp_path, [1]))  # noqa: SLF001
    assert "残りの容量に収まる" in raised.value.next_action
    replaced = attachments.Changes(added=[("new.txt", b"x")], removed={"existing.bin": None})
    with replaced.applied(tmp_path, _NAME):
        pass
    assert [path.name for path in attachments.paths(tmp_path, _NAME)] == ["new.txt"]


@pytest.mark.parametrize("directory", [False, True])
def test_unreadable_source_explains_reason(tmp_path: pathlib.Path, directory: bool) -> None:
    source = tmp_path / "log.txt"
    if directory:
        source.mkdir()
    with pytest.raises(WebInputError, match=f"添付を読めない: {re.escape(str(source))}"):
        attachments._add(tmp_path, _NAME, [source])  # noqa: SLF001


def test_unusable_items_do_not_hide_attachments(tmp_path: pathlib.Path) -> None:
    folder = tmp_path / "attachments" / _NAME.removesuffix(".md")
    (folder / "__pycache__").mkdir(parents=True)
    (folder / "work").mkdir()
    (folder / "メモ.txt").write_text("手で置いたファイル", encoding="utf-8")
    (folder / "log.txt").write_text("本文", encoding="utf-8")

    assert [path.name for path in attachments.paths(tmp_path, _NAME)] == ["log.txt"]
    assert attachments.skipped_names(tmp_path, _NAME) == ["__pycache__", "work", "メモ.txt"]


def test_json_attachment_preserves_syntax_and_measurements_while_hiding_secrets(tmp_path: pathlib.Path) -> None:
    measured = 5.535362750458535e-06
    payload = {
        "token": measured,
        "docker buildx history ls": measured,
        "api_key": _SECRET,
        "nested": {"note": f"Bearer {_SECRET}", "quoted": 'fx"&91-secret'},
    }
    raw = json.dumps(payload).encode("utf-8")
    catalog = secret_values.Catalog(values=(("QUOTED_KEY", 'fx"&91-secret'),))

    only_metrics = json.dumps({"token": measured, "docker buildx history ls": measured}).encode("utf-8")
    assert attachments.mask(only_metrics, secret_values.Catalog(())) == only_metrics

    masked_bytes = attachments.mask(raw, catalog)
    parsed = json.loads(masked_bytes.decode("utf-8"))
    assert parsed["token"] == measured
    assert parsed["docker buildx history ls"] == measured
    assert parsed["api_key"] == secret_values.marker(secret_values.CREDENTIAL_NAME)
    assert _SECRET not in parsed["nested"]["note"]
    assert parsed["nested"]["quoted"] == secret_values.marker("QUOTED_KEY")
    assert _SECRET.encode() not in masked_bytes

    source = tmp_path / "metrics.json"
    source.write_bytes(
        json.dumps({"token": measured, "docker buildx history ls": measured, "password": _SECRET}).encode("utf-8")
    )
    (saved,) = attachments._add(tmp_path, _NAME, [source])  # noqa: SLF001
    saved_data = json.loads(saved.read_text(encoding="utf-8"))
    assert saved_data["token"] == measured
    assert saved_data["docker buildx history ls"] == measured
    assert saved_data["password"] == secret_values.marker(secret_values.CREDENTIAL_NAME)


def test_json_attachment_preserves_formatting_special_values_and_all_secret_forms(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    irregular = "Zx9Qw7Er5Ty3Ui1Op0As8Df6Gh4"
    quoted_pw = 'Zx9Qw7Er5Ty3\\"Ui1Op0As8Df6Gh4'
    key1, key2 = "sk-ant-api03-" + "a1B2" * 6, "sk-ant-api03-" + "c3D4" * 6
    catalog = secret_values.Catalog(
        values=(("NUM_SECRET", "98765432109876543210"),),
        expressions=(("PIN_PAIR", r'"pin": "[a-z0-9]{10,}"'), ("NUM_EXPR", r"55555555551234567890")),
    )
    monkeypatch.setattr(secret_values, "collect", lambda: catalog)

    raw_text = (
        "{\n"
        f'  "api_key": "{irregular}",\n'
        f'  "cmd": "login {irregular} done",\n'
        f'  "password": "{quoted_pw}",\n'
        '  "num_val": 98765432109876543210,\n'
        '  "num_re": 55555555551234567890,\n'
        '  "pin": "abc123456789",\n'
        '  "surrogate": "\\ud83d",\n'
        '  "huge": 1e400,\n'
        '  "precise": 0.12345678901234567890123,\n'
        f'  "{key1}": 1,\n'
        f'  "{key2}": 2\n'
        "}\n"
    )
    source = tmp_path / "full.json"
    source.write_text(raw_text, encoding="utf-8")
    (saved,) = attachments._add(tmp_path, _NAME, [source])  # noqa: SLF001
    saved_text = saved.read_text(encoding="utf-8")

    parsed = json.loads(saved_text)
    assert irregular not in saved_text
    assert "Zx9Qw7Er5Ty3" not in saved_text
    assert "98765432109876543210" not in saved_text
    assert "55555555551234567890" not in saved_text
    assert "abc123456789" not in saved_text
    assert key1 not in saved_text and key2 not in saved_text
    assert parsed["num_val"] == secret_values.marker("NUM_SECRET")
    assert parsed["num_re"] == secret_values.marker("NUM_EXPR")
    assert parsed["pin"] == secret_values.marker("PIN_PAIR")
    assert '  "surrogate": "\\ud83d",\n' in saved_text
    assert '  "huge": 1e400,\n' in saved_text
    assert '  "precise": 0.12345678901234567890123,\n' in saved_text
    assert ": 1,\n" in saved_text and ": 2\n" in saved_text


@pytest.mark.parametrize(
    ("expr", "raw_text", "secret_parts"),
    [
        (r'(?<="pin": )[0-9]{8,}', '{"pin": 123456789012, "a": 1}', ("123456789012",)),
        (r"[0-9]{12}(?=, )", '{"pin": 123456789012, "a": 1}', ("123456789012",)),
        (r"[0-9]{12},", '{"pin": 123456789012, "a": 1}', ("123456789012",)),
        (
            r'"pin": "[a-z0-9]+","cvv":"[a-z0-9]+"',
            '{"pin": "abc12345","cvv":"xyz98765","keep": 1}',
            ("abc12345", "xyz98765"),
        ),
    ],
    ids=["lookbehind", "lookahead", "trailing-comma", "multi-field-span"],
)
def test_json_attachment_hides_context_and_multi_token_expressions(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    expr: str,
    raw_text: str,
    secret_parts: tuple[str, ...],
) -> None:
    catalog = secret_values.Catalog(values=(), expressions=(("CUSTOM_RE", expr),))
    monkeypatch.setattr(secret_values, "collect", lambda: catalog)
    source = tmp_path / "expr.json"
    source.write_text(raw_text, encoding="utf-8")
    (saved,) = attachments._add(tmp_path, _NAME, [source])  # noqa: SLF001
    saved_text = saved.read_text(encoding="utf-8")
    parsed = json.loads(saved_text)
    for part in secret_parts:
        assert part not in saved_text
    assert parsed["pin"] == secret_values.marker("CUSTOM_RE")


@pytest.mark.parametrize(
    ("values", "expr", "raw_text", "forbidden"),
    [
        (
            (("NUM_V", "123456789012"), ("VAL", "pw-aaaa1111-tail99")),
            r"aaaa1111",
            '{"id":123456789012,"s":"pw-aaaa1111-tail99"}',
            ("123456789012", "pw-", "aaaa1111", "tail99"),
        ),
        (
            (("NUM_V", "123456789012"), ("VAL", "secretXYZ1111")),
            r"1111bbbb",
            '{"id":123456789012,"s":"secretXYZ1111bbbb"}',
            ("123456789012", "secretXYZ", "1111", "bbbb"),
        ),
        (
            (),
            r'pin=[^"]{3,}',
            r'{"s":"pin=abcd\"defghi"}',
            ("pin=abcd",),
        ),
        (
            (),
            r"[0-9a-f]{16,}",
            json.dumps({"s": "鍵deadbeef12345678deadbeef12345678"}),
            ("deadbeef12345678",),
        ),
    ],
    ids=["value-contains-regex", "value-overlaps-regex", "regex-ends-at-escape", "regex-starts-inside-unicode-escape"],
)
def test_json_attachment_merges_overlapping_spans_and_keeps_escapes_valid(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    values: tuple[tuple[str, str], ...],
    expr: str,
    raw_text: str,
    forbidden: tuple[str, ...],
) -> None:
    catalog = secret_values.Catalog(values=values, expressions=(("CUSTOM_RE", expr),))
    monkeypatch.setattr(secret_values, "collect", lambda: catalog)
    source = tmp_path / "edge.json"
    source.write_text(raw_text, encoding="utf-8")
    (saved,) = attachments._add(tmp_path, _NAME, [source])  # noqa: SLF001
    saved_text = saved.read_text(encoding="utf-8")
    json.loads(saved_text)
    for part in forbidden:
        assert part not in saved_text
