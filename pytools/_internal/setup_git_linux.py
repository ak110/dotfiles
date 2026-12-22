import platform
import re

from pytools._internal import common, post_apply_outcome

_REQUIRED = (2, 47)
_UBUNTU_COMMAND = "sudo add-apt-repository ppa:git-core/ppa && sudo apt install git"


def run() -> post_apply_outcome.PostApplyOutcome:
    """sudoが要るコマンドは動かさず、知らせるだけにする。  pyfltr: allow-comment"""
    result = common.run_subprocess(["git", "--version"], timeout=30, tag="git")
    match = re.search(r"(\d+)\.(\d+)[.\d]*", result.stdout) if result is not None else None
    if match is None or (int(match[1]), int(match[2])) >= _REQUIRED:
        return post_apply_outcome.PostApplyOutcome()
    message = f"今のGitは{match[0]}で、2.47以上が要る。"
    command = None
    if _is_ubuntu():
        message += "次のコマンドを1回実行すると新しくなり、その後は普段の`apt upgrade`で更新される。"
        command = _UBUNTU_COMMAND
    return post_apply_outcome.PostApplyOutcome(
        notices=(post_apply_outcome.PostApplyNotice(message, command=command, warning=False),)
    )


def _is_ubuntu() -> bool:
    try:
        return platform.freedesktop_os_release().get("ID") == "ubuntu"
    except OSError:
        return False
