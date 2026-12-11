# X投稿のAPIと応答の例

本書は、X投稿を`pytilpack fetch`で取得した出力では足りない時（`agent-basics:fetch-sources/SKILL.md`「X投稿の取得」に挙げた場合）に使う手順である。

| 対象 | 属性またはAPI v2のパス |
| --- | --- |
| 通常投稿 | `status.text`（本文）、`status.created_at`（投稿日時） |
| 記事 | `status.article.title`（表題）、`created_at`（作成日時）、`content.blocks[].text`（配列順の本文）、`preview_text`（概要） |
| 記事内の埋め込みとリンク | `status.article.content.entityMap[].value` |
| 記事内の画像 | `status.article.media_entities[].media_info.original_img_url` など |
| 記事内の画像の位置 | `content.blocks[].entityRanges[].key`で引いた`entityMap`の値の`data.mediaItems[].mediaId`を`media_entities[].media_id`と照合する |
| 投稿の写真 | `status.media.photos[].url` |
| 投稿本文のリンクの展開先 | `status.raw_text.facets[]`のうち`type`が`url`の要素の`replacement` |
| 返信先 | `status.replying_to.status`、`status.replying_to.screen_name`。明示的な `null` は返信先なし |
| 引用先 | `status.quote.id`、`status.quote.url` |
| 投稿者のスレッド | `/2/thread/<投稿ID>` の `thread[]` |
| 返信一覧 | `/2/conversation/<投稿ID>?ranking_mode=recency` または `ranking_mode=likes` の `replies[]`。親投稿は `status`、次ページのカーソルは `cursor.bottom` |
| 投稿一覧 | `/2/profile/<ユーザー名>/statuses` の `results[]`。範囲は `count`・`since` |
| X API v2の検索 | `https://api.x.com/2/tweets/search/recent?query=<語>`、`Authorization: Bearer <トークン>`。範囲は `max_results` と `since_id` または `start_time` |

仕様: [FxEmbedのOpenAPI](https://github.com/FxEmbed/FxEmbed/blob/main/docs/specs/fxtwitter-openapi.json)、[X APIの検索仕様](https://docs.x.com/x-api/posts/search-recent-posts)。

## 応答JSONの保存と本文の抽出例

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

## 投稿者のスレッドの取得例

`/2/status/<投稿ID>`は親の投稿だけを返し、投稿者が続きをリプライで書いた分は含まない。
`/2/thread/<投稿ID>`の`thread[]`は投稿者の続きを投稿順に返すため、投稿者のIDが一致する要素だけを本文として連結する。
保存と応答の確認は前節と同じで、URLのパスだけを`/2/thread/`に替える。

```sh
response_file='<thread応答JSONの絶対パス>'
jq -e 'select(.code == 200 and (.thread | type == "array")) |
  .status.author.id as $author |
  [.thread[] | select(.author.id == $author) | {id, created_at, text}]' -- "$response_file"
```

`thread`が`null`か要素が親の投稿1件だけなら、投稿者の続きはない。

## 添付写真の保存例

```sh
response_file='<保存済み応答JSONの絶対パス>'
image_file='<画像保存先の絶対パス>'
photo_index=0
photo_url=$(jq -er --argjson index "$photo_index" \
  '.status.media.photos[$index].url | select(type == "string" and length > 0)' \
  -- "$response_file") &&
  curl -fsS --max-time 60 --proto '=https' --output "$image_file" --url "$photo_url"
```

Windowsの`curl`でSSL証明書の失効確認エラーが出た環境では、`--ssl-no-revoke`で通信できた。
