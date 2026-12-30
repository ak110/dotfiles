import json
import os
import pathlib
import re
import subprocess
import sys

import pytest

from agent_toolkit._atk import config_settings, secret_values
from agent_toolkit._common import storage_locations
from agent_toolkit._testing.config_support import _config_file, _isolate_platformdirs, _main

_ = _isolate_platformdirs

_BODY = "k7Qz" * 10
_FORMATS = {
    "AnthropicのAPIキー": f"sk-ant-api03-{_BODY}",
    "OpenAIのAPIキー": f"sk-proj-{_BODY}",
    "GitHubのトークン": f"ghp_{_BODY[:36]}",
    "GitLabのトークン": f"glpat-{_BODY[:20]}",
    "GoogleのAPIキー": f"AIza{_BODY[:35]}",
}
_SLACK = "https://hooks.slack" + ".com"
_FLOW_QUERY = "api-version=2016-06-01&sp=%2Ftriggers%2Fmanual%2Frun&sv=1.0"
_WEBHOOKS = [
    ("SlackのWebhook URL", f"{_SLACK}/services/T01AB23CD/B04EF56GH/{_BODY[:24]}"),
    ("SlackのWebhook URL", f"{_SLACK}/workflows/T01AB23CD/A04EF56GH/123456789012345678/{_BODY[:24]}"),
    ("SlackのWebhook URL", f"{_SLACK}/triggers/T01AB23CD/3141592653589/{'c6e6' * 8}"),
    ("DiscordのWebhook URL", f"https://discord.com/api/webhooks/347114750880120863/{_BODY}-_{_BODY[:26]}"),
    ("DiscordのWebhook URL", f"https://discordapp.com/api/v9/webhooks/347114750880120863/{_BODY}{_BODY[:28]}"),
    ("DiscordのWebhook URL", f"https://discord.com/api/v10/webhooks/347114750880120863/{_BODY}{_BODY[:28]}"),
    (
        "Power AutomateのWebhook URL",
        "https://prod-24.northcentralus.logic.azure.com:443/workflows/0a1b2c/triggers/manual/paths/invoke/address/1"
        f"?{_FLOW_QUERY}&sig={_BODY}-_9",
    ),
    (
        "Power AutomateのWebhook URL",
        "https://0a1b.2c.environment.api.powerplatform.com:443/powerautomate/automations/direct/workflows/0a1b2c"
        f"/triggers/test_flow/paths/invoke?{_FLOW_QUERY}&sig={_BODY}-_9",
    ),
]


def _private_key(kind: str, *lines: str, newline: str = "\n") -> str:
    return newline.join((f"-----BEGIN {kind}-----", *lines, f"-----END {kind}-----"))


def _home(name: str, text: str) -> pathlib.Path:
    path = storage_locations.home() / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def _redacted(text: str) -> str:
    return secret_values.redact(text, secret_values.collect())


@pytest.mark.parametrize("name", _FORMATS)
def test_known_format_is_hidden_without_knowing_the_value(name):
    value = _FORMATS[name]
    assert _redacted(f"error: invalid key {value}\n") == f"error: invalid key {secret_values.marker(name)}\n"
    assert _redacted(value.replace("k7Qz", "test", 1)) == value.replace("k7Qz", "test", 1)


@pytest.mark.parametrize(("name", "url"), _WEBHOOKS)
def test_webhook_url_is_hidden_whole_without_registration(monkeypatch, name, url):
    monkeypatch.setenv("SLACK_URL", url)
    marker = secret_values.marker(name)
    assert _redacted(f'declare -x SLACK_URL="{url}"\n') == f'declare -x SLACK_URL="{marker}"\n'
    for escaped in (url.replace("/", "\\/"), url.replace("&", "\\u0026"), url.replace("&", "&amp;")):
        assert _redacted(f"<{escaped}\\n>") == f"<{marker}\\n>"


