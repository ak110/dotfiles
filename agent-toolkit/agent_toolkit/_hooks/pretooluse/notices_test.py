import pathlib

import pytest

from agent_toolkit._hooks import work_contract
from agent_toolkit._testing.pretooluse_support import (
    _additional_context,
    _codex_payload,
    _patch,
    _plan_file_state_env,
    _run,
    _write_session_state,
)


@pytest.fixture(autouse=True)
def _existing_work_contract(tmp_path, monkeypatch):
    path = tmp_path / "work-contract.md"
    path.write_text("目的: 編集通知の検証\n", encoding="utf-8")
    monkeypatch.setattr(work_contract, "record_path", lambda *_args, **_kwargs: path)


class TestCodexApplyPatchEditChecks:
    @staticmethod
    def _ready_env(tmp_path: pathlib.Path) -> dict[str, str]:
        _write_session_state(tmp_path, "codex-edit", {})
        return _plan_file_state_env(tmp_path)

    def test_multiple_warnings_are_merged_into_single_json(self, tmp_path: pathlib.Path) -> None:
        patch_text = _patch(
            "*** Add File: one/a.md\n+hello � world\n",
            "*** Add File: two/b.md\n+hello � world\n",
        )
        result = _run(_codex_payload(patch_text, tmp_path), env_overrides=self._ready_env(tmp_path))

        assert result.returncode == 0
        assert len(result.stdout.strip().splitlines()) == 1
        context = _additional_context(result)
        assert context.count("<atk-auto") == 1
        assert context.count("U+FFFD") >= 2
        assert "この通知は同一セッションで2件目である" not in context
        assert result.stderr == ""

    def test_patch_checks_fragments_even_when_the_file_is_missing(self, tmp_path: pathlib.Path) -> None:
        patch_text = _patch(
            "*** Add File: first.py\n+first �\n+</content>\n+</invoke>\n",
            "*** Update File: missing.py\n@@\n-old\n+second �\n+</content>\n+</invoke>\n",
        )
        result = _run(_codex_payload(patch_text, tmp_path), env_overrides=self._ready_env(tmp_path))
        assert result.returncode == 0
        context = _additional_context(result)
        assert context.count("<atk-auto") == 3
        assert "first.py" in context
        assert context.index("first �") < context.index("ツール境界タグ") < context.index("second �")

    def test_mojibake_in_patch_warns(self, tmp_path: pathlib.Path) -> None:
        patch_text = _patch("*** Add File: docs/a.md\n+hello � world\n")
        result = _run(_codex_payload(patch_text, tmp_path), env_overrides=self._ready_env(tmp_path))

        assert result.returncode == 0
        assert "U+FFFD" in _additional_context(result)

    def test_unparsable_patch_passes_through(self, tmp_path: pathlib.Path) -> None:
        result = _run(_codex_payload("not a patch at all\n", tmp_path))

        assert result.returncode == 0
        assert result.stdout == ""

    def test_delete_of_unprotected_file_passes(self, tmp_path: pathlib.Path) -> None:
        target = tmp_path / "docs" / "old.md"
        target.parent.mkdir(parents=True)
        target.write_text("本文\n", encoding="utf-8")
        patch_text = _patch("*** Delete File: docs/old.md\n")
        result = _run(_codex_payload(patch_text, tmp_path))

        assert result.returncode == 0
