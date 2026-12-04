# レーンの統合を指示し、結果を受領する

確定した入力で統合を指示し、結果を原本で検収する。
統合の許可と合成候補の調整は`agent-toolkit:process-wi/references/lane-receipt.md`に従う。

## 統合の指示と受領

```text
起動対象: lane-integration.subagent.md
```

<!-- input-contract:lane-integration:start -->
<!-- 生成元: skills/delegate/roles/lane-integration.subagent.mdの入力と継続の宣言。手動編集しない。 -->
この担当は`start`で起動せず、起動中の`exec`の担当の同じthreadへ`send_message`の`instruction: 統合開始`で入力を送る。
入力の定義はこの契約と`exec`の役割文書の継続`統合開始`の宣言が所有し、形式の確認は`send_message`に任せる。
起動の準備で`<役割名>.subagent.md`の本文は読まず、以下の入力だけを`extra_params`に渡す。
同じthreadを続けられない時は`agent-toolkit:delegate/roles/exec.parent.md`「入力」で`exec`の担当を新しく起動する。

- 必須入力名: `統合区分`、`実行レビュー済みHEAD`、`計画ファイル名一覧`、`AWI終了区分`、`書込担当一覧`
- 任意入力名: `完成条件証拠`、`プロジェクト固有の公開後の操作の順序`

- 定型の継続指示（`send_message`）:
  - この役割自身への定型の継続指示はない。

<!-- input-contract:lane-integration:end -->

複数レーンのメインが統合を指示し、`統合完了`を受領する。
レーン担当が統合前に行う検収（手順3）と、メインがCLIを自分で実行する場合も同じ条件を使う。

1. 採用する実装が1件でもあるレーンを`マージあり`、無いレーンを`マージなし`とする（計画ごとの`マージなし`は計画に対応付けて保つ）。
2. 統合入力HEADは、レビューが収束したラウンドの`レビューHEAD`とする。
   収束後に再レビューを省いた修正があれば、exec-reviewの「レビュー修正」で保った修正後のHEADとする。
3. `マージあり`では、指示の前に次を確かめる。
   - 完成条件証拠: レビュー単位ごとに受理した最後の実行レビューの返却ファイル（`agent_message_path`）と`レビューHEAD`を保つ。
     再レビュー不要の修正で採否を変える条件は、受領時に使った指摘管理表と検証記録を保つ。
     `agent-toolkit:process-wi/references/lane-integration-format.md`「入力」の`完成条件証拠`の確認をし、欠ければレビューの起動元へ差し戻す。
     各AWIの全行をexec-reviewの「統合時の完成条件判定」で検収し、固定対象がある場合はexec-reviewの「固定対象の確認」の照合を統合の検証へ加える。
     内部の群では、群の局所の判定に加えて`agent-toolkit:process-wi/references/process-wi-lane-integration.md`「統合とAWI終了」手順1の群間の検収を求める。
   - レビューの収束: 全ての計画がexec-reviewの「収束と統合への引渡し」の収束の条件を満たし、返却と走査記録の既存の不良の処置（exec-reviewの「返却に含まれる既存不良の受領」）も終わっている。
   - 画面差分: あれば`usability-review`の役割文書（委譲元向け）で双方の判定と修正後の描画の証拠を検収する。
     合格の類例の比較に製品内の同種画面と共通スタイルの判定があるか、同種画面が無ければ探した範囲と外見の比較根拠があるかを確かめる。
     記録が無ければ、review-standardsの指摘の分類の種類5（完了条件を満たしていない）として保留する。
   - HEADの一致: 統合入力HEADが対象worktreeの現在のHEADと一致し、実行レビューの`レビューHEAD`とユーザビリティレビューの`レビューしたHEAD`も原則として統合入力HEADと一致する。
     実行レビューを省いた範囲の`レビューHEAD`は管理表に記録した修正前のOIDと一致させる。
     画面の再レビューを省いた範囲は、同役割「返却後」に従い、前回の画面レビューの返却が示す対象コミットと修正後の描画を別に検収する。
     影響を受けない計画と内部の群では、引き継ぎ記録の`R`が受理済みの`レビューHEAD`と、比較先の`H`が統合入力HEADと一致する。
4. 同じthreadへ`send_message`で`統合開始`と次の入力を送り、`start`は呼ばない（`所有登録`、`統合先worktree`、`統合先branch`、`引き継ぎ記録先`は送らず、起動時の値を使わせる）。
   実装を伴わないレーンへも送り、計画の最終化と採否の確定をさせる。
   同じthreadを続けられなければ、`exec`の役割文書（委譲元向け）の「入力」でレーン担当を新しく起動し、`所有登録`、`統合先worktree`、`統合先branch`は初回と同じ値を渡す。
   旧登録に開始時刻がない場合は、`agent-toolkit:process-wi/references/process-wi-lane-resources.md`「レーン資源の作成・再利用・回収」手順6に従う。
   - `統合区分`: 手順1の値。
   - `実行レビュー済みHEAD`: 手順2のHEAD（`マージなし`では`なし`）。
   - `計画ファイル名一覧`: 計画と保存済みの返却から取得した全ての計画（計画が無ければ`[]`）。
   - `AWI終了区分`: AWIごとに確定した採否と終了区分（`agent-toolkit:process-wi/references/process-wi-lanes.md`「採否の確定と終了区分」）。
     `混在`の項目は`agent-toolkit:process-wi/references/process-wi-additions.md`「上流投入」手順3に従う。
   - `書込担当一覧`: 初回から更新してきた最新の値に、統合準備完了の引き継ぎ記録で受け取った合意済みの書込担当を反映した値。
   - `完成条件証拠`: `マージあり`だけに、手順3で確かめたファイルのパスを渡す（返却本文を組み直さない）。
   - `プロジェクト固有の公開後の操作の順序`: 指定のあるAWIだけに渡す。
   - 再統合の補足には、前回受理した統合返却の`agent_message_path`を添える。
