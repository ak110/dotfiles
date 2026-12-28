import contextlib
import pathlib
import shutil
from collections.abc import Generator

from agent_toolkit._common import atomic_file, private_directory
from agent_toolkit._git import command, environment, stale_lock


def drop(common: pathlib.Path, identifier: str, expected: str) -> None:
    """共有stashはreflogの位置でしか削除できない。Gitと同じロックの下で写しを作り、Git自身に削除させる。
    最後の1件でも、先端のOIDだけの比較では、別の退避を追加してから同じOIDに戻った履歴も消える。
    pyfltr: allow-comment(外部制約)
    """

    def format_name(option: str) -> str:
        return command.run(["rev-parse", option], common, text=True, check=True, capture_output=True).stdout.strip()

    backend = format_name("--show-ref-format")
    if backend not in {"files", "reftable"}:
        raise ValueError(f"refの保存形式を判定できない: {backend}")
    with private_directory.temporary(common, "worktree-stash-") as scratch:
        command.run(
            ["init", "--template=", f"--ref-format={backend}", f"--object-format={format_name('--show-object-format')}"],
            scratch,
            capture_output=True,
            check=True,
        )
        snapshot = _tables if backend == "reftable" else _files
        with snapshot(common, scratch / ".git"):
            env = environment.repository_environment(GIT_OBJECT_DIRECTORY=str(common / "objects"))
            current = command.run(
                ["rev-parse", "--verify", identifier], scratch, env=env, text=True, check=True, capture_output=True
            )
            if current.stdout.strip() != expected:
                raise ValueError(f"{identifier}が別の退避に変わった")
            command.run(["stash", "drop", identifier], scratch, env=env, capture_output=True, check=True)


@contextlib.contextmanager
def _files(common: pathlib.Path, copy: pathlib.Path) -> Generator[None]:
    ref = "refs/stash"
    log = "logs/refs/stash"
    packed = "packed-refs"
    with stale_lock.protect(common, common / "refs/stash.lock", common / "packed-refs.lock"):
        for name in (ref, log, packed):
            path = common / name
            if path.is_file():
                (copy / name).parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(path, copy / name)
        yield
        with contextlib.ExitStack() as rollback:
            for name in (packed, ref, log):
                path = common / name
                edited = copy / name
                previous = path.read_bytes() if path.exists() else None
                if not edited.exists() and previous is not None:
                    path.unlink()
                elif edited.exists() and edited.read_bytes() != previous:
                    atomic_file.replace_file(edited, path)
                else:
                    continue
                if previous is None:
                    rollback.callback(path.unlink)
                else:
                    rollback.callback(atomic_file.atomic_write, path, previous)
            rollback.pop_all()


@contextlib.contextmanager
def _tables(common: pathlib.Path, copy: pathlib.Path) -> Generator[None]:
    directory = common / "reftable"
    target = copy / "reftable"
    listing = directory / "tables.list"
    updated = target / "tables.list"
    with stale_lock.protect(common, directory / "tables.list.lock"):
        shutil.copyfile(listing, updated)
        before = set(listing.read_text(encoding="ascii").splitlines())
        for name in before:
            if pathlib.Path(name).name != name or not name.endswith((".ref", ".log")):
                raise ValueError(f"不正なreftable名: {name}")
            shutil.copyfile(directory / name, target / name)
        yield
        after = set(updated.read_text(encoding="ascii").splitlines())
        for name in after - before:
            atomic_file.replace_file(target / name, directory / name)
        atomic_file.replace_file(updated, listing)
        for name in before - after:
            (directory / name).unlink(missing_ok=True)
