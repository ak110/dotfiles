import pathlib

import check_update_dotfiles_diagnostics as diagnostics
import pytest


@pytest.mark.parametrize(
    "case",
    [
        "logged",
        "no-step",
        "wrong-step",
        "wrong-step-id",
        "wrong-step-total",
        "split-stage",
        "split-run",
        "no-original",
        "wrong-run",
        "late",
        "outside",
        "mixed-outside",
        "wrong-detail",
        "unknown",
        "error",
        "other-summary",
        "duplicate",
        "non-windows",
        "separate-file",
        "stale",
    ],
)
def test_windows_path_warning_summary_requires_matching_evidence(tmp_path: pathlib.Path, case: str) -> None:
    step = "ユーザー PATH 整理 (Windows)"
    warning = (
        "PATH 整理: ユーザー PATH に存在しないエントリーを検出: %USERPROFILE%\\.dotnet\\tools "
        f"(展開: {tmp_path / '.dotnet' / 'tools' if case != 'outside' else tmp_path.with_name('outside') / 'tools'})。"
        "再導入の予定が無ければWindowsの「環境変数」でユーザーのPathからこのエントリーを削除する"
    )
    body = f"警告が出た工程: {step}。各工程の警告にある原因を解消し、`update-dotfiles`を再実行する"
    summary = f"run=check WARNING {body}"
    records = ["run=check INFO post-apply開始"]
    if case != "no-step":
        label = step if case != "wrong-step" else "別の工程"
        start_id = "44/45" if case == "wrong-step-id" else "45/44" if case == "wrong-step-total" else "45/45"
        start_run = "previous" if case == "split-run" else "check"
        records.append(f"run={start_run} INFO [{start_id}] {label}")
        if case == "split-stage":
            records.append("run=check INFO 別の出力")
        records.append(f"run=check INFO [45/45] {label} (0.0秒)")
    if case not in {"no-original", "late", "separate-file"}:
        run = "previous" if case == "wrong-run" else "check"
        detail = warning if case != "wrong-detail" else f"{warning} 異なる案内"
        records.append(f"run={run} WARNING     {detail}")
    if case == "mixed-outside":
        outside = warning.replace(str(tmp_path), str(tmp_path.with_name("outside")))
        records.append(f"run=check WARNING     {outside}")
    if case in {"unknown", "error"}:
        level = "WARNING" if case == "unknown" else "ERROR"
        records.append(f"run=check {level} 未知の異常")
    records.append("run=check INFO 完了: 更新 10 件 / スキップ 35 件 / 失敗 0 件")
    if case == "stale":
        records += ["run=check INFO post-apply終了: exit=0", "run=check INFO post-apply開始"]
    records.append(summary if case != "other-summary" else summary.replace(step, f"{step}、別の工程"))
    if case == "late":
        records.append(f"run=check WARNING     {warning}")
    if case == "duplicate":
        records.append(summary)
    if case == "separate-file":
        (tmp_path / "update-dotfiles.log.1").write_text(
            f"2026-12-16 13:15:04,000 run=check WARNING {warning}\n", encoding="utf-8"
        )
    records.append("run=check INFO post-apply終了: exit=0")
    (tmp_path / "update-dotfiles.log").write_text(
        "".join(f"2026-12-16 13:15:05,000 {line}\n" for line in records), encoding="utf-8"
    )
    platform_name = "linux" if case == "non-windows" else "windows"
    if case == "logged":
        diagnostics.verify_update_logs(tmp_path, platform_name=platform_name)
    else:
        with pytest.raises(diagnostics.UpgradeCheckError, match="警告以上を記録"):
            diagnostics.verify_update_logs(tmp_path, platform_name=platform_name)
