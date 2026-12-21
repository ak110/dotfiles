# 画面の部品と機械検査の設計記録

[設計記録の索引](design.md)

`atk serve`の画面で、間隔・整列・処理中と失敗の表示を画面ごとに書かず、共通の部品に持たせるための記録である。
作成と検収の手順は[画面の作成と検収](design-serve-ui-acceptance.md)と`.claude/skills/develop-dotfiles/references/browser.md`「画面の作成と検収」にある。
本書は同じ作業の工程2（WI 20261221-011709-002.md）で作り、工程3（WI 20261221-011709-003.md）で全画面を移す。

## 作り直した理由

2026年12月20日の「ファイル名をコピー」は、共通関数`attachScrollEdges`が作る「先頭へ」「末尾へ」の群（`span.scroll-edges`）の外に置かれた。
外側の容器には間隔の規則がなく、実測でコピー→先頭へが0px、先頭へ→末尾へが4pxだった。
当時のCSSにはmargin 176か所・padding 142か所・gap 108か所があり、操作群の容器は9種類以上、JSによる`style`の直接操作は12か所あった。
間隔を群の境界ごとに画面の側で決められる構造が残る限り、規範を足しても同じ型の不具合が続くと判断した。

## 基盤の選定

2026年12月21日に候補を比べ、標準のHTML・CSS・JSに自前の小さな配置部品と機械検査を足す案を採用した。
試作と実測は委譲元のセッションの一時領域（`ui-foundation.md`と試作一式）で行い、要点を下に残す。

| 候補 | 判定 | 理由 |
| --- | --- | --- |
| 標準のHTML・CSS・JS＋自前の部品と検査 | 採用 | ビルドも依存も要らない。入れ子の操作群を`display: contents`で1つの群に畳めるため、群の境界で間隔がずれない。既存のトークンと試験の選択子をそのまま使え、画面ごとに段階的に移せる |
| Web Awesome 3（無料版） | 次点 | 部品は揃うが、試作のダイアログ1つで88ファイル・gzip約100KB（当時のstatic全体の約6割）を読み込んだ。Shadow DOMの部品と既存のCSS・テーマの並存、2〜6週ごとの版とCSS partの改名への追従が重い。入れ子に既定のクラスを付けると間隔が8px・16pxにずれた |
| Tailwind CSS v4 | 却下 | 本番ではビルド工程が要る。JSで組み立てたクラスはCSSに生成されず黙って崩れた（試作で間隔0px）。間隔の数値を使う箇所ごとに選ぶ判断も残る |
| UnoCSS runtime | 却下 | Tailwindと同じく間隔の数値を箇所ごとに選ぶ判断が残り、本番の利用例が見当たらなかった |
| Pico CSS・Shoelace | 却下 | 保守が終わっている（Shoelaceの後継はWeb Awesome） |
| Material Web | 却下 | 保守モード（2024年6月の宣言） |
| petite-vue・Preact＋htm | 却下 | 更新が止まっているか、既存の命令的なDOM構築の全面的な書き換えになる |
| Lit・Alpine.js | 保留 | 部品を作る基盤やリアクティブ層で、間隔・整列の問題は解かない。状態を持つ部品が要ったときに改めて比べる |
| Open Props | 却下 | 中身はトークンだけで、既存の`--space-*`などと役割が重なる |

試作の実測（Chromium）では、採用案で操作群が1280幅・320幅とも8px等間隔になり、320×640の保存失敗のダイアログは文が枠の幅で折り返してスクロールなしで読めた。
試作で次の2つの不具合が見つかり、どちらも部品の側で防ぐ。

- 全要素の`margin: 0`のリセットはダイアログの中央寄せ（`margin: auto`）を消す。
  部品の`ui-dialog`が`margin: auto`を持つ。
- 処理中にボタンを`disabled`にするとフォーカスが`body`へ落ちる。
  処理中は`aria-disabled`で受け付けを止める規約にした。

未確認の範囲: 試作の実測はPlaywright同梱のChromiumだけで行い、Firefox・WebKit・Windowsの実ブラウザーとスクリーンリーダーの読み上げは試していない。

## 層の構成

全てのCSSを`@layer reset, tokens, base, vendor, primitives, components, screens`のどれかに入れる（宣言は`static/app.css`の先頭）。
後の層ほど優先され、詳細度は同じ層の中でだけ比べられる。

| 層 | 置くもの | 間隔（margin・padding・gap） |
| --- | --- | --- |
| `reset` | 部品で`hidden`属性を常に有効にする規則など | 書ける |
| `tokens` | `:root`の色・余白・文字のトークン | 書ける |
| `base` | 要素の既定（`body`・`button`・入力欄・チェックボックスなど）。部品と画面の指定より優先度を下げる | 書ける |
| `vendor` | 外から取り込む見た目（pygmentsのコードの色付け、Mermaidの図のstyle要素）。静的資産の画面の指定には使わない | 検査の対象外（静的資産の外で生成する） |
| `primitives` | 配置部品（`static/app_ui.css`） | 書ける |
| `components` | 状態や見た目を持つ部品（`static/app_ui.css`）、全画面で共有する部品（`static/app.css`のボタンの種類・見出し・ヘッダーとナビなど）、描いた文書と発話の部品（`static/app_markdown.css`・`static/app_events.css`）、画面に固有の見た目（`static/app_<画面>.css`の色・文字・形） | 共有の部品のファイルだけが書ける（下記「機械検査」） |
| `screens` | 画面に固有の指定（色の意味、表示の切替など） | 書けない |

工程2では、部品へ移していない画面の従来の指定を移行用の層`legacy`（`base`と`primitives`の間）に包んだ。
従来のCSSを層の外に残すと、層の外の規則は全ての層に勝つため、部品の指定が従来の要素向けの規則（`button`の余白など）に負ける。
工程3で全画面を移し終えたため、`legacy`を宣言から除いた（下記「工程3の移行の記録」の「最終工程」）。

