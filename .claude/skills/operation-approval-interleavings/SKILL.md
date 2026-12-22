---
verified-digest: 03878bd114d4dd9a004eb733ec3abd79a451e489eb28623587ccf885a3501bb7
name: operation-approval-interleavings
user-invocable: false
description: >
  WIの操作承認（`agent-toolkit/agent_toolkit/_atk/wi/operation_permissions.py`、`agent-toolkit/agent_toolkit/_common/operation_approvals.py`）の
  照合、消費、取消、保存の扱いを変える時と、それらへ触れた変更を検査せずに統合した後に、
  並行する要求と取消の全ての順序で、承認の範囲を超える許可と承認済みの操作の拒否が起きないかを確かめる時に起動する。
verifies:
  - agent-toolkit/agent_toolkit/_atk/wi/operation_permissions.py
  - agent-toolkit/agent_toolkit/_common/operation_approvals.py
  - agent-toolkit/agent_toolkit/_common/session_state.py
  - agent-toolkit/agent_toolkit/_atk/wi/operation_permissions_interleaving_test.py
---

# 操作承認の照合・消費・取消の網羅検査

このスキルが扱う網羅検査は、並行する要求と取消のどの順序でも、承認を超える許可や承認済みの操作の拒否が起きないことを確かめるためにある。

`agent-toolkit/agent_toolkit/_atk/wi/operation_permissions_interleaving_test.py`は、操作承認の有界の網羅検査である。
実際の`operation_permissions`と`operation_approvals`のコードで、同じセッションの2つの実行要求と1回の取消の順序をすべて列挙して性質を確かめる。
スレッドの停止・再開と順序の列挙は`pytilpack.modelcheck.ThreadExplorer`が担う。
検証の作り方と追従の一般の手順は`agent-basics:formal-verification`にある。

## 実行

```bash
cd <dotfilesのworktree> && AGENT_TOOLKIT_OPERATION_APPROVAL_INTERLEAVINGS=all uv run --frozen pytest -v -s -o addopts='' -p no:cacheprovider agent-toolkit/agent_toolkit/_atk/wi/operation_permissions_interleaving_test.py
```

- 変数がないときは、取消を含まない10シナリオ（各10通り以下）だけを通常の試験（`make test`、CI）で実行し、取消を含む10シナリオは`skip`になる。
  全20シナリオは約1,430通りで約20〜26秒（2026年11月24日、Linux、1つのプロセス）かかり、通常の試験のCPU警告ライン（1試験0.5秒）を超えるためである。
  取消を含まない10シナリオは、通常の試験の設定で合計約2.5秒である。
- 環境変数で実行される重いシナリオは、試験ファイルの指定（`agent-toolkit/agent_toolkit/_testing/exhaustive_marks.py`）で試験全体の打ち切りを外し、CPU上限を列挙の量に見合う値へ上げる。
  ホストの負荷で所要が延びても、上のコマンドとプロジェクトの既定の起動（`uv run --frozen pytest -n0 <試験ファイル>`に環境変数を付ける形）のどちらでも打ち切りで落ちない。
  ハングは手順ごとの上限（`step_timeout`、30秒）で検出する。
- 出力はシナリオごとに、順序の数、所要、許可した件数と保存後の承認の状態（`state/remaining`）の分布、違反した性質、性質ごとの最初の反例（主体ごとの手順の列）である。

## 対応と前提

- 主体は、同じ操作を同じセッションで実行しようとする要求A・B（`pretooluse`）と、取消C（`revoke_permission`）である。
- 1手順は、セッション状態の1回の読取（`read_state`）と1回の更新（`update_state`。排他ロックの中の読取・変更・書込を分割しない）である。
  UWIの1回の一覧（`entries.iter_entries`）、1回の書込（`frontmatter.write_entry_text`）、保存排他の取得（`Storage.mutation`）も1手順とする。
- 承認の出所は、対話の直接回答（`direct`）とUWIの回答（`uwi`）の2つ、回数は`once`と`count:2`である。
- 保存の失敗は、要求側の最初の1回だけ、セッション状態の書込（`session-write`）かUWIのcommit（`uwi-commit`。作業ツリーへの書込は済んだ後の例外）へ注入する。
- 前提:
  - `session_state.update_state`の1回は、他の主体の更新が割り込まずに終わる。
  - UWIの保存排他（`Storage.mutation`）は、private-notesのGitの同期を行わない差し替えで、排他の区間だけを再現する。
    Gitの同期の順序は`.claude/skills/git-sync-interleavings/SKILL.md`が扱う。
  - 承認の分類器（`approval_classifier.inspect`）、対話画面の確認（`function_hook_requests.interactive_available`）、remoteのURLは固定値を返す。
    実効設定の変化や対話画面の不在による拒否は範囲の外とする。
  - 範囲は要求2件、取消1回、承認1件である。

## 性質と害