@pytest.mark.parametrize(
    "text",
    [
        f"{_SLACK}/services/T00000000/B00000000/{'X' * 24}",
        f"{_SLACK}/services/T01AB23CD/B04EF56GH/example{_BODY[:24]}",
        f"{_SLACK}/services/T000/B000/{'x' * 24}",
        f"{_SLACK}/workflows/T01AB23CD/A04EF56GH/123456789012345678/<secret>",
        f"{_SLACK}/services/${{SLACK_TOKEN}}",
        f"{_SLACK}/services/T01AB23CD/B04EF56GH/<token>",
        "https://hooks.slack.com",
        "hooks.slack.com/triggers",
        "https://docs.slack.dev/messaging/sending-messages-using-incoming-webhooks/",
        f"https://discord.com/api/webhooks/347114750880120863/example-{_BODY}",
        "https://discord.com/api/webhooks/347114750880120863",
        f"https://cdn.discordapp.com/attachments/347114750880120863/1/{_BODY}",
        f"https://prod-24.northcentralus.logic.azure.com/workflows/0a1b2c/triggers/manual/paths/invoke?{_FLOW_QUERY}&sig=<value>",
        f"https://prod-24.northcentralus.logic.azure.com/workflows/0a1b2c/triggers/manual/paths/invoke?{_FLOW_QUERY}",
        "*.logic.azure.com",
    ],
)
def test_webhook_example_and_url_without_secret_stay_readable(text):
    assert _redacted(f"see {text} for details") == f"see {text} for details"


@pytest.mark.parametrize("newline", ["\n", "\\n"])
def test_private_key_block_is_hidden_as_one_marker(newline):
    block = _private_key("OPENSSH PRIVATE KEY", "A1b2" * 16, "C3d4" * 16, "e5==", newline=newline)
    assert _redacted(f"before {block} after") == f"before {secret_values.marker(secret_values.PRIVATE_KEY_NAME)} after"


@pytest.mark.parametrize("name", ["MYCORP_API_KEY", "SERVICE_TOKEN", "CLIENT_SECRET", "db_password"])
def test_secret_named_environment_value_is_hidden_in_every_written_form(monkeypatch, name):
    monkeypatch.setenv(name, 'fx"&91-value')
    marker = secret_values.marker(name)
    assert _redacted('plain fx"&91-value') == f"plain {marker}"
    assert _redacted(json.dumps({"key": 'fx"&91-value'})) == json.dumps({"key": marker}, ensure_ascii=False)
    assert _redacted('<b>fx"&amp;91-value</b>') == f"<b>{marker}</b>"


@pytest.mark.parametrize(
    "value",
    [
        "128000000",
        "postgres",
        "correct horse",
        "~/secrets/key.pem",
        "C:\\keys\\a.pem",
        "./certs/server.key",
        "../secrets/key.pem",
        "certs/dev/server.pem",
        "$HOME/.ssh/id_ed25519",
        "%USERPROFILE%\\keys\\a.pem",
        "\\\\server\\share\\a.key",
        "user@example.com",
        "${OTHER_VALUE}",
        "fx-91",
    ],
)
def test_ordinary_automatic_value_stays_readable(monkeypatch, value):
    monkeypatch.setenv("SAMPLE_API_KEY", value)
    assert _redacted(f"value: {value}") == f"value: {value}"


@pytest.mark.parametrize("value", ["/k7QzA1b2+C3d4==", "k7QzA1b2/C3d4+e5f6=="])
def test_existing_path_stays_readable_but_secret_with_slashes_is_hidden(monkeypatch, tmp_path, value):
    monkeypatch.setenv("KEY_FILE", str(tmp_path / "key.pem"))
    monkeypatch.setenv("SIGNING_KEY", value)
    assert _redacted(f"{tmp_path / 'key.pem'} {value}") == f"{tmp_path / 'key.pem'} {secret_values.marker('SIGNING_KEY')}"