Python側で生成するCSSと、描画の後に図へ埋め込まれるCSSは`vendor`へ入れる。
層の外の規則は全ての層に勝つため、1つでも残ると層の優先順が崩れる。

- コードの色付け（pygments）の規則は、`shell_routes.served_css()`が`/static/app.css`の末尾で`@layer vendor`に包む。
  層化の直後はこれが層の外に残り、`pre { line-height: 125% }`が`/sessions`の発話の`pre`の行の高さを30.6pxから22.5pxへ縮めた（UI/UXレビューで発見）。
- Mermaidが図のSVGに埋め込むstyle要素は、`plans_preview.js`の`placeDiagramStylesInLayer`が描画の直後に`@layer vendor`で包む。
- 2026年12月21日に洗い出した範囲では、ほかに層の外のCSSを出す経路はない。
  `index.html`にstyle要素はなく、`static/*.js`はstyle要素の生成・規則の挿入・構築したスタイルシートを使わない。
  画面に出すMarkdownの描画（`wi_presentation.MARKDOWN`、計画の`rendering.py`）は生のHTMLを通さない（`html: False`）。

`vendor`は`legacy`のあった位置（`base`の後、`primitives`の前）に置いた。
2つとも層化の前は画面の指定より優先度の低い位置にあり、部品と画面の指定がこれらに勝つ順序を保つ。

## 部品の一覧と使い方

画面の側は、要素の役割に合う部品のクラスを付け、並べる順序だけを書く。
合う部品がなければ画面の側で間隔を補わず、`static/app_ui.css`の部品を足すか広げる。

| 部品 | 役割 | 使い方 |
| --- | --- | --- |
| `ui-stack` | 縦の積み重ね。子の間隔を`--space-3`でそろえ、子の外側の余白を消す | 区画や本文の段落の並び。詰めるときは`data-density="compact"`（`--space-2`）、帯の中の行のようにさらに詰めるときは`tight`（`--space-1`）、区画どうしを離すときは`loose`（`--space-5`）、自分の余白と罫線を持つ行（`ui-row`・`list-row`）を間を空けずに積むときは`flush` |
| `ui-cluster` | ラベルや状態の印の横並び。折り返す | 操作を含まない情報の並び。同じ行の項目の間を広げ折り返した行の間を詰めるときは`data-density="loose"`、全て詰めるときは`compact` |
| `ui-pinned-status` | 待つ間の状況の文。高さを取らず、読む位置によらず表示域の先頭近くに見せる | process-loopの場所の切り替え中の文 |
| `ui-actions` | 操作群。子の間隔を`--space-2`でそろえ、折り返す。子の`ui-actions`は`display: contents`で外側の群に畳む | 同じ対象への操作をまとめる。右寄せは`data-align="end"`。共通関数が操作を足すときも、この群の中へ入れ子の`ui-actions`として足す |
| `ui-split` | 読む内容と操作の組。最初の子が残りの幅を使い、最後の子を行末へ寄せる | 失敗の理由と再取得のボタン、見出しと操作など。大きさの違う文字（見出しと補助の値）を基線でそろえるときは`data-align="baseline"`、狭い幅で折り返した後ろの子を行頭から並べるときは`data-narrow-start` |
| `ui-notice` | 通知。`data-tone`（`error`・`warning`・`success`）で色を決め、文は枠の幅いっぱいに折り返す | 文は`span.ui-notice-text`（改行を保つ）。閉じる操作は`button.ui-notice-dismiss`を文の前に置き、右上へ回り込ませる。画面の見出しの下に全幅で出す帯は`data-band`。`ui-panel`の直下では見出しと前後の内容から同じ間隔で離れる |
| `ui-notice[data-pinned]` | スクロールする領域の上端に留める通知。領域より高い時だけ通知の中をスクロールし、高さ30rem以下の画面では流れの中に置く | ダイアログ本文の操作結果 |
| `ui-dialog` | ネイティブの`<dialog>`を使うダイアログ。`ui-dialog-header`・`ui-dialog-body`・`ui-dialog-footer`の3段で、本文だけをスクロールする。幅は`data-size`（既定42rem、`wide`、`reading`）。高さ30rem以下の画面では全体を1つのスクロール領域にする | `showModal()`で開く。Escapeで閉じると開いた操作へフォーカスが戻る。閉じる操作は`ui-dialog-close`。操作欄の子は`data-start`（行頭に留める）・`data-end`（行末へ寄せる）で分ける |
| `ui-page` | 画面の本文の列。幅の上限・左右の余白・上下の余白を持つ | 作業の画面は`data-width="task"` |
| `ui-panel` | 枠で囲んだ区画 | 表を端まで広げるときは`data-flush`、その中で文や操作を区画の余白に置くときは`ui-inset`。画面の主な区画で本文の列と同じ余白を取るときは`data-size="page"`。区画の見出しの行は`ui-panel-head`で下の内容から離す |
| `ui-divided` | 前の内容と罫線で区切る区画 | ダイアログの中の編集・回答の欄 |
| `ui-field` | 入力欄とラベル・補足・誤りの文の縦の組 | 条件の欄、登録の欄。広い幅でラベルを左の列に置くときは`ui-field-inline`を重ねる |
| `ui-field-grid` | ラベルの列と値の列の格子。列の幅は使う側が決める | 設定のホストごとの値 |
| `ui-fieldset` | 枠を持たない入力のまとまり（`fieldset`）。見出し（`legend`）を中身に付ける | 広い幅で見出しを左の列に置くときは`data-inline-legend`、前のまとまりから離して続けるときは`data-separated` |
| `ui-subsection` | 区画の中で小見出しを持つまとまり。前の内容から離し、小見出しを中身に付ける | 設定の項目の中の小見出し |
| `ui-grid` | 同じ幅の欄を折り返して並べる格子 | 欄の最小幅は`--ui-grid-min`。広い間隔（`--space-4`）は`data-density="loose"` |
| `ui-list` | 記号の無い一覧 | `ui-stack`と組み合わせる |
| `ui-row` | 一覧の1行。上下の余白と、行の中の項目の間隔を持つ | エージェントの木の行、利用枠の枠の行、サブエージェントの行 |
| `ui-indent` | 木の深さの字下げ。自身か祖先の`data-depth`（5以上は5）だけ行頭を空け、幅の20%で頭打ちにする | エージェント・セッションの木。行の余白の後ろから字下げするときは`data-inset` |
| `ui-rail` | 入れ子の項目を示す行頭の線と余白 | 子のエージェント、利用枠の対象ごとの枠の行 |
| `ui-separated` | 区切りの記号「·」で並べる情報。狭い幅では1項目1行で積む | セッションの記録の補足 |
| `ui-disclosure` | 開閉の欄。開いた中身を見出しと後ろの内容から離す | エージェントの操作の詳細 |
| `ui-disclosure-row` | 開閉する一覧の行。見出しの行（`summary`）と中身（`ui-disclosure-row-body`）の余白を持ち、中身を開閉の印の後ろから字下げする | 設定の項目の行。狭い幅で見出しの2行目に回る値は`ui-disclosure-row-line` |
| `ui-band` | 画面の見出しの下に続く状況や操作の帯。行の間を狭く取り、本文との境に罫線を引く | process-loopの状況の帯、利用枠の公式のリンクと再取得 |
| `ui-section` | 帯の下に続く区画。上下に同じ余白を取る | process-loopの概要と指示 |
| `ui-toolbar` | 本文の上の操作の帯 | セッションの読む操作の帯 |
| `ui-overlay` | 本文の上に重ねて開く欄。中身は本文の列と同じ左端から始める | process-loopの介入の欄 |
| `ui-bar`・`ui-bar-tail` | 一覧や本文の上の1行の帯と、行の外へ出した続きの文 | 選択の状態の帯、サブエージェントの行 |
| `pane-item-head` | 題をリンクとして項目の外（直前）に置く一覧の行の題 | セッションの一覧。続く項目を上余白なしで付けるときは`data-joined` |
| `ui-reach-up` | 狭い画面で、開閉の見出しを押せる範囲を前の要素との余白の分だけ上へ広げる（行の高さは変えない） | process-loopの介入の見出し |
| `ui-segmented` | ラジオボタンの組を1つの枠にまとめた切替 | WIの表示モード |
| `ui-search` | アイコンを先頭に重ねた検索欄 | `<search class="ui-search">`の中にアイコンと入力欄 |
| `ui-table` | 行と列の表。先頭の列と表の上の帯（`ui-table-bar`）を同じ字下げにそろえる | 見出しは`ui-table-head`、行は`ui-table-row`。狭い幅で段に組む表は`data-stack-narrow` |
| `ui-meta` | 見出しと値の組（`dl`） | 項目ごとに縦に積むときは`data-layout="items"`、項目ごとに見出しと値を1行に並べて詰めるときは`inline-items`、全ての項目を1行に並べて折り返すときは`row`。背景で囲むときは`ui-box` |
| `ui-tile` | 枠で囲んだ1件分の行 | 添付のファイル |
| `ui-summary` | 開閉の見出しを文字の操作として見せる | 狭い幅の「その他の操作」 |
| `ui-toast` | 画面の右下の操作の通知 | スクロール領域（縦のflex）の最後の子に置く。文は`ui-toast-message`、閉じる操作は`ui-toast-close` |

