import argparse
import datetime
import logging
import os
import re
import shutil
import sys
from collections.abc import Collection, Sequence
from pathlib import Path

from pytools._internal import common, log_format, post_apply_outcome, removal_registry
from pytools._internal.cli import setup_logging

logger = logging.getLogger(__name__)


_KEY_PATTERN = re.compile(r"(?:ssh-\S+|ecdsa-\S+|sk-\S+)\s+([A-Za-z0-9+/=]{32,})")

_REMOVED_AUTHORIZED_KEYS: tuple[removal_registry.Registered[str], ...] = (
    removal_registry.Registered(
        "AAAAC3NzaC1lZDI1NTE5AAAAIKigZJe4f7pkNXKx+x+iHgY90IcQ8te4Y4ftY6usql4M",
        datetime.date(2027, 1, 2),
    ),
    removal_registry.Registered(
        "AAAAC3NzaC1lZDI1NTE5AAAAIMFwp6iXQiYSTBxMWWOgfwYGNCs0Ig5XILJiPquDKzlp",
        datetime.date(2027, 1, 2),
    ),
    removal_registry.Registered(
        "AAAAC3NzaC1lZDI1NTE5AAAAINAVfCLpuhUckzMKEfhe0Yz0f0R1lagzAwTNjXMKJaKN",
        datetime.date(2027, 1, 2),
    ),
    removal_registry.Registered(
        "AAAAC3NzaC1lZDI1NTE5AAAAIArh8y84FdMTqnk3/HL69J/R0bjW64HrA2IaTfmcvaXn",
        datetime.date(2027, 1, 2),
    ),
    removal_registry.Registered(
        "AAAAB3NzaC1yc2EAAAABJQAAAQEAn7QVaFjgFfNed9oKr11AIr5M8OtNZ+oZkhW1TY0szsRdF6mJgRtjcoiTRL82INtroVnXfuEb"
        "YAk3yf6jjvyp9ADIBQuvDG3MsIvyVeLZF1TEfLRTLHnc9sxEQBkHjh3zu7yoffVm6Ont4ne8Tgc5KjH3/bBBtWuBs68HaCv45Mns"
        "TxHDGQuVqt+SMPSowrHNPi5VGBNtGfvlQxTEjSdYssjWv2cxeNci0VIqTWJSs1mcZ+OCIBSC88gVHMeaATLqsas0ZvRxp+Mvd1Jj"
        "I58hYxmp2Z0rsF5Peuci9ScUASkEo9yhQcbUS+If/6Cwox8NIgb4+JBDpwzpEC9exggxgw==",
        datetime.date(2027, 1, 2),
    ),
    removal_registry.Registered(
        "AAAAB3NzaC1yc2EAAAABJQAAAQEA0VnLXrR/rYZigx4oUPnmNg2yPQBptYx8/KxoT6uotGB7yKVvwT/pLiKTNbNVLRsCqPF+j1Tl"
        "tzJhY2g7ohtZvzf+1/BFz5u78hZvlJ0QMzIXrZCqtHNkM/ERq1lcNqihI8ODNMKY8sbhqmv2vVNDaEj14ex+tqpT13p80XMMjaij"
        "ayEzj4tys2rNPjQY0OX06f1XHV0/gNz3GpHV5bcgDFqYN53dZfQKcXuXPVUqd/SaTBXf9p8ePsj1mQUn1vTlQKTSEl5IYItebLDG"
        "0BGEN7pZTmjQrCaiySAXTq0ZvHkN/6Ddjzf5sUnzew4uV+O6af0WlZYdvX4/drAcTTkw/Q==",
        datetime.date(2027, 1, 2),
    ),
    removal_registry.Registered(
        "AAAAB3NzaC1yc2EAAAADAQABAAABAQC+TnpIGLcDcAukmZvJs+KVHOnZNLotc268lYfPZL0DpTjU2AkgKlq9vfgJDaWLbE1M2GBa"
        "CE7m742Yme9vKXEd7cg2x4nio+sSnyRjvtthKRZqrAtRIgeetmzETZUEDKG5PPKK6Jy3DC0h4gHSTf+xwQHoBrzgUE0OAebWyfmu"
        "yMKU99Vizq49EeUqmW95z8J6qA5NtsTJ4AMdFIE81fjWlQIUEzDoofFeZPNsO6vOF2SqIpoHhDsiDtXzirNtJveKOH+ST8FrB8NT"
        "hYUBOW0mTQioA52qPUUJydKoQmN0NatgXCfcsbr7vQJrly+ZUnok9Itd+fA9QlzPQLtrRc7P",
        datetime.date(2027, 1, 2),
    ),
    removal_registry.Registered(
        "AAAAB3NzaC1yc2EAAAADAQABAAABAQC0k+ZFDB8zhQ9qM3zPgNGCQQyDFjVBXsb/sLaAn4OxAw3eQwws1ZNxOYWCZZzI2x6yDqjq"
        "ET+dXI5lY4Mhao5JeGREC/pHRU6hGwg3hU3RqUgYIjTQq9er7NKvRV6PZ8oXqOqhJ01dC56+yxA9cbtkkOOr6AlAvTEegBclGahk"
        "Yk8MVhjpPbl+Z7mbVMISUZ9iOb6vavijz4Ew9BgqrA9Pm+XLPvI3Dh9mKFp+SX8K2wFwh7AlcUIZPatOq7UQkuzqFMrz+7FaSlSt"
        "RfyGVYsTK2pN/COHIhHs7g6M5vlJChm6Nt1PsHEK+PT9cMjX7eXl9VEC6MFDPlzAUcw8ETNp",
        datetime.date(2027, 1, 2),
    ),
    removal_registry.Registered(
        "AAAAB3NzaC1yc2EAAAADAQABAAABgQCwvLkkgvBTF6rkrw2sy+/betRQiepkbrdxJ9eo2ungjiZoOtOOae2R89uCcXQthBsWgiMY"
        "D2thOD0kXWe1hhaQYkQ1gdhFB1nf97ftmLqRqTNDXGMSKvo4I0cZ6pjvTEMq5ZDCa3EmXkCpiv3D5lHc3zNVX8Q3JN7E7KppW/zs"
        "4pNi6BGBIga9LFgXzcTWTIAGEcScTgcXg1/0HibpFZdwYswQSqYtLZ3m035vgY16gxfPtQgXXJdNGaYi2P/C+0sBk5tSiSbhNfJA"
        "FSU4lc38vRh70Jr2DUuYa04BcD9XRB8Oo+5bBp3/HXHnwQgj2tQheTM8l18lba12TvzvpzvwW6tVpJscMfMhKBGgWgfWnlhABVSG"
        "rMDyCYm1RxPNJEE/mcjYVQ4m4nX2b4shUReYCmdA2kp48MEfoh0GczCLi8nzTrbrbkfr5TZ5D+hHYWiy3oK03UqzAHTpGgyq96Vn"
        "NedVyL7iylR1U9MyZD143JsCVh07MvU/FJGgkf/cibE=",
        datetime.date(2027, 1, 2),
    ),
    removal_registry.Registered(
        "AAAAB3NzaC1yc2EAAAADAQABAAABAQC+l1aYPuiJVqJYwqwCWd+KhSwhg7VmZykDZh3tjJKonZYwyuJ593/L7bZDjZ5RkC2pvNX3"
        "gcRgCP4B+tKqru+Bl/kcL4o+UpeL/CzQJnCs/MKtSgVW7dTmgmOW8/Y13SIJoHWzjW50im63i4ezMV//CYHc/DxBMMzCb16wtrV4"
        "0yqXFDzWi7U8pFZZi4vIBwTODtuYxFiKxSO91bpS2NScDTHbAgIA2APGYnOESAa+AoVdqNWhbov39Q+xKgjkHoFLURXLwxcgSgHy"
        "meBZlZPxoQgy93uAGHJcmA/dSTCttHu81bl7qzMOG9Oc2wGmB1jTQoclRJ0OC3fIJTY9n3VD",
        datetime.date(2027, 1, 2),
    ),
    removal_registry.Registered(
        "AAAAB3NzaC1yc2EAAAADAQABAAABAQCozrx7x9UdSQhVjPIgeBn7Rh4Ey05jHgvlnk4+bEp2Uuconwt66SAHaf7P102WlXfx/ajj"
        "JXHn5fQ+D44KudF584UCdKtP+yLrKHqGVWCo0zd96/MPybD8Z9FPb0h24ucYWI8oFMElB1fe2Zsa3vBpIvCHmyTC0wMJ+h/tTsuB"
        "OXN4diHV6Dnu+6yPlzx0X5Hgg+qx8rDWNCp8Bqn46bj377aNgc6gpGomw9iD8eMMy+Mx9YQ9yCVAZ8NIN1t7yprslucVuKHnpttZ"
        "9Tbba6xKu15MBWmkp2rwu2vtn4/8JM76ZkApC9eOgsu3nb1jexuE0BwnMGJt7M+uu2fbqnkn",
        datetime.date(2027, 1, 2),
    ),
    removal_registry.Registered(
        "AAAAB3NzaC1yc2EAAAADAQABAAABgQDDYnO5D4Picb3NN0HDnHGdvLesPP484gUSSXn86dAO/VQ33rR8uv4qJWy+jMyk18VF0Z6d"
        "zsLQUw76kNWTU3KacQd8Ko/jWbnRhTLjNYDoVPYGk1h+laVZ0LrMgsbOG0TkHOlyzQL9iifNg4nKUahi9oVQl6tdZAt3mpsVqBi8"
        "fJ+vooKndCJDoup+FdY1vR1DXJQAhYp2W8UPPTXlWMxvWZsLMdt2N0HbxgTZ4xCxApe8nJ+GOC4nlzPTkX+zDP0cHC8bcdKu6p0o"
        "+oY24sU6sfP48OTMiHrAp7zF3tc4EcjF1EF/Aizjiqo0w7dlS6AY2Gw3ADhsKy3AviMTvn3fH/kS82OANefYkFoOUhSrUnqcgo4p"
        "OWigoWUmD5Kym0OwW2CFBPCQnazQnwh830XMbbgL4B/J7zucYvJEcD7a5hqNTLrxxZOR1bRq9kobWMwdueaxobARLRr+iS2l75A+"
        "RaJZUTMeYEUFfD1hUVOTiVb02Fw6XRtnegb/CQmHfgE=",
        datetime.date(2027, 1, 2),
    ),
    removal_registry.Registered(
        "AAAAC3NzaC1lZDI1NTE5AAAAID8TXY4w94MhY1tDw3BsVwbxQz1xx58MB9C8nMgXxi/R",
        datetime.date(2027, 1, 2),
    ),
    removal_registry.Registered(
        "AAAAC3NzaC1lZDI1NTE5AAAAIPyQbA8DKRQZFI5oK9z3OCfkOWTS1Si2XYcJ30SqBLQM",
        datetime.date(2027, 1, 2),
    ),
)


