# 接続の設定例

利用環境ごとの具体的な`atk config`設定例を示す。
接続種別の仕組みと準備は[接続の使い分け](claude-code-connections.md)を参照（設定は`atk serve`の「設定」→「接続・資格情報」から、従量課金の週予算は[利用枠画面](claude-code-settings.md#設定の共有)からも変更できる）。

設定後の値は`atk config show`、利用枠の見込みと今週の従量課金使用額は`atk config usage`で確認する。

## 設定例

接続の使用順は役割ごとに固定されている（委譲先と`orchestrate_model`はサブスクリプション等を先に試し、起動できないときだけ予算内の従量課金APIを使う）。
従量課金APIは製品ごとの週次上限が`0`（既定）の間は使わない。
process-loopはオーケストレーターの自動選択でCodexを最後に試す。
例えば、`orchestrate_model`がClaude→Codex→agyなら、Claude→agy→Codexの順になる。

### サブスクリプションだけを使う環境

既定のままでよい。
明示的に戻す場合は、Codexのprovider IDを空にし、従量課金予算を`0`にする。

```bash
atk config set codex_credits_provider ''
atk config set codex_payg_provider ''
atk config set claude_payg_weekly_budget_usd 0
atk config set codex_payg_weekly_budget_usd 0
```

### サブスクリプションとAPIクレジットを使う環境（私用環境など）

Claudeの`claude_credits_env`やCodexの`codex_credits_provider`を設定し、従量課金予算は`0`のままにする。

```bash
atk config set codex_credits_provider my-credits
atk config set codex_payg_provider ''
atk config set claude_payg_weekly_budget_usd 0
atk config set codex_payg_weekly_budget_usd 0
```

### 週次上限付きで従量課金APIも使う環境（仕事環境など）

従量課金の接続設定と製品ごとの週次予算（USD）を設定する。
次はCodexだけに従量課金（週20 USD上限）を許し、Code Modeを無効にする例である（反映条件は[Code Mode](claude-code-settings.md#code-mode)）。

```bash
atk config set codex_payg_provider my-payg
atk config set claude_payg_weekly_budget_usd 0
atk config set codex_payg_weekly_budget_usd 20
atk config set claude_code_mode false
```

### 従量課金APIに週次上限を設けない場合

対象製品の週次上限に`unlimited`を指定する。

```bash
atk config set codex_payg_weekly_budget_usd unlimited
```

## 複数端末で同じ従量課金アカウントを合算する

複数の端末で同じ従量課金アカウントを使う場合は、各端末で`claude_payg_account`・`codex_payg_account`に同じ名前を設定する。
`remote_hosts`に登録した同名端末の今週の使用額を合算し、各端末の週次上限のうち最小の値と比較して利用枠画面にも1行で表示する。

- 週次上限が異なる端末がある場合: 画面とCLIに「設定不一致」と各端末の値を表示する
- 相手端末へ接続できない場合: 最後に取得できた使用額で合算し「確認不能」と最終取得時刻を表示する（今週未取得の相手端末は合算から除き、その旨を表示）