`app.css`の共有の`form-actions`は、フォームの末尾で入力から離し、行頭に置く補足や操作（`form-actions-start`）の後ろの操作を行末へ寄せる。
吹き出し（`data-tooltip`）は、アイコンだけの操作（`button`・`a`）ではポインターを載せた時とキーボードのフォーカスで開く。
フォーカスできる値（`tabindex`を持つ`button`・`a`以外の要素）では、タップでも読めるようポインターの種類によらずフォーカスで開き、値の行頭にそろえる（利用枠の従量課金の使用額の円の目安）。

処理中の操作は`common.js`の`setBusy(button, busy)`で表す。
`aria-busy`と`aria-disabled`を付け外しし、`disabled`は使わないため、押した操作にフォーカスが残る。
`ui-actions`・`ui-split`の中のボタンは、処理中に文言の色を透明にして同じ位置に回転の印を重ね、外寸と位置を変えない。
クリックの処理は`aria-disabled="true"`の間の操作を無視する。
文言を「再取得中」などに差し替えると幅が変わるため、処理中であることを文で伝えるときは操作の外の状態表示（`role="status"`）に書く。

例（WI詳細の見出しの操作群）:

```html
<div id="detail-scroll-actions" class="ui-actions" data-align="end">
  <button id="detail-copy" class="button-secondary browse-icon-action" type="button" aria-label="ファイル名をコピー">…</button>
  <!-- attachScrollEdgesが「先頭へ」「末尾へ」を<span class="ui-actions">で足す -->
</div>
```

## 機械検査

`agent-toolkit/agent_toolkit/_testing/serve_layout_guard.py`が静的資産の全件を読み、次を違反として数える。
試験は`agent-toolkit/agent_toolkit/_atk/serve/assets_layout_guard_test.py`で、通常の`pytest`とpyfltrの試験で動く。

- 間隔（margin・padding・gap）を書けるのは、共有の部品のファイルの層`reset`・`tokens`・`base`・`primitives`・`components`だけである。
  共有の部品のファイル（`SHARED_PART_FILES`）は`app.css`・`app_ui.css`・`app_markdown.css`・`app_events.css`である。
  画面のファイル（`app_<画面>.css`）は層によらず、共有の部品のファイルでも`screens`と層の外では、間隔を書けば違反になる。
  画面のファイルは部品のクラスを選んで並べ、色・文字・形（棒の長さや太さなど要素自身の寸法）だけを書く。