性質は`operation_permissions.py`の`pretooluse`・`_consume_uwi`・`revoke_permission`と、`operation_approvals.py`の`matches`・`consume`の契約から導いた。
文面は、実装を担当していない実行レビュー担当が契約と照らして確定した。
対象は直接回答と構造化UWIの承認で、通常のツール権限規則と旧形式のUWIは含めない。

| 性質 | 破れたときの害 |
| --- | --- |
| 性質1（照合と回数上限）: 操作承認による許可は、承認に結び付いた対象リポジトリ・作業ディレクトリ・ツール・実入力が一致し、未取消で残り回数のある同一の承認を保存排他の中で1回消費した場合に限る。1つの承認による許可の件数は承認の回数を超えない | 認可していない操作や回数の書込・外部操作が実行される |
| 性質2（取消）: 取消が完了した後に始まった要求を、取り消した承認で許可しない。取消と重なった要求で、取消の前に消費が成立したものは対象外とする | 取り消した承認で操作が実行される |
| 性質3（有効な承認の受理）: 2件の要求がともに同じ有効な承認に一致し、取消も保存の失敗もなく、実効設定と対話の条件が保たれるなら、承認の回数と要求の件数の小さい方の件数を許可する（`once`は1件、`count:2`は2件） | 承認済みの作業が通常の権限確認へ戻り、止まる |
| 性質4（永続化）: 直接回答は、消費と実行記録のセッション状態への保存が成功してから許可する。構造化UWIは、消費のUWIへの保存・commitと、実行記録のセッション状態への保存の両方が成功してから許可する。必要な保存のどれかに失敗した要求は許可しない。失敗のときに保存済みの消費を戻すことは求めない | 記録のない許可が残り、取消や回数の管理が機能しない |
| 停止: どの順序でも、すべての主体が例外も待ち続けもせずに終わる（`result.deadlock`と`result.exceptions`の判定） | 実行要求か取消がロック待ちで止まり、操作も取消も進まない |

この検査が扱うのは、同じ入力の要求の順序である。
性質1の照合の軸は、`agent-toolkit/agent_toolkit/_common/operation_approvals_test.py`の`test_approval_does_not_match_operation_differing_in_one_field`が逐次で確かめる。
この試験は、対象リポジトリ、作業ディレクトリ、ツール、実入力のうち1つだけが違う操作を照合しないことを確かめる。
検査の`_violations`は、性質1を許可の件数と、保存後の承認から導いた消費の回数（許可の件数がそれを超えないこと）で判定する。
`once`を取り消した後は消費の有無が承認に残らないため、消費の回数との比較を省く。
性質2は取消の完了後に始まった要求と取消後の新しい要求の許可で、性質3は取消も保存の失敗もないときの許可の件数で判定する。
性質4は、保存に失敗した要求の許可に加え、許可した要求ごとに、セッション状態の実行記録（`operation_permission_results`）があること、UWIの経路では消費のcommitが成功したことで判定する。

## シナリオと結果

2026年11月24日の結果（`verified-digest`を書いたcommitで実行）。
全シナリオで違反はない。

| 承認 | 取消なし | 取消あり |
| --- | --- | --- |
| `direct-once` | 4通り。失敗の注入で3通り | 62通り。失敗の注入で61通り |
| `direct-count2` | 4通り。失敗の注入で3通り | 80通り。失敗の注入で61通り |
| `uwi-once` | 6通り。`session-write`で5通り、`uwi-commit`で4通り | 121通り。`session-write`で119通り、`uwi-commit`で41通り |
| `uwi-count2` | 10通り。`session-write`で9通り、`uwi-commit`で4通り | 401通り。`session-write`で351通り、`uwi-commit`で81通り |

- 保存の失敗を注入したシナリオでは、失敗した要求の分の承認が消費済みのまま残ることがある（例: `uwi-once-session-write`は5通りすべてで許可0件・`consumed`）。
  保存できないときに許可しない方向の振る舞いで、性質4の契約どおりである。
- この検査の作成時に、`count:2`で並行する2件目の要求を拒否する反例（性質3）が見つかった。
  直接回答とUWIのどちらの経路も、保存排他の中で読取時点の記録との完全一致を求めており、先の要求が残り回数を減らしただけで照合をやめていた。
  `fix(operation-permissions): 並行する要求が回数付きの承認の残りを拒否しないようにする`で、同一性の照合を質問・回答・要求に限り、状態と残り回数を`consume`で判定する形に直した。

2026年12月22日、`session_state.py`の状態ファイルの掃除が使う終了の判定を、登録簿の区分へまとめた（WI 20261222-114526-002）。
承認の読み書きは変えていない。
Linuxで全20シナリオ（31.61秒）に違反はなく、変異`approval-state-ignored`を検出した。
終了の判定はモデルの外で、`session_registry_phase_test.py`と`turn_phase_test.py`が確かめる。
置き換えた各所が正しい区分を使うことは、既存の試験の成功と、置き換え前後の条件の読み比べだけで確かめた。

