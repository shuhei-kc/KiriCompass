"""ShogiZone (shogizone.com) の日別一覧から新規棋譜を逐次取り込む。

設計方針 (流れは floodgate.py と同じ):
- 参照するのは日別の一覧 (JSON)
  https://shogizone.com/api/archive/day?date=YYYY-MM-DD&limit=100[&before=<next_cursor>]
  と、そこに載っている終局済み (status == "finished") の棋譜だけ。対局中の
  棋譜は取らない (次の回で終局済みとして拾う)。過去分は年ごとの 7z を
  展開してフォルダ取り込みする (tools/update_shogizone.py --import-folder)。
- ダウンロード要否の判定と取り込み後の後始末は floodgate と同じ
  (games.event か source_files 台帳の墓標があれば取らない。ok / duplicate /
  empty は削除、unfinished と error は保持)。
- 棋譜の応答には Last-Modified / ETag が付かないので If-Modified-Since は
  使えない。未終局で残ったファイルは、照合中の日付の一覧に載っている間だけ
  取り直し、中身が変わっていたときだけ書き換える。
- 通信の失敗 (一覧・棋譜の取得。HTTP のエラー応答も含む) が
  MAX_CONSECUTIVE_FAILURES 回続いたら、その回の残りの取得をやめる。それまでに
  取れた分は取り込んで後始末する。
"""

from __future__ import annotations

import http.client
import json
import logging
import re
import time
import urllib.error
import urllib.parse
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from pathlib import Path

from .db import open_read_only
from .floodgate import (JST, UpdateResult, _DELETE_STATUSES, _write_atomic,
                        http_get)
from .ingest import detect_source, ingest_folder

log = logging.getLogger("kifudb.shogizone")

BASE_URL = "https://shogizone.com"
DAY_API_URL = BASE_URL + "/api/archive/day"
PAGE_LIMIT = 100            # サーバー側の上限 (500 を頼んでも 100 件)
MAX_PAGES = 50              # 1日ぶんのページ送りの上限 (次ページの指定が進まないときの保険)
DOWNLOAD_SLEEP = 1.0        # 連続アクセス間の小休止 (floodgate の 0.2 秒より長く)
MAX_CONSECUTIVE_FAILURES = 3    # 失敗がこの回数続いたら、その回の取得を打ち切る
MAX_NAME_BYTES = 200        # 保存するファイル名の長さの上限 (UTF-8 のバイト数)

# record_url は「/shogi/x/YYYY/MM/DD/<ファイル名>.csa」の相対パスだけ受け付ける
# (一覧に書かれた先へそのまま取りに行くので、他ホストや別の場所を指すものは捨てる)。
_RECORD_URL_RE = re.compile(r"/shogi/x/\d{4}/\d{2}/\d{2}/([^/\\?#]+\.csa)")
# ファイル名はそのままローカルの保存名になるので、パス区切りや制御文字は拒否する。
_BAD_NAME_RE = re.compile(r'[\x00-\x1f\x7f/\\:*?"<>|]')

_NETWORK_ERRORS = (urllib.error.URLError, OSError, http.client.HTTPException)


def record_name(record_url) -> str | None:
    """一覧の record_url を検査し、保存するファイル名を返す (受け付けないものは None)。

    ファイル名の語幹が detect_source で shogizone になるものだけ取る —
    取り込み後に公開棋譜 (source='shogizone') として登録されることの保証。"""
    if not isinstance(record_url, str):
        return None
    m = _RECORD_URL_RE.fullmatch(record_url)
    if m is None:
        return None
    name = urllib.parse.unquote(m.group(1))
    if _BAD_NAME_RE.search(name) or not name.endswith(".csa"):
        return None
    if len(name.encode("utf-8", errors="replace")) > MAX_NAME_BYTES:
        return None     # 長すぎる名前は保存できないことがある
    if detect_source(name[:-4]) != "shogizone":
        return None
    return name


def _record_download_url(record_url: str) -> str:
    # 一覧に書かれたパスをそのまま使う ('+' や既存の %XX は変えない)。
    return BASE_URL + urllib.parse.quote(record_url, safe="/+%")


def _looks_like_record(data: bytes, stem: str) -> bool:
    """取得した中身がその対局の CSA か ($EVENT 行が語幹と一致するか)。

    メンテナンス中の案内ページなどを棋譜として保存すると、0手不成立の墓標が
    残って二度と取りに行かなくなる。実棋譜 2,695 局すべてで $EVENT は
    ファイル名の語幹と一致している。"""
    return f"$EVENT:{stem}".encode("utf-8") in data


