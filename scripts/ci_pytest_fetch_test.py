"""scripts/ci_pytest_fetch.pyと全分割マージ後の選定の回帰試験。  pyfltr: allow-comment"""

from __future__ import annotations

import io
import json
import pathlib
import sys
import urllib.request
import zipfile
from typing import Any

import ci_pytest_fetch
import pytest
import testscope_merge
import yaml

_WORKFLOW = pathlib.Path(__file__).parent.parent / ".github" / "workflows" / "ci.yaml"


def _make_zip(files: dict[str, str]) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        for name, content in files.items():
            zf.writestr(name, content)
    return buf.getvalue()


def _shard_payload(tests: dict[str, list[int]], deps: list[str], boundary_nodes: list[str]) -> dict[str, str]:
    py_ver = sys.version.split()[0]
    return {
        "map.json": json.dumps(
            {
                "version": 1,
                "commit": "abc123",
                "python": py_ver,
                "snap": "snap1",
                "deps": deps,
                "tests": tests,
                "pkgs": {},
                "dur": {},
            }
        ),
        "boundary.json": json.dumps({"version": 1, "nodes": boundary_nodes}),
        "modes.json": json.dumps({"version": 1, "modes": {}}),
    }


def test_shards_follow_the_ci_workflow() -> None:
    """分割の定義は、CIが記録を作る`pytest-root`・`pytest-toolkit`の行列と一致する。  pyfltr: allow-comment"""
    jobs = yaml.safe_load(_WORKFLOW.read_text(encoding="utf-8"))["jobs"]
    shards = {(job, value) for job in ("pytest-root", "pytest-toolkit") for value in jobs[job]["strategy"]["matrix"]["shard"]}
    assert shards == {(shard.job, shard.spec) for shard in testscope_merge.SHARDS}
    for job in ("pytest-root", "pytest-toolkit"):
        upload = next(step for step in jobs[job]["steps"] if step.get("name") == "pytestの依存の記録を成果物に保存")
        assert upload["with"]["path"] == ".testscope"
        assert upload["with"]["include-hidden-files"] is True


