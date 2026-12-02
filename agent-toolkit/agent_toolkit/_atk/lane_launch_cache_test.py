import json
import os
import pathlib
import shutil
import subprocess
import sys

import pytest

from agent_toolkit import atk
from agent_toolkit._atk import agents_exit_session, lane_launch_cache
from agent_toolkit._testing import git_repository
from agent_toolkit._testing.lane_integration_support import _finalize_lane_for_cleanup, _legacy
from agent_toolkit._testing.lane_support import _create_in, _invoke


@pytest.mark.skipif(os.name != "posix", reason="旧起動入口と外部リンクをPOSIXの実worktreeで試す")
@pytest.mark.parametrize(
    ("operation", "change"),
    [("delete", name) for name in ("none", "unknown", "external-link", "nonempty-git", "altered-interpreter")]
    + [(operation, change) for operation in ("recover", "exit", "fixed") for change in ("none", "unknown")],
)
@pytest.mark.cpu_limit(3.0, reason="隔離した旧形式の起動キャッシュと登録済みレーンの回収を公開CLIで照合する。")
def test_old_launch_cache_does_not_prevent_cleanup_unless_it_contains_unrecognized_data(
    tmp_path, monkeypatch, capsys, host_environ, operation, change
):
    search_path = os.pathsep.join(
        directory for directory in os.get_exec_path(host_environ()) if pathlib.Path(directory).name != "shims"
    )
    uv = shutil.which("uv", path=search_path)
    assert uv is not None
    repo, owner_record, worktree, head = _finalize_lane_for_cleanup(
        tmp_path, monkeypatch, capsys, feature_name="ready.txt", feature_text="統合済み"
    )
    relative = lane_launch_cache.RELATIVE_PATH
    with (repo / ".git" / "info" / "exclude").open("a", encoding="utf-8") as exclusions:
        exclusions.write(f"\n/{relative.as_posix()}/\n")
    cache = worktree / relative
    cache.parent.mkdir(exist_ok=True)
    outside = tmp_path / "outside.txt"
    outside.write_text("保持", encoding="utf-8")
    result = subprocess.run(
        [
            uv,
            "run",
            "--cache-dir",
            str(cache),
            "--no-project",
            "--no-config",
            "--python",
            sys.executable,
            "python",
            "-c",
            "pass",
        ],
        check=False,
        capture_output=True,
        timeout=10,
    )
    assert result.returncode == 0, result.stderr
    assert lane_launch_cache.recognized(cache)
    if change == "unknown":
        (cache / "data").write_text("保持", encoding="utf-8")
    elif change == "external-link":
        (cache / "outside").symlink_to(outside)
    elif change == "nonempty-git":
        (cache / "sdists-v11" / ".git").write_text("gitdir: /他のリポジトリ\n", encoding="utf-8")
    elif change == "altered-interpreter":
        record = next(cache.glob("interpreter-v6/*/*.msgpack"))
        record.write_bytes(record.read_bytes() + b"data")

    if operation == "recover":
        _legacy(owner_record)
    if operation == "fixed":
        code, created, stderr = _create_in(capsys, monkeypatch, "next-session", repo, tmp_path / "selection.yaml")
        if change == "none":
            assert code == 0 and created["worktree"] == str(worktree), stderr
            assert not cache.exists() and not pathlib.Path(owner_record["record_path"]).exists()
        else:
            assert code == 2 and relative.as_posix() in stderr
            assert pathlib.Path(owner_record["record_path"]).is_file()
            assert (cache / "data").read_text(encoding="utf-8") == "保持"
        return
    if operation == "exit":
        monkeypatch.setattr(agents_exit_session, "request_termination", lambda **_kwargs: ("unsupported", None))
        with pytest.raises(SystemExit) as ended:
            atk.main(["agents-exit-session"])
        output = capsys.readouterr()
        cleanup = json.loads(output.out)["lane_cleanup"]
        if change == "none":
            assert ended.value.code == 0 and cleanup["removed"] == ["lane-01"], output.err
            assert not worktree.exists()
        else:
            assert relative.as_posix() in cleanup["retained"][0]["reason"]
            assert (cache / "data").read_text(encoding="utf-8") == "保持"
        return
    code, cleanup, stderr = _invoke(capsys, operation, "--session-id", "lane-test-session")
    if change == "none":
        assert code == 0, stderr
        if operation == "recover":
            assert cleanup["recovered"][0]["head"] == head
            assert pathlib.Path(owner_record["record_path"]).is_file()
            assert git_repository.git_output(repo, "rev-parse", owner_record["branch"]) == head
        else:
            assert cleanup["removed"] == ["lane-01"]
        assert not worktree.exists()
    else:
        assert code == 1 and relative.as_posix() in cleanup["retained"][0]["reason"], stderr
        assert worktree.is_dir()
    assert outside.read_text(encoding="utf-8") == "保持"
    assert (worktree.as_posix() in git_repository.git_output(repo, "worktree", "list", "--porcelain")) == (change != "none")
