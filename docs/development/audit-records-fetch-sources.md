# 監査記録: 外部資料の取得

[監査記録の索引](audit-records.md)に収録対象と記録の書式を示す。

## agent-basics/skills/fetch-sources/SKILL.md：Webページの本文の取得：2026年12月11日

2026年12月11日、Linux（euryale）で`uvx --from 'pytilpack2>=1.56.2' pytilpack fetch`（pytilpack2 1.56.2）を使い、次を観測した。
この観測で、X投稿も先に`fetch`で取得し、FxTwitter API v2を不足時の予備にする改訂の根拠とした。

- X投稿: 通常投稿5件は終了コード0で本文が出力に入った。
  対象は`x.com/`の`EXM7777/status/2130694234227478676`、`MichaelFilipiuk/status/2129564538362290230`、`strongeron/status/2130335832057802795`である。
  残りは`andreaskruszaki/status/2129946535303741443`と`thealexpena/status/2129998270969581930`である。
  pytilpack2 1.56.2にXの専用の取得はなく、通常の取得の結果である。
  長文記事（Articles）の2件（`x.com/isaacdsign/status/2129490920429044005`、`x.com/isaacdsign/status/2130374365435060500`）は表題と冒頭だけが出力された。
  本文はFxTwitter API v2の`status.article.content.blocks[].text`で得た（7,583文字と5,205文字）。
  削除か非公開の投稿`x.com/fsm_shimizu/status/2130870435541815454`は`fetch`がHTTP 404で終了コード1を返し、FxTwitter API v2も`code` 404だった。
- ChatGPTの公開共有リンク2件: 終了コード0で、表題と発言が出力に入った。
  `chatgpt.com/share/6af41aa9-f144-83ec-9490-fdaf14ebf909`はユーザー14件・ChatGPT 19件、`chatgpt.com/share/6ab95501-bc28-83e8-8cba-010fc1d799bf`はユーザー24件・ChatGPT 24件である。
- Stack Overflowの質問1件（`stackoverflow.com/questions/231767`）: 終了コード0で、質問と回答30件がスコア付きで出力に入った。
- Claudeの公開共有リンク1件（`claude.ai/share/6697f6f3-614f-42c0-bdbe-bec64eb0d0e9`）: 終了コード0だが、出力は`<title>Claude</title>`とフッターだけで会話の本文がなかった。
  終了コードだけで取得済みとしない規定の根拠である。
- `uvx`の版: 同じ`--from`の指定で`python -c`から`pytilpack2`の版を表示し、1.56.2で実行されることを確かめた。
  `~/.config/uv/uv.toml`の`exclude-newer = "1 day"`があるため、公開から24時間までは`--exclude-newer-package pytilpack2=false`を加えないと解決できなかった（2026-12-10T19:18Z公開）。
- 出力の加工: 次の2つのHTMLをファイルに保存し、同じディレクトリで`python3 -m http.server 8799 --bind 127.0.0.1`により配信して、同じ版で取得した。
  - 入力A: `printf '<html><body><main><p>一行目</p>\n\n\n<pre>a\n\nb</pre><p>二行目</p></main></body></html>'`の出力。
  - 入力B: `<html><body><main><p>first<br>second</p></main></body></html>`という1行。
  - 標準出力への通常の取得では、Aの空行は`<pre>`の中も含めてすべて除かれ、Bは`<p>firstsecond</p>`となって`<br>`の前後の語が連結された。
  - `--raw`の標準出力は元の本文の末尾に改行が1つ加わり、`--raw -O <ファイル>`で保存したファイルは元のファイルと`cmp`で一致した。
  - HTML以外の応答（改行を含むテキスト`printf 'line1\n\nline2'`とJSON`{"a":1}`）も、標準出力では末尾に改行が1つ加わり、`-O`で保存したファイルは元のファイルと`cmp`で一致した。
  - pytilpack2 1.56.2の`pytilpack/htmlrag.py`は、HTMLの簡略化の最後に空白だけの行を除き、HTML以外のテキスト形式はそのまま返す。
  - 逐語引用を元の応答か表示と照合し、元の応答を`--raw -O`で保存する規定の根拠である。