5. 先行レーンの統合でベースbranchが進んでも指示は保つ（追随、競合の解消、再検証は担当が行う）。
   部分統合の性能比較と、取り込む経路・対象環境の必須検証は別に判定する。
   確定候補の同じOID・条件での必須検証の成功は再利用し、未確認・失敗なら取り込みと受理を止めて不足を担当へ返す。
   独立候補は止めない。
6. `統合完了`を受けたら、本節「統合の返却契約」の形式、指示で渡した値、次の観測と比べる（受領条件）。
   検証結果の診断と警告は`agent-toolkit:process-wi/references/lane-integration-format.md`「検証結果の警告の判定」で受領する。
   1. 返却が`統合完了`で始まり、規定の各行を持ち、JSON配列の行に重複が無い。
   2. `統合後のHEAD`が所有登録の`jq -r '.integration.integrated_head' <record_path>`の完全OIDの先頭と一致する。
      統合先worktreeで`git merge-base --is-ancestor <統合後のHEAD> <統合先branch>`が終了コード0で終わる。
   3. `jq -r '.integration.phase' <record_path>`が`finalized`を返す（`git-integrated`は最終化の途中であり、不成立とする）。
   4. `保存した計画ファイル`が`計画ファイル名一覧`と順序まで一致し、各計画（処理対象WI一覧）が `atk wi-processing-lists list` の出力から消えたことを確かめる。
      保存した一覧は `atk config get private_notes` が返すprivate-notesのディレクトリ配下にあることを確認する。
      新規の保存先のディレクトリ名は作業先（`agent-toolkit:write-plan/references/plan-storage.md`「名前と保存の契機」で一覧を作るディレクトリ）と同じになる。
      取得して更新した一覧は取得元に保存される。
   5. `adoptしたWI`、`rejectしたWI`、`終了しない`と延期の項目を、`atk wi show <ファイル名>... --target-repo=<統合先worktree> --skip-pull --summary-only`で1回取得する。
      取得のしかたはmanage-wiの「複数件の`atk wi show`の取得」に従う。
      採否に応じて`adopted`か`rejected`であり、`終了しない`と延期の項目は元の状態のままである。
   6. `adoptを延期したAWIとcommit`の各commitが、統合先worktreeで`git rev-parse --verify <commit>^{commit}`で解決でき、`git merge-base --is-ancestor <commit> <統合先branch>`が終了コード0で終わる。
   7. `今回変更したエージェント向け文書`だけを、統合先worktreeで`atk run-script agent-doc-changes -- <統合前HEAD> <統合後のHEAD>`を単独で実行した結果と比べる。
      統合前HEADには所有登録の`jq -r '.integration.new_base // .integration.verified_base' <record_path>`を使う（許可した時点の統合先HEADでは、他のレーンのcommitが範囲に入ることがある）。
      所有登録でマージなしと分かるか、同じ統合前後のOIDに対応する成功済みの抽出結果が0件なら、一覧を取得し直さず今回分を空配列と照合する。
      報告が空配列というだけでは省略しない。
      根拠が無い時や報告と一致しない時は、今回の統合記録と差分から確かめる。
      `累積で変更したエージェント向け文書`は、今回分と前回受理した累積の重複のない和集合と比べる。
      前回の累積には、交代前も含めて受理した`agent_message_path`の累積欄を使い、旧形式ならその単一欄を使う。
      今回の返却が旧形式なら単一欄を累積として扱い、今回分は今回の統合記録と差分で求める。
      同じパスが再度変わることがあるため、累積の差分から今回分を推定しない。
      前回までの原本が無い再統合や、今回の累積から前回分が欠ける場合は、空や既読とせず、原本の回収か返却の訂正を求める。
