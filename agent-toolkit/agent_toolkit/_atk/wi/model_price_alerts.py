"""単価表に無いモデルを、`atk serve`の推定費用の保存結果から見つけて1件のAWIにまとめる。

推定費用が「単価不明」のモデルと、公開の単価データで補っているモデルを、単価表
（`model_pricing.MODEL_PRICES`）へ足すための作業にする。従量課金の予算の判定は単価表だけを使うため、
画面で費用が出ていても、表への追加は要る。
単価表を直せる環境だけで起票するため、dotfilesの登録が`edit=allow`のときに限る。  pyfltr: allow-comment
"""

from __future__ import annotations

import collections
import dataclasses
import datetime
import json
import pathlib

from agent_toolkit._atk import config_repositories, config_settings, public_model_prices
from agent_toolkit._atk.wi import add as _add
from agent_toolkit._atk.wi import alerts as _alerts
from agent_toolkit._atk.wi import entries as _entries
from agent_toolkit._atk.wi import frontmatter as _frontmatter
from agent_toolkit._atk.wi import user_comment as _user_comment
from agent_toolkit._atk.wi.constants import WI_STATE_HOLD, WI_STATE_INBOX, WI_TYPE_AWI
from agent_toolkit._atk.wi.formatters import parse_alert_keys
from agent_toolkit._atk.wi.mutations import entry_edit as _entry_edit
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
    """作ったAWIの件数（0か1）。  pyfltr: allow-comment"""
    appended: str | None = None
    """モデルを足した、着手前のAWIのファイル名。  pyfltr: allow-comment"""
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


def _missing_models(path: pathlib.Path) -> tuple[dict[str, int], public_model_prices.Prices] | None:
    """単価表に無いモデルを、推論強度の違いをまとめた名前ごとの単価不明の応答の件数と、補っている公開の単価で返す。

    公開の単価で補えたモデルの件数は0とする。
    pyfltr: allow-comment
    """
    unknown = unknown_models(path)
    if unknown is None:
        return None
    prices = public_model_prices.load(path.with_name(public_model_prices.FILENAME))
    counts: collections.Counter[str] = collections.Counter()
    for name in prices.models:
        if model_pricing.priced_name(name, model_pricing.MODEL_PRICES) is None:
            counts[name] = 0
    for name, count in unknown.items():
        counts[model_pricing.priced_name(name, prices.models) or list(model_pricing.name_candidates(name))[-1]] += count
    return dict(sorted(counts.items())), prices


def _rates(rates: tuple[float, float, float, float]) -> str:
    return "・".join(
        f"{label}{rate:g}" for label, rate in zip(("入力", "キャッシュ書込", "キャッシュ読取", "出力"), rates, strict=True)
    )


def _model_line(name: str, count: int, price: model_pricing.ModelPrice | None) -> str:
    label = f"`{name}`" if name else "名前を読めないモデル"
    unknown = f"（単価不明の応答{count}件）" if count else ""
    if price is None:
        reason = (
            "公開のデータから単価を読めない"
            if name
            else "記録からモデル名を読む処理を直すか、費用の対象でない応答なら算出から除く"
        )
        return f"- {label}{unknown}: {reason}"
    parts = [_rates(price.rates)]
    if price.short_write_rate is not None:
        parts.append(f"5分のキャッシュ書込{price.short_write_rate:g}")
    if price.long_after is not None and price.long_rates is not None:
        parts.append(f"入力が{price.long_after}トークンを超える応答は{_rates(price.long_rates)}")
    return f"- {label}{unknown}: " + "、".join(parts)


def _model_lines(models: dict[str, int], prices: public_model_prices.Prices) -> str:
    return "\n".join(_model_line(name, count, prices.models.get(name)) for name, count in models.items())


