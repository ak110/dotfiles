"""画面の日時・費用・リポジトリの表示が、common.jsの共通関数を通ることを静的に確かめる。  pyfltr: allow-comment

画面ごとに書式を組むと、同じ種類の値が画面ごとに別の形で出る（年の有無、`$`と`USD`、URLと略称）。
共通関数（`formatDisplayTime`・`formatUsd`・`repositoryShortName`）の外で書式を組む書き方を見つけたら失敗する。
"""

import pathlib
import re

import pytest

_STATIC = pathlib.Path(__file__).with_name("static")
_COMMON = "common.js"

# pyfltr: allow-comment (規則の名前, 共通関数の外で禁じる書き方, 代わりに使う関数)
_RULES = (
    (
        "日時",
        re.compile(
            r"Intl\.DateTimeFormat|toLocale(?:Date|Time)String|\.get(?:FullYear|Month|Date|Hours|Minutes)\(\)"
            r"|toISOString\(\)\.slice|\.slice\(0, *(?:10|16)\)"
        ),
        "formatDisplayTime",
    ),
    ("費用", re.compile(r"""currency: *["']USD["']|["']\$["'] *\+|`\$\$\{|<\$"""), "formatUsd"),
    (
        "リポジトリ",
        re.compile(
            r"""\.split\(["']/["']\)\.(?:at\(-1\)|pop\(\))"""
            r"""|textContent *= *(?![^;\n]*(?:repository(?:Name|ShortName)|distinctRepositoryName)\()"""
            r"""[^;\n]*\.target_repo\b(?!_)"""
            r"""|new Option\((?!repository)[^,)]*\.(?:label|repo)\b"""
        ),
        "repositoryShortName（WI画面はrepositoryNameか、略称の重なりを区別するdistinctRepositoryName）",
    ),
)


def _scripts() -> list[pathlib.Path]:
    return sorted(path for path in _STATIC.glob("*.js") if path.name != _COMMON)


@pytest.mark.parametrize(("name", "pattern", "helper"), _RULES, ids=[rule[0] for rule in _RULES])
def test_display_values_go_through_common_formatters(name: str, pattern: re.Pattern[str], helper: str) -> None:
    found = [
        f"{path.name}:{number}: {line.strip()}"
        for path in _scripts()
        for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1)
        if pattern.search(line)
    ]
    assert not found, f"{name}の表示はcommon.jsの{helper}を通す:\n" + "\n".join(found)


@pytest.mark.parametrize(
    ("name", "line"),
    [
        ("日時", "time.textContent = date.toLocaleDateString();"),
        ("日時", "week.textContent = `${reset.slice(0, 10)} 0:00`;"),
        ("費用", 'new Intl.NumberFormat("ja-JP", {style: "currency", currency: "USD"})'),
        ("費用", "const value = `$${amount}`;"),
        ("リポジトリ", "cell.textContent = entry.target_repo || '—';"),
        ("リポジトリ", "repository.replaceChildren(...targets.map(target => new Option(target.label, target.path)));"),
        ("リポジトリ", 'const name = repo.split("/").at(-1);'),
    ],
)
def test_rules_detect_known_bypasses(name: str, line: str) -> None:
    """過去に画面ごとに組んでいた書き方を、各規則が検出できることを確かめる。  pyfltr: allow-comment"""
    pattern = next(rule[1] for rule in _RULES if rule[0] == name)
    assert pattern.search(line)


@pytest.mark.parametrize(
    "line",
    [
        "cell.textContent = repositoryName(identifier, entry.target_repo);",
        "byId('delete-target-repo').textContent = repositoryName(wiState.currentEntry.target_repo);",
        "byId('delete-target-repo').textContent = distinctRepositoryName(entry.target_repo_id, entry.target_repo);",
        "until: until.value ? new Date(until.value).toISOString() : null",
        "new Option(repositoryShortName(target.repo, target.short_name), target.path)",
        "new Option(distinctRepositoryLabel(names[index], target.repo, collisions), target.path)",
    ],
)
def test_rules_accept_common_formatter_calls(line: str) -> None:
    assert not any(rule[1].search(line) for rule in _RULES)