@pytest.mark.parametrize(
    "path, text, label",
    [
        (
            ".claude/.credentials.json",
            json.dumps({"claudeAiOauth": {"accessToken": "fx-access-91", "expiresAt": 1}}),
            "accessToken",
        ),
        (".codex/auth.json", json.dumps({"tokens": {"id_token": "fx-access-91"}}), "id_token"),
        (".npmrc", "//registry.example.invalid/:_authToken=fx-access-91\n", "_authToken"),
        (".pypirc", "[pypi]\nusername = __token__\npassword = fx-access-91\n", "password"),
        (".git-credentials", "https://user:fx-access-91@example.invalid\n", "password"),
        (".docker/config.json", json.dumps({"auths": {"example.invalid": {"auth": "dXNlcjpmeC1hY2Nlc3MtOTE="}}}), "auth"),
        (".env", "CREDIT_API_KEY=fx-access-91\n", None),
    ],
)
def test_credential_file_value_is_hidden_under_its_place(path, text, label):
    _home(path, text)
    expected = "CREDIT_API_KEY" if label is None else f"~/{path} {label}"
    assert _redacted("token fx-access-91 used") == f"token {secret_values.marker(expected)} used"


@pytest.mark.parametrize(
    "path, text, value, label",
    [
        (".env", "DB_PASSWORD=Abcdefgh12#tail9999\n", "Abcdefgh12#tail9999", "DB_PASSWORD"),
        (".env", "DB_PASSWORD=Abcdefgh12 # memo\n", "Abcdefgh12", "DB_PASSWORD"),
        (".env", 'export DB_PASSWORD="Ab\\"cd 12#34"\n', 'Ab"cd 12#34', "DB_PASSWORD"),
        (".npmrc", "//localhost:4873/:_authToken=fx-access-91==\n", "fx-access-91==", "~/.npmrc _authToken"),
        (".pypirc", "[pypi]\npassword: Abcd 1234 #5678\n", "Abcd 1234 #5678", "~/.pypirc password"),
        (
            ".config/glab-cli/config.yml",
            "hosts:\n  h:\n    token: !!null fx-access-91\n",
            "fx-access-91",
            "~/.config/glab-cli/config.yml token",
        ),
    ],
)
def test_whole_value_is_read_from_each_file_format(monkeypatch, path, text, value, label):
    monkeypatch.setenv("XDG_CONFIG_HOME", str(storage_locations.home() / ".config"))
    _home(path, text)
    assert _redacted(f"<{value}>") == f"<{secret_values.marker(label)}>"


def test_windows_names_match_without_case(tmp_path, monkeypatch):
    monkeypatch.setattr(secret_values, "_NAME_FLAGS", re.IGNORECASE)
    monkeypatch.setenv("MYCORP_AUTH", "fx-corp-31")
    monkeypatch.setenv("OTHERCORP_SITE", "fx-other-47")
    assert _main(tmp_path, "config", "set", "protected_env_names", "MyCorp_Auth\nOtherCorp_.*") == 0
    catalog = secret_values.collect()
    assert secret_values.redact("fx-corp-31 fx-other-47", catalog) == (
        f"{secret_values.marker('MYCORP_AUTH')} {secret_values.marker('OTHERCORP_SITE')}"
    )
    states = {item["name"]: item["state"] for item in secret_values.screen(catalog)["names"]}
    assert states["MyCorp_Auth"] == states["OTHERCORP_SITE"] == "protected" and "OtherCorp_.*" not in states


def test_ssh_private_key_line_is_hidden_but_public_key_is_not():
    line = "A1b2" * 16
    _home(".ssh/id_fixture", _private_key("OPENSSH PRIVATE KEY", line))
    _home(".ssh/id_fixture.pub", "ssh-ed25519 C3d4C3d4C3d4C3d4C3d4 host\n")
    assert _redacted(line) == secret_values.marker("~/.ssh/id_fixture")
    assert _redacted("ssh-ed25519 C3d4C3d4C3d4C3d4C3d4 host") == "ssh-ed25519 C3d4C3d4C3d4C3d4C3d4 host"