def list_day(day: date, log_line=None) -> list[str]:
    """日別一覧から、終局済みの棋譜の record_url を列挙する (無い日は空リスト)。

    next_cursor をたどって全ページ読む。status が finished 以外 (対局中) と、
    record_url が検査を通らないものは返さない。応答が JSON として読めないときは
    ValueError (呼び出し側でその日を飛ばす)。"""
    def say(message: str) -> None:
        log.info(message)
        if log_line:
            log_line(message)

    records: dict[str, None] = {}   # 順序を保った重複排除
    not_finished = rejected = 0
    cursor = None
    for page in range(MAX_PAGES):
        if page:
            time.sleep(DOWNLOAD_SLEEP)
        query = {"date": f"{day:%Y-%m-%d}", "limit": PAGE_LIMIT}
        if cursor is not None:
            query["before"] = cursor
        data = http_get(f"{DAY_API_URL}?{urllib.parse.urlencode(query)}")
        if data is None:
            break
        payload = json.loads(data.decode("utf-8"))
        games = payload.get("games") if isinstance(payload, dict) else None
        if not isinstance(games, list):
            raise ValueError("一覧の形式が想定と違います")
        for game in games:
            if not isinstance(game, dict):
                rejected += 1
                continue
            if game.get("status") != "finished":
                not_finished += 1
                continue
            record_url = game.get("record_url")
            if record_name(record_url) is None:
                rejected += 1
                log.warning("record_url を受け付けません: %r", record_url)
                continue
            records[record_url] = None
        next_cursor = payload.get("next_cursor")
        if not payload.get("has_more") or next_cursor is None:
            break
        if next_cursor == cursor:
            say(f"{day} の一覧: 次ページの指定が進まないため打ち切り")
            break
        cursor = next_cursor
    else:
        say(f"{day} の一覧: {MAX_PAGES}ページで打ち切り")
    if not_finished:
        say(f"{day} の一覧: 対局中 {not_finished}局は次回に取得")
    if rejected:
        say(f"{day} の一覧: record_url を受け付けなかったもの {rejected}件")
    return list(records)


def days_behind(db_path: str | Path) -> int | None:
    """DB内の最新ShogiZone対局からの経過日数 (JST)。ShogiZone棋譜が無ければ None。"""
    conn = open_read_only(db_path)
    try:
        row = conn.execute("SELECT MAX(started_at) FROM games "
                           "WHERE source='shogizone'").fetchone()
    finally:
        conn.close()
    if not row or not row[0]:
        return None
    last = datetime.strptime(row[0][:10], "%Y-%m-%d").date()
    return max((datetime.now(JST).date() - last).days, 0)


def catch_up_days(gap: "int | None", max_days: int) -> "tuple[int, bool]":
    """前回からの空き (days_behind) から、照合する日数を決める。

    戻り値は (日数, 上限で切ったか)。日数は「空いた日数 + 2」— 前回の時点で
    対局中だった対局は一覧に載っていても取らないので、次の回にその開始日まで
    照合し直す必要がある。前回の時点でDBの最新対局の開始日を L とすると、
    そのとき対局中だった対局は L 以降に始まっているか、日付をまたいで L の
    前日に始まっている。今日から数えて L の前日までが「空いた日数 + 2」日。
    ShogiZone棋譜が無いDB (gap が None) は今日と昨日の2日。"""
    if gap is None:
        return min(2, max_days), False
    days = gap + 2
    return (max_days, True) if days > max_days else (days, False)


@dataclass
class ShogizoneUpdateResult(UpdateResult):
    days_listed: int = 0        # 一覧を取得できた日数
    failed: int = 0             # 取得・保存に失敗した棋譜の数
    aborted: bool = False       # 失敗が続いたため、残りの取得を打ち切った

    @property
    def checked(self) -> bool:
        """この回で照合ができたと言えるか (一覧が1日分でも取れ、打ち切っていない)。"""
        return self.days_listed > 0 and not self.aborted

    def summary(self) -> str:
        parts = [super().summary()]
        if self.failed:
            parts.append(f"取得・保存の失敗 {self.failed}件")
        if self.aborted:
            parts.append("失敗が続いたため打ち切り")
        return " / ".join(parts)


