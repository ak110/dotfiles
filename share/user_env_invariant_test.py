from pathlib import Path

from pytools._internal import setup_user_env


def test_user_env_follows_shared_format() -> None:
    text = (Path(__file__).resolve().parent / "user.env").read_text(encoding="utf-8")

    setup_user_env.parse_user_env(text)
