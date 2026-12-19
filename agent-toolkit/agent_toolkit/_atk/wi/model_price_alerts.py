"""単価表に無いモデルを、`atk serve`の推定費用の保存結果から見つけてAWIにする。

セッション画面の「単価不明」と同じ算出の結果を読み、
単価表（`model_pricing.MODEL_PRICES`）への追加漏れを人が画面で見つける前に処理へ回す。
単価表を直せる環境だけで起票するため、dotfilesの登録が`edit=allow`のときに限る。  pyfltr: allow-comment
"""

from __future__ import annotations

import collections
import dataclasses
import datetime
import json
import pathlib

from agent_toolkit._atk import config_repositories, config_settings
from agent_toolkit._atk.wi import add as _add
from agent_toolkit._atk.wi import alerts as _alerts
from agent_toolkit._common import model_pricing, state_paths

DOTFILES_REPO = "github.com/ak110/dotfiles"
KEY_PREFIX = "model-price:"
UNNAMED_KEY = "model-price-unnamed"
"""モデル名を読めない応答のキー。

空の名前を接頭辞に続けると、frontmatterの値がコロンで終わり読み違えやすいため別にする。  pyfltr: allow-comment
"""


def alert_key(name: str) -> str:
    return f"{KEY_PREFIX}{name}" if name else UNNAMED_KEY


@dataclasses.dataclass(frozen=True)
class ModelPriceResult:
    submitted: int
    skipped: str | None = None


def session_costs_path() -> pathlib.Path:
    return state_paths.state_dir() / "serve" / "session-costs.json"


def unknown_models(path: pathlib.Path) -> dict[str, int] | None:
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except OSError, ValueError:
        return None
    if not isinstance(payload, dict) or payload.get("price_table") != model_pricing.PRICE_TABLE_ID:
        return None
    families = payload.get("families")
    if not isinstance(families, dict):
        return None
    counts: collections.Counter[str] = collections.Counter()
    for family in families.values():
        cost = family.get("cost") if isinstance(family, dict) else None
        models = cost.get("unknown_models") if isinstance(cost, dict) else None
        if not isinstance(models, dict):
            continue
        for name, count in models.items():
            if isinstance(name, str) and isinstance(count, int):
                counts[name] += count
    return {name: count for name, count in sorted(counts.items()) if model_pricing.response_price(name, {}) is None}


def _alert(name: str, count: int) -> _alerts.Alert:
    label = f"`{name}`" if name else "名前を読めないモデル"
    subject = f"モデル{label}" if name else label
    body = (
        f"`atk serve`の推定費用の算出で、{subject}の応答{count}件が単価表に無く、"
        "セッション画面で推定費用が「単価不明」になっている。\n\n"
        "- 単価表: `agent-toolkit/agent_toolkit/_common/model_pricing.py`の`MODEL_PRICES`と`PRICE_DATE`\n"
        f"- 単価の出所: {model_pricing.OPENAI_SOURCE} 、{model_pricing.CLAUDE_SOURCE}\n"
        "- 単価はAPIの標準単価で数え、サブスクリプションの割安分は反映しない。"
    )
    completion = (
        f"{subject}の応答が、セッション画面の推定費用で単価不明として数えられない。"
        "公式の価格ページで単価を確かめて単価表へ加えるか、記録からモデル名を読む処理を直すか、"
        "費用の対象でない応答なら算出から除く。単価を加えたら`PRICE_DATE`を価格ページを確かめた日にする。"
    )
    return _alerts.Alert(
        keys=(alert_key(name),),
        title=f"単価表に無い{subject}の推定費用を出す",
        body=body,
        completion=completion,
    )


def check_and_submit(
    private_notes: pathlib.Path,
    *,
    now: datetime.datetime,
    settings: config_repositories.Repositories | None = None,
    path: pathlib.Path | None = None,
) -> ModelPriceResult:
    repositories = config_settings.repository_settings(check_paths=False) if settings is None else settings
    registration = repositories.get(DOTFILES_REPO)
    if registration is None or registration.get("edit") != "allow":
        return ModelPriceResult(0, f"{DOTFILES_REPO}の登録がedit=allowでない")
    models = unknown_models(session_costs_path() if path is None else path)
    if models is None:
        return ModelPriceResult(0, "現行の単価表で算出した推定費用の保存結果が無い")
    existing = _alerts.existing_alert_keys(private_notes, DOTFILES_REPO)
    alerts = [_alert(name, count) for name, count in models.items() if alert_key(name) not in existing]
    if not alerts:
        return ModelPriceResult(0)
    branches = config_repositories.branch_settings(registration)
    branch = None if branches is None else branches.default_branch
    generated = _add.add_entries(
        private_notes,
        messages=[_alerts.build_alert_message(DOTFILES_REPO, alert, branch) for alert in alerts],
        target_repo=DOTFILES_REPO,
        source="alert-monitor",
        now=now,
    )
    return ModelPriceResult(len(generated))