7. 受領条件を満たしたら、意味を確かめる（意味確認）。
   この時点で新たに加わった実測・判断は、`agent-toolkit:process-wi/references/lane-receipt.md`「実測と判断の検収」で確かめる。
   1. `adoptしたWI`の実装commitを`git log --grep "WI: <ファイル名>"`で取得する。
      実装commitを持たない項目は、実装差分が無いことを充足の根拠から判断する。
   2. 累積のうち未読の文書と、今回分で読み直しが必要な文書を、統合先worktreeから取得し直す。
      対象にするのは、現在の担当に関係する既読の文書、残る工程で読む文書、役割や継続中の工程の契約を変える文書であり、取得した内容を以後の判断と公開工程へ適用する。
      採用済みで未配布の規範は、work-contractの「記録する内容」「更新する時点」に従う。
   3. 変更した文書に`<役割名>.parent.md`かその`起動対象:`の`<役割名>.subagent.md`があれば、両方を同じplugin rootから採用する。
      読み直す本文は手順2の`<役割名>.parent.md`だけとし、`<役割名>.subagent.md`の本文は読まない。
      統合済みworktreeのplugin rootに全ての起動対象が実在し、`agent-toolkit:delegate/references/delegation-launch.md`「`<役割名>.parent.md`を持つ委譲の起動」の起動契約（生成した入力・返却の契約）に合うかを確かめる。
      合う場合だけそのplugin rootへ移り、それ以外は起動開始時のplugin rootを使い続ける。
   4. 最後の独立したレビューの後に統合中に加わった変更（merge後の検証失敗の是正など）は、変更箇所と、変更した値や契約を作る側・使う側・受け渡しについて、変更後のHEADで成功した検証と照らし合わせる。
      再レビューを省いた変更では、変えた定義・文言・構成の変更前の値から利用側を自分でたどり、提出された検証範囲と比べる（契約の変更が無ければ繰り返さない）。
8. 受領を確定する前に、自分の既存の作業記録（引き継ぎ記録、進捗記録、作業契約）から、このレーンかそのWIに関係する未処置の中継（例: 成果物の所在を別のレーンへ伝える）と後続の条件（例: 公開後の観測の再開条件）を探し、ここで実施するか、担当と再開条件を記録してから確定する。
9. 受領条件か意味確認が成り立たなければ、観測値を同じthreadへ返して是正を求める。
   受理した場合は、今回の`agent_message_path`を既存の受領記録に保ち、次の再統合で使う。
10. 受領を確定し、資源の利用を終えたレーンは、公開と共有資源の条件を確かめてから回収する。
    公開中の単位に含まれるレーンは、その単位の検収結果を公開担当から受け取るまで回収を待つ。
    公開の検収と受領は`agent-toolkit:process-wi/references/process-wi-lane-resources.md`「レーンworktreeの扱い」手順1に従う。
    合成群の共有資源は`agent-toolkit:process-wi/references/lane-receipt.md`「統合キュー」の回収条件で判定する。
    これらの条件を満たすレーンは、無関係なレーンの終了や公開を待たずに回収する。
    回収は`atk lane delete --lane <レーン識別子>`で行う（`agent-toolkit:process-wi/references/process-wi-lane-resources.md`「レーンworktreeの扱い」）。
    公開工程へは、`agent-toolkit:process-wi/references/process-wi-publishing.md`冒頭の開始条件が成り立ってから進む（再送と是正のレーンも同じ）。

返す報告に含める項目: 受領した返却と判定（差し戻しと理由を含む）、送った継続の指示、保存したUWI、統合結果（`phase: finalized`と統合後のHEAD）、手順8の中継と後続の条件の処置、未達と再開先。

<!-- return-contract:lane-integration:start -->
<!-- 生成元: skills/delegate/roles/lane-integration.subagent.md「出力」。手動編集しない。 -->
### 統合の返却契約

`今回変更したエージェント向け文書`には、統合先worktreeで`atk run-script agent-doc-changes -- <統合前HEAD> <統合後のHEAD>`を単独実行し、終了コード0で取得したJSON配列を使う。
統合前HEADは、このレーンの短い更新の直前の統合先HEAD（所有登録の`.integration.new_base`、mergeしなかった場合は`.integration.verified_base`）とする。
`マージなし`の場合は空配列とする。
`累積で変更したエージェント向け文書`には、今回分と前回までの累積の重複のない和集合を使う。
前回までの累積は初回だけ空とする。
再統合では、委譲元が保つ前回受理済みの`agent_message_path`から累積欄を取得し、旧形式では`変更したエージェント向け文書`欄を累積として使う。
交代時も同じ原本を使い、取得できない時は回収を委譲元へ求める。

次の固定形式のみで結果を返す。

```text
統合完了
統合後のHEAD: <7文字以上の一意な短縮OID>
保存した計画ファイル: <["計画ファイル名",...]形式のJSON配列。公開の時点で計画なしで進行中のレーンは[]。入力と同じ順序で重複なし>
adoptしたWI: <ファイル名のASCIIカンマ区切り。無い場合は「なし」>
rejectしたWI: <ファイル名のASCIIカンマ区切り。無い場合は「なし」>
adoptを延期したAWIとcommit: <[{"awi":"AWIファイル名","commit":"7文字以上の一意な短縮OIDまたは実装差分が無い場合の空文字列"}]形式のJSON配列。無い場合は[]>
今回変更したエージェント向け文書: <["リポジトリ相対パス"]形式のJSON配列。無い場合は[]>
累積で変更したエージェント向け文書: <["リポジトリ相対パス"]形式のJSON配列。無い場合は[]>
```

`agent-toolkit:delegate/references/subagent.md`「返却形式の受け渡し」に従う。
<!-- return-contract:lane-integration:end -->