def test_saved_credentials_are_hidden(tmp_path):
    assert _main(tmp_path, "config", "set", "claude_payg_env", "ANTHROPIC_AUTH_TOKEN=fx-payg-47\nAWS_REGION=fx-region-59") == 0
    assert _main(tmp_path, "config", "set", "gemini_payg_api_key", "fx-gemini-83") == 0
    assert _redacted("fx-payg-47 fx-region-59 fx-gemini-83") == (
        f"{secret_values.marker('ANTHROPIC_AUTH_TOKEN')} fx-region-59 {secret_values.marker('gemini_payg_api_key')}"
    )


def test_registered_values_and_expressions_are_hidden_and_stored_without_plaintext(tmp_path, capsys):
    registration = "社内キー=fx+lit.91\n社内の形=/corp_[A-Za-z0-9]{8}/"
    assert _main(tmp_path, "config", "set", "protected_values", registration) == 0
    stored = _config_file(tmp_path).read_text(encoding="utf-8")
    assert "fx+lit.91" not in stored and "社内キー" not in stored
    capsys.readouterr()
    assert _main(tmp_path, "config", "get", "protected_values") == 0
    shown = capsys.readouterr().out
    assert "fx+lit.91" not in shown and "/corp_[A-Za-z0-9]{8}/" in shown
    assert _redacted("fx+lit.91 fxxlitx91 corp_k7QzA1b2 corp_k7") == (
        f"{secret_values.marker('社内キー')} fxxlitx91 {secret_values.marker('社内の形')} corp_k7"
    )


@pytest.mark.parametrize(
    "key, value, reason",
    [
        ("protected_values", "社内キー=short-1", "8文字"),
        ("protected_values", "社内キー=/corp_(/", "正規表現"),
        ("protected_values", "fx-corp-31", "1行目を名前=値形式"),
        ("protected_env_names", "MYCORP_(", "1行目"),
        ("protected_env_names", ".*", "空の文字列"),
    ],
)
def test_unusable_registration_is_not_saved_and_explains_why(tmp_path, capsys, key, value, reason):
    assert _main(tmp_path, "config", "set", key, value) != 0
    captured = capsys.readouterr()
    assert reason in captured.out + captured.err and "short-1" not in captured.out + captured.err
    assert not _config_file(tmp_path).exists() or key not in json.loads(_config_file(tmp_path).read_text(encoding="utf-8"))


def test_registered_names_are_hidden_and_every_name_shows_its_state(tmp_path, monkeypatch):
    for name, value in {
        "MYCORP_AUTH": "fx-corp-31",
        "MYCORP_ENV": "production",
        "MYCORP_STAGE": "staging-area",
        "MYCORP_PIN": "1234",
    }.items():
        monkeypatch.setenv(name, value)
    names = "MYCORP_.*\nMYCORP_STAGE\nMYCORP_PIN\nOTHERCORP_AUTH"
    assert _main(tmp_path, "config", "set", "protected_env_names", names) == 0
    catalog = secret_values.collect()
    assert secret_values.redact("fx-corp-31 production staging-area 1234", catalog) == (
        f"{secret_values.marker('MYCORP_AUTH')} production {secret_values.marker('MYCORP_STAGE')} 1234"
    )
    screen = secret_values.screen(catalog)
    assert {item["name"]: item["state"] for item in screen["names"] if "CORP_" in item["name"]} == {
        "MYCORP_AUTH": "protected",
        "MYCORP_ENV": "ordinary",
        "MYCORP_STAGE": "protected",
        "MYCORP_PIN": "short",
        "OTHERCORP_AUTH": "unset",
    }
    assert "fx-corp-31" not in json.dumps(screen) and "staging-area" not in json.dumps(screen)


@pytest.mark.parametrize("names", ["MYCORP_ENV\nMYCORP_.*", "MYCORP_.*\nMYCORP_ENV"])
def test_literal_name_stays_protected_in_either_order(tmp_path, monkeypatch, names):
    monkeypatch.setenv("MYCORP_ENV", "production")
    assert _main(tmp_path, "config", "set", "protected_env_names", names) == 0
    catalog = secret_values.collect()
    assert secret_values.redact("production", catalog) == secret_values.marker("MYCORP_ENV")
    assert {"name": "MYCORP_ENV", "state": "protected"} in secret_values.screen(catalog)["names"]


