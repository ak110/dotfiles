import os
import re
import shutil
import tempfile
import tomllib
from pathlib import Path

from agent_toolkit._common import process_tree
from agent_toolkit._common.rejection import Check


def update(root: Path) -> None:
    source = root / ".chezmoi-source/dot_config/mise"
    template = source / "config.toml.tmpl"
    environment = {**os.environ, "AGENT_TOOLKIT_CONFIG_DOTFILES_MODE": "full", "DOTFILES_MISE_ALL_HOST_ROLES": "1"}
    rendered = process_tree.run_with_timeout(
        ["chezmoi", "execute-template", "--file", str(template)],
        env=environment,
        check=True,
        capture_output=True,
        encoding="utf-8",
        timeout=60,
    ).stdout
    with tempfile.TemporaryDirectory(prefix="dotfiles-mise-") as directory:
        temporary = Path(directory)

        configuration = temporary / "mise.toml"
        configuration.write_text(rendered, encoding="utf-8")
        shutil.copy2(source / "mise.lock", temporary / "mise.lock")
        existing_locks = source / "dot_mise/locks"
        # aubeの参照パスはロックファイル相対の`.mise/locks`。 pyfltr: allow-comment(外部制約)
        if existing_locks.is_dir():
            for entry in existing_locks.iterdir():
                if entry.is_dir():
                    shutil.copytree(entry, temporary / ".mise/locks" / entry.name.removeprefix("exact_"))

        isolated_config = temporary / "user-config"
        isolated_config.mkdir()
        environment["MISE_CONFIG_DIR"] = str(isolated_config)
        # 配布する設定は自動削除を止めるため、ここで戻さないと、設定から外したツールの項目が残り続ける。
        # pyfltr: allow-comment(判断の理由)
        environment["MISE_LOCKFILE_AUTO_PRUNE"] = "true"
        process_tree.run_with_timeout(["mise", "trust", str(configuration)], env=environment, check=True, timeout=60)
        for arguments in (
            ["upgrade", "--bump", "dotnet"],
            ["lock", "--bump", "--platform", "linux-x64,windows-x64"],
        ):
            process_tree.run_with_timeout(["mise", *arguments], cwd=temporary, env=environment, check=True, timeout=1200)
        version = tomllib.loads(configuration.read_text(encoding="utf-8"))["tools"]["dotnet"]
        original = template.read_text(encoding="utf-8")
        replacement, count = re.subn(r'^dotnet = "[^"]+"$', f'dotnet = "{version}"', original, flags=re.MULTILINE)
        if count != 1:
            raise ValueError(Check.MISTAKE.explain("配布テンプレート内のdotnet指定を一意に更新できません"))

        staged_locks = temporary / ".mise/locks"
        if staged_locks.is_dir():
            if existing_locks.exists():
                shutil.rmtree(existing_locks)
            # chezmoiの`exact_`属性で、バージョンの更新後に古いロックが配布先へ残らないようにする。
            # pyfltr: allow-comment(判断の理由)
            for entry in staged_locks.iterdir():
                if entry.is_dir():
                    shutil.copytree(entry, existing_locks / ("exact_" + entry.name))
        shutil.copy2(temporary / "mise.lock", source / "mise.lock")
        template.write_text(replacement, encoding="utf-8")


def main() -> int:
    update(Path(__file__).resolve().parent.parent)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
