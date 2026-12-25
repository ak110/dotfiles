import json
import os
import pathlib


def helper_path(home: str, name: str) -> pathlib.Path:
    dotfiles = pathlib.Path(home) / "dotfiles"
    marketplace = dotfiles / ".local-plugin-marketplace"
    try:
        catalog = json.loads((marketplace / ".claude-plugin" / "marketplace.json").read_text(encoding="utf-8"))
        source = next(item["source"] for item in catalog["plugins"] if item["name"] == "agent-toolkit")
        helper = (marketplace / source).resolve() / "scripts" / name
        if helper.is_file():
            os.chdir(helper.parents[1])
            return helper
    except OSError, ValueError, KeyError, TypeError, StopIteration:
        pass
    return dotfiles / "agent-toolkit" / "scripts" / name
