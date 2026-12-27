import json
import shutil
import subprocess
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent
SOURCE = REPO_ROOT / ".chezmoi-source"

pytestmark = pytest.mark.skipif(shutil.which("chezmoi") is None, reason="chezmoi未インストール")

_HOSTNAMES = ["euryale", "EURYALE.example.com", "euryale-container", "stheno", "Stheno", "other"]


def _execute(template: Path, hostname: str) -> str:
    completed = subprocess.run(
        [
            "chezmoi",
            "--source",
            str(SOURCE),
            "--working-tree",
            str(REPO_ROOT),
            "execute-template",
            "--override-data",
            json.dumps({"chezmoi": {"hostname": hostname}}),
            "--file",
            str(template),
        ],
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
    )
    assert completed.returncode == 0, completed.stderr
    return completed.stdout


@pytest.mark.parametrize("hostname", _HOSTNAMES)
def test_myprojects_selects_section_by_role(hostname: str) -> None:
    text = _execute(SOURCE / "dot_config" / "agent-toolkit" / "rules" / "myprojects.md.tmpl", hostname)
    assert ("D:\\VC\\_Develop\\gv" in text) is (hostname.lower() == "stheno")
    assert ("## プロジェクト間の同期" in text) is (hostname.lower() == "euryale")


_SSH_RULE_EXPECTED = {
    "stheno": {"ssh aki@euryale", "ssh eco@circe"},
    "euryale": {"ssh ms@stheno", "ssh eco@circe"},
    "circe": {"ssh ms@stheno", "ssh aki@euryale"},
}


_SSH_REFERENCE = Path("dot_agents/skills/operate-ak110-projects/references/ssh-peer-hosts.local.md")


@pytest.mark.parametrize("hostname", [*_HOSTNAMES, "circe", "Circe"])
def test_ssh_rule_sources_list_other_targets_and_stheno_rules_only_with_stheno(hostname: str) -> None:
    rule = _execute(SOURCE / "dot_config" / "agent-toolkit" / "rules" / "ssh-peer-hosts.local.md.tmpl", hostname)
    text = _execute(SOURCE / _SSH_REFERENCE.with_name(f"{_SSH_REFERENCE.name}.tmpl"), hostname)
    expected = _SSH_RULE_EXPECTED.get(hostname.lower())
    if expected is None:
        assert rule.strip() == "" and text.strip() == ""
        return
    assert f"~/.agents/{_SSH_REFERENCE.relative_to('dot_agents').as_posix()}" in rule
    for command in ("ssh aki@euryale", "ssh eco@circe", "ssh ms@stheno"):
        assert (f"`{command}`" in rule) is (command in expected)
        assert (f"`{command}`" in text) is (command in expected)
    assert ("ssh-unelevated ms@stheno" in text) is ("ssh ms@stheno" in expected)
    assert "手作業と`公開後の確認`は次の境界内で認可済みとし" in text
    assert ("circeはユーザーが主に使うため、本節で認可済みなのは" in text) is ("ssh eco@circe" in expected)


def test_ssh_rule_sources_do_not_widen_reflection_authorization() -> None:
    for hostname, granted in (("stheno", True), ("euryale", True), ("circe", False), ("other", False)):
        text = _execute(SOURCE / "dot_config" / "agent-toolkit" / "rules" / "myprojects.md.tmpl", hostname)
        assert ("## dotfilesの公開後の利用環境への反映" in text) is granted


def test_ssh_peer_hosts_rule_target_is_local_md() -> None:
    completed = subprocess.run(
        [
            "chezmoi",
            "--source",
            str(SOURCE),
            "--working-tree",
            str(REPO_ROOT),
            "target-path",
            str(SOURCE / "dot_config" / "agent-toolkit" / "rules" / "ssh-peer-hosts.local.md.tmpl"),
        ],
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
    )
    assert completed.returncode == 0, completed.stderr
    target = Path(completed.stdout.strip())
    assert target.parent.name == "rules"
    assert target.parent.parent.name == "agent-toolkit"
    assert target.name == "ssh-peer-hosts.local.md"
