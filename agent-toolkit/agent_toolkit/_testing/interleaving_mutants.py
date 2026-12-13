"""網羅検査へ既知の誤り（変異）を適用し、検査が今も誤りを検出できるかを確かめるための共通の部品。

各網羅検査は、専用の環境変数で選んだ変異を、探索の前に実装の関数や属性へ差し替える。
差し替え先が改名・削除されていれば差し替えの時点で`MissingTarget`を送出し、変異が黙って無効にならないようにする。
変異を当てた検査の実行と判定は`scripts/run_interleaving_mutants.py`が行い、`APPLIED`の行で適用を確かめる。

pyfltr: allow-comment
"""

from __future__ import annotations

import os
from collections.abc import Callable, Collection
from typing import Any

import pytest

APPLIED = "網羅検査の変異を適用"
"""変異を適用したときに標準出力へ出す行の接頭辞。`scripts/run_interleaving_mutants.py`が照合する。  pyfltr: allow-comment"""

_announced: set[str] = set()


class MissingTarget(RuntimeError):
    """変異の差し替え先の関数・属性が見つからない。検査の追従が要る。  pyfltr: allow-comment"""


def selected(variable: str, names: Collection[str]) -> str:
    """環境変数`variable`で選んだ変異の名前を返す。未設定なら空文字列、未定義の名前なら`ValueError`。  pyfltr: allow-comment"""
    name = os.environ.get(variable, "")
    if name and name not in names:
        raise ValueError(f"{variable}={name}は定義されていない変異である。定義済み: {', '.join(sorted(names))}")
    return name


def announce(mutant: str) -> None:
    """変異を適用したことを1回だけ標準出力へ出す。  pyfltr: allow-comment"""
    if mutant not in _announced:
        _announced.add(mutant)
        print(f"{APPLIED}: {mutant}", flush=True)


def require(owner: Any, attributes: Collection[str], mutant: str) -> None:
    """誤った版が使う`owner`の属性を差し替えの前に確かめる。  pyfltr: allow-comment"""
    for attribute in attributes:
        _get(owner, attribute, mutant)


def _get(owner: Any, attribute: str, mutant: str) -> Any:
    try:
        return getattr(owner, attribute)
    except AttributeError as error:
        name = getattr(owner, "__name__", type(owner).__name__)
        raise MissingTarget(
            f"変異{mutant}の差し替え先{name}.{attribute}が見つからない。"
            "改名・削除に合わせて検査の変異と各スキルの「検査が働く証拠」を直す"
        ) from error


def replace(monkeypatch: pytest.MonkeyPatch, owner: Any, attribute: str, mutant: str, make: Callable[[Any], Any]) -> None:
    """`owner.attribute`を、元の値を受け取る`make`が返す誤った版へ差し替える。  pyfltr: allow-comment"""
    original = _get(owner, attribute, mutant)
    monkeypatch.setattr(owner, attribute, make(original))
    announce(mutant)
