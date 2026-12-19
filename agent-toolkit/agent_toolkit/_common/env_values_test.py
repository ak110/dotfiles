import json

import pytest

from agent_toolkit._common import env_values


def test_public_environment_keeps_nonsecret_values_and_restores_only_existing_secrets():
    original = "ANTHROPIC_API_KEY=fixture-api\nANTHROPIC_AUTH_TOKEN=fixture-auth\nAWS_SECRET_ACCESS_KEY=fixture-aws\nAWS_SESSION_TOKEN=fixture-session\nX_BEARER_TOKEN=fixture-x\nMY_PASSWORD=fixture-password\nANTHROPIC_BASE_URL=https://example.invalid\nAWS_REGION=us-east-1\nANTHROPIC_MODEL=example-model"
    public = env_values.public("claude_payg_env", original)
    assert "fixture-" not in public
    assert "https://example.invalid" in public and "us-east-1" in public and "example-model" in public
    changed = public.replace("AWS_REGION=us-east-1", "AWS_REGION=eu-west-1")
    assert env_values.parse(env_values.restore("claude_payg_env", changed, original)) == (
        env_values.parse(original) | {"AWS_REGION": "eu-west-1"}
    )
    assert env_values.restore("claude_payg_env", "ANTHROPIC_API_KEY=replaced", original) == "ANTHROPIC_API_KEY=replaced"
    assert env_values.restore("claude_payg_env", "", original) == ""
    with pytest.raises(ValueError, match="保持する値がない"):
        env_values.restore("claude_payg_env", "NEW_TOKEN=[REDACTED]", original)


@pytest.mark.parametrize("text", ["export A=' value '\n# comment\nB=one=two", 'A="quote\'s"\nB='])
def test_environment_roundtrip_preserves_file_semantics(text):
    parsed = env_values.parse(text)
    assert env_values.parse(env_values.encode(parsed)) == parsed


@pytest.mark.parametrize("text", ["BAD-NAME=value", "MISSING_SEPARATOR", "KEY='unclosed", "KEY=bad\0value"])
def test_invalid_environment_never_discloses_values(text):
    with pytest.raises(ValueError) as failure:
        env_values.parse(text)
    assert text not in str(failure.value)
    assert env_values.public("claude_payg_env", text) == "[設定値の書式が不正]"


def test_reference_reads_shared_json_without_a_materialized_env_file(tmp_path):
    path = tmp_path / "atk-config.json"
    path.write_text(json.dumps({"claude_payg_env": "ANTHROPIC_API_KEY=fixture"}), encoding="utf-8")
    assert env_values.read(env_values.reference(path, "claude_payg_env")) == {"ANTHROPIC_API_KEY": "fixture"}


@pytest.mark.parametrize(
    "source, accepted, refused",
    [
        ("MYCORP_KEY", "MYCORP_KEY", "MYCORP_KEYS"),
        ("MYCORP_.*", "MYCORP_A-1", "MYCORP_A\n"),
        (r"(?:A|B)_\d{2}", "A_12", "C_12"),
        (r"a\.b\+c", "a.b+c", "aXb+c"),
        (r"[\w]{4}", "aB_9", "aB-9"),
        (r"[^\s]{4}", "a-b.", "a b."),
        (r"[\]a]{2}", "]a", "[a"),
        (r"[A-Z]+\d+", "AB12", "ab12"),
        (r"x+\.+", "xx..", "xx"),
        (r"\S{4}\s\S", "a-b. c", "a-b.-c"),
        (r"id\d{2}$", "id12", "id12\n"),
        (r"\x41\u0042", "AB", "ab"),
    ],
)
def test_portable_pattern_accepts_common_key_shapes(source, accepted, refused):
    pattern = env_values.portable_pattern(source)
    assert pattern.fullmatch(accepted) and not pattern.fullmatch(refused)


@pytest.mark.parametrize(
    "source",
    [
        "(",
        "[]a",
        "[^]a",
        "(?i)key",
        "(?P<name>key)",
        "(?<name>key)",
        "(?#memo)key",
        "a++",
        r"[\S]a",
        r"(a)\1",
        "a{,3}b",
        r"key\Z",
        r"\Akey",
        r"\pL",
        ".*",
        "a?",
    ],
)
def test_portable_pattern_rejects_broken_one_sided_and_empty_matches(source):
    with pytest.raises(ValueError):
        env_values.portable_pattern(source)


def test_protected_names_report_the_line_to_fix():
    assert env_values.parse_names("# 社内\nMYCORP_AUTH\n\nMYCORP_.*\nMYCORP_AUTH") == ("MYCORP_AUTH", "MYCORP_.*")
    with pytest.raises(ValueError, match="2行目"):
        env_values.parse_names("MYCORP_AUTH\nMYCORP_(")


@pytest.mark.parametrize(
    "line, reason",
    [
        ("社内キー=short-1", "8文字"),
        ("社内キー=/fixture(/", "正規表現"),
        ("社内キー=/.*/", "空の文字列"),
        ("社内キー=//", "8文字"),
    ],
)
def test_protected_values_are_refused_with_a_reason_but_without_the_value(line, reason):
    with pytest.raises(ValueError, match=reason) as failure:
        env_values.parse_protected(line)
    assert "社内キー" in str(failure.value) and "short-1" not in str(failure.value)


def test_protected_values_hide_literals_and_show_expressions():
    key = env_values.PROTECTED_VALUES
    original = "社内キー=fixture+literal.1\n社内の形=/corp_[A-Za-z0-9]{32}/"
    shown = env_values.public(key, original)
    assert "fixture" not in shown and "/corp_[A-Za-z0-9]{32}/" in shown
    edited = shown.replace("{32}", "{40}")
    assert env_values.parse_protected(env_values.restore(key, edited, original)) == {
        "社内キー": "fixture+literal.1",
        "社内の形": "/corp_[A-Za-z0-9]{40}/",
    }
