# fanclip-feed

X(旧Twitter)で **myfans の作品ページ(myfans.jp/posts/…)へのリンクがついた動画投稿** を 1 時間ごとに集めて、
1 つの JSON ファイルにまとめて置いている置き場です。

**フィードの URL(ファンクリップのサーバーが読む場所)**

https://raw.githubusercontent.com/zeichi126-dot/fanclip-feed/main/data/fanclip-feed.json

## 中身
- `generated_at`: 書き出した日時(日本時間 `+09:00`)
- `people`: 投稿者ごとの `handle` / `user_id` / `name` / `bio` / `myfans_url`(無ければ `""`)
- `works`: 作品(myfans.jp/posts/<ID>)ごとに 1 つ。`post_id`, `found`(ページが見られれば true・404/削除/非公開は false),
  `title`, `description`(ページの JSON-LD / meta のまま), `released`, `checked_at`, `tags`, `minutes`(動画の長さ・分)、
  `creator`(その作品を作った myfans のクリエイター: `username`, `name`, `about`, `avatar_url`, `id`)。
  `creator` は作品ページの中のデータから読みます(追加のアクセスなし)。作った人が分からない作品には `creator` を付けません。
  新しい作品は見つけた回に、そのあとは 1 日 1 回ページを読み直します。`found:false` は 7 日間残して消します。
  ログイン不要で見えるページだけを読んでいます。
- `posts`: 投稿ごとの `id`, `handle`, `user_id`, `posted_at`, `text`(t.co は元の住所に戻してあります), `links`(先頭が
  `https://myfans.jp/posts/<作品ID>`), `hashtags`, `likes`, `views`(分からなければ null), `counted_at`, `video_url`
  (video.twimg.com の mp4・いちばん高画質), `thumb_url`(pbs.twimg.com), `width`, `height`, `seconds`, `is_repost`, `gone`
- 新しい順。ファイルは毎回まるごと書き直します(UTF-8、20MB / 50,000 件まで)。

## 集め方
- X で `mfco.link`(myfans のアフィリンク)と `myfans.jp/posts` を含む動画つき投稿を検索します(リポストは除く)。
- mfco.link はリンク先をたどって、myfans の作品ページに行くものだけ残します。
- 他人の投稿の動画を貼っただけの投稿は除きます。
- いいね数・表示回数は、投稿から 48 時間以内は 1 時間ごと、それより古い物は 1 日 1 回数え直します
  (X の 1 日の上限を守るため、混んでいる時は間隔が延びることがあります)。
- 消えた投稿は `gone: true` にして 7 日間残し、そのあと消します。

運用手順は [RUNBOOK.md](RUNBOOK.md) にあります。ログイン情報はこの置き場には一切置いていません。
