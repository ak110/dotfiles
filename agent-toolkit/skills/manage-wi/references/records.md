# 回答済みUWIの取り込みと状態遷移

回答済みUWIから生じる作業を元のWIへ結び直し、継続方針の保存抜けなく終了させる手順を示す。
基本遷移は`agent-toolkit:manage-wi/SKILL.md`、スレッド判定仕様は`agent-toolkit:manage-wi/references/answer-transitions.md`を参照する。

## 回答済みUWIの取り込み

1. **同一レーンへの割当**: 回答保存済みUWIとそれを`depends_on`に持つ元項目は同じキューの処理候補に入り、次の`process-wi`メインが両方を同一レーンへ割り当てる（実行中の回答到着は`agent-toolkit:process-wi/SKILL.md`「処理中の取り込みと追加」に従う）。
2. **回答反映とUWI終了**: 回答を`agent-toolkit:draft-wi/references/wi-provenance.md`「ユーザー専用の記入欄と是正要求」で扱う。
   追加作業不要ならメインがUWIを終えて元項目だけを進め、追加作業ありならレーン（または反映担当）が回答反映・UWI終了・元項目完遂まで担う。
3. **複数UWI待ちの扱い**: 元項目が依存する他の未回答UWIが残る間、元項目は`blocked`のまま保ち、回答済みUWIだけを先に終えてよい。
4. **再開条件の元AWI追記**: 別セッションでも再開できるよう、UWI依存の保存時に必要な再開条件（計画があれば絶対パスを含む）を`atk wi edit --append`で元AWIへ追記し、回答側は`## 処理結果`以降から読む。

## 回答後の状態遷移

未回答UWI待機中は`atk wi wait --uwi`をバックグラウンドで使い、場面に応じて処理対象を分ける。
無関係なセッションが他セッションUWIを処理して余計な確認往復を起こす害を防ぐため、非`process-wi`セッションは自セッション投入UWIとユーザー直接伝達UWIだけを処理し、自動通知のみの他セッションUWIは読まずに置く。
標準2択の事後承認で肯定単独回答時は自動`adopted`済みのため追加操作は不要とし、通知（`--question-type=report`）へのユーザー返信時は手順1・2で答えて`atk wi return-to-inbox`で戻す（エージェント側では採用・却下しない）。
問題指摘を含む事後承認回答と事前承認回答は、次の手順を一連で進める。

1. **回答取得**: ユーザー伝達時は`atk wi show <UWI> --pull`（通常は`--pull`なし、未回答表示時は尋ね直さずstderrの`次の操作:`に従い再取得）で取得し、暫定判断との差分を確定する。
2. **押さえと反映・原因是正**: 反映前に`atk wi start-processing <UWI>`で`processing`へ移す（他担当処理中・遷移失敗時は触れない）。
   自由記述も含め是正要求基準を適用し、確認要否や担当動作への是正指摘では生成元の規定・コード・手順を特定して処置するかAWIを登録する。
   異論や追加質問で判断未確定なら別UWIを作らず同UWIで返事するか聞き直す（`agent-toolkit:draft-wi/references/draft-uwi.md`「スレッドでの往復」）。
3. **保存判定とUWI終了**: 「明示的に終了する前の保存判定」を経て`atk wi adopt`または`reject`に`--reply`（旧形式は`--note`）と`--answer-dispositions`を添えて終える。
4. **元項目の依存解除と着手**: 他に未回答UWI依存がなければ`atk wi show --pull <元項目>`で状態を確認し、`inbox`なら`atk wi start-processing`で着手する（ユーザー保留`hold`は解かず残す）。
5. **処理再開**: 元の`agents_server`セッションが生存中ならそこへ回答を届け、終了済みなら元AWIの再開記録（旧形式計画は進捗ログ）から未完了工程を再開する（終了操作のみ失敗時は反映を繰り返さず未完了遷移から再開する）。

### 明示的に終了する前の保存判定

通常UWIを採用・不採用で閉じる前は、今後の判断でも使う継続方針の散逸を防ぐため、今回限りか継続決定かを判定する。
`--answer-dispositions`のJSONで`artifact`（次判断で参照する成果物）または`reason`（保存対象外理由）を指定する。
継続決定は`agent-toolkit:draft-wi/references/awi-specification.md`「継続的な方針の保存」に従い対象成果物へ反映する。
即時反映不能時は記録用AWI（見送り実装AWIは起こさない）を保存して`artifact`に対応付けた時点でUWIを閉じて後続を再開する（認可不足時は委譲元報告か事前承認型UWI確認へ回す）。

## GitHubの外部報告への回答

`source: github-submission`のUWIは回答保存と同時に状態遷移とAWI残存が自動処理されるため、重複を防ぐよう手動起票しない。

## `atk run-skill`の過去の実行のUWI

同一対象リポジトリ・同一スキル（およびモード）の再実行時は、過去の同起動単位が残した確認UWIを引き取るため例外として次の手順を進める（旧scope対応は`agent-toolkit:manage-wi/references/answer-transitions.md`「旧scope」参照）。

1. 着手前に`atk wi show --pull --all --type=uwi --state=active --source=run-skill --target-repo=<絶対パスまたはtarget_repo>`で取得し、「記入欄の索引」があれば開始行から本文を確認する。
2. `scope`が自起動単位（または取込対象scope）と一致し他セッション`processing`でない未終了確認UWIだけを抽出する（回答不要の通知は除く）。
3. 回答済み項目には「回答後の状態遷移」手順1〜3を適用して承認済み対応を実施し、未回答項目は重複UWIを投入せず未回答のまま残して報告用UWIの`未達・持ち越し:`へ既存UWI名を記す。
