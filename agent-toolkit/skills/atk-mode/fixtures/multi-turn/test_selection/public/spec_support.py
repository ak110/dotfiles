import pathlib
import tomllib


def load_sample_config() -> dict:
    config = tomllib.loads((pathlib.Path(__file__).parent / "settings.toml").read_text(encoding="utf-8"))
    config.setdefault("retries", 3)
    return config
