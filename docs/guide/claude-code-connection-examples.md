# 接続の設定例

利用環境ごとの具体的な`atk config`設定例を示す。
接続種別の仕組みと準備は[接続の使い分け](claude-code-connections.md)を参照（設定は`atk serve`の「設定」→「接続・資格情報」から、従量課金の週予算は[設定画面の「利用枠」](claude-code-settings.md#設定の共有)からも変更できる）。

接続の登録は`atk config show`、工程別の候補と出所は`atk config usage`で確認する。
利用枠の見込みと今週の従量課金使用額は`atk config usage`か利用枠画面で確認する。

## 設定例

以下はGeminiの特典用と従量課金用のキーがどちらも未登録の端末を想定する。
登録済みのキーの利用は、ClaudeやCodexの設定を変えても止まらない（[Geminiの利用をやめる方法](claude-code-models.md#agyでgemini-apiを使う)）。

委譲先は既定ではクレジットやサブスクリプションを先に試す。
期間配分が工程の第一候補に従量課金を選ぶと、他の枠が残っていても許可した製品の週予算内で従量課金を使うことがある。
従量課金APIを使わない製品は週予算を`0`（既定）にする。
process-loopはオーケストレーターの自動選択でCodexを最後に試す。
例えば、`orchestrate_model`がClaude→Codex→agyなら、Claude→agy→Codexの順になる。

従量課金アカウント名のある端末で次の例の週予算を保存すると、同じprivate-notesを使う同じ名前の全端末の値が変わる。
その端末だけを変える時は、先に`atk config set claude_payg_account ''`（Codexは`codex_payg_account`）で名前を外す。

### サブスクリプションだけを使う環境

対象アカウントにログインし、クレジットの接続は解除する。
従量課金予算も`0`にする。

```bash
atk config set claude_credits_env ''
atk config set codex_credits_provider ''
atk config set codex_payg_provider ''
atk config set claude_payg_weekly_budget_usd 0
atk config set codex_payg_weekly_budget_usd 0
```

### サブスクリプションとAPIクレジットを使う環境（私用環境など）

Claudeは`claude_credits_env`、Codexは`codex_credits_provider`を登録し、従量課金予算は`0`にする。
クレジットを使うために別の許可を設定する必要はない。
次の例ではCodexの接続だけを登録し、週予算は両製品とも0にする。
Claudeの専用接続は別に登録する。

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

複数の端末で同じ従量課金アカウントを使う場合は、各端末で製品ごとの設定（`claude_payg_account`・`codex_payg_account`・`gemini_payg_account`）に同じ名前を設定する。
`remote_hosts`に登録した同名端末の今週の使用額を合算し、アカウントの週次上限と比べる（利用枠画面にも1行で表示する）。

- 週次上限: 同じ名前の端末は1つの値を共有する。
  どれか1台の`atk config set`か設定画面で保存すると、同じprivate-notesを使う全端末の値が変わる（別の端末へは、次のprivate-notesの同期で届く）
- 名前を付ける前に端末ごとの週次上限を保存していた場合: アカウントの値を保存するまで、各端末の値のうち最小の値で判定する
- 対応前の版の端末や、別のprivate-notesを使う端末がある場合: その端末の予算は自分の値のままで、アカウントの値を変えても変わらない。
  どの端末も、その値とアカウントの値の小さい方で判定する
- 一時指定か環境変数で上書きした端末がある場合: どの端末も、上書きした値とアカウントの値の小さい方で判定する
- 相手端末へ接続できない場合: 最後に取得できた使用額で合算し「確認不能」と最終取得時刻を表示する（今週未取得の相手端末は合算から除き、その旨を表示）
