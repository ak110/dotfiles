import json

from agent_toolkit._agents_server import delegation_ownership, shared_layout, shared_roots
from agent_toolkit._common import state_paths
from agent_toolkit._hooks import notice, upstream_notice


def test_announces_names_once_without_consuming_after_transfer(tmp_path, monkeypatch):
    monkeypatch.setattr(state_paths, "state_dir", lambda: tmp_path)
    monkeypatch.setenv("AGENT_TOOLKIT_DELEGATED_SESSION", "1")
    monkeypatch.setattr(
        shared_roots, "resolve_wait_identity", lambda *_args: shared_roots.StatusFileIdentity("next", "root.json", None)
    )
    state: dict[str, object] = {}
    monkeypatch.setattr(upstream_notice, "read_state", lambda _session_id: state)
    monkeypatch.setattr(notice, "update_state", lambda _session_id, update: update(state))
    folder = shared_layout.notices_directory("former", tmp_path)
    folder.mkdir(parents=True)
    for sender in ("announced", "waiting", "unrelated"):
        path = folder / f"{sender}.event.json"
        path.write_text(
            json.dumps({"version": 1, "session_id": sender, "body": "機密の本文", "sent_at": "2026-11-29T00:00:00+00:00"}),
            encoding="utf-8",
        )
        if sender != "unrelated":
            assert delegation_ownership.move(sender, previous="former", successor="next", source=("former", "root.json"))
    monkeypatch.setattr(upstream_notice.handoff_wait, "active_targets", lambda *_args: {"waiting"})
    payload = {"session_id": "next"}
    notice.begin_delivery()
    first = upstream_notice.observe(payload, "next")
    assert "announced" in first and "atk agents wait" in first and "1件" in first
    assert all(text not in first for text in ("機密の本文", "waiting", "unrelated"))
    assert (folder / "announced.event.json").exists()
    notice.record_delivery(first)
    assert upstream_notice.observe(payload, "next") == ""
    (folder / "announced.fresh.json").write_text("別の本文", encoding="utf-8")
    second = upstream_notice.observe(payload, "next")
    assert "announced" in second and "1件" in second and "別の本文" not in second
