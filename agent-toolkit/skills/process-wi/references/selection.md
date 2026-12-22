# 選定とレーン配分

処理可能なAWIの抽出、レーンへの配分、所有登録の準備手順を定める。

## 選定

- 候補は次のコマンドで取り、標準出力をファイルへ保存して`atk run-script pick-wi-check`の`--candidate-file`へ渡す（選定原本の生成・追加・再開・移管もこのスクリプトで行う）。
  CodexとAntigravityでは、長い出力の代わりに保存先の案内だけがファイルへ届くので、単独で呼び、示された保存先を渡す。
  新しく着手できるのは、`ready`が`true`で`state`が`inbox`のものだけである。
  単回の実行の初回だけ、`--snapshot-output <開始時集合のJSON>`を足して、開始の時点の集合を残す。

  ```sh
  atk wi list --jsonl --state=processable --selection-candidates --target-repo=<対象の作業ツリー> --target-branch=auto --pull
  ```

  process-loopの登録全体では、`--target-repo`と`--target-branch`の代わりに`--configured-repos`を付け、結果を`target_repo`（系統の登録があれば`target_branch`も）で分ける。
- 割り当ての順、ツールのWIを入れる基準、`priority`が`high`・`low`のAWIの扱いは、`agent-toolkit:process-loop/references/judgments.md`「選定」に従う。
  `low`のAWIで新しいレーンを作るか、稼働中のレーンへ足すかは、`normal`のAWIと同じく本書「レーン分けと配分」で決める。
- 上流依存が未解消の項目は`atk wi set-dependencies`と`atk wi return-to-inbox`で差し戻し、リポジトリ移動済みの項目は`atk wi edit`で`target_repo`を更新してから候補へ含める。
- `atk lane create`は割り当てと同時に着手する。
  オーケストレーターは作成前に、作業場所が別でも対象リポジトリの開発手順で開始時の基点と公開CIの条件を確かめる。
  `not_started_wis`は割り当てに残すが、示された理由が解けるまで着手させない。
  `dropped_wis`は別の会話か場所で処理中なので担当に渡さない。
  既に処理中の項目は状態を戻さず再開する。

## レーン分けと配分

- 公開へ進めない場所ではマージ用AWIを選ばない。
  取り込む側は同じ`merge_branch`を持つ未終了の全件を同じレーンに割り当てる。
- 取り込むだけのマージ用AWIは、同じ取り込み先の全件を、稼働中のレーンと重なるものも含めて1つの統合レーンへまとめる。
  実装もレビューも済んでいて、待たせるほど競合だけが増えるためである。
  統合レーンの起動後に届いたマージ用AWIは、次の統合レーンにまとめる。
- ほかのAWIは、1レーンに8〜12件を1組としてまとめる。
  レーンごとの費用は件数にほぼよらず、1〜2件のレーンは1件あたりの使用量が9件以上のレーンの約5倍だったためである。
  稼働中のレーンがある間は、着手できる未割当が8件に満たなければ、新しいレーンを作らずに追加を受けられるレーン担当（`exec`）へ加える。
  マージ専用などの`lane-run`に通常のAWIは足さず、追加先がなければ件数か稼働状況が変わったときに再判定する。
  急ぎの修正、マージ用AWIの統合レーン、待つほど競合が増える変更、`high`のAWIは、8件未満でも別レーンにしてよい。
- 書き込む範囲が重なるAWIは、最も多く重なるレーンへ束ねると競合が減る。
  ただし重なりは、割り当てや統合を待つ理由にしない（別の場所のレーンに任せる1回の見送りは`agent-toolkit:process-loop/references/judgments.md`「選定」に従う）。
  ほかのレーンの統合を待つのは、先行の成果がないと実施できないAWIだけである。
- 多くのファイルを変えて待つほど競合が増える変更は、重なるほかの変更より先に割り当て、先に統合する。
- 優先順序や先行着手の判断理由は必要に応じ`atk wi process-loop judgment lane-reason`へ簡潔に残す。

## レーンの準備

- 専用worktreeでは共有Git設定やフックを書き換える初期化を避け、検査に要る依存と設定だけをそろえる。
- 方針確認の対象（`agent-toolkit:draft-wi/references/awi-specification.md`「方針確認の印」）で未合意のAWIは実装へ直行させず、通常の`exec`へ渡して方針を確かめる。
- レーンごとに独立した作業用worktreeとbranchを用意し、`所有登録`（`lane-run`または`pick-wi-check`の出力）と`引き継ぎ記録先`を揃えてレーン担当へ渡す。
