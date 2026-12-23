import hashlib
import os
import pathlib
import sys

import pytest

from agent_toolkit._common import (
    service_distribution,
)


def _distribution(root: pathlib.Path) -> pathlib.Path:
    for name in ("scripts/launch.py", "agent_toolkit/agents_server_mcp.py", "agent_toolkit/_agents_server/service.py"):
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(name, encoding="utf-8")
    return root


_OLD_NS = 1_000_000_000_000_000_000


def test_generated_directories_do_not_invalidate_observed_distribution(tmp_path):
    root = _distribution(tmp_path / "published")
    observed = service_distribution._read_distribution(root)
    cache = root / "agent_toolkit" / "__pycache__"
    cache.mkdir()
    (cache / "service.cpython-315.pyc").write_bytes(b"compiled")
    os.utime(root / "agent_toolkit", ns=(_OLD_NS, _OLD_NS))
    assert not observed.changes()
    assert service_distribution._read_distribution(root).digest == observed.digest
    (root / "agent_toolkit" / "added.py").write_text("added", encoding="utf-8")
    os.utime(root / "agent_toolkit", ns=(_OLD_NS, _OLD_NS))
    assert [item.split(" ")[0] for item in observed.changes()] == [str(root / "agent_toolkit")]


def test_change_during_read_names_the_changed_paths(tmp_path, monkeypatch):
    root = _distribution(tmp_path / "published")
    digest = hashlib.file_digest
    changed: list[pathlib.Path] = []

    def change_while_reading(stream, algorithm):
        if not changed:
            folder = pathlib.Path(stream.name).parent
            (folder / "added.py").write_text("added", encoding="utf-8")
            os.utime(folder, ns=(_OLD_NS, _OLD_NS))
            changed.append(folder)
        return digest(stream, algorithm)

    monkeypatch.setattr(service_distribution.hashlib, "file_digest", change_while_reading)
    with pytest.raises(ValueError, match="読取中に配布物が変化した") as error:
        service_distribution._read_distribution(root)
    assert str(changed[0]) in str(error.value)


@pytest.mark.skipif(sys.platform == "win32", reason="Windowsの`st_ctime_ns`は作成時刻で、リンクの増減では変わらない")
@pytest.mark.parametrize("rewrite", [False, True])
def test_link_count_changes_during_read_are_not_content_changes(tmp_path, monkeypatch, rewrite):
    """別の版のハードリンクの公開・削除では読取が成功し、時刻を戻した書き換えは検出する。  pyfltr: allow-comment"""
    root = _distribution(tmp_path / "published")
    expected = service_distribution.content_digest(root)
    digest = hashlib.file_digest
    changed: list[pathlib.Path] = []

    def link_while_reading(stream, algorithm):
        result = digest(stream, algorithm)
        if not changed:
            path = pathlib.Path(stream.name)
            changed.append(path)
            before = path.stat()
            # ファイルシステムの時刻はカーネルの刻みでしか進まないため、変わるまで繰り返す。  # pyfltr: allow-comment
            while path.stat().st_ctime_ns == before.st_ctime_ns:
                if rewrite:
                    path.write_bytes(b"x" * before.st_size)
                    os.utime(path, ns=(before.st_atime_ns, before.st_mtime_ns))
                else:
                    os.link(path, tmp_path / "other-release")
                    (tmp_path / "other-release").unlink()
        return result

    monkeypatch.setattr(service_distribution.hashlib, "file_digest", link_while_reading)
    if rewrite:
        with pytest.raises(ValueError, match="読取中に配布物が変化した") as error:
            service_distribution.content_digest(root)
        assert str(changed[0]) in str(error.value)
    else:
        assert service_distribution.content_digest(root) == expected
