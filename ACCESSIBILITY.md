# アクセシビリティ

対象は`atk serve` のWeb画面、`atk` などのCLI、dotfilesユーザー向けドキュメントである。

## 確認したこと

2026年11月26日に、Linux x86-64でdotfilesの `7a7f1250c` 時点の実装を確認した。

| 対象 | 環境と結果 |
| --- | --- |
| `atk serve` のWI一覧と詳細 | 隔離したテストデータをChromium 159で表示した。1280×800での通常表示とブラウザーの400%拡大（表示幅320 CSS px）で、Tabで一覧の項目に移動し、Enterで詳細を開き、Escapeで閉じて元の項目に戻れた。ページ全体の横スクロールは発生しなかった。PlaywrightのARIA snapshotで、項目のリンクと「詳細」ダイアログの名前・構造を確認した。 |
| `atk --help` | Python 3.15.2で `NO_COLOR=1` を指定し、TTYとパイプで使い方とサブコマンドを確認できた。両出力に端末のエスケープ文字はなく、改行形式を除き同じだった。 |

## 既知の障壁

確認した操作では妨げになる障壁は見つからなかった。

## 障壁を報告する

[Issue作成画面](https://github.com/ak110/dotfiles/issues/new/choose)で、アクセシビリティの障壁の報告フォームを選ぶ。

目標とする基準と見直しの契機は、[アクセシビリティの共通方針](https://github.com/ak110/.github/blob/master/policies/accessibility.md)を参照する。
