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

`agent-basics:fetch-sources/SKILL.md`「投稿者のスレッドの既定取得」に従い、投稿を要求や判断の根拠に使う場合は、通常はこの手順で1回取得する。
`/2/status/<投稿ID>`は親の投稿だけを返し、投稿者が続きをリプライで書いた分は含まない。
`/2/thread/<投稿ID>`の`thread[]`には対象の前後の投稿も含まれうる。
前節の保存手順でURLのパスだけを`/2/thread/`に替え、別のファイルへ保存する。
`curl`の成功と最終HTTP 200を確認してから、同じ`post_id`を使って次を実行する。

```sh
response_file='<thread応答JSONの絶対パス>'
jq -es --arg post_id "$post_id" '
  def valid_id: type == "string" and test("^[0-9]+$");
  def author_id: if (.author | type) == "object" then .author.id else null end;
  def article_text:
    (try .content.blocks catch null) |
    if type == "array" and length > 0 and all(.[]; type == "object" and (.text | type) == "string")
    then map(.text) | join("\n") else null end;
  def body:
    {created_at, text: (if .article == null then .text else null end),
      article: (.article | if . == null then null else
      (if type == "object" then . else {} end) |
      {title, created_at: (.created_at | if type == "string" and length > 0 then . else null end),
        text: article_text} end)};
  if length != 1 or (.[0] | type) != "object" then error("invalid JSON response") else .[0] end |
  if .code != 200 then error("API code is not 200")
  elif has("thread") | not then error("thread key missing")
  elif .thread == null then error("thread is null")
  elif (.thread | type) != "array" then error("thread is not an array")
  else . end |
  .status as $target |
  if ($target | type) != "object" or ($post_id | valid_id | not)
  then error("invalid target") else . end |
  ($target | author_id) as $author |
  if $target.id != $post_id or ($author | valid_id | not)
  then error("unverified target ID or author ID") else . end |
  (.thread | to_entries) as $entries |
  ($entries | map(select(.value | objects | .id == $post_id))) as $matches |
  if ($matches | length) != 1 or ($matches[0].value | author_id) != $author
  then error("target not uniquely verified in thread") else . end |
  $matches[0].key as $at |
  {target: {id: $post_id, author_id: $author}, target_only: (.thread | length == 1),
    posts: [$entries[] | select(.key != $at) |
      .key as $index | (.value | if type == "object" then . else {} end) |
      author_id as $entry_author |
      {index: $index, id, author_id: $entry_author,
        kind: (if (.id | valid_id | not) or ($entry_author | valid_id | not) then "unidentified"
          elif $entry_author != $author then "other_author"
          elif $index < $at then "preceding"
          else "continuation" end)} as $post |
      if $post.kind == "continuation" then $post + body else $post end]}' -- "$response_file"
```

対象投稿の本文は前節で得たものを1回だけ使い、`continuation`（対象より後にある同じ著者の投稿）の本文を配列順に加える。
`preceding`（同じ著者の先行投稿）、`other_author`（別の著者）、`unidentified`（投稿IDか著者IDを確認できない要素）は続きに含めない。
記事がある後続は`article.text`と`article.created_at`を使う。
本文ブロックの配列が空か得られない場合や、ブロックに文字列の`text`がない場合は、`article.text`を`null`にする。
`article`がある場合は、その中で`null`の本文・作成日時を投稿IDごとに未取得とし、投稿の短文や概要で代用しない。
後続の本文が空でも、判断に写真が必要なら次節の手順で保存済みのスレッド応答から選んだ後続の写真を調べる。

`target_only: true`なら「この応答には対象投稿だけがあり、後続は含まれていない」と記録する。
複数件の応答も、確認した投稿IDと未同定の要素を分け、応答外に続きがないとは判断しない。
`thread`の明示的な`null`、キーの欠落、通信・HTTP・JSON解析などの失敗は理由を区別してスレッド未取得と記録する。
未取得を「続きがない」根拠に使わない。

## 添付写真の保存例

対象投稿の写真は、保存済みの`/2/status/`応答を指定し、`continuation_id`は空にする。
後続の写真が判断に必要な場合は、前節で`continuation`と判定した投稿の`id`を`continuation_id`へ入れ、判定に使った`/2/thread/`応答を指定する。
その応答の`thread[]`で同じIDの要素が1件だと確かめ、その要素の`media.photos`から必要な写真の添字（先頭は0）を選ぶ。

```sh
response_file='<保存済み応答JSONの絶対パス>'
image_file='<画像保存先の絶対パス>'
continuation_id=''
photo_index=0
photo_url=$(jq -er --arg continuation_id "$continuation_id" --argjson index "$photo_index" '
  select(.code == 200) |
  if $continuation_id == "" then .status
  else
    [.thread[] | objects | select(.id == $continuation_id)] |
    if length == 1 then .[0] else error("continuation ID not unique in thread") end
  end |
  .media.photos[$index].url | select(type == "string" and length > 0)' \
  -- "$response_file") &&
  curl -fsS --max-time 60 --proto '=https' --output "$image_file" --url "$photo_url"
```

Windowsの`curl`でSSL証明書の失効確認エラーが出た環境では、`--ssl-no-revoke`で通信できた。
