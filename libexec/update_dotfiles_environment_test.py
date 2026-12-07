"""update-dotfilesが子工程へ渡す環境の契約を検証する。"""

# pylint: disable=protected-access

import update_dotfiles
import update_dotfiles_runtime


def test_child_env_removes_parent_virtual_environment(monkeypatch) -> None:
    monkeypatch.setenv("VIRTUAL_ENV", "/tmp/parent-venv")
    monkeypatch.setenv("VIRTUAL_ENV_PROMPT", "(parent)")
    monkeypatch.setenv("PRESERVED_VALUE", "kept")

    child_env = update_dotfiles.child_env()

    assert "VIRTUAL_ENV" not in child_env
    assert "VIRTUAL_ENV_PROMPT" not in child_env
    assert child_env["PRESERVED_VALUE"] == "kept"
    assert child_env["MISE_AUTO_INSTALL"] == "0"


def test_child_env_passes_only_current_published_head(monkeypatch) -> None:
    monkeypatch.setenv("UPDATE_DOTFILES_PUBLISHED_HEAD", "b" * 40)
    monkeypatch.setattr(update_dotfiles_runtime, "published_head", None)
    assert "UPDATE_DOTFILES_PUBLISHED_HEAD" not in update_dotfiles.child_env()

    monkeypatch.setattr(update_dotfiles_runtime, "published_head", "a" * 40)
    assert update_dotfiles.child_env()["UPDATE_DOTFILES_PUBLISHED_HEAD"] == "a" * 40
