"""中断集合は`STAGES`から導出し、別に手書きしない。
続けると不確定な内容を配備する段だけを中断にするのは、後続の段が前提にする状態を壊さない失敗では、更新を止めてもユー
ザーの手作業が増えるだけだからである。 pyfltr: allow-comment(判断の理由)
"""

import dataclasses
import time
from collections.abc import Callable, Mapping
from typing import Literal

import update_dotfiles_runtime

Where = Literal["executor", "main", "inline", "bootstrap"]


@dataclasses.dataclass(frozen=True)
class Stage:
    name: str
    where: Where = "executor"
    abort: bool = False

    reason: str = ""
    timeout_sec: int | None = None
    retries: int = 0
    retry_wait_sec: float = 0.0
    platforms: tuple[str, ...] = ("linux", "win32")

    def __post_init__(self) -> None:
        if self.abort and not self.reason:
            raise ValueError(f"中断段{self.name}には理由が必要です")
        if self.retries and not self.abort:
            raise ValueError(f"続行段{self.name}は次回起動で再試行されるため、回復の再試行を持たせない")


_TIMEOUT_CHEZMOI_LIGHT = 300
# 導入済みのツールの更新は、post-applyがこの上限より前に見送る。
# 残る工程が回線の遅いWindows機でも終わるよう、2026-12-23の朝の実績（配布物の生成173秒、プラグインの導入216秒、ウォーム
# アップ最大161秒の計約550秒）に50%の余裕を加え、10秒単位で切り上げた。
# 別のWindows機の成功83回（2026-09〜11月、更新を含む）は最大492秒だった。 pyfltr: allow-comment(判断の理由)
_TIMEOUT_CHEZMOI_APPLY = 830
_TIMEOUT_PREPARE = 900
_RETRY_WAIT = 5.0

STAGES: tuple[Stage, ...] = (
    Stage("永続ログの開始", where="main"),
    Stage(
        "git timeout設定の検証",
        where="main",
        abort=True,
        reason="不正な待機上限のままGit更新へ進むと、更新が無期限に待つかすぐ打ち切られて内容が不確定になる",
    ),
    Stage(
        "更新ロックの取得",
        where="main",
        abort=True,
        reason="他のupdate-dotfilesと同時にpullとファイル操作を行うと競合して内容が不確定になる",
    ),
    Stage(
        "dotfiles自身のGit更新",
        abort=True,
        reason="ソースの状態が不確定なままchezmoiへ進むと不確定な内容を配備する",
    ),
    Stage("agent-toolkitの共有依存環境の準備", timeout_sec=_TIMEOUT_PREPARE),
    Stage("dotfilesプラグインのgit pull"),
    Stage(
        "chezmoi init (テンプレート再展開)",
        abort=True,
        reason="テンプレートの再展開に失敗した状態でapplyすると古い展開結果を配備する",
        timeout_sec=_TIMEOUT_CHEZMOI_LIGHT,
        retries=1,
        retry_wait_sec=_RETRY_WAIT,
    ),
    Stage("chezmoi status (apply予定のファイル)", timeout_sec=_TIMEOUT_CHEZMOI_LIGHT),
    Stage("chezmoi diff (上書き前の差分)", timeout_sec=_TIMEOUT_CHEZMOI_LIGHT),
    Stage(
        "chezmoi apply (post-apply実行)",
        abort=True,
        reason="配備が途中で止まった状態を成功として扱うと、以後の更新が不完全な環境を前提にする",
        timeout_sec=_TIMEOUT_CHEZMOI_APPLY,
        retries=1,
        retry_wait_sec=_RETRY_WAIT,
    ),
    Stage("更新失敗の起票", where="inline", timeout_sec=120),
    Stage(
        "uvの導入",
        where="bootstrap",
        abort=True,
        reason="uvが無いと更新本体を起動できない",
        timeout_sec=300,
        retries=1,
        retry_wait_sec=_RETRY_WAIT,
    ),
    Stage("uvの自己更新", where="bootstrap", timeout_sec=300),
    Stage("管理Pythonの更新", where="bootstrap", timeout_sec=900),
    Stage(
        "管理Pythonの導入",
        where="bootstrap",
        abort=True,
        reason="3.15が無いと更新本体を実行できない（既存の3.15がある場合は導入しない）",
        timeout_sec=900,
        retries=1,
        retry_wait_sec=_RETRY_WAIT,
    ),
)

ABORT_STAGES: frozenset[str] = frozenset(stage.name for stage in STAGES if stage.abort)

_BY_NAME: Mapping[str, Stage] = {stage.name: stage for stage in STAGES}

Runner = Callable[[Stage], int]


def stage(name: str) -> Stage:
    return _BY_NAME[name]


def run_stages(
    runners: Mapping[str, Runner],
    *,
    where: Where = "executor",
    fatal: tuple[type[BaseException], ...] = (),
    sleep: Callable[[float], None] = time.sleep,
) -> int:
    declared = [item for item in STAGES if item.where == where]
    expected = {item.name for item in declared}

    def unregistered(item: Stage) -> int:
        raise LookupError(f"段の処理が未登録です: {item.name}")

    for item in [*declared, *(Stage(name) for name in runners if name not in expected)]:
        code = _run_stage(item, runners.get(item.name, unregistered), fatal=fatal, sleep=sleep)
        if code != 0 and item.abort:
            return code
    return 0


def _run_stage(item: Stage, runner: Runner, *, fatal: tuple[type[BaseException], ...], sleep: Callable[[float], None]) -> int:
    update_dotfiles_runtime.current_stage_title = item.name
    update_dotfiles_runtime.last_stderr_tail = None
    attempts = item.retries + 1
    code = 0
    recorded = len(update_dotfiles_runtime.continued_failures)
    for attempt in range(attempts):
        update_dotfiles_runtime.last_step_timed_out = False
        try:
            code = runner(item)
        except fatal:
            raise
        except Exception as error:  # noqa: BLE001 -- 宣言にない失敗は止めず、記録して続行する境界。
            update_dotfiles_runtime.logger.exception("stage例外: %s", item.name)
            update_dotfiles_runtime.last_stderr_tail = update_dotfiles_runtime.sync_report.truncate_tail(
                f"{type(error).__name__}: {error}"
            )
            code = 1
        if code == 0:
            return 0
        if update_dotfiles_runtime.last_step_timed_out or attempt == attempts - 1:
            break
        update_dotfiles_runtime.logger.warning("stage失敗のため再試行: %s（%d/%d回目）", item.name, attempt + 1, item.retries)
        sleep(item.retry_wait_sec)
    if not item.abort and len(update_dotfiles_runtime.continued_failures) == recorded:
        update_dotfiles_runtime.continue_after_failure(
            item.name,
            "次回起動時に再試行します。繰り返し失敗する場合は update-dotfiles logs を確認してください。",
            update_dotfiles_runtime.last_stderr_tail,
        )
    return code


__all__ = ["ABORT_STAGES", "STAGES", "Stage", "run_stages", "stage"]
