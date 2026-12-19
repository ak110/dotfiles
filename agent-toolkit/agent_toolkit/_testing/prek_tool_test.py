import os
import pathlib

import pytest

from agent_toolkit._testing import prek_tool


@pytest.mark.parametrize("case", ["verified", "modified", "unrecorded", "symlink", "foreign-record"])
def test_requires_recorded_project_binary(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, case: str) -> None:
    prefix = tmp_path / "project"
    scripts = prefix / "bin"
    scripts.mkdir(parents=True)
    library = prefix / "lib"
    package = library / "prek-1.dist-info"
    package.mkdir(parents=True)
    (package / "METADATA").write_text("Name: prek\nVersion: 1\n", encoding="utf-8")
    executable = "prek.exe" if os.name == "nt" else "prek"
    foreign = tmp_path / executable
    foreign.write_bytes(b"test binary")
    foreign.chmod(0o700)
    binary = scripts / executable
    binary.write_bytes(foreign.read_bytes())
    binary.chmod(0o700)
    digest = prek_tool._record_hash(binary)
    if case != "unrecorded":
        (package / "RECORD").write_text(f"../bin/{executable},sha256={digest},11\n", encoding="utf-8")
    if case == "modified":
        binary.write_bytes(b"modified")
    if case in {"symlink", "foreign-record"}:
        entry = binary
        if case == "foreign-record":
            entry = package / "RECORD"
            foreign = tmp_path / "RECORD"
        entry.replace(foreign)
        try:
            entry.symlink_to(foreign)
        except OSError:
            pytest.skip("シンボリックリンクを作成できる環境で照合する")
    monkeypatch.setattr(prek_tool.sys, "prefix", str(prefix))
    monkeypatch.setattr(prek_tool.sysconfig, "get_path", {"scripts": str(scripts), "purelib": str(library)}.__getitem__)
    monkeypatch.setenv("PATH", str(tmp_path))
    original_path = os.environ["PATH"]
    if case == "verified":
        assert prek_tool.require_project_prek() == binary
    else:
        with pytest.raises(pytest.fail.Exception, match="試験用のprekを確認できない"):
            prek_tool.require_project_prek()
    assert os.environ["PATH"] == original_path