- IDセレクターを含む規則での配置（margin・padding・gap・position・inset・display・grid・flex・整列・順序・寸法）。
  全ての層で数える。
- JSでの`style`の直接操作（`.style`、`setAttribute("style")`、文字列の`style=`）と、HTMLの`style`属性。
- JSで層の外へ規則を足しうる書き方（style要素の生成と文字列、`insertRule`、`adoptedStyleSheets`、`new CSSStyleSheet`）。

同じ試験の`test_served_css_has_no_rule_outside_layers`は、pygmentsを含めて配信するCSSの全体に、層の外の規則が無いことを確かめる。
実行時に足される規則（Mermaidの図など）は、`browser_plans_test.py`の`test_same_mtime_rewrites_refresh_plan_preview`が図を描いた後に確かめる。
文書の全てのスタイルシートの最上位の規則が層に入っていることを`UNLAYERED_RULES_SCRIPT`で調べる。

UI/UXレビューは、層化の前の版とcomputed styleを比べる常設の試験も提案した。
常設はせず、見た目を変えない変更の検収で一時的に比べる手段にとどめた。
理由は次のとおりである。

- 原因の型（層の外の規則）は、上の静的検査と実行時の検査で直接止められる。
- 常設すると、旧版のCSSを履歴から組み立てる仕組みと、画面と状態ごとの基準値を持ち続ける必要がある。
  工程3では見た目を意図して変えるため、移行のたびに基準値の更新が要り、差の多くが意図した差になる。

一時的な比較の方法は次のとおりである。
`.claude/skills/develop-dotfiles/references/browser.md`「手動検証の公開操作」の`fixture`の形式で起動する。
Playwrightで`/static/app.css`の応答だけを旧版の連結に差し替える（`git show <基点>:…/static/<各CSS>`と`plans.read_pygments_css()`）。
同じ画面の表示中の全要素について、`getComputedStyle`の全プロパティーと外寸を比べる。
工程2の修正では、`/sessions`で会話を選んで発話を表示した状態と、`/process-loop`で記録を開いた状態を比べた（process-loopは`browser_process_loop_test.py`の合成記録にコードブロックを足した）。
1280幅・390幅とも、全プロパティーで差がなかった。
層の外にpygmentsを残した版では、上の行の高さの差を検出した。

工程3の後の実行レビュー（01725d27）で、検査が層だけで判定していたため、画面のファイルの層`components`に書いた画面固有の間隔（5ファイル・約50宣言）を数えない抜け道があると指摘された。
検査を上のとおりファイルで分ける形に広げ、画面のファイルの間隔を全て部品へ移した。
経緯は下記「工程3の移行の記録」の節「画面のファイルの間隔」にある。

違反を例外として許す一覧は持たず、試験は違反が1件もないことを求める。
違反は部品を使うか部品を広げて解消する。
`uv run --frozen python -m agent_toolkit._testing.serve_layout_guard`で違反を1行ずつ表示できる。
工程2から工程3の途中までは、部品へ移していない画面の既存の違反を許可リスト（`assets_layout_guard_allowlist.txt`、工程2の時点で555行）で固定し、画面を移すたびに縮めた。
全画面を移して0行になったため、許可リストと縮める操作（`--shrink`）を除いた。

同じ試験の`test_static_assets_use_only_declared_layers`は、静的資産が`app.css`の宣言にある層だけを使い、`vendor`を`plans_preview.js`（Mermaidの図）だけが使うことを確かめる。
宣言にない層の名前を使うと、その層は宣言済みの全ての層より優先され、層の順序と違う結果になる。

実ブラウザーの試験では、同モジュールの`ACTION_GAPS_SCRIPT`で表示中の操作群ごとに、入れ子を畳んだ操作の並びと隣どうしの間隔を測る。
操作群を変えた画面の試験は、この結果で間隔が全て等しいことを確かめる。

## 移行済みの要素

| 要素 | 移した内容 | 試験 |
| --- | --- | --- |
| WI詳細の見出しの操作群（コピー・先頭へ・末尾へ） | `#detail-scroll-actions`を`ui-actions`にし、`attachScrollEdges`は呼び出し元が`ui-actions`のとき入れ子の`ui-actions`で足す。IDセレクターでの配置を除いた | `browser_wi_copy_test.py`の`test_detail_header_actions_are_one_evenly_spaced_group`（1280×800・320×640で8px・8px。1280×800では閉じる操作までも8px） |
| WIのダイアログの通知（詳細・登録・削除の`*-alert`・`*-status`） | `.dialog-message`を`ui-notice[data-pinned]`にし、閉じる操作を回り込ませた。文の高さの上限（`30svh`）を除いた | `browser_wi_detail_failures_test.py`の`test_save_failure_notice_wraps_at_body_width_without_scroll` |
| 設定のホストごとの取得失敗と再取得 | 失敗の行を`ui-split`、全体を`ui-notice`と`ui-stack`にした。再取得中も行とボタンを残し、`setBusy`で処理中を示す | `browser_settings_hosts_test.py`の`test_host_retry_keeps_focus_and_size_while_reading`（320・1280幅で外寸・位置・フォーカスが変わらず、二重に送らない） |

部品そのものの約束（入れ子の等間隔、処理中の外寸とフォーカス、ダイアログの中央寄せと通知の折り返し、Escape後のフォーカス）は`browser_ui_components_test.py`が配信するCSSだけで確かめる。

移行前の実測は次のとおり。

- WI詳細の操作群は、1280×800と320×640のどちらでもコピー→先頭へ0px、先頭へ→末尾へ4pxだった。
- 320×640の保存失敗の通知は、文の幅が153px（通知の幅は231px）、文の高さが`30svh`の上限の192pxで、中をスクロールしないと読めなかった。
  改善受付181fbaa1の「192px」は、この高さの上限にあたる。
