# AIへの頼み方に役立つ分野別の用語リスト（X投稿の一覧）

AIへ依頼するときの語彙を増やすために、分野ごとの用語を並べたX投稿を集めた一覧である。
どの分野の用語リストがどこにあるかを引くために使う。

## 用語を知っているとAIに頼みやすくなる理由

きっかけはpoteto氏の投稿「learn new words. you can only ask for what you can imagine」である。
仕掛けの名前を知っていると、思い描いた挙動をAIに具体的に伝えやすくなる。

nayuengin氏の紹介が分かりやすい。
「ジャンプを気持ちよくして」と希望は伝えられるが、どんな仕掛けを使うかは伝わらない。
一方で次のように仕掛けの名前を出すと、出力が大きく変わる。

- コヨーテタイム: 崖から落ちた直後も一瞬だけジャンプを受け付ける。
- ヒットストップ: 攻撃が当たったときに動きを一瞬止めて間を作る。

用語を知っていれば、違和感の正体を言葉にでき、欲しい挙動を具体的に指定できる。
ただし用語を全部プロンプトへ盛り込むと、かえって出力が崩れることがある。
この一覧も、必要な場面で引く辞書として使うとよい。

## 一覧

各投稿の用語の本体は元投稿で読める。
この一覧には、分野、投稿者、投稿日、語数のおおよそ、代表的な用語、投稿のURLだけを載せる。
投稿日は日本時間で示す。

### ソフトウェア全般（起点の投稿）

| 投稿者 | 投稿日 | 語数 | 代表的な用語 | URL |
| --- | --- | --- | --- | --- |
| poteto | 2026-12-03 | 12語 | coyote time、hitstop、optimistic UI、information scent、linearizability | <https://x.com/poteto/status/2128224903812006072> |

ゲームの操作感、画面の応答性、並行処理、論理の用語を並べている。

### ソフトウェア全般（起点の用語の解説）

| 投稿者 | 投稿日 | 語数 | 代表的な用語 | URL |
| --- | --- | --- | --- | --- |
| Adria_MBA | 2026-12-03 | 12語（図解） | coyote time、progressive disclosure、liveness | <https://x.com/Adria_MBA/status/2128226320865722744> |
| implisci | 2026-12-03 | 12語（分野別の図解） | hitstop、information scent、linearizability | <https://x.com/implisci/status/2128241522319483280> |
| DanielMiessler | 2026-12-03 | 12語（平易な定義） | impact frame、optimistic UI、vacuously true | <https://x.com/DanielMiessler/status/2128248377808969870> |
| NeuralCatAccel | 2026-12-03 | 12語（言い換えと定義） | perceived latency、deadlock freedom | <https://x.com/NeuralCatAccel/status/2128261294289453517> |
| ervintrust | 2026-12-03 | 12語（中国語の図解） | coyote time、graceful degradation、linearizability | <https://x.com/ervintrust/status/2128292912115146895> |
| winds_ai | 2026-12-03 | 12語（具体例） | coyote time、optimistic UI、information scent | <https://x.com/winds_ai/status/2128337387306856889> |
| vineerpasam | 2026-12-03 | 12語（用語ごとの図解） | hitstop、perceived latency、deadlock freedom | <https://x.com/vineerpasam/status/2128435023389081741> |
| AnupamHaldkar | 2026-12-03 | 12語（効果別の図解） | impact frame、liveness、vacuously true | <https://x.com/AnupamHaldkar/status/2128494817395310737> |

### ゲーム開発

| 投稿者 | 投稿日 | 語数 | 代表的な用語 | URL |
| --- | --- | --- | --- | --- |
| notch | 2026-12-03 | 2例 | coyote time、reverse coyote time | <https://x.com/notch/status/2128417582638354916> |
| NicolasZu | 2026-12-03 | 34語（紹介先の用語集） | Input buffering、Delta time、Object pooling、Chunk streaming | <https://x.com/NicolasZu/status/2128496411272458555> |
| Eikins_ | 2026-12-04 | 2例 | late input tolerance、early input tolerance | <https://x.com/Eikins_/status/2128526781586223128> |
| phucledien | 2026-12-04 | 3語（ベトナム語の図解） | coyote time、hitstop、impact frame | <https://x.com/phucledien/status/2128686904623366565> |
| ziwenxu_ | 2026-12-05 | 約310語（16分野） | Jump buffering、Screen shake、Rollback netcode、Frame pacing、Global illumination、Spatial audio | <https://x.com/ziwenxu_/status/2129076297951322265> |
| nayuengin | 2026-12-05 | 紹介元（ziwenxu_氏の投稿を日本語で紹介） | コヨーテタイム、ヒットストップ | <https://x.com/nayuengin/status/2129177212523831505> |

- NicolasZu氏の投稿は、起点の投稿を引用して、自作の用語集サイト（<https://gamedev-cheatsheet.com/>）を紹介している。
  サイトの用語は「3D & rendering」「Game feel」「Systems」「Performance」の4分類で、図解とAIへの指示文の例が付く。
- ziwenxu_氏の投稿は、操作感、遊びと動機付け、応答性、画面、マルチプレイの同期、性能を扱う。
  ほかに、光、影、材質、反射、空と水、カメラ、形状、自然、音響、制作と品質の分野も扱う。

### UIとUX

