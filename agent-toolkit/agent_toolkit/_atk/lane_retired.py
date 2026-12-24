"""なくした`atk lane`の操作を、起動済みの担当が古い手順のまま呼んだ時の案内。  pyfltr: allow-comment

`atk lane submit`を入れた更新より前に起動したレーンの担当だけのためにある。
その更新が全てのホストに入り、それより前に起動した担当が終わった後の更新で、このモジュールと呼び出しごと消す。
"""

from __future__ import annotations

from collections.abc import Sequence

from agent_toolkit._atk import outcome

_SUBMIT = "レーンの作業ツリーの中で`atk lane submit`を実行する（外からは`--lane <名前>`を足す）"
_NEXT = {
    "report": f"途中の報告は要らない。進めるのに判断が要る時は、続行できない区分と理由を返して終える。仕上がったら、{_SUBMIT}",
    "integrate": f"{_SUBMIT}。`--record`・`--target-worktree`・`--restart-review`は要らない。"
    "WIの扱いの指定と`--check-only`は同じ形で使える",
    "handoff": f"{_SUBMIT}。取り込む担当へ渡すかはコマンドが決める。未完のWIは指定しなくてよい",
    "recover": "`atk lane delete --suspend --lane <名前>`を実行する",
    "merge-release": "`atk run-script merge-release -- <同じ引数>`を実行する",
}


def rejected(argv: Sequence[str]) -> bool:
    """なくした操作なら、何も変えずに新しい操作を示す。  pyfltr: allow-comment"""
    if len(argv) < 2 or argv[0] != "lane" or argv[1] not in _NEXT:
        return False
    outcome.report_failure(f"`atk lane {argv[1]}`はなくなった。何も変えていない", next_action=_NEXT[argv[1]])
    return True
