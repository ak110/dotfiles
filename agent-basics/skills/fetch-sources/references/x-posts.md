# X投稿のAPIと応答の例

X投稿を`pytilpack fetch`で取得した出力では不足する場面（`agent-basics:fetch-sources/SKILL.md`「X投稿の取得」）で使うAPIパスとコマンド例を示す。

| 対象 | 属性またはAPI v2のパス |
| --- | --- |
| 通常投稿 | `status.text`（本文）、`status.created_at`（投稿日時） |
| 記事 | `status.article.title`（表題）、`created_at`（作成日時）、`content.blocks[].text`（配列順の本文）、`preview_text`（概要） |
| 記事内の埋め込みとリンク | `status.article.content.entityMap[].value` |
| 記事内の画像 | `status.article.media_entities[].media_info.original_img_url` など |
| 記事内の画像の位置 | `content.blocks[].entityRanges[].key`で引いた`entityMap`の値の`data.mediaItems[].mediaId`と一致する`media_entities[].media_id`を探す |
| 投稿の写真 | `status.media.photos[].url` |
| 投稿の動画 | `status.media.videos[].url`（mp4）、`duration`（秒）。引用先の動画は`status.quote.media.videos[]` |
| 投稿本文のリンクの展開先 | `status.raw_text.facets[]`のうち`type`が`url`の要素の`replacement` |
| 返信先 | `status.replying_to.status`、`status.replying_to.screen_name`。明示的な `null` は返信先なし |
| 引用先 | `status.quote.id`、`status.quote.url` |
| 投稿者のスレッド | `/2/thread/<投稿ID>` の `thread[]` |
| 返信一覧 | `/2/conversation/<投稿ID>?ranking_mode=recency` または `ranking_mode=likes` の `replies[]`。親投稿は `status`、次ページのカーソルは `cursor.bottom` |
| 投稿一覧 | `/2/profile/<ユーザー名>/statuses` の `results[]`。範囲は `count`・`since` |
| 長文記事の一覧 | `/2/profile/<ユーザー名>/articles` の `results[]`。次ページのカーソルは `cursor.bottom` |
| FxTwitterの検索 | `/2/search` は使えない（2026-12-24に503を確認。公式の仕様にも使えないとある） |
| X API v2の検索 | `https://api.x.com/2/tweets/search/recent?query=<語>`、`Authorization: Bearer <トークン>`。範囲は `max_results` と `since_id` または `start_time` |

FxTwitterのAPIの回数の上限は、IPアドレスごとに毎分1,000回である（[公式の文書](https://docs.fxembed.com/api/introduction/)）。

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

`agent-basics:fetch-sources/SKILL.md`「投稿者のスレッドの既定取得」に従い、前節の保存手順でURLパスを`/2/thread/`に替えて別ファイルへ保存し、HTTP 200確認後に次を実行する。

```sh
response_file='<スレッド応答JSONの絶対パス>'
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

- 対象投稿の本文は前節の取得分を使い、`continuation`（対象より後ろの同一著者投稿）だけを配列順に加える（`preceding`・`other_author`・`unidentified`は除外）。
- 記事付き後続は`article.text`と`article.created_at`を使い、`null`時は概要代用による欠落を防ぐため投稿IDごとに未取得と記録する（後続写真が必要なら次節で保存済み応答から取得する）。
- `target_only: true`は「この応答には対象投稿だけがあり後続は含まれない」と記録し、`thread`欠落・`null`・通信や解析失敗はスレッド未取得と記録して「続きが存在しない」根拠には使わない。

## 添付写真の保存例

対象投稿の写真は`/2/status/`応答で`continuation_id`を空にし、後続投稿の写真は`continuation`と判定した`id`を`continuation_id`に入れて`/2/thread/`応答から一意確認のうえ取得する。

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

Windowsの`curl`でSSL証明書の失効確認エラーが出た環境では、`--ssl-no-revoke`で通信できる。

## 動画の保存と切り出しの例

動画のURLは、写真の例の`.media.photos[$index].url`を`.media.videos[$index].url`に替えて取り出し、同じ`curl`で保存する。
次を`frames.py`として保存し、動画、書き出し先、間隔の秒を渡す。

```python
import pathlib
import sys

import av

video, output, step = sys.argv[1], pathlib.Path(sys.argv[2]), float(sys.argv[3])
output.mkdir(parents=True, exist_ok=True)
with av.open(video) as container:
    print("音声:", "あり" if container.streams.audio else "なし")
    due = 0.0
    for frame in container.decode(video=0):
        if frame.time >= due:
            image = frame.to_image()
            image.thumbnail((1600, 1600))
            image.save(output / f"{frame.time:08.2f}.png")
            due += step
```

```sh
uv run --no-project --with av --with pillow python -I frames.py '<動画の絶対パス>' '<書き出し先>' 1
```

- 間隔は1秒から始め、長い動画は書き出す枚数が20枚ほどになるまで広げる。
  話の中身を映った字幕から読む時は、広げると字幕が抜けるため1秒ほどのままにする。
  動きの途中が判断に要る時は、間隔を縮めてもう一度書き出す。
- 書き出した画像は、時刻の順に全部を開いて読む。
