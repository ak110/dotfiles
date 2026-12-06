# dotfilesのprocess-wiの所要時間と完了条件

dotfilesのWIを処理する担当は、WIごとに取り込みから反映検収までを計測し、遅れている工程の改善に使う。
時間目標を見直す時は原則2（`agent-basics:quality-principles/references/qcd.md`）に従う。

## 所要時間と完了条件

本リポジトリのWIは、選定（取り込み）から、そのWIを含む公開の反映検収までを原則180分以内に収める。
別cwdのall-reposのオーケストレーターにも適用する。
選定規則は`agent-toolkit:process-wi/references/orchestration.md`に従う。

各WIの実装・必要な品質確認と、そのWIを含む公開のCI・反映を検収した時点を計測の終点とする。
選定と統合は公開待ちでも続ける。
着手後は選んだ全件と必要な品質工程を保ち、完遂する。
目標と反映検収までの実績を比べ、超過した工程と原因を記録する。
繰り返す遅れや削れる負担のうち、改善策があり未登録の問題をAWIにする。
既存WIが扱う問題はそのWIへ追記する。
進行中の残件にも有効な改善は、必要な品質を保った上で、追加の作業と短縮できる待ちを比べて着手時機を決める。

レーン数の上限と費用の要件は`agent-toolkit:process-wi/references/orchestration.md`「レーン分けと配分」が定め、本書では変えない。
その枠内で配分と順序を比べ、独立準備・先行レビュー・共有検証と成功再利用により、選んだ仕事を効率よく処理する。
同じホストで把握している方式・性能の全量比較も共有実行枠を占める有限資源として配分に含める。
この処理のオーケストレーター（単回実行ではprocess-wiのメイン）が起動する計測は必須検証と重ならない時間へ置く（`.claude/skills/develop-dotfiles/references/verification-execution.md`「検証コマンドの実行」）。
別セッションが起動元の計測は制御できるとみなさず、その計測の担当と合意した空き時間で行う。
内部担当の読み取り・実装・レビューを合わせた同時数Cは資源・サービス・総費用から選ぶ。
マシン全体で作業中の委譲先の数は、役割を問わずagents_serverの上限（`atk config`の`agents_concurrency`。初期値は論理CPU数×2.5）で起動時に制限されるため、レーン担当と評価用担当を含めた合計がこの上限を超えるCを見込みに使わない。
進行中の30分点検では、残量・実測速度・待ち・依存を比較し、上限内で構成を見直す。
計測範囲は`.chezmoi-source/dot_claude/docs/session-review-dotfiles.md`「セッションの所要時間目標」に従う。

## 所要分析の基準値

振り返りでWI処理の所要を比較する時は、`docs/development/design-session-review-materials.md`「所要分析の基準値」を使う。
