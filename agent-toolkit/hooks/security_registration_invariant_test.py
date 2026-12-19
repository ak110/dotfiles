import pathlib
import re

_ALLOWED = {
    ("compact_conversation.ts", "session.compact"): (
        "要約省略の登録を維持する要求。組織modでない環境ではガードの省略通知が出る。PreCompactへ短文化を依頼する。"
    ),
    ("compact_conversation.ts", "session.append"): (
        "Claude Code 2.1.325の背景Bash完了通知はsession.receiveへ配送されず、appendのqueue/deliveryで観測した。"
        "doorがdelivery/queueだけでも組織ガードの省略通知が出る。"
    ),
    ("redact_secrets.ts", "session.append"): (
        "doorをtool-resultに限る。組織ガードが省くdoorはattachment・hook-context・compactionだけで、tool-resultの登録は働く"
        "（公式のMod管理、2026年12月20日に確認）。"
    ),
}


def test_registered_events_survive_organization_security_defaults() -> None:
    skipped = {
        "prompt.section",
        "prompt.context",
        "prompt.attachment",
        "prompt.compose",
        "skill.prompt",
        "attribution.text",
        "session.compact",
        "session.append",
        "settings.read",
    }
    violations = []
    for path in pathlib.Path(__file__).parent.glob("*.ts*"):
        if ".test." in path.name:
            continue
        text = path.read_text(encoding="utf-8")
        for event in re.findall(r'\bon\("([^"]+)"', text):
            if (path.name, event) in _ALLOWED:
                continue
            if event.startswith("classic.") or event in skipped:
                violations.append(f"{path.name}: {event}")
    assert not violations, violations
