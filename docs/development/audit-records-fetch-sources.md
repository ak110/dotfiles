# 監査記録: 外部資料の取得

[監査記録の索引](audit-records.md)に収録対象と記録の書式を示す。

## agent-basics/skills/fetch-sources/references/x-posts.md：投稿の同定と本文の取得：2026年11月30日

[FxEmbedのOpenAPI 2.0.0](https://github.com/FxEmbed/FxEmbed/blob/main/docs/specs/fxtwitter-openapi.json)と、Linuxで認証情報を付けないHTTPS通信を照合した。
`/2/status/2111056183385833515` と `/2/status/2116278013398557171` は最終HTTP 200、JSONの数値 `code` 200だった。
記事は `status.article.content.blocks[].text` の連結、記事日時は `status.article.created_at`、投稿日時は `status.created_at` から取得した。
記事に埋め込み一覧 `content.entityMap` と画像情報 `media_entities` があり、通常投稿には写真URL `status.media.photos[0].url` が1件あった。
写真URLへ別にリクエストし、HTTP 200のPNG実体（1200×853ピクセル）を得た。
`2126722800920691090` の `/2/thread` は `thread[]` 3件、`/2/conversation` の `ranking_mode=recency` は `replies[]` 5件と `cursor.bottom` を返した。
返信側の `replying_to` には親投稿の `status` と `screen_name` があった。
`/2/profile/FxTwitter/statuses` と `/2/profile/NASA/statuses` はともにHTTP 404だった。
一覧を取得した実績とは扱わず、アカウント不在とも判断しない。

再検証は参照資料「投稿の同定と本文の取得」の例に上の投稿IDを与え、HTTPコードとJSONを保存する。
通常投稿・記事・写真・返信で必要な値を別々に取り出し、写真の確認では「添付写真の保存と確認」を使う。
一覧では成功時の `results[]` と、未取得時の診断を区別する。
HTTP 429やブロックの応答を受けたら、同じ会話では再試行せず、他経路にも切り替えない。
以下のv1の節は当時の観測であり、現在の実行手順には使わない。

## agent-basics/skills/fetch-sources/references/x-posts.md：投稿の同定と本文の取得：2026年10月10日

2026年10月10日、FxEmbedの公開原本を読解した。
APIのバージョンとURLは[API introduction](https://github.com/FxEmbed/FxEmbed/blob/main/docs/src/content/docs/api/introduction.mdx)を参照。
v1の処理は[src/realms/api/router.ts](https://github.com/FxEmbed/FxEmbed/blob/main/src/realms/api/router.ts)を参照。
応答の`code`・`message`・`tweet`は[src/embed/status.ts](https://github.com/FxEmbed/FxEmbed/blob/main/src/embed/status.ts)、本文・日時・写真の属性は[api-status.ts](https://github.com/FxEmbed/FxEmbed/blob/main/packages/atmosphere/src/types/api-status.ts)と[api-schemas.ts](https://github.com/FxEmbed/FxEmbed/blob/main/packages/atmosphere/src/types/api-schemas.ts)へ対応付けた。
v1は`/:handle/status/:id`、v2は`/2/`付きであり、資料のv1手順をv2の応答構造へ読み替えない。

元ホストの取得条件はリポジトリ外の作業記録に由来する。
X直接取得のHTTP 402、APIのHTTP 307、pbs画像の取得成功とWindows curlの失効確認エラーはその環境の記録であり、本改訂時に同じ通信を再現した結果でも全ホスト共通の仕様でもない。

同日の追加読解では、API introductionのResponse FormatがHTTP状態とは別に`code`を確認する必要を説明し、v1の応答実装が数値の`code`、200の`OK`、401・404・503・500の失敗を分岐し、API応答のHTTP状態にも`code`を設定することを確認した。
最終HTTP 200かつ数値のcode 200という採用条件を手順へ明示した。
これは公式実装の読解の記録である。
通信失敗や写真なしの実通信は新たに再現していない。

再検証では前記原本のv1の処理と応答生成を取得し、属性とAPIのバージョンを比較する。
通信を試す場合は公開投稿のURL・最終URL・HTTP状態・応答本文を保存し、最終HTTP 200と数値の`code` 200の両方、必要な`tweet`の属性の成立を確認してから画像URLをmanaged-tempへ取得する。
HTTPだけの成功、codeの不一致・欠落・型の違い、通信とJSONの失敗、必要属性の欠落を未取得として区別する。
成功応答で写真の一覧が空か写真媒体がない場合の「写真なし」と、写真の取得失敗も区別する。
画像を実際に読んだホストと保存先を記録し、通信失敗の本文を画像や投稿の内容として扱わない。

2026年10月31日、FxTwitter v1で[記事形式の投稿](https://x.com/hexobuilds/status/2111056183385833515)と[通常投稿](https://x.com/undefinedKi/status/2116278013398557171)を、curlのリダイレクト追跡と60秒上限で保存取得した。
両応答は最終HTTP 200、JSONの数値`code` 200だった。
記事は`tweet.text`が記事URLであり、`tweet.article.title`と79件の`content.blocks`を持ち、各`text`を配列順に改行で連結して本文を保存できた。
通常投稿は`tweet.article`が`null`で、従来どおり`tweet.text`を抽出できた。
投稿日時の`tweet.created_at`と記事作成日時の`tweet.article.created_at`を別の属性として確認した。
[公式型定義](https://github.com/FxEmbed/FxEmbed/blob/main/packages/atmosphere/src/types/api-schemas.ts)の`TwitterArticleSchema`、`TwitterArticleContentStateSchema`、`TwitterArticleContentBlockSchema`でも表題、作成日時、本文配列と文字列型の`text`を確認した。
写真は記事0件・通常投稿1件という属性だけを確認し、画像と埋込の取得・表示は実施していない。
再検証は同じ2投稿の応答とHTTPヘッダーを保存し、数値`code`を確認した後、`jq`で表題・日時・本文を抽出する。
記事本文には`.tweet.article.content.blocks | map(.text) | join("\n")`、通常投稿には`.tweet.text`を使い、画像・埋込の取得状況を本文の取得状況と区別する。

## agent-basics/skills/fetch-sources/references/x-posts.md：添付写真の保存と確認：2026年11月10日

2026年11月10日、Bash 5.2.37、jq 1.8.2、curl 8.14.1で、保存済みJSONから写真URLを変数へ取得し、引用付きの変数展開で渡す例を確認した。
curlの公開ヘルプで`--url`、`--output`、`--proto`、`--max-time`の受理形式を確認した。
通常URL、ドル記号のコマンド置換記法、バッククォート、単一・二重引用符を含む合成URLを文書の例へ与え、curlを引数の記録だけを行う代用にした比較で、各URLが元の文字列のまま1引数になり、保存先、60秒上限、HTTPSの指定も保持された。
写真配列が空の入力ではjqが終了4となり、curlは呼ばれなかった。
外部通信、画像のダウンロード・実体確認・表示はこの引数境界のテストでは行っていない。
再検証では同じ合成JSON群を用意し、文書中のシェル例をファイルへ保存してBashから実行する。
PATHの先頭にcurlの引数記録用の代用だけを配置し、`--url`の次の引数と元URLの完全一致、1引数であること、保存先と上限を確認する。
写真なしの場合の取得未実施と、写真がある場合の取得失敗を区別し、実通信の写真を根拠に使う場合は従来の実体確認・表示も行う。

## agent-basics/skills/fetch-sources/SKILL.md：取得を委譲する時：2026年11月28日

2026年11月28日、Claude Code（Opus 5.5）のレーン担当の会話で、画像を含むX投稿3件を2通りで取得した。
対象はVoxyz_ai 2126300017224974772（写真1）、maharshii 2125887704194044384（写真3）、Khazix0918 2126324185626734795（写真なし、本文約1,900字）である。
自分で取得した場合は、`agent-basics:fetch-sources/references/x-posts.md`の手順で応答JSONから同定・本文・写真URLを抽出して写真4枚を表示した。
この時、会話記録の`usage`（入力・キャッシュ読取・キャッシュ作成の合計）が142,482から160,514へ約18,000増えた。
`agents_server`の`delegate`（工程`chores_fast`、Codexのgpt-6-luna）へ同じ3件を渡し、所在・取得状況・主旨・逐語の抜粋・画像の記述を返させた場合は、168,349から172,605へ約4,300増えた。
返却の抜粋3件を保存した原本と比べると、1件は本文と一致し、1件は画像の文字から取った抜粋で本文には無く、1件は原本の改行と字下げを詰めていて本文と一致しなかった。
このため逐語引用は担当の抜粋でなく保存した原本から取る条件を置いた。
測定は1回の観測で、増加量は資料の量と返却の書式で変わる。
再検証では同じ3件を同じ2通りで取得し、各操作の直前と直後の会話記録の`usage`を比べ、返却の抜粋を保存した応答JSONの`tweet.text`と画像の表示結果と比べる。