def _alert(models: dict[str, int], prices: public_model_prices.Prices) -> _alerts.Alert:
    body = (
        "次のモデルが単価表に無い。公開のデータから読めた単価（USD/100万トークン）を添える。\n\n"
        f"{_model_lines(models, prices)}\n\n"
        "- 単価表: `agent-toolkit/agent_toolkit/_common/model_pricing.py`の`MODEL_PRICES`と`PRICE_DATE`\n"
        f"- 公式の価格ページ: {model_pricing.OPENAI_SOURCE} 、{model_pricing.CLAUDE_SOURCE} 、{model_pricing.GEMINI_SOURCE}\n"
        f"- 公開のデータ: {public_model_prices.SOURCE}\n"
        "- 単価はAPIの標準単価で数え、サブスクリプションの割安分は反映しない。\n"
        "- 公開のデータの単価は、画面の推定費用だけに使う。従量課金の予算の判定は単価表だけを使うため、表に足すまで、"
        "Geminiのモデルは従量課金で起動できない。"
    )
    completion = (
        "本文に挙げたモデル（追記の分を含む）の単価を公式の価格ページで確かめ、単価表へ写す。"
        "`PRICE_DATE`を価格ページを確かめた日にする。"
        "名前を読めないモデルは、記録からモデル名を読む処理を直すか、費用の対象でない応答なら算出から除く。"
    )
    return _alerts.Alert(
        keys=tuple(alert_key(name) for name in models), title="単価表に無いモデルの単価を足す", body=body, completion=completion
    )


def _append_to_waiting(private_notes: pathlib.Path, models: dict[str, int], prices: public_model_prices.Prices) -> str | None:
    """着手前の同じ用件のAWIがあれば、モデルを足してファイル名を返す。

    着手済みのAWIへは足さない。担当が本文を読んだ後に足すと、処理されないまま登録済みとして扱われるため。
    pyfltr: allow-comment
    """
    for path, _, text, _, _ in _entries.iter_entries(
        private_notes, (WI_STATE_INBOX, WI_STATE_HOLD), DOTFILES_REPO, WI_TYPE_AWI
    ):
        keys = parse_alert_keys(text)
        if not any(key == UNNAMED_KEY or key.startswith(KEY_PREFIX) for key in keys):
            continue
        snapshot = path.read_bytes()
        parsed = _frontmatter.parse_frontmatter(_frontmatter.decode_entry_text(snapshot))
        assert parsed is not None
        metadata = {**parsed[0], "alert_keys": ",".join([*keys, *map(alert_key, models)])}
        before, comment = _user_comment.split_before_user_comment(_frontmatter.serialize_frontmatter(metadata, parsed[1]))
        content = f"{before.rstrip()}\n\n## 追記: 単価表に無いモデル\n\n{_model_lines(models, prices)}\n"
        _entry_edit.append_entry_content(
            private_notes,
            state=_entries.entry_state_of(path),
            filename=path.name,
            content=(f"{content}\n{comment}" if comment else content).encode(),
            target_repo=DOTFILES_REPO,
            expected_content=snapshot,
        )
        return path.name
    return None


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
        return ModelPriceResult(0, skipped=f"{DOTFILES_REPO}の登録がedit=allowでない")
    missing = _missing_models(session_costs_path() if path is None else path)
    if missing is None:
        return ModelPriceResult(0, skipped="現行の単価表で算出した推定費用の保存結果が無い")
    existing = _alerts.existing_alert_keys(private_notes, DOTFILES_REPO)
    models = {name: count for name, count in missing[0].items() if alert_key(name) not in existing}
    if not models:
        return ModelPriceResult(0)
    if (appended := _append_to_waiting(private_notes, models, missing[1])) is not None:
        return ModelPriceResult(0, appended=appended)
    branches = config_repositories.branch_settings(registration)
    branch = None if branches is None else branches.default_branch
    generated = _add.add_entries(
        private_notes,
        messages=[_alerts.build_alert_message(DOTFILES_REPO, _alert(models, missing[1]), branch)],
        target_repo=DOTFILES_REPO,
        source="alert-monitor",
        now=now,
    )
    return ModelPriceResult(len(generated))