- 設定の再取得は、押すと失敗の行が読み込み中の間だけ消え、押したボタンからフォーカスが外れていた。
  再取得の後に続く自動の読み直しでも同じことが起きた。

## 残す指定と工程3への引き継ぎ

工程2の時点で次の指定を工程3へ引き継いだ。
工程3で全て移し終えた（下記「工程3の移行の記録」）。

- WI詳細の見出しの格子（`#screen-wi #detail-dialog .dialog-header`）と狭い幅で操作群を2段目へ送る指定は、見出しの部品化と合わせて工程3で移す。
- 設定の失敗表示の外側の余白（`#settings-content .settings-host-failures`の`margin-block`）は、設定の区画全体を`ui-stack`へ移すときに除く。
- `ui-dialog`はまだどの画面も使っていない。
  工程3でWI・計画・process-loopのダイアログを移すときに使う。

## 工程3: 画面と動的表示の棚卸し

2026年12月21日の`index.html`と`static/*.js`から、移す対象を画面ごとに洗い出した。
各画面に共通の見出し（`app-header`・`app-nav`・本文へ移動）と、読み込み失敗の帯（`#update-status`、`common.js`の`renderUpdateStatus`が画面の見出しの後か開いているダイアログの先頭へ移す）がある。

| 画面 | 本文の区画 | ダイアログ・重ねる欄 | JSが作る表示 |
| --- | --- | --- | --- |
| WI（`screen-wi`） | 操作の行（同期・新規追加・通知の有効化）、条件（表示モードの切替・検索・条件検索の格子・条件をクリア）、除外の警告、一覧の表（件数の帯・見出し・行・ページ送り・空の状態） | 詳細（見出しの操作群、メタデータ、本文、編集・コメント・採用と却下の欄、回答の欄、その他の操作）、新規追加、削除の確認、参照のWI（`wi_reference.js`が作り、重ねて開く） | 一覧の行と状態のラベル（`wi_list_render.js`）、添付の行（`wi_attachments.js`）、操作の通知（右下）、ダイアログ内の通知（`wi_feedback.js`）、返信の会話（サーバーが描く`uwi-*`） |
| 処理対象WI一覧（`screen-plans`） | 左の一覧（検索・本文の検索中・ファイルの行）、右の本文（見出し・コピーと先頭へ末尾へ・審査の表・図と図の元） | なし | ファイルの行（`plans.js`）、本文・審査の表・図（`plans_preview.js`） |
| process-loop（`screen-process-loop`） | 状況の要約、介入の欄（開閉）、概要・指示・記録のタブ | 介入の欄（本文に重ねる`process-loop-overlay`） | 状況の行・指示の一覧（`process_loop.js`）、介入の対象と結果（`process_loop_intervene.js`）、記録の発話（`session_event.js`） |
| エージェント（`screen-agents`） | ホストごとの区画、エージェントの木（入れ子の行・状態・指標・操作の詳細） | なし | 行と木の字下げ（`agents.js`） |
| セッション（`screen-sessions`） | 左の一覧（検索・木・行）、右の本文（見出し・記録内検索・表示の切替・先頭へ末尾へ・発話） | 参照のWI | 一覧の行と木（`sessions.js`）、発話・目次（`sessions_detail.js`・`session_event.js`） |
| 設定（`screen-settings`） | 検索、区画の切替、項目の行（開閉・ホストごとの値・入力・保存の結果・取得失敗と再取得） | 一時指定の欄 | 項目と入力（`settings_view.js`・`settings_parts.js`）、リポジトリ（`settings_repositories.js`）、一時指定（`settings_overrides.js`） |
| 利用枠（`screen-usage`） | 見出しと再取得、提供元ごとの区画（利用枠の行・進み具合の棒・目盛り・経過の印・根拠）、従量課金の区画 | なし | 行と棒（`usage.js`・`usage_display.js`）、従量課金（`usage_payg.js`） |

## 工程3の移行の記録

画面ごとに、操作群・通知・処理中・ダイアログを部品へ移し、画面のCSSは層`screens`へ移して間隔とIDセレクターでの配置を除く。
移行の前後は、合成データで起動した画面の全要素の`getComputedStyle`（余白・間隔・表示・寸法）を比べ、意図した差だけであることを確かめた。

### 共通の要素の既定

`body`・`button`・入力欄・チェックボックスの既定を層`base`へ移した。
`base`は`legacy`より下にあるため、画面の従来の上書きはそのまま勝ち、比較で差は出なかった。
旧来の通知の`notice`・`notice-*`は`ui-notice`と`data-tone`へまとめ、文の無い通知は枠も出さない（`ui-notice:empty`）。
読み込み失敗の帯は`ui-notice`と`ui-split`で組み、エージェントの画面だけ幅を狭めていた個別の指定（IDセレクター）を除いて全画面で同じ帯にした。

### WI

- 画面のCSS（`app_wi_list.css`・`app_wi_dialogs.css`）から`#screen-wi`を外し、層`screens`へ移した。
  間隔は`ui-page`・`ui-stack`・`ui-panel`・`ui-segmented`・`ui-search`・`ui-grid`・`ui-field`・`ui-table`・`ui-actions`・`ui-inset`が持つ。
- ダイアログ（詳細・新規追加・削除・参照）を`ui-dialog`へ移した。
  中の`form`・`article`は`display: contents`で、見出し・本文・操作がダイアログの格子の行（名前付きの行`header`・`body`・`footer`）に入る。
  帯（`#update-status`）が先頭へ差し込まれても行`banner`へ入り、本文の高さは確定したままになる。
- 詳細の操作欄は、「その他の操作」（`data-start`）と、編集・保存・採用の群（`data-end`）に分けた。
  移す前は欄の間隔が16pxで、群の中の8pxと違っていた。
  今は全て8pxである。