def main(argv: Sequence[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description="SSHのconfigとauthorized_keysを更新する。")
    parser.parse_args(argv)
    setup_logging()
    run()
    sys.exit(0)


def run() -> post_apply_outcome.PostApplyOutcome:
    ssh_dir = Path.home() / ".ssh"
    if not (ssh_dir / "conf.d").exists():
        logger.info(
            log_format.format_status(
                log_format.home_short(ssh_dir / "conf.d"), ("存在しないためスキップ。管理対象のSSH設定がないため対応不要。")
            )
        )
        return post_apply_outcome.PostApplyOutcome()
    changed_config = _generate_ssh_config(ssh_dir)
    changed_keys = _generate_authorized_keys(ssh_dir)
    return post_apply_outcome.PostApplyOutcome(changed=changed_config or changed_keys)


def _generate_ssh_config(ssh_dir: Path) -> bool:
    conf_d = ssh_dir / "conf.d"
    fragments = _read_sources([*sorted(conf_d.glob("*.conf")), ssh_dir / "localconfig"])
    new_content = _build_ssh_config_content(fragments)

    config_path = ssh_dir / "config"
    short = log_format.home_short(config_path)
    source = common.read_settings_text(config_path, newline="")
    if source is not None and common.normalized_settings_text(source) == new_content:
        logger.info(log_format.format_status(short, "変更なし"))
        return False

    backup_path = config_path.with_suffix(".bk")
    if config_path.exists() and not backup_path.exists():
        shutil.copy2(config_path, backup_path)
        logger.info(log_format.format_status(short, f"バックアップを作成: {log_format.home_short(backup_path)}"))
    if not common.write_settings_text(config_path, new_content.replace("\n", os.linesep), source=source, mode=0o600):
        raise OSError(f"{short} の書き込みに失敗")
    logger.info(log_format.format_status(short, "更新しました"))
    return True


def _read_sources(paths: Sequence[Path]) -> list[str]:
    # 連結した途中に残るBOMは、sshが次の語の一部として読むため外す。 pyfltr: allow-comment(外部制約)
    texts = (common.read_settings_text(path) for path in paths)
    return [text.removeprefix("\ufeff") for text in texts if text is not None]


def _build_ssh_config_content(fragments: Sequence[str]) -> str:
    return "".join(_ensure_trailing_newline(fragment) for fragment in fragments)


def _generate_authorized_keys(ssh_dir: Path) -> bool:
    ak_path = ssh_dir / "authorized_keys"
    source = common.read_settings_text(ak_path, newline="")
    existing_text = common.normalized_settings_text(source).removeprefix("\ufeff")
    source_texts = _read_sources([ssh_dir / "conf.d" / "authorized_keys", ssh_dir / "local_authorized_keys"])
    content, added, removed = _merge_authorized_keys(
        existing_text, source_texts, removal_registry.values(_REMOVED_AUTHORIZED_KEYS)
    )
    if content is None and source and source.startswith("\ufeff"):
        content = existing_text
    short = log_format.home_short(ak_path)
    if content is None:
        logger.info(log_format.format_status(short, "変更なし (追加鍵 0 件)"))
        return False
    if not common.write_settings_text(ak_path, content.replace("\n", os.linesep), source=source, mode=0o600):
        raise OSError(f"{short} の書き込みに失敗")
    if added and removed:
        message = f"{added} 件の鍵を追加、{removed} 件の古い鍵を削除しました"
    elif added:
        message = f"{added} 件の鍵を追加しました"
    elif removed:
        message = f"{removed} 件の古い鍵を削除しました"
    else:
        message = "先頭のBOMを外しました"
    logger.info(log_format.format_status(short, message))
    return True


def _merge_authorized_keys(
    existing_text: str, source_texts: Sequence[str], removed_keys: Collection[str] = ()
) -> tuple[str | None, int, int]:
    active_keys = {
        key_data for text in source_texts for line in text.splitlines() if (key_data := _extract_key_data(line)) is not None
    }
    removable = set(removed_keys) - active_keys
    lines: list[str] = []
    removed = 0
    for line in existing_text.splitlines():
        key_data = _extract_key_data(line)
        if key_data is not None and key_data in removable:
            removed += 1
            continue
        lines.append(line)
    known_keys = {key_data for line in lines if (key_data := _extract_key_data(line)) is not None}
    added = 0
    for text in source_texts:
        for line in text.splitlines():
            key_data = _extract_key_data(line)
            if key_data is not None and key_data not in known_keys:
                lines.append(line)
                known_keys.add(key_data)
                added += 1
    if not added and not removed:
        return None, 0, 0
    return ("\n".join(lines) + "\n" if lines else ""), added, removed


def _extract_key_data(line: str) -> str | None:
    stripped = line.strip()
    if not stripped or stripped.startswith("#"):
        return None
    m = _KEY_PATTERN.search(stripped)
    if m:
        return m.group(1)

    return stripped


def _ensure_trailing_newline(text: str) -> str:
    return text if text.endswith("\n") else text + "\n"


if __name__ == "__main__":
    main()