| 投稿者 | 投稿日 | 語数 | 代表的な用語 | URL |
| --- | --- | --- | --- | --- |
| darryl__yeo | 2026-12-03 | 2語（フロントエンド向けの抜粋） | optimistic UI、progressive disclosure | <https://x.com/darryl__yeo/status/2128337364728901750> |
| m1keryan | 2026-12-04 | 6項目（既存の設計指針の紹介） | recognition over recall、操作の一貫性、目印の維持 | <https://x.com/m1keryan/status/2128552344182989246> |
| JaceSpidoodle | 2026-12-06 | 約70語 | ジェスチャーの識別、スクロールアンカー、ファセットナビゲーション、信頼の調整 | <https://x.com/JaceSpidoodle/status/2129396769113112592> |
| chris_bgp | 2026-12-06 | 約170語（12分類） | elevation scale、z-index scale、neutral ramp、action-led button labels | <https://x.com/chris_bgp/status/2129467125962027048> |

- chris_bgp氏の投稿は、起点の投稿を引用して、画面設計の用語を12分類で並べている。

### バックエンドと大規模システム

| 投稿者 | 投稿日 | 語数 | 代表的な用語 | URL |
| --- | --- | --- | --- | --- |
| swyx | 2026-12-03 | 23語 | audit log、feature flag、event-sourced、chaos engineering、control plane vs data plane | <https://x.com/swyx/status/2128495811449491895> |
| eulerfx | 2026-12-04 | 6語 | admission control、backpressure、adaptive throttling、compensation | <https://x.com/eulerfx/status/2128507750099685589> |

- swyx氏の投稿は、起点の投稿を引用して「magic words for better backend」として並べている。
- eulerfx氏の投稿は、swyx氏の投稿への返信である。
  産業規模のシステム設計の用語を補っており、swyx氏が最良の補足として引用している。

### エージェントとLLMを使うシステム

| 投稿者 | 投稿日 | 語数 | 代表的な用語 | URL |
| --- | --- | --- | --- | --- |
| VibeCoderFrank | 2026-12-03 | 2語（ツール選択と評価の例） | information scent、vacuously true | <https://x.com/VibeCoderFrank/status/2128349315047522556> |
| AdiPolak | 2026-12-04 | 24語 | context engineering、durable execution、prompt injection defense、continuous evals | <https://x.com/AdiPolak/status/2128709701986910415> |
| maxtheaiguy | 2026-12-05 | 2項目（重複実行を防ぐ観点） | idempotency、checkpoint and replay | <https://x.com/maxtheaiguy/status/2128868862678769900> |

swyx氏の投稿を引用して、エージェントの仕組みを作るときに尋ねるとよい語を並べている。

### 分野をまたぐ用語集の紹介

| 投稿者 | 投稿日 | 語数 | 代表的な用語 | URL |
| --- | --- | --- | --- | --- |
| AlchainHust | 2026-12-04 | 301語（紹介先の用語集） | coyote time、N+1 query、idempotency、prompt injection | <https://x.com/AlchainHust/status/2128812520177901595> |

起点の投稿への返信である。
起点の12語を、語ごとに有無を比べるアニメーション付きのWebページにした後、エンジニアの用語301語の図鑑（<https://www.coderwithai.top/jargon>）を作ったと紹介している。
図鑑は中国語で、操作感と動き、フロントエンドと性能、バックエンドとデータと並行処理、信頼性と安全と試験、基礎（設計、言語、論理、協業、AI工学）の5分類である。

## 収集の方法と範囲

- 収集日: 2026-12-06（日本時間）。
- 投稿の本文: FxTwitter API v2の単一投稿や返信一覧の応答から取得した。
  保存した候補のうち、本文だけでは判断できない図解は添付写真も確認した。
- 返信: 起点と一部の関連投稿への返信をFxTwitter API v2の`/2/conversation/<ID>`でたどった。
  新しい順と人気順の両方を使い、APIが返した返信を投稿IDでまとめた。
  起点の投稿は初回の収集時に返信が444件と表示され、APIからは重複を除いて219件を取得した。
  同日に先頭から取り直した分は、新しい順で116件、人気順で127件、両方を合わせて重複を除くと208件だった。
  再取得の先頭ページの返信表示は453件だった。
  swyx氏の投稿は、表示199件のうち61件を取得できた。
- Web検索: 起点の投稿の文言、`coyote time` と `hitstop`、`magic words for better`、日本語の「コヨーテタイム」「ヒットストップ」などの語で探した。
  見つかった投稿の要約記事から、元の投稿をたどった。
- 見つかった投稿が引用・紹介している用語リストもたどった。
- 追加で紹介されたJaceSpidoodle氏の投稿は、本文と起点への引用を単一投稿の取得で確認した。
- chris_bgp氏の投稿は、収集の後（2026-12-07）に画面の規範を見直す改善要求の資料として加えた。

取得できなかった範囲:

- 引用投稿の一覧は取得していない。
  起点の投稿の引用は、収集時点で219件と表示されていた。
  FxTwitterの引用一覧と検索は「X/Twitter search is unavailable due to current API limitations.」（HTTP 503）を返した。
  有料のX APIは使用量照会が認証で拒否され（HTTP 401）、引用一覧も直近7日の検索も取得していない。
  有料の読取は送信していない。
  このため、引用の形で投稿された用語リストの多くは、この一覧に載っていない可能性がある。
- 起点への返信は、初回は新しい順の24ページ目・人気順の14ページ目、取り直しでは新しい順の17ページ目・人気順の15ページ目まで進んだ。
  取り直しでは、両方の順序で次ページのカーソルが返る空ページが5回連続した。
  次のカーソルからさらに5ページずつたどり、新しい順の22ページ目と人気順の20ページ目で止めた。
  保存したカーソルからさらに40ページずつ進め、新しい順の62ページ目と人気順の60ページ目で打ち切った。
  追加の80ページはすべて応答が成功し、返信0件で次のカーソルが返った。
  両方の順序で空ページが続き、新しい投稿を取得できなかったため、追跡を打ち切った。
  最後の応答にも次のカーソルがあり、APIが示す末尾や、FxTwitterが返さなかった返信は確認できていない。
- 有料X APIの利用額は0米ドルだった。