def test_fetch_and_merge_combines_all_shards_and_skips_expired(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    runs = {"workflow_runs": [{"id": 100, "head_sha": "deadbeef00"}, {"id": 99, "head_sha": "cafebabe11"}]}
    artifacts_by_run = {
        100: {
            "artifacts": [
                {"name": "pytest-root-testscope-1-of-2", "expired": True, "archive_download_url": "https://api.github.com/a1"},
                {"name": "pytest-root-testscope-2-of-2", "expired": False, "archive_download_url": "https://api.github.com/a2"},
            ]
        },
        99: {
            "artifacts": [
                {"name": "pytest-root-testscope-1-of-2", "expired": False, "archive_download_url": "https://api.github.com/b1"},
                {"name": "pytest-root-testscope-2-of-2", "expired": False, "archive_download_url": "https://api.github.com/b2"},
            ]
        },
    }
    zips = {
        "https://api.github.com/b1": _make_zip(_shard_payload({"a_test.py::test_a": [0]}, ["f:a.py"], ["a_test.py::test_a"])),
        "https://api.github.com/b2": _make_zip(_shard_payload({"b_test.py::test_b": [0]}, ["f:b.py"], [])),
    }

    def fake_get_json(url: str, token: str) -> dict[str, Any]:
        assert token == "tok"
        if "/workflows/ci.yaml/runs" in url:
            return runs
        if "/runs/100/artifacts" in url:
            return artifacts_by_run[100]
        if "/runs/99/artifacts" in url:
            return artifacts_by_run[99]
        raise AssertionError(url)

    monkeypatch.setattr(ci_pytest_fetch, "_get_json", fake_get_json)
    monkeypatch.setattr(ci_pytest_fetch, "_download_bytes", lambda url, token: zips[url])

    dest = tmp_path / ".testscope"
    result = ci_pytest_fetch.fetch_and_merge("ak110/dotfiles", "pytest-root", "tok", dest)
    assert result == (99, "cafebabe11")
    merged_map = json.loads((dest / "map.json").read_text(encoding="utf-8"))
    assert set(merged_map["tests"]) == {"a_test.py::test_a", "b_test.py::test_b"}
    merged_boundary = json.loads((dest / "boundary.json").read_text(encoding="utf-8"))
    assert merged_boundary["nodes"] == ["a_test.py::test_a"]


def test_cross_host_redirect_strips_authorization_header() -> None:
    handler = ci_pytest_fetch._StripAuthOnCrossHostRedirect()  # noqa: SLF001
    req = urllib.request.Request(
        "https://api.github.com/repos/a/b/actions/artifacts/1/zip", headers={"Authorization": "Bearer x"}
    )
    same_host = handler.redirect_request(req, None, 302, "Found", {}, "https://api.github.com/other")
    assert same_host is not None and same_host.get_header("Authorization") == "Bearer x"
    cross_host = handler.redirect_request(req, None, 302, "Found", {}, "https://pipelines.actions.githubusercontent.com/blob")
    assert cross_host is not None and cross_host.get_header("Authorization") is None


def test_main_falls_back_cleanly_on_missing_or_error(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    dest = tmp_path / ".testscope"
    monkeypatch.setenv("GITHUB_TOKEN", "tok")
    monkeypatch.setenv("GITHUB_REPOSITORY", "ak110/dotfiles")
    monkeypatch.setattr(ci_pytest_fetch, "fetch_and_merge", lambda *a, **kw: (_ for _ in ()).throw(OSError("network down")))
    assert ci_pytest_fetch.main(["pytest-root", "--output", str(dest)]) == 0
    assert not dest.exists()


def test_merged_shards_retain_all_recorded_nodes_across_shards(tmp_path: pathlib.Path) -> None:
    """全分割を統合した記録は他分割の試験も保持し、分割移動だけでは未記録にならない。  pyfltr: allow-comment"""
    s1 = tmp_path / "s1"
    s2 = tmp_path / "s2"
    s1.mkdir()
    s2.mkdir()
    for name, content in _shard_payload({"a_test.py::test_a": [0]}, ["f:a.py"], ["a_test.py::test_a"]).items():
        (s1 / name).write_text(content, encoding="utf-8")
    for name, content in _shard_payload({"b_test.py::test_b": [0]}, ["f:b.py"], ["b_test.py::test_b"]).items():
        (s2 / name).write_text(content, encoding="utf-8")
    merged_dir = tmp_path / ".testscope"
    testscope_merge.merge_records([s1, s2], merged_dir)
    merged = json.loads((merged_dir / "map.json").read_text(encoding="utf-8"))
    boundary = json.loads((merged_dir / "boundary.json").read_text(encoding="utf-8"))
    assert boundary["nodes"] == ["a_test.py::test_a", "b_test.py::test_b"]
    # 分割1/2へb_test.py::test_bが移りnew_test.pyが追加されても、未記録はnew_test.pyだけ。  pyfltr: allow-comment
    collected = ["b_test.py::test_b", "new_test.py::test_new"]
    unrecorded = {node.split("::", 1)[0] for node in collected if node not in merged["tests"]}
    assert unrecorded == {"new_test.py"}


def test_merged_record_keeps_each_tests_dependencies(tmp_path: pathlib.Path) -> None:
    """分割の記録をまとめても、各試験の依存は同じ依存の文字列を指す。  pyfltr: allow-comment"""
    payloads = [
        _shard_payload({"t_test.py::one": [1]}, ["f:a.py::f", "f:b.py::g"], ["t_test.py::one"]),
        _shard_payload({"u_test.py::two": [0, 1]}, ["f:b.py::g", "f:c.py::h"], []),
    ]
    merged = json.loads((_merge(tmp_path, payloads) / "map.json").read_text(encoding="utf-8"))
    resolved = {node: sorted(merged["deps"][i] for i in ids) for node, ids in merged["tests"].items()}
    assert resolved == {"t_test.py::one": ["f:b.py::g"], "u_test.py::two": ["f:b.py::g", "f:c.py::h"]}


def test_records_of_different_commits_are_not_merged(tmp_path: pathlib.Path) -> None:
    """別のcommitの記録は1つにまとめない。  pyfltr: allow-comment"""
    first, second = _shard_payload({}, [], []), _shard_payload({}, [], [])
    second["map.json"] = json.dumps({**json.loads(second["map.json"]), "commit": "other"})
    with pytest.raises(ValueError, match="一致しない"):
        _merge(tmp_path, [first, second])


def _merge(tmp_path: pathlib.Path, payloads: list[dict[str, str]]) -> pathlib.Path:
    directories = []
    for index, payload in enumerate(payloads):
        directory = tmp_path / str(index)
        directory.mkdir()
        for name, content in payload.items():
            (directory / name).write_text(content, encoding="utf-8")
        directories.append(directory)
    merged = tmp_path / "merged"
    testscope_merge.merge_records(directories, merged)
    return merged
