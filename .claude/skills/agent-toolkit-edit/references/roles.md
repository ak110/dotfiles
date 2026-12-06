# agents_serverのfrontmatterの仕様と例

```yaml
---
mode: explore
model_type: chores_fast
required_inputs:
  - 対象
optional_inputs:
  - 観点
writes_worktree: false
continuations:
  - instruction: 追加確認
    required: [対象]
---
```

必須のキーは`mode`、`model_type`、`required_inputs`、`writes_worktree`の4つであり、`optional_inputs`、`continuations`、`result_heads`を省くと空の配列として扱う。
キー、値、入力名、継続の宣言の静的な整合は、配布する全ての役割文書を列挙するテストが保証する。
起動時には設定を読み、起動方法と書き込み主体の判定に必要な`mode`、`writes_worktree`と、呼び出しの入力を検証し、正しく読めない設定があれば診断を出して終える。

| キー | 値と意味 |
| --- | --- |
| `mode` | `delegate`・`explore`・`shell`・`write`のいずれか。後の3種は同名のmodeの軽量な起動条件を使う |
| `model_type` | `execute`・`review`・`review_fast`・`chores`・`chores_fast`・`orchestrate`・`write`。起動時の上書きは `agent-toolkit:delegate/references/model-settings.md`「工程別モデル設定」の条件に従う |
| `required_inputs` | 全ての受領条件で必須の入力名の配列 |
| `optional_inputs` | 任意か条件付きで必要な入力名の配列 |
| `writes_worktree` | 起動cwdの作業ツリーへ書く役割は`true`、書き込み先をその外へ限った役割は`false` |
| `continuations` | 継続指示の配列 |
| `result_heads` | 返却形式が共通の状態行（`状態:`）のほかに定める固定行の配列。agents_serverの返却検査は、状態行、この固定行、`待機中:`、区分と理由の2行のどれも無い返却を形式違反として1回回復させる。`:`で終わる値は前方一致、それ以外は行全体の一致で受理する |

必須入力の不足と未宣言の入力は起動前に拒否される。
