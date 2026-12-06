# Xの投稿本文と添付写真の取得

URLで指定された投稿の本文・日時・添付写真を、取得した投稿IDで結び付ける。
続く投稿や返信に資料がある場合は、FxTwitter API v2で必要な範囲だけを読む。
Xへのログインはせず、有料のX APIは「アカウントの投稿一覧と検索結果の取得」で承認された検索などに限る。
引用と事実確認の基準は`agent-basics:writing-standards/references/investigation.md`に従う。

## 投稿の同定と本文の取得

1. 投稿URLの`x.com/<ユーザー名>/status/<投稿ID>`（`twitter.com`も同じ）からユーザー名と投稿IDを取る。
   末尾の`/photo/1`などは同じ投稿の写真表示である。
   `t.co`などの短縮URLは、Web取得ツールで転送先を確かめる。
   転送先を取得できなければURLを推測せず「未取得」と記録する。
2. `https://api.fxtwitter.com/2/status/<投稿ID>`を取得する。
   最終HTTP 200と数値の`code: 200`の両方を確認してから、投稿に必要な属性を取り出す。
   HTTP 429、認証・課金・アクセス制限やブロックの応答を受けたら、同じ会話ではその取得を止める。
   再試行や別経路での迂回はせず、拒否の応答と未取得の範囲を記録する。
   HTTPが成功しても必要な属性が無い場合は、応答を保全してID・HTTPステータス・診断を確認する。
3. 本文・日時・返信先・引用を区別する。
   - 通常投稿は`status.text`が本文、`status.created_at`が投稿日時である。
   - `status.article`がある場合は`title`が表題、`content.blocks[].text`を配列順に改行で連結したものが記事の本文である。
     記事作成日時は`status.article.created_at`。
     投稿の`status.text`や記事の`preview_text`は本文の代わりにしない。
   - 記事中の埋め込みとリンクは`status.article.content.entityMap[].value`、記事中の画像URLは`status.article.media_entities[].media_info.original_img_url`などを確認する。
     本文を連結しただけでは画像・埋め込みの取得とはしない。
     画像の本文中の位置は、`content.blocks[].entityRanges[].key`で引いた`entityMap`の値の`data.mediaItems[].mediaId`を`media_entities[].media_id`と照合して決める。
   - 返信先は`status.replying_to.status`（投稿ID）と`status.replying_to.screen_name`（名前）、引用投稿は`status.quote.id`と`status.quote.url`を記録する。
     `replying_to`が明示的に`null`なら返信先なしとし、欠落や取得失敗とは分ける。
   - 本文・記事・メディアに現れる外部リンクも保存し、短縮URLは手順1に従って扱う。
     投稿本文のリンクの展開先は`status.raw_text.facets[]`のうち`type`が`url`の要素の`replacement`にある。
4. 投稿に添付された写真のURLは`status.media.photos[].url`から取り出す。
   「添付写真の保存と確認」に従って取得と確認を分ける。
5. 根拠に使う範囲を投稿IDに対応付ける。
   未取得によって判定できない範囲も示す。
   本文の外に判断材料がある場合だけ、必要な返信先・引用・外部リンクをたどり、必要なら投稿者と主題で関連投稿や公開実装を探す。
   全履歴や全リンクは取得しない。

保存先と正規の投稿IDを決めてから、応答を保存する。
次の例はHTTPとJSONの両方が成功した場合にだけ属性を返す。

```sh
post_id='<数字の投稿ID>'
response_file='<応答JSONの絶対パス>'
case "$post_id" in
  ''|*[!0-9]*) exit 2 ;;
esac
http_code=$(curl -sS --location --max-redirs 3 --max-time 60 --proto '=https' \
  --proto-redir '=https' --output "$response_file" --write-out '%{http_code}' \
  --url "https://api.fxtwitter.com/2/status/$post_id") || exit "$?"
if [ "$http_code" != 200 ]; then
  printf 'HTTP %s\n' "$http_code" >&2
  exit 1
fi
jq -e 'select(.code == 200 and (.status | type == "object")) | .status |
  {id, created_at, text, article: (.article | if . == null then null else
    {title, created_at, text: (.content.blocks | map(.text // "") | join("\n"))} end)}' -- "$response_file"
```