def test_unregistered_secret_name_shows_why_its_value_stays_readable(monkeypatch):
    for name, value in {
        "MYCORP_TOKEN": "Secret-Pass-Phrase",
        "MYCORP_KEY": "abc12",
        "MYCORP_SECRET": "",
        "MYCORP_A_KEY": "fx-corp-31",
        "MYCORP_B_KEY": "fx-corp-31",
    }.items():
        monkeypatch.setenv(name, value)
    screen = secret_values.screen(secret_values.collect())
    assert {item["name"]: item["state"] for item in screen["names"] if item["name"].startswith("MYCORP_")} == {
        "MYCORP_TOKEN": "ordinary",
        "MYCORP_KEY": "short",
        "MYCORP_A_KEY": "protected",
        "MYCORP_B_KEY": "protected",
    }


def test_unreadable_source_keeps_the_rest_and_is_named(monkeypatch):
    monkeypatch.setenv("MYCORP_API_KEY", "fx-corp-31")
    monkeypatch.setenv("XDG_CONFIG_HOME", str(storage_locations.home() / ".config"))
    _home(".config/gh/hosts.yml", "github.com:\n    oauth_token: fx-gh-47\n").chmod(0)
    catalog = secret_values.collect()
    if os.name != "nt" and os.geteuid() != 0:
        assert catalog.problems == ("~/.config/gh/hosts.yml",)
    assert secret_values.redact("fx-corp-31", catalog) == secret_values.marker("MYCORP_API_KEY")


@pytest.mark.parametrize("content", ["{broken,", "[]"])
def test_broken_config_is_named_and_shared_settings_still_protect(tmp_path, monkeypatch, content):
    config_settings.config_file_path().parent.mkdir(parents=True, exist_ok=True)
    config_settings.config_file_path().write_text(content, encoding="utf-8")
    shared = tmp_path / "shared.json"
    shared.write_text(json.dumps({"protected_env_names": "MYCORP_PLAIN"}), encoding="utf-8")
    monkeypatch.setattr(config_settings, "shared_settings_path", lambda: shared)
    monkeypatch.setenv("MYCORP_PLAIN", "fx-corp-31")
    catalog = secret_values.collect()
    assert catalog.problems == ("atk config",)
    assert secret_values.redact("fx-corp-31", catalog) == secret_values.marker("MYCORP_PLAIN")


_EXPRESSIONS = "\n".join(
    (
        "社内キー=fx+lit.91",
        r"社内の形=/(?<=id=)corp_\w{4,}/",
        r"行末の形=/end_\d{8}$/",
        r"空白までの形=/tok=\S{8,}/",
        "任意の形=/any-.{8,}/",
    )
)


