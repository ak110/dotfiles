# 接続の設定例

接続設定は、`atk serve`の「設定」→「接続・資格情報」でも保存できる。
従量課金の週予算は[利用枠画面から変更する](claude-code-settings.md#設定の共有)。

接続種別の準備は[接続の使い分け](claude-code-connections.md)を参照。

## 設定例

接続の使用順は役割ごとに固定されている。
委譲先と`orchestrate_model`は全モデル候補のサブスクリプション（Claude委譲先はAPIクレジット→サブスクリプション）を先に試し、どの候補も起動できない時だけ予算内の従量課金APIを使う。
`cli_model`（`atk wi process-loop`の統括CLI）は、従量課金の週次予算が`unlimited`か残額が半分以上の間は最初から従量課金APIを使い、残額が半分を下回るとサブスクリプションを優先する（週次枠が90%以上にひっ迫した時は予算内の従量課金APIを先頭にする）。

従量課金APIは、製品ごとの週次上限（Claudeは`claude_payg_weekly_budget_usd`、Codexは`codex_payg_weekly_budget_usd`）が`0`（既定）の間は使わない。
それぞれの上限は、その製品の今週の使用額だけと比べる。
仕事環境などでClaude CodeのCode Modeを無効にしたい場合は`claude_code_mode`を`false`にする。
反映される起動は[Code Mode](claude-code-settings.md#code-mode)を参照。

サブスクリプションだけを使う環境では、既定のままでよい。
Codexのprovider IDを空にし、従量課金予算を`0`にする。

```bash
atk config set codex_payg_provider ''
atk config set claude_payg_weekly_budget_usd 0
atk config set codex_payg_weekly_budget_usd 0
```

サブスクリプションとAPIクレジットを使う環境（私用環境など）では、Claudeの`claude_credits_env`を設定する。
Codexはクレジットの接続を使わない。

```bash
atk config set codex_payg_provider ''
atk config set claude_payg_weekly_budget_usd 0
atk config set codex_payg_weekly_budget_usd 0
```

サブスクリプション・APIクレジットに加えて週次上限付きで従量課金APIを使う環境（仕事環境など）では、従量課金の接続設定と製品ごとの週次予算（USD）を設定する。
次の例はCodexだけに従量課金を許す。

```bash
atk config set codex_payg_provider my-payg
atk config set claude_payg_weekly_budget_usd 0
atk config set codex_payg_weekly_budget_usd 20
atk config set claude_code_mode false
```

従量課金APIに週次上限を設けない場合は、その製品の週次上限に`unlimited`を設定する。

```bash
atk config set codex_payg_weekly_budget_usd unlimited
```

設定した値は`atk config show`、利用枠の見込みと今週の従量課金使用額は`atk config usage`で確かめる。