2026年10月10日の節の「X直接取得のHTTP 402」は当時の環境の記録で、現行の手順の根拠ではない。
再検証は目的ごとに分ける。
当時の観測の追試は、版を`--from 'pytilpack2==1.56.2'`に固定し、上のURL（`https://`を付ける）を取得して、終了コードと出力の本文の有無（発言数・回答数）を比べる。
記事の本文は、同じ投稿IDをFxTwitter API v2の`https://api.fxtwitter.com/2/status/<投稿ID>`で取得して比べる。
現行の規範が今も成り立つかの確認は、版の下限を規範と同じ`>=1.56.2`にして同じURLを取得し、選ばれた版を記録する。
結果に差が出たときは観測として記録し、その差だけから原因を断定しない。
原因を調べるときは、同じホストで版だけを変えた取得と、版を固定して時刻を変えた取得を並べ、`uvx`が解決した依存の版、HTTP状態、応答の長さを比べる。
出力の加工の追試は、上の入力A・Bを同じ方法で配信し、通常、`--raw`の標準出力、`--raw -O`の3通りの出力を元のファイルと比べる。
HTML以外の応答の追試は、上のテキストとJSONを拡張子`.txt`・`.json`のファイルとして同じ方法で配信し（`http.server`が`text/plain`・`application/json`で返す）、標準出力と`-O`の保存を元のファイルと比べる。
URLが削除されて取れないときは、同じ種別（通常投稿、記事、共有リンクなど）の公開URLで代える類例の確認とし、代えたURLと、追試ではないことを記録する。

## agent-basics/skills/fetch-sources/SKILL.md：X投稿の取得：2026年11月30日