def test_mod_replaces_the_same_text_as_python(tmp_path, monkeypatch):
    monkeypatch.setenv("MYCORP_API_KEY", 'fx"&91-value')
    assert _main(tmp_path, "config", "set", "protected_values", _EXPRESSIONS) == 0
    catalog = secret_values.collect()
    block = _private_key("RSA PRIVATE KEY", "A1b2" * 16, "C3d4" * 16)
    texts = [
        *(f"x {value} y" for value in _FORMATS.values()),
        *(f"x {value.replace('k7Qz', 'fake', 1)} y" for value in _FORMATS.values()),
        *(f"x {url} y" for _, url in _WEBHOOKS),
        *(f"x {url.replace('k7Qz', 'fake', 1)} y" for _, url in _WEBHOOKS if "k7Qz" in url),
        *(json.dumps({"url": url}).replace("/", "\\/").replace("&", "\\u0026") for _, url in _WEBHOOKS),
        block,
        json.dumps(block),
        'fx"&91-value ' + json.dumps('fx"&91-value') + ' fx"&amp;91-value',
        "fx+lit.91 fxxlitx91 id=corp_k7QzA1 corp_k7QzA1 id=corp_",
        "社内の記録 12345678",
        *(
            f"{head}{end}"
            for head in ("end_12345678", "tok=k7QzA1b2")
            for end in ("\n", "\r\n", "\u3000c3d4", "\u2028c3d4", "")
        ),
        "any-k7Qz\u2028A1b2\rc3d4 any-k7QzA1b2\nc3d4",
    ]
    module = pathlib.Path(__file__).resolve().parents[2] / "hooks" / "redact_secrets.ts"
    script = (
        f"import {{ compile, redactTree }} from {json.dumps(module.as_uri())};"
        "let input = ''; for await (const chunk of process.stdin) input += chunk;"
        "const { catalog, texts } = JSON.parse(input);"
        "process.stdout.write(JSON.stringify(redactTree(texts, compile(catalog))));"
    )
    result = subprocess.run(
        ["node", "--input-type=module", "-e", script],
        input=json.dumps({"catalog": secret_values.exported(catalog), "texts": texts}),
        capture_output=True,
        check=False,
        encoding="utf-8",
        timeout=30,
    )
    assert result.returncode == 0, result.stderr
    expected = [secret_values.redact(text, catalog) for text in texts]
    assert json.loads(result.stdout) == expected
    assert sum(before != after for before, after in zip(texts, expected, strict=True)) == 16 + 2 * len(_WEBHOOKS)


_IRREGULAR = "s3cr3t-Value_0123456789abcdefXYZ"


def _contains(text: str) -> bool:
    catalog = secret_values.collect()
    stored = secret_values.redact_for_storage(text, catalog)
    assert secret_values.redact_for_storage(stored, catalog) == stored
    return stored != text


@pytest.mark.parametrize(
    "text",
    [
        "    short_write_tokens=s",
        '{"input_tokens": 1234, "cache_read_tokens": 99}',
        '{"cost_per_token": 0.15, "input_tokens": "42"}',
        "BOUNDARY_TOKENS = 385_000",
        "GH_TOKEN: ${{ github.token }}",
        "redact_secrets.ts:load（",
        "if token == value:",
        'token=foo("x")',
        '    "mean_read_tokens": round(sum(reads)/len(reads)) if reads else 0,',
        "token = secrets.token_urlsafe(32)",
        "token = hashlib.sha256(data).hexdigest()",
        'TOKEN = re.compile(r"^[A-Za-z0-9_-]{8,}")',
        "FAILED auth_token_test.py::test_style_v2_keeps_saved_values[case-2]",
        '"input_tokens=12\\noutput_path=result-2026-12"',
        "api_key=~/keys/service-2026-12-25.json",
        "token:自動圧縮（model_auto_compact_token_limit=500k）まで続けた",
        "_common/bash_tokens.py:12:@dataclasses.dataclass(frozen=True)",
        "shell_tokens.py:20:ATK_LAUNCHER_NAMES=load_names_v2_2026",
        "password=hunter-two",
    ],
)
def test_ordinary_text_with_secret_like_names_is_not_a_secret(text):
    assert not _contains(text)


