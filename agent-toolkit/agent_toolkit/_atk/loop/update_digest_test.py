from __future__ import annotations

import pytest

from agent_toolkit._atk.loop.update_digest import digest

_KEPT = "稼働中の参照があるため回収候補を保持: PID 101が稼働中、PID 102が稼働中。対応不要です。"
_WARNING = "WARNING claude-statusline: 対応するCI成果物が見つからない（9be7114c27cfb7cd）"


def _output(
    turn: int, *lines: str, failed: int = 0, mise: float = 2.0, seconds: int = 30, change: str = "", stage_exit: int = 0
) -> str:
    prefix = f"2026-12-25 1{turn}:00:01,234 run=17981{turn}-99{turn}"
    logged = [
        f"INFO git merge --ff-only 4486e32491{turn}: exit=0 stdout:",
        *([] if not change else ["INFO chezmoi diffの出力:"]),
        f"INFO [1/2] mise 管理ツールの更新 ({mise}秒)",
        *(line if line.startswith(("WARNING", "ERROR")) else f"INFO     {line}" for line in lines),
        f"INFO 完了: 更新 1{turn} 件 / スキップ 37 件 / 失敗 {failed} 件",
        f"INFO stage終了: 5/5 chezmoi apply (post-apply実行) exit={stage_exit} duration={mise + 20:.3f}",
    ]
    changed = f" docs/変更{turn}{change}.md | 7 +-\n create mode 100644 docs/新設{change}.py"
    git = f"Updating 0f2631f8f{turn}..4486e3249{turn}\nFast-forward\n{changed}"
    body = [f"{prefix} {line}" for line in logged]
    body[0] += f"\n{git}\n\nstderr:\n"
    if change:
        body[1] += f"\ndiff --git a/x b/x\n+ERROR {change}\n"
    return (
        f"2026-12-25 1{turn}:00 所要{seconds}秒、終了0、バージョンの照合match、候補4486e32491{turn}\n\n## 標準出力\n{git}\n"
        f"=== [3/4] chezmoi status (apply予定のファイル) ===\n M .claude/{change or 'x'}.md\n=== [4/4] chezmoi apply ===\n"
        f"  prune: 整理を保留しました\n\n## 保存ログ（今回の更新だけ）\n" + "\n".join(body) + "\n"
    )


def _sections(text: str) -> list[str]:
    return text.split("## ")[1:]


def test_a_normal_run_shows_no_new_lines_and_drops_the_applied_changes() -> None:
    more = _KEPT.replace("PID 102が稼働中", "PID 102が稼働中、PID 103が稼働中")
    ended, fresh, continuing, timing = _sections(digest(_output(3, more, change="取り込んだ変更"), [_output(2, _KEPT)]))
    assert "終了0" in ended and "完了: 更新 13 件 / スキップ 37 件 / 失敗 0 件" in ended
    assert fresh.endswith("なかった行\n\nなし\n\n"), "時刻・識別子・数字・列挙の数だけの違いと、変更の中身は載せない"
    assert continuing.endswith("なし\n\n")
    assert "- mise 管理ツールの更新: 2.0 | 2.0\n" in timing


def test_an_abnormal_run_shows_what_changed() -> None:
    current = _output(4, _WARNING, "ERROR 失敗したステップ: X", "再試行", failed=1, mise=213.4, seconds=240, stage_exit=1)
    ended, fresh, continuing, timing = _sections(digest(current, [_output(3, _WARNING), _output(2, mise=11.9)]))
    assert "失敗 1 件" in ended
    assert "- ERROR 失敗したステップ: X\n" in fresh and "- 再試行\n" in fresh and "exit=1" in fresh
    assert "claude-statusline" not in fresh and "claude-statusline" in continuing and "失敗したステップ" not in continuing
    assert "- 全体: 240 | 30 30\n" in timing and "- mise 管理ツールの更新: 213.4 | 2.0 11.9\n" in timing


def test_a_warning_is_new_only_when_no_kept_run_had_it() -> None:
    _, fresh, continuing, _ = _sections(digest(_output(4, _WARNING), [_output(3), _output(2)]))
    assert "claude-statusline" in fresh and "claude-statusline" not in continuing
    _, fresh, continuing, _ = _sections(digest(_output(4, _WARNING, _WARNING), [_output(3), _output(2, _WARNING)]))
    assert "claude-statusline" not in fresh and "（同じ形が2行）" in continuing


@pytest.mark.parametrize("failed", [0, 2])
def test_the_failure_count_is_always_shown(failed: int) -> None:
    ended = _sections(digest(_output(3, failed=failed), [_output(2, failed=failed)]))[0]
    assert f"失敗 {failed} 件" in ended


def test_the_first_run_shows_the_output_without_the_applied_changes() -> None:
    text = digest(_output(1, _KEPT, change="取り込んだ変更"), [])
    assert "比べる前の回がない" in text and _KEPT in text and "取り込んだ変更" not in text and "docs/" not in text


def test_a_run_without_the_saved_log_says_the_result_is_missing() -> None:
    text = digest("2026-12-25 14:00 所要3秒、終了1、バージョンの照合error、候補\n\n## 標準エラー\n起動できない\n", [_output(3)])
    assert "「完了:」の行がない" in text and "- 起動できない\n" in text and "- mise 管理ツールの更新: - | 2.0\n" in text
