# 接続の設定例

接続設定は、`atk serve`の「設定」→「接続・資格情報」でも保存できる。
従量課金の週予算は[利用枠画面から変更する](claude-code-settings.md#設定の共有)。

接続種別の準備は[接続の使い分け](claude-code-connections.md)を参照。

## 設定例

接続の使用順は役割ごとに固定されている。
委譲先と`orchestrate_model`は全モデル候補のサブスクリプション（Claude委譲先はAPIクレジット→サブスクリプション）を先に試し、どの候補も起動できない時だけ予算内の従量課金APIを使う。
Claudeのオーケストレーターは、従量課金を許可しても、サブスクリプションに余裕があればサブスクリプションを先に使う。
ClaudeとCodexそれぞれの接続順は[接続の使い分け](claude-code-connections.md)を参照する。

従量課金APIは、製品ごとの週次上限（Claudeは`claude_payg_weekly_budget_usd`、Codexは`codex_payg_weekly_budget_usd`）が`0`（既定）の間は使わない。
それぞれの上限は、その製品の今週の使用額だけと比べる。
複数の端末で同じ従量課金のアカウントを使う場合は、各端末で`claude_payg_account`・`codex_payg_account`に同じ名前を設定する。
`remote_hosts`に登録した同じ名前の端末の使用額を合計し、各端末の週次上限のうち最小の値と比べる。
利用枠の画面でも1行にまとめて示す。
週次上限の設定が端末で異なる場合は、画面とCLIに「設定不一致」と各端末の値を示す。
相手の端末に接続できない間は、その相手の端末から最後に取得できた使用額で合計し、画面とCLIに「確認不能」と最終取得時刻を示す。
今週一度も取得できていない相手の端末は合計から除き、その旨を示す。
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
