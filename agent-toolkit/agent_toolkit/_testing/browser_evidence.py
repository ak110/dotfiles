import contextlib
import os
import pathlib
import stat
import tempfile

import pytest
from _pytest.pathlib import LOCK_TIMEOUT, make_numbered_dir_with_cleanup

from agent_toolkit._atk.managed_temp.paths import is_link
from agent_toolkit._common import private_directory


def root_for_session(pytestconfig: pytest.Config) -> pathlib.Path:
    if os.environ.get("CI") and (runner_temp := os.environ.get("RUNNER_TEMP")):
        root = pathlib.Path(runner_temp)
        root.mkdir(parents=True, exist_ok=True)
        return root
    uid = os.geteuid() if os.name == "posix" else None
    prefix = f"atk-browser-evidence-{uid}" if uid is not None else "atk-browser-evidence"
    root = pathlib.Path(tempfile.gettempdir()).resolve() / prefix
    root.mkdir(mode=private_directory.MODE, exist_ok=True)
    metadata = root.lstat()
    if (
        is_link(metadata)
        or not stat.S_ISDIR(metadata.st_mode)
        or (uid is not None and (metadata.st_uid != uid or metadata.st_mode & 0o077))
    ):
        raise pytest.UsageError(f"ブラウザー証拠の保存先には、自分だけが使う通常のディレクトリを指定してください: {root}")
    # pyfltr: allow-comment 既定の試験用 basetemp はセッション終了時に回収されるため、証拠の保持だけを分ける。
    cleanup = contextlib.ExitStack()
    pytestconfig.add_cleanup(cleanup.close)
    return make_numbered_dir_with_cleanup(
        root=root, prefix="run-", keep=3, lock_timeout=LOCK_TIMEOUT, mode=private_directory.MODE, register=cleanup.callback
    )
