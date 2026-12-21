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
| `components` | 状態や見た目を持つ部品と、画面に固有の見た目（色・文字・形） | 共有の部品のファイルだけが書ける（下記「機械検査」） |
| `screens` | 画面に固有の指定（色の意味、表示の切替など） | 書けない |

工程2で移行用に置いた層`legacy`は、工程3で全画面を部品へ移したため除いた。

Python側で生成するCSS（pygmentsのコードの色付け）と、描画の後に図へ埋め込まれるCSS（Mermaidの図のstyle要素）は`vendor`へ入れる。
層の外の規則は全ての層に勝つため、1つでも残ると層の優先順が崩れる。

- 層化の直後はpygmentsの規則が層の外に残り、`pre { line-height: 125% }`が`/sessions`の発話の`pre`の行の高さを30.6pxから22.5pxへ縮めた（UI/UXレビューで発見）。
- 2026年12月21日に洗い出した範囲では、ほかに層の外のCSSを出す経路はない。
  `index.html`にstyle要素はなく、`static/*.js`はstyle要素の生成・規則の挿入・構築したスタイルシートを使わない。
  画面に出すMarkdownの描画（`wi_presentation.MARKDOWN`、計画の`rendering.py`）は生のHTMLを通さない（`html: False`）。

`vendor`は`base`の後、`primitives`の前に置く。
2つとも層化の前は画面の指定より優先度の低い位置にあったため、この位置なら部品と画面の指定がこれらに勝つ順序を保てる。

## 部品の一覧と使い方

画面の側は、要素の役割に合う部品のクラスを付け、並べる順序だけを書く。
合う部品がなければ画面の側で間隔を補わず、`static/app_ui.css`の部品を足すか広げる。
下の表は基本の部品の代表例である。
似た部品の重複を防ぐため、足す前に`static/app_ui.css`の各部品の直前のコメントで既存の部品を探す。

| 部品 | 役割 | 使い方 |
| --- | --- | --- |
| `ui-stack` | 縦の積み重ね。子の間隔を`--space-3`でそろえ、子の外側の余白を消す | 区画や本文の段落の並び。詰めるときは`data-density="compact"`（`--space-2`） |
| `ui-cluster` | ラベルや状態の印の横並び。折り返す | 操作を含まない情報の並び |
| `ui-actions` | 操作群。子の間隔を`--space-2`でそろえ、折り返す。子の`ui-actions`は`display: contents`で外側の群に畳む | 同じ対象への操作をまとめる。右寄せは`data-align="end"`。共通関数が操作を足すときも、この群の中へ入れ子の`ui-actions`として足す |
| `ui-split` | 読む内容と操作の組。最初の子が残りの幅を使い、最後の子を行末へ寄せる | 失敗の理由と再取得のボタン、見出しと操作など |
| `ui-notice` | 通知。`data-tone`（`error`・`warning`・`success`）で色を決め、文は枠の幅いっぱいに折り返す | 文は`span.ui-notice-text`（改行を保つ）。閉じる操作は`button.ui-notice-dismiss`を文の前に置き、右上へ回り込ませる |
| `ui-notice[data-pinned]` | スクロールする領域の上端に留める通知。領域より高い時だけ通知の中をスクロールし、高さ30rem以下の画面では流れの中に置く | ダイアログ本文の操作結果 |
| `ui-dialog` | ネイティブの`<dialog>`を使うダイアログ。`ui-dialog-header`・`ui-dialog-body`・`ui-dialog-footer`の3段で、本文だけをスクロールする | `showModal()`で開く。Escapeで閉じると開いた操作へフォーカスが戻る |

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

- 間隔（margin・padding・gap）。
  書けるのは共有の部品のファイル（`app.css`・`app_ui.css`・`app_markdown.css`・`app_events.css`）の層`reset`・`tokens`・`base`・`primitives`・`components`だけとする。
  画面のファイル（`app_<画面>.css`）は部品のクラスを選んで並べ、色・文字・形（棒の長さや太さなど要素自身の寸法）だけを書く。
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

