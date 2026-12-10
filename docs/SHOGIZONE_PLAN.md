# ShogiZone 対応: 方針 (2026-12-10)

floodgate と同じように、ShogiZone (https://shogizone.com/ 、やねうら王の作者が仮運営中の将棋 AI 対局サーバー) の
棋譜を前例 DB に取り込むための方針。実装する人 (セッション・エージェント) はこれを読んでから進める。

## 前提 (2026-12-10 に確認した事実)

- 棋譜の置き場は floodgate と同じ形: `https://shogizone.com/shogi/x/YYYY/MM/DD/<event>.csa`、対局ページは
  同じ名前の `.html`。日付は **日本時間の開始日**。
- event (= ファイル名の語幹) は `shogizone+<対局条件>+<先手>+<後手>+<開始時刻14桁>`。
  例: `shogizone+hayazashi-300-2F+Abbe_Condenser+BB-TSEC5_2t+20261209235358`
- 日別の一覧は HTML ではなく JSON (日別ページは JS で描画している):
  `GET /api/archive/day?date=YYYY-MM-DD&limit=100[&before=<next_cursor>]`
  - 応答: `{date, games[], has_more, next_cursor, limit, total, timezone}`。`limit` は 100 で頭打ち (500 を頼んでも 100)。
  - `games[]` の要素: `id`, `status` (`finished` / 対局中は `active`)、`record_url` (`/shogi/x/.../<event>.csa`)、
    `url` (`.html`)、`pool` (対局条件)、`black`/`white`、`result`、`termination` など。
  - 1 日 350 局前後 (2026-12-09 は 354 局)。
- 年ごとのまとめ: `GET /api/archives` → `{"archives":[{"url":"/kifu/shogizone2026.7z","files":2695,...}]}`。
  毎日 05:00 頃 (JST) に作り直されている。中身は `YYYY/MM/DD/<event>.csa`。
- CSA は `'CSA encoding=UTF-8` / `V3.0`。`'** <評価値> <読み筋>` (先手から見た値、floodgate と同じ)、
  `'rating:...`、`'Max_Moves:512`、`'summary:...` (floodgate 形式)、`'$END_TIME:...` を含む。
- 7z の 2,695 局 (2026-10-18〜2026-12-10 早朝) を今の `kifudb.csa.parse_csa` で全部読めることを確認済み
  (エラー 0。投了 2552 / 千日手 114 / 入玉宣言 10 / 最大手数 7 / 中断 6 / 時間切れ 3 / 反則 3。
  `summary:abnormal` (接続切れ) 52 局は floodgate と同じく `%TORYO` 側で読まれる)。
  ただし今の `detect_source` は `other` を返すので、このまま取り込むと私的棋譜扱い (event に `#hash` が付く) になる。
- 「まだ仮運営中なのでときどきメンテナンスモードに入ります」とサイトに書かれている。**サーバーに負担をかけない**ことを最優先にする。

## 決めたこと

- 出典キーは `shogizone` (DB の `source` 列・絞り込み・Web/API の表示)。表示名 (`tournament_label`) は `ShogiZone`。
- ShogiZone の棋譜は誰でも入手できる公開棋譜として扱う (公開前例 DB に入れる。フォルダ取り込みの振り分けも公開側)。
- 取得は「日別 JSON 一覧 → 終局済み (`status == "finished"`) の新しい棋譜だけ CSA を 1 回ずつ取る」。
  対局中の棋譜は取らない (次の回で終局済みとして拾う)。取り込み済みの判定と後始末は floodgate と同じ
  (`games.event` か `source_files` の墓標があれば取らない)。
- 過去分は 7z (1 回の取得で全部) で入れる。自動更新は直近の日付だけを見る。
- J4125 (公開 API) の定期更新は **1 日 1 回**。
- Web (478shogi.com / share.478shogi.com) の画面は直さない。API が返す `source` (`shogizone`) と `url` で足りる。

## 実装 (GitHub の KiriCompass、ブランチ `shogizone`)

1. `kifudb/ingest.py` `detect_source`: `shogizone+` で始まり、`+` 区切りで 5 個以上、末尾が `+<14桁>` のものを `shogizone`。
   接頭辞だけの一致 (`shogizone+研究メモ` など) は `other` のまま (公開/私的の振り分けの証明に使っているため)。
2. `kifudb/query.py`:
   - `KNOWN_SOURCES` に `shogizone`。古い SQLite 向けの代替経路 (`g.source IN (...)` と `other` の除外) にも足す。
   - `game_url`: `https://shogizone.com/shogi/x/YYYY/MM/DD/<event>.html` (日付は `started_at` の先頭 10 文字)。
   - `tournament_label`: `ShogiZone`。
3. `kifudb/shogizone.py` (新規、`kifudb/floodgate.py` と同じ作り):
   - `http_get` (UA・TLS の多段フォールバック) と原子的な書き込みは floodgate.py のものを使う。floodgate.py を大きく組み替えない。
   - `list_day(day)`: `next_cursor` をたどって全ページ読む。`record_url` は `/shogi/x/` で始まり `.csa` で終わる
     相対パスだけ受け付け、ファイル名の語幹が `detect_source` で `shogizone` になるものだけ取る (それ以外は捨ててログ)。
   - `update_once(db_path, mirror_dir, days=2, ...)`: floodgate と同じ流れ (照合 → 新規 DL → `ingest_folder` → 後始末)。
     ダウンロードの間に **1 秒** 休む (floodgate の 0.2 秒より長く)。ネットワークや JSON のエラーはその日を飛ばして続ける。
     未終局で残ったファイルは次の回に取り直す (floodgate の再取得と同じ考え方。If-Modified-Since に頼れるかは確かめる)。
   - `days_behind(db_path)`: `source='shogizone'` の最新対局からの日数。
   - 一時保存フォルダの既定は `data/shogizone`。
4. `tools/update_shogizone.py` (新規、`tools/update_floodgate.py` と同じ引数): `<db> [--days N] [--jitter SEC] [--log FILE] [--mirror DIR]`。
   過去分の取り込み用に `--import-folder DIR` (7z を展開したフォルダを `ingest_folder` で取り込む。サーバーには行かない) も持たせる。
5. `tools/precedent_gui.py`:
   - 出典の絞り込みに「ShogiZone」を足す。
   - 「DB更新」の窓に ShogiZone 更新 (今すぐ更新) を足す。起動時チェックでは ShogiZone は **1 日 1 回まで**
     (最後に確認した日を設定に残す)。遡るのは最大 7 日。それより空いていたら、7z を展開してフォルダ取り込みするよう案内する。
   - ShogiZone の棋譜が 1 局も無い DB では、起動時には取りに行かず案内だけ出す (2026-12-10 に決定)。
     ShogiZone に関心の無い利用者が、更新後の初回起動で約 700 局を自動で取ることになるため。
     取り込みは本人の意思 (7z のフォルダ取り込みか「今すぐ更新」) で始める。
   - 公開前例 DB の説明文 (floodgate/WCSC/電竜戦) に ShogiZone を足す。
6. 文書: README (出典・更新方法・過去分は 7z)、DESIGN (出典判定と取得の設計)。
7. テスト (`tests/`、`py -m unittest discover -s tests`):
   - `detect_source` の当たり・外れ、`game_url`、`tournament_label`。
   - ShogiZone 形式の短い CSA (手で書いた数手の棋譜) を `parse_csa` と `ingest_folder` に通し、`source='shogizone'`・event に `#` が付かないこと。
   - `shogizone.update_once` を偽の `http_get` で: ページ送り、`finished` 以外を取らない、`record_url` の検査、
     取り込み済み・墓標を取らない、一覧の失敗で止まらない。**テストから本物のサーバーには行かない。**

## J4125 (公開 API) への反映

J4125 の `C:\KiriCompass-main` は GitHub より古い (buoy の共通手順の分離など、API には入れないと決めた変更がある)。
丸ごと入れ替えず、ShogiZone に要る部分だけ移す:

- `kifudb/ingest.py` の `detect_source`、`kifudb/query.py` の `KNOWN_SOURCES` / `game_url` / `tournament_label`、
  新規の `kifudb/shogizone.py` と `tools/update_shogizone.py` (J4125 の floodgate.py は `_http_get` の名前など古いので、それに合わせる)。
  元のファイルは `*.bak-20261210` で残す。
- J4125 版だけ `KNOWN_SOURCES` に `shogizone` を入れない (2026-12-10 に決定)。J4125 で動いている古い前例ビューアは
  出典の絞り込みに ShogiZone の枠を持たないので、入れると絞り込み中に ShogiZone の対局がどの枠にも出なくなる。
  入れなければ「その他」に出る。API は `KNOWN_SOURCES` を使わないので影響しない。
- 過去分: 7z (取得済み) を展開した 2,695 局を J4125 に送って `--import-folder` で取り込む。ShogiZone には追加で行かない。
- 定期更新: タスク スケジューラに 1 日 1 回 (05:30、タスク名「KiriCompass shogizone」)。J4125 の前例ビューア (GUI) が
  毎時 :20 と :50 に floodgate を書き込んでいるので、重ならない時刻にする (書き込みは 1 本ずつ)。
  照合は直近 3 日 (`--days 3`)。J4125 が止まって 1 回抜けても取りこぼさないため。増えるのは一覧の取得だけで、
  棋譜は新しいものしか取らない。
- API (`backend/server.py`) は起動時に `kifudb` を読み込んでいるので、対局ページへのリンクが出るのは API を再起動してから。

## 迷ったら

コードから決められない設計上の疑問は、推測で進めずに質問として返す (議論してから決める)。