- 操作の通知（右下）は`ui-toast`にし、スクロール領域の末尾に`position: sticky`で置く。
  通知の高さの分だけ末尾の行を通知の上へスクロールできるため、JSで余白を測って`style`へ書く処理を除いた。
  末尾までスクロールした状態で消すと位置が戻される問題は、消す間だけ場所を残す`data-vacated`で防ぐ（`keepOperationNoticeSpace`）。
- 参照のWIを重ねて開く位置は、JSで親の枠の寸法を`style`へ書く処理をやめ、CSSのアンカー配置（`anchor-name`・`position-anchor`・`anchor()`）で親の枠に合わせた。
  ずらす量（1rem）と、ずらした後が読める大きさを下回るときにずらさない条件は、`clamp()`で同じ境界を表した。
  アンカー配置に対応しないブラウザーでは、参照は画面の中央に開く。
- 一覧から除外したファイルの警告は、一覧の枠の上辺に接していたため、枠の外の`ui-notice`にした。
- UI/UXレビューの所見2件を直した。
  - 保存失敗などの通知を閉じた後は、閉じる操作へ移る前に操作していた要素（入力欄・保存ボタン）へフォーカスを戻す。
    戻せないときだけ本文の領域へ置く。
  - 本文を下へ送ると、上端に留めた通知の上の余白（本文の上の余白）から下へ送った内容が透け、通知が見出しに接するように映った。
    留めた通知の上側を本文の背景色の影で覆う。
- Markdownの本文と返信の会話（`markdown-body`・`uwi-*`）の指定は計画・セッション・process-loopの本文の容器にも当たり、その画面の上書きと優先順が絡むため、それらの画面と合わせて移す（`app_wi_dialogs.css`の層`legacy`に残した）。

### 処理対象WI一覧

- 画面のCSS（`app_plans.css`）から`#screen-plans`を外して層`screens`へ移し、セッションの画面と共有する2ペインの閲覧の形（左の一覧・検索の帯・本文の見出し）を部品にした。
  左の一覧は`ui-sidebar`、検索の帯は`ui-sidebar-bar`、選択の状態の帯は`ui-bar`、本文の見出しと操作の組は`ui-masthead`、本文は`ui-document`である。
- 見出しの操作群（一覧へ・本文をコピー・パスをコピー・先頭へ・末尾へ）は`ui-actions`にした。
  移す前は群の中の間隔が4pxで、WIの詳細の操作群（8px）と違っていた。
  狭い幅では操作群を見出しの下の行頭から並べる。
- 左の一覧の空の状態は、一覧の幅に合わせて読み込み中と同じ余白（`--space-3`）にした。
  移す前は本文の列と同じ広い余白で、狭い一覧では文が押し込まれていた。
- 審査の表と図（サーバーが描く`review-*`・`diagram*`）は、描いた文書の部品として`app_markdown.css`の層`components`へ移した。
- 使われていなかった`host-badge`と、`display: contents`の画面の要素に当たって効果の無かった余白の指定を除いた。
- 一覧の行（`pane-item`）とアイコンの操作（`browse-icon-action`）はセッションの画面が上書きしているため、セッションの画面と合わせて移す（`app_plans.css`の層`legacy`に残した）。

### セッション

- 画面のCSS（`app_sessions.css`の前半）から`#screen-sessions`を外した。
  一覧の行の木・記録の補足・読む操作の帯・発話（process-loopの記録と共有）・サブエージェントの一覧は、画面に固有の表示の部品として同じファイルの層`components`に置き、表示の切替と色だけを層`screens`に置いた。
  画面のIDで適用先を限定しないため、process-loopの記録の発話にも同じ部品が当たる（監査役の発話の色分けも部品へ移した）。
- 一覧の行（`pane-item`）・アイコンの操作（`browse-icon-action`）・吹き出し（`data-tooltip`）・チェックボックスと名前の組（`display-option`）を`app_ui.css`の層`components`へ移した。
- 木の字下げと、サブエージェントの起動の深さの字下げは、JSで`style`へ深さを書く処理をやめ、行の`aria-level`と`data-depth`から層`components`の規則で決める。
  深さ8（サブエージェントは4）より深い行は同じ字下げにそろえる（木は従来も一覧の幅の20%で頭打ち）。
- 発話へ移動したときに読む操作の帯の下へ送る量は、JSで帯の高さを`style`へ書いてscroll-marginに足す処理をやめ、移動の処理（`scrollToEvent`）が帯の高さを引いて送る。
  今どの発話を読んでいるかの判定（`currentPosition`）も、帯の下端から発話のscroll-marginだけ離した位置を着地位置として同じ基準にした。
- 読む操作の帯は`ui-split`の中に、検索（入力欄・一致の件数と前後）・ユーザー発話の前後・表示の切替と先頭へ末尾への3つの`ui-actions`を置いた。
  移す前はユーザー発話の前後の間が4pxで、他の操作の間の8pxと違っていた。
  一致の件数と前後の移動は折り返しで離れないよう1つの塊（`reading-matches`）のまま8pxで並べる。
  狭い幅で折り返した行は、見出しの操作群と同じく行頭から並べる（移す前は2行目を行頭、3行目を行末にそろえていた）。
- 記録の補足は、狭い幅では1項目1行で積み、行頭に区切りの「·」を出さない（移す前は、折り返した行の先頭に「·」が表示されていた）。
- 選んだ記録が見つからないときの知らせ（一覧側と本文側）は、文だけの段落から`ui-notice`（`data-tone="warning"`）にした。
- `attachScrollEdges`は呼び出し元が全て`ui-actions`になったため、旧来の`scroll-edges`の群を作る分岐を除いた。

### process-loop

- 画面のCSSを新しい`app_process_loop.css`へ分け、状況の帯・介入の欄・概要と指示の区画を層`components`の部品にした（`#process-loop-*`のIDでの配置を除いた）。
  記録（ログ）の発話はセッションの画面の発話の部品で描く。