def update_once(db_path: str | Path, mirror_dir: str | Path,
                days: int = 3, log_line=None,
                dates: "list[date] | None" = None) -> ShogizoneUpdateResult:
    """1サイクル実行: 一覧の照合 → 新規DL → 取り込み → 後始末。

    `days` は今日 (JST) から遡る日数。既定3 = 1日1回の実行で、前回の時点で
    対局中だった対局 (前回の日かその前日に始まっている) まで照合し直せる日数
    (catch_up_days を参照)。`dates` を渡すと代わりにその日付リストを走査する。
    ネットワークや JSON のエラーはその日・その棋譜をスキップして続行し、
    次サイクルで自然に回復する。失敗が MAX_CONSECUTIVE_FAILURES 回続いたら
    残りの取得をやめ (result.aborted)、それまでに取れた分を取り込む。
    DBへの書き込みは ingest_folder の1箇所のみ。
    """
    mirror = Path(mirror_dir)
    mirror.mkdir(parents=True, exist_ok=True)
    for stale in mirror.glob("*.tmp"):  # 中断された書き込みの残骸を掃除
        stale.unlink(missing_ok=True)
    result = ShogizoneUpdateResult()

    def say(message: str) -> None:
        log.info(message)
        if log_line:
            log_line(message)

    if dates is None:
        # 古い日付から順に照合する: 途中で打ち切っても、DBの最新対局
        # (次の回の照合範囲を決める基準) より古い側に取り残しができない。
        today = datetime.now(JST).date()
        dates = [today - timedelta(days=i) for i in reversed(range(days))]

    # --- 新規ファイルの検出とダウンロード (判定は読み取り接続) ---
    conn = open_read_only(db_path)
    try:
        rechecked: set[str] = set()     # この回に取り直しを試みた未終局ファイル
        failures = 0                    # 続いている失敗の数 (成功で 0 に戻る)

        def failed_again() -> bool:
            """失敗を1つ数える。打ち切るなら True。"""
            nonlocal failures
            failures += 1
            if failures < MAX_CONSECUTIVE_FAILURES:
                return False
            result.aborted = True
            say(f"失敗が{failures}回続いたため、この回の残りの取得を打ち切ります")
            return True

        for day in dates:
            if result.aborted:
                break
            try:
                record_urls = list_day(day, log_line=log_line)
            except (*_NETWORK_ERRORS, ValueError) as exc:
                result.index_errors += 1
                say(f"{day} の一覧取得に失敗: {exc}")
                failed_again()
                continue
            failures = 0
            result.days_listed += 1
            for record_url in record_urls:
                if result.aborted:
                    break
                name = record_name(record_url)
                if name is None:
                    continue
                dest = mirror / name
                stem = name[:-4]
                refresh = False
                if dest.exists():
                    # 保持中のファイル。未終局のものだけ取り直す (一覧では終局済み
                    # なので、前回は書きかけを拾った可能性がある)。エラー分は保持。
                    row = conn.execute(
                        "SELECT status FROM source_files WHERE path = ?",
                        (str(dest),)).fetchone()
                    if not row or row[0] != "unfinished" or name in rechecked:
                        continue
                    rechecked.add(name)
                    refresh = True
                elif conn.execute("SELECT 1 FROM games WHERE event = ?",
                                  (stem,)).fetchone():
                    continue  # 取り込み済み
                elif conn.execute("SELECT 1 FROM source_files WHERE path = ?",
                                  (str(dest),)).fetchone():
                    continue  # 墓標 (0手不成立などで登録されず削除済み)
                try:
                    data = http_get(_record_download_url(record_url))
                except _NETWORK_ERRORS as exc:
                    result.failed += 1
                    say(f"ダウンロード失敗 {name}: {exc}")
                    time.sleep(DOWNLOAD_SLEEP)
                    failed_again()
                    continue
                time.sleep(DOWNLOAD_SLEEP)
                if data is None:
                    failures = 0    # 応答はあった
                    say(f"一覧にあるが棋譜が無い (404): {name}")
                    continue
                if not _looks_like_record(data, stem):
                    result.failed += 1
                    say(f"棋譜として読めない応答のため保存しません: {name}")
                    failed_again()
                    continue
                try:
                    if refresh:
                        if data != dest.read_bytes():
                            _write_atomic(dest, data)  # 台帳が自動的に再取り込み
                            result.refreshed += 1
                    else:
                        _write_atomic(dest, data)
                        result.downloaded += 1
                except OSError as exc:
                    # 保存できない棋譜1つで回全体を止めない。続くようなら
                    # (ディスクが一杯など) 取得を重ねても無駄なので打ち切る。
                    result.failed += 1
                    say(f"保存失敗 {name}: {exc}")
                    failed_again()
                    continue
                failures = 0

        # クラッシュ等で台帳に載る前のファイルが残っていないか
        has_pending = any(
            conn.execute("SELECT 1 FROM source_files WHERE path = ?",
                         (str(f),)).fetchone() is None
            for f in mirror.glob("*.csa"))
    finally:
        conn.close()

    # --- 取り込み (唯一の書き込み) ---
    if result.downloaded or result.refreshed or has_pending:
        result.ingest = ingest_folder(db_path, mirror)

    # --- 後始末: 台帳statusに応じて削除/保持 ---
    conn = open_read_only(db_path)
    try:
        for f in sorted(mirror.glob("*.csa")):
            row = conn.execute(
                "SELECT status FROM source_files WHERE path = ?",
                (str(f),)).fetchone()
            status = row[0] if row else None
            if status in _DELETE_STATUSES:
                f.unlink()
                result.deleted += 1
            elif status == "unfinished":
                result.kept_unfinished += 1
            elif status == "error":
                result.kept_error += 1
            # status None (未取り込み) は次サイクルに委ねて保持
    finally:
        conn.close()

    say(result.summary())
    return result
