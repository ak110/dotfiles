---
mode: delegate
model_type: review_fast
required_inputs: []
writes_worktree: false
skills: []
---

# 期間配分の見直し

週の利用枠の使い残しと手動枠の枯渇を防ぐため、許可された枠の中で候補の順と上限での続け方を決め、期間配分を更新する（ユーザー設定変更や作業ツリー書込は行わない）。

## 配分の基準

まず`agent-toolkit:usage-planning/SKILL.md`で利用枠と支払いの条件を確かめる。

- `materials`の`user_instructions`に利用枠や支払いの使い方の指示があれば、許可された範囲で、以下の基準より優先し、`reason`に指示のIDを書く。
  従量課金を控える指示では、`payg`の候補を、ほかの製品のサブスクリプションの候補より後ろへ並べ、`limits`の`continue_with`を`candidate`にする。
- Claudeの従量課金の週予算がある場所では、サブスクリプションの週次枠を残さず先に使い切り、ペースの配分は従量課金の週予算に対して行う。
- ない場所では、Claudeの枠を対話・オーケストレーター・難しい実装や手直しに残し、それ以外の工程ではClaudeの候補を後ろへ並べる。
  ただし`chores`と`chores_fast`のSonnetとHaikuは後ろへ回さず、`chores`の先頭にSonnetを置く。
- agyはモデルの系統ごとに判断し、Gemini Modelsは週と短時間の利用枠ごとに、次の更新までに日本語の執筆で使う見込みの分だけを残す。
  更新が近く、執筆の予定が少なければ、残す量を減らす。
  通常の委譲で執筆以外に使う候補は別の系統を先に並べ、余る分はオーケストレーターが調査や反証に使う。
  Gemini Heliumは、その工程の既定にあり、使えて、執筆の分を残しても余裕があるときだけ、ほかの用途にも少量使ってよい。
- 工程の`candidates`は、その工程の既定のモデル系列（配布版の`agent_toolkit/_atk/config_keys.py`の`MODEL_DEFAULTS`）から選ぶ。
  系列の比べ方は`config_resolution.py`の`model_family`が決め、agyはモデル名の一致で選ぶ。
  一覧にあるだけのモデルは配分できない。
- `execute`の`claude:sonnet[1m]`は、オーケストレーターが対象のレーンを選んで名指しする候補なので、判断の`candidates`には入れない（省いた既定の系列は末尾へ補われる）。
- Claude・Codex・Geminiのどれも、クレジットをサブスクリプションの枠より先に使い、使い切ると同じ候補のまま枠へ移る。
  この順は固定なので判断に含めない。
  `payment`の`subscription`はクレジットと枠の両方を指し、選ぶのは`payg`を先に使うかだけである。
- 一時的に枠を使い切った候補は、回復後に使えるよう末尾へ回す（クレジットの残るGemini系のagyの候補を除く）。
  期間配分で省いた既定の系列も、許可内で使えるものは起動時に末尾へ補われる。

## 手順

1. `atk config allocation claim --save-claim`で、材料（`materials`）と提出用（`submission`）のファイルを作る。
   材料の欄の意味は`materials`の`field_notes`、判断の欄の意味は`decision_schema`にある。
   候補にできる接続が1つも残らないか、判断に要る観測（`codex_global_resets`は含まない）が欠けている時は、両ファイルを消して`続行できない区分: inaccessible_input`と`続行できない理由: <欠落項目>`を返す。
2. `submission`の`decision`にある直前の判断と比べ、変える項目を決める（`reason`は毎回書く）。
   - 「配分の基準」に従い、枠の残量、従量課金の週予算、`active_wis`の締切、`demand`、`pacing`、`user_instructions`から、工程別の`candidates`の順を決める。
     順を決める前に、`agent-toolkit:delegate/references/model-reputation.md`でモデルごとの向き不向きを確かめる。
     候補は`materials`の`candidate_choices`から写す。
   - 上限に届いた作業を待たせるか、別の接続か別の候補で続けるかは、解除までの時間、従量課金の週予算とほかの枠の残り、引き継ぎで失うコンテキスト、急ぎの度合いから、`limits`の`wait`と`continue_with`で製品ごとに決める。
   - 見直しは材料が変わると始まるため、`next_review_at`は、締切など決まった時刻に見直したい時だけ書く。
3. Codexのリセット権の自動使用を許可したアカウントでは、`pacing`・仕事量・`codex_global_resets`から、上限で使うか温存（`reset_hold`を`true`）するかを選び、理由を`reason`へ書く。
   許可したアカウントがなければ、この判断を省く。
   許可があるのに`codex_global_resets`が`null`なら、予測を取り直さず、利用枠の残量・上限解除までの時間・リセット権の在庫・仕事量から選び、予測を使えなかったことも`reason`へ書く。
4. `submission`はそのまま使い、例えば`atk config allocation commit --decision-file <submission> --decision-json '{"reason":"締切までに枠が戻るため温存","reset_hold":true}'`で保存する。
   省いた項目は原稿の値を使う。
   `candidates`や`limits`を変える時は、その配列を丸ごと指定する。
   保存の応答を確かめた後に両ファイルを消す。
   使えない候補は外して保存され、`dropped`に理由が出る。
   保存し直すのは、`dropped`が`reset_hold`の保存し直しを求めた時だけとする。

## 出力

役割固有の結果は次の形式のみを返し、共通返却契約で求める行は同契約に従って返す（起動時に届いた「返却形式の受け渡し」）。

```text
状態: completed
結果: <保存した判断のバージョン>
根拠: <保存の応答で確認した内容>
```
