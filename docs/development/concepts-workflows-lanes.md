# 確定済みの方針・意向: レーンと工程

## process-wiとレーン

2026年11月15日〜17日のユーザー回答による所要時間の原則3時間は、公開と反映の実績と比べる目標である。
回答済みUWIを先に扱い、着手可能な通常AWIはWI名の古い順に処理する。
選定した全件を完遂して終了する。
着手後の対象削減、品質工程の省略と時間都合の次回送りは採らない。

着手後の更新と処理中の不良の方針は[WI選定と処理](concepts-wi-processing.md#wi選定と処理)にある。
WIの追加は`agent-toolkit:process-wi/SKILL.md`「処理中の取り込みと追加」、状態遷移は`agent-toolkit:manage-wi/SKILL.md`「状態遷移」が定める。

`agent-toolkit:atk-mode`の作業`add-awi-by-user`と`agent-toolkit:atk-mode`の作業`process-wi`を起動したセッションでは、成果物種別を制限する指示が対象とする作業・工程・主体の範囲内で、その制限を適用する。
限定範囲外の是正には通常の依頼範囲・認可・確認要否を適用する。
対象名の変更、修正を求める表現、主題の変化は、AWI投入専用のセッションへ直接実装の権限を加えない（2026年9月21日、ユーザーの発話）。

## 工程と検証の名前

2026年12月7日、ユーザーは手元で長く検証する前提を疑うよう是正し、QCDを踏まえた最善の手順か、その場でQCDに基づいて最善の手順を選べる形を求めた。
共通の比較は`agent-toolkit:publish-changes/SKILL.md`「検証とCI」、dotfilesの既定は`.claude/skills/develop-dotfiles/SKILL.md`「統合の最終検証」、候補のCIを待つ条件の根拠は[公開工程の検証](design-release-verification.md#検証)にある。
同日、統合した変更を`origin/develop`へ入れずに溜めていたことをユーザーが指摘し、常駐のprocess-loopは統合先へのpushをリリースの便まで待たずに統合のたびに行い、リリースだけを便で決める形にした。
単回のprocess-wiは選定全体のレーンが完了してから公開する。
現行規定は`agent-toolkit:process-wi/SKILL.md`「公開の時機と単位（オーケストレーターの判断基準）」にある。

## 計画ファイルの体裁の扱い

計画ファイルは内部資料であり、人間の承認対象にしない。
協調モードではユーザーがエージェントへ直接依頼し、`agent-toolkit:write-plan/SKILL.md`の要否をエージェントが判断する。