- 状況の帯は`ui-stack`（詰めた間隔）、場所の切替・タブと介入・点検報告の見出しと前後の操作・指示の見出しと解除は`ui-actions`にした。
  移す前は、場所の切替の間が4px、場所の切替と要点の間が4pxで、他の操作の間の8pxと違っていた。
- 介入の欄の高さの上限（発話欄の高さと60vhの小さい方）は、JSで発話欄の高さを`style`へ書く処理をやめ、CSSのアンカー配置（`anchor-size()`）で発話欄の高さを参照する。
  欄は状況の帯の幅に合わせ、発話欄の上端から重ねる。
  アンカー配置に対応しないブラウザーでは、状況の帯の下に高さ60vhまでで開く。
- 介入の欄の入力の組・操作は`ui-stack`・`ui-cluster`・`ui-actions`にし、旧来の`form-actions`を使わない。
- 指示の一覧は`ui-list`・`ui-panel`・`ui-stack`にした。
  2つの群の間は、新しく足した`ui-stack[data-density="loose"]`（`--space-5`）で離す。
- 概要と指示の区画は同じ上下の余白（`process-loop-panel`）にそろえた。
  移す前は指示の区画にだけ余白がなく、見出しの既定の余白で離れていた。

### Markdownの本文とUWIの会話

- `markdown-body`と`uwi-*`の指定（`app_wi_dialogs.css`と`app_markdown.css`の層`legacy`）を、従来の順序のまま`app_markdown.css`の層`components`へ移した。
  WI・計画・セッション・process-loopの本文の容器が全て部品へ移ったため、画面の上書きとの優先順は移す前と変わらない（計画・WIの詳細の比較で差0件）。
- 層`components`へ移したことで、本文の容器の中にある発話のリンク（`event-link`）に本文のリンクの色と下線が勝つようになった。
  発話の部品の側の選択子を`.event .event-link`にして、移す前の色に戻した。

### エージェント

- 画面のCSSを新しい`app_agents.css`へ分け、エージェントの木の行を層`components`の部品にした（`#agents-app`・`#agents-hosts`のIDでの配置を除いた）。
- 画面の列は`ui-page`（`data-width="task"`）、ホストの区画は`ui-panel`と`ui-stack`、区画の並びは`ui-stack`にした。
  区画の内側の余白は24pxから他の画面の区画と同じ16pxになった。
- 名前の字下げは、JSで深さを`style`へ書く処理をやめ、行の`data-depth`から決める（深さ5以上は同じ字下げ。従来も幅の20%で頭打ち）。
- 指標の並びを切り替えるコンテナークエリーの容器を`main`から`ui-page`へ移した。
  移す前は、本文の左右の余白を含む幅で問い合わせていたため、行が使える幅より広い幅で判定していた。
- ホストごとの取得失敗は、文だけの行から`ui-notice`（`data-tone="error"`）の中の`ui-split`（文と再取得）にした。

### 設定

- 画面のCSS（`app_settings.css`と`app_sessions.css`の末尾の設定の指定）を`app_settings.css`の層`components`へまとめ、`#settings-app`・`#settings-content`などのIDをクラスへ置き換えた。
  項目の行・ホストごとの値・保存の操作は入れ子の格子と保存中の配置の約束が多いため、作り直さずに画面に固有の部品として移した。
  IDからクラスへ変えたことで詳細度が下がった規則があるが、1280×800と320×640の通常・項目を開いた状態・工程別モデル・リポジトリ・一時指定・利用枠の各区画で、移行の前後の差は狭い幅の本文の上下の余白だけだった（下記）。
- 画面の列を`ui-page`にした。
  狭い幅の本文の上下の余白は40pxから他の画面と同じ16pxになった。
- 区画の中の通知（ホストごとの取得失敗、提供元の警告）は、取得失敗の通知だけに付けていた外側の余白（`#settings-content .settings-host-failures`）をやめ、区画の中の`ui-notice`全てに同じ余白を当てる部品の規則にした。
- 棚卸しに含めたlane-04の所見2件を直した。
  - `codex_auto_reset`など、共有する複数の端末をまとめた見出しは、端末名を「・」でつないだ1つの文字列を1行に収めて省略していた。
    端末名の間で折り返し、1つの端末名だけを省略の対象にした（`setHostCaption`）。
  - 共有外だった端末が共有へ変わるなどで行がまとまると、消える行の入力欄にあったフォーカスが外れていた。
    見出しだけが変わる行は作り直さずに入力欄を保ち、消える行にあったフォーカスはまとめた先の行の入力欄へ移す。
    lane-04の報告の週予算の欄の操作はfixtureの画面では再現しなかったため、共有の判明で行がまとまる経路を`browser_settings_recovery_test.py`で再現して確かめた。

### 利用枠

- 利用枠のCSS（`app_monitoring.css`と`app.css`の`metric-*`）を`app_monitoring.css`の層`components`へまとめ、`#usage-*`のIDをクラスへ置き換えた。
  画面の列は`ui-page`にした。
- 使用率の棒の目盛り・経過の針・経過の文は、JSで位置を`style`へ書く処理をやめ、棒に重ねたSVGの座標（`x`の%）で描く。
  経過の文は、移す前は文の幅に応じて棒の中へ収まるよう連続にずらしていた。
  今は経過が30%未満なら行頭、70%を超えれば行末、それ以外は中央に揃え、棒の幅からはみ出さない。
  CSSの`attr()`の型の指定はSafariが対応していない（2026年12月の検索で確認）ため使わない。
- 再取得の失敗の帯が再取得の操作を持つ間に見出しの再取得を隠す処理は、`style`ではなく`data-concealed`の属性で表す。

### process-loopの場所の選択（上流との統合）

- 工程3の途中で、上流の変更（WI 20261221-091842-001）が状況の帯の場所の切替をドロップダウンにし、稼働状況と同じ行（`ui-cluster`の`data-density="loose"`）へ置いた。
  切り替えの応答を待つ間の文は`ui-pinned-status`で本文の先頭近くに出し、前の場所の区画を隠す（`.process-loop-body[aria-busy="true"]`）。
