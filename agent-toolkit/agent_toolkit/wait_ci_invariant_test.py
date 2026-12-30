from __future__ import annotations

import argparse
import json
import pathlib
import re
import shlex
from typing import Any, NoReturn
from unittest import mock

import pytest

from agent_toolkit import wait_ci
from agent_toolkit._atk import commit_ci
from scripts.verification_scan_rules import scan_files


class _ParsedExample(Exception):
    pass


def _documented_wait_ci_examples() -> list[str]:
    examples = [
        example
        for document in scan_files(__file__)
        for example in re.findall(
            r"atk run-script wait-ci -- [^`\n]+", re.sub(r"\\\n\s*", " ", document.read_text(encoding="utf-8"))
        )
    ]
    return [example for example in examples if "--help" not in example.split()]


def _parse_documented_example(example: str, tmp_path: pathlib.Path) -> argparse.Namespace:
    replacements = {
        "<owner/repo>": "owner/repository",
        "<公開先>": "gitlab.example.com/owner/repository",
        "<実行ID>": "42",
        "<destination-ref>": "refs/heads/main",
        "<source-ref>": "HEAD",
        "<40桁のSHA>": "a" * 40,
        "<実際にプッシュしたSHA>": "a" * 40,
    }
    tokens = []
    for token in shlex.split(example.removeprefix("atk run-script wait-ci --")):
        for placeholder, value in replacements.items():
            token = token.replace(placeholder, value)
        tokens.append(re.sub(r"<[^>]+>", lambda _: str(tmp_path / "placeholder.json"), token))
    captured: list[argparse.Namespace] = []

    def stop_after_checks(*_args: Any, **_kwargs: Any) -> NoReturn:
        raise _ParsedExample

    original = argparse.ArgumentParser.parse_args

    def parse_args(self: argparse.ArgumentParser, *args: Any, **kwargs: Any) -> argparse.Namespace:
        namespace = original(self, *args, **kwargs)
        captured.append(namespace)
        return namespace

    forge = tokens[tokens.index("--forge") + 1] if "--forge" in tokens else "github"
    repository = tokens[tokens.index("--repo") + 1] if "--repo" in tokens else "owner/repository"
    (tmp_path / "placeholder.json").write_text(
        json.dumps(
            {
                "version": 2,
                "forge": forge,
                "repository": repository,
                "ref": "refs/heads/main",
                "source_ref": tokens[tokens.index("--source-ref") + 1] if "--source-ref" in tokens else None,
                "sha": "a" * 40,
                "run_ids": [],
            }
        ),
        encoding="utf-8",
    )
    with (
        mock.patch.object(argparse.ArgumentParser, "parse_args", parse_args),
        mock.patch.object(wait_ci, "_wait_from_record", stop_after_checks),
        mock.patch.object(wait_ci, "matches_local_push_target", return_value=True),
        mock.patch.object(wait_ci, "resolve_sha", lambda *_args: "a" * 40),
        mock.patch.object(commit_ci, "run_list_fn", stop_after_checks),
        pytest.raises(_ParsedExample),
    ):
        wait_ci.main(tokens)
    return captured[0]


def test_documented_examples_are_accepted_by_parser(tmp_path: pathlib.Path) -> None:
    examples = _documented_wait_ci_examples()
    assert len(examples) >= 3, examples
    for example in examples:
        _parse_documented_example(example, tmp_path)


def test_documented_examples_cover_all_modes() -> None:
    modes: set[str] = set()

    def inspect_parser(parser: argparse.ArgumentParser, *_args: Any, **_kwargs: Any) -> NoReturn:
        for group in parser._mutually_exclusive_groups:
            for action in group._group_actions:
                modes.update(action.option_strings)
        raise _ParsedExample

    with mock.patch.object(argparse.ArgumentParser, "parse_args", inspect_parser), pytest.raises(_ParsedExample):
        wait_ci.main([])
    documented = {token for example in _documented_wait_ci_examples() for token in shlex.split(example)}
    assert modes
    assert not modes - documented, f"完全な実行例が無い起動形式: {modes - documented}"