工程3の後の実行レビュー（01725d27）で、層だけで判定する検査は画面のファイルの層`components`に書いた画面固有の間隔（5ファイル・約50宣言）を数えないと指摘され、間隔を書けるファイルを共有の部品のファイルに限った。

違反を例外として許す一覧は持たず、違反は部品を使うか部品を広げて解消する。
`uv run --frozen python -m agent_toolkit._testing.serve_layout_guard`で違反を1行ずつ表示できる。
工程2で既存の違反を固定した許可リスト（555行）は、工程3で全画面を移して0行になったため除いた。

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

## 工程3の移行で決めたこと

### 前後比較の手順と結果

画面を移すたびに、合成データで起動した画面の全要素の`getComputedStyle`（余白・間隔・表示・寸法・文字・色）を1280×800と320×640で移行の前後に比べ、差が意図したものだけであることを確かめた（比べ方は上記「機械検査」の一時的な比較と同じ）。
複数の画面に当たる指定（Markdownの本文と返信の会話）は、画面の上書きとの優先順が絡むため、当たる画面を全て移してから従来の順序のまま移した。

- 全画面の共有の指定を`legacy`から`app.css`の層`components`へ同じ順序のまま移した最終工程では、全画面（WI・WIの詳細・新規追加・処理対象WI一覧と選択・process-loopの概要と指示と記録と介入・エージェント・セッションと選択・設定の6状態・利用枠）で差は0件だった。
  詳細度の高い共有の規則（`button.button-text`など）が後の部品に勝つ組み合わせは、この比較の範囲では現れなかった。
- 画面のファイルの間隔を部品へ移した後は、エージェント・process-loop・セッションで差0件、設定（6状態）は見た目に出ない差（索引の`display`、読み上げ用のラベルの1pxの外余白、見出しの箱の幅）だけだった。

### 意図した見た目の変化

意図して受け入れた差は、次の2種だった。

- 他の画面の同じ部品の値へそろう差。
  操作群の間隔は全て8pxにした（移す前はWIの詳細の操作欄が16px、計画の見出しの操作群・セッションのユーザー発話の前後・process-loopの場所の切替が4px）。
  ほかに、区画の内側の余白（24pxから16px）、狭い幅の本文の上下の余白（40pxから16px）、セッションの木の字下げ（1remから1.5rem）がある。
- 移す前の不具合を直す差。
  折り返した行頭に出ていた区切りの「·」、狭い一覧で押し込まれていた空の状態の文、直前の行の区切り線と二重になっていた罫線、320幅で区画の右の余白が左より15px広かったこと（文書と本文の領域の両方がスクロールバーの幅を取っていた）である。

### JSの`style`の直接操作の置き換え

JSで寸法・位置を`style`へ書いていた処理は、CSSのアンカー配置（`anchor()`・`anchor-size()`）、`data-*`属性と`aria-level`から決まる規則、SVGの座標に置き換えた。
アンカー配置に対応しないブラウザーでは、重ねる欄を既定の位置（WIの参照は画面の中央、process-loopの介入の欄は状況の帯の下に高さ60vhまで）で開くことを許した。
CSSの`attr()`の型の指定はSafariが対応していない（2026年12月の検索で確認）ため使わない。

### 共有の部品に置く基準

設定の画面だけが使う型（`ui-disclosure-row`・`ui-field-grid`・`ui-fieldset`）も、他の画面で使える汎用の型なら共有の部品に置く（委譲元の判断）。
複数の画面が使う部品（セッションとprocess-loopの記録が共有する発話の一覧など）は、共有の部品のファイルに置く。

### 上流との統合

工程3の途中で、上流の変更（WI 20261221-091842-001）がprocess-loopの状況の帯の場所の切替を変えた。
統合では上流の画面構成と挙動を保ち、こちらの部品の形で表した。
上流が詰めた行の間（4px）は`ui-stack`の`data-density="tight"`で持ち、上流が`style`で書いた`--loop-space`は介入の欄の高さの上限をアンカー配置へ移したため除いた。
