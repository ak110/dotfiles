# 役割文書と起動契約

守る結果: 委譲元の起動入力と委譲先の実行・返却契約を一元的に整合させ、起動拒否や受け渡し不整合を防ぐ。

## 役割の宣言と接続

frontmatterのキーと値（`model_type`を含む）、入力名、返却形式は公開契約である。
変えるときは、宣言、本文、呼び出し側の起動・受領の契約を同じ変更でそろえる。

## `<役割名>.parent.md`と`<役割名>.subagent.md`の構成

- `<役割名>.parent.md`の起動の節には、`atk agents start`の引数（`-C`、`--role`、`--param`、`--step`）へ渡す役割固有の値を書き、`--role`には役割名を指定する。
  共通の起動と省略値は`agent-toolkit:delegate/SKILL.md`「`<役割名>.parent.md`を持つ委譲の起動」に従う。
- 二重定義を防ぐため、委譲先の恒常手順がClaude Codeの`agents/`に定義済みのときは`<役割名>.parent.md`だけを置き、`起動対象:`にスコープ付き識別子を書く。
  入力名は、Claude Code用のfrontmatterとは別に、定義本文の`## 入力`のtextコードブロックで`必須入力名: 対象, 観点`のようにASCIIカンマ区切りで宣言する。
  `roles/*.subagent.md`では、本書「agents_serverのfrontmatter」の`required_inputs`を使う。
- 無駄な手作業と二重確認を防ぐため、サーバー・フック・modが起動時に自動で確認・補完・実行する項目は委譲元の起動前手順に入れない。
  該当するのは、必須の入力の確認、`引き継ぎ記録先`の準備、`<役割名>.subagent.md`の所在の特定、委譲元のセッション記録の識別子と所在の特定、定期の再確認の付与などである。

## 返却形式の設計

- 役割固有の返却形式の定義元は、`roles/<役割名>.subagent.md`の`## 出力`である。
  一部の担当種別だけが使う形式は、`startup_documents`で条件付きに届ける資料の`## 出力`へ置く（`exec`）。
  委譲元の文書には写さない。
  返却は本文として届くため、委譲元は形を先に知らなくても検収でき、確かめる項目だけを受領の節に書く。
- `## 入力`の`caller-input`境界には、委譲元が決める入力だけを書く。
  この範囲は委譲元の文書へ写すため、担当の作業と読める文は生成が拒否する。
  担当が返却までに行う作業は手順の節へ置く。
- 完了、続行不能、通知、追加の報告の共通の返却契約と、省略できる行の扱いは、`agent-toolkit:delegate/references/subagent.md`「返却形式の受け渡し」が持つ。
  同節は軽量の起動にも自動で届く。
  `## 出力`からは「起動時に届いた「返却形式の受け渡し」」と指す。
  届かないホスト組み込みの委譲での読み方は、`agent-toolkit:delegate/SKILL.md`「実行手段」の1か所だけに書く。

## agents_serverのfrontmatter

`<役割名>.subagent.md`は、先頭のYAML frontmatterに起動の設定を置く。

値と構文は本書「frontmatterの仕様と例」を使う。
入力名の値で必須が決まる条件は`required_inputs_when`で宣言し、それ以外の条件は本文の `## 入力` に書く。
返却形式を変えるときは `result_heads` の固定行も同じ変更に含める。

### 入力の宣言

- 構文解析の誤判定を防ぐため、必須入力と任意入力の名前は重複させず、空白・バッククォート・読点・全角カンマ・先頭末尾のコロンを含めない。
- 新しい定型のチェックは、役割文書の宣言と本文、委譲元の入力・検収の契約を足すだけで起動できる。
- 共通の読み取りの処理は`agent_toolkit/_common/task_documents.py`に集め、サーバー、フック、プロンプトの生成、レーンの書き込みの判定が同じ宣言の定義を共有する。
- 契約のチェックの抜けを防ぐため、旧textブロック形式と旧対応表形式は過去文書・既存セッションの読取互換だけに使い、新規・現行文書はfrontmatter宣言で書く。

### 書込主体の判定

- 作業ツリーへ書く手順を含む役割、対象のプロンプトを自由に操作する役割、書き込み先を限らない検証環境を起動する役割は`writes_worktree: true`にする。
- 統合対象の誤除外を防ぐため、作業ツリー外（managed-temp・引き継ぎ記録・private-notes）だけに書込が閉じる役割のみ`writes_worktree: false`とし、それ以外は`true`にする。
  新しい役割は書き込み先を明確にし、`writes_worktree`を明示する。
- `atk lane submit`は、`false`の担当を書き込み主体の対象から除く。
- 軽量の起動で届く規範とスキルは`.claude/skills/agent-toolkit-edit/references/agent-documents.md`の配送範囲の表で確かめ、必要な判定基準と手順は役割文書の中で完結させる。
- `explore`のmodeでは、すべてのバックエンドで通常の読み取りのコマンドと読み取り用のMCPを使える。
  対象の成果物、委譲の入力、ユーザーデータの変更の禁止は共通のプロンプトから指示し、実行環境が管理するキャッシュ、内部状態、保存出力とは区別する。
- 同じリビジョンの資料どうしの比較など、役割固有の検収に必要な保存資料は入力の契約の中に保つ。

### 継続の宣言

`continuations`の各要素は、指示の内容を書く`instruction`と、入力名の配列`required`、`optional`、`paths`、`path_lists`、`references`、条件の`condition`を持つ。

