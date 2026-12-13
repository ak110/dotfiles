"""管理サービスのコード同一性と、起動の失敗に添える診断を確かめる。  pyfltr: allow-comment"""

import hashlib
import json
import os
import pathlib
import time

import pytest

from agent_toolkit._agents_server import service_forward

# 中継の監視と受信の内部状態を、公開のstdio経路を起動せずに確かめる。
# pylint: disable=protected-access


_SETTLED = time.time() - 3600


def _settle(root: pathlib.Path, offset: int = 0) -> None:
    """書込から間もないファイルを、更新時刻の刻みの外の過去へ揃える。"""
    for path in [root, *root.rglob("*")]:
        os.utime(path, (_SETTLED + offset, _SETTLED + offset))


def _plugin_root(root: pathlib.Path, version: str, modules: dict[str, str]) -> pathlib.Path:
    (root / ".claude-plugin").mkdir(parents=True)
    (root / ".claude-plugin" / "plugin.json").write_text(json.dumps({"version": version}), encoding="utf-8")
    for name, text in modules.items():
        path = root / "agent_toolkit" / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    _settle(root)
    return root


def _identity(root: pathlib.Path, tmp_path: pathlib.Path) -> str:
    return service_forward.code_identity(root, tmp_path / "services")[0]


def _distributed_identity(root: pathlib.Path) -> str:
    version = json.loads((root / ".claude-plugin" / "plugin.json").read_text(encoding="utf-8"))["version"]
    digest = hashlib.sha256(version.encode("utf-8"))
    for path in sorted(path for path in (root / "agent_toolkit").rglob("*.py") if not path.name.endswith("_test.py")):
        name = str(path.relative_to(root)).encode("utf-8")
        content = path.read_bytes()
        digest.update(len(name).to_bytes(8, "big") + name)
        digest.update(len(content).to_bytes(8, "big") + content)
    return digest.hexdigest()


_MODULES = {
    "__init__.py": "",
    "_agents_server/service.py": "VALUE = 1\n",
    "_agents_server/service_test.py": "def test_value() -> None: ...\n",
}


def test_code_identity_joins_same_code_and_separates_changed_code(tmp_path: pathlib.Path) -> None:
    claude = _plugin_root(tmp_path / "claude" / "1.0.0" / "agent-toolkit", "1.0.0", _MODULES)
    codex = _plugin_root(tmp_path / "codex" / "1.0.0" / "agent-toolkit", "1.0.0", _MODULES)
    joined = _identity(claude, tmp_path)
    assert _identity(codex, tmp_path) == joined
    (claude / "agent_toolkit" / "_agents_server" / "service_test.py").write_text(
        "def test_other() -> None: ...\n", encoding="utf-8"
    )
    (claude / "agent_toolkit" / "README.md").write_text("説明\n", encoding="utf-8")
    _settle(claude, 1)
    assert _identity(claude, tmp_path) == joined

    (claude / "agent_toolkit" / "_agents_server" / "service.py").write_text("VALUE = 2\n", encoding="utf-8")
    _settle(claude, 2)
    edited = _identity(claude, tmp_path)
    assert edited != joined
    assert edited == _identity(
        _plugin_root(tmp_path / "fresh" / "agent-toolkit", "1.0.0", {**_MODULES, "_agents_server/service.py": "VALUE = 2\n"}),
        tmp_path,
    )
    (claude / "agent_toolkit" / "added.py").write_text("", encoding="utf-8")
    _settle(claude, 3)
    assert _identity(claude, tmp_path) not in {joined, edited}
    assert _identity(_plugin_root(tmp_path / "next" / "agent-toolkit", "1.0.1", _MODULES), tmp_path) != joined


def test_code_identity_keeps_the_distributed_definition(tmp_path: pathlib.Path) -> None:
    synthetic = _plugin_root(
        tmp_path / "agent-toolkit",
        "2.0.0",
        {"a.py": "A\n", "a-b.py": "AB\n", "a/b.py": "B\n", "a/b_test.py": "T\n", ".hidden/x.py": "X\n", "z/__init__.py": ""},
    )
    real = pathlib.Path(service_forward.__file__).resolve().parents[2]
    for root in (synthetic, real):
        assert _identity(root, tmp_path) == _distributed_identity(root)