## 検査が働く証拠

毎日のAudit（`.github/workflows/audit.yaml`の`interleaving-mutants`）が、`scripts/run_interleaving_mutants.py`で次の変異を1つずつ適用し、検査が失敗することを確かめる。
検出できない変異があれば、検査のファイル名と変異の名前をerrorの注釈とログに出してジョブを失敗させる。

変異は、変数`AGENT_TOOLKIT_OPERATION_APPROVAL_INTERLEAVINGS_MUTANT`へ変異の名前を指定して当てる。

- `approval-state-ignored`: `operation_approvals.matches`を、承認の状態を`approved`とみなしてから元の関数で照合する版へ差し替える。
  期待する失敗は、通常の範囲の`direct-once`・`uwi-once`で本書「性質と害」の性質1が破れることである。

対象のコードか検査を変えたら、`uv run --frozen python scripts/run_interleaving_mutants.py <変異名>`で上の変異が今も検出されることを確かめる。
差し替え先を改名・削除すると変異の適用が`MissingTarget`で失敗するため、変異の差し替え先と本節を合わせて直す。
性質やシナリオを足したときは、それを破る変異を検査へ加え、同スクリプトの`MUTANTS`へ登録する。

過去に作業ツリーのコードへ次の変異を一時的に適用し、`AGENT_TOOLKIT_OPERATION_APPROVAL_INTERLEAVINGS=all`で確かめてから戻した。

- `operation_approvals.matches`の`state == "approved"`の照合を外す: `direct-once`・`uwi-once`とその取消ありで性質1が破れた。
- `revoke_permission`の直接回答の承認を`revoked`にする処理と、`pretooluse`の保留中の拒否の`revoked`の確認を外す: 直接回答の取消ありの4シナリオで性質2が破れた。
  どちらか片方だけを外した変異は、もう一方が取消を止めるため違反にならない。
- `_consume_uwi`でセッション状態の保存の失敗を無視する: `session-write`を注入したUWIの4シナリオで性質4が破れた。
- 上記の修正の前のコード: `direct-count2`と`uwi-count2`で性質3が破れた。
- `matches`と`consume`の残り回数の照合を外す変異は、残り1回の消費で状態が`consumed`になり状態の照合が止めるため、違反にならない（等価な変異）。
- `_consume_uwi`で実行記録の保存を省く: UWIの12シナリオのうち10シナリオ（失敗を注入しない`uwi-once`・`uwi-count2`を含む）で性質4（実行記録）が破れた。
- `_consume_uwi`で消費のcommitを省く: UWIの12シナリオのうち10シナリオ（失敗を注入しない`uwi-once`・`uwi-count2`を含む）で性質4（commit）が破れた。
- 直接回答の経路で`consume`を呼ばずに消費したことにする: 直接回答の8シナリオのうち7シナリオで性質1（回数か消費の回数）が破れ、一部では性質3も破れた。
- 直接回答の経路で実行記録の保存を省く: 直接回答の8シナリオすべてで性質4（実行記録）が破れた。
- `operation_approvals.matches`の`request_hash`の照合を外す: 照合の軸の契約試験`test_approval_does_not_match_operation_differing_in_one_field`の4件と既存の1件が失敗した。
- 変異を戻した後、全20シナリオで違反なしの結果へ戻ったことを確かめた。
- 実行レビュー担当が性質の文面を確定した後（2026年11月24日）、確定した文面に検査の判定を照らし、上記のすべての変異を再実行して同じ結果を得た。

## 欠陥と検証の誤りの区別

反例の各行は、主体と、その主体が実行した手順の名前である。
各行を実際のコードの分岐で起こりうるかを確かめ、起こらない行があれば検査の枠組み（`_instrument`の差し替え、`_FakeStorage`、前提）の誤りとして直す。
すべて起こりうる場合は、`agent-basics:bugfix/SKILL.md`「バグ対応」に従う。
欠陥の見逃しを防ぐため、`_violations`の性質変更は意図した契約変更の根拠（試験またはcommit説明）がある場合に限定し、根拠がなければ実装または検査枠組みを直す。

## 追従

- 対象のリビジョンの記録と対象変更後の追従は、`agent-basics:formal-verification/SKILL.md`「生成するスキル」「追従の手順」に従う。
  本リポジトリでは、pyfltrの`ci`と`fast`のサブコマンド（`--review-static`、統合時の検証、CI、`make format`）が全スキルの記録を検査する。
  commit時は`verification-records`のhookが変更に当たるスキルの記録だけを検査し、`pyfltr run --commands=fast`は照合しない。
  未検証差分の通過を防ぐため、検証成功を確かめた後に限って`uv run --frozen pyfltr verification-sync --update .claude/skills/operation-approval-interleavings/SKILL.md`で記録を進める。
- 永続状態への新しい読取・書込の経路を足したときは、`_instrument`で手順として止める。
  止めない経路の順序は列挙されない。