- `paths`は、読めるファイルの絶対パスを1件以上示す入力名（前後の説明文は許す）、`path_lists`は実在するファイルの絶対パス1件かそれらを含む空でないJSON配列を受ける入力名、`references`は本文だけでもよく、絶対パスを示した時だけ実在を確かめる入力名である。
- 各配列を省くと空の配列、`condition`を省くと空文字列として扱う。
  検証対象の曖昧化を防ぐため`paths`・`path_lists`・`references`はその指示が受ける入力だけを対象に指示ごと1回宣言する。
- 存在しないパスでの空振り起動を防ぐため、絶対パスは配列要素を含めて実在を検証し、不正値は値と再実行形式を示して拒否する。
- `condition`で条件付きの必須値を定めたときは、送る側が対象の工程と履歴から要否を判定する。
- サーバーと生成CLIは、この宣言から、必須の入力の欠落、宣言外の入力、実在しないパスがないかを確かめる。
  プロンプトの生成と配送は`agent-toolkit:delegate/SKILL.md`「委譲プロンプトの構成」に従う。

## 起動対象と入力の案内

- 常駐サービスのコードだけが起動して結果を受け取る役割（`agent_toolkit/_common/task_documents.py`の`SERVER_LAUNCHED_ROLES`）は、委譲元が読む契約を持たない。
- `<役割名>.parent.md`は、H1の直後で最初のH2の手前に`text`のコードブロックを1つ置く。
  その1行目に`起動対象:`と半角スペースに続けて、直接起動する`<役割名>.subagent.md`のファイル名をASCIIカンマ区切りで並べる。
  この行が起動関係を定義する基準になる。
- 他の役割の継続（`continuations`）の途中で読まれる役割は、継続の入力と自分の入力の宣言を一致させる。
  生成する入力契約は`atk agents start`ではなく継続の指示と継続元の起動契約を案内する。
- 委譲元の手順書へ統合した契約を書くときはH2の節とし、見出しの直後に同じ起動対象のコードブロックを置く。
  節の中の起動手順、入力の定義、検収基準をH3以下に置き、共有のparentと同じく宣言と入力の自動チェックへ通す。
- 共有の`<役割名>.parent.md`には、入力専用のH2の節（`入力`か`渡す入力`）を1つ設ける。
  節の中の`- 必須入力名:`の行に、各委譲先の`required_inputs`と一致する名前をバッククォートで囲んで並べ、必須、条件付き、任意の各入力の値の決め方を書く（詳細な生成規則は既存の節を参照してよい）。
- 必須入力の対応付け失敗による起動拒否を防ぐため、箇条書きは文頭を項目名から始め、直後にはコロン・句点・読点・全角丸括弧・空白のいずれかだけを置く。

## frontmatterの仕様と例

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

必須のキーは`mode`、`model_type`、`required_inputs`、`writes_worktree`の4つで、`mode: delegate`では`skills`も必須である。
`optional_inputs`、`continuations`、`result_heads`を省くと空の配列として扱う（`skills`は、省略と空の配列で意味が違う）。
キー、値、入力名、継続の宣言の静的な整合は、配布するすべての役割文書を列挙するテストが保証する。

| キー | 値と意味 |
| --- | --- |
| `mode` | `delegate`・`explore`・`shell`・`write`のいずれか。後の3種は`atk agents start`の同名の`--role`と同じ軽量な起動条件を使う |
| `model_type` | `execute`・`review`・`review_fast`・`chores`・`chores_fast`・`orchestrate`・`write`。起動時の上書きは `agent-toolkit:delegate/SKILL.md`「工程別モデル設定」の条件に従う |
| `required_inputs` | すべての受領条件で必須の入力名の配列 |
| `optional_inputs` | 任意か条件付きで必要な入力名の配列 |
| `required_inputs_when` | `when`（入力名と値）と`inputs`（その時に必須の入力名）の組の配列。入力名はどちらも宣言済みのものに限る |
| `startup_documents` | 起動の本文へ全文を入れる資料の配列。要素は`<プラグイン名>:<スキル名>/<相対パス>.md`か、条件付きの`{document, when}` |
| `writes_worktree` | 起動cwdの作業ツリーへ書く役割は`true`、書き込み先をその外へ限った役割は`false` |
| `continuations` | 継続指示の配列 |
| `skills` | 起動時の一覧に残す`agent-toolkit`・`agent-basics`のスキルの完全名の配列。プロジェクト・ユーザー・ほかのプラグインのスキルは常に残る。省くと一覧を絞らない。`mode: delegate`のClaude Codeの担当だけに適用される。`mode: delegate`の役割には必ず書き、役割の文書・`startup_documents`・共通の起動の指示（`agent-toolkit:delegate/references/subagent.md`など）が起動を求めるスキルと、その役割の過去の会話で実際に起動されたスキルを載せる。使わないツール（`_agents_server/claude_skills.py`の`UNUSED_TOOLS`）は、この宣言によらずClaude Codeの通常の委譲の全部で外れる。外したスキルは`Skill`で起動できないので、担当が使う資料はファイルのパスで示す |
| `result_heads` | 返却形式が共通の状態行（`状態:`）のほかに定める固定行の配列。agents_serverが、終わったかを示す行がないことを理由に1回続きを求めるのは、完了・判定・続行不能・待機の行も、この固定行も、返却のどこにもない時だけである。行の位置、箇条書き、コードブロックは問わない。ほかに続きを求める条件は`docs/development/design-delegation.md`「固定書式の返却」にある |

必須入力が足りない時は、依頼本文があれば起動して応答の`warnings`で知らせ、本文もなければ起動前に断る。
宣言していない名前の入力も担当へ届き、`warnings`で知らせる。
frontmatterのキーのうち起動側だけが使うものは担当へ届かないので（`_agents_server/launch_requests_inputs.py`の`_SERVER_ONLY_KEYS`）、担当の判断に要る条件は本文にも書く。
