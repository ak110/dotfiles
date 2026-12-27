import json
import pathlib

import pytest

from agent_toolkit import atk
from agent_toolkit._atk import lane, lane_merge_queue
from agent_toolkit._common import published_distribution
from agent_toolkit._testing import distribution_files


@pytest.mark.parametrize("published", ["a", "b"])
def test_merge_queue_commands_of_a_running_worker_move_to_the_published_distribution(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, published: str
) -> None:
    dotfiles = distribution_files.dotfiles(tmp_path)
    source = distribution_files.release(dotfiles, "a")
    distribution_files.publish(dotfiles, published)
    copy = tmp_path / "copy" / "agent-toolkit"
    copy.mkdir(parents=True)
    (copy.parent / ".agent-toolkit-plugin-root.json").write_text(json.dumps({"source": str(source)}), encoding="utf-8")
    monkeypatch.setattr(lane, "__file__", str(copy / "agent_toolkit" / "_atk" / "lane.py"))
    monkeypatch.setattr(lane_merge_queue, "queue", lambda *_: {"entries": []})
    moved: list[pathlib.Path] = []
    monkeypatch.setattr(published_distribution, "restart_in_foreground", lambda root, _argv: moved.append(root) or 0)

    with pytest.raises(SystemExit) as ended:
        atk.main(["lane", "queue", "--worktree", str(tmp_path)])

    assert ended.value.code == 0
    assert moved == ([distribution_files.release(dotfiles, "b")] if published == "b" else [])
