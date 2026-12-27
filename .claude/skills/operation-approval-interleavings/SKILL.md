---
name: operation-approval-interleavings
user-invocable: false
description: >
  WIの操作承認の照合、消費、取消、保存を変える時と、
  対象ファイルの変更を検査せずに取り込んだ後に、並行する要求と取消の全ての順序で、承認の範囲を超える許可と承認済みの操作の拒否が起きないかを確かめる時に起動する。
  次のどのファイルを変える時も対象（`agent-toolkit/agent_toolkit/`からの相対パス）:
  `_atk/wi/operation_permissions.py`、
  `_common/operation_approvals.py`、
  `_common/session_state.py`。
---

# 操作承認の一致の確認・消費・取消の総当たり試験

このスキルが扱う総当たり試験は、並行する要求と取消のどの順序でも、承認を超える許可や承認済みの操作の拒否が起きないことを確かめるためにある。

`agent-toolkit/agent_toolkit/_atk/wi/operation_permissions_interleaving_test.py`は、操作承認の有界の総当たり試験である。
実際の`operation_permissions`と`operation_approvals`のコードで、同じセッションの2つの実行要求と1回の取消の順序をすべて列挙して性質を確かめる。
スレッドの停止・再開と順序の列挙は`pytilpack.modelcheck.ThreadExplorer`が担う。
変異の適用、反例の扱い、対象を変えた後の追従、重いシナリオの打ち切りの解除は、`.claude/skills/develop-dotfiles/references/verification-execution.md`「総当たり試験の変異と記録」に従う。

## 実行

```bash
cd <dotfilesのworktree> && AGENT_TOOLKIT_OPERATION_APPROVAL_INTERLEAVINGS=all uv run --frozen pytest -v -s -o addopts='' -p no:cacheprovider agent-toolkit/agent_toolkit/_atk/wi/operation_permissions_interleaving_test.py
```

- 変数がないときは、取消を含まない10シナリオ（各10通り以下）だけを通常の試験（`make test`、CI）で実行し、取消を含む10シナリオは`skip`になる。
  全シナリオは通常の試験のCPU警告ラインを超えるためである。
- 出力はシナリオごとに、順序の数、所要、許可した件数と保存後の承認の状態（`state/remaining`）の分布である。
  失敗した時は、破れた性質と害、最初の反例（主体ごとの手順の列）を示す。

## 対応と前提

- 主体は、同じ操作を同じセッションで実行しようとする要求A・B（`pretooluse`）と、取消C（`revoke_permission`）である。
- 1手順は、セッション状態の1回の読取（`read_state`）と1回の更新（`update_state`。排他ロックの中の読取・変更・書込を分割しない）である。
  UWIの1回の一覧（`entries.iter_entries`）、1回の書込（`frontmatter.write_entry_text`）、保存排他の取得（`Storage.mutation`）も1手順とする。
- 承認の出所は、対話の直接回答（`direct`）とUWIの回答（`uwi`）の2つ、回数は`once`と`count:2`である。
- 保存の失敗は、要求側の最初の1回だけ、セッション状態の書込（`session-write`）かUWIのコミット（`uwi-commit`。作業ツリーへの書込は済んだ後の例外）へ注入する。
- 前提:
  - `session_state.update_state`の1回は、他の主体の更新が割り込まずに終わる。
  - UWIの保存排他（`Storage.mutation`）は、private-notesのGitの同期を行わない差し替えで、排他の区間だけを再現する。
    Gitの同期の順序は`.claude/skills/git-sync-interleavings/SKILL.md`が扱う。
  - 承認の分類器（`approval_classifier.inspect`）、対話画面の確認（`function_hook_requests.interactive_available`）、リモートのURLは固定値を返す。
    実効設定の変化や対話画面の不在による拒否は範囲の外とする。
  - 範囲は要求2件、取消1回、承認1件である。

## 性質と害、試験が働く証拠

試験ごとの性質と破れた時の害、変異の名前・ねらい・期待する違反は、次で出す。

```bash
uv run --frozen python scripts/run_interleaving_mutants.py --list --file operation_permissions_interleaving_test.py
```

`--list`と`--file`の代わりに変異の名前を渡すと、その変異を当てて検出を確かめる。

性質は`operation_permissions.py`の`pretooluse`・`_consume_uwi`・`revoke_permission`と、`operation_approvals.py`の`matches`・`consume`の契約から導いた。
`once`を取り消した後は消費の有無が承認に残らないため、許可の件数を消費の回数と比べる判定を省く。

次の変異は違反にならない。

- `revoke_permission`の直接回答の承認を`revoked`にする処理と、`pretooluse`の保留中の拒否の`revoked`の確認の片方だけを外す変異は、もう一方が取消を止める。
- `matches`と`consume`の残り回数の確認を外す変異は、残り1回の消費で状態が`consumed`になり状態の確認が止めるため、違反にならない（等価な変異）。

## 範囲外と保存失敗の扱い

承認4種（`direct-once`・`direct-count2`・`uwi-once`・`uwi-count2`）と、取消の有無、保存の失敗の注入（`session-write`、UWIでは`uwi-commit`も）を組み合わせる。

- 保存の失敗を注入したシナリオでは、失敗した要求の分の承認が消費済みのまま残ることがある（例: `uwi-once-session-write`は5通りすべてで許可0件・`consumed`）。
  保存できないときに許可しない方向の振る舞いで、契約どおりである。
- 通常のツール権限規則と旧形式のUWIは、対象の契約に含まれないため扱わない。
- 対象リポジトリ、作業ディレクトリ、ツール、実入力のどれかが違う操作が承認に当たらないことは、同じ入力の要求だけを並べるため範囲の外で、`operation_approvals.matches`の試験が逐次で確かめる。
- `session_state.py`の状態ファイルの掃除が使う終了の判定は、モデルの外である。

## 追従

- 反例の各行は、主体と、その主体が実行した手順の名前である。
  起こらない手順がある時に見直す試験の枠組みは、`_instrument`の差し替え、`_FakeStorage`、前提である。
- 永続状態への新しい読取・書込の処理を足したときは、`_instrument`で手順として止める。
  止めない処理の順序は列挙されない。
