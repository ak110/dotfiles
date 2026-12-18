# 実行レビューの指摘とCI失敗の修正

守る結果: 指摘やCI失敗の採否を要件と実害で立証してから対象worktree所有者が修正・履歴統合・検収記録を終え、未合意の要件変更や局所対症療法を防ぐ。

起動・ラウンド遷移・収束は`agent-toolkit:exec-review/SKILL.md`が定める。

## レビュー修正

1. 着手前に書込所有者が本書「修正前の採否」を記録し（再レビューは先に「反復原因の判定」）、起動側が所有者なら`atk review-table validate <表の絶対パス> --for-repair`を確認してから直す。
2. 書込所有者が別threadなら未記録時は自由文`send_message`で指摘原本と表を渡して採否記録を促し、記録後に`instruction: レビュー指摘の対応をせよ`（必要なら`レビュー参考意見`併用）を送る。
3. 同thread継続不能時は前担当の終了を確かめ、`レビュー修正担当`へ計画絶対パス・表・参考意見を渡す。
4. 修正返却（`対応完了`・`対応完了（再レビュー不要）`）を`agent-toolkit:delegate/roles/exec.parent.md`と`agent-toolkit:exec-review/SKILL.md`「応答済みの判定」で検収する。
5. レビュー担当が「要」とした範囲だけ同threadへ`instruction: 再レビューせよ`を送る（再レビュー依頼でない自由文で関連語を使うときは1行目を`再レビューの依頼ではない`とする）。
   `round`・新`対象HEAD`・更新`review_contract`・履歴書換時の`rewrite_map`・未起動画面差分の`ui-ux-review`を揃える。
6. 「不要」範囲は評価前提維持と修正後検証証拠を検収し、再レビュー省略時は管理表の短縮OIDと専用branch HEADの一致を確認して統合入力HEADとする（判定行の`レビューHEAD`は書き換えない）。

## 指摘への採否と応答

指摘は`atk review-table show`の`row-id`で特定し、`atk review-table respond`で初回に採否のみ、検収後に応答のみを同じ行へ記録する。
応答には`agent-toolkit:exec-review/references/review-record-response.md`の行頭ラベルを置く。
不採用など対応しない理由（`--no-response-reason-file`の本文）には`根拠の所在:`と`判断主体:`を必ず書く（旧行には`検収結果:`不要、移管時は保存後に`移管先:`へ登録済みWI名1件を書く）。

## 修正前の採否

`agent-basics:reviewee-standards/SKILL.md`「修正要否の立証」に従い、比較と採否を`atk review-table respond`の`--decision-file <採否本文の絶対パス>`で記録する。
読取は`show --row-id <ROW_ID> --field decision`を使い、ラベルは`agent-toolkit:exec-review/references/review-record-response.md`「採否のラベル」に従う。
出所は`agent-toolkit:draft-wi/references/wi-provenance.md`「由来と承認」で条件ごとに判別する。

- ユーザー明示要件・制約と硬い制約の未達は要求脱落を防ぐため`採用`とし、`不採用`や`移管`にしない。
- 出所不明条件は原発話と観測欠陥を確認し直し、勝手に要件を縮めず指摘の要求追加も元要件扱いしない。
- エージェント補足条件は守る目的に影響するときだけ`採用`し、非影響時は「技術判断で外せる完成条件」に従い`不採用`としてWIへ条件番号と表所在だけを追記し、最後にvalidateのfor-repair検査を通す。

## 担当種別ごとの修正

1. `agent-basics:review-standards/SKILL.md`と`agent-basics:reviewee-standards/SKILL.md`を適用する。
   対象表の最終指摘round・本書「計画の確定内容の保持」・反復原因判定・採否記録（validate確認）を経て採用指摘だけに着手する（類似見直し委譲は役割`similar-review`）。
2. レビュー指摘修正は中間commitの公開契約を守るため専用commitを作らず「レビュー修正の履歴統合」で既存実装commitへ統合する（`レビュー修正担当`はfixupか直前1件のamendのみ）。
3. UI/UX指摘は切替後フォーカスや狭幅も含め新HEADで実描画確認して応答へ記す。
4. `CI修正担当`は`CI記録`7項目を契約として原因失敗だけを直す（未特定時は推定明記で返し是正commit扱いしない）。
   `agent-toolkit:publish-changes/SKILL.md`「原因commitへ取り込む区分」に従いOID対応と`git range-diff`を返し、認可外同種箇所は直さず委譲元へ報告する（pushは委譲元が担う）。
5. ユーザー判断・追加認可を要する対立や方式変更は直さず出所と根拠を添えて委譲元へ返し、担当内で補える探索・修復は返却前に終える。

## 計画の確定内容の保持

未合意の成果物を防ぐため、修正前に計画列挙WIの本文を読んで確定済みの目的・方針・採否・範囲を保つ。
計画と既存実装・規範が矛盾するときは双方の由来を調べ、原要求と明示認可内で解決できればユーザーへ尋ねず直し、権限超えだけ代替案付きで委譲元へ返す。

## 修正の分担と計画の保持

- 複数担当へ分けるときは変更ファイル競合を防ぐため非重複群だけを並列割当し、同一ファイルは1人へまとめる。
- 実装着手後の計画は凍結し、要件変更や解釈は指摘管理表の応答へ書く。
  人間由来要求の文面は勝手に書き換えず、レビュー由来修正案は別行とし、衝突時はユーザー確認（委譲先は手順5返却）を経る。

## レビュー修正の履歴統合

採用0件時は履歴を変えず検証記録へ進む。

1. 対象OIDが全て自レーンのpush前commitであることを確かめ、`agent-toolkit:commit-changes/SKILL.md`「修正方法の選択」に従いfixup＋autosquash（直前1件のみはamend）で統合する。
2. 失敗時は「失敗時の扱い」に従い、`agent-toolkit:exec-review/references/review-fix.md`の失敗phaseと対象を添えて返す。
3. 統合後は応答へ修正commit・新旧7文字以上の短縮OID対応・`history-compare`結果と対応表絶対パスを記録し、新HEADで影響検証と手動観測を取り直す（履歴喪失再開時は指定なしreflogに頼らず保存済み記録とGit実体で一意特定できるときだけ続行する）。

## 実行レビュー反復での記録

修正後HEADで`検収:`の全場合・入口・保持組を検証し、文章変更時は実装・参照先・同節記述との整合と単独可読性を確かめ、統合後短縮OIDと証拠を全指摘へ応答記録して`unanswered_count == 0`を確認する（再レビュー不要修正は受領側が受理行を記録する）。

## 修正の完了報告

履歴統合と検証記録を終え、担当範囲の未commit差分がないこと（`git status --porcelain=v1`）、`検証結果`と手動観測保存先の実在、`画面差分`と必要な`同種の既存画面:`を確かめる。
確認後に`agent-toolkit:exec-review/references/review-fix.md`の書式で返す（不要前提維持確認済み時のみ`対応完了（再レビュー不要）`、CI修正担当は`実装完了`）。