- 統合では上流の画面構成と挙動を保ち、こちらの部品の形で表した。
  上流が詰めた行の間（場所と稼働状況の行とタブの行の間の4px）は、`ui-stack`に足した`data-density="tight"`で持つ。
  上流が状況の帯へ`--loop-space`を`style`で書く行を追従させていたが、こちらで介入の欄の高さの上限をアンカー配置へ移したため除いた。

### 最終工程

- `app.css`の層`legacy`に残っていた全画面の共有の指定を、同じ順序のまま`app.css`の層`components`へ移した。
  対象はボタンの種類、状態の印、見出し、本文の列、空と読み込み中の表示と回転の印、2ペイン、ヘッダーとナビ、本文へ移動、`form-actions`、`secondary-text`、読み込み失敗の帯である。
- どの画面も使っていない規則（`.workspace`、`.page-toolbar`、`.page-identity`）を除いた。
- 層`legacy`を宣言から除き、pygmentsとMermaidの包み先を同じ位置の層`vendor`にした。
- 許可リストが0行になったため、許可リストと縮める操作を除き、試験は違反が無いことを求める形にした（上記「機械検査」）。
- 移す前後で、全画面（WI・WIの詳細・新規追加・処理対象WI一覧と選択・process-loopの概要と指示と記録と介入・エージェント・セッションと選択・設定の6状態・利用枠）の1280×800と320×640の全要素について、余白・寸法・表示・文字・色を比べ、差は0件だった。
  移した規則は`components`のうち最初に読まれる`app.css`にあり、同じ詳細度では後の部品と画面の指定が勝つ。
  詳細度の高い共有の規則（`button.button-text`など）が後の部品に勝つ組み合わせは、上の比較の範囲では現れなかった。

### 画面のファイルの間隔

- 検査を、間隔を書けるファイルを共有の部品のファイルに限る形へ広げた（上記「機械検査」）。
  `assets_layout_guard_test.py`の`test_css_guard_reports_spacing_outside_components_and_id_placement`が、画面のファイルの層`components`の間隔を違反にし、共有の部品のファイルの同じ宣言を許すことを確かめる。
- 実行レビュー01725d27の指摘に従い、エージェント・process-loop・セッション・設定・利用枠の画面のファイルから間隔の宣言を除き、既存の部品と足した部品へ置き換えた。
  足した部品は、上記「部品の一覧と使い方」の`ui-row`から`ui-reach-up`までと、`ui-field-grid`・`ui-fieldset`・`ui-subsection`・`ui-disclosure-row`・`ui-field-inline`である。
  既存の部品にも変種を足した: `ui-panel`の`data-size="page"`と`ui-panel-head`、`ui-notice`の`data-band`、`ui-grid`の`loose`、`ui-stack`の`flush`、`ui-split`の`baseline`。
  `ui-disclosure-row`・`ui-field-grid`・`ui-fieldset`は今は設定の画面だけが使うが、他の画面でも使える汎用の型として共有の部品に置いた（委譲元の判断）。
- 発話の一覧はセッションとprocess-loopの記録が共有するため、共有の部品のファイル`app_events.css`へ分けた。
- エージェント・process-loop・セッションは、移す前後の1280×800と320×640の全要素の比較で差0件だった。
  設定（6状態）は、見た目に出ない差（索引の`display`、読み上げ用のラベルの1pxの外余白、見出しの箱の幅）だけだった。
  セッションの木の字下げは、エージェントと同じ`ui-indent`へそろえたため、1段1remから1.5remになる。
- 利用枠は、提供元の区画を`ui-panel`と`ui-stack`、枠の行を`ui-row`と`ui-stack`（`meterRow`）、対象ごとのまとまりを`ui-stack`の`flush`にした。
  見出しのある対象の行は`ui-rail`、次回リセットなどの値は`ui-meta`の`inline-items`、公式のリンクと再取得の行は`ui-band`の中の`ui-split`である。
  見た目を意図して変えた点は次のとおりである。
  - 区画の内側の余白は24px（狭い幅は左右8px）から、他の画面の区画と同じ16pxになった。
  - 提供元の見出しの下の罫線をやめ、他の画面の区画と同じく見出しと行の間隔で区切る。
  - 対象ごとの行の字下げは、行の外余白（8px）と線の内側の余白（12px）から、`ui-rail`の線と内側の余白（8px）になった。
  - リセット権の上の罫線をやめた（直前の行の区切り線と二重になっていた）。
  - 使用率の棒は、経過の文を棒の上の行として流れの中に置き、棒（`metric-bar`）とともに`metric-track`（`ui-stack`の`tight`）で積む。
    移す前は、経過の文を棒に重ねて絶対位置で置き、その高さの分を棒の上の外余白（32px）で空けていた。
    5時間の枠の棒は、左右の外余白の代わりに棒自身の長さ（左右32pxずつ短い）で短くする。
  - 狭い幅（480px以下）で値の見出しと値を別の行に積む指定をやめ、`ui-meta`の`inline-items`の折り返しに任せた。
  - 従量課金の使用額の吹き出しは、共有の吹き出しの部品へ移した。
  - 使われていなかった`metric-evidence`・`monitor-permission-*`の指定を除いた。
- エージェントのホストごとの取得失敗は、利用枠のファイルにあった`.agent-host-failure`の横並びの指定が`ui-notice`を上書きし、再取得が文のすぐ後ろに並んでいた。
  指定を除き、他の画面の失敗の帯と同じく再取得を行末に置く。
- エージェントの画面は文書全体がスクロールし、文書の側でスクロールバーの幅を取るのに、本文の領域（`main`）も同じ幅を取っていた。
  320幅で区画の右の余白が左より15px広かったため、エージェントの画面の`main`では幅を取らない。
