import base64
import hashlib
import os
import pathlib
import sys
import sysconfig
from importlib import metadata

import pytest


def require_project_prek() -> pathlib.Path:
    """PATHを変えず、試験と同じuv環境に導入されたprekだけを使う。  pyfltr: allow-comment"""
    script = "prek.exe" if os.name == "nt" else "prek"
    prefix = pathlib.Path(sys.prefix).resolve()
    scripts = pathlib.Path(sysconfig.get_path("scripts")).resolve()
    library = pathlib.Path(sysconfig.get_path("purelib")).resolve()
    if scripts.is_relative_to(prefix) and library.is_relative_to(prefix):
        target = scripts / script
        if not target.is_symlink() and target.is_file() and os.access(target, os.X_OK):
            for package in library.glob("prek-*.dist-info"):
                record_file = package / "RECORD"
                if record_file.resolve() != record_file or not record_file.is_file():
                    continue
                for file in metadata.PathDistribution(package).files or ():
                    if (
                        file.name == script
                        and pathlib.Path(file.locate()).resolve() == target
                        and (record := file.hash)
                        and record.mode == "sha256"
                        and _record_hash(target) == record.value
                    ):
                        return target
    pytest.fail("試験用のprekを確認できない。作業ツリーで uv sync --frozen を実行して同じuv環境で試験する。")


def _record_hash(binary: pathlib.Path) -> str:
    with binary.open("rb") as stream:
        digest = hashlib.file_digest(stream, "sha256").digest()
    return base64.urlsafe_b64encode(digest).decode("ascii").rstrip("=")