## スレッドとリプライ一覧の取得

- 投稿者のスレッドは`/2/thread/<投稿ID>`を取得し、`thread[]`から必要な投稿を選ぶ。
- リプライの一覧は`/2/conversation/<投稿ID>?ranking_mode=recency`または`ranking_mode=likes`を使い、`replies[]`を読む。
  親投稿は`status`であり、返信一覧へ足さない。
- それでも情報が足りず`cursor.bottom`がある場合は、同じ問い合わせへ`cursor`をURLエンコードして渡す。
  表示順が違うだけの重複は投稿IDで除く。

応答の属性とクエリの定義は[FxEmbedのOpenAPI](https://github.com/FxEmbed/FxEmbed/blob/main/docs/specs/fxtwitter-openapi.json)を参照。

## アカウントの投稿一覧と検索結果の取得

- 一覧は`/2/profile/<ユーザー名>/statuses`へ問い合わせ、`results[]`から必要な投稿を選ぶ。
  `count`や`since`で範囲を限る。
  HTTP 404だけでアカウント不在とは判断せず、この問い合わせで一覧が得られなかったと記録する。
- FxTwitterで取得できない検索や不足範囲にX API v2を使う場合は、ユーザーが利用と支出上限を承認した環境に限る。
  少額の疎通確認も同じ。
  読み取り専用のBearer Tokenを使用し、値を出力・記録へ出さない。
- 承認の対象と有効期間、通貨と総額を確認し、同じ承認の残額確認と確保は1人の送信担当が1件ずつ行う。
  他の担当には照会の準備だけを分担し、承認を複製しない。
  追加ページや再送も、既送信・応答待ち・課金不明の分を残額から除き、今回の最大費用を確保してから送る。
  対象、期間、残額、最大費用のいずれかを確かめられなければ、送信せず無料で取得できた範囲を返す。
- 週次の取得枠は手動取得に使わない。
  共通上限を承認された場合も、手動と週次の各上限を事前に分け、その合計が承認額内に収まる場合だけ送る。
- X API v2の検索は`https://api.x.com/2/tweets/search/recent?query=<語>`へ`Authorization: Bearer <トークン>`を付けて送る。
  `max_results`と`since_id`か`start_time`で範囲と件数を限る。
  詳しくは[X APIの検索仕様](https://docs.x.com/x-api/posts/search-recent-posts)を参照。

## 添付写真の保存と確認

保存・確認済みの応答JSONから写真URLをデータとして取り出し、一時ディレクトリへ写真ごとにダウンロードする。
URLはシェルのコードへ直接置換せず、変数を引用して`curl`へ渡す。

```sh
response_file='<保存済み応答JSONの絶対パス>'
image_file='<画像保存先の絶対パス>'
photo_index=0
photo_url=$(jq -er --argjson index "$photo_index" \
  '.status.media.photos[$index].url | select(type == "string" and length > 0)' \
  -- "$response_file") &&
  curl -fsS --max-time 60 --proto '=https' --output "$image_file" --url "$photo_url"
```

- 成功応答で写真の配列が空か写真媒体が無ければ「写真なし」。
  URLの欠落や不正、画像取得の失敗は「未取得」とする。
  正常な画像データであることを確かめ、ホストの画像表示手段（Claude Codeの`Read`、Codexの`view_image`など）で表示する。
  「投稿の同定と本文の取得」の手順5に従い、根拠には実際に確認した内容だけを使う。

## ホスト環境別の留意点

- Windowsの`curl`でSSL証明書の失効確認エラーが出た環境では、`--ssl-no-revoke`で通信できた。
  同じエラーが実際に出た環境に限り、影響を理解して使い、証明書自体の検証は維持する。