@pytest.mark.parametrize(
    "text",
    [
        f"Authorization: Bearer {_IRREGULAR}",
        f'{{"Authorization": "Digest {_IRREGULAR}"}}',
        f"OPENAI_API_KEY={_IRREGULAR}",
        f'{{"refresh_token": "{_IRREGULAR}"}}',
        json.dumps(json.dumps({"refresh_token": _IRREGULAR})),
        json.dumps(f"API_TOKEN={_IRREGULAR}\nnext"),
        f"password: '{_IRREGULAR}'",
        "password=aB3$xK9!mQ7#pL2(wZ5)",
        f'token=foo("{_IRREGULAR}")',
        f"API_TOKEN={_BODY}(old)",
        f"> Authorization: token {_IRREGULAR}",
        f"curl -H 'Authorization: ApiKey {_IRREGULAR}' https://example.com",
        f"Authorization: AWS4-HMAC-SHA256 Credential=example, Signature={'c6e6' * 16}",
        f"API_TOKEN={_IRREGULAR}。",
        f"API_TOKEN={_IRREGULAR}（旧）",
        f"password: {_IRREGULAR}、次",
        f"password=「{_IRREGULAR}」",
        f"API_TOKEN={_IRREGULAR}\x1b[0m",
        f"secret_values.py:12:API_TOKEN={_IRREGULAR}",
        f"https://user:{_IRREGULAR}@example.com/repo.git",
        f"https://{_IRREGULAR}@example.com/repo",
        f"取得先はhttps://user:{_IRREGULAR}@example.com/repo.git",
        f"認証はBearer {_IRREGULAR}を使う",
        f"https://api.example.com/v1/items?access_token={_IRREGULAR}",
        _private_key("RSA PRIVATE KEY", _BODY),
        *_FORMATS.values(),
    ],
)
def test_irregular_values_and_known_formats_are_secrets(text):
    assert _contains(text)
    assert _IRREGULAR not in secret_values.redact_for_storage(text, secret_values.collect())


def test_registered_value_is_a_secret_wherever_it_is_written(monkeypatch):
    assert not _contains("接続先: fx-corp-31")
    monkeypatch.setenv("MYCORP_TOKEN", "fx-corp-31")
    assert _contains("接続先: fx-corp-31")


@pytest.mark.parametrize("available", [True, False])
def test_tool_result_uses_catalog_or_patterns(monkeypatch: pytest.MonkeyPatch, available: bool) -> None:
    root = pathlib.Path(__file__).resolve().parents[2]
    module = root / "hooks/redact_secrets.ts"
    monkeypatch.setenv("SERVICE_TOKEN", "fx91-value-A7")
    script = """
import {execFileSync} from "node:child_process";
import {readFile} from "node:fs/promises";
import {pathToFileURL} from "node:url";
const [module, root, python, available, text] = process.argv.slice(1);
const {register} = await import(pathToFileURL(module));
const notices = [];
const engine = {
  plugin: {root}, clock: {now: () => 0}, session: {id: () => "one"},
  ui: {toast: value => notices.push(value)}, fs: {read: path => readFile(path, "utf8")},
  process: {run: command => {
    if (available === "false") return {exitCode: 1};
    return {exitCode: 0, stdout: execFileSync(python, [command.at(-1)], {encoding: "utf8"})};
  }},
};
let append;
register((event, filter, handler) => {
  if (event === "session.append" && filter.door === "tool-result") append = handler;
});
const input = {message: {content: [{type: "tool_result", content: text}]}};
const send = () => append(engine, input, e => e.message.content[0].content);
console.log(JSON.stringify([await send(), await send(), notices]));
"""
    name = "GitHubのトークン"
    result = subprocess.run(
        [
            "node",
            "--input-type=module",
            "-e",
            script,
            str(module),
            str(root),
            sys.executable,
            json.dumps(available),
            f"fx91-value-A7 {_FORMATS[name]}",
        ],
        capture_output=True,
        check=True,
        encoding="utf-8",
        timeout=30,
    )
    first, second, notices = json.loads(result.stdout)
    expected = secret_values.marker("SERVICE_TOKEN") if available else "fx91-value-A7"
    assert second == f"{expected} {secret_values.marker(name)}"
    if available:
        assert first == second and not notices
    else:
        assert len(notices) == 1 and "終了コード1" in notices[0]
        assert first == f"{second}\n{notices[0]}"


@pytest.mark.parametrize("invalid", [{"edit": "allow", "github_issues": 1}, {"edit": "allow", "branches": ["main"]}])
def test_broken_shared_repository_is_reported_during_collection(tmp_path, monkeypatch, invalid):
    shared = tmp_path / "shared.json"
    settings = {"repositories": json.dumps({"example.test/team/repo": invalid})}
    shared.write_text(json.dumps(settings), encoding="utf-8")
    monkeypatch.setattr(config_settings, "shared_settings_path", lambda: shared)
    assert secret_values.collect().problems == ("atk configの共有設定",)