def _count_digests(monkeypatch: pytest.MonkeyPatch) -> list[pathlib.Path]:
    digested: list[pathlib.Path] = []
    digest = service_forward._code_digest

    def counting(root: pathlib.Path, version: str, paths: list[pathlib.Path]) -> str:
        digested.append(root)
        return digest(root, version, paths)

    monkeypatch.setattr(service_forward, "_code_digest", counting)
    return digested


def test_code_identity_reads_modules_only_when_one_changed(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root = _plugin_root(tmp_path / "agent-toolkit", "1.0.0", _MODULES)
    digested = _count_digests(monkeypatch)
    first = _identity(root, tmp_path)
    assert _identity(root, tmp_path) == first
    assert digested == [root]
    (root / "agent_toolkit" / "_agents_server" / "service.py").write_text("VALUE = 2\n", encoding="utf-8")
    _settle(root, 1)
    edited = _identity(root, tmp_path)
    assert _identity(root, tmp_path) == edited == _distributed_identity(root)
    assert edited != first
    assert digested == [root, root]


@pytest.mark.parametrize(
    "index",
    ["{", "[]", json.dumps({"version": 0, "entries": {}}), json.dumps({"version": 1, "entries": []}), "replace-values"],
)
def test_code_identity_ignores_a_broken_index(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, index: str) -> None:
    root = _plugin_root(tmp_path / "agent-toolkit", "1.0.0", _MODULES)
    _identity(root, tmp_path)
    path = tmp_path / "services" / "code-identity" / "index.json"
    if index == "replace-values":
        saved = json.loads(path.read_text(encoding="utf-8"))
        index = json.dumps({**saved, "entries": dict.fromkeys(saved["entries"], 1)})
    path.write_text(index, encoding="utf-8")
    digested = _count_digests(monkeypatch)
    assert _identity(root, tmp_path) == _distributed_identity(root)
    assert digested == [root]


def test_code_identity_recomputes_while_a_module_was_just_written(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _plugin_root(tmp_path / "agent-toolkit", "1.0.0", _MODULES)
    (root / "agent_toolkit" / "fresh.py").write_text("", encoding="utf-8")
    digested = _count_digests(monkeypatch)
    for _ in range(2):
        assert _identity(root, tmp_path) == _distributed_identity(root)
    assert digested == [root, root]
    _settle(root)
    for _ in range(2):
        assert _identity(root, tmp_path) == _distributed_identity(root)
    assert digested == [root, root, root]


def test_service_diagnostic_redacts_before_taking_tail(tmp_path: pathlib.Path) -> None:
    """末尾の開始位置がURLの認証部分に入っても、その断片を診断に残さない。"""
    token = "A" * 32 + "dummy-synthetic"
    tail = "z" * 65500
    log = tmp_path / "G1.stderr.log"
    log.write_text(f"https://{token}@example.org\n{tail}", encoding="utf-8")

    error = RuntimeError("起動失敗")
    service_forward._add_service_diagnostic(error, tmp_path, "G1")

    detail = getattr(error, "__notes__", [""])[0].split("\n", 1)[1]
    assert "先頭を省略" not in getattr(error, "__notes__", [""])[0]
    assert detail == f"https://[REDACTED]@example.org\n{tail}"


@pytest.mark.parametrize(
    ("content", "expected"),
    [
        ("", "診断本文は空です。"),
        ("z" * 2000, "全文は元の出力先で確認してください"),
    ],
)
def test_service_diagnostic_distinguishes_empty_log_from_empty_excerpt(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, content: str, expected: str
) -> None:
    from agent_toolkit._common import diagnostic_redaction  # pylint: disable=import-outside-toplevel

    monkeypatch.setattr(diagnostic_redaction, "RETAINED_BYTES", 1000)
    (tmp_path / "G1.stderr.log").write_text(content, encoding="utf-8")
    error = RuntimeError("起動失敗")
    service_forward._add_service_diagnostic(error, tmp_path, "G1")  # pylint: disable=protected-access

    note = getattr(error, "__notes__", [""])[0]
    assert expected in note
    assert note.startswith(f"管理サービスの診断: {tmp_path / 'G1.stderr.log'}")
    if content:
        assert "診断本文は空です。" not in note