[FxEmbedのOpenAPI 2.0.0](https://github.com/FxEmbed/FxEmbed/blob/main/docs/specs/fxtwitter-openapi.json)と、Linuxで認証情報を付けないHTTPS通信を照合した。
`/2/status/2111056183385833515` と `/2/status/2116278013398557171` は最終HTTP 200、JSONの数値 `code` 200だった。
記事は `status.article.content.blocks[].text` の連結、記事日時は `status.article.created_at`、投稿日時は `status.created_at` から取得した。
記事に埋め込み一覧 `content.entityMap` と画像情報 `media_entities` があり、通常投稿には写真URL `status.media.photos[0].url` が1件あった。
写真URLへ別にリクエストし、HTTP 200のPNG実体（1200×853ピクセル）を得た。
`2126722800920691090` の `/2/thread` は `thread[]` 3件、`/2/conversation` の `ranking_mode=recency` は `replies[]` 5件と `cursor.bottom` を返した。
返信側の `replying_to` には親投稿の `status` と `screen_name` があった。
`/2/profile/FxTwitter/statuses` と `/2/profile/NASA/statuses` はともにHTTP 404だった。
一覧を取得した実績とは扱わず、アカウント不在とも判断しない。

再検証は参照資料の[応答JSONの保存と本文の抽出例](../../agent-basics/skills/fetch-sources/references/x-posts.md#応答jsonの保存と本文の抽出例)に上の投稿IDを与え、HTTPコードとJSONを保存する。
この例が取り出すのは投稿と記事の本文と日時である。
写真URLは同じJSONから、スレッドと返信は`/2/thread`と`/2/conversation`の応答を別に保存して取り出す（現在の例は返信と一覧の処理を含まない）。
写真の実体の確認では[添付写真の保存例](../../agent-basics/skills/fetch-sources/references/x-posts.md#添付写真の保存例)を使う。
一覧では成功時の `results[]` と、未取得時の診断を区別する。
HTTP 429やブロックの応答を受けたら、同じ会話では再試行せず、他経路にも切り替えない。
以下のv1の節は当時の観測であり、現在の実行手順には使わない。

## agent-basics/skills/fetch-sources/SKILL.md：X投稿の取得：2026年10月10日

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

## agent-basics/skills/fetch-sources/SKILL.md：X投稿の取得：2026年11月10日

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
このとき、会話記録の`usage`（入力・キャッシュ読取・キャッシュ作成の合計）が142,482から160,514へ約18,000増えた。
`agents_server`の`delegate`（工程`chores_fast`、Codexのgpt-6-luna）へ同じ3件を渡し、所在・取得状況・主旨・逐語の抜粋・画像の記述を返させた場合は、168,349から172,605へ約4,300増えた。
返却の抜粋3件を保存した原本と比べると、1件は本文と一致し、1件は画像の文字から取った抜粋で本文にはなく、1件は原本の改行と字下げを詰めていて本文と一致しなかった。
このため逐語引用は担当の抜粋でなく保存した原本から取る条件を置いた。
測定は1回の観測で、増加量は資料の量と返却の書式で変わる。
再検証では同じ3件を同じ2通りで取得し、各操作の直前と直後の会話記録の`usage`を比べ、返却の抜粋を保存した応答JSONの`tweet.text`と画像の表示結果と比べる。

## agent-basics/skills/fetch-sources/SKILL.md：投稿者のスレッドの既定取得：2026年12月12日

- 観測日: 2026年12月12日。
  投稿ID `1864071587965944002`に対し、FxTwitter APIの`/2/thread/<投稿ID>`は対象投稿と同じ著者の後続12件を含む13要素を`thread[]`に返し、`/2/status/<投稿ID>`は対象投稿だけを返した。
  成功の応答でも`thread`が`null`か欠落する場合があり、続きの有無はその応答からは判定できない。
  `agent-basics:fetch-sources/references/x-posts.md`のjq例で保存した実応答3件から投稿者の後続を12件・9件・8件抽出し、順序・本文・投稿日時が原本と一致した。
  `1989771238659821801`では、投稿者の後続9件の`text`がすべて空で、各後続の`media.photos`に写真の情報が1件ずつあった（計9件）。
  画像実体の取得・表示は行っていない。
  `null`・キー欠落・不正JSONの合成入力では、本文を出さずに未取得として区別した。
- 観測したバージョン: FxTwitter API（`api.fxtwitter.com`、2026年12月12日時点）、jq 1.8.2。
- 再検証手段: `1864071587965944002`、`1989771238659821801`、`2061341286628462960`の保存済み`/2/thread/`応答を使う。
  原本がなければ同じ3IDの応答を取得する。
  各応答に「投稿者のスレッドの取得例」のjqを実行し、`continuation`の件数（当時は順に12件・9件・8件）を数える。
  原本の`thread[]`を対象IDの次の要素から読み、`status.author.id`と同じ著者の行について、`id`、`author.id`、`text`（空文字を含む）、`created_at`を配列順のまま取り出す。
  抽出結果の`continuation`の`id`、`author_id`、`text`、`created_at`と、件数と各位置の値が一致するかを確かめる。
  `1989771238659821801`では、抽出した各後続のIDで原本の`thread[]`の同じIDの要素を引き、`media.photos`の有無（欠落・`null`・空配列を区別）と配列の件数を記録する。
  後続9件すべてに配列があり各1件（計9件）だった観測と比べる。
  写真の情報だけの比較であり、画像実体を取得・表示した件数には数えない。
  最初のIDでは、`/2/status/`応答が対象投稿だけを返すことも確かめる。
  元のIDで応答を得られない場合はそのIDを未取得と記録し、代替投稿で同じ比較をしても元の応答の再観測とは分けて記録する。
  `thread`を`null`にした応答・キーを消した応答・不正JSONを作り、jq例が未取得と判定することを確かめる。
